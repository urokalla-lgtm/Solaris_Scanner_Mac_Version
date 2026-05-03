#!/bin/sh
# Run inside Docker (same image as events_snapshot_cron). Once per IST calendar day after
# TIMING_TRUTH_VALIDATE_IST_HOUR:MINUTE, run parquet structural validation for LAST TAG D/W.
#
# Requires volume: fyers_data_pipeline/data/historical → PIPELINE_DATA_DIR
# Optional: DB_HOST for future extensions (current script is parquet-only).

cd /app/stock_scanner_sovereign || exit 1

INTERVAL="${TIMING_TRUTH_VALIDATE_LOOP_SEC:-3600}"
UNIV="${TIMING_TRUTH_VALIDATE_UNIVERSE_CSV:-data/nifty500.csv}"
STALE_H="${TIMING_TRUTH_VALIDATE_STALE_HOURS:-96}"
MAX_STALE_PCT="${TIMING_TRUTH_VALIDATE_MAX_STALE_PCT:--1}"

echo "timing truth validate loop: interval=${INTERVAL}s universe_csv=${UNIV}"
echo "  IST run after ${TIMING_TRUTH_VALIDATE_IST_HOUR:-18}:${TIMING_TRUTH_VALIDATE_IST_MINUTE:-45} PIPELINE_DATA_DIR=${PIPELINE_DATA_DIR:-unset}"

FM=""
case "${TIMING_TRUTH_VALIDATE_FAIL_ON_MISSING:-1}" in
  0|false|FALSE|no|NO) ;;
  *) FM="--fail-on-missing-parquet" ;;
esac
FI=""
case "${TIMING_TRUTH_VALIDATE_FAIL_ON_IDEMPOTENT:-1}" in
  0|false|FALSE|no|NO) ;;
  *) FI="--fail-on-idempotent" ;;
esac

while true; do
  case "${TIMING_TRUTH_VALIDATE_ENABLED:-1}" in
    0|false|FALSE|no|NO)
      sleep "${INTERVAL}"
      continue
      ;;
  esac

  if python3 - <<PY
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
now = datetime.now(IST)
h = int(os.environ.get("TIMING_TRUTH_VALIDATE_IST_HOUR", "18"))
m = int(os.environ.get("TIMING_TRUTH_VALIDATE_IST_MINUTE", "45"))
today = now.strftime("%Y-%m-%d")
marker = Path("/app/stock_scanner_sovereign/data/.timing_truth_last_validate_ist")
if marker.exists():
    try:
        if marker.read_text(encoding="utf-8", errors="ignore").strip() == today:
            raise SystemExit(1)
    except OSError:
        pass
if now.hour > h or (now.hour == h and now.minute >= m):
    raise SystemExit(0)
raise SystemExit(1)
PY
  then
    ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
    echo "${ts} validate_timing_truth_sources.py start"
    MS=""
    case "${MAX_STALE_PCT}" in
      ""|-1|-1.0|-1.00) ;;
      *) MS="--max-stale-pct ${MAX_STALE_PCT}" ;;
    esac
    if python3 scripts/validate_timing_truth_sources.py \
      --universe-csv "${UNIV}" \
      --stale-hours "${STALE_H}" \
      ${MS} \
      ${FM} \
      ${FI}; then
      python3 - <<'PY'
from datetime import datetime, timedelta, timezone
from pathlib import Path
IST = timezone(timedelta(hours=5, minutes=30))
Path("/app/stock_scanner_sovereign/data/.timing_truth_last_validate_ist").write_text(
    datetime.now(IST).strftime("%Y-%m-%d"), encoding="utf-8"
)
PY
      echo "${ts} timing truth validation OK"
    else
      ex=$?
      echo "${ts} timing truth validation exit ${ex} (marker not advanced; retry next loop)"
    fi
  fi

  sleep "${INTERVAL}"
done
