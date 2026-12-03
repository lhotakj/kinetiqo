"""Client bridge for external ``taxuspt/garmin_mcp`` over HTTP or local stdio."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from kinetiqo.chat.config import GARMIN_MCP_TOOL_TIMEOUT_S
from kinetiqo.garmin.mcp_bridge import (
    materialize_garmintokens,
    writeback_refreshed_garmintokens,
)

logger = logging.getLogger("kinetiqo.chat.garmin_mcp")

GARMIN_MCP_CURATED_TOOLS: frozenset[str] = frozenset({
    "list_activities",
    "get_activities_by_date",
    "get_activity",
    "get_activity_splits",
    "get_activity_typed_splits",
    "get_activity_hr_in_timezones",
    "get_activity_power_in_timezones",
    "get_user_summary",
    "get_stats",
    "get_sleep_data",
    "get_hrv_data",
    "get_training_readiness",
    "get_training_status",
    "get_body_battery",
    "get_stress_data",
    "get_steps_data",
    "get_resting_heart_rate",
    "get_vo2max",
    "get_lactate_threshold",
    "get_race_predictions",
    "get_gear",
})

_BLOCKED_TOOL_PREFIXES = ("delete_", "remove_", "upload_", "create_", "update_", "set_", "add_", "post_", "put_")


def _is_tool_allowed(tool_name: str, *, unlock_all: bool = False) -> bool:
    low = (tool_name or "").strip().lower()
    if not low or low.startswith(_BLOCKED_TOOL_PREFIXES):
        return False
    if unlock_all:
        return True
    return low in GARMIN_MCP_CURATED_TOOLS


def resolve_garmin_mcp_site_packages() -> Path | None:
    """Locate pre-installed ``garmin_mcp`` directory from container or dev setup."""
    candidates = []
    env_dir = os.getenv("GARMIN_MCP_PYTHONPATH", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path("/opt/garmin-mcp"))
    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(repo_root / "development" / "garmin-mcp")
    for cand in candidates:
        if cand.exists() and (cand / "garmin_mcp").exists():
            return cand
    return None


async def _stdio_list_tools(tokens_dir: Path, site_dir: Path) -> list[dict[str, Any]]:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = dict(os.environ)
    env["GARMINTOKENS"] = str(tokens_dir)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{site_dir}{os.pathsep}{existing_pp}" if existing_pp else str(site_dir)

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "garmin_mcp"],
        env=env,
    )
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            res = await session.list_tools()
            return [
                {
                    "name": t.name,
                    "description": getattr(t, "description", "") or "",
                    "inputSchema": getattr(t, "inputSchema", {}) or {},
                }
                for t in res.tools
            ]


async def _stdio_call_tool(tokens_dir: Path, site_dir: Path, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = dict(os.environ)
    env["GARMINTOKENS"] = str(tokens_dir)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{site_dir}{os.pathsep}{existing_pp}" if existing_pp else str(site_dir)

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "garmin_mcp"],
        env=env,
    )
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            res = await asyncio.wait_for(
                session.call_tool(tool_name, arguments),
                timeout=GARMIN_MCP_TOOL_TIMEOUT_S,
            )
            texts = [getattr(c, "text", "") for c in (getattr(res, "content", None) or []) if getattr(c, "text", "")]
            combined = "\n".join(texts).strip()
            if not combined:
                return {"status": "ok", "data": None}
            try:
                return json.loads(combined)
            except Exception:
                return {"raw_text": combined[:12000]}


def _http_call(method_path: str, payload: dict[str, Any]) -> dict[str, Any]:
    base_url = os.getenv("GARMIN_MCP_URL", "").strip().rstrip("/")
    token = os.getenv("GARMIN_MCP_HTTP_TOKEN", "").strip()
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with httpx.Client(timeout=GARMIN_MCP_TOOL_TIMEOUT_S) as client:
        resp = client.post(f"{base_url}{method_path}", json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json() or {}


def list_garmin_mcp_tools(
    config: Any,
    repo: Any,
    *,
    profile_id: int = 1,
    unlock_all: bool = False,
) -> list[dict[str, Any]]:
    """Discover filtered read-only Garmin MCP tools without fallback to Kinetiqo MCP."""
    tokens_dir = materialize_garmintokens(config, repo, profile_id=profile_id)
    if tokens_dir is None:
        raise RuntimeError(
            "Garmin MCP is selected as AI Data Source, but Garmin Connect is not connected."
        )

    http_url = os.getenv("GARMIN_MCP_URL", "").strip()
    if http_url:
        data = _http_call("/tools/list", {})
        raw_tools = data.get("tools") or []
    else:
        site_dir = resolve_garmin_mcp_site_packages()
        if site_dir is None:
            raise RuntimeError(
                "Garmin MCP server package is not installed. Run development/download-garmin-mcp.py or use the Docker image."
            )
        raw_tools = asyncio.run(_stdio_list_tools(tokens_dir, site_dir))

    return [
        t for t in raw_tools
        if _is_tool_allowed(str(t.get("name") or ""), unlock_all=unlock_all)
    ]


def execute_garmin_mcp_tool(
    config: Any,
    repo: Any,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    profile_id: int = 1,
    unlock_all: bool = False,
) -> dict[str, Any]:
    """Execute one Garmin MCP read-only tool cleanly under a 30s timeout."""
    if not _is_tool_allowed(tool_name, unlock_all=unlock_all):
        return {
            "error": f"Tool '{tool_name}' is not permitted under current Garmin MCP read-only policy.",
            "status": "forbidden",
        }

    tokens_dir = materialize_garmintokens(config, repo, profile_id=profile_id)
    if tokens_dir is None:
        return {
            "error": (
                "Garmin MCP is selected as the AI data source, but Garmin Connect is not connected. "
                "Connect Garmin in Sync Options or switch AI Data Source to Kinetiqo MCP."
            ),
            "status": "unavailable",
        }

    try:
        http_url = os.getenv("GARMIN_MCP_URL", "").strip()
        if http_url:
            result = _http_call("/tools/call", {"name": tool_name, "arguments": arguments})
        else:
            site_dir = resolve_garmin_mcp_site_packages()
            if site_dir is None:
                return {
                    "error": "Garmin MCP server package is not installed.",
                    "status": "unavailable",
                }
            result = asyncio.run(_stdio_call_tool(tokens_dir, site_dir, tool_name, arguments))
        return result
    finally:
        try:
            writeback_refreshed_garmintokens(config, repo, profile_id=profile_id, tokens_dir=tokens_dir)
        except Exception as wb_err:
            logger.debug("Non-fatal GARMINTOKENS writeback failure: %s", wb_err)
