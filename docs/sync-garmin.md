# Garmin Synchronization & Bidirectional Bridge

> **Document Path**: `docs/sync-garmin.md`  
> **Code Scope**: `src/kinetiqo/garmin/`, `src/kinetiqo/fit/`, `src/kinetiqo/multi_sync.py`, `src/kinetiqo/matching.py`, `src/kinetiqo/conflict.py`, `src/kinetiqo/sync_settings.py`, `src/kinetiqo/scheduler.py`, `src/kinetiqo/web/templates/sync_options.html`, `src/kinetiqo/web/templates/sync.html`  
> **Concepts Source**: [docs/concepts/garmin-sync.md](concepts/garmin-sync.md)  
> **Summary**: Bidirectional Garmin Connect and Personal API synchronization providing FIT file ingestion/resampling, deterministic cross-provider matching, conflict resolution, and outbound FIT backporting.

---

## 1. Functional Overview

- **Bidirectional Warehouse Sync**:
  - **Garmin → Kinetiqo (Inbound)**: Ingests Garmin activities (summaries + native FIT files), resamples telemetry to 1 Hz canonical streams, enriches summary metrics from FIT payloads, and links/merges into Kinetiqo's warehouse before Strava ingestion runs.
  - **Kinetiqo → Garmin (Outbound Backport)**: Encodes valid FIT files from local activity streams and uploads local workouts missing `garmin_activity_id`, or pushes non-destructive metadata updates (`name`, `description`, `sport`) to matched Garmin Connect workouts.
- **Dual Integration Paths**:
  - **Unofficial Garmin Connect (SSO + MFA)**: Cookie-jar SSO login supporting `garmin.com` (Global) and `garmin.cn` (China), MFA verification, token expiry/validity reporting in Sync Options, OAuth1 → OAuth2 auto-renewal, FIT download/upload, metadata updates, and deletions.
  - **Official Garmin Personal API (Optional Primary Read)**: Read-only Health/Wellness/Activity Partner API client prioritized for activity listing/detail reads when enabled and configured with credentials.
- **Immutable FIT Policy**: Existing FIT files on Garmin Connect are never deleted and re-uploaded (`replace_existing_garmin_fit` is locked to `False`). Outbound uploads only target local activities without a `garmin_activity_id` (and not tombstoned as `deleted_at_target`).
- **Deterministic Matching & Manual Review**: Auto-links workouts across Garmin and Strava by start/end timestamps, sport family, duration, distance, and GPS start coordinates; borderline candidates are queued in `sync_match_review_queue` for manual decision on `/sync-options`.
- **In-App DB-Locked Cron Scheduler**: Evaluates 5-field cron schedules (`*/15 * * * *`) independently per provider under a distributed `sync_execution_lock` lease (`scheduler`).
- **MCP Bridge (`GARMINTOKENS`)**: Ephemeral AES-256-GCM decrypt-to-disk materialization for external `taxuspt/garmin_mcp` tooling with token rotation write-back and cleanup on disconnect.

---

## 2. Technical Details & Architecture

### 2.1 Execution Order, Time Frame & Provider Precedence
1. `SyncSettings.sync_order` (persisted in `profile.sync_settings_json`, default `["garmin_to_kinetiqo", "strava_to_kinetiqo", "kinetiqo_to_garmin", "add_weather_info", "run_agent"]`) controls the exact top-to-bottom execution order of active steps across `SyncService.sync()` (Web UI, CLI, MCP), `MultiProviderSyncCoordinator.iter_run()`, and `SyncScheduler`.
   - Default precedence runs `Garmin -> Kinetiqo` before Strava ingestion so native FIT telemetry establishes baseline activity identity, streams, and metrics first, followed by `Kinetiqo -> Garmin` backporting, `Add weather info` (Visual Crossing), and `Run agent` (AI enrichment).
   - **Shared Sync Window**: `SyncService.sync()` computes `sync_after_epoch` once up front (`_compute_sync_after_window()`) and passes `after_epoch=sync_after_epoch` to Garmin inbound (`garmin_to_kinetiqo`) and outbound (`kinetiqo_to_garmin`) steps, ensuring **Fast Sync** (~2–3 days from latest activity) and scoped **Full Sync** (`limit_days`) filter missing-activity uploads (`list_activities_missing_garmin(start_after=...)`) and outbound metadata pushes (`list_activities_for_matching(start_after=...)`) to the exact same window as Strava. (Standalone incremental scheduler runs without `after_epoch` fall back to `full_reconciliation_days` for inbound reads, and unlimited Full Sync scans all history.)
   - Outbound `Kinetiqo -> Garmin` FIT uploads (`list_activities_missing_garmin()`) and metadata updates always process eligible activities from **latest to earliest** (`ORDER BY start_date DESC`).
2. `MultiProviderSyncCoordinator.run()` acquires a named lease (`lock_key="sync_execution"`) in `sync_execution_lock` and executes enabled provider sync directions in `settings.sync_order`.

### 2.2 Credential Security & Token Lifecycle
- Credentials, OAuth1/OAuth2 bundles, and Personal API tokens are encrypted at rest in `provider_accounts` using **AES-256-GCM** (`derive_aes_key()` via PBKDF2-HMAC-SHA256, 120,000 iterations, salt `kinetiqo-garmin-credential-kdf-v1`, 96-bit `secrets` nonce, context AAD `kinetiqo:garmin:<profile_id>:<account_id>`).
- Key material resolves from `GARMIN_CREDENTIALS_KEY`, falling back to app `SECRET_KEY`.
- Connect SSO uses a multi-phase login (`oauth/embed` → login form → optional MFA prompt persisting serialized cookies/CSRF state between requests, retrying up to 2 attempts if ticket exchange returns transient HTTP 200 MFA challenge).
- Password & Personal API token UI fields mask saved secrets (`••••••••`) with a **Saved** badge and never send plaintext secrets back to the browser (`_extract_garmin_token_status()` returns expiry timestamps only).

### 2.3 FIT Parsing, Encoding & 1 Hz Normalization
- **Inbound FIT Parsing (`fit/parser.py`, `fit/resampler.py`)**: Extracts FIT summary fields (`sport`, `total_distance`, `total_timer_time`, `total_elapsed_time`, `total_ascent`, `avg_heartrate`, `avg_watts`, `normalized_power`, etc.), converts semicircles to WGS84 degrees, and resamples record messages onto a 1 Hz grid. FIT values take precedence over JSON summary values for physiological and telemetry fields.
- **Outbound FIT Encoding (`fit/encoder.py`, `fit/validator.py`)**: Builds valid binary FIT activity payloads (FileId, Event start/stop, Record streams, Lap, Session, Activity) mapped via `kinetiqo_to_garmin_fit_sport()`, validates headers/CRCs via `validate_fit_bytes()`, and before posting a FIT file checks existing Garmin activities via `GarminAdapter.find_existing_activities()` (with a secondary 180 s start-drift / `<= 5%` distance / `<= 15%` duration anti-duplication pass so Strava-sourced workouts already recorded by a Garmin watch link to the original Garmin activity and receive metadata updates instead of creating duplicate uploads). During metadata pushes (`# 2`), if a local activity lacks `description` while holding a `strava_activity_id`, `_run_kinetiqo_to_garmin()` backfills the description from Strava (`update_activity_description()`) and pushes it into Garmin Connect Notes (up to Garmin's 2,000-character limit alongside `activityId`), and `SyncService` also keeps `activities.description` synchronized whenever Strava detail/description updates run. If a stored `garmin_activity_id` returns HTTP 404 (e.g. after a duplicate is deleted on Garmin Connect), `_run_kinetiqo_to_garmin()` automatically searches for an existing matching Garmin activity to relink and update in place (or marks `deleted_at_target` if none exists). Asynchronous `uploadId` upload responses poll `/upload-service/upload/json/<id>` and retry attempts force-refresh remote matches before re-uploading. HTTP 409 duplicates strictly validate numeric Garmin IDs from `internalId`/`externalId`/`activityId` (never treating message text such as `"Duplicate Activity."` as an ID), fall back to matching remote Connect activities when no numeric ID is returned in the 409 body, self-heal legacy `'Duplicate Activity.'` placeholders via `clear_invalid_garmin_duplicate_links()`, mark already-owned duplicate local rows as `duplicate_at_target`, and link clean matches via `set_activity_garmin_link()` so outbound metadata pushes run automatically in the same pass. Deterministic upload errors (`GarminAuthError`, `FitValidationError`, `ValueError`/`TypeError`, or client HTTP 4xx status codes on `GarminApiError`) fail fast without exponential retry sleeps; `_extract_upload_failure_detail()` captures Garmin `detailedImportResult.failures` messages or response bodies, `_run_kinetiqo_to_garmin()` streams the error inline (`-> failed (<reason>)`), and `provider_activity_associations.last_error` is displayed in **Sync Options → Failed Garmin Uploads**.

### 2.4 Matching & Conflict Resolution
- **Cross-Provider Matching (`matching.py`)**: Supports `canonical_group` (using `_SPORT_FAMILY`), `exact_sport`, and `any` sport matching modes alongside `start_tolerance_seconds` (default `60s`), `end_tolerance_seconds` (default `120s`), `confidence_threshold` (default `0.85`), and `minimum_candidate_margin` (default `0.15`).
- **Conflict Policies (`conflict.py`, `sync_settings.py`)**:
  - Guarantees `NULL` or blank source values never overwrite populated local fields.
  - Supports per-direction rules for `garmin_to_kinetiqo` (default metadata=`source`, metrics=`source`, streams=`always_overwrite`, deletion=`keep`) and `kinetiqo_to_garmin` (default metadata=`source`, deletion=`keep`, `source_only_action="upload"`).
  - Deletion safety: When a linked Garmin activity is confirmed absent on Garmin (`deletion == "keep"`), `mark_garmin_deleted_at_target()` sets `garmin_sync_state = 'deleted_at_target'` to prevent endless re-upload loops unless the user explicitly resets retries.

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Adapter & Capabilities | `src/kinetiqo/garmin/adapter.py` | `GarminAdapter`, `list_activities()`, `find_existing_activities()`, `fetch_activity()`, `upload_activity()`, `update_metadata()` |
| Connect SSO & MFA Client | `src/kinetiqo/garmin/unofficial_connect.py` | `GarminUnofficialClient`, `start_login()`, `submit_mfa()`, `upload_fit()`, `_extract_upload_failure_detail()`, `download_fit()`, `GarminDuplicateError` |
| Personal API Client | `src/kinetiqo/garmin/personal_api.py` | `GarminPersonalApiClient`, `GarminApiError`, `GarminAuthError`, `GarminRateLimitError` |
| AES-256-GCM Crypto & Redaction | `src/kinetiqo/garmin/crypto.py` | `resolve_garmin_key_material()`, `encrypt_garmin_secret()`, `decrypt_garmin_secret()`, `redact_secrets()` |
| GARMINTOKENS MCP Bridge | `src/kinetiqo/garmin/mcp_bridge.py` | `materialize_garmintokens()`, `writeback_refreshed_garmintokens()`, `wipe_garmintokens_dir()` |
| FIT Pipeline & Validator | `src/kinetiqo/fit/` | `parse_fit()`, `resample_fit_1hz()`, `encode_fit()`, `validate_fit_bytes()` |
| Sport Mapping | `src/kinetiqo/providers/sport_mapping.py` | `garmin_to_kinetiqo_sport()`, `kinetiqo_to_garmin_fit_sport()` |
| Sync Coordinator | `src/kinetiqo/multi_sync.py`, `src/kinetiqo/db/repository.py` | `MultiProviderSyncCoordinator`, `build_garmin_adapter_from_account()`, `_run_kinetiqo_to_garmin()`, `_is_non_retryable_upload_error()`, `clear_invalid_garmin_duplicate_links()` |
| Matcher & Conflicts | `src/kinetiqo/matching.py`, `src/kinetiqo/conflict.py` | `find_activity_match()`, `merge_activity_metadata_and_metrics()`, `build_garmin_metadata_patch()` |
| Settings Schema | `src/kinetiqo/sync_settings.py` | `SyncSettings`, `GarminProviderSettings`, `KinetiqoToGarminDirectionSettings` |
| DB Scheduler | `src/kinetiqo/scheduler.py` | `SyncScheduler`, `cron_matches()`, `evaluate_once()` |
| Schema Migrations | `src/kinetiqo/db/migrations/` | `v001_profile_identity` – `v004_sync_settings`, `run_startup_migrations()` |

---

## 4. Web UI, Routes, CLI & Configuration

### Web Routes & API Endpoints
| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/sync-options` | GET | Render the Sync Options control center |
| `/api/sync-options` | GET, PUT | Retrieve or validate/persist `SyncSettings` + safe Garmin token status |
| `/api/sync-options/reset` | POST | Restore default `SyncSettings` |
| `/api/providers/garmin/connect/login` | POST | Start Connect SSO login; returns connected status or `mfa_required` token state |
| `/api/providers/garmin/connect/mfa` | POST | Complete Garmin Connect MFA challenge and persist encrypted OAuth tokens |
| `/api/providers/garmin/personal-api` | POST, DELETE | Store or clear encrypted Garmin Official Personal API Bearer/Refresh tokens |
| `/api/providers/garmin/test` | POST | Verify active Connect/Personal API session |
| `/api/providers/garmin/disconnect` | POST | Clear Garmin credentials/tokens and wipe ephemeral `GARMINTOKENS` |
| `/api/sync/match-review` | GET | List pending cross-provider match conflicts |
| `/api/sync/match-review/<id>/resolve` | POST | Approve linking or reject (`keep separate`) an ambiguous match |
| `/api/sync/failed-uploads` | GET | List failed outbound Garmin FIT uploads |
| `/api/sync/failed-uploads/<id>/retry` | POST | Reset failed retry counter to queue activity for next outbound pass |

### Web UI Controls (`/sync-options` & `/fastsync` / `/fullsync`)
- **Header Enable Toggle**: Top-left checkbox `#garmin-enabled` on the **Garmin Connection** card visually dims `#garmin-card-body` when disabled and updates `#garmin-enabled-pill` (`Sync Enabled` / `Sync Disabled`).
- **Two-Column Sync Order Workflow (`/sync-options`)**: `#sync-order-active-list` (left, top-to-bottom) and `#sync-order-available-list` (right) let users drag-and-drop (`cursor: move` on hover for active cards) or reorder `Garmin → Kinetiqo`, `Strava → Kinetiqo`, `Kinetiqo → Garmin`, `Add weather info` (with `img/visual_crossing_logo.png`), and `Run agent` with Up/Down arrows and automatic deactivation placement, persisted via `PUT /api/sync-options/order` and `PUT /api/sync-options`. Step cards use theme-aware surfaces (`#1A1A1A` dark / `#f3f4f6` light), matching colored step badges/arrows, and harmonized `Active` / `Active (FIT + Meta)` status pills.
- **Two-Column Sync UI (`/fastsync`, `/fullsync`)**: `#sync-directions-summary` (left) renders the matching read-only top-to-bottom **Sync Order** workflow beside `#sync-controls-panel` (right).
- **Failed Garmin Uploads Panel (`/sync-options`)**: `#failed-uploads-list` surfaces each failed outbound activity ID, retry counter, `sync_status`, stored `last_error` reason, and a **Reset Retry** button.
- **Activities Column**: `"Link to Garmin"` (index `27`, hidden by default, persisted in `localStorage` under `activities_schema_v8`) links each synced row directly to `https://connect.garmin.com/modern/activity/<garmin_activity_id>`.

### CLI Commands
```bash
# Garmin inbound sync only
python src/kinetiqo.py sync --source garmin --direction garmin-to-kinetiqo

# Garmin outbound FIT backport only (or --dry-run preview)
python src/kinetiqo.py sync --source garmin --direction kinetiqo-to-garmin --dry-run

# Run schema backup + migrations or DB-locked cron scheduler
python src/kinetiqo.py migrate
python src/kinetiqo.py scheduler --once
```

### Environment Variables
| Variable | Type | Default | Description |
|---|---|---|---|
| `GARMIN_CREDENTIALS_KEY` | String | `SECRET_KEY` fallback | Key material for PBKDF2-HMAC-SHA256 / AES-256-GCM Garmin secret encryption |
| `GARMIN_MCP_URL` | String | Empty | Optional sidecar URL for external `taxuspt/garmin_mcp` HTTP calls |
| `GARMINTOKENS` | Path | `/tmp/kinetiqo-garmintokens` or `.cache/garmin_mcp_tokens` | Ephemeral directory populated from DB tokens during `garmin_mcp` execution |
| `KINETIQO_DATA_DIR` | Path | Repo `.cache` / `$HOME/.kinetiqo` | Override local runtime root for backups and `garmin_mcp_tokens` outside Docker |

---

## 5. Known Issues, Limitations & Operational Notes

- **Official Personal API Write Limitation & 401 Circuit Breaker**: Garmin's Personal Health/Activity API is read-only; outbound FIT uploads (`kinetiqo-to-garmin`) and metadata pushes strictly require **Unofficial Connect** to be enabled and connected. If Personal API credentials return HTTP 401/403 while Unofficial Connect is active, `GarminAdapter` logs once, disables Personal API calls for the remainder of that sync run, and completes via Connect fallback; stale tokens can also be cleared via **Clear Personal API Token** (`DELETE /api/providers/garmin/personal-api`) in Sync Options.
- **Cooperative Cancellation (`Stop Sync`)**: `MultiProviderSyncCoordinator` checks `should_stop()` before activity ingestion, pacing delays, outbound uploads, retry backoffs, and metadata pushes while yielding live per-activity progress to SSE streams.
- **Batch Cap (`max_uploads_per_run`)**: Defaults to `25` per sync run (with `2.0s` pacing delay) to avoid Garmin Connect HTTP 429 blocks during large historical backports (`0` = unlimited).
- **No Garmin → Strava Bridging**: By design, Garmin activities are never pushed directly to Strava; Garmin telemetry is stored locally in Kinetiqo's database.
- **Ambiguous Upload Pause Gate**: Enabling `Pause Kinetiqo -> Garmin uploads while ambiguous matches await review` halts outbound Garmin uploads until all pending rows in `sync_match_review_queue` are resolved.
- **Database Streaming Backups**: Pre-migration streaming backups on PostgreSQL use an isolated read transaction so server-side named cursors never run outside transactions.

---

## 6. Visual Artifacts & Related Docs

- Unified Sync Engine & SSE Overview: [docs/sync.md](sync.md)
- Strava Ingestion & OAuth Guide: [docs/sync-strava.md](sync-strava.md)
- Strava Description Templates: [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md)
- Architectural Specification (Design Origin): [docs/concepts/garmin-sync.md](concepts/garmin-sync.md)
