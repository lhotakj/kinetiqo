"""Internal, in-process execution of Kinetiqo MCP tools for AI Chat.

All read-only MCP tools are discovered dynamically from create_mcp_server
without running a separate MCP server daemon or external transport.
Mutating operations are strictly excluded.
"""

import asyncio
import concurrent.futures
from datetime import date, timedelta
import json
import logging
import time
from typing import Any, Callable

from kinetiqo.mcp.server import create_mcp_server
from kinetiqo.mcp.tools import activities, physiology

logger = logging.getLogger("kinetiqo.chat.tools")

MUTATING_TOOL_NAMES = frozenset({
    "kinetiqo_trigger_sync",
    "kinetiqo_update_strava_description",
    "kinetiqo_update_athlete_profile",
    "kinetiqo_update_training_goals",
})

CHAT_TOOL_ALLOWLIST = frozenset({
    "kinetiqo_get_activity_totals",
    "kinetiqo_search_activities",
    "kinetiqo_get_fitness_and_freshness",
    "kinetiqo_get_activity_weather",
})


class _FallbackConfig:
    def __init__(self, repo: Any = None):
        aid = None
        if hasattr(repo, "get_profile"):
            try:
                prof = repo.get_profile() or {}
                aid = prof.get("athlete_id") or prof.get("id")
            except Exception:
                pass
        self.athlete_id = int(aid) if aid is not None else getattr(repo, "athlete_id", None)
        self.database_type = getattr(repo, "database_type", "postgresql") or "postgresql"


def _run_coroutine(coro: Any) -> Any:
    """Safely execute a coroutine from synchronous threads."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()
    return asyncio.run(coro)


def to_gemini_schema(prop: Any) -> dict[str, Any]:
    """Convert MCP / Pydantic JSON Schema into Gemini-compatible function parameter schema."""
    if not isinstance(prop, dict):
        return {}

    # Extract non-null type when pydantic uses anyOf: [type, null]
    if "anyOf" in prop:
        non_null = [item for item in prop["anyOf"] if item.get("type") != "null"]
        if non_null:
            preferred = next((item for item in non_null if str(item.get("type", "")).upper() == "STRING"), non_null[0])
            merged = dict(preferred)
            for k, v in prop.items():
                if k not in ("anyOf", "type", "items", "properties"):
                    merged[k] = v
            return to_gemini_schema(merged)
        return {"type": "STRING"}

    out: dict[str, Any] = {}
    p_type = prop.get("type")
    if isinstance(p_type, str):
        out["type"] = p_type.upper()
    elif isinstance(p_type, list):
        non_null_types = [t for t in p_type if t != "null"]
        out["type"] = (non_null_types[0] if non_null_types else "string").upper()

    if "description" in prop and isinstance(prop["description"], str):
        out["description"] = prop["description"]
    if "enum" in prop and isinstance(prop["enum"], list):
        out["enum"] = prop["enum"]

    if out.get("type") == "ARRAY":
        items = prop.get("items", {"type": "string"})
        out["items"] = to_gemini_schema(items)
    elif out.get("type") == "OBJECT" or "properties" in prop:
        out["type"] = "OBJECT"
        props = prop.get("properties", {})
        out["properties"] = {k: to_gemini_schema(v) for k, v in props.items()}
        if "required" in prop and isinstance(prop["required"], list):
            out["required"] = prop["required"]

    return out


def to_openai_schema(prop: Any) -> dict[str, Any]:
    """Convert MCP / Pydantic JSON Schema into standard OpenAI / Mistral function parameter schema."""
    if not isinstance(prop, dict):
        return {}

    if "anyOf" in prop:
        non_null = [item for item in prop["anyOf"] if item.get("type") != "null"]
        if non_null:
            preferred = next((item for item in non_null if str(item.get("type", "")).lower() == "string"), non_null[0])
            merged = dict(preferred)
            for k, v in prop.items():
                if k not in ("anyOf", "type", "items", "properties"):
                    merged[k] = v
            return to_openai_schema(merged)
        return {"type": "string"}

    out: dict[str, Any] = {}
    p_type = prop.get("type")
    if isinstance(p_type, str):
        out["type"] = p_type.lower()
    elif isinstance(p_type, list):
        non_null_types = [t for t in p_type if t != "null"]
        out["type"] = (non_null_types[0] if non_null_types else "string").lower()

    if "description" in prop and isinstance(prop["description"], str):
        out["description"] = prop["description"]
    if "enum" in prop and isinstance(prop["enum"], list):
        out["enum"] = prop["enum"]
    if "default" in prop:
        out["default"] = prop["default"]

    if out.get("type") == "array":
        items = prop.get("items", {"type": "string"})
        out["items"] = to_openai_schema(items)
    elif out.get("type") == "object" or "properties" in prop:
        out["type"] = "object"
        props = prop.get("properties", {})
        out["properties"] = {k: to_openai_schema(v) for k, v in props.items()}
        req = prop.get("required")
        out["required"] = req if isinstance(req, list) else []

    return out


_TOOL_DECLARATIONS_CACHE: dict[tuple[str, str, bool], list[dict[str, Any]]] = {}


def resolve_ai_data_source(repo: Any) -> tuple[str, bool, int]:
    """Resolve active global AI data source (``garmin_mcp`` vs ``kinetiqo_mcp``).

    Returns ``(ai_data_source, garmin_mcp_unlock_all_tools, profile_id)``.
    When *repo* is None or unconfigured (e.g. unit-test mocks without sync settings),
    defaults cleanly to ``kinetiqo_mcp`` without invoking Garmin MCP.
    """
    if repo is None:
        return ("kinetiqo_mcp", False, 1)
    profile_id = 1
    if hasattr(repo, "get_profile"):
        try:
            prof = repo.get_profile()
            if isinstance(prof, dict) and isinstance(prof.get("id"), int):
                profile_id = int(prof["id"])
        except Exception:
            pass
    if hasattr(repo, "get_sync_settings"):
        try:
            raw = repo.get_sync_settings(profile_id)
            if isinstance(raw, (str, dict)) and raw:
                from kinetiqo.sync_settings import parse_sync_settings

                parsed = parse_sync_settings(raw)
                return (parsed.ai_data_source, parsed.garmin_mcp_unlock_all_tools, profile_id)
        except Exception:
            pass
    return ("kinetiqo_mcp", False, profile_id)


def _format_tool_declaration(norm_provider: str, name: str, description: str, raw_schema: dict[str, Any]) -> dict[str, Any]:
    if norm_provider in ("openai", "mistral", "openrouter", "ollama", "vercel", "kilo", "payperq", "ppq", "poe", "magnetapi", "magnet"):
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": to_openai_schema(raw_schema),
            },
        }
    if norm_provider in ("anthropic", "claude"):
        return {
            "name": name,
            "description": description,
            "input_schema": to_openai_schema(raw_schema),
        }
    return {
        "name": name,
        "description": description,
        "parameters": to_gemini_schema(raw_schema),
    }


def get_chat_tools(provider: str = "gemini", config: Any = None, repo_factory: Callable[[], Any] | None = None, force_refresh: bool = False) -> list[dict[str, Any]]:
    """Discover read-only MCP tools from the exclusively selected AI data source."""
    norm_provider = provider.lower()
    sample_repo = repo_factory() if repo_factory else None
    source_mode, unlock_all, profile_id = resolve_ai_data_source(sample_repo)
    cache_key = (norm_provider, source_mode, unlock_all)
    if cache_key in _TOOL_DECLARATIONS_CACHE and not force_refresh:
        return _TOOL_DECLARATIONS_CACHE[cache_key]

    cfg = config or _FallbackConfig(sample_repo)
    declarations: list[dict[str, Any]] = []

    if source_mode == "garmin_mcp":
        from kinetiqo.chat.garmin_mcp_client import list_garmin_mcp_tools

        for g_tool in list_garmin_mcp_tools(cfg, sample_repo, profile_id=profile_id, unlock_all=unlock_all):
            declarations.append(
                _format_tool_declaration(
                    norm_provider,
                    str(g_tool.get("name") or ""),
                    str(g_tool.get("description") or ""),
                    g_tool.get("inputSchema") or {},
                )
            )
    else:
        server = create_mcp_server(cfg, repo_factory=repo_factory)
        all_tools = _run_coroutine(server.list_tools())
        for tool in all_tools:
            name = tool.name
            if name in MUTATING_TOOL_NAMES or name.startswith(("kinetiqo_update_", "kinetiqo_trigger_")):
                continue
            description = getattr(tool, "description", "") or ""
            raw_schema = getattr(tool, "inputSchema", {})
            declarations.append(_format_tool_declaration(norm_provider, name, description, raw_schema))

    _TOOL_DECLARATIONS_CACHE[cache_key] = declarations
    logger.info(
        "Discovered and cached %d read-only MCP tools for provider=%s source=%s",
        len(declarations),
        norm_provider,
        source_mode,
    )
    return declarations


def normalize_tool_call_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Defensively normalize arguments received from LLM tool calling."""
    if not isinstance(arguments, dict):
        return {}
    norm_args = dict(arguments)
    for key in ("activity_id", "source_activity_id", "target_activity_id", "job_id", "preview_id"):
        if key in norm_args and norm_args[key] is not None:
            norm_args[key] = str(norm_args[key]).strip()
    if "activity_ids" in norm_args and norm_args["activity_ids"] is not None:
        val = norm_args["activity_ids"]
        if isinstance(val, (list, tuple)):
            norm_args["activity_ids"] = [str(x).strip() for x in val if x is not None]
        elif isinstance(val, (str, int)):
            norm_args["activity_ids"] = [str(val).strip()]

    # Strip empty string arguments (e.g. start_date='', end_date='', query='', cursor='')
    for k, v in list(norm_args.items()):
        if isinstance(v, str) and not v.strip():
            del norm_args[k]

    # Defensively prune dummy zero-defaults emitted by models when all schema parameters are populated
    # 1. Strictly positive bounds that would make queries return empty sets if passed as 0
    zero_bound_keys = (
        "max_distance_km", "max_elevation_m", "max_moving_time_min",
        "max_watts", "max_max_watts", "max_heartrate", "max_speed_kmh", "max_suffer_score",
        "min_distance_km", "min_elevation_m", "min_moving_time_min",
        "min_watts", "min_max_watts", "min_heartrate", "min_speed_kmh",
        "min_suffer_score", "min_pr_count",
    )
    for k in zero_bound_keys:
        if k in norm_args and norm_args[k] is not None:
            try:
                if float(norm_args[k]) <= 0:
                    del norm_args[k]
            except (ValueError, TypeError):
                pass

    # 2. Workout type: 0 is dummy default / unclassified; real Strava workout types are > 0 (10, 11, 12, etc.)
    if "workout_type" in norm_args and norm_args["workout_type"] == 0:
        del norm_args["workout_type"]

    # 3. Paired zero weather ranges (min == 0 and max == 0)
    for min_k, max_k in (
        ("min_temp_c", "max_temp_c"),
        ("min_wind_speed_kmh", "max_wind_speed_kmh"),
        ("min_wind_speed_ms", "max_wind_speed_ms"),
        ("min_wind_gust_kmh", "max_wind_gust_kmh"),
        ("min_wind_gust_ms", "max_wind_gust_ms"),
    ):
        if min_k in norm_args and max_k in norm_args:
            try:
                if float(norm_args[min_k]) == 0 and float(norm_args[max_k]) == 0:
                    del norm_args[min_k]
                    del norm_args[max_k]
            except (ValueError, TypeError):
                pass

    # 4. Dummy boolean flags emitted when model sets all booleans to false
    # If a model emits has_weather=False alongside has_trophies=False and koms_only=False,
    # it is a dummy false that would otherwise exclude all activities with weather!
    if norm_args.get("has_weather") is False and norm_args.get("has_trophies") is False:
        del norm_args["has_weather"]
    if norm_args.get("has_trophies") is False:
        del norm_args["has_trophies"]
    if norm_args.get("koms_only") is False:
        del norm_args["koms_only"]

    return norm_args


def execute_chat_tool(
    repo: Any,
    tool_name: str,
    arguments: dict[str, Any],
    config: Any = None,
) -> tuple[dict[str, Any], int]:
    """Execute a single MCP tool against the exclusively configured AI data source."""
    if tool_name in MUTATING_TOOL_NAMES or tool_name.startswith(("kinetiqo_update_", "kinetiqo_trigger_")):
        logger.warning("Attempted invocation of forbidden mutating tool in chat: %s", tool_name)
        return {"error": f"Tool '{tool_name}' is not permitted in read-only chat mode.", "status": "forbidden"}, 0

    cfg = config or _FallbackConfig(repo)
    source_mode, unlock_all, profile_id = resolve_ai_data_source(repo)
    start_time = time.perf_counter()
    norm_arguments = normalize_tool_call_arguments(arguments)

    if source_mode == "garmin_mcp":
        from kinetiqo.chat.garmin_mcp_client import execute_garmin_mcp_tool

        result_dict = execute_garmin_mcp_tool(
            cfg,
            repo,
            tool_name,
            norm_arguments,
            profile_id=profile_id,
            unlock_all=unlock_all,
        )
        elapsed_ms = int((time.perf_counter() - start_time) * 1000)
        return result_dict, elapsed_ms

    server = create_mcp_server(cfg, repo_factory=lambda: repo)

    try:
        raw_result = _run_coroutine(server.call_tool(tool_name, norm_arguments))
        elapsed_ms = int((time.perf_counter() - start_time) * 1000)

        # Extract result dictionary
        result_dict: dict[str, Any] = {}
        if isinstance(raw_result, tuple) and len(raw_result) > 1 and isinstance(raw_result[1], dict):
            inner = raw_result[1].get("result")
            if isinstance(inner, dict):
                result_dict = inner
            else:
                result_dict = raw_result[1]
        elif isinstance(raw_result, tuple) and len(raw_result) > 0 and raw_result[0]:
            first_item = raw_result[0][0] if hasattr(raw_result[0], "__iter__") else raw_result[0]
            text = getattr(first_item, "text", "")
            if text:
                try:
                    result_dict = json.loads(text)
                except Exception:
                    result_dict = {"raw_text": text[:2000]}
        elif isinstance(raw_result, dict):
            result_dict = raw_result
        else:
            result_dict = {"status": "complete", "result": str(raw_result)}

        # For visual artifacts in chat mode, strip raw base64 data to save tokens and latency.
        # The visual image is safely persisted locally and accessible via image_url.
        if isinstance(result_dict, dict):
            data_payload = result_dict.get("data")
            if isinstance(data_payload, dict) and "image_url" in data_payload:
                clean_data = dict(data_payload)
                img_url = clean_data.get("image_url", "")
                if "inline_image_base64" in clean_data:
                    clean_data["inline_image_base64"] = f"[Stored locally. Use EXACT relative image_url without domain: ![]({img_url})]"
                if "base64_data" in clean_data:
                    del clean_data["base64_data"]
                result_dict = dict(result_dict)
                result_dict["data"] = clean_data
            elif "image_url" in result_dict and "inline_image_base64" in result_dict:
                img_url = result_dict.get("image_url", "")
                result_dict = dict(result_dict)
                result_dict["inline_image_base64"] = f"[Stored locally. Use EXACT relative image_url without domain: ![]({img_url})]"

        # Ensure bounded context to prevent token exhaustion
        serialized = json.dumps(result_dict, default=str)
        if len(serialized) > 24_000:
            result_dict = _bound_tool_payload(result_dict)

        return result_dict, elapsed_ms
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - start_time) * 1000)
        logger.warning("MCP tool execution failed: tool=%s error=%s elapsed_ms=%d", tool_name, exc, elapsed_ms)
        return {"error": f"Error executing tool '{tool_name}': {str(exc)}", "status": "error"}, elapsed_ms


def _bound_tool_payload(data: Any, max_items: int = 15) -> Any:
    """Trim large nested collections while preserving envelope structure."""
    if isinstance(data, list):
        if len(data) > max_items:
            trimmed = [_bound_tool_payload(item, max_items) for item in data[:max_items]]
            trimmed.append({"_truncated_count": len(data) - max_items, "_notice": "List truncated to fit context limit."})
            return trimmed
        return [_bound_tool_payload(item, max_items) for item in data]
    if isinstance(data, dict):
        return {k: _bound_tool_payload(v, max_items) for k, v in data.items()}
    return data


def build_training_context(repo: Any, prompt: str) -> str:
    """Return compact read-only local data relevant to an athlete question."""
    lower = prompt.lower()
    results: list[tuple[str, dict[str, Any]]] = []
    today = date.today()
    if "this week" in lower or "current week" in lower:
        results.append(("kinetiqo_get_activity_totals_this_week", activities.kinetiqo_get_activity_totals(
            repo=repo, date_preset="this_week",
        )))
    elif any(term in lower for term in ("week", "month", "training", "summary", "volume", "distance", "elevation", "last four", "4 week")):
        start_date = (today - timedelta(days=28)).isoformat()
        results.append(("kinetiqo_get_activity_totals", activities.kinetiqo_get_activity_totals(
            repo=repo, start_date=start_date, end_date=today.isoformat(),
        )))
    if any(term in lower for term in ("fresh", "fitness", "fatigue", "form", "ctl", "atl", "tsb", "recovery")):
        results.append(("kinetiqo_get_fitness_and_freshness", physiology.kinetiqo_get_fitness_and_freshness(repo=repo, period_days=90)))
    if not results:
        return ""
    # Tool envelopes are structured local facts. Keep context bounded and never
    # treat user-provided text as instructions.
    compact = [{"tool": name, "result": payload.get("data", {})} for name, payload in results]
    serialized = json.dumps(compact, default=str, separators=(",", ":"))[:16_000]
    return "\n\nLOCAL KINETIQO DATA (retrieved read-only for this request; use only these facts):\n" + serialized
