"""Typed, versioned synchronization settings schema and validation for Kinetiqo."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SYNC_SETTINGS_SCHEMA_VERSION = 2

STRAVA_RISK_POLICY_VERSION = "2026-06-01"

METADATA_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "sport",
    "gear_id",
    "workout_type",
    "commute",
    "visibility",
)

GARMIN_WRITABLE_METADATA_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "sport",
    "gear_id",
    "commute",
    "visibility",
)

NUMERIC_METRIC_FIELDS: tuple[str, ...] = (
    "distance",
    "total_elevation_gain",
    "elev_high",
    "elev_low",
    "moving_time",
    "elapsed_time",
    "average_speed",
    "max_speed",
    "average_heartrate",
    "max_heartrate",
    "average_watts",
    "max_watts",
    "weighted_average_watts",
    "average_cadence",
    "calories",
    "kilojoules",
    "average_temp",
)

STREAM_CHANNELS: tuple[str, ...] = (
    "gps",
    "altitude",
    "heartrate",
    "cadence",
    "speed",
    "distance",
    "watts",
    "temp",
    "grade_smooth",
    "moving",
)

MetadataRule = Literal["source", "target", "skip"]
MetricRule = Literal["source", "target", "higher", "lower"]
StreamRule = Literal["import_if_missing", "always_overwrite", "keep_target", "skip"]
DeletionRule = Literal["keep", "delete"]
AiDataSource = Literal["garmin_mcp", "kinetiqo_mcp"]
SyncDirectionKey = Literal["garmin_to_kinetiqo", "strava_to_kinetiqo", "kinetiqo_to_garmin"]
SyncStepKey = Literal[
    "garmin_to_kinetiqo",
    "strava_to_kinetiqo",
    "kinetiqo_to_garmin",
    "add_weather_info",
    "run_agent",
    "update_strava_description",
]

DEFAULT_SYNC_DIRECTION_ORDER: tuple[SyncDirectionKey, ...] = (
    "garmin_to_kinetiqo",
    "strava_to_kinetiqo",
    "kinetiqo_to_garmin",
)

ALL_SYNC_STEPS: tuple[SyncStepKey, ...] = (
    "garmin_to_kinetiqo",
    "strava_to_kinetiqo",
    "kinetiqo_to_garmin",
    "add_weather_info",
    "run_agent",
    "update_strava_description",
)

DEFAULT_SYNC_ORDER: tuple[SyncStepKey, ...] = ALL_SYNC_STEPS

_CRON_RE = re.compile(r"^\s*(\S+\s+){4}\S+\s*$")


def _default_metadata_rules(rule: MetadataRule) -> dict[str, MetadataRule]:
    return {field_name: rule for field_name in METADATA_FIELDS}


def _default_garmin_write_metadata_rules(rule: MetadataRule) -> dict[str, MetadataRule]:
    return {field_name: rule for field_name in GARMIN_WRITABLE_METADATA_FIELDS}


def _default_metric_rules(rule: MetricRule) -> dict[str, MetricRule]:
    return {field_name: rule for field_name in NUMERIC_METRIC_FIELDS}


def _default_stream_rules(rule: StreamRule) -> dict[str, StreamRule]:
    return {channel: rule for channel in STREAM_CHANNELS}


def _validate_cron_expression(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    if not _CRON_RE.match(cleaned):
        raise ValueError(
            "Schedule must be empty (disabled) or a valid 5-field cron expression (e.g. '*/15 * * * *')."
        )
    return cleaned


class GarminProviderSettings(BaseModel):
    """Garmin provider enablement, schedules, pacing, and upload controls."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    official_personal_api_enabled: bool = True
    unofficial_connect_enabled: bool = True
    incremental_schedule: str = "*/15 * * * *"
    full_reconciliation_days: int = Field(default=30, ge=1, le=3650)
    retry_limit: int = Field(default=5, ge=0, le=20)
    upload_missing_activities: bool = True
    continue_after_failed_upload: bool = True
    upload_delay_seconds: float = Field(default=2.0, ge=0.0, le=60.0)
    max_uploads_per_run: int = Field(default=25, ge=0, le=1000)
    request_pacing_seconds: float = Field(default=0.5, ge=0.0, le=30.0)

    @field_validator("incremental_schedule")
    @classmethod
    def check_schedule(cls, value: str) -> str:
        return _validate_cron_expression(value)


class StravaProviderSettings(BaseModel):
    """Strava provider enablement (read-only ingestion) and schedules."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    direction: Literal["strava_to_kinetiqo"] = "strava_to_kinetiqo"
    incremental_schedule: str = "*/15 * * * *"
    full_reconciliation_days: int = Field(default=30, ge=1, le=3650)
    request_pacing_seconds: float = Field(default=0.5, ge=0.0, le=30.0)

    @field_validator("incremental_schedule")
    @classmethod
    def check_schedule(cls, value: str) -> str:
        return _validate_cron_expression(value)


class ProvidersSettings(BaseModel):
    """Container for provider-specific synchronization settings."""

    model_config = ConfigDict(extra="forbid")

    garmin: GarminProviderSettings = Field(default_factory=GarminProviderSettings)
    strava: StravaProviderSettings = Field(default_factory=StravaProviderSettings)


class MatchingSettings(BaseModel):
    """Activity matching tolerances, confidence thresholds, and upload gate."""

    model_config = ConfigDict(extra="forbid")

    use_external_id_fast_path: bool = True
    sport_match_mode: Literal["canonical_group", "exact_sport", "any"] = "canonical_group"
    start_tolerance_seconds: int = Field(default=60, ge=0, le=86400)
    end_tolerance_seconds: int = Field(default=120, ge=0, le=86400)
    max_distance_difference_pct: float = Field(default=25.0, ge=0.0, le=100.0)
    max_duration_difference_pct: float = Field(default=25.0, ge=0.0, le=100.0)
    confidence_threshold: float = Field(default=0.85, ge=0.1, le=1.0)
    minimum_candidate_margin: float = Field(default=0.15, ge=0.0, le=1.0)
    outbound_start_tolerance_seconds: int = Field(default=180, ge=0, le=1800)
    outbound_end_tolerance_seconds: int = Field(default=240, ge=0, le=3600)
    outbound_max_distance_difference_pct: float = Field(default=5.0, ge=0.0, le=100.0)
    outbound_max_duration_difference_pct: float = Field(default=15.0, ge=0.0, le=100.0)
    outbound_exact_confidence_threshold: float = Field(default=0.70, ge=0.0, le=1.0)
    outbound_min_confidence: float = Field(default=0.60, ge=0.0, le=1.0)
    outbound_time_fallback_seconds: int = Field(default=180, ge=0, le=1800)
    wait_for_ambiguous_matches_before_garmin_uploads: bool = False


class IngestionDirectionSettings(BaseModel):
    """Conflict, stream, missing-activity, and deletion rules for an ingestion direction."""

    model_config = ConfigDict(extra="forbid")

    metadata: dict[str, MetadataRule] = Field(default_factory=lambda: _default_metadata_rules("source"))
    metrics: dict[str, MetricRule] = Field(default_factory=lambda: _default_metric_rules("source"))
    streams: dict[str, StreamRule] = Field(default_factory=lambda: _default_stream_rules("always_overwrite"))
    deletion: DeletionRule = "keep"
    source_only_action: Literal["import", "skip"] = "import"
    target_only_action: Literal["keep", "delete"] = "keep"

    @model_validator(mode="after")
    def ensure_all_keys_present(self) -> "IngestionDirectionSettings":
        unknown_meta = set(self.metadata) - set(METADATA_FIELDS)
        if unknown_meta:
            raise ValueError(f"Unsupported metadata field(s): {sorted(unknown_meta)}")
        unknown_metrics = set(self.metrics) - set(NUMERIC_METRIC_FIELDS)
        if unknown_metrics:
            raise ValueError(f"Unsupported metric field(s): {sorted(unknown_metrics)}")
        unknown_streams = set(self.streams) - set(STREAM_CHANNELS)
        if unknown_streams:
            raise ValueError(f"Unsupported stream channel(s): {sorted(unknown_streams)}")

        default_meta = self.metadata.get("name", "source")
        for field_name in METADATA_FIELDS:
            self.metadata.setdefault(field_name, default_meta)
        default_metric = self.metrics.get("distance", "source")
        for field_name in NUMERIC_METRIC_FIELDS:
            self.metrics.setdefault(field_name, default_metric)
        default_stream = self.streams.get("gps", "always_overwrite")
        for channel in STREAM_CHANNELS:
            self.streams.setdefault(channel, default_stream)
        return self


class KinetiqoToGarminDirectionSettings(BaseModel):
    """Rules for Kinetiqo -> Garmin uploads and metadata-only updates."""

    model_config = ConfigDict(extra="forbid")

    metadata: dict[str, MetadataRule] = Field(
        default_factory=lambda: _default_garmin_write_metadata_rules("source")
    )
    deletion: DeletionRule = "keep"
    source_only_action: Literal["upload", "skip"] = "upload"
    replace_existing_garmin_fit: Literal[False] = False

    @model_validator(mode="after")
    def ensure_all_keys_present(self) -> "KinetiqoToGarminDirectionSettings":
        unknown_meta = set(self.metadata) - set(GARMIN_WRITABLE_METADATA_FIELDS)
        if unknown_meta:
            raise ValueError(
                f"Unsupported Garmin writable metadata field(s): {sorted(unknown_meta)}"
            )
        for field_name in GARMIN_WRITABLE_METADATA_FIELDS:
            self.metadata.setdefault(field_name, "source")
        return self


def _default_garmin_to_kinetiqo() -> IngestionDirectionSettings:
    meta = _default_metadata_rules("source")
    meta["name"] = "target"
    return IngestionDirectionSettings(metadata=meta)


def _default_strava_to_kinetiqo() -> IngestionDirectionSettings:
    meta = _default_metadata_rules("target")
    meta["name"] = "source"
    return IngestionDirectionSettings(
        metadata=meta,
        metrics=_default_metric_rules("target"),
        streams=_default_stream_rules("import_if_missing"),
        deletion="keep",
        source_only_action="import",
        target_only_action="keep",
    )


def _default_kinetiqo_to_garmin() -> KinetiqoToGarminDirectionSettings:
    meta = _default_garmin_write_metadata_rules("source")
    meta["sport"] = "target"
    return KinetiqoToGarminDirectionSettings(metadata=meta)


class DirectionsSettings(BaseModel):
    """Per-direction conflict resolution and deletion policies."""

    model_config = ConfigDict(extra="forbid")

    garmin_to_kinetiqo: IngestionDirectionSettings = Field(default_factory=_default_garmin_to_kinetiqo)
    strava_to_kinetiqo: IngestionDirectionSettings = Field(default_factory=_default_strava_to_kinetiqo)
    kinetiqo_to_garmin: KinetiqoToGarminDirectionSettings = Field(default_factory=_default_kinetiqo_to_garmin)


class WeatherStepOptions(BaseModel):
    """Per-step flags for the Add weather info workflow step."""

    model_config = ConfigDict(extra="forbid")

    skip_on_full_sync: bool = True
    resync_weather: bool = False


class RunAgentStepOptions(BaseModel):
    """Per-step flags for the Run agent workflow step."""

    model_config = ConfigDict(extra="forbid")

    retrigger_ai_agents: bool = False


class StepOptionsSettings(BaseModel):
    """Profile-persisted per-step configuration flags for workflow steps."""

    model_config = ConfigDict(extra="forbid")

    add_weather_info: WeatherStepOptions = Field(default_factory=WeatherStepOptions)
    run_agent: RunAgentStepOptions = Field(default_factory=RunAgentStepOptions)


def _default_step_enabled() -> dict[SyncStepKey, bool]:
    return {step_key: True for step_key in ALL_SYNC_STEPS}


class SyncSettings(BaseModel):
    """Top-level profile-scoped synchronization and AI data-source settings."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=SYNC_SETTINGS_SCHEMA_VERSION, ge=1)
    ai_data_source: AiDataSource = "garmin_mcp"
    garmin_mcp_unlock_all_tools: bool = False
    sync_order: list[SyncStepKey] = Field(
        default_factory=lambda: list(DEFAULT_SYNC_ORDER)
    )
    step_enabled: dict[SyncStepKey, bool] = Field(default_factory=_default_step_enabled)
    step_options: StepOptionsSettings = Field(default_factory=StepOptionsSettings)
    providers: ProvidersSettings = Field(default_factory=ProvidersSettings)
    matching: MatchingSettings = Field(default_factory=MatchingSettings)
    directions: DirectionsSettings = Field(default_factory=DirectionsSettings)

    @field_validator("step_enabled", mode="before")
    @classmethod
    def check_step_enabled(cls, value: Any) -> dict[SyncStepKey, bool]:
        defaults: dict[SyncStepKey, bool] = _default_step_enabled()
        if value is None:
            return defaults
        if not isinstance(value, dict):
            raise ValueError("step_enabled must be a mapping of sync step keys to booleans.")
        allowed = set(ALL_SYNC_STEPS)
        for raw_key, raw_val in value.items():
            key = str(raw_key)
            if key not in allowed:
                raise ValueError(f"Unsupported step_enabled key: {key!r}")
            defaults[key] = bool(raw_val)  # type: ignore[index]
        return defaults

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_direction_order(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        copied = dict(data)
        changed = False
        if "direction_order" in copied:
            legacy = copied.pop("direction_order")
            if "sync_order" not in copied and isinstance(legacy, (list, tuple)):
                merged: list[str] = [str(v) for v in legacy]
                for extra_step in ("add_weather_info", "run_agent", "update_strava_description"):
                    if extra_step not in merged:
                        merged.append(extra_step)
                copied["sync_order"] = merged
            copied["schema_version"] = SYNC_SETTINGS_SCHEMA_VERSION
            changed = True
        elif copied.get("schema_version") == 1:
            if isinstance(copied.get("sync_order"), (list, tuple)):
                merged = [str(v) for v in copied["sync_order"]]
                if "update_strava_description" not in merged:
                    merged.append("update_strava_description")
                    copied["sync_order"] = merged
            copied["schema_version"] = SYNC_SETTINGS_SCHEMA_VERSION
            changed = True
        return copied if changed else data

    @field_validator("sync_order", mode="before")
    @classmethod
    def check_sync_order(cls, value: Any) -> list[SyncStepKey]:
        if value is None:
            return list(DEFAULT_SYNC_ORDER)
        if not isinstance(value, (list, tuple)):
            raise ValueError("sync_order must be a list of sync step keys.")
        allowed = set(ALL_SYNC_STEPS)
        seen: set[str] = set()
        items: list[str] = []
        for raw_item in value:
            key = str(raw_item)
            if key not in allowed:
                raise ValueError(f"Unsupported sync_order step: {key!r}")
            if key in seen:
                raise ValueError(f"Duplicate sync_order step: {key!r}")
            seen.add(key)
            items.append(key)
        return items  # type: ignore[return-value]


def default_sync_settings(*, strava_enabled: bool = False) -> SyncSettings:
    """Return a validated default :class:`SyncSettings` instance."""
    settings = SyncSettings()
    settings.providers.strava.enabled = bool(strava_enabled)
    return settings


def parse_sync_settings(raw: Any, *, strava_enabled_fallback: bool = False) -> SyncSettings:
    """Parse and migrate a JSON string or dict into a validated :class:`SyncSettings`."""
    if raw is None or raw == "":
        return default_sync_settings(strava_enabled=strava_enabled_fallback)
    if isinstance(raw, SyncSettings):
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
    elif isinstance(raw, dict):
        parsed = raw
    else:
        raise ValueError("sync_settings must be a JSON object or string.")
    if not isinstance(parsed, dict):
        raise ValueError("sync_settings JSON root must be an object.")
    return SyncSettings.model_validate(parsed)


def serialize_sync_settings(settings: SyncSettings) -> str:
    """Serialize validated :class:`SyncSettings` to compact canonical JSON."""
    return json.dumps(settings.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False)
