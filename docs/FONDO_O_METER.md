# Fondo-o-meter Infographic

> **Document Path**: `docs/FONDO_O_METER.md`  
> **Code Scope**: `src/kinetiqo/web/fondo_o_meter.py`, `src/kinetiqo/web/renderers/fondo_renderer.py`, `src/kinetiqo/web/templates/fondo_o_meter.html`, `src/kinetiqo/koms.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Dynamic endurance showcase infographic rendering harmonic concentric distance rings alongside verified KOM/QOM crowns, PRs, top-10 segment trophies, and Playwright PDF/PNG export.

---

## 1. Functional Overview

- **Harmonic Concentric Radial Gauge**: Renders up to 8 SVG concentric rings (7 dynamically binned distance tiers + 1 outer ring showcasing the season's longest workout with bold distance-only label).
- **Sport-Specific Endurance Thresholds**:
  - Cycling (outdoor/indoor): **$\ge 100\text{ km}$**
  - Running & Walking: **$\ge 42.195\text{ km}$**
  - Skiing: **$\ge 50\text{ km}$**
  - Swimming: **$\ge 10\text{ km}$**
- **Trophy & Badge Columns**: Top-aligned 306px emblem cards (`fondo-o-meter-gf.png`, `fondo-o-meter-kom.png` / `fondo-o-meter-qom.png`, `fondo-o-meter-pr.png`, `fondo-o-meter-thropies.png`) with KOM/QOM toggle, exact 1st–10th placement breakdown, and adaptive gradient styling matching the arc color.
- **Full Appearance & Export Customization**: Background photo upload (PNG/JPG/WEBP/HEIC), tint overlay & opacity, section blur slider, vignette slider (-50% to +50%), arc color/width/text-scale sliders, Google Fonts selector, and pixel-perfect Playwright PNG/vector PDF export.

---

## 2. Technical Details & Architecture

### Concentric Ring Binning Algorithm
1. Filters activities strictly by selected year and sport group (`cycling`, `running`, `walking`, `swimming`, `skiing`).
2. Selects workouts meeting $\text{distance} \ge \text{sport threshold}$.
3. Computes $\text{span} = \text{max\_km} - \text{threshold\_km}$ and selects step $\in \{5, 10, 20, 25, 50, 100, 200, 250, 500\}$ so $\text{span} / \text{step} \le 7$, reserving ring 8 for the longest activity.
4. Applies an inverse harmonic color ramp culminating in bright lime (`#F7FBE2`) on the outer ring (or derived dynamically from custom `fondoOMeterArcColor`).

### Zero-API Verified KOMs & Trophies
- KOM counts and ranks 1–10 segment efforts are populated during synchronization (`SyncService.sync()` / `scan-trophies`) into `activities.trophies`, `verified_koms.json`, and `verified_trophies.json`.
- `/fondo-o-meter` and `/api/fondo_o_meter_data` read exclusively from local DB/cache with **zero on-demand Strava API calls** (naive `achievement_count - pr_count` approximations are strictly prohibited).

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Aggregation Logic | `src/kinetiqo/web/fondo_o_meter.py` | Smart binning, threshold qualification, trophy aggregation |
| Export Renderer | `src/kinetiqo/web/renderers/fondo_renderer.py` | Headless Playwright PNG/vector PDF generation |
| Frontend UI & SVG Engine | `src/kinetiqo/web/templates/fondo_o_meter.html` | Concentric SVG builder, controls, `localStorage` persistence |
| Verified Trophies Cache | `src/kinetiqo/koms.py` | `load_verified_koms()`, `load_verified_trophies()` |

---

## 4. Web UI, Routes, CLI & Configuration

### Web Routes & API Endpoints
| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/fondo-o-meter` | GET | Render interactive Fondo-o-meter infographic |
| `/api/fondo_o_meter_data` | GET | JSON payload of rings, verified KOMs, PRs, trophies, longest ride |
| `/api/fondo_o_meter/upload` | POST | Upload custom background photo |
| `/api/fondo_o_meter/image` | GET | Serve cached background photo |
| `/api/fondo_o_meter/image/reset` | POST, DELETE | Reset custom background photo |
| `/api/fondo_o_meter/export` | POST | Generate PNG or vector PDF export via Playwright |

### `localStorage` State Keys
`fondoOMeterSize`, `fondoOMeterYear`, `fondoOMeterGroup`, `fondoOMeterBgColor`, `fondoOMeterTint`, `fondoOMeterOpacity`, `fondoOMeterVignette`, `fondoOMeterFontFamily`, `fondoOMeterTitleFontSize`, `fondoOMeterFontSize`, `fondoOMeterArcColor`, `fondoOMeterArcWidth`, `fondoOMeterArcSize`, `fondoOMeterLogoColor`, `fondoOMeterLogoSize`, `fondoOMeterLogoOpacity`, `fondoOMeterSectionBlur`, `fondoOMeterVisible`, `fondoBoxCollapsed_*`.

---

## 5. Known Issues, Limitations & Operational Notes

- **Trophy Historical Backfill**: Older activities synced before `v2.x` trophy scanning require running `python src/kinetiqo.py scan-trophies --limit <N>` before rank 1–10 counts appear in the Trophies card.
- **Chromium Dependency**: Server-side PDF/PNG exports require Playwright Chromium.

---

## 6. Visual Artifacts & Related Docs

- Fondo-o-meter Preview: `docs/fondo-o-meter.webp`
- Related Guides: [docs/mega-stats.md](mega-stats.md), [docs/sync-strava.md](sync-strava.md), [docs/poster.md](poster.md)
