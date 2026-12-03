# Garmin Synchronization & Bidirectional Bridge

> **Document Path**: `docs/sync-garmin.md`  
> **Code Scope**: `src/kinetiqo/garmin/`, `src/kinetiqo/fit/`, `src/kinetiqo/multi_sync.py`, `src/kinetiqo/matching.py`, `src/kinetiqo/conflict.py`, `src/kinetiqo/sync_settings.py`, `src/kinetiqo/scheduler.py`, `src/kinetiqo/web/templates/sync_options.html`, `src/kinetiqo/web/templates/sync.html`  
> **Current Concept**: [docs/concepts/garmin.md](concepts/garmin.md)  
> **Architecture Decision History**: [docs/concepts/garmin-sync.md](concepts/garmin-sync.md)  
> **Summary**: Bidirectional Garmin Connect and Personal API synchronization providing FIT file ingestion/resampling, deterministic cross-provider matching, conflict resolution, and outbound FIT backporting.

---

## 1. Functional Overview

- **Bidirectional Warehouse Sync**:
  - **Garmin → Kinetiqo (Inbound)**: Ingests Garmin activities (summaries + native FIT files), resamples telemetry to 1 Hz canonical streams, enriches summary metrics from FIT payloads, and links/merges into Kinetiqo's warehouse before Strava ingestion runs.
  - **Kinetiqo → Garmin (Outbound Backport)**: Encodes valid FIT files from local activity streams and uploads local workouts missing `garmin_activity_id`, or pushes non-destructive metadata updates (`name`, `description`, `sport`, `gear_id`, `commute`, `visibility`) to matched Garmin Connect workouts.
- **Dual Integration Paths**:
  - **Unofficial Garmin Connect (SSO + MFA)**: Cookie-jar SSO login supporting `garmin.com` (Global) and `garmin.cn` (China), MFA verification, token expiry/validity reporting in Sync Options, OAuth1 → OAuth2 auto-renewal, FIT download/upload, metadata updates, and deletions.
  - **Official Garmin Personal API (Optional Primary Read)**: Read-only Health/Wellness/Activity Partner API client used for bounded/incremental activity listing (when an `after_epoch` is supplied) and detail/FIT reads when enabled and configured. Unbounded full-history enumeration uses the unofficial Connect listing path when enabled.
- **Immutable FIT Policy**: Existing FIT files on Garmin Connect are never deleted and re-uploaded (`replace_existing_garmin_fit` is locked to `False`). Outbound uploads only target local activities without a `garmin_activity_id` (and not tombstoned as `deleted_at_target`).
- **Deterministic Matching & Manual Review**: Auto-links workouts across Garmin and Strava by start/end timestamps, sport family, duration, distance, and GPS start coordinates; borderline candidates are queued in `sync_match_review_queue` for manual decision on `/sync-options`.
- **In-App DB-Locked Cron Scheduler**: Evaluates 5-field cron schedules (`*/15 * * * *`) independently per provider under a distributed `sync_execution_lock` lease (`scheduler`).
- **MCP Bridge (`GARMINTOKENS`)**: Ephemeral AES-256-GCM decrypt-to-disk materialization for external `taxuspt/garmin_mcp` tooling with token rotation write-back and cleanup on disconnect.

---

## 2. Technical Details & Architecture

### 2.1 Execution Order, Time Frame & Provider Precedence
1. `SyncSettings.sync_order` (persisted in `profile.sync_settings_json`, default `["garmin_to_kinetiqo", "strava_to_kinetiqo", "kinetiqo_to_garmin", "add_weather_info", "run_agent", "update_strava_description"]`) controls the exact top-to-bottom execution order of active steps across `SyncService.sync()` (Web UI, CLI, MCP), `MultiProviderSyncCoordinator.iter_run()`, and `SyncScheduler`.
   - Default precedence runs `Garmin -> Kinetiqo` before Strava ingestion so native FIT telemetry establishes baseline activity identity, streams, and metrics first, followed by `Kinetiqo -> Garmin` backporting, `Add weather info` (Visual Crossing), `Run agent` (AI enrichment), and `Update Strava description` (template push). Per-step flags live under `SyncSettings.step_options`.
   - **Shared Sync Window**: `SyncService.sync()` computes `sync_after_epoch` once up front (`_compute_sync_after_window()`) and passes `after_epoch=sync_after_epoch` to Garmin inbound (`garmin_to_kinetiqo`) and outbound (`kinetiqo_to_garmin`) steps, ensuring **Fast Sync** (~2–3 days from latest activity) and scoped **Full Sync** (`limit_days`) filter missing-activity uploads (`list_activities_missing_garmin(start_after=...)`) and outbound metadata pushes (`list_activities_for_matching(start_after=...)`) to the exact same window as Strava. (Standalone incremental scheduler runs without `after_epoch` fall back to `full_reconciliation_days` for inbound reads, and unlimited Full Sync scans all history.)
   - Outbound `Kinetiqo -> Garmin` FIT uploads (`list_activities_missing_garmin()`) and metadata updates always process eligible activities from **latest to earliest** (`ORDER BY start_date DESC`).
2. `MultiProviderSyncCoordinator.run()` acquires a named lease (`lock_key="sync_execution"`) in `sync_execution_lock` and executes enabled provider sync directions in `settings.sync_order`.

### 2.2 Credential Security & Token Lifecycle
- Credentials, OAuth1/OAuth2 bundles, and Personal API tokens are encrypted at rest in `provider_accounts` using **AES-256-GCM** (`derive_aes_key()` via PBKDF2-HMAC-SHA256, 120,000 iterations, salt `kinetiqo-garmin-credential-kdf-v1`, 96-bit `secrets` nonce, context AAD `kinetiqo:garmin:<profile_id>:<account_id>`).
- Key material resolves from `GARMIN_CREDENTIALS_KEY`, falling back to app `SECRET_KEY`.
- Connect SSO uses a multi-phase login (`oauth/embed` → login form → optional MFA prompt persisting serialized cookies/CSRF state between requests, retrying up to 2 attempts if ticket exchange returns transient HTTP 200 MFA challenge).
- Password & Personal API token UI fields mask saved secrets (`••••••••`) with a **Saved** badge and never send plaintext secrets back to the browser (`_extract_garmin_token_status()` returns expiry timestamps only).

### 2.3 FIT Parsing, Encoding & 1 Hz Normalization
- **Inbound FIT Parsing (`fit/parser.py`, `fit/resampler.py`, `garmin/adapter.py`, `analytics/suffer_score.py`)**: Extracts FIT summary fields (`sport`, `total_distance`, `total_timer_time`, `total_elapsed_time`, `total_ascent`, `avg_heartrate`, `avg_watts`, `normalized_power`, etc.), converts semicircles to WGS84 degrees, and resamples record messages onto a 1 Hz grid. FIT values take precedence over JSON summary values for physiological and telemetry fields, while `GarminAdapter.fetch_activity()` preserves an explicit Garmin Connect API activity type (`activityTypeDTO.typeKey` / `activityType` / `activityTypeKey`, tracked via `extra["has_explicit_sport"]`) over the immutable FIT `sport`/`sub_sport` so user activity-type edits in Garmin Connect (such as `indoor_cycling` → `VirtualRide`) are respected on re-sync; `fit_sport` is used only when no explicit API sport is present or for FIT-only summaries. When an activity is newly created from Garmin (`is_new` in `MultiProviderSyncCoordinator._ingest_provider()`), `compute_garmin_suffer_score()` computes a Banister TRIMP `suffer_score` once from Garmin 1 Hz heart-rate streams (falling back to `average_heartrate` + `moving_time`) using `resolve_athlete_max_hr()`; subsequent Garmin re-syncs leave existing `suffer_score` values untouched, and any Strava sync/match overwrites it with Strava's official `suffer_score`.
- **Outbound FIT Encoding (`fit/encoder.py`, `fit/validator.py`)**: Builds valid binary FIT activity payloads (FileId, Event start/stop, Record streams, Lap, Session, Activity) mapped via `kinetiqo_to_garmin_fit_sport()`, validates headers/CRCs via `validate_fit_bytes()`, and before posting a FIT file checks existing Garmin activities via `GarminAdapter.find_existing_activities()` (with a secondary 180 s start-drift / `<= 5%` distance / `<= 15%` duration anti-duplication pass so Strava-sourced workouts already recorded by a Garmin watch link to the original Garmin activity and receive metadata updates instead of creating duplicate uploads). During metadata pushes (`# 2`), if Strava ingestion is enabled (`providers.strava.enabled`, `step_enabled.strava_to_kinetiqo`, and `strava_to_kinetiqo` in `sync_order`) and a local activity has `description=None` while holding a `strava_activity_id` (and the `description` rule is not `target` or `skip`), `_run_kinetiqo_to_garmin()` backfills the description from Strava (`update_activity_description()`, caching `""` when Strava itself has no description so subsequent syncs do not re-fetch) and pushes it into Garmin Connect Notes (up to Garmin's 2,000-character limit alongside `activityId`), while streaming live `Garmin metadata ...` progress lines to the GUI; Garmin-only syncs (`--source garmin`, `--direction kinetiqo-to-garmin`, or with `strava_to_kinetiqo` toggled off) never call the Strava API. `SyncService` also keeps `activities.description` synchronized whenever Strava detail/description updates run. If a stored `garmin_activity_id` returns HTTP 404 (e.g. after a duplicate is deleted on Garmin Connect), `_run_kinetiqo_to_garmin()` automatically searches for an existing matching Garmin activity to relink and update in place (or marks `deleted_at_target` if none exists). Asynchronous `uploadId` upload responses poll `/upload-service/upload/json/<id>` and retry attempts force-refresh remote matches before re-uploading. HTTP 409 duplicates strictly validate numeric Garmin IDs from `internalId`/`externalId`/`activityId` (never treating message text such as `"Duplicate Activity."` as an ID), fall back to matching remote Connect activities when no numeric ID is returned in the 409 body, self-heal legacy `'Duplicate Activity.'` placeholders via `clear_invalid_garmin_duplicate_links()`, mark already-owned duplicate local rows as `duplicate_at_target`, and link clean matches via `set_activity_garmin_link()` so outbound metadata pushes run automatically in the same pass. Deterministic upload errors (`GarminAuthError`, `FitValidationError`, `ValueError`/`TypeError`, or client HTTP 4xx status codes on `GarminApiError`) fail fast without exponential retry sleeps; `_extract_upload_failure_detail()` captures Garmin `detailedImportResult.failures` messages or response bodies, `_run_kinetiqo_to_garmin()` streams the error inline (`-> failed (<reason>)`), and `provider_activity_associations.last_error` is displayed in **Sync Options → Failed Garmin Uploads**.

### 2.4 Matching & Conflict Resolution

Kinetiqo uses one configurable matcher for inbound cross-provider identity resolution and a dedicated two-pass guard before Kinetiqo-to-Garmin uploads. These paths share the scoring function but use different settings and decision rules.

**Inbound matching (Garmin/Strava → Kinetiqo)**

- An exact provider external-ID association is checked first when `use_external_id_fast_path=true` (default).
- Otherwise, candidates are filtered by start-time tolerance, sport mode, maximum distance difference, and the end-time/duration condition described below.
- Sport modes: `canonical_group` (default; e.g. Ride/VirtualRide/GravelRide are compatible), `exact_sport` (exact normalized sport string), and `any` (no sport rejection). A missing sport on either side is treated as compatible.
- Candidate confidence is a weighted score: start-time alignment 45%, distance similarity 25%, duration similarity 20%, and sport similarity 10%. A GPS start-point distance of at most 150 m adds 0.05; a distance over 2 km subtracts 0.15. This is **start-coordinate proximity only**; route/track geometry is not compared.
- Auto-link requires the configured confidence threshold (default 0.85). If the best candidate is too close to the second-best candidate (default minimum margin 0.15), or its score is in the review band, it is queued for manual review rather than linked. The review band starts at max(0.35, confidence threshold − 0.30). Exact external-ID matches bypass fuzzy scoring.
- The end-time and duration settings work together: a candidate is rejected only when the end drift exceeds its tolerance **and** the duration percentage difference exceeds its configured cutoff. The duration percentage is not an independent hard rejection. Setting end tolerance to 0 disables this combined rejection check.

**Outbound duplicate guard (Kinetiqo → Garmin)**

Before generating/uploading a FIT file for a local activity without a Garmin link, the coordinator searches existing Garmin activities in a time window around the local candidates and runs:

1. **Configured pass:** Uses the general matching settings and links the best candidate if its score reaches `outbound_exact_confidence_threshold` (default 0.70). “Exact” here means the first/high-confidence pass; it is not an external-ID equality check.
2. **Relaxed anti-duplicate pass:** Uses the larger of the general and outbound start/end tolerances, plus the dedicated outbound distance/duration limits. A candidate must satisfy both outbound percentage limits and either reach `outbound_min_confidence` (default 0.60) or fall within `outbound_time_fallback_seconds` (default 180 seconds) of the start time. The fallback bypasses the score floor only; it does **not** bypass distance or duration limits.

Defaults are 180 s start drift, 240 s end drift, 5% distance difference, and 15% duration difference. The general scoring normalization retains its 25% scale even when the outbound rejection limits are stricter. If a candidate is linked, Kinetiqo stores the Garmin association and proceeds with supported metadata updates; it does not upload a second FIT file. The same lookup is refreshed before retrying an upload after an uncertain failure.

Outbound duplicate selection does not create an inbound manual-review item; it selects the best eligible remote candidate. The optional ambiguous-match gate checks the inbound review queue before entering the outbound direction.

### 2.5 Matching and provider settings

Settings are validated by `SyncSettings` in `src/kinetiqo/sync_settings.py`, stored in the profile's `sync_settings_json`, returned by `GET /api/sync-options`, and saved by `PUT /api/sync-options`. No schema migration is required when adding fields inside this JSON document.

| Setting | Default | Sync Options control / purpose |
|---|---:|---|
| `sport_match_mode` | `canonical_group` | Canonical group, exact sport, or any sport |
| `start_tolerance_seconds` | 60 s | General inbound start drift |
| `end_tolerance_seconds` | 120 s | General inbound end drift |
| `max_distance_difference_pct` | 25% | General inbound distance rejection limit |
| `max_duration_difference_pct` | 25% | Duration-difference cutoff used together with end-time drift |
| `confidence_threshold` | 0.85 | General inbound auto-link score |
| `minimum_candidate_margin` | 0.15 | Required separation between top candidates |
| `outbound_start_tolerance_seconds` | 180 s | Outbound duplicate-guard start drift |
| `outbound_end_tolerance_seconds` | 240 s | Outbound duplicate-guard end drift |
| `outbound_max_distance_difference_pct` | 5% | Outbound distance rejection limit |
| `outbound_max_duration_difference_pct` | 15% | Outbound duration rejection limit |
| `outbound_exact_confidence_threshold` | 0.70 | First outbound pass score floor |
| `outbound_min_confidence` | 0.60 | Relaxed outbound pass score floor |
| `outbound_time_fallback_seconds` | 180 s | Relaxed pass start-time fallback; 0 disables it |
| `wait_for_ambiguous_matches_before_garmin_uploads` | false | If enabled and any inbound review item is pending, the outbound direction returns early |

The range controls currently shown in the web UI allow: general start/end 0–600 s (5 s steps), general distance/duration 0–50% (1% steps), candidate margin 0–0.50 (0.01 steps), outbound start 0–600 s (5 s steps), outbound end 0–900 s (5 s steps), outbound distance 0–25% (0.5% steps), outbound duration 0–50% (0.5% steps), confidence floors 0–1 (0.05 steps), and time fallback 0–600 s (5 s steps). Server-side Pydantic limits are broader than some UI sliders; the UI bounds are the practical limits when configuring through the page.

Other relevant provider defaults are Garmin enabled, Personal API enabled, unofficial Connect enabled, 15-minute incremental schedule, 30-day reconciliation window, five retries after the initial attempt, 2 s upload delay, and a 25-upload per-run cap (0 means unlimited). Strava ingestion is disabled by default, uses a 15-minute schedule and 30-day reconciliation window when enabled. The Garmin and Strava schedule fields accept an empty string to disable the schedule or a five-field cron expression.

Default per-direction metadata conflict rules in `DirectionsSettings` (`src/kinetiqo/sync_settings.py`) coordinate a unified `Garmin → Strava → Kinetiqo → Garmin` name/sport workflow cleanly:
- `Garmin → Kinetiqo` (`#g2k-meta-default`): defaults to **Prefer Garmin, keep Name (`source_except_name`)** — `name="target"` (preserves local/Strava title), while `description`, `sport`, `gear_id`, `commute`, and `visibility` default to `"source"` (accepting Garmin edits such as updated activity types).
- `Strava → Kinetiqo` (`#s2k-meta-default`): defaults to **Prefer Strava Name only (`name_only`)** — `name="source"` (adopts Strava activity title), while all other metadata fields stay `"target"`.
- `Kinetiqo → Garmin` (`#k2g-meta-default`): defaults to **Push Kinetiqo metadata, keep Sport (`source_except_sport`)** — pushes local `name`, `description`, `gear_id`, `commute`, and `visibility` (`"source"`) while leaving `sport="target"` so Garmin's Connect activity type is preserved.

On `/sync-options`, these dropdowns also support `source`, `target`, `source_except_sport`, plus a `custom` fallback when per-field JSON differs from named presets (`encodeMetadataRulePreset()` / `applyMetadataRulePreset()`). Blank local values are not pushed. Descriptions are capped at 2,000 characters. Existing Garmin FIT recordings are immutable: `replace_existing_garmin_fit` is a literal `False`, not a user-selectable option.

The ambiguous-match gate's current implementation returns from the entire Kinetiqo → Garmin direction before both uploads **and metadata updates** while review items are pending. It therefore pauses all outbound actions, not only new FIT uploads.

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
| Suffer Score Estimation | `src/kinetiqo/analytics/suffer_score.py` | `compute_garmin_suffer_score()`, `resolve_athlete_max_hr()` |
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
- **Two-Column Sync Order Workflow (`/sync-options`)**: `#sync-order-active-list` (left, top-to-bottom) and `#sync-order-available-list` (right) let users drag-and-drop (`cursor: move` on hover for active cards) or reorder `Garmin → Kinetiqo`, `Strava → Kinetiqo`, `Kinetiqo → Garmin`, `Add weather info` (with `img/visual_crossing_logo.png`), and `Run agent` with Up/Down arrows and automatic deactivation placement, persisted via `PUT /api/sync-options/order` and `PUT /api/sync-options`. Step cards use theme-aware surfaces (`#1A1A1A` dark / `#f3f4f6` light), matching colored step badges/arrows, harmonized `Active` / `Active (FIT + Meta)` status pills, and live availability recomputation (`computeStepAvailability()`).
- **Split 1/3 + 2/3 Sync UI (`/fastsync`, `/fullsync`)**: `#sync-directions-summary` / `#sync-flow-active-list` (inside the left `#sync-controls-panel` column, without `Sync Order` or `Garmin: <account>` headers) renders the interactive top-to-bottom workflow with lever toggles (`step_enabled`) and fixed bottom-right step durations (`.sync-step-duration`) beside `#sync-status-panel` (right 2/3 column), unlocking automatically upon SSE/HTMX sync completion (`syncRunningStateFromDom()`, `htmx:oobAfterSwap`, `htmx:sseClose`).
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
- Current implementation concept: [docs/concepts/garmin.md](concepts/garmin.md)
- Historical architecture decisions: [docs/concepts/garmin-sync.md](concepts/garmin-sync.md)
