# Kinetiqo AI Chat & Named Description Agents

> **Document Path**: `docs/AI.md`  
> **Code Scope**: `src/kinetiqo/chat/`, `src/kinetiqo/mcp/prompts.py`, `src/kinetiqo/web/templates/chat.html`, `src/kinetiqo/web/templates/settings.html`, `src/kinetiqo/web/app.py`  
> **Concepts Source**: [docs/concepts/ai-concept.md](concepts/ai-concept.md), [docs/concepts/ai-coach.md](concepts/ai-coach.md)  
> **Summary**: Self-hosted conversational endurance coach and named Strava description agent system supporting 10 AI providers, default/fallback cascading, Chart.js visual responses, and exclusive `garmin_mcp` / `kinetiqo_mcp` routing.

---

## 1. Functional Overview

- **Multi-Provider AI Chat (`/chat`)**: Connects **Google Gemini**, **OpenRouter AI**, **Vercel AI Gateway**, **Kilo AI Gateway**, **Poe**, **Ollama (Local)**, **Mistral AI**, **Anthropic Claude**, **PayPerQ**, and **MagnetAPI** via unified SSE streaming.
- **Exclusive Global AI Data Source Routing (`garmin_mcp` vs `kinetiqo_mcp`)**: Selected on `/sync-options`; enforces zero silent fallback between external Garmin wellness/sleep/activity MCP tools and Kinetiqo's local 32 read-only SQL/telemetry MCP tools.
- **Default Model (`★`) & Up to 3 Automated Fallbacks (`1`, `2`, `3`)**: Click-order failover transparently retries before emitting deltas if the primary model hits quota/rate limits or provider downtime.
- **Named Strava Description Agents (`{{agent-ai-<name>}}`)**: Specialized prompts in **Settings** (`+ Add Agent`, `Try this prompt with your activity` modal preview, non-destructive `--retrigger-ai-agents` cache preservation, `✨ Kinetiqo AI:` prefix). Agents receive stored Weather Service telemetry (ambient temperature, feels-like temperature, condition, wind, precipitation) rather than device/wrist sensor `average_temp` whenever weather data is available.
- **Rich Ergonomics & Chart.js Exports**: Interactive Chart.js 4.5.1 rendering across 18 chart types, `"Data used"` tool-provenance tracecards, real-time input/output token spend counter, prompt history autocomplete (`ArrowUp`/`ArrowDown`), `AbortController` live cancel, and `.md` / standalone `.html` downloads.

---

## 2. Technical Details & Architecture

### 2.1 Security & Isolation
- **Encrypted Credentials**: Provider API keys are encrypted at rest with **AES-256-GCM** (HKDF-SHA256) and never returned in HTML/JSON responses or logs.
- **Strict Read-Only Web Chat Gates**: `/chat` strictly excludes mutating MCP tools (sync trigger, FTP edits, Strava writes).
- **Explicit External MCP Write Gate**: `kinetiqo_update_strava_description` is available only when `KINETIQO_MCP_ALLOW_STRAVA_WRITE=1` is set and valid Strava client ID, client secret, and refresh-token credentials are configured. Missing credentials or a failed Strava request return an error rather than a false success.
- **Athlete Isolation**: All SQL queries scope strictly by `athlete_id = current_user.id`.

### 2.2 Supported Providers & Model Discovery
| Provider | Transport / Discovery | Key Highlights |
|---|---|---|
| **Google Gemini** | Official REST API + model discovery | Default `gemini-3.1-flash-lite`, long context, published token limits |
| **OpenRouter AI** | OpenAI-compatible curated list + live catalog lookup | Supports `:free` models (`google/gemma-4-26b-a4b-it:free`, `nvidia/nemotron-3.5-lightning:free`) |
| **Vercel AI Gateway** | OpenAI-compatible curated list (`ai-gateway.vercel.sh/v1`) | Fuzzy org-prefix suggestions (e.g. `kimi-k2.6` → `moonshotai/kimi-k2.6`) |
| **Kilo AI Gateway** | OpenAI-compatible curated list (`api.kilo.ai/api/gateway`) | Zero-markup BYOK + `kilo-auto/free` (262K context) |
| **Poe** | OpenAI-compatible curated bot handles (`api.poe.com/v1`) | Requires explicit bot handle + default star toggle |
| **Ollama (Local)** | Local/LAN OpenAI-compatible HTTP auto-discovery | Zero cloud egress; optional bearer token (`OLLAMA_HOST=0.0.0.0:11434`) |
| **Mistral AI** | Official REST API (`api.mistral.ai/v1`) auto-discovery | Filters out embed/moderation/OCR models |
| **Anthropic Claude** | Official Messages API (`api.anthropic.com/v1`) | Filters legacy Claude 1/2 models; 200K context |
| **PayPerQ** | OpenAI-compatible (`api.ppq.ai/v1`) auto-discovery | Prioritizes `auto` router and `autoclaw/eco` tiers |
| **MagnetAPI** | OpenAI-compatible (`api.magnetapi.org/v1`) auto-discovery | Prioritizes `power-ai` auto-router & frontier models |

### 2.3 Sport Taxonomy & Multi-Year Queries
- `sport_types=['cycling']` covers indoor + outdoor rides (8 cycling types); `['outdoor_cycling']` strictly excludes `VirtualRide`; `['indoor_cycling']` targets indoor trainers; similarly `['running']` / `['outdoor_running']` / `['indoor_running']`, `['walking']`, and `['swimming']`.
- Multi-year trend comparisons query year by year (`date_preset='<year>'`).

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Chat Core & Routing | `src/kinetiqo/chat/service.py`, `tools.py`, `agent_runner.py` | `ChatService`, `resolve_ai_data_source()`, `execute_chat_tool()`, `run_agent_prompt()` |
| Garmin MCP Bridge Client | `src/kinetiqo/chat/garmin_mcp_client.py` | `execute_garmin_mcp_tool()`, `list_garmin_mcp_tools()` (read-only allowlist, 30s timeout) |
| Provider Adapters | `src/kinetiqo/chat/providers/` | `gemini.py`, `openrouter.py`, `vercel.py`, `kilo.py`, `poe.py`, `ollama.py`, `mistral.py`, `anthropic.py`, `payperq.py`, `magnetapi.py` |
| Coaching Prompts | `src/kinetiqo/mcp/prompts.py` | 13 structured coaching workflows |
| UI Templates | `src/kinetiqo/web/templates/chat.html`, `settings.html` | SSE chat UI, Chart.js renderer, Agent Try modal (`#strava-agent-try-modal`) |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/chat` | GET | Render AI Chat dashboard |
| `/settings` | GET | Configure AI providers, default/fallback models, and Named Strava Agents |
| `/sync-options` | GET | Select exclusive global AI Data Source (`garmin_mcp` vs `kinetiqo_mcp`) |
| `/api/settings/ai/providers/<provider_id>` | GET, POST, DELETE | Parameterized AI provider/model CRUD + upstream key validation |
| `/api/profile/strava-agents/activities` | GET | Search candidate activities inside Agent Try dialog |
| `/api/profile/strava-agents/try` | POST | Dry-run named agent prompt against selected activity without saving/posting |

```bash
# Retrigger named AI agents cleanly during CLI sync
python src/kinetiqo.py sync --fast-sync --retrigger-ai-agents
```

- `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, and UI-stored provider keys populate Settings automatically; local `garmin_mcp` binaries install into `development/garmin-mcp/` via `python development/download-garmin-mcp.py`.
- Chat provider group collapse state persists in `localStorage` (`kinetiqo_chat_collapsed_providers`).

---

## 5. Known Issues, Limitations & Operational Notes

- **Unpublished Provider Rate Limits**: OpenRouter/Vercel/Kilo/PayPerQ/MagnetAPI quotas are only shown when explicitly returned in upstream metadata; otherwise Settings notes they are unpublished.
- **No Silent AI Source Fallback**: When `ai_data_source="garmin_mcp"` is active and Garmin is disconnected, `kinetiqo_mcp` tools remain blocked (`status: "forbidden"` / `"unavailable"`).
- **Non-Medical Notice**: All AI outputs are informational only; see [docs/AI-disclaimer.md](AI-disclaimer.md).

---

## 6. Visual Artifacts & Related Docs

- AI Concept & Architecture Specs: [docs/concepts/ai-concept.md](concepts/ai-concept.md), [docs/concepts/ai-coach.md](concepts/ai-coach.md)
- MCP Server Integration: [docs/MCP.md](MCP.md)
- Garmin MCP Coexistence: [docs/sync-garmin.md](sync-garmin.md)
- Safety Disclaimer: [docs/AI-disclaimer.md](AI-disclaimer.md)
