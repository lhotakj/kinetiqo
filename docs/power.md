# Power Skills Analysis & Mean Maximal Power (MMP)

> **Document Path**: `docs/power.md`  
> **Code Scope**: `src/kinetiqo/analytics/power.py`, `src/kinetiqo/workout_summary.py`, `src/kinetiqo/web/templates/powerskills.html`, `src/kinetiqo/web/app.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Evaluates physiological power energy systems across 5s–1h benchmark durations via interactive Spider/Radar charts, sliding-window MMP curves, Normalized Power (NP), and W/kg scaling.

---

## 1. Functional Overview

- **Interactive Spider / Radar Chart (`/powerskills`)**: Compares peak sustained power across 7 physiological durations (`5s`, `30s`, `1m`, `5m`, `10m`, `20m`, `1h`).
- **Absolute Watts & Relative W/kg Toggle**: Scales power metrics directly against stored athlete body weight.
- **Single-Ride vs. All-Time / Season Overlay**: Compare individual activities selected from `/activities` against seasonal or career power bests.
- **Continuous MMP & Workout Structure**: Computes sliding-window Mean Maximal Power (`compute_best_average_power()`), Normalized Power (NP), Intensity Factor (IF), TSS, Coggan zones, and sprint surge peak detection ($\ge 1000\text{ W}$).

---

## 2. Technical Details & Architecture

### Benchmark Durations & Energy Systems
| Duration | Energy System | Athletic Role |
|---|---|---|
| **5s** | Neuromuscular (ATP-PCr) | Peak sprint & acceleration |
| **30s** | Anaerobic Capacity | Steep hill kicks & breakaways |
| **1m** | Anaerobic / Aerobic Crossover | High-intensity bridging efforts |
| **5m** | Maximal Aerobic Power ($\text{VO}_2\max$) | Hard climb attacks & MAP testing |
| **10m** | Supra-Threshold / Lactate Tolerance | Sustained tempo / long climbs |
| **20m** | Threshold Benchmark | Used for $0.95 \times \text{P}_{20}$ FTP estimation |
| **1h** | Functional Aerobic Endurance | Steady-state critical power |

### Mathematical Equations
- **Mean Maximal Power ($\text{MMP}$)**:
  $$\text{MMP}(d) = \max_{k=1}^{N - d + 1} \left( \frac{1}{d} \sum_{i=k}^{k + d - 1} p_i \right)$$
- **Normalized Power ($\text{NP}$)**:
  $$\text{NP} = \left( \frac{1}{M} \sum_{i=30}^{N} (\bar{P}_{30, i})^4 \right)^{1/4}$$
- **Backend Execution Strategy**: PostgreSQL executes $O(N)$ SQL window functions directly in-engine, whereas MySQL and Firebird run Python's $O(N)$ sliding-window helper (`compute_best_average_power()`).

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Analytics & Workout Summary | `src/kinetiqo/analytics/power.py`, `src/kinetiqo/workout_summary.py` | MMP curve calculator, NP/IF/TSS, sustained intervals |
| DB Sliding Window Helper | `src/kinetiqo/db/repository.py`, `postgresql.py`, `mysql.py`, `firebird.py` | `compute_best_average_power()`, `get_power_skills()` |
| Frontend Dashboard | `src/kinetiqo/web/templates/powerskills.html` | Chart.js radar/spider chart & W/kg controls |
| MCP Tools | `src/kinetiqo/mcp/tools/physiology.py` | `kinetiqo_calculate_power_curve`, `kinetiqo_get_power_skills`, `kinetiqo_get_personal_records`, `kinetiqo_get_weekly_training_profile`, `kinetiqo_analyze_workout_structure` |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/powerskills` | GET | Render the Power Skills radar chart dashboard |
| `/api/activities` | GET | Provide per-activity best efforts and power summaries |

---

## 5. Known Issues, Limitations & Operational Notes

- **Sensor Data Requirement**: Requires 1 Hz `watts` stream coverage; rides without power meters are excluded from power curve peaks.

---

## 6. Visual Artifacts & Related Docs

- Power Skills Spider Chart: `docs/power-dark.webp`
- Related Guides: [docs/ftp-vo2max.md](ftp-vo2max.md), [docs/fitness.md](fitness.md), [docs/activity-detail.md](activity-detail.md), [docs/MCP.md](MCP.md)
