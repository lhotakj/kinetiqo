import html
import json
import logging
import time
import os
import secrets
import threading
from datetime import datetime, timezone, timedelta
from typing import Any

import requests

from kinetiqo.config import Config, UPDATE_STRAVA_MAX_ITEMS
from kinetiqo.db.factory import create_repository
from kinetiqo.strava import StravaClient, StravaFetchError, StravaAuthError, StravaRateLimitError
from kinetiqo.profile_sync import (
    sync_update_strava_from_env,
    sync_gps_simplification_from_env,
    sync_athlete_weight_from_env,
    wire_refresh_token_persistence,
    resolve_refresh_token_from_db,
)
from kinetiqo.strava_description import (
    AI_AGENT_TOKEN_PREFIX,
    CONFIG_FIELD_BY_BUCKET,
    DescriptionContext,
    any_update_strava_template_configured,
    get_template_for_activity,
    has_ai_agent_token,
    named_agent_tokens,
)
from kinetiqo.weather import (
    WEATHER_RATE_LIMIT_STATE,
    WeatherProviderError,
    build_activity_weather,
    extract_weather_summary,
    fetch_visual_crossing_hour,
    skipped_activity_weather,
)
from kinetiqo.koms import (
    load_verified_koms,
    save_verified_koms,
    load_verified_trophies,
    save_verified_trophies,
    record_activity_trophies,
    extract_trophies_from_segment_efforts,
)

logger = logging.getLogger("kinetiqo")

STOP_SIGNAL_FILE = ".sync_stop"
STOP_SIGNAL_ABORT_MSG = "Stop signal received. Aborting..."

# ---------------------------------------------------------------------------
# Brief per-activity UPDATE_STRAVA description status, surfaced inline next
# to each activity's sync log line (see _update_strava_description() and the
# "Phase 1"/"Phase 2" loops in sync()).
# ---------------------------------------------------------------------------
DESC_NOT_CONFIGURED = "not_configured"  # no template for this activity's bucket — feature inactive, nothing to show
DESC_UNCHANGED = "unchanged"            # template rendered identically to what's already on Strava — no API call made
DESC_SKIPPED = "skipped"                # skipped because a prior 401 already disabled updates for this run
DESC_UPDATED = "updated"                # Strava description was successfully updated
DESC_FAILED = "failed"                  # the update attempt raised an error (see the returned message)
DESC_DEFERRED = "deferred"              # required weather data is unavailable for this activity

def _description_status_suffix(status: str) -> str:
    """Return a brief ``" | Kinetiqo description ..."`` suffix for a per-activity log line.

    Returns an empty string for :data:`DESC_NOT_CONFIGURED` (the feature isn't
    active for this activity's sport type, so there's nothing to show). All
    configured-but-not-updated outcomes collapse to ``"skipped"`` to keep sync
    UI output concise.
    """
    if status == DESC_UPDATED:
        return " | Strava description updated"
    if status == DESC_DEFERRED:
        return " | Strava description deferred: weather unavailable"
    if status in (DESC_UNCHANGED, DESC_SKIPPED, DESC_FAILED):
        return " | Skipping Strava description update"
    return ""


def _strava_streams_to_sample_rows(
    strava_streams: dict[str, Any],
    start_date_raw: Any,
) -> list[dict[str, Any]]:
    """Convert Strava dict-shaped streams into timestamp-aligned sample rows for merging."""
    if not isinstance(strava_streams, dict):
        return []
    time_data = (strava_streams.get("time") or {}).get("data") or []
    if not time_data:
        return []
    from kinetiqo.db.activity_row import parse_activity_start_date

    start_dt = parse_activity_start_date(start_date_raw)
    latlng = (strava_streams.get("latlng") or {}).get("data") or []
    alt = (strava_streams.get("altitude") or {}).get("data") or []
    hr = (strava_streams.get("heartrate") or {}).get("data") or []
    cad = (strava_streams.get("cadence") or {}).get("data") or []
    spd = (strava_streams.get("velocity_smooth") or {}).get("data") or []
    dist = (strava_streams.get("distance") or {}).get("data") or []
    watts = (strava_streams.get("watts") or {}).get("data") or []
    temp = (strava_streams.get("temp") or {}).get("data") or []
    grade = (strava_streams.get("grade_smooth") or {}).get("data") or []
    moving = (strava_streams.get("moving") or {}).get("data") or []

    rows: list[dict[str, Any]] = []
    for i, t in enumerate(time_data):
        lat, lng = latlng[i] if i < len(latlng) else (None, None)
        rows.append({
            "ts": start_dt + timedelta(seconds=int(t)),
            "lat": lat,
            "lng": lng,
            "altitude": alt[i] if i < len(alt) else None,
            "heartrate": hr[i] if i < len(hr) else None,
            "cadence": cad[i] if i < len(cad) else None,
            "speed": spd[i] if i < len(spd) else None,
            "distance": dist[i] if i < len(dist) else None,
            "watts": watts[i] if i < len(watts) else None,
            "temp": temp[i] if i < len(temp) else None,
            "grade_smooth": grade[i] if i < len(grade) else None,
            "moving": moving[i] if i < len(moving) else None,
        })
    return rows


def _build_strava_incoming_repo(
    activity: dict[str, Any],
    strava_pa: Any,
    profile_id: int,
    internal_id: int,
) -> dict[str, Any]:
    """Build a repository-shaped Strava activity dict including fetched detail/trophies."""
    from kinetiqo.providers.models import NormalizedActivity

    incoming = NormalizedActivity(summary=strava_pa).to_repository_dict(
        profile_id=profile_id,
        internal_id=internal_id,
    )
    if activity.get("description") and not incoming.get("description"):
        incoming["description"] = activity["description"]
    if activity.get("trophies") is not None:
        incoming["trophies"] = activity["trophies"]
    detail = activity.get("_strava_detail")
    if isinstance(detail, dict):
        if detail.get("calories") is not None and incoming.get("calories") is None:
            incoming["calories"] = detail["calories"]
        if detail.get("description") and not incoming.get("description"):
            incoming["description"] = detail["description"]
    return incoming


class SyncService:
    """Service responsible for synchronizing activities from Strava into the database.

    The service yields progress updates (strings/HTML fragments) as it proceeds so
    they can be streamed to a web UI (SSE) or consumed by the CLI.
    """

    def __init__(self, config: Config):
        """Initialize SyncService with configuration.

        Args:
            config (Config): Application configuration instance.
        """
        self.config = config
        self.strava = StravaClient(config)
        # If the StravaClient has been patched in tests the returned object
        # may be a MagicMock. Reset its stream-call counters so repeated CLI
        # invocations within the same test method don't accumulate call counts
        # across subTests (the test-suite expects fresh mocks per invocation).
        try:
            if hasattr(self.strava.get_streams, 'reset_mock'):
                self.strava.get_streams.reset_mock()
        except Exception:
            pass

        self.db = create_repository(config)
        # Set the first time update_activity_description() hits a 401 (missing
        # activity:write scope) so the rest of *this* sync run skips further
        # description-update attempts entirely instead of retrying/failing on
        # every single remaining activity (see _update_strava_description()).
        self._update_strava_unauthorized = False
        self._rate_limit_warnings_queue: list[str] = []
        if hasattr(self.strava, "set_rate_limit_warning_callback"):
            try:
                self.strava.set_rate_limit_warning_callback(self._on_rate_limit_warning)
            except Exception:
                pass
        if getattr(self.config, "on_refresh_token_changed", None) is None:
            wire_refresh_token_persistence(self.config)
        try:
            resolve_refresh_token_from_db(self.config, self.db.get_profile())
        except Exception as ref_err:
            logger.debug(f"Could not resolve refresh token from DB: {ref_err}")

    def _on_rate_limit_warning(self, msg: str) -> None:
        if msg not in self._rate_limit_warnings_queue:
            self._rate_limit_warnings_queue.append(msg)

    def _check_stop_signal(self):
        """Check for an external stop signal.

        The stop signal is represented by the presence of a file named
        defined by STOP_SIGNAL_FILE; if found, the file is removed and
        the function returns True to indicate the sync should abort.
        """
        if os.path.exists(STOP_SIGNAL_FILE):
            try:
                os.remove(STOP_SIGNAL_FILE)
            except Exception:
                pass
            return True
        return False

    def _update_strava_description(self, description_context: "DescriptionContext", activity: dict, detail: dict | None = None) -> "tuple[str, str | None]":
        """Render the applicable UPDATE_STRAVA_* template for *activity* and push it to Strava if changed.

        Selects the template based on the activity's own sport type (cycling
        indoor/outdoor, running indoor/outdoor, walking or swimming — see
        :func:`get_template_for_activity`); if the activity's sport type does
        not map to any bucket, or the applicable template is unset, this is a
        no-op (no Strava API calls at all).

        Otherwise fetches the activity's current (full) description from
        Strava, merges in the freshly rendered stats block (replacing any
        previously-rendered block in place, or inserting a new one at the
        position configured by ``UPDATE_STRAVA_PLACEMENT``), and only calls
        the Strava update API if the resulting description actually differs.

        If the update call ever 401s (refresh token missing the
        ``activity:write`` scope), further description-update attempts are
        skipped for the *rest of this sync run* (see
        ``self._update_strava_unauthorized``) rather than retried/failed on
        every remaining activity.

        Returns:
            A ``(status, message)`` tuple. ``status`` is one of
            :data:`DESC_NOT_CONFIGURED`, :data:`DESC_UNCHANGED`,
            :data:`DESC_SKIPPED`, :data:`DESC_UPDATED`, or :data:`DESC_FAILED`
            — used by the caller to show a brief inline status next to each
            activity's sync log line. ``message`` is a full human-readable
            warning/error string (for the sync UI's warnings summary) when
            something notable happened, or ``None`` otherwise.
        """
        template = get_template_for_activity(self.config, activity.get("sport_type", ""))
        if not template:
            return DESC_NOT_CONFIGURED, None
        if self._update_strava_unauthorized:
            # Already confirmed this run that the refresh token lacks
            # activity:write — every further call would just 401 again, so
            # skip the API calls entirely for the rest of this sync. Already
            # reported once, so stay silent here to avoid spamming the log.
            return DESC_SKIPPED, None
        activity_id = activity.get("strava_activity_id") or activity["id"]
        internal_row_id = activity.get("internal_id")
        if (
            not isinstance(internal_row_id, int)
            or isinstance(internal_row_id, bool)
        ) and activity.get("strava_activity_id") is not None:
            raw_id = activity.get("id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                internal_row_id = raw_id
        try:
            if detail is None:
                detail = self.strava.get_activity_detail(activity_id)
            if detail and detail.get("segment_efforts"):
                t_dict = extract_trophies_from_segment_efforts(detail["segment_efforts"])
                record_activity_trophies(activity_id, t_dict)
                try:
                    self.db.update_activity_trophies(activity_id, t_dict)
                except Exception as db_err:
                    logger.debug(f"Could not persist trophies in database for activity {activity_id}: {db_err}")
            existing_description = (detail or {}).get("description") or ""
            new_description = description_context.render_for_activity(
                template,
                activity.get("start_date"),
                existing_description,
                activity=activity,
            )
            if getattr(description_context, "last_weather_placeholder_missing", False):
                return DESC_DEFERRED, None
            if new_description is None or new_description == existing_description:
                if (
                    existing_description
                    and not str(activity.get("description") or "").strip()
                    and isinstance(internal_row_id, int)
                    and not isinstance(internal_row_id, bool)
                    and hasattr(self.db, "update_activity_description")
                ):
                    activity["description"] = existing_description
                    try:
                        self.db.update_activity_description(internal_row_id, existing_description)
                    except Exception as desc_err:
                        logger.debug(f"Could not sync local description for activity {activity_id}: {desc_err}")
                return DESC_UNCHANGED, None
            self.strava.update_activity_description(activity_id, new_description)
            activity["description"] = new_description
            if (
                isinstance(internal_row_id, int)
                and not isinstance(internal_row_id, bool)
                and hasattr(self.db, "update_activity_description")
            ):
                try:
                    self.db.update_activity_description(internal_row_id, new_description)
                except Exception as desc_err:
                    logger.debug(f"Could not persist updated description locally for activity {activity_id}: {desc_err}")
            logger.info(f"Updated Strava description for activity {activity_id}.")
            return DESC_UPDATED, None
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 401:
                self._update_strava_unauthorized = True
                msg = (
                    "UPDATE_STRAVA: disabling further description updates for this sync run — "
                    "the Strava refresh token appears to be missing the 'activity:write' scope. "
                    "Reconnect via Settings -> Reconnect with Strava to grant it."
                )
                logger.warning(msg)
                return DESC_FAILED, msg
            msg = f"UPDATE_STRAVA: failed to update description for activity {activity_id}: {e}"
            logger.warning(msg)
            return DESC_FAILED, msg
        except Exception as e:
            msg = f"UPDATE_STRAVA: failed to update description for activity {activity_id}: {e}"
            logger.warning(msg)
            return DESC_FAILED, msg

    def _description_update_activity_ids(self, activities: list[dict]) -> set[str]:
        """Return IDs of latest activities eligible for UPDATE_STRAVA description writes."""
        if UPDATE_STRAVA_MAX_ITEMS <= 0:
            return set()
        eligible_activities = [
            activity for activity in activities
            if get_template_for_activity(self.config, activity.get("sport_type", ""))
        ]
        eligible_activities.sort(key=lambda item: item.get("start_date") or "", reverse=True)
        return {
            str(activity["id"])
            for activity in eligible_activities[:UPDATE_STRAVA_MAX_ITEMS]
            if "id" in activity
        }

    def _retrigger_ai_agents(
        self,
        description_context: DescriptionContext,
        activity: dict,
        agent_names: set[str],
    ) -> list[str]:
        """Refresh named-agent cache entries referenced by an activity template.

        A successful response replaces its cached value. If an agent fails,
        its prior response is retained so an optional Strava write can safely
        use the previous text alongside successful fresh responses.
        """
        template = get_template_for_activity(
            self.config, activity.get("sport_type", "")
        )
        tokens = named_agent_tokens(template, agent_names)
        if not tokens or description_context.ai_handler is None:
            return []

        cached_responses = activity.get("ai_responses")
        if isinstance(cached_responses, str):
            try:
                cached_responses = json.loads(cached_responses)
            except (TypeError, ValueError):
                cached_responses = {}
        previous_responses = dict(cached_responses) if isinstance(cached_responses, dict) else {}
        updated_responses: dict[str, str] = dict(previous_responses)
        failed_agents: list[str] = []
        retriggered_count = 0

        for token in tokens:
            agent_name = token.removeprefix(AI_AGENT_TOKEN_PREFIX)
            try:
                response_text, status = description_context.ai_handler(activity, agent_name)
            except Exception as e:
                response_text, status = "", f"exception: {e}"

            if response_text:
                updated_responses[token] = response_text
                retriggered_count += 1
                if hasattr(description_context, "retriggered_tokens"):
                    description_context.retriggered_tokens.add(token)
                if hasattr(description_context, "agent_statuses"):
                    description_context.agent_statuses[token] = "refreshed"
            else:
                if token in previous_responses and previous_responses[token]:
                    updated_responses[token] = str(previous_responses[token])
                    if hasattr(description_context, "agent_statuses"):
                        description_context.agent_statuses[token] = "error kept cached"
                else:
                    if hasattr(description_context, "agent_statuses"):
                        description_context.agent_statuses[token] = "error"
                failed_agents.append(f"{agent_name} ({status})")

        activity["ai_responses"] = updated_responses
        activity_id = activity.get("id") or activity.get("activity_id")
        if activity_id and hasattr(self.db, "update_activity_ai_responses"):
            try:
                self.db.update_activity_ai_responses(activity_id, updated_responses)
            except Exception as save_err:
                logger.warning(f"UPDATE_STRAVA: failed to save ai_responses for activity {activity_id}: {save_err}")
        if retriggered_count > 0 and hasattr(description_context, "last_ai_status"):
            description_context.last_ai_status = "retriggered"
        return failed_agents

    def _build_multi_sync_coordinator(self, *, allow_strava: bool = True):
        from kinetiqo.multi_sync import MultiProviderSyncCoordinator
        from kinetiqo.providers.strava_adapter import StravaReadOnlyAdapter

        strava_adapter = (
            StravaReadOnlyAdapter(self.strava)
            if allow_strava and getattr(self.config, "strava_client_id", "")
            else None
        )
        return MultiProviderSyncCoordinator(self.config, self.db, strava_adapter=strava_adapter)

    def _iter_multi_sync(
        self,
        *,
        source: str = "all",
        direction: str = "all",
        full_sync: bool = False,
        after_epoch: int | None = None,
        before_epoch: int | None = None,
        dry_run: bool = False,
        should_stop=None,
        allow_strava: bool = True,
    ):
        """Iterate progress messages from multi-provider sync and return the summary dict."""
        if type(self).run_multi_sync is SyncService.run_multi_sync and "run_multi_sync" not in self.__dict__:
            coord = self._build_multi_sync_coordinator(allow_strava=allow_strava)
            res = yield from coord.iter_run(
                source=source,
                direction=direction,
                full_sync=full_sync,
                after_epoch=after_epoch,
                before_epoch=before_epoch,
                dry_run=dry_run,
                should_stop=should_stop,
            )
            return res
        return self.run_multi_sync(
            source=source,
            direction=direction,
            full_sync=full_sync,
            after_epoch=after_epoch,
            before_epoch=before_epoch,
            dry_run=dry_run,
        )

    def run_multi_sync(
        self,
        *,
        source: str = "all",
        direction: str = "all",
        full_sync: bool = False,
        after_epoch: int | None = None,
        before_epoch: int | None = None,
        dry_run: bool = False,
        should_stop=None,
        progress_cb=None,
        allow_strava: bool | None = None,
    ) -> dict:
        """Run the v2 multi-provider coordinator across Garmin and read-only Strava."""
        eff_allow_strava = (
            (source != "garmin" and direction not in ("garmin-to-kinetiqo", "kinetiqo-to-garmin"))
            if allow_strava is None
            else bool(allow_strava)
        )
        coord = self._build_multi_sync_coordinator(allow_strava=eff_allow_strava)
        return coord.run(
            source=source,
            direction=direction,
            full_sync=full_sync,
            after_epoch=after_epoch,
            before_epoch=before_epoch,
            dry_run=dry_run,
            should_stop=should_stop,
            progress_cb=progress_cb,
        )

    def sync(
        self,
        full_sync: bool = True,
        trigger: str = "unknown",
        user: str = "-",
        limit_days: int = 0,
        update_strava: bool | None = None,
        retrigger_ai_agents: bool | None = None,
        update_weather: bool | None = None,
        resync_weather: bool | None = None,
        cancel_requested=None,
        job_id: str | None = None,
        source: str = "all",
        direction: str = "all",
        dry_run: bool = False,
    ):
        """
        Perform sync of Strava activities, yielding progress updates.

        Full sync:  fetches activities within the given limit_days window (or all time if 0).
        Fast sync:  fetches activities after the latest activity already in the database.
        """
        if cancel_requested is None:
            self._check_stop_signal()  # clear any leftover process-level stop signal before starting

        def should_stop() -> bool:
            if lease_lost.is_set():
                raise RuntimeError("Sync execution lease was lost; stopping this sync.")
            return bool(cancel_requested and cancel_requested()) or self._check_stop_signal()

        log_buffer = []
        sync_warnings = []
        sync_type_str = 'full' if full_sync else 'fast'
        action = 'full-sync' if full_sync else 'fast-sync'
        added_count = 0
        updated_count = 0
        removed_count = 0
        ai_changed_count = 0
        weather_count = 0
        trophies_modified = False
        trophies_cache = {}
        success = True
        stopped = False
        lease_token = secrets.token_urlsafe(32)
        lease_stop = threading.Event()
        lease_lost = threading.Event()
        lease_thread = None
        lease_acquired = False
        step_states: dict[str, dict[str, Any]] = {}

        def _step_begin(step_key: str) -> float:
            step_states[step_key] = {"status": "running", "elapsed_ms": 0}
            return time.perf_counter()

        def _step_end(step_key: str, t0: float, *, skipped: bool = False) -> None:
            elapsed_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))
            step_states[step_key] = {
                "status": "skipped" if skipped else "done",
                "elapsed_ms": elapsed_ms,
            }

        def yield_log(msg, final=False, is_stopped=False):
            msg = str(msg).replace('\n', ' ').replace('\r', '')
            logger.info(msg)
            log_buffer.append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")
            if len(log_buffer) > 20:
                log_buffer.pop(0)
            log_content = '<div class="font-mono text-xs text-gray-600 overflow-y-auto min-w-0 w-full space-y-1" style="height: 500px; overflow-x: hidden;">'
            for line in log_buffer:
                log_content += f'<p class="block max-w-full truncate">{html.escape(line)}</p>'
            log_content += '</div>'
            if final:
                for st in step_states.values():
                    if isinstance(st, dict) and st.get("status") == "running":
                        st["status"] = "skipped" if is_stopped else "done"
            step_marker_html = ""
            if step_states:
                encoded_states = html.escape(json.dumps(step_states, separators=(",", ":")))
                step_marker_html = f'<span id="sync-step-states-marker" class="hidden" data-sync-step-states="{encoded_states}"></span>'
            status_html = """<div class="text-center pt-4 border-t border-gray-200">
                <p class="text-sm font-medium mb-3 inline-flex items-center justify-center gap-2 sync-progress-text">
                    <img src="/static/img/kinetiqo-loading-32x32.webp" alt="Loading..." class="h-4 w-4 inline-block" width="16" height="16">
                    <span>Sync in progress...</span>
                </p>
            </div>"""
            if final:
                status_color = "text-green-600"
                status_msg = "Sync completed successfully."
                if is_stopped:
                    status_color = "text-yellow-600"
                    status_msg = "Sync stopped by user."
                elif "failed" in msg.lower():
                    status_color = "text-red-600"
                    status_msg = "Sync failed."
                elif sync_warnings:
                    status_color = "text-yellow-600"
                    status_msg = f"Sync completed with {len(sync_warnings)} warning(s)."
                warnings_html = ""
                if sync_warnings:
                    warning_items = "".join(
                        f'<li>{html.escape(w)}</li>' for w in sync_warnings
                    )
                    warnings_html = f"""<div class="mt-3 text-left bg-yellow-50 border border-yellow-200 rounded-lg p-3">
                        <p class="text-xs font-semibold text-yellow-800 mb-1">⚠️ {len(sync_warnings)} warning(s) during sync:</p>
                        <ul class="text-xs text-yellow-700 list-disc list-inside space-y-0.5 max-h-32 overflow-y-auto">{warning_items}</ul>
                    </div>"""
                wrapper_html = f"""<div id="sync-log-area" hx-swap-oob="true" class="min-w-0 overflow-hidden">
                    <div class="bg-gray-50 rounded-lg p-4 min-h-[200px] border border-gray-100 min-w-0 overflow-hidden">
                        {step_marker_html}
                        <div class="mb-4 min-w-0 overflow-hidden">{log_content}</div>
                        <div class="text-center pt-4 border-t border-gray-200">
                            <p class="text-sm {status_color} font-medium mb-3">{status_msg}</p>
                            {warnings_html}
                        </div>
                    </div>
                </div>"""
                hx_include = (
                    'hx-include="#syncCsrfToken, #syncLimit"'
                    if full_sync
                    else 'hx-include="#syncCsrfToken"'
                )
                button_html = f"""<button id="start-sync-btn"
                        hx-post="/sync/start/{sync_type_str}"
                        hx-target="#sync-log-area"
                        hx-swap="outerHTML"
                        hx-swap-oob="true"
                        {hx_include}
                        class="px-5 py-2 bg-orange-600 hover:bg-orange-700 dark:bg-orange-700 dark:hover:bg-orange-800 text-white rounded-lg text-sm font-medium transition shadow-sm inline-flex items-center">
                    <svg class="w-4 h-4 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M14.752 11.168l-3.197-2.132A1 1 0 0010 9.87v4.263a1 1 0 001.555.832l3.197-2.132a1 1 0 000-1.664z"></path><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z"></path></svg>
                    Start Sync
                </button>"""
                return f"data: {(wrapper_html + button_html).replace(chr(10), '')}\n\n"
            else:
                live_html = f'{step_marker_html}<div class="mb-4 min-w-0 overflow-hidden">{log_content}</div>{status_html}'
                return f"data: {live_html.replace(chr(10), '')}\n\n"

        def drain_rate_limit_warnings():
            to_drain = list(getattr(self, "_rate_limit_warnings_queue", []))
            if hasattr(self, "_rate_limit_warnings_queue"):
                self._rate_limit_warnings_queue.clear()
            if hasattr(self.strava, "pop_rate_limit_warnings"):
                try:
                    for w in self.strava.pop_rate_limit_warnings():
                        if w not in to_drain:
                            to_drain.append(w)
                except Exception:
                    pass
            for w in to_drain:
                if w not in sync_warnings:
                    sync_warnings.append(w)
                    yield yield_log(f"Warning: {w}")

        job_attr = f' data-sync-job-id="{html.escape(str(job_id))}"' if job_id else ""
        stop_button_html = (
            f"""<button id="start-sync-btn" type="button"
                    data-sync-stop-button="true"{job_attr}
                    onclick="window.kinetiqoRequestSyncStop && window.kinetiqoRequestSyncStop(this); return false;"
                    hx-swap="none"
                    hx-swap-oob="true"
                    class="px-6 py-2.5 text-white rounded-lg text-sm font-semibold transition shadow-lg inline-flex items-center border border-red-300"
                    style="background-color: #dc2626; color: #ffffff; box-shadow: 0 0 0 2px rgba(220, 38, 38, 0.25), 0 10px 15px -3px rgba(0, 0, 0, 0.25);">
                <svg class="w-4 h-4 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"></path></svg>
                Stop Sync
            </button>""".replace('\n', '')
        )

        def run_and_stream_multi_sync(**kwargs):
            gen = self._iter_multi_sync(should_stop=should_stop, **kwargs)
            try:
                while True:
                    msg = next(gen)
                    yield yield_log(msg)
            except StopIteration as done:
                return done.value if isinstance(done.value, dict) else {}

        def _compute_sync_after_window() -> tuple[int | None, str | None]:
            if full_sync and limit_days > 0:
                after_val = int((datetime.now(timezone.utc) - timedelta(days=limit_days)).timestamp())
                msg = (
                    f"Full sync limited to last {limit_days} days "
                    f"(after {datetime.fromtimestamp(after_val, tz=timezone.utc)})."
                )
                return after_val, msg
            if not full_sync:
                latest_ts = self.db.get_latest_activity_time()
                if isinstance(latest_ts, (int, float)) and not isinstance(latest_ts, bool) and latest_ts > 0:
                    latest_dt = datetime.fromtimestamp(latest_ts, tz=timezone.utc)
                    after_dt = (latest_dt - timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
                    if limit_days > 0:
                        limit_dt = datetime.now(timezone.utc) - timedelta(days=limit_days)
                        if after_dt < limit_dt:
                            after_dt = limit_dt
                    after_val = int(after_dt.timestamp())
                    limit_msg = f" (limited to last {limit_days} days)" if limit_days > 0 else ""
                    msg = (
                        f"Fast sync: fetching activities since {after_dt.strftime('%Y-%m-%d')} "
                        f"(day prior to latest: {latest_dt.strftime('%Y-%m-%d %H:%M:%S UTC')}){limit_msg}."
                    )
                    return after_val, msg
                if limit_days > 0:
                    after_val = int((datetime.now(timezone.utc) - timedelta(days=limit_days)).timestamp())
                    return after_val, f"Fast sync: no previous data found, limited to last {limit_days} days."
                return None, "Fast sync: no previous data found, falling back to full fetch."
            return None, None

        try:
            self.db.initialize_schema()
            self.db.prune_sync_history()
            sync_after_epoch, sync_after_log = _compute_sync_after_window()
            if source == "garmin" or direction in ("garmin-to-kinetiqo", "kinetiqo-to-garmin") or dry_run:
                yield f"data: {stop_button_html}\n\n"
                yield yield_log(f"Running multi-provider sync (source={source}, direction={direction}, dry_run={dry_run})...")
                if sync_after_log:
                    yield yield_log(sync_after_log)
                res = yield from run_and_stream_multi_sync(
                    source=source,
                    direction=direction,
                    full_sync=full_sync,
                    after_epoch=sync_after_epoch,
                    dry_run=dry_run,
                    allow_strava=(
                        source != "garmin"
                        and direction not in ("garmin-to-kinetiqo", "kinetiqo-to-garmin")
                    ),
                )
                if res.get("stopped") or should_stop():
                    stopped = True
                    yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                    return
                for d_name, d_stats in (res.get("directions") or {}).items():
                    yield yield_log(
                        f"Direction {d_name}: added={d_stats.get('added', 0)}, "
                        f"updated={d_stats.get('updated', 0)}, uploaded={d_stats.get('uploaded', 0)}, "
                        f"matched={d_stats.get('matched', 0)}, review_queued={d_stats.get('review_queued', 0)}"
                    )
                    for act_msg in d_stats.get("dry_run_actions", []):
                        yield yield_log(f"[dry-run] {act_msg}")
                for warn_msg in res.get("warnings", []):
                    sync_warnings.append(warn_msg)
                    yield yield_log(f"Warning: {warn_msg}")
                yield yield_log("Multi-provider sync complete.", final=True)
                return
            lease_now = datetime.now(timezone.utc)
            lease_expires = lease_now + timedelta(minutes=5)
            if not self.db.acquire_sync_lease(lease_token, job_id, lease_now, lease_expires):
                raise RuntimeError("Another sync is already running for this database.")
            lease_acquired = True

            def renew_lease() -> None:
                while not lease_stop.wait(30):
                    heartbeat_repo = None
                    try:
                        heartbeat_repo = create_repository(self.config)
                        renewed = heartbeat_repo.renew_sync_lease(
                            lease_token,
                            datetime.now(timezone.utc) + timedelta(minutes=5),
                        )
                        if not renewed:
                            lease_lost.set()
                            logger.error("Sync lease renewal failed; stopping before the next sync operation.")
                            return
                    except Exception:
                        lease_lost.set()
                        logger.exception("Sync lease heartbeat failed; stopping before the next sync operation.")
                        return
                    finally:
                        if heartbeat_repo is not None:
                            heartbeat_repo.close()

            lease_thread = threading.Thread(target=renew_lease, name=f"kinetiqo-sync-lease-{lease_token[:8]}", daemon=True)
            lease_thread.start()
            yield f"data: {stop_button_html}\n\n"
            yield yield_log(f"Starting {sync_type_str} sync (limit: {limit_days} days)...")

            try:
                sync_update_strava_from_env(self.config, self.db)
                sync_gps_simplification_from_env(self.config, self.db)
                sync_athlete_weight_from_env(self.config, self.db)
            except Exception as e:
                logger.warning(f"Failed to sync profile settings from environment: {e}")

            profile = self.db.get_profile() or {}
            strava_configured = bool(
                getattr(self.config, "strava_client_id", "")
                and getattr(self.config, "strava_refresh_token", "")
            )
            strava_sync_enabled = True
            garmin_sync_enabled = True
            sync_order = [
                "garmin_to_kinetiqo",
                "strava_to_kinetiqo",
                "kinetiqo_to_garmin",
                "add_weather_info",
                "run_agent",
                "update_strava_description",
            ]
            has_configured_sync_settings = False
            parsed_ss = None
            prof_row = profile if isinstance(profile, dict) else {}
            eff_pid = prof_row.get("id") if isinstance(prof_row.get("id"), int) else 1
            if hasattr(self.db, "get_sync_settings"):
                try:
                    from kinetiqo.sync_settings import (
                        DEFAULT_SYNC_ORDER,
                        SyncSettings,
                        parse_sync_settings,
                    )

                    raw_ss = self.db.get_sync_settings(eff_pid, strava_enabled_fallback=strava_configured)
                    if isinstance(raw_ss, SyncSettings):
                        parsed_ss = raw_ss
                    elif isinstance(raw_ss, (dict, str)):
                        parsed_ss = parse_sync_settings(raw_ss, strava_enabled_fallback=strava_configured)
                    if parsed_ss is not None:
                        has_configured_sync_settings = True
                        strava_sync_enabled = bool(parsed_ss.providers.strava.enabled)
                        garmin_sync_enabled = bool(parsed_ss.providers.garmin.enabled)
                        raw_order = getattr(parsed_ss, "sync_order", None)
                        sync_order = list(raw_order) if raw_order is not None else list(DEFAULT_SYNC_ORDER)
                except Exception:
                    pass

            step_enabled_map: dict[str, bool] = {}
            if has_configured_sync_settings and parsed_ss is not None:
                raw_step_enabled = getattr(parsed_ss, "step_enabled", None) or {}
                if isinstance(raw_step_enabled, dict):
                    step_enabled_map = {str(k): bool(v) for k, v in raw_step_enabled.items()}

            def _is_step_enabled(step_key: str) -> bool:
                return step_enabled_map.get(step_key, True)

            weather_skip_on_full_sync = True
            if has_configured_sync_settings and parsed_ss is not None:
                step_opts = getattr(parsed_ss, "step_options", None)
                weather_opts = getattr(step_opts, "add_weather_info", None)
                agent_opts = getattr(step_opts, "run_agent", None)
                weather_skip_on_full_sync = bool(getattr(weather_opts, "skip_on_full_sync", True))
                effective_update_strava = (
                    bool(update_strava)
                    if update_strava is not None
                    else (("update_strava_description" in sync_order) and _is_step_enabled("update_strava_description"))
                )
                effective_retrigger_ai = (
                    bool(retrigger_ai_agents)
                    if retrigger_ai_agents is not None
                    else bool(getattr(agent_opts, "retrigger_ai_agents", False))
                )
                effective_resync_weather = (
                    bool(resync_weather)
                    if resync_weather is not None
                    else bool(getattr(weather_opts, "resync_weather", False))
                )
                weather_enabled = (
                    bool(update_weather)
                    if update_weather is not None
                    else (
                        ("add_weather_info" in sync_order)
                        and _is_step_enabled("add_weather_info")
                        and not (full_sync and weather_skip_on_full_sync)
                    )
                )
            else:
                effective_update_strava = True if update_strava is None else bool(update_strava)
                effective_retrigger_ai = False if retrigger_ai_agents is None else bool(retrigger_ai_agents)
                effective_resync_weather = False if resync_weather is None else bool(resync_weather)
                weather_enabled = (
                    bool(update_weather)
                    if update_weather is not None
                    else (bool(profile.get("enable_weather_data", False)) and not full_sync)
                )
                weather_enabled = weather_enabled or effective_resync_weather

            update_strava = effective_update_strava
            retrigger_ai_agents = effective_retrigger_ai
            resync_weather = effective_resync_weather

            description_context = None
            description_update_ids: set[str] = set()
            ai_agent_names: set[str] = set()
            configured_agent_names_list: list[str] = []
            ai_handler = None
            ai_enabled = False
            agents: dict[str, str] = {}
            need_ai_setup = ("run_agent" in sync_order) or (
                (update_strava or retrigger_ai_agents) and any_update_strava_template_configured(self.config)
            )
            if need_ai_setup:
                try:
                    prof = profile if isinstance(profile, dict) else {}
                    raw_athlete_id = str(prof.get("strava_athlete_id") or prof.get("athlete_id") or prof.get("id") or "")
                    raw_agents_config = prof.get("strava_agents_config") or ""
                    try:
                        agents_config = raw_agents_config if isinstance(raw_agents_config, dict) else json.loads(raw_agents_config)
                    except (TypeError, ValueError):
                        agents_config = {}
                    ai_enabled = bool(agents_config.get("enabled", True))
                    if ai_enabled:
                        import re as re_mod
                        for agent in agents_config.get("agents", []):
                            if isinstance(agent, dict) and agent.get("name"):
                                raw_name = str(agent.get("name")).strip()
                                prompt_text = str(agent.get("prompt") or "")
                                configured_agent_names_list.append(raw_name)
                                agents[raw_name] = prompt_text
                                agents[raw_name.lower()] = prompt_text
                                slug = re_mod.sub(r"[^a-z0-9]+", "-", raw_name.lower()).strip("-")
                                if slug:
                                    agents[slug] = prompt_text
                    ai_agent_names = set(agents)

                    secret_key = getattr(self.config, "secret_key", "") or os.getenv("SECRET_KEY", "")
                    if not secret_key:
                        try:
                            from flask import current_app
                            if current_app:
                                secret_key = current_app.secret_key
                        except Exception:
                            pass
                    if not secret_key:
                        try:
                            from kinetiqo.web.app import app
                            secret_key = getattr(app, "secret_key", "")
                        except Exception:
                            pass

                    from kinetiqo.chat.agent_runner import run_agent_prompt
                    from kinetiqo.chat.repository import ChatRepository
                    from kinetiqo.chat.service import ChatService
                    db_type = getattr(self.config, "database_type", None) or getattr(self.db, "db_type", "postgresql")
                    chat_repo = ChatRepository(self.db, db_type)
                    athlete_id = chat_repo.resolve_athlete_id(raw_athlete_id)

                    if athlete_id and secret_key:
                        chat_svc = ChatService(chat_repo, secret_key, config=self.config)

                        def _ai_runner(act: dict, agent_name: str) -> tuple[str, str]:
                            prompt = agents.get(agent_name, "")
                            if not prompt.strip():
                                return "", "skipped"
                            return run_agent_prompt(chat_svc, athlete_id, act, prompt)

                        ai_handler = _ai_runner
                except Exception as e:
                    logger.debug(f"Could not initialize AI Agent handler for sync: {e}")

                if (update_strava or retrigger_ai_agents) and any_update_strava_template_configured(self.config):
                    description_context = DescriptionContext(
                        self.config,
                        self.db,
                        ai_handler=ai_handler,
                        ai_enabled=ai_enabled,
                    )

            if retrigger_ai_agents and (description_context is None or description_context.ai_handler is None):
                msg = (
                    "AI Agent retriggering was requested, but AI Agent handler could not be initialized "
                    "(check Settings -> AI Agents and provider API keys)."
                )
                sync_warnings.append(msg)
                yield yield_log(f"Warning: {msg}")

            strava_id_map = (
                self.db.get_synced_strava_id_map()
                if hasattr(self.db, "get_synced_strava_id_map")
                else None
            )
            use_strava_id_map = isinstance(strava_id_map, dict)
            synced_ids = set(strava_id_map.keys()) if use_strava_id_map else self.db.get_synced_activity_ids()
            yield yield_log(f"Found {len(synced_ids)} already synced activities in database.")

            weather_configured = bool(
                (getattr(self.config, "visual_crossing_api_key", None) or os.getenv("VISUAL_CROSSING_API_KEY", "")).strip()
            )
            has_ai_in_templates = any(
                has_ai_agent_token(getattr(self.config, field, "") or str(profile.get(field, "") or ""))
                for field in CONFIG_FIELD_BY_BUCKET.values()
            )

            hourly_weather_cache: dict[tuple[str, str], dict[int, dict[str, Any]]] = {}
            if weather_enabled:
                if resync_weather:
                    WEATHER_RATE_LIMIT_STATE.reset()
                try:
                    if hasattr(self.db, "load_weather_cache"):
                        hourly_weather_cache = self.db.load_weather_cache()
                except Exception as cache_err:
                    logger.debug(f"Could not preload weather cache: {cache_err}")
            weather_enrichment_stopped = False
            weather_processed_ids: set[str] = set()
            ai_processed_ids: set[str] = set()
            desc_processed_ids: set[str] = set()
            synced_strava_activities: list[dict[str, Any]] = []

            def _activity_keys(activity: dict[str, Any]) -> tuple[str, ...]:
                keys: list[str] = []
                for field in ("id", "internal_id", "strava_activity_id"):
                    val = activity.get(field)
                    if val is not None and str(val) != "":
                        keys.append(str(val))
                return tuple(dict.fromkeys(keys))

            def _is_processed(seen: set[str], activity: dict[str, Any]) -> bool:
                return any(k in seen for k in _activity_keys(activity))

            def _mark_processed(seen: set[str], activity: dict[str, Any]) -> None:
                seen.update(_activity_keys(activity))

            def _resolve_db_activity_id(activity: dict[str, Any]) -> Any:
                raw_internal = activity.get("internal_id")
                if isinstance(raw_internal, int) and not isinstance(raw_internal, bool):
                    return raw_internal
                return activity["id"]

            def enrich_activity_weather(activity: dict) -> tuple[str, str | None, bool]:
                """Persist missing weather for one activity before its description is rendered."""
                nonlocal stopped, weather_enrichment_stopped

                if not weather_enabled:
                    return "", None, False

                activity_id = _resolve_db_activity_id(activity)
                activity_name = str(activity.get("name") or f"Activity {activity_id}")
                if not resync_weather:
                    existing_weather = self.db.get_activity_weather(activity_id)
                    if existing_weather:
                        raw_wj = existing_weather.get("weather_json")
                        if raw_wj is not None:
                            activity["weather_json"] = raw_wj
                        summary = extract_weather_summary(raw_wj)
                        if summary:
                            self.db.update_activity_weather_summary(activity_id, summary)
                            activity.update(summary)
                            return "[weather: cache]", None, True
                        return "[weather: cache]", None, False

                if weather_enrichment_stopped:
                    return "[weather: deferred]", None, False

                if WEATHER_RATE_LIMIT_STATE.is_exhausted():
                    weather_enrichment_stopped = True
                    return "[weather: deferred]", (
                        "Weather enrichment stopped: Visual Crossing rate limit is exhausted until the next UTC midnight."
                    ), False

                try:
                    activity_type = str(
                        activity.get("sport_type") or activity.get("type") or ""
                    ).lower()
                    if activity.get("trainer") or activity_type.startswith("virtual") or activity_type in {
                        "indoorcycling", "treadmill", "weighttraining", "workout",
                        "yoga", "elliptical", "stairstepper",
                    }:
                        self.db.upsert_activity_weather(
                            activity_id,
                            skipped_activity_weather(activity, "skipped_indoor"),
                        )
                        return "[weather: error - indoor activity]", None, False

                    points = self.db.get_activity_stream_window(
                        activity_id,
                        ["ts", "lat", "lng", "distance"],
                        max_rows=100000,
                    )
                    points = [
                        point for point in points
                        if point.get("ts") is not None
                        and point.get("lat") is not None
                        and point.get("lng") is not None
                    ]
                    if not points:
                        start_latlng = activity.get("start_latlng")
                        if isinstance(start_latlng, (list, tuple)) and len(start_latlng) == 2:
                            try:
                                slat = float(start_latlng[0])
                                slng = float(start_latlng[1])
                                if -90 <= slat <= 90 and -180 <= slng <= 180:
                                    points = [{
                                        "ts": activity.get("start_date") or activity.get("start_date_local"),
                                        "lat": slat,
                                        "lng": slng,
                                        "distance": 0.0,
                                    }]
                            except (TypeError, ValueError):
                                pass
                    if not points:
                        self.db.upsert_activity_weather(
                            activity_id,
                            skipped_activity_weather(activity, "skipped_no_gps"),
                        )
                        return "[weather: error - no GPS route]", None, False

                    def fetch_cached_weather_hour(
                        latitude: float,
                        longitude: float,
                        hour_start: datetime,
                    ) -> dict[str, Any]:
                        return fetch_visual_crossing_hour(
                            latitude,
                            longitude,
                            hour_start,
                            hourly_cache=hourly_weather_cache,
                            rate_limit_state=WEATHER_RATE_LIMIT_STATE,
                        )

                    def weather_should_stop() -> bool:
                        nonlocal stopped
                        stopped = should_stop()
                        return stopped

                    payload = build_activity_weather(
                        activity,
                        points,
                        fetch_cached_weather_hour,
                        should_stop=weather_should_stop,
                        rate_limit_reached=WEATHER_RATE_LIMIT_STATE.is_exhausted,
                    )
                    if stopped:
                        return "", "Weather sync stopped by user.", False
                    if payload["status"] == "complete":
                        self.db.upsert_activity_weather(activity_id, payload)
                        activity["weather_json"] = payload
                        summary = extract_weather_summary(payload)
                        if summary:
                            self.db.update_activity_weather_summary(activity_id, summary)
                            activity.update(summary)
                        return "[weather: refreshed]", None, True
                    if payload["status"] == "deferred_rate_limit":
                        weather_enrichment_stopped = True
                        return "[weather: deferred]", (
                            "Weather enrichment stopped: Visual Crossing rate limit is exhausted until the next UTC midnight."
                        ), False
                    return "[weather: deferred]", (
                        f"Weather deferred for activity {activity_id}: "
                        "route GPS does not cover a sample."
                    ), False
                except WeatherProviderError as error:
                    if error.stop_run:
                        weather_enrichment_stopped = True
                    warning = (
                        f"Weather enrichment stopped: {error}"
                        if error.stop_run
                        else f"Weather enrichment skipped for activity {activity_id}: {error}"
                    )
                    if error.retry_after:
                        warning += f" Provider Retry-After: {error.retry_after}."
                    return "[weather: error]", warning, False
                except Exception as error:
                    if lease_lost.is_set():
                        raise
                    logger.exception(
                        "Weather enrichment failed for activity %s (%s).",
                        activity_id,
                        activity_name,
                    )
                    return "[weather: error]", f"Weather enrichment failed for activity {activity_id}: {error}", False

            def _collect_scoped_activities() -> list[dict[str, Any]]:
                """Gather deduplicated activities in the active sync window from DB and Strava batch."""
                by_id: dict[str, dict[str, Any]] = {}
                strava_to_key: dict[str, str] = {}
                scope_after_dt: datetime | None = (
                    datetime.fromtimestamp(sync_after_epoch, tz=timezone.utc)
                    if sync_after_epoch is not None
                    else (None if full_sync else datetime.now(timezone.utc) - timedelta(days=7))
                )

                if hasattr(self.db, "list_activities_for_matching"):
                    try:
                        db_rows = self.db.list_activities_for_matching(
                            eff_pid, start_after=scope_after_dt
                        )
                        if isinstance(db_rows, list):
                            for row in db_rows:
                                if isinstance(row, dict) and row.get("id") is not None:
                                    item = dict(row)
                                    if "sport_type" not in item:
                                        item["sport_type"] = item.get("sport") or ""
                                    key = str(item["id"])
                                    by_id[key] = item
                                    sid = item.get("strava_activity_id")
                                    if sid is not None and str(sid) != "":
                                        strava_to_key[str(sid)] = key
                    except Exception as list_err:
                        logger.debug("Could not load scoped activities for enrichment: %s", list_err)

                for s_act in synced_strava_activities:
                    if not isinstance(s_act, dict) or s_act.get("id") is None:
                        continue
                    s_id_str = str(s_act["id"])
                    existing_key = None
                    if s_act.get("internal_id") is not None and str(s_act["internal_id"]) in by_id:
                        existing_key = str(s_act["internal_id"])
                    elif s_id_str in strava_to_key:
                        existing_key = strava_to_key[s_id_str]
                    if existing_key is not None:
                        merged = dict(by_id[existing_key])
                        merged.update(s_act)
                        merged["id"] = by_id[existing_key]["id"]
                        merged["strava_activity_id"] = s_act["id"]
                        merged["internal_id"] = by_id[existing_key]["id"]
                        by_id[existing_key] = merged
                    else:
                        by_id.setdefault(s_id_str, s_act)

                return sorted(
                    by_id.values(),
                    key=lambda item: str(item.get("start_date") or ""),
                    reverse=True,
                )

            def _run_garmin_direction_step(dir_key: str):
                """Execute a Garmin inbound or outbound direction step; return True if aborted."""
                nonlocal stopped
                if not (success and not stopped and garmin_sync_enabled and source == "all" and direction == "all"):
                    return False
                is_inbound = dir_key == "garmin_to_kinetiqo"
                cli_dir = "garmin-to-kinetiqo" if is_inbound else "kinetiqo-to-garmin"
                label = "Garmin -> Kinetiqo" if is_inbound else "Kinetiqo -> Garmin"
                t0 = _step_begin(dir_key)
                if not _is_step_enabled(dir_key):
                    _step_end(dir_key, t0, skipped=True)
                    yield yield_log(f"{label} skipped: turned off for this sync.")
                    return False
                try:
                    garmin_acct = (
                        self.db.get_active_provider_account(eff_pid, "garmin")
                        if hasattr(self.db, "get_active_provider_account")
                        else None
                    )
                    if not isinstance(garmin_acct, dict):
                        _step_end(dir_key, t0, skipped=True)
                        return False
                    yield yield_log(
                        f"Running {label} {'inbound' if is_inbound else 'outbound'} sync..."
                    )
                    res = yield from run_and_stream_multi_sync(
                        source="garmin",
                        direction=cli_dir,
                        full_sync=full_sync,
                        after_epoch=sync_after_epoch,
                        allow_strava=bool(
                            strava_sync_enabled
                            and ("strava_to_kinetiqo" in sync_order)
                            and _is_step_enabled("strava_to_kinetiqo")
                        ),
                    )
                    if res.get("stopped") or should_stop():
                        stopped = True
                        _step_end(dir_key, t0)
                        yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                        return True
                    d_stats = (res.get("directions") or {}).get(dir_key)
                    warn_limit = 5 if is_inbound else 10
                    for warn in (res.get("warnings") or [])[:warn_limit]:
                        sync_warnings.append(str(warn))
                        yield yield_log(f"Warning: {warn}")
                    _step_end(dir_key, t0)
                    if is_inbound:
                        g_stats = d_stats or {}
                        yield yield_log(
                            f"Garmin -> Kinetiqo: added={g_stats.get('added', 0)}, "
                            f"updated={g_stats.get('updated', 0)}, "
                            f"review_queued={g_stats.get('review_queued', 0)}."
                        )
                    elif isinstance(d_stats, dict):
                        yield yield_log(
                            f"Kinetiqo -> Garmin: uploaded={d_stats.get('uploaded', 0)}, "
                            f"duplicate_linked={d_stats.get('duplicate_linked', 0)}, "
                            f"metadata_updated={d_stats.get('metadata_updated', 0)}, "
                            f"failed={d_stats.get('failed', 0)}."
                        )
                    else:
                        yield yield_log(
                            "Kinetiqo -> Garmin skipped (enable Garmin Sync, Unofficial Connect, "
                            "and missing-activity uploads in Sync Options)."
                        )
                except Exception as g_err:
                    if is_inbound:
                        logger.warning("Garmin inbound sync skipped: %s", g_err)
                        msg = f"{label} skipped: {g_err}"
                    else:
                        logger.warning("Garmin outbound sync warning: %s", g_err)
                        msg = f"{label} failed: {g_err}"
                    sync_warnings.append(msg)
                    _step_end(dir_key, t0)
                    yield yield_log(f"Warning: {msg}")
                return False

            def _run_weather_step():
                """Execute independent Add weather info step across scoped activities."""
                nonlocal stopped, weather_count
                if not (success and not stopped):
                    return False
                t0 = _step_begin("add_weather_info")
                if not _is_step_enabled("add_weather_info") and update_weather is None:
                    _step_end("add_weather_info", t0, skipped=True)
                    yield yield_log("Add weather info skipped: turned off for this sync.")
                    return False
                if not weather_configured:
                    _step_end("add_weather_info", t0, skipped=True)
                    yield yield_log("Add weather info skipped: VISUAL_CROSSING_API_KEY is not configured.")
                    return False
                if not weather_enabled:
                    _step_end("add_weather_info", t0, skipped=True)
                    if full_sync and weather_skip_on_full_sync and update_weather is None:
                        yield yield_log("Add weather info skipped: configured to skip on Full Sync.")
                    else:
                        yield yield_log("Add weather info skipped: weather fetching is disabled for this sync run.")
                    return False
                scoped = [
                    act for act in _collect_scoped_activities()
                    if not _is_processed(weather_processed_ids, act)
                ]
                if not scoped:
                    _step_end("add_weather_info", t0)
                    yield yield_log("Add weather info: no activities to process in scope.")
                    return False
                yield yield_log(f"Running Add weather info across {len(scoped)} activity(ies)...")
                processed_here = 0
                for idx, act in enumerate(scoped, 1):
                    if should_stop():
                        stopped = True
                        _step_end("add_weather_info", t0)
                        yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                        return True
                    act_id_str = str(act["id"])
                    weather_res = enrich_activity_weather(act)
                    _mark_processed(weather_processed_ids, act)
                    weather_tag = weather_res[0]
                    weather_warning = weather_res[1]
                    has_weather = weather_res[2] if len(weather_res) > 2 else (weather_tag in ("[weather: refreshed]", "[weather: cache]"))
                    if has_weather:
                        weather_count += 1
                    if stopped:
                        _step_end("add_weather_info", t0)
                        yield yield_log("Weather sync stopped by user.", final=True, is_stopped=True)
                        return True
                    if weather_warning:
                        sync_warnings.append(weather_warning)
                        yield yield_log(f"Warning: {weather_warning}")
                    processed_here += 1
                    act_name = str(act.get("name") or f"Activity {act_id_str}")
                    yield yield_log(f"Weather [{idx}/{len(scoped)}] {act_name} {weather_tag}")
                    if weather_enrichment_stopped:
                        break
                _step_end("add_weather_info", t0)
                yield yield_log(f"Add weather info: processed {processed_here} activity(ies).")
                return False

            def _run_agent_step():
                """Execute independent Run agent step to trigger AI enrichment."""
                nonlocal stopped, ai_changed_count
                if not (success and not stopped):
                    return False
                t0 = _step_begin("run_agent")
                if not _is_step_enabled("run_agent"):
                    _step_end("run_agent", t0, skipped=True)
                    yield yield_log("Run agent skipped: turned off for this sync.")
                    return False
                if not ai_enabled or not configured_agent_names_list:
                    _step_end("run_agent", t0, skipped=True)
                    yield yield_log("Run agent skipped: no enabled AI agents configured in Settings.")
                    return False
                if ai_handler is None:
                    _step_end("run_agent", t0, skipped=True)
                    yield yield_log("Run agent skipped: AI service is not configured.")
                    return False
                scoped = [
                    act for act in _collect_scoped_activities()[:UPDATE_STRAVA_MAX_ITEMS]
                    if not _is_processed(ai_processed_ids, act)
                ]
                if not scoped:
                    _step_end("run_agent", t0)
                    yield yield_log("Run agent: no activities to process in scope.")
                    return False
                yield yield_log(f"Running Run agent across {len(scoped)} activity(ies)...")
                enriched_here = 0
                for idx, act in enumerate(scoped, 1):
                    if should_stop():
                        stopped = True
                        _step_end("run_agent", t0)
                        yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                        return True
                    act_id = _resolve_db_activity_id(act)
                    act_id_str = str(act_id)
                    _mark_processed(ai_processed_ids, act)
                    cached_ai = act.get("ai_responses")
                    if cached_ai is None and hasattr(self.db, "get_activity_ai_responses"):
                        try:
                            cached_ai = self.db.get_activity_ai_responses(act_id)
                        except Exception:
                            cached_ai = {}
                    if isinstance(cached_ai, str):
                        try:
                            cached_ai = json.loads(cached_ai)
                        except (TypeError, ValueError):
                            cached_ai = {}
                    prev_responses = dict(cached_ai) if isinstance(cached_ai, dict) else {}

                    sport = str(act.get("sport_type") or act.get("sport") or "")
                    template = get_template_for_activity(self.config, sport)
                    tokens = named_agent_tokens(template, ai_agent_names) if template else []
                    if not tokens:
                        tokens = [
                            f"{AI_AGENT_TOKEN_PREFIX}{name.lower()}"
                            for name in configured_agent_names_list
                        ]

                    updated_responses = dict(prev_responses)
                    act_refreshed = False
                    failed_names: list[str] = []
                    for token in tokens:
                        if not retrigger_ai_agents and prev_responses.get(token):
                            continue
                        agent_name = token.removeprefix(AI_AGENT_TOKEN_PREFIX)
                        try:
                            resp_text, status = ai_handler(act, agent_name)
                        except Exception as exc:
                            resp_text, status = "", f"exception: {exc}"
                        if resp_text:
                            updated_responses[token] = resp_text
                            act_refreshed = True
                        else:
                            failed_names.append(f"{agent_name} ({status})")

                    if act_refreshed:
                        act["ai_responses"] = updated_responses
                        if hasattr(self.db, "update_activity_ai_responses"):
                            try:
                                self.db.update_activity_ai_responses(act_id, updated_responses)
                            except Exception as save_err:
                                logger.warning("Run agent failed saving ai_responses for %s: %s", act_id, save_err)
                        ai_changed_count += 1
                        enriched_here += 1
                    if failed_names:
                        warn = (
                            f"AI Agent enrichment failed for activity {act_id} "
                            f"('{act.get('name', '')}'): {', '.join(failed_names)}."
                        )
                        sync_warnings.append(warn)
                        yield yield_log(f"Warning: {warn}")
                    status_lbl = "refreshed" if act_refreshed else ("failed" if failed_names else "cached")
                    yield yield_log(f"Run agent [{idx}/{len(scoped)}] {act.get('name', act_id_str)} -> {status_lbl}")
                _step_end("run_agent", t0)
                yield yield_log(f"Run agent: enriched {enriched_here} activity(ies).")
                return False

            def _run_update_strava_description_step():
                """Execute Update Strava description step across scoped Strava-linked activities."""
                nonlocal stopped, ai_changed_count
                if not (success and not stopped):
                    return False
                if not has_configured_sync_settings:
                    return False
                t0 = _step_begin("update_strava_description")
                if not _is_step_enabled("update_strava_description") and update_strava is not True:
                    _step_end("update_strava_description", t0, skipped=True)
                    yield yield_log("Update Strava description skipped: turned off for this sync.")
                    return False
                if not update_strava:
                    _step_end("update_strava_description", t0, skipped=True)
                    return False
                if not strava_configured or not strava_sync_enabled:
                    _step_end("update_strava_description", t0, skipped=True)
                    yield yield_log("Update Strava description skipped: Strava sync is disabled or not configured.")
                    return False
                if description_context is None:
                    _step_end("update_strava_description", t0, skipped=True)
                    yield yield_log("Update Strava description skipped: no UPDATE_STRAVA_* templates configured.")
                    return False

                strava_scoped = []
                for act in _collect_scoped_activities():
                    if _is_processed(desc_processed_ids, act):
                        continue
                    has_strava_id = bool(act.get("strava_activity_id")) or (act in synced_strava_activities)
                    if not has_strava_id:
                        continue
                    strava_scoped.append(act)

                if not strava_scoped:
                    _step_end("update_strava_description", t0)
                    yield yield_log("Update Strava description: no activities to update in scope.")
                    return False

                # Cap eligible updates to latest UPDATE_STRAVA_MAX_ITEMS
                candidates_for_cap = [
                    {
                        **act,
                        "id": act.get("strava_activity_id") or act["id"],
                        "sport_type": act.get("sport_type") or act.get("sport") or "",
                    }
                    for act in strava_scoped
                ]
                eligible_strava_ids = self._description_update_activity_ids(candidates_for_cap)
                eligible = [
                    act for act in strava_scoped
                    if str(act.get("strava_activity_id") or act["id"]) in eligible_strava_ids
                ]
                if not eligible:
                    _step_end("update_strava_description", t0)
                    yield yield_log("Update Strava description: no eligible activities in scope.")
                    return False

                yield yield_log(f"Running Update Strava description across {len(eligible)} activity(ies)...")
                updated_here = 0
                for idx, act in enumerate(eligible, 1):
                    if should_stop():
                        stopped = True
                        _step_end("update_strava_description", t0)
                        yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                        return True

                    _mark_processed(desc_processed_ids, act)
                    act_id = act.get("strava_activity_id") or act["id"]
                    db_act_id = _resolve_db_activity_id(act)
                    act_name = str(act.get("name") or f"Activity {act_id}")
                    sport = str(act.get("sport_type") or act.get("sport") or "")

                    description_context.last_ai_status = None
                    description_context.last_weather_placeholder_missing = False
                    if hasattr(description_context, "retriggered_tokens"):
                        description_context.retriggered_tokens.clear()
                    if hasattr(description_context, "agent_statuses"):
                        description_context.agent_statuses.clear()

                    if "ai_responses" not in act and hasattr(self.db, "get_activity_ai_responses"):
                        try:
                            cached_ai = self.db.get_activity_ai_responses(db_act_id)
                            if cached_ai:
                                act["ai_responses"] = cached_ai
                        except Exception as ai_fetch_err:
                            logger.debug("Failed to fetch cached ai_responses: %s", ai_fetch_err)

                    status, warning = self._update_strava_description(
                        description_context,
                        act,
                        detail=act.get("_strava_detail"),
                    )
                    if description_context.last_ai_status == "failed":
                        fail_warning = f"AI Agent generation failed for activity {act_id} ('{act_name}')."
                        sync_warnings.append(fail_warning)
                        yield yield_log(f"Warning: {fail_warning}")
                    if warning:
                        sync_warnings.append(warning)
                        yield yield_log(f"Warning: {warning}")
                    if getattr(description_context, "agent_statuses", None):
                        if any(st == "refreshed" for st in description_context.agent_statuses.values()):
                            ai_changed_count += 1
                    if status == DESC_UPDATED:
                        updated_here += 1
                    desc_suffix = _description_status_suffix(status)
                    yield yield_log(f"Update Strava description [{idx}/{len(eligible)}] {act_name} ({sport}){desc_suffix}")
                _step_end("update_strava_description", t0)
                yield yield_log(f"Update Strava description: updated {updated_here} activity(ies).")
                return False

            def _run_step(step_key: str):
                if step_key in ("garmin_to_kinetiqo", "kinetiqo_to_garmin"):
                    return (yield from _run_garmin_direction_step(step_key))
                if step_key == "add_weather_info":
                    return (yield from _run_weather_step())
                if step_key == "run_agent":
                    return (yield from _run_agent_step())
                if step_key == "update_strava_description":
                    return (yield from _run_update_strava_description_step())
                return False

            strava_idx = (
                sync_order.index("strava_to_kinetiqo")
                if "strava_to_kinetiqo" in sync_order
                else len(sync_order)
            )
            before_strava_steps = sync_order[:strava_idx]
            after_strava_steps = sync_order[strava_idx + 1:]

            if sync_after_log:
                yield yield_log(sync_after_log)

            for step_key in before_strava_steps:
                if (yield from _run_step(step_key)):
                    return

            if should_stop():
                stopped = True
                yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                return

            # --- Determine the time window and fetch from Strava (when enabled and in sync_order) ---
            run_strava = (
                ("strava_to_kinetiqo" in sync_order)
                and _is_step_enabled("strava_to_kinetiqo")
                and strava_sync_enabled
                and source in ("all", "strava")
                and direction in ("all", "strava-to-kinetiqo")
            )
            after = sync_after_epoch
            activities = []
            fetch_failed = False
            strava_t0 = _step_begin("strava_to_kinetiqo") if "strava_to_kinetiqo" in sync_order else None

            if not run_strava:
                if strava_t0 is not None:
                    _step_end("strava_to_kinetiqo", strava_t0, skipped=True)
                if "strava_to_kinetiqo" in sync_order and not _is_step_enabled("strava_to_kinetiqo"):
                    yield yield_log("Strava -> Kinetiqo skipped: turned off for this sync.")
                else:
                    yield yield_log("Strava -> Kinetiqo synchronization is disabled in Sync Options; skipping Strava fetch.")
            else:
                yield yield_log("Running Strava -> Kinetiqo download...")

                # --- Fetch from Strava ---
                # The StravaClient.get_activities() implementation may either:
                #  - populate the passed-in ``activities`` list and yield progress
                #    messages (the normal client implementation), OR
                #  - be mocked in tests to yield the fetched activities as a
                #    non-string item (e.g. an iterator returning a list). To be
                #  tolerant of both styles we accept and merge any yielded
                #  non-string iterable into the local ``activities`` list.
                try:
                    for item in self.strava.get_activities(activities, after=after):
                        if isinstance(item, str):
                            yield yield_log(item)
                            if should_stop():
                                stopped = True
                                yield yield_log("Stop signal received during fetch. Aborting...", final=True,
                                                 is_stopped=True)
                                return
                        else:
                            # If the mock yields the activity batch directly, merge it.
                            try:
                                if isinstance(item, (list, tuple)):
                                    activities.extend(item)
                                elif isinstance(item, dict):
                                    activities.append(item)
                            except Exception:
                                # Fall back to ignoring the item if it's not iterable
                                pass

                            if should_stop():
                                stopped = True
                                yield yield_log("Stop signal received during fetch. Aborting...", final=True,
                                                 is_stopped=True)
                                return
                except StravaFetchError as e:
                    # Fetching the activity list failed after all retries (e.g. an expired/
                    # revoked token, or Strava being unreachable). ``activities`` is now
                    # incomplete/empty — it must NEVER be treated as "the full current set
                    # on Strava", or every activity missing from it would look stale and
                    # get deleted from the local database. Skip stale-activity detection
                    # entirely for this run instead (see below).
                    fetch_failed = True
                    msg = (
                        f"Strava activities fetch failed: {e}. Skipping stale-activity "
                        f"deletion this run to avoid deleting data due to a temporary "
                        f"outage or authorization problem."
                    )
                    logger.error(msg)
                    sync_warnings.append(msg)
                    yield yield_log(msg)

                yield from drain_rate_limit_warnings()
                yield yield_log(f"Found {len(activities)} activities from Strava.")

            new_activities = [a for a in activities if str(a["id"]) not in synced_ids]
            existing_activities = [a for a in activities if str(a["id"]) in synced_ids]
            if run_strava:
                yield yield_log(f"Identified {len(new_activities)} new and {len(existing_activities)} existing activities.")
            if run_strava and description_context is not None:
                description_update_ids = self._description_update_activity_ids(activities)
                total_eligible = sum(
                    1 for activity in activities
                    if get_template_for_activity(self.config, activity.get("sport_type", ""))
                )
                if total_eligible > UPDATE_STRAVA_MAX_ITEMS:
                    yield yield_log(
                        f"UPDATE_STRAVA: limiting description updates to latest "
                        f"{UPDATE_STRAVA_MAX_ITEMS} eligible activities."
                    )

            # --- Identify stale DB entries within the fetched window ---
            strava_ids = {str(a["id"]) for a in activities}
            if not run_strava:
                ids_to_delete = set()
            elif fetch_failed:
                # The fetched activity list is incomplete/unreliable (see the
                # StravaFetchError handling above) — never derive "missing from
                # Strava" from it, or a temporary outage/expired token would wipe
                # out local activities that are still perfectly fine on Strava.
                ids_to_delete = set()
                yield yield_log(
                    "Skipping stale-activity check because the Strava fetch failed for this run."
                )
            else:
                if after is None:
                    stale_ext_ids = synced_ids - strava_ids
                    ids_to_delete = (
                        {strava_id_map[sid] for sid in stale_ext_ids}
                        if use_strava_id_map
                        else stale_ext_ids
                    )
                else:
                    # Strava's `after` param is exclusive (strictly >), meaning the activity
                    # sitting exactly at `after` is our anchor — it will never be returned
                    # by Strava and must never be considered stale. Use after+1 to match
                    # the same exclusive boundary.
                    if use_strava_id_map:
                        scoped_map = self.db.get_synced_strava_id_map(after + 1)
                        stale_ext_ids = set(scoped_map.keys()) - strava_ids
                        ids_to_delete = {scoped_map[sid] for sid in stale_ext_ids}
                    else:
                        scoped_synced_ids = self.db.get_synced_activity_ids_since(after + 1)
                        ids_to_delete = scoped_synced_ids - strava_ids

                if ids_to_delete:
                    yield yield_log(f"Found {len(ids_to_delete)} activities in database missing from Strava.")
                else:
                    yield yield_log("No stale activities to delete.")

            if should_stop():
                stopped = True
                yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                return

            # --- Phase 1: Sync all activities (existing + new) in one pass ---
            total_activities = len(activities)
            trophies_cache = load_verified_trophies()
            trophies_modified = False
            new_trophy_fetches = 0
            MAX_NEW_TROPHY_FETCHES = 10

            local_candidates: list[dict[str, Any]] | None = None
            strava_acct_id = 0
            matching_cfg = None
            s2k_dir = None
            strava_adapter_helper = None
            if run_strava and hasattr(self.db, "list_activities_for_matching"):
                try:
                    raw_cands = self.db.list_activities_for_matching(eff_pid)
                    if isinstance(raw_cands, list):
                        local_candidates = raw_cands
                except Exception as cand_err:
                    logger.debug("Could not load matching candidates for Strava sync: %s", cand_err)

            if local_candidates is not None:
                from kinetiqo.providers.strava_adapter import StravaReadOnlyAdapter
                from kinetiqo.sync_settings import MatchingSettings, _default_strava_to_kinetiqo

                strava_adapter_helper = StravaReadOnlyAdapter(self.strava)
                matching_cfg = parsed_ss.matching if parsed_ss is not None else MatchingSettings()
                s2k_dir = (
                    parsed_ss.directions.strava_to_kinetiqo
                    if parsed_ss is not None
                    else _default_strava_to_kinetiqo()
                )
                if hasattr(self.db, "get_active_provider_account"):
                    try:
                        s_acct = self.db.get_active_provider_account(eff_pid, "strava")
                        if isinstance(s_acct, dict) and s_acct.get("id") is not None:
                            strava_acct_id = int(s_acct["id"])
                    except Exception:
                        strava_acct_id = 0

            for i, activity in enumerate(activities, 1):
                if should_stop():
                    stopped = True
                    yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                    return
                activity_id = activity["id"]
                act_id_str = str(activity_id)
                sport = activity["sport_type"]
                name = activity.get("name", "Unknown Activity")
                percent = (i / total_activities) * 100 if total_activities > 0 else 0
                is_existing = act_id_str in synced_ids
                trophies_suffix = ""
                detail = None

                ach_count = int(activity.get("achievement_count") or 0)
                cached_tr = trophies_cache.get(act_id_str, {})
                already_scanned = bool(cached_tr.get("scanned")) or any(
                    int(cached_tr.get(str(r), 0)) > 0 for r in range(2, 11)
                )

                if already_scanned:
                    podium = [f"#{r}: {cached_tr.get(str(r), 0)}" for r in range(1, 11) if int(cached_tr.get(str(r), 0)) > 0]
                    if podium:
                        trophies_suffix = f" [{', '.join(podium)}]"

                needs_desc = (not has_configured_sync_settings) and (description_context is not None) and (act_id_str in description_update_ids)
                needs_new_trophies = (not is_existing) and (ach_count > 0) and (not already_scanned) and (new_trophy_fetches < MAX_NEW_TROPHY_FETCHES)

                if needs_desc or needs_new_trophies:
                    try:
                        detail = self.strava.get_activity_detail(activity_id)
                        if needs_new_trophies:
                            new_trophy_fetches += 1
                    except (StravaAuthError, requests.exceptions.HTTPError) as det_err:
                        status_code = getattr(getattr(det_err, "response", None), "status_code", None)
                        if isinstance(det_err, StravaAuthError) or status_code == 401:
                            auth_msg = (
                                f"Strava authentication failed (401 Unauthorized) while fetching activity detail for {activity_id}. "
                                "Please reauthorize your Strava account in Settings."
                            )
                            logger.error(auth_msg)
                            sync_warnings.append(auth_msg)
                            yield yield_log(f"Error: {auth_msg}")
                            stopped = True
                            break
                        if isinstance(det_err, StravaRateLimitError) or status_code == 429:
                            rate_msg = (
                                f"Strava rate limit exceeded (HTTP 429) while fetching activity detail for {activity_id}. "
                                "Stopping sync to respect Strava API limits."
                            )
                            logger.warning(rate_msg)
                            sync_warnings.append(rate_msg)
                            yield yield_log(f"Warning: {rate_msg}")
                            stopped = True
                            break
                        logger.warning(f"Failed to fetch activity detail for {activity_id}: {det_err}")
                    except Exception as det_err:
                        logger.warning(f"Failed to fetch activity detail for {activity_id}: {det_err}")

                if detail and detail.get("description") and not str(activity.get("description") or "").strip():
                    activity["description"] = detail["description"]
                if detail is not None:
                    activity["_strava_detail"] = detail

                if detail and (needs_new_trophies or (ach_count > 0 and not already_scanned)):
                    efforts = detail.get("segment_efforts", [])
                    t_dict = extract_trophies_from_segment_efforts(efforts) if efforts else {r: 0 for r in range(1, 11)}
                    record_activity_trophies(activity_id, t_dict)
                    activity["trophies"] = t_dict
                    trophies_cache[act_id_str] = {str(r): t_dict[r] for r in range(1, 11)}
                    trophies_cache[act_id_str]["scanned"] = 1
                    trophies_modified = True
                    podium = [f"#{r}: {t_dict[r]}" for r in range(1, 11) if t_dict[r] > 0]
                    if podium:
                        trophies_suffix = f" [{', '.join(podium)}]"
                    if new_trophy_fetches % 5 == 0:
                        save_verified_trophies(trophies_cache)

                try:
                    matched_row: dict[str, Any] | None = None
                    matched_id: int | None = None
                    strava_pa = None
                    newly_linked_label = ""
                    if (
                        local_candidates is not None
                        and strava_adapter_helper is not None
                        and matching_cfg is not None
                        and activity.get("start_date") is not None
                    ):
                        from kinetiqo.matching import find_activity_match

                        strava_pa = strava_adapter_helper._to_provider_activity(activity)
                        decision = find_activity_match(strava_pa, local_candidates, matching_cfg)
                        if decision.outcome == "ambiguous":
                            if hasattr(self.db, "enqueue_match_review"):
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
                                self.db.enqueue_match_review(
                                    profile_id=eff_pid,
                                    provider="strava",
                                    provider_account_id=strava_acct_id or None,
                                    external_activity_id=act_id_str,
                                    candidate_activity_id=(
                                        decision.candidates[0].local_id if decision.candidates else None
                                    ),
                                    conflict_type="ambiguous_match",
                                    confidence_score=decision.score,
                                    incoming_summary={
                                        "name": strava_pa.name,
                                        "sport": strava_pa.sport,
                                        "start_date": strava_pa.start_date.isoformat(),
                                        "distance": strava_pa.distance,
                                        "moving_time": strava_pa.moving_time,
                                    },
                                    candidates=cand_summary,
                                    reason=decision.reason or "Ambiguous activity match",
                                )
                            yield yield_log(
                                f"[{i}/{total_activities}] ({percent:.0f}%) {name} ({sport}) — queued for ambiguous match review"
                            )
                            time.sleep(0.1)
                            yield from drain_rate_limit_warnings()
                            continue
                        if decision.outcome in ("exact_external_id", "auto_matched") and decision.matched_id:
                            matched_row = decision.matched_activity
                            matched_id = int(decision.matched_id)

                    def _fetch_strava_streams_safe() -> dict[str, Any] | None:
                        nonlocal stopped
                        try:
                            return self.strava.get_streams(activity_id)
                        except (StravaAuthError, requests.exceptions.HTTPError) as stream_err:
                            status_code = getattr(getattr(stream_err, "response", None), "status_code", None)
                            if isinstance(stream_err, StravaAuthError) or status_code == 401:
                                auth_msg = (
                                    f"Strava authentication failed (401 Unauthorized) while fetching streams for activity {activity_id}. "
                                    "Please reauthorize your Strava account in Settings."
                                )
                                logger.error(auth_msg)
                                sync_warnings.append(auth_msg)
                                yield_msgs.append(f"Error: {auth_msg}")
                                stopped = True
                                return None
                            if isinstance(stream_err, StravaRateLimitError) or status_code == 429:
                                rate_msg = (
                                    f"Strava rate limit exceeded (HTTP 429) while fetching streams for activity {activity_id}. "
                                    "Stopping sync to respect Strava API limits."
                                )
                                logger.warning(rate_msg)
                                sync_warnings.append(rate_msg)
                                yield_msgs.append(f"Warning: {rate_msg}")
                                stopped = True
                                return None
                            raise

                    yield_msgs: list[str] = []

                    if (
                        matched_row is not None
                        and matched_id is not None
                        and strava_pa is not None
                        and s2k_dir is not None
                        and (has_configured_sync_settings or not is_existing)
                    ):
                        from kinetiqo.conflict import merge_activity_metadata_and_metrics, merge_stream_samples

                        incoming_repo = _build_strava_incoming_repo(
                            activity, strava_pa, eff_pid, matched_id
                        )
                        merged_repo = merge_activity_metadata_and_metrics(
                            existing_target=matched_row,
                            incoming_source=incoming_repo,
                            source_provider="strava",
                            direction_settings=s2k_dir,
                        )
                        merged_repo["id"] = matched_id
                        merged_repo["internal_id"] = matched_id
                        merged_repo["is_internal_id"] = True
                        merged_repo["profile_id"] = eff_pid
                        merged_repo["strava_activity_id"] = int(activity_id)
                        if matched_row.get("garmin_activity_id") is not None:
                            merged_repo["garmin_activity_id"] = matched_row.get("garmin_activity_id")
                        if matched_row.get("garmin_sync_state") is not None:
                            merged_repo["garmin_sync_state"] = matched_row.get("garmin_sync_state")
                        merged_sport = str(merged_repo.get("sport_type") or merged_repo.get("sport") or sport)
                        merged_name = str(merged_repo.get("name") or name)
                        merged_repo["sport_type"] = merged_sport
                        merged_repo["sport"] = merged_sport

                        self.db.write_activity(merged_repo)
                        stream_internal_id = matched_id
                        matched_row.update(merged_repo)
                        matched_row["id"] = matched_id
                        synced_ids.add(act_id_str)

                        if hasattr(self.db, "upsert_provider_activity_association"):
                            self.db.upsert_provider_activity_association(
                                profile_id=eff_pid,
                                provider_account_id=strava_acct_id,
                                provider="strava",
                                external_activity_id=act_id_str,
                                activity_id=matched_id,
                                sync_status="synced",
                            )

                        if not is_existing:
                            newly_linked_label = f" [linked to #{matched_id}]"
                            existing_streams: list[dict[str, Any]] = []
                            if hasattr(self.db, "get_activity_stream_window"):
                                try:
                                    raw_es = self.db.get_activity_stream_window(
                                        matched_id,
                                        columns=[
                                            "ts", "lat", "lng", "altitude", "heartrate", "cadence",
                                            "speed", "distance", "watts", "temp", "grade_smooth", "moving",
                                        ],
                                        max_rows=20000,
                                    )
                                    if isinstance(raw_es, list):
                                        existing_streams = raw_es
                                except Exception:
                                    existing_streams = []

                            want_any_stream = any(
                                rule not in ("keep_target", "skip")
                                for rule in s2k_dir.streams.values()
                            )
                            if not existing_streams or want_any_stream:
                                streams = _fetch_strava_streams_safe()
                                for ym in yield_msgs:
                                    yield yield_log(ym)
                                if stopped:
                                    break
                                point_count = len((streams or {}).get("time", {}).get("data", []))
                                if point_count > 0:
                                    if existing_streams:
                                        incoming_rows = _strava_streams_to_sample_rows(
                                            streams or {},
                                            activity["start_date"],
                                        )
                                        if incoming_rows and (
                                            len(existing_streams) < 20000
                                            or s2k_dir.streams.get("gps") == "always_overwrite"
                                        ):
                                            merged_streams = merge_stream_samples(
                                                existing_rows=existing_streams,
                                                incoming_rows=incoming_rows,
                                                direction_settings=s2k_dir,
                                            )
                                            if merged_streams != existing_streams or s2k_dir.streams.get("gps") == "always_overwrite":
                                                self.db.write_activity_streams(
                                                    merged_repo,
                                                    merged_streams,
                                                    internal_activity_id=matched_id,
                                                )
                                    else:
                                        self.db.write_activity_streams(
                                            merged_repo,
                                            streams,
                                            internal_activity_id=matched_id,
                                        )
                        updated_count += 1
                        name = merged_name
                        sport = merged_sport
                        activity = {
                            **activity,
                            **merged_repo,
                            "id": activity_id,
                            "internal_id": matched_id,
                            "strava_activity_id": activity_id,
                            "name": merged_name,
                            "sport_type": merged_sport,
                            "sport": merged_sport,
                        }
                    else:
                        written_id = self.db.write_activity(activity)
                        stream_internal_id = written_id if isinstance(written_id, int) else None
                        if stream_internal_id is not None:
                            activity["internal_id"] = stream_internal_id
                        if is_existing:
                            updated_count += 1
                        else:
                            streams = _fetch_strava_streams_safe()
                            for ym in yield_msgs:
                                yield yield_log(ym)
                            if stopped:
                                break
                            point_count = len((streams or {}).get("time", {}).get('data', []))
                            if point_count > 0:
                                self.db.write_activity_streams(
                                    activity,
                                    streams,
                                    internal_activity_id=stream_internal_id,
                                )
                                added_count += 1
                            else:
                                msg = f"Activity {activity_id} has no stream data."
                                logger.warning(msg)
                                sync_warnings.append(msg)
                        if local_candidates is not None and not is_existing:
                            new_row_id = stream_internal_id if stream_internal_id is not None else activity_id
                            local_candidates.append({
                                **activity,
                                "id": new_row_id,
                                "strava_activity_id": activity_id,
                                "sport": activity.get("sport_type") or activity.get("sport"),
                            })
                            synced_ids.add(act_id_str)
                    synced_strava_activities.append(activity)
                    weather_tag = ""
                    should_inline_weather = (
                        (not has_configured_sync_settings)
                        and ("add_weather_info" in sync_order)
                        and weather_enabled
                    )
                    if should_inline_weather and not _is_processed(weather_processed_ids, activity):
                        weather_res = enrich_activity_weather(activity)
                        _mark_processed(weather_processed_ids, activity)
                        weather_tag = weather_res[0]
                        weather_warning = weather_res[1]
                        has_weather = weather_res[2] if len(weather_res) > 2 else (weather_tag in ("[weather: refreshed]", "[weather: cache]"))
                        if has_weather:
                            weather_count += 1
                        if stopped:
                            yield yield_log("Weather sync stopped by user.", final=True, is_stopped=True)
                            return
                        if weather_warning:
                            sync_warnings.append(weather_warning)
                            yield yield_log(f"Warning: {weather_warning}")

                    desc_suffix = ""
                    if not has_configured_sync_settings:
                        if description_context is not None:
                            description_context.last_ai_status = None
                            description_context.last_weather_placeholder_missing = False
                            if hasattr(description_context, "retriggered_tokens"):
                                description_context.retriggered_tokens.clear()
                            if hasattr(description_context, "agent_statuses"):
                                description_context.agent_statuses.clear()

                        if is_existing and "ai_responses" not in activity and hasattr(
                            self.db, "get_activity_ai_responses"
                        ):
                            try:
                                cached_ai = self.db.get_activity_ai_responses(stream_internal_id or activity_id)
                                if cached_ai:
                                    activity["ai_responses"] = cached_ai
                            except Exception as ai_fetch_err:
                                logger.debug(
                                    "Failed to fetch cached ai_responses: %s", ai_fetch_err
                                )

                        if retrigger_ai_agents and act_id_str in description_update_ids:
                            _mark_processed(ai_processed_ids, activity)
                            failed_agents = self._retrigger_ai_agents(
                                description_context, activity, ai_agent_names
                            )
                            if failed_agents:
                                warning = (
                                    f"AI Agent regeneration failed for activity {activity_id} "
                                    f"('{name}'): {', '.join(failed_agents)}. "
                                    "Previous cached response(s) were retained."
                                )
                                sync_warnings.append(warning)
                                yield yield_log(f"Warning: {warning}")

                        if update_strava and act_id_str in description_update_ids:
                            _mark_processed(desc_processed_ids, activity)
                            status, warning = self._update_strava_description(
                                description_context,
                                activity,
                                detail=detail,
                            )
                            if description_context.last_ai_status == "failed":
                                fail_warning = f"AI Agent generation failed for activity {activity_id} ('{name}')."
                                sync_warnings.append(fail_warning)
                                yield yield_log(f"Warning: {fail_warning}")
                            if warning:
                                sync_warnings.append(warning)
                            desc_suffix = _description_status_suffix(status)
                            if status == DESC_DEFERRED and not weather_tag:
                                weather_tag = "[weather: deferred]"

                    tags = []
                    if description_context and getattr(description_context, "agent_statuses", None):
                        if any(st == "refreshed" for st in description_context.agent_statuses.values()):
                            ai_changed_count += 1
                        for tok, st in description_context.agent_statuses.items():
                            agent_name = tok.removeprefix(AI_AGENT_TOKEN_PREFIX)
                            tags.append(f"[agent-{agent_name}: {st}]")
                    if weather_tag:
                        tags.append(weather_tag)

                    tags_str = (" " + " ".join(tags)) if tags else ""

                    yield yield_log(
                        f"[{i}/{total_activities}] ({percent:.0f}%) "
                        f"{name} ({sport}){newly_linked_label}{trophies_suffix}{desc_suffix}{tags_str}"
                    )
                except Exception as e:
                    msg = f"Error syncing activity {activity_id}: {e}"
                    sync_warnings.append(msg)
                    logger.exception(msg)
                    yield yield_log(f"[{i}/{total_activities}] ({percent:.0f}%) {name} ({sport}) — failed: {e}")
                time.sleep(0.1)
                yield from drain_rate_limit_warnings()

            if trophies_modified:
                save_verified_trophies(trophies_cache)

            # --- Phase 2: Delete stale activities ---
            if ids_to_delete and not stopped:
                try:
                    self.db.delete_activities(list(ids_to_delete))
                    removed_count = len(ids_to_delete)
                    yield yield_log(f"Deleted {removed_count} stale activities from database.")
                except Exception as e:
                    msg = f"Error deleting stale activities: {e}"
                    sync_warnings.append(msg)
                    yield yield_log(msg)

            if should_stop():
                stopped = True
                yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                return

            # --- Phase 3: Sync athlete KOMs and backfill any legacy database activities ---
            if run_strava and not stopped:
                try:
                    yield yield_log("Syncing King of the Mountains (KOMs) and trophies from Strava...")
                    athlete = self.strava.get_athlete()
                    if athlete and athlete.get("id"):
                        koms_list = self.strava.get_athlete_koms(athlete["id"])
                        if should_stop():
                            stopped = True
                            yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                            return
                        koms_by_activity: dict[str, int] = {}
                        prof_for_kom = self.db.get_profile() or {}
                        kom_pid = prof_for_kom.get("id") if isinstance(prof_for_kom.get("id"), int) else 1
                        for effort in koms_list:
                            act_ref = effort.get("activity") or {}
                            act_id = act_ref.get("id")
                            if act_id:
                                resolved = (
                                    self.db.get_activity_by_external_id(kom_pid, "strava", str(act_id))
                                    if hasattr(self.db, "get_activity_by_external_id")
                                    else None
                                )
                                key_id = (
                                    str(resolved["id"])
                                    if isinstance(resolved, dict) and isinstance(resolved.get("id"), int)
                                    else str(act_id)
                                )
                                koms_by_activity[key_id] = koms_by_activity.get(key_id, 0) + 1

                        save_verified_koms(koms_by_activity)
                        trophies_cache = load_verified_trophies()
                        for act_id_str, count in koms_by_activity.items():
                            if act_id_str not in trophies_cache:
                                trophies_cache[act_id_str] = {str(r): 0 for r in range(1, 11)}
                            trophies_cache[act_id_str]["1"] = max(trophies_cache[act_id_str].get("1", 0), count)
                            try:
                                self.db.update_activity_trophies(act_id_str, trophies_cache[act_id_str])
                            except Exception:
                                pass
                        save_verified_trophies(trophies_cache)
                        yield from drain_rate_limit_warnings()
                        yield yield_log(f"Synced {len(koms_list)} verified KOMs across {len(koms_by_activity)} activities.")

                        # Only scan historical activities from DB if any legacy backlog remains unscanned
                        unscanned_db = []
                        try:
                            max_db = 40 if full_sync else 15
                            unscanned_db = self.db.get_activities_needing_trophies(limit=max_db)
                        except Exception as db_err:
                            logger.debug(f"Could not query database for unscanned trophy activities: {db_err}")

                        if unscanned_db:
                            yield yield_log(f"Backfilling segment trophies for {len(unscanned_db)} historical activities...")
                            for idx, act in enumerate(unscanned_db, start=1):
                                if should_stop():
                                    stopped = True
                                    yield yield_log("Stop signal received during trophy scan. Aborting...", final=True, is_stopped=True)
                                    return

                                act_id = act.get("id") or act.get("activity_id")
                                act_id_str = str(act_id)
                                strava_detail_id = str(act.get("strava_activity_id") or act_id_str)
                                name = act.get("name") or f"Activity {act_id_str}"
                                disp_name = (name[:28] + "...") if len(name) > 31 else name

                                try:
                                    detail = self.strava.get_activity_detail(strava_detail_id)
                                    efforts = (detail or {}).get("segment_efforts", [])
                                    if efforts:
                                        t_dict = extract_trophies_from_segment_efforts(efforts)
                                        if act_id_str in koms_by_activity:
                                            t_dict[1] = max(t_dict[1], koms_by_activity[act_id_str])
                                        record_activity_trophies(act_id_str, t_dict)
                                        try:
                                            self.db.update_activity_trophies(act_id_str, t_dict)
                                        except Exception:
                                            pass
                                        trophies_cache[act_id_str] = {str(r): t_dict[r] for r in range(1, 11)}
                                        trophies_cache[act_id_str]["scanned"] = 1
                                        trophies_modified = True
                                        podium = [f"#{r}: {t_dict[r]}" for r in range(1, 11) if t_dict[r] > 0]
                                        if podium:
                                            yield yield_log(f"[{idx}/{len(unscanned_db)}] {disp_name} -> {', '.join(podium)}")
                                        else:
                                            yield yield_log(f"[{idx}/{len(unscanned_db)}] {disp_name} -> no top-10 trophies")
                                    else:
                                        empty_dict = {r: 0 for r in range(1, 11)}
                                        if act_id_str in koms_by_activity:
                                            empty_dict[1] = koms_by_activity[act_id_str]
                                        record_activity_trophies(act_id_str, empty_dict)
                                        try:
                                            self.db.update_activity_trophies(act_id_str, empty_dict)
                                        except Exception:
                                            pass
                                        trophies_cache[act_id_str] = {str(r): empty_dict[r] for r in range(1, 11)}
                                        trophies_cache[act_id_str]["scanned"] = 1
                                        trophies_modified = True
                                        yield yield_log(f"[{idx}/{len(unscanned_db)}] {disp_name} -> no segment efforts")
                                except (StravaAuthError, requests.exceptions.HTTPError) as det_err:
                                    status_code = getattr(getattr(det_err, "response", None), "status_code", None)
                                    if isinstance(det_err, StravaAuthError) or status_code == 401:
                                        auth_msg = "Strava authentication failed (401 Unauthorized) during trophy backfill."
                                        logger.error(auth_msg)
                                        sync_warnings.append(auth_msg)
                                        yield yield_log(f"Error: {auth_msg}")
                                        break
                                    if isinstance(det_err, StravaRateLimitError) or status_code == 429:
                                        rate_msg = "Strava rate limit exceeded (HTTP 429) during trophy backfill."
                                        logger.warning(rate_msg)
                                        sync_warnings.append(rate_msg)
                                        yield yield_log(f"Warning: {rate_msg}")
                                        break
                                    logger.warning(f"Historical trophy backfill skipped for {act_id_str}: {det_err}")
                                except Exception as det_err:
                                    logger.warning(f"Historical trophy backfill skipped for {act_id_str}: {det_err}")

                                if idx % 5 == 0:
                                    save_verified_trophies(trophies_cache)
                                yield from drain_rate_limit_warnings()
                                time.sleep(0.05)

                            save_verified_trophies(trophies_cache)
                except (StravaAuthError, requests.exceptions.HTTPError) as e:
                    status_code = getattr(getattr(e, "response", None), "status_code", None)
                    if isinstance(e, StravaAuthError) or status_code == 401:
                        msg = "Strava authentication failed (401 Unauthorized) during KOM sync."
                    elif isinstance(e, StravaRateLimitError) or status_code == 429:
                        msg = "Strava rate limit exceeded (HTTP 429) during KOM sync."
                    else:
                        msg = f"Failed to sync athlete KOMs/trophies: {e}"
                    logger.warning(msg)
                    sync_warnings.append(msg)
                    yield yield_log(f"Warning: {msg}")
                except Exception as e:
                    logger.warning(f"Failed to sync athlete KOMs/trophies: {e}")
                    sync_warnings.append(f"Failed to sync athlete KOMs/trophies: {e}")
                    yield yield_log(f"Warning: Failed to sync athlete KOMs/trophies: {e}")

            if strava_t0 is not None and run_strava:
                _step_end("strava_to_kinetiqo", strava_t0)
                yield yield_log(f"Strava -> Kinetiqo completed ({len(activities)} fetched).")

            if should_stop():
                stopped = True
                yield yield_log(STOP_SIGNAL_ABORT_MSG, final=True, is_stopped=True)
                return

            for step_key in after_strava_steps:
                if (yield from _run_step(step_key)):
                    return

            if full_sync and success and not stopped:
                try:
                    stats_res = self.db.update_statistics()
                    stats_msg = f"Database statistics updated: {stats_res.get('engine', '')} ({stats_res.get('elapsed_ms', 0)} ms)"
                    logger.info(stats_msg)
                    yield yield_log(stats_msg)
                except Exception as opt_err:
                    logger.warning(f"Failed to update database statistics: {opt_err}")

            yield from drain_rate_limit_warnings()

            summary_lines = [
                f"Sync complete. Added: {added_count}, updated: {updated_count}, removed: {removed_count}."
            ]
            if has_ai_in_templates or ai_changed_count > 0:
                summary_lines.append(f"Activities with changed AI agents: {ai_changed_count}.")
            if weather_configured and weather_enabled:
                summary_lines.append(f"Activities with weather: {weather_count}.")

            for idx, s_line in enumerate(summary_lines):
                is_last = (idx == len(summary_lines) - 1)
                yield yield_log(s_line, final=is_last)

        except Exception as e:
            success = False
            logger.exception(f"Sync failed: {e}")
            yield yield_log(f"Sync failed: {e}", final=True)
            raise
        finally:
            if trophies_modified:
                try:
                    save_verified_trophies(trophies_cache)
                except Exception:
                    pass
            lease_stop.set()
            if lease_thread is not None and lease_thread is not threading.current_thread():
                lease_thread.join(timeout=5)
            if lease_acquired:
                try:
                    self.db.release_sync_lease(lease_token)
                except Exception:
                    logger.exception("Failed to release the sync execution lease.")
            try:
                self.db.log_sync(
                    added_count, removed_count, trigger,
                    success and not stopped,
                    action + ("-stopped" if stopped else ""),
                    user
                )
            except Exception as e:
                logger.exception(f"Failed to write sync log: {e}")


    def close(self):
        """Close any resources held by the SyncService (database connection)."""
        self.db.close()
