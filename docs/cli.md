# Command-Line Interface (CLI) Reference

> **Document Path**: `docs/cli.md`  
> **Code Scope**: `src/kinetiqo.py`, `src/kinetiqo/cli.py`  
> **Concepts Source**: None — implemented directly  
> **Summary**: Click-powered CLI managing the Flask dashboard, single/multi-provider syncs, DB schema migrations, cron scheduler, MCP server, benchmarks, diagnostics, and trophy/weather backfills.

---

## 1. Functional Overview

- **Unified Entrypoint (`src/kinetiqo.py`)**: Exposes global `--log-level` and `--database` flags alongside subcommands for web serving, synchronization, schema management, AI MCP serving, and operational maintenance.
- **Global Options**:
  - `--log-level, -l [DEBUG|INFO|WARNING|ERROR|CRITICAL]` (env: `LOG_LEVEL`, default `INFO`): Configure terminal verbosity.
  - `--database, -d, --database-type [postgresql|mysql|firebird]`: Override `DATABASE_TYPE` per invocation.

---

## 2. Technical Details & Architecture

- Implemented in `src/kinetiqo/cli.py` using Click 8.5.0 command groups.
- Every database-touching command passes through `_prepare_db()`, enforcing schema detection, pre-migration backup safety checks (unless `--skip-backup` / `--skip-backup-check` is passed), and versioned migrations before execution.
- `kinetiqo sync` supports both unified Strava + Garmin orchestration (`--source all --direction all`) and isolated provider/direction runs (`--source garmin --direction kinetiqo-to-garmin --dry-run`).

---

## 3. Implementation Details & Code Map

| Command / Helper | Path | Purpose |
|---|---|---|
| Click Entrypoint & Commands | `src/kinetiqo/cli.py` | `cli`, `_prepare_db`, `web`, `sync`, `migrate`, `scheduler`, `flightcheck`, `benchmark`, `scan-trophies`, `backfill-weather`, `mcp`, `version` |
| Executable Wrapper | `src/kinetiqo.py` | Bootstraps package path and invokes `cli()` |

---

## 4. Web UI, Routes, CLI & Configuration

### Complete Subcommand Reference

| Command | Key Options | Purpose |
|---|---|---|
| `version` | — | Print Kinetiqo version, build info, and Python runtime |
| `web` | `--port` (`4444`), `--host` (`0.0.0.0`), `--skip-backup`, `--skip-backup-check`, `-d` | Start async Flask dashboard |
| `sync` | `--full-sync/-f`, `--fast-sync/-q`, `--period/-p`, `--source [all|garmin|strava]`, `--direction [all|garmin-to-kinetiqo|strava-to-kinetiqo|kinetiqo-to-garmin]`, `--dry-run`, `--enable-strava-cache`, `--cache-ttl` (`60`), `--clear-cache`, `--update-strava-description/-U`, `--retrigger-ai-agents`, `--weather-data/--no-weather-data`, `--resync-weather`, `-d` | Synchronize Garmin/Strava activities, streams, weather, AI agents, and descriptions (omitted flags honor saved Sync Options; Web UI step levers are Web-only) |
| `migrate` | `--skip-backup`, `--skip-backup-check`, `-d` | Run pre-migration backup checks and schema migrations (`v001`–`v004`) |
| `scheduler` | `--once`, `--tick-seconds` (`30.0`), `-d` | Run DB-locked in-app cron scheduler |
| `flightcheck` | `-d` | Validate DB connection, schema, Strava OAuth health, and Playwright Chromium |
| `benchmark` | `--scope/-s` (`365`), `-d` | Benchmark repository query and aggregation throughput |
| `scan-trophies` | `--limit/-l` (`50`), `-d` | Backfill top-10 segment trophies from Strava activity details |
| `backfill-weather` | `--batch-size/-b` (`500`), `-d` | Populate scalar activity weather columns from cached raw weather JSON |
| `mcp` | `--transport/-t [stdio|sse|streamable-http]`, `--host/-h` (`0.0.0.0`), `--port/-p` (`8000`), `-d` | Start FastMCP Server |

### Examples
```bash
# Start web UI with verbose logging
python src/kinetiqo.py --log-level DEBUG web --port 5000

# Preview outbound Garmin FIT uploads without writing
python src/kinetiqo.py sync --source garmin --direction kinetiqo-to-garmin --dry-run

# Fast sync retriggering AI agents and forcing weather resync
python src/kinetiqo.py sync --fast-sync --retrigger-ai-agents --resync-weather

# Evaluate one scheduler tick and exit
python src/kinetiqo.py scheduler --once

# Launch FastMCP over SSE
python src/kinetiqo.py mcp --transport sse --port 8000
```

---

## 5. Known Issues, Limitations & Operational Notes

- **Flag Position for `--log-level`**: `--log-level` is a top-level `cli` group option and must appear **before** the subcommand (`python src/kinetiqo.py --log-level DEBUG web`), while `--database / -d` is available on every DB subcommand.
- **Container Backup Safety**: When running `web` or `migrate` against legacy databases without a backup volume, pass `--skip-backup-check` only after verifying an external database dump.

---

## 6. Visual Artifacts & Related Docs

- Deployment & Environment Guide: [docs/usage.md](usage.md)
- Synchronization Guides: [docs/sync.md](sync.md), [docs/sync-garmin.md](sync-garmin.md), [docs/sync-strava.md](sync-strava.md)
- MCP Reference: [docs/MCP.md](MCP.md)
