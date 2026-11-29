"""v001: Migrate profile from Strava athlete_id PK to internal profile.id PK."""

from __future__ import annotations

import logging
from typing import Any

from kinetiqo.db.schema import SCHEMA_DEFINITION, SchemaManager

VERSION = "v001"
DESCRIPTION = "Introduce internal profile.id primary key and migrate activity_goals.profile_id"
CHECKSUM = "v001_profile_identity_1"

logger = logging.getLogger("kinetiqo.migrations.v001")


def _drop_pk(cur: Any, db_type: str, table_name: str, constraint_name: str | None = None) -> None:
    if db_type == "mysql":
        cur.execute(f"ALTER TABLE `{table_name}` DROP PRIMARY KEY")
    elif db_type == "postgresql":
        if constraint_name:
            cur.execute(f'ALTER TABLE "{table_name}" DROP CONSTRAINT IF EXISTS "{constraint_name}"')
        else:
            cur.execute(
                "SELECT constraint_name FROM information_schema.table_constraints "
                "WHERE table_schema = 'public' AND table_name = %s AND constraint_type = 'PRIMARY KEY'",
                (table_name,),
            )
            row = cur.fetchone()
            if row and row[0]:
                cur.execute(f'ALTER TABLE "{table_name}" DROP CONSTRAINT "{row[0]}"')
    else:
        cur.execute(
            "SELECT TRIM(RDB$CONSTRAINT_NAME) FROM RDB$RELATION_CONSTRAINTS "
            "WHERE TRIM(RDB$RELATION_NAME) = ? AND RDB$CONSTRAINT_TYPE = 'PRIMARY KEY'",
            (table_name,),
        )
        row = cur.fetchone()
        if row and row[0]:
            cur.execute(f'ALTER TABLE "{table_name}" DROP CONSTRAINT "{row[0]}"')


def apply(conn: Any, db_type: str, context: dict[str, Any]) -> None:
    """Apply v001 profile identity migration."""
    sm = SchemaManager(conn, db_type)
    sm._ensure_table("schema_migrations", SCHEMA_DEFINITION["schema_migrations"])

    profile_cols = {c.lower() for c in sm._get_existing_columns("profile")} if sm._table_exists("profile") else set()
    profile_map: dict[int, int] = {}

    if "profile" in {t.lower() for t in sm._get_existing_table_names()} and "athlete_id" in profile_cols and "id" not in profile_cols:
        logger.info("v001: Migrating profile table from athlete_id PK to internal id PK...")
        cur = conn.cursor()
        try:
            q_prof = sm._quote_identifier("profile")
            q_aid = sm._quote_identifier("athlete_id")
            cur.execute(f"SELECT {q_aid} FROM {q_prof} ORDER BY {q_aid} ASC")
            rows = cur.fetchall()
            for idx, (old_aid,) in enumerate(rows, start=1):
                if old_aid is not None:
                    profile_map[int(old_aid)] = idx

            # Add new profile columns
            new_cols = [
                ("id", "BIGINT", "BIGINT", "BIGINT"),
                ("strava_athlete_id", "BIGINT", "BIGINT", "BIGINT"),
                ("garmin_user_id", "VARCHAR(128)", "TEXT", "VARCHAR(128)"),
                ("sync_settings_json", "TEXT", "TEXT", "BLOB SUB_TYPE TEXT"),
                ("strava_sync_acknowledged_version", "VARCHAR(32)", "TEXT", "VARCHAR(32)"),
                ("strava_sync_acknowledged_at", "TIMESTAMP NULL", "TIMESTAMP WITH TIME ZONE NULL", "TIMESTAMP"),
            ]
            for col_name, t_mysql, t_pg, t_fb in new_cols:
                if col_name.lower() in profile_cols:
                    continue
                q_col = sm._quote_identifier(col_name)
                if db_type == "firebird":
                    cur.execute(f"ALTER TABLE {q_prof} ADD {q_col} {t_fb}")
                elif db_type == "mysql":
                    cur.execute(f"ALTER TABLE {q_prof} ADD COLUMN {q_col} {t_mysql}")
                else:
                    cur.execute(f"ALTER TABLE {q_prof} ADD COLUMN {q_col} {t_pg}")
            conn.commit()

            # Backfill id and strava_athlete_id
            ph = "?" if db_type == "firebird" else "%s"
            q_id = sm._quote_identifier("id")
            q_strava_aid = sm._quote_identifier("strava_athlete_id")
            for old_aid, new_id in profile_map.items():
                cur.execute(
                    f"UPDATE {q_prof} SET {q_id} = {ph}, {q_strava_aid} = {ph} WHERE {q_aid} = {ph}",
                    (new_id, old_aid, old_aid),
                )
            conn.commit()

            # Swap PK to id and make it auto-incrementing
            _drop_pk(cur, db_type, "profile")
            if db_type == "mysql":
                cur.execute("ALTER TABLE `profile` MODIFY COLUMN `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY")
                cur.execute("ALTER TABLE `profile` DROP COLUMN `athlete_id`")
            elif db_type == "postgresql":
                cur.execute('ALTER TABLE "profile" ALTER COLUMN "id" SET NOT NULL')
                cur.execute('ALTER TABLE "profile" ADD PRIMARY KEY ("id")')
                cur.execute('CREATE SEQUENCE IF NOT EXISTS profile_id_seq')
                next_val = max(profile_map.values(), default=0) + 1
                cur.execute("SELECT setval('profile_id_seq', %s, false)", (next_val,))
                cur.execute('ALTER TABLE "profile" ALTER COLUMN "id" SET DEFAULT nextval(\'profile_id_seq\')')
                cur.execute('ALTER TABLE "profile" DROP COLUMN "athlete_id"')
            else:
                cur.execute('ALTER TABLE "profile" ALTER COLUMN "id" SET NOT NULL')
                cur.execute('ALTER TABLE "profile" ADD CONSTRAINT pk_profile PRIMARY KEY ("id")')
                cur.execute('ALTER TABLE "profile" DROP "athlete_id"')
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

        if db_type == "firebird":
            sm._ensure_firebird_sequence_trigger("profile", "profile_id_seq", "profile_bi", "id")
            cur_s = conn.cursor()
            try:
                cur_s.execute(f"ALTER SEQUENCE profile_id_seq RESTART WITH {max(profile_map.values(), default=0)}")
                conn.commit()
            except Exception:
                conn.rollback()
            finally:
                cur_s.close()

    # Ensure profile map is recorded in context for v002
    if not profile_map and sm._table_exists("profile"):
        cur = conn.cursor()
        try:
            q_prof = sm._quote_identifier("profile")
            cur.execute(f"SELECT {sm._quote_identifier('id')}, {sm._quote_identifier('strava_athlete_id')} FROM {q_prof}")
            for pid, said in cur.fetchall():
                if said is not None:
                    profile_map[int(said)] = int(pid)
        finally:
            cur.close()
    context["profile_map"] = profile_map

    # Migrate activity_goals.athlete_id -> activity_goals.profile_id
    if sm._table_exists("activity_goals"):
        goal_cols = {c.lower() for c in sm._get_existing_columns("activity_goals")}
        if "athlete_id" in goal_cols and "profile_id" not in goal_cols:
            logger.info("v001: Migrating activity_goals.athlete_id -> profile_id...")
            cur = conn.cursor()
            ph = "?" if db_type == "firebird" else "%s"
            q_goals = sm._quote_identifier("activity_goals")
            try:
                if db_type == "firebird":
                    cur.execute(f'ALTER TABLE {q_goals} ADD "profile_id" BIGINT')
                else:
                    cur.execute(f"ALTER TABLE {q_goals} ADD COLUMN {sm._quote_identifier('profile_id')} BIGINT")
                conn.commit()

                default_pid = next(iter(profile_map.values()), 1)
                cur.execute(f"SELECT DISTINCT {sm._quote_identifier('athlete_id')} FROM {q_goals}")
                for (old_aid,) in cur.fetchall():
                    new_pid = profile_map.get(int(old_aid), default_pid) if old_aid is not None else default_pid
                    cur.execute(
                        f"UPDATE {q_goals} SET {sm._quote_identifier('profile_id')} = {ph} "
                        f"WHERE {sm._quote_identifier('athlete_id')} = {ph}",
                        (new_pid, old_aid),
                    )
                conn.commit()

                _drop_pk(cur, db_type, "activity_goals", "pk_activity_goals")
                if db_type == "firebird":
                    cur.execute('ALTER TABLE "activity_goals" ALTER COLUMN "profile_id" SET NOT NULL')
                    cur.execute('ALTER TABLE "activity_goals" ADD CONSTRAINT pk_activity_goals PRIMARY KEY ("profile_id", "activity_type_id")')
                    cur.execute('ALTER TABLE "activity_goals" DROP "athlete_id"')
                elif db_type == "mysql":
                    cur.execute("ALTER TABLE `activity_goals` MODIFY COLUMN `profile_id` BIGINT NOT NULL")
                    cur.execute("ALTER TABLE `activity_goals` ADD CONSTRAINT pk_activity_goals PRIMARY KEY (profile_id, activity_type_id)")
                    cur.execute("ALTER TABLE `activity_goals` DROP COLUMN `athlete_id`")
                else:
                    cur.execute('ALTER TABLE "activity_goals" ALTER COLUMN "profile_id" SET NOT NULL')
                    cur.execute('ALTER TABLE "activity_goals" ADD CONSTRAINT pk_activity_goals PRIMARY KEY ("profile_id", "activity_type_id")')
                    cur.execute('ALTER TABLE "activity_goals" DROP COLUMN "athlete_id"')
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
