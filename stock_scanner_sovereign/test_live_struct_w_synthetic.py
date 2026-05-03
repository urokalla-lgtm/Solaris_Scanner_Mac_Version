"""
Synthetic checks for LIVE_STRUCT_W: latch persistence Mon–Thu, Friday reconcile vs last_tag_w,
ISO week rollover, RST clear, sticky confirmed invalidation.
"""
from __future__ import annotations

from datetime import datetime

import numpy as np
import pytest

from backend.live_struct_w import (
    _clear_lsw_session,
    _week_key,
    reconcile_live_struct_w,
    update_live_struct_w_row,
)


def _ist(*args: int) -> datetime:
    """Naive IST wall clock (caller convention matches production sidecar)."""
    return datetime(*args)


def _base_row_b2_watch(week_monday: datetime) -> dict:
    wk = _week_key(week_monday)
    return {
        "last_tag_w": "B1",
        "cycle_state_w": 1,
        "b_count_w": 1,
        "e9t_count_w": 0,
        "e21c_count_w": 0,
        "ltp": 100.0,
        "lsw_latch": "B:2",
        "lsw_iso_week": wk,
        "live_struct_w": "B2_Breakout_Live_Watch",
        "lsw_ge9": 0,
        "lsw_e9ct_touch": 0,
        "lsw_under9_streak": 0,
        "lsw_eod_key": "",
        "lsw_prev_ltp": 99.0,
        "lsw_sticky_confirmed": "",
        "cycle_last_bar_key_w": "2026-04-24",
    }


def test_week_key_stable():
    assert _week_key(_ist(2026, 4, 27, 10, 0)) == "2026-W18"  # Monday
    assert _week_key(_ist(2026, 5, 1, 17, 30)) == "2026-W18"  # Friday same ISO week


def test_reconcile_no_op_monday_same_week():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    before = d["live_struct_w"]
    reconcile_live_struct_w(d, _ist(2026, 4, 28, 15, 0))  # Tuesday
    assert d["live_struct_w"] == before
    assert d["lsw_latch"] == "B:2"


def test_reconcile_no_op_friday_before_gate():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    before = d["live_struct_w"]
    reconcile_live_struct_w(d, _ist(2026, 5, 1, 16, 59))  # Friday default gate 17:00
    assert d["live_struct_w"] == before


def test_reconcile_friday_after_gate_confirmed():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    d["last_tag_w"] = "B2"
    reconcile_live_struct_w(d, _ist(2026, 5, 1, 17, 1))
    assert d["live_struct_w"] == "B2_Confirmed"
    assert d["lsw_sticky_confirmed"] == "B2_Confirmed"
    assert d["lsw_latch"] == ""


def test_reconcile_friday_failed_wrong_b():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    d["last_tag_w"] = "B1"
    reconcile_live_struct_w(d, _ist(2026, 5, 1, 17, 30))
    assert "B2_failed_on_2026-W18" == d["live_struct_w"]
    assert d["lsw_latch"] == ""


def test_reconcile_friday_e_structural_aborted():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    d["last_tag_w"] = "E9CT1"
    reconcile_live_struct_w(d, _ist(2026, 5, 1, 17, 5))
    assert "E9CT1_Confirmed (B2_live_aborted)" == d["live_struct_w"]
    assert d["lsw_latch"] == ""


def test_reconcile_week_rollover_without_friday():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    d["lsw_iso_week"] = "2026-W17"
    d["last_tag_w"] = "B2"
    reconcile_live_struct_w(d, _ist(2026, 4, 27, 10, 0))  # Monday W18, latch W17
    assert d["live_struct_w"] == "B2_Confirmed"
    assert d["lsw_latch"] == ""


def test_rst_clears_session():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    d["last_tag_w"] = "RST"
    update_live_struct_w_row(d, None, 10, _ist(2026, 4, 28, 12, 0))
    assert d["live_struct_w"] == ""
    assert d["lsw_latch"] == ""


def test_live_watch_row_early_exit_preserves_label():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    label = d["live_struct_w"]
    hv = np.zeros((40, 6), dtype=float)
    hv[:, 0] = np.arange(40, dtype=float) * 86400
    hv[:, 4] = 100.0
    update_live_struct_w_row(d, hv, 10, _ist(2026, 4, 29, 11, 0))
    assert d["live_struct_w"] == label
    assert d["lsw_latch"] == "B:2"


def test_confirmed_cleared_when_last_tag_w_diverges():
    d = {
        "last_tag_w": "E9CT1",
        "live_struct_w": "B2_Confirmed",
        "lsw_latch": "",
        "lsw_iso_week": "",
        "lsw_sticky_confirmed": "",
        "cycle_last_bar_key_w": "k",
        "lsw_eod_key": "",
        "lsw_prev_ltp": 0.0,
        "lsw_ge9": 0,
        "lsw_e9ct_touch": 0,
        "lsw_under9_streak": 0,
        "cycle_state_w": 1,
        "b_count_w": 2,
        "e9t_count_w": 1,
        "e21c_count_w": 0,
        "ltp": 50.0,
    }
    update_live_struct_w_row(d, None, 10, _ist(2026, 5, 2, 10, 0))
    assert d["live_struct_w"] == ""
    assert d.get("lsw_sticky_confirmed") == ""


def test_eod_key_prevents_double_reconcile_same_truth():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    d["last_tag_w"] = "B2"
    d["cycle_last_bar_key_w"] = "FIXED_KEY"
    reconcile_live_struct_w(d, _ist(2026, 5, 1, 17, 10))
    assert d["live_struct_w"] == "B2_Confirmed"
    d["live_struct_w"] = "B2_Breakout_Live_Watch"
    d["lsw_latch"] = "B:2"
    d["lsw_iso_week"] = "2026-W18"
    reconcile_live_struct_w(d, _ist(2026, 5, 1, 18, 0))
    assert d["live_struct_w"] == "B2_Breakout_Live_Watch"
    assert d["lsw_latch"] == "B:2"


def test_clear_lsw_session():
    d = _base_row_b2_watch(_ist(2026, 4, 27, 10, 0))
    _clear_lsw_session(d)
    assert d["live_struct_w"] == "" and d["lsw_latch"] == ""
