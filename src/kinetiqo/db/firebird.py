import json
import logging
import sys
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, Set, List, Dict, Any, Tuple

from kinetiqo.config import Config
from kinetiqo.db.activity_row import prepare_activity_fields, prepare_stream_rows
from kinetiqo.db.migrations import run_startup_migrations
from kinetiqo.db.pagination import encode_cursor, decode_cursor
from kinetiqo.db.search_builder import build_search_activities_query, process_search_rows
from kinetiqo.db.repository import DatabaseRepository
from kinetiqo.db.schema import SchemaManager

# Optional Firebird driver module.  Only the top-level module is imported here;
# subcomponents (driver.connect, base.tpb, Isolation, TraAccessMode) are
# resolved dynamically in _connect() to handle variations between versions.
try:
    import firebird
except Exception:
    firebird = None


logger = logging.getLogger("kinetiqo")


class FirebirdRepository(DatabaseRepository):
    """Firebird repository implementation using the firebird-driver.

    This class provides the DatabaseRepository contract for Firebird backends
    and includes connection verification, schema initialization and data
    access methods optimized for the Firebird engine.
    """

    db_type = "firebird"

    # Minimum seconds between active connection probes.  Within this window
    # only a cheap ``is_closed()`` check is performed.  The web layer creates
    # a fresh connection per request (lifetime < 1 s), so the probe is
    # effectively skipped for every web call.  The CLI, which keeps a single
    # repository alive for minutes, will re-probe after the interval expires.
    _VERIFY_INTERVAL: float = 30.0

    def __init__(self, config: Config):
        """Initialize Firebird repository and ensure database availability.

        Args:
            config (Config): Application configuration with Firebird connection info.
        """
        self.config = config
        self._last_verified: float = 0.0
        # Ensure attribute exists even if _connect() fails so close() is safe.
        self.conn = None
        try:
            self.conn = self._connect()
            self._last_verified = time.monotonic()
        except Exception as err:
            logger.warning(f"Cannot connect to Firebird: {err}")
            # Re-raise a clearer error for callers to handle (avoids AttributeError later).
            raise

        try:
            self._ensure_database()
        except Exception as err:
            logger.warning(f"Cannot ensure database: {err}")
            raise

    def _validate_timestamp(self, timestamp: datetime) -> datetime:
        """Validate and fix timestamps that are before Unix epoch."""
        if timestamp.timestamp() <= 0:
            return datetime(1970, 1, 1, 0, 0, 1, tzinfo=timezone.utc)
        return timestamp

    def _connect(self):
        """Helper to connect to the Firebird database.

        This function is tolerant to multiple layouts of the installed
        Firebird package. It tries to locate a connect() callable in the
        most common locations and also attempts to load TPB helpers where
        available. If the installed package does not expose a connector,
        an informative ImportError is raised containing available attributes
        for easier debugging.
        """
        if firebird is None:
            raise ImportError(
                "Firebird driver not available. Install the runtime dependency 'firebird-driver' "
                "(pip install firebird-driver) or switch to a different database backend."
            )

        import importlib

        # Determine the connect() callable from the installed package.
        connect_func = None
        try:
            if hasattr(firebird, 'driver') and hasattr(firebird.driver, 'connect'):
                connect_func = firebird.driver.connect
            elif hasattr(firebird, 'connect'):
                connect_func = firebird.connect
            else:
                # Try to import firebird.driver module explicitly
                try:
                    drv = importlib.import_module('firebird.driver')
                    if hasattr(drv, 'connect'):
                        connect_func = drv.connect
                except Exception:
                    pass

            if connect_func is None:
                available = ', '.join(sorted(dir(firebird)))
                raise ImportError(
                    f"Installed 'firebird' module does not expose a connection function. "
                    f"Available attributes: {available}"
                )

            dsn = f"{self.config.firebird_host}/{self.config.firebird_port}:{self.config.firebird_database}"

            conn = connect_func(
                database=dsn,
                user=self.config.firebird_user,
                password=self.config.firebird_password,
                charset='UTF8'
            )

            # Try to locate TPB helpers from common module locations and set TPB if available.
            tpb = None
            isolation = None
            tra_access_mode = None
            for mod_name in ('firebird.base', 'firebird.driver', 'firebird'):
                try:
                    m = importlib.import_module(mod_name)
                except (ImportError, ModuleNotFoundError):
                    continue
                if tpb is None and hasattr(m, 'tpb'):
                    tpb = m.tpb
                if isolation is None and hasattr(m, 'Isolation'):
                    isolation = m.Isolation
                if tra_access_mode is None and hasattr(m, 'TraAccessMode'):
                    tra_access_mode = m.TraAccessMode

            if tpb and isolation and tra_access_mode:
                try:
                    rc_tpb = tpb(isolation=isolation.READ_COMMITTED_RECORD_VERSION,
                                 access_mode=tra_access_mode.WRITE)
                    conn.main_transaction.default_tpb = rc_tpb
                except Exception:
                    logger.warning("Could not set TPB on Firebird connection; continuing without it.")

            return conn

        except Exception as e:
            logger.exception(f"Failed to connect to Firebird: {e}")
            raise

    def _ensure_connected(self):
        """Verify the connection is alive; transparently reconnect if not.

        Uses a time-based check to avoid redundant network round-trips.
        The connection is only actively probed when more than
        ``_VERIFY_INTERVAL`` seconds have elapsed since the last successful
        verification.  For per-request web connections (lifetime < 1 s)
        the probe is effectively skipped — only a cheap ``is_closed()``
        check runs.
        """
        now = time.monotonic()
        if (now - self._last_verified) < self._VERIFY_INTERVAL and not self.conn.is_closed():
            # Connection was recently verified — skip the expensive probe.
            return
        try:
            if self.conn.is_closed():
                raise ConnectionError("Connection is closed")
            with self.conn.cursor() as cur:
                cur.execute("SELECT 1 FROM RDB$DATABASE")
                cur.fetchone()
            # Do NOT commit — the read-only check doesn't need it and
            # commit() adds an extra network round-trip.
            self._last_verified = now
        except Exception:
            logger.warning("Firebird connection lost, reconnecting...")
            try:
                try:
                    self.conn.close()
                except Exception:
                    pass
                self.conn = self._connect()
                self._last_verified = time.monotonic()
            except Exception as e:
                logger.exception(f"Failed to reconnect to Firebird: {e}")
                raise

    def _ensure_database(self):
        """Ensures the target database exists."""
        try:
            with self.conn.cursor() as cur:
                cur.execute("SELECT 1 FROM RDB$DATABASE")
                cur.fetchone()
        except Exception as e:
            logger.warning(f"Database check failed: {e}")
            try:
                if self.conn:
                    try:
                        self.conn.close()
                    except Exception:
                        pass
                dsn = f"{self.config.firebird_host}/{self.config.firebird_port}:{self.config.firebird_database}"
                firebird.driver.create_database(
                    f"CREATE DATABASE '{dsn}' USER '{self.config.firebird_user}' PASSWORD '{self.config.firebird_password}'"
                )
                logger.info(f"Database '{self.config.firebird_database}' created successfully.")
                self.conn = self._connect()
            except Exception as create_err:
                logger.exception(f"Could not create database: {create_err}")
                sys.exit(1)

    def get_firebird_version(self) -> str:
        """Get the Firebird version string."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute("SELECT rdb$get_context('SYSTEM', 'ENGINE_VERSION') FROM rdb$database")
            result = cur.fetchone()
            return result[0] if result else "Unknown"

    def _migrate_blob_columns(self):
        """Convert BLOB SUB_TYPE TEXT columns to VARCHAR for performance.

        Firebird stores BLOBs out-of-line on separate pages.  The pure-Python
        ``firebird-driver`` must make 3 extra protocol round-trips per row to
        fetch each BLOB value (open → read segments → close).  With 2 000
        activities loaded by DataTables this adds ~6 000 round-trips (~30 s)
        **just for the name field**.

        Converting to ``VARCHAR(500)`` stores the value inline on the data
        page so it is returned in the normal row-fetch buffer with zero
        extra protocol calls.

        The migration uses a temporary column because Firebird does not
        support ``ALTER COLUMN … TYPE`` from BLOB to VARCHAR directly.
        """
        migrations = [
            ("activities", "name", "VARCHAR(500)"),
        ]
        for table, column, new_type in migrations:
            try:
                with self.conn.cursor() as cur:
                    # Check current field type: RDB$FIELD_TYPE 261 = BLOB
                    cur.execute("""
                        SELECT f.RDB$FIELD_TYPE
                        FROM RDB$RELATION_FIELDS rf
                        JOIN RDB$FIELDS f ON rf.RDB$FIELD_SOURCE = f.RDB$FIELD_NAME
                        WHERE TRIM(rf.RDB$RELATION_NAME) = ?
                          AND TRIM(rf.RDB$FIELD_NAME) = ?
                    """, (table, column))
                    row = cur.fetchone()
                    if not row or row[0] != 261:
                        # Not a BLOB — nothing to migrate.
                        continue

                    logger.info(
                        f"Migrating {table}.{column} from BLOB to {new_type} "
                        f"(eliminates per-row blob round-trips)..."
                    )
                    tmp = f"{column}_tmp"
                    cur.execute(
                        f'ALTER TABLE "{table}" ADD "{tmp}" {new_type}'
                    )
                    self.conn.commit()

                    cur.execute(
                        f'UPDATE "{table}" SET "{tmp}" = CAST("{column}" AS {new_type})'
                    )
                    self.conn.commit()

                    cur.execute(f'ALTER TABLE "{table}" DROP "{column}"')
                    self.conn.commit()

                    cur.execute(
                        f'ALTER TABLE "{table}" ALTER COLUMN "{tmp}" TO "{column}"'
                    )
                    self.conn.commit()
                    logger.info(f"Migrated {table}.{column} to {new_type} successfully.")
            except Exception as e:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                logger.warning(
                    f"Could not migrate {table}.{column} from BLOB to VARCHAR: {e}. "
                    f"Queries will use CAST as a fallback."
                )

    def initialize_schema(self):
        """Create or update the database schema using versioned startup migrations."""
        self._ensure_connected()
        run_startup_migrations(self.conn, 'firebird', self.config)
        self._migrate_blob_columns()

    def flightcheck(self) -> bool:
        """Perform a health check on the database."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            try:
                cur.execute("SELECT 1 FROM RDB$DATABASE")
                cur.execute("SELECT COUNT(*) FROM RDB$RELATIONS WHERE RDB$RELATION_NAME = 'activities'")
                if cur.fetchone()[0] == 0:
                    return False
                return True
            except Exception:
                return False

    def get_latest_activity_time(self) -> Optional[int]:
        """Get the start timestamp of the most recent activity by date."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute('SELECT MAX("start_date") FROM "activities"')
            result = cur.fetchone()
            if result and result[0]:
                dt = result[0]
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts = int(dt.timestamp())
                logger.debug(f"Latest activity start time: {ts}")
                return ts
            return None

    def get_synced_activity_ids(self) -> Set[str]:
        """Get all internal activity IDs already in the database."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute('SELECT "id" FROM "activities"')
            return {str(row[0]) for row in cur.fetchall()}

    def get_synced_activity_ids_since(self, after_epoch: int) -> Set[str]:
        """Get internal activity IDs whose start_date is at or after *after_epoch*."""
        self._ensure_connected()
        dt = datetime.fromtimestamp(after_epoch, tz=timezone.utc)
        with self.conn.cursor() as cur:
            cur.execute('SELECT "id" FROM "activities" WHERE "start_date" >= ?', (dt,))
            return {str(row[0]) for row in cur.fetchall()}

    def get_activities(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Get a list of activities for display."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute(f"""
                SELECT FIRST {limit}
                    "id",
                    "profile_id",
                    "garmin_activity_id",
                    "strava_activity_id",
                    "garmin_sync_state",
                    CAST("name" AS VARCHAR(500)) as "name",
                    "description",
                    "sport" as type,
                    "commute",
                    "visibility",
                    "distance",
                    "moving_time",
                    "total_elevation_gain",
                    "start_date",
                    "average_speed",
                    "average_heartrate",
                    "average_cadence",
                    "average_watts",
                    "max_watts",
                    "weighted_average_watts",
                    "device_watts",
                    "calories",
                    "kilojoules",
                    "achievement_count",
                    "pr_count",
                    "suffer_score",
                    "average_temp",
                    "elev_high",
                    "elev_low",
                    "gear_id",
                    "has_heartrate",
                    "workout_type",
                    "trophies"
                FROM "activities" 
                ORDER BY "start_date" DESC
            """)

            activities = []
            for row in cur.fetchall():
                desc_val = row[6].read() if hasattr(row[6], "read") else row[6]
                trophies_parsed = None
                if len(row) > 32 and row[32]:
                    try:
                        trophies_parsed = json.loads(row[32]) if isinstance(row[32], str) else row[32]
                    except Exception:
                        trophies_parsed = None
                activity = {
                    'id': row[0],
                    'profile_id': row[1],
                    'garmin_activity_id': row[2],
                    'strava_activity_id': row[3],
                    'garmin_sync_state': row[4],
                    'name': row[5],
                    'description': desc_val,
                    'type': row[7],
                    'commute': bool(row[8]) if row[8] is not None else False,
                    'visibility': row[9],
                    'distance': row[10],
                    'moving_time': row[11],
                    'total_elevation_gain': row[12],
                    'start_date': row[13].isoformat() if isinstance(row[13], datetime) else row[13],
                    'average_speed': row[14],
                    'average_heartrate': row[15],
                    'average_cadence': row[16],
                    'average_watts': row[17],
                    'max_watts': row[18],
                    'weighted_average_watts': row[19],
                    'device_watts': row[20],
                    'calories': row[21],
                    'kilojoules': row[22],
                    'achievement_count': row[23],
                    'pr_count': row[24],
                    'suffer_score': row[25],
                    'average_temp': row[26],
                    'elev_high': row[27],
                    'elev_low': row[28],
                    'gear_id': row[29],
                    'has_heartrate': row[30],
                    'workout_type': row[31],
                    'trophies': trophies_parsed
                }
                activities.append(activity)
            return activities

    def get_activities_web(self, limit=10, offset=0, sort_by='start_date', sort_order='DESC', types=None,
                           start_date=None, end_date=None):
        """Fetch activities with pagination and sorting from Firebird"""
        self._ensure_connected()
        allowed_columns = ['start_date', 'id', 'name', 'sport', 'distance', 'moving_time',
                           'total_elevation_gain', 'average_speed', 'average_heartrate', 'average_cadence', 'average_watts', 'max_watts',
                           'weather_temp_avg', 'weather_wind_speed']
        if sort_by == 'activity_id':
            sort_by = 'id'
        if sort_by not in allowed_columns:
            sort_by = 'start_date'

        sort_by = f'"{sort_by}"'
        sort_order = 'DESC' if sort_order.upper() == 'DESC' else 'ASC'

        where_conditions = []
        params = []

        if types:
            placeholders = ', '.join(['?'] * len(types))
            where_conditions.append(f'"sport" IN ({placeholders})')
            params.extend(types)

        if start_date:
            where_conditions.append('"start_date" >= ?')
            if isinstance(start_date, str):
                start_date = datetime.fromisoformat(start_date)
            params.append(start_date)

        if end_date:
            where_conditions.append('"start_date" <= ?')
            if isinstance(end_date, str):
                if len(end_date) == 10:
                    end_date = datetime.strptime(end_date, "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999999)
                else:
                    end_date = datetime.fromisoformat(end_date)
            params.append(end_date)

        where_clause = ""
        if where_conditions:
            where_clause = "WHERE " + " AND ".join(where_conditions)

        first_skip = f"FIRST {limit} SKIP {offset}" if limit is not None else ""
        query = f"""
            SELECT {first_skip}
                "id",
                "profile_id",
                "garmin_activity_id",
                "strava_activity_id",
                "garmin_sync_state",
                CAST("name" AS VARCHAR(500)) as "name",
                "description",
                "sport" as type,
                "commute",
                "visibility",
                "distance",
                "moving_time",
                "total_elevation_gain",
                "start_date",
                "average_speed",
                "average_heartrate",
                "average_cadence",
                "average_watts",
                "max_watts",
                "weighted_average_watts",
                "device_watts",
                "calories",
                "kilojoules",
                "achievement_count",
                "pr_count",
                "suffer_score",
                "average_temp",
                "elev_high",
                "elev_low",
                "gear_id",
                "has_heartrate",
                "workout_type",
                "max_speed",
                "trophies",
                "ai_responses",
                "weather_temp_min",
                "weather_temp_max",
                "weather_temp_avg",
                "weather_condition",
                "weather_condition_icon",
                "weather_wind_deg",
                "weather_wind_speed",
                "weather_precipitation",
                "weather_wind_gust_max"
            FROM "activities"
            {where_clause}
            ORDER BY {sort_by} {sort_order}
        """

        with self.conn.cursor() as cur:
            cur.execute(query, tuple(params))

            activities = []
            for row in cur.fetchall():
                desc_val = row[6].read() if hasattr(row[6], "read") else row[6]
                trophies_parsed = None
                if len(row) > 33 and row[33]:
                    try:
                        trophies_parsed = json.loads(row[33]) if isinstance(row[33], str) else row[33]
                    except Exception:
                        trophies_parsed = None
                ai_parsed = None
                if len(row) > 34 and row[34]:
                    val = row[34].read() if hasattr(row[34], 'read') else row[34]
                    try:
                        ai_parsed = json.loads(val) if isinstance(val, str) else val
                    except Exception:
                        ai_parsed = val
                activity = {
                    'id': row[0],
                    'profile_id': row[1],
                    'garmin_activity_id': row[2],
                    'strava_activity_id': row[3],
                    'garmin_sync_state': row[4],
                    'name': row[5],
                    'description': desc_val,
                    'type': row[7],
                    'commute': bool(row[8]) if row[8] is not None else False,
                    'visibility': row[9],
                    'distance': row[10],
                    'moving_time': row[11],
                    'total_elevation_gain': row[12],
                    'start_date': row[13].isoformat() if isinstance(row[13], datetime) else row[13],
                    'average_speed': row[14],
                    'average_heartrate': row[15],
                    'average_cadence': row[16],
                    'average_watts': row[17],
                    'max_watts': row[18],
                    'weighted_average_watts': row[19],
                    'device_watts': row[20],
                    'calories': row[21],
                    'kilojoules': row[22],
                    'achievement_count': row[23],
                    'pr_count': row[24],
                    'suffer_score': row[25],
                    'average_temp': row[26],
                    'elev_high': row[27],
                    'elev_low': row[28],
                    'gear_id': row[29],
                    'has_heartrate': row[30],
                    'workout_type': row[31],
                    'max_speed': row[32],
                    'trophies': trophies_parsed,
                    'ai_responses': ai_parsed,
                    'weather_temp_min': row[35] if len(row) > 35 else None,
                    'weather_temp_max': row[36] if len(row) > 36 else None,
                    'weather_temp_avg': row[37] if len(row) > 37 else None,
                    'weather_condition': row[38] if len(row) > 38 else None,
                    'weather_condition_icon': row[39] if len(row) > 39 else None,
                    'weather_wind_deg': row[40] if len(row) > 40 else None,
                    'weather_wind_speed': row[41] if len(row) > 41 else None,
                    'weather_precipitation': row[42] if len(row) > 42 else None,
                    'weather_wind_gust_max': row[43] if len(row) > 43 else None
                }
                activities.append(activity)
            return activities

    def get_activities_by_ids(self, activity_ids: List[str]) -> List[Dict[str, Any]]:
        """Get a list of activities by their internal IDs."""
        if not activity_ids:
            return []

        self._ensure_connected()
        int_ids = [int(aid) for aid in activity_ids]
        placeholders = ', '.join(['?'] * len(int_ids))

        with self.conn.cursor() as cur:
            cur.execute(f"""
                SELECT 
                    "id",
                    "profile_id",
                    "garmin_activity_id",
                    "strava_activity_id",
                    "garmin_sync_state",
                    CAST("name" AS VARCHAR(500)) as "name",
                    "description",
                    "sport" as type,
                    "commute",
                    "visibility",
                    "distance",
                    "moving_time",
                    "total_elevation_gain",
                    "start_date",
                    "average_speed",
                    "average_heartrate",
                    "average_cadence",
                    "average_watts",
                    "max_watts",
                    "weighted_average_watts",
                    "device_watts",
                    "calories",
                    "kilojoules",
                    "achievement_count",
                    "pr_count",
                    "suffer_score",
                    "average_temp",
                    "elev_high",
                    "elev_low",
                    "gear_id",
                    "has_heartrate",
                    "workout_type",
                    "trophies"
                FROM "activities" 
                WHERE "id" IN ({placeholders})
                ORDER BY "start_date" DESC
            """, int_ids)

            activities = []
            for row in cur.fetchall():
                desc_val = row[6].read() if hasattr(row[6], "read") else row[6]
                trophies_parsed = None
                if len(row) > 32 and row[32]:
                    try:
                        trophies_parsed = json.loads(row[32]) if isinstance(row[32], str) else row[32]
                    except Exception:
                        trophies_parsed = None
                activity = {
                    'id': row[0],
                    'profile_id': row[1],
                    'garmin_activity_id': row[2],
                    'strava_activity_id': row[3],
                    'garmin_sync_state': row[4],
                    'name': row[5],
                    'description': desc_val,
                    'type': row[7],
                    'commute': bool(row[8]) if row[8] is not None else False,
                    'visibility': row[9],
                    'distance': row[10],
                    'moving_time': row[11],
                    'total_elevation_gain': row[12],
                    'start_date': row[13].isoformat() if isinstance(row[13], datetime) else row[13],
                    'average_speed': row[14],
                    'average_heartrate': row[15],
                    'average_cadence': row[16],
                    'average_watts': row[17],
                    'max_watts': row[18],
                    'weighted_average_watts': row[19],
                    'device_watts': row[20],
                    'calories': row[21],
                    'kilojoules': row[22],
                    'achievement_count': row[23],
                    'pr_count': row[24],
                    'suffer_score': row[25],
                    'average_temp': row[26],
                    'elev_high': row[27],
                    'elev_low': row[28],
                    'gear_id': row[29],
                    'has_heartrate': row[30],
                    'workout_type': row[31],
                    'trophies': trophies_parsed
                }
                activities.append(activity)
            return activities

    def get_activity_detail(self, activity_id: int | str) -> Optional[Dict[str, Any]]:
        """Get comprehensive activity details for a single internal activity ID (Firebird)."""
        if not activity_id:
            return None

        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute("""
                SELECT 
                    "id",
                    "profile_id",
                    "garmin_activity_id",
                    "strava_activity_id",
                    "garmin_sync_state",
                    CAST("name" AS VARCHAR(500)) as "name",
                    "description",
                    "sport" as type,
                    "commute",
                    "visibility",
                    "distance",
                    "moving_time",
                    "elapsed_time",
                    "total_elevation_gain",
                    "start_date",
                    "average_speed",
                    "max_speed",
                    "average_heartrate",
                    "max_heartrate",
                    "average_cadence",
                    "average_watts",
                    "max_watts",
                    "weighted_average_watts",
                    "device_watts",
                    "calories",
                    "kilojoules",
                    "achievement_count",
                    "pr_count",
                    "suffer_score",
                    "average_temp",
                    "elev_high",
                    "elev_low",
                    "gear_id",
                    "has_heartrate",
                    "workout_type",
                    "trophies",
                    "ai_responses",
                    "weather_temp_min",
                    "weather_temp_max",
                    "weather_temp_avg",
                    "weather_condition",
                    "weather_condition_icon",
                    "weather_wind_deg",
                    "weather_wind_speed",
                    "weather_wind_gust_max",
                    "weather_precipitation"
                FROM "activities"
                WHERE "id" = ?
            """, (int(activity_id),))
            row = cur.fetchone()

        if not row:
            return None

        desc_val = row[6].read() if hasattr(row[6], "read") else row[6]

        trophies_parsed = None
        if row[35]:
            try:
                trophies_parsed = json.loads(row[35]) if isinstance(row[35], str) else row[35]
            except Exception:
                trophies_parsed = None

        ai_parsed = None
        if row[36]:
            try:
                val = row[36].read() if hasattr(row[36], 'read') else row[36]
                ai_parsed = json.loads(val) if isinstance(val, str) else val
            except Exception:
                ai_parsed = None

        return {
            'id': row[0],
            'profile_id': row[1],
            'garmin_activity_id': row[2],
            'strava_activity_id': row[3],
            'garmin_sync_state': row[4],
            'name': row[5],
            'description': desc_val,
            'type': row[7],
            'commute': bool(row[8]) if row[8] is not None else False,
            'visibility': row[9],
            'distance': row[10],
            'moving_time': row[11],
            'elapsed_time': row[12],
            'total_elevation_gain': row[13],
            'start_date': row[14].isoformat() if isinstance(row[14], datetime) else row[14],
            'average_speed': row[15],
            'max_speed': row[16],
            'average_heartrate': row[17],
            'max_heartrate': row[18],
            'average_cadence': row[19],
            'average_watts': row[20],
            'max_watts': row[21],
            'weighted_average_watts': row[22],
            'device_watts': row[23],
            'calories': row[24],
            'kilojoules': row[25],
            'achievement_count': row[26],
            'pr_count': row[27],
            'suffer_score': row[28],
            'average_temp': row[29],
            'elev_high': row[30],
            'elev_low': row[31],
            'gear_id': row[32],
            'has_heartrate': row[33],
            'workout_type': row[34],
            'trophies': trophies_parsed,
            'ai_responses': ai_parsed,
            'weather_temp_min': row[37],
            'weather_temp_max': row[38],
            'weather_temp_avg': row[39],
            'weather_condition': row[40],
            'weather_condition_icon': row[41],
            'weather_wind_deg': row[42],
            'weather_wind_speed': row[43],
            'weather_wind_gust_max': row[44],
            'weather_precipitation': row[45],
        }

    def get_activities_totals(self, types=None, start_date=None, end_date=None) -> Dict[str, float]:
        """Get totals for distance, elevation, and moving_time for the filtered activities."""
        self._ensure_connected()
        where_conditions = []
        params = []

        if types:
            placeholders = ', '.join(['?'] * len(types))
            where_conditions.append(f'"sport" IN ({placeholders})')
            params.extend(types)

        if start_date:
            where_conditions.append('"start_date" >= ?')
            if isinstance(start_date, str):
                start_date = datetime.fromisoformat(start_date)
            params.append(start_date)

        if end_date:
            where_conditions.append('"start_date" <= ?')
            if isinstance(end_date, str):
                if len(end_date) == 10:
                    end_date = datetime.strptime(end_date, "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999999)
                else:
                    end_date = datetime.fromisoformat(end_date)
            params.append(end_date)

        where_clause = ""
        if where_conditions:
            where_clause = "WHERE " + " AND ".join(where_conditions)

        query = f"""
            SELECT COALESCE(SUM("distance"), 0) as total_distance,
                COALESCE(SUM("total_elevation_gain"), 0) as total_elevation,
                COALESCE(SUM("moving_time"), 0) as total_moving_time
            FROM "activities"
            {where_clause}
        """

        with self.conn.cursor() as cur:
            cur.execute(query, tuple(params))
            result = cur.fetchone()
            return {
                'total_distance': result[0] if result else 0,
                'total_elevation': result[1] if result else 0,
                'total_moving_time': result[2] if result else 0
            }

    def count_activities(self, types=None, start_date=None, end_date=None):
        """Get total count of activities, optionally filtered by sport type and date range."""
        self._ensure_connected()
        where_conditions = []
        params = []
        if types:
            placeholders = ', '.join(['?'] * len(types))
            where_conditions.append(f'"sport" IN ({placeholders})')
            params.extend(types)

        if start_date:
            where_conditions.append('"start_date" >= ?')
            if isinstance(start_date, str):
                start_date = datetime.fromisoformat(start_date)
            params.append(start_date)

        if end_date:
            where_conditions.append('"start_date" <= ?')
            if isinstance(end_date, str):
                if len(end_date) == 10:
                    end_date = datetime.strptime(end_date, "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999999)
                else:
                    end_date = datetime.fromisoformat(end_date)
            params.append(end_date)

        where_clause = ""
        if where_conditions:
            where_clause = "WHERE " + " AND ".join(where_conditions)

        with self.conn.cursor() as cur:
            cur.execute(f'SELECT COUNT(*) FROM "activities" {where_clause}', tuple(params))
            result = cur.fetchone()
            return result[0] if result else 0

    def write_activity(self, activity: dict) -> int:
        """Insert or update an activity in Firebird and return its internal ``activities.id``."""
        self._ensure_connected()
        fields = prepare_activity_fields(activity, bool_as_int=True)
        internal_id = fields["internal_id"]
        profile_id = fields["profile_id"]
        garmin_id = fields["garmin_activity_id"]
        strava_id = fields["strava_activity_id"]
        validated_start = self._validate_timestamp(fields["start_date"])

        with self.conn.cursor() as cur:
            if internal_id is None and garmin_id is not None:
                cur.execute(
                    'SELECT FIRST 1 "id" FROM "activities" WHERE "profile_id" = ? AND "garmin_activity_id" = ?',
                    (profile_id, garmin_id),
                )
                found = cur.fetchone()
                if found:
                    internal_id = int(found[0])
            if internal_id is None and strava_id is not None:
                cur.execute(
                    'SELECT FIRST 1 "id" FROM "activities" WHERE "profile_id" = ? AND "strava_activity_id" = ?',
                    (profile_id, strava_id),
                )
                found = cur.fetchone()
                if found:
                    internal_id = int(found[0])

            params = (
                profile_id, garmin_id, strava_id, fields["garmin_sync_state"],
                validated_start, fields["name"], fields["description"],
                fields["sport"], fields["commute"], fields["visibility"],
                fields["distance"], fields["moving_time"], fields["elapsed_time"],
                fields["total_elevation_gain"], fields["average_speed"], fields["max_speed"],
                fields["average_heartrate"], fields["max_heartrate"], fields["average_cadence"],
                fields["average_watts"], fields["max_watts"], fields["achievement_count"],
                fields["average_temp"], fields["calories"], fields["device_watts"],
                fields["elev_high"], fields["elev_low"], fields["gear_id"],
                fields["has_heartrate"], fields["kilojoules"], fields["pr_count"],
                fields["suffer_score"], fields["weighted_average_watts"], fields["workout_type"],
                fields["trophies"], fields["ai_responses"],
            )

            if internal_id is not None:
                cur.execute("""
                    UPDATE "activities" SET
                        "profile_id" = ?,
                        "garmin_activity_id" = COALESCE(?, "garmin_activity_id"),
                        "strava_activity_id" = COALESCE(?, "strava_activity_id"),
                        "garmin_sync_state" = COALESCE(?, "garmin_sync_state"),
                        "start_date" = ?,
                        "name" = ?,
                        "description" = COALESCE(?, "description"),
                        "sport" = ?,
                        "commute" = COALESCE(?, "commute"),
                        "visibility" = COALESCE(?, "visibility"),
                        "distance" = ?,
                        "moving_time" = ?,
                        "elapsed_time" = ?,
                        "total_elevation_gain" = ?,
                        "average_speed" = ?,
                        "max_speed" = ?,
                        "average_heartrate" = ?,
                        "max_heartrate" = ?,
                        "average_cadence" = ?,
                        "average_watts" = ?,
                        "max_watts" = ?,
                        "achievement_count" = ?,
                        "average_temp" = ?,
                        "calories" = ?,
                        "device_watts" = ?,
                        "elev_high" = ?,
                        "elev_low" = ?,
                        "gear_id" = ?,
                        "has_heartrate" = ?,
                        "kilojoules" = ?,
                        "pr_count" = ?,
                        "suffer_score" = COALESCE(?, "suffer_score"),
                        "weighted_average_watts" = ?,
                        "workout_type" = ?,
                        "trophies" = COALESCE(?, "trophies"),
                        "ai_responses" = COALESCE(?, "ai_responses")
                    WHERE "id" = ?
                """, (*params, internal_id))
            else:
                cur.execute("""
                    INSERT INTO "activities" (
                        "profile_id", "garmin_activity_id", "strava_activity_id", "garmin_sync_state",
                        "start_date", "name", "description", "sport", "commute", "visibility",
                        "distance", "moving_time", "elapsed_time", "total_elevation_gain",
                        "average_speed", "max_speed", "average_heartrate", "max_heartrate",
                        "average_cadence", "average_watts", "max_watts", "achievement_count",
                        "average_temp", "calories", "device_watts", "elev_high", "elev_low",
                        "gear_id", "has_heartrate", "kilojoules", "pr_count", "suffer_score",
                        "weighted_average_watts", "workout_type", "trophies", "ai_responses"
                    )
                    VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?
                    )
                    RETURNING "id"
                """, params)
                inserted = cur.fetchone()
                internal_id = int(inserted[0]) if inserted else 0
            self.conn.commit()
            return int(internal_id)

    def update_activity_trophies(self, activity_id: Any, trophies: Any):
        """Update placement achievements (trophies ranks 1-10) for an activity."""
        self._ensure_connected()
        val = json.dumps(trophies) if isinstance(trophies, dict) else (trophies or None)
        with self.conn.cursor() as cur:
            cur.execute('UPDATE "activities" SET "trophies" = ? WHERE "id" = ?', (val, int(activity_id)))
        self.conn.commit()

    def update_activity_weather_summary(self, activity_id: Any, summary: Dict[str, Any]):
        """Update precomputed weather summary columns for an activity."""
        self._ensure_connected()
        if not summary:
            return
        with self.conn.cursor() as cur:
            cur.execute(
                """
                UPDATE "activities" SET
                    "weather_temp_min" = ?,
                    "weather_temp_max" = ?,
                    "weather_temp_avg" = ?,
                    "weather_condition" = ?,
                    "weather_condition_icon" = ?,
                    "weather_wind_deg" = ?,
                    "weather_wind_speed" = ?,
                    "weather_wind_gust_max" = ?,
                    "weather_precipitation" = ?
                WHERE "id" = ?
                """,
                (
                    summary.get("weather_temp_min"),
                    summary.get("weather_temp_max"),
                    summary.get("weather_temp_avg"),
                    summary.get("weather_condition"),
                    summary.get("weather_condition_icon"),
                    summary.get("weather_wind_deg"),
                    summary.get("weather_wind_speed"),
                    summary.get("weather_wind_gust_max"),
                    summary.get("weather_precipitation"),
                    int(activity_id),
                ),
            )
        self.conn.commit()

    def update_activity_ai_responses(self, activity_id: Any, ai_responses: Any):
        """Update cached AI generated variable responses for an activity."""
        self._ensure_connected()
        val = json.dumps(ai_responses) if isinstance(ai_responses, dict) else (ai_responses or None)
        with self.conn.cursor() as cur:
            cur.execute('UPDATE "activities" SET "ai_responses" = ? WHERE "id" = ?', (val, int(activity_id)))
        self.conn.commit()

    def get_activity_ai_responses(self, activity_id: Any) -> Optional[Dict[str, Any]]:
        """Get cached AI responses for an activity."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute('SELECT "ai_responses" FROM "activities" WHERE "id" = ?', (int(activity_id),))
            row = cur.fetchone()
            if row and row[0]:
                raw = row[0]
                val = raw.read() if hasattr(raw, 'read') else raw
                if isinstance(val, dict):
                    return val
                try:
                    return json.loads(val)
                except Exception:
                    return None
            return None

    def purge_activities_ai_responses(self, activity_ids: List[Any]):
        """Clear cached AI generated variable responses for specified activities."""
        if not activity_ids:
            return
        self._ensure_connected()
        placeholders = ', '.join(['?'] * len(activity_ids))
        with self.conn.cursor() as cur:
            cur.execute(f'UPDATE "activities" SET "ai_responses" = NULL WHERE "id" IN ({placeholders})', [int(aid) for aid in activity_ids])
        self.conn.commit()

    def purge_strava_agent_ai_responses(self, agent_name: str) -> int:
        self._ensure_connected()
        tokens = {f"agent-ai-{agent_name}"}
        affected = 0
        with self.conn.cursor() as cur:
            cur.execute('SELECT "id", "ai_responses" FROM "activities" WHERE "ai_responses" IS NOT NULL')
            for activity_id, raw in cur.fetchall():
                try:
                    value = raw.read() if hasattr(raw, "read") else raw
                    responses = value if isinstance(value, dict) else json.loads(value)
                except (TypeError, ValueError):
                    continue
                if isinstance(responses, dict) and tokens.intersection(responses):
                    for token in tokens:
                        responses.pop(token, None)
                    cur.execute(
                        'UPDATE "activities" SET "ai_responses" = ? WHERE "id" = ?',
                        (json.dumps(responses) if responses else None, activity_id),
                    )
                    affected += 1
        self.conn.commit()
        return affected

    def get_activities_needing_trophies(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Get activities with achievements that have not yet had their trophies breakdown extracted."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute("""
                SELECT FIRST ? "id", "strava_activity_id", "name", "sport", "start_date", "achievement_count", "pr_count", "trophies"
                FROM "activities"
                WHERE "strava_activity_id" IS NOT NULL
                  AND "achievement_count" > 0
                  AND ("trophies" IS NULL)
                ORDER BY "start_date" DESC
            """, (limit,))
            cols = [d[0].lower() for d in cur.description]
            activities = []
            for row in cur.fetchall():
                act = dict(zip(cols, row))
                if isinstance(act.get('start_date'), datetime):
                    act['start_date'] = act['start_date'].isoformat()
                activities.append(act)
            return activities

    def write_activity_streams(self, activity: dict, streams: dict, internal_activity_id: Optional[int] = None):
        """Write activity streams to Firebird."""
        self._ensure_connected()
        activity_id = int(internal_activity_id or activity.get("internal_id") or activity["id"])
        profile_id = int(activity.get("profile_id") or 1)
        raw_rows = prepare_stream_rows(activity, streams, activity_id, profile_id, bool_as_int=True)
        rows = [(self._validate_timestamp(r[0]), *r[1:]) for r in raw_rows]
        with self.conn.cursor() as cur:
            cur.execute('DELETE FROM "streams" WHERE "activity_id" = ?', (activity_id,))
            if rows:
                cur.executemany(
                    'INSERT INTO "streams" ("ts", "activity_id", "sport", "profile_id", "lat", "lng", "altitude", "heartrate", "cadence", "speed", "distance", "watts", "temp", "grade_smooth", "moving") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    rows
                )
            self.conn.commit()

    def delete_activity(self, activity_id: str):
        """Delete an activity and its streams from Firebird."""
        self._ensure_connected()
        aid = int(activity_id)
        with self.conn.cursor() as cur:
            cur.execute('DELETE FROM "activities" WHERE "id" = ?', (aid,))
            logger.info(f"Deleted activity {aid} and its streams.")
            self.conn.commit()

    def delete_activities(self, activity_ids: List[str]):
        """Delete multiple activities and their streams from Firebird."""
        if not activity_ids:
            return
        self._ensure_connected()
        with self.conn.cursor() as cur:
            placeholders = ','.join(['?'] * len(activity_ids))
            cur.execute(f'DELETE FROM "activities" WHERE "id" IN ({placeholders})',
                        [int(aid) for aid in activity_ids])
            self.conn.commit()

    # -----------------------------------------------------------------
    # Chunked IN-clause helpers
    # -----------------------------------------------------------------
    # Firebird's Global Temporary Tables (GTT) have zero persistent
    # statistics — RDB$RECORD_COUNT is always 0.  The cost-based
    # optimizer therefore treats a GTT JOIN as if the driving table is
    # empty, and falls back to scanning the entire streams index (7 M+
    # rows) while probing the GTT per row.  This is catastrophically
    # slow for the watts / GPS queries.
    #
    # Replacing the GTT JOIN with a plain ``IN (?, ?, …)`` clause gives
    # the optimizer explicit cardinality information.  It can then do
    # targeted index range scans on ``idx_streams_activity_ts_watts``
    # per activity_id — the same plan MySQL uses with its pure-Python
    # driver, which is proven fast.
    #
    # _IN_CHUNK_SIZE caps the number of parameters per query to stay
    # well within Firebird's protocol limits (~1 500 params) while
    # keeping the number of round-trips minimal.
    # -----------------------------------------------------------------
    _IN_CHUNK_SIZE: int = 500

    def get_streams_for_activities(self, activity_ids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
        """Get GPS streams (lat, lng) for a list of activity IDs."""
        if not activity_ids:
            return {}

        self._ensure_connected()
        result: Dict[str, List[Dict[str, Any]]] = {}
        int_ids = [int(aid) for aid in activity_ids]

        with self.conn.cursor() as cur:
            cur.prefetch = 10000
            for i in range(0, len(int_ids), self._IN_CHUNK_SIZE):
                chunk = int_ids[i:i + self._IN_CHUNK_SIZE]
                placeholders = ', '.join(['?'] * len(chunk))
                cur.execute(f"""
                    SELECT "activity_id", "lat", "lng"
                    FROM "streams"
                    WHERE "activity_id" IN ({placeholders})
                      AND "lat" IS NOT NULL
                      AND "lng" IS NOT NULL
                    ORDER BY "activity_id", "ts"
                """, chunk)

                for row in cur:
                    aid = str(row[0])
                    if aid not in result:
                        result[aid] = []
                    result[aid].append({
                        'lat': float(row[1]),
                        'lng': float(row[2])
                    })

        return result

    def get_streams_coords_for_activities(self, activity_ids: List[str]) -> Dict[str, List[List[float]]]:
        """Get GPS coordinate arrays for a list of activity IDs as compact [lat, lng] pairs."""
        if not activity_ids:
            return {}

        self._ensure_connected()
        result: Dict[str, List[List[float]]] = {}
        int_ids = [int(aid) for aid in activity_ids]

        with self.conn.cursor() as cur:
            cur.prefetch = 10000
            for i in range(0, len(int_ids), self._IN_CHUNK_SIZE):
                chunk = int_ids[i:i + self._IN_CHUNK_SIZE]
                placeholders = ', '.join(['?'] * len(chunk))
                cur.execute(f"""
                    SELECT "activity_id", "lat", "lng"
                    FROM "streams"
                    WHERE "activity_id" IN ({placeholders})
                      AND "lat" IS NOT NULL
                      AND "lng" IS NOT NULL
                    ORDER BY "activity_id", "ts"
                """, chunk)

                current_aid = None
                current_coords = None
                for row in cur:
                    aid = row[0]
                    if aid != current_aid:
                        current_aid = aid
                        current_coords = []
                        result[str(aid)] = current_coords
                    current_coords.append([row[1], row[2]])

        return result

    def get_streams_bounds_for_activities(self, activity_ids: List[str]) -> Optional[Tuple[float, float, float, float]]:
        """Get GPS bounding box for a list of activity IDs via SQL aggregation."""
        if not activity_ids:
            return None

        self._ensure_connected()
        int_ids = [int(aid) for aid in activity_ids]
        min_lat = min_lng = float('inf')
        max_lat = max_lng = float('-inf')
        found = False

        with self.conn.cursor() as cur:
            for i in range(0, len(int_ids), self._IN_CHUNK_SIZE):
                chunk = int_ids[i:i + self._IN_CHUNK_SIZE]
                placeholders = ', '.join(['?'] * len(chunk))
                cur.execute(f"""
                    SELECT MIN("lat"), MIN("lng"), MAX("lat"), MAX("lng")
                    FROM "streams"
                    WHERE "activity_id" IN ({placeholders})
                      AND "lat" IS NOT NULL
                      AND "lng" IS NOT NULL
                """, chunk)
                row = cur.fetchone()
                if row and row[0] is not None:
                    found = True
                    min_lat = min(min_lat, float(row[0]))
                    min_lng = min(min_lng, float(row[1]))
                    max_lat = max(max_lat, float(row[2]))
                    max_lng = max(max_lng, float(row[3]))

        return (min_lat, min_lng, max_lat, max_lng) if found else None

    def get_activity_name(self, activity_id: str) -> Optional[str]:
        """Get the name of an activity by its internal ID."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute('SELECT CAST("name" AS VARCHAR(500)) FROM "activities" WHERE "id" = ?', (int(activity_id),))
            row = cur.fetchone()
            return row[0] if row else None

    def get_activity_average_cadence(self, activity_id: str) -> Optional[float]:
        """Compute average cadence (rpm) for an activity from streams (Firebird)."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute('SELECT AVG("cadence") FROM "streams" WHERE "activity_id" = ? AND "cadence" IS NOT NULL', (int(activity_id),))
            row = cur.fetchone()
            return float(row[0]) if row and row[0] is not None else None

    def get_elevation_streams_for_activity(
        self, activity_id: str
    ) -> tuple[list[float], list[float]]:
        """Return (distance_m, altitude_m) arrays for *activity_id* (Firebird)."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT "distance", "altitude" FROM "streams"
                WHERE "activity_id" = ?
                  AND "distance" IS NOT NULL
                  AND "altitude" IS NOT NULL
                ORDER BY "ts"
                """,
                (int(activity_id),),
            )
            rows = cur.fetchall()
        if not rows:
            return [], []
        distance = [float(r[0]) for r in rows]
        altitude = [float(r[1]) for r in rows]
        return distance, altitude

    def log_sync(self, added: int, removed: int, trigger: str, success: bool, action: str, user: str):
        """Log the result of a sync operation."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute(
                'INSERT INTO "logs" ("added", "removed", "trigger_source", "success", "action", "user") VALUES (?, ?, ?, ?, ?, ?)',
                (added, removed, trigger, 1 if success else 0, action, user)
            )
            self.conn.commit()

    def get_logs(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Get the latest sync logs."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute(f"""
                SELECT FIRST {limit}
                    "created_at", "added", "removed", "trigger_source", "success", "action", "user"
                FROM "logs"
                ORDER BY "created_at" DESC
            """)

            logs = []
            for row in cur.fetchall():
                log = {
                    'timestamp': row[0].isoformat() if isinstance(row[0], datetime) else row[0],
                    'added': row[1],
                    'removed': row[2],
                    'trigger_source': row[3],
                    'success': bool(row[4]),
                    'action': row[5],
                    'user': row[6]
                }
                logs.append(log)
            return logs


    def get_watts_streams_for_activities(self, activity_ids: List[str]) -> Dict[str, List[float]]:
        """Get watts time-series for a list of activity IDs.

        Uses chunked ``IN (?, …)`` clauses instead of a GTT JOIN so that
        Firebird's optimizer has explicit cardinality information and can
        do targeted index range scans on ``idx_streams_activity_ts_watts``
        per activity_id.
        """
        if not activity_ids:
            return {}

        self._ensure_connected()
        result: Dict[str, List[float]] = {}
        int_ids = [int(aid) for aid in activity_ids]

        with self.conn.cursor() as cur:
            cur.prefetch = 10000
            for i in range(0, len(int_ids), self._IN_CHUNK_SIZE):
                chunk = int_ids[i:i + self._IN_CHUNK_SIZE]
                placeholders = ', '.join(['?'] * len(chunk))
                cur.execute(f"""
                    SELECT "activity_id", "watts"
                    FROM "streams"
                    WHERE "activity_id" IN ({placeholders})
                      AND "watts" IS NOT NULL
                    ORDER BY "activity_id", "ts"
                """, chunk)

                for row in cur:
                    aid = str(row[0])
                    if aid not in result:
                        result[aid] = []
                    result[aid].append(float(row[1]))

        return result

    def get_best_power_per_activity(
        self,
        activity_ids: List[str],
        duration_seconds: int,
        min_total_samples: int = 0,
    ) -> Dict[str, float]:
        """Compute best rolling-average power per activity.

        Uses the **Python sliding-window** path (same as MySQL): fetches raw
        watts via ``get_watts_streams_for_activities`` and computes the O(N)
        rolling maximum in Python with ``compute_best_power_per_activity``.

        **Why not SQL window functions?**
        Firebird **materialises CTEs** into temporary tables.  The cumulative-
        SUM + LAG approach generates two intermediate result sets of ~1.8 M
        rows each, which Firebird writes to temp storage and reads back.  On a
        typical setup this takes 10–15 s — slower than the ~5 s needed to
        transfer the raw watts through the pure-Python ``firebird-driver`` and
        compute the sliding window in Python.

        The ``get_watts_streams_for_activities`` method uses chunked ``IN (?)``
        clauses with ``prefetch = 10 000`` so the data transfer is I/O-
        efficient.  Combined with the application-level cache in the web layer
        (which makes subsequent loads instant), this approach keeps Firebird
        competitive with the other backends.
        """
        from kinetiqo.db.repository import compute_best_power_per_activity
        watts_data = self.get_watts_streams_for_activities(activity_ids)
        return compute_best_power_per_activity(watts_data, duration_seconds, min_total_samples)

    def get_activity_ids_by_types(
        self,
        types: List[str],
        since_date=None,
        watts_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """Get lightweight activity records filtered by sport type."""
        if not types:
            return []

        self._ensure_connected()
        extra = ' AND "average_watts" IS NOT NULL' if watts_only else ""
        with self.conn.cursor() as cur:
            placeholders = ', '.join(['?'] * len(types))
            if since_date is not None:
                params = list(types) + [since_date]
                cur.execute(f"""
                    SELECT "id", CAST("name" AS VARCHAR(500)) AS "name", "start_date"
                    FROM "activities"
                    WHERE "sport" IN ({placeholders})
                      AND "start_date" >= ?{extra}
                    ORDER BY "start_date" DESC
                """, params)
            else:
                cur.execute(f"""
                    SELECT "id", CAST("name" AS VARCHAR(500)) AS "name", "start_date"
                    FROM "activities"
                    WHERE "sport" IN ({placeholders}){extra}
                    ORDER BY "start_date" DESC
                """, types)

            activities = []
            for row in cur.fetchall():
                activity = {
                    'id': row[0],
                    'name': row[1],
                    'start_date': row[2].isoformat() if isinstance(row[2], datetime) else row[2]
                }
                activities.append(activity)
            return activities

    def get_table_record_counts(self) -> Dict[str, int]:
        """Return a dict of table names and their record counts."""
        self._ensure_connected()
        tables = ['activities', 'streams', 'logs']
        counts = {}
        with self.conn.cursor() as cur:
            for table in tables:
                try:
                    cur.execute(f'SELECT COUNT(*) FROM "{table}"')
                    result = cur.fetchone()
                    counts[table] = result[0] if result else 0
                except Exception:
                    counts[table] = None
        return counts

    def get_activities_with_suffer_score(self, days: Optional[int] = None) -> List[Dict[str, Any]]:
        """Get all activities that have a suffer_score > 0, ordered by date."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            if days is not None:
                start_date_limit = datetime.now(timezone.utc) - timedelta(days=days)
                cur.execute("""
                    SELECT "start_date", "suffer_score"
                    FROM "activities"
                    WHERE "suffer_score" > 0 AND "start_date" >= ?
                    ORDER BY "start_date" ASC
                """, (start_date_limit,))
            else:
                cur.execute("""
                    SELECT "start_date", "suffer_score"
                    FROM "activities"
                    WHERE "suffer_score" > 0
                    ORDER BY "start_date" ASC
                """)
            
            activities = []
            for row in cur.fetchall():
                activity = {
                    'start_date': row[0].isoformat() if isinstance(row[0], datetime) else row[0],
                    'suffer_score': row[1]
                }
                activities.append(activity)
            return activities

    def get_profile(self):
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute(
                'SELECT "id", "strava_athlete_id", "garmin_user_id", "first_name", "last_name", "weight", "ftp", '
                '"update_strava_cycling_indoor", "update_strava_cycling_outdoor", '
                '"update_strava_running_indoor", "update_strava_running_outdoor", '
                '"update_strava_walking", "update_strava_swimming", "refresh_token", '
                '"gps_simplification", "strava_agents_config", "enable_weather_data", '
                '"sync_settings_json", "strava_sync_acknowledged_version", "strava_sync_acknowledged_at" '
                'FROM "profile" ORDER BY "id" ASC ROWS 1'
            )
            row = cur.fetchone()
            if not row:
                return None

            def _read_blob(val):
                return val.read() if hasattr(val, "read") else val

            strava_agents_config_val = _read_blob(row[15]) if len(row) > 15 else ""
            sync_settings_val = _read_blob(row[17]) if len(row) > 17 else None
            return {
                'id': row[0],
                'strava_athlete_id': row[1],
                'garmin_user_id': row[2],
                'first_name': row[3],
                'last_name': row[4],
                'weight': row[5],
                'ftp': row[6],
                'update_strava_cycling_indoor': row[7],
                'update_strava_cycling_outdoor': row[8],
                'update_strava_running_indoor': row[9],
                'update_strava_running_outdoor': row[10],
                'update_strava_walking': row[11],
                'update_strava_swimming': row[12],
                'refresh_token': row[13],
                'gps_simplification': row[14],
                'strava_agents_config': strava_agents_config_val or '',
                'enable_weather_data': bool(row[16]) if len(row) > 16 else False,
                'sync_settings_json': sync_settings_val,
                'strava_sync_acknowledged_version': row[18] if len(row) > 18 else None,
                'strava_sync_acknowledged_at': row[19] if len(row) > 19 else None,
            }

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
        self._ensure_connected()
        existing = self.get_profile()
        eff_id = int(profile_id) if profile_id is not None else (int(existing["id"]) if existing and existing.get("id") is not None else None)
        eff_strava_id = strava_athlete_id if strava_athlete_id is not None else (existing.get("strava_athlete_id") if existing else None)
        eff_garmin_id = garmin_user_id if garmin_user_id is not None else (existing.get("garmin_user_id") if existing else None)
        effective_ftp = ftp if ftp is not None else (existing.get('ftp') if existing else None)
        effective_gps_simplification = gps_simplification if gps_simplification is not None else (existing.get('gps_simplification') if existing else 0)
        effective_refresh_token = refresh_token if refresh_token else (existing.get('refresh_token', '') if existing else '')
        effective_strava_agents_config = strava_agents_config if strava_agents_config is not None else (existing.get('strava_agents_config', '') if existing else '')
        effective_enable_weather_data = enable_weather_data if enable_weather_data is not None else bool(existing.get('enable_weather_data', False) if existing else False)
        eff_sync_settings = sync_settings_json if sync_settings_json is not None else (existing.get('sync_settings_json') if existing else None)
        eff_ack_ver = strava_sync_acknowledged_version if strava_sync_acknowledged_version is not None else (existing.get('strava_sync_acknowledged_version') if existing else None)
        eff_ack_at = strava_sync_acknowledged_at if strava_sync_acknowledged_at is not None else (existing.get('strava_sync_acknowledged_at') if existing else None)
        with self.conn.cursor() as cur:
            if eff_id is not None:
                cur.execute(
                    'UPDATE OR INSERT INTO "profile" '
                    '("id", "strava_athlete_id", "garmin_user_id", "first_name", "last_name", "weight", "ftp", '
                    '"update_strava_cycling_indoor", "update_strava_cycling_outdoor", '
                    '"update_strava_running_indoor", "update_strava_running_outdoor", '
                    '"update_strava_walking", "update_strava_swimming", "refresh_token", '
                    '"gps_simplification", "strava_agents_config", "enable_weather_data", '
                    '"sync_settings_json", "strava_sync_acknowledged_version", "strava_sync_acknowledged_at") '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                    'MATCHING ("id")',
                    (eff_id, eff_strava_id, eff_garmin_id, first_name, last_name, weight, effective_ftp,
                     update_strava_cycling_indoor or '', update_strava_cycling_outdoor or '',
                     update_strava_running_indoor or '', update_strava_running_outdoor or '',
                     update_strava_walking or '', update_strava_swimming or '', effective_refresh_token,
                     effective_gps_simplification, effective_strava_agents_config or '',
                     int(effective_enable_weather_data), eff_sync_settings, eff_ack_ver, eff_ack_at)
                )
            else:
                cur.execute(
                    'INSERT INTO "profile" '
                    '("strava_athlete_id", "garmin_user_id", "first_name", "last_name", "weight", "ftp", '
                    '"update_strava_cycling_indoor", "update_strava_cycling_outdoor", '
                    '"update_strava_running_indoor", "update_strava_running_outdoor", '
                    '"update_strava_walking", "update_strava_swimming", "refresh_token", '
                    '"gps_simplification", "strava_agents_config", "enable_weather_data", '
                    '"sync_settings_json", "strava_sync_acknowledged_version", "strava_sync_acknowledged_at") '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                    'RETURNING "id"',
                    (eff_strava_id, eff_garmin_id, first_name, last_name, weight, effective_ftp,
                     update_strava_cycling_indoor or '', update_strava_cycling_outdoor or '',
                     update_strava_running_indoor or '', update_strava_running_outdoor or '',
                     update_strava_walking or '', update_strava_swimming or '', effective_refresh_token,
                     effective_gps_simplification, effective_strava_agents_config or '',
                     int(effective_enable_weather_data), eff_sync_settings, eff_ack_ver, eff_ack_at)
                )
                row = cur.fetchone()
                eff_id = int(row[0]) if row else 1
        self.conn.commit()
        return int(eff_id)

    def get_goals(self, profile_id: int):
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute("""
                SELECT "activity_type_id",
                       "weekly_distance_goal", "monthly_distance_goal", "yearly_distance_goal",
                       "weekly_elevation_goal", "monthly_elevation_goal", "yearly_elevation_goal"
                FROM "activity_goals"
                WHERE "profile_id" = ?
                ORDER BY "activity_type_id"
            """, (profile_id,))
            cols = [
                'activity_type_id',
                'weekly_distance_goal', 'monthly_distance_goal', 'yearly_distance_goal',
                'weekly_elevation_goal', 'monthly_elevation_goal', 'yearly_elevation_goal',
            ]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def upsert_goal(self, profile_id, activity_type_id,
                    weekly_distance_goal, monthly_distance_goal, yearly_distance_goal,
                    weekly_elevation_goal, monthly_elevation_goal, yearly_elevation_goal):
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute(
                'UPDATE OR INSERT INTO "activity_goals" '
                '("profile_id", "activity_type_id", '
                '"weekly_distance_goal", "monthly_distance_goal", "yearly_distance_goal", '
                '"weekly_elevation_goal", "monthly_elevation_goal", "yearly_elevation_goal") '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
                'MATCHING ("profile_id", "activity_type_id")',
                (profile_id, activity_type_id,
                 weekly_distance_goal, monthly_distance_goal, yearly_distance_goal,
                 weekly_elevation_goal, monthly_elevation_goal, yearly_elevation_goal)
            )
        self.conn.commit()

    def __enter__(self):
        """Enter context manager; return the repository instance."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Exit context manager and close connection."""
        self.close()

    def close(self):
        """Close Firebird connection if open; log any errors."""
        try:
            conn = getattr(self, 'conn', None)
            if conn:
                conn.close()
        except Exception as e:
            logger.warning(f"Error closing Firebird connection: {e}")

    def run_benchmarks(self, scope_days: int = 365) -> Dict[str, Any]:
        """Run performance benchmarks on database queries for the given lookback scope."""
        import time
        import gc
        self._ensure_connected()
        since_date = datetime.now(timezone.utc) - timedelta(days=scope_days)
        since_date_iso = since_date.isoformat()

        # 1. Fetch all GPS data for last scope_days days all activity types
        t0 = time.perf_counter()
        with self.conn.cursor() as cur:
            cur.execute("""
                SELECT s."activity_id", s."lat", s."lng"
                FROM "activities" a
                JOIN "streams" s ON s."activity_id" = a."id"
                WHERE a."start_date" >= ?
                  AND s."lat" IS NOT NULL
                  AND s."lng" IS NOT NULL
            """, (since_date,))
            gps_rows = cur.fetchall()
        gps_ms = (time.perf_counter() - t0) * 1000.0
        gps_count = len(gps_rows)
        del gps_rows
        gc.collect()

        # 2. Order all activities by name
        t0 = time.perf_counter()
        name_activities = self.get_activities_web(limit=None, sort_by='name', sort_order='ASC', start_date=since_date_iso)
        order_name_ms = (time.perf_counter() - t0) * 1000.0
        order_name_count = len(name_activities)

        # 3. Order all activities by distance
        t0 = time.perf_counter()
        dist_activities = self.get_activities_web(limit=None, sort_by='distance', sort_order='DESC', start_date=since_date_iso)
        order_dist_ms = (time.perf_counter() - t0) * 1000.0
        order_dist_count = len(dist_activities)

        # 4. Order all activities by elevation gained
        t0 = time.perf_counter()
        elev_activities = self.get_activities_web(limit=None, sort_by='total_elevation_gain', sort_order='DESC', start_date=since_date_iso)
        order_elev_ms = (time.perf_counter() - t0) * 1000.0
        order_elev_count = len(elev_activities)

        # 5. Paged activity grid (50 rows per page - UI default)
        t0 = time.perf_counter()
        paged_activities = self.get_activities_web(limit=50, offset=0, sort_by='start_date', sort_order='DESC', start_date=since_date_iso)
        paged_ms = (time.perf_counter() - t0) * 1000.0
        paged_count = len(paged_activities)

        # 6. Aggregate metric totals (distance, elevation, moving time)
        t0 = time.perf_counter()
        totals = self.get_activities_totals(start_date=since_date_iso)
        totals_ms = (time.perf_counter() - t0) * 1000.0

        # 7. Fitness suffer scores (CTL/ATL/TSB trend)
        t0 = time.perf_counter()
        suffer_scores = self.get_activities_with_suffer_score(days=scope_days)
        suffer_ms = (time.perf_counter() - t0) * 1000.0
        suffer_count = len(suffer_scores)

        # 8. Activity count query
        t0 = time.perf_counter()
        activity_count = self.count_activities(start_date=since_date_iso)
        count_ms = (time.perf_counter() - t0) * 1000.0

        return {
            'gps_ms': gps_ms,
            'gps_count': gps_count,
            'order_name_ms': order_name_ms,
            'order_name_count': order_name_count,
            'order_dist_ms': order_dist_ms,
            'order_dist_count': order_dist_count,
            'order_elev_ms': order_elev_ms,
            'order_elev_count': order_elev_count,
            'paged_ms': paged_ms,
            'paged_count': paged_count,
            'totals_ms': totals_ms,
            'suffer_ms': suffer_ms,
            'suffer_count': suffer_count,
            'count_ms': count_ms,
            'activity_count': activity_count,
        }

    def search_activities(
        self,
        profile_id: Optional[int] = None,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 50,
        cursor: Optional[str] = None,
        *,
        athlete_id: Optional[int] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[str], bool]:
        """Search activities with multi-metric bounds, keyword search, and keyset pagination."""
        self._ensure_connected()
        eff_pid = profile_id if profile_id is not None else athlete_id
        query, params, sort_col, _ = build_search_activities_query(
            "firebird", profile_id=eff_pid, filters=filters, limit=limit, cursor=cursor
        )
        with self.conn.cursor() as cur:
            cur.execute(query, tuple(params))
            col_names = [d[0].lower() for d in cur.description]
            raw_rows = [dict(zip(col_names, r)) for r in cur.fetchall()]
        return process_search_rows(raw_rows, limit=limit, sort_col=sort_col)

    def get_stream_coverage(self, activity_id: int) -> Dict[str, Any]:
        """Retrieve sensor presence, row counts, and timestamp coverage for an activity."""
        self._ensure_connected()
        with self.conn.cursor() as cur:
            cur.execute("""
                SELECT 
                    COUNT(*),
                    MIN("ts"),
                    MAX("ts"),
                    COUNT("watts"),
                    COUNT("heartrate"),
                    COUNT("cadence"),
                    COUNT("altitude"),
                    COUNT("lat"),
                    COUNT("speed"),
                    COUNT("temp")
                FROM "streams"
                WHERE "activity_id" = ?
            """, (activity_id,))
            row = cur.fetchone() or (0, None, None, 0, 0, 0, 0, 0, 0, 0)

        first_ts = row[1]
        last_ts = row[2]
        if isinstance(first_ts, datetime) and first_ts.tzinfo is None:
            first_ts = first_ts.replace(tzinfo=timezone.utc)
        if isinstance(last_ts, datetime) and last_ts.tzinfo is None:
            last_ts = last_ts.replace(tzinfo=timezone.utc)
        first_iso = first_ts.isoformat() if isinstance(first_ts, datetime) else str(first_ts) if first_ts else None
        last_iso = last_ts.isoformat() if isinstance(last_ts, datetime) else str(last_ts) if last_ts else None

        channels = {
            "watts": {"present": (row[3] or 0) > 0, "count": int(row[3] or 0)},
            "heartrate": {"present": (row[4] or 0) > 0, "count": int(row[4] or 0)},
            "cadence": {"present": (row[5] or 0) > 0, "count": int(row[5] or 0)},
            "altitude": {"present": (row[6] or 0) > 0, "count": int(row[6] or 0)},
            "latlng": {"present": (row[7] or 0) > 0, "count": int(row[7] or 0)},
            "speed": {"present": (row[8] or 0) > 0, "count": int(row[8] or 0)},
            "temp": {"present": (row[9] or 0) > 0, "count": int(row[9] or 0)},
        }

        return {
            "activity_id": activity_id,
            "total_points": int(row[0] or 0),
            "first_ts": first_iso,
            "last_ts": last_iso,
            "channels": channels,
        }

    def get_activity_stream_window(
        self,
        activity_id: int,
        columns: List[str],
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
        max_rows: int = 500,
    ) -> List[Dict[str, Any]]:
        """Retrieve timestamp-aligned multi-channel stream samples within a window."""
        self._ensure_connected()
        allowed = {"ts", "lat", "lng", "altitude", "heartrate", "cadence", "speed", "distance", "watts", "temp", "grade_smooth", "moving"}
        cols = [c for c in columns if c in allowed]
        if "ts" not in cols:
            cols.insert(0, "ts")
        if len(cols) == 1 and cols[0] == "ts":
            cols.extend(["watts", "heartrate", "cadence", "altitude"])

        col_str = ", ".join([f'"{c}"' for c in cols])
        where_clauses = ['"activity_id" = ?']
        params: List[Any] = [activity_id]

        if start_ts is not None:
            where_clauses.append('"ts" >= ?')
            params.append(datetime.fromtimestamp(start_ts, tz=timezone.utc))

        if end_ts is not None:
            where_clauses.append('"ts" <= ?')
            params.append(datetime.fromtimestamp(end_ts, tz=timezone.utc))

        where_sql = " AND ".join(where_clauses)
        limit = max(1, min(int(max_rows), 20000))

        query = f'SELECT FIRST {limit} {col_str} FROM "streams" WHERE {where_sql} ORDER BY "ts" ASC'
        with self.conn.cursor() as cur:
            cur.execute(query, tuple(params))
            col_names = [d[0].lower() for d in cur.description]
            raw_rows = cur.fetchall()

        result = []
        for r in raw_rows:
            d = dict(zip(col_names, r))
            if isinstance(d.get("ts"), datetime):
                dt = d["ts"]
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                d["ts"] = dt.isoformat()
            result.append(d)
        return result

    def update_statistics(self) -> Dict[str, Any]:
        """Update index selectivity statistics in Firebird via SET STATISTICS INDEX.

        This is a lightweight, non-destructive operation that recalculates
        index selectivity values for Firebird query optimizer.
        """
        self._ensure_connected()
        t0 = time.perf_counter()
        target_indexes = ["idx_activities_start_date"]
        updated = []
        with self.conn.cursor() as cur:
            for idx in target_indexes:
                try:
                    cur.execute(f"SET STATISTICS INDEX {idx};")
                    updated.append(idx)
                except Exception:
                    try:
                        cur.execute(f'SET STATISTICS INDEX "{idx}";')
                        updated.append(idx)
                    except Exception as err:
                        logger.warning(f"Could not update Firebird statistics for index {idx}: {err}")
            self.conn.commit()
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        details = ", ".join(updated) if updated else "None"
        logger.info(
            f"Firebird index statistics updated for [{details}] (non-destructive) in {elapsed_ms} ms"
        )
        return {
            "engine": "firebird",
            "success": True,
            "indexes": updated,
            "elapsed_ms": elapsed_ms,
        }

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
