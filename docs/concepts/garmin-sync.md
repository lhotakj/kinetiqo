# Garmin and Strava Import, Synchronization, and Kinetiqo Warehouse Architecture

> **Status:** Architecture decision record; implementation status is maintained separately.  
> **Updated:** 2026-12-02  
> **Repository:** [`lhotakj/kinetiqo`](https://github.com/lhotakj/kinetiqo), implementation branch `feature/garmin-matching-settings`  
> **Current implementation guide:** [`docs/concepts/garmin.md`](garmin.md)  
> **Operational reference:** [`docs/sync-garmin.md`](../sync-garmin.md)  
> **Scope:** Original architecture decisions for provider integrations, normalization, activity identity, synchronization policies/UI, AI data-source selection, and migrations.  
> **Important:** This file preserves the original design record. Some requirements below are historical decisions or target-state proposals, not proof of current implementation. For shipped behavior, defaults, limits, and current code paths, use the current implementation guide and operational reference.


## Implementation status notice

This document records the architecture decisions that informed the Garmin integration. It is intentionally retained as design history and is **not** the authoritative feature list. The implementation has evolved from the initial proposal: for example, matching now has separate general cross-provider and outbound Garmin duplicate-guard thresholds; the scoring implementation uses only the GPS start-point distance (not route/track similarity); and the Sync Options UI exposes a subset of the broader Pydantic validation ranges.

Use [`docs/concepts/garmin.md`](garmin.md) for the current implemented behavior and [`docs/sync-garmin.md`](../sync-garmin.md) for the detailed operational guide. When this historical record conflicts with either current document or the code, the current code is authoritative.
---

## 1. Executive Summary

Kinetiqo will evolve from a Strava-ID-centric activity warehouse into a provider-independent, single-athlete fitness warehouse. Garmin becomes the primary activity provider by default, Strava remains an optional secondary read-only provider, and Kinetiqo uses its existing activity/stream model as the normalization boundary.

The target is deliberately **not** a full Garmin Connect replica. Kinetiqo will retain only the activity-summary fields and time-series channels that its current data model supports, plus the minimum identity, profile and synchronization fields required by the new architecture. Garmin-only detail outside that scope will be retrieved directly from Garmin through the separately selected AI data source when required.

### 1.1 Core decisions

1. **Provider-independent identity:** `activities.id` becomes a new internal auto-incrementing primary key. It is unrelated to either provider's activity ID. All relationships and code paths must be migrated to it. No backward compatibility for old activity IDs or URLs is required.
2. **Profile identity:** `profile.id` becomes an internal primary key. A Strava athlete ID is no longer the identity of a Kinetiqo profile.
3. **Profile ownership:** Every activity has `activities.profile_id`. New persistence and provider components must be profile-scoped and SaaS-aware, but full tenant isolation is not part of v1.
4. **One active account per provider per profile in v1:** One active Garmin account and one active Strava account. Account switching is supported; previous account/activity associations are retained separately.
5. **One shared canonical activity/stream record:** Garmin and Strava import into the same Kinetiqo `activities` and `streams` data model. There are no parallel provider-specific telemetry stores.
6. **No raw source archive:** Do not retain original FIT files, raw Garmin API JSON or raw Strava API JSON after import. Normalize supported values and discard the raw payloads. Re-import from a provider is the only recovery path for discarded detail.
7. **No field-level source provenance:** Do not persist which provider last supplied an activity field or stream. Provider activity IDs/associations remain because they are required for identity, matching and synchronization; they are not metric provenance.
8. **User-configurable conflict resolution:** A dedicated Sync Options page exposes every synchronization flag. Settings are persisted in the database under the profile.
9. **Garmin is primary by default, not hard-coded:** Initial defaults prefer Garmin, but source/target rules, channel policies, schedules, deletion behavior and other flags remain editable by the user.
10. **Strava remains optional and read-only for activity sync (with one preserved exception):** Strava can continue ongoing scheduled ingestion when the user enables it. It has no activity creation, upload, or deletion adapter. **Explicit preserved exception:** existing `UPDATE_STRAVA_*` description auto-updates (`strava_description.py`, `profile.update_strava_*`), `strava_agents_config`, and MCP tool `kinetiqo_update_strava_description` (`KINETIQO_MCP_ALLOW_STRAVA_WRITE`) remain untouched and functional, remapped to use internal `activities.id` locally and `strava_activity_id` when calling Strava.
11. **Garmin reads and writes:** Official Garmin Personal API is the preferred read path; unofficial Garmin Connect integration is a fallback read path and the write path for FIT uploads and supported metadata updates.
12. **Existing Garmin recordings are immutable:** Never delete and re-upload an existing Garmin activity to replace its FIT recording. Metadata updates are separate and only attempted where the integration supports them.
13. **Initial migration is automatic:** Import all available Garmin and Strava history, reconcile duplicates, then upload eligible Kinetiqo activities missing from Garmin. No separate migration wizard.
14. **Database migrations are automatic at startup:** Versioned migrations, backup/recovery and validation run before the application accepts requests. Migration progress is logged; no migration UI is required.
15. **Database support:** PostgreSQL, MySQL and Firebird remain supported. The implementation must preserve Kinetiqo's zero-ORM, raw-SQL, three-backend architecture.

---

## 2. Goals, Non-Goals, and Architecture Boundaries

### 2.1 Goals

- Make Kinetiqo independent of Strava's numeric IDs.
- Treat Garmin as the primary ongoing activity source while allowing optional Strava ingestion.
- Preserve the broad activity history already held in Kinetiqo and migrate all eligible activities to Garmin.
- Transform Garmin FIT/API data into Kinetiqo's existing normalized schema, including a consistent 1 Hz representation of recorded telemetry.
- Let the user fully control conflict and missing/deleted activity behavior from a dedicated UI page.
- Preserve simple shared storage: one activity row and one shared stream representation per canonical activity.
- Make all new database and provider components profile-scoped so a future multi-tenant conversion is practical.
- Support automatic startup migrations with backup and recovery safeguards.

### 2.2 Non-goals for v1

- Replicating every Garmin Connect field, dashboard or physiological metric.
- Retaining full raw FIT files or raw provider API responses.
- Retaining separate Garmin and Strava copies of normalized telemetry.
- Persisting metric-by-metric source provenance or historical values overwritten by synchronization.
- Replacing existing Garmin FIT recordings.
- Writing new activities, editing other fields, or deleting activities on Strava (except the preserved `UPDATE_STRAVA_*` description-update feature and `kinetiqo_update_strava_description`).
- Splitting a Garmin multisport/triathlon recording into multiple Kinetiqo activities.
- Full SaaS tenancy, tenant authorization and cross-tenant isolation.
- Multi-account-per-provider management within one profile at the same time.
- Making undocumented Garmin Connect endpoints a stable or officially supported dependency.

### 2.3 Three separate data responsibilities

| Layer | Responsibility | Retention |
|---|---|---|
| Provider adapters | Retrieve provider payloads/FIT, parse them, map supported fields and submit supported writes | Temporary request/processing memory; no raw archive |
| Kinetiqo warehouse | Shared normalized `activities` and `streams` plus related Kinetiqo records | Persistent, subject to user synchronization/deletion settings |
| AI data access | Use either Garmin API/MCP directly or Kinetiqo MCP, as selected globally by the user | No automatic source fallback |

The warehouse is intentionally narrower than Garmin Connect. AI access to Garmin-specific fields must not depend on those fields being added to the Kinetiqo schema.

---

## 3. Provider Integration Strategy

## 3.1 Garmin integration paths

Garmin access is split into two separately configured connection mechanisms.

| Integration | Role | Capabilities | Contract status |
|---|---|---|---|
| Official Garmin Connect Personal API | Primary activity read path | Pull activity list, activity detail and activity FIT where exposed by the Personal API | Official, personal-use-oriented, pull-only |
| Unofficial Garmin Connect integration | Fallback read path and activity write path | Fallback activity detail/FIT retrieval, FIT upload, and supported metadata updates | Private/reverse-engineered endpoints; not an official stable API contract |

The official Garmin Personal API documentation currently exposes GET operations for activities and FIT download. Garmin describes Personal API delivery as pull-only using a self-generated Personal API Key (from Garmin Connect Web, configurable 30-day to 1-year expiry) exchanged for a short-lived Bearer token (`POST https://personal.connectapi.garmin.com/personalapitoken-service/personal-api/personal-api-key/token`, or `.cn` for China regional accounts). Surface key expiry/401 errors prominently in Sync Options diagnostics so the user knows to regenerate the key. **Licensing boundary:** Personal API Keys are strictly for single-user personal use; a future multi-tenant SaaS tier (§2.2) must switch to Garmin's Business/Enterprise OAuth2 API. It is not the Kinetiqo upload mechanism. See [Garmin Personal API Swagger documentation](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/) and [Garmin Connect Developer Program overview](https://developer.garmin.com/gc-developer-program/overview/).

### 3.1.1 Read precedence and fallback

1. Use the official Garmin Personal API as the preferred read path.
2. If an activity, detail or FIT download is unavailable through the official API, attempt the unofficial Garmin Connect read path when that integration is enabled and authenticated.
3. If FIT is still unavailable, import supported activity summary/detail values returned by the available Garmin API response (partial import).
4. If neither API provides the activity data, record a synchronization failure. Do not fabricate an activity.

The fallback is a provider-adapter decision. It is not the AI fallback policy: AI data-source fallback is disabled (see §8).

### 3.1.2 Unofficial Garmin Connect authentication and security

The user selected credential-based authentication for the unofficial Garmin Connect integration:

- Garmin Connect username and password are encrypted before being stored in the database under the profile.
- Session/OAuth tokens obtained from Garmin authentication are also encrypted.
- Interactive two-factor authentication is supported during initial connection and reauthentication.
- MFA one-time codes are transient and must never be persisted.
- Passwords, tokens, API keys and MFA codes must never appear in logs, error messages, analytics events or API responses.
- Encryption keys must be supplied outside the database (reusing Kinetiqo's `SECRET_KEY` via HKDF + AES-256-GCM as in `kinetiqo.chat.encryption`, with a dedicated HKDF info context, or an explicit `KINETIQO_ENCRYPTION_KEY` override); never store the master encryption key alongside encrypted credentials.
- **DB-authoritative encrypted tokens & ephemeral `garmin_mcp` bridge:** Keep the **database** as the single OS-independent source of truth for Garmin OAuth tokens (`garth.dumps()`/`loads()` encrypted via AES-256-GCM on `provider_accounts`, using `BLOB SUB_TYPE TEXT` on Firebird—never persisting tokens in `~/.garminconnect`). Kinetiqo's own sync client loads and saves sessions directly from the DB. For the third-party `taxuspt/garmin_mcp` process, materialize decrypted `garth` token files into an **ephemeral runtime directory** (`/tmp/kinetiqo-garmin-tokens` in Docker, `.cache/garmin_mcp_tokens` locally, `0700`/`0600` best-effort) on startup and auth/refresh; guard token sync with a lightweight lock so if `garmin_mcp` refreshes `oauth2_token.json` on disk (newer mtime), Kinetiqo re-encrypts it back into the DB rather than clobbering it. Wipe the runtime directory on disconnect.
- The user can disconnect Garmin and remove stored credentials.

The user selected automatic activation of both Garmin connection paths after Garmin is configured. The UI nevertheless presents them separately, with their own status, credentials and diagnostics. One unified unofficial-integration switch controls both unofficial fallback reads and unofficial writes; it is not split into independent read and write switches.

Because unofficial endpoints may change, fail, trigger anti-bot protections or stop working without notice, all unofficial calls must be isolated behind a dedicated adapter. Core database, normalization and sync policy code must not depend on private endpoint details.

### 3.1.3 Garmin write operations

Kinetiqo may write to Garmin only through the unofficial Garmin Connect adapter:

- Upload a generated FIT file for an eligible Kinetiqo activity that is not present in the active Garmin account.
- Update supported activity metadata (`name`, `description`, `sport`/activity type, `gear`, `commute`, `visibility`) on an existing matched Garmin activity where the private endpoint demonstrably supports that field. Numeric summary metrics are written into newly uploaded FIT files for missing activities, **not** overwritten via `PUT`/`PATCH` on already-existing immutable Garmin activities.
- Never replace, delete and re-upload an existing Garmin activity to change its FIT recording.
- Never claim a metadata operation succeeded if the endpoint did not confirm it.
- Unsupported fields/operations are skipped and reported.

No exact undocumented PUT/POST payload or endpoint shape should be treated as guaranteed based only on community code. Verify each operation against the test account during Phase 0 and cover it with contract tests/fixtures.

## 3.2 Strava integration

Strava remains a secondary, optional, read-only ingestion provider, **with one explicit preserved exception for description auto-updates**:

- Supported ingestion direction: `Strava -> Kinetiqo`.
- Unsupported direction: `Kinetiqo -> Strava` activity creation, FIT upload, edits to non-description fields, or deletes.
- **Preserved exception (`UPDATE_STRAVA_*`):** Existing `UPDATE_STRAVA_*` description-template auto-updates (`src/kinetiqo/strava_description.py`, `profile.update_strava_*`), `strava_agents_config`, and the `kinetiqo_update_strava_description` MCP tool (`KINETIQO_MCP_ALLOW_STRAVA_WRITE`) must **not** be removed or broken. Update them only as needed to resolve internal `activities.id` locally and `activities.strava_activity_id` when calling Strava.
- Strava sync enablement remains user-controlled. Connecting/reconnecting Strava must not silently enable or disable the existing preference.
- Preserve the existing Strava sync setting for existing profiles; do not force an acknowledgement or pause existing active synchronization during upgrade.
- When a user newly enables Strava synchronization, show the policy-risk notice and record the acknowledgement version and timestamp in the profile.
- Strava-origin activities can be included in the later Kinetiqo-to-Garmin migration because the user explicitly chose to upload all eligible Kinetiqo activities regardless of origin.

### 3.2.1 Strava API policy risk — explicit user decision

The user has explicitly chosen to continue retaining Strava API-derived data in the Kinetiqo normalized warehouse and accepts the associated policy risk. This document does **not** claim that this use is compliant with Strava's current API Agreement or Policy.

The Strava API Agreement and Policy are published with an effective date of June 1, 2026. They can change; implementation must review the current text rather than relying on this concept as legal advice. See [Strava API Agreement](https://www.strava.com/legal/api) and [Strava API Policy](https://www.strava.com/legal/api_policy).

The UI notice for newly enabled Strava synchronization must explain, in plain language:

- Kinetiqo will retain supported normalized values derived from Strava API responses.
- Strava is read-only in Kinetiqo, but Strava-derived activity data can be included in Kinetiqo-to-Garmin activity uploads.
- Kinetiqo does not retain raw Strava JSON or original FIT files as an archive.
- Selecting Kinetiqo MCP as the AI data source can expose the combined Kinetiqo warehouse, including activities that were originally imported from Strava.
- The user is choosing to accept the risk; the acknowledgement is not a statement of legal compliance or approval by Strava.

Recommend obtaining written clarification from Strava before relying on this workflow at scale. Existing Strava settings remain untouched during upgrade as expressly decided.

## 3.3 Provider-neutral adapter contract

The synchronization engine must consume a provider-neutral normalized representation rather than depend directly on Garmin or Strava response shapes.

Suggested conceptual objects:

- `ProviderActivity`: provider/account identity, external activity ID, provider activity metadata and supported raw values held only in memory.
- `NormalizedActivity`: Kinetiqo activity summary values mapped to the current schema.
- `NormalizedStream`: timestamped supported telemetry channels prepared for the Kinetiqo `streams` model.
- `ProviderCapabilities`: supported list/detail/download/upload/update/delete operations. Strava write capabilities are always false; Garmin official Personal API write capabilities are false; unofficial Garmin capabilities are individually explicit.

Do not store a raw provider payload on any of these persisted records.

---

## 4. Kinetiqo Data Model and Identity

## 4.1 `profile` identity

Current `profile.athlete_id` is Strava-oriented. Replace it with:

- `profile.id`: new internal auto-incrementing primary key.
- `profile.strava_athlete_id`: nullable external Strava account ID.
- `profile.garmin_user_id` (or verified Garmin account identifier): nullable external Garmin account ID.
- `profile.sync_settings_json`: stored as `TEXT` (PostgreSQL/MySQL) / `BLOB SUB_TYPE TEXT` (Firebird) to stay well below Firebird's 64 KB row-size limit alongside existing `update_strava_*` columns.
- Profile-owned provider credentials, encrypted token/credential material (stored in `provider_accounts` using `BLOB SUB_TYPE TEXT` on Firebird rather than adding large `VARCHAR` columns to `profile`), connection state and synchronization settings.

All profile-related tables and code must use the internal profile key where they refer to Kinetiqo ownership. External account identifiers remain provider identifiers, never primary keys for Kinetiqo-owned records.

## 4.2 `activities` identity

Replace the old Strava-derived primary key with:

| Field | Purpose |
|---|---|
| `id` | Internal Kinetiqo activity ID; auto-incrementing `BIGINT` primary key on all three backends |
| `profile_id` | FK to `profile.id`; explicit owner of the activity |
| `garmin_activity_id` | Nullable external Garmin ID for the active Garmin account in v1 |
| `strava_activity_id` | Nullable external Strava ID for the active Strava account in v1 |

Add appropriate unique constraints/indexes for active provider IDs, scoped to the profile/account model. Provider IDs from different providers are independent namespaces and must never be compared as if they were the same identifier.

The target internal primary key name is **`activities.id`**, not the old `activities.activity_id`. Update the entire codebase to this internal key. There is no URL or API compatibility requirement for historical external-ID-based URLs.

## 4.3 Previous provider accounts and activity associations

The user selected one active account per provider per profile in v1, but also requires account-switch history to be preserved and allows matching across accounts.

Use an account/association model to retain previous account relationships separately. A practical v1 structure is:

- `provider_accounts`: profile, provider (`garmin`/`strava`), external account ID, active/archived state, connection metadata and timestamps.
- `provider_activity_associations`: profile/account, provider, external activity ID, Kinetiqo `activities.id`, and relationship timestamps.

The active account's provider activity IDs may also be materialized in `activities.garmin_activity_id` and `activities.strava_activity_id` for efficient current-account lookups. The association table preserves identifiers from previous accounts and supports future conversion to a fully normalized provider-account relationship model.

Rules:

- At most one active Garmin account and one active Strava account per profile in v1.
- On account change, require explicit user confirmation.
- Preserve all Kinetiqo activities and archived account/activity associations.
- Do not treat a new account's external IDs as belonging to the previous account.
- Match activities across accounts using the same confidence engine; high-confidence matches may link to the existing canonical activity.
- Do not discard an old account association when a new account is connected.
- A later SaaS conversion can promote these tables to the primary provider-identity relationship model without changing `activities.id`.

## 4.4 No field-level provenance or retained source copies

Kinetiqo stores one shared normalized value for each activity field and one shared stream representation per activity. It does not store:

- the provider that last supplied each field;
- the provider that last supplied each telemetry channel;
- previous values replaced by synchronization;
- a second Garmin-only or Strava-only normalized dataset;
- the original FIT file or raw provider JSON.

Provider IDs and account associations are retained strictly for identity and synchronization. They do not imply that Kinetiqo can later tell which provider supplied the current average power, GPS or description.

This is compatible with the agreed conflict engine: each sync compares the incoming **Source** value to the current **Target** value and applies the saved policy at that time. Source/Target refer to the current operation, not a permanent provider preference label.

## 4.5 Related tables and code requiring internal-ID migration

Every FK/reference to the old `activities.activity_id` must be audited and remapped to `activities.id`, including at minimum:

- `streams.activity_id`;
- activity-related `weather` records (even where the current table has no FK);
- `verified_segment_efforts.activity_id` and other segment/trophy structures;
- activity goals/records or any activity-to-goal relationship;
- cached AI responses and activity-specific data;
- sync job payloads, queued IDs, reconciliation references and background tasks;
- web/API routes, template links, charts, DataTables, exports and caches;
- MCP tools/resources/prompts and any client-facing activity IDs;
- CLI commands and scripts;
- local JSON/file indexes such as trophy/verified-KOM caches where keys currently assume Strava activity IDs.

Do not assume the DB FK graph covers every reference. Search the whole repository for `activity_id`, Strava IDs, route parameters and JSON cache keys. Rename variables and method parameters to distinguish `activity_id` (internal) from `strava_activity_id` and `garmin_activity_id` (external).

---

## 5. Normalization Boundary and Field Mapping

## 5.1 Normalization principle

**The existing Kinetiqo `activities` and `streams` schema is the normalization boundary, plus the explicit identity/sync columns and three new metadata columns (`description`, `commute`, `visibility`) defined below.** Garmin data is decoded and stripped to the fields Kinetiqo supports. Do not add Garmin-exclusive physiology or sensor channels just because FIT can encode them.

New `activities` metadata columns required across PostgreSQL, MySQL, and Firebird:
- `description`: `TEXT` (PostgreSQL/MySQL), `BLOB SUB_TYPE TEXT` (Firebird) — nullable activity description/notes.
- `commute`: `BOOLEAN` (PostgreSQL/MySQL), `SMALLINT` (Firebird) — nullable commute flag.
- `visibility`: `VARCHAR(32)` / `TEXT` — nullable activity visibility/privacy level.
- Indoor/trainer state remains encoded through `sport` (`VirtualRide`, `IndoorRide`, `VirtualRun`) per `kinetiqo.sports`.

Strava imports continue populating the existing normalized fields. Garmin imports populate the same fields. Both write into the shared target according to the user's Sync Options.

## 5.2 Summary precedence: FIT vs Garmin API

When both sources provide overlapping Garmin activity fields:

- FIT is authoritative for recorded measurements represented in the file.
- Garmin API is authoritative for activity metadata and Garmin-provided summary values that FIT does not expose.
- If both contain the same recorded measurement, use FIT before applying the provider-to-Kinetiqo sync conflict policy.
- If FIT is unavailable, use supported API values and mark/report the import as partial.

The FIT/API precedence above is an adapter-level rule. The user-configurable conflict policy is applied when comparing the normalized incoming activity against the existing Kinetiqo target.

## 5.3 Summary-field mapping

Map only fields present in the current Kinetiqo activity schema, plus identity/ownership fields added by this concept.

| Garmin FIT/API field | Kinetiqo field | Mapping notes |
|---|---|---|
| Activity/session start timestamp | `start_date` | Convert to timezone-aware UTC internally; respect FIT UTC/local timestamp semantics and activity offset. |
| Sport and sub-sport | `sport` | Deterministic mapping to existing Kinetiqo sport taxonomy; see §5.5. |
| `distance` | `distance` | Meters. |
| `total_elapsed_time` / `elapsedDuration` / `elapsed_time` | `elapsed_time` | Wall-clock elapsed duration, including recording pauses. Prefer FIT session values when present. |
| `total_timer_time` / `movingDuration` / `moving_time` | `moving_time` | Active timer/moving duration. Preserve the distinction from elapsed time. |
| `total_ascent` / `elevationGain` | `total_elevation_gain` | Meters. |
| `total_descent` / API elevation loss | Existing supported elevation-loss field only if already declared in the current Kinetiqo target model; do not add a Garmin-only column solely for this. | Otherwise discard. |
| `enhanced_avg_speed` / `averageSpeed` | `average_speed` | Meters per second. |
| `enhanced_max_speed` / `maxSpeed` | `max_speed` | Meters per second. |
| `avg_heart_rate` / `averageHR` | `average_heartrate` | Convert/round according to the existing Kinetiqo integer convention. |
| `max_heart_rate` / `maxHR` | `max_heartrate` | Existing integer convention. |
| `avg_cadence` / `averageBikingCadence` | `average_cadence` | Cycling rpm. |
| `averageRunningCadenceInStepsPerMinute` | `average_cadence` | Confirm Kinetiqo's established running convention before conversion; Garmin JSON may express total steps/min while FIT/Strava conventions can differ. Unit conversion must be tested, not guessed. |
| `avg_power` / `averagePower` | `average_watts` | Watts. Only mark device-measured power as such when Garmin/source metadata supports it. |
| `max_power` / `maxPower` | `max_watts` | Watts. |
| `normalized_power` / `normalizedPower` | `weighted_average_watts` | Watts, using Kinetiqo's existing meaning. Do not treat Garmin TSS or aerobic effect as equivalent. |
| `total_calories` / `calories` | `calories` | kcal. Confirm semantics of active vs total calories for each source. |
| Mechanical work where available | `kilojoules` | kJ. Do not infer it from power unless Kinetiqo's current import contract already does so. |
| `avg_temperature` / `average_temp` | `average_temp` | Celsius; use existing temperature semantics. |
| Garmin training stress fields | Only map into a Kinetiqo field with equivalent semantics if one already exists and is documented | Do not map Garmin TSS/Training Effect to Strava Relative Effort/`suffer_score`; these are not interchangeable. |

**Important:** exact FIT field names and Garmin JSON variants must be checked against actual representative activity files and payloads in Phase 0. The table is a mapping specification, not a claim that every device sends every field.

## 5.4 FIT record/stream mapping

The current `streams` model contains timestamp, activity ID, sport/athlete fields, GPS latitude/longitude, altitude, heart rate, cadence, speed, cumulative distance, power, temperature, smoothed grade and moving state. Map supported FIT Record messages into those existing channels:

| FIT/API field | Kinetiqo `streams` field | Transformation |
|---|---|---|
| `record.timestamp` | `ts` | Convert FIT epoch to UTC timestamp. |
| `position_lat`, `position_long` | `lat`, `lng` | FIT semicircles to degrees: `degrees = semicircles * 180 / 2^31`. Preserve null when no GPS fix. |
| `enhanced_altitude` / `altitude` | `altitude` | Meters; prefer enhanced value when both are present. |
| `heart_rate` | `heartrate` | bpm. |
| `cadence` and supported fractional cadence | `cadence` | Respect sport-specific cadence convention and existing Kinetiqo semantics. |
| `enhanced_speed` / `speed` | `speed` | m/s; prefer enhanced value when both are present. |
| `distance` | `distance` | Cumulative meters. Do not convert to per-sample distance. |
| `power` | `watts` | Watts. |
| `temperature` | `temp` | Celsius. |
| Computed from altitude/distance | `grade_smooth` | Use Kinetiqo's established smoothing/grade algorithm; avoid division by zero and unrealistic spikes. |
| Timer events + recorded speed/movement | `moving` | Reconstruct active timer intervals; distinguish timer pauses from stationary samples. |

FIT may carry many additional message types such as laps, events, device info, HRV, workout steps and developer fields. These are not persisted unless represented by the existing Kinetiqo model. The original FIT and unrecognized messages are discarded after successful processing.

Garmin's Activity FIT documentation describes the File ID, Activity, Session, Lap, Record, Event and optional message families, and confirms that recording interval can be irregular with Smart Recording. See [Garmin FIT Activity File documentation](https://developer.garmin.com/fit/file-types/activity/) and [Decoding Activity Files](https://developer.garmin.com/fit/articles/cookbook/decoding_activity_files.html).

## 5.5 Sport mapping

Import all supported Garmin activity types. Normalize to the closest existing Kinetiqo sport taxonomy using a deterministic mapping table (not runtime fuzzy classification). If no appropriate existing category exists, map to `Other` and keep the activity.

- Keep each Garmin multisport recording as one Kinetiqo activity in v1. Do not split triathlon legs into separate Kinetiqo activities.
- Use the overall session/parent sport when available; otherwise use the closest existing mapped type or `Other`.
- Keep mapping code in a dedicated sport-mapping module, not scattered across adapters.
- Unit-test the mapping table in both directions where Kinetiqo uploads FIT to Garmin.
- The initial mapping table must be checked against actual Garmin sport/sub-sport payload variants during Phase 0.

Examples of broad mappings (final values must match the actual Kinetiqo sport taxonomy):

| Garmin type examples | Kinetiqo target | Notes |
|---|---|---|
| `road_biking`, `cycling` | Existing road/ride category | Use the closest existing category. |
| `gravel_cycling`, `cyclocross` | Existing gravel category where present; otherwise closest ride category | Avoid inventing a new taxonomy value without product approval. |
| `mountain_biking`, `downhill_biking` | Existing MTB category where present | Deterministic mapping. |
| `indoor_cycling`, `spin` | Existing indoor ride category when present | Respect existing trainer/virtual semantics. |
| `running`, `trail_running`, `treadmill_running` | Existing Run/TrailRun/VirtualRun categories where present | Do not mix sport-specific cadence conventions. |
| `walking`, `hiking` | Existing Walk/Hike categories where present | Otherwise `Other`. |
| skiing/snowboarding variants | Closest existing winter-sport categories | Otherwise `Other`. |
| pool/open-water swimming | Existing Swim category | Do not create separate activities. |
| strength, yoga, rowing, elliptical, unknown future types | Closest existing category; otherwise `Other` | Never silently drop solely because specialized analytics are absent. |

---

## 6. Garmin Telemetry Normalization and Time Semantics

## 6.1 One-second normalization

Garmin streams are normalized to Kinetiqo's selected one-second sampling model:

1. Parse FIT Record timestamps and supported measurements.
2. Identify explicit timer start/stop intervals from FIT Event messages.
3. Split the timeline into recording-active intervals.
4. Resample each active interval to one sample per second.
5. Interpolate missing samples between recorded samples within an active interval, including long gaps, as selected by the user.
6. Do not extrapolate before the first or after the last recorded sample in an active interval.
7. Do not synthesize samples inside an explicitly identified recording pause.
8. Preserve elapsed-time offsets so that a pause remains a gap in the timestamp sequence.
9. Populate `moving` for actual recorded stationary periods as applicable; a recording pause is represented by the absence of samples, not by synthetic `moving=false` samples.

The user's choice to interpolate all gaps is constrained by the later Strava-compatible pause decision: gaps between samples inside an active recording interval are interpolated; explicit timer-stop to timer-start gaps are not filled.

## 6.2 Interpolation behavior

- Continuous numeric channels (e.g. speed, altitude, power, temperature, HR where appropriate): linear interpolation between surrounding observations.
- GPS coordinates: interpolate latitude/longitude only within active recorded intervals and only where valid surrounding fixes exist. Avoid interpolating across a timer pause.
- Cumulative distance: interpolate consistently and ensure the resulting series does not decrease due to interpolation noise.
- Discrete states (e.g. moving): use step/nearest semantics; never use fractional boolean values.
- Do not extrapolate beyond a recording interval's first/last observation.
- Do not infer a sensor channel that is absent for the entire activity.

Because raw FIT will not be retained, the normalized 1 Hz series is the durable Kinetiqo representation. Interpolated values are derived values, not original sensor observations. The application must not describe the resulting stream as raw Garmin telemetry.

## 6.3 Strava time stream behavior

- Use the time offsets and timestamp gaps returned by the Strava API.
- Do not fill a Strava recording-pause gap with artificial samples.
- Preserve the distinction between `elapsed_time` and `moving_time`.
- Do not infer original recording pause events from stream gaps unless the API explicitly provides reliable evidence.

This follows the observable stream model: timestamps represent samples; a recording pause is a gap, while a recorded stop can still have samples with `moving=false`.

## 6.4 Timer pause vs stationary movement

These are distinct concepts:

- **Recording/timer pause:** no samples are expected during the paused interval; keep a gap.
- **Stationary while recording:** samples may exist; retain them and mark `moving=false` when supported/inferred according to the existing Kinetiqo convention.
- `elapsed_time` includes the pause; `moving_time`/timer duration does not.

---

## 7. Synchronization Engine and Matching

## 7.1 Supported directions

| Direction | Read/write behavior | Purpose |
|---|---|---|
| `Garmin -> Kinetiqo` | Read Garmin and write normalized Kinetiqo activity/stream values | Primary ingestion and updates |
| `Kinetiqo -> Garmin` | Read Garmin for matching; upload missing activities; update supported metadata/summary fields | Historical migration and ongoing publish-to-Garmin behavior |
| `Strava -> Kinetiqo` | Read Strava and write normalized Kinetiqo activity/stream values | Optional secondary ingestion |
| `Kinetiqo -> Strava` | Not implemented | Strava is read-only |

The words **Source** and **Target** always mean the incoming side and the destination side of the current direction. They do not permanently mean Garmin or Strava.

## 7.2 Automatic activity matching

Matching is automatic when confidence is sufficient. It must not always attach the highest-scoring candidate when that candidate is weak or ambiguous.

Candidate signals:

- External provider ID already associated with the Kinetiqo activity (exact fast path).
- Canonical sport group / mapped sport.
- Start timestamp difference.
- End timestamp difference using start + elapsed time.
- Elapsed/moving duration difference.
- Distance difference.
- GPS track/route similarity where available.

Configurable values include start/end tolerances, sport match mode, confidence threshold and minimum score margin between best and second-best candidate. The default tolerance values from the earlier draft (start 60 seconds, end 120 seconds) can be used as initial defaults, but all are editable in Sync Options.

Decision rules:

- High-confidence unique match: link automatically.
- Low-confidence or ambiguous match: do not link; add to the matching review queue and log the candidates/reason.
- Exact external ID match: use as the authoritative fast path, subject to account namespace validation.
- A user can confirm or reject a match manually.
- Matching can operate across previously connected accounts for the same profile.
- An ambiguous match does not block Garmin uploads by default. A Sync Options flag can pause uploads until ambiguous matches are resolved; default is **off**.

## 7.3 Manual matching and provider-ID conflict handling

The review UI shows candidate records side by side, including date/time, sport, duration, distance, summary metrics, GPS/route comparison where possible, provider account and external IDs.

Manual resolution must preserve provider identity:

- The user can confirm a valid association or reject it.
- If two Kinetiqo rows have different external activity IDs from the same provider account, do not automatically merge them.
- Present the conflict for manual resolution. Let the user choose which provider association remains attached to the canonical active-account activity; preserve the other association in the account-history relationship model and keep the other Kinetiqo activity separate.
- Never silently discard an external provider ID.

## 7.4 Duplicate Kinetiqo activity merge

When two Kinetiqo activities are confirmed to represent the same real-world activity:

1. Keep the oldest internal `activities.id`.
2. Resolve each metadata and numeric field using that direction's saved conflict policy.
3. Resolve each stream channel using its saved stream policy.
4. Attach non-conflicting provider IDs/associations.
5. Remap every dependent record and FK to the surviving internal ID.
6. Validate no dangling references remain.
7. Delete the duplicate activity row only after all validation succeeds.

Do **not** automatically merge if both rows have different external activity IDs for the same provider account. Use the manual provider-ID conflict flow instead.

## 7.5 Activity eligibility and upload direction

Kinetiqo uploads **all eligible activities missing from Garmin**, regardless of whether the normalized activity originally came from Garmin, Strava or manual entry.

- Eligibility baseline: an activity must have a valid `start_date`, a mapped sport, positive duration (`elapsed_time > 0` or `moving_time > 0`) or positive `distance > 0`, and pass Kinetiqo's FIT validator.
- GPS is not a mandatory eligibility condition.
- Summary-only/manual activities may be uploaded when Kinetiqo can generate a FIT file that conforms to the required FIT Activity structure and Garmin accepts it.
- Do not invent GPS, power, heart rate or other sensor data to make a file look complete.
- If the FIT writer cannot produce a valid/accepted file for a summary-only activity, report it as unsupported/failed; do not silently drop it.
- The generated FIT contains only fields Kinetiqo retains in its normalized schema.
- **Anti-reupload protection on Garmin deletion:** Track upload/sync state on the activity or association. If an activity was previously linked or uploaded to the active Garmin account and is later confirmed deleted on Garmin while Kinetiqo's deletion policy is `Keep`, mark it as unlinked/deleted-at-target and **do not** automatically re-upload it on subsequent syncs unless the user explicitly triggers a manual retry/re-upload in the UI.

Garmin's FIT Activity format defines required messages/fields for a valid Activity file. The implementation must validate generated files with the FIT parser/validator and verify Garmin acceptance with representative activities. See [Garmin FIT encoding guidance](https://developer.garmin.com/fit/articles/cookbook/encoding_activity_files.html).

## 7.6 Initial historical migration order

After Garmin is connected and synchronization is enabled, migration runs automatically; no separate migration wizard is required.

1. Retrieve all available Garmin activity history.
2. Import/normalize it into Kinetiqo and associate Garmin external IDs.
3. Retrieve all available Strava activity history when Strava sync is enabled for the profile.
4. Import/normalize Strava activities and run duplicate matching/merging.
5. Place ambiguous cases in the review queue.
6. Upload eligible Kinetiqo activities missing from Garmin. By default, do not wait for all ambiguous matches to be reviewed. The user can enable **Wait for ambiguous matches before Garmin uploads** to pause that upload phase.
7. Continue with independent scheduled incremental synchronization.

Retrieve all available history exposed by the configured provider APIs by default; no Kinetiqo-imposed date cutoff. Use chunked date-range queries and unofficial Connect fallback where Personal API caps lookback (typically ~5 years), respecting provider pagination, API limits, and access constraints. Accounts with older archives blocked by Garmin API caps can retain historical data already in Kinetiqo/Strava or use a future manual Garmin GDPR ZIP import.

---

## 8. Conflict Resolution and Stream Policies

All rules in this section are editable independently for each direction and each supported field/channel. The complete configuration is stored under the profile.

## 8.1 Metadata conflict rules

Every supported metadata field has one of:

- `source`: incoming value wins when both sides contain a value.
- `target`: existing destination value wins when both sides contain a value.
- `skip`: do not synchronize this field.

Supported metadata fields (all persisted in `activities` and editable per direction where supported by the destination provider):

- Activity name (`name`).
- Description/notes (`description` — newly added column).
- Sport/activity type (`sport` — including indoor/trainer distinction via `VirtualRide`, `IndoorRide`, `VirtualRun`).
- Gear association (`gear_id`).
- Workout type (`workout_type`).
- Commute flag (`commute` — newly added column).
- Privacy/visibility (`visibility` — newly added column, where destination API supports it).

If the source value is non-NULL and the target is NULL, fill the missing value. If the source is NULL and the target is non-NULL, preserve the target. A NULL value must not erase a non-NULL value under Source or Target. `skip` skips the field regardless.

## 8.2 Numeric metric conflict rules

Every supported numeric field has one of:

- `source`: incoming numeric value wins when both sides are non-NULL.
- `target`: existing destination value wins when both sides are non-NULL.
- `higher`: keep the numerically greater value.
- `lower`: keep the numerically smaller value.

This is literal numeric comparison, **not a claim that higher or lower means better**. For example, higher average HR is not inherently better. The user is choosing a conflict rule, not asking Kinetiqo to infer measurement quality.

If one value is NULL and the other is non-NULL, the non-NULL value wins regardless of Source/Target/Higher/Lower. If both are NULL, no update is needed.

Apply independently to every supported metric, for example:

- distance;
- total elevation gain;
- elevation high/low where supported;
- moving time and elapsed time;
- average/max speed;
- average/max heart rate;
- average/max power;
- weighted/normalized power;
- average cadence;
- calories;
- kilojoules;
- average temperature.

The list must be derived from the actual current schema, not from every Garmin field. Garmin summary values that are not semantically equivalent to a Kinetiqo metric must not be mapped into it.

## 8.3 Stream/telemetry policies

Use one shared Kinetiqo stream target. Each channel has its own policy per synchronization direction:

| Policy | Meaning |
|---|---|
| `import_if_missing` | Import this channel only when the target has no samples/values for it. |
| `always_overwrite` | Replace the target's values for this channel with the incoming normalized channel. |
| `keep_target` | Preserve the existing target channel; do not replace it. |
| `skip` | Do not import/synchronize this channel. |

Configure independently for GPS (lat/lng), altitude, heart rate, cadence, speed, cumulative distance, power, temperature, smoothed grade and moving where applicable.

With shared storage:

- Incoming Garmin power can overwrite the existing Kinetiqo power channel, including data that previously came from Strava.
- Incoming Strava power can later replace the same channel if its policy says so.
- Do not retain the overwritten provider dataset.
- Do not merge samples from different recordings into one synthetic series.
- Replacing one channel must not unintentionally clear unrelated channels.
- Timestamp alignment and NULL behavior must be deterministic when channel rows are updated.

## 8.4 Garmin recordings are immutable

The `Kinetiqo -> Garmin` sync policy may update supported **metadata** fields (`name`, `description`, `sport`, `gear_id`, `commute`, `visibility`) on matched Garmin activities. It must never modify summary metrics on existing Garmin activities or delete/re-upload the existing activity to replace FIT telemetry. Any legacy “Tier 2 FIT replacement” setting from the earlier draft is removed from the specification and UI.

## 8.5 Missing activities and deletion behavior

The dedicated Sync Options page exposes source-only/target-only behavior and deletion policy per provider and direction.

Deletion options available to the user are exactly:

- **Keep** (default): keep the activity in the synchronization target.
- **Delete**: delete the activity from the synchronization target only, when source deletion is positively confirmed.

Rules:

- Deletion is scoped to the synchronization target. It does not propagate to other providers.
- A Garmin deletion configured as Delete may delete the Kinetiqo logical activity even when a Strava association still exists. It does not delete Strava's activity. A later Strava sync may re-import it as a new Kinetiqo activity ID.
- A manual deletion in Kinetiqo is local only. It never deletes the linked Garmin or Strava activity. A future provider sync may re-import it with a new internal Kinetiqo ID.
- Disconnecting a provider never deletes imported activities.
- Provider deletion detection is strict: only a reliable explicit deletion signal or authoritative provider confirmation can trigger Delete.
- Absence from an activity list, incomplete pagination, a failed request, permission issue, timeout, expired token or temporary not-found response is not enough evidence.
- If deletion cannot be verified, Keep and log the uncertainty. Do not ask the user in a queue and do not guess.

If a provider does not expose a reliable deletion signal, automatic Delete propagation for that provider cannot safely be performed. The policy remains visible, but runtime behavior must fail safe to Keep and report the limitation.

---

## 9. Dedicated Sync Options Page

A dedicated **Sync Options** page is a core requirement. Do not implement the settings only as a small modal or environment variables.

Every synchronization flag must be discoverable and configurable in the UI. All values are validated server-side and persisted in the database under the Kinetiqo profile. UI state is never the only copy of a setting.

### 9.1 Persistence model

A versioned configuration document (e.g. `profile.sync_settings_json`) may hold the full set of sync flags, with strict schema validation and defaults. It must be loaded from and saved to the database through repository methods. Include a settings schema version so future upgrades can migrate/validate the configuration.

Sensitive credentials are stored encrypted in dedicated profile-scoped fields or a dedicated profile-owned credential table, not mixed as plaintext in the JSON settings document.

All settings must be profile-owned from v1. When Kinetiqo becomes SaaS, the profile can become tenant-owned without changing the meaning of each setting.

### 9.2 Page organization

The page should organize options in clear groups, not hide most flags in code:

1. **Connections:** Garmin Personal API, unofficial Garmin Connect credentials/status, Strava connection/status, connect/disconnect, account identity and risk notice.
2. **Provider enablement and direction:** Garmin ingestion, Garmin uploads, Strava ingestion; Strava remains user-controlled and existing setting is preserved.
3. **Activity matching:** external-ID fast path, sport matching, start/end tolerance, confidence threshold, candidate margin and manual review.
4. **Metadata conflict rules:** per-field Source/Target/Skip.
5. **Numeric metric conflict rules:** per-field Source/Target/Higher/Lower.
6. **Telemetry stream rules:** per-channel Import if missing/Always overwrite/Keep target/Skip.
7. **Missing/deleted activity rules:** source-only/target-only action plus Keep/Delete deletion choice per direction.
8. **Garmin upload behavior:** upload all eligible missing activities; upload eligibility/errors; unsupported metadata warnings; never replace existing Garmin FIT.
9. **Migration behavior:** wait for ambiguous matches before uploads (default off); initial automatic full-history reconciliation; no date cutoff.
10. **Schedules and rate limits:** independent Garmin/Strava incremental schedules, independent full reconciliation cadence, request pacing and retry policy.
11. **AI data source:** one global choice for both AI Chat and AI Coach (see §10).
12. **Policy acknowledgements and diagnostics:** Strava acknowledgement for new activation, sync errors, last success and connection state.

### 9.3 Settings flags and defaults

Defaults below are initial suggested values from the reviewed concept. Every value is editable unless stated as a hard safety rule.

| Setting | Default | Notes |
|---|---|---|
| Garmin official Personal API reads | Enabled/configured as primary read path | Requires Personal API key/token setup. |
| Unofficial Garmin Connect integration | Activated as part of Garmin setup | One unified switch controls fallback reads and writes. Clearly warn that it is unofficial. |
| Strava sync | Preserve current profile setting | Never auto-enable/disable on connection or upgrade. |
| Strava direction | `Strava -> Kinetiqo` only | No Strava writes. |
| Activity matching by external ID | Enabled | Exact provider/account ID first. |
| Sport matching | Canonical mapped sport/group | User configurable. |
| Start tolerance | 60 seconds initial default | Configurable. |
| End tolerance | 120 seconds initial default | Configurable. |
| Match confidence threshold | High-confidence threshold | Configurable; exact numeric default to be selected/validated in implementation and fixtures. |
| Wait for ambiguous matches before Garmin uploads | **Off** | Uploads can proceed while ambiguous cases remain queued. |
| Numeric conflicts | Per-field; Garmin-first defaults for Garmin ingestion | Source/Target/Higher/Lower. |
| Metadata conflicts | Per-field; Garmin-first defaults for Garmin ingestion | Source/Target/Skip. |
| Garmin stream conflict | Always overwrite as initial default | Independently configurable per channel. |
| Strava stream conflict | Import if missing as initial default | Independently configurable per channel. |
| Deletion action | Keep | Keep/Delete, independently per provider/direction. |
| Garmin uploads | All eligible Kinetiqo activities missing from Garmin | Includes Strava-origin and manual activities. |
| Replace Garmin FIT | Not available | Existing Garmin recordings are immutable. |
| Initial historical import | All available history | No date cutoff. |
| Garmin full reconciliation | Every 30 days | Configurable. |
| Strava full reconciliation | Every 30 days | Independent and configurable; preserve current enabled state. |
| Incremental schedules | Independent by provider | User-configurable. |
| Upload retries | 5 retries after initial attempt | 6 total attempts; retry transient failures only. |
| Continue after failed upload | Enabled | A failed activity does not block other activities. |
| Retry backoff | Exponential | Honor Retry-After/rate-limit guidance where available. |
| Manual deletion in Kinetiqo | Local only | Never propagates to providers. |

### 9.4 Settings validation

- Validate settings using a typed schema on the server; return HTTP 422 with field-specific messages for invalid values.
- Validate combinations (e.g. Strava write direction is unsupported; FIT replacement cannot be enabled because it is not a supported control).
- Do not trust values from the browser.
- Save the complete normalized configuration transactionally.
- Provide clear reset-to-defaults behavior without resetting provider credentials or account history.
- A setting change applies to future sync operations; do not silently rewrite existing data merely because a policy changed.

---

## 10. AI Chat and AI Coach Data Source (`taxuspt/garmin_mcp` vs. Kinetiqo MCP)

There is one global AI data-source setting, shared by AI Chat and AI Coach (`chat_service` / `run_agent_prompt`). It is stored under the profile (`sync_settings_json.ai_data_source`) and exposed on the Sync Options page and the AI settings surface.

Available choices:

| Choice | Data source | Behavior |
|---|---|---|
| `garmin_mcp` | **Garmin MCP** (bundled & sideloaded [`taxuspt/garmin_mcp`](https://github.com/taxuspt/garmin_mcp)) | Retrieve full Garmin Connect activity, health, wellness, sleep, and HRV data directly through `taxuspt/garmin_mcp`. Higher remote API/token cost; not limited to the subset stored in Kinetiqo. |
| `kinetiqo_mcp` | **Kinetiqo MCP** (local in-process warehouse MCP) | Query Kinetiqo's local normalized warehouse (`activities`, `streams`, analytics), which can contain Garmin-, Strava-, and manually sourced data. |

### 10.1 UI Guidance & Trade-Off Explanation

The Sync Options and AI settings UI must explicitly explain both trade-offs:

- **Dataset scope vs. cost:** **`kinetiqo_mcp` operates on Kinetiqo's reduced normalized dataset (no sleep, HRV, body battery, or unstored Garmin metrics), but is much cheaper and faster** (zero external Garmin round-trips, compact analytical summaries, lower LLM token usage) than `garmin_mcp`.
- **Strava provenance notice:** Because Kinetiqo does not retain field-level provenance, `kinetiqo_mcp` exposes the combined warehouse and may surface Strava-derived normalized values.
- **No automatic fallback:** Both AI Chat and AI Coach use the single selected source. If `garmin_mcp` is selected and unavailable/unauthenticated (or `kinetiqo_mcp` lacks a Garmin-only metric), report the limitation explicitly rather than silently switching sources or inferring a source from activity origin.

### 10.2 `taxuspt/garmin_mcp` Packaging, Token Bridge, Runtime Limits, and Debug Execution

1. **Isolated packaging (no `--only-binary=:all:` / `requirements.txt` conflicts):**
   - `Dockerfile.web` and `Dockerfile.mcp` enforce `pip install --only-binary=:all:` without `git` for Kinetiqo's main Python 3.14 environment, while `taxuspt/garmin_mcp` is installed from GitHub with its own `mcp` / `garminconnect` / `fitparse` pins.
   - **Docker:** Install `taxuspt/garmin_mcp` (pinned to an explicit commit SHA) in a separate builder stage into an isolated virtualenv **`/opt/garmin-mcp`** and copy `/opt/garmin-mcp` into the runtime image, leaving Kinetiqo's `/usr/local` environment untouched.
   - **Local non-Docker development (Windows / Linux / macOS):** Following the same pattern as `development/download-vendor-libraries.py` (`development/bin/tailwindcss`), provide **`development/download-garmin-mcp.py`** to create a gitignored isolated virtualenv at **`development/garmin-mcp/`** (`Scripts/garmin-mcp.exe` on Windows, `bin/garmin-mcp` on Linux/macOS) pinned to the exact same commit SHA. Kinetiqo resolves `GARMIN_MCP_CMD` automatically (`GARMIN_MCP_CMD` env override → `development/garmin-mcp/...` → `/opt/garmin-mcp/bin/garmin-mcp`).

2. **DB-authoritative `GARMINTOKENS` credential bridge (no manual `garmin-mcp-auth`):**
   - Persist encrypted Garmin `garth` OAuth tokens in the database (`provider_accounts`) as the single OS-independent source of truth.
   - At runtime, materialize decrypted `garth` token files into an **ephemeral runtime directory** (`/tmp/kinetiqo-garmin-tokens` in Docker, `.cache/garmin_mcp_tokens` locally, `0700`/`0600` best-effort) and point `GARMINTOKENS` there (or pass base64 `GARMINTOKENS` directly if verified supported in Phase 0). Sync refreshed `oauth2_token.json` updates back to the encrypted DB under a lock, and wipe the runtime directory on disconnect.

3. **Docker / Production sideloading (`build/entrypoint.sh` & `Dockerfile.web`):**
   - In `build/entrypoint.sh`, after `migrate` and before `gunicorn`, start `/opt/garmin-mcp/bin/garmin-mcp` as a sideloaded local HTTP daemon bound to loopback only:
     - `GARMIN_MCP_TRANSPORT=streamable-http`
     - `GARMIN_MCP_HOST=127.0.0.1`
     - `GARMIN_MCP_PORT=8001` (configurable via `GARMIN_MCP_PORT`)
     - `GARMIN_MCP_HTTP_TOKEN=<per-boot random secret generated in entrypoint.sh>`
     - `GARMINTOKENS=/tmp/kinetiqo-garmin-tokens`
   - Export `GARMIN_MCP_URL=http://127.0.0.1:8001/mcp` and `GARMIN_MCP_HTTP_TOKEN` to the Gunicorn web process so Kinetiqo's MCP client authenticates over loopback with zero public exposure.

4. **Local Debug Mode (while developing/coding without Docker):**
   - **Zero-config default (`GARMIN_MCP_URL` unset):** Run `python development/download-garmin-mcp.py` once. When `ai_data_source == "garmin_mcp"` and `GARMIN_MCP_URL` is unset, `chat/tools.py` automatically spawns the local `development/garmin-mcp` binary on demand over **`stdio` transport** (passing `GARMINTOKENS=.cache/garmin_mcp_tokens`). Running `python src/kinetiqo.py web` works immediately with no extra terminal.
   - **Attached daemon mode (`GARMIN_MCP_URL` set):** For debugging `garmin_mcp` independently with live logs/breakpoints, start `development/garmin-mcp/.../garmin-mcp` in a separate terminal with `GARMIN_MCP_TRANSPORT=streamable-http GARMIN_MCP_PORT=8001 GARMINTOKENS=.cache/garmin_mcp_tokens` and set `GARMIN_MCP_URL=http://127.0.0.1:8001/mcp`.

5. **Runtime timeouts, tool-schema budget, and unmatched activities:**
   - **Tool timeout:** Use a **30s** per-tool timeout for remote `garmin_mcp` calls (keeping `kinetiqo_mcp` at **10s** in `chat/config.py`).
   - **Tool allowlist:** Expose a curated default `garmin_mcp` tool allowlist in `chat/tools.py` (with an optional setting to unlock all `taxuspt/garmin_mcp` tools) so smaller LLMs are not overwhelmed by 25–30+ tool schemas.
   - **Unmatched activities in AI Coach:** If `ai_data_source == "garmin_mcp"` and the user invokes AI Coach on an activity with `garmin_activity_id IS NULL`, pass the activity's already-loaded Kinetiqo summary context (or return a clear notice explaining no Garmin record is linked and offering no automatic switch to `kinetiqo_mcp`).

---

## 11. Scheduling, Incremental Sync, Full Reconciliation, and Retries

## 11.1 In-app DB-locked scheduler and independent provider schedules

Remove the OS `cron` / `/tmp/crontab` dependency from `build/entrypoint.sh` and `Dockerfile.web`. Scheduling is managed inside Kinetiqo so Sync Options schedule changes take effect live without container restarts:

- **Single-process / leader execution:** Start a single dedicated scheduler loop (`python src/kinetiqo.py scheduler`) in `build/entrypoint.sh` alongside `gunicorn` and `mcp` (and optionally run a DB-leader scheduler thread in `kinetiqo.py web` for local non-Docker runs).
- **Multi-worker / multi-instance safety:** Every scheduled dispatch must acquire a **durable database lease lock** (`sync_execution_lock` / per-provider lock keys) before firing, guaranteeing that multiple Gunicorn workers or duplicate container instances never double-trigger a scheduled run.
- **Isolated sync execution:** When a provider's scheduled run becomes due, the scheduler spawns a fresh `kinetiqo.py sync ...` process for that provider/direction so memory (FIT parsing, pandas) stays isolated per run.
- **Backward-compatible env seeding:** If `FULL_SYNC` or `FAST_SYNC` environment variables are set and the profile has no saved custom schedule yet, seed the initial DB schedules from them during startup/migration.

Garmin and Strava have separate settings and state for:

- incremental synchronization frequency;
- full reconciliation frequency;
- last successful sync/checkpoint;
- next scheduled run;
- request pacing/rate limit state;
- retry/error state.

Full reconciliation default is every 30 days for each enabled provider. The user can change it. Incremental and full schedules are independent.

All settings are profile-persisted. Existing Strava enablement is preserved.

## 11.2 Incremental and full behavior

- Incremental sync discovers new/updated records since its durable provider checkpoint and may include a small overlap window to tolerate provider ordering/time drift.
- Full reconciliation re-enumerates the provider's available activity history and repairs missed links/updates. It must not infer deletion from missing results.
- The initial migration retrieves all available history; later recurring full reconciliation can use provider paging and configured scope while preserving correctness.
- Each run records its completion state only after all required pages are processed successfully.

## 11.3 Retry policy

- Retry transient network errors, HTTP 5xx, recoverable rate limits and temporary service failures.
- Maximum **5 retries after the initial attempt** (maximum 6 total attempts) by default.
- Use exponential backoff and respect provider Retry-After/anti-bot instructions where available.
- **Bulk upload pacing & HTTP 409 duplicate handling:** Enforce configurable inter-upload delay and optional max-uploads-per-run batch size in Sync Options so large historical migrations do not trigger Garmin Connect anti-bot locks. Treat **HTTP 409 / Garmin duplicate-activity responses** during upload as a **non-error link signal**—query Garmin for the matching activity by timestamp/sport and attach its `garmin_activity_id` (or queue for conflict review if ambiguous) rather than consuming retries.
- Do not retry permanent authentication errors, unsupported activity types, malformed FIT or deterministic validation errors until the user fixes the issue.
- A failed upload does not block other activities. Continue the bulk migration and record each failed activity for manual retry.
- Expose retry limit, upload delay, and batch-size pacing values in Sync Options, with 5 as the default retry count.

## 11.4 Checkpointing and idempotency

- Provider enumeration checkpoints are provider/account/direction-specific.
- Upload operations must be idempotent where possible: check provider external-ID association before each upload, and re-check before retrying after an uncertain timeout.
- Do not blindly retry an upload if the previous request may have succeeded but the response was lost. First search Garmin for the activity using matching criteria to avoid creating duplicates.
- Sync jobs survive process restarts through durable job state/checkpoints.
- Concurrent sync jobs for the same profile/provider/direction must be serialized or guarded by a durable lock.

---

## 12. Account Lifecycle and Deletion Semantics

## 12.1 Disconnecting a provider

Disconnect means remove access, not delete warehouse records.

- Remove credentials/tokens for that provider.
- Stop that provider's scheduled sync.
- Preserve activities, streams, external IDs and account associations.
- Do not modify the other provider.

Reconnecting the same account restores existing associations and resumes sync without unnecessary duplicates.

## 12.2 Switching to a different provider account

- Detect account ID change.
- Require explicit confirmation.
- Preserve prior account/activity associations in the association-history tables.
- Keep all Kinetiqo activities.
- Import the new account's history and run matching across accounts.
- High-confidence matches may attach the new account's ID to the existing canonical activity.
- Ambiguous matches go to manual review.
- Never overwrite an old account's external ID as if it belonged to the new account.

## 12.3 Manual activity deletion

Deleting an activity manually in Kinetiqo deletes only the Kinetiqo record and its dependent rows as defined by the application. It never sends a delete request to Garmin or Strava and creates no permanent suppression tombstone. If the activity still exists at a provider, a future sync may re-import it with a new `activities.id`.

## 12.4 Provider-confirmed deletion

When a provider deletion is positively confirmed and the relevant direction's policy is Delete, delete only from the synchronization target. For example:

- Garmin -> Kinetiqo deletion may remove the Kinetiqo logical activity, even if its Strava link still existed.
- The Strava activity itself is not modified.
- A later Strava import may recreate the Kinetiqo activity.

If deletion is not positively verified, keep the Kinetiqo activity and log the uncertainty.

---

## 13. Database Migration and Startup Lifecycle

The identity change is a major, breaking migration. It must be automatic at startup; the user should not need to run hand-written SQL or provide external migration tools.

## 13.1 Startup integration

All application launch modes must use one pre-server bootstrap path. Migration must run once in the parent/bootstrap process before Gunicorn workers, the in-app scheduler, web requests, or MCP services can write to the database. Do not run structural migrations independently in every web worker.

- **Optional Strava configuration & fresh Garmin-only bootstrap:** `STRAVA_CLIENT_ID`, `STRAVA_CLIENT_SECRET`, and `STRAVA_REFRESH_TOKEN` are **optional** at startup (`validate_config` must not fail when Strava is unconfigured). If `profile` is empty on a brand-new database, bootstrap automatically seeds a default `profile` row (`id=1`) so a fresh Garmin-only deployment can immediately open Sync Options and connect Garmin.
- **Docker entrypoint integration (`build/entrypoint.sh`):** Run `flightcheck`, then invoke an explicit single-process migration command (`python src/kinetiqo.py migrate`), and **only after it exits 0** start `kinetiqo.py scheduler`, `kinetiqo.py mcp`, sideloaded `garmin-mcp`, and `gunicorn`. Local CLI commands (`kinetiqo.py web`, `sync`, `mcp`, `scheduler`) invoke the same locked `initialize_schema()` / migration runner before serving. A health/flightcheck-only command (`flightcheck`) must not mutate schema or start an application before migrations have completed.

The application remains unavailable until all required migrations and validation complete.

## 13.2 Versioned migrations

Introduce a dedicated migration runner with ordered, immutable migration versions, for example:

```text
src/kinetiqo/db/
  migrations/
    __init__.py
    runner.py
    versions/
      v001_profile_identity.py
      v002_activity_internal_id.py
      v003_provider_account_associations.py
      v004_sync_settings.py
```

The exact version grouping may differ, but each migration must be:

- versioned and immutable after release;
- applicable to PostgreSQL, MySQL and Firebird;
- idempotent/resumable where feasible;
- checkpointed at safe phase boundaries;
- validated before being marked complete.

A migration metadata table (e.g. `schema_migrations`) records version, applied timestamp, checksum and status/checkpoint information. It must be included in all applicable schema definitions so current schema reconciliation does not delete it.

## 13.3 Version-aware schema reconciliation order

The user prefers schema reconciliation before migrations, but the current `SchemaManager` can remove undeclared tables and columns. Therefore reconciliation must be version-aware:

1. Connect to the database.
2. Acquire a database-wide/profile-independent migration lock (one schema upgrade per DB at a time).
3. Detect the current schema using the migration table and structural fingerprints.
4. If the schema is recognized, create the pre-migration backup.
5. Reconcile against the **recognized source-version schema**, not the latest schema.
6. Apply the ordered versioned migrations.
7. Reconcile against the latest target schema.
8. Run integrity checks, update migration version and release the lock.
9. Only then start services.

This satisfies the requested reconciliation-before-migration order without dropping legacy columns needed by the migration itself.

The existing automatic cleanup behavior is retained by decision: tables/columns not declared by the selected version's `SCHEMA_DEFINITION` may be dropped. This includes custom tables/columns added directly by an operator. Document this as a deliberate behavior. Every Kinetiqo-owned migration/control table must be declared in the relevant schema definition.

## 13.4 Schema detection

- Recognize all supported historical Kinetiqo schema shapes explicitly.
- Existing databases without `schema_migrations` are classified using structural fingerprints and known historical layouts.
- If the schema is unknown, partially modified or inconsistent with every supported signature, abort startup. Never guess the migration path.
- Do not run latest-schema destructive reconciliation against an unknown database.

## 13.5 Activity ID migration algorithm

The migration from Strava-as-PK to `activities.id` must use a deterministic mapping and update all dependencies.

Conceptual steps:

1. Preflight: detect backend/version, row counts, current PK/FKs/indexes, duplicate external IDs, orphan records and supported tables.
2. Backup and backup verification (see §13.7).
3. Create staging/mapping structure from old `activities.activity_id` to newly allocated internal `activities.id`.
4. Populate `strava_activity_id` from the old activity ID for legacy rows, unless a validated existing external ID is already present.
5. Generate a new internal ID for every existing activity (do not preserve old numeric activity IDs as internal IDs).
6. Add/backfill `profile_id` using the existing single profile; create/assign internal `profile.id` and map the old Strava athlete key to `profile.strava_athlete_id`.
7. Remap every child relation and every application-owned activity reference to new `activities.id` using the mapping. For multi-million-row `streams` tables, drop `streams` foreign keys and secondary indexes before bulk-remapping via the mapping table (or batched chunks), recreate indexes/FK afterward, and emit periodic progress logs during backup, test-restore, and remap so container orchestrators see liveness. (Normal startups with no pending migration skip backup and remap in <1s.)
8. Rebuild indexes, primary keys, unique constraints, FKs and sequences/identity generators. Also remap `posters-cache/verified_koms.json` and `verified_trophies.json` keys where present (and allow persisting them under `/data` when mounted).
9. Validate row counts, unique constraints, FK integrity, no orphans and sample records/streams.
10. Switch application code to the new identity model as one coordinated release; do not run mixed old/new application versions against a partially migrated DB.
11. Mark migration complete only after all validations pass.

The mapping should remain available until the migration is fully validated and may then be removed unless it is required as an operational audit artifact. It is not the new permanent provider association model.

## 13.6 Migration coverage

Audit and update:

- `activities` primary key and every dependent FK/index;
- `streams`, weather, verified segment efforts, trophies/records and related caches;
- `profile` PK and all profile-owned settings/tokens;
- activity goals, AI/chat sessions and data ownership where references exist;
- sync jobs, locks, checkpoints and queued activity IDs;
- all repository implementations and SQL query builders;
- routes, templates, APIs, MCP schemas and external-facing identifiers;
- local JSON files/caches and scheduled command payloads.

All three DB backends must have migration implementations and equivalent tests. Keep zero ORM and parameterized SQL.

## 13.7 Automatic backup and recovery policy

Backup decisions:

- Backup location default: `/data/backups/migrations/` (persistent storage), override via a dedicated environment variable.
- Keep all migration backups indefinitely; never auto-delete them.
- Back up the complete Kinetiqo-managed database: all declared Kinetiqo tables, data, schema definitions, constraints, indexes, relationships and sequence/auto-increment state.
- Do not attempt to preserve arbitrary external tables/columns; this is consistent with the selected schema reconciliation behavior.
- Backups are unencrypted. Rely on host/filesystem and disk-level protection. Kinetiqo does not enforce/chmod backup directory/file permissions; administrator owns filesystem permissions.
- Do not require the user to install or provide `pg_dump`, `pg_restore`, `mysqldump`, `mysql` or `gbak` executables.
- Implement backup/restore using Python and the existing database drivers. Firebird may use the Firebird driver's Services API if available; PostgreSQL/MySQL (and Firebird fallback) use a Kinetiqo-managed **streaming compressed archive (`.tar.gz`)** containing `manifest.json` (schema version, table definitions, row counts, sequence/generator values, and SHA-256 checksums) plus chunked per-table JSONL files so large `streams` tables stream without OOM.
- Always verify backup existence, non-zero/plausible size, archive decompression, SHA-256 checksums, format metadata, and Python row deserialization.
- Attempt isolated test restoration when the database permissions/capabilities permit (e.g., temporary `CREATE SCHEMA` in PostgreSQL, temporary database in MySQL, or temporary `.fdb` in Firebird, dropped cleanly afterward and never touching live tables). If scratch creation/restore is denied by permissions, log a warning and proceed after full archive/checksum/deserialization verification (best-effort verification is accepted). If backup creation itself fails, abort migration.

Important limitation: Python-driver logical backups for PostgreSQL/MySQL are Kinetiqo implementations, not equivalent to engine-native physical backups. They must include Kinetiqo-owned schema objects, data and sequence state and be tested per supported server version. A checksum is not proof of restorable contents.

### Failure recovery

- If a migration fails, stop startup and automatically attempt to restore the verified pre-migration backup.
- Verify the restored schema version, table/row integrity and basic database availability.
- If restoration succeeds and validation passes, report recovery in logs; do not silently mark the failed migration complete.
- If restoration fails or cannot be validated, stop completely. Do not make further automatic changes. Preserve the backup, checkpoints and logs for administrator intervention.
- Application writes must be blocked while migration/restore is in progress.
- Backup creation failure is a hard stop. Lack of optional isolated test-restore capability is a warning, not a hard stop, per the user's selected best-effort policy.

## 13.8 Migration observability

No dedicated migration status page is required. Use structured application logs (visible through standard process/container logs) for:

- database backend and detected schema version;
- migration lock acquisition/wait;
- backup path, size, checksum and verification outcome;
- each migration version/phase/checkpoint;
- row counts before/after remap;
- constraint/index rebuilds;
- integrity validation summary;
- recovery attempts and result.

Never log database passwords, provider credentials, encryption keys or tokens.

---

## 14. Implementation Architecture and Code Areas

The following is a target decomposition; exact module boundaries can be refined during implementation without changing the decisions above.

| Area | Responsibility |
|---|---|
| `src/kinetiqo/garmin/` or `src/kinetiqo/garmin.py` | Official Personal API client, unofficial Garmin Connect client, auth/MFA, capability mapping |
| `src/kinetiqo/strava.py` | Existing Strava read client; keep write capability absent |
| `src/kinetiqo/providers/` | Provider-neutral interfaces, activity representation, normalized field mapping |
| `src/kinetiqo/fit/` | FIT parse, FIT write, FIT validation and 1 Hz resampling/pause logic |
| `src/kinetiqo/sync.py` | Directional orchestration, matching, conflict resolver, activity merge/delete, retries/checkpoints |
| `src/kinetiqo/db/schema.py` | Latest schema definitions and version-aware schema snapshots/reconciliation |
| `src/kinetiqo/db/migrations/` | Version detection, lock, ordered migrations, backup/restore and integrity validation |
| `src/kinetiqo/db/repository.py` | Backend-neutral repository contracts using internal IDs |
| `src/kinetiqo/db/postgresql.py` | PostgreSQL implementation and driver-native logical backup support |
| `src/kinetiqo/db/mysql.py` | MySQL implementation and driver-native logical backup support |
| `src/kinetiqo/db/firebird.py` | Firebird implementation, identity sequence/trigger and Services API backup if supported |
| `src/kinetiqo/web/` | Sync Options page, provider connections, match review, upload/retry views and API routes |
| `src/kinetiqo/mcp/` | MCP activity IDs and local warehouse MCP server (`kinetiqo_mcp`) |
| `taxuspt/garmin_mcp` + MCP client bridge | Bundled third-party Garmin MCP server (`garmin_mcp`), `GARMINTOKENS` sync, and `chat/tools.py` source router |
| `build/entrypoint.sh` / CLI bootstrap | Run `migrate` once before starting `scheduler` (no `cron`), `mcp`, `garmin-mcp`, and `gunicorn` |

---

## 15. CLI, API, and UI Behavior

## 15.1 CLI

The CLI must support clear provider/direction selection for manual operations and diagnostics. Suggested examples (final option naming should align with current CLI conventions):

```bash
# Garmin incremental import
python src/kinetiqo.py sync --source garmin --fast-sync

# Garmin full reconciliation
python src/kinetiqo.py sync --source garmin --full-sync

# Strava incremental import (only when user/profile has Strava sync enabled)
python src/kinetiqo.py sync --source strava --fast-sync

# Kinetiqo -> Garmin migration/publish
python src/kinetiqo.py sync --direction kinetiqo-to-garmin --full-sync

# Dry-run / reconciliation preview
python src/kinetiqo.py sync --direction kinetiqo-to-garmin --full-sync --dry-run

# Database initialization/migration diagnostics
python src/kinetiqo.py flightcheck
```

Startup migration is automatic. A manual migration command may be provided for diagnostics/testing, but is not required for normal deployment.

## 15.2 Web API

Expose authenticated, profile-scoped endpoints for:

- read/update Sync Options settings;
- connect/disconnect Garmin official Personal API;
- connect/disconnect unofficial Garmin Connect (including MFA challenge/response);
- connect/disconnect Strava;
- start/cancel sync jobs;
- view job progress/logs and retry failed uploads;
- review/confirm/reject activity matches;
- view provider/account status and latest sync results.

Every mutating endpoint must enforce profile ownership and CSRF/security standards. Do not accept external activity IDs as Kinetiqo internal IDs without explicitly typed parameters.

## 15.3 UI requirements

- Dedicated Sync Options page with clear provider/direction grouping.
- Per-field/per-channel controls; no single global conflict rule where the user asked for individual control.
- Visible warnings for destructive Delete behavior and unofficial Garmin endpoints.
- Clear Strava risk acknowledgement on new activation; don't force existing users through it during upgrade.
- Explain the AI source selection trade-off (Garmin direct vs combined Kinetiqo MCP warehouse).
- Matching review UI with side-by-side activity details and provider-account context.
- Sync status/report showing success, partial import, retries exhausted, unsupported fields, ambiguous match and deletion uncertainty.
- All settings persisted in the profile database; show save success/failure and validation errors.

---

## 16. Initial Sync Settings Contract (Illustrative)

The exact JSON may change during implementation, but it must represent the complete set of user-visible flags and be versioned. This is a conceptual shape only; validation schema is authoritative.

```json
{
  "schema_version": 1,
  "ai_data_source": "garmin_mcp",
  "providers": {
    "garmin": {
      "enabled": true,
      "official_personal_api_enabled": true,
      "unofficial_connect_enabled": true,
      "incremental_schedule": "user_configured",
      "full_reconciliation_days": 30,
      "retry_limit": 5,
      "upload_missing_activities": true
    },
    "strava": {
      "enabled": "preserve_existing_profile_value",
      "direction": "strava_to_kinetiqo",
      "incremental_schedule": "user_configured",
      "full_reconciliation_days": 30
    }
  },
  "matching": {
    "use_external_id_fast_path": true,
    "sport_match_mode": "canonical_group",
    "start_tolerance_seconds": 60,
    "end_tolerance_seconds": 120,
    "confidence_threshold": "high_confidence_configurable",
    "minimum_candidate_margin": "configurable",
    "wait_for_ambiguous_matches_before_garmin_uploads": false
  },
  "directions": {
    "garmin_to_kinetiqo": {
      "metadata": {"name": "source", "description": "source", "sport": "source", "gear_id": "source", "workout_type": "source", "commute": "source", "visibility": "source"},
      "metrics": {"average_watts": "source", "average_heartrate": "source", "distance": "source"},
      "streams": {"power": "always_overwrite", "heartrate": "always_overwrite", "gps": "always_overwrite"},
      "deletion": "keep"
    },
    "strava_to_kinetiqo": {
      "metadata": {"name": "target", "description": "target", "sport": "target", "gear_id": "target", "workout_type": "target", "commute": "target", "visibility": "target"},
      "metrics": {"average_watts": "target", "average_heartrate": "target", "distance": "target"},
      "streams": {"power": "import_if_missing", "heartrate": "import_if_missing", "gps": "import_if_missing"},
      "deletion": "keep"
    },
    "kinetiqo_to_garmin": {
      "metadata": {"name": "source", "description": "source", "sport": "source", "gear_id": "source", "commute": "source", "visibility": "source"},
      "deletion": "keep",
      "replace_existing_garmin_fit": false
    }
  }
}
```

The values above are examples/defaults, not a literal required configuration file. The implementation should use an explicit typed schema with defaults, validation and safe migrations between settings versions. No setting may imply an unsupported provider capability.

---

## 17. Implementation Phases

### Phase 0 — Verify provider contracts and migration inventory

- Capture representative Garmin FIT/API activity fixtures across cycling, indoor, running, multisport and manual/summary-only cases.
- Verify Personal API activity list/detail/FIT download and access limits.
- Verify unofficial Garmin Connect login, MFA, fallback reads, FIT upload, metadata update support, response behavior and account switching.
- Verify generated summary-only FIT acceptance before enabling that path by default.
- Capture Strava activity/stream fixtures and verify current importer fields.
- Inventory all old activity/profile ID dependencies, foreign keys, caches, files and API routes.
- Build exact known historical schema signatures for PostgreSQL, MySQL and Firebird.
- Verify pure-Python backup/restore feasibility and permissions per backend/version.
- Confirm Kinetiqo's exact current cadence and sport normalization conventions.

### Phase 1 — Identity and schema foundation

- Introduce `profile.id`, `activities.id`, `activities.profile_id` and provider external IDs.
- Add provider account and historical association tables.
- Build versioned migration runner, lock, schema-version detection and version-aware reconciliation.
- Implement Python-driver backups, checksum/basic verification and optional test restore.
- Implement automatic failure restore and hard-stop behavior when restore fails.
- Write migrations for all three DB engines.

### Phase 2 — Refactor all internal-ID usage

- Update repository contracts and all backend SQL.
- Remap streams and all related tables.
- Update app routes, APIs, templates, charts, exports, MCP, CLI, caches and file indexes.
- Remove implicit assumptions that internal activity ID equals Strava ID.
- Add cross-backend migration/integrity tests.

### Phase 3 — Garmin and Strava provider adapters

- Implement official Garmin Personal API adapter.
- Implement unofficial Garmin Connect auth/MFA and fallback read/upload adapter.
- Keep Strava adapter read-only.
- Implement provider-neutral normalization and exact field mapping.
- Implement FIT parser, encoder and validator.
- Implement 1 Hz resampling with pause-gap preservation.

### Phase 4 — Sync engine

- Implement full/incremental enumeration and per-provider checkpoints.
- Implement automatic confidence matching and manual review.
- Implement oldest-ID duplicate merge and same-provider external-ID conflict protection.
- Implement field-level metadata/numeric resolver.
- Implement per-channel shared-stream policies.
- Implement strict provider deletion detection and Keep/Delete behavior.
- Implement Garmin uploads, retry policy and post-upload association update.

### Phase 5 — Sync Options and account UI

- Build dedicated Sync Options page.
- Persist all flags under profile.
- Build Garmin/Strava connection and account-switch lifecycle.
- Build match-review, conflict-resolution and retry-failed-upload UI.
- Add Strava risk acknowledgement for new activations without changing existing settings.

### Phase 6 — AI data source routing and end-to-end validation

- Add global AI source selector for Chat and Coach.
- Add Garmin direct API/MCP provider and Kinetiqo MCP provider selection.
- Enforce no automatic cross-source fallback.
- Warn when Kinetiqo MCP may expose Strava-derived normalized values.
- Execute historical reconciliation on test data, then validate all three DB backends and all sync directions.

---

## 18. Acceptance Criteria

### Identity and database

- `activities.id` is an auto-generated internal key on PostgreSQL, MySQL and Firebird.
- `profile.id` is independent of Garmin and Strava account IDs.
- Every activity has a valid `profile_id`.
- Existing activity rows receive new IDs; legacy Strava IDs are retained in the provider ID field/association model.
- All dependent references are remapped correctly; no dangling rows remain.
- All code and UI treat `activities.id` as the Kinetiqo key and external IDs as provider identifiers.
- Same test migration results and integrity guarantees across all three backends.

### Provider behavior

- Garmin official Personal API is the preferred read path.
- Unofficial Connect fallback is isolated and uses encrypted credentials/tokens with MFA support.
- Garmin writes upload only missing eligible activities (excluding activities previously linked/uploaded and confirmed deleted on Garmin unless manually retried) and update only verified supported metadata (never summary metrics on existing activities).
- Existing Garmin FIT files are never replaced or deleted.
- Strava ingestion is read-only and optional, with existing `UPDATE_STRAVA_*` description auto-updates, `strava_agents_config`, and `kinetiqo_update_strava_description` preserved intact (remapped to internal `activities.id` / `strava_activity_id`); existing enablement is preserved.
- `STRAVA_*` environment variables are optional at startup, and an empty database auto-seeds a default `profile` row (`id=1`).
- All available history is retrieved by default.

### Normalization

- Garmin imports supported schema fields plus the newly added `activities.description`, `activities.commute`, and `activities.visibility` columns.
- FIT is authoritative for recorded measurements; Garmin API for metadata and summary-only values.
- Missing FIT triggers partial API import where possible.
- Stream coordinates, units, timestamps and sport/cadence conventions are tested.
- Garmin active intervals are normalized to 1 Hz; explicit recording pauses remain gaps; within-interval gaps are interpolated.
- Raw FIT and raw provider JSON are not retained.
- No metric source provenance or overwritten provider stream copies are retained.

### Sync and matching

- High-confidence matches are automatic; ambiguous matches remain unmatched and appear in the review UI.
- Manual match/reject actions work and persist.
- Two Kinetiqo duplicate rows merge into the oldest internal ID only when provider IDs do not conflict.
- Same-provider conflicting external IDs are never silently discarded.
- Metadata and numeric conflict rules work per field and per direction.
- Stream channel policies work independently against one shared target.
- Null handling never overwrites a non-NULL target with NULL and fills a NULL target from non-NULL source.
- Delete propagates only after reliable positive confirmation and only to the configured synchronization target.
- If deletion is not verified, Kinetiqo keeps the activity and logs uncertainty.
- Manual deletion in Kinetiqo never deletes at external providers and may be re-imported.
- Failed uploads retry at most 5 times after the initial attempt and do not block the rest of the migration.

### Configuration and AI

- Dedicated Sync Options page exposes every synchronization flag.
- All settings are saved in the database under profile and validated server-side.
- Garmin and Strava schedules/checkpoints are independent and executed by the in-app DB-locked scheduler (no OS `cron` dependency; multi-worker safe); full reconciliation defaults to 30 days.
- Existing Strava synchronization preference is preserved during upgrade/reconnect.
- Newly enabled Strava sync requires policy acknowledgement.
- One global AI setting controls both Chat and Coach: `garmin_mcp` (bundled/sideloaded `taxuspt/garmin_mcp`, auto-provisioned via `GARMINTOKENS`) or `kinetiqo_mcp` (local warehouse MCP), with clear UI explanation of reduced dataset vs. lower cost/latency.
- No automatic AI data-source fallback occurs.

### Startup migrations

- Startup detects recognized schema version and acquires a migration lock.
- Pre-migration backup creation is mandatory; failure aborts startup.
- Backup test-restore is attempted when possible; unavailable test restore is logged as a warning per the selected best-effort policy.
- Known source-version schema reconciliation runs before migrations; latest schema reconciliation runs after migrations.
- Unknown schema aborts startup without guessing.
- Failed migration triggers automatic backup restoration; failed restore causes a complete stop.
- Startup logs show version, backup, migration, validation and recovery results without leaking secrets.

---

## 19. Remaining Risks and Phase 0 Verification Items

The architecture and product decisions are sufficiently defined to begin implementation planning. The following are engineering verification tasks, not unresolved product-direction questions:

1. **Unofficial Garmin Connect API stability:** private endpoints are not an official contract. Verify supported operations with the live test account; isolate failures and provide clear diagnostics.
2. **Garmin credential handling:** encrypting username/password and session tokens requires a robust out-of-database master key, rotation strategy, redaction tests and a documented recovery path if the key is lost.
3. **Strava API policy:** the user accepts the risk, but the project must not claim compliance. Obtain written clarification from Strava if possible and review the current policy before release.
4. **FIT field variability:** FIT fields, optional messages, smart recording, device/sensor availability and Garmin JSON names vary. Validate multiple real-world fixtures and maintain parser tests.
5. **FIT upload for summary-only activities:** no GPS is required, but a valid FIT Activity still has structural requirements. Test the minimal no-GPS representation against Garmin Connect; do not fabricate sensor measurements.
6. **Interpolation semantics:** all gaps inside active intervals are interpolated by user choice. Confirm whether this produces acceptable power/GPS/HR charts and document that interpolated samples are derived.
7. **Cadence semantics:** Garmin JSON running cadence and FIT/Strava cadence conventions can differ. Verify units with fixtures before conversion.
8. **Deletion confirmation availability:** some provider APIs may not expose a reliable explicit deletion signal. In that case Delete cannot safely be automated and must fail safe to Keep.
9. **Pure-Python logical backup/restore:** PostgreSQL/MySQL backup implementation is Kinetiqo-owned and needs rigorous restore testing across supported server versions. Optional test-restore may be blocked by permissions; log the limitation.
10. **Schema reconciliation is destructive by design:** the user chose to retain cleanup of undeclared tables and columns. Document that custom objects may be removed. Version-aware schema snapshots are mandatory to protect migration columns.
11. **SaaS migration later:** full tenant isolation is deferred. Ensure profile ownership is propagated to all new records and all new query paths; perform an explicit tenancy threat-model before SaaS launch.
12. **Strava-derived data and AI:** because there is no field-level provenance, Kinetiqo MCP cannot reliably filter Strava-derived fields. The global AI source selector must explain this clearly.

No additional product decision is required to start Phase 0. Implementation must not silently change the decisions in this document; any new product trade-off should be raised explicitly.

---

## 20. References

### Garmin

- [Garmin Connect Developer Program overview](https://developer.garmin.com/gc-developer-program/overview/) — Personal API is described as pull-only.
- [Garmin Personal API Swagger documentation](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/) — current activity/detail/download API surface.
- [Garmin Personal API key and token guide](https://developer.garmin.com/gc-developer-program/personal/personal-api/) — Personal API key/token setup.
- [FIT Activity File type](https://developer.garmin.com/fit/file-types/activity/) — Activity messages, Sessions, Laps, Records and Events.
- [Decoding FIT Activity Files](https://developer.garmin.com/fit/articles/cookbook/decoding_activity_files.html) — parsing notes and message variability.
- [Encoding FIT Activity Files](https://developer.garmin.com/fit/articles/cookbook/encoding_activity_files.html) — required messages/encoding guidance.

### Strava

- [Strava API Agreement](https://www.strava.com/legal/api) — current agreement; effective date published as June 1, 2026 at time of review.
- [Strava API Policy](https://www.strava.com/legal/api_policy) — current policy; must be re-reviewed before implementation/release.

### Kinetiqo repository areas to audit

- `src/kinetiqo/db/schema.py`
- `src/kinetiqo/db/repository.py`
- `src/kinetiqo/db/postgresql.py`
- `src/kinetiqo/db/mysql.py`
- `src/kinetiqo/db/firebird.py`
- `src/kinetiqo/sync.py`
- `src/kinetiqo/strava.py`
- `src/kinetiqo/profile_sync.py`
- `src/kinetiqo/cli.py`
- `src/kinetiqo/web/app.py`
- `build/entrypoint.sh`
- activity-related templates, API routes, MCP tools, JSON caches and tests.

---

## Appendix A — Decisions Captured During Review

This appendix records the selected product behavior for future implementation reviews.

| Topic | Decision |
|---|---|
| Strava data strategy | Continue optional ongoing Strava API ingestion; explicitly accept policy risk; do not claim compliance. |
| Garmin write strategy | Allow unofficial Garmin Connect FIT uploads and supported metadata writes, isolated behind adapter. |
| Existing Garmin recordings | Never replace/delete/re-upload existing Garmin FIT recordings. |
| Current deployment model | Single profile/athlete now; prepare clean profile ownership for future SaaS, but no tenant model in v1. |
| Garmin/Strava data projection | One shared Kinetiqo activity/stream representation; incoming policies resolve values. |
| Raw data archive | No raw FIT or raw API JSON retained. |
| Source provenance | No field/channel provider provenance stored. Provider IDs/associations still retained for identity and sync. |
| AI source | One global source for Chat and Coach: `garmin_mcp` (sideloaded `taxuspt/garmin_mcp` with auto-materialized `GARMINTOKENS`, streamable-http in Docker, auto-stdio or `GARMIN_MCP_URL` in debug) or `kinetiqo_mcp` (reduced dataset, cheaper/faster). No fallback. |
| Activity IDs | New `activities.id` auto-incrementing internal PK; remap all relationships; no backward compatibility. |
| Profile ID | New `profile.id` independent of external provider IDs. |
| Profile ownership | `activities.profile_id` FK. |
| Provider accounts | One active account per provider in v1; preserve older account associations separately. |
| Provider writes | Garmin FIT uploads (with anti-reupload tombstone after Garmin delete) + metadata-only updates on matched Garmin activities; Strava read-only except preserved `UPDATE_STRAVA_*` & `kinetiqo_update_strava_description`. |
| Matching | Automatic high-confidence matching; ambiguous cases reported for manual review. |
| Match review | Side-by-side manual confirmation/rejection and provider-ID conflict handling. |
| Duplicate merge | Keep oldest Kinetiqo internal ID; merge only when same-provider external IDs do not conflict. |
| Same-provider conflicting IDs | No automatic merge; manual resolution; never silently discard an ID. |
| Activity deletion policy | User selects Keep/Delete per provider/direction; default Keep; delete target only. |
| Deletion detection | Strict positive confirmation only; otherwise keep and log. |
| Manual Kinetiqo delete | Local only; no provider deletion; re-import allowed. |
| Upload missing activities | Upload all eligible Kinetiqo activities regardless of origin; GPS not mandatory if valid FIT can be generated. |
| Sport mapping | Import all supported sports; map to closest existing Kinetiqo category; fallback `Other`; multisport remains one activity. |
| Garmin stream sampling | Normalize active intervals to 1 Hz; interpolate within active intervals; preserve explicit recording-pause gaps. |
| Stream storage | One shared target; per-channel Import if missing/Always overwrite/Keep target/Skip; overwritten data lost. |
| Numeric conflict | Per-field Source/Target/Higher/Lower. |
| Metadata conflict | Per-field Source/Target/Skip. |
| NULL semantics | Non-NULL fills NULL; NULL never overwrites non-NULL. |
| Initial import | All available history; no default date cutoff; automatic migration. |
| Migration upload order | Import Garmin, import Strava if enabled, reconcile/merge, then Garmin uploads. |
| Ambiguous-match upload gate | Configurable; wait is off by default. |
| Schedules | In-app DB-locked scheduler (`kinetiqo.py scheduler`, no OS `cron`); single-trigger across workers; independent Garmin and Strava schedules; full reconciliation every 30 days by default. |
| Upload retry | 5 retries after initial attempt; continue other uploads after failure. |
| Strava enablement | User-controlled; preserve existing setting. New enablement requires policy acknowledgement; existing users are not forced to acknowledge on upgrade. |
| Provider disconnect | Remove credentials/stop sync; retain Kinetiqo data and associations. |
| Account change | Require confirmation; preserve previous associations; match across accounts. |
| Database backends | PostgreSQL, MySQL and Firebird all supported. |
| Migration execution | Automatic versioned migration during startup, before app/workers accept traffic. |
| Migration observability | Logs only, no dedicated migration UI. |
| Backup path | `/data/backups/migrations/` default; configurable. |
| Backup retention | Keep all migration backups indefinitely. |
| Backup method | Python and existing database drivers only; no external backup tools required. |
| Backup scope | Kinetiqo-managed database objects/data only. |
| Backup encryption | Unencrypted; rely on host/disk protections. |
| Backup permissions | Host administrator responsibility; Kinetiqo does not enforce permissions. |
| Backup verification | Always basic verification; test restore best-effort. Backup creation failure aborts migration. |
| Migration failure | Automatically restore pre-migration backup; if restore fails, stop completely. |
| Schema reconciliation | Retain automatic removal of undeclared tables/columns, but make it version-aware. |
| Unknown schema | Abort startup; never guess. |
| New activity metadata | Add `activities.description`, `activities.commute`, and `activities.visibility` across PostgreSQL, MySQL, and Firebird. |
| Bootstrap & Strava env | `STRAVA_*` env vars optional at startup; auto-seed default `profile` row on fresh DB; `kinetiqo.py migrate` runs in `entrypoint.sh` before `scheduler`, `mcp`, `garmin-mcp`, and `gunicorn`. |

---

## Ambiguity Report

```text
Ambiguity Report:
  Goals:        0.0   ✓ clear
  Acceptance:   0.0   ✓ clear
  Boundaries:   0.0   ✓ clear
  Alternatives: 0.0   ✓ clear
  Assumptions:  0.25  ✓ clear (Phase 0 live-endpoint/FIT fixture checks remain engineering tasks)
  ──────────────────────────────
  Aggregate:    0.05  ✓ below threshold (0.2 spec)
```

All architectural decisions, schema additions (`description`, `commute`, `visibility` + Firebird 64 KB row-limit placement on `provider_accounts` / `BLOB SUB_TYPE TEXT`), preserved `UPDATE_STRAVA_*` exceptions, isolated `taxuspt/garmin_mcp` packaging (`development/download-garmin-mcp.py` + Docker `/opt/garmin-mcp`), DB-authoritative `GARMINTOKENS` bridge, 30s AI timeout/allowlist, in-app DB-locked scheduler (replacing `cron`), streaming `.tar.gz` pure-Python backup format + bulk `streams` remap, HTTP 409/pacing controls, and anti-reupload rules are resolved. The remaining Phase 0 items in §19 (live Garmin Connect PUT/POST shapes, Personal API rate behavior, FIT cadence/summary-only fixtures) are empirical engineering verification tasks rather than product ambiguities.
