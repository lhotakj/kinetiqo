# WYSIWYG Activity Poster Generator

> **Document Path**: `docs/poster.md`  
> **Code Scope**: `src/kinetiqo/web/poster_filters.py`, `src/kinetiqo/web/renderers/poster_renderer.py`, `src/kinetiqo/web/templates/poster.html`, `src/kinetiqo/web/app.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Live WYSIWYG workout poster builder supporting 4:3/16:9/1:1 aspect ratios, photo color-grading filters or interactive Leaflet map backgrounds, elevation profiles, and Playwright PNG exports.

---

## 1. Functional Overview

- **Live WYSIWYG Canvas**: Preview exact fonts, spacing, alignment, metric card visibility, and custom dimensions (`800px`–`2048px`) across `4:3`, `16:9`, and `1:1` aspect ratios.
- **Dual Background Modes**:
  - **Photo Mode**: Import workout photos cached from Strava or upload local PNG/JPG/WEBP/HEIC images, tuned with built-in **Color** (Vibrance, Saturation, Temperature, Tint, Hue), **Light** (Exposure, Contrast, Highlights, Shadows, Whites, Blacks), and **Details** (Sharpness, Vignette) adjustments plus one-click Clear/Reset.
  - **Interactive Leaflet Map Mode**: Pan/zoom across 16 basemaps (7 providers) with customizable route line color, stroke weight (`1–10px`), line opacity, and isolated background Tone Opacity.
- **Toggleable & Collapsible Element Panels**: Header-checkbox + chevron sections let you enable/disable Activity Name, Stats, Elevation Profile, Date/Metrics, and reposition widgets on the canvas.
- **Pixel-Perfect PNG Export**: Server-side Playwright rendering guarantees faithful font loading, CSS filter parity, and zero client-canvas scaling blur.

---

## 2. Technical Details & Architecture

- **Tone Opacity Isolation**: Background tint/opacity adjustments target solely the background overlay layer so GPS polylines, text overlays, and elevation SVG profiles remain crisp.
- **Server-Side Rendering**: `poster_renderer.py` serializes poster configuration, photo filter transforms (`poster_filters.py`), and Leaflet map state to headless Chromium.
- **Form Control Accessibility**: Every sidebar header enable/disable checkbox (`.box-visible-checkbox`) pairs explicitly with `<label for="boxVisible_*">` and `aria-label`.

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Filter Pipeline | `src/kinetiqo/web/poster_filters.py` | Photo color/light/sharpen filter transforms |
| Playwright Renderer | `src/kinetiqo/web/renderers/poster_renderer.py` | Headless Chromium PNG poster exporter |
| Frontend WYSIWYG Builder | `src/kinetiqo/web/templates/poster.html` | Live canvas, map mode, photo filter UI, `localStorage` persistence |
| Routes & Assets API | `src/kinetiqo/web/app.py` | `/poster/<id>`, `/api/poster/*` |
| MCP Tool | `src/kinetiqo/mcp/tools/generator.py` | `kinetiqo_generate_activity_poster` |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/poster/<activity_id>` | GET | Render interactive WYSIWYG poster builder |
| `/api/poster/photo/<activity_id>` | GET, POST | Retrieve cached photo or fetch primary photo from Strava API |
| `/api/poster/upload/<activity_id>` | POST | Upload custom background image (PNG, JPG, WEBP, HEIC) |
| `/api/poster/elevation/<activity_id>` | GET | Fetch smoothed elevation stream for SVG profile chart |
| `/api/poster/export/<activity_id>` | POST | Render and download high-resolution PNG via Playwright |

### `localStorage` State Keys
`poster_ratio`, `poster_size`, `poster_font`, `poster_mode`, `poster_map_settings`, `poster_photo_filters`, `poster_visible_elements`.

---

## 5. Known Issues, Limitations & Operational Notes

- **Strava Photo Fetch**: Fetching a workout's remote primary photo (`POST /api/poster/photo/<id>`) only applies to Strava-linked activities with uploaded Strava media.
- **Chromium Dependency**: Playwright Chromium is required for `/api/poster/export/<id>` PNG downloads.

---

## 6. Visual Artifacts & Related Docs

- Poster Generator Showcase: `docs/poster-example.webp`
- Poster Leaflet Map Mode: `docs/poster-map.webp`
- Related Guides: [docs/activities.md](activities.md), [docs/maps.md](maps.md), [docs/activity-detail.md](activity-detail.md)
