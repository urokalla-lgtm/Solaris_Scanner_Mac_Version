"""
LIVE_STRUCT_W: weekly live structural transition ledger vs LAST_TAG W.
Independent from daily LIVE_STRUCT_D.
"""
from __future__ import annotations

import re
from datetime import datetime

import numpy as np

from config.settings import settings

from .breakout_logic import (
    TAG_ET9_WAIT_F21C,
    _is_e9ct_tag,
    _is_et9dn_wait_tag,
    _weekly_ohlc5_from_daily_hv,
)


def _week_key(dt: datetime) -> str:
    y, w, _ = dt.isocalendar()
    return f"{y:04d}-W{w:02d}"


def _norm_b_base(last_tag: str) -> str:
    t = str(last_tag or "").strip().upper()
    if "+" in t:
        t = t.split("+", 1)[0].strip()
    return t


def _parse_b_n(last_tag: str) -> int | None:
    t = _norm_b_base(last_tag)
    if not t.startswith("B"):
        return None
    m = re.match(r"^B(\d+)$", t)
    if not m:
        return None
    return int(m.group(1))


def _next_b_target(last_tag: str, b_count: int) -> int | None:
    n = _parse_b_n(last_tag)
    if n is None and b_count:
        try:
            n = int(b_count)
        except (TypeError, ValueError):
            return None
    if n is None:
        return None
    return n + 1


def _is_e_structural(lt: str) -> bool:
    t = str(lt or "").strip().upper()
    if not t or t in ("—", "RST"):
        return False
    return bool(
        t.startswith("E21")
        or _is_e9ct_tag(t)
        or _is_et9dn_wait_tag(t)
        or (t.startswith("E") and not t.startswith("E21"))
    )


def _trending_e9_family(last_tag: str) -> bool:
    t = _norm_b_base(last_tag)
    if not t or t == "RST":
        return False
    if _is_et9dn_wait_tag(t) or t.startswith("E21"):
        return False
    return _parse_b_n(last_tag) is not None or _is_e9ct_tag(t)


def _ema_last(values: np.ndarray, n: int) -> float:
    arr = np.asarray(values, dtype=np.float64)
    if arr.size < max(2, int(n)):
        return float("nan")
    a = 2.0 / (float(n) + 1.0)
    out = float(arr[0])
    for i in range(1, int(arr.size)):
        out = a * float(arr[i]) + (1.0 - a) * out
    return out


def _confirmed_primary_tag(live_struct_w: str) -> str:
    s = str(live_struct_w or "").strip()
    if not s:
        return ""
    i = s.find("_Confirmed")
    if i <= 0:
        return ""
    return s[:i].strip().upper()


def _clear_lsw_session(d: dict) -> None:
    d["live_struct_w"] = ""
    d["lsw_latch"] = ""
    d["lsw_iso_week"] = ""
    d["lsw_ge9"] = 0
    d["lsw_e9ct_touch"] = 0
    d["lsw_under9_streak"] = 0
    d["lsw_eod_key"] = ""
    d["lsw_prev_ltp"] = 0.0
    d["lsw_sticky_confirmed"] = ""


def reconcile_live_struct_w(d: dict, now_ist: datetime) -> None:
    latch = str(d.get("lsw_latch") or "").strip()
    if not latch:
        return
    cur = str(d.get("live_struct_w") or "").strip()
    if cur and not cur.endswith("_Live_Watch"):
        return
    latch_w = str(d.get("lsw_iso_week") or "").strip()
    now_w = _week_key(now_ist)
    eow_cutoff = (
        settings.LIVE_STRUCT_W_FRIDAY_RECONCILE_ENABLED
        and now_ist.weekday() == 4
        and (now_ist.hour, now_ist.minute)
        >= (
            settings.LIVE_STRUCT_W_FRIDAY_RECONCILE_IST_HOUR,
            settings.LIVE_STRUCT_W_FRIDAY_RECONCILE_IST_MINUTE,
        )
    )
    if not (latch_w and (latch_w != now_w or (latch_w == now_w and eow_cutoff))):
        return

    lt_raw = str(d.get("last_tag_w") or "").strip()
    lt = _norm_b_base(lt_raw)
    last_key = str(d.get("cycle_last_bar_key_w") or "").strip()
    eod_key = f"{last_key}|{lt_raw}"
    if str(d.get("lsw_eod_key") or "") == eod_key:
        return

    kind, _, rest = latch.partition(":")
    kind = kind.strip().upper()
    rest = rest.strip()
    fk = latch_w or now_w

    if kind == "B":
        try:
            n = int(rest)
        except ValueError:
            d["lsw_eod_key"] = eod_key
            return
        want = f"B{n}"
        if lt == want:
            d["live_struct_w"] = f"{want}_Confirmed"
            d["lsw_sticky_confirmed"] = d["live_struct_w"]
        elif _is_e_structural(lt):
            d["live_struct_w"] = f"{lt}_Confirmed ({want}_live_aborted)"
            d["lsw_sticky_confirmed"] = d["live_struct_w"]
        else:
            d["live_struct_w"] = f"{want}_failed_on_{fk}"
    elif kind == "E":
        want = rest.upper()
        if lt_raw.upper() == want or lt == want:
            d["live_struct_w"] = f"{want}_Confirmed"
            d["lsw_sticky_confirmed"] = d["live_struct_w"]
        elif lt.startswith("B"):
            d["live_struct_w"] = f"{lt}_Confirmed ({want}_live_aborted)"
            d["lsw_sticky_confirmed"] = d["live_struct_w"]
        elif _is_e_structural(lt):
            d["live_struct_w"] = f"{lt}_Confirmed ({want}_live_aborted)"
            d["lsw_sticky_confirmed"] = d["live_struct_w"]
        else:
            d["live_struct_w"] = f"{want}_failed_on_{fk}"

    d["lsw_latch"] = ""
    d["lsw_ge9"] = 0
    d["lsw_e9ct_touch"] = 0
    d["lsw_under9_streak"] = 0
    d["lsw_eod_key"] = eod_key


def update_live_struct_w_row(
    d: dict,
    hv_daily: np.ndarray | None,
    don_len: int,
    now_ist: datetime,
) -> None:
    now_w = _week_key(now_ist)
    lt0 = str(d.get("last_tag_w") or "").strip().upper()
    if lt0 == "RST":
        _clear_lsw_session(d)
        return

    reconcile_live_struct_w(d, now_ist)

    cur_post = str(d.get("live_struct_w") or "").strip()
    if cur_post and ("_Confirmed" in cur_post or "_failed_on_" in cur_post):
        _p = _confirmed_primary_tag(cur_post)
        _lt_now = _norm_b_base(str(d.get("last_tag_w") or ""))
        if _p and _lt_now and _p != _lt_now:
            _clear_lsw_session(d)
            return

    if not cur_post:
        _sticky = str(d.get("lsw_sticky_confirmed") or "").strip()
        if _sticky:
            _sp = _confirmed_primary_tag(_sticky)
            _lt_now = _norm_b_base(str(d.get("last_tag_w") or ""))
            if _sp and _lt_now and _sp == _lt_now:
                d["live_struct_w"] = _sticky
            else:
                d["lsw_sticky_confirmed"] = ""

    cur = str(d.get("live_struct_w") or "").strip()
    if cur and any(x in cur for x in ("_Confirmed", "_failed_on_", "(")):
        return

    if hv_daily is None or len(hv_daily) < 30:
        return
    hv = _weekly_ohlc5_from_daily_hv(hv_daily)
    if hv is None or len(hv) < 6:
        return

    ltp = float(d.get("ltp") or 0.0)
    if ltp <= 0.0:
        return

    close_w = np.asarray(hv[:, 4], dtype=np.float64)
    e9w = _ema_last(close_w, 9)
    e21w = _ema_last(close_w, 21)
    if not (np.isfinite(e9w) and np.isfinite(e21w)):
        return

    st = int(d.get("cycle_state_w") or 0)
    last_tag = str(d.get("last_tag_w") or "")
    bct = int(d.get("b_count_w") or 0)
    prev_ltp = float(d.get("lsw_prev_ltp") or 0.0)
    have_prev = prev_ltp > 0.0
    if str(d.get("lsw_latch") or "").strip() or cur.endswith("_Live_Watch"):
        d["lsw_prev_ltp"] = ltp
        return

    if st == 1 and _parse_b_n(last_tag) is not None:
        n_next = _next_b_target(last_tag, bct)
        crossed_now = False
        if have_prev:
            try:
                highs = np.asarray(hv[:, 2], dtype=np.float64)
                j = len(hv) - 1
                dlen = max(2, int(don_len))
                if j >= dlen + 1:
                    don_c = float(np.max(highs[(j - dlen):j]))
                    crossed_now = bool(prev_ltp <= don_c and ltp > don_c)
            except Exception:
                crossed_now = False
        if n_next and crossed_now and (ltp > e9w > e21w):
            d["lsw_latch"] = f"B:{n_next}"
            d["lsw_iso_week"] = now_w
            d["live_struct_w"] = f"B{n_next}_Breakout_Live_Watch"
            d["lsw_prev_ltp"] = ltp
            return

    ge9 = int(d.get("lsw_ge9") or 0)
    touch = int(d.get("lsw_e9ct_touch") or 0)
    streak = int(d.get("lsw_under9_streak") or 0)

    if ltp >= e9w:
        d["lsw_ge9"] = 1
        if touch and st == 1 and _trending_e9_family(last_tag):
            n_e = int(d.get("e9t_count_w") or 0) + 1
            want = f"E9CT{n_e}"
            d["lsw_latch"] = f"E:{want}"
            d["lsw_iso_week"] = now_w
            d["live_struct_w"] = f"{want}_Live_Watch"
            d["lsw_e9ct_touch"] = 0
            d["lsw_under9_streak"] = 0
            d["lsw_prev_ltp"] = ltp
            return
        d["lsw_under9_streak"] = 0
    elif st == 1 and _trending_e9_family(last_tag):
        if ge9:
            d["lsw_e9ct_touch"] = 1
            d["lsw_under9_streak"] = streak + 1
            if int(d.get("lsw_under9_streak") or 0) >= 2:
                d["lsw_latch"] = f"E:{TAG_ET9_WAIT_F21C}"
                d["lsw_iso_week"] = now_w
                d["live_struct_w"] = f"{TAG_ET9_WAIT_F21C}_Live_Watch"
                d["lsw_e9ct_touch"] = 0
                d["lsw_under9_streak"] = 0
                d["lsw_prev_ltp"] = ltp
                return

    if (
        (st == 2 or _is_et9dn_wait_tag(_norm_b_base(last_tag)))
        and ltp > e9w
        and ltp > e21w
        and (not have_prev or prev_ltp <= max(e9w, e21w))
    ):
        n21 = int(d.get("e21c_count_w") or 0) + 1
        want = f"E21C{n21}"
        d["lsw_latch"] = f"E:{want}"
        d["lsw_iso_week"] = now_w
        d["live_struct_w"] = f"{want}_Live_Watch"
        d["lsw_prev_ltp"] = ltp
        return

    d["lsw_prev_ltp"] = ltp
