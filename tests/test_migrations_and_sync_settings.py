"""Unit tests for SyncSettings, schema snapshot detection, backups, and startup migrations."""

from __future__ import annotations

import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from kinetiqo.db.migrations.backup import (
    BackupError,
    create_backup,
    restore_backup,
    test_restore_backup as verify_restore_backup,
    verify_backup,
)
from kinetiqo.db.migrations.runner import (
    MigrationError,
    UnknownSchemaError,
    run_startup_migrations,
)
from kinetiqo.db.migrations.snapshots import detect_schema_version, get_schema_for_version
from kinetiqo.db.schema import SCHEMA_DEFINITION
from kinetiqo.sync_settings import (
    STRAVA_RISK_POLICY_VERSION,
    SyncSettings,
    default_sync_settings,
    parse_sync_settings,
    serialize_sync_settings,
)


class _FakeMigrationCursor:
    """Dialect-agnostic fake cursor supporting table/column inspection and SQL capture."""

    def __init__(self, conn: "_FakeMigrationConn") -> None:
        self._conn = conn
        self._rows: list[tuple] = []
        self._one: tuple | None = None
        self.description = None
        self.rowcount = 1

    def execute(self, sql: str, params=None) -> None:
        self._conn.executed.append((sql, params))
        s = sql.strip()
        low = s.lower()
        self._rows = []
        self._one = None
        self.description = None

        if "information_schema.tables" in low or "show tables" in low or "rdb$relations" in low:
            self._rows = [(t,) for t in sorted(self._conn.tables.keys())]
            return
        if "information_schema.columns" in low or "show columns" in low or "rdb$relation_fields" in low:
            for tbl, cols in self._conn.tables.items():
                if f"'{tbl}'" in low or f"`{tbl}`" in low or (params and tbl in [str(p).lower() for p in params]):
                    self._rows = [(c,) for c in cols]
                    return
            self._rows = []
            return
        if "schema_migrations" in low and low.startswith("select"):
            self._rows = [(v, "applied") for v in self._conn.applied_migrations]
            return
        if "select" in low and "sync_execution_lock" in low:
            self._one = (self._conn.lock_owner,) if self._conn.lock_owner else None
            return
        if "pg_try_advisory_lock" in low:
            self._one = (True,)
            return
        if "insert into" in low and "sync_execution_lock" in low:
            self._conn.lock_owner = "locked"
            return
        if "delete from" in low and "sync_execution_lock" in low:
            self._conn.lock_owner = None
            return
        if low.startswith("select count(*)"):
            self._one = (self._conn.count_value,)
            return
        if "from \"activities\"" in low or "from activities" in low:
            # Handle v0->v2 mapping SELECTs cleanly
            if "strava_activity_id" in low and "select" in low:
                self._rows = [(i + 1, aid) for i, aid in enumerate(self._conn.legacy_activity_ids)]
                return
            for tbl_name, rows in self._conn.table_data.items():
                if tbl_name == "activities":
                    self._rows = list(rows)
                    return
        for tbl_name, rows in self._conn.table_data.items():
            if low.startswith("select") and tbl_name in low:
                self._rows = list(rows)
                return

    def fetchall(self):
        return list(self._rows)

    def fetchmany(self, size: int = 1000):
        batch = self._rows[:size]
        self._rows = self._rows[size:]
        return batch

    def fetchone(self):
        if self._one is not None:
            return self._one
        return self._rows[0] if self._rows else None

    def executemany(self, sql: str, seq_of_params) -> None:
        self._conn.executed.append((sql, list(seq_of_params)))

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class _FakeMigrationConn:
    def __init__(self, tables=None, applied_migrations=None, table_data=None) -> None:
        self.tables: dict[str, list[str]] = tables or {}
        self.applied_migrations: list[str] = applied_migrations or []
        self.table_data: dict[str, list[tuple]] = table_data or {}
        self.legacy_activity_ids: list[int] = [1001, 1002]
        self.count_value: int = 0
        self.lock_owner = None
        self.executed: list[tuple] = []
        self.committed = False
        self.rolled_back = False

    def cursor(self):
        return _FakeMigrationCursor(self)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


class TestSyncSettings(unittest.TestCase):
    """Test Pydantic v2 SyncSettings defaults, invariants, and validation."""

    def test_defaults_and_invariants(self):
        settings = default_sync_settings(strava_enabled=False)
        self.assertEqual(settings.schema_version, 2)
        self.assertEqual(settings.ai_data_source, "garmin_mcp")
        self.assertTrue(settings.providers.garmin.enabled)
        self.assertFalse(settings.providers.strava.enabled)
        self.assertEqual(settings.providers.strava.direction, "strava_to_kinetiqo")
        self.assertFalse(settings.directions.kinetiqo_to_garmin.replace_existing_garmin_fit)
        self.assertEqual(settings.providers.garmin.max_uploads_per_run, 25)
        self.assertEqual(settings.providers.garmin.upload_delay_seconds, 2.0)
        self.assertTrue(settings.step_options.add_weather_info.skip_on_full_sync)
        self.assertFalse(settings.step_options.add_weather_info.resync_weather)
        self.assertFalse(settings.step_options.run_agent.retrigger_ai_agents)
        self.assertEqual(settings.directions.garmin_to_kinetiqo.metadata["name"], "target")
        self.assertEqual(settings.directions.garmin_to_kinetiqo.metadata["sport"], "source")
        self.assertEqual(settings.directions.strava_to_kinetiqo.metadata["name"], "source")
        self.assertEqual(settings.directions.strava_to_kinetiqo.metadata["sport"], "target")
        self.assertEqual(settings.directions.kinetiqo_to_garmin.metadata["name"], "source")
        self.assertEqual(settings.directions.kinetiqo_to_garmin.metadata["sport"], "target")
        self.assertEqual(
            settings.sync_order,
            [
                "garmin_to_kinetiqo",
                "strava_to_kinetiqo",
                "kinetiqo_to_garmin",
                "add_weather_info",
                "run_agent",
                "update_strava_description",
            ],
        )

    def test_sync_order_validation_subset_and_legacy_migration(self):
        custom = default_sync_settings(strava_enabled=True)
        custom.sync_order = ["strava_to_kinetiqo", "add_weather_info", "run_agent", "kinetiqo_to_garmin"]
        parsed = parse_sync_settings(serialize_sync_settings(custom))
        self.assertEqual(
            parsed.sync_order,
            ["strava_to_kinetiqo", "add_weather_info", "run_agent", "kinetiqo_to_garmin"],
        )

        # Legacy direction_order migrates cleanly into sync_order
        migrated = SyncSettings.model_validate({
            "direction_order": ["strava_to_kinetiqo", "kinetiqo_to_garmin", "garmin_to_kinetiqo"]
        })
        self.assertEqual(
            migrated.sync_order,
            [
                "strava_to_kinetiqo",
                "kinetiqo_to_garmin",
                "garmin_to_kinetiqo",
                "add_weather_info",
                "run_agent",
                "update_strava_description",
            ],
        )

        # v1 schema_version payloads migrate once to include update_strava_description
        migrated_v1 = SyncSettings.model_validate({
            "schema_version": 1,
            "sync_order": ["garmin_to_kinetiqo", "strava_to_kinetiqo", "add_weather_info", "run_agent"],
        })
        self.assertEqual(migrated_v1.schema_version, 2)
        self.assertEqual(
            migrated_v1.sync_order,
            ["garmin_to_kinetiqo", "strava_to_kinetiqo", "add_weather_info", "run_agent", "update_strava_description"],
        )

        # Reject duplicate, unknown, or non-list sync_order
        for bad_order in (
            ["garmin_to_kinetiqo", "garmin_to_kinetiqo"],
            ["garmin_to_kinetiqo", "unknown_step"],
            "garmin_to_kinetiqo",
        ):
            with self.subTest(bad_order=bad_order):
                with self.assertRaises(Exception):
                    SyncSettings.model_validate({"sync_order": bad_order})

    def test_roundtrip_and_invalid_json_raises(self):
        raw = serialize_sync_settings(default_sync_settings(strava_enabled=True))
        parsed = parse_sync_settings(raw)
        self.assertTrue(parsed.providers.strava.enabled)

        with self.assertRaises(ValueError):
            parse_sync_settings("{bad-json", strava_enabled_fallback=True)
        fallback = parse_sync_settings(None, strava_enabled_fallback=True)
        self.assertTrue(fallback.providers.strava.enabled)

    def test_rejects_invalid_cron_and_forbids_fit_replacement(self):
        with self.assertRaises(Exception):
            SyncSettings.model_validate({
                "directions": {
                    "garmin_to_kinetiqo": {"cron": "invalid-cron"},
                }
            })

        with self.assertRaises(Exception):
            SyncSettings.model_validate({
                "directions": {
                    "kinetiqo_to_garmin": {"replace_existing_garmin_fit": True},
                }
            })

    def test_strava_policy_version_constant(self):
        self.assertEqual(STRAVA_RISK_POLICY_VERSION, "2026-06-01")


class TestSchemaDetectionAndBackups(unittest.TestCase):
    """Test structural schema version detection and backup verify/tamper/restore."""

    def test_detects_empty_legacy_v0_v4_and_unknown(self):
        self.assertEqual(detect_schema_version(_FakeMigrationConn({}), "postgresql").version, "empty")

        v0_tables = {
            "activities": ["activity_id", "athlete_id", "name", "sport", "start_date"],
            "profile": ["athlete_id", "first_name", "last_name", "weight"],
            "streams": ["ts", "activity_id", "sport", "athlete_id"],
        }
        self.assertEqual(detect_schema_version(_FakeMigrationConn(v0_tables), "postgresql").version, "legacy_v0")

        v4_tables = {
            "schema_migrations": ["version", "checksum", "applied_at"],
            "profile": ["id", "strava_athlete_id", "garmin_user_id", "sync_settings_json"],
            "activities": ["id", "profile_id", "garmin_activity_id", "strava_activity_id"],
            "streams": ["ts", "activity_id", "sport", "profile_id"],
            "provider_accounts": ["id", "profile_id", "provider"],
            "provider_activity_associations": ["id", "profile_id", "activity_id", "provider", "external_id"],
            "sync_match_review_queue": ["id", "profile_id", "candidate_payload_json"],
        }
        self.assertEqual(
            detect_schema_version(_FakeMigrationConn(v4_tables, ["v001", "v002", "v003", "v004"]), "postgresql").version,
            "v4",
        )

        unknown_tables = {"random_table": ["foo", "bar"]}
        self.assertEqual(detect_schema_version(_FakeMigrationConn(unknown_tables), "postgresql").version, "unknown")

    def test_backup_verify_detects_tampering_and_restores(self):
        schema_snap = get_schema_for_version("legacy_v0")
        tables = {
            "profile": [c["name"] for c in schema_snap["profile"]["columns"]],
            "activities": [c["name"] for c in schema_snap["activities"]["columns"]],
        }
        conn = _FakeMigrationConn(
            tables=tables,
            table_data={
                "profile": [tuple(range(len(tables["profile"])))],
                "activities": [tuple(range(len(tables["activities"])))],
            },
        )
        conn.count_value = 1

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp)
            info = create_backup(conn, "postgresql", "legacy_v0", backup_dir, schema_snap)
            archive = Path(info["path"])
            self.assertTrue(archive.exists())

            manifest = verify_backup(archive)
            self.assertEqual(manifest["schema_version"], "legacy_v0")

            status, _ = verify_restore_backup(conn, "postgresql", archive, schema_snap)
            self.assertEqual(status, "passed")

            with patch("kinetiqo.db.migrations.backup.SchemaManager") as mock_sm:
                mock_sm.return_value._get_existing_table_names.return_value = ["profile", "activities"]
                mock_sm.return_value._quote_identifier.side_effect = lambda s: f'"{s}"'
                restored = restore_backup(conn, "postgresql", archive, schema_snap)
            self.assertEqual(restored["profile"], 1)

            # Tamper with the manifest hash and confirm verify_backup fails loudly
            tampered = backup_dir / "tampered.tar.gz"
            with tarfile.open(archive, "r:gz") as src_tar, tarfile.open(tampered, "w:gz") as dst_tar:
                for member in src_tar.getmembers():
                    data = src_tar.extractfile(member).read()
                    if member.name == "manifest.json":
                        m = json.loads(data.decode("utf-8"))
                        m["tables"]["profile"]["chunks"][0]["sha256"] = "0" * 64
                        data = json.dumps(m).encode("utf-8")
                        member.size = len(data)
                    import io
                    dst_tar.addfile(member, io.BytesIO(data))

            with self.assertRaises(BackupError):
                verify_backup(tampered)

    def test_create_backup_named_cursor_toggles_pg_autocommit_safely(self):
        schema_snap = get_schema_for_version("legacy_v0")
        tables = {
            "profile": [c["name"] for c in schema_snap["profile"]["columns"]],
        }

        class _StrictPGAutocommitConn(_FakeMigrationConn):
            def __init__(self):
                super().__init__(tables=tables, table_data={"profile": [tuple(range(len(tables["profile"])))]})
                self.autocommit = True
                self.in_tx = False

            def rollback(self) -> None:
                self.in_tx = False
                self.rolled_back = True

            def cursor(self, name=None):
                cur = _FakeMigrationCursor(self)
                if name:
                    orig_exec = cur.execute

                    def _named_exec(sql, params=None):
                        if self.autocommit:
                            raise RuntimeError("can't use a named cursor outside of transactions")
                        self.in_tx = True
                        return orig_exec(sql, params)

                    cur.execute = _named_exec
                    cur.itersize = 0
                return cur

        conn = _StrictPGAutocommitConn()
        with tempfile.TemporaryDirectory() as tmp:
            info = create_backup(conn, "postgresql", "legacy_v0", Path(tmp), schema_snap)
            self.assertTrue(Path(info["path"]).exists())
            self.assertTrue(conn.autocommit)
            self.assertFalse(conn.in_tx)
            self.assertTrue(conn.rolled_back)


class TestMigrationRunner(unittest.TestCase):
    """Test startup migration initialization, unknown schema abort, and failure auto-restore."""

    def test_aborts_on_unknown_schema(self):
        conn = _FakeMigrationConn({"mystery_table": ["col1"]})
        with self.assertRaises(UnknownSchemaError):
            run_startup_migrations(conn, "postgresql")

    def test_fresh_database_initializes_v4_and_marks_all_applied(self):
        conn = _FakeMigrationConn({})
        with patch("kinetiqo.db.migrations.runner.SchemaManager") as mock_sm:
            mock_sm.return_value._quote_identifier.side_effect = lambda s: f'"{s}"'
            mock_sm.return_value._table_exists.return_value = False
            result = run_startup_migrations(conn, "postgresql")
        self.assertEqual(result["status"], "initialized")
        self.assertEqual(result["version"], "v4")
        self.assertEqual(result["applied"], ["v001", "v002", "v003", "v004"])

    @patch("kinetiqo.db.migrations.runner.restore_backup")
    def test_failure_during_migration_triggers_restore_and_raises(self, mock_restore):
        v0_tables = {
            "activities": [c["name"] for c in get_schema_for_version("legacy_v0")["activities"]["columns"]],
            "profile": [c["name"] for c in get_schema_for_version("legacy_v0")["profile"]["columns"]],
            "streams": [c["name"] for c in get_schema_for_version("legacy_v0")["streams"]["columns"]],
        }
        conn = _FakeMigrationConn(v0_tables)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = type("Cfg", (), {"backup_dir": tmp, "strava_client_id": "", "strava_refresh_token": ""})()
            with patch("kinetiqo.db.migrations.versions.v001_profile_identity.apply", side_effect=RuntimeError("boom")):
                with self.assertRaises(MigrationError):
                    run_startup_migrations(conn, "postgresql", cfg)
            mock_restore.assert_called_once()

    @patch("kinetiqo.db.migrations.runner.test_restore_backup")
    @patch("kinetiqo.db.migrations.runner.verify_backup", return_value={"tables": {}})
    @patch("kinetiqo.db.migrations.runner.create_backup", return_value={"path": "/tmp/b.tar.gz"})
    def test_default_run_skips_slow_test_restore_unless_opted_in(self, mock_create, mock_verify, mock_test_restore):
        v0_tables = {
            "activities": [c["name"] for c in get_schema_for_version("legacy_v0")["activities"]["columns"]],
            "profile": [c["name"] for c in get_schema_for_version("legacy_v0")["profile"]["columns"]],
            "streams": [c["name"] for c in get_schema_for_version("legacy_v0")["streams"]["columns"]],
        }
        conn = _FakeMigrationConn(v0_tables)
        with (
            patch("kinetiqo.db.migrations.runner.SchemaManager") as mock_sm,
            patch("kinetiqo.db.migrations.runner._validate_post_migration_integrity"),
            patch("kinetiqo.db.migrations.runner._record_migration_applied"),
            patch("kinetiqo.db.migrations.versions.v001_profile_identity.apply"),
            patch("kinetiqo.db.migrations.versions.v002_activity_internal_id.apply"),
            patch("kinetiqo.db.migrations.versions.v003_provider_account_associations.apply"),
            patch("kinetiqo.db.migrations.versions.v004_sync_settings.apply"),
        ):
            mock_sm.return_value._quote_identifier.side_effect = lambda s: f'"{s}"'
            mock_sm.return_value._table_exists.return_value = False
            res = run_startup_migrations(conn, "postgresql")
        self.assertEqual(res["status"], "migrated")
        mock_create.assert_called_once()
        mock_verify.assert_called_once()
        mock_test_restore.assert_not_called()

    @patch("kinetiqo.db.migrations.runner.test_restore_backup")
    @patch("kinetiqo.db.migrations.runner.verify_backup")
    @patch("kinetiqo.db.migrations.runner.create_backup", return_value={"path": "/tmp/b.tar.gz"})
    def test_skip_backup_check_skips_verify_and_test_restore(self, mock_create, mock_verify, mock_test_restore):
        v0_tables = {
            "activities": [c["name"] for c in get_schema_for_version("legacy_v0")["activities"]["columns"]],
            "profile": [c["name"] for c in get_schema_for_version("legacy_v0")["profile"]["columns"]],
            "streams": [c["name"] for c in get_schema_for_version("legacy_v0")["streams"]["columns"]],
        }
        conn = _FakeMigrationConn(v0_tables)
        with (
            patch("kinetiqo.db.migrations.runner.SchemaManager") as mock_sm,
            patch("kinetiqo.db.migrations.runner._validate_post_migration_integrity"),
            patch("kinetiqo.db.migrations.runner._record_migration_applied"),
            patch("kinetiqo.db.migrations.versions.v001_profile_identity.apply"),
            patch("kinetiqo.db.migrations.versions.v002_activity_internal_id.apply"),
            patch("kinetiqo.db.migrations.versions.v003_provider_account_associations.apply"),
            patch("kinetiqo.db.migrations.versions.v004_sync_settings.apply"),
        ):
            mock_sm.return_value._quote_identifier.side_effect = lambda s: f'"{s}"'
            mock_sm.return_value._table_exists.return_value = False
            run_startup_migrations(conn, "postgresql", skip_backup_check=True)
        mock_create.assert_called_once()
        mock_verify.assert_not_called()
        mock_test_restore.assert_not_called()

    @patch("kinetiqo.db.migrations.runner.create_backup")
    def test_skip_backup_skips_archive_creation(self, mock_create):
        v0_tables = {
            "activities": [c["name"] for c in get_schema_for_version("legacy_v0")["activities"]["columns"]],
            "profile": [c["name"] for c in get_schema_for_version("legacy_v0")["profile"]["columns"]],
            "streams": [c["name"] for c in get_schema_for_version("legacy_v0")["streams"]["columns"]],
        }
        conn = _FakeMigrationConn(v0_tables)
        with (
            patch("kinetiqo.db.migrations.runner.SchemaManager") as mock_sm,
            patch("kinetiqo.db.migrations.runner._validate_post_migration_integrity"),
            patch("kinetiqo.db.migrations.runner._record_migration_applied"),
            patch("kinetiqo.db.migrations.versions.v001_profile_identity.apply"),
            patch("kinetiqo.db.migrations.versions.v002_activity_internal_id.apply"),
            patch("kinetiqo.db.migrations.versions.v003_provider_account_associations.apply"),
            patch("kinetiqo.db.migrations.versions.v004_sync_settings.apply"),
        ):
            mock_sm.return_value._quote_identifier.side_effect = lambda s: f'"{s}"'
            mock_sm.return_value._table_exists.return_value = False
            res = run_startup_migrations(conn, "postgresql", skip_backup=True)
        self.assertIsNone(res["backup"])
        mock_create.assert_not_called()


class TestRuntimePathsDockerVsLocal(unittest.TestCase):
    """Test Docker vs local path resolution for backups and ephemeral GARMINTOKENS."""

    def test_backup_directory_uses_local_path_when_not_in_docker(self):
        from kinetiqo.db.migrations.backup import get_backup_directory

        with patch.dict(os.environ, {"KINETIQO_IN_DOCKER": "0"}, clear=False):
            os.environ.pop("KINETIQO_MIGRATION_BACKUP_DIR", None)
            os.environ.pop("KINETIQO_DATA_DIR", None)
            path = get_backup_directory()
            self.assertNotEqual(str(path), "/data/backups/migrations")
            self.assertTrue(str(path).replace("\\", "/").endswith("backups/migrations"))

    def test_backup_directory_uses_docker_default_inside_container(self):
        from kinetiqo.db.migrations.backup import get_backup_directory

        with (
            patch.dict(os.environ, {"KINETIQO_IN_DOCKER": "1"}, clear=False),
            patch("kinetiqo.config.Path.exists", return_value=True),
        ):
            os.environ.pop("KINETIQO_MIGRATION_BACKUP_DIR", None)
            path = get_backup_directory()
            self.assertEqual(path.as_posix().endswith("/data/backups/migrations"), True)

    def test_backup_directory_honors_explicit_env_override(self):
        from kinetiqo.db.migrations.backup import get_backup_directory

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"KINETIQO_MIGRATION_BACKUP_DIR": tmp}, clear=False):
                path = get_backup_directory()
                self.assertEqual(path, Path(tmp).resolve())

    def test_garmintokens_dir_local_vs_docker(self):
        from kinetiqo.garmin.mcp_bridge import get_garmintokens_dir

        with patch.dict(os.environ, {"KINETIQO_IN_DOCKER": "0"}, clear=False):
            os.environ.pop("GARMINTOKENS", None)
            os.environ.pop("KINETIQO_DATA_DIR", None)
            local_dir = get_garmintokens_dir()
            self.assertTrue(local_dir.as_posix().endswith("garmin_mcp_tokens"))

        with patch.dict(os.environ, {"KINETIQO_IN_DOCKER": "1"}, clear=False):
            os.environ.pop("GARMINTOKENS", None)
            docker_dir = get_garmintokens_dir()
            self.assertTrue(docker_dir.as_posix().endswith("/tmp/kinetiqo-garmintokens"))


if __name__ == "__main__":
    unittest.main()
