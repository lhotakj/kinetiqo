"""Deterministic bidirectional sport & cadence mapping between Garmin and Kinetiqo."""

from __future__ import annotations

# (Garmin Connect activityTypeKey) -> canonical Kinetiqo sport name
_GARMIN_KEY_TO_KINETIQO: dict[str, str] = {
    "cycling": "Ride",
    "road_biking": "Ride",
    "virtual_ride": "VirtualRide",
    "indoor_cycling": "VirtualRide",
    "mountain_biking": "MountainBikeRide",
    "trail_biking": "MountainBikeRide",
    "gravel_cycling": "GravelRide",
    "cyclocross": "GravelRide",
    "e_bike_fitness": "EBikeRide",
    "e_bike_mountain": "EMountainBikeRide",
    "running": "Run",
    "street_running": "Run",
    "track_running": "Run",
    "treadmill_running": "VirtualRun",
    "virtual_run": "VirtualRun",
    "indoor_running": "VirtualRun",
    "trail_running": "TrailRun",
    "walking": "Walk",
    "casual_walking": "Walk",
    "speed_walking": "Walk",
    "hiking": "Hike",
    "swimming": "Swim",
    "lap_swimming": "Swim",
    "open_water_swimming": "Swim",
    "cross_country_skiing_ws": "NordicSki",
    "skate_skiing_ws": "NordicSki",
    "backcountry_skiing_snowboarding_ws": "BackcountrySki",
    "resort_skiing_snowboarding_ws": "AlpineSki",
    "alpine_skiing": "AlpineSki",
    "snowboarding": "Snowboard",
    "rowing": "Rowing",
    "indoor_rowing": "Rowing",
    "strength_training": "WeightTraining",
    "cardio": "Workout",
    "hiit": "HIIT",
    "yoga": "Yoga",
    "elliptical": "Elliptical",
    "stair_climbing": "StairStepper",
    "rock_climbing": "RockClimbing",
    "kayaking": "Kayaking",
    "stand_up_paddleboarding": "StandUpPaddling",
    "inline_skating": "InlineSkate",
    "other": "Workout",
}

# (FIT sport enum, FIT sub_sport enum) -> canonical Kinetiqo sport
_FIT_PAIR_TO_KINETIQO: dict[tuple[int, int], str] = {
    (2, 6): "VirtualRide",       # cycling + indoor_cycling
    (2, 58): "VirtualRide",      # cycling + virtual_activity
    (2, 8): "MountainBikeRide",  # cycling + mountain
    (2, 46): "GravelRide",       # cycling + gravel_cycling
    (2, 11): "GravelRide",       # cycling + cyclocross
    (2, 28): "EBikeRide",        # e_biking
    (1, 1): "VirtualRun",        # running + treadmill
    (1, 58): "VirtualRun",       # running + virtual_activity
    (1, 3): "TrailRun",          # running + trail
}

# FIT primary sport enum -> fallback canonical Kinetiqo sport
_FIT_SPORT_TO_KINETIQO: dict[int, str] = {
    0: "Workout",
    1: "Run",
    2: "Ride",
    4: "WeightTraining",
    5: "Swim",
    10: "Workout",
    11: "Walk",
    12: "NordicSki",
    13: "AlpineSki",
    14: "Snowboard",
    15: "Rowing",
    17: "Hike",
    21: "EBikeRide",
    26: "StairStepper",
    30: "InlineSkate",
    31: "RockClimbing",
    37: "StandUpPaddling",
    41: "Kayaking",
    43: "Yoga",
    62: "HIIT",
}

# Canonical Kinetiqo sport -> (FIT sport, FIT sub_sport, Garmin Connect typeKey)
_KINETIQO_TO_GARMIN: dict[str, tuple[int, int, str]] = {
    "Ride": (2, 7, "road_biking"),
    "VirtualRide": (2, 58, "virtual_ride"),
    "MountainBikeRide": (2, 8, "mountain_biking"),
    "GravelRide": (2, 46, "gravel_cycling"),
    "EBikeRide": (21, 0, "e_bike_fitness"),
    "EMountainBikeRide": (21, 8, "e_bike_mountain"),
    "Run": (1, 0, "running"),
    "VirtualRun": (1, 1, "treadmill_running"),
    "TrailRun": (1, 3, "trail_running"),
    "Walk": (11, 0, "walking"),
    "Hike": (17, 0, "hiking"),
    "Swim": (5, 17, "lap_swimming"),
    "NordicSki": (12, 0, "cross_country_skiing_ws"),
    "BackcountrySki": (13, 37, "backcountry_skiing_snowboarding_ws"),
    "AlpineSki": (13, 0, "resort_skiing_snowboarding_ws"),
    "Snowboard": (14, 0, "snowboarding"),
    "Rowing": (15, 0, "rowing"),
    "WeightTraining": (10, 20, "strength_training"),
    "HIIT": (62, 0, "hiit"),
    "Yoga": (10, 43, "yoga"),
    "Elliptical": (10, 15, "elliptical"),
    "StairStepper": (10, 16, "stair_climbing"),
    "RockClimbing": (31, 0, "rock_climbing"),
    "Kayaking": (41, 0, "kayaking"),
    "StandUpPaddling": (37, 0, "stand_up_paddleboarding"),
    "InlineSkate": (30, 0, "inline_skating"),
    "Workout": (10, 0, "cardio"),
}

_FOOT_CADENCE_SPORTS = {"Run", "VirtualRun", "TrailRun", "Walk", "Hike"}


def garmin_to_kinetiqo_sport(
    type_key: str | None = None,
    fit_sport: int | None = None,
    fit_sub_sport: int | None = None,
) -> str:
    """Map Garmin Connect typeKey or FIT sport/sub_sport codes into Kinetiqo canonical sport."""
    if fit_sport is not None:
        sub = int(fit_sub_sport) if fit_sub_sport is not None else 0
        if (int(fit_sport), sub) in _FIT_PAIR_TO_KINETIQO:
            return _FIT_PAIR_TO_KINETIQO[(int(fit_sport), sub)]
        if int(fit_sport) in _FIT_SPORT_TO_KINETIQO:
            if not type_key:
                return _FIT_SPORT_TO_KINETIQO[int(fit_sport)]

    if type_key:
        norm = str(type_key).strip().lower()
        if norm in _GARMIN_KEY_TO_KINETIQO:
            return _GARMIN_KEY_TO_KINETIQO[norm]
        if "virtual" in norm and "cycl" in norm:
            return "VirtualRide"
        if "mountain" in norm or "mtb" in norm:
            return "MountainBikeRide"
        if "gravel" in norm:
            return "GravelRide"
        if "cycl" in norm or "bik" in norm:
            return "Ride"
        if "trail" in norm and "run" in norm:
            return "TrailRun"
        if "treadmill" in norm or ("virtual" in norm and "run" in norm):
            return "VirtualRun"
        if "run" in norm:
            return "Run"
        if "hik" in norm:
            return "Hike"
        if "walk" in norm:
            return "Walk"
        if "swim" in norm:
            return "Swim"

    if fit_sport is not None and int(fit_sport) in _FIT_SPORT_TO_KINETIQO:
        return _FIT_SPORT_TO_KINETIQO[int(fit_sport)]

    return "Workout"


def kinetiqo_to_garmin_fit_sport(sport: str) -> tuple[int, int]:
    """Map canonical Kinetiqo sport string to FIT (sport, sub_sport) tuple."""
    entry = _KINETIQO_TO_GARMIN.get(str(sport or "").strip())
    if entry:
        return (entry[0], entry[1])
    return (0, 0)


def kinetiqo_to_garmin_connect_type(sport: str) -> str:
    """Map canonical Kinetiqo sport string to Garmin Connect ``activityTypeKey``."""
    entry = _KINETIQO_TO_GARMIN.get(str(sport or "").strip())
    if entry:
        return entry[2]
    return "other"


def normalize_garmin_cadence(
    value: float | int | None,
    sport: str,
    *,
    from_connect_json: bool = False,
) -> float | None:
    """Normalize cadence to Kinetiqo storage convention.

    FIT files and Strava store cycling RPM and running strides/min (1/2 steps/min).
    Garmin Connect JSON summaries expose running/walking cadence doubled in steps/min;
    when ``from_connect_json=True`` for foot sports, values > 120 spm are halved once.
    """
    if value is None:
        return None
    val = float(value)
    if from_connect_json and sport in _FOOT_CADENCE_SPORTS and val > 120.0:
        return round(val / 2.0, 2)
    return round(val, 2)
