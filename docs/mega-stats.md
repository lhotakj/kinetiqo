# MEGA Stats Infographic

> **Document Path**: `docs/mega-stats.md`  
> **Code Scope**: `src/kinetiqo/web/stats.py`, `src/kinetiqo/web/renderers/stats_renderer.py`, `src/kinetiqo/web/templates/stats.html`, `src/kinetiqo/web/app.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Veloviewer-style performance showcase combining a 365-day calendar heatmap, dynamic stacked/expanded metric columns, custom photo backgrounds, and Playwright vector PDF/PNG exports.

---

## 1. Functional Overview

- **365-Day Activity Calendar Heatmap**: Visualizes daily workout consistency and volume across any selected year or rolling window.
- **Responsive Stacked & Expanded Metric Columns**: Default `20%` column width stacks labels above values; expanding (`> 20%` up to `50%`, `data-layout="expanded"`) switches each metric row (`div.ig-stat-row`) to flush left/right flexbox alignment.
- **Dynamic 1px Metric Dividers**: Every visible block in `#ig-stats` carries a paired `#ig-<key>-divider` dynamically managed by `STAT_DEFS` / `applyStatVisibility()` so trailing dividers never appear after the final visible stat.
- **Unified Stats Options & Appearance Controls**: Collapsible panels (Title Size, Column Width, Visible Metrics, Appearance Photo Upload/Reset, Tint Color & Opacity, Google Fonts selector) with full `localStorage` persistence.
- **Metrics Catalog**: Workouts, Distance, Elevation, Moving/Elapsed Time, Suffer Score, Calories, Kilojoules, Avg/Max Speed, Most Active Month by Distance, and Most Active Month by Elevation.

---

## 2. Technical Details & Architecture

- Aggregates annual, quarterly, monthly, and custom period workout totals server-side (`stats.py`) and delivers structured JSON via `/api/stats_data`.
- Renders publication-grade PNG and vector PDF exports via Playwright (`stats_renderer.py`) using identical font imports, tint layers, and uploaded image overlays.
- Control panel checkboxes follow uniform `12px` (`text-xs`) typography with explicit `<label>` associations and `3px` spacing (`AGENTS.md` §4.11).

---

## 3. Implementation Details & Code Map

| Component | Path | Purpose |
|---|---|---|
| Stats Aggregation | `src/kinetiqo/web/stats.py` | Period aggregation, calendar heatmap, most-active-month metrics |
| Playwright Renderer | `src/kinetiqo/web/renderers/stats_renderer.py` | Headless Chromium PNG & vector PDF export |
| Frontend Infographic UI | `src/kinetiqo/web/templates/stats.html` | `STAT_DEFS`, `applyStatVisibility()`, heatmap renderer, `localStorage` persistence |
| Routes & Upload Handlers | `src/kinetiqo/web/app.py` | `/stats`, `/api/stats_data`, `/api/stats/*` |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/stats` | GET | Render interactive MEGA Stats infographic builder |
| `/api/stats_data` | GET | Fetch aggregated metrics and 365-day heatmap data |
| `/api/stats/upload` | POST | Upload custom background image (PNG, JPG, WEBP, HEIC) |
| `/api/stats/image` | GET | Serve cached background photo |
| `/api/stats/image/reset` | POST, DELETE | Reset custom background photo |
| `/api/stats/export` | POST | Generate PNG or vector PDF via Playwright |

### `localStorage` State Keys
`statsSize`, `statsYear`, `statsPeriod`, `statsBgColor`, `statsActivityGroup`, `statsFontFamily`, `statsTint`, `statsOpacity`, `statsTitleFontSize`, `statsColumnWidth`, `statsVisibleStats`, `statsBoxCollapsed_*`.

---

## 5. Known Issues, Limitations & Operational Notes

- **Chromium Export Requirement**: PDF/PNG generation requires Playwright Chromium runtime availability.
- **MCP Integration**: Exposes `kinetiqo_get_activity_totals` and `kinetiqo_generate_mega_stats_infographic`.

---

## 6. Visual Artifacts & Related Docs

- MEGA Stats Infographic: `docs/mega-stats.webp`
- Related Guides: [docs/FONDO_O_METER.md](FONDO_O_METER.md), [docs/poster.md](poster.md), [docs/MCP.md](MCP.md)
