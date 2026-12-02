"""Kinetiqo Agent runner for automated Strava activity descriptions.

Extracts structured telemetry from synced activities, formats prompt context,
and executes single-shot LLM completions via ChatService with automatic fallback
cascading.
"""

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from kinetiqo.chat.service import ChatService
from kinetiqo.weather import extract_weather_summary, format_weather_placeholders

logger = logging.getLogger("kinetiqo.agent")

AGENT_SYSTEM_INSTRUCTION = (
    "You are Kinetiqo Agent, an AI fitness assistant. "
    "You generate concise, engaging, and personalized text to be included in an athlete's Strava activity description. "
    "Guidelines:\n"
    "1. Output strictly plain text. Do NOT use markdown bold/italics, quotes, backticks, or code blocks.\n"
    "2. Respect the athlete's requested style, tone, and constraints.\n"
    "3. Keep the output punchy, natural, and directly embeddable into a Strava description.\n"
    "4. Ground every metric and weather claim strictly in the provided Activity Telemetry. "
    "Do not invent or guess weather conditions when Weather fields are absent.\n"
)

_COMPASS_DIRECTIONS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def _safe_float(value: Any) -> Optional[float]:
    """Convert non-boolean numeric values to float, returning None otherwise."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_weather_payload(raw_weather: Any) -> Optional[Dict[str, Any]]:
    """Parse stored weather_json (dict or JSON string) if it represents complete weather."""
    payload = raw_weather
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return None
    if isinstance(payload, dict) and payload.get("status") == "complete":
        return payload
    return None


def _weighted_apparent_temp_c(weather_payload: Dict[str, Any]) -> Optional[float]:
    """Compute duration-weighted mean apparent temperature from weather samples."""
    samples = weather_payload.get("samples")
    if not isinstance(samples, list):
        return None
    weighted_sum = 0.0
    total_weight = 0.0
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        apparent = _safe_float(sample.get("apparent_temperature_c"))
        if apparent is None:
            continue
        dur = _safe_float(sample.get("interval_seconds"))
        weight = dur if (dur is not None and dur > 0) else 3600.0
        weighted_sum += apparent * weight
        total_weight += weight
    if total_weight <= 0:
        return None
    return weighted_sum / total_weight


def _extract_weather_facts(activity: Dict[str, Any]) -> Tuple[List[str], bool]:
    """Build structured weather lines from stored weather service data on *activity*.

    Returns ``(weather_facts, has_ambient_weather_temp)``.
    """
    weather_payload = _parse_weather_payload(activity.get("weather_json"))
    summary = (extract_weather_summary(weather_payload) or {}) if weather_payload else {}
    placeholders = format_weather_placeholders(weather_payload) if weather_payload else {}
    feels_avg = _weighted_apparent_temp_c(weather_payload) if weather_payload else None

    def pick(field: str) -> Any:
        val = activity.get(field)
        return val if val is not None else summary.get(field)

    temp_avg = _safe_float(pick("weather_temp_avg"))
    temp_min = _safe_float(pick("weather_temp_min"))
    temp_max = _safe_float(pick("weather_temp_max"))
    condition = pick("weather_condition")
    wind_deg = _safe_float(pick("weather_wind_deg"))
    wind_speed = _safe_float(pick("weather_wind_speed"))
    wind_gust = _safe_float(pick("weather_wind_gust_max"))
    precipitation = pick("weather_precipitation")

    weather_facts: List[str] = []
    if condition:
        weather_facts.append(f"- Weather Condition: {condition}")

    has_ambient_temp = any(v is not None for v in (temp_avg, temp_min, temp_max))
    if has_ambient_temp:
        if temp_avg is not None:
            temp_line = f"- Ambient Weather Temperature: {round(temp_avg, 1)} °C"
            if (
                temp_min is not None
                and temp_max is not None
                and round(temp_min, 1) != round(temp_max, 1)
            ):
                temp_line += f" (range {round(temp_min, 1)} to {round(temp_max, 1)} °C)"
        elif temp_min is not None and temp_max is not None:
            temp_line = (
                f"- Ambient Weather Temperature: {round(temp_min, 1)} to {round(temp_max, 1)} °C"
            )
        else:
            single = temp_min if temp_min is not None else temp_max
            temp_line = f"- Ambient Weather Temperature: {round(single, 1)} °C"

        if feels_avg is not None:
            temp_line += f", feels like {round(feels_avg, 1)} °C"
        weather_facts.append(temp_line)

    if wind_speed is not None or wind_gust is not None:
        wind_parts: List[str] = []
        if wind_speed is not None:
            speed_text = f"{round(wind_speed, 1)} m/s"
            if wind_deg is not None:
                compass = _COMPASS_DIRECTIONS[round(wind_deg / 45.0) % 8]
                speed_text += f" from {compass}"
            wind_parts.append(speed_text)
        if wind_gust is not None and (wind_speed is None or wind_gust > wind_speed):
            wind_parts.append(f"gusts up to {round(wind_gust, 1)} m/s")
        if wind_parts:
            weather_facts.append(f"- Wind: {', '.join(wind_parts)}")

    if precipitation:
        weather_facts.append(f"- Precipitation: {precipitation}")

    weather_basic = placeholders.get("weather-basic")
    if weather_basic:
        weather_facts.append(f"- Weather Summary: {weather_basic}")

    return weather_facts, has_ambient_temp


def _format_duration(seconds: int | float | None) -> str:
    if not seconds or seconds <= 0:
        return "0s"
    s = int(seconds)
    hours = s // 3600
    minutes = (s % 3600) // 60
    secs = s % 60
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def build_activity_telemetry_prompt(activity: Dict[str, Any], athlete_prompt: str) -> Tuple[str, str]:
    """Assemble structured activity facts and athlete instructions.

    :param activity: Dictionary containing raw or summarized activity attributes.
    :param athlete_prompt: User-defined instruction from profile settings.
    :return: A tuple of ``(user_prompt, system_instruction)``.
    """
    sport = (
        activity.get("sport_type")
        or activity.get("sport")
        or activity.get("type")
        or "Workout"
    )
    name = activity.get("name") or "Activity"
    raw_local = activity.get("start_date_local")
    if isinstance(raw_local, str) and raw_local.strip():
        start_date = raw_local.strip().rstrip("Z")
    else:
        start_date = activity.get("start_date") or ""
    distance_m = float(activity.get("distance", 0.0) or 0.0)
    distance_km = round(distance_m / 1000.0, 2)
    moving_time_s = activity.get("moving_time") or 0
    duration_str = _format_duration(moving_time_s)
    elevation_m = round(float(activity.get("total_elevation_gain", 0.0) or 0.0), 1)

    avg_speed_ms = float(activity.get("average_speed", 0.0) or 0.0)
    avg_speed_kmh = round(avg_speed_ms * 3.6, 1) if avg_speed_ms > 0 else 0.0
    max_speed_ms = float(activity.get("max_speed", 0.0) or 0.0)
    max_speed_kmh = round(max_speed_ms * 3.6, 1) if max_speed_ms > 0 else 0.0

    facts = [
        f"- Sport: {sport}",
        f"- Title: {name}",
        f"- Distance: {distance_km} km",
        f"- Elevation Gain: {elevation_m} m",
        f"- Moving Time: {duration_str}",
    ]

    if start_date:
        facts.append(f"- Date: {start_date}")

    if avg_speed_kmh > 0:
        speed_str = f"- Avg Speed: {avg_speed_kmh} km/h"
        if max_speed_kmh > 0:
            speed_str += f" (Max: {max_speed_kmh} km/h)"
        facts.append(speed_str)

    avg_watts = activity.get("average_watts")
    if avg_watts and float(avg_watts) > 0:
        max_watts = activity.get("max_watts")
        p_str = f"- Avg Power: {round(float(avg_watts))} W"
        if max_watts and float(max_watts) > 0:
            p_str += f" (Max: {round(float(max_watts))} W)"
        weighted_w = activity.get("weighted_average_watts")
        if weighted_w and float(weighted_w) > 0:
            p_str += f", Normalized: {round(float(weighted_w))} W"
        facts.append(p_str)

    avg_hr = activity.get("average_heartrate")
    if avg_hr and float(avg_hr) > 0:
        max_hr = activity.get("max_heartrate")
        hr_str = f"- Avg Heart Rate: {round(float(avg_hr))} bpm"
        if max_hr and float(max_hr) > 0:
            hr_str += f" (Max: {round(float(max_hr))} bpm)"
        facts.append(hr_str)

    cadence = activity.get("average_cadence")
    if cadence and float(cadence) > 0:
        facts.append(f"- Cadence: {round(float(cadence))} rpm")

    calories = activity.get("calories")
    if calories and float(calories) > 0:
        facts.append(f"- Calories: {round(float(calories))} kcal")

    weather_facts, has_ambient_weather_temp = _extract_weather_facts(activity)
    facts.extend(weather_facts)

    if not has_ambient_weather_temp:
        temp = _safe_float(activity.get("average_temp"))
        if temp is not None:
            facts.append(f"- Device Sensor Temperature: {round(temp, 1)} °C")

    prs = activity.get("pr_count") or 0
    achievements = activity.get("achievement_count") or 0
    trophies = activity.get("trophies")
    achieve_parts = []
    if prs > 0:
        achieve_parts.append(f"{prs} PRs")
    if achievements > 0:
        achieve_parts.append(f"{achievements} total achievements")
    if trophies:
        if isinstance(trophies, dict) and any(trophies.values()):
            achieve_parts.append(f"Leaderboard trophies: {trophies}")
        elif isinstance(trophies, str) and trophies.strip() not in ("", "{}"):
            achieve_parts.append(f"Leaderboard trophies: {trophies}")
    if achieve_parts:
        facts.append(f"- Achievements: {', '.join(achieve_parts)}")

    directive = athlete_prompt.strip() if athlete_prompt and athlete_prompt.strip() else (
        "Write a witty, single-sentence summary of this workout's pace and effort."
    )

    facts_text = "\n".join(facts)
    prompt = f"Activity Telemetry:\n{facts_text}\n\nAthlete Directive:\n{directive}"
    return prompt, AGENT_SYSTEM_INSTRUCTION


def _enrich_activity_weather_context(
    chat_service: ChatService,
    activity: Dict[str, Any],
) -> Dict[str, Any]:
    """Attach stored weather_json onto a copy of *activity* when missing and available."""
    if not isinstance(activity, dict) or activity.get("weather_json") is not None:
        return activity
    repo = getattr(chat_service, "repository", None)
    source_repo = getattr(repo, "source_repository", None)
    if source_repo is None or not hasattr(source_repo, "get_activity_weather"):
        return activity
    raw_internal = activity.get("internal_id")
    act_id = (
        raw_internal
        if isinstance(raw_internal, int) and not isinstance(raw_internal, bool)
        else (activity.get("id") or activity.get("activity_id"))
    )
    if not act_id:
        return activity
    try:
        stored = source_repo.get_activity_weather(act_id)
    except Exception:
        return activity
    if isinstance(stored, dict) and stored.get("weather_json"):
        enriched = dict(activity)
        enriched["weather_json"] = stored["weather_json"]
        return enriched
    return activity


def run_agent_prompt(
    chat_service: ChatService,
    athlete_id: str,
    activity: Dict[str, Any],
    athlete_prompt: str,
) -> Tuple[str, str]:
    """Execute single-turn AI prompt for an activity across default and fallback models.

    :param chat_service: Configured ChatService instance.
    :param athlete_id: Athlete identifier string.
    :param activity: Synced activity data dictionary.
    :param athlete_prompt: Athlete's prompt instructions.
    :return: Tuple of ``(response_text, status)`` where status is:
        - ``"generated"``: generated using primary default model
        - ``"fallback <model_id>"``: generated using a fallback model
        - ``"failed"``: all models failed or AI unconfigured
    """
    enriched_activity = _enrich_activity_weather_context(chat_service, activity)
    prompt, system_inst = build_activity_telemetry_prompt(enriched_activity, athlete_prompt)
    try:
        response_text, status = chat_service.generate_single_turn(
            athlete_id=athlete_id,
            prompt=prompt,
            system_instruction=system_inst,
        )
        cleaned = response_text.strip().strip('"\'').strip()
        return cleaned, status
    except Exception as exc:
        logger.warning(f"Kinetiqo Agent execution failed: {exc}")
        return "", "failed"

