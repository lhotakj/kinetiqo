# Interactive Leaflet Maps & Multi-Provider Basemaps

> **Document Path**: `docs/maps.md`  
> **Code Scope**: `src/kinetiqo/gps_simplify.py`, `src/kinetiqo/web/templates/map.html`, `src/kinetiqo/web/app.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Canvas-accelerated Leaflet mapping across 16 basemaps (7 providers) featuring Ramer-Douglas-Peucker GPS simplification, a local OSM tile proxy, multi-activity overlays, and PNG export.

---

## 1. Functional Overview

- **16 Basemaps Across 7 Providers**: Switch cleanly between OpenStreetMap (Standard, CyclOSM, HOT), Mapy.cz (Outdoor, Standard, Winter), CARTO (Positron, Dark Matter), Esri World Imagery, MapTiler, and Thunderforest.
- **Canvas Renderer & Multi-Activity Overlays**: Renders high-density GPS streams via HTML5 Canvas (`Leaflet` 1.9.4) supporting multi-workout selection directly from `/activities`.
- **Server-Side OSM Tile Proxy (`/tiles/osm/<z>/<x>/<y>.png`)**: Caches OpenStreetMap tiles on disk to reduce upstream requests and obey OSM usage policies.
- **Isolated Tone Opacity & Styling**: Color picker, stroke weight (`1–10px`), polyline opacity (`0–100%`), background tone opacity (`0–100%` isolated strictly to the background tint layer), and high-resolution PNG viewport export.

---

## 2. Technical Details & Architecture

### 2.1 Supported Basemap Providers
| Provider | Layers | API Key Env Var |
|---|---|---|
| **OpenStreetMap** | Standard, CyclOSM, Humanitarian (HOT) | None (proxied via `/tiles/osm/...`) |
| **Mapy.cz** | Outdoor / Tourist, Standard, Winter | `MAPY_API_KEY` (if customized/hosted) |
| **CARTO** | Positron, Dark Matter | `CARTO_API_KEY` (optional) |
| **Esri** | World Imagery | None |
| **MapTiler** | Outdoor, Streets, Topo, Satellite | `MAPTILER_API_KEY` |
| **Thunderforest** | OpenCycleMap, Outdoors, Landscape | `THUNDERFOREST_API_KEY` |
| **Geoapify** | Custom provider tiles | `GEOAPIFY_API_KEY` |

### 2.2 GPS Simplification (`gps_simplify.py`)
- Ramer-Douglas-Peucker coordinate decimation controlled by `GPS_SIMPLIFICATION` (`0–10`, default `0`, profile-overridable):
  - `0`: Raw 1 Hz points (100% resolution).
  - `1–2`: Discards collinear points within ~0.5–1.0m (~3× compression).
  - `3`: Balanced road/trail simplification (~10–15× payload reduction).
  - `4–10`: Aggressive overview compression (~20–40× reduction).

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Track Simplification | `src/kinetiqo/gps_simplify.py` | Ramer-Douglas-Peucker geometry reducer |
| Map Template | `src/kinetiqo/web/templates/map.html` | Leaflet Canvas layer, polyline controls, PNG exporter |
| Tile Proxy & Data API | `src/kinetiqo/web/app.py` | `/map`, `/api/map/data`, `/tiles/osm/<z>/<x>/<y>.png` |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/map` | GET | Render full-screen interactive Leaflet Canvas map |
| `/api/map/data` | POST | Return simplified GPS coordinate streams and bounds for selected IDs |
| `/tiles/osm/<z>/<x>/<y>.png` | GET | Local server proxy & tile cache for OpenStreetMap |

---

## 5. Known Issues, Limitations & Operational Notes

- **GPS Privacy**: Raw/simplified route coordinates are never serialized into weather documents or AI logs.
- **API-Keyed Basemaps**: MapTiler, Thunderforest, and Geoapify layers require setting their corresponding environment variables (`MAPTILER_API_KEY`, `THUNDERFOREST_API_KEY`, `GEOAPIFY_API_KEY`).

---

## 6. Visual Artifacts & Related Docs

- Interactive Canvas Maps: `docs/map-dark.webp`
- Route Polyline Styling & Multi-Stage Maps: `docs/map2.webp`
- Related Guides: [docs/activities.md](activities.md), [docs/poster.md](poster.md), [docs/activity-detail.md](activity-detail.md)
