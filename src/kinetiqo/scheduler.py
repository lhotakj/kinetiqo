"""In-app DB-locked synchronization scheduler (replaces OS cron)."""

from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from kinetiqo.db.factory import create_repository
from kinetiqo.sync_settings import SyncSettings, parse_sync_settings, serialize_sync_settings

logger = logging.getLogger("kinetiqo")


def _parse_cron_field(field: str, min_val: int, max_val: int) -> set[int]:
    allowed: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = max(1, int(step_s))
        else:
            base = part
        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            a_s, b_s = base.split("-", 1)
            lo, hi = int(a_s), int(b_s)
        else:
            val = int(base)
            allowed.add(val)
            continue
        for v in range(max(min_val, lo), min(max_val, hi) + 1, step):
            allowed.add(v)
    return allowed


def cron_matches(expr: str, dt: datetime) -> bool:
    """Return True if *dt* matches standard 5-field cron expression (min hr dom mon dow)."""
    parts = (expr or "").strip().split()
    if len(parts) != 5:
        return False
    mins = _parse_cron_field(parts[0], 0, 59)
    hrs = _parse_cron_field(parts[1], 0, 23)
    doms = _parse_cron_field(parts[2], 1, 31)
    mons = _parse_cron_field(parts[3], 1, 12)
    # Cron weekday: 0/7 = Sunday .. 6 = Saturday
    dows = _parse_cron_field(parts[4], 0, 7)
    if 7 in dows:
        dows.add(0)
    py_dow = (dt.weekday() + 1) % 7  # Python Monday=0 -> Sun=0..Sat=6
    return (
        dt.minute in mins
        and dt.hour in hrs
        and dt.day in doms
        and dt.month in mons
        and py_dow in dows
    )


def seed_legacy_env_schedules(repo: Any, settings: SyncSettings) -> SyncSettings:
    """Apply legacy ``FAST_SYNC`` / ``FULL_SYNC`` env defaults once when no custom schedule exists."""
    fast_env = os.getenv("FAST_SYNC", "").strip()
    if fast_env and len(fast_env.split()) == 5:
        try:
            updated = settings.model_copy(deep=True)
            updated.providers.garmin.incremental_schedule = fast_env
            updated.providers.strava.incremental_schedule = fast_env
            prof = repo.get_profile() or {}
            if not prof.get("sync_settings_json"):
                pid = int(prof.get("id") or 1)
                if hasattr(repo, "save_sync_settings"):
                    repo.save_sync_settings(pid, serialize_sync_settings(updated))
            return updated
        except Exception:
            pass
    return settings


class SyncScheduler:
    """Thread-safe DB-locked scheduler dispatching periodic sync runs."""

    def __init__(
        self,
        config: Any,
        *,
        sync_runner: Callable[..., Any] | None = None,
        tick_seconds: float = 30.0,
    ) -> None:
        self.config = config
        self.sync_runner = sync_runner
        self.tick_seconds = tick_seconds
        self._stop_event = threading.Event()
        self._last_minute_key: dict[str, str] = {}

    def stop(self) -> None:
        """Signal the scheduler loop to exit cleanly."""
        self._stop_event.set()

    def evaluate_once(self, now: datetime | None = None) -> list[str]:
        """Evaluate due scheduled jobs for minute *now* using a DB lock."""
        now_dt = now or datetime.now(timezone.utc)
        minute_key = now_dt.strftime("%Y-%m-%dT%H:%M")
        dispatched: list[str] = []

        repo = create_repository(self.config)
        token = secrets.token_hex(12)
        try:
            if hasattr(repo, "acquire_named_lock"):
                if not repo.acquire_named_lock(
                    "scheduler",
                    token,
                    None,
                    now_dt,
                    now_dt + timedelta(seconds=90),
                ):
                    return dispatched

            prof = repo.get_profile() or {}
            pid = int(prof.get("id") or 1)
            raw = repo.get_sync_settings(pid) if hasattr(repo, "get_sync_settings") else None
            settings = parse_sync_settings(raw)
            settings = seed_legacy_env_schedules(repo, settings)

            due_sources: list[str] = []
            if settings.providers.garmin.enabled and cron_matches(
                settings.providers.garmin.incremental_schedule, now_dt
            ):
                if self._last_minute_key.get("garmin") != minute_key:
                    due_sources.append("garmin")
                    self._last_minute_key["garmin"] = minute_key

            if settings.providers.strava.enabled and cron_matches(
                settings.providers.strava.incremental_schedule, now_dt
            ):
                if self._last_minute_key.get("strava") != minute_key:
                    due_sources.append("strava")
                    self._last_minute_key["strava"] = minute_key

            if due_sources:
                raw_order = getattr(settings, "sync_order", None)
                order = list(raw_order) if raw_order is not None else []
                if order:
                    def _source_rank(src_name: str) -> int:
                        keys = ("garmin_to_kinetiqo", "kinetiqo_to_garmin") if src_name == "garmin" else ("strava_to_kinetiqo",)
                        indices = [order.index(k) for k in keys if k in order]
                        return min(indices) if indices else len(order)

                    due_sources.sort(key=_source_rank)
                runner = self.sync_runner or self._default_run_sync
                for src in due_sources:
                    runner(self.config, source=src)
                    dispatched.append(src)
        except Exception as exc:
            logger.warning("Scheduler evaluation error: %s", exc)
        finally:
            if hasattr(repo, "release_named_lock"):
                try:
                    repo.release_named_lock("scheduler", token)
                except Exception:
                    pass
            if hasattr(repo, "close"):
                try:
                    repo.close()
                except Exception:
                    pass

        return dispatched

    @staticmethod
    def _default_run_sync(config: Any, *, source: str) -> None:
        from kinetiqo.sync import SyncService

        svc = SyncService(config)
        try:
            if source == "garmin":
                svc.run_multi_sync(source="garmin", direction="all")
            else:
                for _ in svc.sync(full_sync=False):
                    pass
        finally:
            svc.close()

    def run_forever(self) -> None:
        """Run periodic scheduler loop until ``stop()`` is called."""
        logger.info("Kinetiqo in-app sync scheduler started.")
        while not self._stop_event.is_set():
            self.evaluate_once()
            self._stop_event.wait(timeout=self.tick_seconds)
        logger.info("Kinetiqo in-app sync scheduler stopped.")
