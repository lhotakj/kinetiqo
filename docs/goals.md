# Activity Goals & Target Tracking

> **Document Path**: `docs/goals.md`  
> **Code Scope**: `src/kinetiqo/web/app.py`, `src/kinetiqo/web/templates/profile.html`, `src/kinetiqo/db/repository.py`, `src/kinetiqo/db/schema.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Multi-period, sport-segmented distance and cumulative elevation goal tracking with calendar pacing feedback and MCP integration.

---

## 1. Functional Overview

- **Weekly, Monthly & Yearly Targets**: Independent goals across weekly (Mon–Sun), monthly (calendar month), and yearly (Jan 1–Dec 31) windows.
- **Sport-Specific Segmentation**: Configure separate targets per activity group/sport (`Ride`, `Run`, `Walk`/`Hike`, `Swim`, winter sports).
- **Dual Metrics & Live Pacing**: Tracks both cumulative distance (km) and vertical elevation gain (m), showing percent complete, remaining budget, and ahead/behind calendar pace.

---

## 2. Technical Details & Architecture

- Stored in `activity_goals` / `goals` tables across PostgreSQL, MySQL, and Firebird (`profile_id`, `name`, `period`, `activity_types`, `distance_km`, `elevation_m`).
- Supports calendar-elapsed pacing calculations for both the Profile dashboard (`/profile`) and `UPDATE_STRAVA_*` milestone placeholders (see [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md)).

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Goal Repository Methods | `src/kinetiqo/db/repository.py`, `postgresql.py`, `mysql.py`, `firebird.py` | `get_activity_goals()`, `add_activity_goal()`, `update_activity_goal()`, `delete_activity_goal()`, `get_activities_goals_data()` |
| Profile Goals UI | `src/kinetiqo/web/templates/profile.html` | Goal creation/edit controls and progress bars |
| Web API | `src/kinetiqo/web/app.py` | `/profile`, `/api/goals` |
| MCP Tools | `src/kinetiqo/mcp/tools/` | `kinetiqo_get_training_goals`, `kinetiqo_update_training_goals` (`KINETIQO_MCP_ALLOW_PROFILE_WRITE=1`) |

---

## 4. Web UI, Routes, CLI & Configuration

| URL Route / Endpoint | Method | Purpose |
|---|---|---|
| `/profile` | GET | View and edit athlete profile, FTP, and training goals |
| `/api/goals` | GET, POST, PUT | Fetch or create/update sport-specific weekly/monthly/yearly targets |

---

## 5. Known Issues, Limitations & Operational Notes

- **Write Gating in MCP**: `kinetiqo_update_training_goals` is disabled unless `KINETIQO_MCP_ALLOW_PROFILE_WRITE=1` is set on the MCP server.

---

## 6. Visual Artifacts & Related Docs

- Athlete Profile & Target Goals: `docs/settings.webp`
- Related Guides: [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md), [docs/MCP.md](MCP.md), [docs/DATABASE.md](DATABASE.md)
