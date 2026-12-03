# Searchable Activity Grid & Telemetry Explorer

> **Document Path**: `docs/activities.md`  
> **Code Scope**: `src/kinetiqo/web/templates/activities.html`, `src/kinetiqo/web/app.py`, `src/kinetiqo/db/search_builder.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Interactive DataTables 2.x activity explorer with client/server search, drag-and-drop column reordering, persistent column visibility, multi-format export, and integrated Garmin/Strava links.

---

## 1. Functional Overview

- **High-Performance DataTables 2.x Grid**: Renders synchronized Garmin and Strava workouts with instant search filtering, multi-column sorting (including custom `weather-temp` numeric sorting), totals footer, and responsive pagination.
- **Drag-and-Drop Column Reordering (ColReorder + SortableJS)**: Reorganize columns directly on table headers or inside the **Select columns** modal; column visibility and order persist across sessions in `localStorage`.
- **30 Configurable Columns**: Toggle telemetry across power (`Avg/Max/Weighted/Device Watts`), heart rate, cadence, suffer score, calories/kilojoules, elevation bounds, gear, weather conditions, cached AI analysis summary, **Link to Strava**, **Link to Garmin** (disabled by default), and **Poster** links.
- **Bulk Selection & Audit-Logged Deletion**: Supports page-level and all-pages checkbox selection for batch deletion (`DELETE /api/activities`) and bulk actions (**Display on map**, **Power Skills**, **Purge AI analysis**).
- **Client-Side Multi-Format Export**: Exports selected rows cleanly to CSV and Excel (XLSX via JSZip, omitting UI-only columns and formatting Strava/Garmin links as URLs).

---

## 2. Technical Details & Architecture

### 2.1 Column Schema & `localStorage` Migration
- Grid layout defines 30 indexed columns (`0` = Select checkbox, `1..27` = telemetry/links, `28` = Poster, `29` = Actions/Delete).
- `"Link to Garmin"` (`default: false` at index `27`) links to `https://connect.garmin.com/modern/activity/<garmin_activity_id>`, mirroring `"Link to Strava"` (`default: true` at index `26`, `https://www.strava.com/activities/<strava_activity_id>`).
- Schema version key `activities_schema_v8` automatically resets incompatible legacy `localStorage` column selections/orders on schema upgrades without stale-index corruption.
- Weather sorting (`DataTable.type('weather-temp', ...)`) keeps real numeric temperatures ordered cleanly while pushing missing/indoor rows (`null`/`None`) to the bottom in both ascending and descending directions.

### 2.2 Telemetry Columns Reference
| Index | Header / Label | Data Field | Default Visible | Description |
|---|---|---|---|---|
| 0 | Select | `id` | Yes (mandatory) | Checkbox for individual/bulk selection |
| 1 | Activity Name | `name` | Yes (mandatory) | Links to `/activity/<id>` ([Activity Detail](activity-detail.md)) |
| 2–7 | Type, Date, Distance, Elevation, Moving Time, Avg Speed | summary scalars | Yes | Core workout metrics + totals footer |
| 8–9 | Avg Watts, Max Watts | `average_watts`, `max_watts` | No | Arithmetic and peak power |
| 10 | Avg HR | `average_heartrate` | Yes | Average heart rate (bpm) |
| 11–18 | Weighted Watts, Device Watts, Calories, Kilojoules, Achievements, PRs, Suffer Score, Avg Temp | summary scalars | No | Extended physiological metrics |
| 19 | Weather | `weather` | No | Monochromatic thermometer, min/max °C, condition icon, wind arrow, gusts, rain |
| 20–25 | Elev High, Elev Low, Gear ID, Has HR, Workout Type, AI Analysis | scalar / `ai_responses` | No | Equipment, flags, and cached AI insights |
| 26 | Link to Strava | `strava_activity_id` | Yes | External link to `strava.com/activities/<id>` |
| 27 | Link to Garmin | `garmin_activity_id` | No | External link to `connect.garmin.com/modern/activity/<id>` |
| 28 | Poster | `id` | Yes | Links to `/activity/<id>` and `/poster/<id>` |
| 29 | Delete | `id` | Yes (mandatory) | Single-row delete action |

---

## 3. Implementation Details & Code Map

| Component | Path | Notes |
|---|---|---|
| Activity Grid Template | `src/kinetiqo/web/templates/activities.html` | DataTables 2.x, ColReorder 2.1.2, SortableJS, JSZip XLSX exporter, `columnDefs`, `SKIP_COLS`, `colExtractors` |
| Web Routes & API | `src/kinetiqo/web/app.py` | `/activities`, `/api/activities`, `/api/activities/<id>` |
| Query Builder | `src/kinetiqo/db/search_builder.py` | Multi-dialect sorting/filtering across PostgreSQL, MySQL, and Firebird |

---

## 4. Web UI, Routes, CLI & Configuration

### Web Routes & API Endpoints
| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/activities` | GET | Render the interactive DataTables 2.x activity grid |
| `/api/activities` | GET | JSON data endpoint returning activities (`id`, `strava_activity_id`, `garmin_activity_id`, weather, AI cache, totals) |
| `/api/activities` | DELETE | Bulk delete activities by internal ID list (CSRF-protected) |
| `/api/activities/<activity_id>` | DELETE | Delete single activity by internal ID |

### `localStorage` Keys
- `activities_schema_v8`: Schema migration guard forcing safe reset when column count changes.
- `activities_column_selection`: Persisted array of visible original column indices.
- `activities_column_order`: Persisted full column index sequence.
- `activities_sort_order`: Saved DataTables sort order (`[[3, 'desc']]` default).

---

## 5. Known Issues, Limitations & Operational Notes

- **Internal IDs vs. Provider IDs**: Grid selections, bulk deletes, `/activity/<id>`, and `/poster/<id>` all operate on internal relational `activities.id` keys, never raw Strava/Garmin external IDs.
- **UI-Only Export Exclusions**: Select (`0`), Poster (`28`), and Delete (`29`) columns are excluded via `SKIP_COLS` in XLSX exports.

---

## 6. Visual Artifacts & Related Docs

- Activity Grid Dark Mode: `docs/grid-dark.webp`
- Column Visibility & Reorder: `docs/activities-colums-dark.webp`
- Activity Sync Progress: `docs/activities-sync.webp`
- Related Guides: [docs/activity-detail.md](activity-detail.md), [docs/poster.md](poster.md), [docs/weather.md](weather.md)
