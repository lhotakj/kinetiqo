"""v004: Initialize profile.sync_settings_json, preserve Strava enablement, and seed default profile."""

from __future__ import annotations

import logging
import os
from typing import Any

from kinetiqo.db.schema import SchemaManager
from kinetiqo.sync_settings import default_sync_settings, parse_sync_settings, serialize_sync_settings

VERSION = "v004"
DESCRIPTION = "Initialize sync_settings_json on profile, seed env schedules, and ensure default profile exists"
CHECKSUM = "v004_sync_settings_1"

logger = logging.getLogger("kinetiqo.migrations.v004")


def apply(conn: Any, db_type: str, context: dict[str, Any]) -> None:
    """Apply v004 sync settings initialization."""
    sm = SchemaManager(conn, db_type)
    if not sm._table_exists("profile"):
        return

    ph = "?" if db_type == "firebird" else "%s"
    q_prof = sm._quote_identifier("profile")

    fast_sync_env = (os.getenv("FAST_SYNC") or "").strip()

    cur = conn.cursor()
    try:
        cur.execute(
            f"SELECT {sm._quote_identifier('id')}, {sm._quote_identifier('strava_athlete_id')}, "
            f"{sm._quote_identifier('refresh_token')}, {sm._quote_identifier('sync_settings_json')} "
            f"FROM {q_prof}"
        )
        rows = cur.fetchall()

        if not rows:
            # Fresh database: auto-seed default profile row (id=1) so Garmin-only deployments work immediately
            strava_configured = bool(
                (os.getenv("STRAVA_CLIENT_ID") or "").strip()
                and (os.getenv("STRAVA_CLIENT_SECRET") or "").strip()
                and (os.getenv("STRAVA_REFRESH_TOKEN") or "").strip()
            )
            settings = default_sync_settings(strava_enabled=strava_configured)
            if fast_sync_env:
                try:
                    settings.providers.garmin.incremental_schedule = fast_sync_env
                    settings.providers.strava.incremental_schedule = fast_sync_env
                    settings = parse_sync_settings(settings.model_dump())
                except ValueError:
                    pass
            settings_json = serialize_sync_settings(settings)
            cur.execute(
                f"INSERT INTO {q_prof} ("
                f"{sm._quote_identifier('first_name')}, {sm._quote_identifier('last_name')}, "
                f"{sm._quote_identifier('weight')}, {sm._quote_identifier('gps_simplification')}, "
                f"{sm._quote_identifier('enable_weather_data')}, {sm._quote_identifier('sync_settings_json')}"
                f") VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                ("Athlete", "", 0.0, 0, 0 if db_type == "firebird" else False, settings_json),
            )
            conn.commit()
            logger.info("v004: Auto-seeded default profile row on fresh database.")
            return

        for pid, strava_aid, refresh_tok, raw_settings in rows:
            if hasattr(raw_settings, "read"):
                raw_settings = raw_settings.read()
            if raw_settings and str(raw_settings).strip():
                continue

            # Preserve existing Strava enablement on upgrade without forcing acknowledgement
            had_strava = bool(
                strava_aid is not None
                or (refresh_tok and str(refresh_tok).strip())
                or (os.getenv("STRAVA_REFRESH_TOKEN") or "").strip()
            )
            settings = default_sync_settings(strava_enabled=had_strava)
            if fast_sync_env:
                try:
                    settings.providers.garmin.incremental_schedule = fast_sync_env
                    settings.providers.strava.incremental_schedule = fast_sync_env
                    settings = parse_sync_settings(settings.model_dump())
                except ValueError:
                    pass
            settings_json = serialize_sync_settings(settings)
            cur.execute(
                f"UPDATE {q_prof} SET {sm._quote_identifier('sync_settings_json')} = {ph} "
                f"WHERE {sm._quote_identifier('id')} = {ph}",
                (settings_json, pid),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
