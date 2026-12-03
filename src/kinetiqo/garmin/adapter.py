"""Unified Garmin provider adapter (Official Personal API + Unofficial Connect fallback & writes)."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Any

from kinetiqo.fit.encoder import encode_fit
from kinetiqo.fit.parser import FitParseError, parse_fit
from kinetiqo.fit.resampler import resample_fit_1hz
from kinetiqo.garmin.personal_api import GarminAuthError, GarminPersonalApiClient
from kinetiqo.garmin.unofficial_connect import GarminDuplicateError, GarminUnofficialClient
from kinetiqo.providers.base import ProviderAdapter
from kinetiqo.providers.models import (
    NormalizedActivity,
    ProviderActivity,
    ProviderCapabilities,
    UploadResult,
)
from kinetiqo.providers.sport_mapping import (
    garmin_to_kinetiqo_sport,
    kinetiqo_to_garmin_fit_sport,
    normalize_garmin_cadence,
)

logger = logging.getLogger("kinetiqo")


def _parse_garmin_dt(raw: Any) -> datetime:
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), tz=timezone.utc)
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    txt = str(raw).strip().replace(" ", "T")
    if not txt.endswith("Z") and "+" not in txt and "-" not in txt[10:]:
        txt += "+00:00"
    dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class GarminAdapter(ProviderAdapter):
    """Garmin provider adapter combining Personal API reads and Connect reads/writes."""

    name = "garmin"

    def __init__(
        self,
        *,
        personal_client: GarminPersonalApiClient | None = None,
        unofficial_client: GarminUnofficialClient | None = None,
        official_enabled: bool = True,
        unofficial_enabled: bool = True,
    ) -> None:
        self.personal_client = personal_client if official_enabled else None
        self.unofficial_client = unofficial_client if unofficial_enabled else None
        self._personal_api_auth_disabled_reason: str | None = None
        can_read_any = bool(self.personal_client or self.unofficial_client)
        can_write = bool(self.unofficial_client)
        self.capabilities = ProviderCapabilities(
            can_read_activities=can_read_any,
            can_read_streams=can_read_any,
            can_read_fit=can_read_any,
            can_upload_fit=can_write,
            can_update_metadata=can_write,
            can_delete_activity=can_write,
        )

    def _handle_personal_api_error(
        self,
        exc: Exception,
        *,
        operation: str,
        external_id: str | None = None,
    ) -> None:
        """Trip a per-run Personal API circuit breaker on 401/403 when Connect fallback exists."""
        if isinstance(exc, GarminAuthError):
            if self.unofficial_client is not None:
                self.personal_client = None
                if self._personal_api_auth_disabled_reason is None:
                    self._personal_api_auth_disabled_reason = str(exc)
                    logger.warning(
                        "Garmin Personal API unauthorized during %s (%s); disabling Personal API for this run "
                        "and falling back to Garmin Connect. Clear Personal API credentials or uncheck "
                        "'Personal API (Primary)' in Sync Options if you only use Garmin Connect SSO.",
                        operation,
                        exc,
                    )
                return
            raise exc
        if operation == "list":
            logger.warning("Garmin Personal API list failed, checking Connect fallback: %s", exc)
        else:
            logger.debug("Garmin Personal API %s failed for %s: %s", operation, external_id or "", exc)

    def _from_connect_json(self, raw: dict[str, Any]) -> ProviderActivity:
        raw_type = raw.get("activityTypeDTO") or raw.get("activityType")
        if isinstance(raw_type, dict):
            type_key = str(raw_type.get("typeKey") or raw.get("activityTypeKey") or "")
        elif isinstance(raw_type, str):
            type_key = raw_type
        else:
            type_key = str(raw.get("activityTypeKey") or "")
        has_explicit_sport = bool(type_key.strip())
        sport = garmin_to_kinetiqo_sport(type_key=type_key)
        privacy = raw.get("privacy") or {}
        vis = privacy.get("typeKey") if isinstance(privacy, dict) else raw.get("privacyType")
        start_raw = raw.get("startTimeGMT") or raw.get("startTimeLocal") or raw.get("startTimeInSeconds")
        start_dt = _parse_garmin_dt(start_raw) if start_raw is not None else datetime.now(timezone.utc)

        cad_raw = raw.get("averageRunningCadenceInStepsPerMinute") or raw.get("averageBikingCadenceInRevPerMinute") or raw.get("averageCadence")
        avg_cadence = normalize_garmin_cadence(cad_raw, sport, from_connect_json=True)

        return ProviderActivity(
            provider="garmin",
            external_id=str(raw.get("activityId") or raw.get("summaryId") or ""),
            start_date=start_dt,
            sport=sport,
            name=str(raw.get("activityName") or raw.get("name") or "Garmin Activity"),
            description=(
                raw.get("description")
                or (raw.get("metadataDTO") or {}).get("description")
                or (raw.get("summaryDTO") or {}).get("description")
            ),
            commute=raw.get("commute"),
            visibility=str(vis) if vis else None,
            distance=float(raw.get("distance") or raw.get("distanceInMeters") or 0.0),
            moving_time=int(round(float(raw.get("movingDuration") or raw.get("duration") or raw.get("durationInSeconds") or 0.0))),
            elapsed_time=int(round(float(raw.get("elapsedDuration") or raw.get("duration") or raw.get("durationInSeconds") or 0.0))),
            total_elevation_gain=float(raw.get("elevationGain") or raw.get("totalElevationGainInMeters") or 0.0),
            average_speed=float(raw.get("averageSpeed") or raw.get("averageSpeedInMetersPerSecond") or 0.0),
            max_speed=float(raw.get("maxSpeed") or raw.get("maxSpeedInMetersPerSecond") or 0.0),
            average_heartrate=raw.get("averageHR") or raw.get("averageHeartRateInBeatsPerMinute"),
            max_heartrate=raw.get("maxHR") or raw.get("maxHeartRateInBeatsPerMinute"),
            average_cadence=avg_cadence,
            average_watts=raw.get("avgPower") or raw.get("averagePowerInWatts"),
            max_watts=raw.get("maxPower"),
            weighted_average_watts=raw.get("normPower"),
            calories=raw.get("calories") or raw.get("activeKilocalories"),
            elev_high=raw.get("maxElevation"),
            elev_low=raw.get("minElevation"),
            has_heartrate=bool(raw.get("averageHR") or raw.get("averageHeartRateInBeatsPerMinute")),
            device_watts=bool(raw.get("avgPower") or raw.get("averagePowerInWatts")),
            start_lat=raw.get("startLatitude") or raw.get("startingLatitudeInDegree"),
            start_lng=raw.get("startLongitude") or raw.get("startingLongitudeInDegree"),
            has_fit=True,
            has_streams=True,
            extra={"raw": raw, "has_explicit_sport": has_explicit_sport},
        )

    def list_activities(
        self,
        *,
        after_epoch: int | None = None,
        before_epoch: int | None = None,
        limit: int | None = None,
    ) -> list[ProviderActivity]:
        items_by_id: dict[str, ProviderActivity] = {}

        # Primary read: Official Personal API when available
        if self.personal_client is not None and after_epoch is not None:
            try:
                for raw in self.personal_client.list_activities_since(
                    after_epoch=after_epoch,
                    before_epoch=before_epoch,
                ):
                    pa = self._from_connect_json(raw)
                    if pa.external_id:
                        items_by_id[pa.external_id] = pa
            except Exception as exc:
                self._handle_personal_api_error(exc, operation="list")

        # Fallback / primary full backfill via Unofficial Connect when configured
        if self.unofficial_client is not None and not items_by_id:
            start_offset = 0
            page_size = min(100, limit or 100)
            while True:
                batch = self.unofficial_client.list_activities(start=start_offset, limit=page_size)
                if not batch:
                    break
                reached_cutoff = False
                for raw in batch:
                    pa = self._from_connect_json(raw)
                    ep = int(pa.start_date.timestamp())
                    if before_epoch is not None and ep > before_epoch:
                        continue
                    if after_epoch is not None and ep < after_epoch:
                        reached_cutoff = True
                        break
                    if pa.external_id and pa.external_id not in items_by_id:
                        items_by_id[pa.external_id] = pa
                    if limit is not None and len(items_by_id) >= limit:
                        break
                if reached_cutoff or len(batch) < page_size or (limit is not None and len(items_by_id) >= limit):
                    break
                start_offset += len(batch)

        return sorted(items_by_id.values(), key=lambda x: x.start_date, reverse=True)

    def find_existing_activities(
        self,
        *,
        after_epoch: int | None = None,
        before_epoch: int | None = None,
        limit: int | None = None,
    ) -> list[ProviderActivity]:
        """List existing Garmin activities for pre-upload deduplication."""
        return self.list_activities(
            after_epoch=after_epoch,
            before_epoch=before_epoch,
            limit=limit,
        )

    def fetch_activity(
        self,
        external_id: str,
        *,
        summary_hint: ProviderActivity | None = None,
    ) -> NormalizedActivity:
        summary = summary_hint
        fit_bytes: bytes | None = None
        fit_sha: str | None = None
        streams: list[dict[str, Any]] | None = None

        # Enrich metadata via Personal API or Connect JSON
        detail_raw: dict[str, Any] | None = None
        if self.personal_client is not None:
            try:
                detail_raw = self.personal_client.get_activity_detail(external_id)
                fit_bytes = self.personal_client.download_fit(external_id)
            except Exception as exc:
                self._handle_personal_api_error(exc, operation="detail/FIT", external_id=external_id)

        if self.unofficial_client is not None:
            if detail_raw is None and (summary is None or summary.description is None):
                try:
                    detail_raw = self.unofficial_client.get_activity_summary(external_id)
                except Exception as exc:
                    logger.debug("Garmin Connect detail failed for %s: %s", external_id, exc)
            if fit_bytes is None:
                try:
                    fit_bytes = self.unofficial_client.download_fit(external_id)
                except Exception as exc:
                    logger.debug("Garmin Connect FIT download failed for %s: %s", external_id, exc)

        if detail_raw:
            detail_summary = self._from_connect_json(detail_raw)
            if summary is None:
                summary = detail_summary
            else:
                if detail_summary.extra.get("has_explicit_sport"):
                    summary.sport = detail_summary.sport
                    summary.extra["has_explicit_sport"] = True
                if not summary.description and detail_summary.description:
                    summary.description = detail_summary.description
                if summary.commute is None and detail_summary.commute is not None:
                    summary.commute = detail_summary.commute
                if summary.visibility is None and detail_summary.visibility is not None:
                    summary.visibility = detail_summary.visibility
                if summary.gear_id is None and detail_summary.gear_id is not None:
                    summary.gear_id = detail_summary.gear_id

        # FIT takes precedence for 1 Hz stream telemetry and physiological averages
        if fit_bytes:
            fit_sha = hashlib.sha256(fit_bytes).hexdigest()
            try:
                parsed_fit = parse_fit(fit_bytes, verify_crc=False)
                streams = resample_fit_1hz(parsed_fit)
                fit_sport = garmin_to_kinetiqo_sport(
                    type_key=parsed_fit.sport_name,
                    fit_sport=parsed_fit.sport,
                    fit_sub_sport=parsed_fit.sub_sport,
                )
                if summary is None:
                    summary = ProviderActivity(
                        provider="garmin",
                        external_id=external_id,
                        start_date=parsed_fit.start_time or datetime.now(timezone.utc),
                        sport=fit_sport,
                        name=f"Garmin {fit_sport}",
                    )
                has_api_sport = bool(summary.extra.get("has_explicit_sport"))
                if parsed_fit.sport is not None and not has_api_sport and (
                    "has_explicit_sport" in summary.extra or not summary.sport or summary.sport == "Workout"
                ):
                    summary.sport = fit_sport
                if parsed_fit.total_distance is not None:
                    summary.distance = parsed_fit.total_distance
                if parsed_fit.total_timer_time is not None:
                    summary.moving_time = int(round(parsed_fit.total_timer_time))
                if parsed_fit.total_elapsed_time is not None:
                    summary.elapsed_time = int(round(parsed_fit.total_elapsed_time))
                if parsed_fit.total_ascent is not None:
                    summary.total_elevation_gain = parsed_fit.total_ascent
                if parsed_fit.avg_speed is not None:
                    summary.average_speed = parsed_fit.avg_speed
                if parsed_fit.max_speed is not None:
                    summary.max_speed = parsed_fit.max_speed
                if parsed_fit.avg_heartrate is not None:
                    summary.average_heartrate = parsed_fit.avg_heartrate
                    summary.has_heartrate = True
                if parsed_fit.max_heartrate is not None:
                    summary.max_heartrate = parsed_fit.max_heartrate
                if parsed_fit.avg_cadence is not None:
                    summary.average_cadence = normalize_garmin_cadence(
                        parsed_fit.avg_cadence, summary.sport, from_connect_json=False
                    )
                if parsed_fit.avg_watts is not None:
                    summary.average_watts = parsed_fit.avg_watts
                    summary.device_watts = True
                if parsed_fit.max_watts is not None:
                    summary.max_watts = parsed_fit.max_watts
                if parsed_fit.normalized_power is not None:
                    summary.weighted_average_watts = parsed_fit.normalized_power
                if parsed_fit.total_calories is not None:
                    summary.calories = parsed_fit.total_calories
            except FitParseError as exc:
                logger.warning("Could not parse Garmin FIT payload for %s: %s", external_id, exc)

        if summary is None:
            raise ValueError(f"Garmin activity {external_id} could not be loaded from API or FIT.")

        return NormalizedActivity(summary=summary, streams=streams, fit_sha256=fit_sha)

    def upload_activity(
        self,
        activity: dict[str, Any],
        streams: list[dict[str, Any]] | dict[str, Any] | None,
    ) -> UploadResult:
        if self.unofficial_client is None:
            raise RuntimeError("Unofficial Garmin Connect client is required to upload activities.")
        sport = str(activity.get("sport") or activity.get("sport_type") or activity.get("type") or "Workout")
        g_sport, g_sub_sport = kinetiqo_to_garmin_fit_sport(sport)
        fit_bytes = encode_fit(
            activity,
            streams,
            garmin_sport=g_sport,
            garmin_sub_sport=g_sub_sport,
        )
        try:
            garmin_id = self.unofficial_client.upload_fit(fit_bytes, filename=f"kinetiqo_{activity.get('id', 'act')}.fit")
            return UploadResult(external_id=garmin_id, status="uploaded")
        except GarminDuplicateError as dup:
            return UploadResult(
                external_id=dup.existing_garmin_id,
                duplicate_existing_id=dup.existing_garmin_id,
                status="duplicate_linked",
                message=str(dup),
            )

    def update_metadata(self, external_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        if self.unofficial_client is None:
            raise RuntimeError("Unofficial Garmin Connect client is required to update Garmin metadata.")
        return self.unofficial_client.update_activity_metadata(external_id, patch)

    def delete_activity(self, external_id: str) -> None:
        if self.unofficial_client is None:
            raise RuntimeError("Unofficial Garmin Connect client is required to delete Garmin activities.")
        self.unofficial_client.delete_activity(external_id)

    def verify_connection(self) -> dict[str, Any]:
        if self.unofficial_client is not None:
            prof = self.unofficial_client.verify_session()
            return {"provider": "garmin", "connected": bool(prof.get("user_id")), **prof}
        if self.personal_client is not None:
            uid = self.personal_client.get_user_id()
            return {"provider": "garmin", "connected": bool(uid), "user_id": uid}
        return {"provider": "garmin", "connected": False}
