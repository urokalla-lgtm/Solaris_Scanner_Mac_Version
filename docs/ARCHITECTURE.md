# RS_PROJECT — architecture & design

This document describes **deployment** (what runs where) and **runtime design** (how data flows and which code owns each concern). It is derived from `docker-compose.yml`, `RUNBOOK.md`, and the docs under `stock_scanner_sovereign/docs/`.

**Related reading**

- [RUNBOOK.md](../RUNBOOK.md) — bring-up and health checks  
- [OPERATIONS_SOP.md](../stock_scanner_sovereign/docs/OPERATIONS_SOP.md) — day-2 operations  
- [architecture_data_layers.md](../stock_scanner_sovereign/docs/architecture_data_layers.md) — single source of truth, SHM vs DB, `brk_lvl` pitfalls  

---

## 1. System context

External actors and the RS_PROJECT boundary:

```mermaid
flowchart TB
  subgraph External
    User[Trader / operator browser]
    Fyers[Fyers API WebSocket and REST]
    NSE[NSE / public feeds scripts use]
    Screener[Screener.in etc. via fetch scripts]
  end

  subgraph RS_PROJECT["RS_PROJECT Docker host"]
    Dashboard[Reflex dashboard :3000 / :8000]
    Scanner[Master scanner]
    Sidecar[Strategy sidecar]
    Pipeline[Data pipeline]
    DB[(Postgres)]
    Parquet[Parquet files on disk volume]
    SHM[SHM mmap scanner_results]
  end

  User --> Dashboard
  Dashboard --> DB
  Dashboard --> SHM
  Dashboard --> Parquet
  Sidecar --> SHM
  Sidecar --> DB
  Sidecar --> Parquet
  Scanner --> Fyers
  Scanner --> SHM
  Scanner --> DB
  Pipeline --> Fyers
  Pipeline --> DB
  Pipeline --> Parquet
  CronEvents[events_snapshot_cron] --> NSE
  CronEvents --> Screener
  CronInsider[insider_snapshot_cron] --> NSE
  TimingTruth[timing_truth_validate] --> Parquet
  TimingTruth --> DB
```

**How to read it:** Operators use the **dashboard**. **Fyers** feeds the **scanner** (live ticks) and **pipeline** (history/EOD). **Postgres** holds metadata and durable snapshots; **Parquet** holds daily OHLCV files; **SHM** is the fast live grid bus. **Cron-style services** refresh CSV/JSON snapshots the UI reads; **timing truth** validates structural tags against Parquet after EOD.

---

## 2. Container architecture (Docker Compose)

Default stack. **Monitoring** (`postgres_exporter`, `prometheus`, `grafana`, `cadvisor`) is optional:  
`docker compose --profile monitoring up -d`

```mermaid
flowchart LR
  subgraph net["sovereign_net bridge"]
    db[(db Postgres 13)]
    pipeline[pipeline fyers_data_pipeline main.py]
    scanner[scanner backend.scanner MasterScanner]
    sidecar[sidecar sidecar.py]
    dashboard[dashboard reflex run]
    ev[events_snapshot_cron]
    ins[insider_snapshot_cron]
    ttv[timing_truth_validate]
  end

  pipeline --> db
  scanner --> db
  scanner --> pipeline
  sidecar --> scanner
  dashboard --> scanner
  sidecar --> db
  dashboard --> db
```

**Compose intent:** `scanner` depends on `db` + `pipeline`; `sidecar` and `dashboard` depend on `scanner` so SHM and processes exist. Cron containers loop shell scripts under `stock_scanner_sovereign` and write into `data/`.

---

## 3. Design: live path vs batch vs breakout vs UI

```mermaid
flowchart TB
  subgraph Live["Live path market emphasis"]
    WS[Fyers WebSocket ticks]
    MS[MasterScanner on_tick]
    RSE[RSMathEngine instant mRS etc.]
    SHM_W[Write scanner_results.mmap]
    PG1[persist_to_postgres live_state]
    WS --> MS --> RSE --> SHM_W
    MS --> PG1
  end

  subgraph Periodic["Periodic full RS pass"]
    RSF[RSMathEngine.calculate_rs flush ~60s]
    SHM_W2[SHM full row sync]
    MS --> RSF --> SHM_W2 --> PG1
  end

  subgraph Breakout["Breakout pivot path"]
    BS[BreakoutScanner sidecar heavy loop]
    RB[RingBuffers seeded from Parquet or DB]
    BL[breakout_logic signals_math]
    BRK[upsert brk_lvl to live_state]
    BS --> RB --> BL --> BRK
  end

  subgraph UI["Dashboard lazy path"]
    REF[Reflex State get_ui_view]
    REF --> SHM_R[Read SHM]
    REF --> PG_R[Read merge live_state.brk_lvl]
    REF --> HYD[On-demand Parquet hydrate when DASHBOARD_BREAKOUT_LOOP=0]
  end

  SHM_W --- SHM_R
  PG1 --- PG_R
```

**Design rule:** Each number family has **one canonical producer** (see [architecture_data_layers.md](../stock_scanner_sovereign/docs/architecture_data_layers.md)). **SHM** is a transport snapshot; **`live_state`** is durable snapshot plus **`brk_lvl`**.

---

## 4. Logical data layers

| Layer | Where | Responsibility |
|-------|--------|----------------|
| **1** | Postgres `symbols`, `universes`, `universe_members` | **Identity:** which symbols exist and universe membership. |
| **2** | Postgres `prices` + Parquet under `PIPELINE_DATA_DIR` | **Historical OHLCV** for seeds, audits, RingBuffers. |
| **3** | `scanner_results.mmap` + `symbols_idx_map.json` + `live_state` | **Live snapshot:** LTP, mRS, RS rating, status, profile in SHM; DB for durability and **`brk_lvl`**. |
| **4** | Reflex pages + `BreakoutScanner.results` | **Presentation / strategy UI:** reads SHM + DB; main RS grid does not reimplement RS math. |

---

## 5. Component reference

### Postgres (`db`, `fyers_postgres`)

- **Role:** System of record for symbols, universes, `prices`, **`live_state`** (last known live fields + **`brk_lvl`**).
- **Key code:** `stock_scanner_sovereign/backend/database.py` — `DatabaseManager`, connection pool, advisory transaction lock for `live_state` writers, deadlock handling.

### Pipeline (`fyers_pipeline`, `fyers_data_pipeline/main.py`)

- **Role:** Scheduler container: **EOD sync**, **backfill** windows, related jobs; Fyers token-aware behavior.
- **Key code:** `fyers_data_pipeline/main.py`; `fyers_data_pipeline/scripts/` (`eod_sync.py`, `backfill.py`, DB init); `fyers_data_pipeline/src/`.
- **Outputs:** Parquet under `PIPELINE_DATA_DIR` and DB metadata.

### Scanner (`sovereign_scanner`, `python -m backend.scanner`)

- **Role:** **SHM master** (`SHM_MASTER=true`). Fyers WebSocket → **`MasterScanner`** → **`RSMathEngine`** → **`scanner_results.mmap`** + periodic **`live_state`** persistence.
- **Key code:** `backend/scanner.py`, `backend/scanner_math.py`, `backend/scanner_shm.py`, `utils/scanner_analysis.py`.

### Sidecar (`sovereign_sidecar`, `sidecar.py`)

- **Role:** When `SIDECAR_RUN_ANALYZER=1`, runs the heavy **`BreakoutScanner`** loop: cycle replay, **`brk_lvl`**, Postgres upserts. Frees the dashboard process for Reflex.
- **Key code:** `stock_scanner_sovereign/sidecar.py` → `backend/breakout_engine.py`.

### Dashboard (`sovereign_dashboard`, `reflex run`)

- **Role:** Reflex UI **:3000** / backend **:8000**; **`SHM_MASTER=false`**. Typically **`DASHBOARD_BREAKOUT_LOOP=0`**: lazy **`get_ui_view`**, merges **`brk_lvl`** from DB.
- **Key code:** `frontend_reflex/frontend_reflex/frontend_reflex.py` (routes), `state.py`, `state_tasks.py`, `engine.py` (singleton guard for `MasterScanner`).

### `events_snapshot_cron`

- **Role:** Loop (default hourly) for NSE announcements CSV and optional Screener EPS snapshot; writes under `stock_scanner_sovereign/data/` for Events UI.

### `insider_snapshot_cron`

- **Role:** Loop (default 3 min) for insider/SAST CSV snapshots for Insider UI.

### `timing_truth_validate`

- **Role:** Daily IST window: validates structural LAST TAG D/W vs Parquet; configurable strict fail behavior.

### Optional monitoring profile

- **postgres_exporter**, **prometheus**, **grafana**, **cadvisor** — metrics; not in default `up`.

### Host volumes

- **`postgres_data/`** — Postgres files (bind mount in Compose).
- **`fyers_data_pipeline/data/historical/`** — daily Parquet; shared into scanner, sidecar, dashboard (paths per service env).

### Auth artifact

- **`stock_scanner_sovereign/access_token.txt`** — short-lived Fyers token; required for live and API history (see RUNBOOK).

---

## 6. Diagram summary

| Diagram | Answers |
|---------|---------|
| **System context** | Who connects to what (browser, Fyers, NSE, internal services, stores). |
| **Containers** | Which Docker services exist, dependency order, shared network. |
| **Data flow** | Tick → math → SHM → DB; Parquet → RingBuffers → breakout → `brk_lvl`; UI read/merge. |
| **Data layers** | Identity vs history vs live snapshot vs presentation. |

---

*Last aligned with repo layout and Compose as of document creation; if services or routes change, update this file alongside `docker-compose.yml`.*
