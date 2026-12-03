# Strava Synchronization & OAuth Ingestion

> **Document Path**: `docs/sync-strava.md`  
> **Code Scope**: `src/kinetiqo/strava.py`, `src/kinetiqo/providers/strava_adapter.py`, `src/kinetiqo/sync.py`, `src/kinetiqo/profile_sync.py`, `src/kinetiqo/koms.py`, `src/kinetiqo/strava_description.py`, `src/kinetiqo/web/templates/sync_options.html`, `src/kinetiqo/web/templates/sync.html`  
> **Concepts Source**: [docs/concepts/garmin-sync.md](concepts/garmin-sync.md)  
> **Summary**: Strict one-way Strava → Kinetiqo activity, stream, trophy, KOM, and optional description-update synchronization with external-ID deduplication and rate-limit protection.

---

## 1. Functional Overview

- **Strict One-Way Ingestion (`Strava → Kinetiqo`)**: Fetches activity summaries, 1 Hz telemetry streams, athlete KOMs, and top-10 segment efforts into Kinetiqo's warehouse without ever pushing Garmin-originated activities back to Strava.
- **Header Toggle & Explicit Risk Acknowledgment**: Strava synchronization in `/sync-options` features a top-level enable/disable checkbox (`#strava-enabled`) requiring acknowledgement of Strava API non-re-publication terms (`STRAVA_RISK_POLICY_VERSION`) before activation on new setups.
- **Authorization & Athlete Profile Card (in Sync Options)**:
  - Displays synced Strava athlete name and weight (`#athlete-profile-summary`) inside the **Strava Connection** card on `/sync-options`.
  - **Sync Profile** (`#btn-sync-profile` → `POST /api/profile/sync`): Manually refreshes athlete profile metadata from Strava.
  - **Reconnect with Strava** (`/strava/reconnect` → `/strava/callback`): Launches OAuth authorization requesting `read,activity:read_all,profile:read_all,activity:write` and persists rotated refresh tokens automatically.
  - **Edit profile and FTP** (`/profile`): Direct link to manual athlete profile & FTP management.
- **Fast Sync vs. Full Sync Reconciliation**:
  - **Fast Sync**: Queries Strava activities starting two days prior to the latest local activity timestamp (minus midnight rounding) to catch late edits and recent deletions within a minimal API budget.
  - **Full Sync**: Audits full history or scoped `--period` windows, backfilling streams and up to 10 historical segment trophy scans per run (`MAX_NEW_TROPHY_FETCHES = 10`).
- **Safe External-ID Mapping & Cross-Provider Matching (`strava_activity_id`)**: Compares Strava API activity IDs strictly against `activities.strava_activity_id` (via `get_synced_strava_id_map()`), preventing unchanged Strava workouts from being treated as stale and deleted/re-downloaded, and protecting Garmin-only workouts (`strava_activity_id IS NULL`) from Strava stale deletion checks. Unlinked Strava uploads that coincide with an existing Garmin or local workout are matched via `find_activity_match()` and linked onto the existing row instead of creating duplicate activities.
- **Optional Strava Description Updates (`Update Strava description` workflow step / `UPDATE_STRAVA_*`)**: Configured as a standalone step (`update_strava_description`) in **Sync Order** (placed after `Add weather info` and `Run agent` by default). Renders per-sport statistics blocks, weather placeholders, and cached/retriggered AI Agent outputs onto Strava descriptions when enabled (see [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md)).

---

## 2. Technical Details & Architecture

### 2.1 Strava External Identity & Stale-Deletion Safety
1. At sync start, `SyncService.sync()` loads `{str(strava_activity_id): str(id)}` via `db.get_synced_strava_id_map()` (`WHERE strava_activity_id IS NOT NULL`).
2. Fetched Strava items are partitioned cleanly:
   - **Existing (`str(a["id"]) in synced_ids`)**: Updates summary row via `write_activity()` **without** re-fetching streams (`get_streams()` skipped), preserving configured metadata conflict policies on linked rows.
   - **Unlinked Candidate (`str(a["id"]) not in synced_ids`)**: Checks `find_activity_match()` against existing activities from `list_activities_for_matching()`. On an auto-match, `SyncService.sync()` fetches Strava streams via `_strava_streams_to_sample_rows()`, creates a `strava` link in `provider_activity_associations` via `upsert_provider_activity_association()`, merges allowed metadata fields via `merge_activity_metadata_and_metrics()`, and fills missing stream channels via `merge_stream_samples()` (logging `[linked to #<id>]`). Ambiguous candidates are queued via `enqueue_match_review()`.
   - **Net-New (no match)**: Fetches 1 Hz streams (`time,latlng,altitude,heartrate,cadence,velocity_smooth,distance,watts,temp,grade_smooth,moving`) and inserts `activities` + `streams`.
3. Stale cleanup compares returned `strava_ids` against scoped `strava_activity_id` keys (`after + 1` in Fast Sync) and translates only confirmed-missing `strava_activity_id`s back to internal `activities.id`s before calling `delete_activities()`.
4. If `StravaFetchError` occurs (network outage / 401), stale deletion is skipped entirely (`fetch_failed = True`) so temporary errors never wipe local data.

### 2.2 OAuth Refresh Token Rotation & Scopes
- Strava invalidates prior refresh tokens on each OAuth token exchange. `StravaClient` invokes `on_refresh_token_changed` (`profile_sync.wire_refresh_token_persistence()`) so every rotated `refresh_token` persists immediately to `profile.refresh_token`.
- Reconnecting via `/strava/reconnect` writes refreshed tokens both to the database and in-memory `Config`.
- Missing `activity:write` scope (`401 Unauthorized` on `PUT /api/v3/activities/{id}`) disables description updates gracefully for the remainder of the sync run without failing ingestion.

### 2.3 Strava API Rate-Limit Protection
- Every response inspects `X-RateLimit-Limit`, `X-RateLimit-Usage`, `X-ReadRateLimit-Limit`, and `X-ReadRateLimit-Usage` headers.
- Emits UI and CLI warnings immediately upon reaching **90%** of either the 15-minute or daily limit, halts detail/stream fetching cleanly on HTTP `429` (`StravaRateLimitError`), and surfaces active rate-limit banners on `/fastsync` and `/fullsync`.

### 2.4 Conflict Policies with Garmin Telemetry
- Controlled via `SyncSettings.directions.strava_to_kinetiqo` (`src/kinetiqo/sync_settings.py`, `#s2k-meta-default` on `/sync-options`):
  - `metadata` (default **`name_only`** — `name: "source"` so Strava activity titles overwrite Kinetiqo titles, while `description`, `sport`, `gear_id`, `commute`, and `visibility` default to `"target"` to preserve Garmin/local values). Also supports **Keep Kinetiqo (`target`)**, **Prefer Strava (`source`)**, **Prefer Strava, keep Sport (`source_except_sport`)**, and **`custom`**.
  - `streams` (default `"import_if_missing"` — fills missing GPS/HR/Power/Cadence channels via `merge_stream_samples()` without overwriting native Garmin FIT precision).
- Both `SyncService.sync()` and `MultiProviderSyncCoordinator` (`StravaReadOnlyAdapter` when `--source strava` or `--direction strava-to-kinetiqo` is invoked) enforce these same matching and per-field conflict rules.

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Legacy + Unified Sync Runner | `src/kinetiqo/sync.py` | `SyncService`, `sync()`, `_strava_streams_to_sample_rows()`, `_build_strava_incoming_repo()`, `_description_update_activity_ids()`, `_update_strava_description()` |
| Strava API v3 Client | `src/kinetiqo/strava.py` | `StravaClient`, `StravaAuthError`, `StravaFetchError`, `StravaRateLimitError`, `get_activities()`, `get_streams()`, `get_athlete_koms()` |
| Provider Adapter (Read-Only) | `src/kinetiqo/providers/strava_adapter.py` | `StravaReadOnlyAdapter` (`can_upload_fit=False`) |
| Profile Sync & Token Persistence | `src/kinetiqo/profile_sync.py` | `wire_refresh_token_persistence()`, `sync_athlete_profile()`, `ensure_default_profile()` |
| KOMs & Trophy Persistence | `src/kinetiqo/koms.py` | `extract_trophies_from_segment_efforts()`, `save_verified_koms()`, `save_verified_trophies()` |
| Strava ID Map Query | `src/kinetiqo/db/repository.py` | `DatabaseRepository.get_synced_strava_id_map()` |
| Sync Options Strava Card | `src/kinetiqo/web/templates/sync_options.html` | `#strava-enabled`, `#strava-ack-checkbox`, `#btn-sync-profile`, `#athlete-profile-summary` |

---

## 4. Web UI, Routes, CLI & Configuration

### Web Routes & API Endpoints
| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/sync-options` | GET | Manage Strava enable toggle, terms ack, schedule, Athlete summary & OAuth reconnect |
| `/strava/reconnect` | GET | Initiate Strava OAuth flow (`profile:read_all`, `activity:write`) |
| `/strava/callback` | GET | Exchange OAuth authorization code and persist refreshed tokens |
| `/api/profile/sync` | POST | Manually refresh athlete name/weight from Strava API |
| `/fastsync`, `/fullsync` | GET | Render sync UI with visual **Strava → Kinetiqo** (`Active` — one-way download) flow status |
| `/sync/start/<type>` | POST | Trigger asynchronous SSE sync job (`fast` or `full`) |

### CLI Commands
```bash
# Sync Strava only
python src/kinetiqo.py sync --source strava --direction strava-to-kinetiqo --fast-sync

# Full sync without Strava description updates
python src/kinetiqo.py sync --full-sync --update-strava-description false

# Backfill verified segment trophies
python src/kinetiqo.py scan-trophies --limit 50
```

### Environment Variables
| Variable | Type | Default | Description |
|---|---|---|---|
| `STRAVA_CLIENT_ID` | String | Unset | Strava API application Client ID (optional in Garmin-only installs) |
| `STRAVA_CLIENT_SECRET` | String | Unset | Strava API application Client Secret |
| `STRAVA_REFRESH_TOKEN` | String | Unset | Initial OAuth2 refresh token (superseded in DB on automatic rotation) |
| `UPDATE_STRAVA_*` | String | Empty | Per-bucket Strava description templates (see [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md)) |

---

## 5. Known Issues, Limitations & Operational Notes

- **Strava Read-Only Policy**: `StravaReadOnlyAdapter` sets `can_upload_fit = False`, and `StravaProviderSettings.direction` is restricted to `"strava_to_kinetiqo"`. Garmin activities are never forwarded to Strava.
- **Strava Rate Limits**: Uncached full-history syncs across thousands of activities can hit Strava's 15-minute (100/200 req) or daily limits; use `--period` (e.g. `1m`) or `--enable-strava-cache` during initial backfills.
- **Disabled Toggle Enforcement**: Unchecking `#strava-enabled` on `/sync-options` skips Strava discovery, stream downloads, KOM sync, and Strava stale-deletion checks across both scheduled runs and UI/CLI sync passes.
- **Trophy Scans Budget**: Regular syncs limit uncached `GET /api/v3/activities/{id}` trophy scans to `MAX_NEW_TROPHY_FETCHES = 10` per run; use `scan-trophies` CLI for bulk historical backfills.

---

## 6. Visual Artifacts & Related Docs

- Unified Sync Engine & SSE Architecture: [docs/sync.md](sync.md)
- Garmin Synchronization & FIT Bridge: [docs/sync-garmin.md](sync-garmin.md)
- Description Auto-Update Templates: [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md)
- Historical Activity Weather: [docs/weather.md](weather.md)
