# Fitness & Freshness (CTL / ATL / TSB)

> **Document Path**: `docs/fitness.md`  
> **Code Scope**: `src/kinetiqo/analytics/fitness.py`, `src/kinetiqo/web/fitness.py`, `src/kinetiqo/web/templates/fitness.html`, `src/kinetiqo/web/app.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Models long-term fitness (CTL), short-term fatigue (ATL), and race readiness (TSB) using Banister Impulse-Response equations over pandas time series.

---

## 1. Functional Overview

- **Banister Impulse-Response Engine**: Tracks daily training load across seasons using Strava Suffer Scores (Relative Effort) or HR/power-derived impulse.
- **Chronic Training Load (CTL / Fitness)**: 42-day exponentially weighted moving average tracking long-term aerobic conditioning.
- **Acute Training Load (ATL / Fatigue)**: 7-day exponentially weighted moving average capturing short-term fatigue.
- **Training Stress Balance (TSB / Form)**: Daily freshness balance ($\text{CTL} - \text{ATL}$) with color-coded form zones.
- **Interactive Chart.js Dashboard & AI Tooling**: Zoomable timeline at `/fitness` plus `kinetiqo_get_fitness_and_freshness` MCP tool exposure.

---

## 2. Technical Details & Architecture

### Mathematical Equations
$$\text{CTL}_t = \text{CTL}_{t-1} + (\text{Load}_t - \text{CTL}_{t-1}) \times \left(1 - e^{-1 / \tau_{\text{CTL}}}\right), \quad \tau_{\text{CTL}} = 42 \text{ days}$$

$$\text{ATL}_t = \text{ATL}_{t-1} + (\text{Load}_t - \text{ATL}_{t-1}) \times \left(1 - e^{-1 / \tau_{\text{ATL}}}\right), \quad \tau_{\text{ATL}} = 7 \text{ days}$$

$$\text{TSB}_t = \text{CTL}_t - \text{ATL}_t$$

### Form Zones
| Form (TSB) Range | Zone State | Coaching Interpretation |
|---|---|---|
| **$> +25$** | Transition / Detraining | Extended rest or illness; high freshness, decaying base fitness |
| **$+5$ to $+25$** | Peak Race Form | Optimal performance taper window |
| **$-10$ to $+5$** | Maintenance / Neutral | Steady training load and balanced fatigue |
| **$-30$ to $-10$** | Productive Overreaching | High training stimulus building aerobic capacity |
| **$< -30$** | Excessive Fatigue | High overtraining/injury risk; recovery advised |

---

## 3. Implementation Details & Code Map

| Component | Path | Purpose |
|---|---|---|
| Core CTL/ATL/TSB Engine | `src/kinetiqo/analytics/fitness.py` | Pandas daily resampling and Banister EWMA computation |
| Web Integration Helper | `src/kinetiqo/web/fitness.py` | Formats series & date ranges for Chart.js |
| Frontend Template | `src/kinetiqo/web/templates/fitness.html` | Multi-axis Chart.js visualization |
| Route & API | `src/kinetiqo/web/app.py` | `/fitness`, `/api/fitness_data` |
| MCP Tool | `src/kinetiqo/mcp/tools/physiology.py` | `kinetiqo_get_fitness_and_freshness` |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/fitness` | GET | Render interactive Fitness & Freshness Chart.js dashboard |
| `/api/fitness_data` | GET | Fetch daily CTL, ATL, TSB series with date/sport filters |

---

## 5. Known Issues, Limitations & Operational Notes

- **Training Load Input**: Requires activities with recorded Suffer Score or HR/power effort values; days without qualifying activities contribute `0` impulse while exponentially decaying CTL/ATL.

---

## 6. Visual Artifacts & Related Docs

- Fitness & Freshness Timeline: `docs/chart-dark.webp`
- Fitness Overview Widget: `docs/fitness.webp`
- Related Guides: [docs/power.md](power.md), [docs/ftp-vo2max.md](ftp-vo2max.md), [docs/MCP.md](MCP.md)
