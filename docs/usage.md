# Kinetiqo Usage & Deployment Guide

> **Document Path**: `docs/usage.md`  
> **Code Scope**: `src/kinetiqo/config.py`, `src/kinetiqo/cli.py`, `Dockerfile*`, `docker-compose.yml`, `.env.example`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Complete installation, Docker/Docker Compose, native Python, reverse-proxy hardening, and environment variable reference for operating Kinetiqo in development and production.

---

## 1. Functional Overview

- **Flexible Deployment Models**: Run natively with Python 3.14+, via standalone `kinetiqo/web:latest`, or with integrated FastMCP SSE via `kinetiqo/web-mcp:latest`.
- **Database Freedom**: Connect to PostgreSQL (recommended, 12+), MySQL (8.0+) / MariaDB (10+), or embedded Firebird (3.0–5.0).
- **Multi-Provider Ready Out of the Box**: Strava API credentials are optional for Garmin-only deployments; Garmin Connect SSO/MFA and Personal API tokens are managed directly in `/sync-options`.
- **Production Hardened**: Enforces `SECRET_KEY` persistence, CSRF protection, `HttpOnly`/`SameSite=Lax` cookies, non-buffered SSE reverse-proxy presets (Nginx/Caddy), and automatic pre-migration backups.

---

## 2. Technical Details & Architecture

### 2.1 Prerequisites
- **Relational Database**: PostgreSQL 12+ (recommended), MySQL 8.0+ / MariaDB 10+, or Firebird 3.0–5.0.
- **Fitness Accounts**: Garmin Connect / Personal API credentials (via `/sync-options`) and/or a Strava API Developer application ([strava.com/settings/api](https://www.strava.com/settings/api)).
- **Runtime**: Docker 24+ / Compose v2+ OR Python 3.14+ with Chromium for Playwright infographic/poster exports.

### 2.2 Docker Run (Standalone & Web+MCP)
```bash
# Standalone Web + Scheduler (port 4444)
docker run -d \
  --name kinetiqo -p 4444:4444 --restart unless-stopped \
  -e SECRET_KEY="replace_with_random_hex" \
  -e WEB_PASSWORD="your_secure_password" \
  -e DATABASE_TYPE="postgresql" \
  -e POSTGRESQL_HOST="host.docker.internal" -e POSTGRESQL_PORT="5432" \
  -e POSTGRESQL_DATABASE="kinetiqo" -e POSTGRESQL_USER="kinetiqo" -e POSTGRESQL_PASSWORD="secret" \
  -e KINETIQO_PRODUCTION=1 \
  kinetiqo/web:latest

# Integrated Web (4444) + FastMCP SSE Server (8000/sse)
docker run -d \
  --name kinetiqo-mcp -p 4444:4444 -p 8000:8000 --restart unless-stopped \
  -e ENABLE_MCP=1 -e MCP_TRANSPORT="sse" -e MCP_HOST="0.0.0.0" -e MCP_PORT="8000" \
  -e SECRET_KEY="replace_with_random_hex" -e WEB_PASSWORD="your_secure_password" \
  -e DATABASE_TYPE="postgresql" \
  -e POSTGRESQL_HOST="host.docker.internal" -e POSTGRESQL_DATABASE="kinetiqo" \
  -e POSTGRESQL_USER="kinetiqo" -e POSTGRESQL_PASSWORD="secret" \
  -e KINETIQO_PRODUCTION=1 \
  kinetiqo/web-mcp:latest
```

### 2.3 Docker Compose (PostgreSQL & MySQL Presets)
```yaml
services:
  db:
    image: postgres:16-alpine
    container_name: kinetiqo-db
    restart: unless-stopped
    environment:
      POSTGRES_DB: kinetiqo
      POSTGRES_USER: kinetiqo
      POSTGRES_PASSWORD: ChangeThisDatabasePassword123!
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U kinetiqo -d kinetiqo"]
      interval: 10s
      timeout: 5s
      retries: 5

  web:
    image: kinetiqo/web:latest
    container_name: kinetiqo-web
    restart: unless-stopped
    depends_on:
      db:
        condition: service_healthy
    ports:
      - "4444:4444"
    env_file:
      - .env
    volumes:
      - app_data:/app/data

volumes:
  pgdata:
  app_data:
```

### 2.4 Native Python Setup
```bash
git clone https://github.com/lhotakj/kinetiqo.git && cd kinetiqo
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\Activate.ps1
pip install --upgrade pip && pip install -r requirements.txt
playwright install chromium-headless-shell
cp .env.example .env
python src/kinetiqo.py web
```

---

## 3. Implementation Details & Code Map

| Component | Path | Notes |
|---|---|---|
| Config & Runtime Paths | `src/kinetiqo/config.py` | `Config`, `is_running_in_docker()`, `get_local_data_root()`, `get_default_migration_backup_dir()`, `get_default_garmintokens_dir()` |
| CLI Launcher | `src/kinetiqo.py`, `src/kinetiqo/cli.py` | Click entrypoint |

---

## 4. Web UI, Routes, CLI & Configuration

### Complete Environment Variables Reference (`.env`)

#### 4.1 Strava API & Security
| Variable | Default | Description |
|---|---|---|
| `STRAVA_CLIENT_ID` | Unset | Optional Strava API Client ID |
| `STRAVA_CLIENT_SECRET` | Unset | Optional Strava API Client Secret |
| `STRAVA_REFRESH_TOKEN` | Unset | Initial Strava OAuth2 refresh token (`profile:read_all`, optional `activity:write`) |
| `SECRET_KEY` | Dev key | Persistent secret for sessions, CSRF, and fallback credential encryption |
| `GARMIN_CREDENTIALS_KEY` | `SECRET_KEY` | Dedicated AES-256-GCM key material for Garmin credentials/tokens |
| `WEB_LOGIN` | `admin` | Web dashboard username |
| `WEB_PASSWORD` | `""` | Web dashboard password (empty disables auth for trusted LAN use) |
| `KINETIQO_PRODUCTION` | `0` | Enforce production HTTPS cookie & security validation (`1`) |
| `PORT` | `4444` | Web HTTP port |
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`) |

#### 4.2 Database & Migration Safety
| Variable | Default | Description |
|---|---|---|
| `DATABASE_TYPE` (`DATABASE`) | `postgresql` | Engine selector: `postgresql`, `mysql`, or `firebird` |
| `POSTGRESQL_HOST` / `_PORT` / `_DATABASE` / `_USER` / `_PASSWORD` / `_SSL_MODE` | `localhost` / `5432` / `disable` | PostgreSQL connection parameters |
| `MYSQL_HOST` / `_PORT` / `_DATABASE` / `_USER` / `_PASSWORD` / `_SSL_MODE` | `localhost` / `3306` / `disable` | MySQL / MariaDB connection parameters |
| `FIREBIRD_HOST` / `_PORT` / `_DATABASE` / `_USER` / `_PASSWORD` | `localhost` / `3050` / `SYSDBA` | Firebird connection string and credentials |
| `KINETIQO_DATA_DIR` | `.cache` | Local writable directory for migration backups and `garmin_mcp_tokens` outside Docker |
| `KINETIQO_MIGRATION_BACKUP_DIR` | `/data/backups/migrations` or `.cache/backups/migrations` | Pre-migration `.tar.gz` archive storage path |
| `KINETIQO_SKIP_BACKUP` / `KINETIQO_SKIP_BACKUP_CHECK` | `0` | Skip backup archive or test-restore checks |

#### 4.3 Sync, Weather, Maps & Athlete Defaults
| Variable | Default | Description |
|---|---|---|
| `FAST_SYNC` / `FULL_SYNC` | `*/15 * * * *` / `0 3 * * *` | Default cron seeds for automated sync scheduling |
| `VISUAL_CROSSING_API_KEY` | `""` | Visual Crossing Timeline API key (1,000 free records/day, spatial cached) |
| `MAPTILER_API_KEY`, `THUNDERFOREST_API_KEY`, `GEOAPIFY_API_KEY`, `MAPY_API_KEY`, `CARTO_API_KEY` | `""` | Optional basemap provider API keys |
| `ATHLETE_WEIGHT` / `ATHLETE_FTP` / `ATHLETE_TIMEZONE` | `0.0` / `250` / `""` | Athlete telemetry and local timezone defaults |
| `GPS_SIMPLIFICATION` | `0` | Ramer-Douglas-Peucker level (`0` = raw, `1–10`) |
| `DATE_FORMAT` | `%b %d, %Y` | Global `strftime` date format |
| `UPDATE_STRAVA_*` / `UPDATE_STRAVA_PLACEMENT` / `WORKOUT_SUMMARY_PEAK_THRESHOLD_W` | `""` / `end` / `300.0` | Strava description templates (see [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md)) |

#### 4.4 MCP & AI Providers
| Variable | Default | Description |
|---|---|---|
| `ENABLE_MCP` / `MCP_TRANSPORT` / `MCP_HOST` / `MCP_PORT` | `0` / `stdio` / `0.0.0.0` / `8000` | Embedded FastMCP server configuration |
| `KINETIQO_MCP_ALLOW_SYNC` / `_PROFILE_WRITE` / `_STRAVA_WRITE` | `0` | Opt-in gates for mutating MCP tools |
| `GARMIN_MCP_URL` / `GARMINTOKENS` | `""` / ephemeral dir | External `taxuspt/garmin_mcp` sidecar bridge settings |
| `GEMINI_API_KEY`, `OPENROUTER_API_KEY` | `""` | Optional env seeds for AI Chat (all 10 providers configurable in `/settings`) |

### Reverse Proxy Presets
Disable proxy buffering for `/sync/start/*`, `/api/sync/stream/*`, `/chat`, and `/sse` (`proxy_buffering off;` and `proxy_read_timeout 600s;` in Nginx; `flush_interval -1` in Caddy).

---

## 5. Known Issues, Limitations & Operational Notes

- **SSE Streaming Through Proxies**: Reverse proxies buffering upstream responses block live sync logs and AI Chat token streaming until completion.
- **Persistent `SECRET_KEY`**: Changing `SECRET_KEY` without setting a stable `GARMIN_CREDENTIALS_KEY` invalidates stored AES-256-GCM credentials in the database.

---

## 6. Visual Artifacts & Related Docs

- CLI Commands & Flags: [docs/cli.md](cli.md)
- Sync Options & Providers: [docs/sync.md](sync.md), [docs/sync-garmin.md](sync-garmin.md), [docs/sync-strava.md](sync-strava.md)
- Database Tuning & Benchmarks: [docs/DATABASE.md](DATABASE.md)
