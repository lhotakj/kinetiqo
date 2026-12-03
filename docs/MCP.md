# Model Context Protocol (MCP) User Guide

> **Document Path**: `docs/MCP.md`  
> **Code Scope**: `src/kinetiqo/mcp/server.py`, `src/kinetiqo/mcp/contracts.py`, `src/kinetiqo/mcp/prompts.py`, `src/kinetiqo/mcp/resources.py`, `src/kinetiqo/mcp/tools/`  
> **Concepts Source**: [docs/concepts/mcp-concept.md](concepts/mcp-concept.md)  
> **Summary**: FastMCP server exposing 32 read-only tools by default (36 with mutation gates) across STDIO, SSE, and Streamable HTTP transports for Claude Desktop, Antigravity IDE, Cursor, and OpenClaw.

---

## 1. Functional Overview

- **Privacy-First Local Warehouse Integration**: Exposes workout search, 1 Hz streams, MMP power curves, NP/IF/TSS workout structure, CTL/ATL/TSB fitness, weather snapshots, verified KOMs/trophies, and Playwright artifact exports directly to MCP clients without third-party cloud intermediaries.
- **32 Read-Only Tools by Default (+4 Gated Mutations)**: Mutating tools (`kinetiqo_trigger_sync`, `kinetiqo_update_athlete_profile`, `kinetiqo_update_training_goals`, `kinetiqo_update_strava_description`) stay absent from the tool registry unless explicit environment flags (`=1`) are set.
- **13 Pre-Packaged Coaching Prompts**: Built-in prompts (`post_ride_debrief`, `sync_and_update_strava`, `race_readiness_assessment`, `poster_creative_director`, `weekly_training_review`, `endurance_recovery_advisor`, `season_power_audit`, `training_habit_and_volume_profile`, `aerobic_decoupling_and_efficiency`, `ftp_breakthrough_and_power_zones_audit`, `training_stress_and_overreaching_check`, `cadence_and_pedaling_efficiency_analysis`, `interval_session_quality_audit`).
- **Dual MCP Modes & Garmin Coexistence**: Containers bundle `taxuspt/garmin_mcp` alongside Kinetiqo FastMCP; global `ai_data_source` routing strictly selects between `garmin_mcp` and `kinetiqo_mcp` with zero fallback.

---

## 2. Technical Details & Architecture

- **Protocol Isolation**: All logging strictly writes to `stderr`, keeping `stdout` clean for STDIO JSON-RPC frames.
- **Internal-ID Resolution**: `kinetiqo_update_strava_description` and activity-scoped tools accept internal `activities.id` and resolve `strava_activity_id` automatically (failing cleanly on Garmin-only workouts for Strava writes).
- **Transports Supported**: `stdio` (default), `sse` (`http://0.0.0.0:8000/sse`), and `streamable-http`.
- **Verification**:
  - Smoke test: `python -c "import sys, asyncio; sys.path.insert(0,'src'); from kinetiqo.config import Config; from kinetiqo.mcp.server import create_mcp_server; print(len(asyncio.run(create_mcp_server(Config()).list_tools())))"`
  - MCP Inspector: `npx @modelcontextprotocol/inspector python src/kinetiqo.py mcp`
  - Unit suite: `python -m pytest -o pythonpath=src tests/test_mcp_contracts.py tests/test_mcp_tools.py tests/test_mcp_server.py tests/test_cli_mcp.py tests/test_mcp_sse.py -v`

---

## 3. Implementation Details & Code Map

| Component | Path | Purpose |
|---|---|---|
| Server Factory & Registry | `src/kinetiqo/mcp/server.py`, `utils.py` | `create_mcp_server()`, transport bootstrap, gate checks |
| Contracts & Prompts | `src/kinetiqo/mcp/contracts.py`, `prompts.py`, `resources.py` | Pydantic tool schemas, 13 coaching prompts, resource URIs |
| Tool Modules | `src/kinetiqo/mcp/tools/` | `activities.py`, `telemetry.py`, `physiology.py`, `achievements.py`, `weather.py`, `generator.py`, `operations.py` |

---

## 4. Web UI, Routes, CLI & Configuration

### CLI Invocation & Client Setup
```bash
# Run STDIO MCP (Claude Desktop, Antigravity IDE, Cursor, OpenClaw)
python src/kinetiqo.py mcp

# Run SSE server (port 8000)
python src/kinetiqo.py mcp --transport sse --host 0.0.0.0 --port 8000

# Run Streamable HTTP transport
python src/kinetiqo.py mcp --transport streamable-http --port 8000
```

- **Docker Image**: `kinetiqo/web-mcp:latest` runs Web UI (`4444`) + scheduler + FastMCP SSE (`8000/sse`) with Chromium installed for visual exports.
- **SSE Client JSON (`http://localhost:8000/sse`)**:
  ```json
  { "mcpServers": { "kinetiqo": { "url": "http://localhost:8000/sse" } } }
  ```

### Security & Mutation Environment Variables
| Environment Variable | Default | Enabled Tools |
|---|---|---|
| `ENABLE_MCP` | `0` | Enable concurrent FastMCP SSE server inside Docker |
| `MCP_TRANSPORT` / `MCP_HOST` / `MCP_PORT` | `stdio` / `0.0.0.0` / `8000` | Transport binding settings |
| `KINETIQO_MCP_ALLOW_SYNC` | `0` | Enables `kinetiqo_trigger_sync` |
| `KINETIQO_MCP_ALLOW_PROFILE_WRITE` | `0` | Enables `kinetiqo_update_athlete_profile`, `kinetiqo_update_training_goals` |
| `KINETIQO_MCP_ALLOW_STRAVA_WRITE` | `0` | Enables `kinetiqo_update_strava_description` (requires `activity:write`) |

---

## 5. Known Issues, Limitations & Operational Notes

- **Write Tools Hidden by Default**: Mutating tools never appear in `list_tools()` unless the explicit `KINETIQO_MCP_ALLOW_*` flag is `1`.
- **Clean SIGINT Shutdown**: Catching `Ctrl+C` cleanly stops worker/server threads without emitting corrupt `stdout` JSON frames.

---

## 6. Visual Artifacts & Related Docs

- Architectural Specification: [docs/concepts/mcp-concept.md](concepts/mcp-concept.md)
- AI Chat & Multi-Provider Routing: [docs/AI.md](AI.md)
- Garmin Integration & MCP Bridge: [docs/sync-garmin.md](sync-garmin.md)
- Deployment & Docker Reference: [docs/usage.md](usage.md)
