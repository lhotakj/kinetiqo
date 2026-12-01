# Garmin Integration — Current Implementation Concept

> **Status:** Implemented feature reference for the current `feature/garmin-matching-settings` branch.  
> **Updated:** 2026-12-02  
> **Code authority:** `src/kinetiqo/garmin/`, `src/kinetiqo/fit/`, `src/kinetiqo/matching.py`, `src/kinetiqo/multi_sync.py`, `src/kinetiqo/sync_settings.py`, and `src/kinetiqo/web/templates/sync_options.html`.  
> **Operational guide:** [`docs/sync-garmin.md`](../sync-garmin.md)  
> **Architecture decision history:** [`docs/concepts/garmin-sync.md`](garmin-sync.md)

This page describes the behavior implemented in the current branch. It supersedes older aspirational wording for the purpose of understanding the shipped feature. If this page and the code disagree, the code wins.

## 1. Product behavior

Kinetiqo maintains a single normalized activity warehouse and supports three synchronization directions:

| Direction | Behavior |
|---|---|
| Garmin → Kinetiqo | Imports Garmin activity summaries and, when available, FIT-derived metrics and streams |
| Strava → Kinetiqo | Optional read-only activity ingestion |
| Kinetiqo → Garmin | Uploads eligible local activities not already linked to Garmin and updates supported metadata on linked Garmin activities |

There is no general Kinetiqo → Strava activity upload/edit/delete adapter. Existing, separately implemented Strava description automation is a preserved exception and is not part of the Garmin sync directions.

## 2. Garmin connection capabilities

Garmin access is provided by a combined adapter:

- **Official Personal API:** optional preferred read source for bounded/incremental activity listing (when an `after_epoch` is supplied) and activity detail/FIT where supported. Unbounded full-history enumeration uses the unofficial Connect listing path when enabled. It is pull-only and cannot upload FIT or update Garmin metadata.
- **Unofficial Garmin Connect:** fallback/alternative reads and the write path for FIT uploads and supported metadata updates. It supports the Connect login/MFA flow and Garmin regional domains configured in the UI.
- **Capability gating:** reads are available when either configured client is enabled; FIT uploads and metadata updates require the unofficial Connect client.
- **Authentication fallback:** an official Personal API authentication failure (401/403) disables that client for the remainder of the current run when the unofficial client is available, allowing Connect fallback.
- **No FIT replacement:** an existing Garmin recording is never deleted and re-uploaded to replace its FIT data. The settings schema locks `replace_existing_garmin_fit` to `False`.

## 3. FIT ingestion and outbound generation

Inbound Garmin FIT files are parsed for supported activity/session summaries and recorded telemetry. FIT-derived recorded values take precedence over overlapping Garmin JSON summary values where the parser supplies them. The FIT stream is normalized through the 1 Hz resampler and mapped into Kinetiqo's existing stream channels. When FIT cannot be retrieved or parsed, the adapter can still return the available summary/detail data; such an import may have no FIT-derived streams.

Outbound uploads generate a FIT Activity file from the local activity summary and available streams, validate the encoded FIT before the network call, then upload through unofficial Garmin Connect. Missing sensor channels are not fabricated. A pre-upload duplicate lookup is performed before encoding/uploading; uncertain upload retries refresh remote Garmin candidates before trying again.

## 4. Activity identity and matching

The shared matcher is implemented in `matching.py`:

- Exact Garmin or Strava external-ID association is the fast path when enabled.
- Fuzzy candidate matching uses start-time drift, sport compatibility, distance difference, elapsed-duration difference and (when both sides have coordinates) start GPS proximity.
- It does not compare full GPS tracks or route geometry.
- The weighted confidence score uses time 45%, distance 25%, duration 20%, and sport 10%. A start GPS distance ≤150 m adds 0.05; >2 km subtracts 0.15.
- A match above the configured confidence threshold is linked automatically unless the top candidates are too close. Borderline/ambiguous inbound matches enter the Sync Options review queue; they are not silently attached.
- A candidate is rejected for end-time drift only when both the end-time difference exceeds its tolerance and the duration percentage difference exceeds its configured limit. An end tolerance of zero disables this end-drift check.

### 4.1 General cross-provider matching defaults

| Option | Default |
|---|---:|
| Sport mode | `canonical_group` |
| Start tolerance | 60 s |
| End tolerance | 120 s |
| Maximum distance difference | 25% |
| Maximum duration difference | 25% |
| Auto-match confidence | 0.85 |
| Minimum margin between top candidates | 0.15 |
| External-ID fast path | enabled |

Sport modes are `canonical_group`, `exact_sport`, and `any`. Canonical groups include cycling, running, walking, swimming, skiing and rowing families as defined in `_SPORT_FAMILY`.

### 4.2 Kinetiqo → Garmin duplicate guard

The outbound guard is separate from inbound matching and runs before a local activity is uploaded:

1. **Configured pass:** applies the general matching settings and links the best remote Garmin candidate when its score reaches 0.70 by default.
2. **Relaxed pass:** widens start/end tolerances to at least 180/240 seconds, enforces the outbound distance/duration limits (5%/15% by default), and accepts a candidate with score ≥0.60 or start drift ≤180 seconds. The time fallback does not bypass the distance/duration limits.

Outbound settings:

| Option | Default | Meaning |
|---|---:|---|
| Start tolerance | 180 s | Relaxed duplicate-guard start window |
| End tolerance | 240 s | Relaxed duplicate-guard end window |
| Distance difference | 5% | Maximum accepted distance difference |
| Duration difference | 15% | Maximum accepted duration difference |
| First-pass confidence | 0.70 | Configured pass threshold |
| Relaxed-pass confidence | 0.60 | Relaxed pass score threshold |
| Time fallback | 180 s | Start drift that can bypass the relaxed score threshold; 0 disables |

When a remote Garmin activity is matched, Kinetiqo links its external ID and skips FIT upload. It then processes supported metadata updates on the linked Garmin activity. Outbound duplicate matching does not add an item to the manual inbound match-review queue.

## 5. Garmin metadata synchronization

Kinetiqo → Garmin metadata rules support:

- `name`
- `description`
- `sport`
- `gear_id`
- `commute`
- `visibility`

Each field can be set to `source`, `target`, or `skip`. In practice, `target` and `skip` do not send a patch. Empty local values are not pushed, and descriptions are truncated to Garmin's 2,000-character limit. The current coordinator fetches existing Garmin summary data and sends metadata-only patches; it never replaces the existing FIT recording. If a local description is blank and the activity has a Strava ID, the coordinator can backfill the description from Strava before pushing it to Garmin.

## 6. Sync Options and persistence

All settings are validated by Pydantic models in `sync_settings.py` and serialized to the profile's `sync_settings_json`. They are loaded by `GET /api/sync-options`, saved by `PUT /api/sync-options`, and reset by `POST /api/sync-options/reset`. The current matching controls are grouped into general matching and the Kinetiqo → Garmin duplicate guard.

| Setting | Default | Notes |
|---|---:|---|
| Garmin enabled | true | Master provider switch |
| Official Personal API enabled | true | Read path |
| Unofficial Connect enabled | true | Fallback read and write path |
| Garmin incremental schedule | `*/15 * * * *` | Empty disables schedule |
| Garmin reconciliation window | 30 days | Range 1–3650 days |
| Retry limit | 5 | Retries after the initial attempt |
| Upload missing activities | true | Upload eligible local activities not already linked/tombstoned |
| Upload delay | 2 s | Inter-upload pacing |
| Maximum uploads per run | 25 | 0 means unlimited |
| Strava enabled | false | Optional inbound-only ingestion |
| Strava incremental schedule | `*/15 * * * *` | Empty disables schedule |
| Strava reconciliation window | 30 days | Range 1–3650 days |

The UI slider ranges are narrower than some server validation limits. Current UI ranges are: general start/end 0–600 s; general distance/duration 0–50%; candidate margin 0–0.50; outbound start 0–600 s; outbound end 0–900 s; outbound distance 0–25%; outbound duration 0–50%; confidence values 0–1; and outbound time fallback 0–600 s.

The default sync order is Garmin → Kinetiqo, Strava → Kinetiqo, Kinetiqo → Garmin, Add weather info, then Run agent. The user can reorder or deactivate workflow steps in Sync Options.

## 7. Conflict and deletion policies

- Inbound directions expose per-field metadata, numeric metric, stream-channel and deletion policies.
- Metadata rules are `source`, `target`, or `skip`; numeric rules are `source`, `target`, `higher`, or `lower`; stream rules are `import_if_missing`, `always_overwrite`, `keep_target`, or `skip`.
- Default Garmin → Kinetiqo behavior takes incoming source metadata/metrics and overwrites streams; default deletion is Keep.
- Default Strava → Kinetiqo behavior preserves existing target metadata/metrics and imports streams only when missing; default deletion is Keep.
- Kinetiqo → Garmin supports metadata rules only. FIT replacement is not configurable and remains disabled.
- A provider deletion is not inferred merely because an activity is absent from a partial list. The sync path uses its configured deletion policy and target-specific safeguards.

## 8. Ambiguous-match gate and operational safeguards

The option `wait_for_ambiguous_matches_before_garmin_uploads` defaults to false. When enabled and any inbound match-review item remains pending, the coordinator returns early from the entire Kinetiqo → Garmin direction. This pauses both new FIT uploads and metadata updates, despite the UI label historically mentioning uploads only.

Other safeguards include latest-first outbound ordering, a per-run upload cap, configurable delay/retry count, retry-time duplicate rechecks, failed-upload visibility/retry reset in Sync Options, and a database-backed sync execution lock. The full operational details and endpoint list are in [`docs/sync-garmin.md`](../sync-garmin.md).

## 9. Code map

| Concern | Implementation |
|---|---|
| Settings/defaults/validation | `src/kinetiqo/sync_settings.py` |
| Matching score and inbound decision | `src/kinetiqo/matching.py` |
| Inbound/outbound coordinator and duplicate guard | `src/kinetiqo/multi_sync.py` |
| Metadata merge/patch rules | `src/kinetiqo/conflict.py` |
| Garmin adapter | `src/kinetiqo/garmin/adapter.py` |
| Official Personal API client | `src/kinetiqo/garmin/personal_api.py` |
| Unofficial Connect client | `src/kinetiqo/garmin/unofficial_connect.py` |
| FIT parser/resampler/encoder/validator | `src/kinetiqo/fit/` |
| Settings UI | `src/kinetiqo/web/templates/sync_options.html` |

## 10. Explicitly not claimed

- Full route/track similarity matching.
- Manual-review queueing for outbound pre-upload duplicate candidates.
- FIT replacement of existing Garmin recordings.
- FIT upload or metadata writes through Garmin Personal API.
- Automatic matching based solely on same-day proximity.
- A configurable option for every internal Pydantic field; the Sync Options UI intentionally exposes only selected controls.
