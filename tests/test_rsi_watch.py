from datetime import datetime, timedelta

import rsi_watch


def _candles(closes, start=datetime(2024, 1, 1), step=timedelta(days=1)):
    return [{"date": start + i * step, "close": c, "high": c + 1, "low": c - 1}
            for i, c in enumerate(closes)]


def test_rsi_edges():
    assert rsi_watch.rsi([1.0] * 14) is None
    assert rsi_watch.rsi(list(range(30))) == 100
    assert rsi_watch.rsi(list(range(30, 0, -1))) == 0
    assert rsi_watch.rsi([5.0] * 30) == 50


def test_rsi_equal_gains_and_losses():
    assert rsi_watch.rsi([10, 11] * 7 + [10]) == 50


def test_weekly_closes_take_last_day_of_each_week():
    # 1 Jan 2024 is a Monday
    assert rsi_watch.weekly_closes(_candles(range(10))) == [6, 9]


def test_falling_stock_is_flagged_on_every_timeframe():
    daily = _candles([1000 - i for i in range(300)])
    row = rsi_watch.evaluate("X", daily, daily[-40:], rsi_watch.DEFAULT_THRESHOLDS)
    assert row["flags"] == ["weekly", "daily", "intraday"]
    assert row["vs_200dma_pct"] < 0
    assert row["atr_below_20dma"] > 0


def test_short_history_is_not_flagged():
    row = rsi_watch.evaluate("X", _candles([10, 9, 8]), [], rsi_watch.DEFAULT_THRESHOLDS)
    assert row["flags"] == []
    assert row["rsi_weekly"] is None


def test_rank_in_history():
    assert rsi_watch.rank_in_history([50.0] * 52) is None  # 51 earlier weeks
    assert rsi_watch.rank_in_history(list(range(100, 0, -1))) == 0
    assert rsi_watch.rank_in_history(list(range(100))) == 100
    assert rsi_watch.rank_in_history([20.0] * 5 + [60.0] * 95 + [30.0]) == 5


def test_clean_thresholds_ignores_junk():
    out = rsi_watch.clean_thresholds({"weekly": "40", "daily": "abc", "intraday": 500})
    assert out == {"weekly": 40.0, "daily": 30.0, "intraday": 30.0}
