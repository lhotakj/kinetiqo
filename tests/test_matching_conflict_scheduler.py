"""Unit tests for activity matching, conflict resolution, multi-provider sync, and scheduler."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from kinetiqo.conflict import (
    build_garmin_metadata_patch,
    merge_activity_metadata_and_metrics,
    merge_stream_samples,
)
from kinetiqo.garmin.unofficial_connect import GarminDuplicateError
from kinetiqo.matching import find_activity_match
from kinetiqo.multi_sync import MultiProviderSyncCoordinator
from kinetiqo.providers.models import NormalizedActivity, ProviderActivity, UploadResult
from kinetiqo.scheduler import SyncScheduler, cron_matches
from kinetiqo.sync_settings import (
    IngestionDirectionSettings,
    KinetiqoToGarminDirectionSettings,
    MatchingSettings,
    default_sync_settings,
    serialize_sync_settings,
)


class TestMatchingAndConflicts(unittest.TestCase):
    """Test confidence matching, provider-ID conflict protection, and conflict policies."""

    def test_exact_auto_ambiguous_and_conflict_protection(self):
        t0 = datetime(2026, 7, 1, 8, 0, 0, tzinfo=timezone.utc)
        settings = MatchingSettings()

        incoming_garmin = ProviderActivity(
            provider="garmin",
            external_id="g-900",
            start_date=t0 + timedelta(seconds=20),
            sport="Ride",
            name="Morning Ride",
            distance=40200.0,
            moving_time=3610,
            elapsed_time=3650,
            start_lat=50.0,
            start_lng=14.0,
        )

        # Auto-match against unlinked Strava row with close metrics
        candidates = [
            {
                "id": 10,
                "garmin_activity_id": None,
                "strava_activity_id": 5001,
                "start_date": t0,
                "sport": "Ride",
                "name": "Strava Morning Ride",
                "distance": 40000.0,
                "moving_time": 3600,
                "elapsed_time": 3640,
            }
        ]
        res = find_activity_match(incoming_garmin, candidates, settings)
        self.assertEqual(res.outcome, "auto_matched")
        self.assertEqual(res.matched_id, 10)

        # Conflict protection: row already linked to a DIFFERENT garmin_activity_id must NOT match
        candidates[0]["garmin_activity_id"] = "g-other"
        res_conflict = find_activity_match(incoming_garmin, candidates, settings)
        self.assertEqual(res_conflict.outcome, "unmatched")

        # Ambiguous close candidates trigger review queue
        ambiguous_cands = [
            {
                "id": 11,
                "garmin_activity_id": None,
                "strava_activity_id": 5002,
                "start_date": t0,
                "sport": "Ride",
                "name": "Track A",
                "distance": 40000.0,
                "moving_time": 3600,
                "elapsed_time": 3640,
            },
            {
                "id": 12,
                "garmin_activity_id": None,
                "strava_activity_id": 5003,
                "start_date": t0 + timedelta(seconds=10),
                "sport": "Ride",
                "name": "Track B",
                "distance": 40100.0,
                "moving_time": 3605,
                "elapsed_time": 3645,
            },
        ]
        res_amb = find_activity_match(incoming_garmin, ambiguous_cands, settings)
        self.assertEqual(res_amb.outcome, "ambiguous")

    def test_null_never_overwrites_and_stream_channel_policies(self):
        cfg = IngestionDirectionSettings()
        cfg.metadata["name"] = "target"
        cfg.metrics["distance"] = "higher"
        cfg.metrics["average_heartrate"] = "target"

        existing = {
            "id": 5,
            "name": "Epic Gran Fondo in the Alps",
            "description": "Existing rich description",
            "distance": 125000.0,
            "average_heartrate": 152,
        }
        incoming = {
            "name": "Ride",
            "description": None,  # NULL must NOT clear existing description
            "distance": 124500.0,
            "average_heartrate": 150,
        }

        merged = merge_activity_metadata_and_metrics(
            existing_target=existing,
            incoming_source=incoming,
            source_provider="strava",
            direction_settings=cfg,
        )
        self.assertEqual(merged["name"], "Epic Gran Fondo in the Alps")
        self.assertEqual(merged["description"], "Existing rich description")
        self.assertEqual(merged["distance"], 125000.0)
        self.assertEqual(merged["average_heartrate"], 152)

        t0 = datetime(2026, 7, 1, 8, 0, 0, tzinfo=timezone.utc)
        cfg.streams["watts"] = "always_overwrite"
        cfg.streams["heartrate"] = "import_if_missing"
        existing_streams = [{"ts": t0, "watts": 220.0, "heartrate": None, "lat": 50.0, "lng": 14.0}]
        incoming_streams = [{"ts": t0, "watts": 250.0, "heartrate": 155, "lat": 50.1, "lng": 14.1}]
        merged_streams = merge_stream_samples(
            existing_rows=existing_streams,
            incoming_rows=incoming_streams,
            direction_settings=cfg,
        )
        self.assertEqual(merged_streams[0]["watts"], 250.0)       # Garmin FIT preferred
        self.assertEqual(merged_streams[0]["heartrate"], 155)     # Filled missing HR

    def test_metadata_patch_for_garmin_outbound(self):
        k2g = KinetiqoToGarminDirectionSettings()
        k2g.metadata["name"] = "source"
        k2g.metadata["description"] = "source"
        patch = build_garmin_metadata_patch(
            local_source={"name": "New Name", "description": "Kinetiqo notes", "sport": "Ride"},
            remote_garmin_target={"name": "Old Name", "description": None, "sport": "Ride"},
            direction_settings=k2g,
        )
        self.assertEqual(patch, {"name": "New Name", "description": "Kinetiqo notes"})


class TestMultiProviderCoordinatorAndScheduler(unittest.TestCase):
    """Test ordering, dry-run, 409 conflict link, retry/backoff, and cron scheduler."""

    def test_order_dry_run_and_kinetiqo_to_garmin_409_link(self):
        t0 = datetime(2026, 7, 10, 9, 0, 0, tzinfo=timezone.utc)
        call_order: list[str] = []

        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=False)
        garmin_adapter.list_activities.side_effect = lambda **kw: (call_order.append("garmin_read") or [])

        strava_adapter = MagicMock()
        strava_adapter.list_activities.side_effect = lambda **kw: (call_order.append("strava_read") or [])

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.upload_missing_activities = True
        settings.directions.kinetiqo_to_garmin.source_only_action = "upload"
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.acquire_named_lock.return_value = True
        repo.list_activities_for_matching.return_value = []
        repo.list_match_review_queue.return_value = []
        repo.list_activities_missing_garmin.return_value = [
            {
                "id": 77,
                "name": "Local Strava Ride",
                "sport": "Ride",
                "start_date": t0,
                "distance": 15000.0,
                "moving_time": 1800,
                "elapsed_time": 1850,
            }
        ]
        repo.get_activity_stream_window.return_value = []

        # 1. Dry-run executes read lists in Garmin-before-Strava order and performs zero uploads
        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            strava_adapter=strava_adapter,
            sleep_fn=lambda _: None,
        )
        dry_res = coord.run(source="all", direction="all", dry_run=True)
        self.assertEqual(call_order, ["garmin_read", "strava_read"])
        garmin_adapter.upload_activity.assert_not_called()
        self.assertTrue(dry_res["directions"]["kinetiqo_to_garmin"]["dry_run_actions"])

        # 2. Real outbound run links HTTP 409 duplicate cleanly without error
        garmin_adapter.upload_activity.return_value = UploadResult(
            external_id="g-existing-409",
            duplicate_existing_id="g-existing-409",
            status="duplicate_linked",
        )
        real_res = coord.run(source="garmin", direction="kinetiqo-to-garmin", dry_run=False)
        self.assertEqual(real_res["directions"]["kinetiqo_to_garmin"]["duplicate_linked"], 1)
        repo.set_activity_garmin_link.assert_called_once_with(1, 77, "g-existing-409", sync_state="synced")

    def test_scheduler_cron_and_dispatch(self):
        dt = datetime(2026, 7, 10, 12, 30, 0, tzinfo=timezone.utc)
        self.assertTrue(cron_matches("*/15 * * * *", dt))
        self.assertFalse(cron_matches("5 * * * *", dt))

        settings = default_sync_settings(strava_enabled=True)
        mock_repo = MagicMock()
        mock_repo.acquire_named_lock.return_value = True
        mock_repo.get_profile.return_value = {"id": 1}
        mock_repo.get_sync_settings.return_value = serialize_sync_settings(settings)

        dispatched_calls: list[str] = []
        with patch("kinetiqo.scheduler.create_repository", return_value=mock_repo):
            sched = SyncScheduler(
                MagicMock(),
                sync_runner=lambda cfg, source: dispatched_calls.append(source),
            )
            dispatched = sched.evaluate_once(now=dt)
            self.assertEqual(dispatched, ["garmin", "strava"])
            # Second invocation in same minute does not duplicate
            self.assertEqual(sched.evaluate_once(now=dt), [])

    def test_multi_sync_and_scheduler_match_real_repository_signatures(self):
        """Ensure MultiProviderSyncCoordinator and SyncScheduler match DatabaseRepository method signatures."""
        from unittest.mock import create_autospec
        from kinetiqo.db.repository import DatabaseRepository

        t0 = datetime(2026, 7, 10, 9, 0, 0, tzinfo=timezone.utc)
        repo = create_autospec(DatabaseRepository, instance=True)
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.upload_missing_activities = True
        settings.directions.kinetiqo_to_garmin.source_only_action = "upload"
        repo.get_sync_settings.return_value = settings
        repo.get_active_provider_account.return_value = {"id": 42, "provider": "garmin", "status": "connected"}
        repo.acquire_named_lock.return_value = True
        repo.release_named_lock.return_value = True
        repo.list_match_review_queue.return_value = []
        repo.list_activities_for_matching.return_value = []
        repo.get_activity_stream_window.return_value = []
        repo.get_provider_activity_association.return_value = None
        repo.list_activities_missing_garmin.return_value = [
            {
                "id": 77,
                "name": "Morning Ride",
                "sport": "Ride",
                "start_date": t0,
                "distance": 12000.0,
                "moving_time": 1800,
                "elapsed_time": 1850,
            }
        ]

        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=False)
        garmin_adapter.upload_activity.return_value = UploadResult(
            external_id="garmin-901",
            status="uploaded",
        )

        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            sleep_fn=lambda _: None,
        )
        res = coord.run(source="garmin", direction="kinetiqo-to-garmin", dry_run=False)
        self.assertEqual(res["directions"]["kinetiqo_to_garmin"]["uploaded"], 1)
        repo.set_activity_garmin_link.assert_called_once_with(1, 77, "garmin-901", sync_state="synced")
        repo.upsert_provider_activity_association.assert_called_with(
            profile_id=1,
            provider_account_id=42,
            provider="garmin",
            external_activity_id="garmin-901",
            activity_id=77,
            sync_status="synced",
        )

        # Scheduler acquire_named_lock works against DatabaseRepository autospec too
        with patch("kinetiqo.scheduler.create_repository", return_value=repo):
            sched = SyncScheduler(MagicMock(), sync_runner=lambda cfg, source: None)
            dispatched = sched.evaluate_once(now=datetime(2026, 7, 10, 12, 30, 0, tzinfo=timezone.utc))
            self.assertEqual(dispatched, ["garmin", "strava"])

    def test_repository_acquire_named_lock_and_list_missing_garmin_sql(self):
        """DatabaseRepository.acquire_named_lock and list_activities_missing_garmin handle optional params."""
        from kinetiqo.db.postgresql import PostgresqlRepository

        repo = PostgresqlRepository.__new__(PostgresqlRepository)
        repo.db_type = "postgresql"
        repo._ensure_connected = lambda: None
        cur = MagicMock()
        cur.rowcount = 1
        cur.fetchall.return_value = []
        repo.conn = MagicMock()
        repo.conn.cursor.return_value.__enter__.return_value = cur

        self.assertTrue(repo.acquire_named_lock("sync_execution", "tok-1", lease_seconds=3600))
        self.assertEqual(repo.list_activities_missing_garmin(1, max_retries=5), [])
        sql_executed = cur.execute.call_args_list[-1][0][0]
        self.assertIn("provider_activity_associations", sql_executed)
        self.assertIn("retry_count", sql_executed)

    def test_multi_provider_coordinator_and_sync_service_honor_stop_signal(self):
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.request_pacing_seconds = 0.0
        settings.directions.garmin_to_kinetiqo.deletion = "delete"

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        repo.get_sync_settings.return_value = settings
        repo.list_activities_for_matching.return_value = []
        repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
        repo.write_activity.return_value = 501

        t0 = datetime(2026, 11, 29, 8, 0, 0, tzinfo=timezone.utc)
        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=False)
        garmin_adapter.list_activities.return_value = [
            ProviderActivity(provider="garmin", external_id="g-1", start_date=t0, sport="Ride", name="Ride 1", distance=10000.0, moving_time=1200, elapsed_time=1200),
            ProviderActivity(provider="garmin", external_id="g-2", start_date=t0 + timedelta(hours=1), sport="Ride", name="Ride 2", distance=15000.0, moving_time=1800, elapsed_time=1800),
        ]
        stop_flag = {"stop": False}

        def fetch_then_cancel(ext_id, summary_hint=None):
            # Simulate user clicking Stop Sync while activity #1 is being fetched/imported
            stop_flag["stop"] = True
            return NormalizedActivity(summary=summary_hint, streams=None)

        garmin_adapter.fetch_activity.side_effect = fetch_then_cancel

        strava_adapter = MagicMock()
        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            strava_adapter=strava_adapter,
            sleep_fn=lambda _: None,
        )
        res = coord.run(source="all", direction="all", full_sync=True, should_stop=lambda: stop_flag["stop"])
        self.assertTrue(res["stopped"])
        self.assertEqual(res["directions"]["garmin_to_kinetiqo"]["added"], 1)
        garmin_adapter.fetch_activity.assert_called_once()
        repo.delete_activities.assert_not_called()
        strava_adapter.list_activities.assert_not_called()

        # Also verify SyncService.sync emits job id on Stop button and stops cleanly during Garmin pre-sync
        from kinetiqo.sync import SyncService

        with patch("kinetiqo.sync.create_repository") as mock_create_repo, patch("kinetiqo.sync.StravaClient") as mock_strava_cls:
            svc_repo = MagicMock()
            svc_repo.get_profile.return_value = {"id": 1}
            svc_repo.get_sync_settings.return_value = settings
            svc_repo.get_synced_strava_id_map.return_value = {}
            svc_repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
            svc_repo.acquire_sync_lease.return_value = True
            svc_repo.renew_sync_lease.return_value = True
            mock_create_repo.return_value = svc_repo
            strava_client = mock_strava_cls.return_value

            cfg = MagicMock(
                strava_client_id="cid",
                strava_client_secret="csec",
                strava_refresh_token="rtok",
                database_type="postgresql",
            )
            svc = SyncService(cfg)

            with patch.object(svc, "_iter_multi_sync", return_value=iter([]) if False else None) as mock_iter:
                def fake_iter_stopped(*args, **kwargs):
                    yield "Garmin [1/2] added: Ride 1"
                    return {"directions": {"garmin_to_kinetiqo": {"added": 1}}, "warnings": [], "stopped": True}

                mock_iter.side_effect = fake_iter_stopped
                events = list(
                    svc.sync(
                        full_sync=False,
                        trigger="web",
                        user="jarda",
                        cancel_requested=lambda: False,
                        job_id="job-stop-1",
                    )
                )

        joined = "".join(events)
        self.assertIn('data-sync-job-id="job-stop-1"', joined)
        self.assertIn("Garmin [1/2] added: Ride 1", joined)
        self.assertIn("Sync stopped by user.", joined)
        strava_client.get_activities.assert_not_called()


if __name__ == "__main__":
    unittest.main()
