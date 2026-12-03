"""v002: Migrate activities to auto-incrementing internal id and remap all references."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from kinetiqo.db.schema import SchemaManager

VERSION = "v002"
DESCRIPTION = "Migrate activities to internal id PK, profile_id, provider IDs, metadata columns, and remap dependents"
CHECKSUM = "v002_activity_internal_id_1"

logger = logging.getLogger("kinetiqo.migrations.v002")


def _drop_streams_indexes_and_fks(conn: Any, db_type: str, sm: SchemaManager) -> None:
    cur = conn.cursor()
    try:
        if db_type == "postgresql":
            cur.execute('ALTER TABLE "streams" DROP CONSTRAINT IF EXISTS "fk_activity"')
            for idx in sm._get_existing_index_names("streams"):
                if idx.startswith("idx_streams_"):
                    cur.execute(f'DROP INDEX IF EXISTS "{idx}"')
            if sm._table_exists("verified_segment_efforts"):
                cur.execute('ALTER TABLE "verified_segment_efforts" DROP CONSTRAINT IF EXISTS "fk_vse_activity"')
        elif db_type == "mysql":
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.table_constraints "
                "WHERE table_schema = DATABASE() AND table_name = 'streams' "
                "AND constraint_name = 'fk_activity' AND constraint_type = 'FOREIGN KEY'"
            )
            if cur.fetchone()[0]:
                cur.execute("ALTER TABLE `streams` DROP FOREIGN KEY `fk_activity`")
            for idx in sm._get_existing_index_names("streams"):
                if idx.startswith("idx_streams_"):
                    cur.execute(f"DROP INDEX `{idx}` ON `streams`")
            if sm._table_exists("verified_segment_efforts"):
                cur.execute(
                    "SELECT COUNT(*) FROM information_schema.table_constraints "
                    "WHERE table_schema = DATABASE() AND table_name = 'verified_segment_efforts' "
                    "AND constraint_name = 'fk_vse_activity' AND constraint_type = 'FOREIGN KEY'"
                )
                if cur.fetchone()[0]:
                    cur.execute("ALTER TABLE `verified_segment_efforts` DROP FOREIGN KEY `fk_vse_activity`")
        else:
            cur.execute(
                "SELECT COUNT(*) FROM RDB$RELATION_CONSTRAINTS "
                "WHERE TRIM(RDB$RELATION_NAME) = 'streams' "
                "AND TRIM(RDB$CONSTRAINT_NAME) = 'FK_ACTIVITY' AND RDB$CONSTRAINT_TYPE = 'FOREIGN KEY'"
            )
            if cur.fetchone()[0]:
                cur.execute('ALTER TABLE "streams" DROP CONSTRAINT "fk_activity"')
            for idx in sm._get_existing_index_names("streams"):
                if idx.startswith("idx_streams_"):
                    cur.execute(f'DROP INDEX "{idx}"')
            if sm._table_exists("verified_segment_efforts"):
                cur.execute(
                    "SELECT COUNT(*) FROM RDB$RELATION_CONSTRAINTS "
                    "WHERE TRIM(RDB$RELATION_NAME) = 'verified_segment_efforts' "
                    "AND TRIM(RDB$CONSTRAINT_NAME) = 'FK_VSE_ACTIVITY' AND RDB$CONSTRAINT_TYPE = 'FOREIGN KEY'"
                )
                if cur.fetchone()[0]:
                    cur.execute('ALTER TABLE "verified_segment_efforts" DROP CONSTRAINT "fk_vse_activity"')
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _remap_json_trophy_caches(id_map: dict[int, int], cache_dir: Path | None = None) -> None:
    """Remap local verified_koms.json and verified_trophies.json keys from old Strava IDs to internal IDs."""
    if not id_map:
        return
    from kinetiqo.koms import get_verified_koms_path, get_verified_trophies_path

    targets = [
        (cache_dir / "verified_koms.json") if cache_dir else get_verified_koms_path(),
        (cache_dir / "verified_trophies.json") if cache_dir else get_verified_trophies_path(),
    ]
    for path in targets:
        if not path.exists():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                continue
            remapped: dict[str, Any] = {}
            for key, val in raw.items():
                try:
                    old_id = int(key)
                    new_key = str(id_map.get(old_id, old_id))
                except (ValueError, TypeError):
                    new_key = str(key)
                remapped[new_key] = val
            tmp_path = path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(remapped, indent=2), encoding="utf-8")
            tmp_path.replace(path)
            logger.info("v002: Remapped %d entries in %s.", len(remapped), path)
        except Exception as exc:
            logger.warning("v002: Could not remap cache file %s: %s", path, exc)


def apply(conn: Any, db_type: str, context: dict[str, Any]) -> None:
    """Apply v002 activities internal ID migration."""
    sm = SchemaManager(conn, db_type)
    if not sm._table_exists("activities"):
        return

    act_cols = {c.lower() for c in sm._get_existing_columns("activities")}
    if "id" in act_cols and "activity_id" not in act_cols:
        return

    logger.info("v002: Migrating activities to internal auto-incrementing id PK...")
    profile_map: dict[int, int] = dict(context.get("profile_map") or {})
    default_profile_id = next(iter(profile_map.values()), 1)

    ph = "?" if db_type == "firebird" else "%s"
    q_act = sm._quote_identifier("activities")
    q_streams = sm._quote_identifier("streams")

    # 1. Preflight counts
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT COUNT(*) FROM {q_act}")
        act_count_before = int(cur.fetchone()[0])
        cur.execute(f"SELECT COUNT(*) FROM {q_streams}")
        streams_count_before = int(cur.fetchone()[0])

        # Fetch all old activity_id and athlete_id values in deterministic chronological order
        cur.execute(
            f"SELECT {sm._quote_identifier('activity_id')}, {sm._quote_identifier('athlete_id')} "
            f"FROM {q_act} ORDER BY {sm._quote_identifier('start_date')} ASC, {sm._quote_identifier('activity_id')} ASC"
        )
        old_rows = cur.fetchall()
    finally:
        cur.close()

    id_map: dict[int, int] = {}
    row_profile_map: dict[int, int] = {}
    for seq_idx, (old_aid, old_ath_id) in enumerate(old_rows, start=1):
        old_int = int(old_aid)
        id_map[old_int] = seq_idx
        pid = profile_map.get(int(old_ath_id), default_profile_id) if old_ath_id is not None else default_profile_id
        row_profile_map[old_int] = pid

    logger.info("v002: Preflight counts — activities=%d, streams=%d.", act_count_before, streams_count_before)

    # 2. Drop streams/vse FKs & secondary indexes before bulk-remapping
    _drop_streams_indexes_and_fks(conn, db_type, sm)

    # 3. Create staging mapping table _kinetiqo_id_map
    cur = conn.cursor()
    try:
        q_map = sm._quote_identifier("_kinetiqo_id_map")
        if db_type == "firebird":
            try:
                cur.execute(f"DROP TABLE {q_map}")
                conn.commit()
            except Exception:
                conn.rollback()
            cur.execute(
                f'CREATE TABLE {q_map} ("old_id" BIGINT PRIMARY KEY, "new_id" BIGINT NOT NULL, "profile_id" BIGINT NOT NULL)'
            )
        else:
            cur.execute(f"DROP TABLE IF EXISTS {q_map}")
            cur.execute(
                f"CREATE TABLE {q_map} (old_id BIGINT PRIMARY KEY, new_id BIGINT NOT NULL, profile_id BIGINT NOT NULL)"
            )
        conn.commit()

        map_rows = [(old_id, new_id, row_profile_map[old_id]) for old_id, new_id in id_map.items()]
        for offset in range(0, len(map_rows), 1000):
            batch = map_rows[offset:offset + 1000]
            cur.executemany(
                f"INSERT INTO {q_map} ({sm._quote_identifier('old_id')}, {sm._quote_identifier('new_id')}, {sm._quote_identifier('profile_id')}) "
                f"VALUES ({ph}, {ph}, {ph})",
                batch,
            )
        conn.commit()

        # 4. Add new columns on activities
        new_act_cols = [
            ("id", "BIGINT", "BIGINT", "BIGINT"),
            ("profile_id", "BIGINT", "BIGINT", "BIGINT"),
            ("garmin_activity_id", "VARCHAR(64)", "TEXT", "VARCHAR(64)"),
            ("strava_activity_id", "BIGINT", "BIGINT", "BIGINT"),
            ("garmin_sync_state", "VARCHAR(32)", "TEXT", "VARCHAR(32)"),
            ("description", "TEXT", "TEXT", "BLOB SUB_TYPE TEXT"),
            ("commute", "BOOLEAN", "BOOLEAN", "SMALLINT"),
            ("visibility", "VARCHAR(32)", "TEXT", "VARCHAR(32)"),
        ]
        for col_name, t_mysql, t_pg, t_fb in new_act_cols:
            if col_name.lower() in act_cols:
                continue
            q_col = sm._quote_identifier(col_name)
            if db_type == "firebird":
                cur.execute(f"ALTER TABLE {q_act} ADD {q_col} {t_fb}")
            elif db_type == "mysql":
                cur.execute(f"ALTER TABLE {q_act} ADD COLUMN {q_col} {t_mysql}")
            else:
                cur.execute(f"ALTER TABLE {q_act} ADD COLUMN {q_col} {t_pg}")
        conn.commit()

        # Populate new columns via mapping table
        if db_type == "postgresql":
            cur.execute(
                'UPDATE "activities" a SET '
                '"id" = m."new_id", '
                '"profile_id" = m."profile_id", '
                '"strava_activity_id" = COALESCE(a."strava_activity_id", a."activity_id") '
                'FROM "_kinetiqo_id_map" m WHERE a."activity_id" = m."old_id"'
            )
        elif db_type == "mysql":
            cur.execute(
                "UPDATE activities a JOIN _kinetiqo_id_map m ON a.activity_id = m.old_id "
                "SET a.id = m.new_id, a.profile_id = m.profile_id, "
                "a.strava_activity_id = COALESCE(a.strava_activity_id, a.activity_id)"
            )
        else:
            cur.execute(
                'UPDATE "activities" a SET '
                '"id" = (SELECT m."new_id" FROM "_kinetiqo_id_map" m WHERE m."old_id" = a."activity_id"), '
                '"profile_id" = (SELECT m."profile_id" FROM "_kinetiqo_id_map" m WHERE m."old_id" = a."activity_id"), '
                '"strava_activity_id" = COALESCE(a."strava_activity_id", a."activity_id")'
            )
        conn.commit()

        # 5. Swap PK on activities
        if db_type == "mysql":
            cur.execute("ALTER TABLE `activities` DROP PRIMARY KEY")
            cur.execute("ALTER TABLE `activities` MODIFY COLUMN `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY")
            cur.execute("ALTER TABLE `activities` MODIFY COLUMN `profile_id` BIGINT NOT NULL")
            cur.execute("ALTER TABLE `activities` DROP COLUMN `activity_id`")
            cur.execute("ALTER TABLE `activities` DROP COLUMN `athlete_id`")
        elif db_type == "postgresql":
            cur.execute(
                "SELECT constraint_name FROM information_schema.table_constraints "
                "WHERE table_schema = 'public' AND table_name = 'activities' AND constraint_type = 'PRIMARY KEY'"
            )
            pk_row = cur.fetchone()
            if pk_row and pk_row[0]:
                cur.execute(f'ALTER TABLE "activities" DROP CONSTRAINT "{pk_row[0]}"')
            cur.execute('ALTER TABLE "activities" ALTER COLUMN "id" SET NOT NULL')
            cur.execute('ALTER TABLE "activities" ALTER COLUMN "profile_id" SET NOT NULL')
            cur.execute('ALTER TABLE "activities" ADD PRIMARY KEY ("id")')
            cur.execute("CREATE SEQUENCE IF NOT EXISTS activities_id_seq")
            cur.execute("SELECT setval('activities_id_seq', %s, false)", (len(id_map) + 1,))
            cur.execute('ALTER TABLE "activities" ALTER COLUMN "id" SET DEFAULT nextval(\'activities_id_seq\')')
            cur.execute('DROP INDEX IF EXISTS idx_activities_athlete_start_date')
            cur.execute('ALTER TABLE "activities" DROP COLUMN "activity_id"')
            cur.execute('ALTER TABLE "activities" DROP COLUMN "athlete_id"')
        else:
            cur.execute(
                "SELECT TRIM(RDB$CONSTRAINT_NAME) FROM RDB$RELATION_CONSTRAINTS "
                "WHERE TRIM(RDB$RELATION_NAME) = 'activities' AND RDB$CONSTRAINT_TYPE = 'PRIMARY KEY'"
            )
            pk_row = cur.fetchone()
            if pk_row and pk_row[0]:
                cur.execute(f'ALTER TABLE "activities" DROP CONSTRAINT "{pk_row[0]}"')
            cur.execute('ALTER TABLE "activities" ALTER COLUMN "id" SET NOT NULL')
            cur.execute('ALTER TABLE "activities" ALTER COLUMN "profile_id" SET NOT NULL')
            cur.execute('ALTER TABLE "activities" ADD CONSTRAINT pk_activities PRIMARY KEY ("id")')
            try:
                cur.execute('DROP INDEX "idx_activities_athlete_start_date"')
            except Exception:
                pass
            cur.execute('ALTER TABLE "activities" DROP "activity_id"')
            cur.execute('ALTER TABLE "activities" DROP "athlete_id"')
        conn.commit()

        # 6. Remap streams
        stream_cols = {c.lower() for c in sm._get_existing_columns("streams")}
        if "profile_id" not in stream_cols:
            if db_type == "firebird":
                cur.execute('ALTER TABLE "streams" ADD "profile_id" BIGINT')
            else:
                cur.execute("ALTER TABLE streams ADD COLUMN profile_id BIGINT")
            conn.commit()

        logger.info("v002: Remapping %d stream rows to internal activity IDs...", streams_count_before)
        if db_type == "postgresql":
            cur.execute(
                'UPDATE "streams" s SET "activity_id" = m."new_id", "profile_id" = m."profile_id" '
                'FROM "_kinetiqo_id_map" m WHERE s."activity_id" = m."old_id"'
            )
            cur.execute('ALTER TABLE "streams" DROP COLUMN IF EXISTS "athlete_id"')
        elif db_type == "mysql":
            cur.execute(
                "UPDATE streams s JOIN _kinetiqo_id_map m ON s.activity_id = m.old_id "
                "SET s.activity_id = m.new_id, s.profile_id = m.profile_id"
            )
            if "athlete_id" in stream_cols:
                cur.execute("ALTER TABLE `streams` DROP COLUMN `athlete_id`")
        else:
            # Chunked by activity on Firebird so progress is logged
            for idx, (old_id, new_id) in enumerate(id_map.items(), start=1):
                cur.execute(
                    'UPDATE "streams" SET "activity_id" = ?, "profile_id" = ? WHERE "activity_id" = ?',
                    (new_id, row_profile_map[old_id], old_id),
                )
                if idx % 100 == 0:
                    conn.commit()
                    logger.info("v002: Remapped streams for %d/%d activities...", idx, len(id_map))
            if "athlete_id" in stream_cols:
                cur.execute('ALTER TABLE "streams" DROP "athlete_id"')
        conn.commit()

        # 7. Remap weather
        if sm._table_exists("weather"):
            if db_type == "postgresql":
                cur.execute(
                    'UPDATE "weather" w SET "activity_id" = m."new_id" '
                    'FROM "_kinetiqo_id_map" m WHERE w."activity_id" = m."old_id"'
                )
            elif db_type == "mysql":
                cur.execute(
                    "UPDATE weather w JOIN _kinetiqo_id_map m ON w.activity_id = m.old_id "
                    "SET w.activity_id = m.new_id"
                )
            else:
                for old_id, new_id in id_map.items():
                    cur.execute(
                        'UPDATE "weather" SET "activity_id" = ? WHERE "activity_id" = ?',
                        (new_id, old_id),
                    )
            conn.commit()

        # 8. Remap verified_segment_efforts
        if sm._table_exists("verified_segment_efforts"):
            vse_cols = {c.lower() for c in sm._get_existing_columns("verified_segment_efforts")}
            if "profile_id" not in vse_cols:
                if db_type == "firebird":
                    cur.execute('ALTER TABLE "verified_segment_efforts" ADD "profile_id" BIGINT')
                else:
                    cur.execute("ALTER TABLE verified_segment_efforts ADD COLUMN profile_id BIGINT")
                conn.commit()
            if db_type == "postgresql":
                cur.execute(
                    'UPDATE "verified_segment_efforts" v SET "activity_id" = m."new_id", "profile_id" = m."profile_id" '
                    'FROM "_kinetiqo_id_map" m WHERE v."activity_id" = m."old_id"'
                )
                cur.execute('ALTER TABLE "verified_segment_efforts" DROP COLUMN IF EXISTS "athlete_id"')
            elif db_type == "mysql":
                cur.execute(
                    "UPDATE verified_segment_efforts v JOIN _kinetiqo_id_map m ON v.activity_id = m.old_id "
                    "SET v.activity_id = m.new_id, v.profile_id = m.profile_id"
                )
                if "athlete_id" in vse_cols:
                    cur.execute("ALTER TABLE `verified_segment_efforts` DROP COLUMN `athlete_id`")
            else:
                for old_id, new_id in id_map.items():
                    cur.execute(
                        'UPDATE "verified_segment_efforts" SET "activity_id" = ?, "profile_id" = ? WHERE "activity_id" = ?',
                        (new_id, row_profile_map[old_id], old_id),
                    )
                if "athlete_id" in vse_cols:
                    cur.execute('ALTER TABLE "verified_segment_efforts" DROP "athlete_id"')
            conn.commit()

        # 9. Validate row counts & zero orphan streams
        cur.execute(f"SELECT COUNT(*) FROM {q_act}")
        act_count_after = int(cur.fetchone()[0])
        cur.execute(f"SELECT COUNT(*) FROM {q_streams}")
        streams_count_after = int(cur.fetchone()[0])
        cur.execute(
            f"SELECT COUNT(*) FROM {q_streams} s LEFT JOIN {q_act} a "
            f"ON s.{sm._quote_identifier('activity_id')} = a.{sm._quote_identifier('id')} "
            f"WHERE a.{sm._quote_identifier('id')} IS NULL"
        )
        orphan_streams = int(cur.fetchone()[0])

        if act_count_after != act_count_before or streams_count_after != streams_count_before or orphan_streams != 0:
            raise RuntimeError(
                f"v002 validation failed: activities {act_count_before}->{act_count_after}, "
                f"streams {streams_count_before}->{streams_count_after}, orphan_streams={orphan_streams}"
            )

        # Drop staging map table
        cur.execute(f"DROP TABLE {q_map}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()

    if db_type == "firebird":
        sm._ensure_firebird_sequence_trigger("activities", "activities_id_seq", "activities_bi", "id")
        cur_s = conn.cursor()
        try:
            cur_s.execute(f"ALTER SEQUENCE activities_id_seq RESTART WITH {len(id_map)}")
            conn.commit()
        except Exception:
            conn.rollback()
        finally:
            cur_s.close()

    _remap_json_trophy_caches(id_map, cache_dir=context.get("trophy_cache_dir"))
    context["activity_id_map"] = id_map
    logger.info("v002: Activities internal ID migration complete (%d activities remapped).", len(id_map))
