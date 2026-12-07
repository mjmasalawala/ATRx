-- Tickers on the RSI Watchlist page (/rsi-watch). Run once in Neon's SQL Editor.
CREATE TABLE IF NOT EXISTS rsi_watchlist (
    symbol   TEXT PRIMARY KEY,
    added_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
