"""Pause-aware 1 Hz stream resampler for decoded FIT activities."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from kinetiqo.fit.parser import FitActivity, FitEvent, FitRecord

_CONTINUOUS_FLOAT_CHANNELS = ("lat", "lng", "altitude", "speed", "distance", "watts", "temp", "grade_smooth")
_CONTINUOUS_INT_CHANNELS = ("heartrate", "cadence")


def _extract_active_intervals(
    records: list[FitRecord],
    events: list[FitEvent],
) -> list[tuple[int, int]]:
    """Derive active (start_epoch, end_epoch) timer intervals from FIT events and records."""
    if not records:
        return []

    first_sec = int(records[0].timestamp.timestamp())
    last_sec = int(records[-1].timestamp.timestamp())

    timer_events = sorted(
        (ev for ev in events if ev.event in (0, None) and ev.event_type in (0, 1, 4)),
        key=lambda e: int(e.timestamp.timestamp()),
    )

    if not timer_events:
        return [(first_sec, max(first_sec, last_sec))]

    intervals: list[tuple[int, int]] = []
    open_start: int | None = None

    for ev in timer_events:
        sec = int(ev.timestamp.timestamp())
        if ev.event_type == 0:  # start
            if open_start is None:
                open_start = sec
        elif ev.event_type in (1, 4):  # stop / stop_all
            if open_start is not None:
                if sec >= open_start:
                    intervals.append((open_start, sec))
                open_start = None
            elif not intervals and sec >= first_sec:
                intervals.append((first_sec, sec))

    if open_start is not None:
        end_sec = max(open_start, last_sec)
        intervals.append((open_start, end_sec))

    if not intervals:
        return [(first_sec, max(first_sec, last_sec))]

    # Merge touching or overlapping active intervals only
    merged: list[tuple[int, int]] = []
    for start_s, end_s in sorted(intervals):
        if merged and start_s <= merged[-1][1] + 1:
            prev_s, prev_e = merged[-1]
            merged[-1] = (prev_s, max(prev_e, end_s))
        else:
            merged.append((start_s, end_s))
    return merged


def _interp_channel_in_interval(
    interval_secs: list[int],
    sample_by_sec: dict[int, float],
    *,
    round_int: bool = False,
) -> dict[int, float | int | None]:
    """Linearly interpolate a sensor channel strictly within one active interval.

    Leading/trailing missing points outside observed samples in the interval
    are NOT extrapolated across huge gaps, and missing channels remain ``None``.
    """
    if not sample_by_sec:
        return {}

    observed_secs = [s for s in interval_secs if s in sample_by_sec]
    if not observed_secs:
        return {}

    result: dict[int, float | int | None] = {}
    for idx, left_s in enumerate(observed_secs):
        left_val = sample_by_sec[left_s]
        result[left_s] = int(round(left_val)) if round_int else left_val
        if idx + 1 >= len(observed_secs):
            continue
        right_s = observed_secs[idx + 1]
        right_val = sample_by_sec[right_s]
        span = right_s - left_s
        if span <= 1:
            continue
        for step in range(1, span):
            cur_s = left_s + step
            frac = step / span
            interp = left_val + (right_val - left_val) * frac
            result[cur_s] = int(round(interp)) if round_int else interp
    return result


def resample_fit_1hz(fit_activity: FitActivity) -> list[dict[str, Any]]:
    """Resample decoded FIT records onto a 1 Hz grid inside each active timer interval.

    Explicit stop/pause gaps between intervals are never bridged or interpolated.
    Missing sensor channels remain ``None`` rather than fabricated.
    """
    records = sorted(fit_activity.records, key=lambda r: r.timestamp.timestamp())
    if not records:
        return []

    intervals = _extract_active_intervals(records, fit_activity.events)
    if not intervals:
        return []

    # Bucket raw records into nearest integer second inside an active interval
    rows_out: list[dict[str, Any]] = []
    for start_s, end_s in intervals:
        grid = list(range(start_s, end_s + 1))
        if not grid:
            continue

        # Pre-collect observed values strictly from records belonging to this interval
        float_obs: dict[str, dict[int, float]] = {ch: {} for ch in _CONTINUOUS_FLOAT_CHANNELS}
        int_obs: dict[str, dict[int, float]] = {ch: {} for ch in _CONTINUOUS_INT_CHANNELS}

        for rec in records:
            rec_s = int(round(rec.timestamp.timestamp()))
            if not (start_s <= rec_s <= end_s):
                continue
            for ch in _CONTINUOUS_FLOAT_CHANNELS:
                val = getattr(rec, ch)
                if val is not None:
                    float_obs[ch][rec_s] = float(val)
            for ch in _CONTINUOUS_INT_CHANNELS:
                val = getattr(rec, ch)
                if val is not None:
                    int_obs[ch][rec_s] = float(val)

        # Skip empty synthetic interval if it contains zero actual FIT records
        if not any(float_obs.values()) and not any(int_obs.values()):
            continue

        interp_floats = {
            ch: _interp_channel_in_interval(grid, obs, round_int=False)
            for ch, obs in float_obs.items()
            if obs
        }
        interp_ints = {
            ch: _interp_channel_in_interval(grid, obs, round_int=True)
            for ch, obs in int_obs.items()
            if obs
        }

        for sec in grid:
            ts = datetime.fromtimestamp(sec, tz=timezone.utc)
            speed_val = interp_floats.get("speed", {}).get(sec)
            moving_val = True if speed_val is None else (float(speed_val) > 0.25)
            rows_out.append({
                "ts": ts,
                "lat": interp_floats.get("lat", {}).get(sec),
                "lng": interp_floats.get("lng", {}).get(sec),
                "altitude": interp_floats.get("altitude", {}).get(sec),
                "heartrate": interp_ints.get("heartrate", {}).get(sec),
                "cadence": interp_ints.get("cadence", {}).get(sec),
                "speed": speed_val,
                "distance": interp_floats.get("distance", {}).get(sec),
                "watts": interp_floats.get("watts", {}).get(sec),
                "temp": interp_floats.get("temp", {}).get(sec),
                "grade_smooth": interp_floats.get("grade_smooth", {}).get(sec),
                "moving": moving_val,
            })

    return rows_out
