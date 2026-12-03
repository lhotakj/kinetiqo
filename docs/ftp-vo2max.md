# FTP & VO₂max Estimation

> **Document Path**: `docs/ftp-vo2max.md`  
> **Code Scope**: `src/kinetiqo/analytics/power.py`, `src/kinetiqo/web/vo2max.py`, `src/kinetiqo/web/templates/ftp.html`, `src/kinetiqo/web/templates/vo2max.html`, `src/kinetiqo/web/app.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Automated 95% 20-minute FTP estimation history and Townsend / Coggan VO₂max aerobic fitness classification tracking.

---

## 1. Functional Overview

- **Estimated FTP History (`/ftp`)**: Evaluates rolling 20-minute Maximal Mean Power ($\text{MMP}_{20\text{min}}$) on every power-equipped ride and charts seasonal threshold progression.
- **VO₂max Trend & Classification (`/vo2max`)**: Models $\text{VO}_2\max$ ($\text{ml/kg/min}$) from 5-minute Maximal Aerobic Power ($\text{MAP}_{5\text{min}}$) or active FTP using athlete body weight, overlaid with clinical classification bands.
- **Configured Profile Validation**: Athlete FTP ($0 < \text{FTP} \le 1000\text{ W}$) and body weight ($\text{kg}$) drive Coggan zones, Normalized Power `% FTP`, and relative power ($\text{W/kg}$).

---

## 2. Technical Details & Architecture

### Physiological Formulas
- **Coggan 20-Min FTP Estimate**:
  $$\text{Estimated FTP} = 0.95 \times \text{MMP}_{20\text{min}}$$
- **Townsend / Storer-Davis 5-Min MAP $\text{VO}_2\max$**:
  $$\text{VO}_2\max = \frac{10.8 \times \text{MAP}_{5\text{min}} (\text{W})}{\text{Weight} (\text{kg})} + 7.0$$
- **Coggan FTP Ratio $\text{VO}_2\max$**:
  $$\text{VO}_2\max = \frac{10.8 \times (\text{FTP} / 0.80)}{\text{Weight} (\text{kg})} + 7.0$$

### Aerobic Fitness Classification Bands
| Classification Band | Men ($\text{ml/kg/min}$) | Women ($\text{ml/kg/min}$) | Cycling Category |
|---|---|---|---|
| **World-Class** | $> 75.0$ | $> 65.0$ | Professional / UCI WorldTour |
| **Superior** | $65.0 - 75.0$ | $55.0 - 65.0$ | Cat 1 / Elite Amateur |
| **Excellent** | $55.0 - 65.0$ | $45.0 - 55.0$ | Cat 2–3 / Competitive |
| **Good** | $45.0 - 55.0$ | $35.0 - 45.0$ | Cat 4–5 / Enthusiast |
| **Fair / Moderate** | $35.0 - 45.0$ | $28.0 - 35.0$ | Recreational / Active |
| **Untrained** | $< 35.0$ | $< 28.0$ | Sedentary Baseline |

---

## 3. Implementation Details & Code Map

| Component | Path | Purpose |
|---|---|---|
| Power Curve & FTP Queries | `src/kinetiqo/analytics/power.py`, `src/kinetiqo/db/` | Windowed best 20-min / 5-min power queries across PostgreSQL, MySQL, Firebird |
| VO₂max Estimator | `src/kinetiqo/web/vo2max.py` | 5-min MAP, FTP fallback, weight normalization, and decay curves |
| Templates | `src/kinetiqo/web/templates/ftp.html`, `vo2max.html` | Interactive Chart.js dashboards |
| API Handlers & Validation | `src/kinetiqo/web/app.py` | `/ftp`, `/vo2max`, `/api/ftp_history`, `/api/vo2max_history`, `/api/profile` |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/ftp` | GET | Render FTP historical trend dashboard |
| `/vo2max` | GET | Render VO₂max trend dashboard with fitness bands |
| `/api/ftp_history` | GET | JSON time-series of 20-min best efforts and 95% FTP estimates |
| `/api/vo2max_history` | GET | JSON time-series of MAP and FTP-based VO₂max estimates |
| `/api/profile` | GET, POST | Read/update validated athlete FTP ($0 < \text{FTP} \le 1000\text{ W}$) and weight |

---

## 5. Known Issues, Limitations & Operational Notes

- **Weight Requirement for VO₂max**: Meaningful $\text{VO}_2\max$ estimation requires a positive athlete weight (`ATHLETE_WEIGHT` or saved profile weight $> 0\text{ kg}$).
- **MCP Tooling**: `kinetiqo_get_ftp_history` and `kinetiqo_get_vo2max_trend` expose these time series directly to AI assistants.

---

## 6. Visual Artifacts & Related Docs

- FTP Estimation History: `docs/ftp.webp`
- VO₂max Trends & Classification: `docs/vo2.webp`
- Related Guides: [docs/power.md](power.md), [docs/fitness.md](fitness.md), [docs/MCP.md](MCP.md)
