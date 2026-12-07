# RSI Watchlist module

`/rsi-watch`: the user keeps a list of NSE tickers and presses **Check now** to see which are oversold. On demand only (no cron, no WhatsApp), places no orders, stores no results (the last check is cached in `localStorage`).

## Files

- `rsi_watch.py` — `rsi(closes, period=14)` (Wilder), `weekly_closes(daily)` (resampled from daily candles by ISO week; the current week is included), `daily_context(daily)` (%B 20/2, % vs 200 DMA, ATR(14) multiples below 20 DMA), `evaluate(symbol, daily, intraday, thresholds)`, `run_check(kite, symbols, interval, thresholds, exchange)` (2 history calls per symbol, 3/s, max `MAX_SYMBOLS_PER_CALL = 10`; the page's `BATCH` mirrors it).
- `rsi_watch.html` — add/remove tickers, interval (5/15/60 min) and thresholds (kept in `localStorage`). `COLUMNS` holds each header's label and tooltip; clicking a header toggles asc/desc (rows without a value stay last), default order (`defaultOrder`) is alerted first, then above the 200 DMA, then lowest weekly rank.
- `api/index.py` — routes `rsi-watch`, `rsi-watchlist` (GET / POST add, remove), `rsi-check` (POST).
- `db_store.py` — `list_rsi_watchlist`, `add_rsi_watchlist`, `remove_rsi_watchlist`.
- `scripts/014_create_rsi_watchlist_table.sql` — already applied to the `ATRx` Neon project.
- `tests/test_rsi_watch.py`.

## Decisions

- Thresholds are the same for every market cap. `weekly_rank` (`rank_in_history`: % of up to 104 earlier weekly RSI values at or below the latest, needs 52) shows how unusual the reading is for that stock; it is context only and does not alert.
- Alert = weekly RSI ≤ 35 or intraday RSI ≤ 30 (both = stronger, green). Weekly defaults to 35 because large caps rarely reach 30 on weekly bars. Daily RSI and the other metrics are context only.
- The forming candle (week and intraday) is included, so values move during the session.
