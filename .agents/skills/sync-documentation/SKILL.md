---
name: sync-documentation
description: Automatically audits and synchronizes Kinetiqo documentation across docs/, docs/usage.md, and README.md after every functional change, enforcing the standardized 6-section template and separating active docs from historical plans in docs/concepts/.
---

# Kinetiqo Automatic Documentation Synchronization Skill

This skill enforces strict, automatic synchronization between Kinetiqo codebase changes and the project's live documentation across `docs/*.md` and `README.md`.

Whenever an AI coding agent implements, modifies, moves, or fixes any user-facing feature, UI control, web route, API endpoint, CLI command/flag, configuration variable, database schema, or known operational constraint, it **MUST automatically update the matching `docs/<feature>.md` (and `README.md` if needed) BEFORE completing the task**.

---

## 1. Documentation Hierarchy & Rules

1. **`README.md` (Landing Hub & Showcase)**:
   - Remains concise (~150–250 lines) as the landing hub and navigation table.
   - Summarizes features briefly and links directly to `docs/<feature>.md`.

2. **`docs/*.md` (Authoritative Live Product Documentation)**:
   - Documents the **latest implemented codebase**, never stale designs.
   - Must strictly adhere to the **Standardized 6-Section Template** in Section 3 below (matching metadata header, `1. Functional Overview` first, `2. Technical Details & Architecture`, `3. Implementation Details & Code Map`, `4. Web UI, Routes, CLI & Configuration`, `5. Known Issues, Limitations & Operational Notes`, `6. Visual Artifacts & Related Docs`).

3. **`docs/concepts/*.md` (Design Origins & Historical Plans Only)**:
   - `docs/concepts/` holds original design specs, plans, mathematical notes, and interrogation archives used as **input sources** for implementation — **never** treat `docs/concepts/` as live end-user documentation, and never place active feature guides there.
   - Link back to relevant `docs/concepts/<name>.md` in the `Concepts Source` metadata header and Section 6.

4. **`docs/usage.md` (Central Deployment & Environment Reference)**:
   - Single authoritative guide for Docker, Docker Compose, native Python execution, reverse proxies, and `.env` variables.

---

## 2. Automatic Code-to-Doc Triggers

| Code Area Modified | Documentation Target(s) to Synchronize |
|---|---|
| `src/kinetiqo/garmin/`, `fit/`, `multi_sync.py`, `matching.py`, `conflict.py`, `sync_settings.py`, `scheduler.py` | `docs/sync-garmin.md` and `docs/sync.md` |
| `src/kinetiqo/strava.py`, `providers/strava_adapter.py`, `profile_sync.py`, `koms.py` | `docs/sync-strava.md` and `docs/sync.md` |
| `src/kinetiqo/sync.py`, `web/progress.py`, `web/templates/sync.html`, `sync_options.html` | `docs/sync.md`, `docs/sync-garmin.md`, and `docs/sync-strava.md` |
| `src/kinetiqo/strava_description.py`, `workout_summary.py`, template/AI agent settings | `docs/UPDATE_STRAVA.md` and `docs/AI.md` |
| `src/kinetiqo/web/templates/activities.html`, `db/search_builder.py` | `docs/activities.md` |
| `src/kinetiqo/web/templates/activity_detail.html`, `analytics/activity_summary.py` | `docs/activity-detail.md` |
| `src/kinetiqo/web/templates/map.html`, `gps_simplify.py` | `docs/maps.md` |
| `src/kinetiqo/web/templates/poster.html`, `poster_filters.py`, `renderers/poster_renderer.py` | `docs/poster.md` |
| `src/kinetiqo/web/templates/stats.html`, `stats.py`, `renderers/stats_renderer.py` | `docs/mega-stats.md` |
| `src/kinetiqo/web/templates/fondo_o_meter.html`, `fondo_o_meter.py`, `renderers/fondo_renderer.py` | `docs/FONDO_O_METER.md` |
| `src/kinetiqo/analytics/fitness.py`, `web/fitness.py`, `fitness.html` | `docs/fitness.md` |
| `src/kinetiqo/analytics/power.py`, `vo2max.py`, `powerskills.html`, `ftp.html`, `vo2max.html` | `docs/power.md` and `docs/ftp-vo2max.md` |
| `src/kinetiqo/web/templates/profile.html`, goal APIs/tables | `docs/goals.md` |
| `src/kinetiqo/weather.py` | `docs/weather.md` |
| `src/kinetiqo/chat/` | `docs/AI.md` (and run `sync-ai-documentation`) |
| `src/kinetiqo/mcp/` | `docs/MCP.md` |
| `src/kinetiqo/cli.py` | `docs/cli.md` |
| `src/kinetiqo/config.py`, `Dockerfile*`, `docker-compose.yml` | `docs/usage.md` (plus feature docs) |
| `src/kinetiqo/db/` | `docs/DATABASE.md` |

---

## 3. Standardized `docs/*.md` Template (Mandatory)

Every file in `docs/*.md` MUST use this exact header and section hierarchy:

```markdown
# <Feature / Document Title>

> **Document Path**: `docs/<filename>.md`  
> **Code Scope**: `<primary src paths and templates>`  
> **Concepts Source**: [docs/concepts/<spec>.md](concepts/<spec>.md) *(or `None — implemented directly`)*  
> **Summary**: <One-sentence summary of the live implementation.>

---

## 1. Functional Overview
- User-facing capabilities, workflows, and behaviors matching the latest code.

---

## 2. Technical Details & Architecture
- Algorithms, state/caching, schema, security, conflict rules, or equations.

---

## 3. Implementation Details & Code Map
- Table of concrete Python modules, classes, functions, Jinja2 templates, and JS helpers.

---

## 4. Web UI, Routes, CLI & Configuration
- Web routes / API endpoints table (`URL Route / Endpoint | Method | Purpose`).
- UI controls, `localStorage` keys, CLI commands, and environment variables.

---

## 5. Known Issues, Limitations & Operational Notes
- Documented constraints, provider rate limits, non-goals, and operational caveats verified against code.

---

## 6. Visual Artifacts & Related Docs
- Screenshot assets (`docs/*.webp`) and links to related `docs/*.md` / `docs/concepts/*.md`.
```

---

## 4. Verification Checklist (Execute Before Completing Any Functional Change)

1. Confirm every modified behavior, UI panel relocation, route, CLI flag, or env var is reflected accurately in the corresponding `docs/*.md` file(s).
2. Confirm no new `docs/*.md` file omits the metadata header or any of Sections 1–6.
3. Confirm `README.md` links cleanly to any newly added `docs/<feature>.md` guide.
4. Ensure all updated markdown files use Unix LF (`\n`) line endings and cite only verified file paths, routes, symbols, and flags observed in the codebase.
