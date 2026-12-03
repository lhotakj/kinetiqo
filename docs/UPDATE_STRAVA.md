# UPDATE_STRAVA — Strava Description Auto-Update

> **Document Path**: `docs/UPDATE_STRAVA.md`  
> **Code Scope**: `src/kinetiqo/strava_description.py`, `src/kinetiqo/workout_summary.py`, `src/kinetiqo/sync.py`, `src/kinetiqo/web/templates/settings.html`, `src/kinetiqo/web/templates/sync_options.html`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Optional deterministic one-line Strava description template engine supporting 6 sport buckets, 288 activity/goal placeholders, weather summaries, workout peaks, and named AI agents.

---

## 1. Functional Overview

- **Six Independent Sport-Bucket Templates**: Configure separate templates for indoor/outdoor cycling, indoor/outdoor running, walking/hiking, and swimming (`UPDATE_STRAVA_*`), with Settings database persistence taking authority over `.env` seeds once saved.
- **Non-Destructive Smart Merge**: Inserts or replaces in place a single Kinetiqo line prefixed with `✨ Kinetiqo:` (or `✨ Kinetiqo AI:` when a named AI placeholder produces content), preserving all user-written description text above/below.
- **288+ Placeholders & Celebrations**: Tracks distance, elevation, counts, ordinals, and prorated goal deviations relative to each activity's own historical date, emitting `🎉` milestone markers (1,000 km / 1,000 m / 1st / multiples of 100).
- **Rich Structured Highlights**: Supports `{{workout-summary}}` (Coggan zones, NP % FTP, sustained blocks, sprint peak adjectives ≥ 1000W), deterministic `{{weather-*}}` summaries, and cached/retriggered `{{agent-ai-<name>}}` insights.
- **Write Safety & Deferral**: Capped at 30 eligible activities per sync pass (`UPDATE_STRAVA_MAX_ITEMS = 30`), skips unchanged descriptions cleanly, defers rather than blanks missing weather templates, and aborts description writes cleanly for the run on `401 Unauthorized`.

---

## 2. Technical Details & Architecture

### 2.1 Execution Flow
1. Resolves bucket template via activity `sport_type` (`VirtualRide`/`IndoorRide`, other `Ride` variants, `VirtualRun`, other `Run` variants, `Walk`/`Hike`, `Swim`; other sports untouched).
2. Fetches full description via `GET /api/v3/activities/{id}` only when an eligible template is non-empty.
3. Ensures stored historical weather is populated before resolving `{{weather-*}}` placeholders (deferring update if unavailable).
4. Evaluates stats relative to the activity's own date (`week`: Mon 00:00 → activity; `month`: 1st → activity; `year`: Jan 1 → activity), normalizing literal line breaks into spaces.
5. Compares against any existing `✨ Kinetiqo:` / `✨ Kinetiqo AI:` line; skips `PUT /api/v3/activities/{id}` on exact match, replaces in place on diff, or inserts at `UPDATE_STRAVA_PLACEMENT` (`begin` or `end`, default `end`).

### 2.2 Placeholder Grammar & Special Tokens
```text
{{<activity>-<metric>[-<modifier>]-<scope>-<period>}}
```
- `<activity>`: `cycling`, `running`, `walking`, `swimming` (`waking` tolerated as legacy alias)
- `<metric>`: `distance`, `elevation`, `activities`, `count`, `ordinal`
- `<modifier>` (`distance`/`elevation` + `cycling`/`walking` goals only): `goal`, `percent`, `deviation`
- `<scope>`: `total`, `outdoor`, `indoor`
- `<period>`: `week`, `month`, `year`
- Special tokens: `{{current-year}}`, `{{current-month}}`, `{{workout-summary}}`, `{{weather-basic}}`, `{{weather-start}}`, `{{weather-precipitation}}`, `{{weather-wind}}`, `{{agent-ai-<name>}}`

### 2.3 `{{workout-summary}}` Peaks & Formatting Units
- Sustained peaks (≥ 1 min at ≥ max(`WORKOUT_SUMMARY_PEAK_THRESHOLD_W`, 110% × FTP), allowing `< 20s` dips) highlight top surges (`+ peak 2min @380W` or `+ 3x surges 1-2min @360-400W`).
- Sprint surges **≥ 1000W** add randomized power-tier adjectives configured in `SPRINT_PEAK_TEXT_CONFIG` (`1000W+`, `1500W+`, `1700W+`).
- Formatting units: Distance `{value:,.1f} km`, Elevation `{value:,.0f} m`, Percent `{value:.2f}%`.

### 2.4 Full Placeholder Reference

<details>
<summary><strong>Cycling placeholders (99)</strong></summary>

| Placeholder | Description |
|---|---|
| `{{cycling-distance-total-week}}` | Total all cycling distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{cycling-distance-total-month}}` | Total all cycling distance, so far this month (1st 00:00 to the activity), in km. |
| `{{cycling-distance-total-year}}` | Total all cycling distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{cycling-distance-outdoor-week}}` | Total outdoor-only cycling distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{cycling-distance-outdoor-month}}` | Total outdoor-only cycling distance, so far this month (1st 00:00 to the activity), in km. |
| `{{cycling-distance-outdoor-year}}` | Total outdoor-only cycling distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{cycling-distance-indoor-week}}` | Total indoor-only cycling distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{cycling-distance-indoor-month}}` | Total indoor-only cycling distance, so far this month (1st 00:00 to the activity), in km. |
| `{{cycling-distance-indoor-year}}` | Total indoor-only cycling distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{cycling-distance-goal-total-week}}` | The configured week distance goal for cycling (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{cycling-distance-goal-total-month}}` | The configured month distance goal for cycling (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{cycling-distance-goal-total-year}}` | The configured year distance goal for cycling (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{cycling-distance-goal-outdoor-week}}` | The configured week distance goal for cycling (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{cycling-distance-goal-outdoor-month}}` | The configured month distance goal for cycling (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{cycling-distance-goal-outdoor-year}}` | The configured year distance goal for cycling (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{cycling-distance-goal-indoor-week}}` | The configured week distance goal for cycling (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{cycling-distance-goal-indoor-month}}` | The configured month distance goal for cycling (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{cycling-distance-goal-indoor-year}}` | The configured year distance goal for cycling (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{cycling-distance-percent-total-week}}` | Percentage of the week distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-distance-percent-total-month}}` | Percentage of the month distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-distance-percent-total-year}}` | Percentage of the year distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-distance-percent-outdoor-week}}` | Percentage of the week distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-distance-percent-outdoor-month}}` | Percentage of the month distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-distance-percent-outdoor-year}}` | Percentage of the year distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-distance-percent-indoor-week}}` | Percentage of the week distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-distance-percent-indoor-month}}` | Percentage of the month distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-distance-percent-indoor-year}}` | Percentage of the year distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-distance-deviation-total-week}}` | Compares distance achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-distance-deviation-total-month}}` | Compares distance achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-distance-deviation-total-year}}` | Compares distance achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-distance-deviation-outdoor-week}}` | Compares distance achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-distance-deviation-outdoor-month}}` | Compares distance achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-distance-deviation-outdoor-year}}` | Compares distance achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-distance-deviation-indoor-week}}` | Compares distance achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-distance-deviation-indoor-month}}` | Compares distance achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-distance-deviation-indoor-year}}` | Compares distance achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-elevation-total-week}}` | Total all cycling elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{cycling-elevation-total-month}}` | Total all cycling elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{cycling-elevation-total-year}}` | Total all cycling elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{cycling-elevation-outdoor-week}}` | Total outdoor-only cycling elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{cycling-elevation-outdoor-month}}` | Total outdoor-only cycling elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{cycling-elevation-outdoor-year}}` | Total outdoor-only cycling elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{cycling-elevation-indoor-week}}` | Total indoor-only cycling elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{cycling-elevation-indoor-month}}` | Total indoor-only cycling elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{cycling-elevation-indoor-year}}` | Total indoor-only cycling elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{cycling-elevation-goal-total-week}}` | The configured week elevation gain goal for cycling (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{cycling-elevation-goal-total-month}}` | The configured month elevation gain goal for cycling (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{cycling-elevation-goal-total-year}}` | The configured year elevation gain goal for cycling (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{cycling-elevation-goal-outdoor-week}}` | The configured week elevation gain goal for cycling (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{cycling-elevation-goal-outdoor-month}}` | The configured month elevation gain goal for cycling (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{cycling-elevation-goal-outdoor-year}}` | The configured year elevation gain goal for cycling (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{cycling-elevation-goal-indoor-week}}` | The configured week elevation gain goal for cycling (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{cycling-elevation-goal-indoor-month}}` | The configured month elevation gain goal for cycling (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{cycling-elevation-goal-indoor-year}}` | The configured year elevation gain goal for cycling (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{cycling-elevation-percent-total-week}}` | Percentage of the week elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-elevation-percent-total-month}}` | Percentage of the month elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-elevation-percent-total-year}}` | Percentage of the year elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-elevation-percent-outdoor-week}}` | Percentage of the week elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-elevation-percent-outdoor-month}}` | Percentage of the month elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-elevation-percent-outdoor-year}}` | Percentage of the year elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-elevation-percent-indoor-week}}` | Percentage of the week elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-elevation-percent-indoor-month}}` | Percentage of the month elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-elevation-percent-indoor-year}}` | Percentage of the year elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{cycling-elevation-deviation-total-week}}` | Compares elevation gain achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-elevation-deviation-total-month}}` | Compares elevation gain achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-elevation-deviation-total-year}}` | Compares elevation gain achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-elevation-deviation-outdoor-week}}` | Compares elevation gain achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-elevation-deviation-outdoor-month}}` | Compares elevation gain achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-elevation-deviation-outdoor-year}}` | Compares elevation gain achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-elevation-deviation-indoor-week}}` | Compares elevation gain achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-elevation-deviation-indoor-month}}` | Compares elevation gain achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-elevation-deviation-indoor-year}}` | Compares elevation gain achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{cycling-activities-total-week}}` | Number of all cycling activities, so far this week (Monday 00:00 to the activity). |
| `{{cycling-activities-total-month}}` | Number of all cycling activities, so far this month (1st 00:00 to the activity). |
| `{{cycling-activities-total-year}}` | Number of all cycling activities, so far this year (Jan 1 00:00 to the activity). |
| `{{cycling-activities-outdoor-week}}` | Number of outdoor-only cycling activities, so far this week (Monday 00:00 to the activity). |
| `{{cycling-activities-outdoor-month}}` | Number of outdoor-only cycling activities, so far this month (1st 00:00 to the activity). |
| `{{cycling-activities-outdoor-year}}` | Number of outdoor-only cycling activities, so far this year (Jan 1 00:00 to the activity). |
| `{{cycling-activities-indoor-week}}` | Number of indoor-only cycling activities, so far this week (Monday 00:00 to the activity). |
| `{{cycling-activities-indoor-month}}` | Number of indoor-only cycling activities, so far this month (1st 00:00 to the activity). |
| `{{cycling-activities-indoor-year}}` | Number of indoor-only cycling activities, so far this year (Jan 1 00:00 to the activity). |
| `{{cycling-count-total-week}}` | Number of all cycling activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{cycling-count-total-month}}` | Number of all cycling activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{cycling-count-total-year}}` | Number of all cycling activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{cycling-count-outdoor-week}}` | Number of outdoor-only cycling activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{cycling-count-outdoor-month}}` | Number of outdoor-only cycling activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{cycling-count-outdoor-year}}` | Number of outdoor-only cycling activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{cycling-count-indoor-week}}` | Number of indoor-only cycling activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{cycling-count-indoor-month}}` | Number of indoor-only cycling activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{cycling-count-indoor-year}}` | Number of indoor-only cycling activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{cycling-ordinal-total-week}}` | Number of all cycling activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{cycling-ordinal-total-month}}` | Number of all cycling activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{cycling-ordinal-total-year}}` | Number of all cycling activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{cycling-ordinal-outdoor-week}}` | Number of outdoor-only cycling activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{cycling-ordinal-outdoor-month}}` | Number of outdoor-only cycling activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{cycling-ordinal-outdoor-year}}` | Number of outdoor-only cycling activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{cycling-ordinal-indoor-week}}` | Number of indoor-only cycling activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{cycling-ordinal-indoor-month}}` | Number of indoor-only cycling activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{cycling-ordinal-indoor-year}}` | Number of indoor-only cycling activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |

</details>

<details>
<summary><strong>Running placeholders (45)</strong></summary>

| Placeholder | Description |
|---|---|
| `{{running-distance-total-week}}` | Total all running distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{running-distance-total-month}}` | Total all running distance, so far this month (1st 00:00 to the activity), in km. |
| `{{running-distance-total-year}}` | Total all running distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{running-distance-outdoor-week}}` | Total outdoor-only running distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{running-distance-outdoor-month}}` | Total outdoor-only running distance, so far this month (1st 00:00 to the activity), in km. |
| `{{running-distance-outdoor-year}}` | Total outdoor-only running distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{running-distance-indoor-week}}` | Total indoor-only running distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{running-distance-indoor-month}}` | Total indoor-only running distance, so far this month (1st 00:00 to the activity), in km. |
| `{{running-distance-indoor-year}}` | Total indoor-only running distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{running-elevation-total-week}}` | Total all running elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{running-elevation-total-month}}` | Total all running elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{running-elevation-total-year}}` | Total all running elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{running-elevation-outdoor-week}}` | Total outdoor-only running elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{running-elevation-outdoor-month}}` | Total outdoor-only running elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{running-elevation-outdoor-year}}` | Total outdoor-only running elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{running-elevation-indoor-week}}` | Total indoor-only running elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{running-elevation-indoor-month}}` | Total indoor-only running elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{running-elevation-indoor-year}}` | Total indoor-only running elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{running-activities-total-week}}` | Number of all running activities, so far this week (Monday 00:00 to the activity). |
| `{{running-activities-total-month}}` | Number of all running activities, so far this month (1st 00:00 to the activity). |
| `{{running-activities-total-year}}` | Number of all running activities, so far this year (Jan 1 00:00 to the activity). |
| `{{running-activities-outdoor-week}}` | Number of outdoor-only running activities, so far this week (Monday 00:00 to the activity). |
| `{{running-activities-outdoor-month}}` | Number of outdoor-only running activities, so far this month (1st 00:00 to the activity). |
| `{{running-activities-outdoor-year}}` | Number of outdoor-only running activities, so far this year (Jan 1 00:00 to the activity). |
| `{{running-activities-indoor-week}}` | Number of indoor-only running activities, so far this week (Monday 00:00 to the activity). |
| `{{running-activities-indoor-month}}` | Number of indoor-only running activities, so far this month (1st 00:00 to the activity). |
| `{{running-activities-indoor-year}}` | Number of indoor-only running activities, so far this year (Jan 1 00:00 to the activity). |
| `{{running-count-total-week}}` | Number of all running activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{running-count-total-month}}` | Number of all running activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{running-count-total-year}}` | Number of all running activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{running-count-outdoor-week}}` | Number of outdoor-only running activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{running-count-outdoor-month}}` | Number of outdoor-only running activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{running-count-outdoor-year}}` | Number of outdoor-only running activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{running-count-indoor-week}}` | Number of indoor-only running activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{running-count-indoor-month}}` | Number of indoor-only running activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{running-count-indoor-year}}` | Number of indoor-only running activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{running-ordinal-total-week}}` | Number of all running activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{running-ordinal-total-month}}` | Number of all running activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{running-ordinal-total-year}}` | Number of all running activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{running-ordinal-outdoor-week}}` | Number of outdoor-only running activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{running-ordinal-outdoor-month}}` | Number of outdoor-only running activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{running-ordinal-outdoor-year}}` | Number of outdoor-only running activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{running-ordinal-indoor-week}}` | Number of indoor-only running activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{running-ordinal-indoor-month}}` | Number of indoor-only running activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{running-ordinal-indoor-year}}` | Number of indoor-only running activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |

</details>

<details>
<summary><strong>Walking placeholders (99)</strong></summary>

| Placeholder | Description |
|---|---|
| `{{walking-distance-total-week}}` | Total all walking distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{walking-distance-total-month}}` | Total all walking distance, so far this month (1st 00:00 to the activity), in km. |
| `{{walking-distance-total-year}}` | Total all walking distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{walking-distance-outdoor-week}}` | Total outdoor-only walking distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{walking-distance-outdoor-month}}` | Total outdoor-only walking distance, so far this month (1st 00:00 to the activity), in km. |
| `{{walking-distance-outdoor-year}}` | Total outdoor-only walking distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{walking-distance-indoor-week}}` | Total indoor-only walking distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{walking-distance-indoor-month}}` | Total indoor-only walking distance, so far this month (1st 00:00 to the activity), in km. |
| `{{walking-distance-indoor-year}}` | Total indoor-only walking distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{walking-distance-goal-total-week}}` | The configured week distance goal for walking (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{walking-distance-goal-total-month}}` | The configured month distance goal for walking (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{walking-distance-goal-total-year}}` | The configured year distance goal for walking (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{walking-distance-goal-outdoor-week}}` | The configured week distance goal for walking (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{walking-distance-goal-outdoor-month}}` | The configured month distance goal for walking (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{walking-distance-goal-outdoor-year}}` | The configured year distance goal for walking (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{walking-distance-goal-indoor-week}}` | The configured week distance goal for walking (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{walking-distance-goal-indoor-month}}` | The configured month distance goal for walking (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{walking-distance-goal-indoor-year}}` | The configured year distance goal for walking (Settings → Training Goals), in km. Same value regardless of scope. |
| `{{walking-distance-percent-total-week}}` | Percentage of the week distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-distance-percent-total-month}}` | Percentage of the month distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-distance-percent-total-year}}` | Percentage of the year distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-distance-percent-outdoor-week}}` | Percentage of the week distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-distance-percent-outdoor-month}}` | Percentage of the month distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-distance-percent-outdoor-year}}` | Percentage of the year distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-distance-percent-indoor-week}}` | Percentage of the week distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-distance-percent-indoor-month}}` | Percentage of the month distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-distance-percent-indoor-year}}` | Percentage of the year distance goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-distance-deviation-total-week}}` | Compares distance achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-distance-deviation-total-month}}` | Compares distance achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-distance-deviation-total-year}}` | Compares distance achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-distance-deviation-outdoor-week}}` | Compares distance achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-distance-deviation-outdoor-month}}` | Compares distance achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-distance-deviation-outdoor-year}}` | Compares distance achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-distance-deviation-indoor-week}}` | Compares distance achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-distance-deviation-indoor-month}}` | Compares distance achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-distance-deviation-indoor-year}}` | Compares distance achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-elevation-total-week}}` | Total all walking elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{walking-elevation-total-month}}` | Total all walking elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{walking-elevation-total-year}}` | Total all walking elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{walking-elevation-outdoor-week}}` | Total outdoor-only walking elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{walking-elevation-outdoor-month}}` | Total outdoor-only walking elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{walking-elevation-outdoor-year}}` | Total outdoor-only walking elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{walking-elevation-indoor-week}}` | Total indoor-only walking elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{walking-elevation-indoor-month}}` | Total indoor-only walking elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{walking-elevation-indoor-year}}` | Total indoor-only walking elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{walking-elevation-goal-total-week}}` | The configured week elevation gain goal for walking (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{walking-elevation-goal-total-month}}` | The configured month elevation gain goal for walking (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{walking-elevation-goal-total-year}}` | The configured year elevation gain goal for walking (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{walking-elevation-goal-outdoor-week}}` | The configured week elevation gain goal for walking (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{walking-elevation-goal-outdoor-month}}` | The configured month elevation gain goal for walking (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{walking-elevation-goal-outdoor-year}}` | The configured year elevation gain goal for walking (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{walking-elevation-goal-indoor-week}}` | The configured week elevation gain goal for walking (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{walking-elevation-goal-indoor-month}}` | The configured month elevation gain goal for walking (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{walking-elevation-goal-indoor-year}}` | The configured year elevation gain goal for walking (Settings → Training Goals), in m. Same value regardless of scope. |
| `{{walking-elevation-percent-total-week}}` | Percentage of the week elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-elevation-percent-total-month}}` | Percentage of the month elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-elevation-percent-total-year}}` | Percentage of the year elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-elevation-percent-outdoor-week}}` | Percentage of the week elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-elevation-percent-outdoor-month}}` | Percentage of the month elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-elevation-percent-outdoor-year}}` | Percentage of the year elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-elevation-percent-indoor-week}}` | Percentage of the week elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-elevation-percent-indoor-month}}` | Percentage of the month elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-elevation-percent-indoor-year}}` | Percentage of the year elevation gain goal achieved so far (achieved-to-date ÷ goal × 100), to 2 decimals. |
| `{{walking-elevation-deviation-total-week}}` | Compares elevation gain achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-elevation-deviation-total-month}}` | Compares elevation gain achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-elevation-deviation-total-year}}` | Compares elevation gain achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-elevation-deviation-outdoor-week}}` | Compares elevation gain achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-elevation-deviation-outdoor-month}}` | Compares elevation gain achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-elevation-deviation-outdoor-year}}` | Compares elevation gain achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-elevation-deviation-indoor-week}}` | Compares elevation gain achieved-to-date against the week goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-elevation-deviation-indoor-month}}` | Compares elevation gain achieved-to-date against the month goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-elevation-deviation-indoor-year}}` | Compares elevation gain achieved-to-date against the year goal prorated to the activity's date in the period; renders as "ahead of the plan by X", "behind the plan by X", or "right on the track". |
| `{{walking-activities-total-week}}` | Number of all walking activities, so far this week (Monday 00:00 to the activity). |
| `{{walking-activities-total-month}}` | Number of all walking activities, so far this month (1st 00:00 to the activity). |
| `{{walking-activities-total-year}}` | Number of all walking activities, so far this year (Jan 1 00:00 to the activity). |
| `{{walking-activities-outdoor-week}}` | Number of outdoor-only walking activities, so far this week (Monday 00:00 to the activity). |
| `{{walking-activities-outdoor-month}}` | Number of outdoor-only walking activities, so far this month (1st 00:00 to the activity). |
| `{{walking-activities-outdoor-year}}` | Number of outdoor-only walking activities, so far this year (Jan 1 00:00 to the activity). |
| `{{walking-activities-indoor-week}}` | Number of indoor-only walking activities, so far this week (Monday 00:00 to the activity). |
| `{{walking-activities-indoor-month}}` | Number of indoor-only walking activities, so far this month (1st 00:00 to the activity). |
| `{{walking-activities-indoor-year}}` | Number of indoor-only walking activities, so far this year (Jan 1 00:00 to the activity). |
| `{{walking-count-total-week}}` | Number of all walking activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{walking-count-total-month}}` | Number of all walking activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{walking-count-total-year}}` | Number of all walking activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{walking-count-outdoor-week}}` | Number of outdoor-only walking activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{walking-count-outdoor-month}}` | Number of outdoor-only walking activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{walking-count-outdoor-year}}` | Number of outdoor-only walking activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{walking-count-indoor-week}}` | Number of indoor-only walking activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{walking-count-indoor-month}}` | Number of indoor-only walking activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{walking-count-indoor-year}}` | Number of indoor-only walking activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{walking-ordinal-total-week}}` | Number of all walking activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{walking-ordinal-total-month}}` | Number of all walking activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{walking-ordinal-total-year}}` | Number of all walking activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{walking-ordinal-outdoor-week}}` | Number of outdoor-only walking activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{walking-ordinal-outdoor-month}}` | Number of outdoor-only walking activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{walking-ordinal-outdoor-year}}` | Number of outdoor-only walking activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{walking-ordinal-indoor-week}}` | Number of indoor-only walking activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{walking-ordinal-indoor-month}}` | Number of indoor-only walking activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{walking-ordinal-indoor-year}}` | Number of indoor-only walking activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |

</details>

<details>
<summary><strong>Swimming placeholders (45)</strong></summary>

| Placeholder | Description |
|---|---|
| `{{swimming-distance-total-week}}` | Total all swimming distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{swimming-distance-total-month}}` | Total all swimming distance, so far this month (1st 00:00 to the activity), in km. |
| `{{swimming-distance-total-year}}` | Total all swimming distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{swimming-distance-outdoor-week}}` | Total outdoor-only swimming distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{swimming-distance-outdoor-month}}` | Total outdoor-only swimming distance, so far this month (1st 00:00 to the activity), in km. |
| `{{swimming-distance-outdoor-year}}` | Total outdoor-only swimming distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{swimming-distance-indoor-week}}` | Total indoor-only swimming distance, so far this week (Monday 00:00 to the activity), in km. |
| `{{swimming-distance-indoor-month}}` | Total indoor-only swimming distance, so far this month (1st 00:00 to the activity), in km. |
| `{{swimming-distance-indoor-year}}` | Total indoor-only swimming distance, so far this year (Jan 1 00:00 to the activity), in km. |
| `{{swimming-elevation-total-week}}` | Total all swimming elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{swimming-elevation-total-month}}` | Total all swimming elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{swimming-elevation-total-year}}` | Total all swimming elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{swimming-elevation-outdoor-week}}` | Total outdoor-only swimming elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{swimming-elevation-outdoor-month}}` | Total outdoor-only swimming elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{swimming-elevation-outdoor-year}}` | Total outdoor-only swimming elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{swimming-elevation-indoor-week}}` | Total indoor-only swimming elevation gain, so far this week (Monday 00:00 to the activity), in m. |
| `{{swimming-elevation-indoor-month}}` | Total indoor-only swimming elevation gain, so far this month (1st 00:00 to the activity), in m. |
| `{{swimming-elevation-indoor-year}}` | Total indoor-only swimming elevation gain, so far this year (Jan 1 00:00 to the activity), in m. |
| `{{swimming-activities-total-week}}` | Number of all swimming activities, so far this week (Monday 00:00 to the activity). |
| `{{swimming-activities-total-month}}` | Number of all swimming activities, so far this month (1st 00:00 to the activity). |
| `{{swimming-activities-total-year}}` | Number of all swimming activities, so far this year (Jan 1 00:00 to the activity). |
| `{{swimming-activities-outdoor-week}}` | Number of outdoor-only swimming activities, so far this week (Monday 00:00 to the activity). |
| `{{swimming-activities-outdoor-month}}` | Number of outdoor-only swimming activities, so far this month (1st 00:00 to the activity). |
| `{{swimming-activities-outdoor-year}}` | Number of outdoor-only swimming activities, so far this year (Jan 1 00:00 to the activity). |
| `{{swimming-activities-indoor-week}}` | Number of indoor-only swimming activities, so far this week (Monday 00:00 to the activity). |
| `{{swimming-activities-indoor-month}}` | Number of indoor-only swimming activities, so far this month (1st 00:00 to the activity). |
| `{{swimming-activities-indoor-year}}` | Number of indoor-only swimming activities, so far this year (Jan 1 00:00 to the activity). |
| `{{swimming-count-total-week}}` | Number of all swimming activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{swimming-count-total-month}}` | Number of all swimming activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{swimming-count-total-year}}` | Number of all swimming activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{swimming-count-outdoor-week}}` | Number of outdoor-only swimming activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{swimming-count-outdoor-month}}` | Number of outdoor-only swimming activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{swimming-count-outdoor-year}}` | Number of outdoor-only swimming activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{swimming-count-indoor-week}}` | Number of indoor-only swimming activities, so far this week (Monday 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{swimming-count-indoor-month}}` | Number of indoor-only swimming activities, so far this month (1st 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{swimming-count-indoor-year}}` | Number of indoor-only swimming activities, so far this year (Jan 1 00:00 to the activity) (adds a 🎉 for milestone counts: 1, 100, 500, 1000, 2000, …). |
| `{{swimming-ordinal-total-week}}` | Number of all swimming activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{swimming-ordinal-total-month}}` | Number of all swimming activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{swimming-ordinal-total-year}}` | Number of all swimming activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{swimming-ordinal-outdoor-week}}` | Number of outdoor-only swimming activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{swimming-ordinal-outdoor-month}}` | Number of outdoor-only swimming activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{swimming-ordinal-outdoor-year}}` | Number of outdoor-only swimming activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{swimming-ordinal-indoor-week}}` | Number of indoor-only swimming activities, so far this week (Monday 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{swimming-ordinal-indoor-month}}` | Number of indoor-only swimming activities, so far this month (1st 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |
| `{{swimming-ordinal-indoor-year}}` | Number of indoor-only swimming activities, so far this year (Jan 1 00:00 to the activity), formatted as an ordinal (e.g. "11th"), with the same 🎉 milestone rule. |

</details>

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Template Renderer & Placeholders | `src/kinetiqo/strava_description.py` | `get_template_for_activity()`, `render_description_line()`, `merge_strava_description()`, `has_ai_agent_token()` |
| Workout Summary & Sprint Adjectives | `src/kinetiqo/workout_summary.py` | `SPRINT_PEAK_TEXT_CONFIG`, Coggan zone & surge detector |
| Config Constants & Placement | `src/kinetiqo/config.py` | `UPDATE_STRAVA_PREFIX`, `UPDATE_STRAVA_AI_PREFIX`, `UPDATE_STRAVA_MAX_ITEMS`, `UPDATE_STRAVA_PLACEMENT` |
| Sync Integration | `src/kinetiqo/sync.py` | `_update_strava_description()`, `_description_update_activity_ids()` |

---

## 4. Web UI, Routes, CLI & Configuration

| Environment Variable | Default | Purpose |
|---|---|---|
| `UPDATE_STRAVA_CYCLING_INDOOR` / `_OUTDOOR` | `""` | Cycling templates (DB Settings override env once saved) |
| `UPDATE_STRAVA_RUNNING_INDOOR` / `_OUTDOOR` | `""` | Running templates (DB Settings override env once saved) |
| `UPDATE_STRAVA_WALKING` / `_SWIMMING` | `""` | Walking/Hiking and Swimming templates |
| `UPDATE_STRAVA_PLACEMENT` | `end` | Newly inserted block placement (`begin` or `end`) |
| `WORKOUT_SUMMARY_PEAK_THRESHOLD_W` | `300.0` | Minimum floor watts for sustained surge highlights |

- Manage templates & Named AI Agents in **Settings** (`/settings`) with strict `422` validation (`0 < FTP <= 1000`, matched `{{ / }}` braces, valid tokens).
- Authorize write scope (`activity:write`) via **Sync Options → Strava Connection → Reconnect with Strava** (`/sync-options`).
- CLI flag: `python src/kinetiqo.py sync --update-strava-description true|false --retrigger-ai-agents`.

---

## 5. Known Issues, Limitations & Operational Notes

- **Requires the `activity:write` OAuth scope.** Every other Strava call made
  by Kinetiqo is read-only (`activity:read_all`, `profile:read_all`), but
  updating a description is a *write* call. If your `STRAVA_REFRESH_TOKEN`
  was authorized before this feature existed (or without ticking the write
  permission), Strava returns `401 Unauthorized` for the update — even though
  the sync itself, and even the `GET` used to fetch the current description,
  succeed fine. Fix it via **Sync Options → Strava Connection → Reconnect with Strava**, which now
  requests `activity:write` automatically; paste the new refresh token into
  `STRAVA_REFRESH_TOKEN` and restart. Once a description update 401s,
  Kinetiqo assumes the scope is missing for the rest of that sync run and
  stops attempting further updates (skipping the wasted retries) rather than
  retrying and failing on every remaining activity — it will try again on
  the next sync.
- **Indoor detection for `walking` and `swimming`**: Strava's taxonomy has no
  concept of "indoor hike/walk" or "indoor swim" distinct from `IndoorRide`/
  `VirtualRide`/`VirtualRun`. `{{walking-*-indoor-*}}` and
  `{{swimming-*-indoor-*}}` placeholders always resolve to `0` (with a
  `WARNING` logged explaining why) rather than being silently wrong.
- **Goals only exist for `cycling` and `walking`** — this matches the
  pre-existing Activity Goals feature (Settings page). `goal`/`percent`/
  `deviation` placeholders for `running` or `swimming` always resolve to an
  empty string (with a warning logged).
- **Goal placeholders ignore the `<scope>` suffix** — a single goal is
  configured per activity type per period (not per indoor/outdoor), so
  `{{cycling-distance-goal-outdoor-year}}` and
  `{{cycling-distance-goal-indoor-year}}` both return the exact same
  configured yearly goal. Only the *achieved* value used by `percent`/
  `deviation` is scope-filtered.
- **Extra Strava API calls**: fetching the current description requires one
  extra `GET /activities/{id}` per synced activity (the summary
  activity-list endpoint doesn't include `description`). This call is only
  made for activities whose applicable `UPDATE_STRAVA_*` template is
  non-empty, and updates are only pushed (`PUT /activities/{id}`) when the
  description actually changed.
- **Write-cap per sync run:** description updates are attempted only for the
  latest 30 eligible activities to reduce the chance of hitting Strava's API
  rate limits on large/full syncs.
- **No imperial units yet** — `km`/`m` are hard-coded today (as constants, in
  preparation for a future `miles`/`feet` config option).

---

## 6. Visual Artifacts & Related Docs

- Strava Sync & OAuth Reconnect: [docs/sync-strava.md](sync-strava.md)
- AI Agents & Try Dialog: [docs/AI.md](AI.md)
- Historical Weather Integration: [docs/weather.md](weather.md)
- Training Goals Configuration: [docs/goals.md](goals.md)
