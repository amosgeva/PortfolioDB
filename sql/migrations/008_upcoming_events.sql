-- 008: upcoming earnings and ex-dividend dates, cached from yfinance.
--
-- One row per symbol, read by the dashboard and the MCP server, written only by
-- app/upcoming_events.py (the collector's daily job). The UI never calls Yahoo:
-- it reads this table, so a render is a database read and a Yahoo outage costs
-- freshness, not availability.
--
-- This is a cache of a vendor's calendar, not part of the ledger: a row is
-- replaced in place when the vendor moves a date, which is why it is not
-- append-only like `lots` and `price_snapshots`. Nothing derives a position,
-- cost basis or P&L from it. `fd_earnings` stays what it was: historical
-- results from Financial Datasets.
--
-- earnings_date / earnings_date_end: yfinance reports an unconfirmed report as
-- a window of two dates; a confirmed one has a single date, left in
-- earnings_date alone. Either date may be in the past (Yahoo keeps serving the
-- last ex-dividend date); readers filter against today.
--
-- Idempotent: IF NOT EXISTS throughout. Applied after schema.sql by
-- app/apply_schema.py and by CI.

BEGIN;

CREATE TABLE IF NOT EXISTS upcoming_events (
  symbol            TEXT PRIMARY KEY REFERENCES instruments(symbol) ON UPDATE CASCADE ON DELETE CASCADE,
  earnings_date     DATE,
  earnings_date_end DATE,
  ex_dividend_date  DATE,
  fetched_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT upcoming_events_earnings_window CHECK (
    earnings_date_end IS NULL
    OR (earnings_date IS NOT NULL AND earnings_date_end >= earnings_date)
  )
);

COMMIT;
