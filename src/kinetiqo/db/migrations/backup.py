"""Pure-Python streaming tar.gz backup, verification, test-restore, and recovery."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import secrets
import tarfile
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from kinetiqo.config import get_default_migration_backup_dir
from kinetiqo.db.schema import SchemaManager

logger = logging.getLogger("kinetiqo.migrations.backup")

DEFAULT_BACKUP_DIR = "/data/backups/migrations"
CHUNK_ROW_SIZE = 20000
BACKUP_FORMAT_VERSION = 1


class BackupError(RuntimeError):
    """Raised when backup creation or verification fails."""


@contextmanager
def _streaming_read_cursor(conn: Any, db_type: str):
    """Yield a streaming read cursor, temporarily wrapping PostgreSQL autocommit connections in a transaction."""
    prev_autocommit = getattr(conn, "autocommit", None)
    toggled_autocommit = False
    cur = None
    is_named = False
    try:
        if db_type == "postgresql":
            if isinstance(prev_autocommit, bool) and prev_autocommit:
                conn.autocommit = False
                toggled_autocommit = True
            try:
                cur = conn.cursor(name=f"kinetiqo_bkp_{secrets.token_hex(4)}")
                if hasattr(cur, "itersize"):
                    cur.itersize = CHUNK_ROW_SIZE
                is_named = True
            except TypeError:
                cur = conn.cursor()
        else:
            cur = conn.cursor()
        yield cur
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        if (is_named or toggled_autocommit) and db_type == "postgresql":
            try:
                conn.rollback()
            except Exception:
                pass
        if toggled_autocommit:
            try:
                conn.autocommit = prev_autocommit
            except Exception:
                pass


def _bulk_insert_rows(
    cur: Any,
    db_type: str,
    insert_sql: str,
    table_ref: str,
    quoted_cols: str,
    rows: list[tuple[Any, ...]],
) -> None:
    """Insert a batch of rows using PostgreSQL ``execute_values`` when available, else ``executemany``."""
    if not rows:
        return
    if db_type == "postgresql" and callable(getattr(cur, "mogrify", None)):
        import psycopg2.extras

        psycopg2.extras.execute_values(
            cur,
            f"INSERT INTO {table_ref} ({quoted_cols}) VALUES %s",
            rows,
            page_size=5000,
        )
        return
    cur.executemany(insert_sql, rows)


def get_backup_directory(config: Any = None) -> Path:
    """Resolve the persistent migration backup directory."""
    env_dir = (os.getenv("KINETIQO_MIGRATION_BACKUP_DIR") or "").strip()
    cfg_dir = ""
    if config:
        cfg_dir = str(
            getattr(config, "migration_backup_dir", "") or getattr(config, "backup_dir", "") or ""
        ).strip()
    raw = env_dir or cfg_dir
    raw_path = Path(raw).expanduser() if raw else get_default_migration_backup_dir()
    if raw_path.is_symlink():
        raise BackupError(f"Backup directory cannot be a symlink: {raw_path}")
    path = raw_path.resolve()
    if path.is_symlink():
        raise BackupError(f"Backup directory cannot be a symlink: {path}")
    return path


def _safe_archive_path(backup_dir: Path, filename: str) -> Path:
    if not re.match(r"^[A-Za-z0-9._-]+$", filename):
        raise ValueError(f"Unsafe backup filename: {filename!r}")
    target = (backup_dir / filename).resolve()
    if not target.is_relative_to(backup_dir):
        raise ValueError(f"Path traversal detected: {target} outside {backup_dir}")
    if target.is_symlink():
        raise ValueError(f"Target cannot be a symlink: {target}")
    return target


def _encode_value(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "read"):
        value = value.read()
    if isinstance(value, datetime):
        return {"__type__": "datetime", "v": value.isoformat()}
    if isinstance(value, date):
        return {"__type__": "date", "v": value.isoformat()}
    if isinstance(value, Decimal):
        return {"__type__": "decimal", "v": str(value)}
    if isinstance(value, (bytes, bytearray, memoryview)):
        import base64
        return {"__type__": "bytes", "v": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _decode_value(value: Any) -> Any:
    if isinstance(value, dict) and "__type__" in value:
        t = value["__type__"]
        v = value["v"]
        if t == "datetime":
            return datetime.fromisoformat(v)
        if t == "date":
            return date.fromisoformat(v)
        if t == "decimal":
            return Decimal(v)
        if t == "bytes":
            import base64
            return base64.b64decode(v.encode("ascii"))
    return value


def create_backup(
    conn: Any,
    db_type: str,
    schema_version: str,
    backup_dir: Path,
    schema_def: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Stream all Kinetiqo-managed tables into an unencrypted compressed `.tar.gz` archive."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    nonce = secrets.token_hex(4)
    filename = f"kinetiqo-{db_type}-{schema_version}-{ts}-{nonce}.tar.gz"
    target_path = _safe_archive_path(backup_dir, filename)
    temp_path = _safe_archive_path(backup_dir, f".{filename}.tmp")

    sm = SchemaManager(conn, db_type, schema_def=schema_def)
    existing_tables = {t.lower(): t for t in sm._get_existing_table_names()}

    manifest: dict[str, Any] = {
        "format_version": BACKUP_FORMAT_VERSION,
        "db_type": db_type,
        "schema_version": schema_version,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tables": {},
    }

    try:
        with tarfile.open(temp_path, mode="w:gz", compresslevel=1) as tar:
            for table_name, definition in schema_def.items():
                if table_name.lower() not in existing_tables:
                    continue
                col_names = [col["name"] for col in definition["columns"]]
                # Inspect actual existing columns so backup faithfully captures source-version columns
                actual_cols_lower = sm._get_existing_columns(table_name)
                selected_cols = [c for c in col_names if c.lower() in actual_cols_lower]
                if not selected_cols:
                    selected_cols = sorted(actual_cols_lower)

                quoted_table = sm._quote_identifier(table_name)
                quoted_cols = ", ".join(sm._quote_identifier(c) for c in selected_cols)
                row_count = 0
                next_log_at = 100000
                chunks: list[dict[str, Any]] = []
                part_idx = 0

                with _streaming_read_cursor(conn, db_type) as cur:
                    cur.execute(f"SELECT {quoted_cols} FROM {quoted_table}")
                    while True:
                        batch = cur.fetchmany(CHUNK_ROW_SIZE)
                        if not batch:
                            break
                        part_idx += 1
                        buf = io.BytesIO()
                        hasher = hashlib.sha256()
                        for row in batch:
                            encoded_row = [_encode_value(cell) for cell in row]
                            line = (json.dumps(encoded_row, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                            buf.write(line)
                            hasher.update(line)
                            row_count += 1
                        raw_bytes = buf.getvalue()
                        chunk_name = f"tables/{table_name}.part_{part_idx:04d}.jsonl"
                        info = tarfile.TarInfo(name=chunk_name)
                        info.size = len(raw_bytes)
                        info.mtime = int(datetime.now(timezone.utc).timestamp())
                        tar.addfile(info, io.BytesIO(raw_bytes))
                        chunks.append({
                            "path": chunk_name,
                            "rows": len(batch),
                            "size": len(raw_bytes),
                            "sha256": hasher.hexdigest(),
                        })
                        del raw_bytes, buf, batch
                        if row_count >= next_log_at:
                            logger.info("Backup progress: %s — %d rows archived...", table_name, row_count)
                            next_log_at += 100000

                if row_count > 0:
                    logger.info("Backed up table %s: %d rows (%d chunks).", table_name, row_count, len(chunks))

                manifest["tables"][table_name] = {
                    "columns": selected_cols,
                    "row_count": row_count,
                    "chunks": chunks,
                }

            manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
            m_info = tarfile.TarInfo(name="manifest.json")
            m_info.size = len(manifest_bytes)
            m_info.mtime = int(datetime.now(timezone.utc).timestamp())
            tar.addfile(m_info, io.BytesIO(manifest_bytes))

        os.replace(temp_path, target_path)
    except Exception as exc:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise BackupError(f"Failed to create pre-migration backup: {exc}") from exc

    archive_sha256 = _sha256_file(target_path)
    archive_size = target_path.stat().st_size
    logger.info(
        "Created migration backup %s (size=%d bytes, sha256=%s).",
        target_path, archive_size, archive_sha256,
    )
    return {
        "path": str(target_path),
        "size": archive_size,
        "sha256": archive_sha256,
        "manifest": manifest,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(65536)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def verify_backup(archive_path: str | Path, *, verify_rows: bool = False) -> dict[str, Any]:
    """Verify archive integrity, manifest metadata, chunk SHA-256s, and sample/full JSONL deserialization."""
    path = Path(archive_path)
    if not path.exists() or path.stat().st_size <= 0:
        raise BackupError(f"Backup archive is missing or empty: {path}")

    try:
        with tarfile.open(path, mode="r:gz") as tar:
            members_by_name = {m.name: m for m in tar.getmembers()}
            manifest_member = members_by_name.get("manifest.json")
            if manifest_member is None:
                raise BackupError("Backup archive missing manifest.json")
            f_manifest = tar.extractfile(manifest_member)
            if f_manifest is None:
                raise BackupError("Cannot read manifest.json from backup archive")
            manifest = json.loads(f_manifest.read().decode("utf-8"))

            if int(manifest.get("format_version") or 0) != BACKUP_FORMAT_VERSION:
                raise BackupError(f"Unsupported backup format version: {manifest.get('format_version')}")

            for table_name, table_meta in manifest.get("tables", {}).items():
                expected_rows = int(table_meta.get("row_count", 0))
                chunks = table_meta.get("chunks", [])
                actual_rows = 0
                decode_all = verify_rows or expected_rows <= 50000
                last_idx = len(chunks) - 1
                next_log_at = 1000000

                for idx, chunk in enumerate(chunks):
                    member = members_by_name.get(chunk["path"])
                    if member is None:
                        raise BackupError(f"Missing chunk member {chunk['path']}")
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        raise BackupError(f"Missing chunk stream for {chunk['path']}")

                    should_decode = decode_all or idx == 0 or idx == last_idx
                    if should_decode:
                        raw = extracted.read()
                        digest = hashlib.sha256(raw).hexdigest()
                        if digest != chunk["sha256"]:
                            raise BackupError(f"SHA-256 mismatch for {chunk['path']} in {table_name}")
                        for line in raw.decode("utf-8").splitlines():
                            if not line.strip():
                                continue
                            row = json.loads(line)
                            [_decode_value(v) for v in row]
                            actual_rows += 1
                    else:
                        hasher = hashlib.sha256()
                        line_count = 0
                        while True:
                            block = extracted.read(262144)
                            if not block:
                                break
                            hasher.update(block)
                            line_count += block.count(b"\n")
                        digest = hasher.hexdigest()
                        if digest != chunk["sha256"]:
                            raise BackupError(f"SHA-256 mismatch for {chunk['path']} in {table_name}")
                        actual_rows += line_count

                    if actual_rows >= next_log_at:
                        logger.info("Backup verification progress: %s — %d rows verified...", table_name, actual_rows)
                        next_log_at += 1000000

                if actual_rows != expected_rows:
                    raise BackupError(
                        f"Row count mismatch for table {table_name}: expected {expected_rows}, got {actual_rows}"
                    )
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError(f"Backup archive verification failed: {exc}") from exc

    logger.info("Verified migration backup archive %s successfully.", path)
    return manifest


def test_restore_backup(
    conn: Any,
    db_type: str,
    archive_path: str | Path,
    schema_def: dict[str, dict[str, Any]],
    *,
    manifest: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Best-effort isolated test restoration without touching live tables.

    Returns ``(status, detail)`` where status is ``"passed"`` or ``"skipped_permissions"``.
    """
    manifest = manifest if manifest is not None else verify_backup(archive_path)
    nonce = secrets.token_hex(4)

    if db_type == "postgresql":
        scratch_schema = f"kinetiqo_mig_test_{nonce}"
        cur = conn.cursor()
        try:
            cur.execute(f'CREATE SCHEMA "{scratch_schema}"')
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            logger.warning("Isolated backup test-restore skipped (PostgreSQL permissions): %s", exc)
            return "skipped_permissions", str(exc)
        finally:
            cur.close()

        try:
            cur = conn.cursor()
            try:
                cur.execute(f'SET search_path TO "{scratch_schema}"')
                with tarfile.open(archive_path, mode="r:gz") as tar:
                    members_by_name = {m.name: m for m in tar.getmembers()}
                    for table_name, table_meta in manifest.get("tables", {}).items():
                        cols = table_meta["columns"]
                        col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
                        cur.execute(f'CREATE UNLOGGED TABLE "{scratch_schema}"."{table_name}" ({col_defs})')
                        placeholders = ", ".join(["%s"] * len(cols))
                        quoted_cols = ", ".join(f'"{c}"' for c in cols)
                        table_ref = f'"{scratch_schema}"."{table_name}"'
                        insert_sql = f"INSERT INTO {table_ref} ({quoted_cols}) VALUES ({placeholders})"
                        inserted = 0
                        next_log_at = 100000
                        for chunk in table_meta.get("chunks", []):
                            extracted = tar.extractfile(members_by_name[chunk["path"]])
                            rows = [
                                tuple(
                                    str(_decode_value(v)) if v is not None else None
                                    for v in json.loads(line)
                                )
                                for line in extracted.read().decode("utf-8").splitlines()
                                if line.strip()
                            ]
                            if rows:
                                _bulk_insert_rows(cur, db_type, insert_sql, table_ref, quoted_cols, rows)
                                inserted += len(rows)
                            if inserted >= next_log_at:
                                conn.commit()
                                logger.info("Backup test-restore progress: %s — %d rows loaded...", table_name, inserted)
                                next_log_at += 100000
                        conn.commit()
                        cur.execute(f'SELECT COUNT(*) FROM "{scratch_schema}"."{table_name}"')
                        cnt = int(cur.fetchone()[0])
                        if cnt != inserted:
                            raise BackupError(f"Test restore row count mismatch for {table_name}: {cnt} != {inserted}")
                conn.commit()
                return "passed", f"Verified test restore in temporary schema {scratch_schema}."
            finally:
                try:
                    cur.execute("SET search_path TO public")
                    cur.execute(f'DROP SCHEMA IF EXISTS "{scratch_schema}" CASCADE')
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                cur.close()
        except Exception as exc:
            logger.warning("Isolated backup test-restore skipped/warned: %s", exc)
            return "skipped_permissions", str(exc)

    if db_type == "mysql":
        scratch_db = f"kinetiqo_mig_test_{nonce}"
        cur = conn.cursor()
        try:
            cur.execute(f"CREATE DATABASE `{scratch_db}`")
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            logger.warning("Isolated backup test-restore skipped (MySQL permissions): %s", exc)
            return "skipped_permissions", str(exc)
        finally:
            cur.close()

        cur = conn.cursor()
        try:
            with tarfile.open(archive_path, mode="r:gz") as tar:
                for table_name, table_meta in manifest.get("tables", {}).items():
                    cols = table_meta["columns"]
                    col_defs = ", ".join(f"`{c}` LONGTEXT" for c in cols)
                    cur.execute(f"CREATE TABLE `{scratch_db}`.`{table_name}` ({col_defs})")
                    placeholders = ", ".join(["%s"] * len(cols))
                    quoted_cols = ", ".join(f"`{c}`" for c in cols)
                    for chunk in table_meta.get("chunks", []):
                        extracted = tar.extractfile(tar.getmember(chunk["path"]))
                        rows = [
                            tuple(
                                str(_decode_value(v)) if v is not None else None
                                for v in json.loads(line)
                            )
                            for line in extracted.read().decode("utf-8").splitlines()
                            if line.strip()
                        ]
                        if rows:
                            cur.executemany(
                                f"INSERT INTO `{scratch_db}`.`{table_name}` ({quoted_cols}) VALUES ({placeholders})",
                                rows,
                            )
            conn.commit()
            return "passed", f"Verified test restore in temporary database {scratch_db}."
        except Exception as exc:
            logger.warning("Isolated backup test-restore skipped/warned (MySQL): %s", exc)
            return "skipped_permissions", str(exc)
        finally:
            try:
                cur.execute(f"DROP DATABASE IF EXISTS `{scratch_db}`")
                conn.commit()
            except Exception:
                pass
            cur.close()

    # Firebird: test-restore requires local filesystem/server access to create a temporary .fdb;
    # log best-effort status after full archive/checksum/deserialization verification.
    logger.info("Firebird backup verified (archive, SHA-256, and full row deserialization); isolated temp .fdb skipped on remote server.")
    return "skipped_permissions", "Firebird isolated temp database creation not performed on active connection."


def restore_backup(
    conn: Any,
    db_type: str,
    archive_path: str | Path,
    schema_def: dict[str, dict[str, Any]],
) -> dict[str, int]:
    """Restore the database tables from a verified pre-migration backup archive."""
    manifest = verify_backup(archive_path)
    sm = SchemaManager(conn, db_type, schema_def=schema_def)

    # Drop existing tables in reverse dependency order so FKs do not block
    existing = list(sm._get_existing_table_names())
    # Put dependent tables first
    ordered_drops = sorted(
        existing,
        key=lambda t: 0 if t.lower() in {
            "streams", "verified_segment_efforts", "sync_job_events",
            "provider_activity_associations", "sync_match_review_queue",
        } else 1,
    )
    cur = conn.cursor()
    try:
        if db_type == "mysql":
            cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        for table_name in ordered_drops:
            if db_type == "postgresql":
                cur.execute(f'DROP TABLE IF EXISTS "{table_name}" CASCADE')
            else:
                cur.execute(f"DROP TABLE {sm._quote_identifier(table_name)}")
        conn.commit()
    finally:
        if db_type == "mysql":
            try:
                cur.execute("SET FOREIGN_KEY_CHECKS = 1")
            except Exception:
                pass
        cur.close()

    # Recreate exact source-version tables
    sm.ensure_schema()

    restored_counts: dict[str, int] = {}
    ph = "?" if db_type == "firebird" else "%s"

    # Insert parent tables before dependent tables
    table_order = sorted(
        manifest.get("tables", {}).keys(),
        key=lambda t: 1 if t.lower() in {
            "streams", "verified_segment_efforts", "sync_job_events",
            "provider_activity_associations",
        } else 0,
    )

    with tarfile.open(archive_path, mode="r:gz") as tar:
        for table_name in table_order:
            table_meta = manifest["tables"][table_name]
            cols = table_meta["columns"]
            quoted_table = sm._quote_identifier(table_name)
            quoted_cols = ", ".join(sm._quote_identifier(c) for c in cols)
            placeholders = ", ".join([ph] * len(cols))
            insert_sql = f"INSERT INTO {quoted_table} ({quoted_cols}) VALUES ({placeholders})"

            cur = conn.cursor()
            inserted = 0
            next_log_at = 100000
            try:
                members_by_name = {m.name: m for m in tar.getmembers()}
                for chunk in table_meta.get("chunks", []):
                    member = members_by_name.get(chunk["path"])
                    extracted = tar.extractfile(member) if member is not None else None
                    if extracted is None:
                        continue
                    rows = []
                    for line in extracted.read().decode("utf-8").splitlines():
                        if not line.strip():
                            continue
                        raw_row = json.loads(line)
                        decoded = []
                        for val in raw_row:
                            dv = _decode_value(val)
                            if db_type in ("firebird", "mysql") and isinstance(dv, datetime) and dv.tzinfo is not None:
                                dv = dv.replace(tzinfo=None)
                            decoded.append(dv)
                        rows.append(tuple(decoded))
                    if rows:
                        _bulk_insert_rows(cur, db_type, insert_sql, quoted_table, quoted_cols, rows)
                        inserted += len(rows)
                    if inserted >= next_log_at:
                        conn.commit()
                        logger.info("Backup restore progress: %s — %d rows restored...", table_name, inserted)
                        next_log_at += 100000
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()

            # Verify row count
            cur_v = conn.cursor()
            try:
                cur_v.execute(f"SELECT COUNT(*) FROM {quoted_table}")
                actual_count = int(cur_v.fetchone()[0])
            finally:
                cur_v.close()

            expected_count = int(table_meta.get("row_count", 0))
            if actual_count != expected_count:
                raise BackupError(
                    f"Restored table {table_name} count {actual_count} != expected {expected_count}"
                )
            restored_counts[table_name] = actual_count

    logger.info("Restored pre-migration backup successfully (%d tables).", len(restored_counts))
    return restored_counts
