"""
Intraday short side for the High Volatility live tab: "sell the bounce".

The stock bounces (up from the last hour's low, toward or past VWAP), shows
exhaustion on the way up, then turns down; we short that turn. It is not
limited to a Trend-down day or to a weak market -- a stock can run against
the market -- the day type and Nifty state are recorded with each signal
(and `room_summary` splits results by day type) so the data decides:

    watching -> stretched (bounce into the VWAP zone) -> armed (2+ signs
    of exhaustion) -> entry (a confirmation fired)        (or blocked / closed)

Stop = above the bounce high. Target = a fixed multiple of R (cfg.short_target_r,
net of costs). Shorts are intraday only: no new short after cfg.short_entry_end
and everything is flat by cfg.flat_by.

The "room rule" (cfg.short_room_r): the day's low should be at least that
many R below the entry, or there is no room to run before support. It is
measured on every short signal (`room_r` / `room_ok` in the metrics) but
only blocks a signal when cfg.short_room_enforce is on -- shadow mode, so
live signals and replay can show whether the rule helps before it is used.

Pure functions only -- no Kite, no DB -- same candle shapes and conventions
as hv_signals.py (naive-IST datetimes, dict candles).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from hv_config import HVConfig
from hv_signals import (TICK, _hhmm, _pick_confirmation, ceil_tick, closed_bars, day_type, nifty_state,
                        resample, round_step, round_tick, rsi, vwap_bands)

SHORT_STRENGTH = ("sweep and fail", "lower high", "close below prior low")
BOUNCE_MIN_ATR = 0.25     # the bounce must be at least this many daily ATRs up from the recent low
BOUNCE_LOOKBACK = 60      # 1-minute bars the bounce is measured over
ROOM_BUCKETS = (("under 1R", None, 1.0), ("1R to 1.5R", 1.0, 1.5), ("1.5R and over", 1.5, None))


# ------------------------------------------------------- confirmations

def _confirmations_short(bars: list[dict], flush_i: int) -> list[tuple[str, int]]:
    """Every confirmation after the bounce high, as (kind, bar index it
    fired on): a sweep of the prior high that closes back below it (within 3
    bars), a close below the low of a lower high, or a close below the
    previous bar's low."""
    flush_high = bars[flush_i]["high"]
    events: list[tuple[str, int]] = []

    prior = bars[:max(flush_i - 2, 0)]
    if prior:
        prior_high = max(b["high"] for b in prior)
        if flush_high > prior_high:
            for j in range(flush_i, min(flush_i + 3, len(bars))):
                if bars[j]["close"] < prior_high:
                    events.append(("sweep and fail", j))
                    break

    for k in range(flush_i + 2, len(bars) - 1):
        b = bars[k]
        if b["high"] < flush_high and b["high"] > bars[k - 1]["high"] and b["high"] >= bars[k + 1]["high"]:
            j = next((j for j in range(k + 1, len(bars)) if bars[j]["close"] < b["low"]), None)
            if j is not None:
                events.append(("lower high", j))

    for j in range(flush_i + 1, len(bars)):
        if bars[j]["close"] < bars[j - 1]["low"]:
            events.append(("close below prior low", j))
    return events


# ------------------------------------------------------------ evaluate

def evaluate_short(bars_1m: list[dict], ctx: dict | None, quote: dict | None, nifty: dict | None,
                   cfg: HVConfig, now: datetime, one_r: float | None = None,
                   exposure_left: float | None = None, size_mult: float = 1.0) -> dict:
    """One stock's short-side card at `now`; same shape as hv_signals.evaluate
    plus side = "short". Only a Trend-down day arms a short."""
    from hv_risk import size_trade

    out = {"stage": "watching", "reasons": [], "day_type": None, "metrics": {}, "checks": {},
           "suggestion": None, "episode": None, "side": "short"}
    if ctx is None:
        out["reasons"].append("no pre-open context -- press Start watch")
        return out
    bars = closed_bars(bars_1m, now)
    if not bars:
        out["reasons"].append("waiting for the first 1-minute bar")
        return out
    five = closed_bars(resample(bars), now, 5)
    bands = vwap_bands(bars)
    vw, sigma = bands[-1]
    q = quote or {}
    price = q.get("last_price") or bars[-1]["close"]
    atr = ctx.get("atr") or 0.0
    m = out["metrics"]
    session_low = min(b["low"] for b in bars)
    m.update({"side": "short", "price": price, "vwap": round(vw, 2), "sigma": round(sigma, 4), "atr": atr,
              "session_high": max(b["high"] for b in bars), "session_low": session_low,
              "vwap_gap_sigma": round((price - vw) / sigma, 2) if sigma > 0 else 0.0})

    dt = day_type(bars, five, bands, ctx, cfg)
    out["day_type"] = dt     # informational: a stock can set up a short on any day type, even against the market

    # -- the bounce: from the lowest low of the last hour (its latest occurrence) up to the
    #    highest high since -- so a steady slide is not mistaken for a bounce
    start_i = max(0, len(bars) - BOUNCE_LOOKBACK)
    low_i = min(range(start_i, len(bars)), key=lambda i: (bars[i]["low"], -i))
    flush_i = max(range(low_i, len(bars)), key=lambda i: (bars[i]["high"], -i))
    flush = bars[flush_i]
    flush_high = flush["high"]
    m["flush_high"] = flush_high
    m["flush_at"] = flush["ts"].strftime("%H:%M")
    out["episode"] = "S" + m["flush_at"]   # distinct from a long episode at the same minute
    bounce_atr = (flush_high - bars[low_i]["low"]) / atr if atr else 0.0
    below_vwap_sigma = (vw - flush_high) / sigma if sigma > 0 else 0.0   # >0: the bounce stopped under VWAP
    m["bounce_atr"] = round(bounce_atr, 2)
    m["high_below_vwap_sigma"] = round(below_vwap_sigma, 2)
    stretched = bounce_atr >= BOUNCE_MIN_ATR and below_vwap_sigma <= cfg.short_zone_sigma

    # -- exhaustion on the way up, on closed 5-minute bars
    signs = []
    closes = list(ctx.get("prev_closes_5m") or []) + [b["close"] for b in five]
    r = rsi(closes, cfg.rsi_period)
    m["rsi"] = round(r, 1) if r is not None else None
    if r is not None and r > cfg.short_rsi_min:
        signs.append("rsi")
    spike = None
    for i in range(max(0, len(five) - 3), len(five) - 1):
        b = five[i]
        base = ctx["vol_baseline"].get(b["ts"].strftime("%H:%M")) or 0
        if base and b["close"] > b["open"] and b["volume"] >= cfg.volume_spike_x * base \
                and five[i + 1]["volume"] < b["volume"]:
            spike = round(b["volume"] / base, 1)
    m["volume_x"] = spike
    if five:
        b = five[-1]
        base = ctx["vol_baseline"].get(b["ts"].strftime("%H:%M")) or 0
        m["last_volume_x"] = round(b["volume"] / base, 1) if base else None
    if spike:
        signs.append("volume")
    recent5 = five[-3:]
    wick_bar = max(recent5, key=lambda b: b["high"]) if recent5 else None
    wick = 0.0
    if wick_bar and wick_bar["high"] > wick_bar["low"]:
        wick = (wick_bar["high"] - max(wick_bar["open"], wick_bar["close"])) / (wick_bar["high"] - wick_bar["low"])
    m["wick_frac"] = round(wick, 2)
    if wick >= cfg.wick_frac:
        signs.append("wick")
    levels = {"VWAP": vw, "previous close": ctx.get("prev_close"), "previous day low": ctx.get("prev_low"),
              "open": q.get("open") or bars[0]["open"]}
    if dt["or_low"] is not None:
        levels["broken opening-range low"] = dt["or_low"]
    step = round_step(flush_high)
    levels["round number"] = round(flush_high / step) * step
    tol = cfg.level_atr * atr if atr else flush_high * 0.001
    hit = next((name for name, lv in levels.items() if lv and abs(flush_high - lv) <= tol), None)
    m["level"] = hit
    if hit:
        signs.append("level")
    m["exhaustion"] = signs
    exhausted = len(signs) >= 2

    # -- confirmation, on closed 1-minute bars
    kind, ci = _pick_confirmation(_confirmations_short(bars, flush_i), len(bars) - 1, cfg.entry_valid_bars,
                                  SHORT_STRENGTH)
    m["confirmation"] = kind
    bars_since = (len(bars) - 1 - ci) if ci is not None else None
    m["confirm_bars_ago"] = bars_since

    # -- checks from the quote
    checks = out["checks"]
    depth = q.get("depth") or {}
    bid = (depth.get("buy") or [{}])[0].get("price") if depth else None
    ask = (depth.get("sell") or [{}])[0].get("price") if depth else None
    if bid and ask and ask >= bid:
        checks["spread_pct"] = round((ask - bid) / ((ask + bid) / 2) * 100, 3)
    lower, upper, prev = q.get("lower_circuit"), q.get("upper_circuit"), q.get("prev_close") or ctx.get("prev_close")
    if lower:
        checks["lower_band_pct"] = round((price - lower) / price * 100, 2)
    if upper:
        checks["upper_band_pct"] = round((upper - price) / price * 100, 2)
    if upper and prev:
        checks["band_width_pct"] = round((upper - prev) / prev * 100, 1)

    blocks = []
    if checks.get("band_width_pct") is not None and checks["band_width_pct"] <= cfg.min_band_pct + 0.01:
        blocks.append(f"price band only {checks['band_width_pct']:g}%")

    t = now.time()
    if t < _hhmm(cfg.entry_start):
        out["reasons"].append(f"no entries before {cfg.entry_start}")
        return out
    if t >= _hhmm(cfg.short_entry_end):
        out["stage"] = "closed"
        out["reasons"].append(f"no new shorts after {cfg.short_entry_end}")
        return out

    stage = "watching"
    if stretched:
        stage = "stretched"
    if stretched and exhausted:
        stage = "armed"
    valid = bars_since is not None and bars_since < cfg.entry_valid_bars
    if stage == "armed" and kind and valid:
        stage = "entry"
    if blocks:
        out["stage"] = "blocked" if stage != "watching" else "watching"
        out["reasons"].extend(blocks)
        if stage == "watching":
            out["blocked_reasons"] = blocks
        return out
    out["stage"] = stage

    if stage == "entry":
        entry = round_tick(bars[ci]["close"])
        buffer = max(TICK, price * 0.0005)
        stop = ceil_tick(flush_high + buffer)
        cost = entry * cfg.cost_pct / 100
        rps0 = (stop - entry) + cost
        target = round_tick(entry - (cfg.short_target_r * rps0 + cost))
        slot = bars[ci]["ts"].replace(minute=bars[ci]["ts"].minute - bars[ci]["ts"].minute % 5).strftime("%H:%M")
        slot_value = (ctx.get("value_baseline") or {}).get(slot) or ctx.get("avg_5m_value") or 0.0
        size = size_trade(entry, stop, cfg, (one_r if one_r is not None else cfg.one_r) * size_mult,
                          slot_value, exposure_left)
        rps = size["risk_per_share"]
        net_rr = (entry - target - cost) / rps if rps > 0 else 0.0
        low_so_far = min(b["low"] for b in bars[:ci + 1])
        room_r = (entry - low_so_far) / rps if rps > 0 else 0.0
        room_ok = room_r >= cfg.short_room_r
        m["room_r"] = round(room_r, 2)
        m["room_ok"] = room_ok
        fails = []
        if price < entry - 0.25 * max(entry - target, 0):
            fails.append("price already ran from the entry -- let it go")
        if net_rr < cfg.min_net_rr:
            fails.append(f"net R:R {net_rr:.2f} under {cfg.min_net_rr:g}")
        if checks.get("spread_pct") is not None and checks["spread_pct"] > cfg.max_spread_pct:
            fails.append(f"spread {checks['spread_pct']:.2f}% over {cfg.max_spread_pct:g}%")
        if checks.get("upper_band_pct") is not None and checks["upper_band_pct"] < cfg.band_no_entry_pct:
            fails.append(f"{checks['upper_band_pct']:.1f}% from the upper circuit")
        if size["qty"] < 1:
            fails.append("size rounds to zero shares")
        if cfg.short_room_enforce and not room_ok:
            fails.append(f"only {room_r:.1f}R of room to the day's low (needs {cfg.short_room_r:g}R)")
        out["suggestion"] = {
            "side": "short", "entry": entry, "stop": stop, "target": target, "qty": size["qty"],
            "risk_amount": size["risk_amount"], "risk_per_share": rps, "notional": size["notional"],
            "caps": size["caps"], "binding_cap": size["binding"], "net_rr": round(net_rr, 2),
            "valid_bars_left": cfg.entry_valid_bars - bars_since, "ok": not fails, "fails": fails,
            "signal_bar": bars[ci]["ts"].strftime("%H:%M"),
            "room_r": round(room_r, 2), "room_ok": room_ok, "room_enforced": bool(cfg.short_room_enforce),
            "session_low": low_so_far,
        }
    return out


# ------------------------------------------------------ in a short trade

def manage_short_position(position: dict, bars_1m: list[dict], ev: dict, nifty: dict | None,
                          cfg: HVConfig, now: datetime) -> dict:
    """Prompts for an open short. position: {avg_entry, open_qty, entry_qty,
    planned_stop, opened_at}. R is measured against the planned stop; the
    target is cfg.short_target_r net of costs."""
    bars = closed_bars(bars_1m, now)
    m = ev.get("metrics") or {}
    price = m.get("price") or (bars[-1]["close"] if bars else None)
    entry, stop = position["avg_entry"], position.get("planned_stop")
    prompts, warnings = [], []
    out = {"prompts": prompts, "warnings": warnings}
    if not price or not entry:
        return out
    cost = entry * cfg.cost_pct / 100
    rps = (stop - entry + cost) if stop else None
    r_now = (entry - price - cost) / rps if rps and rps > 0 else None
    out["r_now"] = round(r_now, 2) if r_now is not None else None
    out["stop_dist_pct"] = round((stop - price) / price * 100, 2) if stop else None
    if rps and rps > 0:
        target = round_tick(entry - (cfg.short_target_r * rps + cost))
        out["target_price"] = target
        out["to_target_pct"] = round((target - price) / price * 100, 2)
        if price <= target:
            prompts.append({"kind": "cover", "text": f"Target reached ({cfg.short_target_r:g}R): buy to cover"})
    if r_now is not None and r_now >= 1:
        prompts.append({"kind": "move_stop",
                        "text": f"At +1R: move the stop down to {round_tick(entry - cost):.2f} (entry - costs)"})
    five = closed_bars(resample(bars), now, 5)
    if len(five) >= 3:
        a, b, c = five[-3], five[-2], five[-1]
        if b["high"] < a["high"] and b["high"] >= c["high"]:
            prompts.append({"kind": "trail",
                            "text": f"Trail the stop above the new lower high: {ceil_tick(b['high'] + TICK):.2f}"})
    vw = m.get("vwap")
    if five and vw and five[-1]["close"] > vw:
        warnings.append("Closed back above VWAP on a 5-minute bar -- exit")
    if nifty and nifty.get("state") == "Trend up":
        warnings.append("Nifty is trending up -- consider covering")
    ub = (ev.get("checks") or {}).get("upper_band_pct")
    if ub is not None and ub < cfg.band_exit_pct:
        warnings.append(f"Only {ub:.1f}% from the upper circuit -- cover now")
    opened = position.get("opened_at")
    if opened:
        out["minutes_in"] = int((now - opened).total_seconds() / 60)
    flat = _hhmm(cfg.flat_by)
    if now.time() >= flat:
        warnings.append(f"It's {cfg.flat_by}: cover everything now (shorts are intraday only)")
    elif now.time() >= (datetime.combine(now.date(), flat) - timedelta(minutes=5)).time():
        warnings.append(f"Flat by {cfg.flat_by}: 5 minutes left")
    return out


# ------------------------------------------------------------- scoring

def score_signal_short(sig: dict, bars_1m: list[dict], cfg: HVConfig) -> dict:
    """What price did after a short entry signal -- the mirror of
    hv_signals.score_signal. Fills if price trades up to the limit within
    entry_valid_bars; then target (a low at/under it) vs stop (a high at/over
    it; both in one bar counts as stop) within time_stop_minutes, else a
    time-out at the last close. R uses the same cost assumption as the card."""
    entry, stop, target = sig["entry"], sig["stop"], sig["target"]
    cost = entry * cfg.cost_pct / 100
    rps = stop - entry + cost
    after = sorted((b for b in bars_1m if b["ts"] >= sig["signal_at"]), key=lambda b: b["ts"])
    if rps <= 0 or not after:
        return {"outcome": None}
    fill_i = next((i for i, b in enumerate(after[:cfg.entry_valid_bars]) if b["high"] >= entry), None)
    if fill_i is None:
        return {"outcome": "not_filled", "outcome_r": None, "mfe_r": None, "mae_r": None}
    end = after[fill_i]["ts"] + timedelta(minutes=cfg.time_stop_minutes)
    mfe = mae = 0.0
    window = [b for b in after[fill_i:] if b["ts"] < end]
    for b in window:
        mfe = max(mfe, (entry - b["low"]) / rps)
        mae = min(mae, (entry - b["high"]) / rps)
        if b["high"] >= stop:
            return {"outcome": "stop", "outcome_r": -1.0, "mfe_r": round(mfe, 2), "mae_r": round(mae, 2)}
        if b["low"] <= target:
            return {"outcome": "target", "outcome_r": round((entry - target - cost) / rps, 2),
                    "mfe_r": round(mfe, 2), "mae_r": round(mae, 2)}
    if not window or window[-1]["ts"] + timedelta(minutes=1) < end:
        return {"outcome": None}  # the scoring window hasn't passed yet
    last = window[-1]["close"]
    return {"outcome": "timeout", "outcome_r": round((entry - last - cost) / rps, 2),
            "mfe_r": round(mfe, 2), "mae_r": round(mae, 2)}


# --------------------------------------------------------------- replay

def replay_short_day(bars_1m: list[dict], ctx: dict, nifty_1m: list[dict], cfg: HVConfig) -> list[dict]:
    """Every short entry signal the live tab would have shown on one past day
    (first per episode), scored -- the room (`room_r`) is in each row's
    metrics. Room failures are kept unless cfg.short_room_enforce is on.
    No quote, so spread/band checks are skipped; sizing uses cfg.one_r."""
    day_bars = sorted(bars_1m, key=lambda b: b["ts"])
    if not day_bars:
        return []
    d = day_bars[0]["ts"].date()
    start = datetime.combine(d, _hhmm(cfg.entry_start))
    stop_at = datetime.combine(d, _hhmm(cfg.short_entry_end))
    seen, signals = set(), []
    for i, b in enumerate(day_bars):
        now = b["ts"] + timedelta(minutes=1)
        if now < start or now > stop_at:
            continue
        upto = day_bars[:i + 1]
        nifty = nifty_state([x for x in nifty_1m if x["ts"] < now], now) if nifty_1m else None
        ev = evaluate_short(upto, ctx, None, nifty, cfg, now)
        s = ev["suggestion"]
        if ev["stage"] != "entry" or not s or not s["ok"] or ev["episode"] in seen:
            continue
        seen.add(ev["episode"])
        sig = {"signal_at": now, "entry": s["entry"], "stop": s["stop"], "target": s["target"], "side": "short"}
        signals.append({**sig, "episode": ev["episode"], "qty": s["qty"], "day_type": ev["day_type"]["state"],
                        "metrics": ev["metrics"], **score_signal_short(sig, day_bars, cfg)})
    return signals


# -------------------------------------------------- room rule analysis

def _stats(rows: list[dict]) -> dict:
    done = [r for r in rows if r.get("outcome") in ("target", "stop", "timeout") and r.get("outcome_r") is not None]
    total = round(sum(r["outcome_r"] for r in done), 2)
    return {
        "signals": len(rows),
        "scored": len(done),
        "reached_1r": sum(1 for r in done if (r.get("mfe_r") or 0) >= 1.0),
        "reached_target": sum(1 for r in done if r["outcome"] == "target"),
        "total_r": total,
        "avg_r": round(total / len(done), 2) if done else None,
    }


def room_summary(signals: list[dict], room_r: float = 1.5) -> dict | None:
    """Would the room rule have helped? Short entry signals that carry a
    `room_r` are bucketed by it; `kept` / `skipped` split them at `room_r`
    (what an enforced rule would have kept vs. skipped), and `skipped` also
    counts the ones that reached 1R but not the target -- the profit the rule
    would have given up. None when there are no short signals."""
    shorts = [s for s in signals
              if s.get("stage") == "entry" and (s.get("metrics") or {}).get("side") == "short"
              and (s.get("metrics") or {}).get("room_r") is not None
              and (s.get("metrics") or {}).get("suggestion_ok", True) is not False]
    if not shorts:
        return None
    buckets = {}
    for name, lo, hi in ROOM_BUCKETS:
        rows = [s for s in shorts if (lo is None or s["metrics"]["room_r"] >= lo)
                and (hi is None or s["metrics"]["room_r"] < hi)]
        buckets[name] = _stats(rows)
    kept = [s for s in shorts if s["metrics"]["room_r"] >= room_r]
    skipped = [s for s in shorts if s["metrics"]["room_r"] < room_r]
    sk = _stats(skipped)
    sk["reached_1r_not_target"] = sum(
        1 for r in skipped if r.get("outcome") in ("target", "stop", "timeout")
        and (r.get("mfe_r") or 0) >= 1.0 and r["outcome"] != "target")
    by_day = {}
    for s in shorts:
        by_day.setdefault(s.get("day_type") or "unknown", []).append(s)
    return {"room_r": room_r, "buckets": buckets, "kept": _stats(kept), "skipped": sk,
            "by_day_type": {k: _stats(v) for k, v in by_day.items()}}
