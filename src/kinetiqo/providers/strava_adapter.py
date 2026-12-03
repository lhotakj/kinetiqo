"""Read-only Strava provider adapter wrapping StravaClient for v2 sync engine."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from kinetiqo.providers.base import ProviderAdapter
from kinetiqo.providers.models import (
    NormalizedActivity,
    ProviderActivity,
    ProviderCapabilities,
)

logger = logging.getLogger("kinetiqo")


def _parse_iso_dt(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if dt.timestamp() <= 0:
        return datetime(1970, 1, 1, 0, 0, 1, tzinfo=timezone.utc)
    return dt


class StravaReadOnlyAdapter(ProviderAdapter):
    """Ingest-only adapter for Strava API v3 (never uploads or pushes changes to Strava)."""

    name = "strava"
    capabilities = ProviderCapabilities(
        can_read_activities=True,
        can_read_streams=True,
        can_read_fit=False,
        can_upload_fit=False,
        can_update_metadata=False,
        can_delete_activity=False,
    )

    def __init__(self, client: Any) -> None:
        self.client = client

    def _to_provider_activity(self, raw: dict[str, Any]) -> ProviderActivity:
        latlng = raw.get("start_latlng") or []
        start_lat = float(latlng[0]) if isinstance(latlng, list) and len(latlng) >= 2 and latlng[0] is not None else None
        start_lng = float(latlng[1]) if isinstance(latlng, list) and len(latlng) >= 2 and latlng[1] is not None else None
        visibility = None
        if raw.get("private") is True:
            visibility = "only_me"
        elif raw.get("visibility"):
            visibility = str(raw["visibility"])

        return ProviderActivity(
            provider="strava",
            external_id=str(raw["id"]),
            start_date=_parse_iso_dt(raw["start_date"]),
            sport=str(raw.get("sport_type") or raw.get("type") or "Workout"),
            name=str(raw.get("name") or "Unnamed Activity"),
            distance=float(raw.get("distance") or 0.0),
            moving_time=int(raw.get("moving_time") or 0),
            elapsed_time=int(raw.get("elapsed_time") or raw.get("moving_time") or 0),
            total_elevation_gain=float(raw.get("total_elevation_gain") or 0.0),
            description=raw.get("description"),
            commute=raw.get("commute"),
            visibility=visibility,
            gear_id=raw.get("gear_id"),
            average_speed=float(raw.get("average_speed") or 0.0),
            max_speed=float(raw.get("max_speed") or 0.0),
            average_heartrate=raw.get("average_heartrate"),
            max_heartrate=raw.get("max_heartrate"),
            average_cadence=raw.get("average_cadence"),
            average_watts=raw.get("average_watts"),
            max_watts=raw.get("max_watts"),
            weighted_average_watts=raw.get("weighted_average_watts"),
            calories=raw.get("calories"),
            kilojoules=raw.get("kilojoules"),
            average_temp=raw.get("average_temp"),
            elev_high=raw.get("elev_high"),
            elev_low=raw.get("elev_low"),
            device_watts=raw.get("device_watts"),
            has_heartrate=raw.get("has_heartrate"),
            workout_type=raw.get("workout_type"),
            achievement_count=raw.get("achievement_count"),
            pr_count=raw.get("pr_count"),
            suffer_score=raw.get("suffer_score"),
            start_lat=start_lat,
            start_lng=start_lng,
            has_fit=False,
            has_streams=True,
            extra={"raw": raw},
        )

    def list_activities(
        self,
        *,
        after_epoch: int | None = None,
        before_epoch: int | None = None,
        limit: int | None = None,
    ) -> list[ProviderActivity]:
        raw_list = self.client.get_activities(after=after_epoch, before=before_epoch) or []
        if limit is not None and limit > 0:
            raw_list = raw_list[:limit]
        return [self._to_provider_activity(item) for item in raw_list]

    def fetch_activity(
        self,
        external_id: str,
        *,
        summary_hint: ProviderActivity | None = None,
    ) -> NormalizedActivity:
        summary = summary_hint
        raw_detail: dict[str, Any] | None = None
        if summary is None or summary.description is None or summary.calories is None:
            if hasattr(self.client, "get_activity"):
                try:
                    raw_detail = self.client.get_activity(external_id)
                except Exception as exc:
                    logger.debug("Strava detail fetch failed for %s: %s", external_id, exc)
        if raw_detail:
            summary = self._to_provider_activity(raw_detail)
        elif summary is None:
            raise ValueError(f"Strava activity {external_id} summary could not be loaded.")

        streams = self.client.get_activity_streams(external_id) or {}
        return NormalizedActivity(summary=summary, streams=streams)

    def verify_connection(self) -> dict[str, Any]:
        athlete = self.client.get_athlete() or {}
        return {
            "provider": "strava",
            "connected": bool(athlete.get("id")),
            "external_user_id": str(athlete.get("id") or ""),
            "display_name": f"{athlete.get('firstname', '')} {athlete.get('lastname', '')}".strip(),
        }
