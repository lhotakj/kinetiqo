from abc import ABC, abstractmethod
from typing import Optional, Set, List, Dict, Any, Tuple
import json
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# Activity-type constants used for the activity_goals table.
# New sport categories can be added here — the database stores the integer ID.
# ---------------------------------------------------------------------------
GOAL_TYPE_CYCLING = 1   # Ride, VirtualRide, EBikeRide, GravelRide, …
GOAL_TYPE_WALKING = 2   # Walk, Hike

# ---------------------------------------------------------------------------
# UPDATE_STRAVA_* per activity-type/scope description-template columns on the
# ``profile`` table. Cycling and running are split by indoor/outdoor; walking
# and swimming have no such distinction in Strava's taxonomy and get a single
# template each. See docs/UPDATE_STRAVA.md.
# ---------------------------------------------------------------------------
UPDATE_STRAVA_FIELDS: Tuple[str, ...] = (
    "update_strava_cycling_indoor",
    "update_strava_cycling_outdoor",
    "update_strava_running_indoor",
    "update_strava_running_outdoor",
    "update_strava_walking",
    "update_strava_swimming",
)


def compute_best_average_power(watts_series: List[float], duration_seconds: int) -> float:
    """O(N) sliding-window maximum average power for a single activity.

    This is the canonical, backend-agnostic implementation used by MySQL and
    Firebird (where SQL window functions are O(N×K) and unusable for large K).
    PostgreSQL uses its own O(N) SQL window-function path instead.

    :param watts_series: List of watts values ordered by timestamp (1 sample/sec).
    :param duration_seconds: Window size in seconds.
    :return: Best average power as float, or 0.0 if insufficient data.
    """
    n = len(watts_series)
    if n < duration_seconds:
        return 0.0

    window_sum = sum(watts_series[:duration_seconds])
    max_sum = window_sum

    for i in range(1, n - duration_seconds + 1):
        window_sum += watts_series[i + duration_seconds - 1] - watts_series[i - 1]
        if window_sum > max_sum:
            max_sum = window_sum

    return max_sum / duration_seconds


def compute_best_power_per_activity(
    watts_data: Dict[str, List[float]],
    duration_seconds: int,
    min_total_samples: int = 0,
) -> Dict[str, float]:
    """Compute best rolling-average power for each activity from raw watts data.

    Wraps :func:`compute_best_average_power` with the ``min_total_samples``
    filter so that MySQL and Firebird repositories can delegate to this after
    fetching raw watts via ``get_watts_streams_for_activities``.

    :param watts_data: Dict mapping activity_id → list of watts values.
    :param duration_seconds: Rolling-window size in seconds.
    :param min_total_samples: Minimum total non-NULL watts samples required
        per activity.  Activities with fewer samples are omitted.  Defaults to
        ``duration_seconds`` when ≤ 0.
    :return: Dict mapping activity_id → best average watts (float).
    """
    min_total = min_total_samples if min_total_samples > 0 else duration_seconds
    result: Dict[str, float] = {}

    for aid, watts_list in watts_data.items():
        if len(watts_list) < min_total:
            continue
        best = compute_best_average_power(watts_list, duration_seconds)
        if best > 0:
            result[aid] = best

    return result

# Mapping from Strava sport-type strings to GOAL_TYPE_* IDs
STRAVA_TYPE_TO_GOAL_TYPE: Dict[str, int] = {
    "Ride": GOAL_TYPE_CYCLING,
    "VirtualRide": GOAL_TYPE_CYCLING,
    "EBikeRide": GOAL_TYPE_CYCLING,
    "EMountainBikeRide": GOAL_TYPE_CYCLING,
    "GravelRide": GOAL_TYPE_CYCLING,
    "MountainBikeRide": GOAL_TYPE_CYCLING,
    "Velomobile": GOAL_TYPE_CYCLING,
    "Handcycle": GOAL_TYPE_CYCLING,
    "Walk": GOAL_TYPE_WALKING,
    "Hike": GOAL_TYPE_WALKING,
}


class DatabaseRepository(ABC):
    """Abstract base class for database operations."""

    @abstractmethod
    def initialize_schema(self):
        """Initialize or update the database schema."""
        pass

    @abstractmethod
    def flightcheck(self) -> bool:
        """Perform a health check on the database."""
        pass

    @abstractmethod
    def get_latest_activity_time(self) -> Optional[int]:
        """Get the start timestamp (epoch) of the most recent activity by date.

        Used by fast sync to determine which activities to fetch from Strava.
        Returns ``None`` when the activities table is empty.
        """
        pass

    @abstractmethod
    def get_synced_activity_ids(self) -> Set[str]:
        """Get all internal activity IDs already in the database."""
        pass

    @abstractmethod
    def get_synced_activity_ids_since(self, after_epoch: int) -> Set[str]:
        """Get internal activity IDs whose start_date is at or after *after_epoch*.

        :param after_epoch: Unix epoch timestamp (seconds).
        :return: Set of internal activity ID strings with ``start_date >= after_epoch``.
        """
        pass

    def get_synced_strava_id_map(self, after_epoch: Optional[int] = None) -> Dict[str, str]:
        """Map ``str(strava_activity_id) -> str(id)`` for synced Strava activities.

        When *after_epoch* is given, restricts rows to ``start_date >= after_epoch``.
        Only rows with ``strava_activity_id IS NOT NULL`` are returned so Garmin-only
        activities are never treated as Strava activities.
        """
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        id_col = self._weather_ident("id")
        strava_col = self._weather_ident("strava_activity_id")
        start_col = self._weather_ident("start_date")
        table = self._weather_ident("activities")

        sql = f"SELECT {id_col}, {strava_col} FROM {table} WHERE {strava_col} IS NOT NULL"
        params: tuple[Any, ...] = ()
        if after_epoch is not None:
            dt = datetime.fromtimestamp(after_epoch, tz=timezone.utc)
            if self.db_type in ("firebird", "mysql"):
                dt = dt.replace(tzinfo=None)
            sql += f" AND {start_col} >= {ph}"
            params = (dt,)

        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return {
                str(row[1]): str(row[0])
                for row in cur.fetchall()
                if row and row[0] is not None and row[1] is not None
            }

    @abstractmethod
    def get_activities(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Get a list of activities for display."""
        pass

    @abstractmethod
    def get_activities_web(self, limit=10, offset=0, sort_by='start_date', sort_order='DESC', types=None,
                           start_date=None, end_date=None):
        """Get a list of activities for display."""
        pass

    @abstractmethod
    def get_activities_by_ids(self, activity_ids: List[str]) -> List[Dict[str, Any]]:
        """Get a list of activities by their IDs."""
        pass

    @abstractmethod
    def get_activity_detail(self, activity_id: int | str) -> Optional[Dict[str, Any]]:
        """Get comprehensive activity details for a single activity ID."""
        pass

    @abstractmethod
    def get_activities_totals(self, types=None, start_date=None, end_date=None) -> Dict[str, float]:
        """Get totals for distance, elevation, and moving_time for the filtered activities."""
        pass

    @abstractmethod
    def count_activities(self, types=None, start_date=None, end_date=None):
        """Get total count of activities, optionally filtered by sport type and date range.

        :param types: Optional list of sport-type strings to filter on.
        :param start_date: Optional inclusive lower bound on ``start_date`` (ISO string or datetime).
        :param end_date: Optional inclusive upper bound on ``start_date`` (ISO string or datetime).
        """
        pass

    @abstractmethod
    def write_activity(self, activity: dict):
        """Write activity metadata to the database."""
        pass

    @abstractmethod
    def update_activity_trophies(self, activity_id: Any, trophies: Any):
        """Update placement achievements (trophies ranks 1-10) for an activity."""
        pass

    @abstractmethod
    def update_activity_weather_summary(self, activity_id: Any, summary: Dict[str, Any]):
        """Update precomputed weather summary columns for an activity."""
        pass

    @abstractmethod
    def update_activity_ai_responses(self, activity_id: Any, ai_responses: Any):
        """Update cached AI generated variable responses for an activity."""
        pass

    @abstractmethod
    def get_activity_ai_responses(self, activity_id: Any) -> Optional[Dict[str, Any]]:
        """Get cached AI generated variable responses for an activity."""
        pass

    @abstractmethod
    def purge_activities_ai_responses(self, activity_ids: List[Any]):
        """Clear cached AI generated variable responses for specified activities."""
        pass

    @abstractmethod
    def purge_strava_agent_ai_responses(self, agent_name: str) -> int:
        """Remove cached responses for one named agent and return affected activities."""
        pass

    @abstractmethod
    def get_activities_needing_trophies(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Get activities with achievements that have not yet had their trophies breakdown extracted."""
        pass

    @abstractmethod
    def write_activity_streams(self, activity: dict, streams: dict, internal_activity_id: Optional[int] = None):
        """Write activity streams to the database."""
        pass

    @abstractmethod
    def delete_activity(self, activity_id: str):
        """Delete an activity and its streams from the database."""
        pass

    @abstractmethod
    def delete_activities(self, activity_ids: List[str]):
        """Delete multiple activities and their streams from the database."""
        pass

    @abstractmethod
    def log_sync(self, added: int, removed: int, trigger: str, success: bool, action: str, user: str):
        """Log the result of a sync operation."""
        pass

    @abstractmethod
    def get_logs(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Get the latest sync logs."""
        pass

    @abstractmethod
    def get_streams_for_activities(self, activity_ids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
        """Get GPS streams (lat, lng) for a list of activity IDs.

        Returns a dictionary mapping activity_id to a list of {lat, lng} points.
        """
        pass

    @abstractmethod
    def get_streams_coords_for_activities(self, activity_ids: List[str]) -> Dict[str, List[List[float]]]:
        """Get GPS coordinate arrays for a list of activity IDs.

        Returns a dictionary mapping activity_id to a compact list of [lat, lng] pairs.
        More memory-efficient than get_streams_for_activities() — avoids per-point dict overhead.

        :param activity_ids: List of activity IDs to fetch coordinates for.
        :return: Dict mapping activity_id string to list of [lat, lng] float pairs.
        """
        pass

    @abstractmethod
    def get_streams_bounds_for_activities(self, activity_ids: List[str]) -> Optional[Tuple[float, float, float, float]]:
        """Get GPS bounding box for a list of activity IDs via SQL aggregation.

        Returns (min_lat, min_lng, max_lat, max_lng) or None if no GPS data exists.
        Much faster than computing bounds in Python from all coordinate rows.

        :param activity_ids: List of activity IDs to compute bounds for.
        :return: Tuple of (min_lat, min_lng, max_lat, max_lng) or None.
        """
        pass

    @abstractmethod
    def get_activity_name(self, activity_id: str) -> Optional[str]:
        """Get the name of an activity by its ID."""
        pass

    @abstractmethod
    def get_activity_average_cadence(self, activity_id: str) -> Optional[float]:
        """Return the average cadence (rpm) for the given activity computed from streams.

        Returns a float (average cadence) or ``None`` if no cadence samples exist.
        """
        pass

    @abstractmethod
    def get_elevation_streams_for_activity(
        self, activity_id: str
    ) -> tuple[list[float], list[float]]:
        """Return (distance_m, altitude_m) arrays for *activity_id* from the DB.

        Both lists are ordered by timestamp (1 sample per second, same row
        order as the streams table).  Either list may be empty if the activity
        has no streams or no altitude/distance data was recorded.

        :param activity_id: The activity ID to query.
        :return: Tuple of (distance_array, altitude_array).
        """
        pass

    @abstractmethod
    def close(self):
        """Close database connection."""
        pass

    @abstractmethod
    def get_watts_streams_for_activities(self, activity_ids: List[str]) -> Dict[str, List[float]]:
        """Get watts time-series for a list of activity IDs.

        Returns a dictionary mapping activity_id to a list of watts values
        ordered by timestamp (1 sample per second).

        :param activity_ids: List of activity IDs to fetch watts for.
        :return: Dict mapping activity_id string to list of float watts values.
        """
        pass

    @abstractmethod
    def get_best_power_per_activity(
        self,
        activity_ids: List[str],
        duration_seconds: int,
        min_total_samples: int = 0,
    ) -> Dict[str, float]:
        """Return the best (maximum) sliding-window average power for each activity.

        **Implementation strategy varies by backend:**

        * **PostgreSQL** — uses SQL ``AVG() OVER (ROWS BETWEEN …)`` window
          functions.  PostgreSQL implements these with an O(N) sliding
          accumulator and the partial covering index
          ``(activity_id, ts) INCLUDE (watts) WHERE watts IS NOT NULL``
          enables index-only scans, making this very fast.

        * **MySQL / Firebird** — fetches raw watts via
          ``get_watts_streams_for_activities`` and computes the sliding-window
          maximum in Python using :func:`compute_best_power_per_activity`.
          MySQL 8.0 and Firebird 4.0 implement ``AVG() OVER (ROWS BETWEEN K
          PRECEDING …)`` with **O(N×K) naive recomputation** (re-summing K
          values for every row), which makes the SQL approach unusable for
          large K (e.g. 1 200 for FTP).  The Python path is O(N) and proven
          fast by the Power Skills spider chart.

        :param activity_ids: Activity IDs to process.
        :param duration_seconds: Rolling-window size in seconds
            (e.g. 300 for VO2max MAP, 1200 for FTP).
        :param min_total_samples: Minimum number of non-NULL watts samples an
            activity must have **in total** to be included.  Defaults to
            ``duration_seconds`` (at least one full window).
        :return: Dict mapping activity_id string to best average watts (float).
            Activities with insufficient data are omitted.
        """
        pass

    @abstractmethod
    def get_activity_ids_by_types(
        self,
        types: List[str],
        since_date: Optional[Any] = None,
        watts_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """Get lightweight activity records filtered by sport type.

        Returns a list of dicts with ``id``, ``name``, and ``start_date`` keys,
        ordered by ``start_date DESC``.

        :param types: List of sport-type strings to filter on (e.g. ``["Ride", "VirtualRide"]``).
        :param since_date: Optional datetime (aware or naive UTC). When provided, only
            activities whose ``start_date >= since_date`` are returned.  Pushing the
            date cut-off to SQL avoids loading the full activity list into Python just
            to discard old rows — the existing ``idx_activities_sport_start_date``
            index on ``(sport, start_date DESC)`` covers this filter efficiently.
        :param watts_only: When ``True``, only activities with ``average_watts IS NOT NULL``
            are returned.  This pre-filters the activity list to those that actually have
            power-meter data, dramatically reducing the number of stream rows the caller
            must load for VO2max / FTP calculations.  Particularly important for Firebird
            where each extra activity_id in the subsequent IN clause adds a separate
            index range scan on the streams table.
        :return: List of matching activity summary dicts.
        """
        pass

    @abstractmethod
    def get_table_record_counts(self) -> Dict[str, int]:
        """Return a dict of table names and their record counts."""
        pass

    @abstractmethod
    def get_activities_with_suffer_score(self, days: Optional[int] = None) -> List[Dict[str, Any]]:
        """Get activities that have a suffer_score > 0, ordered by date.

        :param days: Optional number of days to look back from today. If provided,
            only activities within the last ``days`` days should be returned. If None,
            no date limit must be applied (i.e. return all matching activities for all time).
        :return: List of activity records with a positive suffer_score.
        """
        pass

    @abstractmethod
    def get_profile(self) -> Optional[Dict[str, Any]]:
        """Return the first athlete profile row, or ``None`` if the table is empty.

        :return: Dict with ``id``, ``strava_athlete_id``, ``garmin_user_id``,
            ``first_name``, ``last_name``, ``weight``, ``ftp``,
            the six ``UPDATE_STRAVA_FIELDS`` keys, ``refresh_token``,
            ``gps_simplification``, ``strava_agents_config``, ``enable_weather_data``,
            ``sync_settings_json``, ``strava_sync_acknowledged_version``, and
            ``strava_sync_acknowledged_at``. Callers that expose this dict over
            an API **must** strip ``refresh_token`` before returning it.
        """
        pass

    @abstractmethod
    def upsert_profile(
        self,
        profile_id: Optional[int] = None,
        first_name: str = "",
        last_name: str = "",
        weight: float = 0.0,
        update_strava_cycling_indoor: str = "",
        update_strava_cycling_outdoor: str = "",
        update_strava_running_indoor: str = "",
        update_strava_running_outdoor: str = "",
        update_strava_walking: str = "",
        update_strava_swimming: str = "",
        refresh_token: str = "",
        ftp: Optional[float] = None,
        gps_simplification: Optional[int] = None,
        strava_agents_config: Optional[str] = None,
        enable_weather_data: Optional[bool] = None,
        strava_athlete_id: Optional[int] = None,
        garmin_user_id: Optional[str] = None,
        sync_settings_json: Optional[str] = None,
        strava_sync_acknowledged_version: Optional[str] = None,
        strava_sync_acknowledged_at: Optional[datetime] = None,
    ) -> int:
        """Insert or update the athlete profile row and return ``profile.id``."""
        pass

    # ------------------------------------------------------------------
    # Activity goals
    # ------------------------------------------------------------------

    @abstractmethod
    def get_goals(self, profile_id: int) -> List[Dict[str, Any]]:
        """Return all goal rows for *profile_id*, ordered by activity_type_id.

        Each dict has the keys:
          activity_type_id, weekly_distance_goal, monthly_distance_goal,
          yearly_distance_goal, weekly_elevation_goal, monthly_elevation_goal,
          yearly_elevation_goal.
        Any unset goal field is ``None``.
        Distance goals are stored in **km**; elevation goals in **metres**.
        """
        pass

    @abstractmethod
    def upsert_goal(
        self,
        profile_id: int,
        activity_type_id: int,
        weekly_distance_goal: Optional[float],
        monthly_distance_goal: Optional[float],
        yearly_distance_goal: Optional[float],
        weekly_elevation_goal: Optional[float],
        monthly_elevation_goal: Optional[float],
        yearly_elevation_goal: Optional[float],
    ) -> None:
        """Insert or update a single activity-type goal row for *profile_id*.

        Pass ``None`` for any goal that should be cleared / left unset.
        """
        pass

    @abstractmethod
    def run_benchmarks(self, scope_days: int = 365) -> Dict[str, Any]:
        """Run performance benchmarks on database operations for the given lookback scope.

        Returns a dictionary containing:
          - gps_ms (float): Execution time in milliseconds to fetch GPS coordinate streams.
          - gps_count (int): Number of GPS stream records returned.
          - order_name_ms (float): Execution time in ms to order activities by name.
          - order_name_count (int): Number of activities returned.
          - order_dist_ms (float): Execution time in ms to order activities by distance.
          - order_dist_count (int): Number of activities returned.
          - order_elev_ms (float): Execution time in ms to order activities by elevation gained.
          - order_elev_count (int): Number of activities returned.
        """
        pass

    @abstractmethod
    def search_activities(
        self,
        profile_id: Optional[int] = None,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 50,
        cursor: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[str], bool]:
        """Search activities with multi-metric bounds, keyword search, and keyset pagination.

        Returns:
            (activities, next_cursor, has_more)
        """
        pass

    @abstractmethod
    def get_stream_coverage(self, activity_id: int) -> Dict[str, Any]:
        """Retrieve sensor presence, row counts, and timestamp coverage for an activity."""
        pass

    @abstractmethod
    def get_activity_stream_window(
        self,
        activity_id: int,
        columns: List[str],
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
        max_rows: int = 500,
    ) -> List[Dict[str, Any]]:
        """Retrieve timestamp-aligned multi-channel stream samples within a window."""
        pass

    @abstractmethod
    def update_statistics(self) -> Dict[str, Any]:
        """Update optimizer statistics on key tables and indexes.

        This is a lightweight, non-destructive maintenance operation that refreshes
        index cardinality distributions and query planner statistics.
        """
        pass

    def _weather_row_dict(self, cursor: Any, row: Any) -> Dict[str, Any]:
        if row is None:
            return {}
        if isinstance(row, dict):
            return {str(key).lower(): value for key, value in row.items()}
        return {str(column[0]).lower(): value for column, value in zip(cursor.description, row)}

    def _weather_ident(self, name: str) -> str:
        return f'"{name}"' if self.db_type == "firebird" else name

    def get_activity_weather(self, activity_id: Any) -> Optional[Dict[str, Any]]:
        """Return the persisted JSON weather row for an activity."""
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("weather")
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._weather_ident('activity_id')}, {self._weather_ident('weather_json')}, "
                f"{self._weather_ident('updated_at')} FROM {table} "
                f"WHERE {self._weather_ident('activity_id')} = {placeholder}",
                (activity_id,),
            )
            row = self._weather_row_dict(cur, cur.fetchone())
        if not row:
            return None
        value = row.get("weather_json")
        if hasattr(value, "read"):
            value = value.read()
        row["weather_json"] = value
        return row

    def upsert_activity_weather(
        self,
        activity_id: Any,
        weather_payload: Dict[str, Any],
        updated_at: datetime | None = None,
    ) -> None:
        """Atomically store one activity's validated weather JSON."""
        self._ensure_connected()
        payload_text = json.dumps(weather_payload, separators=(",", ":"), ensure_ascii=False)
        timestamp = updated_at or datetime.now(timezone.utc)
        if self.db_type == "firebird":
            sql = (
                'UPDATE OR INSERT INTO "weather" ("activity_id", "weather_json", "updated_at") '
                'VALUES (?, ?, ?) MATCHING ("activity_id")'
            )
            params = (activity_id, payload_text, timestamp.replace(tzinfo=None))
        elif self.db_type == "mysql":
            sql = (
                "INSERT INTO weather (activity_id, weather_json, updated_at) VALUES (%s, %s, %s) "
                "ON DUPLICATE KEY UPDATE weather_json=VALUES(weather_json), updated_at=VALUES(updated_at)"
            )
            params = (activity_id, payload_text, timestamp)
        else:
            sql = (
                "INSERT INTO weather (activity_id, weather_json, updated_at) VALUES (%s, %s, %s) "
                "ON CONFLICT (activity_id) DO UPDATE SET weather_json=EXCLUDED.weather_json, "
                "updated_at=EXCLUDED.updated_at"
            )
            params = (activity_id, payload_text, timestamp)
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
        self.conn.commit()

    def backfill_weather_summary(self, batch_size: int = 500) -> int:
        """Populate weather summary columns from existing cached weather_json.

        Zero external API requests are performed.
        """
        self._ensure_connected()
        from kinetiqo.weather import extract_weather_summary

        table_act = self._weather_ident("activities")
        table_w = self._weather_ident("weather")
        col_aid = self._weather_ident("activity_id")
        col_wjson = self._weather_ident("weather_json")
        col_tavg = self._weather_ident("weather_temp_avg")

        first_clause = f"FIRST {int(batch_size)} " if self.db_type == "firebird" else ""
        limit_clause = f" LIMIT {int(batch_size)}" if self.db_type != "firebird" else ""

        query = (
            f"SELECT {first_clause}w.{col_aid}, w.{col_wjson} "
            f"FROM {table_w} w "
            f"JOIN {table_act} a ON w.{col_aid} = a.{col_aid} "
            f"WHERE a.{col_tavg} IS NULL AND w.{col_wjson} LIKE '%complete%'"
            f"{limit_clause}"
        )

        with self.conn.cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()

        updated = 0
        for row in rows:
            aid = row[0]
            val = row[1]
            if hasattr(val, "read"):
                val = val.read()
            summary = extract_weather_summary(val)
            if summary:
                self.update_activity_weather_summary(aid, summary)
                updated += 1
        return updated

    def load_weather_cache(
        self,
        limit: int = 1000,
    ) -> Dict[Tuple[str, str], Dict[int, Dict[str, Any]]]:
        """Pre-populate an in-memory spatial hourly weather cache from the database.

        Loads recent complete records from the weather table and keys them by
        (location_str, date_str) for reuse across activities.
        """
        self._ensure_connected()
        cache: Dict[Tuple[str, str], Dict[int, Dict[str, Any]]] = {}
        placeholder_table = self._weather_ident("weather")
        col_aid = self._weather_ident("activity_id")
        col_wj = self._weather_ident("weather_json")
        col_upd = self._weather_ident("updated_at")

        first_clause = f"FIRST {int(limit)} " if self.db_type == "firebird" else ""
        limit_clause = f" LIMIT {int(limit)}" if self.db_type != "firebird" else ""

        query = (
            f"SELECT {first_clause}{col_aid}, {col_wj} "
            f"FROM {placeholder_table} "
            f"WHERE {col_wj} LIKE '%complete%' "
            f"ORDER BY {col_upd} DESC{limit_clause}"
        )

        with self.conn.cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()

        if not rows:
            return cache

        parsed_entries = []
        needs_coords = []
        for row in rows:
            aid = row[0]
            val = row[1]
            if hasattr(val, "read"):
                val = val.read()
            try:
                payload = json.loads(val) if isinstance(val, str) else val
                if isinstance(payload, dict) and payload.get("status") == "complete":
                    samples = payload.get("samples", [])
                    has_sample_coords = any(
                        isinstance(s, dict) and s.get("latitude") is not None and s.get("longitude") is not None
                        for s in samples
                    )
                    parsed_entries.append((aid, samples))
                    if not has_sample_coords and samples:
                        needs_coords.append(aid)
            except Exception:
                continue

        coords_by_act: Dict[Any, Tuple[float, float]] = {}
        if needs_coords:
            table_streams = self._weather_ident("streams")
            col_s_act = self._weather_ident("activity_id")
            col_lat = self._weather_ident("lat")
            col_lng = self._weather_ident("lng")
            placeholder = "?" if self.db_type == "firebird" else "%s"
            for i in range(0, len(needs_coords), 100):
                chunk = needs_coords[i:i + 100]
                placeholders = ", ".join([placeholder] * len(chunk))
                with self.conn.cursor() as cur:
                    cur.execute(
                        f"SELECT {col_s_act}, AVG({col_lat}), AVG({col_lng}) FROM {table_streams} "
                        f"WHERE {col_s_act} IN ({placeholders}) AND {col_lat} IS NOT NULL "
                        f"GROUP BY {col_s_act}",
                        tuple(chunk),
                    )
                    for r in cur.fetchall():
                        if r[1] is not None and r[2] is not None:
                            coords_by_act[r[0]] = (float(r[1]), float(r[2]))

        for act_id, samples in parsed_entries:
            act_coord = coords_by_act.get(act_id)
            for s in samples:
                if not isinstance(s, dict):
                    continue
                lat = s.get("latitude") if s.get("latitude") is not None else (act_coord[0] if act_coord else None)
                lng = s.get("longitude") if s.get("longitude") is not None else (act_coord[1] if act_coord else None)
                t_str = s.get("time_utc")
                if lat is None or lng is None or not t_str:
                    continue
                try:
                    t_utc = datetime.fromisoformat(str(t_str).replace("Z", "+00:00"))
                    loc_key = f"{lat:.5f},{lng:.5f}"
                    date_key = t_utc.date().isoformat()
                    epoch = int(t_utc.timestamp())
                    day_dict = cache.setdefault((loc_key, date_key), {})
                    day_dict[epoch] = s
                except Exception:
                    continue

        return cache

    def enrich_missing_weather_from_cache(
        self,
        batch_size: int = 500,
    ) -> int:
        """Enrich activities missing weather rows if matching hourly weather is cached locally."""
        self._ensure_connected()
        cache = self.load_weather_cache()
        if not cache:
            return 0

        table_act = self._weather_ident("activities")
        table_w = self._weather_ident("weather")
        col_aid = self._weather_ident("activity_id")
        col_sdate = self._weather_ident("start_date")
        col_sport = self._weather_ident("sport")
        col_etime = self._weather_ident("elapsed_time")
        col_mtime = self._weather_ident("moving_time")

        first_clause = f"FIRST {int(batch_size)} " if self.db_type == "firebird" else ""
        limit_clause = f" LIMIT {int(batch_size)}" if self.db_type != "firebird" else ""

        query = (
            f"SELECT {first_clause}a.{col_aid}, a.{col_sdate}, a.{col_mtime}, a.{col_etime}, a.{col_sport} "
            f"FROM {table_act} a "
            f"LEFT JOIN {table_w} w ON a.{col_aid} = w.{col_aid} "
            f"WHERE w.{col_aid} IS NULL "
            f"AND a.{col_sport} NOT IN ('VirtualRide', 'VirtualRun') "
            f"ORDER BY a.{col_sdate} DESC{limit_clause}"
        )

        with self.conn.cursor() as cur:
            cur.execute(query)
            candidates = cur.fetchall()

        if not candidates:
            return 0

        from kinetiqo.weather import (
            build_activity_weather,
            extract_weather_summary,
            parse_utc,
            _find_cached_hour,
        )

        def fetch_cached_only(latitude: float, longitude: float, hour_start: datetime) -> dict[str, Any]:
            start = parse_utc(hour_start)
            if start is None:
                raise RuntimeError("Invalid hour")
            epoch = int(start.timestamp())
            cached = _find_cached_hour(cache, latitude, longitude, start.date().isoformat(), epoch)
            if cached is not None:
                return cached
            raise RuntimeError("Hour not in local cache")

        enriched = 0
        for row in candidates:
            aid = row[0]
            sdate = row[1]
            mtime = row[2] or 0
            etime = row[3] or 0
            sport = row[4] or ""

            points = self.get_activity_stream_window(aid, ["ts", "lat", "lng", "distance"], max_rows=1000)
            if not points:
                continue

            act_dict = {
                "id": aid,
                "start_date": sdate.isoformat() if hasattr(sdate, "isoformat") else str(sdate),
                "moving_time": mtime,
                "elapsed_time": etime,
                "sport_type": sport,
            }

            try:
                payload = build_activity_weather(act_dict, points, fetch_cached_only)
                if payload.get("status") == "complete":
                    self.upsert_activity_weather(aid, payload)
                    summary = extract_weather_summary(payload)
                    if summary:
                        self.update_activity_weather_summary(aid, summary)
                    enriched += 1
            except Exception:
                continue

        return enriched

    def prune_sync_history(self, now_utc: datetime | None = None) -> None:
        """Bound completed sync-job history while preserving the active replay window."""
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        now = now_utc or datetime.now(timezone.utc)
        event_cutoff = now - timedelta(hours=24)
        job_cutoff = now - timedelta(days=30)
        if self.db_type in ("firebird", "mysql"):
            event_cutoff = event_cutoff.replace(tzinfo=None)
            job_cutoff = job_cutoff.replace(tzinfo=None)
        jobs = self._weather_ident("sync_jobs")
        events = self._weather_ident("sync_job_events")
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    f"DELETE FROM {events} WHERE {self._weather_ident('created_at')} < {placeholder} "
                    f"AND EXISTS (SELECT 1 FROM {jobs} j WHERE "
                    f"j.{self._weather_ident('job_id')} = {events}.{self._weather_ident('job_id')} "
                    f"AND j.{self._weather_ident('status')} NOT IN ('queued', 'running') "
                    f"AND j.{self._weather_ident('completed_at')} < {placeholder})",
                    (event_cutoff, event_cutoff),
                )
                cur.execute(
                    f"DELETE FROM {jobs} WHERE {self._weather_ident('status')} "
                    f"NOT IN ('queued', 'running') AND {self._weather_ident('completed_at')} < {placeholder}",
                    (job_cutoff,),
                )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def create_sync_job(
        self, job_id: str, sync_type: str, owner_id: str, options: Dict[str, Any],
        created_at: datetime | None = None,
    ) -> None:
        """Create a durable web sync job."""
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_jobs")
        timestamp = created_at or datetime.now(timezone.utc)
        if self.db_type == "firebird":
            timestamp = timestamp.replace(tzinfo=None)
        cancel_requested = 0 if self.db_type == "firebird" else False
        sql = (
            f"INSERT INTO {table} ({', '.join(self._weather_ident(name) for name in ('job_id', 'sync_type', 'status', 'created_at', 'owner_id', 'options_json', 'cancel_requested', 'last_event_sequence'))}) "
            f"VALUES ({', '.join([placeholder] * 8)})"
        )
        with self.conn.cursor() as cur:
            cur.execute(sql, (job_id, sync_type, "queued", timestamp, owner_id,
                              json.dumps(options, separators=(",", ":")), cancel_requested, 0))
        self.conn.commit()

    def get_sync_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_jobs")
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(self._weather_ident(name) for name in ('job_id', 'sync_type', 'status', 'created_at', 'started_at', 'completed_at', 'total_activities', 'synced_activities', 'error_message', 'owner_id', 'options_json', 'cancel_requested', 'last_event_sequence'))} "
                f"FROM {table} WHERE {self._weather_ident('job_id')} = {placeholder}",
                (job_id,),
            )
            row = self._weather_row_dict(cur, cur.fetchone())
        if not row:
            return None
        options = row.get("options_json")
        if hasattr(options, "read"):
            options = options.read()
        try:
            row["options"] = json.loads(options or "{}")
        except (TypeError, ValueError):
            row["options"] = {}
        row.pop("options_json", None)
        return row

    def update_sync_job(self, job_id: str, **fields: Any) -> None:
        """Update a constrained set of durable sync job fields."""
        allowed = {
            "status", "started_at", "completed_at", "total_activities",
            "synced_activities", "error_message", "cancel_requested",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_jobs")
        assignments = ", ".join(f"{self._weather_ident(key)} = {placeholder}" for key in updates)
        values = list(updates.values())
        if self.db_type == "firebird":
            values = [value.replace(tzinfo=None) if isinstance(value, datetime) and value.tzinfo else value
                      for value in values]
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET {assignments} WHERE {self._weather_ident('job_id')} = {placeholder}",
                (*values, job_id),
            )
        self.conn.commit()

    def has_active_sync_job(self, owner_id: str) -> bool:
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_jobs")
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {self._weather_ident('owner_id')} = {placeholder} "
                f"AND {self._weather_ident('status')} IN ('queued', 'running')",
                (owner_id,),
            )
            row = cur.fetchone()
        return bool(row and int(row[0] or 0))

    def interrupt_active_sync_jobs(self, now_utc: datetime | None = None) -> int:
        """Cancel persisted sync jobs and clear the global lease on app startup."""
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        now = now_utc or datetime.now(timezone.utc)
        if self.db_type in ("firebird", "mysql"):
            now = now.replace(tzinfo=None)
        cancel_requested = 1 if self.db_type == "firebird" else True
        jobs = self._weather_ident("sync_jobs")
        lock = self._weather_ident("sync_execution_lock")
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {lock} SET {self._weather_ident('owner_token')} = NULL, "
                    f"{self._weather_ident('job_id')} = NULL, "
                    f"{self._weather_ident('lease_expires_at')} = NULL "
                    f"WHERE {self._weather_ident('lock_key')} = {placeholder}",
                    ("global",),
                )
                cur.execute(
                    f"UPDATE {jobs} SET {self._weather_ident('status')} = {placeholder}, "
                    f"{self._weather_ident('completed_at')} = {placeholder}, "
                    f"{self._weather_ident('cancel_requested')} = {placeholder} "
                    f"WHERE {self._weather_ident('status')} IN ('queued', 'running')",
                    ("interrupted", now, cancel_requested),
                )
                interrupted = max(0, cur.rowcount)
            self.conn.commit()
            return interrupted
        except Exception:
            self.conn.rollback()
            raise

    def recover_expired_sync_jobs(self, now_utc: datetime | None = None) -> int:
        """Mark abandoned jobs interrupted so they cannot block future web syncs."""
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        now = now_utc or datetime.now(timezone.utc)
        stale_queue_cutoff = now - timedelta(minutes=5)
        db_now = now.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else now
        db_cutoff = (
            stale_queue_cutoff.replace(tzinfo=None)
            if self.db_type in ("firebird", "mysql")
            else stale_queue_cutoff
        )
        lock = self._weather_ident("sync_execution_lock")
        jobs = self._weather_ident("sync_jobs")
        changed = 0
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    f"SELECT {self._weather_ident('job_id')}, {self._weather_ident('lease_expires_at')} "
                    f"FROM {lock} WHERE {self._weather_ident('lock_key')} = {placeholder}",
                    ("global",),
                )
                lease = cur.fetchone()
                active_job_id, expires_at = lease if lease else (None, None)
                if isinstance(expires_at, datetime) and expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                compare_now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
                if active_job_id and (expires_at is None or expires_at < compare_now):
                    cur.execute(
                        f"UPDATE {jobs} SET {self._weather_ident('status')} = {placeholder}, "
                        f"{self._weather_ident('completed_at')} = {placeholder} "
                        f"WHERE {self._weather_ident('job_id')} = {placeholder} "
                        f"AND {self._weather_ident('status')} IN ('queued', 'running')",
                        ("interrupted", db_now, active_job_id),
                    )
                    changed += max(0, cur.rowcount)
                cur.execute(
                    f"UPDATE {jobs} SET {self._weather_ident('status')} = {placeholder}, "
                    f"{self._weather_ident('completed_at')} = {placeholder} "
                    f"WHERE {self._weather_ident('status')} = 'queued' "
                    f"AND {self._weather_ident('created_at')} < {placeholder}",
                    ("interrupted", db_now, db_cutoff),
                )
                changed += max(0, cur.rowcount)
            self.conn.commit()
            return changed
        except Exception:
            self.conn.rollback()
            raise

    def append_sync_job_event(
        self, job_id: str, payload: Dict[str, Any], created_at: datetime | None = None,
    ) -> int:
        """Append a monotonically ordered event in the same transaction as its sequence."""
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        jobs = self._weather_ident("sync_jobs")
        events = self._weather_ident("sync_job_events")
        timestamp = created_at or datetime.now(timezone.utc)
        if self.db_type == "firebird":
            timestamp = timestamp.replace(tzinfo=None)
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {jobs} SET {self._weather_ident('last_event_sequence')} = "
                    f"{self._weather_ident('last_event_sequence')} + 1 "
                    f"WHERE {self._weather_ident('job_id')} = {placeholder}",
                    (job_id,),
                )
                if cur.rowcount != 1:
                    raise LookupError(f"Sync job {job_id!r} does not exist.")
                cur.execute(
                    f"SELECT {self._weather_ident('last_event_sequence')} FROM {jobs} "
                    f"WHERE {self._weather_ident('job_id')} = {placeholder}",
                    (job_id,),
                )
                row = cur.fetchone()
                sequence = int(row[0])
                cur.execute(
                    f"INSERT INTO {events} ({', '.join(self._weather_ident(name) for name in ('job_id', 'event_sequence', 'event_payload', 'created_at'))}) "
                    f"VALUES ({', '.join([placeholder] * 4)})",
                    (job_id, sequence, json.dumps(payload, separators=(",", ":"), ensure_ascii=False), timestamp),
                )
            self.conn.commit()
            return sequence
        except Exception:
            self.conn.rollback()
            raise

    def get_sync_job_events(
        self, job_id: str, after_sequence: int = 0, limit: int = 100,
    ) -> List[Dict[str, Any]]:
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        events = self._weather_ident("sync_job_events")
        limit = max(1, min(int(limit), 500))
        limit_clause = f"ROWS {limit}" if self.db_type == "firebird" else f"LIMIT {limit}"
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(self._weather_ident(name) for name in ('job_id', 'event_sequence', 'event_payload', 'created_at'))} "
                f"FROM {events} WHERE {self._weather_ident('job_id')} = {placeholder} "
                f"AND {self._weather_ident('event_sequence')} > {placeholder} "
                f"ORDER BY {self._weather_ident('event_sequence')} ASC {limit_clause}",
                (job_id, after_sequence),
            )
            rows = cur.fetchall()
            values = [self._weather_row_dict(cur, row) for row in rows]
        for event in values:
            raw = event.get("event_payload")
            if hasattr(raw, "read"):
                raw = raw.read()
            try:
                event["payload"] = json.loads(raw or "{}")
            except (TypeError, ValueError):
                event["payload"] = {"type": "error", "message": "Invalid persisted event payload."}
            event.pop("event_payload", None)
        return values

    def request_sync_job_cancel(self, job_id: str, owner_id: str) -> bool:
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_jobs")
        cancel_requested = 1 if self.db_type == "firebird" else True
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET {self._weather_ident('cancel_requested')} = {placeholder} "
                f"WHERE {self._weather_ident('job_id')} = {placeholder} "
                f"AND {self._weather_ident('owner_id')} = {placeholder} "
                f"AND {self._weather_ident('status')} IN ('queued', 'running')",
                (cancel_requested, job_id, owner_id),
            )
            changed = cur.rowcount == 1
        self.conn.commit()
        return changed

    def acquire_sync_lease(
        self, owner_token: str, job_id: str | None, now_utc: datetime, expires_at: datetime,
    ) -> bool:
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_execution_lock")
        now = now_utc.replace(tzinfo=None) if self.db_type == "firebird" else now_utc
        expiry = expires_at.replace(tzinfo=None) if self.db_type == "firebird" else expires_at
        jobs = self._weather_ident("sync_jobs")
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {table} SET {self._weather_ident('lease_expires_at')} = "
                    f"{self._weather_ident('lease_expires_at')} "
                    f"WHERE {self._weather_ident('lock_key')} = {placeholder}",
                    ("global",),
                )
                cur.execute(
                    f"SELECT {self._weather_ident('job_id')}, {self._weather_ident('lease_expires_at')} "
                    f"FROM {table} WHERE {self._weather_ident('lock_key')} = {placeholder}",
                    ("global",),
                )
                previous = cur.fetchone()
                previous_job_id, previous_expiry = previous if previous else (None, None)
                previous_expiry = (
                    previous_expiry.replace(tzinfo=timezone.utc)
                    if isinstance(previous_expiry, datetime) and previous_expiry.tzinfo is None
                    else previous_expiry
                )
                current_time = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
                expired = previous_expiry is not None and previous_expiry < current_time
                if expired and previous_job_id:
                    cur.execute(
                        f"UPDATE {jobs} SET {self._weather_ident('status')} = {placeholder}, "
                        f"{self._weather_ident('completed_at')} = {placeholder} "
                        f"WHERE {self._weather_ident('job_id')} = {placeholder} "
                        f"AND {self._weather_ident('status')} IN ('queued', 'running')",
                        ("interrupted", now.replace(tzinfo=None) if self.db_type == "firebird" else now,
                         previous_job_id),
                    )
                cur.execute(
                    f"UPDATE {table} SET {self._weather_ident('owner_token')} = {placeholder}, "
                    f"{self._weather_ident('job_id')} = {placeholder}, "
                    f"{self._weather_ident('lease_expires_at')} = {placeholder} "
                    f"WHERE {self._weather_ident('lock_key')} = {placeholder} "
                    f"AND ({self._weather_ident('lease_expires_at')} IS NULL OR "
                    f"{self._weather_ident('lease_expires_at')} < {placeholder})",
                    (owner_token, job_id, expiry, "global", now),
                )
                acquired = cur.rowcount == 1
            self.conn.commit()
            return acquired
        except Exception:
            self.conn.rollback()
            raise

    def renew_sync_lease(self, owner_token: str, expires_at: datetime) -> bool:
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_execution_lock")
        expiry = expires_at.replace(tzinfo=None) if self.db_type == "firebird" else expires_at
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET {self._weather_ident('lease_expires_at')} = {placeholder} "
                f"WHERE {self._weather_ident('lock_key')} = {placeholder} "
                f"AND {self._weather_ident('owner_token')} = {placeholder}",
                (expiry, "global", owner_token),
            )
            renewed = cur.rowcount == 1
        self.conn.commit()
        return renewed

    def release_sync_lease(self, owner_token: str) -> bool:
        self._ensure_connected()
        placeholder = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_execution_lock")
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET {self._weather_ident('owner_token')} = NULL, "
                f"{self._weather_ident('job_id')} = NULL, {self._weather_ident('lease_expires_at')} = NULL "
                f"WHERE {self._weather_ident('lock_key')} = {placeholder} "
                f"AND {self._weather_ident('owner_token')} = {placeholder}",
                ("global", owner_token),
            )
            released = cur.rowcount == 1
        self.conn.commit()
        return released

    # ------------------------------------------------------------------
    # Named locks (scheduler / migration)
    # ------------------------------------------------------------------

    def acquire_named_lock(
        self,
        lock_key: str,
        owner_token: str,
        job_id: str | None = None,
        now_utc: datetime | None = None,
        expires_at: datetime | None = None,
        *,
        lease_seconds: int = 3600,
    ) -> bool:
        """Acquire a lease on a named row in ``sync_execution_lock``."""
        self._ensure_connected()
        now_utc = now_utc or datetime.now(timezone.utc)
        expires_at = expires_at or (now_utc + timedelta(seconds=max(1, int(lease_seconds))))
        ph = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_execution_lock")
        now = now_utc.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else now_utc
        expiry = expires_at.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else expires_at
        k_col = self._weather_ident("lock_key")
        try:
            with self.conn.cursor() as cur:
                if self.db_type == "firebird":
                    cur.execute(f"UPDATE OR INSERT INTO {table} ({k_col}) VALUES (?) MATCHING ({k_col})", (lock_key,))
                elif self.db_type == "mysql":
                    cur.execute(
                        f"INSERT INTO {table} ({k_col}) VALUES (%s) ON DUPLICATE KEY UPDATE {k_col}={k_col}",
                        (lock_key,),
                    )
                else:
                    cur.execute(
                        f"INSERT INTO {table} ({k_col}) VALUES (%s) ON CONFLICT ({k_col}) DO NOTHING",
                        (lock_key,),
                    )
                cur.execute(
                    f"UPDATE {table} SET {self._weather_ident('owner_token')} = {ph}, "
                    f"{self._weather_ident('job_id')} = {ph}, "
                    f"{self._weather_ident('lease_expires_at')} = {ph} "
                    f"WHERE {k_col} = {ph} "
                    f"AND ({self._weather_ident('lease_expires_at')} IS NULL OR "
                    f"{self._weather_ident('lease_expires_at')} < {ph})",
                    (owner_token, job_id, expiry, lock_key, now),
                )
                acquired = cur.rowcount == 1
            self.conn.commit()
            return acquired
        except Exception:
            self.conn.rollback()
            raise

    def release_named_lock(self, lock_key: str, owner_token: str) -> bool:
        """Release a named lease in ``sync_execution_lock``."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("sync_execution_lock")
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET {self._weather_ident('owner_token')} = NULL, "
                f"{self._weather_ident('job_id')} = NULL, {self._weather_ident('lease_expires_at')} = NULL "
                f"WHERE {self._weather_ident('lock_key')} = {ph} "
                f"AND {self._weather_ident('owner_token')} = {ph}",
                (lock_key, owner_token),
            )
            released = cur.rowcount == 1
        self.conn.commit()
        return released

    # ------------------------------------------------------------------
    # Sync settings, provider accounts, associations & match review
    # ------------------------------------------------------------------

    def get_sync_settings(
        self,
        profile_id: int | None = None,
        *,
        strava_enabled_fallback: bool | None = None,
    ):
        """Load and validate ``SyncSettings`` for *profile_id* (or active profile)."""
        from kinetiqo.sync_settings import parse_sync_settings

        profile = self.get_profile() or {}
        if profile_id is not None and profile.get("id") not in (None, profile_id):
            # Look up explicit profile row
            self._ensure_connected()
            ph = "?" if self.db_type == "firebird" else "%s"
            with self.conn.cursor() as cur:
                cur.execute(
                    f"SELECT {self._weather_ident('sync_settings_json')}, "
                    f"{self._weather_ident('strava_athlete_id')} "
                    f"FROM {self._weather_ident('profile')} WHERE {self._weather_ident('id')} = {ph}",
                    (int(profile_id),),
                )
                row = cur.fetchone()
            raw = row[0] if row else None
            if hasattr(raw, "read"):
                raw = raw.read()
            has_strava = (
                bool(strava_enabled_fallback)
                if strava_enabled_fallback is not None
                else bool(row and row[1] is not None)
            )
            return parse_sync_settings(raw, strava_enabled_fallback=has_strava)

        raw = profile.get("sync_settings_json")
        if hasattr(raw, "read"):
            raw = raw.read()
        has_strava = (
            bool(strava_enabled_fallback)
            if strava_enabled_fallback is not None
            else bool(profile.get("strava_athlete_id") or profile.get("refresh_token"))
        )
        return parse_sync_settings(raw, strava_enabled_fallback=has_strava)

    def save_sync_settings(self, profile_id: int, settings: Any) -> None:
        """Persist validated ``SyncSettings`` to ``profile.sync_settings_json``."""
        from kinetiqo.sync_settings import parse_sync_settings, serialize_sync_settings

        validated = parse_sync_settings(settings)
        payload = serialize_sync_settings(validated)
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {self._weather_ident('profile')} "
                f"SET {self._weather_ident('sync_settings_json')} = {ph} "
                f"WHERE {self._weather_ident('id')} = {ph}",
                (payload, int(profile_id)),
            )
        self.conn.commit()

    def record_strava_sync_acknowledgement(
        self, profile_id: int, policy_version: str, acknowledged_at: datetime | None = None
    ) -> None:
        """Record the user's Strava API policy-risk acknowledgement."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        ts = acknowledged_at or datetime.now(timezone.utc)
        if self.db_type in ("firebird", "mysql"):
            ts = ts.replace(tzinfo=None)
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {self._weather_ident('profile')} SET "
                f"{self._weather_ident('strava_sync_acknowledged_version')} = {ph}, "
                f"{self._weather_ident('strava_sync_acknowledged_at')} = {ph} "
                f"WHERE {self._weather_ident('id')} = {ph}",
                (policy_version, ts, int(profile_id)),
            )
        self.conn.commit()

    def get_active_provider_account(self, profile_id: int, provider: str) -> Optional[Dict[str, Any]]:
        """Return the active ``provider_accounts`` row for *(profile_id, provider)*."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        true_val = 1 if self.db_type == "firebird" else True
        cols = (
            "id", "profile_id", "provider", "external_account_id", "display_name",
            "status", "is_active", "personal_api_key_enc", "personal_api_region",
            "username_enc", "password_enc", "oauth_tokens_enc", "checkpoint_json",
            "last_sync_at", "last_full_reconciliation_at", "next_incremental_at",
            "next_full_reconciliation_at", "last_error", "created_at", "updated_at", "archived_at",
        )
        col_sql = ", ".join(self._weather_ident(c) for c in cols)
        table = self._weather_ident("provider_accounts")
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {col_sql} FROM {table} "
                f"WHERE {self._weather_ident('profile_id')} = {ph} "
                f"AND {self._weather_ident('provider')} = {ph} "
                f"AND {self._weather_ident('is_active')} = {ph} "
                f"ORDER BY {self._weather_ident('id')} DESC",
                (int(profile_id), provider, true_val),
            )
            row = self._weather_row_dict(cur, cur.fetchone())
        if not row:
            return None
        for blob_col in (
            "personal_api_key_enc", "username_enc", "password_enc",
            "oauth_tokens_enc", "checkpoint_json",
        ):
            v = row.get(blob_col)
            if hasattr(v, "read"):
                row[blob_col] = v.read()
        row["is_active"] = bool(row.get("is_active"))
        region = str(row.get("personal_api_region") or "com").strip().lower()
        row.setdefault("domain", "garmin.cn" if region == "cn" else "garmin.com")
        row.setdefault("external_user_id", row.get("external_account_id"))
        row.setdefault(
            "auth_mode",
            "official_personal_api"
            if (row.get("personal_api_key_enc") and not row.get("oauth_tokens_enc"))
            else "unofficial_connect",
        )
        return row

    def list_provider_accounts(self, profile_id: int, provider: str | None = None) -> List[Dict[str, Any]]:
        """List active and archived provider accounts for *profile_id*."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        cols = (
            "id", "profile_id", "provider", "external_account_id", "display_name",
            "status", "is_active", "personal_api_region", "checkpoint_json",
            "last_sync_at", "last_full_reconciliation_at", "next_incremental_at",
            "next_full_reconciliation_at", "last_error", "created_at", "updated_at", "archived_at",
        )
        col_sql = ", ".join(self._weather_ident(c) for c in cols)
        table = self._weather_ident("provider_accounts")
        sql = f"SELECT {col_sql} FROM {table} WHERE {self._weather_ident('profile_id')} = {ph}"
        params: list[Any] = [int(profile_id)]
        if provider:
            sql += f" AND {self._weather_ident('provider')} = {ph}"
            params.append(provider)
        sql += f" ORDER BY {self._weather_ident('is_active')} DESC, {self._weather_ident('id')} DESC"
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = [self._weather_row_dict(cur, r) for r in cur.fetchall()]
        for row in rows:
            if hasattr(row.get("checkpoint_json"), "read"):
                row["checkpoint_json"] = row["checkpoint_json"].read()
            row["is_active"] = bool(row.get("is_active"))
        return rows

    def upsert_provider_account(
        self,
        profile_id: int,
        provider: str,
        *,
        external_account_id: str | None = None,
        external_user_id: str | None = None,
        display_name: str | None = None,
        status: str = "active",
        auth_mode: str | None = None,
        domain: str | None = None,
        personal_api_key_enc: str | None = None,
        personal_api_region: str | None = None,
        username_enc: str | None = None,
        password_enc: str | None = None,
        oauth_tokens_enc: str | None = None,
        credentials_enc: str | None = None,
        last_error: str | None = None,
        archive_previous: bool = False,
    ) -> int:
        """Create or update the active provider account for *(profile_id, provider)*."""
        if external_account_id is None and external_user_id is not None:
            external_account_id = str(external_user_id)
        if personal_api_region is None and domain:
            personal_api_region = "cn" if str(domain).strip().lower() in ("cn", "garmin.cn") else "com"
        if password_enc is None and credentials_enc is not None:
            password_enc = credentials_enc
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        now = datetime.now(timezone.utc)
        db_now = now.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else now
        true_val = 1 if self.db_type == "firebird" else True
        false_val = 0 if self.db_type == "firebird" else False
        table = self._weather_ident("provider_accounts")

        existing = self.get_active_provider_account(profile_id, provider)
        if existing and archive_previous and external_account_id and existing.get("external_account_id") and str(existing["external_account_id"]) != str(external_account_id):
            self.archive_provider_account(profile_id, int(existing["id"]))
            existing = None

        if existing:
            acc_id = int(existing["id"])
            updates: dict[str, Any] = {
                "status": status,
                "is_active": true_val,
                "updated_at": db_now,
                "last_error": last_error,
            }
            if external_account_id is not None:
                updates["external_account_id"] = external_account_id
            if display_name is not None:
                updates["display_name"] = display_name
            if personal_api_key_enc is not None:
                updates["personal_api_key_enc"] = personal_api_key_enc
            if personal_api_region is not None:
                updates["personal_api_region"] = personal_api_region
            if username_enc is not None:
                updates["username_enc"] = username_enc
            if password_enc is not None:
                updates["password_enc"] = password_enc
            if oauth_tokens_enc is not None:
                updates["oauth_tokens_enc"] = oauth_tokens_enc

            assigns = ", ".join(f"{self._weather_ident(k)} = {ph}" for k in updates)
            with self.conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {table} SET {assigns} WHERE {self._weather_ident('id')} = {ph}",
                    (*updates.values(), acc_id),
                )
            self.conn.commit()
            return acc_id

        cols = (
            "profile_id", "provider", "external_account_id", "display_name",
            "status", "is_active", "personal_api_key_enc", "personal_api_region",
            "username_enc", "password_enc", "oauth_tokens_enc", "checkpoint_json",
            "last_error", "created_at", "updated_at",
        )
        vals = (
            int(profile_id), provider, external_account_id, display_name,
            status, true_val, personal_api_key_enc, personal_api_region or "com",
            username_enc, password_enc, oauth_tokens_enc, "{}",
            last_error, db_now, db_now,
        )
        col_sql = ", ".join(self._weather_ident(c) for c in cols)
        ph_sql = ", ".join([ph] * len(cols))
        with self.conn.cursor() as cur:
            if self.db_type == "postgresql":
                cur.execute(
                    f"INSERT INTO {table} ({col_sql}) VALUES ({ph_sql}) RETURNING id",
                    vals,
                )
                acc_id = int(cur.fetchone()[0])
            elif self.db_type == "firebird":
                cur.execute(
                    f'INSERT INTO {table} ({col_sql}) VALUES ({ph_sql}) RETURNING "id"',
                    vals,
                )
                acc_id = int(cur.fetchone()[0])
            else:
                cur.execute(f"INSERT INTO {table} ({col_sql}) VALUES ({ph_sql})", vals)
                acc_id = int(cur.lastrowid)
        self.conn.commit()
        return acc_id

    def archive_provider_account(self, profile_id: int, account_id: int) -> None:
        """Archive an active provider account on account switch, clearing credentials but keeping history."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        now = datetime.now(timezone.utc)
        db_now = now.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else now
        false_val = 0 if self.db_type == "firebird" else False
        table = self._weather_ident("provider_accounts")
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET "
                f"{self._weather_ident('is_active')} = {ph}, "
                f"{self._weather_ident('status')} = {ph}, "
                f"{self._weather_ident('archived_at')} = {ph}, "
                f"{self._weather_ident('updated_at')} = {ph}, "
                f"{self._weather_ident('personal_api_key_enc')} = NULL, "
                f"{self._weather_ident('username_enc')} = NULL, "
                f"{self._weather_ident('password_enc')} = NULL, "
                f"{self._weather_ident('oauth_tokens_enc')} = NULL "
                f"WHERE {self._weather_ident('id')} = {ph} AND {self._weather_ident('profile_id')} = {ph}",
                (false_val, "archived", db_now, db_now, int(account_id), int(profile_id)),
            )
        self.conn.commit()

    def disconnect_provider_account(self, profile_id: int, provider: str, mode: str = "all") -> None:
        """Remove stored credentials for *provider* while keeping all activities and associations."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        now = datetime.now(timezone.utc)
        db_now = now.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else now
        true_val = 1 if self.db_type == "firebird" else True
        false_val = 0 if self.db_type == "firebird" else False
        table = self._weather_ident("provider_accounts")
        existing = self.get_active_provider_account(profile_id, provider)
        if not existing:
            return
        with self.conn.cursor() as cur:
            if mode == "personal_api":
                cur.execute(
                    f"UPDATE {table} SET {self._weather_ident('personal_api_key_enc')} = NULL, "
                    f"{self._weather_ident('updated_at')} = {ph} "
                    f"WHERE {self._weather_ident('id')} = {ph}",
                    (db_now, int(existing["id"])),
                )
            elif mode == "unofficial_connect":
                cur.execute(
                    f"UPDATE {table} SET {self._weather_ident('username_enc')} = NULL, "
                    f"{self._weather_ident('password_enc')} = NULL, "
                    f"{self._weather_ident('oauth_tokens_enc')} = NULL, "
                    f"{self._weather_ident('updated_at')} = {ph} "
                    f"WHERE {self._weather_ident('id')} = {ph}",
                    (db_now, int(existing["id"])),
                )
            else:
                cur.execute(
                    f"UPDATE {table} SET {self._weather_ident('is_active')} = {ph}, "
                    f"{self._weather_ident('status')} = {ph}, "
                    f"{self._weather_ident('personal_api_key_enc')} = NULL, "
                    f"{self._weather_ident('username_enc')} = NULL, "
                    f"{self._weather_ident('password_enc')} = NULL, "
                    f"{self._weather_ident('oauth_tokens_enc')} = NULL, "
                    f"{self._weather_ident('updated_at')} = {ph} "
                    f"WHERE {self._weather_ident('profile_id')} = {ph} "
                    f"AND {self._weather_ident('provider')} = {ph} "
                    f"AND {self._weather_ident('is_active')} = {ph}",
                    (false_val, "disconnected", db_now, int(profile_id), provider, true_val),
                )
        self.conn.commit()

    def update_provider_checkpoint(
        self,
        account_id: int,
        *,
        checkpoint: dict[str, Any] | None = None,
        last_sync_at: datetime | None = None,
        last_full_reconciliation_at: datetime | None = None,
        next_incremental_at: datetime | None = None,
        next_full_reconciliation_at: datetime | None = None,
        last_error: str | None = None,
        clear_error: bool = False,
    ) -> None:
        """Persist provider checkpoint, schedule timestamps, and error state."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        now = datetime.now(timezone.utc)
        db_now = now.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else now
        updates: dict[str, Any] = {"updated_at": db_now}
        if checkpoint is not None:
            updates["checkpoint_json"] = json.dumps(checkpoint, separators=(",", ":"))
        for key, val in (
            ("last_sync_at", last_sync_at),
            ("last_full_reconciliation_at", last_full_reconciliation_at),
            ("next_incremental_at", next_incremental_at),
            ("next_full_reconciliation_at", next_full_reconciliation_at),
        ):
            if val is not None:
                updates[key] = val.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") and val.tzinfo else val
        if clear_error:
            updates["last_error"] = None
        elif last_error is not None:
            updates["last_error"] = str(last_error)[:950]

        assigns = ", ".join(f"{self._weather_ident(k)} = {ph}" for k in updates)
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {self._weather_ident('provider_accounts')} SET {assigns} "
                f"WHERE {self._weather_ident('id')} = {ph}",
                (*updates.values(), int(account_id)),
            )
        self.conn.commit()

    def get_activity_by_external_id(
        self, profile_id: int, provider: str, external_activity_id: str | int
    ) -> Optional[Dict[str, Any]]:
        """Look up an activity by active provider column or historical association."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        ext_str = str(external_activity_id).strip()
        if not ext_str:
            return None
        col = "garmin_activity_id" if provider == "garmin" else "strava_activity_id"
        param_val: Any = ext_str if provider == "garmin" else int(ext_str)
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._weather_ident('id')} FROM {self._weather_ident('activities')} "
                f"WHERE {self._weather_ident('profile_id')} = {ph} AND {self._weather_ident(col)} = {ph}",
                (int(profile_id), param_val),
            )
            row = cur.fetchone()
            if row:
                return self.get_activity_detail(int(row[0]))

            # Fallback to historical association table (for cross-account matching)
            cur.execute(
                f"SELECT {self._weather_ident('activity_id')} FROM {self._weather_ident('provider_activity_associations')} "
                f"WHERE {self._weather_ident('profile_id')} = {ph} "
                f"AND {self._weather_ident('provider')} = {ph} "
                f"AND {self._weather_ident('external_activity_id')} = {ph} "
                f"AND {self._weather_ident('activity_id')} IS NOT NULL",
                (int(profile_id), provider, ext_str),
            )
            assoc_row = cur.fetchone()
        if assoc_row and assoc_row[0] is not None:
            return self.get_activity_detail(int(assoc_row[0]))
        return None

    def upsert_provider_activity_association(
        self,
        profile_id: int,
        provider_account_id: int,
        provider: str,
        external_activity_id: str | int,
        activity_id: Optional[int],
        sync_status: str = "linked",
        retry_count: int = 0,
        last_error: Optional[str] = None,
    ) -> None:
        """Create or update a provider_activity_associations row."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        now = datetime.now(timezone.utc)
        db_now = now.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else now
        ext_str = str(external_activity_id).strip()
        table = self._weather_ident("provider_activity_associations")
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._weather_ident('id')} FROM {table} "
                f"WHERE {self._weather_ident('provider_account_id')} = {ph} "
                f"AND {self._weather_ident('external_activity_id')} = {ph}",
                (int(provider_account_id), ext_str),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    f"UPDATE {table} SET "
                    f"{self._weather_ident('activity_id')} = {ph}, "
                    f"{self._weather_ident('sync_status')} = {ph}, "
                    f"{self._weather_ident('retry_count')} = {ph}, "
                    f"{self._weather_ident('last_error')} = {ph}, "
                    f"{self._weather_ident('updated_at')} = {ph} "
                    f"WHERE {self._weather_ident('id')} = {ph}",
                    (activity_id, sync_status, int(retry_count), last_error, db_now, int(row[0])),
                )
            else:
                cols = (
                    "profile_id", "provider_account_id", "provider",
                    "external_activity_id", "activity_id", "sync_status",
                    "retry_count", "last_error", "created_at", "updated_at",
                )
                cur.execute(
                    f"INSERT INTO {table} ({', '.join(self._weather_ident(c) for c in cols)}) "
                    f"VALUES ({', '.join([ph] * len(cols))})",
                    (
                        int(profile_id), int(provider_account_id), provider,
                        ext_str, activity_id, sync_status, int(retry_count),
                        last_error, db_now, db_now,
                    ),
                )
        self.conn.commit()

    def get_provider_activity_association(
        self, provider_account_id: int, external_activity_id: str | int
    ) -> Optional[Dict[str, Any]]:
        """Fetch an association row by provider_account_id and external_activity_id."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        cols = (
            "id", "profile_id", "provider_account_id", "provider",
            "external_activity_id", "activity_id", "sync_status",
            "retry_count", "last_error", "created_at", "updated_at",
        )
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(self._weather_ident(c) for c in cols)} "
                f"FROM {self._weather_ident('provider_activity_associations')} "
                f"WHERE {self._weather_ident('provider_account_id')} = {ph} "
                f"AND {self._weather_ident('external_activity_id')} = {ph}",
                (int(provider_account_id), str(external_activity_id).strip()),
            )
            row = self._weather_row_dict(cur, cur.fetchone())
        return row or None

    def list_associations_for_activity(self, activity_id: int) -> List[Dict[str, Any]]:
        """Return all provider associations linked to *activity_id*."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        cols = (
            "id", "profile_id", "provider_account_id", "provider",
            "external_activity_id", "activity_id", "sync_status",
            "retry_count", "last_error", "created_at", "updated_at",
        )
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(self._weather_ident(c) for c in cols)} "
                f"FROM {self._weather_ident('provider_activity_associations')} "
                f"WHERE {self._weather_ident('activity_id')} = {ph}",
                (int(activity_id),),
            )
            return [self._weather_row_dict(cur, r) for r in cur.fetchall()]

    def list_activities_for_matching(
        self,
        profile_id: int,
        start_after: datetime | None = None,
        start_before: datetime | None = None,
    ) -> List[Dict[str, Any]]:
        """Fetch lightweight activity summaries for matching against incoming provider items."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        cols = (
            "id", "profile_id", "garmin_activity_id", "strava_activity_id",
            "garmin_sync_state", "name", "description", "sport", "commute",
            "visibility", "start_date", "distance", "moving_time", "elapsed_time",
            "total_elevation_gain", "average_speed", "max_speed",
            "average_heartrate", "max_heartrate", "average_cadence",
            "average_watts", "max_watts", "weighted_average_watts",
            "calories", "kilojoules", "average_temp", "gear_id", "workout_type",
            "achievement_count", "pr_count", "suffer_score", "has_heartrate", "device_watts",
            "weather_temp_min", "weather_temp_max", "weather_temp_avg",
            "weather_condition", "weather_condition_icon",
            "weather_wind_deg", "weather_wind_speed", "weather_wind_gust_max",
            "weather_precipitation",
        )
        where = [f"{self._weather_ident('profile_id')} = {ph}"]
        params: list[Any] = [int(profile_id)]
        if start_after is not None:
            dt = start_after.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") and start_after.tzinfo else start_after
            where.append(f"{self._weather_ident('start_date')} >= {ph}")
            params.append(dt)
        if start_before is not None:
            dt = start_before.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") and start_before.tzinfo else start_before
            where.append(f"{self._weather_ident('start_date')} <= {ph}")
            params.append(dt)
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(self._weather_ident(c) for c in cols)} "
                f"FROM {self._weather_ident('activities')} "
                f"WHERE {' AND '.join(where)} ORDER BY {self._weather_ident('start_date')} DESC",
                tuple(params),
            )
            rows = [self._weather_row_dict(cur, r) for r in cur.fetchall()]
        for row in rows:
            if hasattr(row.get("description"), "read"):
                row["description"] = row["description"].read()
            if isinstance(row.get("start_date"), datetime):
                dt = row["start_date"]
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                row["start_date"] = dt.isoformat()
        return rows

    def list_activities_missing_garmin(
        self,
        profile_id: int,
        max_retries: int | None = None,
        start_after: datetime | None = None,
        start_before: datetime | None = None,
    ) -> List[Dict[str, Any]]:
        """List activities without garmin_activity_id that were NOT marked deleted_at_target."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        cols = (
            "id", "profile_id", "name", "description", "sport", "commute",
            "visibility", "start_date", "distance", "moving_time", "elapsed_time",
            "total_elevation_gain", "average_speed", "max_speed",
            "average_heartrate", "max_heartrate", "average_cadence",
            "average_watts", "max_watts", "weighted_average_watts",
            "calories", "kilojoules", "average_temp", "gear_id", "workout_type",
            "strava_activity_id", "garmin_sync_state",
        )
        act_tbl = self._weather_ident("activities")
        sql = (
            f"SELECT {', '.join(self._weather_ident(c) for c in cols)} "
            f"FROM {act_tbl} "
            f"WHERE {self._weather_ident('profile_id')} = {ph} "
            f"AND {self._weather_ident('garmin_activity_id')} IS NULL "
            f"AND ({self._weather_ident('garmin_sync_state')} IS NULL "
            f"OR {self._weather_ident('garmin_sync_state')} NOT IN ({ph}, {ph}))"
        )
        params: list[Any] = [int(profile_id), "deleted_at_target", "duplicate_at_target"]
        if start_after is not None:
            dt = start_after.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") and start_after.tzinfo else start_after
            sql += f" AND {self._weather_ident('start_date')} >= {ph}"
            params.append(dt)
        if start_before is not None:
            dt = start_before.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") and start_before.tzinfo else start_before
            sql += f" AND {self._weather_ident('start_date')} <= {ph}"
            params.append(dt)
        if max_retries is not None:
            paa_tbl = self._weather_ident("provider_activity_associations")
            sql += (
                f" AND NOT EXISTS ("
                f"SELECT 1 FROM {paa_tbl} "
                f"WHERE {paa_tbl}.{self._weather_ident('profile_id')} = {act_tbl}.{self._weather_ident('profile_id')} "
                f"AND {paa_tbl}.{self._weather_ident('activity_id')} = {act_tbl}.{self._weather_ident('id')} "
                f"AND {paa_tbl}.{self._weather_ident('provider')} = {ph} "
                f"AND {paa_tbl}.{self._weather_ident('sync_status')} = {ph} "
                f"AND {paa_tbl}.{self._weather_ident('retry_count')} > {ph}"
                f")"
            )
            params.extend(["garmin", "failed", int(max_retries)])
        sql += f" ORDER BY {self._weather_ident('start_date')} DESC"
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = [self._weather_row_dict(cur, r) for r in cur.fetchall()]
        for row in rows:
            if hasattr(row.get("description"), "read"):
                row["description"] = row["description"].read()
            if isinstance(row.get("start_date"), datetime):
                dt = row["start_date"]
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                row["start_date"] = dt.isoformat()
        return rows

    def mark_garmin_deleted_at_target(self, profile_id: int, activity_id: int) -> None:
        """Unlink garmin_activity_id and set anti-reupload tombstone ``deleted_at_target``."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {self._weather_ident('activities')} SET "
                f"{self._weather_ident('garmin_activity_id')} = NULL, "
                f"{self._weather_ident('garmin_sync_state')} = {ph} "
                f"WHERE {self._weather_ident('id')} = {ph} AND {self._weather_ident('profile_id')} = {ph}",
                ("deleted_at_target", int(activity_id), int(profile_id)),
            )
        self.conn.commit()

    def get_activity_id_by_garmin_id(self, profile_id: int, garmin_activity_id: str) -> Optional[int]:
        """Return internal activity ID already linked to *garmin_activity_id* for *profile_id*, if any."""
        if not garmin_activity_id:
            return None
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._weather_ident('id')} FROM {self._weather_ident('activities')} "
                f"WHERE {self._weather_ident('profile_id')} = {ph} "
                f"AND {self._weather_ident('garmin_activity_id')} = {ph}",
                (int(profile_id), str(garmin_activity_id)),
            )
            row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def clear_invalid_garmin_duplicate_links(self, profile_id: int) -> int:
        """Clear bogus placeholder Garmin IDs such as ``Duplicate Activity.`` written by legacy 409 parsing."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        bogus_val = "Duplicate Activity."
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {self._weather_ident('activities')} SET "
                f"{self._weather_ident('garmin_activity_id')} = NULL, "
                f"{self._weather_ident('garmin_sync_state')} = NULL "
                f"WHERE {self._weather_ident('profile_id')} = {ph} "
                f"AND {self._weather_ident('garmin_activity_id')} = {ph}",
                (int(profile_id), bogus_val),
            )
            cleared = cur.rowcount or 0
            cur.execute(
                f"DELETE FROM {self._weather_ident('provider_activity_associations')} "
                f"WHERE {self._weather_ident('profile_id')} = {ph} "
                f"AND {self._weather_ident('provider')} = {ph} "
                f"AND {self._weather_ident('external_activity_id')} = {ph}",
                (int(profile_id), "garmin", bogus_val),
            )
        self.conn.commit()
        return int(cleared)

    def set_activity_garmin_link(
        self,
        profile_id: int,
        activity_id: int,
        garmin_activity_id: str | None,
        sync_state: str = "linked",
    ) -> None:
        """Attach or update ``garmin_activity_id`` and ``garmin_sync_state`` on an activity."""
        if garmin_activity_id is not None and (
            not str(garmin_activity_id).strip()
            or any(ch.isspace() for ch in str(garmin_activity_id))
        ):
            raise ValueError(f"Invalid Garmin activity ID: {garmin_activity_id!r}")
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {self._weather_ident('activities')} SET "
                    f"{self._weather_ident('garmin_activity_id')} = {ph}, "
                    f"{self._weather_ident('garmin_sync_state')} = {ph} "
                    f"WHERE {self._weather_ident('id')} = {ph} AND {self._weather_ident('profile_id')} = {ph}",
                    (garmin_activity_id, sync_state, int(activity_id), int(profile_id)),
                )
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise

    def update_activity_description(self, activity_id: int, description: Optional[str]) -> None:
        """Persist updated *description* on an activity row by internal ID."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE {self._weather_ident('activities')} SET "
                f"{self._weather_ident('description')} = {ph} "
                f"WHERE {self._weather_ident('id')} = {ph}",
                (description, int(activity_id)),
            )
        self.conn.commit()

    def list_failed_garmin_uploads(self, profile_id: int) -> List[Dict[str, Any]]:
        """Return failed Garmin upload records and tombstone-excluded activities for UI retry."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        table = self._weather_ident("provider_activity_associations")
        cols = (
            "id", "profile_id", "provider_account_id", "provider",
            "external_activity_id", "activity_id", "sync_status",
            "retry_count", "last_error", "created_at", "updated_at",
        )
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(self._weather_ident(c) for c in cols)} FROM {table} "
                f"WHERE {self._weather_ident('profile_id')} = {ph} "
                f"AND {self._weather_ident('provider')} = {ph} "
                f"AND {self._weather_ident('sync_status')} IN ('failed', 'deleted_at_target') "
                f"ORDER BY {self._weather_ident('updated_at')} DESC",
                (int(profile_id), "garmin"),
            )
            return [self._weather_row_dict(cur, r) for r in cur.fetchall()]

    def enqueue_match_review(
        self,
        profile_id: int,
        provider: str,
        provider_account_id: int | None,
        external_activity_id: str,
        candidate_activity_id: int | None,
        conflict_type: str,
        confidence_score: float,
        incoming_summary: Dict[str, Any],
        candidates: List[Dict[str, Any]],
        reason: str,
    ) -> int:
        """Insert or update a pending manual match/conflict review item."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        now = datetime.now(timezone.utc)
        db_now = now.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else now
        table = self._weather_ident("sync_match_review_queue")
        inc_json = json.dumps(incoming_summary, default=str, separators=(",", ":"))
        cand_json = json.dumps(candidates, default=str, separators=(",", ":"))

        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._weather_ident('id')} FROM {table} "
                f"WHERE {self._weather_ident('profile_id')} = {ph} "
                f"AND {self._weather_ident('provider')} = {ph} "
                f"AND {self._weather_ident('external_activity_id')} = {ph} "
                f"AND {self._weather_ident('status')} = {ph}",
                (int(profile_id), provider, str(external_activity_id), "pending"),
            )
            existing = cur.fetchone()
            if existing:
                item_id = int(existing[0])
                cur.execute(
                    f"UPDATE {table} SET "
                    f"{self._weather_ident('candidate_activity_id')} = {ph}, "
                    f"{self._weather_ident('conflict_type')} = {ph}, "
                    f"{self._weather_ident('confidence_score')} = {ph}, "
                    f"{self._weather_ident('incoming_summary_json')} = {ph}, "
                    f"{self._weather_ident('candidates_json')} = {ph}, "
                    f"{self._weather_ident('reason')} = {ph} "
                    f"WHERE {self._weather_ident('id')} = {ph}",
                    (candidate_activity_id, conflict_type, float(confidence_score), inc_json, cand_json, reason[:950], item_id),
                )
                self.conn.commit()
                return item_id

            cols = (
                "profile_id", "provider", "provider_account_id", "external_activity_id",
                "candidate_activity_id", "conflict_type", "confidence_score",
                "incoming_summary_json", "candidates_json", "status", "reason", "created_at",
            )
            vals = (
                int(profile_id), provider, provider_account_id, str(external_activity_id),
                candidate_activity_id, conflict_type, float(confidence_score),
                inc_json, cand_json, "pending", reason[:950], db_now,
            )
            col_sql = ", ".join(self._weather_ident(c) for c in cols)
            ph_sql = ", ".join([ph] * len(cols))
            if self.db_type == "postgresql":
                cur.execute(f"INSERT INTO {table} ({col_sql}) VALUES ({ph_sql}) RETURNING id", vals)
                item_id = int(cur.fetchone()[0])
            elif self.db_type == "firebird":
                cur.execute(f'INSERT INTO {table} ({col_sql}) VALUES ({ph_sql}) RETURNING "id"', vals)
                item_id = int(cur.fetchone()[0])
            else:
                cur.execute(f"INSERT INTO {table} ({col_sql}) VALUES ({ph_sql})", vals)
                item_id = int(cur.lastrowid)
        self.conn.commit()
        return item_id

    def list_match_review_queue(self, profile_id: int, status: str = "pending") -> List[Dict[str, Any]]:
        """List match-review and provider-conflict items for *profile_id*."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        cols = (
            "id", "profile_id", "provider", "provider_account_id", "external_activity_id",
            "candidate_activity_id", "conflict_type", "confidence_score",
            "incoming_summary_json", "candidates_json", "status", "reason",
            "created_at", "resolved_at",
        )
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(self._weather_ident(c) for c in cols)} "
                f"FROM {self._weather_ident('sync_match_review_queue')} "
                f"WHERE {self._weather_ident('profile_id')} = {ph} "
                f"AND {self._weather_ident('status')} = {ph} "
                f"ORDER BY {self._weather_ident('created_at')} DESC",
                (int(profile_id), status),
            )
            rows = [self._weather_row_dict(cur, r) for r in cur.fetchall()]
        for row in rows:
            for key, out_key in (("incoming_summary_json", "incoming_summary"), ("candidates_json", "candidates")):
                raw = row.pop(key, None)
                if hasattr(raw, "read"):
                    raw = raw.read()
                try:
                    row[out_key] = json.loads(raw or ("[]" if out_key == "candidates" else "{}"))
                except Exception:
                    row[out_key] = [] if out_key == "candidates" else {}
        return rows

    def resolve_match_review_item(
        self,
        item_id: int,
        profile_id: int,
        status: str,
        candidate_activity_id: int | None = None,
    ) -> Optional[Dict[str, Any]]:
        """Update a match review item's status and return the updated row."""
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"
        now = datetime.now(timezone.utc)
        db_now = now.replace(tzinfo=None) if self.db_type in ("firebird", "mysql") else now
        table = self._weather_ident("sync_match_review_queue")
        with self.conn.cursor() as cur:
            if candidate_activity_id is not None:
                cur.execute(
                    f"UPDATE {table} SET {self._weather_ident('status')} = {ph}, "
                    f"{self._weather_ident('candidate_activity_id')} = {ph}, "
                    f"{self._weather_ident('resolved_at')} = {ph} "
                    f"WHERE {self._weather_ident('id')} = {ph} AND {self._weather_ident('profile_id')} = {ph}",
                    (status, int(candidate_activity_id), db_now, int(item_id), int(profile_id)),
                )
            else:
                cur.execute(
                    f"UPDATE {table} SET {self._weather_ident('status')} = {ph}, "
                    f"{self._weather_ident('resolved_at')} = {ph} "
                    f"WHERE {self._weather_ident('id')} = {ph} AND {self._weather_ident('profile_id')} = {ph}",
                    (status, db_now, int(item_id), int(profile_id)),
                )
        self.conn.commit()
        items = self.list_match_review_queue(profile_id, status=status)
        return next((item for item in items if int(item["id"]) == int(item_id)), None)

    def merge_duplicate_activities(
        self,
        keep_id: int,
        drop_id: int,
        merged_fields: Dict[str, Any],
        profile_id: int,
    ) -> None:
        """Merge *drop_id* into older *keep_id*, remapping all dependent tables before deletion."""
        if int(keep_id) >= int(drop_id):
            raise ValueError("Duplicate merge must keep the older (smaller) internal activity ID.")
        self._ensure_connected()
        ph = "?" if self.db_type == "firebird" else "%s"

        allowed_fields = {
            "name", "description", "sport", "commute", "visibility", "gear_id",
            "workout_type", "distance", "moving_time", "elapsed_time",
            "total_elevation_gain", "elev_high", "elev_low", "average_speed",
            "max_speed", "average_heartrate", "max_heartrate", "average_watts",
            "max_watts", "weighted_average_watts", "average_cadence",
            "calories", "kilojoules", "average_temp", "garmin_activity_id",
            "strava_activity_id", "garmin_sync_state",
        }
        updates = {k: v for k, v in merged_fields.items() if k in allowed_fields}
        cur = conn_cur = self.conn.cursor()
        try:
            if updates:
                assigns = ", ".join(f"{self._weather_ident(k)} = {ph}" for k in updates)
                cur.execute(
                    f"UPDATE {self._weather_ident('activities')} SET {assigns} "
                    f"WHERE {self._weather_ident('id')} = {ph} AND {self._weather_ident('profile_id')} = {ph}",
                    (*updates.values(), int(keep_id), int(profile_id)),
                )

            # Remap streams only if keep_id has no streams yet, otherwise drop duplicate streams
            cur.execute(
                f"SELECT COUNT(*) FROM {self._weather_ident('streams')} WHERE {self._weather_ident('activity_id')} = {ph}",
                (int(keep_id),),
            )
            keep_stream_count = int(cur.fetchone()[0])
            if keep_stream_count == 0:
                cur.execute(
                    f"UPDATE {self._weather_ident('streams')} SET {self._weather_ident('activity_id')} = {ph} "
                    f"WHERE {self._weather_ident('activity_id')} = {ph}",
                    (int(keep_id), int(drop_id)),
                )
            else:
                cur.execute(
                    f"DELETE FROM {self._weather_ident('streams')} WHERE {self._weather_ident('activity_id')} = {ph}",
                    (int(drop_id),),
                )

            # Remap weather if keep_id lacks weather
            cur.execute(
                f"SELECT COUNT(*) FROM {self._weather_ident('weather')} WHERE {self._weather_ident('activity_id')} = {ph}",
                (int(keep_id),),
            )
            if int(cur.fetchone()[0]) == 0:
                cur.execute(
                    f"UPDATE {self._weather_ident('weather')} SET {self._weather_ident('activity_id')} = {ph} "
                    f"WHERE {self._weather_ident('activity_id')} = {ph}",
                    (int(keep_id), int(drop_id)),
                )
            else:
                cur.execute(
                    f"DELETE FROM {self._weather_ident('weather')} WHERE {self._weather_ident('activity_id')} = {ph}",
                    (int(drop_id),),
                )

            # Remap verified_segment_efforts and provider_activity_associations
            cur.execute(
                f"UPDATE {self._weather_ident('verified_segment_efforts')} SET {self._weather_ident('activity_id')} = {ph} "
                f"WHERE {self._weather_ident('activity_id')} = {ph}",
                (int(keep_id), int(drop_id)),
            )
            cur.execute(
                f"UPDATE {self._weather_ident('provider_activity_associations')} SET {self._weather_ident('activity_id')} = {ph} "
                f"WHERE {self._weather_ident('activity_id')} = {ph}",
                (int(keep_id), int(drop_id)),
            )

            # Validate no dangling references remain
            for tbl in ("streams", "weather", "verified_segment_efforts", "provider_activity_associations"):
                cur.execute(
                    f"SELECT COUNT(*) FROM {self._weather_ident(tbl)} WHERE {self._weather_ident('activity_id')} = {ph}",
                    (int(drop_id),),
                )
                dangling = int(cur.fetchone()[0])
                if dangling > 0:
                    raise RuntimeError(f"Cannot delete duplicate activity {drop_id}: {dangling} dangling rows in {tbl}")

            cur.execute(
                f"DELETE FROM {self._weather_ident('activities')} "
                f"WHERE {self._weather_ident('id')} = {ph} AND {self._weather_ident('profile_id')} = {ph}",
                (int(drop_id), int(profile_id)),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            conn_cur.close()

