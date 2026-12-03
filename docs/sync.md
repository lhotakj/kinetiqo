# Real-Time Synchronization Engine & Architecture

> **Document Path**: `docs/sync.md`  
> **Code Scope**: `src/kinetiqo/sync.py`, `src/kinetiqo/multi_sync.py`, `src/kinetiqo/scheduler.py`, `src/kinetiqo/web/progress.py`, `src/kinetiqo/web/templates/sync.html`  
> **Concepts Source**: [docs/concepts/garmin-sync.md](concepts/garmin-sync.md)  
> **Summary**: Unified multi-provider ETL orchestrator coordinating Garmin bidirectional sync, read-only Strava ingestion, historical weather, AI agent evaluation, SSE progress streaming, and DB-locked cron scheduling.

---

## 1. Functional Overview

- **Multi-Provider Execution Pipeline**: Coordinates 6 independent steps — `Garmin → Kinetiqo`, `Strava → Kinetiqo` (one-way download), `Kinetiqo → Garmin` (latest-to-earliest outbound FIT/metadata backport), `Add weather info`, `Run agent` (AI enrichment), and `Update Strava description` — in the user-configured `sync_order` persisted under `profile.sync_settings_json` and respected across Web UI, CLI, MCP, and Scheduler runs.
- **Split 1/3 + 2/3 Sync Page & Step Levers**: Both `/fastsync` and `/fullsync` use a responsive `.sync-page-grid` layout: the **left column (1/3 width)** combines **Sync Controls** (`#sync-controls-panel`) and the vertical **Sync Order** workflow (`#sync-directions-summary` / `#sync-flow-active-list`, displaying `START` → steps → `END` flow arrows shared via `sync_workflow.js` / `common.css` without a redundant `Sync Order` subheader or `Garmin: <account>` label), while the **right column (2/3 width)** hosts the **Sync Status** SSE log progress panel (`#sync-status-panel`, `#sync-log-area`, `.sync-log-scroll`) with horizontal overflow truncation (`...`). Each active workflow card on the Sync page includes an on/off lever toggle (`step_enabled` in `sync_settings_json`, Web UI only — CLI always runs saved settings without lever flags), inline per-step options without divider lines or `Active` lozenges, a live glowing highlight while executing (`#sync-step-states-marker`), and total step duration (`.sync-step-duration`) pinned to the fixed bottom-right corner of the card clear of levers and inline checkboxes. Per-step flags — `Add weather info` (`Skip on Full Sync`, `Overwrite cached weather`), `Run agent` (`Retrigger AI agents`), and `step_enabled` — are stored in the user profile (`sync_settings_json`), lock while a sync job is running, and automatically unlock when sync finishes via `syncRunningStateFromDom()`, `htmx:oobAfterSwap`, and `htmx:sseClose`.
- **Fast Sync vs. Full Sync (Unified Time Window)**:
  - **Fast Sync**: Computes a single pre-sync time window (`_compute_sync_after_window()`, starting at `day prior to latest` minus midnight rounding) and applies it uniformly across Strava ingestion, Garmin inbound/outbound (`garmin_to_kinetiqo` and `kinetiqo_to_garmin`), `Add weather info`, and `Run agent`.
  - **Full Sync**: Full-history or `--period` / `limit_days` reconciliation updating metadata, missing streams, trophies, and database statistics across the same shared window (`No Limit` runs full history).
- **Real-Time SSE Streaming & Cancellation**: Live single-line structured log output pushed over Server-Sent Events (`/api/sync/stream/<job_id>`), including inline failure reasons on outbound Garmin uploads (`-> failed (<reason>)`), safe mid-run cancellation (`/api/sync/stop/<job_id>`), and PostgreSQL/MySQL/Firebird execution locking (`sync_execution_lock`).

---

## 2. Technical Details & Architecture

### Pipeline & Normalized Log Format
1. **Garmin Inbound Pre-Sync** (`Garmin -> Kinetiqo`, when Garmin enabled & connected)
2. **Strava Summary, Cross-Provider Matching & Stream Discovery** (when Strava enabled; maps `strava_activity_id -> internal id` via `get_synced_strava_id_map()`, matches unlinked Strava uploads against existing Garmin/local activities via `find_activity_match()`, merges metadata via `merge_activity_metadata_and_metrics()` and missing stream channels via `merge_stream_samples()`, or queues ambiguous candidates via `enqueue_match_review()`)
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
| Unified Sync Service | `src/kinetiqo/sync.py` | `SyncService`, `sync()`, `_compute_sync_after_window()`, `_step_begin()`, `_step_end()`, `_is_step_enabled()`, `_run_garmin_direction_step()`, `_strava_streams_to_sample_rows()`, `_build_strava_incoming_repo()`, `_run_weather_step()`, `_run_agent_step()`, `_run_update_strava_description_step()` |
| Bidirectional Coordinator | `src/kinetiqo/multi_sync.py` | `MultiProviderSyncCoordinator`, `_ingest_provider()`, `_run_kinetiqo_to_garmin()`, `_is_non_retryable_upload_error()` |
| DB-Locked Scheduler | `src/kinetiqo/scheduler.py` | `SyncScheduler`, `evaluate_once()`, `cron_matches()` |
| SSE Progress & Job Store | `src/kinetiqo/web/progress.py`, `src/kinetiqo/web/app.py` | `sync_execution_lock`, `_build_sync_flow_summary()`, `/sync/start/<type>`, `/api/sync-options/step-options` |
| Sync & Options Templates | `src/kinetiqo/web/templates/sync.html`, `src/kinetiqo/web/templates/sync_options.html`, `src/kinetiqo/web/static/js/sync_workflow.js`, `src/kinetiqo/web/static/css/common.css` | `#sync-directions-summary`, `#sync-flow-active-list`, `#sync-step-states-marker`, `syncRunningStateFromDom()`, `encodeMetadataRulePreset()`, `applyMetadataRulePreset()`, `computeStepAvailability()`, `kinetiqoRenderSyncWorkflowConnectors()`, `kinetiqoInitWorkflowStepOptions()`, `kinetiqoApplySyncStepStates()` |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/fastsync`, `/fullsync` | GET | Render 1/3 + 2/3 Sync UI with integrated Sync Controls, workflow step levers (`step_enabled`), live step highlighting, and 2/3 Sync Status log panel |
| `/api/sync-options/step-options` | PUT | Persist per-step workflow flags (`skip_on_full_sync`, `resync_weather`, `retrigger_ai_agents`) and Sync-page step levers (`step_enabled`) to user profile (returns `409` while a sync is running) |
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
