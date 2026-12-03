"""Unit tests for Sync Options web UI/API, CLI subcommands, GARMINTOKENS bridge, and AI source routing."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from kinetiqo.chat.garmin_mcp_client import (
    execute_garmin_mcp_tool,
    list_garmin_mcp_tools,
)
from kinetiqo.chat.tools import execute_chat_tool, get_chat_tools, resolve_ai_data_source
from kinetiqo.cli import cli, validate_config
from kinetiqo.config import Config
from kinetiqo.garmin.crypto import encrypt_garmin_secret
from kinetiqo.garmin.mcp_bridge import (
    materialize_garmintokens,
    wipe_garmintokens_dir,
    writeback_refreshed_garmintokens,
)
from kinetiqo.garmin.unofficial_connect import GarminAuthResult
from kinetiqo.sync import SyncService
from kinetiqo.sync_settings import (
    ALL_SYNC_STEPS,
    STRAVA_RISK_POLICY_VERSION,
    default_sync_settings,
    parse_sync_settings,
    serialize_sync_settings,
)
from kinetiqo.web.app import app


class TestSyncOptionsWebAndApi(unittest.TestCase):
    """Test /sync-options page, settings validation, provider auth endpoints, and review APIs."""

    def setUp(self):
        app.config["TESTING"] = True
        app.config["LOGIN_DISABLED"] = True
        self._csrf = app.config.get("WTF_CSRF_ENABLED", True)
        app.config["WTF_CSRF_ENABLED"] = False
        self.client = app.test_client()

    def tearDown(self):
        app.config["WTF_CSRF_ENABLED"] = self._csrf

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    def test_sync_options_page_and_validation(self, mock_get_db, mock_get_user):
        mock_get_user.return_value = MagicMock(is_authenticated=True)
        mock_repo = MagicMock()
        mock_repo.get_profile.return_value = {
            "id": 1,
            "strava_sync_acknowledged_version": None,
        }
        mock_repo.get_sync_settings.return_value = serialize_sync_settings(default_sync_settings(strava_enabled=False))
        mock_repo.get_active_provider_account.return_value = None
        mock_get_db.return_value = mock_repo

        page = self.client.get("/sync-options")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Sync Options", page.data)
        self.assertIn(b"icons/garmin.svg", page.data)
        self.assertIn(b"icons/strava.svg", page.data)
        self.assertIn(b"kinetiqo-loading-32x32.webp", page.data)
        self.assertIn(b"garmin-token-status-box", page.data)
        self.assertIn(b'role="tooltip"', page.data)
        self.assertIn(b"garmin-password-saved-badge", page.data)
        self.assertIn(b'value="source_except_name"', page.data)
        self.assertIn(b'value="name_only"', page.data)
        self.assertIn(b'value="source_except_sport"', page.data)
        self.assertIn(b"encodeMetadataRulePreset", page.data)
        self.assertIn(b"applyMetadataRulePreset", page.data)

        api_get = self.client.get("/api/sync-options")
        self.assertEqual(api_get.status_code, 200)
        self.assertIn("settings", api_get.get_json())

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    def test_sync_options_exposes_garmin_token_validity_without_secrets(self, mock_get_db, mock_get_user):
        import time

        mock_get_user.return_value = MagicMock(is_authenticated=True)
        mock_repo = MagicMock()
        mock_repo.get_profile.return_value = {"id": 1}
        mock_repo.get_sync_settings.return_value = serialize_sync_settings(default_sync_settings(strava_enabled=False))

        exp_ts = int(time.time()) + 7200
        with patch.dict(os.environ, {"GARMIN_CREDENTIALS_KEY": "test-key-material"}):
            tok_enc = encrypt_garmin_secret(
                json.dumps({
                    "oauth1_token": {"oauth_token": "sec-o1", "mfa_expiration_timestamp": "2027-01-01 00:00:00.000000"},
                    "oauth2_token": {"access_token": "sec-bearer", "expires_at": exp_ts},
                }),
                "test-key-material",
                profile_id=1,
                account_id="primary",
            )
            mock_repo.get_active_provider_account.return_value = {
                "id": 7,
                "external_account_id": "2952861",
                "display_name": "Jarda",
                "personal_api_region": "com",
                "status": "connected",
                "oauth_tokens_enc": tok_enc,
            }
            mock_get_db.return_value = mock_repo
            res = self.client.get("/api/sync-options")

        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        raw_text = json.dumps(body)
        self.assertNotIn("sec-o1", raw_text)
        self.assertNotIn("sec-bearer", raw_text)
        ts = body["garmin_account"]["token_status"]
        self.assertTrue(ts["oauth1_present"])
        self.assertTrue(ts["oauth2_present"])
        self.assertIsNotNone(ts["oauth2_expires_at"])
        self.assertGreater(ts["oauth2_expires_in_seconds"], 7000)
        self.assertIn("2027-01-01", ts["mfa_expires_at"])
        self.assertFalse(body["garmin_account"]["has_password"])
        self.assertFalse(body["garmin_account"]["has_personal_access_token"])
        self.assertFalse(body["garmin_account"]["has_personal_refresh_token"])

        # Enabling Strava without acknowledgement returns 422
        draft = default_sync_settings(strava_enabled=True).model_dump(mode="json")
        res_unack = self.client.put("/api/sync-options", json={"settings": draft, "acknowledge_strava_terms": False})
        self.assertEqual(res_unack.status_code, 422)

        # Enabling Strava WITH acknowledgement succeeds and records ack version
        res_ok = self.client.put("/api/sync-options", json={"settings": draft, "acknowledge_strava_terms": True})
        self.assertEqual(res_ok.status_code, 200)
        mock_repo.record_strava_sync_acknowledgement.assert_called_once_with(1, STRAVA_RISK_POLICY_VERSION)
        mock_repo.save_sync_settings.assert_called_once()

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    def test_sync_options_get_with_concrete_repository_method(self, mock_get_db, mock_get_user):
        from kinetiqo.db.postgresql import PostgresqlRepository

        mock_get_user.return_value = MagicMock(is_authenticated=True)
        repo = object.__new__(PostgresqlRepository)
        repo.db_type = "postgresql"
        repo.get_profile = lambda: {"id": 1, "sync_settings_json": None, "strava_athlete_id": None}
        repo.get_active_provider_account = lambda profile_id, provider: None

        mock_get_db.return_value = repo
        res = self.client.get("/api/sync-options")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["settings"]["ai_data_source"], "garmin_mcp")

        repo._ensure_connected = lambda: None
        mock_cur = MagicMock()
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        repo.conn = mock_conn

        put_payload = default_sync_settings(strava_enabled=False).model_dump(mode="json")
        put_res = self.client.put("/api/sync-options", json={"settings": put_payload})
        self.assertEqual(put_res.status_code, 200)
        self.assertIn("sync_settings_json", mock_cur.execute.call_args[0][0])

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    @patch("kinetiqo.garmin.unofficial_connect.GarminUnofficialClient")
    def test_garmin_connect_login_mfa_and_account_switch_confirm(self, mock_client_cls, mock_get_db, mock_get_user):
        mock_get_user.return_value = MagicMock(is_authenticated=True)
        mock_repo = MagicMock()
        mock_repo.get_profile.return_value = {"id": 1}
        mock_repo.get_active_provider_account.return_value = {"id": 10, "external_user_id": "old-user"}
        mock_get_db.return_value = mock_repo

        # MFA challenge returns HTTP 202
        mock_client = mock_client_cls.return_value
        mock_client.login.return_value = GarminAuthResult(authenticated=False, requires_mfa=True, mfa_state={"csrf": "c"})
        with patch.dict(os.environ, {"GARMIN_CREDENTIALS_KEY": "test-key-material"}):
            r_mfa = self.client.post("/api/providers/garmin/connect/login", json={"email": "a@b.c", "password": "pw"})
            self.assertEqual(r_mfa.status_code, 202)
            self.assertTrue(r_mfa.get_json()["requires_mfa"])

            # Account switch without confirm returns 409
            mock_client.login.return_value = GarminAuthResult(
                authenticated=True,
                tokens={"oauth1_token": {"oauth_token": "x"}, "oauth2_token": {"access_token": "y"}},
                user_id="new-user",
            )
            r_409 = self.client.post("/api/providers/garmin/connect/login", json={"email": "a@b.c", "password": "pw"})
            self.assertEqual(r_409.status_code, 409)

            # Confirm archives previous account and saves encrypted secrets
            r_200 = self.client.post(
                "/api/providers/garmin/connect/login",
                json={"email": "a@b.c", "password": "pw", "confirm_account_switch": True},
            )
            self.assertEqual(r_200.status_code, 200)
            mock_repo.archive_provider_account.assert_called_once_with(1, 10)
            mock_repo.upsert_provider_account.assert_called_once()

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    @patch("kinetiqo.garmin.unofficial_connect.GarminUnofficialClient")
    def test_garmin_mfa_persists_through_concrete_upsert_provider_account(self, mock_client_cls, mock_get_db, mock_get_user):
        from kinetiqo.db.postgresql import PostgresqlRepository

        mock_get_user.return_value = MagicMock(is_authenticated=True)
        repo = object.__new__(PostgresqlRepository)
        repo.db_type = "postgresql"
        repo._ensure_connected = lambda: None
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = (42,)
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        repo.conn = mock_conn
        repo.get_profile = lambda: {"id": 1}
        repo.get_active_provider_account = lambda pid, prov: None
        mock_get_db.return_value = repo

        mock_client = mock_client_cls.return_value
        mock_client.submit_mfa.return_value = GarminAuthResult(
            authenticated=True,
            tokens={"oauth1_token": {"oauth_token": "x"}, "oauth2_token": {"access_token": "y"}},
            user_id="garmin-42",
            display_name="Jarda",
        )
        with patch.dict(os.environ, {"GARMIN_CREDENTIALS_KEY": "test-key-material"}):
            res = self.client.post(
                "/api/providers/garmin/connect/mfa",
                json={"mfa_code": "123456", "mfa_state": {"domain": "garmin.com", "csrf": "c"}},
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["user_id"], "garmin-42")
        sql_executed = mock_cur.execute.call_args[0][0]
        self.assertIn("provider_accounts", sql_executed)

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    def test_match_review_and_failed_uploads_endpoints(self, mock_get_db, mock_get_user):
        mock_get_user.return_value = MagicMock(is_authenticated=True)
        mock_repo = MagicMock()
        mock_repo.get_profile.return_value = {"id": 1}
        mock_repo.list_match_review_queue.return_value = [{"id": 5, "incoming_provider": "garmin", "incoming_external_id": "g1"}]
        mock_repo.list_failed_garmin_uploads.return_value = [{"activity_id": 88, "retry_count": 3}]
        mock_get_db.return_value = mock_repo

        r1 = self.client.get("/api/sync/match-review")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(len(r1.get_json()["items"]), 1)

        r2 = self.client.post("/api/sync/match-review/5/resolve", json={"action": "reject"})
        self.assertEqual(r2.status_code, 200)
        mock_repo.resolve_match_review_item.assert_called_once_with(5, 1, "rejected", None)

        r3 = self.client.post("/api/sync/failed-uploads/88/retry", json={})
        self.assertEqual(r3.status_code, 200)
        mock_repo.upsert_provider_activity_association.assert_called_once()

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    def test_clear_personal_api_and_stop_sync_job_endpoints(self, mock_get_db, mock_get_user):
        mock_get_user.return_value = MagicMock(is_authenticated=True, id="admin")
        mock_repo = MagicMock()
        mock_repo.get_profile.return_value = {"id": 1}
        mock_repo.request_sync_job_cancel.side_effect = [True, False]
        mock_repo.get_sync_job.return_value = {
            "job_id": "job-9",
            "owner_id": "admin",
            "status": "running",
            "cancel_requested": True,
        }
        mock_get_db.return_value = mock_repo

        del_res = self.client.delete("/api/providers/garmin/personal-api")
        self.assertEqual(del_res.status_code, 200)
        mock_repo.disconnect_provider_account.assert_called_once_with(1, "garmin", mode="personal_api")

        stop_res1 = self.client.post("/api/sync/stop/job-9", json={})
        self.assertEqual(stop_res1.status_code, 204)
        # Repeat click on already-cancelling running job still returns 204
        stop_res2 = self.client.post("/api/sync/stop/job-9", json={})
        self.assertEqual(stop_res2.status_code, 204)

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    def test_sync_options_header_toggles_and_sync_pages_show_direction_icons(self, mock_get_db, mock_get_user):
        mock_get_user.return_value = MagicMock(is_authenticated=True)
        settings = default_sync_settings(strava_enabled=True)
        settings.providers.garmin.enabled = True
        settings.providers.garmin.unofficial_connect_enabled = True
        settings.providers.garmin.upload_missing_activities = True

        mock_repo = MagicMock()
        mock_repo.get_profile.return_value = {"id": 1, "enable_weather_data": False}
        mock_repo.get_sync_settings.return_value = settings
        mock_repo.get_active_provider_account.return_value = {
            "id": 9,
            "status": "connected",
            "display_name": "jarda_lhotak",
            "domain": "garmin.com",
        }
        mock_get_db.return_value = mock_repo

        # 1. Sync Options page has header enable/disable checkboxes and pills on both cards
        opt_page = self.client.get("/sync-options")
        self.assertEqual(opt_page.status_code, 200)
        opt_html = opt_page.get_data(as_text=True)
        self.assertIn('id="garmin-enabled"', opt_html)
        self.assertIn('id="garmin-enabled-pill"', opt_html)
        self.assertIn('id="strava-enabled"', opt_html)
        self.assertIn('id="strava-enabled-pill"', opt_html)
        self.assertIn("updateProviderCardVisualState", opt_html)
        self.assertIn('id="sync-order-active-list"', opt_html)
        self.assertIn('id="sync-order-available-list"', opt_html)
        self.assertIn("sync-order-move-up", opt_html)
        self.assertIn("sync-order-move-down", opt_html)
        self.assertIn("add_weather_info", opt_html)
        self.assertIn("run_agent", opt_html)
        self.assertIn("update_strava_description", opt_html)
        self.assertIn('data-step-option="add_weather_info.skip_on_full_sync"', opt_html)
        self.assertIn('data-step-option="add_weather_info.resync_weather"', opt_html)
        self.assertIn('data-step-option="run_agent.retrigger_ai_agents"', opt_html)
        self.assertIn("visual_crossing_logo.png", opt_html)
        self.assertIn("cursor-move", opt_html)
        self.assertIn("item.last_error", opt_html)
        self.assertIn("sortable-1.15.7.min.js", opt_html)
        self.assertIn("sync_workflow.js", opt_html)
        self.assertNotIn('content: "NEW"', opt_html)
        self.assertIn('id="btn-sync-profile"', opt_html)
        self.assertIn('bg-white/20', opt_html)
        self.assertIn('Reconnect with Strava', opt_html)
        self.assertIn('id="athlete-profile-summary"', opt_html)
        self.assertIn('Edit profile and FTP', opt_html)
        self.assertIn('/api/profile/sync', opt_html)

        # 2. Fast Sync & Full Sync display two-column layout: read-only Sync Order on left, controls on right
        settings.sync_order = ["strava_to_kinetiqo", "add_weather_info", "kinetiqo_to_garmin", "garmin_to_kinetiqo"]
        mock_repo.get_profile.return_value = {
            "id": 1,
            "enable_weather_data": False,
            "strava_agents_config": '{"enabled":true,"agents":[{"name":"coach","prompt":"Review"}]}',
        }
        with patch("kinetiqo.web.app.config") as mock_cfg:
            mock_cfg.strava_client_id = "cid"
            mock_cfg.strava_client_secret = "csec"
            mock_cfg.strava_refresh_token = "rtok"
            mock_cfg.visual_crossing_api_key = ""  # Weather API key removed -> add_weather_info auto-moves to inactive
            for path in ("/fastsync", "/fullsync"):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200)
                html = resp.get_data(as_text=True)
                self.assertIn("sync-page-grid", html)
                self.assertIn('id="sync-status-panel"', html)
                self.assertIn('id="sync-directions-summary"', html)
                self.assertIn('id="sync-flow-active-list"', html)
                self.assertIn("sync-order-flow-list", html)
                self.assertIn("sync_workflow.js", html)
                self.assertIn('id="sync-controls-panel"', html)
                self.assertNotIn(">Sync Order<", html)
                self.assertNotIn("Garmin:", html)
                self.assertNotIn("jarda_lhotak", html)
                self.assertIn("syncRunningStateFromDom", html)
                self.assertIn("htmx:sseClose", html)
                self.assertIn("sync-lever-input", html)
                self.assertIn('data-step-toggle="strava_to_kinetiqo"', html)
                self.assertIn('data-step-duration="strava_to_kinetiqo"', html)
                self.assertNotIn("sync-step-options mt-3 pt-3 border-t", html)
                self.assertIn("icons/garmin.svg", html)
                self.assertIn("icons/strava.svg", html)
                self.assertIn("img/kinetiqo_logo.png", html)
                self.assertIn("Downloads activities &amp; streams into Kinetiqo", html)
                pos_s2k = html.index('data-direction="strava_to_kinetiqo"')
                pos_k2g = html.index('data-direction="kinetiqo_to_garmin"')
                pos_g2k = html.index('data-direction="garmin_to_kinetiqo"')
                self.assertLess(pos_s2k, pos_k2g)
                self.assertLess(pos_k2g, pos_g2k)
                # Deactivated weather & omitted run_agent appear in inactive list
                self.assertIn('data-inactive-direction="add_weather_info"', html)
                self.assertIn('data-inactive-direction="run_agent"', html)

            # When Weather API key is configured, active add_weather_info card displays Visual Crossing logo
            mock_cfg.visual_crossing_api_key = "vckey"
            weather_resp = self.client.get("/fastsync")
            self.assertEqual(weather_resp.status_code, 200)
            weather_html = weather_resp.get_data(as_text=True)
            self.assertIn('data-direction="add_weather_info"', weather_html)
            self.assertIn("img/visual_crossing_logo.png", weather_html)

            full_resp = self.client.get("/fullsync")
            self.assertEqual(full_resp.status_code, 200)
            full_html = full_resp.get_data(as_text=True)
            self.assertIn('<option value="7">Last 7 days</option>', full_html)
            self.assertIn('<option value="14">Last 14 days</option>', full_html)

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    def test_sync_options_api_persists_and_validates_sync_order(self, mock_get_db, mock_get_user):
        mock_get_user.return_value = MagicMock(is_authenticated=True)
        mock_repo = MagicMock()
        mock_repo.get_profile.return_value = {"id": 1, "strava_sync_acknowledged_version": None}
        mock_repo.get_sync_settings.return_value = serialize_sync_settings(default_sync_settings(strava_enabled=False))
        mock_repo.get_active_provider_account.return_value = None
        mock_get_db.return_value = mock_repo

        draft = default_sync_settings(strava_enabled=False).model_dump(mode="json")
        draft["sync_order"] = ["kinetiqo_to_garmin", "add_weather_info", "garmin_to_kinetiqo"]
        ok_res = self.client.put("/api/sync-options", json={"settings": draft})
        self.assertEqual(ok_res.status_code, 200)
        saved_json = mock_repo.save_sync_settings.call_args[0][1]
        self.assertIn('"sync_order":["kinetiqo_to_garmin","add_weather_info","garmin_to_kinetiqo"]', saved_json)

        # Quick order endpoint persists sync_order directly to DB
        order_res = self.client.put(
            "/api/sync-options/order",
            json={"sync_order": ["garmin_to_kinetiqo", "run_agent"]},
        )
        self.assertEqual(order_res.status_code, 200)
        saved_order_json = mock_repo.save_sync_settings.call_args[0][1]
        self.assertIn('"sync_order":["garmin_to_kinetiqo","run_agent"]', saved_order_json)

        bad_res = self.client.put(
            "/api/sync-options/order",
            json={"sync_order": ["kinetiqo_to_garmin", "kinetiqo_to_garmin"]},
        )
        self.assertEqual(bad_res.status_code, 422)

    @patch("flask_login.utils._get_user")
    @patch("kinetiqo.web.app.get_db")
    def test_step_options_api_persists_and_locks_during_active_sync(self, mock_get_db, mock_get_user):
        mock_get_user.return_value = MagicMock(is_authenticated=True, id="admin")
        mock_repo = MagicMock()
        mock_repo.get_profile.return_value = {"id": 1, "strava_sync_acknowledged_version": None}
        mock_repo.get_sync_settings.return_value = serialize_sync_settings(default_sync_settings(strava_enabled=False))
        mock_repo.get_active_provider_account.return_value = None
        mock_repo.has_active_sync_job.return_value = False
        mock_get_db.return_value = mock_repo

        res = self.client.put(
            "/api/sync-options/step-options",
            json={
                "add_weather_info": {"skip_on_full_sync": False, "resync_weather": True},
                "run_agent": {"retrigger_ai_agents": True},
                "step_enabled": {"run_agent": False},
            },
        )
        self.assertEqual(res.status_code, 200)
        saved_json = mock_repo.save_sync_settings.call_args[0][1]
        self.assertIn('"skip_on_full_sync":false', saved_json)
        self.assertIn('"resync_weather":true', saved_json)
        self.assertIn('"retrigger_ai_agents":true', saved_json)
        self.assertIn('"run_agent":false', saved_json)

        # Locked while a sync job is actively running
        mock_repo.has_active_sync_job.return_value = True
        locked_res = self.client.put(
            "/api/sync-options/step-options",
            json={"run_agent": {"retrigger_ai_agents": False}},
        )
        self.assertEqual(locked_res.status_code, 409)


class TestCliAndAiSourceRouting(unittest.TestCase):
    """Test Strava-optional config, new CLI commands, GARMINTOKENS bridge, and strict AI routing."""

    def test_validate_config_allows_missing_strava(self):
        cfg = Config()
        cfg.database_type = "postgresql"
        cfg.postgresql_host = "localhost"
        cfg.postgresql_port = 5432
        cfg.postgresql_database = "kinetiqo"
        cfg.postgresql_user = "kinetiqo"
        cfg.postgresql_password = "secret"
        cfg.strava_client_id = ""
        cfg.strava_client_secret = ""
        cfg.strava_refresh_token = ""
        validate_config(cfg)  # Does not sys.exit(1)

    @patch("kinetiqo.cli.validate_config")
    @patch("kinetiqo.cli.create_repository")
    def test_cli_migrate_and_scheduler_once(self, mock_create_repo, _mock_val):
        mock_repo = MagicMock()
        mock_create_repo.return_value = mock_repo
        runner = CliRunner()

        res_mig = runner.invoke(cli, ["migrate"], catch_exceptions=False)
        self.assertEqual(res_mig.exit_code, 0)
        mock_repo.initialize_schema.assert_called_once()

        with patch("kinetiqo.scheduler.SyncScheduler.evaluate_once", return_value=["garmin"]):
            res_sch = runner.invoke(cli, ["scheduler", "--once"], catch_exceptions=False)
            self.assertEqual(res_sch.exit_code, 0)
            self.assertIn("garmin", res_sch.output)

    def test_garmintokens_bridge_materialize_writeback_and_wipe(self):
        key = "bridge-secret-key"
        tokens = {"oauth1_token": {"oauth_token": "o1"}, "oauth2_token": {"access_token": "o2"}}
        enc = encrypt_garmin_secret(json.dumps(tokens), key, profile_id=1, account_id=3)
        repo = MagicMock()
        repo.get_active_provider_account.return_value = {
            "id": 3,
            "auth_mode": "unofficial_connect",
            "domain": "garmin.com",
            "oauth_tokens_enc": enc,
        }
        cfg = type("Cfg", (), {"garmin_credentials_key": key})()

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "tokens"
            out_dir = materialize_garmintokens(cfg, repo, profile_id=1, tokens_dir=tdir)
            self.assertEqual(out_dir, tdir.resolve())
            self.assertTrue((tdir / "oauth1_token.json").exists())

            # Simulate garmin_mcp rotating oauth2 token
            (tdir / "oauth2_token.json").write_text(json.dumps({"access_token": "o2-refreshed"}), encoding="utf-8")
            self.assertTrue(writeback_refreshed_garmintokens(cfg, repo, profile_id=1, tokens_dir=tdir))
            repo.upsert_provider_account.assert_called_once()

            wipe_garmintokens_dir(tdir)
            self.assertFalse(tdir.exists())

    def test_exclusive_garmin_mcp_routing_zero_fallback(self):
        settings = default_sync_settings(strava_enabled=False)
        settings.ai_data_source = "garmin_mcp"
        repo = MagicMock()
        repo.get_profile.return_value = {"id": 1}
        repo.get_sync_settings.return_value = serialize_sync_settings(settings)
        repo.get_active_provider_account.return_value = None  # Garmin disconnected

        mode, unlock, pid = resolve_ai_data_source(repo)
        self.assertEqual((mode, unlock, pid), ("garmin_mcp", False, 1))

        # Execution must fail cleanly WITHOUT falling back to Kinetiqo MCP
        with patch("kinetiqo.chat.tools.create_mcp_server") as mock_kinetiqo_mcp:
            payload_wrong, _ = execute_chat_tool(repo, "kinetiqo_search_activities", {})
            payload_unavail, _ = execute_chat_tool(repo, "list_activities", {})
            mock_kinetiqo_mcp.assert_not_called()
            self.assertEqual(payload_wrong.get("status"), "forbidden")
            self.assertEqual(payload_unavail.get("status"), "unavailable")

        # Curated allowlist blocks dangerous mutating tools
        forbidden = execute_garmin_mcp_tool(MagicMock(), repo, "delete_activity", {})
        self.assertEqual(forbidden["status"], "forbidden")

        # HTTP list filters out mutating tools
        repo.get_active_provider_account.return_value = {
            "id": 1,
            "oauth_tokens_enc": encrypt_garmin_secret(
                json.dumps({"oauth1_token": {"oauth_token": "a"}, "oauth2_token": {"access_token": "b"}}),
                "test-key",
                profile_id=1,
                account_id=1,
            ),
        }
        cfg = type("Cfg", (), {"garmin_credentials_key": "test-key"})()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GARMIN_MCP_URL": "http://127.0.0.1:8001", "GARMINTOKENS": tmp}):
                with patch("kinetiqo.chat.garmin_mcp_client._http_call", return_value={
                    "tools": [
                        {"name": "list_activities", "description": "List", "inputSchema": {}},
                        {"name": "delete_activity", "description": "Bad", "inputSchema": {}},
                    ]
                }):
                    listed = list_garmin_mcp_tools(cfg, repo, profile_id=1, unlock_all=False)
                    self.assertEqual([t["name"] for t in listed], ["list_activities"])

    def test_step_enabled_defaults_and_validation(self):
        settings = default_sync_settings(strava_enabled=True)
        for step in ALL_SYNC_STEPS:
            self.assertTrue(settings.step_enabled[step])

        parsed = parse_sync_settings(json.dumps({"step_enabled": {"run_agent": False}}))
        self.assertFalse(parsed.step_enabled["run_agent"])
        self.assertTrue(parsed.step_enabled["strava_to_kinetiqo"])

        with self.assertRaises(ValueError):
            parse_sync_settings(json.dumps({"step_enabled": {"unknown_step": False}}))

    def test_cli_sync_has_no_lever_flags_and_respects_saved_settings(self):
        runner = CliRunner()
        help_res = runner.invoke(cli, ["sync", "--help"], catch_exceptions=False)
        self.assertEqual(help_res.exit_code, 0)
        self.assertNotIn("--step-enabled", help_res.output)
        self.assertNotIn("--enable-step", help_res.output)

        saved = default_sync_settings(strava_enabled=True)
        saved.step_enabled["strava_to_kinetiqo"] = False
        saved.step_options.add_weather_info.skip_on_full_sync = False
        saved.step_options.add_weather_info.resync_weather = True
        saved.step_options.run_agent.retrigger_ai_agents = True
        mock_repo = MagicMock()
        mock_repo.acquire_sync_lease.return_value = True
        mock_repo.get_profile.return_value = {"id": 1}
        mock_repo.get_sync_settings.return_value = serialize_sync_settings(saved)

        # 1) Omitted flags pass None so SyncService respects saved SyncSettings
        with patch("kinetiqo.cli._prepare_db", return_value=(Config(), mock_repo)):
            with patch("kinetiqo.cli.SyncService") as mock_svc_cls:
                mock_svc = mock_svc_cls.return_value
                mock_svc.sync.return_value = []
                res = runner.invoke(cli, ["sync", "--fast-sync"], catch_exceptions=False)
                self.assertEqual(res.exit_code, 0)
                kwargs = mock_svc.sync.call_args.kwargs
                self.assertIsNone(kwargs["update_strava"])
                self.assertIsNone(kwargs["retrigger_ai_agents"])
                self.assertIsNone(kwargs["resync_weather"])
                self.assertIsNone(kwargs["update_weather"])

        # 2) End-to-end CLI run honors saved step_enabled from user profile
        mock_repo.get_synced_activity_ids.return_value = set()
        with patch("kinetiqo.cli._prepare_db", return_value=(Config(), mock_repo)):
            with patch("kinetiqo.sync.create_repository", return_value=mock_repo):
                with patch("kinetiqo.sync.StravaClient") as mock_strava_cls:
                    with patch("kinetiqo.sync.load_verified_trophies", return_value={}):
                        with patch("kinetiqo.sync.save_verified_trophies"):
                            res = runner.invoke(cli, ["sync", "--fast-sync"], catch_exceptions=False)
                            self.assertEqual(res.exit_code, 0)
                            mock_strava_cls.return_value.get_activities.assert_not_called()


if __name__ == "__main__":
    unittest.main()
