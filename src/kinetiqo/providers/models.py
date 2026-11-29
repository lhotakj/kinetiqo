"""Canonical provider data transfer objects and capabilities."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

ProviderName = Literal["garmin", "strava"]


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declares what operations a provider adapter supports."""

    can_read_activities: bool = True
    can_read_streams: bool = True
    can_read_fit: bool = False
    can_upload_fit: bool = False
    can_update_metadata: bool = False
    can_delete_activity: bool = False


@dataclass
class ProviderActivity:
    """Raw normalized-key activity summary retrieved from a remote provider."""

    provider: ProviderName
    external_id: str
    start_date: datetime
    sport: str
    name: str
    distance: float = 0.0
    moving_time: int = 0
    elapsed_time: int = 0
    total_elevation_gain: float = 0.0
    description: str | None = None
    commute: bool | None = None
    visibility: str | None = None
    gear_id: str | None = None
    average_speed: float = 0.0
    max_speed: float = 0.0
    average_heartrate: float | None = None
    max_heartrate: float | None = None
    average_cadence: float | None = None
    average_watts: float | None = None
    max_watts: float | None = None
    weighted_average_watts: float | None = None
    calories: float | None = None
    kilojoules: float | None = None
    average_temp: float | None = None
    elev_high: float | None = None
    elev_low: float | None = None
    device_watts: bool | None = None
    has_heartrate: bool | None = None
    workout_type: int | None = None
    achievement_count: int | None = None
    pr_count: int | None = None
    suffer_score: int | None = None
    start_lat: float | None = None
    start_lng: float | None = None
    has_fit: bool = False
    has_streams: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class NormalizedActivity:
    """Provider-normalized activity payload ready for warehouse persistence or matching."""

    summary: ProviderActivity
    streams: list[dict[str, Any]] | dict[str, Any] | None = None
    fit_sha256: str | None = None

    def to_repository_dict(
        self,
        *,
        profile_id: int = 1,
        internal_id: int | None = None,
    ) -> dict[str, Any]:
        """Convert this normalized activity into the dict format accepted by DatabaseRepository."""
        s = self.summary
        payload: dict[str, Any] = {
            "profile_id": int(profile_id),
            "name": s.name,
            "description": s.description,
            "sport_type": s.sport,
            "start_date": s.start_date,
            "commute": s.commute,
            "visibility": s.visibility,
            "gear_id": s.gear_id,
            "distance": s.distance,
            "moving_time": s.moving_time,
            "elapsed_time": s.elapsed_time,
            "total_elevation_gain": s.total_elevation_gain,
            "average_speed": s.average_speed,
            "max_speed": s.max_speed,
            "average_heartrate": s.average_heartrate,
            "max_heartrate": s.max_heartrate,
            "average_cadence": s.average_cadence,
            "average_watts": s.average_watts,
            "max_watts": s.max_watts,
            "weighted_average_watts": s.weighted_average_watts,
            "calories": s.calories,
            "kilojoules": s.kilojoules,
            "average_temp": s.average_temp,
            "elev_high": s.elev_high,
            "elev_low": s.elev_low,
            "device_watts": s.device_watts,
            "has_heartrate": s.has_heartrate,
            "workout_type": s.workout_type,
            "achievement_count": s.achievement_count,
            "pr_count": s.pr_count,
            "suffer_score": s.suffer_score,
        }
        if internal_id is not None:
            payload["internal_id"] = int(internal_id)
            payload["id"] = int(internal_id)
            payload["is_internal_id"] = True
        if s.provider == "garmin":
            payload["garmin_activity_id"] = s.external_id
        elif s.provider == "strava":
            payload["strava_activity_id"] = int(s.external_id)
        return payload


@dataclass(frozen=True)
class UploadResult:
    """Result of uploading a FIT activity to a target provider."""

    external_id: str | None
    duplicate_existing_id: str | None = None
    status: str = "uploaded"  # "uploaded" | "duplicate_linked" | "pending"
    message: str = ""
