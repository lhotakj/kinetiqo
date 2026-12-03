"""Version-aware startup migration runner with locking, backup, validation, and recovery."""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from kinetiqo.db.migrations.backup import (
    BackupError,
    create_backup,
    get_backup_directory,
    restore_backup,
    test_restore_backup,
    verify_backup,
)
from kinetiqo.db.migrations.snapshots import detect_schema_version, get_schema_for_version
from kinetiqo.db.migrations.versions import ALL_MIGRATIONS
from kinetiqo.db.schema import SCHEMA_DEFINITION, SchemaManager

logger = logging.getLogger("kinetiqo.migrations")


class MigrationError(RuntimeError):
    """Raised when a database migration fails (after automatic backup recovery)."""


class MigrationRestoreError(RuntimeError):
    """Raised when both migration and automatic backup restoration fail (hard stop)."""


class UnknownSchemaError(RuntimeError):
    """Raised when an existing database does not match any known Kinetiqo schema."""


def _acquire_migration_lock(conn: Any, db_type: str, token: str) -> bool:
    """Acquire database-level migration lock (using PostgreSQL advisory lock or sync_execution_lock)."""
    sm = SchemaManager(conn, db_type)
    if db_type == "postgresql":
        cur = conn.cursor()
        try:
            # Stable 64-bit advisory lock ID for Kinetiqo migrations
            cur.execute("SELECT pg_try_advisory_lock(748392019483)")
            row = cur.fetchone()
            if not (row and row[0]):
                return False
        finally:
            cur.close()

    if sm._table_exists("sync_execution_lock"):
        ph = "?" if db_type == "firebird" else "%s"
        now = datetime.now(timezone.utc)
        expires = now + timedelta(minutes=30)
        db_now = now.replace(tzinfo=None) if db_type in ("firebird", "mysql") else now
        db_exp = expires.replace(tzinfo=None) if db_type in ("firebird", "mysql") else expires
        q_lock = sm._quote_identifier("sync_execution_lock")
        q_key = sm._quote_identifier("lock_key")
        q_tok = sm._quote_identifier("owner_token")
        q_exp = sm._quote_identifier("lease_expires_at")
        cur = conn.cursor()
        try:
            if db_type == "firebird":
                cur.execute(
                    f"UPDATE OR INSERT INTO {q_lock} ({q_key}) VALUES (?) MATCHING ({q_key})",
                    ("migration",),
                )
            elif db_type == "mysql":
                cur.execute(
                    f"INSERT INTO {q_lock} ({q_key}) VALUES (%s) ON DUPLICATE KEY UPDATE {q_key}={q_key}",
                    ("migration",),
                )
            else:
                cur.execute(
                    f"INSERT INTO {q_lock} ({q_key}) VALUES (%s) ON CONFLICT ({q_key}) DO NOTHING",
                    ("migration",),
                )
            cur.execute(
                f"UPDATE {q_lock} SET {q_tok} = {ph}, {q_exp} = {ph} "
                f"WHERE {q_key} = {ph} AND ({q_exp} IS NULL OR {q_exp} < {ph})",
                (token, db_exp, "migration", db_now),
            )
            acquired = cur.rowcount == 1
            conn.commit()
            return acquired
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

    return True


def _release_migration_lock(conn: Any, db_type: str, token: str) -> None:
    sm = SchemaManager(conn, db_type)
    if sm._table_exists("sync_execution_lock"):
        ph = "?" if db_type == "firebird" else "%s"
        q_lock = sm._quote_identifier("sync_execution_lock")
        cur = conn.cursor()
        try:
            cur.execute(
                f"UPDATE {q_lock} SET {sm._quote_identifier('owner_token')} = NULL, "
                f"{sm._quote_identifier('lease_expires_at')} = NULL "
                f"WHERE {sm._quote_identifier('lock_key')} = {ph} AND {sm._quote_identifier('owner_token')} = {ph}",
                ("migration", token),
            )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        finally:
            cur.close()
    if db_type == "postgresql":
        cur = conn.cursor()
        try:
            cur.execute("SELECT pg_advisory_unlock(748392019483)")
        except Exception:
            pass
        finally:
            cur.close()


def _record_migration_applied(conn: Any, db_type: str, version: str, checksum: str) -> None:
    sm = SchemaManager(conn, db_type)
    ph = "?" if db_type == "firebird" else "%s"
    now = datetime.now(timezone.utc)
    db_now = now.replace(tzinfo=None) if db_type in ("firebird", "mysql") else now
    q_tbl = sm._quote_identifier("schema_migrations")
    cols = (
        sm._quote_identifier("version"),
        sm._quote_identifier("applied_at"),
        sm._quote_identifier("checksum"),
        sm._quote_identifier("status"),
        sm._quote_identifier("checkpoint_json"),
    )
    cur = conn.cursor()
    try:
        if db_type == "firebird":
            cur.execute(
                f"UPDATE OR INSERT INTO {q_tbl} ({', '.join(cols)}) VALUES (?, ?, ?, ?, ?) MATCHING ({cols[0]})",
                (version, db_now, checksum, "applied", "{}"),
            )
        elif db_type == "mysql":
            cur.execute(
                f"INSERT INTO {q_tbl} ({', '.join(cols)}) VALUES (%s, %s, %s, %s, %s) "
                f"ON DUPLICATE KEY UPDATE {cols[1]}=VALUES({cols[1]}), {cols[2]}=VALUES({cols[2]}), {cols[3]}=VALUES({cols[3]})",
                (version, db_now, checksum, "applied", "{}"),
            )
        else:
            cur.execute(
                f"INSERT INTO {q_tbl} ({', '.join(cols)}) VALUES (%s, %s, %s, %s, %s) "
                f"ON CONFLICT ({cols[0]}) DO UPDATE SET {cols[1]}=EXCLUDED.{cols[1]}, {cols[2]}=EXCLUDED.{cols[2]}, {cols[3]}=EXCLUDED.{cols[3]}",
                (version, db_now, checksum, "applied", "{}"),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _validate_post_migration_integrity(conn: Any, db_type: str) -> None:
    """Validate final schema tables, profile ownership, and absence of orphan streams."""
    sm = SchemaManager(conn, db_type)
    q_act = sm._quote_identifier("activities")
    q_streams = sm._quote_identifier("streams")
    q_prof = sm._quote_identifier("profile")
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT COUNT(*) FROM {q_prof}")
        prof_count = int(cur.fetchone()[0])
        if prof_count < 1:
            raise MigrationError("Post-migration validation failed: profile table has no rows.")

        cur.execute(
            f"SELECT COUNT(*) FROM {q_act} WHERE {sm._quote_identifier('profile_id')} IS NULL"
        )
        null_prof = int(cur.fetchone()[0])
        if null_prof > 0:
            raise MigrationError(f"Post-migration validation failed: {null_prof} activities lack profile_id.")

        cur.execute(
            f"SELECT COUNT(*) FROM {q_streams} s LEFT JOIN {q_act} a "
            f"ON s.{sm._quote_identifier('activity_id')} = a.{sm._quote_identifier('id')} "
            f"WHERE a.{sm._quote_identifier('id')} IS NULL"
        )
        orphans = int(cur.fetchone()[0])
        if orphans > 0:
            raise MigrationError(f"Post-migration validation failed: {orphans} orphan stream rows detected.")
    finally:
        cur.close()


def _truthy_env(name: str) -> bool:
    import os
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "yes")


def run_startup_migrations(
    conn: Any,
    db_type: str,
    config: Any = None,
    *,
    trophy_cache_dir: Any = None,
    skip_backup: bool = False,
    skip_backup_check: bool = False,
) -> dict[str, Any]:
    """Run version-aware schema reconciliation, backup, ordered migrations, and validation."""
    lock_token = secrets.token_hex(16)
    if not _acquire_migration_lock(conn, db_type, lock_token):
        raise MigrationError("Could not acquire migration lock; another migration is in progress.")

    try:
        detection = detect_schema_version(conn, db_type)
        logger.info(
            "Database backend=%s, detected schema=%s (%s)",
            db_type.upper(),
            detection.version,
            detection.reason,
        )

        if detection.version == "unknown":
            raise UnknownSchemaError(
                f"Aborting startup: unrecognized database schema ({detection.reason}). "
                "Manual inspection is required; Kinetiqo will not guess a migration path."
            )

        # Fast path: already at latest v4 with all migrations applied
        if detection.version == "v4":
            SchemaManager(conn, db_type).ensure_schema()
            # Ensure default profile row exists if empty
            v004 = ALL_MIGRATIONS[-1]
            v004.apply(conn, db_type, {"trophy_cache_dir": trophy_cache_dir})
            return {"status": "up_to_date", "version": "v4", "applied": []}

        # Empty brand-new database: create latest schema, mark all migrations applied, seed default profile
        if detection.version == "empty":
            SchemaManager(conn, db_type).ensure_schema()
            for mig in ALL_MIGRATIONS:
                _record_migration_applied(conn, db_type, mig.VERSION, mig.CHECKSUM)
            v004 = ALL_MIGRATIONS[-1]
            v004.apply(conn, db_type, {"trophy_cache_dir": trophy_cache_dir})
            logger.info("Initialized fresh database at schema v4.")
            return {"status": "initialized", "version": "v4", "applied": [m.VERSION for m in ALL_MIGRATIONS]}

        # Recognized historical schema requiring migration
        source_snapshot = get_schema_for_version(detection.version)
        eff_skip_backup = bool(skip_backup or getattr(config, "skip_backup", False) or _truthy_env("KINETIQO_SKIP_BACKUP"))
        eff_skip_check = bool(
            skip_backup_check
            or getattr(config, "skip_backup_check", False)
            or _truthy_env("KINETIQO_SKIP_BACKUP_CHECK")
        )
        run_test_restore = bool(
            (getattr(config, "test_restore_backup", False) or _truthy_env("KINETIQO_TEST_RESTORE_BACKUP"))
            and not eff_skip_check
        )

        backup_info: dict[str, Any] | None = None
        if eff_skip_backup:
            logger.info("Skipping pre-migration backup archive creation as requested.")
        else:
            backup_dir = get_backup_directory(config)
            backup_info = create_backup(conn, db_type, detection.version, backup_dir, source_snapshot)
            if eff_skip_check:
                logger.info("Skipping backup archive verification check as requested.")
            else:
                verified_manifest = verify_backup(backup_info["path"])
                if run_test_restore:
                    test_status, test_msg = test_restore_backup(
                        conn, db_type, backup_info["path"], source_snapshot, manifest=verified_manifest
                    )
                    logger.info("Backup test-restore outcome: %s (%s)", test_status, test_msg)
                else:
                    logger.info(
                        "Skipping isolated backup test-restore check (set KINETIQO_TEST_RESTORE_BACKUP=1 to enable)."
                    )

        applied_now: list[str] = []
        context: dict[str, Any] = {"trophy_cache_dir": trophy_cache_dir}

        try:
            # Step 5 (§13.3): Reconcile against the recognized SOURCE-version schema before migrating
            logger.info("Reconciling against recognized source schema %s...", detection.version)
            SchemaManager(conn, db_type, schema_def=source_snapshot).ensure_schema()

            # Step 6: Apply ordered pending migrations
            already_applied = set(detection.applied_migrations)
            for mig in ALL_MIGRATIONS:
                if mig.VERSION in already_applied:
                    continue
                logger.info("Applying migration %s (%s)...", mig.VERSION, mig.DESCRIPTION)
                mig.apply(conn, db_type, context)
                _record_migration_applied(conn, db_type, mig.VERSION, mig.CHECKSUM)
                applied_now.append(mig.VERSION)

            # Step 7: Reconcile against latest target schema
            logger.info("Reconciling against latest target schema (v4) and rebuilding indexes...")
            SchemaManager(conn, db_type, schema_def=SCHEMA_DEFINITION).ensure_schema()

            # Step 8: Post-migration integrity checks
            logger.info("Running post-migration integrity checks...")
            _validate_post_migration_integrity(conn, db_type)
            logger.info("Startup migrations complete: applied=%s", applied_now)
            return {
                "status": "migrated",
                "from_version": detection.version,
                "version": "v4",
                "applied": applied_now,
                "backup": backup_info["path"] if backup_info else None,
            }
        except Exception as mig_exc:
            if not backup_info:
                logger.exception(
                    "Migration failed (%s) and no pre-migration backup was created (skip_backup enabled).",
                    mig_exc,
                )
                raise MigrationError(f"Migration failed ({mig_exc}); backup creation was skipped.") from mig_exc
            logger.exception("Migration failed (%s). Attempting automatic restoration from %s...", mig_exc, backup_info["path"])
            try:
                restored_counts = restore_backup(conn, db_type, backup_info["path"], source_snapshot)
                logger.warning("Automatic backup restoration succeeded: %s", restored_counts)
            except Exception as restore_exc:
                logger.critical(
                    "CRITICAL: Automatic backup restoration FAILED (%s). Stopping completely. Backup preserved at %s.",
                    restore_exc, backup_info["path"],
                )
                raise MigrationRestoreError(
                    f"Migration failed ({mig_exc}) AND automatic backup restoration failed ({restore_exc}). "
                    f"Backup preserved at {backup_info['path']}."
                ) from restore_exc
            raise MigrationError(
                f"Migration failed ({mig_exc}); database was automatically restored from pre-migration backup {backup_info['path']}."
            ) from mig_exc
    finally:
        _release_migration_lock(conn, db_type, lock_token)
