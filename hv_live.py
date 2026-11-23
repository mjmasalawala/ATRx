"""
Kite/DB plumbing for the High Volatility live tab: Start watch (pre-open
context per stock), the live snapshot (quotes + 1-minute candles -> each
card's stage, suggestion and risk state), scoring the day's signals and
replaying past sessions. The rules themselves live in hv_signals.py and
hv_risk.py (pure, unit-tested); this module only fetches and stores.
"""

from __future__ import annotations

import logging
import time as time_module
from datetime import date, datetime, time as dt_time, timedelta

from kiteconnect import KiteConnect

import db_store
from hv_config import HVConfig
from hv_journal import build_journal
from hv_risk import day_state, entry_blockers, period_state, to_ist_naive
from hv_screener import EXCHANGE, IST, get_quotes, today_ist
from hv_signals import (build_context, evaluate, manage_position, nifty_state, replay_day, resample,
                        score_signal, target_status, is_rejected, is_second_leg, repeat_reason)
from hv_shorts import evaluate_short, manage_short_position, replay_short_day, score_signal_short
from screener import resolve_tokens

logger = logging.getLogger("atrx.hv")

NIFTY_SYMBOL = "NIFTY 50"
NIFTY_KEY = f"{EXCHANGE}:{NIFTY_SYMBOL}"
_MIN_REQUEST_INTERVAL = 1.0 / 3.0   # Kite historical: 3 requests a second
_TIME_BUDGET_SECONDS = 42           # Vercel Hobby stops a function at 60 s
EVENT_TAGS = ("results", "news")


class _Pacer:
    """Spaces Kite historical calls to the 3/s limit."""

    def __init__(self):
        self.next_at = time_module.monotonic()

    def wait(self):
        delay = self.next_at - time_module.monotonic()
        if delay > 0:
            time_module.sleep(delay)
        self.next_at = time_module.monotonic() + _MIN_REQUEST_INTERVAL


def fetch_candles(kite: KiteConnect, token: int, start: datetime, end: datetime, interval: str) -> list[dict]:
    """Kite candles as dicts with naive IST `ts` (bar start)."""
    raw = kite.historical_data(instrument_token=token, from_date=start, to_date=end, interval=interval)
    out = []
    for c in raw:
        ts = c["date"]
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts)
        if ts.tzinfo is not None:
            ts = ts.astimezone(IST).replace(tzinfo=None)
        out.append({"ts": ts, "open": float(c["open"]), "high": float(c["high"]), "low": float(c["low"]),
                    "close": float(c["close"]), "volume": float(c.get("volume") or 0)})
    return out


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=IST)


# ------------------------------------------------------------- start watch

def start_watch(kite: KiteConnect, cfg: HVConfig, symbols: list[str]) -> dict:
    """Builds and stores today's context (levels, ATR, time-of-day volume)
    for each symbol plus Nifty's token. Returns {ready, failed, pending}."""
    started = time_module.monotonic()
    today = today_ist()
    tokens = resolve_tokens(kite, symbols + [NIFTY_SYMBOL])
    end = now_ist()
    begin = end - timedelta(days=cfg.history_calendar_days)
    pacer, rows, failed, pending = _Pacer(), [], {}, []
    for sym in symbols:
        if sym not in tokens:
            failed[sym] = "symbol not found on NSE"
            continue
        if time_module.monotonic() - started > _TIME_BUDGET_SECONDS:
            pending.append(sym)
            continue
        pacer.wait()
        try:
            ctx = build_context(fetch_candles(kite, tokens[sym], begin, end, "5minute"), today)
        except Exception as e:
            failed[sym] = f"history fetch failed: {e}"
            continue
        if ctx is None:
            failed[sym] = "fewer than 3 sessions of 5-minute history"
            continue
        rows.append({"symbol": sym, "instrument_token": tokens[sym], "context": ctx})
    if NIFTY_SYMBOL in tokens:
        rows.append({"symbol": NIFTY_SYMBOL, "instrument_token": tokens[NIFTY_SYMBOL], "context": {}})
    if rows:
        db_store.save_watch_context(today, rows)
    return {"ready": [r["symbol"] for r in rows if r["symbol"] != NIFTY_SYMBOL], "failed": failed,
            "pending": pending}


# ----------------------------------------------------------- live snapshot

def _position_view(p: dict) -> dict:
    s = p["summary"]
    entries = [f for f in p["fills"] if f["kind"] == "entry"]
    return {"avg_entry": s["avg_entry"], "open_qty": s["open_qty"], "entry_qty": s["entry_qty"],
            "entry_fills": len(entries), "planned_stop": p.get("planned_stop"),
            "risk_amount": p.get("risk_amount"),
            "opened_at": to_ist_naive(min(f["filled_at"] for f in entries)) if entries else None}


def risk_snapshot(cfg: HVConfig, now: datetime) -> tuple[dict, dict, list[dict]]:
    """(day_state, period_state, today's positions) from the journal."""
    today = now.date()
    positions = build_journal(db_store.list_hv_positions(today - timedelta(days=62)), cfg)["positions"]
    period = period_state(positions, cfg, today)
    todays = [p for p in positions if p["trade_date"] == today.isoformat()]
    day = day_state(todays, cfg, now, one_r=cfg.one_r * period["size_mult"])
    if period["monthly_stop"] and not day["lockout"]:
        day["lockout"] = "monthly drawdown limit -- review the journal before trading again"
    return day, period, todays


TARGET_WINDOW_SESSIONS = 3   # a target reached up to T+3 still counts as a pass
SESSION_CLOSE = dt_time(15, 30)


def _is_trading_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    try:
        return not db_store.is_nse_holiday(d)
    except Exception:
        return True


def target_deadline(trade_date: date) -> datetime:
    """Close of the TARGET_WINDOW_SESSIONS-th trading session after the
    signal's day (T+3) -- the last moment the target can still be reached."""
    d, n = trade_date, 0
    while n < TARGET_WINDOW_SESSIONS:
        d += timedelta(days=1)
        if _is_trading_day(d):
            n += 1
    return datetime.combine(d, SESSION_CLOSE)


def _pending_target_signals(today: date) -> list[dict]:
    """Live signals with a target and no hit / failed status yet, from the
    last two weeks (more than enough for T+3 plus holidays)."""
    return [s for s in db_store.list_hv_signals(today - timedelta(days=14), today, source="live")
            if s["target"] and not (s["metrics"] or {}).get("target_status") and not is_rejected(s)]


def _resolve_targets(today: date, now: datetime, bars: dict, last_prices: dict) -> int:
    """Intraday: marks any pending signal (today's or an earlier one still
    inside its T+3 window) 'hit' the moment today's candles / live price reach
    its target. Never marks 'failed' -- that is the end-of-day sweep's job.
    A symbol without candles is left alone. Returns how many were updated."""
    updates = []
    for s in _pending_target_signals(today):
        if s["symbol"] not in bars:
            continue
        r = target_status({"signal_at": to_ist_naive(s["signal_at"]), "target": s["target"],
                           "side": (s["metrics"] or {}).get("side")}, bars[s["symbol"]],
                          last_prices.get(s["symbol"]), now, datetime.max)
        if r:
            updates.append({"id": s["id"], "patch": {"target_status": r["status"],
                                                     "target_hit_at": r["at"].isoformat(timespec="seconds")}})
    db_store.save_hv_signal_target_status(updates)
    return len(updates)


def sweep_targets(kite: KiteConnect, now: datetime) -> int:
    """End-of-day check of every pending signal from the last sessions, from
    1-minute candles covering the signal's day through today: reached ->
    'hit'; not reached and T+3 has closed -> 'failed'; otherwise it stays
    pending. After the close each signal is swept once a day (marked with
    `target_checked`), so the live refresh doesn't repeat it."""
    today = now.date()
    after_close = now >= datetime.combine(today, SESSION_CLOSE)
    pending = [s for s in _pending_target_signals(today)
               if (s["metrics"] or {}).get("target_checked") != today.isoformat()]
    if not pending:
        return 0
    end = min(now, datetime.combine(today, SESSION_CLOSE))
    by_symbol: dict[str, list[dict]] = {}
    for s in pending:
        by_symbol.setdefault(s["symbol"], []).append(s)
    contexts: dict[str, dict] = {}
    pacer, updates = _Pacer(), []
    for sym, sigs in by_symbol.items():
        first = min(date.fromisoformat(s["trade_date"]) for s in sigs)
        token = None
        for s in sigs:
            c = (contexts.setdefault(s["trade_date"], db_store.load_watch_context(date.fromisoformat(s["trade_date"])))
                 .get(sym))
            if c and c.get("instrument_token"):
                token = c["instrument_token"]
                break
        if not token:
            continue
        pacer.wait()
        try:
            bars = fetch_candles(kite, token, datetime.combine(first, dt_time(9, 15)), end, "minute")
        except Exception as e:
            logger.warning("Target sweep candles failed for %s: %s", sym, e)
            continue
        for s in sigs:
            r = target_status({"signal_at": to_ist_naive(s["signal_at"]), "target": s["target"],
                               "side": (s["metrics"] or {}).get("side")}, bars, None, now,
                              target_deadline(date.fromisoformat(s["trade_date"])))
            if r:
                patch = {"target_status": r["status"]}
                if r.get("at"):
                    patch["target_hit_at"] = r["at"].isoformat(timespec="seconds")
                updates.append({"id": s["id"], "patch": patch})
            elif after_close:
                updates.append({"id": s["id"], "patch": {"target_checked": today.isoformat()}})
    db_store.save_hv_signal_target_status(updates)
    return len(updates)


_STAGE_RANK = {"entry": 3, "armed": 2, "stretched": 1}


CONFLICT_REASON = "long and short setups are both active -- conflicting signals, no trade"


def _pick_side(ev_long: dict, ev_short: dict, held_side: str | None) -> dict:
    """The card to show for a stock. A stock you hold keeps the side you hold
    it on. Otherwise: if BOTH sides are armed or better the signals conflict
    (selling exhaustion down and up at once), so the card is blocked and no
    signal is logged. Else the side whose setup is further along (entry >
    armed > stretched) is shown; with nothing actionable on either side a tie
    goes to the short on a Trend-down day (dip-buys are blocked there), else
    the long."""
    if held_side:
        return ev_short if held_side == "short" else ev_long
    rl, rs = _STAGE_RANK.get(ev_long["stage"], 0), _STAGE_RANK.get(ev_short["stage"], 0)
    if rl >= _STAGE_RANK["armed"] and rs >= _STAGE_RANK["armed"]:
        return {**ev_long, "stage": "blocked", "conflict": True, "suggestion": None,
                "reasons": list(ev_long.get("reasons") or []) + [CONFLICT_REASON]}
    if rs != rl:
        return ev_short if rs > rl else ev_long
    return ev_short if (ev_long.get("day_type") or {}).get("state") == "Trend down" else ev_long


def _prior_entries(today: date) -> dict[str, list[dict]]:
    """Today's stored, non-rejected live entry signals by symbol."""
    out: dict[str, list[dict]] = {}
    try:
        for s in db_store.list_hv_signals(today, today, source="live"):
            if s["stage"] == "entry" and not is_rejected(s) and not is_second_leg(s) and s["entry"] is not None:
                out.setdefault(s["symbol"], []).append(
                    {"entry": s["entry"], "episode": s["episode"],
                     "time": to_ist_naive(s["signal_at"]).strftime("%H:%M")})
    except Exception as e:  # without the history the repeat check is skipped, nothing else changes
        logger.warning("Could not load today's signals for the repeat check: %s", e)
    return out


def _repeat_blocker(ev: dict, priors: list[dict], ctx: dict | None, cfg: HVConfig) -> str | None:
    """A reason to block an armed / entry card that merely repeats an earlier
    entry signal on the same stock today (price within reentry_atr ATRs)."""
    price = ((ev.get("suggestion") or {}).get("entry") if ev.get("stage") == "entry"
             else (ev.get("metrics") or {}).get("price"))
    return repeat_reason(priors, ev.get("episode"), price, (ctx or {}).get("atr") or 0.0, cfg)


def live_snapshot(kite: KiteConnect, cfg: HVConfig, focus: list[str], strip: list[str]) -> dict:
    now = now_ist()
    today = now.date()
    contexts = db_store.load_watch_context(today)
    day_info = db_store.load_hv_day(today)
    tags = {f["symbol"]: f.get("tags") or [] for f in day_info.get("focus") or []}
    symbols = focus + [s for s in strip if s not in focus]

    quotes = get_quotes(kite, symbols, [NIFTY_KEY])
    nifty_quote = quotes.pop(NIFTY_KEY, {})

    session_start = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
    pacer, bars = _Pacer(), {}
    nifty = None
    nifty_ctx = contexts.get(NIFTY_SYMBOL)
    if now >= session_start:
        if nifty_ctx and nifty_ctx["instrument_token"]:
            pacer.wait()
            try:
                nifty = nifty_state(fetch_candles(kite, nifty_ctx["instrument_token"], session_start, now, "minute"), now)
            except Exception as e:
                logger.warning("Nifty candles failed: %s", e)
        for sym in symbols:
            c = contexts.get(sym)
            if not c:
                continue
            pacer.wait()
            try:
                bars[sym] = fetch_candles(kite, c["instrument_token"], session_start, now, "minute")
            except Exception as e:
                logger.warning("1-minute candles failed for %s: %s", sym, e)
                bars[sym] = []

    day, period, todays = risk_snapshot(cfg, now)
    one_r = cfg.one_r * period["size_mult"]
    nifty_down = bool(nifty and nifty["state"] == "Trend down")
    open_by_symbol = {p["symbol"]: p for p in todays if p["summary"]["status"] == "open"}
    prior_entries = _prior_entries(today)

    cards = {}
    for sym in symbols:
        ctx = (contexts.get(sym) or {}).get("context")
        mult = cfg.event_size_mult if any(t in EVENT_TAGS for t in tags.get(sym, [])) else 1.0
        ev = evaluate(bars.get(sym, []), ctx, quotes.get(sym), nifty, cfg, now, one_r=one_r,
                      exposure_left=day["exposure_left"], size_mult=mult)
        # Both sides are evaluated on any day; the card shows the one further along. A stock you
        # already hold keeps the side you hold it on.
        held = open_by_symbol.get(sym)
        ev_short = evaluate_short(bars.get(sym, []), ctx, quotes.get(sym), nifty, cfg, now, one_r=one_r,
                                  exposure_left=day["exposure_left"], size_mult=mult)
        ev = _pick_side(ev, ev_short, held["side"] if held else None)
        ev.setdefault("side", "long")
        ev["size_mult"] = mult * period["size_mult"]
        if held:
            manage = manage_short_position if held["side"] == "short" else manage_position
            ev["position"] = manage(_position_view(held), bars.get(sym, []), ev, nifty, cfg, now)
        elif ev["stage"] in ("armed", "entry"):
            blockers = entry_blockers(sym, day, cfg, nifty_down)
            again = _repeat_blocker(ev, prior_entries.get(sym, []), ctx, cfg)
            if again:
                blockers = blockers + [again]
            if blockers:
                ev["stage"] = "blocked"
                ev["reasons"].extend(blockers)
        holding = sym in open_by_symbol
        # An Entry zone while you already hold the stock is a second-leg setup: logged, flagged
        # `second_leg`, never counted as a fresh entry. Setup armed while holding is just noise.
        if ev["stage"] == "entry" or (ev["stage"] == "armed" and not holding):
            s = ev.get("suggestion") or {}
            signal_at = now.replace(second=0, microsecond=0)
            if s.get("signal_bar"):  # an entry is timed from the end of its confirming bar
                hh, mm = map(int, s["signal_bar"].split(":"))
                signal_at = datetime.combine(today, datetime.min.time()).replace(hour=hh, minute=mm) + timedelta(minutes=1)
            try:
                ev["signal_id"] = db_store.record_hv_signal({
                    "trade_date": today, "symbol": sym, "stage": ev["stage"], "episode": ev["episode"],
                    "signal_at": _aware(signal_at),
                    "day_type": (ev["day_type"] or {}).get("state"),
                    "metrics": {**ev["metrics"], "suggestion_ok": s.get("ok"), "fails": s.get("fails"),
                                **({"second_leg": True} if holding else {})},
                    "entry": s.get("entry"), "stop": s.get("stop"), "target": s.get("target"),
                    "qty": s.get("qty")})
            except Exception as e:  # the log is a record, never a reason to fail the refresh
                logger.warning("Could not record signal for %s: %s", sym, e)
        cards[sym] = ev

    try:  # signal targets reached / missed -- a record, never a reason to fail the refresh
        _resolve_targets(today, now, bars, {sym: (quotes.get(sym) or {}).get("last_price") for sym in symbols})
        if now.time() >= SESSION_CLOSE and _is_trading_day(today):
            sweep_targets(kite, now)
    except Exception as e:
        logger.warning("Could not update signal target status: %s", e)

    return {
        "now": now.isoformat(timespec="seconds"),
        "quotes": quotes,
        "nifty": {**(nifty or {"state": "Range", "detail": "no candles yet"}),
                  "last_price": nifty_quote.get("last_price")},
        "cards": cards,
        "risk": day,
        "period": period,
        "missing_context": [s for s in symbols if s not in contexts],
    }


# --------------------------------------------------------------- scoring

def score_day(kite: KiteConnect, cfg: HVConfig, trade_date: date) -> dict:
    """Scores the day's unscored live signals. An entry signal is scored
    once its 30-minute window has passed; an armed one is 'confirmed' if an
    entry with the same episode followed, else 'no_confirm' after the
    entry window closes."""
    now = now_ist()
    targets = sweep_targets(kite, now)
    signals = [s for s in db_store.list_hv_signals(trade_date, trade_date, source="live") if not s["outcome"]]
    if not signals:
        return {"scored": 0, "targets": targets}
    entries = {(s["symbol"], s["episode"]) for s in signals if s["stage"] == "entry"}
    entries |= {(s["symbol"], s["episode"]) for s in db_store.list_hv_signals(trade_date, trade_date, "live")
                if s["stage"] == "entry"}
    window_closed = now >= datetime.combine(trade_date, datetime.strptime(cfg.entry_end, "%H:%M").time())
    contexts = db_store.load_watch_context(trade_date)
    session_start = datetime.combine(trade_date, datetime.min.time()).replace(hour=9, minute=15)
    session_end = min(now, session_start + timedelta(hours=6, minutes=15))
    pacer, bars, scores = _Pacer(), {}, []
    for s in signals:
        if s["stage"] == "armed":
            if (s["symbol"], s["episode"]) in entries:
                scores.append({"id": s["id"], "outcome": "confirmed"})
            elif window_closed:
                scores.append({"id": s["id"], "outcome": "no_confirm"})
            continue
        if is_rejected(s):
            continue  # the page itself said skip; it is not a result to score
        if s["symbol"] not in bars:
            c = contexts.get(s["symbol"])
            if not c:
                continue
            pacer.wait()
            try:
                bars[s["symbol"]] = fetch_candles(kite, c["instrument_token"], session_start, session_end, "minute")
            except Exception as e:
                logger.warning("Scoring candles failed for %s: %s", s["symbol"], e)
                bars[s["symbol"]] = []
        scorer = score_signal_short if (s["metrics"] or {}).get("side") == "short" else score_signal
        result = scorer({"signal_at": to_ist_naive(s["signal_at"]), "entry": s["entry"],
                         "stop": s["stop"], "target": s["target"]}, bars[s["symbol"]], cfg)
        if result.get("outcome"):
            scores.append({"id": s["id"], **result, "action": None if s["action"] else "lapsed"})
    db_store.save_hv_signal_scores(scores)
    return {"scored": len(scores), "targets": targets}


# ---------------------------------------------------------------- replay

def replay(kite: KiteConnect, cfg: HVConfig, symbol: str) -> dict:
    """Runs the detector over the last ~60 calendar days of 1-minute data
    (Kite's limit per request) for one stock. Each day's context is built
    from the sessions before it, so only days with 10+ earlier sessions are
    replayed. Replaces the stock's earlier replay rows for those days."""
    tokens = resolve_tokens(kite, [symbol, NIFTY_SYMBOL])
    if symbol not in tokens:
        raise ValueError(f"{symbol} not found on NSE")
    today = today_ist()
    end = datetime.combine(today, datetime.min.time())
    begin = end - timedelta(days=59)
    pacer = _Pacer()
    pacer.wait()
    stock = fetch_candles(kite, tokens[symbol], begin, end, "minute")
    nifty = []
    if NIFTY_SYMBOL in tokens:
        pacer.wait()
        nifty = fetch_candles(kite, tokens[NIFTY_SYMBOL], begin, end, "minute")

    by_day: dict[date, list[dict]] = {}
    for b in stock:
        by_day.setdefault(b["ts"].date(), []).append(b)
    nifty_by_day: dict[date, list[dict]] = {}
    for b in nifty:
        nifty_by_day.setdefault(b["ts"].date(), []).append(b)
    days = sorted(by_day)
    five_by_day = {d: resample(by_day[d]) for d in days}

    rows, replayed = [], []
    for i, d in enumerate(days):
        if i < 10 or d >= today:
            continue
        history = [b for prev in days[max(0, i - 20):i] for b in five_by_day[prev]]
        ctx = build_context(history, d)
        if ctx is None:
            continue
        replayed.append(d)
        for sig in (replay_day(by_day[d], ctx, nifty_by_day.get(d, []), cfg)
                    + replay_short_day(by_day[d], ctx, nifty_by_day.get(d, []), cfg)):
            rows.append({**sig, "trade_date": d, "signal_at": _aware(sig["signal_at"])})
    if replayed:
        db_store.replace_hv_replay_signals(symbol, replayed[0], replayed[-1], rows)
    scored = [r for r in rows if r.get("outcome") in ("target", "stop", "timeout")]
    return {
        "symbol": symbol, "days": len(replayed),
        "from": replayed[0].isoformat() if replayed else None,
        "to": replayed[-1].isoformat() if replayed else None,
        "signals": len(rows),
        "short_signals": sum(1 for r in rows if (r.get("metrics") or {}).get("side") == "short"),
        "targets": sum(1 for r in rows if r.get("outcome") == "target"),
        "stops": sum(1 for r in rows if r.get("outcome") == "stop"),
        "avg_r": round(sum(r["outcome_r"] for r in scored) / len(scored), 2) if scored else None,
    }
