"""Database schema definitions and dialect-aware SchemaManager for Kinetiqo."""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("kinetiqo")

SCHEMA_VERSION = 4

# Reusable SQL type literals to avoid duplication.
_BIGINT_NOT_NULL = "BIGINT NOT NULL"
_INTEGER_NOT_NULL = "INTEGER NOT NULL"
_DOUBLE_PRECISION = "DOUBLE PRECISION"

SCHEMA_DEFINITION: dict[str, dict[str, Any]] = {
    "schema_migrations": {
        "columns": [
            {"name": "version", "type_mysql": "VARCHAR(64) PRIMARY KEY", "type_pg": "VARCHAR(64) PRIMARY KEY",
             "type_firebird": "VARCHAR(64) PRIMARY KEY"},
            {"name": "applied_at", "type_mysql": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_firebird": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL"},
            {"name": "checksum", "type_mysql": "VARCHAR(64) NOT NULL", "type_pg": "VARCHAR(64) NOT NULL",
             "type_firebird": "VARCHAR(64) NOT NULL"},
            {"name": "status", "type_mysql": "VARCHAR(32) NOT NULL", "type_pg": "VARCHAR(32) NOT NULL",
             "type_firebird": "VARCHAR(32) NOT NULL"},
            {"name": "checkpoint_json", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
        ],
        "indexes": [],
        "engine_mysql": "ENGINE=InnoDB",
    },
    "profile": {
        "columns": [
            {"name": "id", "type_mysql": "BIGINT AUTO_INCREMENT PRIMARY KEY", "type_pg": "BIGSERIAL PRIMARY KEY",
             "type_firebird": "BIGINT PRIMARY KEY"},
            {"name": "strava_athlete_id", "type_mysql": "BIGINT", "type_pg": "BIGINT",
             "type_firebird": "BIGINT"},
            {"name": "garmin_user_id", "type_mysql": "VARCHAR(128)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(128)"},
            {"name": "first_name", "type_mysql": "VARCHAR(255)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(255)"},
            {"name": "last_name", "type_mysql": "VARCHAR(255)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(255)"},
            {"name": "weight", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "ftp", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "update_strava_cycling_indoor", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(1000)"},
            {"name": "update_strava_cycling_outdoor", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(1000)"},
            {"name": "update_strava_running_indoor", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(1000)"},
            {"name": "update_strava_running_outdoor", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(1000)"},
            {"name": "update_strava_walking", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(1000)"},
            {"name": "update_strava_swimming", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(1000)"},
            {"name": "refresh_token", "type_mysql": "VARCHAR(255)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(255)"},
            {"name": "gps_simplification", "type_mysql": "INTEGER DEFAULT 0", "type_pg": "INTEGER DEFAULT 0",
             "type_firebird": "INTEGER DEFAULT 0"},
            {"name": "strava_agents_config", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "enable_weather_data", "type_mysql": "BOOLEAN NOT NULL DEFAULT FALSE",
             "type_pg": "BOOLEAN NOT NULL DEFAULT FALSE", "type_firebird": "SMALLINT DEFAULT 0 NOT NULL"},
            {"name": "sync_settings_json", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "strava_sync_acknowledged_version", "type_mysql": "VARCHAR(32)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(32)"},
            {"name": "strava_sync_acknowledged_at", "type_mysql": "TIMESTAMP NULL",
             "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
        ],
        "indexes": [],
        "firebird_sequence": ("profile_id_seq", "profile_bi", "id"),
        "engine_mysql": "ENGINE=InnoDB",
    },
    "activities": {
        "columns": [
            {"name": "id", "type_mysql": "BIGINT AUTO_INCREMENT PRIMARY KEY", "type_pg": "BIGSERIAL PRIMARY KEY",
             "type_firebird": "BIGINT PRIMARY KEY"},
            {"name": "profile_id", "type_mysql": _BIGINT_NOT_NULL, "type_pg": _BIGINT_NOT_NULL,
             "type_firebird": _BIGINT_NOT_NULL},
            {"name": "garmin_activity_id", "type_mysql": "VARCHAR(64)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(64)"},
            {"name": "strava_activity_id", "type_mysql": "BIGINT", "type_pg": "BIGINT",
             "type_firebird": "BIGINT"},
            {"name": "garmin_sync_state", "type_mysql": "VARCHAR(32)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(32)"},
            {"name": "start_date", "type_mysql": "TIMESTAMP", "type_pg": "TIMESTAMP WITH TIME ZONE",
             "type_firebird": "TIMESTAMP"},
            {"name": "name", "type_mysql": "TEXT", "type_pg": "TEXT", "type_firebird": "VARCHAR(500)"},
            {"name": "description", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "sport", "type_mysql": "VARCHAR(255)", "type_pg": "TEXT", "type_firebird": "VARCHAR(255)"},
            {"name": "commute", "type_mysql": "BOOLEAN", "type_pg": "BOOLEAN", "type_firebird": "SMALLINT"},
            {"name": "visibility", "type_mysql": "VARCHAR(32)", "type_pg": "TEXT", "type_firebird": "VARCHAR(32)"},
            {"name": "distance", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "moving_time", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "elapsed_time", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "total_elevation_gain", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "average_speed", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "max_speed", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "average_heartrate", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "max_heartrate", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "average_cadence", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "average_watts", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "max_watts", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "achievement_count", "type_mysql": "INTEGER", "type_pg": "INTEGER",
             "type_firebird": "INTEGER"},
            {"name": "average_temp", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "calories", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "device_watts", "type_mysql": "BOOLEAN", "type_pg": "BOOLEAN",
             "type_firebird": "SMALLINT"},
            {"name": "elev_high", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "elev_low", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "gear_id", "type_mysql": "VARCHAR(255)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(255)"},
            {"name": "has_heartrate", "type_mysql": "BOOLEAN", "type_pg": "BOOLEAN",
             "type_firebird": "SMALLINT"},
            {"name": "kilojoules", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "pr_count", "type_mysql": "INTEGER", "type_pg": "INTEGER",
             "type_firebird": "INTEGER"},
            {"name": "suffer_score", "type_mysql": "INTEGER", "type_pg": "INTEGER",
             "type_firebird": "INTEGER"},
            {"name": "weighted_average_watts", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "workout_type", "type_mysql": "INTEGER", "type_pg": "INTEGER",
             "type_firebird": "INTEGER"},
            {"name": "trophies", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(255)"},
            {"name": "ai_responses", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "weather_temp_min", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "weather_temp_max", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "weather_temp_avg", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "weather_condition", "type_mysql": "VARCHAR(64)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(64)"},
            {"name": "weather_condition_icon", "type_mysql": "VARCHAR(32)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(32)"},
            {"name": "weather_wind_deg", "type_mysql": "INTEGER", "type_pg": "INTEGER",
             "type_firebird": "INTEGER"},
            {"name": "weather_wind_speed", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "weather_wind_gust_max", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "weather_precipitation", "type_mysql": "VARCHAR(64)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(64)"},
        ],
        "indexes": [
            {
                "name": "uq_activities_profile_garmin",
                "def_mysql": "CREATE UNIQUE INDEX uq_activities_profile_garmin ON activities (profile_id, garmin_activity_id)",
                "def_pg": "CREATE UNIQUE INDEX uq_activities_profile_garmin ON activities (profile_id, garmin_activity_id) WHERE garmin_activity_id IS NOT NULL",
                "def_firebird": 'CREATE INDEX uq_activities_profile_garmin ON "activities" ("profile_id", "garmin_activity_id")',
            },
            {
                "name": "uq_activities_profile_strava",
                "def_mysql": "CREATE UNIQUE INDEX uq_activities_profile_strava ON activities (profile_id, strava_activity_id)",
                "def_pg": "CREATE UNIQUE INDEX uq_activities_profile_strava ON activities (profile_id, strava_activity_id) WHERE strava_activity_id IS NOT NULL",
                "def_firebird": 'CREATE INDEX uq_activities_profile_strava ON "activities" ("profile_id", "strava_activity_id")',
            },
            {
                "name": "idx_activities_weather_wind_gust",
                "def_mysql": "CREATE INDEX idx_activities_weather_wind_gust ON activities (weather_wind_gust_max DESC)",
                "def_pg": "CREATE INDEX idx_activities_weather_wind_gust ON activities (weather_wind_gust_max DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_weather_wind_gust ON "activities" ("weather_wind_gust_max")',
            },
            {
                "name": "idx_activities_start_date",
                "def_mysql": "CREATE INDEX idx_activities_start_date ON activities (start_date DESC)",
                "def_pg": "CREATE INDEX idx_activities_start_date ON activities (start_date DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_start_date ON "activities" ("start_date")',
            },
            {
                "name": "idx_activities_sport_start_date",
                "def_mysql": "CREATE INDEX idx_activities_sport_start_date ON activities (sport, start_date DESC)",
                "def_pg": "CREATE INDEX idx_activities_sport_start_date ON activities (sport, start_date DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_sport_start_date ON "activities" ("sport", "start_date")',
            },
            {
                "name": "idx_activities_sport",
                "def_mysql": "CREATE INDEX idx_activities_sport ON activities (sport)",
                "def_pg": "CREATE INDEX idx_activities_sport ON activities (sport)",
                "def_firebird": 'CREATE INDEX idx_activities_sport ON "activities" ("sport")',
            },
            {
                "name": "idx_activities_totals_cover",
                "def_mysql": "CREATE INDEX idx_activities_totals_cover ON activities (sport, start_date, distance, total_elevation_gain, moving_time)",
                "def_pg": "CREATE INDEX idx_activities_totals_cover ON activities (sport, start_date) INCLUDE (distance, total_elevation_gain, moving_time)",
                "def_firebird": 'CREATE INDEX idx_activities_totals_cover ON "activities" ("sport", "start_date", "distance", "total_elevation_gain", "moving_time")',
            },
            {
                "name": "idx_activities_totals_date_cover",
                "def_mysql": "CREATE INDEX idx_activities_totals_date_cover ON activities (start_date, distance, total_elevation_gain, moving_time)",
                "def_pg": "CREATE INDEX idx_activities_totals_date_cover ON activities (start_date) INCLUDE (distance, total_elevation_gain, moving_time)",
                "def_firebird": 'CREATE INDEX idx_activities_totals_date_cover ON "activities" ("start_date", "distance", "total_elevation_gain", "moving_time")',
            },
            {
                "name": "idx_activities_profile_start_date",
                "def_mysql": "CREATE INDEX idx_activities_profile_start_date ON activities (profile_id, start_date DESC)",
                "def_pg": "CREATE INDEX idx_activities_profile_start_date ON activities (profile_id, start_date DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_profile_start_date ON "activities" ("profile_id", "start_date")',
            },
            {
                "name": "idx_activities_distance",
                "def_mysql": "CREATE INDEX idx_activities_distance ON activities (distance DESC)",
                "def_pg": "CREATE INDEX idx_activities_distance ON activities (distance DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_distance ON "activities" ("distance")',
            },
            {
                "name": "idx_activities_name",
                "def_mysql": "CREATE INDEX idx_activities_name ON activities (name(255))",
                "def_pg": "CREATE INDEX idx_activities_name ON activities (name)",
                "def_firebird": 'CREATE INDEX idx_activities_name ON "activities" ("name")',
            },
            {
                "name": "idx_activities_start_elev",
                "def_mysql": "CREATE INDEX idx_activities_start_elev ON activities (start_date DESC, total_elevation_gain DESC)",
                "def_pg": "CREATE INDEX idx_activities_start_elev ON activities (start_date DESC, total_elevation_gain DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_start_elev ON "activities" ("start_date", "total_elevation_gain")',
            },
            {
                "name": "idx_activities_start_dist",
                "def_mysql": "CREATE INDEX idx_activities_start_dist ON activities (start_date DESC, distance DESC)",
                "def_pg": "CREATE INDEX idx_activities_start_dist ON activities (start_date DESC, distance DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_start_dist ON "activities" ("start_date", "distance")',
            },
            {
                "name": "idx_activities_elev_start",
                "def_mysql": "CREATE INDEX idx_activities_elev_start ON activities (total_elevation_gain DESC, start_date DESC)",
                "def_pg": "CREATE INDEX idx_activities_elev_start ON activities (total_elevation_gain DESC, start_date DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_elev_start ON "activities" ("total_elevation_gain", "start_date")',
            },
            {
                "name": "idx_activities_dist_start",
                "def_mysql": "CREATE INDEX idx_activities_dist_start ON activities (distance DESC, start_date DESC)",
                "def_pg": "CREATE INDEX idx_activities_dist_start ON activities (distance DESC, start_date DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_dist_start ON "activities" ("distance", "start_date")',
            },
            {
                "name": "idx_activities_name_start",
                "def_mysql": "CREATE INDEX idx_activities_name_start ON activities (name(191), start_date DESC)",
                "def_pg": 'CREATE INDEX idx_activities_name_start ON activities (name COLLATE "C", start_date DESC)',
            },
            {
                "name": "idx_activities_speed_start",
                "def_mysql": "CREATE INDEX idx_activities_speed_start ON activities (average_speed DESC, start_date DESC)",
                "def_pg": "CREATE INDEX idx_activities_speed_start ON activities (average_speed DESC, start_date DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_speed_start ON "activities" ("average_speed", "start_date")',
            },
            {
                "name": "idx_activities_time_start",
                "def_mysql": "CREATE INDEX idx_activities_time_start ON activities (moving_time DESC, start_date DESC)",
                "def_pg": "CREATE INDEX idx_activities_time_start ON activities (moving_time DESC, start_date DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_time_start ON "activities" ("moving_time", "start_date")',
            },
            {
                "name": "idx_activities_elevation",
                "def_mysql": "CREATE INDEX idx_activities_elevation ON activities (total_elevation_gain DESC)",
                "def_pg": "CREATE INDEX idx_activities_elevation ON activities (total_elevation_gain DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_elevation ON "activities" ("total_elevation_gain")',
            },
            {
                "name": "idx_activities_moving_time",
                "def_mysql": "CREATE INDEX idx_activities_moving_time ON activities (moving_time DESC)",
                "def_pg": "CREATE INDEX idx_activities_moving_time ON activities (moving_time DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_moving_time ON "activities" ("moving_time")',
            },
            {
                "name": "idx_activities_average_speed",
                "def_mysql": "CREATE INDEX idx_activities_average_speed ON activities (average_speed DESC)",
                "def_pg": "CREATE INDEX idx_activities_average_speed ON activities (average_speed DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_average_speed ON "activities" ("average_speed")',
            },
            {
                "name": "idx_activities_avg_watts",
                "def_mysql": "CREATE INDEX idx_activities_avg_watts ON activities (average_watts DESC)",
                "def_pg": "CREATE INDEX idx_activities_avg_watts ON activities (average_watts DESC) WHERE average_watts IS NOT NULL",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_avg_watts ON "activities" ("average_watts")',
            },
            {
                "name": "idx_activities_max_watts",
                "def_mysql": "CREATE INDEX idx_activities_max_watts ON activities (max_watts DESC)",
                "def_pg": "CREATE INDEX idx_activities_max_watts ON activities (max_watts DESC) WHERE max_watts IS NOT NULL",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_max_watts ON "activities" ("max_watts")',
            },
            {
                "name": "idx_activities_avg_hr",
                "def_mysql": "CREATE INDEX idx_activities_avg_hr ON activities (average_heartrate DESC)",
                "def_pg": "CREATE INDEX idx_activities_avg_hr ON activities (average_heartrate DESC) WHERE average_heartrate IS NOT NULL",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_avg_hr ON "activities" ("average_heartrate")',
            },
            {
                "name": "idx_activities_gear",
                "def_mysql": "CREATE INDEX idx_activities_gear ON activities (gear_id)",
                "def_pg": "CREATE INDEX idx_activities_gear ON activities (gear_id) WHERE gear_id IS NOT NULL",
                "def_firebird": 'CREATE INDEX idx_activities_gear ON "activities" ("gear_id")',
            },
            {
                "name": "idx_activities_gear_start",
                "def_mysql": "CREATE INDEX idx_activities_gear_start ON activities (gear_id, start_date DESC)",
                "def_pg": "CREATE INDEX idx_activities_gear_start ON activities (gear_id, start_date DESC) WHERE gear_id IS NOT NULL",
                "def_firebird": 'CREATE DESCENDING INDEX idx_activities_gear_start ON "activities" ("gear_id", "start_date")',
            },
            {
                "name": "idx_activities_fitness_trends",
                "def_mysql": "CREATE INDEX idx_activities_fitness_trends ON activities (suffer_score, start_date)",
                "def_pg": "CREATE INDEX idx_activities_fitness_trends ON activities (start_date) INCLUDE (suffer_score) WHERE suffer_score > 0",
                "def_firebird": 'CREATE INDEX idx_activities_fitness_trends ON "activities" ("suffer_score", "start_date")',
            },
        ],
        "firebird_sequence": ("activities_id_seq", "activities_bi", "id"),
        "engine_mysql": "ENGINE=InnoDB",
    },
    "streams": {
        "columns": [
            {"name": "ts", "type_mysql": "TIMESTAMP", "type_pg": "TIMESTAMP WITH TIME ZONE",
             "type_firebird": "TIMESTAMP"},
            {"name": "activity_id", "type_mysql": "BIGINT", "type_pg": "BIGINT", "type_firebird": "BIGINT"},
            {"name": "sport", "type_mysql": "VARCHAR(255)", "type_pg": "TEXT", "type_firebird": "VARCHAR(255)"},
            {"name": "profile_id", "type_mysql": "BIGINT", "type_pg": "BIGINT", "type_firebird": "BIGINT"},
            {"name": "lat", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "lng", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "altitude", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "heartrate", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "cadence", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "speed", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "distance", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "watts", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "temp", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "grade_smooth", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "moving", "type_mysql": "BOOLEAN", "type_pg": "BOOLEAN", "type_firebird": "SMALLINT"},
        ],
        "constraints": [
            {
                "name": "fk_activity",
                "def_mysql": "CONSTRAINT fk_activity FOREIGN KEY(activity_id) REFERENCES activities(id) ON DELETE CASCADE",
                "def_pg": "CONSTRAINT fk_activity FOREIGN KEY(activity_id) REFERENCES activities(id) ON DELETE CASCADE",
                "def_firebird": 'CONSTRAINT fk_activity FOREIGN KEY("activity_id") REFERENCES "activities"("id") ON DELETE CASCADE',
            }
        ],
        "indexes": [
            {
                "name": "idx_streams_activity_id",
                "def_mysql": "CREATE INDEX idx_streams_activity_id ON streams (activity_id)",
                "def_pg": "CREATE INDEX idx_streams_activity_id ON streams (activity_id)",
                "def_firebird": 'CREATE INDEX idx_streams_activity_id ON "streams" ("activity_id")',
            },
            {
                "name": "idx_streams_activity_ts",
                "def_mysql": "CREATE INDEX idx_streams_activity_ts ON streams (activity_id, ts)",
                "def_pg": "CREATE INDEX idx_streams_activity_ts ON streams (activity_id, ts)",
                "def_firebird": 'CREATE INDEX idx_streams_activity_ts ON "streams" ("activity_id", "ts")',
            },
            {
                "name": "idx_streams_ts",
                "def_mysql": "CREATE INDEX idx_streams_ts ON streams (ts)",
                "def_pg": "CREATE INDEX idx_streams_ts ON streams (ts)",
                "def_firebird": 'CREATE INDEX idx_streams_ts ON "streams" ("ts")',
            },
            {
                "name": "idx_streams_activity_lat_lng",
                "def_mysql": "CREATE INDEX idx_streams_activity_lat_lng ON streams (activity_id, lat, lng)",
                "def_pg": "CREATE INDEX idx_streams_activity_lat_lng ON streams (activity_id) INCLUDE (lat, lng) WHERE lat IS NOT NULL AND lng IS NOT NULL",
                "def_firebird": 'CREATE INDEX idx_streams_activity_lat_lng ON "streams" ("activity_id", "lat", "lng")',
            },
            {
                "name": "idx_streams_activity_gps",
                "def_mysql": "CREATE INDEX idx_streams_activity_gps ON streams (activity_id, ts, lat, lng)",
                "def_pg": "CREATE INDEX idx_streams_activity_gps ON streams (activity_id, ts) INCLUDE (lat, lng) WHERE lat IS NOT NULL AND lng IS NOT NULL",
                "def_firebird": 'CREATE INDEX idx_streams_activity_gps ON "streams" ("activity_id", "ts", "lat", "lng")',
            },
            {
                "name": "idx_streams_sport_activity",
                "def_mysql": "CREATE INDEX idx_streams_sport_activity ON streams (sport, activity_id)",
                "def_pg": "CREATE INDEX idx_streams_sport_activity ON streams (sport, activity_id)",
                "def_firebird": 'CREATE INDEX idx_streams_sport_activity ON "streams" ("sport", "activity_id")',
            },
            {
                "name": "idx_streams_activity_watts",
                "def_mysql": "CREATE INDEX idx_streams_activity_watts ON streams (activity_id, watts)",
                "def_pg": "CREATE INDEX idx_streams_activity_watts ON streams (activity_id, watts) WHERE watts IS NOT NULL",
                "def_firebird": 'CREATE INDEX idx_streams_activity_watts ON "streams" ("activity_id", "watts")',
            },
            {
                "name": "idx_streams_activity_ts_watts",
                "def_mysql": "CREATE INDEX idx_streams_activity_ts_watts ON streams (activity_id, ts, watts)",
                "def_pg": "CREATE INDEX idx_streams_activity_ts_watts ON streams (activity_id, ts) INCLUDE (watts) WHERE watts IS NOT NULL",
                "def_firebird": 'CREATE INDEX idx_streams_activity_ts_watts ON "streams" ("activity_id", "ts", "watts")',
            },
        ],
        "engine_mysql": "ENGINE=InnoDB",
    },
    "provider_accounts": {
        "columns": [
            {"name": "id", "type_mysql": "BIGINT AUTO_INCREMENT PRIMARY KEY", "type_pg": "BIGSERIAL PRIMARY KEY",
             "type_firebird": "BIGINT PRIMARY KEY"},
            {"name": "profile_id", "type_mysql": _BIGINT_NOT_NULL, "type_pg": _BIGINT_NOT_NULL,
             "type_firebird": _BIGINT_NOT_NULL},
            {"name": "provider", "type_mysql": "VARCHAR(32) NOT NULL", "type_pg": "VARCHAR(32) NOT NULL",
             "type_firebird": "VARCHAR(32) NOT NULL"},
            {"name": "external_account_id", "type_mysql": "VARCHAR(128)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(128)"},
            {"name": "display_name", "type_mysql": "VARCHAR(255)", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(255)"},
            {"name": "status", "type_mysql": "VARCHAR(32) NOT NULL DEFAULT 'active'",
             "type_pg": "VARCHAR(32) NOT NULL DEFAULT 'active'",
             "type_firebird": "VARCHAR(32) DEFAULT 'active' NOT NULL"},
            {"name": "is_active", "type_mysql": "BOOLEAN NOT NULL DEFAULT TRUE",
             "type_pg": "BOOLEAN NOT NULL DEFAULT TRUE",
             "type_firebird": "SMALLINT DEFAULT 1 NOT NULL"},
            {"name": "personal_api_key_enc", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "personal_api_region", "type_mysql": "VARCHAR(16) DEFAULT 'com'",
             "type_pg": "VARCHAR(16) DEFAULT 'com'",
             "type_firebird": "VARCHAR(16) DEFAULT 'com'"},
            {"name": "username_enc", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "password_enc", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "oauth_tokens_enc", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "checkpoint_json", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "last_sync_at", "type_mysql": "TIMESTAMP NULL",
             "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
            {"name": "last_full_reconciliation_at", "type_mysql": "TIMESTAMP NULL",
             "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
            {"name": "next_incremental_at", "type_mysql": "TIMESTAMP NULL",
             "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
            {"name": "next_full_reconciliation_at", "type_mysql": "TIMESTAMP NULL",
             "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
            {"name": "last_error", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(1000)"},
            {"name": "created_at", "type_mysql": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_firebird": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL"},
            {"name": "updated_at", "type_mysql": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_firebird": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL"},
            {"name": "archived_at", "type_mysql": "TIMESTAMP NULL",
             "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
        ],
        "indexes": [
            {
                "name": "idx_provider_accounts_profile_provider",
                "def_mysql": "CREATE INDEX idx_provider_accounts_profile_provider ON provider_accounts (profile_id, provider, is_active)",
                "def_pg": "CREATE INDEX idx_provider_accounts_profile_provider ON provider_accounts (profile_id, provider, is_active)",
                "def_firebird": 'CREATE INDEX idx_provider_accounts_profile_provider ON "provider_accounts" ("profile_id", "provider", "is_active")',
            },
        ],
        "firebird_sequence": ("provider_accounts_id_seq", "provider_accounts_bi", "id"),
        "engine_mysql": "ENGINE=InnoDB",
    },
    "provider_activity_associations": {
        "columns": [
            {"name": "id", "type_mysql": "BIGINT AUTO_INCREMENT PRIMARY KEY", "type_pg": "BIGSERIAL PRIMARY KEY",
             "type_firebird": "BIGINT PRIMARY KEY"},
            {"name": "profile_id", "type_mysql": _BIGINT_NOT_NULL, "type_pg": _BIGINT_NOT_NULL,
             "type_firebird": _BIGINT_NOT_NULL},
            {"name": "provider_account_id", "type_mysql": _BIGINT_NOT_NULL, "type_pg": _BIGINT_NOT_NULL,
             "type_firebird": _BIGINT_NOT_NULL},
            {"name": "provider", "type_mysql": "VARCHAR(32) NOT NULL", "type_pg": "VARCHAR(32) NOT NULL",
             "type_firebird": "VARCHAR(32) NOT NULL"},
            {"name": "external_activity_id", "type_mysql": "VARCHAR(128) NOT NULL", "type_pg": "TEXT NOT NULL",
             "type_firebird": "VARCHAR(128) NOT NULL"},
            {"name": "activity_id", "type_mysql": "BIGINT", "type_pg": "BIGINT",
             "type_firebird": "BIGINT"},
            {"name": "sync_status", "type_mysql": "VARCHAR(32) NOT NULL DEFAULT 'linked'",
             "type_pg": "VARCHAR(32) NOT NULL DEFAULT 'linked'",
             "type_firebird": "VARCHAR(32) DEFAULT 'linked' NOT NULL"},
            {"name": "retry_count", "type_mysql": "INTEGER NOT NULL DEFAULT 0",
             "type_pg": "INTEGER NOT NULL DEFAULT 0",
             "type_firebird": "INTEGER DEFAULT 0 NOT NULL"},
            {"name": "last_error", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(1000)"},
            {"name": "created_at", "type_mysql": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_firebird": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL"},
            {"name": "updated_at", "type_mysql": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_firebird": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL"},
        ],
        "constraints": [
            {
                "name": "uq_paa_account_ext",
                "def_mysql": "CONSTRAINT uq_paa_account_ext UNIQUE (provider_account_id, external_activity_id)",
                "def_pg": "CONSTRAINT uq_paa_account_ext UNIQUE (provider_account_id, external_activity_id)",
                "def_firebird": 'CONSTRAINT uq_paa_account_ext UNIQUE ("provider_account_id", "external_activity_id")',
            }
        ],
        "indexes": [
            {
                "name": "idx_paa_activity_id",
                "def_mysql": "CREATE INDEX idx_paa_activity_id ON provider_activity_associations (activity_id)",
                "def_pg": "CREATE INDEX idx_paa_activity_id ON provider_activity_associations (activity_id)",
                "def_firebird": 'CREATE INDEX idx_paa_activity_id ON "provider_activity_associations" ("activity_id")',
            },
            {
                "name": "idx_paa_profile_provider_ext",
                "def_mysql": "CREATE INDEX idx_paa_profile_provider_ext ON provider_activity_associations (profile_id, provider, external_activity_id)",
                "def_pg": "CREATE INDEX idx_paa_profile_provider_ext ON provider_activity_associations (profile_id, provider, external_activity_id)",
                "def_firebird": 'CREATE INDEX idx_paa_profile_provider_ext ON "provider_activity_associations" ("profile_id", "provider", "external_activity_id")',
            },
        ],
        "firebird_sequence": ("paa_id_seq", "paa_bi", "id"),
        "engine_mysql": "ENGINE=InnoDB",
    },
    "sync_match_review_queue": {
        "columns": [
            {"name": "id", "type_mysql": "BIGINT AUTO_INCREMENT PRIMARY KEY", "type_pg": "BIGSERIAL PRIMARY KEY",
             "type_firebird": "BIGINT PRIMARY KEY"},
            {"name": "profile_id", "type_mysql": _BIGINT_NOT_NULL, "type_pg": _BIGINT_NOT_NULL,
             "type_firebird": _BIGINT_NOT_NULL},
            {"name": "provider", "type_mysql": "VARCHAR(32) NOT NULL", "type_pg": "VARCHAR(32) NOT NULL",
             "type_firebird": "VARCHAR(32) NOT NULL"},
            {"name": "provider_account_id", "type_mysql": "BIGINT", "type_pg": "BIGINT",
             "type_firebird": "BIGINT"},
            {"name": "external_activity_id", "type_mysql": "VARCHAR(128) NOT NULL", "type_pg": "TEXT NOT NULL",
             "type_firebird": "VARCHAR(128) NOT NULL"},
            {"name": "candidate_activity_id", "type_mysql": "BIGINT", "type_pg": "BIGINT",
             "type_firebird": "BIGINT"},
            {"name": "conflict_type", "type_mysql": "VARCHAR(32) NOT NULL DEFAULT 'ambiguous_match'",
             "type_pg": "VARCHAR(32) NOT NULL DEFAULT 'ambiguous_match'",
             "type_firebird": "VARCHAR(32) DEFAULT 'ambiguous_match' NOT NULL"},
            {"name": "confidence_score", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION,
             "type_firebird": _DOUBLE_PRECISION},
            {"name": "incoming_summary_json", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "candidates_json", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "status", "type_mysql": "VARCHAR(32) NOT NULL DEFAULT 'pending'",
             "type_pg": "VARCHAR(32) NOT NULL DEFAULT 'pending'",
             "type_firebird": "VARCHAR(32) DEFAULT 'pending' NOT NULL"},
            {"name": "reason", "type_mysql": "TEXT", "type_pg": "TEXT",
             "type_firebird": "VARCHAR(1000)"},
            {"name": "created_at", "type_mysql": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP",
             "type_firebird": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL"},
            {"name": "resolved_at", "type_mysql": "TIMESTAMP NULL",
             "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
        ],
        "indexes": [
            {
                "name": "idx_smrq_profile_status",
                "def_mysql": "CREATE INDEX idx_smrq_profile_status ON sync_match_review_queue (profile_id, status, created_at DESC)",
                "def_pg": "CREATE INDEX idx_smrq_profile_status ON sync_match_review_queue (profile_id, status, created_at DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_smrq_profile_status ON "sync_match_review_queue" ("profile_id", "status", "created_at")',
            },
        ],
        "firebird_sequence": ("smrq_id_seq", "smrq_bi", "id"),
        "engine_mysql": "ENGINE=InnoDB",
    },
    "logs": {
        "columns": [
            {"name": "id", "type_mysql": "BIGINT AUTO_INCREMENT PRIMARY KEY", "type_pg": "SERIAL PRIMARY KEY",
             "type_firebird": "BIGINT PRIMARY KEY"},
            {"name": "created_at", "type_mysql": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
             "type_pg": "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP",
             "type_firebird": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"},
            {"name": "added", "type_mysql": "BIGINT", "type_pg": "BIGINT", "type_firebird": "BIGINT"},
            {"name": "removed", "type_mysql": "BIGINT", "type_pg": "BIGINT", "type_firebird": "BIGINT"},
            {"name": "trigger_source", "type_mysql": "VARCHAR(50)", "type_pg": "TEXT", "type_firebird": "VARCHAR(50)"},
            {"name": "action", "type_mysql": "VARCHAR(50)", "type_pg": "TEXT", "type_firebird": "VARCHAR(50)"},
            {"name": "user", "type_mysql": "VARCHAR(100) DEFAULT '-'", "type_pg": "TEXT DEFAULT '-'",
             "type_firebird": "VARCHAR(100) DEFAULT '-'"},
            {"name": "success", "type_mysql": "BOOLEAN", "type_pg": "BOOLEAN", "type_firebird": "SMALLINT"},
        ],
        "indexes": [
            {
                "name": "idx_logs_created_at",
                "def_mysql": "CREATE INDEX idx_logs_created_at ON logs (created_at DESC)",
                "def_pg": "CREATE INDEX idx_logs_created_at ON logs (created_at DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_logs_created_at ON "logs" ("created_at")',
            },
            {
                "name": "idx_logs_action",
                "def_mysql": "CREATE INDEX idx_logs_action ON logs (action, created_at DESC)",
                "def_pg": "CREATE INDEX idx_logs_action ON logs (action, created_at DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_logs_action ON "logs" ("action", "created_at")',
            },
            {
                "name": "idx_logs_success",
                "def_mysql": "CREATE INDEX idx_logs_success ON logs (success, created_at DESC)",
                "def_pg": "CREATE INDEX idx_logs_success ON logs (success, created_at DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_logs_success ON "logs" ("success", "created_at")',
            },
        ],
        "firebird_sequence": ("logs_id_seq", "logs_bi", "id"),
        "engine_mysql": "ENGINE=InnoDB",
    },
    "activity_goals": {
        "columns": [
            {"name": "profile_id", "type_mysql": _BIGINT_NOT_NULL, "type_pg": _BIGINT_NOT_NULL, "type_firebird": _BIGINT_NOT_NULL},
            {"name": "activity_type_id", "type_mysql": _INTEGER_NOT_NULL, "type_pg": _INTEGER_NOT_NULL, "type_firebird": _INTEGER_NOT_NULL},
            {"name": "weekly_distance_goal", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION, "type_firebird": _DOUBLE_PRECISION},
            {"name": "monthly_distance_goal", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION, "type_firebird": _DOUBLE_PRECISION},
            {"name": "yearly_distance_goal", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION, "type_firebird": _DOUBLE_PRECISION},
            {"name": "weekly_elevation_goal", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION, "type_firebird": _DOUBLE_PRECISION},
            {"name": "monthly_elevation_goal", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION, "type_firebird": _DOUBLE_PRECISION},
            {"name": "yearly_elevation_goal", "type_mysql": _DOUBLE_PRECISION, "type_pg": _DOUBLE_PRECISION, "type_firebird": _DOUBLE_PRECISION},
        ],
        "constraints": [
            {
                "name": "pk_activity_goals",
                "def_mysql": "CONSTRAINT pk_activity_goals PRIMARY KEY (profile_id, activity_type_id)",
                "def_pg": "CONSTRAINT pk_activity_goals PRIMARY KEY (profile_id, activity_type_id)",
                "def_firebird": 'CONSTRAINT pk_activity_goals PRIMARY KEY ("profile_id", "activity_type_id")',
            }
        ],
        "indexes": [],
        "engine_mysql": "ENGINE=InnoDB",
    },
    "sync_jobs": {
        "columns": [
            {"name": "job_id", "type_mysql": "VARCHAR(64) PRIMARY KEY", "type_pg": "VARCHAR(64) PRIMARY KEY", "type_firebird": "VARCHAR(64) PRIMARY KEY"},
            {"name": "sync_type", "type_mysql": "VARCHAR(32)", "type_pg": "TEXT", "type_firebird": "VARCHAR(32)"},
            {"name": "status", "type_mysql": "VARCHAR(32)", "type_pg": "TEXT", "type_firebird": "VARCHAR(32)"},
            {"name": "created_at", "type_mysql": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP", "type_pg": "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP", "type_firebird": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"},
            {"name": "started_at", "type_mysql": "TIMESTAMP NULL", "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
            {"name": "completed_at", "type_mysql": "TIMESTAMP NULL", "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
            {"name": "total_activities", "type_mysql": "INTEGER DEFAULT 0", "type_pg": "INTEGER DEFAULT 0", "type_firebird": "INTEGER DEFAULT 0"},
            {"name": "synced_activities", "type_mysql": "INTEGER DEFAULT 0", "type_pg": "INTEGER DEFAULT 0", "type_firebird": "INTEGER DEFAULT 0"},
            {"name": "error_message", "type_mysql": "TEXT", "type_pg": "TEXT", "type_firebird": "VARCHAR(1000)"},
            {"name": "owner_id", "type_mysql": "VARCHAR(255)", "type_pg": "TEXT", "type_firebird": "VARCHAR(255)"},
            {"name": "options_json", "type_mysql": "TEXT", "type_pg": "TEXT", "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "cancel_requested", "type_mysql": "BOOLEAN NOT NULL DEFAULT FALSE",
             "type_pg": "BOOLEAN NOT NULL DEFAULT FALSE", "type_firebird": "SMALLINT DEFAULT 0 NOT NULL"},
            {"name": "last_event_sequence", "type_mysql": "BIGINT NOT NULL DEFAULT 0",
             "type_pg": "BIGINT NOT NULL DEFAULT 0", "type_firebird": "BIGINT DEFAULT 0 NOT NULL"},
        ],
        "indexes": [
            {
                "name": "idx_sync_jobs_created_at",
                "def_mysql": "CREATE INDEX idx_sync_jobs_created_at ON sync_jobs (created_at DESC)",
                "def_pg": "CREATE INDEX idx_sync_jobs_created_at ON sync_jobs (created_at DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_sync_jobs_created_at ON "sync_jobs" ("created_at")',
            },
            {
                "name": "idx_sync_jobs_status",
                "def_mysql": "CREATE INDEX idx_sync_jobs_status ON sync_jobs (status)",
                "def_pg": "CREATE INDEX idx_sync_jobs_status ON sync_jobs (status)",
                "def_firebird": 'CREATE INDEX idx_sync_jobs_status ON "sync_jobs" ("status")',
            },
        ],
        "engine_mysql": "ENGINE=InnoDB",
    },
    "weather": {
        "columns": [
            {"name": "activity_id", "type_mysql": "BIGINT PRIMARY KEY", "type_pg": "BIGINT PRIMARY KEY",
             "type_firebird": "BIGINT PRIMARY KEY"},
            {"name": "weather_json", "type_mysql": "LONGTEXT NOT NULL", "type_pg": "TEXT NOT NULL",
             "type_firebird": "BLOB SUB_TYPE TEXT NOT NULL"},
            {"name": "updated_at", "type_mysql": "TIMESTAMP NOT NULL", "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL",
             "type_firebird": "TIMESTAMP NOT NULL"},
        ],
        "indexes": [],
        "engine_mysql": "ENGINE=InnoDB",
    },
    "sync_execution_lock": {
        "columns": [
            {"name": "lock_key", "type_mysql": "VARCHAR(64) PRIMARY KEY",
             "type_pg": "VARCHAR(64) PRIMARY KEY", "type_firebird": "VARCHAR(64) PRIMARY KEY"},
            {"name": "owner_token", "type_mysql": "VARCHAR(64)", "type_pg": "VARCHAR(64)",
             "type_firebird": "VARCHAR(64)"},
            {"name": "job_id", "type_mysql": "VARCHAR(64)", "type_pg": "VARCHAR(64)",
             "type_firebird": "VARCHAR(64)"},
            {"name": "lease_expires_at", "type_mysql": "TIMESTAMP NULL",
             "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
        ],
        "indexes": [],
        "engine_mysql": "ENGINE=InnoDB",
    },
    "sync_job_events": {
        "columns": [
            {"name": "job_id", "type_mysql": "VARCHAR(64) NOT NULL",
             "type_pg": "VARCHAR(64) NOT NULL", "type_firebird": "VARCHAR(64) NOT NULL"},
            {"name": "event_sequence", "type_mysql": "BIGINT NOT NULL",
             "type_pg": "BIGINT NOT NULL", "type_firebird": "BIGINT NOT NULL"},
            {"name": "event_payload", "type_mysql": "LONGTEXT NOT NULL",
             "type_pg": "TEXT NOT NULL", "type_firebird": "BLOB SUB_TYPE TEXT NOT NULL"},
            {"name": "created_at", "type_mysql": "TIMESTAMP NOT NULL",
             "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL", "type_firebird": "TIMESTAMP NOT NULL"},
        ],
        "constraints": [
            {
                "name": "pk_sync_job_events",
                "def_mysql": "CONSTRAINT pk_sync_job_events PRIMARY KEY (job_id, event_sequence)",
                "def_pg": "CONSTRAINT pk_sync_job_events PRIMARY KEY (job_id, event_sequence)",
                "def_firebird": 'CONSTRAINT pk_sync_job_events PRIMARY KEY ("job_id", "event_sequence")',
            },
            {
                "name": "fk_sync_job_events_job",
                "def_mysql": "CONSTRAINT fk_sync_job_events_job FOREIGN KEY(job_id) REFERENCES sync_jobs(job_id) ON DELETE CASCADE",
                "def_pg": "CONSTRAINT fk_sync_job_events_job FOREIGN KEY(job_id) REFERENCES sync_jobs(job_id) ON DELETE CASCADE",
                "def_firebird": 'CONSTRAINT fk_sync_job_events_job FOREIGN KEY("job_id") REFERENCES "sync_jobs"("job_id") ON DELETE CASCADE',
            },
        ],
        "indexes": [
            {
                "name": "idx_sync_job_events_created_at",
                "def_mysql": "CREATE INDEX idx_sync_job_events_created_at ON sync_job_events (created_at)",
                "def_pg": "CREATE INDEX idx_sync_job_events_created_at ON sync_job_events (created_at)",
                "def_firebird": 'CREATE INDEX idx_sync_job_events_created_at ON "sync_job_events" ("created_at")',
            }
        ],
        "engine_mysql": "ENGINE=InnoDB",
    },
    "verified_segment_efforts": {
        "columns": [
            {"name": "id", "type_mysql": "BIGINT AUTO_INCREMENT PRIMARY KEY", "type_pg": "SERIAL PRIMARY KEY", "type_firebird": "BIGINT PRIMARY KEY"},
            {"name": "profile_id", "type_mysql": "BIGINT", "type_pg": "BIGINT", "type_firebird": "BIGINT"},
            {"name": "activity_id", "type_mysql": "BIGINT", "type_pg": "BIGINT", "type_firebird": "BIGINT"},
            {"name": "segment_id", "type_mysql": "BIGINT", "type_pg": "BIGINT", "type_firebird": "BIGINT"},
            {"name": "name", "type_mysql": "VARCHAR(255)", "type_pg": "TEXT", "type_firebird": "VARCHAR(255)"},
            {"name": "rank", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "elapsed_time", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "moving_time", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "start_date", "type_mysql": "TIMESTAMP", "type_pg": "TIMESTAMP WITH TIME ZONE", "type_firebird": "TIMESTAMP"},
            {"name": "pr_rank", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
        ],
        "constraints": [
            {
                "name": "fk_vse_activity",
                "def_mysql": "CONSTRAINT fk_vse_activity FOREIGN KEY(activity_id) REFERENCES activities(id) ON DELETE CASCADE",
                "def_pg": "CONSTRAINT fk_vse_activity FOREIGN KEY(activity_id) REFERENCES activities(id) ON DELETE CASCADE",
                "def_firebird": 'CONSTRAINT fk_vse_activity FOREIGN KEY("activity_id") REFERENCES "activities"("id") ON DELETE CASCADE',
            }
        ],
        "indexes": [
            {
                "name": "idx_vse_activity_id",
                "def_mysql": "CREATE INDEX idx_vse_activity_id ON verified_segment_efforts (activity_id)",
                "def_pg": "CREATE INDEX idx_vse_activity_id ON verified_segment_efforts (activity_id)",
                "def_firebird": 'CREATE INDEX idx_vse_activity_id ON "verified_segment_efforts" ("activity_id")',
            },
            {
                "name": "idx_vse_rank",
                "def_mysql": "CREATE INDEX idx_vse_rank ON verified_segment_efforts (rank)",
                "def_pg": "CREATE INDEX idx_vse_rank ON verified_segment_efforts (rank)",
                "def_firebird": 'CREATE INDEX idx_vse_rank ON "verified_segment_efforts" ("rank")',
            },
            {
                "name": "idx_vse_segment_id",
                "def_mysql": "CREATE INDEX idx_vse_segment_id ON verified_segment_efforts (segment_id)",
                "def_pg": "CREATE INDEX idx_vse_segment_id ON verified_segment_efforts (segment_id)",
                "def_firebird": 'CREATE INDEX idx_vse_segment_id ON "verified_segment_efforts" ("segment_id")',
            },
        ],
        "firebird_sequence": ("vse_id_seq", "vse_bi", "id"),
        "engine_mysql": "ENGINE=InnoDB",
    },
    "chat_sessions": {
        "columns": [
            {"name": "session_id", "type_mysql": "VARCHAR(36) PRIMARY KEY", "type_pg": "VARCHAR(36) PRIMARY KEY", "type_firebird": "VARCHAR(36) PRIMARY KEY"},
            {"name": "athlete_id", "type_mysql": "VARCHAR(255) NOT NULL", "type_pg": "TEXT NOT NULL", "type_firebird": "VARCHAR(255) NOT NULL"},
            {"name": "title", "type_mysql": "VARCHAR(120) NOT NULL", "type_pg": "VARCHAR(120) NOT NULL", "type_firebird": "VARCHAR(120) NOT NULL"},
            {"name": "provider", "type_mysql": "VARCHAR(32) NOT NULL", "type_pg": "VARCHAR(32) NOT NULL", "type_firebird": "VARCHAR(32) NOT NULL"},
            {"name": "model_id", "type_mysql": "VARCHAR(128) NOT NULL", "type_pg": "VARCHAR(128) NOT NULL", "type_firebird": "VARCHAR(128) NOT NULL"},
            {"name": "created_at", "type_mysql": "TIMESTAMP NOT NULL", "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL", "type_firebird": "TIMESTAMP NOT NULL"},
            {"name": "updated_at", "type_mysql": "TIMESTAMP NOT NULL", "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL", "type_firebird": "TIMESTAMP NOT NULL"},
            {"name": "last_message_at", "type_mysql": "TIMESTAMP NULL", "type_pg": "TIMESTAMP WITH TIME ZONE NULL", "type_firebird": "TIMESTAMP"},
        ],
        "indexes": [
            {
                "name": "idx_chat_sessions_owner",
                "def_mysql": "CREATE INDEX idx_chat_sessions_owner ON chat_sessions (athlete_id, last_message_at)",
                "def_pg": "CREATE INDEX idx_chat_sessions_owner ON chat_sessions (athlete_id, last_message_at DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_chat_sessions_owner ON "chat_sessions" ("athlete_id", "last_message_at")',
            },
            {
                "name": "idx_chat_sessions_owner_sid",
                "def_mysql": "CREATE INDEX idx_chat_sessions_owner_sid ON chat_sessions (athlete_id, last_message_at, session_id)",
                "def_pg": "CREATE INDEX idx_chat_sessions_owner_sid ON chat_sessions (athlete_id, last_message_at DESC, session_id DESC)",
                "def_firebird": 'CREATE DESCENDING INDEX idx_chat_sessions_owner_sid ON "chat_sessions" ("athlete_id", "last_message_at", "session_id")',
            },
        ],
        "engine_mysql": "ENGINE=InnoDB",
    },
    "chat_messages": {
        "columns": [
            {"name": "message_id", "type_mysql": "VARCHAR(36) PRIMARY KEY", "type_pg": "VARCHAR(36) PRIMARY KEY", "type_firebird": "VARCHAR(36) PRIMARY KEY"},
            {"name": "session_id", "type_mysql": "VARCHAR(36) NOT NULL", "type_pg": "VARCHAR(36) NOT NULL", "type_firebird": "VARCHAR(36) NOT NULL"},
            {"name": "athlete_id", "type_mysql": "VARCHAR(255) NOT NULL", "type_pg": "TEXT NOT NULL", "type_firebird": "VARCHAR(255) NOT NULL"},
            {"name": "seq", "type_mysql": "BIGINT NOT NULL", "type_pg": "BIGINT NOT NULL", "type_firebird": "BIGINT NOT NULL"},
            {"name": "role", "type_mysql": "VARCHAR(16) NOT NULL", "type_pg": "VARCHAR(16) NOT NULL", "type_firebird": "VARCHAR(16) NOT NULL"},
            {"name": "content", "type_mysql": "LONGTEXT NOT NULL", "type_pg": "TEXT NOT NULL", "type_firebird": "BLOB SUB_TYPE TEXT NOT NULL"},
            {"name": "status", "type_mysql": "VARCHAR(16) NOT NULL", "type_pg": "VARCHAR(16) NOT NULL", "type_firebird": "VARCHAR(16) NOT NULL"},
            {"name": "provider", "type_mysql": "VARCHAR(32)", "type_pg": "VARCHAR(32)", "type_firebird": "VARCHAR(32)"},
            {"name": "model_id", "type_mysql": "VARCHAR(128)", "type_pg": "VARCHAR(128)", "type_firebird": "VARCHAR(128)"},
            {"name": "error_code", "type_mysql": "VARCHAR(64)", "type_pg": "VARCHAR(64)", "type_firebird": "VARCHAR(64)"},
            {"name": "input_tokens", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "output_tokens", "type_mysql": "INTEGER", "type_pg": "INTEGER", "type_firebird": "INTEGER"},
            {"name": "tool_provenance", "type_mysql": "LONGTEXT", "type_pg": "TEXT", "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "created_at", "type_mysql": "TIMESTAMP NOT NULL", "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL", "type_firebird": "TIMESTAMP NOT NULL"},
        ],
        "constraints": [{"name": "uq_chat_message_seq", "def_mysql": "CONSTRAINT uq_chat_message_seq UNIQUE (session_id, seq)", "def_pg": "CONSTRAINT uq_chat_message_seq UNIQUE (session_id, seq)", "def_firebird": 'CONSTRAINT uq_chat_message_seq UNIQUE ("session_id", "seq")'}],
        "indexes": [
            {"name": "idx_chat_messages_session", "def_mysql": "CREATE INDEX idx_chat_messages_session ON chat_messages (session_id, seq)", "def_pg": "CREATE INDEX idx_chat_messages_session ON chat_messages (session_id, seq)", "def_firebird": 'CREATE INDEX idx_chat_messages_session ON "chat_messages" ("session_id", "seq")'},
            {"name": "idx_chat_msg_sess_owner_seq", "def_mysql": "CREATE INDEX idx_chat_msg_sess_owner_seq ON chat_messages (session_id, athlete_id, seq)", "def_pg": "CREATE INDEX idx_chat_msg_sess_owner_seq ON chat_messages (session_id, athlete_id, seq)", "def_firebird": 'CREATE INDEX idx_chat_msg_sess_owner_seq ON "chat_messages" ("session_id", "athlete_id", "seq")'},
            {"name": "idx_chat_messages_hist", "def_mysql": "CREATE INDEX idx_chat_messages_hist ON chat_messages (athlete_id, role, created_at)", "def_pg": "CREATE INDEX idx_chat_messages_hist ON chat_messages (athlete_id, role, created_at DESC)", "def_firebird": 'CREATE DESCENDING INDEX idx_chat_messages_hist ON "chat_messages" ("athlete_id", "role", "created_at")'},
        ],
        "engine_mysql": "ENGINE=InnoDB",
    },
    "chat_provider_keys": {
        "columns": [
            {"name": "key_id", "type_mysql": "VARCHAR(36) PRIMARY KEY", "type_pg": "VARCHAR(36) PRIMARY KEY", "type_firebird": "VARCHAR(36) PRIMARY KEY"},
            {"name": "athlete_id", "type_mysql": "VARCHAR(255) NOT NULL", "type_pg": "TEXT NOT NULL", "type_firebird": "VARCHAR(255) NOT NULL"},
            {"name": "provider", "type_mysql": "VARCHAR(32) NOT NULL", "type_pg": "VARCHAR(32) NOT NULL", "type_firebird": "VARCHAR(32) NOT NULL"},
            {"name": "api_key_enc", "type_mysql": "TEXT NOT NULL", "type_pg": "TEXT NOT NULL", "type_firebird": "BLOB SUB_TYPE TEXT NOT NULL"},
            {"name": "enabled", "type_mysql": "BOOLEAN NOT NULL", "type_pg": "BOOLEAN NOT NULL", "type_firebird": "SMALLINT NOT NULL"},
            {"name": "config_json", "type_mysql": "TEXT", "type_pg": "TEXT", "type_firebird": "BLOB SUB_TYPE TEXT"},
            {"name": "created_at", "type_mysql": "TIMESTAMP NOT NULL", "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL", "type_firebird": "TIMESTAMP NOT NULL"},
            {"name": "updated_at", "type_mysql": "TIMESTAMP NOT NULL", "type_pg": "TIMESTAMP WITH TIME ZONE NOT NULL", "type_firebird": "TIMESTAMP NOT NULL"},
        ],
        "constraints": [{"name": "uq_chat_provider_key", "def_mysql": "CONSTRAINT uq_chat_provider_key UNIQUE (athlete_id, provider)", "def_pg": "CONSTRAINT uq_chat_provider_key UNIQUE (athlete_id, provider)", "def_firebird": 'CONSTRAINT uq_chat_provider_key UNIQUE ("athlete_id", "provider")'}],
        "indexes": [],
        "engine_mysql": "ENGINE=InnoDB",
    },
}


class SchemaManager:
    """Helper to ensure the database schema matches a target schema definition
    for the target dialect (MySQL, PostgreSQL, Firebird).
    """

    def __init__(self, conn, db_type: str, schema_def: dict[str, dict[str, Any]] | None = None):
        """Initialize SchemaManager.

        Args:
            conn: A DB-API connection object.
            db_type (str): One of 'mysql', 'postgresql', or 'firebird'.
            schema_def (dict | None): Optional version-specific schema definition.
        """
        self.conn = conn
        self.db_type = db_type
        self.schema_def = schema_def if schema_def is not None else SCHEMA_DEFINITION

    def _get_type_suffix(self) -> str:
        """Get the suffix for type keys based on database type."""
        if self.db_type == "firebird":
            return "firebird"
        if self.db_type == "mysql":
            return "mysql"
        return "pg"

    def ensure_schema(self) -> None:
        """Ensure the database schema matches ``self.schema_def``."""
        logger.info("%s: Checking schema consistency...", self.db_type.upper())

        self._drop_undefined_tables()

        for table_name, definition in self.schema_def.items():
            self._ensure_table(table_name, definition)
            if self.db_type == "firebird" and "firebird_sequence" in definition:
                seq_name, trig_name, col_name = definition["firebird_sequence"]
                self._ensure_firebird_sequence_trigger(table_name, seq_name, trig_name, col_name)

        if "weather" in self.schema_def:
            self._remove_legacy_weather_activity_constraint()

        total_checked = 0
        total_created = 0
        total_failed = 0

        for table_name, definition in self.schema_def.items():
            if "indexes" in definition:
                checked, created, failed = self._ensure_indexes(table_name, definition["indexes"])
                total_checked += checked
                total_created += created
                total_failed += failed

        if "sync_execution_lock" in self.schema_def:
            self._seed_sync_control_rows()
        if "weather" in self.schema_def and "activities" in self.schema_def:
            self._backfill_weather_summary()

        if total_failed:
            logger.warning(
                "%s: Schema check complete — indexes: %d checked, %d created, %d FAILED.",
                self.db_type.upper(), total_checked, total_created, total_failed,
            )
        else:
            logger.info(
                "%s: Schema check complete — indexes: %d checked, %d created.",
                self.db_type.upper(), total_checked, total_created,
            )

    def _ensure_firebird_sequence_trigger(
        self, table_name: str, seq_name: str, trig_name: str, col_name: str
    ) -> None:
        """Create Firebird generator/sequence and BEFORE INSERT trigger if missing."""
        cur = self.conn.cursor()
        try:
            try:
                cur.execute(f"CREATE SEQUENCE {seq_name}")
                self.conn.commit()
            except Exception:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
            try:
                quoted_table = self._quote_identifier(table_name)
                quoted_col = self._quote_identifier(col_name)
                cur.execute(
                    f"""
                    CREATE TRIGGER {trig_name} FOR {quoted_table}
                    ACTIVE BEFORE INSERT POSITION 0
                    AS
                    BEGIN
                        IF (NEW.{quoted_col} IS NULL) THEN
                            NEW.{quoted_col} = NEXT VALUE FOR {seq_name};
                    END
                    """
                )
                self.conn.commit()
            except Exception:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
        finally:
            cur.close()

    def _remove_legacy_weather_activity_constraint(self) -> None:
        """Remove the legacy weather cascade so restored activities reuse cached weather."""
        cur = self.conn.cursor()
        try:
            if self.db_type == "postgresql":
                cur.execute(
                    'ALTER TABLE "weather" DROP CONSTRAINT IF EXISTS "fk_weather_activity"'
                )
            elif self.db_type == "mysql":
                cur.execute(
                    "SELECT COUNT(*) FROM information_schema.table_constraints "
                    "WHERE table_schema = DATABASE() AND table_name = %s "
                    "AND constraint_name = %s AND constraint_type = 'FOREIGN KEY'",
                    ("weather", "fk_weather_activity"),
                )
                result = cur.fetchone()
                if result and result[0]:
                    cur.execute(
                        "ALTER TABLE `weather` DROP FOREIGN KEY `fk_weather_activity`"
                    )
            else:
                cur.execute(
                    "SELECT COUNT(*) FROM RDB$RELATION_CONSTRAINTS "
                    "WHERE TRIM(RDB$RELATION_NAME) = ? "
                    "AND TRIM(RDB$CONSTRAINT_NAME) = ? "
                    "AND RDB$CONSTRAINT_TYPE = 'FOREIGN KEY'",
                    ("WEATHER", "FK_WEATHER_ACTIVITY"),
                )
                result = cur.fetchone()
                if result and result[0]:
                    cur.execute(
                        'ALTER TABLE "weather" DROP CONSTRAINT "fk_weather_activity"'
                    )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            logger.exception(
                "%s: Failed to remove the legacy weather activity constraint.",
                self.db_type.upper(),
            )
            raise
        finally:
            cur.close()

    def _activities_pk_column(self) -> str:
        act_cols = {c["name"] for c in self.schema_def.get("activities", {}).get("columns", [])}
        return "id" if "id" in act_cols else "activity_id"

    def _backfill_weather_summary(self) -> None:
        """Populate new weather summary columns from existing cached weather_json."""
        cur = self.conn.cursor()
        try:
            from kinetiqo.weather import extract_weather_summary

            pk_col = self._activities_pk_column()
            quoted_act = self._quote_identifier("activities")
            quoted_w = self._quote_identifier("weather")
            col_w_aid = self._quote_identifier("activity_id")
            col_act_pk = self._quote_identifier(pk_col)
            col_wjson = self._quote_identifier("weather_json")
            col_tavg = self._quote_identifier("weather_temp_avg")

            if self.db_type == "firebird":
                query = (
                    f"SELECT FIRST 200 w.{col_w_aid}, w.{col_wjson} "
                    f"FROM {quoted_w} w "
                    f"JOIN {quoted_act} a ON w.{col_w_aid} = a.{col_act_pk} "
                    f"WHERE a.{col_tavg} IS NULL AND w.{col_wjson} LIKE '%complete%'"
                )
            else:
                query = (
                    f"SELECT w.{col_w_aid}, w.{col_wjson} "
                    f"FROM {quoted_w} w "
                    f"JOIN {quoted_act} a ON w.{col_w_aid} = a.{col_act_pk} "
                    f"WHERE a.{col_tavg} IS NULL AND w.{col_wjson} LIKE '%complete%' "
                    f"LIMIT 200"
                )
            cur.execute(query)
            rows = cur.fetchall()

            if not rows:
                return

            update_sql = (
                f"UPDATE {quoted_act} SET "
                f'{self._quote_identifier("weather_temp_min")} = ?, '
                f'{self._quote_identifier("weather_temp_max")} = ?, '
                f'{self._quote_identifier("weather_temp_avg")} = ?, '
                f'{self._quote_identifier("weather_condition")} = ?, '
                f'{self._quote_identifier("weather_condition_icon")} = ?, '
                f'{self._quote_identifier("weather_wind_deg")} = ?, '
                f'{self._quote_identifier("weather_wind_speed")} = ?, '
                f'{self._quote_identifier("weather_wind_gust_max")} = ?, '
                f'{self._quote_identifier("weather_precipitation")} = ? '
                f"WHERE {col_act_pk} = ?"
            ) if self.db_type == "firebird" else (
                f"UPDATE {quoted_act} SET "
                f"weather_temp_min = %s, "
                f"weather_temp_max = %s, "
                f"weather_temp_avg = %s, "
                f"weather_condition = %s, "
                f"weather_condition_icon = %s, "
                f"weather_wind_deg = %s, "
                f"weather_wind_speed = %s, "
                f"weather_wind_gust_max = %s, "
                f"weather_precipitation = %s "
                f"WHERE {col_act_pk} = %s"
            )
            count = 0
            for row in rows:
                aid = row[0]
                val = row[1]
                if hasattr(val, "read"):
                    val = val.read()
                summary = extract_weather_summary(val)
                if summary:
                    cur.execute(
                        update_sql,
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
                            int(aid),
                        ),
                    )
                    count += 1
            self.conn.commit()
            if count > 0:
                logger.info("%s: Backfilled weather summary for %d activities.", self.db_type.upper(), count)
        except Exception as e:
            try:
                self.conn.rollback()
            except Exception:
                pass
            logger.debug("%s: Weather summary backfill skipped: %s", self.db_type.upper(), e)
        finally:
            cur.close()

    def _drop_undefined_tables(self) -> None:
        """Drop application tables that are no longer part of the schema."""
        defined_tables = {table_name.lower() for table_name in self.schema_def}
        existing_tables = self._get_existing_table_names()

        for table_name in sorted(
            table_name for table_name in existing_tables if table_name.lower() not in defined_tables
        ):
            logger.info("%s: Dropping obsolete table '%s'...", self.db_type.upper(), table_name)
            cur = self.conn.cursor()
            try:
                cur.execute(f"DROP TABLE {self._quote_identifier(table_name)}")
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                logger.exception(
                    "%s: Failed to drop obsolete table '%s'.",
                    self.db_type.upper(),
                    table_name,
                )
                raise
            finally:
                cur.close()

    def _get_existing_table_names(self) -> set[str]:
        """Return names of user-created base tables in the active schema."""
        cur = self.conn.cursor()
        try:
            if self.db_type == "mysql":
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE'"
                )
            elif self.db_type == "postgresql":
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
            elif self.db_type == "firebird":
                cur.execute(
                    "SELECT TRIM(RDB$RELATION_NAME) FROM RDB$RELATIONS "
                    "WHERE COALESCE(RDB$SYSTEM_FLAG, 0) = 0 AND RDB$VIEW_BLR IS NULL"
                )
            else:
                raise ValueError(f"Unsupported database type: {self.db_type}")

            return {row[0] for row in cur.fetchall()}
        finally:
            cur.close()

    def _seed_sync_control_rows(self) -> None:
        """Create the stable rows used to serialize sync and migration execution."""
        seeds = (
            ("sync_execution_lock", "lock_key", "global", None, None),
            ("sync_execution_lock", "lock_key", "migration", None, None),
            ("sync_execution_lock", "lock_key", "scheduler", None, None),
        )
        cur = self.conn.cursor()
        try:
            for table, key_column, key, value_column, value in seeds:
                quoted_table = self._quote_identifier(table)
                quoted_key = self._quote_identifier(key_column)
                if self.db_type == "firebird":
                    if value_column:
                        quoted_value = self._quote_identifier(value_column)
                        cur.execute(
                            f"UPDATE OR INSERT INTO {quoted_table} ({quoted_key}, {quoted_value}) "
                            f"VALUES (?, ?) MATCHING ({quoted_key})",
                            (key, value),
                        )
                    else:
                        cur.execute(
                            f"UPDATE OR INSERT INTO {quoted_table} ({quoted_key}) VALUES (?) "
                            f"MATCHING ({quoted_key})",
                            (key,),
                        )
                    continue
                quoted_value = self._quote_identifier(value_column) if value_column else None
                columns = f"{quoted_key}, {quoted_value}" if quoted_value else quoted_key
                placeholders = "%s, %s" if quoted_value else "%s"
                if self.db_type == "mysql":
                    conflict = f" ON DUPLICATE KEY UPDATE {quoted_key}={quoted_key}"
                else:
                    conflict = f" ON CONFLICT ({quoted_key}) DO NOTHING"
                cur.execute(
                    f"INSERT INTO {quoted_table} ({columns}) VALUES ({placeholders}){conflict}",
                    (key, value) if quoted_value else (key,),
                )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            logger.exception("%s: Failed to initialize sync control rows.", self.db_type.upper())
            raise
        finally:
            cur.close()

    def _get_existing_index_names(self, table_name: str) -> set[str]:
        """Return a set of index names that currently exist on *table_name*."""
        cur = self.conn.cursor()
        try:
            if self.db_type == "mysql":
                cur.execute(
                    "SELECT DISTINCT index_name FROM information_schema.statistics "
                    "WHERE table_schema = DATABASE() AND table_name = %s",
                    (table_name,),
                )
            elif self.db_type == "postgresql":
                cur.execute(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = %s",
                    (table_name,),
                )
            elif self.db_type == "firebird":
                cur.execute(
                    "SELECT TRIM(RDB$INDEX_NAME) FROM RDB$INDICES "
                    "WHERE TRIM(RDB$RELATION_NAME) = ?",
                    (table_name,),
                )
            else:
                return set()
            return {
                row[0].lower() if self.db_type == "firebird" else row[0]
                for row in cur.fetchall()
            }
        except Exception as e:
            logger.warning("%s: Could not list indexes for '%s': %s", self.db_type.upper(), table_name, e)
            return set()
        finally:
            cur.close()

    def _ensure_indexes(self, table_name: str, indexes: list[dict[str, str]]) -> tuple[int, int, int]:
        """Verify every defined index exists; create any that are missing."""
        type_suffix = self._get_type_suffix()
        checked = 0
        created = 0
        failed = 0

        existing = self._get_existing_index_names(table_name)

        for idx in indexes:
            idx_name = idx["name"]
            idx_def_key = f"def_{type_suffix}"

            if idx_def_key not in idx:
                continue

            idx_sql = idx[idx_def_key]
            checked += 1

            lookup_name = idx_name.lower() if self.db_type == "firebird" else idx_name

            if lookup_name in existing:
                logger.debug("%s: Index '%s' on '%s' — OK.", self.db_type.upper(), idx_name, table_name)
                continue

            logger.info("%s: Index '%s' missing on '%s', creating...", self.db_type.upper(), idx_name, table_name)

            if self._create_index(idx_name, idx_sql, table_name):
                created += 1
            else:
                failed += 1

        return checked, created, failed

    def _create_index(self, idx_name: str, idx_sql: str, table_name: str) -> bool:
        """Create a single index. Returns True on success."""
        cur = self.conn.cursor()
        try:
            if self.db_type == "postgresql":
                safe_sql = idx_sql.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)
                safe_sql = safe_sql.replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1)
            else:
                safe_sql = idx_sql

            cur.execute(safe_sql)
            self.conn.commit()

            verify = self._get_existing_index_names(table_name)
            lookup_name = idx_name.lower() if self.db_type == "firebird" else idx_name

            if lookup_name in verify:
                logger.info("%s: Index '%s' on '%s' created successfully.", self.db_type.upper(), idx_name, table_name)
                return True
            logger.error(
                "%s: CREATE INDEX for '%s' on '%s' did not raise an error but the index is not visible in the catalog.",
                self.db_type.upper(), idx_name, table_name,
            )
            return False

        except Exception as e:
            try:
                self.conn.rollback()
            except Exception:
                pass
            error_str = str(e).lower()
            if "already exists" in error_str or "duplicate" in error_str:
                logger.debug("%s: Index '%s' already exists on '%s'.", self.db_type.upper(), idx_name, table_name)
                return True
            logger.exception("%s: Failed to create index '%s' on '%s': %s", self.db_type.upper(), idx_name, table_name, e)
            return False
        finally:
            cur.close()

    def _index_exists(self, index_name: str, table_name: str) -> bool:
        """Check whether a single index already exists in the database."""
        cur = self.conn.cursor()
        try:
            if self.db_type == "mysql":
                cur.execute(
                    "SELECT COUNT(*) FROM information_schema.statistics "
                    "WHERE table_schema = DATABASE() AND table_name = %s AND index_name = %s",
                    (table_name, index_name),
                )
            elif self.db_type == "postgresql":
                cur.execute(
                    "SELECT COUNT(*) FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = %s AND indexname = %s",
                    (table_name, index_name),
                )
            elif self.db_type == "firebird":
                cur.execute(
                    "SELECT COUNT(*) FROM RDB$INDICES WHERE TRIM(RDB$INDEX_NAME) = ?",
                    (index_name.upper(),),
                )
            else:
                return False
            result = cur.fetchone()
            return (result[0] > 0) if result else False
        except Exception as e:
            logger.warning("%s: Could not check index existence for '%s': %s", self.db_type.upper(), index_name, e)
            return False
        finally:
            cur.close()

    def _quote_identifier(self, identifier: str) -> str:
        """Quote an identifier based on the database dialect."""
        if self.db_type == "mysql":
            return f"`{identifier.replace('`', '``')}`"
        return f'"{identifier.replace(chr(34), chr(34) * 2)}"'

    def _ensure_table(self, table_name: str, definition: dict[str, Any]) -> None:
        if not self._table_exists(table_name):
            self._create_table(table_name, definition)
        else:
            self._update_table(table_name, definition)

    def _table_exists(self, table_name: str) -> bool:
        cur = self.conn.cursor()
        try:
            if self.db_type == "mysql":
                cur.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = %s",
                    (table_name,),
                )
            elif self.db_type == "firebird":
                cur.execute(
                    "SELECT RDB$RELATION_NAME FROM RDB$RELATIONS WHERE TRIM(RDB$RELATION_NAME) = ?",
                    (table_name,),
                )
            else:
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name = %s",
                    (table_name,),
                )
            return cur.fetchone() is not None
        finally:
            cur.close()

    def _create_table(self, table_name: str, definition: dict[str, Any]) -> None:
        logger.info("%s: Creating table '%s'...", self.db_type.upper(), table_name)

        type_suffix = self._get_type_suffix()
        columns_def = []
        for col in definition["columns"]:
            col_type = col[f"type_{type_suffix}"]
            quoted_name = self._quote_identifier(col["name"])
            columns_def.append(f"{quoted_name} {col_type}")

        if "constraints" in definition:
            for const in definition["constraints"]:
                const_def = const[f"def_{type_suffix}"]
                columns_def.append(const_def)

        quoted_table = self._quote_identifier(table_name)

        if self.db_type == "firebird":
            create_sql = f"CREATE TABLE {quoted_table} ({', '.join(columns_def)})"
        else:
            create_sql = f"CREATE TABLE IF NOT EXISTS {quoted_table} ({', '.join(columns_def)})"

        if self.db_type == "mysql" and "engine_mysql" in definition:
            create_sql += f" {definition['engine_mysql']}"

        cur = self.conn.cursor()
        try:
            cur.execute(create_sql)
            self.conn.commit()
            logger.info("%s: Table '%s' ready.", self.db_type.upper(), table_name)
        except Exception as e:
            try:
                self.conn.rollback()
            except Exception:
                pass
            if self._table_exists(table_name):
                logger.info("%s: Table '%s' already exists.", self.db_type.upper(), table_name)
            else:
                logger.exception("%s: Failed to create table '%s': %s", self.db_type.upper(), table_name, e)
                raise
        finally:
            cur.close()

    def _update_table(self, table_name: str, definition: dict[str, Any]) -> None:
        existing_columns = self._get_existing_columns(table_name)
        type_suffix = self._get_type_suffix()

        if self.db_type == "firebird":
            for col in definition["columns"]:
                col_name_check = col["name"].lower()
                if col_name_check in existing_columns and col["name"].startswith("update_strava_"):
                    quoted_table = self._quote_identifier(table_name)
                    quoted_col = self._quote_identifier(col["name"])
                    col_type = col[f"type_{type_suffix}"]
                    cur = self.conn.cursor()
                    try:
                        cur.execute(f"ALTER TABLE {quoted_table} ALTER COLUMN {quoted_col} TYPE {col_type}")
                        self.conn.commit()
                    except Exception:
                        try:
                            self.conn.rollback()
                        except Exception:
                            pass
                    finally:
                        cur.close()

        for col in definition["columns"]:
            col_name_check = col["name"].lower() if self.db_type == "firebird" else col["name"]
            if col_name_check not in existing_columns:
                logger.info("%s: Adding column '%s' to '%s'...", self.db_type.upper(), col["name"], table_name)
                col_type = col[f"type_{type_suffix}"]

                quoted_table = self._quote_identifier(table_name)
                quoted_col = self._quote_identifier(col["name"])

                if self.db_type == "firebird":
                    alter_sql = f"ALTER TABLE {quoted_table} ADD {quoted_col} {col_type}"
                else:
                    alter_sql = f"ALTER TABLE {quoted_table} ADD COLUMN {quoted_col} {col_type}"

                cur = self.conn.cursor()
                try:
                    cur.execute(alter_sql)
                    self.conn.commit()
                except Exception as e:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                    logger.warning("%s: Failed to add column '%s': %s", self.db_type.upper(), col["name"], e)
                finally:
                    cur.close()

        desired_columns = {
            col["name"].lower() if self.db_type == "firebird" else col["name"]
            for col in definition["columns"]
        }
        extra_columns = existing_columns - desired_columns
        for col_name in sorted(extra_columns):
            logger.info("%s: Dropping column '%s' from '%s'...", self.db_type.upper(), col_name, table_name)
            quoted_table = self._quote_identifier(table_name)
            quoted_col = self._quote_identifier(col_name)

            if self.db_type == "firebird":
                alter_sql = f"ALTER TABLE {quoted_table} DROP {quoted_col}"
            else:
                alter_sql = f"ALTER TABLE {quoted_table} DROP COLUMN {quoted_col}"

            cur = self.conn.cursor()
            try:
                cur.execute(alter_sql)
                self.conn.commit()
            except Exception as exc:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                logger.warning("%s: Failed to drop column '%s': %s", self.db_type.upper(), col_name, exc)
            finally:
                cur.close()

    def _get_existing_columns(self, table_name: str) -> set[str]:
        cur = self.conn.cursor()
        try:
            if self.db_type == "mysql":
                cur.execute(f"SHOW COLUMNS FROM {self._quote_identifier(table_name)}")
                return {row[0] for row in cur.fetchall()}
            if self.db_type == "firebird":
                cur.execute(
                    "SELECT TRIM(RDB$FIELD_NAME) FROM RDB$RELATION_FIELDS WHERE TRIM(RDB$RELATION_NAME) = ?",
                    (table_name,),
                )
                return {row[0].lower() for row in cur.fetchall()}
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s",
                (table_name,),
            )
            return {row[0] for row in cur.fetchall()}
        finally:
            cur.close()
