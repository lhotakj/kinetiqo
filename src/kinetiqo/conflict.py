"""Per-field metadata, numeric metric, and per-channel stream conflict resolution."""

from __future__ import annotations

from typing import Any

from kinetiqo.providers.models import ProviderName
from kinetiqo.sync_settings import (
    METADATA_FIELDS,
    NUMERIC_METRIC_FIELDS,
    STREAM_CHANNELS,
    IngestionDirectionSettings,
    KinetiqoToGarminDirectionSettings,
    MetadataRule,
    MetricRule,
    StreamRule,
)

# Normalize existing row dictionary aliases vs canonical metadata names
_ROW_KEY_ALIAS: dict[str, str] = {
    "sport": "sport_type",
}


def _read_field(row: dict[str, Any], field_name: str) -> Any:
    if field_name in row and row[field_name] is not None:
        return row[field_name]
    if field_name == "sport":
        return row.get("sport_type") or row.get("type")
    if field_name == "sport_type":
        return row.get("sport") or row.get("type")
    return row.get(field_name)


def _is_non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() != ""
    return True


def _resolve_metadata_value(
    field_name: str,
    rule: MetadataRule,
    source_val: Any,
    target_val: Any,
) -> Any:
    """Resolve one metadata field, guaranteeing NULL/blank never overwrites non-NULL."""
    if rule == "skip":
        return target_val
    if not _is_non_empty(source_val):
        return target_val
    if not _is_non_empty(target_val):
        return source_val
    if rule == "target":
        return target_val
    return source_val


def _resolve_numeric_value(
    rule: MetricRule,
    source_val: Any,
    target_val: Any,
) -> Any:
    """Resolve one numeric summary metric, preserving existing values against NULL."""
    if source_val is None:
        return target_val
    if target_val is None:
        return source_val

    if rule == "source":
        return source_val
    if rule == "target":
        return target_val
    if rule == "higher":
        try:
            return source_val if float(source_val) >= float(target_val) else target_val
        except (TypeError, ValueError):
            return source_val
    if rule == "lower":
        try:
            return source_val if float(source_val) <= float(target_val) else target_val
        except (TypeError, ValueError):
            return source_val
    return source_val


def merge_activity_metadata_and_metrics(
    *,
    existing_target: dict[str, Any] | None,
    incoming_source: dict[str, Any],
    source_provider: ProviderName,
    direction_settings: IngestionDirectionSettings,
) -> dict[str, Any]:
    """Merge *incoming_source* onto *existing_target* for a warehouse ingestion direction."""
    if existing_target is None:
        return dict(incoming_source)

    merged = dict(existing_target)
    if incoming_source.get("garmin_activity_id"):
        merged["garmin_activity_id"] = incoming_source["garmin_activity_id"]
    if incoming_source.get("strava_activity_id"):
        merged["strava_activity_id"] = incoming_source["strava_activity_id"]

    for fname in METADATA_FIELDS:
        rule = direction_settings.metadata.get(fname, "source")
        s_val = _read_field(incoming_source, fname)
        t_val = _read_field(existing_target, fname)
        resolved = _resolve_metadata_value(fname, rule, s_val, t_val)
        if fname == "sport":
            merged["sport_type"] = resolved
            merged["sport"] = resolved
        else:
            merged[fname] = resolved

    for mname in NUMERIC_METRIC_FIELDS:
        rule = direction_settings.metrics.get(mname, "source")
        s_val = incoming_source.get(mname)
        t_val = existing_target.get(mname)
        merged[mname] = _resolve_numeric_value(rule, s_val, t_val)

    for passthrough in ("achievement_count", "pr_count", "suffer_score", "has_heartrate", "device_watts", "workout_type", "trophies"):
        if merged.get(passthrough) is None and incoming_source.get(passthrough) is not None:
            merged[passthrough] = incoming_source[passthrough]
        elif source_provider == "strava" and incoming_source.get(passthrough) is not None:
            merged[passthrough] = incoming_source[passthrough]

    return merged


def build_garmin_metadata_patch(
    *,
    local_source: dict[str, Any],
    remote_garmin_target: dict[str, Any],
    direction_settings: KinetiqoToGarminDirectionSettings,
) -> dict[str, Any]:
    """Compute metadata-only fields to push from Kinetiqo to Garmin Connect."""
    patch: dict[str, Any] = {}
    for fname, rule in direction_settings.metadata.items():
        if rule in ("target", "skip"):
            continue
        s_val = _read_field(local_source, fname)
        t_val = _read_field(remote_garmin_target, fname)
        if not _is_non_empty(s_val):
            continue
        desired = _resolve_metadata_value(fname, rule, s_val, t_val)
        if fname == "description" and isinstance(desired, str):
            desired = desired[:2000]
        if desired != t_val and _is_non_empty(desired):
            patch[fname] = desired
    return patch


def merge_stream_samples(
    *,
    existing_rows: list[dict[str, Any]],
    incoming_rows: list[dict[str, Any]],
    direction_settings: IngestionDirectionSettings,
) -> list[dict[str, Any]]:
    """Merge aligned stream rows on shared ``streams`` storage using per-channel policies."""
    if not existing_rows:
        return list(incoming_rows)
    if not incoming_rows:
        return list(existing_rows)

    def _sec_key(row: dict[str, Any]) -> int | None:
        ts = row.get("ts")
        if ts is None:
            return None
        from datetime import datetime, timezone

        if isinstance(ts, datetime):
            dt = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            return int(round(dt.timestamp()))
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(round(dt.timestamp()))
        except Exception:
            return None

    by_sec: dict[int, dict[str, Any]] = {}
    for row in existing_rows:
        sec = _sec_key(row)
        if sec is not None:
            by_sec[sec] = dict(row)

    for in_row in incoming_rows:
        sec = _sec_key(in_row)
        if sec is None:
            continue
        cur = by_sec.get(sec)
        if cur is None:
            by_sec[sec] = dict(in_row)
            continue

        gps_rule: StreamRule = direction_settings.streams.get("gps", "always_overwrite")
        in_has_gps = in_row.get("lat") is not None and in_row.get("lng") is not None
        cur_has_gps = cur.get("lat") is not None and cur.get("lng") is not None
        if in_has_gps and gps_rule not in ("keep_target", "skip"):
            if gps_rule == "always_overwrite" or (gps_rule == "import_if_missing" and not cur_has_gps):
                cur["lat"], cur["lng"] = in_row["lat"], in_row["lng"]

        for ch in STREAM_CHANNELS:
            if ch == "gps":
                continue
            rule = direction_settings.streams.get(ch, "always_overwrite")
            if rule in ("keep_target", "skip"):
                continue
            s_val = in_row.get(ch)
            t_val = cur.get(ch)
            if s_val is None:
                continue
            if rule == "always_overwrite" or (rule == "import_if_missing" and t_val is None):
                cur[ch] = s_val

        for aux in ("distance", "grade_smooth", "moving"):
            if cur.get(aux) is None and in_row.get(aux) is not None:
                cur[aux] = in_row[aux]

        by_sec[sec] = cur

    return [by_sec[k] for k in sorted(by_sec)]
