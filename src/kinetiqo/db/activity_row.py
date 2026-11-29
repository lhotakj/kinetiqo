"""Shared activity and stream row normalization helpers for database repositories."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any


def parse_activity_start_date(raw: Any) -> datetime:
    """Parse an ISO timestamp or datetime into a timezone-aware UTC datetime."""
    if isinstance(raw, datetime):
        dt = raw
    else:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if dt.timestamp() <= 0:
        return datetime(1970, 1, 1, 0, 0, 1, tzinfo=timezone.utc)
    return dt


def prepare_activity_fields(
    activity: dict[str, Any],
    default_profile_id: int = 1,
    *,
    bool_as_int: bool = False,
) -> dict[str, Any]:
    """Extract normalized database column values from a provider or canonical activity dict."""
    is_internal = bool(activity.get("is_internal_id"))
    internal_id = activity.get("internal_id")
    if internal_id is None and is_internal and activity.get("id") is not None:
        internal_id = int(activity["id"])

    profile_id = activity.get("profile_id")
    if profile_id is None:
        profile_id = default_profile_id
    profile_id = int(profile_id)

    garmin_id = activity.get("garmin_activity_id")
    garmin_id_str = str(garmin_id).strip() if garmin_id not in (None, "") else None

    strava_id = activity.get("strava_activity_id")
    if (
        strava_id is None
        and garmin_id_str is None
        and not is_internal
        and activity.get("id") is not None
        and isinstance(activity.get("athlete"), dict)
    ):
        strava_id = int(activity["id"])
    elif strava_id is not None:
        strava_id = int(strava_id)

    trophies_val = activity.get("trophies")
    if isinstance(trophies_val, dict):
        trophies_val = json.dumps(trophies_val)
    elif not isinstance(trophies_val, str):
        trophies_val = None

    ai_responses_val = activity.get("ai_responses")
    if isinstance(ai_responses_val, dict):
        ai_responses_val = json.dumps(ai_responses_val)
    elif not isinstance(ai_responses_val, str):
        ai_responses_val = None

    def _to_int(v: Any) -> int | None:
        if v is None:
            return None
        return int(round(float(v)))

    def _to_bool(v: Any) -> bool | int | None:
        if v is None:
            return None
        return (1 if v else 0) if bool_as_int else bool(v)

    return {
        "internal_id": int(internal_id) if internal_id is not None else None,
        "profile_id": profile_id,
        "garmin_activity_id": garmin_id_str,
        "strava_activity_id": strava_id,
        "garmin_sync_state": activity.get("garmin_sync_state"),
        "start_date": parse_activity_start_date(activity["start_date"]),
        "name": activity.get("name") or "Unnamed Activity",
        "description": activity.get("description"),
        "sport": activity.get("sport_type") or activity.get("sport") or "Other",
        "commute": _to_bool(activity.get("commute")),
        "visibility": activity.get("visibility"),
        "distance": float(activity.get("distance") or 0.0),
        "moving_time": int(activity.get("moving_time") or 0),
        "elapsed_time": int(activity.get("elapsed_time") or 0),
        "total_elevation_gain": float(activity.get("total_elevation_gain") or 0.0),
        "average_speed": float(activity.get("average_speed") or 0.0),
        "max_speed": float(activity.get("max_speed") or 0.0),
        "average_heartrate": _to_int(activity.get("average_heartrate")),
        "max_heartrate": _to_int(activity.get("max_heartrate")),
        "average_cadence": activity.get("average_cadence"),
        "average_watts": activity.get("average_watts"),
        "max_watts": activity.get("max_watts"),
        "achievement_count": _to_int(activity.get("achievement_count")),
        "average_temp": activity.get("average_temp"),
        "calories": activity.get("calories"),
        "device_watts": _to_bool(activity.get("device_watts")),
        "elev_high": activity.get("elev_high"),
        "elev_low": activity.get("elev_low"),
        "gear_id": activity.get("gear_id"),
        "has_heartrate": _to_bool(activity.get("has_heartrate")),
        "kilojoules": activity.get("kilojoules"),
        "pr_count": _to_int(activity.get("pr_count")),
        "suffer_score": _to_int(activity.get("suffer_score")),
        "weighted_average_watts": activity.get("weighted_average_watts"),
        "workout_type": _to_int(activity.get("workout_type")),
        "trophies": trophies_val,
        "ai_responses": ai_responses_val,
    }


def prepare_stream_rows(
    activity: dict[str, Any],
    streams: dict[str, Any] | list[dict[str, Any]],
    internal_activity_id: int,
    profile_id: int,
    *,
    naive_ts: bool = False,
    bool_as_int: bool = False,
) -> list[tuple[Any, ...]]:
    """Convert Strava-style dict streams or normalized sample dicts into DB row tuples."""
    sport = activity.get("sport_type") or activity.get("sport") or "Other"
    rows: list[tuple[Any, ...]] = []

    if isinstance(streams, list):
        for sample in streams:
            ts = parse_activity_start_date(sample["ts"])
            if naive_ts:
                ts = ts.replace(tzinfo=None)
            mv = sample.get("moving")
            if bool_as_int and mv is not None:
                mv = 1 if mv else 0
            hr = sample.get("heartrate")
            cad = sample.get("cadence")
            rows.append((
                ts,
                int(internal_activity_id),
                sport,
                int(profile_id),
                float(sample["lat"]) if sample.get("lat") is not None else None,
                float(sample["lng"]) if sample.get("lng") is not None else None,
                float(sample["altitude"]) if sample.get("altitude") is not None else None,
                int(round(float(hr))) if hr is not None else None,
                int(round(float(cad))) if cad is not None else None,
                float(sample["speed"]) if sample.get("speed") is not None else None,
                float(sample["distance"]) if sample.get("distance") is not None else None,
                float(sample["watts"]) if sample.get("watts") is not None else None,
                float(sample["temp"]) if sample.get("temp") is not None else None,
                float(sample["grade_smooth"]) if sample.get("grade_smooth") is not None else None,
                mv,
            ))
        return rows

    time_stream = streams.get("time", {}).get("data", [])
    latlng_stream = streams.get("latlng", {}).get("data", [])
    altitude_stream = streams.get("altitude", {}).get("data", [])
    hr_stream = streams.get("heartrate", {}).get("data", [])
    cadence_stream = streams.get("cadence", {}).get("data", [])
    speed_stream = streams.get("velocity_smooth", {}).get("data", [])
    distance_stream = streams.get("distance", {}).get("data", [])
    watts_stream = streams.get("watts", {}).get("data", [])
    temp_stream = streams.get("temp", {}).get("data", [])
    grade_stream = streams.get("grade_smooth", {}).get("data", [])
    moving_stream = streams.get("moving", {}).get("data", [])

    start_date = parse_activity_start_date(activity["start_date"])
    if naive_ts:
        start_date = start_date.replace(tzinfo=None)

    for i, t in enumerate(time_stream):
        ts = start_date + timedelta(seconds=int(t))
        lat, lng = latlng_stream[i] if i < len(latlng_stream) else (None, None)
        mv = moving_stream[i] if i < len(moving_stream) else None
        if bool_as_int and mv is not None:
            mv = 1 if mv else 0
        hr = hr_stream[i] if i < len(hr_stream) else None
        cad = cadence_stream[i] if i < len(cadence_stream) else None
        rows.append((
            ts,
            int(internal_activity_id),
            sport,
            int(profile_id),
            float(lat) if lat is not None else None,
            float(lng) if lng is not None else None,
            altitude_stream[i] if i < len(altitude_stream) else None,
            int(round(float(hr))) if hr is not None else None,
            int(round(float(cad))) if cad is not None else None,
            speed_stream[i] if i < len(speed_stream) else None,
            distance_stream[i] if i < len(distance_stream) else None,
            watts_stream[i] if i < len(watts_stream) else None,
            temp_stream[i] if i < len(temp_stream) else None,
            grade_stream[i] if i < len(grade_stream) else None,
            mv,
        ))
    return rows
