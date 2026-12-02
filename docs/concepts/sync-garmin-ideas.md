
Analyzed adapter.py:L1-320
Analyzed schema.py:L80-310
Ran locate Garmin API methods
Ran find provider_activity_associations schema
Analyzed unofficial_connect.py:L565-610
Analyzed unofficial_connect.py:L710-745
Analyzed schema.py:L483-525

Here is an analysis of where Garmin sync currently spends API calls when nothing has changed, and the main options to eliminate them.

---

### Current API Call Bottlenecks

1. **`Kinetiqo -> Garmin` metadata pass (`_run_kinetiqo_to_garmin` in [multi_sync.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/multi_sync.py#L926-L1080))**
   - Loops over **every** Garmin-linked activity in the sync window (`linked_rows`) and unconditionally calls `GarminUnofficialClient.get_activity_summary(gid)` (`GET /activity-service/activity/{gid}` in [unofficial_connect.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/garmin/unofficial_connect.py#L584-L592)) one-by-one, even if nothing changed locally since the last sync.
   - For 83 activities (your 2-month window), that is **83 individual GET requests** (+ up to 83 `PUT` requests if any field differs). For an unlimited Full Sync across ~3,900 activities, that would be thousands of `GET` calls.

2. **`Garmin -> Kinetiqo` ingestion pass (`_ingest_provider` in [multi_sync.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/multi_sync.py#L316-L519) & `GarminAdapter.fetch_activity()` in [adapter.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/garmin/adapter.py#L209-L312))**
   - Calls `list_activities()` once (paginated `GET /activitylist-service/activities/search/activities` at 100 items/page).
   - Then calls `fetch_activity(external_id)` for **every** activity in the window—even already-matched, unchanged ones—making up to **2 extra requests per activity**:
     - `get_activity_summary(external_id)` (whenever `summary.description is None`)
     - `download_fit(external_id)` (`GET /download-service/files/activity/{id}`), downloading and re-parsing the full binary FIT file every time.

3. **Duplicate list / auth probe overhead**
   - When both `garmin_to_kinetiqo` and `kinetiqo_to_garmin` run in one sync, each builds a separate `MultiProviderSyncCoordinator` via `SyncService._build_multi_sync_coordinator()` ([sync.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/sync.py#L338-L350)), so `list_activities()` isn't shared across steps.
   - In your log, `GarminAdapter._handle_personal_api_error()` ([adapter.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/garmin/adapter.py#L70-L96)) also hits a `401` on Personal API at the start of every run before disabling it for that run.

---

### Optimization Options (Highest Impact First)

#### 1. Outbound Metadata Fingerprint / Hash (`Kinetiqo -> Garmin` -> **0 API calls** when unchanged)
- **Idea**: Store a deterministic hash (e.g., SHA-256 of `{name, description, sport, commute, visibility}` + the active `k2g.metadata` rules) on `provider_activity_associations` ([schema.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/db/schema.py#L483-L511))—e.g. `last_pushed_meta_hash`—whenever a push succeeds or `build_garmin_metadata_patch()` ([conflict.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/conflict.py#L132-L152)) confirms Garmin already matches.
- **On next sync**: Compute the local hash in memory from `linked_rows` (already loaded in 1 SQL query) and **skip `get_activity_summary()` and `update_metadata()` completely** if the hash matches.
- **Trade-off**: Edits made *directly in Garmin Connect* (without changing Kinetiqo or Sync Options) wouldn't be detected and reverted until local metadata changes or a "force re-check" is run.
- **Best fit**: Ideal default for routine syncs; cuts 83+ requests down to **0** when nothing changed in Kinetiqo.

#### 2. Batch `list_activities()` Instead of Per-Activity `get_activity_summary(gid)` (**N calls -> 1 call per 100 activities**)
- **Idea**: `GarminUnofficialClient.list_activities()` (`GET /activitylist-service/activities/search/activities`) already returns summary JSON for up to 100 activities per request (including `activityId`, `activityName`, `activityTypeDTO`, `privacy`, etc.) and is *already* fetched in Step 1 (`_fetch_remote_garmin_candidates()` in [multi_sync.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/multi_sync.py#L589-L618)) whenever missing uploads exist.
- **On next sync**: Reuse that single paginated `list_activities()` response in Step 2 to diff `name`/`sport`/`visibility`/`commute`, only calling `get_activity_summary(gid)` when:
  - an activity is absent from the list (possible 404 relink), or
  - `description` needs checking/pushing and the search summary omitted `description`.
- **Trade-off**: Still detects changes made directly on Garmin Connect (unlike pure Option 1), while turning ~83 GETs into **1** paginated list request (when `description` isn't omitted or is skipped/unchanged).
- **Combined with Option 1**: Pure hash skip for daily/normal syncs; batch `list_activities()` fallback when reconciling remote drift.

#### 3. Skip `fetch_activity()` / `download_fit()` for Unchanged Existing Activities (`Garmin -> Kinetiqo`)
- **Idea**: In `_ingest_provider()` ([multi_sync.py](file:///h:/WORKING/kinetiqo/src/kinetiqo/multi_sync.py#L414-L477)), when `decision.matched_id` is not `None`:
  - Check if the local activity already has streams in DB (when `direction_settings.streams` is `"import_if_missing"`, `"keep_target"`, or `"skip"`—i.e., not `"always_overwrite"`).
  - Compare a hash of the `list_activities()` summary (`item.name`, `item.sport`, `item.distance`, `item.moving_time`, `item.elapsed_time`, `item.total_elevation_gain`, `item.average_heartrate`, `item.average_watts`) against a stored `inbound_summary_hash` on `provider_activity_associations`.
  - If streams already exist and the summary hash matches, **skip `fetch_activity()` (`get_activity_summary` + `download_fit`) completely**.
- **Impact**: Eliminates 100% of FIT downloads and detail GETs for already-synced Garmin activities during both Fast Sync (2-day overlap) and Full Sync.

#### 4. Share `list_activities()` Cache Across Steps in One Run
- **Idea**: If `garmin_to_kinetiqo` and `kinetiqo_to_garmin` both execute inside the same `SyncService.sync()` or `MultiProviderSyncCoordinator.iter_run()` pass, pass/reuse the fetched `list_activities` window in memory instead of re-querying Garmin Connect for Step 1 duplicate detection.

#### 5. Quick Configuration Win Already Available (No Code Change)
- In your log, `Garmin Personal API unauthorized (401)` fires at the start of every run before falling back to Garmin Connect. Unchecking **Personal API (Primary)** in **Sync Options** (or clearing Personal API credentials if you only use Garmin Connect SSO) immediately saves that failed HTTP call on every run.

---

### Summary Recommendation
- **Highest ROI with minimal complexity**: **Option 1** (`last_pushed_meta_hash` on `provider_activity_associations` for `Kinetiqo -> Garmin`) + **Option 3** (skip `download_fit()`/`fetch_activity()` in `Garmin -> Kinetiqo` when streams exist and summary fields haven't changed). Together, an unchanged "Only Garmin" or bidirectional sync drops from **~83–200+ HTTP calls** down to **0–1 HTTP call** total.
- **If you also want to catch edits made directly inside Garmin Connect**: Layer **Option 2** (reusing the paginated `list_activities()` batch response instead of per-activity `get_activity_summary(gid)`).