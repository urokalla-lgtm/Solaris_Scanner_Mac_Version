#!/usr/bin/env python3
"""
Validate timing structural truth from daily parquet (same path as BreakoutScanner hydration).

Checks:
  - For each symbol in a universe CSV: PipelineBridge history + ``_update_minimal_cycle_state``
    and ``_update_minimal_cycle_state_weekly`` (same functions as the timing UI).
  - Idempotency: two fresh row dicts from the same ``hv`` must yield identical ``last_tag`` /
    ``last_tag_w``.
  - Optional staleness: last daily bar age vs wall clock (hours); summary ``stale_pct``.

Does not require SHM or the master scanner — suitable for the pipeline container or a small
cron sidecar with ``PIPELINE_DATA_DIR`` mounted.

Exit codes:
  0 — success (no failures under enabled gates)
  1 — validation failure (see stderr / JSON)
  2 — bad arguments / could not load universe
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def _nse_eq(sym: str) -> str:
    s = str(sym or "").strip().upper()
    if ":" in s:
        return s
    return f"NSE:{s}-EQ"


def _load_symbols_from_csv(csv_path: str) -> list[str]:
    out: list[str] = []
    with open(csv_path, newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        if not r.fieldnames:
            return []
        # Prefer Symbol; else first column
        key = "Symbol" if "Symbol" in r.fieldnames else r.fieldnames[0].strip()
        for row in r:
            sym = (row.get(key) or "").strip().upper()
            if sym:
                out.append(_nse_eq(sym))
    return sorted(set(out))


def _norm_tag(v: Any) -> str:
    t = str(v or "").strip()
    return t if t else "—"


def _run_block(
    sym: str,
    bridge: Any,
    don_len: int,
    hist_limit: int,
    _update_minimal_cycle_state: Any,
    _update_minimal_cycle_state_weekly: Any,
) -> dict[str, Any]:
    hv = bridge.get_historical_data(sym, limit=int(hist_limit))
    if hv is None:
        return {"symbol": sym, "error": "bridge_none"}
    if len(hv) < 6:
        return {"symbol": sym, "error": "short_hist", "bars": len(hv)}

    def _once() -> tuple[str, str, float]:
        row: dict[str, Any] = {"symbol": sym}
        _update_minimal_cycle_state(row, hv, don_len=don_len)
        _update_minimal_cycle_state_weekly(row, hv, don_len=don_len)
        lt = _norm_tag(row.get("last_tag"))
        ltw = _norm_tag(row.get("last_tag_w"))
        last_ts = float(hv[-1][0])
        return lt, ltw, last_ts

    a1, w1, last_ts = _once()
    a2, w2, _ = _once()
    idem_ok = a1 == a2 and w1 == w2
    return {
        "symbol": sym,
        "last_tag_d": a1,
        "last_tag_w": w1,
        "bars": len(hv),
        "last_bar_ts_unix": last_ts,
        "idempotent": idem_ok,
    }


def main() -> int:
    if sys.version_info < (3, 8):
        print(
            "ERROR: Python >= 3.8 required (use Docker image python 3.12 for full parity).",
            file=sys.stderr,
        )
        return 2

    ap = argparse.ArgumentParser(description="Parquet-based LAST TAG D/W truth validation")
    ap.add_argument(
        "--universe-csv",
        default=os.path.join(_ROOT, "data", "nifty500.csv"),
        help="Universe CSV (Symbol column, or first column)",
    )
    ap.add_argument("--hist-limit", type=int, default=900, help="Bars passed to PipelineBridge")
    ap.add_argument("--don-len", type=int, default=0, help="Donchian window (0 = from settings)")
    ap.add_argument(
        "--output-json",
        default=os.path.join(_ROOT, "data", ".timing_truth_validation.json"),
        help="Write machine-readable summary (atomic replace)",
    )
    ap.add_argument(
        "--stale-hours",
        type=float,
        default=96.0,
        help="Mark last daily bar stale if older than this many hours vs now (UTC wall)",
    )
    ap.add_argument(
        "--max-stale-pct",
        type=float,
        default=-1.0,
        help="If >= 0, exit 1 when fraction of symbols with history exceeds this stale %%",
    )
    ap.add_argument(
        "--fail-on-missing-parquet",
        action="store_true",
        help="Exit 1 if any universe symbol has no usable history (missing file or <6 bars)",
    )
    ap.add_argument(
        "--fail-on-idempotent",
        action="store_true",
        help="Exit 1 if any symbol fails the double-replay idempotency check",
    )
    args = ap.parse_args()

    if not os.path.isfile(args.universe_csv):
        print(f"ERROR: universe CSV not found: {args.universe_csv}", file=sys.stderr)
        return 2

    try:
        symbols = _load_symbols_from_csv(args.universe_csv)
    except OSError as e:
        print(f"ERROR: could not read universe: {e}", file=sys.stderr)
        return 2
    if not symbols:
        print("ERROR: no symbols in universe CSV", file=sys.stderr)
        return 2

    from backend.breakout_logic import (  # noqa: WPS433
        _update_minimal_cycle_state,
        _update_minimal_cycle_state_weekly,
    )
    from config.settings import settings  # noqa: WPS433
    from utils.pipeline_bridge import PipelineBridge  # noqa: WPS433

    don_len = int(args.don_len) if int(args.don_len) > 0 else max(2, int(getattr(settings, "BREAKOUT_PIVOT_HIGH_WINDOW", 10)))
    bridge = PipelineBridge()
    data_dir = settings.PIPELINE_DATA_DIR

    t0 = time.time()
    rows: list[dict[str, Any]] = []
    missing = 0
    short_hist = 0
    bridge_none = 0
    idem_fail = 0
    stale_ct = 0
    with_hist = 0
    now_unix = time.time()
    stale_slack = float(args.stale_hours) * 3600.0

    for sym in symbols:
        rec = _run_block(
            sym,
            bridge,
            don_len,
            int(args.hist_limit),
            _update_minimal_cycle_state,
            _update_minimal_cycle_state_weekly,
        )
        rows.append(rec)
        err = rec.get("error")
        if err == "bridge_none":
            bridge_none += 1
            missing += 1
            continue
        if err == "short_hist":
            short_hist += 1
            missing += 1
            continue
        with_hist += 1
        if not rec.get("idempotent", True):
            idem_fail += 1
        ts = float(rec.get("last_bar_ts_unix") or 0.0)
        if ts > 0 and (now_unix - ts) > stale_slack:
            stale_ct += 1

    elapsed = time.time() - t0
    stale_pct = (100.0 * stale_ct / with_hist) if with_hist else 0.0
    fail_missing = bool(args.fail_on_missing_parquet and missing > 0)
    fail_idem = bool(args.fail_on_idempotent and idem_fail > 0)
    fail_stale = bool(args.max_stale_pct >= 0.0 and stale_pct > float(args.max_stale_pct))
    ok = not (fail_missing or fail_idem or fail_stale)

    summary: dict[str, Any] = {
        "validated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pipeline_data_dir": data_dir,
        "universe_csv": os.path.abspath(args.universe_csv),
        "universe_size": len(symbols),
        "with_history": with_hist,
        "missing_or_short": int(missing),
        "bridge_none": bridge_none,
        "short_hist": short_hist,
        "idempotent_failures": idem_fail,
        "stale_bar_count": stale_ct,
        "stale_pct_of_with_history": round(stale_pct, 3),
        "stale_hours_threshold": float(args.stale_hours),
        "elapsed_sec": round(elapsed, 2),
        "ok": ok,
        "gates": {
            "fail_on_missing_parquet": bool(args.fail_on_missing_parquet),
            "fail_on_idempotent": bool(args.fail_on_idempotent),
            "max_stale_pct": float(args.max_stale_pct),
        },
    }
    if idem_fail:
        bad = [r["symbol"] for r in rows if r.get("idempotent") is False]
        summary["idempotent_failure_symbols_sample"] = bad[:40]

    out_path = args.output_json
    try:
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        tmp = f"{out_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
        os.replace(tmp, out_path)
    except OSError as e:
        print(f"WARN: could not write JSON: {e}", file=sys.stderr)

    print(json.dumps(summary, indent=2))
    if not ok:
        print(
            "VALIDATION_FAILED",
            f"missing={missing} idem_fail={idem_fail} stale_pct={stale_pct:.2f}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
