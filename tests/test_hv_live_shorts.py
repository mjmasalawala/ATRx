"""hv_live.live_snapshot with the short side: a Trend-down day shows the
short card and logs the signal with side / room in its metrics; any other
day keeps the long card. Kite and the DB are fakes."""

import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hv_live
from hv_config import HVConfig
from tests.test_hv_shorts import NOW, bounce_day
from tests.test_hv_signals import CTX, _dip_day


class FakeDB:
    def __init__(self):
        self.recorded = []

    def load_watch_context(self, d):
        return {"ABC": {"instrument_token": 1, "context": CTX}}

    def load_hv_day(self, d):
        return {"focus": []}

    def list_hv_positions(self, *a, **k):
        return []

    def list_hv_signals(self, *a, **k):
        return []

    def record_hv_signal(self, sig):
        self.recorded.append(sig)
        return len(self.recorded)

    def save_hv_signal_target_status(self, updates):
        pass


class NoPacer:
    def wait(self):
        pass


def snapshot(monkeypatch, bars, now, cfg=None):
    db = FakeDB()
    monkeypatch.setattr(hv_live, "db_store", db)
    monkeypatch.setattr(hv_live, "_Pacer", NoPacer)
    monkeypatch.setattr(hv_live, "now_ist", lambda: now)
    monkeypatch.setattr(hv_live, "get_quotes", lambda kite, syms, extra: {})
    monkeypatch.setattr(hv_live, "fetch_candles", lambda *a, **k: bars)
    snap = hv_live.live_snapshot(object(), cfg or HVConfig(), ["ABC"], [])
    return snap, db


def test_trend_down_day_shows_the_short_card_and_logs_a_short_signal(monkeypatch):
    snap, db = snapshot(monkeypatch, bounce_day(), NOW)
    card = snap["cards"]["ABC"]
    assert card["side"] == "short" and card["stage"] == "entry" and card["suggestion"]["ok"]
    assert card["metrics"]["atr"] > 0                       # the card carries the ATR it was computed with
    rec = [r for r in db.recorded if r["stage"] == "entry"]
    assert len(rec) == 1
    m = rec[0]["metrics"]
    assert m["side"] == "short" and m["room_r"] < 1.5 and m["suggestion_ok"] is True
    assert rec[0]["target"] < rec[0]["entry"] < rec[0]["stop"]
    assert rec[0]["episode"].startswith("S")


def test_other_days_keep_the_long_card(monkeypatch):
    snap, db = snapshot(monkeypatch, _dip_day(), datetime(2026, 10, 22, 9, 40, 5))
    card = snap["cards"]["ABC"]
    assert card["side"] == "long" and card["stage"] == "entry"
    rec = db.recorded[-1]
    assert (rec["metrics"] or {}).get("side") is None and rec["target"] > rec["entry"] > rec["stop"]


def test_enforced_room_rule_marks_the_logged_short_as_rejected(monkeypatch):
    from hv_signals import is_rejected
    snap, db = snapshot(monkeypatch, bounce_day(), NOW, HVConfig(short_room_enforce=True))
    rec = [r for r in db.recorded if r["stage"] == "entry"][0]
    assert rec["metrics"]["suggestion_ok"] is False
    assert is_rejected({"stage": "entry", "metrics": rec["metrics"], "entry": rec["entry"], "target": rec["target"]})


def test_pick_side_prefers_the_setup_further_along_and_the_held_side():
    long_ = {"stage": "stretched", "day_type": {"state": "Range"}}
    short = {"stage": "armed", "day_type": {"state": "Range"}}
    assert hv_live._pick_side(long_, short, None) is short
    assert hv_live._pick_side(short, long_, None) is short
    assert hv_live._pick_side(long_, short, "long") is long_ and hv_live._pick_side(long_, short, "short") is short


def test_pick_side_ties_go_to_the_long_unless_the_day_is_trend_down():
    flat = {"stage": "watching"}
    assert hv_live._pick_side({**flat, "day_type": {"state": "Range"}}, flat, None)["stage"] == "watching"
    long_td = {"stage": "blocked", "day_type": {"state": "Trend down"}}
    short = {"stage": "watching", "day_type": {"state": "Trend down"}, "side": "short"}
    assert hv_live._pick_side(long_td, short, None) is short          # dip-buys are blocked there
    long_r = {"stage": "watching", "day_type": {"state": "Range"}}
    assert hv_live._pick_side(long_r, short, None) is long_r


def test_a_short_on_a_range_day_reaches_the_live_card(monkeypatch):
    from tests.test_hv_shorts import range_day_bounce
    snap, db = snapshot(monkeypatch, range_day_bounce(), NOW)
    card = snap["cards"]["ABC"]
    assert card["day_type"]["state"] == "Range"
    assert card["side"] == "short" and card["stage"] in ("stretched", "armed", "entry")


def test_both_sides_armed_or_better_is_a_conflict_with_no_trade():
    for sl, ss in (("armed", "armed"), ("entry", "armed"), ("armed", "entry"), ("entry", "entry")):
        long_ = {"stage": sl, "day_type": {"state": "Range"}, "reasons": [], "suggestion": {"ok": True}}
        short = {"stage": ss, "day_type": {"state": "Range"}, "reasons": [], "suggestion": {"ok": True}}
        card = hv_live._pick_side(long_, short, None)
        assert card["stage"] == "blocked" and card["conflict"] is True and card["suggestion"] is None
        assert hv_live.CONFLICT_REASON in card["reasons"]


def test_one_side_armed_and_the_other_only_stretched_is_not_a_conflict():
    long_ = {"stage": "stretched", "day_type": {"state": "Range"}}
    short = {"stage": "entry", "day_type": {"state": "Range"}}
    assert hv_live._pick_side(long_, short, None) is short


def test_a_held_side_ignores_the_conflict_check():
    long_ = {"stage": "entry", "day_type": {"state": "Range"}}
    short = {"stage": "entry", "day_type": {"state": "Range"}}
    assert hv_live._pick_side(long_, short, "short") is short
