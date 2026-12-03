# Historical Activity Weather Enrichment

> **Document Path**: `docs/weather.md`  
> **Code Scope**: `src/kinetiqo/weather.py`, `src/kinetiqo/cli.py`, `src/kinetiqo/sync.py`, `src/kinetiqo/web/app.py`, `src/kinetiqo/web/templates/activities.html`, `src/kinetiqo/web/templates/sync.html`  
> **Concepts Source**: [docs/concepts/weather-concept.md](concepts/weather-concept.md)  
> **Summary**: Enriches outdoor GPS workouts with Visual Crossing historical hourly weather, route-relative headwind vectors, 15 km spatial caching, and multi-worker POSIX quota locking.

---

## 1. Functional Overview

- **True Historical Conditions**: Enriches eligible outdoor GPS activities during enabled syncs via the independent `Add weather info` workflow step (`add_weather_info` in **Sync Order**, displaying the Visual Crossing logo across Settings, Sync Options, and Sync pages) with hourly observations matching exact workout hours and route midpoints.
- **Monochromatic Skin-Adaptive Weather Column (`/activities`)**: Displays thermometer icon, min-max/steady temperature (`14-20°C` / `18°C`), condition icon (duration-weighted with severe condition promotion), rotated wind direction arrow, gusts (`>= 10 m/s` or `>= spd + 3 m/s`), and precipitation accumulations (`Rain (1.8mm)`).
- **Route-Relative Headwind Calculation**: Computes travel bearing from GPS track coordinates vs. wind vector direction to report headwind percentage.
- **Privacy-First Zero Coordinate Persistence**: Coordinates are transmitted transiently to Visual Crossing in UTC and never stored in weather JSON documents, logs, or MCP/AI payloads.
- **Workflow Single Source of Truth & Quota Safeguards**: Weather enrichment runs whenever `Add weather info` (`add_weather_info`) is present in **Active Workflow** (`sync_order`). Its step flags — `Skip on Full Sync` (default `true`, protecting the 1,000/day Visual Crossing quota) and `Overwrite cached weather` (`resync_weather`, default `false`) — are stored permanently in the user profile (`SyncSettings.step_options.add_weather_info`) and editable on both `/sync-options` and `/fastsync` / `/fullsync` (read-only while a sync is running). When `VISUAL_CROSSING_API_KEY` is unset, `Add weather info` is locked in Available Actions and server sync endpoints skip weather enrichment.

---

## 2. Technical Details & Architecture

- **15 km Spatial Proximity Cache**: Stored hourly observations in PostgreSQL/MySQL/Firebird share weather across multiple workouts in the same area and hour with zero extra API calls.
- **Multi-Worker Rate-Limit Lock**: `WEATHER_RATE_LIMIT_STATE` shares quota exhaustion (`X-RateLimit-Remaining: 0` or HTTP `429`) via POSIX shared memory (`/dev/shm` with filesystem fallback) across all Gunicorn workers until **00:00 UTC**, automatically skipping remaining weather lookups cleanly without failing activity sync.
- **Visual Crossing Timeline Allowance**: Free tier provides **1,000 free records/day** (resetting at 00:00 UTC; register at [visualcrossing.com/weather-api](https://www.visualcrossing.com/weather-api)).

### Normalized Sync Status Tags
- `[weather: cache]` — Loaded from stored local DB weather without external API calls.
- `[weather: refreshed]` — Retrieved hourly weather from Visual Crossing and persisted to DB.
- `[weather: deferred]` — Daily quota exhausted, GPS route missing sample, or template deferred.
- `[weather: error - indoor activity]` — Indoor/virtual sport (`VirtualRide`, `Treadmill`, etc.).
- `[weather: error - no GPS route]` — No GPS stream or `start_latlng` available.
- `[weather: error]` — Weather API or processing error.

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Weather Core & Headwind Math | `src/kinetiqo/weather.py` | `build_activity_weather()`, `extract_weather_summary()`, `fetch_visual_crossing_hour()`, `WEATHER_RATE_LIMIT_STATE` |
| Sync Workflow Step | `src/kinetiqo/sync.py` | `_run_weather_step()`, `enrich_activity_weather()` |
| Settings & Sync Templates | `src/kinetiqo/web/templates/settings.html`, `sync_options.html`, `sync.html` | `img/visual_crossing_logo.png`, `#weather-info`, `add_weather_info` |
| Repository Cache & Summaries | `src/kinetiqo/db/repository.py`, `postgresql.py`, `mysql.py`, `firebird.py` | `load_weather_cache()`, `upsert_activity_weather()`, `update_activity_weather_summary()` |
| MCP Weather Tool | `src/kinetiqo/mcp/tools/weather.py` | `kinetiqo_get_activity_weather` |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/activities` | GET | Grid with toggleable, numerically sortable (`weather-temp`) Weather column |
| `/api/activities` | GET | Includes structured `weather` telemetry payload per workout |
| `/fastsync`, `/fullsync` | GET | Displays `Add weather info` step card with profile-persisted `Skip on Full Sync` & `Overwrite cached weather` flags |
| `/api/sync-options/step-options` | PUT | Persists `add_weather_info` and `run_agent` step flags to `profile.sync_settings_json` (read-only `409` during sync) |
| `/sync/start/<type>` | POST | Launches sync resolving weather & resync behavior from `SyncSettings` |

```bash
# Backfill scalar weather columns from cached raw JSON
python src/kinetiqo.py backfill-weather --batch-size 500
```

| Variable | Type | Default | Description |
|---|---|---|---|
| `VISUAL_CROSSING_API_KEY` | String | `""` | Optional Visual Crossing Timeline API key (kept strictly server-side) |

---

## 5. Known Issues, Limitations & Operational Notes

- **No On-Demand Web Weather Fetching**: Web UI and MCP endpoints read stored weather strictly from DB (`weather` table / `activities` summary columns) and never make live external weather requests.
- **Outdoor GPS Requirement**: Indoor trainers and workouts lacking GPS streams are skipped cleanly (`skipped_indoor` / `skipped_no_gps`).

---

## 6. Visual Artifacts & Related Docs

- Architectural Specification: [docs/concepts/weather-concept.md](concepts/weather-concept.md)
- Description Placeholders (`{{weather-*}}`): [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md)
- Synchronization & MCP: [docs/sync.md](sync.md), [docs/MCP.md](MCP.md)
