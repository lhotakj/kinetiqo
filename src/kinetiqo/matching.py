"""Deterministic confidence matching & duplicate merge logic across Garmin and Strava activities."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from kinetiqo.providers.models import ProviderActivity
from kinetiqo.sync_settings import MatchingSettings

MatchOutcomeKind = Literal["exact_external_id", "auto_matched", "ambiguous", "unmatched"]

_SPORT_FAMILY: dict[str, str] = {
    "Ride": "cycling",
    "VirtualRide": "cycling",
    "MountainBikeRide": "cycling",
    "GravelRide": "cycling",
    "EBikeRide": "cycling",
    "EMountainBikeRide": "cycling",
    "Run": "running",
    "VirtualRun": "running",
    "TrailRun": "running",
    "Walk": "walking",
    "Hike": "walking",
    "Swim": "swimming",
    "NordicSki": "skiing",
    "BackcountrySki": "skiing",
    "AlpineSki": "skiing",
    "Snowboard": "skiing",
    "Rowing": "rowing",
}


def _to_utc_ts(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters between two WGS84 coordinates."""
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * (math.sin(dl / 2) ** 2)
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def sports_compatible(sport_a: str | None, sport_b: str | None) -> bool:
    """Return True if two activity sports belong to the same physiological sport family."""
    a = str(sport_a or "").strip()
    b = str(sport_b or "").strip()
    if not a or not b:
        return True
    if a == b:
        return True
    fam_a = _SPORT_FAMILY.get(a, a.lower())
    fam_b = _SPORT_FAMILY.get(b, b.lower())
    return fam_a == fam_b


@dataclass
class MatchCandidate:
    """Scored local database activity candidate."""

    local_activity: dict[str, Any]
    local_id: int
    score: float
    time_diff_s: float
    distance_diff_pct: float
    duration_diff_pct: float
    gps_start_diff_m: float | None = None


@dataclass
class MatchDecision:
    """Result of evaluating one remote activity against local warehouse activities."""

    outcome: MatchOutcomeKind
    matched_activity: dict[str, Any] | None = None
    matched_id: int | None = None
    score: float = 0.0
    candidates: list[MatchCandidate] | None = None
    reason: str = ""


def _provider_conflict(candidate: dict[str, Any], incoming: ProviderActivity) -> bool:
    """Protect against linking two activities that already own conflicting external IDs."""
    if incoming.provider == "garmin":
        existing_gid = candidate.get("garmin_activity_id")
        if existing_gid and str(existing_gid) != str(incoming.external_id):
            return True
    elif incoming.provider == "strava":
        existing_sid = candidate.get("strava_activity_id")
        if existing_sid and str(existing_sid) != str(incoming.external_id):
            return True
    return False


def score_match_candidate(
    incoming: ProviderActivity,
    candidate: dict[str, Any],
    settings: MatchingSettings,
) -> MatchCandidate | None:
    """Compute a normalized [0.0, 1.0] confidence score between *incoming* and a local row."""
    if _provider_conflict(candidate, incoming):
        return None

    in_ts = incoming.start_date.timestamp()
    cand_ts = _to_utc_ts(candidate.get("start_date"))
    if cand_ts is None:
        return None
    time_diff_s = abs(in_ts - cand_ts)
    max_time = float(max(settings.start_tolerance_seconds, 1))
    if time_diff_s > float(settings.start_tolerance_seconds):
        return None

    in_sport = incoming.sport
    cand_sport = candidate.get("sport") or candidate.get("type")
    if settings.sport_match_mode == "exact_sport":
        if str(in_sport or "").strip() != str(cand_sport or "").strip():
            return None
    elif settings.sport_match_mode == "canonical_group":
        if not sports_compatible(in_sport, cand_sport):
            return None

    in_dist = float(incoming.distance or 0.0)
    cand_dist = float(candidate.get("distance") or 0.0)
    max_dist_ref = max(in_dist, cand_dist, 1.0)
    distance_diff_pct = (abs(in_dist - cand_dist) / max_dist_ref) * 100.0 if (in_dist > 0 or cand_dist > 0) else 0.0
    max_distance_pct = float(settings.max_distance_difference_pct)
    if distance_diff_pct > max_distance_pct:
        return None

    in_dur = float(incoming.elapsed_time or incoming.moving_time or 0)
    cand_dur = float(candidate.get("elapsed_time") or candidate.get("moving_time") or 0)
    max_dur_ref = max(in_dur, cand_dur, 1.0)
    duration_diff_pct = (abs(in_dur - cand_dur) / max_dur_ref) * 100.0 if (in_dur > 0 or cand_dur > 0) else 0.0
    end_diff_s = abs((in_ts + in_dur) - (cand_ts + cand_dur))
    max_duration_pct = float(settings.max_duration_difference_pct)
    if (
        settings.end_tolerance_seconds > 0
        and end_diff_s > float(settings.end_tolerance_seconds)
        and duration_diff_pct > max_duration_pct
    ):
        return None

    # Weighted sub-scores (softens small clock-skew within tolerance while rewarding alignment)
    time_score = max(0.0, 1.0 - 0.5 * (time_diff_s / max_time))
    # Keep the original 25% scoring scale even when a stricter candidate
    # rejection limit is configured (notably the 5% outbound duplicate guard).
    dist_score = max(0.0, 1.0 - (distance_diff_pct / max(max_distance_pct, 25.0)))
    dur_score = max(0.0, 1.0 - (duration_diff_pct / max(max_duration_pct, 25.0)))
    sport_score = 1.0 if in_sport == cand_sport else 0.85

    score = (0.45 * time_score) + (0.25 * dist_score) + (0.20 * dur_score) + (0.10 * sport_score)

    gps_diff: float | None = None
    c_lat = candidate.get("start_lat")
    c_lng = candidate.get("start_lng")
    if (
        incoming.start_lat is not None
        and incoming.start_lng is not None
        and c_lat is not None
        and c_lng is not None
    ):
        gps_diff = haversine_meters(incoming.start_lat, incoming.start_lng, float(c_lat), float(c_lng))
        if gps_diff <= 150.0:
            score = min(1.0, score + 0.05)
        elif gps_diff > 2000.0:
            score = max(0.0, score - 0.15)

    local_id = int(candidate.get("id") or candidate.get("activity_id") or 0)
    return MatchCandidate(
        local_activity=candidate,
        local_id=local_id,
        score=round(score, 4),
        time_diff_s=round(time_diff_s, 2),
        distance_diff_pct=round(distance_diff_pct, 2),
        duration_diff_pct=round(duration_diff_pct, 2),
        gps_start_diff_m=round(gps_diff, 1) if gps_diff is not None else None,
    )


def find_activity_match(
    incoming: ProviderActivity,
    local_candidates: list[dict[str, Any]],
    settings: MatchingSettings,
) -> MatchDecision:
    """Match an incoming remote activity against local warehouse rows."""
    # Step 1: exact external ID lookup
    if settings.use_external_id_fast_path:
        for row in local_candidates:
            if incoming.provider == "garmin" and str(row.get("garmin_activity_id") or "") == str(incoming.external_id):
                lid = int(row.get("id") or row.get("activity_id") or 0)
                return MatchDecision(
                    outcome="exact_external_id",
                    matched_activity=row,
                    matched_id=lid,
                    score=1.0,
                    reason="Exact garmin_activity_id match",
                )
            if incoming.provider == "strava" and str(row.get("strava_activity_id") or "") == str(incoming.external_id):
                lid = int(row.get("id") or row.get("activity_id") or 0)
                return MatchDecision(
                    outcome="exact_external_id",
                    matched_activity=row,
                    matched_id=lid,
                    score=1.0,
                    reason="Exact strava_activity_id match",
                )

    # Step 2: fuzzy multi-signal matching
    scored: list[MatchCandidate] = []
    for row in local_candidates:
        mc = score_match_candidate(incoming, row, settings)
        if mc is not None:
            scored.append(mc)

    if not scored:
        return MatchDecision(outcome="unmatched", reason="No candidate within tolerances.")

    scored.sort(key=lambda c: (-c.score, c.local_id))
    best = scored[0]
    auto_threshold = float(settings.confidence_threshold)
    review_floor = max(0.35, auto_threshold - 0.30)

    if best.score >= auto_threshold:
        if (
            len(scored) > 1
            and (best.score - scored[1].score) < float(settings.minimum_candidate_margin)
            and scored[1].score >= review_floor
        ):
            return MatchDecision(
                outcome="ambiguous",
                score=best.score,
                candidates=scored[:5],
                reason=f"Multiple close candidates (top scores {best.score:.2f} vs {scored[1].score:.2f}).",
            )
        return MatchDecision(
            outcome="auto_matched",
            matched_activity=best.local_activity,
            matched_id=best.local_id,
            score=best.score,
            candidates=[best],
            reason=f"Auto-matched with confidence {best.score:.2f}.",
        )

    if best.score >= review_floor:
        return MatchDecision(
            outcome="ambiguous",
            score=best.score,
            candidates=scored[:5],
            reason=f"Confidence {best.score:.2f} falls in review band [{review_floor:.2f}, {auto_threshold:.2f}).",
        )

    return MatchDecision(
        outcome="unmatched",
        score=best.score,
        candidates=scored[:3],
        reason=f"Best score {best.score:.2f} below review threshold.",
    )
