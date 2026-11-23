"""hv_shorts.py -- the intraday short side ("sell the bounce" on a Trend-down
day): detector, room rule (shadow mode), position prompts, scoring, replay and
the room analysis. Synthetic candles, no DB or Kite."""

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hv_config import HVConfig
from hv_shorts import (evaluate_short, manage_short_position, replay_short_day, room_summary,
                       score_signal_short)
from hv_signals import is_rejected, target_status
from tests.test_hv_signals import CTX, V

T0 = datetime(2026, 10, 22, 9, 15)
NOW = datetime(2026, 10, 22, 10, 6, 5)


def mk(i, o, h, l, c, v):
    return {"ts": T0 + timedelta(minutes=i), "open": o, "high": h, "low": l, "close": c, "volume": v}


def slide(n=40):
    """Opens flat at 425, then a steady heavy-volume slide that holds under the opening range."""
    bars = [mk(i, 425, 425.4, 424.6, 425, V // 5) for i in range(5)]
    p = 424.0
    for i in range(5, n):
        bars.append(mk(i, p, p + 0.2, p - 0.6, p - 0.4, V))
        p -= 0.4
    return bars


def bounce_day():
    """The slide, a heavy bounce 410 -> ~417.5, a quiet bar with a long upper
    wick (high 420.8), then a close below the prior bar's low at 10:05."""
    bars = slide()
    px = 410.0
    for k in range(40, 45):
        bars.append(mk(k, px, px + 1.6, px - 0.1, px + 1.5, V // 2))
        px += 1.5
    for k in range(45, 50):
        hi = 420.8 if k == 46 else px + 0.3
        bars.append(mk(k, px, hi, px - 0.2, px - 0.1 if k == 49 else px, V // 10))
    bars.append(mk(50, px - 0.1, px, px - 1.5, px - 1.4, V // 10))
    return bars


def ev(bars=None, cfg=None, nifty=None, now=NOW, **kw):
    return evaluate_short(bars or bounce_day(), CTX, None, nifty, cfg or HVConfig(), now, **kw)


# ------------------------------------------------------------ detector

def test_a_steady_slide_is_not_a_bounce():
    e = evaluate_short(slide(), CTX, None, None, HVConfig(), datetime(2026, 10, 22, 9, 55, 5))
    assert e["day_type"]["state"] == "Trend down"
    assert e["stage"] == "watching" and e["side"] == "short"


def test_full_short_setup_gives_an_entry_with_stop_above_and_target_below():
    e = ev()
    assert e["stage"] == "entry" and e["episode"].startswith("S")
    s = e["suggestion"]
    assert s["side"] == "short" and s["ok"]
    assert s["stop"] > s["entry"] > s["target"]
    assert set(e["metrics"]["exhaustion"]) >= {"volume", "wick"}
    assert e["metrics"]["confirmation"] == "close below prior low"
    # the stop sits just above the bounce high (420.8)
    assert 420.8 < s["stop"] <= 421.2
    # fixed 1.5R target: net reward / risk per share == 1.5
    assert abs(s["net_rr"] - 1.5) < 0.02
    # risk-based size: about 1R (500)
    assert 450 <= s["risk_amount"] <= 500


def range_day_bounce():
    """A Range day (price keeps crossing VWAP), then a bounce with the same exhaustion and a turn down."""
    bars = [mk(i, 425, 425.6, 424.4, 425 + (0.8 if i % 4 < 2 else -0.8), V // 5) for i in range(40)]
    px = 417.0
    for k in range(40, 45):
        bars.append(mk(k, px, px + 1.6, px - 0.1, px + 1.5, V // 2))
        px += 1.5
    for k in range(45, 50):
        hi = px + 3.3 if k == 46 else px + 0.3
        bars.append(mk(k, px, hi, px - 0.2, px - 0.1 if k == 49 else px, V // 10))
    bars.append(mk(50, px - 0.1, px, px - 1.5, px - 1.4, V // 10))
    return bars


def test_a_stock_can_set_up_a_short_on_a_range_day():
    e = evaluate_short(range_day_bounce(), CTX, None, None, HVConfig(), NOW)
    assert e["day_type"]["state"] == "Range"
    assert e["stage"] in ("stretched", "armed", "entry")        # no Trend-down gate any more
    assert e["reasons"] == [] or all("Trend-down" not in r for r in e["reasons"])


def test_nifty_trending_up_no_longer_blocks_a_short():
    e = ev(nifty={"state": "Trend up"})
    assert e["stage"] == "entry" and "Nifty trending up" not in e["reasons"]


def test_no_new_short_after_the_cutoff_and_none_before_the_open_window():
    late = evaluate_short(bounce_day(), CTX, None, None, HVConfig(), datetime(2026, 10, 22, 14, 31))
    assert late["stage"] == "closed" and "14:30" in late["reasons"][0]
    custom = ev(cfg=HVConfig(short_entry_end="10:00"))
    assert custom["stage"] == "closed"
    early = evaluate_short(bounce_day()[:3], CTX, None, None, HVConfig(), datetime(2026, 10, 22, 9, 18, 5))
    assert early["stage"] == "watching"


def test_no_context_or_bars():
    assert "Start watch" in evaluate_short([], None, None, None, HVConfig(), NOW)["reasons"][0]
    assert "first 1-minute bar" in evaluate_short([], CTX, None, None, HVConfig(), NOW)["reasons"][0]


def test_upper_circuit_check_fails_the_suggestion():
    q = {"last_price": 416.0, "upper_circuit": 428.0, "lower_circuit": 380.0, "prev_close": 425.0}   # 2.9% to the upper limit
    e = ev(bars=bounce_day(), cfg=HVConfig(min_band_pct=0.5))
    e2 = evaluate_short(bounce_day(), CTX, q, None, HVConfig(min_band_pct=0.5), NOW)
    assert e["suggestion"]["ok"]
    assert not e2["suggestion"]["ok"] and any("upper circuit" in f for f in e2["suggestion"]["fails"])


# --------------------------------------------------- room rule (shadow)

def test_room_is_measured_but_does_not_block_in_shadow_mode():
    e = ev()
    s = e["suggestion"]
    assert 0 < s["room_r"] < 1.5 and s["room_ok"] is False and s["room_enforced"] is False
    assert s["ok"] and s["fails"] == []                       # shadow: not enforced
    assert e["metrics"]["room_r"] == s["room_r"] and e["metrics"]["room_ok"] is False


def test_room_rule_blocks_the_signal_when_enforced():
    e = ev(cfg=HVConfig(short_room_enforce=True))
    s = e["suggestion"]
    assert not s["ok"] and s["room_enforced"]
    assert any("room to the day's low" in f for f in s["fails"])


def test_enforced_room_rule_passes_when_there_is_room():
    e = ev(cfg=HVConfig(short_room_enforce=True, short_room_r=0.5))
    assert e["suggestion"]["ok"] and e["suggestion"]["room_ok"]


# ---------------------------------------------------------- in a trade

POS = {"avg_entry": 416.1, "open_qty": 86, "entry_qty": 86, "planned_stop": 421.05,
       "opened_at": datetime(2026, 10, 22, 10, 5)}


def manage(price, now=datetime(2026, 10, 22, 10, 30), nifty=None, extra_checks=None):
    bars = bounce_day()
    e = {"metrics": {"price": price, "vwap": 418.0}, "checks": extra_checks or {}}
    return manage_short_position(POS, bars, e, nifty, HVConfig(), now)


def test_short_r_and_target_are_measured_downward():
    out = manage(416.1 - 5.0)
    assert out["r_now"] > 0.7
    assert out["target_price"] < 410 and out["stop_dist_pct"] > 0
    assert out["to_target_pct"] < 0


def test_prompts_at_plus_one_r_and_at_the_target():
    mid = manage(409.0)
    assert any(p["kind"] == "move_stop" for p in mid["prompts"]) and not any(p["kind"] == "cover" for p in mid["prompts"])
    done = manage(405.0)
    assert any(p["kind"] == "cover" for p in done["prompts"])


def test_warnings_for_vwap_reclaim_nifty_upper_circuit_and_flat_by():
    bars = bounce_day()
    bars.append(mk(51, 415, 419.5, 414.9, 419.0, V // 10))
    bars.append(mk(52, 419.0, 419.4, 418.8, 419.2, V // 10))
    bars += [mk(i, 419.2, 419.4, 418.9, 419.1, V // 10) for i in range(53, 56)]
    e = {"metrics": {"price": 419.0, "vwap": 417.0}, "checks": {"upper_band_pct": 1.0}}
    out = manage_short_position(POS, bars, e, {"state": "Trend up"}, HVConfig(), datetime(2026, 10, 22, 15, 0))
    text = " | ".join(out["warnings"])
    assert "above VWAP" in text and "Nifty is trending up" in text and "upper circuit" in text
    assert "cover everything now" in text


def test_no_time_stop_for_shorts_either():
    out = manage(416.0, now=datetime(2026, 10, 22, 13, 0))
    assert not any("Time stop" in w for w in out["warnings"])


# ------------------------------------------------------------- scoring

SIG = {"signal_at": datetime(2026, 10, 22, 10, 6), "entry": 416.1, "stop": 421.05, "target": 406.6, "side": "short"}


def after(rows):
    """rows: (low, high) per minute starting at the signal."""
    return [{"ts": SIG["signal_at"] + timedelta(minutes=i), "open": h, "high": h, "low": l, "close": l, "volume": 1}
            for i, (l, h) in enumerate(rows)]


def test_score_short_target_stop_and_both_in_one_bar():
    hit = score_signal_short(SIG, after([(415.0, 416.3), (410.0, 415.0), (406.0, 410.0)]), HVConfig())
    assert hit["outcome"] == "target" and hit["outcome_r"] > 1.4 and hit["mfe_r"] >= 1.5
    stop = score_signal_short(SIG, after([(415.5, 416.3), (415.0, 421.5)]), HVConfig())
    assert stop["outcome"] == "stop" and stop["outcome_r"] == -1.0
    both = score_signal_short(SIG, after([(415.5, 416.3), (405.0, 422.0)]), HVConfig())
    assert both["outcome"] == "stop"


def test_score_short_not_filled_and_timeout():
    missed = score_signal_short(SIG, after([(414.0, 415.5), (413.0, 415.0), (412.0, 415.0)]), HVConfig())
    assert missed["outcome"] == "not_filled"
    assert score_signal_short(SIG, after([(415.0, 416.3)] * 5), HVConfig())["outcome"] is None   # window not over
    full = score_signal_short(SIG, after([(415.0, 416.3)] * 31), HVConfig())
    assert full["outcome"] == "timeout"


# -------------------------------------------- target status / rejected

def test_target_status_for_a_short_is_reached_on_a_low():
    sig = {"signal_at": datetime(2026, 10, 22, 10, 6), "target": 406.6, "side": "short"}
    close = datetime(2026, 10, 22, 15, 30)
    bars = after([(415.0, 416.3), (406.5, 410.0)])
    assert target_status(sig, bars, None, datetime(2026, 10, 22, 11, 0), close)["status"] == "hit"
    assert target_status(sig, after([(415.0, 430.0)]), None, datetime(2026, 10, 22, 11, 0), close) is None  # a high does not count
    assert target_status(sig, [], 406.0, datetime(2026, 10, 22, 11, 0), close)["status"] == "hit"


def test_short_signal_with_target_above_entry_is_rejected():
    short = {"stage": "entry", "metrics": {"side": "short"}, "entry": 416.1, "target": 420.0}
    assert is_rejected(short)
    assert not is_rejected({**short, "target": 406.6})
    assert not is_rejected({"stage": "entry", "metrics": {}, "entry": 416.1, "target": 420.0})  # a long: fine


# ------------------------------------------------------------- replay

def test_replay_short_day_finds_and_scores_the_signal_with_room_in_the_metrics():
    bars = bounce_day()
    # price keeps falling after the signal, through the 1.5R target
    bars.append(mk(51, 416.0, 416.3, 414.9, 415.0, V // 10))     # trades up to the 416.1 limit: filled
    p = 414.5
    for i in range(52, 80):
        bars.append(mk(i, p, p + 0.3, p - 1.0, p - 0.8, V // 10))
        p -= 0.8
    signals = replay_short_day(bars, CTX, [], HVConfig())
    assert len(signals) == 1
    sig = signals[0]
    assert sig["side"] == "short" and sig["episode"].startswith("S")
    assert sig["outcome"] == "target" and sig["outcome_r"] > 1.4
    assert sig["metrics"]["side"] == "short" and sig["metrics"]["room_r"] < 1.5   # kept: the rule is only in shadow


def test_replay_short_day_drops_room_failures_when_enforced():
    bars = bounce_day() + [mk(51, 415, 415.2, 414, 414.1, V // 10)]
    assert replay_short_day(bars, CTX, [], HVConfig(short_room_enforce=True)) == []


# ------------------------------------------------------- room analysis

def row(room, outcome, r, mfe, ok=True):
    return {"stage": "entry", "outcome": outcome, "outcome_r": r, "mfe_r": mfe,
            "metrics": {"side": "short", "room_r": room, "suggestion_ok": ok}}


def test_room_summary_buckets_and_what_the_rule_would_have_skipped():
    rows = [row(0.6, "stop", -1.0, 0.2), row(0.8, "timeout", 0.3, 1.2), row(1.2, "target", 1.5, 1.6),
            row(1.3, "stop", -1.0, 0.4), row(2.0, "target", 1.5, 1.7), row(3.0, "target", 1.5, 2.0),
            row(1.4, "timeout", 0.9, 1.1),
            {"stage": "entry", "outcome": "target", "outcome_r": 1.5, "mfe_r": 2, "metrics": {}},          # a long
            row(2.5, "target", 1.5, 2.0, ok=False)]                                                    # rejected
    s = room_summary(rows)
    assert s["room_r"] == 1.5
    assert s["buckets"]["under 1R"]["signals"] == 2 and s["buckets"]["1R to 1.5R"]["signals"] == 3
    assert s["buckets"]["1.5R and over"]["signals"] == 2
    assert s["kept"]["signals"] == 2 and s["kept"]["avg_r"] == 1.5
    assert s["skipped"]["signals"] == 5 and s["skipped"]["total_r"] == 0.7
    # skipped signals that got to 1R but did not hit the 1.5R target: the profit the rule would give up
    assert s["skipped"]["reached_1r_not_target"] == 2
    assert room_summary([{"stage": "entry", "metrics": {}}]) is None


def test_signal_summary_carries_the_room_analysis():
    from hv_signals import signal_summary
    s = signal_summary([row(2.0, "target", 1.5, 2.0)], room_r=1.5)
    assert s["short_room"]["kept"]["signals"] == 1


def test_room_summary_splits_by_day_type():
    rows = [{**row(2.0, "target", 1.5, 2.0), "day_type": "Range"},
            {**row(0.5, "stop", -1.0, 0.1), "day_type": "Trend up"},
            {**row(1.7, "target", 1.5, 1.8), "day_type": "Trend up"}]
    s = room_summary(rows)
    assert s["by_day_type"]["Range"]["signals"] == 1 and s["by_day_type"]["Trend up"]["signals"] == 2
    assert s["by_day_type"]["Trend up"]["total_r"] == 0.5
