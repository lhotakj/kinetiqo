# Database Architecture, Performance Analysis & Recommendations

> **Document Path**: `docs/DATABASE.md`  
> **Code Scope**: `src/kinetiqo/db/repository.py`, `src/kinetiqo/db/postgresql.py`, `src/kinetiqo/db/mysql.py`, `src/kinetiqo/db/firebird.py`, `src/kinetiqo/db/schema.py`, `src/kinetiqo/db/search_builder.py`, `src/kinetiqo/db/migrations/`  
> **Concepts Source**: [docs/concepts/garmin-sync.md](concepts/garmin-sync.md)  
> **Summary**: Multi-engine raw-SQL Repository Layer supporting PostgreSQL, MySQL/MariaDB, and Firebird with Schema v4 identity isolation, pre-migration streaming backups, and covering-index optimizations.

---

## 1. Functional Overview

- **Three Supported Engines**: Runs seamlessly on **PostgreSQL (12+)**, **MySQL (8.0+) / MariaDB (10+)**, and **Firebird (3.0–5.0)** via a unified repository contract.
- **Zero-ORM Raw Parameterized SQL**: Eliminates ORM abstraction penalties and enforces backend-tuned queries (`%s` in PostgreSQL/MySQL, `?` + quoted identifiers in Firebird).
- **Schema v4 Identity & Multi-Provider Support**: Uses provider-independent surrogate PKs (`profile.id`, `activities.id`), nullable external ID columns (`garmin_activity_id`, `strava_activity_id`), `provider_accounts`, `provider_activity_associations`, `sync_match_review_queue`, and `sync_execution_lock`.
- **Automatic Safe Startup Migrations**: Performs schema detection, SHA-256-verified `.tar.gz` streaming backup archives (with isolated read transaction on PostgreSQL named cursors), test-restore verification, and transactional forward migrations (`v001`–`v004`).

---

## 2. Technical Details & Architecture

### 2.1 Repository Layer Hierarchy
```text
Kinetiqo App / Sync / MCP
           │
           ▼
DatabaseRepository (src/kinetiqo/db/repository.py)
   ├── PostgresqlRepository (psycopg2 C driver)
   ├── MysqlRepository      (mysql-connector-python)
   └── FirebirdRepository   (firebird-driver)
```

### 2.2 Empirical Benchmarks (629 Activities, 1.76M Stream Points, `scope=365`)
| Benchmark Operation | PostgreSQL 16 | MySQL 8.0 | Firebird 5.0 | Primary Performance Factor |
|---|---|---|---|---|
| **Fetch GPS Data (1.83M pts)** | **1,833.04 ms** | 3,846.18 ms | 24,460.89 ms | Native C wire driver vs. pure-Python deserialization |
| **Order by Name (`ASC`)** | **8.54 ms** | 9.69 ms | 37.92 ms | Binary `COLLATE "C"` & reverse index |
| **Order by Distance (`DESC`)** | 10.43 ms | **8.89 ms** | 36.99 ms | Reverse composite `(distance DESC, start_date DESC)` |
| **Order by Elevation (`DESC`)** | **6.93 ms** | 12.37 ms | 46.18 ms | Reverse composite `(total_elevation_gain DESC, start_date DESC)` |
| **Paged Grid Fetch (`LIMIT 50`)** | **1.75 ms** | 1.85 ms | 6.16 ms | B-Tree index scan with early termination |
| **Aggregate Metric Totals** | **0.89 ms** | 0.92 ms | 1.87 ms | Covering index `idx_activities_totals_date_cover` |
| **Fitness Suffer Scores** | **1.74 ms** | 2.94 ms | 19.64 ms | Tuple unpacking + partial index `idx_activities_fitness_trends` |
| **Activity Count Query** | **0.43 ms** | 0.86 ms | 2.23 ms | B-Tree index-only count (`idx_activities_start_date`) |

### 2.3 Key Query & Engine Optimizations
- **Reverse Composite Indexes**: `idx_activities_elev_start`, `idx_activities_dist_start`, `idx_activities_name_start` (`COLLATE "C"` on PG; `name(191)` on MySQL; single-column `idx_activities_name` on Firebird), `idx_activities_speed_start`, `idx_activities_time_start` prevent filesorts under date range filters.
- **Covering Indexes**: `idx_streams_activity_lat_lng` (partial `INCLUDE (lat, lng)`) and `idx_activities_totals_date_cover` achieve Index-Only Scans (`Heap Fetches: 0`).
- **Tuple Unpacking**: Direct `(col0, col1)` tuple iteration eliminates per-row dictionary overhead in hot fitness/stream paths.
- **Automated Post-Operation Statistics (`update_statistics()`)**: Executes non-blocking `ANALYZE` (PG/MySQL) or `SET STATISTICS INDEX` (Firebird) automatically after full syncs and bulk deletions.

---

## 3. Implementation Details & Code Map

| Component | Path | Key Symbols |
|---|---|---|
| Abstract Repository & Common Ops | `src/kinetiqo/db/repository.py` | `DatabaseRepository`, `compute_best_average_power()`, `acquire_named_lock()`, `get_synced_strava_id_map()`, `list_activities_missing_garmin()`, `set_activity_garmin_link()` |
| Concrete Backends | `src/kinetiqo/db/postgresql.py`, `mysql.py`, `firebird.py` | `PostgresqlRepository`, `MysqlRepository`, `FirebirdRepository` |
| Schema & Indexes | `src/kinetiqo/db/schema.py` | `SchemaManager`, `SCHEMA_DEFINITION` |
| Search & Pagination | `src/kinetiqo/db/search_builder.py`, `pagination.py` | Keyset cursor pagination, multi-dialect dynamic filter builder |
| Activity Serialization | `src/kinetiqo/db/activity_row.py` | `prepare_activity_fields()`, `prepare_stream_rows()` |
| Migrations & Streaming Backups | `src/kinetiqo/db/migrations/` | `runner.py`, `backup.py`, `snapshots.py`, `v001`–`v004` |

---

## 4. Web UI, Routes, CLI & Configuration

```bash
# Schema check & diagnostics
python src/kinetiqo.py flightcheck --database postgresql

# Benchmark query performance across backends
python src/kinetiqo.py benchmark --scope 365 --database postgresql

# Explicit migration pass (with optional backup skip flags)
python src/kinetiqo.py migrate --database postgresql
```

### Engine Tuning Recommendations
- **PostgreSQL (`postgresql.conf`)**: `shared_buffers = 512MB`, `work_mem = 64MB`, `jit = off`, `random_page_cost = 1.1`.
- **MySQL (`my.cnf`)**: `innodb_buffer_pool_size = 1G`, `innodb_log_file_size = 256M`, `innodb_flush_log_at_trx_commit = 2`.
- **Firebird**: `gfix -buffers 25000 /path/to/kinetiqo.fdb`.

| Backend Use Case | Recommendation |
|---|---|
| Production Docker / Multi-User / Heavy Telemetry | **PostgreSQL (15+)** |
| Fast UI Metadata Sorting / LAMP Stack | **MySQL 8.0 / MariaDB** |
| Standalone Embedded File Database | **Firebird 3.0–5.0** |

---

## 5. Known Issues, Limitations & Operational Notes

- **Firebird Stream Deserialization**: `firebird-driver` unpacks XDR wire records in pure Python ctypes (~22–24s for ~1.8M rows vs ~1.8s on PostgreSQL `psycopg2`).
- **PostgreSQL Named Cursors**: Streaming migration backup extraction sets autocommit / explicit transaction state before declaring `CUR` so `psycopg2` server-side named cursors never execute outside a transaction.
- **Migration Backups Directory**: Defaults to `/data/backups/migrations` inside Docker and `.cache/backups/migrations` natively (`KINETIQO_MIGRATION_BACKUP_DIR` / `KINETIQO_DATA_DIR` override).

---

## 6. Visual Artifacts & Related Docs

- Installation & Env Variables: [docs/usage.md](usage.md)
- CLI Diagnostics & Migration Flags: [docs/cli.md](cli.md)
- Schema Migration Architecture: [docs/concepts/garmin-sync.md](concepts/garmin-sync.md)
