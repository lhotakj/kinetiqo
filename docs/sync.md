# Real-Time Synchronization Engine & Architecture

> **Document Path**: `docs/sync.md`  
> **Code Scope**: `src/kinetiqo/sync.py`, `src/kinetiqo/multi_sync.py`, `src/kinetiqo/scheduler.py`, `src/kinetiqo/web/progress.py`, `src/kinetiqo/web/templates/sync.html`  
> **Concepts Source**: [docs/concepts/garmin-sync.md](concepts/garmin-sync.md)  
> **Summary**: Unified multi-provider ETL orchestrator coordinating Garmin bidirectional sync, read-only Strava ingestion, historical weather, AI agent evaluation, SSE progress streaming, and DB-locked cron scheduling.

---

## 1. Functional Overview

- **Multi-Provider Execution Pipeline**: Coordinates 5 independent steps — `Garmin → Kinetiqo`, `Strava → Kinetiqo` (one-way download), `Kinetiqo → Garmin` (latest-to-earliest outbound FIT/metadata backport), `Add weather info`, and `Run agent` (AI enrichment) — in the user-configured `sync_order` persisted under `profile.sync_settings_json` and respected across Web UI, CLI, MCP, and Scheduler runs.
- **Two-Column Sync Page & Read-Only Sync Order**: Both `/fastsync` and `/fullsync` split the top panel into a read-only **Sync Order** workflow card (`#sync-directions-summary`, stacked top-to-bottom with Visual Crossing logo, matching colored step badges/arrows, and harmonized `Active` status pills) on the left and **Sync Controls** (`#sync-controls-panel`) on the right.
- **Fast Sync vs. Full Sync (Unified Time Window)**:
  - **Fast Sync**: Computes a single pre-sync time window (`_compute_sync_after_window()`, starting at `day prior to latest` minus midnight rounding) and applies it uniformly across Strava ingestion, Garmin inbound/outbound (`garmin_to_kinetiqo` and `kinetiqo_to_garmin`), `Add weather info`, and `Run agent`.
  - **Full Sync**: Full-history or `--period` / `limit_days` reconciliation updating metadata, missing streams, trophies, and database statistics across the same shared window (`No Limit` runs full history).
- **Real-Time SSE Streaming & Cancellation**: Live single-line structured log output pushed over Server-Sent Events (`/api/sync/stream/<job_id>`), including inline failure reasons on outbound Garmin uploads (`-> failed (<reason>)`), safe mid-run cancellation (`/api/sync/stop/<job_id>`), and PostgreSQL/MySQL/Firebird execution locking (`sync_execution_lock`).

---

## 2. Technical Details & Architecture

### Pipeline & Normalized Log Format
1. **Garmin Inbound Pre-Sync** (`Garmin -> Kinetiqo`, when Garmin enabled & connected)
2. **Strava Summary & Stream Discovery** (when Strava enabled; maps `strava_activity_id -> internal id` via `get_synced_strava_id_map()`)
3. **Weather Enrichment & AI Agent Evaluation** (`enrich_activity_weather()`, `_retrigger_ai_agents()`, `_update_strava_description()`)
4. **Verified KOMs & Segment Trophy Scan**
5. **Garmin Outbound Backport** (`Kinetiqo -> Garmin` FIT upload & metadata push)
6. **Database Statistics Refresh** (`update_statistics()` on full sync)

Per-activity progress output uses normalized status tags:
```text
[{i}/{total}] ({percent}%) {name} ({sport}){trophies}{desc_status} [agent-<name>: <status>] [weather: <status>]
```
- `{desc_status}`: `| Strava description updated`, `| Skipping Strava description update`, or `| Strava description deferred: weather unavailable`.
- `[agent-<name>: <status>]`: `cache`, `refreshed`, `error kept cached`, or `error`.
- `[weather: <status>]`: `cache`, `refreshed`, `deferred`, `error - indoor activity`, `error - no GPS route`, or `error`.

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Unified Sync Service | `src/kinetiqo/sync.py` | `SyncService`, `sync()`, `_compute_sync_after_window()`, `_run_garmin_direction_step()`, `_run_weather_step()`, `_run_agent_step()` |
| Bidirectional Coordinator | `src/kinetiqo/multi_sync.py` | `MultiProviderSyncCoordinator`, `_ingest_provider()`, `_run_kinetiqo_to_garmin()`, `_is_non_retryable_upload_error()` |
| DB-Locked Scheduler | `src/kinetiqo/scheduler.py` | `SyncScheduler`, `evaluate_once()`, `cron_matches()` |
| SSE Progress & Job Store | `src/kinetiqo/web/progress.py`, `src/kinetiqo/web/app.py` | `sync_execution_lock`, `_build_sync_flow_summary()`, `/sync/start/<type>` |
| Sync & Options Templates | `src/kinetiqo/web/templates/sync.html`, `src/kinetiqo/web/templates/sync_options.html` | `#sync-directions-summary`, SSE stream viewer, two-column Sync Order & header toggles |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/fastsync`, `/fullsync` | GET | Render Sync UI with active direction flow banner and weather/AI toggles |
| `/sync/start/<type>` | POST | Start asynchronous `fast` or `full` sync job and connect SSE container |
| `/api/sync/stream/<job_id>` | GET | Replay & stream SSE progress log events |
| `/api/sync/stop/<job_id>` | POST | Signal active job cancellation |
| `/logs` | GET | Inspect persisted sync audit logs |

```bash
python src/kinetiqo.py sync --fast-sync
python src/kinetiqo.py sync --full-sync --period 30d
python src/kinetiqo.py scheduler --once
```

---

## 5. Known Issues, Limitations & Operational Notes

- **Mutual Exclusion Locks**: `SyncService.sync()` acquires lock key `'global'` while `MultiProviderSyncCoordinator.run()` acquires `'sync_execution'` in `sync_execution_lock` (preventing concurrent syncs from colliding without deadlocking coordinated sub-calls).
- **End-to-End Cancellation (`Stop Sync`)**: `/api/sync/stop/<job_id>` (backed by `sync_jobs.cancel_requested`, `data-sync-job-id` on `#start-sync-btn`/`#sync-log-area`, and `/api/sync/stop` fallback) propagates `should_stop()` across Garmin inbound, Strava ingestion/KOM backfill, weather enrichment, and Garmin outbound loops.
- **Provider-Specific Details**: Dedicated documentation for Garmin and Strava flows lives in [docs/sync-garmin.md](sync-garmin.md) and [docs/sync-strava.md](sync-strava.md).

---

## 6. Visual Artifacts & Related Docs

- Activity Sync Progress: `docs/activities-sync.webp`
- Provider Guides: [docs/sync-garmin.md](sync-garmin.md), [docs/sync-strava.md](sync-strava.md)
- Related Guides: [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md), [docs/weather.md](weather.md), [docs/cli.md](cli.md)
