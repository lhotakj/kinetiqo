"""Historical schema snapshots and structural schema-version detection."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from kinetiqo.db.schema import SCHEMA_DEFINITION, SchemaManager


@dataclass(frozen=True)
class SchemaDetectionResult:
    """Result of inspecting an existing database's structural layout."""

    version: str  # "empty", "legacy_v0", "v1", "v2", "v3", "v4", or "unknown"
    applied_migrations: tuple[str, ...]
    tables: frozenset[str]
    reason: str = ""


def _build_legacy_v0_schema() -> dict[str, dict[str, Any]]:
    """Return the pre-Garmin Strava-centric v0 schema snapshot."""
    snap = copy.deepcopy(SCHEMA_DEFINITION)
    snap.pop("schema_migrations", None)
    snap.pop("provider_accounts", None)
    snap.pop("provider_activity_associations", None)
    snap.pop("sync_match_review_queue", None)

    # Restore v0 profile columns (athlete_id PK)
    snap["profile"]["columns"] = [
        c for c in snap["profile"]["columns"]
        if c["name"] not in {
            "id", "strava_athlete_id", "garmin_user_id", "sync_settings_json",
            "strava_sync_acknowledged_version", "strava_sync_acknowledged_at",
        }
    ]
    snap["profile"]["columns"].insert(
        0, {"name": "athlete_id", "type_mysql": "BIGINT PRIMARY KEY", "type_pg": "BIGINT PRIMARY KEY", "type_firebird": "BIGINT PRIMARY KEY"}
    )
    snap["profile"].pop("firebird_sequence", None)

    # Restore v0 activities columns (activity_id PK, athlete_id)
    snap["activities"]["columns"] = [
        c for c in snap["activities"]["columns"]
        if c["name"] not in {
            "id", "profile_id", "garmin_activity_id", "strava_activity_id",
            "garmin_sync_state", "description", "commute", "visibility",
        }
    ]
    snap["activities"]["columns"].insert(
        1, {"name": "activity_id", "type_mysql": "BIGINT PRIMARY KEY", "type_pg": "BIGINT PRIMARY KEY", "type_firebird": "BIGINT PRIMARY KEY"}
    )
    snap["activities"]["columns"].insert(
        4, {"name": "athlete_id", "type_mysql": "BIGINT", "type_pg": "BIGINT", "type_firebird": "BIGINT"}
    )
    snap["activities"].pop("firebird_sequence", None)
    snap["activities"]["indexes"] = [
        idx for idx in snap["activities"]["indexes"]
        if idx["name"] not in {
            "uq_activities_profile_garmin",
            "uq_activities_profile_strava",
            "idx_activities_profile_start_date",
        }
    ]
    snap["activities"]["indexes"].append({
        "name": "idx_activities_athlete_start_date",
        "def_mysql": "CREATE INDEX idx_activities_athlete_start_date ON activities (athlete_id, start_date DESC)",
        "def_pg": "CREATE INDEX idx_activities_athlete_start_date ON activities (athlete_id, start_date DESC)",
        "def_firebird": 'CREATE DESCENDING INDEX idx_activities_athlete_start_date ON "activities" ("athlete_id", "start_date")',
    })

    # Restore v0 streams
    for col in snap["streams"]["columns"]:
        if col["name"] == "profile_id":
            col["name"] = "athlete_id"
    snap["streams"]["constraints"] = [{
        "name": "fk_activity",
        "def_mysql": "CONSTRAINT fk_activity FOREIGN KEY(activity_id) REFERENCES activities(activity_id) ON DELETE CASCADE",
        "def_pg": "CONSTRAINT fk_activity FOREIGN KEY(activity_id) REFERENCES activities(activity_id) ON DELETE CASCADE",
        "def_firebird": 'CONSTRAINT fk_activity FOREIGN KEY("activity_id") REFERENCES "activities"("activity_id") ON DELETE CASCADE',
    }]

    # Restore v0 activity_goals
    for col in snap["activity_goals"]["columns"]:
        if col["name"] == "profile_id":
            col["name"] = "athlete_id"
    snap["activity_goals"]["constraints"] = [{
        "name": "pk_activity_goals",
        "def_mysql": "CONSTRAINT pk_activity_goals PRIMARY KEY (athlete_id, activity_type_id)",
        "def_pg": "CONSTRAINT pk_activity_goals PRIMARY KEY (athlete_id, activity_type_id)",
        "def_firebird": 'CONSTRAINT pk_activity_goals PRIMARY KEY ("athlete_id", "activity_type_id")',
    }]

    # Restore v0 verified_segment_efforts
    for col in snap["verified_segment_efforts"]["columns"]:
        if col["name"] == "profile_id":
            col["name"] = "athlete_id"
    snap["verified_segment_efforts"]["constraints"] = [{
        "name": "fk_vse_activity",
        "def_mysql": "CONSTRAINT fk_vse_activity FOREIGN KEY(activity_id) REFERENCES activities(activity_id) ON DELETE CASCADE",
        "def_pg": "CONSTRAINT fk_vse_activity FOREIGN KEY(activity_id) REFERENCES activities(activity_id) ON DELETE CASCADE",
        "def_firebird": 'CONSTRAINT fk_vse_activity FOREIGN KEY("activity_id") REFERENCES "activities"("activity_id") ON DELETE CASCADE',
    }]

    return snap


def _build_v1_schema() -> dict[str, dict[str, Any]]:
    """Snapshot after v001_profile_identity (profile.id, before activities.id)."""
    snap = _build_legacy_v0_schema()
    snap["schema_migrations"] = copy.deepcopy(SCHEMA_DEFINITION["schema_migrations"])
    snap["profile"] = copy.deepcopy(SCHEMA_DEFINITION["profile"])
    snap["activity_goals"] = copy.deepcopy(SCHEMA_DEFINITION["activity_goals"])
    return snap


def _build_v2_schema() -> dict[str, dict[str, Any]]:
    """Snapshot after v002_activity_internal_id (activities.id, before provider tables)."""
    snap = copy.deepcopy(SCHEMA_DEFINITION)
    snap.pop("provider_accounts", None)
    snap.pop("provider_activity_associations", None)
    snap.pop("sync_match_review_queue", None)
    return snap


def _build_v3_schema() -> dict[str, dict[str, Any]]:
    """Snapshot after v003_provider_account_associations."""
    return copy.deepcopy(SCHEMA_DEFINITION)


SCHEMA_SNAPSHOTS: dict[str, dict[str, dict[str, Any]]] = {
    "legacy_v0": _build_legacy_v0_schema(),
    "v1": _build_v1_schema(),
    "v2": _build_v2_schema(),
    "v3": _build_v3_schema(),
    "v4": SCHEMA_DEFINITION,
}


def get_schema_for_version(version: str) -> dict[str, dict[str, Any]]:
    """Return the version-specific SCHEMA_DEFINITION snapshot for *version*."""
    if version not in SCHEMA_SNAPSHOTS:
        raise ValueError(f"Unknown schema snapshot version: {version!r}")
    return SCHEMA_SNAPSHOTS[version]


def _get_applied_migrations(conn: Any, db_type: str, tables_lower: set[str]) -> tuple[str, ...]:
    if "schema_migrations" not in tables_lower:
        return ()
    cur = conn.cursor()
    try:
        sm = SchemaManager(conn, db_type)
        tbl = sm._quote_identifier("schema_migrations")
        col_ver = sm._quote_identifier("version")
        col_status = sm._quote_identifier("status")
        cur.execute(f"SELECT {col_ver}, {col_status} FROM {tbl} ORDER BY {col_ver} ASC")
        rows = cur.fetchall()
        return tuple(str(r[0]) for r in rows if str(r[1] or "").lower() == "applied")
    finally:
        cur.close()


def detect_schema_version(conn: Any, db_type: str) -> SchemaDetectionResult:
    """Classify the database into empty, legacy_v0, v1, v2, v3, v4, or unknown."""
    sm = SchemaManager(conn, db_type)
    raw_tables = sm._get_existing_table_names()
    tables_lower = {t.lower() for t in raw_tables}

    if not tables_lower:
        return SchemaDetectionResult("empty", (), frozenset(), "No user tables found.")

    applied = _get_applied_migrations(conn, db_type, tables_lower)

    # Check if core tables exist
    has_activities = "activities" in tables_lower
    has_streams = "streams" in tables_lower
    has_profile = "profile" in tables_lower

    if not (has_activities and has_streams):
        # Partial/unrecognized non-empty schema without core Kinetiqo tables
        return SchemaDetectionResult(
            "unknown",
            applied,
            frozenset(tables_lower),
            "Database has tables but is missing core Kinetiqo tables ('activities'/'streams').",
        )

    act_cols = {c.lower() for c in sm._get_existing_columns("activities")}
    prof_cols = {c.lower() for c in sm._get_existing_columns("profile")} if has_profile else set()

    # Check recognized v4
    if applied == ("v001", "v002", "v003", "v004") and "id" in act_cols and "id" in prof_cols:
        if {"provider_accounts", "provider_activity_associations", "sync_match_review_queue"}.issubset(tables_lower):
            return SchemaDetectionResult("v4", applied, frozenset(tables_lower), "All v4 migrations applied.")

    if "v003" in applied and "id" in act_cols and "id" in prof_cols:
        return SchemaDetectionResult("v3", applied, frozenset(tables_lower), "v003 applied; v004 pending.")

    if "v002" in applied and "id" in act_cols and "id" in prof_cols:
        return SchemaDetectionResult("v2", applied, frozenset(tables_lower), "v002 applied; v003+ pending.")

    if "v001" in applied and "id" in prof_cols and "activity_id" in act_cols:
        return SchemaDetectionResult("v1", applied, frozenset(tables_lower), "v001 applied; v002+ pending.")

    # Structural fingerprint for legacy Strava-centric Kinetiqo databases (no schema_migrations)
    if "activity_id" in act_cols and "id" not in act_cols:
        if not has_profile or "athlete_id" in prof_cols:
            # Verify streams has activity_id
            stream_cols = {c.lower() for c in sm._get_existing_columns("streams")}
            if "activity_id" in stream_cols and "ts" in stream_cols:
                return SchemaDetectionResult(
                    "legacy_v0",
                    applied,
                    frozenset(tables_lower),
                    "Recognized legacy Strava-centric schema (activities.activity_id).",
                )

    # Structural fingerprint for fresh/unversioned v4 schema (if created directly without schema_migrations rows)
    if "id" in act_cols and "profile_id" in act_cols and "id" in prof_cols and "sync_settings_json" in prof_cols:
        if "provider_accounts" in tables_lower and not applied:
            return SchemaDetectionResult(
                "v3",
                applied,
                frozenset(tables_lower),
                "Detected v4-shaped tables without migration markers; finalizing metadata.",
            )

    return SchemaDetectionResult(
        "unknown",
        applied,
        frozenset(tables_lower),
        f"Unrecognized schema layout (activities cols={sorted(act_cols)[:8]}, profile cols={sorted(prof_cols)[:8]}).",
    )
