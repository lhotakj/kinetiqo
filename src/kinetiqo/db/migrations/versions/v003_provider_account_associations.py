"""v003: Introduce provider_accounts, provider_activity_associations, and match review queue."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from kinetiqo.db.schema import SCHEMA_DEFINITION, SchemaManager

VERSION = "v003"
DESCRIPTION = "Create provider_accounts, provider_activity_associations, and sync_match_review_queue and backfill Strava links"
CHECKSUM = "v003_provider_accounts_1"

logger = logging.getLogger("kinetiqo.migrations.v003")


def apply(conn: Any, db_type: str, context: dict[str, Any]) -> None:
    """Apply v003 provider account and activity association tables."""
    sm = SchemaManager(conn, db_type)
    for table_name in ("provider_accounts", "provider_activity_associations", "sync_match_review_queue"):
        sm._ensure_table(table_name, SCHEMA_DEFINITION[table_name])
        if db_type == "firebird" and "firebird_sequence" in SCHEMA_DEFINITION[table_name]:
            seq_name, trig_name, col_name = SCHEMA_DEFINITION[table_name]["firebird_sequence"]
            sm._ensure_firebird_sequence_trigger(table_name, seq_name, trig_name, col_name)

    # Backfill active Strava provider_account & provider_activity_associations for existing Strava profiles
    if not sm._table_exists("profile"):
        return

    ph = "?" if db_type == "firebird" else "%s"
    now = datetime.now(timezone.utc)
    db_now = now.replace(tzinfo=None) if db_type in ("firebird", "mysql") else now
    is_active_val = 1 if db_type == "firebird" else True

    cur = conn.cursor()
    try:
        cur.execute(
            f"SELECT {sm._quote_identifier('id')}, {sm._quote_identifier('strava_athlete_id')}, "
            f"{sm._quote_identifier('first_name')}, {sm._quote_identifier('last_name')} "
            f"FROM {sm._quote_identifier('profile')}"
        )
        profiles = cur.fetchall()

        for pid, strava_aid, fname, lname in profiles:
            if strava_aid is None:
                continue
            cur.execute(
                f"SELECT {sm._quote_identifier('id')} FROM {sm._quote_identifier('provider_accounts')} "
                f"WHERE {sm._quote_identifier('profile_id')} = {ph} "
                f"AND {sm._quote_identifier('provider')} = {ph} "
                f"AND {sm._quote_identifier('external_account_id')} = {ph}",
                (pid, "strava", str(strava_aid)),
            )
            existing_acc = cur.fetchone()
            if existing_acc:
                acc_id = int(existing_acc[0])
            else:
                display = f"{fname or ''} {lname or ''}".strip() or f"Strava {strava_aid}"
                cur.execute(
                    f"INSERT INTO {sm._quote_identifier('provider_accounts')} "
                    f"({sm._quote_identifier('profile_id')}, {sm._quote_identifier('provider')}, "
                    f"{sm._quote_identifier('external_account_id')}, {sm._quote_identifier('display_name')}, "
                    f"{sm._quote_identifier('status')}, {sm._quote_identifier('is_active')}, "
                    f"{sm._quote_identifier('created_at')}, {sm._quote_identifier('updated_at')}) "
                    f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                    (pid, "strava", str(strava_aid), display, "active", is_active_val, db_now, db_now),
                )
                cur.execute(
                    f"SELECT {sm._quote_identifier('id')} FROM {sm._quote_identifier('provider_accounts')} "
                    f"WHERE {sm._quote_identifier('profile_id')} = {ph} "
                    f"AND {sm._quote_identifier('provider')} = {ph} "
                    f"AND {sm._quote_identifier('external_account_id')} = {ph}",
                    (pid, "strava", str(strava_aid)),
                )
                acc_id = int(cur.fetchone()[0])

            # Backfill associations for existing Strava activities
            if db_type in ("postgresql", "mysql"):
                cur.execute(
                    f"INSERT INTO {sm._quote_identifier('provider_activity_associations')} "
                    f"({sm._quote_identifier('profile_id')}, {sm._quote_identifier('provider_account_id')}, "
                    f"{sm._quote_identifier('provider')}, {sm._quote_identifier('external_activity_id')}, "
                    f"{sm._quote_identifier('activity_id')}, {sm._quote_identifier('sync_status')}, "
                    f"{sm._quote_identifier('retry_count')}, {sm._quote_identifier('created_at')}, "
                    f"{sm._quote_identifier('updated_at')}) "
                    f"SELECT {ph}, {ph}, {ph}, CAST(a.{sm._quote_identifier('strava_activity_id')} AS CHAR(64)), "
                    f"a.{sm._quote_identifier('id')}, {ph}, 0, {ph}, {ph} "
                    f"FROM {sm._quote_identifier('activities')} a "
                    f"WHERE a.{sm._quote_identifier('profile_id')} = {ph} "
                    f"AND a.{sm._quote_identifier('strava_activity_id')} IS NOT NULL "
                    f"AND NOT EXISTS ("
                    f"SELECT 1 FROM {sm._quote_identifier('provider_activity_associations')} p "
                    f"WHERE p.{sm._quote_identifier('provider_account_id')} = {ph} "
                    f"AND p.{sm._quote_identifier('external_activity_id')} = CAST(a.{sm._quote_identifier('strava_activity_id')} AS CHAR(64))"
                    f")"
                    if db_type == "mysql"
                    else
                    f"INSERT INTO {sm._quote_identifier('provider_activity_associations')} "
                    f"({sm._quote_identifier('profile_id')}, {sm._quote_identifier('provider_account_id')}, "
                    f"{sm._quote_identifier('provider')}, {sm._quote_identifier('external_activity_id')}, "
                    f"{sm._quote_identifier('activity_id')}, {sm._quote_identifier('sync_status')}, "
                    f"{sm._quote_identifier('retry_count')}, {sm._quote_identifier('created_at')}, "
                    f"{sm._quote_identifier('updated_at')}) "
                    f"SELECT %s, %s, %s, CAST(a.\"strava_activity_id\" AS TEXT), "
                    f"a.\"id\", %s, 0, %s, %s "
                    f"FROM \"activities\" a "
                    f"WHERE a.\"profile_id\" = %s AND a.\"strava_activity_id\" IS NOT NULL "
                    f"AND NOT EXISTS ("
                    f"SELECT 1 FROM \"provider_activity_associations\" p "
                    f"WHERE p.\"provider_account_id\" = %s "
                    f"AND p.\"external_activity_id\" = CAST(a.\"strava_activity_id\" AS TEXT)"
                    f")",
                    (pid, acc_id, "strava", "linked", db_now, db_now, pid, acc_id),
                )
            else:
                cur.execute(
                    f"SELECT {sm._quote_identifier('id')}, {sm._quote_identifier('strava_activity_id')} "
                    f"FROM {sm._quote_identifier('activities')} "
                    f"WHERE {sm._quote_identifier('profile_id')} = {ph} "
                    f"AND {sm._quote_identifier('strava_activity_id')} IS NOT NULL",
                    (pid,),
                )
                act_rows = cur.fetchall()
                for act_id, ext_strava_id in act_rows:
                    cur.execute(
                        f"SELECT 1 FROM {sm._quote_identifier('provider_activity_associations')} "
                        f"WHERE {sm._quote_identifier('provider_account_id')} = {ph} "
                        f"AND {sm._quote_identifier('external_activity_id')} = {ph}",
                        (acc_id, str(ext_strava_id)),
                    )
                    if cur.fetchone():
                        continue
                    cur.execute(
                        f"INSERT INTO {sm._quote_identifier('provider_activity_associations')} "
                        f"({sm._quote_identifier('profile_id')}, {sm._quote_identifier('provider_account_id')}, "
                        f"{sm._quote_identifier('provider')}, {sm._quote_identifier('external_activity_id')}, "
                        f"{sm._quote_identifier('activity_id')}, {sm._quote_identifier('sync_status')}, "
                        f"{sm._quote_identifier('retry_count')}, {sm._quote_identifier('created_at')}, "
                        f"{sm._quote_identifier('updated_at')}) "
                        f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                        (pid, acc_id, "strava", str(ext_strava_id), int(act_id), "linked", 0, db_now, db_now),
                    )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
