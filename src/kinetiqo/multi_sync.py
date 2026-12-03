"""Multi-provider bidirectional sync coordinator (Garmin <-> Kinetiqo <- Strava)."""

from __future__ import annotations

import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Generator

from kinetiqo.analytics.suffer_score import (
    compute_garmin_suffer_score,
    resolve_athlete_max_hr,
)
from kinetiqo.conflict import (
    build_garmin_metadata_patch,
    merge_activity_metadata_and_metrics,
    merge_stream_samples,
)
from kinetiqo.fit.encoder import encode_fit
from kinetiqo.fit.validator import FitValidationError, validate_fit_bytes
from kinetiqo.garmin.adapter import GarminAdapter
from kinetiqo.garmin.crypto import (
    decrypt_garmin_secret,
    encrypt_garmin_secret,
    redact_secrets,
    resolve_garmin_key_material,
)
from kinetiqo.garmin.personal_api import (
    GarminApiError,
    GarminAuthError,
    GarminPersonalApiClient,
    GarminRateLimitError,
)
from kinetiqo.garmin.unofficial_connect import GarminUnofficialClient
from kinetiqo.matching import find_activity_match, score_match_candidate
from kinetiqo.providers.models import ProviderActivity
from kinetiqo.providers.sport_mapping import kinetiqo_to_garmin_fit_sport
from kinetiqo.providers.strava_adapter import StravaReadOnlyAdapter
from kinetiqo.sync_settings import DEFAULT_SYNC_ORDER, SyncSettings, parse_sync_settings

logger = logging.getLogger("kinetiqo")


def _activity_start_timestamp(row: dict[str, Any]) -> float:
    """Return a UTC epoch timestamp for sorting activities latest-first."""
    raw = row.get("start_date") or row.get("start_date_local")
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _is_non_retryable_upload_error(exc: BaseException) -> bool:
    """Return True for deterministic upload/FIT errors that will not succeed on retry."""
    if isinstance(exc, (GarminAuthError, FitValidationError, ValueError, TypeError)):
        return True
    if isinstance(exc, GarminApiError) and getattr(exc, "status_code", None) in (
        400, 401, 403, 404, 409, 413, 415, 422,
    ):
        return True
    return False


def _in_epoch_window(row: dict[str, Any], after_epoch: int | None, before_epoch: int | None) -> bool:
    """Return True if *row* start timestamp falls within [after_epoch, before_epoch]."""
    if after_epoch is None and before_epoch is None:
        return True
    ts = _activity_start_timestamp(row)
    if ts <= 0:
        return False
    if after_epoch is not None and ts < float(after_epoch):
        return False
    if before_epoch is not None and ts > float(before_epoch):
        return False
    return True


def _parse_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def build_garmin_adapter_from_account(
    config: Any,
    repo: Any,
    account: dict[str, Any] | None,
    settings: SyncSettings,
    *,
    profile_id: int = 1,
) -> GarminAdapter | None:
    """Decrypt stored Garmin credentials/tokens and construct a live GarminAdapter."""
    if not account or account.get("status") in ("disconnected", "archived"):
        return None

    key_mat = resolve_garmin_key_material(config)
    region = str(account.get("personal_api_region") or "com").strip().lower()
    domain = str(account.get("domain") or ("garmin.cn" if region == "cn" else "garmin.com"))
    account_id = account.get("id") or "primary"

    def _decrypt_with_fallback(cipher: Any) -> str:
        last_err: Exception | None = None
        for aid in ("primary", account_id):
            try:
                return decrypt_garmin_secret(
                    str(cipher),
                    key_mat,
                    profile_id=profile_id,
                    account_id=aid,
                )
            except Exception as err:
                last_err = err
        raise last_err or ValueError("Decryption failed")

    tokens: dict[str, Any] = {}
    if account.get("oauth_tokens_enc"):
        try:
            tokens = _parse_json_dict(_decrypt_with_fallback(account["oauth_tokens_enc"]))
        except Exception as exc:
            logger.warning("Could not decrypt Garmin tokens for account %s: %s", account_id, exc)

    personal_api_payload: dict[str, Any] = {}
    if account.get("personal_api_key_enc"):
        try:
            personal_api_payload = _parse_json_dict(_decrypt_with_fallback(account["personal_api_key_enc"]))
        except Exception as exc:
            logger.warning("Could not decrypt Garmin Personal API key for account %s: %s", account_id, exc)

    def _persist_connect_tokens(new_tokens: dict[str, Any]) -> None:
        if not hasattr(repo, "upsert_provider_account"):
            return
        try:
            enc = encrypt_garmin_secret(
                json.dumps(new_tokens, separators=(",", ":")),
                key_mat,
                profile_id=profile_id,
                account_id="primary",
            )
            repo.upsert_provider_account(
                profile_id=profile_id,
                provider="garmin",
                external_account_id=account.get("external_account_id") or account.get("external_user_id"),
                personal_api_region="cn" if domain == "garmin.cn" else "com",
                status="connected",
                oauth_tokens_enc=enc,
            )
        except Exception as persist_err:
            logger.debug("Non-fatal Garmin token writeback failure: %s", persist_err)

    personal_client: GarminPersonalApiClient | None = None
    personal_tokens = (
        personal_api_payload.get("personal_api")
        if isinstance(personal_api_payload.get("personal_api"), dict)
        else personal_api_payload
    ) or (tokens.get("personal_api") if isinstance(tokens.get("personal_api"), dict) else None)
    pt = personal_tokens if isinstance(personal_tokens, dict) else {}
    has_personal_creds = bool(
        str(pt.get("access_token") or "").strip()
        or str(pt.get("refresh_token") or "").strip()
    )
    if (
        not has_personal_creds
        and account.get("auth_mode") == "official_personal_api"
        and str(tokens.get("access_token") or "").strip()
    ):
        pt = tokens
        has_personal_creds = True
    if settings.providers.garmin.official_personal_api_enabled and has_personal_creds:
        personal_client = GarminPersonalApiClient(
            access_token=str(pt.get("access_token") or ""),
            refresh_token=str(pt.get("refresh_token") or ""),
            client_id=str(getattr(config, "garmin_client_id", "") or ""),
            client_secret=str(getattr(config, "garmin_client_secret", "") or ""),
            domain=domain,
        )

    unofficial_client: GarminUnofficialClient | None = None
    if settings.providers.garmin.unofficial_connect_enabled and (
        tokens.get("oauth1_token")
        or tokens.get("oauth2_token")
        or account.get("password_enc")
        or account.get("credentials_enc")
    ):
        connect_tokens = {
            "oauth1_token": tokens.get("oauth1_token") or {},
            "oauth2_token": tokens.get("oauth2_token") or {},
        }
        unofficial_client = GarminUnofficialClient(
            domain=domain,
            tokens=connect_tokens,
            on_tokens_updated=_persist_connect_tokens,
        )

    if personal_client is None and unofficial_client is None:
        return None

    return GarminAdapter(
        personal_client=personal_client,
        unofficial_client=unofficial_client,
        official_enabled=settings.providers.garmin.official_personal_api_enabled,
        unofficial_enabled=settings.providers.garmin.unofficial_connect_enabled,
    )


class MultiProviderSyncCoordinator:
    """Executes bidirectional Garmin and read-only Strava synchronization workflows."""

    def __init__(
        self,
        config: Any,
        repo: Any,
        *,
        garmin_adapter: GarminAdapter | None = None,
        strava_adapter: StravaReadOnlyAdapter | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.repo = repo
        self.garmin_adapter = garmin_adapter
        self.strava_adapter = strava_adapter
        self.sleep_fn = sleep_fn

    def _get_profile_id(self) -> int:
        prof = self.repo.get_profile() if hasattr(self.repo, "get_profile") else None
        if isinstance(prof, dict) and prof.get("id") is not None:
            return int(prof["id"])
        return 1

    def _get_settings(self, profile_id: int) -> SyncSettings:
        strava_configured = bool(
            getattr(self.config, "strava_client_id", "")
            and getattr(self.config, "strava_refresh_token", "")
        )
        if hasattr(self.repo, "get_sync_settings"):
            raw = self.repo.get_sync_settings(
                profile_id,
                strava_enabled_fallback=strava_configured,
            )
            if isinstance(raw, SyncSettings):
                return raw
            return parse_sync_settings(raw, strava_enabled_fallback=strava_configured)
        return parse_sync_settings(None, strava_enabled_fallback=strava_configured)

    def _get_provider_account_id(self, profile_id: int, provider: str) -> int:
        if not hasattr(self.repo, "get_active_provider_account"):
            return 0
        acct = self.repo.get_active_provider_account(profile_id, provider)
        if isinstance(acct, dict) and acct.get("id") is not None:
            return int(acct["id"])
        return 0

    def _resolve_garmin_adapter(self, profile_id: int, settings: SyncSettings) -> GarminAdapter | None:
        if self.garmin_adapter is not None:
            return self.garmin_adapter
        if not hasattr(self.repo, "get_active_provider_account"):
            return None
        acct = self.repo.get_active_provider_account(profile_id, "garmin")
        if not isinstance(acct, dict):
            return None
        return build_garmin_adapter_from_account(
            self.config,
            self.repo,
            acct,
            settings,
            profile_id=profile_id,
        )

    def _sleep_interruptible(
        self,
        seconds: float,
        should_stop: Callable[[], bool] | None = None,
    ) -> bool:
        """Sleep up to *seconds*, waking early if *should_stop* signals cancellation."""
        if seconds <= 0:
            return bool(should_stop and should_stop())
        if should_stop is None or self.sleep_fn is not time.sleep:
            self.sleep_fn(seconds)
            return bool(should_stop and should_stop())
        deadline = time.monotonic() + float(seconds)
        while True:
            if should_stop():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.sleep_fn(min(0.25, remaining))

    def _normalize_existing_streams(self, internal_id: int) -> list[dict[str, Any]]:
        if not hasattr(self.repo, "get_activity_stream_window"):
            return []
        try:
            rows = self.repo.get_activity_stream_window(
                internal_id,
                columns=[
                    "ts", "lat", "lng", "altitude", "heartrate", "cadence",
                    "speed", "distance", "watts", "temp", "grade_smooth", "moving",
                ],
                max_rows=20000,
            )
            return rows or []
        except Exception:
            return []

    def _ingest_provider(
        self,
        *,
        adapter: Any,
        provider: str,
        direction_settings: Any,
        settings: SyncSettings,
        profile_id: int,
        after_epoch: int | None,
        before_epoch: int | None,
        dry_run: bool,
        pace_seconds: float,
        should_stop: Callable[[], bool] | None = None,
    ) -> Generator[str, None, dict[str, Any]]:
        stats: dict[str, Any] = {
            "provider": provider,
            "fetched": 0,
            "added": 0,
            "updated": 0,
            "matched": 0,
            "review_queued": 0,
            "deleted": 0,
            "warnings": [],
            "dry_run_actions": [],
            "fetch_complete": False,
            "stopped": False,
        }
        if should_stop and should_stop():
            stats["stopped"] = True
            return stats

        try:
            remote_items: list[ProviderActivity] = adapter.list_activities(
                after_epoch=after_epoch,
                before_epoch=before_epoch,
            )
            stats["fetch_complete"] = True
        except Exception as exc:
            stats["warnings"].append(redact_secrets(f"{provider} list_activities failed: {exc}"))
            return stats

        stats["fetched"] = len(remote_items)
        yield f"{provider.capitalize()} -> Kinetiqo: found {len(remote_items)} activity(ies) in window."

        # Load matching window around remote activities
        local_candidates = (
            self.repo.list_activities_for_matching(profile_id)
            if hasattr(self.repo, "list_activities_for_matching")
            else []
        )

        seen_external_ids: set[str] = set()
        total_items = len(remote_items)
        for idx, item in enumerate(remote_items, 1):
            if should_stop and should_stop():
                stats["stopped"] = True
                return stats
            seen_external_ids.add(item.external_id)
            decision = find_activity_match(item, local_candidates, settings.matching)

            if decision.outcome == "ambiguous":
                stats["review_queued"] += 1
                if dry_run:
                    stats["dry_run_actions"].append(f"would queue ambiguous {provider}:{item.external_id}")
                    continue
                if hasattr(self.repo, "enqueue_match_review"):
                    cand_summary = [
                        {
                            "local_id": c.local_id,
                            "score": c.score,
                            "time_diff_s": c.time_diff_s,
                            "distance_diff_pct": c.distance_diff_pct,
                            "name": c.local_activity.get("name"),
                        }
                        for c in (decision.candidates or [])
                    ]
                    prov_acct_id = self._get_provider_account_id(profile_id, provider)
                    self.repo.enqueue_match_review(
                        profile_id=profile_id,
                        provider=provider,
                        provider_account_id=prov_acct_id or None,
                        external_activity_id=item.external_id,
                        candidate_activity_id=decision.candidates[0].local_id if decision.candidates else None,
                        conflict_type="ambiguous_match",
                        confidence_score=decision.score,
                        incoming_summary={
                            "name": item.name,
                            "sport": item.sport,
                            "start_date": item.start_date.isoformat(),
                            "distance": item.distance,
                            "moving_time": item.moving_time,
                        },
                        candidates=cand_summary,
                        reason=decision.reason or "Ambiguous activity match",
                    )
                yield f"{provider.capitalize()} [{idx}/{total_items}] queued for review: {item.name}"
                continue

            matched_row = decision.matched_activity
            matched_id = decision.matched_id
            is_new = matched_id is None

            if dry_run:
                action = "would add" if is_new else f"would update/merge #{matched_id}"
                stats["dry_run_actions"].append(f"{action} {provider}:{item.external_id}")
                if not is_new and decision.outcome == "auto_matched":
                    stats["matched"] += 1
                continue

            if pace_seconds > 0 and self._sleep_interruptible(pace_seconds, should_stop):
                stats["stopped"] = True
                return stats
            if should_stop and should_stop():
                stats["stopped"] = True
                return stats

            try:
                normalized = adapter.fetch_activity(item.external_id, summary_hint=item)
            except Exception as exc:
                stats["warnings"].append(
                    redact_secrets(f"Failed fetching {provider}:{item.external_id}: {exc}")
                )
                continue

            incoming_repo = normalized.to_repository_dict(profile_id=profile_id, internal_id=matched_id)
            merged_repo = merge_activity_metadata_and_metrics(
                existing_target=matched_row,
                incoming_source=incoming_repo,
                source_provider=provider,  # type: ignore[arg-type]
                direction_settings=direction_settings,
            )
            if provider == "garmin":
                merged_repo["garmin_sync_state"] = "synced"
                merged_repo["garmin_activity_id"] = item.external_id
                if is_new and merged_repo.get("suffer_score") is None:
                    athlete_max_hr = resolve_athlete_max_hr(
                        local_candidates,
                        activity_max_hr=merged_repo.get("max_heartrate"),
                    )
                    computed_score = compute_garmin_suffer_score(
                        streams=normalized.streams,
                        average_heartrate=merged_repo.get("average_heartrate"),
                        moving_time=merged_repo.get("moving_time"),
                        max_heartrate=athlete_max_hr,
                    )
                    if computed_score is not None:
                        merged_repo["suffer_score"] = computed_score
            elif provider == "strava":
                merged_repo["strava_activity_id"] = int(item.external_id)

            internal_id = self.repo.write_activity(merged_repo)
            if internal_id is None or not isinstance(internal_id, int):
                internal_id = matched_id or 0

            # Merge streams per-channel policy when streams exist
            if normalized.streams:
                existing_streams = self._normalize_existing_streams(internal_id) if not is_new else []
                if isinstance(normalized.streams, list) and existing_streams:
                    merged_streams = merge_stream_samples(
                        existing_rows=existing_streams,
                        incoming_rows=normalized.streams,
                        direction_settings=direction_settings,
                    )
                    self.repo.write_activity_streams(
                        merged_repo,
                        merged_streams,
                        internal_activity_id=internal_id,
                    )
                elif is_new or not existing_streams or direction_settings.streams.get("gps") == "always_overwrite":
                    self.repo.write_activity_streams(
                        merged_repo,
                        normalized.streams,
                        internal_activity_id=internal_id,
                    )

            if hasattr(self.repo, "upsert_provider_activity_association"):
                prov_acct_id = self._get_provider_account_id(profile_id, provider)
                self.repo.upsert_provider_activity_association(
                    profile_id=profile_id,
                    provider_account_id=prov_acct_id,
                    provider=provider,
                    external_activity_id=item.external_id,
                    activity_id=internal_id,
                    sync_status="synced",
                )

            if is_new:
                stats["added"] += 1
                merged_repo["id"] = internal_id
                local_candidates.append(merged_repo)
            else:
                stats["updated"] += 1
                if decision.outcome == "auto_matched":
                    stats["matched"] += 1
            verb = "added" if is_new else "updated"
            yield f"{provider.capitalize()} [{idx}/{total_items}] {verb}: {item.name}"

        # Target deletion verification: never runs on partial failure or cancelled runs, default keep
        if (
            not dry_run
            and not stats["stopped"]
            and stats["fetch_complete"]
            and direction_settings.deletion == "delete"
            and after_epoch is None
            and before_epoch is None
        ):
            to_delete: list[str] = []
            for row in local_candidates:
                ext_val = row.get("garmin_activity_id") if provider == "garmin" else row.get("strava_activity_id")
                if ext_val is not None and str(ext_val) not in seen_external_ids:
                    # Strictly confirm absence before deletion
                    to_delete.append(str(row["id"]))
            if to_delete:
                self.repo.delete_activities(to_delete)
                stats["deleted"] = len(to_delete)

        return stats

    def _run_kinetiqo_to_garmin(
        self,
        *,
        adapter: GarminAdapter,
        settings: SyncSettings,
        profile_id: int,
        dry_run: bool,
        after_epoch: int | None = None,
        before_epoch: int | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> Generator[str, None, dict[str, Any]]:
        stats: dict[str, Any] = {
            "provider": "garmin_outbound",
            "uploaded": 0,
            "duplicate_linked": 0,
            "metadata_updated": 0,
            "deleted_remote": 0,
            "failed": 0,
            "warnings": [],
            "dry_run_actions": [],
            "stopped": False,
        }
        k2g = settings.directions.kinetiqo_to_garmin
        g_cfg = settings.providers.garmin
        want_upload = bool(g_cfg.upload_missing_activities and k2g.source_only_action == "upload")
        want_meta_update = any(rule not in ("target", "skip") for rule in k2g.metadata.values())
        if not want_upload and not want_meta_update:
            return stats
        can_upload = bool(want_upload and adapter.capabilities.can_upload_fit is not False)
        can_meta = bool(want_meta_update and adapter.capabilities.can_update_metadata)
        if not can_upload and not can_meta:
            return stats
        if should_stop and should_stop():
            stats["stopped"] = True
            return stats

        if not dry_run and hasattr(self.repo, "clear_invalid_garmin_duplicate_links"):
            try:
                cleared = self.repo.clear_invalid_garmin_duplicate_links(profile_id)
                if isinstance(cleared, int) and cleared > 0:
                    yield f"Cleared {cleared} legacy invalid Garmin duplicate link(s)."
            except Exception as cleanup_err:
                logger.debug("Non-fatal invalid Garmin link cleanup error: %s", cleanup_err)

        # Wait if ambiguous queue gate is enabled and unresolved items remain
        if settings.matching.wait_for_ambiguous_matches_before_garmin_uploads and hasattr(
            self.repo, "list_match_review_queue"
        ):
            pending_q = self.repo.list_match_review_queue(profile_id, status="pending")
            if pending_q:
                stats["warnings"].append(
                    f"Skipping Kinetiqo -> Garmin uploads while {len(pending_q)} ambiguous match(es) await review."
                )
                return stats

        start_after_dt = (
            datetime.fromtimestamp(after_epoch, tz=timezone.utc)
            if after_epoch is not None
            else None
        )
        start_before_dt = (
            datetime.fromtimestamp(before_epoch, tz=timezone.utc)
            if before_epoch is not None
            else None
        )
        garmin_acct_id = self._get_provider_account_id(profile_id, "garmin")
        remote_dup_cache: list[ProviderActivity] | None = None

        def _fetch_remote_garmin_candidates(
            ts_rows: list[dict[str, Any]],
            *,
            allow_list_fallback: bool = False,
            force_refresh: bool = False,
        ) -> list[ProviderActivity]:
            nonlocal remote_dup_cache
            if remote_dup_cache is not None and not force_refresh:
                return remote_dup_cache
            ts_vals = [_activity_start_timestamp(c) for c in ts_rows if _activity_start_timestamp(c) > 0]
            lookup_after = int(min(ts_vals) - 86400) if ts_vals else (after_epoch - 86400 if after_epoch else None)
            lookup_before = int(max(ts_vals) + 86400) if ts_vals else (before_epoch + 86400 if before_epoch else None)
            items: Any = None
            try:
                if hasattr(adapter, "find_existing_activities"):
                    probe = adapter.find_existing_activities(after_epoch=lookup_after, before_epoch=lookup_before)
                    if isinstance(probe, list):
                        items = probe
                if items is None and allow_list_fallback and hasattr(adapter, "list_activities"):
                    probe = adapter.list_activities(after_epoch=lookup_after, before_epoch=lookup_before)
                    if isinstance(probe, list):
                        items = probe
            except Exception as lookup_err:
                logger.debug("Garmin pre-upload duplicate lookup skipped: %s", lookup_err)
                items = []
            if isinstance(items, list):
                remote_dup_cache = items
            elif allow_list_fallback:
                remote_dup_cache = []
            return remote_dup_cache or []

        def _lookup_existing_garmin_id(
            target_act: dict[str, Any],
            *,
            ts_rows: list[dict[str, Any]] | None = None,
            allow_list_fallback: bool = False,
            force_refresh: bool = False,
        ) -> str | None:
            remote_items = _fetch_remote_garmin_candidates(
                ts_rows if ts_rows is not None else [target_act],
                allow_list_fallback=allow_list_fallback,
                force_refresh=force_refresh,
            )
            if not remote_items:
                return None
            act_probe = dict(target_act)
            act_probe.pop("garmin_activity_id", None)

            # 1. Exact configured matching pass
            best_id: str | None = None
            best_score = 0.0
            for r_item in remote_items:
                cand = score_match_candidate(r_item, act_probe, settings.matching)
                if cand is not None and cand.score >= best_score:
                    best_score = cand.score
                    best_id = str(r_item.external_id)
            if best_id and best_score >= float(settings.matching.outbound_exact_confidence_threshold):
                return best_id

            # Outbound anti-duplication pass. Defaults preserve the former
            # 180s/240s time windows and strict 5%/15% distance/duration limits.
            relaxed_matching = settings.matching.model_copy(
                update={
                    "start_tolerance_seconds": max(
                        int(settings.matching.start_tolerance_seconds),
                        int(settings.matching.outbound_start_tolerance_seconds),
                    ),
                    "end_tolerance_seconds": max(
                        int(settings.matching.end_tolerance_seconds),
                        int(settings.matching.outbound_end_tolerance_seconds),
                    ),
                    "max_distance_difference_pct": float(settings.matching.outbound_max_distance_difference_pct),
                    "max_duration_difference_pct": float(settings.matching.outbound_max_duration_difference_pct),
                }
            )
            best_relaxed_id: str | None = None
            best_relaxed_rank = -1.0
            for r_item in remote_items:
                cand = score_match_candidate(r_item, act_probe, relaxed_matching)
                if cand is None:
                    continue
                within_time_fallback = (
                    int(settings.matching.outbound_time_fallback_seconds) > 0
                    and cand.time_diff_s <= float(settings.matching.outbound_time_fallback_seconds)
                )
                if (
                    cand.distance_diff_pct <= float(settings.matching.outbound_max_distance_difference_pct)
                    and cand.duration_diff_pct <= float(settings.matching.outbound_max_duration_difference_pct)
                    and (cand.score >= float(settings.matching.outbound_min_confidence) or within_time_fallback)
                ):
                    existing_owner = (
                        self.repo.get_activity_id_by_garmin_id(profile_id, str(r_item.external_id))
                        if hasattr(self.repo, "get_activity_id_by_garmin_id")
                        else None
                    )
                    unowned_bonus = 0.2 if not (isinstance(existing_owner, int) and not isinstance(existing_owner, bool)) else 0.0
                    rank = cand.score + unowned_bonus
                    if rank > best_relaxed_rank:
                        best_relaxed_rank = rank
                        best_relaxed_id = str(r_item.external_id)
            return best_relaxed_id

        def _clear_pending_failed_assoc(activity_id: int) -> None:
            if not hasattr(self.repo, "upsert_provider_activity_association"):
                return
            if hasattr(self.repo, "get_provider_activity_association"):
                pending_assoc = self.repo.get_provider_activity_association(
                    garmin_acct_id, f"pending:{activity_id}"
                )
                if isinstance(pending_assoc, dict) and pending_assoc.get("sync_status") == "failed":
                    self.repo.upsert_provider_activity_association(
                        profile_id=profile_id,
                        provider_account_id=garmin_acct_id,
                        provider="garmin",
                        external_activity_id=f"pending:{activity_id}",
                        activity_id=activity_id,
                        sync_status="synced",
                        retry_count=0,
                        last_error=None,
                    )

        # 1. Upload local activities missing garmin_activity_id from latest to earliest (respecting tombstone, retries & sync window)
        if can_upload:
            if hasattr(self.repo, "list_activities_missing_garmin"):
                missing_kwargs: dict[str, Any] = {"max_retries": g_cfg.retry_limit}
                if start_after_dt is not None:
                    missing_kwargs["start_after"] = start_after_dt
                if start_before_dt is not None:
                    missing_kwargs["start_before"] = start_before_dt
                candidates = self.repo.list_activities_missing_garmin(
                    profile_id,
                    **missing_kwargs,
                )
            else:
                candidates = []
            candidates = sorted(
                (c for c in candidates if _in_epoch_window(c, after_epoch, before_epoch)),
                key=_activity_start_timestamp,
                reverse=True,
            )
            uploads_done = 0
            total_cands = len(candidates)

            def _record_or_link_duplicate(
                *,
                idx: int,
                act: dict[str, Any],
                act_id: int,
                linked_ext_id: str | None,
                action_label: str,
            ) -> str:
                if linked_ext_id:
                    existing_owner_id = (
                        self.repo.get_activity_id_by_garmin_id(profile_id, linked_ext_id)
                        if hasattr(self.repo, "get_activity_id_by_garmin_id")
                        else None
                    )
                    if (
                        isinstance(existing_owner_id, int)
                        and not isinstance(existing_owner_id, bool)
                        and existing_owner_id != act_id
                    ):
                        if hasattr(self.repo, "set_activity_garmin_link"):
                            self.repo.set_activity_garmin_link(
                                profile_id, act_id, None, sync_state="duplicate_at_target"
                            )
                        _clear_pending_failed_assoc(act_id)
                        stats["duplicate_linked"] += 1
                        return (
                            f"Garmin upload [{idx}/{total_cands}] #{act_id} ({act.get('name', '')}) "
                            f"-> duplicate (Garmin {linked_ext_id} already linked to #{existing_owner_id})"
                        )

                    if hasattr(self.repo, "set_activity_garmin_link"):
                        self.repo.set_activity_garmin_link(
                            profile_id, act_id, linked_ext_id, sync_state="synced"
                        )
                    if hasattr(self.repo, "upsert_provider_activity_association"):
                        self.repo.upsert_provider_activity_association(
                            profile_id=profile_id,
                            provider_account_id=garmin_acct_id,
                            provider="garmin",
                            external_activity_id=linked_ext_id,
                            activity_id=act_id,
                            sync_status="synced",
                        )
                        _clear_pending_failed_assoc(act_id)
                    stats["duplicate_linked"] += 1
                    return f"Garmin upload [{idx}/{total_cands}] #{act_id} ({act.get('name', '')}) -> {action_label} ({linked_ext_id})"

                if hasattr(self.repo, "set_activity_garmin_link"):
                    self.repo.set_activity_garmin_link(
                        profile_id, act_id, None, sync_state="duplicate_at_target"
                    )
                _clear_pending_failed_assoc(act_id)
                stats["duplicate_linked"] += 1
                return f"Garmin upload [{idx}/{total_cands}] #{act_id} ({act.get('name', '')}) -> duplicate on Garmin (no ID returned; skipped)"

            for idx, act in enumerate(candidates, 1):
                if should_stop and should_stop():
                    stats["stopped"] = True
                    return stats
                if g_cfg.max_uploads_per_run > 0 and uploads_done >= g_cfg.max_uploads_per_run:
                    break
                act_id = int(act["id"])
                if dry_run:
                    stats["dry_run_actions"].append(f"would upload activity #{act_id} ({act.get('name')}) to Garmin")
                    uploads_done += 1
                    continue

                # Pre-upload anti-duplication match against existing Garmin activities
                pre_matched_gid = _lookup_existing_garmin_id(act, ts_rows=candidates, allow_list_fallback=False)
                if pre_matched_gid:
                    yield _record_or_link_duplicate(
                        idx=idx,
                        act=act,
                        act_id=act_id,
                        linked_ext_id=pre_matched_gid,
                        action_label="matched existing",
                    )
                    continue

                streams = self._normalize_existing_streams(act_id)
                attempts = max(1, int(g_cfg.retry_limit) + 1)
                last_err = ""
                succeeded = False
                for attempt in range(attempts):
                    if should_stop and should_stop():
                        stats["stopped"] = True
                        return stats
                    try:
                        if attempt > 0:
                            # Before retrying a failed/ambiguous upload, re-check Garmin Connect so we never create a second copy
                            retry_gid = _lookup_existing_garmin_id(
                                act, ts_rows=candidates, allow_list_fallback=True, force_refresh=True
                            )
                            if retry_gid:
                                yield _record_or_link_duplicate(
                                    idx=idx,
                                    act=act,
                                    act_id=act_id,
                                    linked_ext_id=retry_gid,
                                    action_label="matched existing",
                                )
                                succeeded = True
                                break

                        # Validate encoded FIT before network call
                        sport = str(act.get("sport") or act.get("type") or "Workout")
                        g_sport, g_sub = kinetiqo_to_garmin_fit_sport(sport)
                        fit_bytes = encode_fit(act, streams, garmin_sport=g_sport, garmin_sub_sport=g_sub)
                        validate_fit_bytes(fit_bytes)

                        res = adapter.upload_activity(act, streams)
                        uploads_done += 1
                        linked_ext_id = res.duplicate_existing_id if res.status == "duplicate_linked" else res.external_id
                        if res.status == "duplicate_linked" and not linked_ext_id:
                            linked_ext_id = _lookup_existing_garmin_id(act, ts_rows=candidates, allow_list_fallback=True)

                        if res.status == "duplicate_linked":
                            yield _record_or_link_duplicate(
                                idx=idx,
                                act=act,
                                act_id=act_id,
                                linked_ext_id=linked_ext_id,
                                action_label="duplicate linked",
                            )
                            succeeded = True
                            break

                        if linked_ext_id:
                            if hasattr(self.repo, "set_activity_garmin_link"):
                                self.repo.set_activity_garmin_link(
                                    profile_id, act_id, linked_ext_id, sync_state="synced"
                                )
                            if hasattr(self.repo, "upsert_provider_activity_association"):
                                self.repo.upsert_provider_activity_association(
                                    profile_id=profile_id,
                                    provider_account_id=garmin_acct_id,
                                    provider="garmin",
                                    external_activity_id=linked_ext_id,
                                    activity_id=act_id,
                                    sync_status="synced",
                                )
                                _clear_pending_failed_assoc(act_id)
                            stats["uploaded"] += 1
                            yield f"Garmin upload [{idx}/{total_cands}] #{act_id} ({act.get('name', '')}) -> uploaded ({linked_ext_id})"
                            succeeded = True
                            break
                    except GarminRateLimitError as rate_err:
                        last_err = redact_secrets(str(rate_err))
                        if attempt + 1 < attempts:
                            if self._sleep_interruptible(min(60.0, float(2 ** attempt)), should_stop):
                                stats["stopped"] = True
                                return stats
                            continue
                        break
                    except (GarminAuthError, GarminApiError, Exception) as exc:
                        last_err = redact_secrets(str(exc))
                        if _is_non_retryable_upload_error(exc):
                            break
                        if attempt + 1 < attempts:
                            if self._sleep_interruptible(min(30.0, float(2 ** attempt)), should_stop):
                                stats["stopped"] = True
                                return stats
                            continue
                        break

                if not succeeded:
                    stats["failed"] += 1
                    stats["warnings"].append(f"Upload failed for activity #{act_id}: {last_err}")
                    err_preview = (last_err or "unknown error").replace("\n", " ")[:240]
                    yield f"Garmin upload [{idx}/{total_cands}] #{act_id} ({act.get('name', '')}) -> failed ({err_preview})"
                    if hasattr(self.repo, "upsert_provider_activity_association"):
                        prev = (
                            self.repo.get_provider_activity_association(garmin_acct_id, f"pending:{act_id}")
                            if hasattr(self.repo, "get_provider_activity_association")
                            else None
                        ) or {}
                        prev_cnt = int(prev.get("retry_count") or 0)
                        self.repo.upsert_provider_activity_association(
                            profile_id=profile_id,
                            provider_account_id=garmin_acct_id,
                            provider="garmin",
                            external_activity_id=prev.get("external_activity_id") or f"pending:{act_id}",
                            activity_id=act_id,
                            sync_status="failed",
                            last_error=last_err[:2000],
                            retry_count=prev_cnt + 1,
                        )
                    if not g_cfg.continue_after_failed_upload:
                        break
                elif g_cfg.upload_delay_seconds > 0:
                    if self._sleep_interruptible(float(g_cfg.upload_delay_seconds), should_stop):
                        stats["stopped"] = True
                        return stats

        # 2. Metadata-only updates for existing Garmin activities (NEVER replaces/deletes FIT)
        if can_meta and hasattr(self.repo, "list_activities_for_matching"):
            match_kwargs: dict[str, Any] = {}
            if start_after_dt is not None:
                match_kwargs["start_after"] = start_after_dt
            if start_before_dt is not None:
                match_kwargs["start_before"] = start_before_dt
            linked_rows = sorted(
                (
                    r for r in self.repo.list_activities_for_matching(profile_id, **match_kwargs)
                    if r.get("garmin_activity_id") and _in_epoch_window(r, after_epoch, before_epoch)
                ),
                key=_activity_start_timestamp,
                reverse=True,
            )
            allow_strava_backfill = (
                self.strava_adapter is not None
                and bool(settings.providers.strava.enabled)
                and bool(settings.step_enabled.get("strava_to_kinetiqo", True))
                and ("strava_to_kinetiqo" in settings.sync_order)
            )
            total_meta = len(linked_rows)
            if total_meta > 0:
                yield f"Garmin metadata: checking {total_meta} linked activity(ies)..."
            for meta_idx, row in enumerate(linked_rows, 1):
                if should_stop and should_stop():
                    stats["stopped"] = True
                    return stats
                gid = str(row["garmin_activity_id"])
                local_row_id = int(row["id"]) if row.get("id") is not None else 0
                yielded_in_iter = False
                try:
                    try:
                        remote_raw = (
                            adapter.unofficial_client.get_activity_summary(gid)
                            if adapter.unofficial_client is not None
                            else {}
                        )
                    except GarminApiError as detail_err:
                        is_404 = getattr(detail_err, "status_code", None) == 404 or "(404)" in str(detail_err)
                        if not is_404 or dry_run:
                            raise
                        replacement_gid = _lookup_existing_garmin_id(
                            row,
                            ts_rows=linked_rows,
                            allow_list_fallback=True,
                        )
                        existing_owner = (
                            self.repo.get_activity_id_by_garmin_id(profile_id, replacement_gid)
                            if replacement_gid and hasattr(self.repo, "get_activity_id_by_garmin_id")
                            else None
                        )
                        owner_conflict = (
                            isinstance(existing_owner, int)
                            and not isinstance(existing_owner, bool)
                            and existing_owner != local_row_id
                        )
                        if replacement_gid and replacement_gid != gid and not owner_conflict:
                            old_gid = gid
                            gid = replacement_gid
                            if local_row_id and hasattr(self.repo, "set_activity_garmin_link"):
                                self.repo.set_activity_garmin_link(
                                    profile_id, local_row_id, gid, sync_state="synced"
                                )
                            if local_row_id and hasattr(self.repo, "upsert_provider_activity_association"):
                                self.repo.upsert_provider_activity_association(
                                    profile_id=profile_id,
                                    provider_account_id=garmin_acct_id,
                                    provider="garmin",
                                    external_activity_id=gid,
                                    activity_id=local_row_id,
                                    sync_status="synced",
                                )
                                _clear_pending_failed_assoc(local_row_id)
                            stats["duplicate_linked"] += 1
                            yield f"Garmin metadata: relinked #{local_row_id} ({row.get('name', '')}) from missing {old_gid} -> {gid}"
                            yielded_in_iter = True
                            remote_raw = (
                                adapter.unofficial_client.get_activity_summary(gid)
                                if adapter.unofficial_client is not None
                                else {}
                            )
                        else:
                            if local_row_id and hasattr(self.repo, "mark_garmin_deleted_at_target"):
                                self.repo.mark_garmin_deleted_at_target(profile_id, local_row_id)
                            raise detail_err
                    if not remote_raw:
                        if meta_idx % 10 == 0 or meta_idx == total_meta:
                            yield f"Garmin metadata [{meta_idx}/{total_meta}] checked (updated={stats['metadata_updated']})..."
                        continue
                    remote_pa = adapter._from_connect_json(remote_raw)
                    remote_dict = {
                        "name": remote_pa.name,
                        "description": remote_pa.description,
                        "sport": remote_pa.sport,
                        "commute": remote_pa.commute,
                        "visibility": remote_pa.visibility,
                    }

                    desc_rule = k2g.metadata.get("description")
                    if (
                        allow_strava_backfill
                        and not dry_run
                        and desc_rule not in ("target", "skip")
                        and row.get("description") is None
                        and row.get("strava_activity_id")
                    ):
                        strava_client = getattr(self.strava_adapter, "client", None)
                        detail_fn = getattr(strava_client, "get_activity_detail", None) or getattr(
                            strava_client, "get_activity", None
                        )
                        if callable(detail_fn):
                            try:
                                s_detail = detail_fn(row["strava_activity_id"])
                                s_desc = s_detail.get("description") if isinstance(s_detail, dict) else None
                                clean_desc = s_desc if isinstance(s_desc, str) and s_desc.strip() else ""
                                row["description"] = clean_desc
                                if local_row_id and hasattr(self.repo, "update_activity_description"):
                                    self.repo.update_activity_description(local_row_id, clean_desc)
                            except Exception as desc_err:
                                logger.debug(
                                    "Could not backfill Strava description for local #%s: %s",
                                    local_row_id,
                                    desc_err,
                                )

                    patch = build_garmin_metadata_patch(
                        local_source=row,
                        remote_garmin_target=remote_dict,
                        direction_settings=k2g,
                    )
                    if not patch:
                        if not yielded_in_iter and (meta_idx % 10 == 0 or meta_idx == total_meta):
                            yield f"Garmin metadata [{meta_idx}/{total_meta}] checked (updated={stats['metadata_updated']})..."
                        continue
                    field_list = ", ".join(sorted(patch.keys()))
                    if dry_run:
                        stats["dry_run_actions"].append(f"would update metadata on Garmin:{gid}: {sorted(patch.keys())}")
                        yield f"Garmin metadata [{meta_idx}/{total_meta}] #{local_row_id} ({row.get('name', '')}) -> would update ({field_list})"
                    else:
                        adapter.update_metadata(gid, patch)
                        stats["metadata_updated"] += 1
                        yield f"Garmin metadata [{meta_idx}/{total_meta}] #{local_row_id} ({row.get('name', '')}) -> updated ({field_list})"
                except Exception as exc:
                    stats["warnings"].append(redact_secrets(f"Metadata push skipped for Garmin:{gid}: {exc}"))
                    if not yielded_in_iter and (meta_idx % 10 == 0 or meta_idx == total_meta):
                        yield f"Garmin metadata [{meta_idx}/{total_meta}] checked (updated={stats['metadata_updated']})..."

        return stats

    def iter_run(
        self,
        *,
        source: str = "all",
        direction: str = "all",
        full_sync: bool = False,
        after_epoch: int | None = None,
        before_epoch: int | None = None,
        dry_run: bool = False,
        should_stop: Callable[[], bool] | None = None,
    ) -> Generator[str, None, dict[str, Any]]:
        """Yield live status messages while executing selected multi-provider directions."""
        profile_id = self._get_profile_id()
        settings = self._get_settings(profile_id)
        lock_token = secrets.token_hex(12)
        lock_now = datetime.now(timezone.utc)
        if hasattr(self.repo, "acquire_named_lock"):
            if not self.repo.acquire_named_lock(
                "sync_execution",
                lock_token,
                None,
                lock_now,
                lock_now + timedelta(seconds=3600),
            ):
                raise RuntimeError("Another synchronization run currently holds the DB execution lock.")

        results: dict[str, Any] = {
            "profile_id": profile_id,
            "dry_run": dry_run,
            "directions": {},
            "warnings": [],
            "stopped": False,
        }

        try:
            if should_stop and should_stop():
                results["stopped"] = True
                return results

            garmin_adapter = self._resolve_garmin_adapter(profile_id, settings)
            run_g2k = (
                settings.providers.garmin.enabled
                and settings.directions.garmin_to_kinetiqo.source_only_action == "import"
                and source in ("all", "garmin")
                and direction in ("all", "garmin-to-kinetiqo")
            )
            want_k2g_upload = (
                settings.providers.garmin.upload_missing_activities
                and settings.directions.kinetiqo_to_garmin.source_only_action == "upload"
            )
            want_k2g_meta = any(
                rule not in ("target", "skip")
                for rule in settings.directions.kinetiqo_to_garmin.metadata.values()
            )
            run_k2g = (
                settings.providers.garmin.enabled
                and (want_k2g_upload or want_k2g_meta)
                and source in ("all", "garmin")
                and direction in ("all", "kinetiqo-to-garmin")
            )
            run_s2k = (
                settings.providers.strava.enabled
                and settings.directions.strava_to_kinetiqo.source_only_action == "import"
                and source in ("all", "strava")
                and direction in ("all", "strava-to-kinetiqo")
            )

            eff_after = after_epoch
            if eff_after is None and not full_sync:
                days = int(settings.providers.garmin.full_reconciliation_days or 30)
                eff_after = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())

            raw_order = getattr(settings, "sync_order", None)
            sync_order = list(raw_order) if raw_order is not None else list(DEFAULT_SYNC_ORDER)
            for dir_key in sync_order:
                if dir_key == "garmin_to_kinetiqo" and run_g2k and garmin_adapter is not None:
                    res = yield from self._ingest_provider(
                        adapter=garmin_adapter,
                        provider="garmin",
                        direction_settings=settings.directions.garmin_to_kinetiqo,
                        settings=settings,
                        profile_id=profile_id,
                        after_epoch=eff_after,
                        before_epoch=before_epoch,
                        dry_run=dry_run,
                        pace_seconds=float(settings.providers.garmin.request_pacing_seconds or 0.0),
                        should_stop=should_stop,
                    )
                    results["directions"]["garmin_to_kinetiqo"] = res
                    results["warnings"].extend(res.get("warnings", []))
                    if res.get("stopped") or (should_stop and should_stop()):
                        results["stopped"] = True
                        return results
                elif dir_key == "strava_to_kinetiqo" and run_s2k and self.strava_adapter is not None:
                    s_after = after_epoch
                    if s_after is None and not full_sync:
                        days = int(settings.providers.strava.full_reconciliation_days or 30)
                        s_after = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
                    res = yield from self._ingest_provider(
                        adapter=self.strava_adapter,
                        provider="strava",
                        direction_settings=settings.directions.strava_to_kinetiqo,
                        settings=settings,
                        profile_id=profile_id,
                        after_epoch=s_after,
                        before_epoch=before_epoch,
                        dry_run=dry_run,
                        pace_seconds=float(settings.providers.strava.request_pacing_seconds or 0.0),
                        should_stop=should_stop,
                    )
                    results["directions"]["strava_to_kinetiqo"] = res
                    results["warnings"].extend(res.get("warnings", []))
                    if res.get("stopped") or (should_stop and should_stop()):
                        results["stopped"] = True
                        return results
                elif dir_key == "kinetiqo_to_garmin" and run_k2g and garmin_adapter is not None:
                    res = yield from self._run_kinetiqo_to_garmin(
                        adapter=garmin_adapter,
                        settings=settings,
                        profile_id=profile_id,
                        dry_run=dry_run,
                        after_epoch=after_epoch,
                        before_epoch=before_epoch,
                        should_stop=should_stop,
                    )
                    results["directions"]["kinetiqo_to_garmin"] = res
                    results["warnings"].extend(res.get("warnings", []))
                    if res.get("stopped") or (should_stop and should_stop()):
                        results["stopped"] = True
                        return results

            return results
        finally:
            if hasattr(self.repo, "release_named_lock"):
                try:
                    self.repo.release_named_lock("sync_execution", lock_token)
                except Exception:
                    pass

    def run(
        self,
        *,
        source: str = "all",
        direction: str = "all",
        full_sync: bool = False,
        after_epoch: int | None = None,
        before_epoch: int | None = None,
        dry_run: bool = False,
        should_stop: Callable[[], bool] | None = None,
        progress_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Run selected multi-provider directions with DB locking and migration precedence."""
        gen = self.iter_run(
            source=source,
            direction=direction,
            full_sync=full_sync,
            after_epoch=after_epoch,
            before_epoch=before_epoch,
            dry_run=dry_run,
            should_stop=should_stop,
        )
        try:
            while True:
                msg = next(gen)
                if progress_cb is not None:
                    progress_cb(msg)
        except StopIteration as done:
            return done.value
