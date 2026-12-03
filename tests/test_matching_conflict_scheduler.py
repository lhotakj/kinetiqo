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
        self.assertIn("ORDER BY start_date DESC", sql_executed)

        # Windowed missing Garmin query applies start_after & start_before SQL bounds
        dt_start = datetime(2026, 11, 20, 0, 0, 0, tzinfo=timezone.utc)
        dt_end = datetime(2026, 11, 29, 23, 59, 59, tzinfo=timezone.utc)
        self.assertEqual(repo.list_activities_missing_garmin(1, max_retries=5, start_after=dt_start, start_before=dt_end), [])
        sql_window = cur.execute.call_args_list[-1][0][0]
        self.assertIn("start_date >=", sql_window)
        self.assertIn("start_date <=", sql_window)

        # Bogus placeholder IDs are rejected cleanly and cleaned up on demand
        with self.assertRaises(ValueError):
            repo.set_activity_garmin_link(1, 55, "Duplicate Activity.")
        repo.clear_invalid_garmin_duplicate_links(1)
        cleanup_sqls = [call[0][0] for call in cur.execute.call_args_list[-2:]]
        self.assertTrue(any("garmin_activity_id = NULL" in s.replace('"', "") or "garmin_activity_id" in s for s in cleanup_sqls))

    def test_kinetiqo_to_garmin_uploads_latest_to_earliest_and_respects_custom_direction_order(self):
        t_old = datetime(2026, 7, 1, 8, 0, 0, tzinfo=timezone.utc)
        t_mid = datetime(2026, 7, 5, 8, 0, 0, tzinfo=timezone.utc)
        t_new = datetime(2026, 7, 10, 8, 0, 0, tzinfo=timezone.utc)

        uploaded_ids: list[int] = []
        call_order: list[str] = []

        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=False)
        garmin_adapter.list_activities.side_effect = lambda **kw: (call_order.append("garmin_in") or [])

        def fake_upload(act, streams):
            uploaded_ids.append(int(act["id"]))
            return UploadResult(external_id=f"g-{act['id']}", status="uploaded")

        garmin_adapter.upload_activity.side_effect = lambda act, streams: (
            call_order.append(f"garmin_out:{act['id']}") or fake_upload(act, streams)
        )

        strava_adapter = MagicMock()
        strava_adapter.list_activities.side_effect = lambda **kw: (call_order.append("strava_in") or [])

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.upload_missing_activities = True
        settings.providers.garmin.upload_delay_seconds = 0.0
        settings.directions.kinetiqo_to_garmin.source_only_action = "upload"
        settings.sync_order = ["strava_to_kinetiqo", "kinetiqo_to_garmin", "garmin_to_kinetiqo"]
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.acquire_named_lock.return_value = True
        repo.list_activities_for_matching.return_value = []
        repo.list_match_review_queue.return_value = []
        repo.get_activity_stream_window.return_value = []
        # Return deliberately unsorted rows to confirm defensive latest-first ordering
        repo.list_activities_missing_garmin.return_value = [
            {"id": 10, "name": "Oldest", "sport": "Ride", "start_date": t_old, "distance": 10000.0, "moving_time": 1000, "elapsed_time": 1000},
            {"id": 30, "name": "Newest", "sport": "Ride", "start_date": t_new, "distance": 10000.0, "moving_time": 1000, "elapsed_time": 1000},
            {"id": 20, "name": "Middle", "sport": "Ride", "start_date": t_mid, "distance": 10000.0, "moving_time": 1000, "elapsed_time": 1000},
        ]

        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            strava_adapter=strava_adapter,
            sleep_fn=lambda _: None,
        )
        res = coord.run(source="all", direction="all", dry_run=False)
        self.assertEqual(uploaded_ids, [30, 20, 10])
        self.assertEqual(
            call_order,
            ["strava_in", "garmin_out:30", "garmin_out:20", "garmin_out:10", "garmin_in"],
        )
        self.assertEqual(res["directions"]["kinetiqo_to_garmin"]["uploaded"], 3)

        # Scheduler also respects custom direction order when both providers are due
        dt = datetime(2026, 7, 10, 12, 30, 0, tzinfo=timezone.utc)
        dispatched_calls: list[str] = []
        with patch("kinetiqo.scheduler.create_repository", return_value=repo):
            sched = SyncScheduler(
                MagicMock(),
                sync_runner=lambda cfg, source: dispatched_calls.append(source),
            )
            self.assertEqual(sched.evaluate_once(now=dt), ["strava", "garmin"])
            self.assertEqual(dispatched_calls, ["strava", "garmin"])

    def test_sync_service_respects_custom_direction_order(self):
        from kinetiqo.sync import SyncService

        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.sync_order = ["strava_to_kinetiqo", "kinetiqo_to_garmin", "garmin_to_kinetiqo"]

        execution_seq: list[str] = []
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
            strava_client.get_activities.side_effect = lambda container, after=None: (
                execution_seq.append("strava_to_kinetiqo") or iter([])
            )
            strava_client.get_athlete.return_value = {}

            cfg = MagicMock(
                strava_client_id="cid",
                strava_client_secret="csec",
                strava_refresh_token="rtok",
                database_type="postgresql",
                visual_crossing_api_key="",
            )
            svc = SyncService(cfg)

            def fake_iter_multi(*, source="all", direction="all", **kwargs):
                execution_seq.append(direction)
                key = direction.replace("-", "_")
                yield f"Ran {direction}"
                return {"directions": {key: {"added": 0, "updated": 0, "uploaded": 0}}, "warnings": [], "stopped": False}

            with patch.object(svc, "_iter_multi_sync", side_effect=fake_iter_multi):
                list(svc.sync(full_sync=False, trigger="web", user="jarda"))

        self.assertEqual(
            execution_seq,
            ["strava_to_kinetiqo", "kinetiqo-to-garmin", "garmin-to-kinetiqo"],
        )

    @patch("kinetiqo.sync.build_activity_weather")
    def test_sync_service_runs_independent_weather_and_agent_steps_without_strava(self, mock_build_weather):
        from kinetiqo.sync import SyncService

        settings = default_sync_settings(strava_enabled=False)
        settings.providers.garmin.enabled = True
        settings.sync_order = ["garmin_to_kinetiqo", "add_weather_info", "run_agent"]

        mock_build_weather.return_value = {
            "status": "complete",
            "activity": {"sport_type": "Ride"},
            "samples": [{
                "interval_seconds": 3600,
                "conditions": "Clear",
                "temperature_c": 20,
                "apparent_temperature_c": 20,
                "precipitation_mm": 0,
                "snowfall_cm": 0,
                "precipitation_types": [],
                "wind_speed_ms": 2,
                "wind_direction_deg": 180,
                "wind_gusts_ms": 3,
                "headwind_component_ms": 1,
            }],
        }

        step_order: list[str] = []
        with (
            patch("kinetiqo.sync.create_repository") as mock_create_repo,
            patch("kinetiqo.sync.StravaClient"),
            patch("kinetiqo.chat.agent_runner.run_agent_prompt") as mock_run_agent,
            patch("kinetiqo.chat.repository.ChatRepository") as mock_chat_repo_cls,
            patch("kinetiqo.chat.service.ChatService"),
        ):
            mock_chat_repo_cls.return_value.resolve_athlete_id.return_value = "1"
            mock_run_agent.side_effect = lambda *args, **kw: (
                step_order.append("run_agent") or ("Great ride!", "generated")
            )

            svc_repo = MagicMock()
            svc_repo.get_profile.return_value = {
                "id": 1,
                "enable_weather_data": True,
                "strava_agents_config": '{"enabled":true,"agents":[{"name":"coach","prompt":"Analyze"}]}',
            }
            svc_repo.get_sync_settings.return_value = settings
            svc_repo.get_synced_strava_id_map.return_value = {}
            svc_repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
            svc_repo.acquire_sync_lease.return_value = True
            svc_repo.renew_sync_lease.return_value = True
            svc_repo.get_latest_activity_time.return_value = 1783600000
            svc_repo.list_activities_for_matching.return_value = [
                {
                    "id": 44,
                    "name": "Garmin Morning Ride",
                    "sport": "Ride",
                    "start_date": "2026-07-10T08:00:00+00:00",
                    "trainer": False,
                }
            ]
            svc_repo.get_activity_weather.return_value = None
            svc_repo.get_activity_stream_window.return_value = [
                {"ts": "2026-07-10T08:00:00+00:00", "lat": 50.0, "lng": 14.0, "distance": 0.0}
            ]
            svc_repo.get_activity_ai_responses.return_value = {}
            svc_repo.upsert_activity_weather.side_effect = lambda aid, payload: step_order.append("add_weather_info")
            mock_create_repo.return_value = svc_repo

            cfg = MagicMock(
                strava_client_id="",
                strava_client_secret="",
                strava_refresh_token="",
                database_type="postgresql",
                visual_crossing_api_key="vc-key",
                secret_key="sec-key",
            )
            svc = SyncService(cfg)

            def fake_iter_multi(*, source="all", direction="all", **kwargs):
                step_order.append(direction)
                yield f"Ran {direction}"
                return {"directions": {"garmin_to_kinetiqo": {"added": 1}}, "warnings": [], "stopped": False}

            with patch.object(svc, "_iter_multi_sync", side_effect=fake_iter_multi):
                events = list(svc.sync(full_sync=False, trigger="web", user="jarda", update_weather=True))

        self.assertEqual(step_order, ["garmin-to-kinetiqo", "add_weather_info", "run_agent"])
        svc_repo.update_activity_ai_responses.assert_called_once_with(44, {"agent-ai-coach": "Great ride!"})
        self.assertIn("Add weather info: processed 1 activity(ies).", "".join(events))
        self.assertIn("Run agent: enriched 1 activity(ies).", "".join(events))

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

    def test_kinetiqo_to_garmin_respects_time_window_and_surfaces_inline_failure(self):
        from kinetiqo.garmin.personal_api import GarminApiError
        from kinetiqo.sync import SyncService

        t_old = datetime(2026, 10, 1, 8, 0, 0, tzinfo=timezone.utc)
        t_recent = datetime(2026, 11, 28, 8, 0, 0, tzinfo=timezone.utc)
        after_ep = int(datetime(2026, 11, 27, 0, 0, 0, tzinfo=timezone.utc).timestamp())

        sleep_calls: list[float] = []
        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=False)
        garmin_adapter.upload_activity.side_effect = GarminApiError(
            "Garmin Connect FIT upload failed (400): Invalid FIT sport.",
            status_code=400,
        )

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=False)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.upload_missing_activities = True
        settings.providers.garmin.retry_limit = 5
        settings.directions.kinetiqo_to_garmin.source_only_action = "upload"
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
        repo.acquire_named_lock.return_value = True
        repo.list_match_review_queue.return_value = []
        repo.list_activities_for_matching.return_value = []
        repo.get_activity_stream_window.return_value = []
        repo.get_provider_activity_association.return_value = None
        repo.list_activities_missing_garmin.return_value = [
            {"id": 100, "name": "Recent Ride", "sport": "Ride", "start_date": t_recent, "distance": 10000.0, "moving_time": 1200, "elapsed_time": 1200},
            {"id": 50, "name": "Old Ride", "sport": "Ride", "start_date": t_old, "distance": 10000.0, "moving_time": 1200, "elapsed_time": 1200},
        ]

        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            sleep_fn=sleep_calls.append,
        )
        gen = coord.iter_run(source="garmin", direction="kinetiqo-to-garmin", after_epoch=after_ep, dry_run=False)
        logs: list[str] = []
        try:
            while True:
                logs.append(next(gen))
        except StopIteration as done:
            res = done.value

        # Old Ride outside window was skipped; deterministic 400 did NOT burn retries/sleeps; error is inline
        self.assertEqual(res["directions"]["kinetiqo_to_garmin"]["failed"], 1)
        garmin_adapter.upload_activity.assert_called_once()
        self.assertEqual(sleep_calls, [])
        self.assertTrue(
            any("failed (Garmin Connect FIT upload failed (400): Invalid FIT sport.)" in line for line in logs)
        )
        call_kwargs = repo.list_activities_missing_garmin.call_args[1]
        self.assertEqual(call_kwargs["start_after"], datetime.fromtimestamp(after_ep, tz=timezone.utc))

        # SyncService Fast Sync passes identical after_epoch window to both Strava and Garmin
        captured_afters: dict[str, int | None] = {}
        settings_both = default_sync_settings(strava_enabled=True)
        settings_both.providers.garmin.enabled = True
        settings_both.sync_order = ["strava_to_kinetiqo", "kinetiqo_to_garmin"]
        latest_ts = int(datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc).timestamp())

        with patch("kinetiqo.sync.create_repository") as mock_create_repo, patch("kinetiqo.sync.StravaClient") as mock_strava_cls:
            svc_repo = MagicMock()
            svc_repo.get_profile.return_value = {"id": 1}
            svc_repo.get_sync_settings.return_value = settings_both
            svc_repo.get_synced_strava_id_map.return_value = {}
            svc_repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
            svc_repo.acquire_sync_lease.return_value = True
            svc_repo.renew_sync_lease.return_value = True
            svc_repo.get_latest_activity_time.return_value = latest_ts
            mock_create_repo.return_value = svc_repo

            strava_client = mock_strava_cls.return_value
            strava_client.get_activities.side_effect = lambda container, after=None: (
                captured_afters.__setitem__("strava", after) or iter([])
            )
            strava_client.get_athlete.return_value = {}

            cfg = MagicMock(
                strava_client_id="cid",
                strava_client_secret="csec",
                strava_refresh_token="rtok",
                database_type="postgresql",
                visual_crossing_api_key="",
            )
            svc = SyncService(cfg)

            def capture_multi(*, source="all", direction="all", after_epoch=None, **kwargs):
                captured_afters["garmin"] = after_epoch
                yield "done"
                return {"directions": {"kinetiqo_to_garmin": {"uploaded": 0}}, "warnings": [], "stopped": False}

            with patch.object(svc, "_iter_multi_sync", side_effect=capture_multi):
                list(svc.sync(full_sync=False, trigger="web", user="jarda"))

        expected_after = int(datetime(2026, 11, 27, 0, 0, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(captured_afters["strava"], expected_after)
        self.assertEqual(captured_afters["garmin"], expected_after)

    def test_kinetiqo_to_garmin_resolves_duplicate_without_id_and_handles_existing_owner(self):
        t_act = datetime(2026, 11, 28, 8, 0, 0, tzinfo=timezone.utc)
        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=True)
        garmin_adapter.unofficial_client = MagicMock()
        garmin_adapter.unofficial_client.get_activity_summary.return_value = {
            "activityId": 999001,
            "activityName": "Generic MyWhoosh",
            "activityTypeDTO": {"typeKey": "virtual_ride"},
        }
        garmin_adapter.list_activities.return_value = [
            ProviderActivity(
                provider="garmin",
                external_id="999001",
                start_date=t_act,
                sport="VirtualRide",
                name="Generic MyWhoosh",
                distance=20000.0,
                moving_time=1800,
                elapsed_time=1800,
            )
        ]
        # First upload: HTTP 409 without duplicate_existing_id -> resolved via lookup -> links #100 -> updates metadata!
        # Second upload: HTTP 409 returning duplicate_existing_id="999001", already owned by #100 -> marks duplicate_at_target cleanly!
        garmin_adapter.upload_activity.side_effect = [
            UploadResult(external_id=None, duplicate_existing_id=None, status="duplicate_linked"),
            UploadResult(external_id="999001", duplicate_existing_id="999001", status="duplicate_linked"),
        ]

        act_100 = {
            "id": 100,
            "name": "MyWhoosh - Custom Title",
            "sport": "VirtualRide",
            "start_date": t_act,
            "distance": 20000.0,
            "moving_time": 1800,
            "elapsed_time": 1800,
        }
        act_101 = {
            "id": 101,
            "name": "MyWhoosh - Strava Dup Row",
            "sport": "VirtualRide",
            "start_date": t_act,
            "distance": 20000.0,
            "moving_time": 1800,
            "elapsed_time": 1800,
        }

        owner_map: dict[str, int] = {}

        def fake_set_link(pid, aid, gid, sync_state="linked"):
            if gid:
                owner_map[str(gid)] = int(aid)

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=False)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.upload_missing_activities = True
        settings.providers.garmin.upload_delay_seconds = 0.0
        settings.directions.kinetiqo_to_garmin.source_only_action = "upload"
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
        repo.acquire_named_lock.return_value = True
        repo.clear_invalid_garmin_duplicate_links.return_value = 1
        repo.list_match_review_queue.return_value = []
        repo.get_activity_stream_window.return_value = []
        repo.get_provider_activity_association.return_value = None
        repo.list_activities_missing_garmin.return_value = [act_100, act_101]
        repo.get_activity_id_by_garmin_id.side_effect = lambda pid, gid: owner_map.get(str(gid))
        repo.set_activity_garmin_link.side_effect = fake_set_link
        repo.list_activities_for_matching.side_effect = lambda pid, **kw: [
            {**act_100, "garmin_activity_id": "999001"}
        ] if "999001" in owner_map else []

        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            sleep_fn=lambda _: None,
        )
        res = coord.run(source="garmin", direction="kinetiqo-to-garmin", dry_run=False)
        k2g_stats = res["directions"]["kinetiqo_to_garmin"]
        self.assertEqual(k2g_stats["failed"], 0)
        self.assertEqual(k2g_stats["duplicate_linked"], 2)
        self.assertEqual(k2g_stats["metadata_updated"], 1)
        repo.set_activity_garmin_link.assert_any_call(1, 100, "999001", sync_state="synced")
        repo.set_activity_garmin_link.assert_any_call(1, 101, None, sync_state="duplicate_at_target")
        garmin_adapter.update_metadata.assert_called_once()

    def test_kinetiqo_to_garmin_links_existing_garmin_with_minute_drift_without_uploading(self):
        t_garmin = datetime(2026, 12, 1, 10, 34, 0, tzinfo=timezone.utc)
        t_strava = datetime(2026, 12, 1, 10, 36, 0, tzinfo=timezone.utc)  # 120s drift; requires outbound relaxed window

        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=True)
        garmin_adapter.unofficial_client = MagicMock()
        garmin_adapter.unofficial_client.get_activity_summary.return_value = {
            "activityId": 25258714671,
            "activityName": "Prague Hiking",
            "activityTypeDTO": {"typeKey": "hiking"},
        }
        garmin_pa = ProviderActivity(
            provider="garmin",
            external_id="25258714671",
            start_date=t_garmin,
            sport="Hike",
            name="Prague Hiking",
            distance=1090.0,
            moving_time=900,
            elapsed_time=920,
        )
        garmin_adapter._from_connect_json.return_value = garmin_pa
        garmin_adapter.find_existing_activities.return_value = [garmin_pa]

        act_3962 = {
            "id": 3962,
            "name": "DBG - metro",
            "sport": "Hike",
            "start_date": t_strava,
            "distance": 1070.0,  # 1.8% GPS/distance variance
            "moving_time": 900,
            "elapsed_time": 900,
        }

        linked_id: dict[str, str] = {}

        def fake_set_link(pid, aid, gid, sync_state="linked"):
            if gid:
                linked_id[str(aid)] = str(gid)

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.upload_missing_activities = True
        settings.directions.kinetiqo_to_garmin.source_only_action = "upload"
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
        repo.acquire_named_lock.return_value = True
        repo.clear_invalid_garmin_duplicate_links.return_value = 0
        repo.list_match_review_queue.return_value = []
        repo.get_activity_stream_window.return_value = []
        repo.get_provider_activity_association.return_value = None
        repo.get_activity_id_by_garmin_id.return_value = None
        repo.set_activity_garmin_link.side_effect = fake_set_link
        repo.list_activities_missing_garmin.return_value = [act_3962]
        repo.list_activities_for_matching.side_effect = lambda pid, **kw: [
            {**act_3962, "garmin_activity_id": linked_id["3962"]}
        ] if "3962" in linked_id else []

        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            sleep_fn=lambda _: None,
        )
        res = coord.run(source="garmin", direction="kinetiqo-to-garmin", dry_run=False)
        k2g_stats = res["directions"]["kinetiqo_to_garmin"]
        self.assertEqual(k2g_stats["uploaded"], 0)
        self.assertEqual(k2g_stats["duplicate_linked"], 1)
        self.assertEqual(k2g_stats["metadata_updated"], 1)
        garmin_adapter.upload_activity.assert_not_called()
        repo.set_activity_garmin_link.assert_called_once_with(1, 3962, "25258714671", sync_state="synced")
        garmin_adapter.update_metadata.assert_called_once_with("25258714671", {"name": "DBG - metro"})

    def test_kinetiqo_to_garmin_relinks_404_deleted_duplicate_id_and_updates_original(self):
        from kinetiqo.garmin.personal_api import GarminApiError

        t_garmin = datetime(2026, 12, 1, 10, 34, 0, tzinfo=timezone.utc)
        t_strava = datetime(2026, 12, 1, 10, 35, 20, tzinfo=timezone.utc)

        garmin_pa = ProviderActivity(
            provider="garmin",
            external_id="25258714671",
            start_date=t_garmin,
            sport="Hike",
            name="Prague Hiking",
            distance=1090.0,
            moving_time=900,
            elapsed_time=920,
        )

        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=True)
        garmin_adapter._from_connect_json.return_value = garmin_pa
        garmin_adapter.find_existing_activities.return_value = [garmin_pa]
        garmin_adapter.unofficial_client = MagicMock()

        def detail_lookup(gid):
            if str(gid) == "25261774275":
                raise GarminApiError("Garmin Connect detail failed (404) for 25261774275.", status_code=404)
            return {
                "activityId": 25258714671,
                "activityName": "Prague Hiking",
                "activityTypeDTO": {"typeKey": "hiking"},
            }

        garmin_adapter.unofficial_client.get_activity_summary.side_effect = detail_lookup

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.upload_missing_activities = True
        settings.directions.kinetiqo_to_garmin.source_only_action = "upload"
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
        repo.acquire_named_lock.return_value = True
        repo.clear_invalid_garmin_duplicate_links.return_value = 0
        repo.list_match_review_queue.return_value = []
        repo.list_activities_missing_garmin.return_value = []
        repo.get_provider_activity_association.return_value = None
        repo.get_activity_id_by_garmin_id.return_value = None
        repo.list_activities_for_matching.return_value = [
            {
                "id": 3962,
                "name": "DBG - metro",
                "sport": "Hike",
                "start_date": t_strava,
                "distance": 1090.0,
                "moving_time": 900,
                "elapsed_time": 900,
                "garmin_activity_id": "25261774275",
            }
        ]

        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            sleep_fn=lambda _: None,
        )
        res = coord.run(source="garmin", direction="kinetiqo-to-garmin", dry_run=False)
        k2g_stats = res["directions"]["kinetiqo_to_garmin"]
        self.assertEqual(k2g_stats["duplicate_linked"], 1)
        self.assertEqual(k2g_stats["metadata_updated"], 1)
        self.assertEqual(res["warnings"], [])
        repo.set_activity_garmin_link.assert_called_once_with(1, 3962, "25258714671", sync_state="synced")
        garmin_adapter.update_metadata.assert_called_once_with("25258714671", {"name": "DBG - metro"})

    def test_kinetiqo_to_garmin_backfills_missing_local_description_from_strava_and_updates_garmin_notes(self):
        t_act = datetime(2026, 11, 28, 11, 44, 0, tzinfo=timezone.utc)
        garmin_pa = ProviderActivity(
            provider="garmin",
            external_id="25250000001",
            start_date=t_act,
            sport="Hike",
            name="Short LIDL shopping",
            description="",
            distance=1720.0,
            moving_time=1976,
            elapsed_time=1976,
        )
        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=True)
        garmin_adapter._from_connect_json.return_value = garmin_pa
        garmin_adapter.unofficial_client = MagicMock()
        garmin_adapter.unofficial_client.get_activity_summary.return_value = {
            "activityId": 25250000001,
            "activityName": "Short LIDL shopping",
            "description": None,
            "activityTypeDTO": {"typeKey": "hiking"},
        }

        strava_client = MagicMock()
        strava_client.get_activity_detail.return_value = {
            "id": 99887766,
            "description": "✨ Kinetiqo: Overcast, around -1°C",
        }
        strava_adapter = MagicMock()
        strava_adapter.client = strava_client

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.upload_missing_activities = False
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
        repo.acquire_named_lock.return_value = True
        repo.clear_invalid_garmin_duplicate_links.return_value = 0
        repo.list_match_review_queue.return_value = []
        repo.list_activities_for_matching.return_value = [
            {
                "id": 4001,
                "name": "Short LIDL shopping",
                "description": None,
                "sport": "Hike",
                "start_date": t_act,
                "distance": 1720.0,
                "moving_time": 1976,
                "elapsed_time": 1976,
                "strava_activity_id": 99887766,
                "garmin_activity_id": "25250000001",
            }
        ]

        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            strava_adapter=strava_adapter,
            sleep_fn=lambda _: None,
        )
        res = coord.run(source="garmin", direction="kinetiqo-to-garmin", dry_run=False)
        k2g_stats = res["directions"]["kinetiqo_to_garmin"]
        self.assertEqual(k2g_stats["metadata_updated"], 1)
        repo.update_activity_description.assert_called_once_with(4001, "✨ Kinetiqo: Overcast, around -1°C")
        garmin_adapter.update_metadata.assert_called_once_with(
            "25250000001",
            {"description": "✨ Kinetiqo: Overcast, around -1°C"},
        )

    def test_kinetiqo_to_garmin_skips_strava_backfill_when_strava_step_disabled_and_streams_metadata_logs(self):
        t_act = datetime(2026, 11, 28, 11, 44, 0, tzinfo=timezone.utc)
        garmin_pa = ProviderActivity(
            provider="garmin",
            external_id="25250000002",
            start_date=t_act,
            sport="Ride",
            name="Old Garmin Name",
            description="",
            distance=20000.0,
            moving_time=3600,
            elapsed_time=3600,
        )
        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=True)
        garmin_adapter._from_connect_json.return_value = garmin_pa
        garmin_adapter.unofficial_client = MagicMock()
        garmin_adapter.unofficial_client.get_activity_summary.return_value = {
            "activityId": 25250000002,
            "activityName": "Old Garmin Name",
            "description": None,
            "activityTypeDTO": {"typeKey": "cycling"},
        }

        strava_client = MagicMock()
        strava_adapter = MagicMock()
        strava_adapter.client = strava_client

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.upload_missing_activities = False
        settings.step_enabled["strava_to_kinetiqo"] = False
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
        repo.acquire_named_lock.return_value = True
        repo.clear_invalid_garmin_duplicate_links.return_value = 0
        repo.list_match_review_queue.return_value = []
        repo.list_activities_for_matching.return_value = [
            {
                "id": 4002,
                "name": "Afternoon Ride",
                "description": None,
                "sport": "Ride",
                "start_date": t_act,
                "distance": 20000.0,
                "moving_time": 3600,
                "elapsed_time": 3600,
                "strava_activity_id": 88776655,
                "garmin_activity_id": "25250000002",
            }
        ]

        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            strava_adapter=strava_adapter,
            sleep_fn=lambda _: None,
        )
        gen = coord.iter_run(source="garmin", direction="kinetiqo-to-garmin", dry_run=False)
        logs: list[str] = []
        try:
            while True:
                logs.append(next(gen))
        except StopIteration as done:
            res = done.value

        strava_client.get_activity_detail.assert_not_called()
        strava_client.get_activity.assert_not_called()
        self.assertEqual(res["directions"]["kinetiqo_to_garmin"]["metadata_updated"], 1)
        self.assertTrue(any("Garmin metadata: checking 1 linked activity(ies)..." in line for line in logs))
        self.assertTrue(any("Garmin metadata [1/1] #4002 (Afternoon Ride) -> updated (name)" in line for line in logs))

    def test_kinetiqo_to_garmin_caches_empty_strava_desc_and_skips_cached_empty_rows(self):
        t_act = datetime(2026, 11, 28, 11, 44, 0, tzinfo=timezone.utc)
        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=True)
        garmin_adapter.unofficial_client = MagicMock()
        garmin_adapter.unofficial_client.get_activity_summary.side_effect = [
            {"activityId": 25250000003, "activityName": "Walk 1", "description": None, "activityTypeDTO": {"typeKey": "walking"}},
            {"activityId": 25250000004, "activityName": "Walk 2", "description": None, "activityTypeDTO": {"typeKey": "walking"}},
        ]
        garmin_adapter._from_connect_json.side_effect = [
            ProviderActivity(provider="garmin", external_id="25250000003", start_date=t_act, sport="Walk", name="Walk 1", description=""),
            ProviderActivity(provider="garmin", external_id="25250000004", start_date=t_act, sport="Walk", name="Walk 2", description=""),
        ]

        strava_client = MagicMock()
        strava_client.get_activity_detail.return_value = {"id": 111222, "description": ""}
        strava_adapter = MagicMock()
        strava_adapter.client = strava_client

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.upload_missing_activities = False
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
        repo.acquire_named_lock.return_value = True
        repo.clear_invalid_garmin_duplicate_links.return_value = 0
        repo.list_match_review_queue.return_value = []
        repo.list_activities_for_matching.return_value = [
            {"id": 4003, "name": "Walk 1", "description": None, "sport": "Walk", "start_date": t_act, "strava_activity_id": 111222, "garmin_activity_id": "25250000003"},
            {"id": 4004, "name": "Walk 2", "description": "", "sport": "Walk", "start_date": t_act, "strava_activity_id": 333444, "garmin_activity_id": "25250000004"},
        ]

        coord = MultiProviderSyncCoordinator(
            MagicMock(),
            repo,
            garmin_adapter=garmin_adapter,
            strava_adapter=strava_adapter,
            sleep_fn=lambda _: None,
        )
        coord.run(source="garmin", direction="kinetiqo-to-garmin", dry_run=False)
        strava_client.get_activity_detail.assert_called_once_with(111222)
        repo.update_activity_description.assert_called_once_with(4003, "")

    def test_sync_service_only_garmin_workflow_never_calls_strava_api(self):
        from kinetiqo.config import Config
        from kinetiqo.sync import SyncService

        t_act = datetime(2026, 11, 28, 11, 44, 0, tzinfo=timezone.utc)
        cfg = Config()
        cfg.strava_client_id = "12345"
        cfg.strava_client_secret = "secret"
        cfg.strava_refresh_token = "refresh"

        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.upload_missing_activities = False
        settings.sync_order = [
            "strava_to_kinetiqo",
            "add_weather_info",
            "run_agent",
            "update_strava_description",
            "kinetiqo_to_garmin",
        ]
        settings.step_enabled = {
            "garmin_to_kinetiqo": False,
            "strava_to_kinetiqo": False,
            "add_weather_info": False,
            "run_agent": False,
            "update_strava_description": False,
            "kinetiqo_to_garmin": True,
        }

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        repo.get_sync_settings.return_value = settings
        repo.get_synced_strava_id_map.return_value = {}
        repo.get_active_provider_account.return_value = {"id": 9, "provider": "garmin", "status": "connected"}
        repo.acquire_sync_lease.return_value = True
        repo.renew_sync_lease.return_value = True
        repo.acquire_named_lock.return_value = True
        repo.clear_invalid_garmin_duplicate_links.return_value = 0
        repo.list_match_review_queue.return_value = []
        repo.list_activities_for_matching.return_value = [
            {
                "id": 4010,
                "name": "Commute",
                "description": None,
                "sport": "Ride",
                "start_date": t_act,
                "strava_activity_id": 555666,
                "garmin_activity_id": "25250000010",
            }
        ]
        repo.update_statistics.return_value = {"engine": "postgresql", "elapsed_ms": 1.0}

        garmin_adapter = MagicMock()
        garmin_adapter.capabilities = MagicMock(can_upload_fit=True, can_update_metadata=True)
        garmin_adapter.unofficial_client = MagicMock()
        garmin_adapter.unofficial_client.get_activity_summary.return_value = {
            "activityId": 25250000010,
            "activityName": "Old Name",
            "description": None,
            "activityTypeDTO": {"typeKey": "cycling"},
        }
        garmin_adapter._from_connect_json.return_value = ProviderActivity(
            provider="garmin",
            external_id="25250000010",
            start_date=t_act,
            sport="Ride",
            name="Old Name",
            description="",
        )

        with (
            patch("kinetiqo.sync.create_repository", return_value=repo),
            patch("kinetiqo.sync.StravaClient") as mock_strava_cls,
            patch("kinetiqo.multi_sync.MultiProviderSyncCoordinator._resolve_garmin_adapter", return_value=garmin_adapter),
        ):
            svc = SyncService(cfg)
            events = list(svc.sync(full_sync=True, limit_days=63))

        mock_strava_cls.return_value.get_activities.assert_not_called()
        mock_strava_cls.return_value.get_activity_detail.assert_not_called()
        mock_strava_cls.return_value.get_athlete.assert_not_called()
        self.assertTrue(any("Garmin metadata: checking 1 linked activity(ies)..." in ev for ev in events))
        self.assertTrue(any("Garmin metadata [1/1] #4010 (Commute) -&gt; updated (name)" in ev for ev in events))

    def test_strava_sync_links_existing_garmin_activity_without_duplicate(self):
        from kinetiqo.sync import SyncService

        t_act = datetime(2026, 12, 3, 18, 0, 0, tzinfo=timezone.utc)
        cfg = MagicMock(
            strava_client_id="cid",
            strava_client_secret="csec",
            strava_refresh_token="rtok",
            database_type="postgresql",
            visual_crossing_api_key="",
        )
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = False
        settings.sync_order = ["garmin_to_kinetiqo", "strava_to_kinetiqo"]
        settings.step_enabled = {"garmin_to_kinetiqo": False, "strava_to_kinetiqo": True}

        garmin_row = {
            "id": 3979,
            "profile_id": 1,
            "garmin_activity_id": "25282829708",
            "strava_activity_id": None,
            "garmin_sync_state": "synced",
            "name": "VO2max #garmin",
            "description": None,
            "sport": "VirtualRide",
            "start_date": t_act.isoformat(),
            "distance": 32150.0,
            "moving_time": 2631,
            "elapsed_time": 2631,
            "total_elevation_gain": 1.0,
            "average_speed": 12.22,
            "average_heartrate": 158,
        }
        existing_garmin_streams = [
            {"ts": t_act.isoformat(), "lat": None, "lng": None, "altitude": 100.0,
             "heartrate": 158, "cadence": 90, "speed": 12.2, "distance": 0.0,
             "watts": 250.0, "temp": 21.0, "grade_smooth": 0.0, "moving": True}
        ]

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.get_synced_strava_id_map.return_value = {}
        repo.get_active_provider_account.return_value = None
        repo.acquire_sync_lease.return_value = True
        repo.renew_sync_lease.return_value = True
        repo.list_activities_for_matching.return_value = [dict(garmin_row)]
        repo.get_activity_stream_window.return_value = list(existing_garmin_streams)
        repo.write_activity.return_value = 3979
        repo.update_statistics.return_value = {"engine": "postgresql", "elapsed_ms": 1.0}

        strava_act = {
            "id": 21219292503,
            "name": "MyWhoosh - Stepping up #tempo",
            "sport_type": "Ride",
            "start_date": "2026-12-03T18:00:00Z",
            "distance": 32150.0,
            "moving_time": 2631,
            "elapsed_time": 2631,
            "total_elevation_gain": 0.0,
            "average_speed": 12.22,
            "average_heartrate": 158,
            "suffer_score": 116,
            "athlete": {"id": 711108},
        }
        strava_streams = {
            "time": {"data": [0]},
            "watts": {"data": [248.0]},
            "heartrate": {"data": [158]},
        }

        with (
            patch("kinetiqo.sync.create_repository", return_value=repo),
            patch("kinetiqo.sync.StravaClient") as mock_strava_cls,
            patch("kinetiqo.sync.load_verified_trophies", return_value={}),
            patch("kinetiqo.sync.save_verified_trophies"),
        ):
            sc = mock_strava_cls.return_value
            sc.get_activities.return_value = iter([[strava_act]])
            sc.get_streams.return_value = strava_streams
            sc.get_athlete.return_value = {"id": 711108}
            sc.get_athlete_koms.return_value = []

            svc = SyncService(cfg)
            events = list(svc.sync(full_sync=True))

        # Must update existing Garmin row #3979 rather than inserting a duplicate row
        repo.write_activity.assert_called_once()
        written_payload = repo.write_activity.call_args[0][0]
        self.assertEqual(written_payload["internal_id"], 3979)
        self.assertTrue(written_payload["is_internal_id"])
        self.assertEqual(written_payload["garmin_activity_id"], "25282829708")
        self.assertEqual(written_payload["strava_activity_id"], 21219292503)
        # Default strava_to_kinetiqo policy keeps Garmin's sport (VirtualRide) while taking Strava's name and suffer_score
        self.assertEqual(written_payload["name"], "MyWhoosh - Stepping up #tempo")
        self.assertEqual(written_payload["sport_type"], "VirtualRide")
        self.assertEqual(written_payload["suffer_score"], 116)
        # Default kinetiqo_to_garmin policy pushes Strava's name back to Garmin without overwriting Garmin's Indoor Cycling sport
        k2g_patch = build_garmin_metadata_patch(
            local_source=written_payload,
            remote_garmin_target={
                "name": "VO2max #garmin",
                "description": None,
                "sport": "VirtualRide",
            },
            direction_settings=settings.directions.kinetiqo_to_garmin,
        )
        self.assertEqual(k2g_patch, {"name": "MyWhoosh - Stepping up #tempo"})
        # Even if Garmin target temporarily reported Ride, default k2g sport=target must not push sport back
        k2g_patch_diff_sport = build_garmin_metadata_patch(
            local_source={**written_payload, "sport": "Ride", "sport_type": "Ride"},
            remote_garmin_target={
                "name": "VO2max #garmin",
                "description": None,
                "sport": "VirtualRide",
            },
            direction_settings=settings.directions.kinetiqo_to_garmin,
        )
        self.assertEqual(k2g_patch_diff_sport, {"name": "MyWhoosh - Stepping up #tempo"})
        # Existing Garmin FIT streams had all channels populated, so Strava import_if_missing does not rewrite them
        repo.write_activity_streams.assert_not_called()
        repo.upsert_provider_activity_association.assert_called_once_with(
            profile_id=1,
            provider_account_id=0,
            provider="strava",
            external_activity_id="21219292503",
            activity_id=3979,
            sync_status="synced",
        )
        self.assertTrue(any("[linked to #3979]" in ev for ev in events))


class TestGarminSufferScoreCalculation(unittest.TestCase):
    def test_compute_garmin_suffer_score_banister_trimp_and_fallback(self):
        from kinetiqo.analytics.suffer_score import (
            compute_garmin_suffer_score,
            resolve_athlete_max_hr,
        )

        # ~44 min at ~158 bpm with HRmax 186 / HRrest 50 gives Banister TRIMP around ~102
        streams = [
            {"ts": datetime(2026, 12, 3, 18, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=i), "heartrate": 158}
            for i in range(2631)
        ]
        max_hr = resolve_athlete_max_hr([{"max_heartrate": 186}], activity_max_hr=175)
        self.assertEqual(max_hr, 186.0)

        stream_score = compute_garmin_suffer_score(streams=streams, max_heartrate=max_hr)
        self.assertIsNotNone(stream_score)
        self.assertGreaterEqual(stream_score, 95)
        self.assertLessEqual(stream_score, 115)

        # Summary fallback matches when HR stream is unavailable
        summary_score = compute_garmin_suffer_score(
            streams=[],
            average_heartrate=158,
            moving_time=2631,
            max_heartrate=max_hr,
        )
        self.assertEqual(summary_score, stream_score)

        # Without valid HR data, returns None
        self.assertIsNone(compute_garmin_suffer_score(streams=[{"watts": 250}], moving_time=1800))

    def test_easy_ride_does_not_overstate_max_hr_without_reliable_history(self):
        from kinetiqo.analytics.suffer_score import resolve_athlete_max_hr

        self.assertEqual(resolve_athlete_max_hr([{"max_heartrate": 142}], activity_max_hr=138), 190.0)
        self.assertEqual(resolve_athlete_max_hr([], activity_max_hr=196), 196.0)

    def test_garmin_computes_suffer_score_once_on_first_sync_and_strava_overrides(self):
        start = datetime(2026, 12, 3, 18, 0, 0, tzinfo=timezone.utc)
        garmin_pa = ProviderActivity(
            provider="garmin",
            external_id="25282829708",
            start_date=start,
            sport="VirtualRide",
            name="VO2max #garmin",
            distance=32150.0,
            moving_time=2631,
            elapsed_time=2631,
            average_heartrate=158.0,
            max_heartrate=175.0,
            has_heartrate=True,
        )
        garmin_streams = [
            {"ts": start + timedelta(seconds=i), "heartrate": 158, "watts": 250.0}
            for i in range(2631)
        ]

        stored_rows: list[dict] = []

        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        repo.list_activities_for_matching.side_effect = lambda pid, **kw: [dict(r) for r in stored_rows]

        def _write_act(payload: dict) -> int:
            if not stored_rows:
                saved = dict(payload)
                saved["id"] = 3979
                stored_rows.append(saved)
                return 3979
            for key, val in payload.items():
                if key == "suffer_score" and val is None:
                    continue
                stored_rows[0][key] = val
            return 3979

        repo.write_activity.side_effect = _write_act
        repo.get_activity_stream_window.return_value = []

        garmin_adapter = MagicMock()
        garmin_adapter.list_activities.return_value = [garmin_pa]
        garmin_adapter.fetch_activity.return_value = NormalizedActivity(
            summary=garmin_pa,
            streams=garmin_streams,
        )

        settings = default_sync_settings()
        settings.providers.garmin.enabled = True
        coord = MultiProviderSyncCoordinator(config=MagicMock(), repo=repo, garmin_adapter=garmin_adapter)

        # 1st Garmin sync: activity is new -> computes Garmin suffer_score once
        list(
            coord._ingest_provider(
                adapter=garmin_adapter,
                provider="garmin",
                direction_settings=settings.directions.garmin_to_kinetiqo,
                settings=settings,
                profile_id=1,
                after_epoch=None,
                before_epoch=None,
                dry_run=False,
                pace_seconds=0.0,
            )
        )
        first_computed = stored_rows[0].get("suffer_score")
        self.assertIsInstance(first_computed, int)
        self.assertGreater(first_computed, 0)

        # Simulate custom stored value to verify 2nd Garmin sync does NOT recompute it
        stored_rows[0]["suffer_score"] = first_computed + 5
        with patch("kinetiqo.multi_sync.compute_garmin_suffer_score") as mock_calc:
            list(
                coord._ingest_provider(
                    adapter=garmin_adapter,
                    provider="garmin",
                    direction_settings=settings.directions.garmin_to_kinetiqo,
                    settings=settings,
                    profile_id=1,
                    after_epoch=None,
                    before_epoch=None,
                    dry_run=False,
                    pace_seconds=0.0,
                )
            )
        mock_calc.assert_not_called()
        self.assertEqual(stored_rows[0]["suffer_score"], first_computed + 5)

        # 3rd step: Strava syncs the same activity with official Strava suffer_score=116 -> overrides Garmin value
        strava_pa = ProviderActivity(
            provider="strava",
            external_id="21219292503",
            start_date=start,
            sport="Ride",
            name="MyWhoosh - Stepping up #tempo",
            distance=32150.0,
            moving_time=2631,
            elapsed_time=2631,
            average_heartrate=158.0,
            suffer_score=116,
            has_heartrate=True,
        )
        strava_adapter = MagicMock()
        strava_adapter.list_activities.return_value = [strava_pa]
        strava_adapter.fetch_activity.return_value = NormalizedActivity(summary=strava_pa, streams=[])

        list(
            coord._ingest_provider(
                adapter=strava_adapter,
                provider="strava",
                direction_settings=settings.directions.strava_to_kinetiqo,
                settings=settings,
                profile_id=1,
                after_epoch=None,
                before_epoch=None,
                dry_run=False,
                pace_seconds=0.0,
            )
        )
        self.assertEqual(stored_rows[0]["suffer_score"], 116)

        # 4th step: subsequent Garmin sync preserves Strava's 116
        list(
            coord._ingest_provider(
                adapter=garmin_adapter,
                provider="garmin",
                direction_settings=settings.directions.garmin_to_kinetiqo,
                settings=settings,
                profile_id=1,
                after_epoch=None,
                before_epoch=None,
                dry_run=False,
                pace_seconds=0.0,
            )
        )
        self.assertEqual(stored_rows[0]["suffer_score"], 116)


if __name__ == "__main__":
    unittest.main()
