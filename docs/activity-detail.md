# Activity Detail Infographic

> **Document Path**: `docs/activity-detail.md`  
> **Code Scope**: `src/kinetiqo/analytics/activity_summary.py`, `src/kinetiqo/web/renderers/activity_renderer.py`, `src/kinetiqo/web/templates/activity_detail.html`, `src/kinetiqo/web/app.py`  
> **Concepts Source**: [docs/concepts/activity-detail.md](concepts/activity-detail.md)  
> **Summary**: Publication-grade single-workout analytical showcase combining configurable hero metrics, interactive Leaflet routing, 1 Hz telemetry charting, AI Coach evaluation, and Playwright PNG/PDF exports.

---

## 1. Functional Overview

- **2-Column Hero Overview Split**: Pairs a customizable Key Metrics grid (1–6 columns across 15 selectable metrics) on the left with a multi-provider Leaflet Canvas route map on the right.
- **Interactive Multi-Stream Telemetry Chart**: Displays downsampled 1 Hz Elevation fill alongside toggleable Heart Rate, Power, Cadence, and Speed curves, with a **Distance vs. Time** X-axis switcher.
- **On-Demand AI Coach Analysis**: Interactive agent selector displaying cache state (`(cached)`), dynamic **Run prompt** / **Re-prompt** buttons, and database persistence in `activities.ai_responses`.
- **5-Column Analytical Breakdown Cards**: Modular cards for Coggan Power Zones, Peak Mean Maximal Power (MMP), Heart Rate Zones, Major Climbs, and Stored Historical Weather.
- **WYSIWYG Appearance & Sizing**: Presets (**M 1280px**, **L 1440px**, **XL 1600px**, **XXL 1920px**), aspect ratio locks (**Auto Fit**, **16:9**, **4:3**), generic font scale slider (-30% to +80%), custom background photo upload (PNG/JPG/WEBP/HEIC), tint color, and isolated map tone opacity.
- **Vector PDF & PNG Export**: Headless Chromium rendering via Playwright with Kinetiqo brand watermarking (`kinetiqo-logo.svg`).

---

## 2. Technical Details & Architecture

- **Server-Side Analytics Engine**: `build_activity_analytics()` computes power zones (against athlete FTP), HR zones, climb segmentation, MMP intervals, and physiological ratios directly from stored `streams` windows.
- **LTTB Stream Downsampling**: `/api/activity/<id>/streams` preserves peak surges cleanly while keeping client chart payloads fast.
- **Tone Opacity Isolation**: Background/map tint opacity applies solely to tint layers without muting GPS route polylines or metric card legibility.
- **AI Routing Compliance**: Uses the active AI data source/provider configured in Settings & Sync Options via `chat.agent_runner`.

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Analytics Aggregator | `src/kinetiqo/analytics/activity_summary.py` | `build_activity_analytics()` |
| Zones & MMP Helpers | `src/kinetiqo/analytics/zones.py`, `src/kinetiqo/analytics/power.py` | Coggan/HR zone classifiers and MMP curves |
| Playwright Renderer | `src/kinetiqo/web/renderers/activity_renderer.py` | Server-side PNG/PDF export pipeline |
| Frontend Template | `src/kinetiqo/web/templates/activity_detail.html` | Chart.js streams, Leaflet map, AI Coach UI, `localStorage` state |
| Backend Routes | `src/kinetiqo/web/app.py` | `/activity/<id>` and `/api/activity/...` handlers |

---

## 4. Web UI, Routes, CLI & Configuration

### Web Routes & API Endpoints
| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/activity/<activity_id>` | GET | Render main Activity Detail Infographic page |
| `/api/activity/<activity_id>/streams` | GET | Downsampled 1 Hz telemetry stream points and GPS bounds |
| `/api/activity/<activity_id>/ai-analyze` | POST | Execute configured AI agent prompt and save response |
| `/api/activity/photo/<activity_id>` | GET | Serve cached custom background photo |
| `/api/activity/upload/<activity_id>` | POST | Upload custom background image (PNG, JPG, WEBP, HEIC/HEIF) |
| `/api/activity/clear-image/<activity_id>` | POST | Delete custom background photo |
| `/api/activity/export/<activity_id>` | POST | Playwright-rendered PNG or vector PDF download |

### `localStorage` Persistence Keys
| Key | Default | Description |
|---|---|---|
| `activityDetailBoxCollapsed` | `{}` | Sidebar panel collapse states |
| `actDetail_km_cols` | `4` | Key Metrics grid column count (1–6) |
| `actDetail_km_<metric>` | `true` | Visibility per Key Metric tile |
| `actDetail_chart_x_mode` | `"distance"` | Chart X-axis (`distance` or `time`) |
| `actDetail_stream_<channel>` | `true` | Stream channel toggles (`elev`, `hr`, `watts`, `cadence`, `speed`) |
| `actDetail_font_scale` | `0` | Canvas typography scale modifier (-30% to +80%) |

### Environment Variables
| Variable | Type | Default | Description |
|---|---|---|---|
| `ATHLETE_FTP` | Float | `250.0` | Athlete FTP (W) fallback used for Coggan power zones (overridden by DB profile) |
| `ATHLETE_WEIGHT` | Float | `0.0` | Body weight in kg for W/kg metrics (overridden by DB profile) |
| `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH` | String | `""` | Explicit Chromium path for server-side PNG/PDF export |

---

## 5. Known Issues, Limitations & Operational Notes

- **Stream-Dependent Cards**: Telemetry chart, MMP card, and climb analysis require stored 1 Hz stream rows (`streams` table); activities lacking power/HR streams omit those respective cards cleanly.
- **Chromium Requirement**: High-resolution PNG/PDF export requires Playwright Chromium installed (`playwright install chromium` or Docker image runtime).

---

## 6. Visual Artifacts & Related Docs

- Deep Concept Specification: [docs/concepts/activity-detail.md](concepts/activity-detail.md)
- Related Guides: [docs/activities.md](activities.md), [docs/AI.md](AI.md), [docs/weather.md](weather.md), [docs/power.md](power.md)
