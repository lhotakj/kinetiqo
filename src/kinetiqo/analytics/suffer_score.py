"""Heart-rate-based Suffer Score / Relative Effort estimation for Garmin syncs."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Mapping, Sequence

DEFAULT_MAX_HR = 190.0
DEFAULT_RESTING_HR = 50.0
DEFAULT_BANISTER_K = 1.92
MIN_RELIABLE_OBSERVED_MAX_HR = 165.0
MIN_VALID_HR = 30.0
MAX_VALID_HR = 230.0
MAX_SAMPLE_GAP_SECONDS = 15.0


def _to_valid_hr(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < MIN_VALID_HR or num > MAX_VALID_HR:
        return None
    return num


def _to_epoch_seconds(ts_val: Any) -> float | None:
    if ts_val is None or isinstance(ts_val, bool):
        return None
    if isinstance(ts_val, (int, float)):
        num = float(ts_val)
        return num if math.isfinite(num) else None
    if isinstance(ts_val, datetime):
        return ts_val.timestamp()
    if isinstance(ts_val, str):
        raw = ts_val.strip()
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _banister_trimp_rate(
    hr: float,
    hr_rest: float,
    hr_max: float,
    k: float,
) -> float:
    """Return Banister TRIMP effort points per minute at *hr*."""
    if hr <= hr_rest or hr_max <= hr_rest:
        return 0.0
    hr_reserve_fraction = min(1.0, (hr - hr_rest) / (hr_max - hr_rest))
    return hr_reserve_fraction * 0.64 * math.exp(k * hr_reserve_fraction)


def resolve_athlete_max_hr(
    existing_activities: Sequence[Mapping[str, Any]] | None = None,
    *,
    activity_max_hr: float | int | None = None,
    default_max_hr: float = DEFAULT_MAX_HR,
) -> float:
    """Infer a stable athlete Max HR from activity history and the current activity.

    Uses the highest historical recorded ``max_heartrate`` when at least one
    activity reflects genuine near-maximal exertion (>= 165 bpm), otherwise
    falls back to *default_max_hr* (190 bpm) so easy recovery activities do
    not overstate relative intensity.
    """
    act_hr = _to_valid_hr(activity_max_hr) or 0.0
    observed_peak = 0.0
    if existing_activities:
        for row in existing_activities:
            if not isinstance(row, Mapping):
                continue
            cand = _to_valid_hr(row.get("max_heartrate"))
            if cand is not None and cand >= 120.0 and cand > observed_peak:
                observed_peak = cand

    if observed_peak >= MIN_RELIABLE_OBSERVED_MAX_HR:
        return max(observed_peak, act_hr)
    return max(float(default_max_hr), act_hr)


def _iter_hr_samples(
    streams: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
) -> list[tuple[float | None, float]]:
    if not streams:
        return []
    if isinstance(streams, Mapping):
        hr_series = (streams.get("heartrate") or {}).get("data") if isinstance(streams.get("heartrate"), Mapping) else None
        ts_series = (streams.get("time") or {}).get("data") if isinstance(streams.get("time"), Mapping) else None
        if not isinstance(hr_series, Sequence):
            return []
        samples: list[tuple[float | None, float]] = []
        for idx, raw_hr in enumerate(hr_series):
            hr = _to_valid_hr(raw_hr)
            if hr is None:
                continue
            ts_val = ts_series[idx] if isinstance(ts_series, Sequence) and idx < len(ts_series) else None
            samples.append((_to_epoch_seconds(ts_val), hr))
        return samples

    samples = []
    for row in streams:
        if not isinstance(row, Mapping):
            continue
        hr = _to_valid_hr(row.get("heartrate"))
        if hr is None:
            continue
        samples.append((_to_epoch_seconds(row.get("ts")), hr))
    return samples


def compute_garmin_suffer_score(
    *,
    streams: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    average_heartrate: float | int | None = None,
    moving_time: float | int | None = None,
    max_heartrate: float | int | None = None,
    resting_heartrate: float = DEFAULT_RESTING_HR,
    banister_k: float = DEFAULT_BANISTER_K,
) -> int | None:
    """Estimate Strava-compatible Suffer Score using Banister TRIMP from Garmin HR data.

    Prefers 1 Hz stream samples (excluding >15s stop/pause gaps) and falls back
    to summary ``average_heartrate`` and ``moving_time`` if streams are absent.
    Returns ``None`` when no valid heart-rate data is available.
    """
    hr_rest = float(resting_heartrate)
    resolved_max = _to_valid_hr(max_heartrate)
    hr_max = max(hr_rest + 40.0, resolved_max if resolved_max is not None else DEFAULT_MAX_HR)

    hr_samples = _iter_hr_samples(streams)
    if hr_samples:
        total_trimp = 0.0
        prev_ts: float | None = None
        for cur_ts, hr in hr_samples:
            if cur_ts is not None and prev_ts is not None:
                delta = cur_ts - prev_ts
                if delta <= 0:
                    continue
                dt_sec = delta if delta <= MAX_SAMPLE_GAP_SECONDS else 1.0
            else:
                dt_sec = 1.0
            prev_ts = cur_ts
            total_trimp += (dt_sec / 60.0) * _banister_trimp_rate(hr, hr_rest, hr_max, banister_k)

        if total_trimp <= 0.0:
            return None
        return max(1, int(round(total_trimp)))

    avg_hr = _to_valid_hr(average_heartrate)
    try:
        mv_sec = float(moving_time) if moving_time is not None and not isinstance(moving_time, bool) else 0.0
    except (TypeError, ValueError):
        mv_sec = 0.0
    if avg_hr is None or not math.isfinite(mv_sec) or mv_sec <= 0.0:
        return None

    total_trimp = (mv_sec / 60.0) * _banister_trimp_rate(avg_hr, hr_rest, hr_max, banister_k)
    if total_trimp <= 0.0:
        return None
    return max(1, int(round(total_trimp)))
