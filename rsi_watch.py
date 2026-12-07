"""
RSI oversold check for the user's own watchlist. Runs only when asked (a
button on /rsi-watch), places no orders and stores no results.

The maths is plain Python on lists so it can be unit-tested without pandas
or Kite; run_check() is the only part that talks to Kite.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger("atrx.rsi_watch")

IST = ZoneInfo("Asia/Kolkata")

RSI_PERIOD = 14
RANK_WEEKS = 104  # weekly RSI is ranked against up to this many earlier weeks
MIN_RANK_WEEKS = 52  # less history than this gives no rank
DAILY_CALENDAR_DAYS = 800  # ~110 weekly bars, enough to warm up weekly RSI
# interval -> calendar days of history (enough bars to warm up RSI(14))
INTRADAY_INTERVALS = {"5minute": 10, "15minute": 30, "60minute": 90}
DEFAULT_INTERVAL = "15minute"
DEFAULT_THRESHOLDS = {"weekly": 35.0, "daily": 30.0, "intraday": 30.0}
MAX_SYMBOLS_PER_CALL = 10  # 2 Kite calls each, well inside Vercel's 60 s
_REQUEST_GAP_S = 0.34  # Kite historical API: 3 requests/second


def rsi_series(closes: list[float], period: int = RSI_PERIOD) -> list[float]:
    """Wilder's RSI at every close that has enough history, oldest first."""
    if len(closes) <= period:
        return []
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gain = sum(max(c, 0) for c in changes[:period]) / period
    loss = sum(max(-c, 0) for c in changes[:period]) / period

    def value():
        if loss == 0:
            return 50.0 if gain == 0 else 100.0
        return 100 - 100 / (1 + gain / loss)

    out = [value()]
    for c in changes[period:]:
        gain = (gain * (period - 1) + max(c, 0)) / period
        loss = (loss * (period - 1) + max(-c, 0)) / period
        out.append(value())
    return out


def rsi(closes: list[float], period: int = RSI_PERIOD) -> float | None:
    """RSI of the last close, or None with too little data."""
    series = rsi_series(closes, period)
    return series[-1] if series else None


def rank_in_history(series: list[float]) -> float | None:
    """% of the earlier values (up to RANK_WEEKS) at or below the latest one.
    Low = the stock has rarely been this weak by its own standards."""
    past = series[:-1][-RANK_WEEKS:]
    if len(past) < MIN_RANK_WEEKS:
        return None
    return 100 * sum(v <= series[-1] for v in past) / len(past)


def weekly_closes(daily: list[dict]) -> list[float]:
    """Last close of each ISO week; the current week uses the latest close."""
    weeks: dict[tuple[int, int], float] = {}
    for c in daily:  # oldest first
        year, week, _ = c["date"].isocalendar()
        weeks[(year, week)] = c["close"]
    return list(weeks.values())


def daily_context(daily: list[dict]) -> dict:
    """Supporting metrics: Bollinger %B(20, 2), distance from the 200-day
    average, and how many ATR(14) the close sits below the 20-day average."""
    closes = [c["close"] for c in daily]
    out = {"percent_b": None, "vs_200dma_pct": None, "atr_below_20dma": None}
    if len(closes) >= 20:
        window = closes[-20:]
        mean = sum(window) / 20
        sd = (sum((x - mean) ** 2 for x in window) / 20) ** 0.5
        if sd > 0:
            out["percent_b"] = (closes[-1] - (mean - 2 * sd)) / (4 * sd)
        ranges = [
            max(c["high"] - c["low"], abs(c["high"] - p["close"]), abs(c["low"] - p["close"]))
            for p, c in zip(daily[-15:], daily[-14:])
        ]
        atr = sum(ranges) / len(ranges)
        if atr > 0:
            out["atr_below_20dma"] = (mean - closes[-1]) / atr
    if len(closes) >= 200:
        dma = sum(closes[-200:]) / 200
        out["vs_200dma_pct"] = (closes[-1] / dma - 1) * 100
    return out


def evaluate(symbol: str, daily: list[dict], intraday: list[dict], thresholds: dict) -> dict:
    """One result row. `flags` lists the timeframes at or under their threshold."""
    weekly = rsi_series(weekly_closes(daily))
    rank = rank_in_history(weekly)
    values = {
        "weekly": weekly[-1] if weekly else None,
        "daily": rsi([c["close"] for c in daily]),
        "intraday": rsi([c["close"] for c in intraday]),
    }
    flags = [k for k, v in values.items() if v is not None and v <= thresholds[k]]
    latest = intraday or daily
    row = {
        "symbol": symbol,
        "status": "ok" if daily else "no_data",
        "price": latest[-1]["close"] if latest else None,
        "last_candle": latest[-1]["date"].isoformat() if latest else None,
        "flags": flags,
        "weekly_rank": None if rank is None else round(rank),
        **{f"rsi_{k}": None if v is None else round(v, 1) for k, v in values.items()},
    }
    row.update({k: None if v is None else round(v, 2) for k, v in daily_context(daily).items()})
    return row


def clean_thresholds(raw: dict | None) -> dict:
    out = dict(DEFAULT_THRESHOLDS)
    for key in out:
        try:
            value = float((raw or {}).get(key))
        except (TypeError, ValueError):
            continue
        if 0 < value < 100:
            out[key] = value
    return out


def run_check(kite, symbols: list[str], interval: str = DEFAULT_INTERVAL,
              thresholds: dict | None = None, exchange: str = "NSE") -> list[dict]:
    """Fetches daily and intraday candles per symbol and evaluates them. A
    failure on one symbol is reported on its row, not raised."""
    if interval not in INTRADAY_INTERVALS:
        raise ValueError(f"interval must be one of {', '.join(INTRADAY_INTERVALS)}")
    if len(symbols) > MAX_SYMBOLS_PER_CALL:
        raise ValueError(f"at most {MAX_SYMBOLS_PER_CALL} symbols per call")
    thresholds = clean_thresholds(thresholds)
    tokens = {r["tradingsymbol"]: r["instrument_token"] for r in kite.instruments(exchange)}
    now = datetime.now(IST).replace(tzinfo=None)  # Vercel runs in UTC
    last_request = 0.0

    def fetch(token, days, candle_interval):
        nonlocal last_request
        time.sleep(max(0.0, last_request + _REQUEST_GAP_S - time.monotonic()))
        last_request = time.monotonic()
        return kite.historical_data(token, now - timedelta(days=days), now, candle_interval)

    rows = []
    for symbol in symbols:
        token = tokens.get(symbol)
        if token is None:
            rows.append({"symbol": symbol, "status": "not_found", "flags": []})
            continue
        try:
            daily = fetch(token, DAILY_CALENDAR_DAYS, "day")
            intraday = fetch(token, INTRADAY_INTERVALS[interval], interval)
        except Exception as e:
            logger.error("History fetch failed for %s: %s", symbol, e)
            rows.append({"symbol": symbol, "status": "fetch_failed", "error": str(e), "flags": []})
            continue
        rows.append(evaluate(symbol, daily, intraday, thresholds))
    return rows
