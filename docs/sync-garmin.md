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

### 2.1 Execution Order & Provider Precedence
1. When an active Garmin account is connected (`provider_accounts.status == 'connected'`) and `providers.garmin.enabled` is `True`:
   - `SyncService.sync()` runs `Garmin -> Kinetiqo` **before** Strava ingestion so native FIT telemetry establishes baseline activity identity, streams, and metrics first.
   - `SyncService.sync()` runs `Kinetiqo -> Garmin` **after** Strava ingestion completes so newly imported or historical Strava workouts missing `garmin_activity_id` can be backported to Garmin Connect.
2. `MultiProviderSyncCoordinator.run()` acquires a named lease (`lock_key="sync_execution"`) in `sync_execution_lock` and enforces `garmin-to-kinetiqo` → `strava-to-kinetiqo` → `kinetiqo-to-garmin` ordering.

### 2.2 Credential Security & Token Lifecycle
- Credentials, OAuth1/OAuth2 bundles, and Personal API tokens are encrypted at rest in `provider_accounts` using **AES-256-GCM** (`derive_aes_key()` via PBKDF2-HMAC-SHA256, 120,000 iterations, salt `kinetiqo-garmin-credential-kdf-v1`, 96-bit `secrets` nonce, context AAD `kinetiqo:garmin:<profile_id>:<account_id>`).
- Key material resolves from `GARMIN_CREDENTIALS_KEY`, falling back to app `SECRET_KEY`.
- Connect SSO uses a multi-phase login (`oauth/embed` → login form → optional MFA prompt persisting serialized cookies/CSRF state between requests, retrying up to 2 attempts if ticket exchange returns transient HTTP 200 MFA challenge).
- Password & Personal API token UI fields mask saved secrets (`••••••••`) with a **Saved** badge and never send plaintext secrets back to the browser (`_extract_garmin_token_status()` returns expiry timestamps only).

### 2.3 FIT Parsing, Encoding & 1 Hz Normalization
- **Inbound FIT Parsing (`fit/parser.py`, `fit/resampler.py`)**: Extracts FIT summary fields (`sport`, `total_distance`, `total_timer_time`, `total_elapsed_time`, `total_ascent`, `avg_heartrate`, `avg_watts`, `normalized_power`, etc.), converts semicircles to WGS84 degrees, and resamples record messages onto a 1 Hz grid. FIT values take precedence over JSON summary values for physiological and telemetry fields.
- **Outbound FIT Encoding (`fit/encoder.py`, `fit/validator.py`)**: Builds valid binary FIT activity payloads (FileId, Event start/stop, Record streams, Lap, Session, Activity) mapped via `kinetiqo_to_garmin_fit_sport()`, validates headers/CRCs via `validate_fit_bytes()`, and uploads to Garmin Connect with configurable pacing delay (`upload_delay_seconds`), batch cap (`max_uploads_per_run`), and retry limit (`retry_limit`). HTTP 409 duplicates cleanly extract the existing Garmin ID and link via `set_activity_garmin_link()`.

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
| Adapter & Capabilities | `src/kinetiqo/garmin/adapter.py` | `GarminAdapter`, `list_activities()`, `fetch_activity()`, `upload_activity()`, `update_metadata()` |
| Connect SSO & MFA Client | `src/kinetiqo/garmin/unofficial_connect.py` | `GarminUnofficialClient`, `start_login()`, `submit_mfa()`, `upload_fit()`, `download_fit()`, `GarminDuplicateError` |
| Personal API Client | `src/kinetiqo/garmin/personal_api.py` | `GarminPersonalApiClient` |
| AES-256-GCM Crypto & Redaction | `src/kinetiqo/garmin/crypto.py` | `resolve_garmin_key_material()`, `encrypt_garmin_secret()`, `decrypt_garmin_secret()`, `redact_secrets()` |
| GARMINTOKENS MCP Bridge | `src/kinetiqo/garmin/mcp_bridge.py` | `materialize_garmintokens()`, `writeback_refreshed_garmintokens()`, `wipe_garmintokens_dir()` |
| FIT Pipeline & Validator | `src/kinetiqo/fit/` | `parse_fit()`, `resample_fit_1hz()`, `encode_fit()`, `validate_fit_bytes()` |
| Sport Mapping | `src/kinetiqo/providers/sport_mapping.py` | `garmin_to_kinetiqo_sport()`, `kinetiqo_to_garmin_fit_sport()` |
| Sync Coordinator | `src/kinetiqo/multi_sync.py` | `MultiProviderSyncCoordinator`, `build_garmin_adapter_from_account()`, `_run_kinetiqo_to_garmin()` |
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
- **Sync Direction Summary (`/fastsync`, `/fullsync`)**: `#sync-directions-summary` renders visual **Garmin ↔ Kinetiqo** arrows and status pills (`Garmin → Kinetiqo`, `Kinetiqo → Garmin (FIT/Meta)`).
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
