"""Upcoming earnings and ex-dividend dates for held and watched symbols.

`fd_earnings` holds results that have already been reported, and only for
installs with a Financial Datasets key. This module answers the other question,
*what is coming?*, from the vendor the price collector already uses: yfinance's
`Ticker.calendar`.

Three rules hold it together:

**The UI never calls Yahoo.** A background job (`python upcoming_events.py`, run
daily by the keyless `scheduler` service) fetches the calendar and stores it in
`upcoming_events` (migration 008). The dashboard and the MCP server read that
table, so a render is a database read and a Yahoo outage costs freshness only.

**It cannot block a price refresh.** It is its own process and its own job, not
a step inside `snapshot_prices.py`. A symbol that fails, a vendor that throttles
and a malformed calendar are each logged and skipped; none raises into the
caller, and none of it touches `price_snapshots` or `snapshot_runs`.

**A vendor failure never overwrites a date we already hold** (audit E-2, as in
`enrich_instruments.py`). An exception skips the symbol. An *empty* calendar
answers "nothing scheduled" and "Yahoo is throttling" with the same `{}`, so it
only ever creates a missing row; it never blanks one that has dates. A past date
ages out on its own, because readers show only dates from today on.

A calendar that does carry a date replaces all three columns, a date it omits
included. The calendar is one vendor response, so a key missing from a
non-empty answer means Yahoo no longer lists that date, not that part of the
answer was lost; keeping the old value would pin a date the vendor withdrew.

**A date that stopped being refreshed says so.** A row the vendor has not
confirmed for `STALE_AFTER_DAYS` days (failed lookups, or empty answers that
left it alone) is marked `stale` in the calendar readers build, because an old
date shown as current is worse than one shown as old.

Funds have no earnings and Yahoo serves no calendar for them (a 404 that
yfinance turns into `{}`), so in practice an ETF has no row with dates.

Nothing here feeds a position, cost basis or P&L figure.

Exit status: 0 when at least one symbol was refreshed (or none needed it), 1
when the vendor failed for every symbol.

Usage (from app/, with PORTFOLIODB_PASSWORD set or .env present):
  python upcoming_events.py                 # held + watchlist symbols
  python upcoming_events.py --symbol NVDA   # one symbol (repeatable)
"""

from __future__ import annotations

import argparse
import logging
import math
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import psycopg2.errors

import symbol_paths
from db import connect, execute, fetch_all, load_config

log = logging.getLogger(__name__)

# Earnings inside this many days (today included) are flagged on the dashboard.
EARNINGS_SOON_DAYS = 7

# A row last confirmed by the vendor more than this many days ago is `stale`.
# The job is daily, so three days is two missed runs and a margin.
STALE_AFTER_DAYS = 3

# Dates outside this range are not dates Yahoo meant (epoch 0, a placeholder).
_MIN_YEAR, _MAX_YEAR = 2000, 2100

# Session-level advisory lock, in the collector's namespace
# (snapshot_prices.LOCK_NAMESPACE) with its own kind, so a manual run and the
# scheduled one cannot overlap.
LOCK_NAMESPACE = 7_210_402
LOCK_EVENTS = 3

# Whole-run budget: a daily job has no next tick to protect, but a run stuck on
# a throttled vendor should still end.
RUN_DEADLINE_S = 300.0


@dataclass(frozen=True)
class EventDates:
    """What the vendor says is coming for one symbol. Any field may be None."""

    earnings_date: date | None = None
    earnings_date_end: date | None = None
    ex_dividend_date: date | None = None

    @property
    def empty(self) -> bool:
        return self.earnings_date is None and self.ex_dividend_date is None


# ─────────────────────────── parsing ───────────────────────────


def coerce_date(value) -> date | None:
    """A calendar value as a `date`, or None when it is not one.

    yfinance has returned `date`, `datetime`, `pandas.Timestamp`, `NaT`, epoch
    seconds, ISO strings and NaN for these fields across versions and symbols.
    Anything unreadable is None rather than an error: a calendar is context, and
    one odd cell must not cost the symbol its other date.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        if value != value:  # NaN and pandas.NaT, the two values unequal to themselves
            return None
    except Exception:  # an array-like: not a single date
        return None
    out: date | None = None
    if isinstance(value, datetime):
        out = value.date()
    elif isinstance(value, date):
        out = value
    elif isinstance(value, (int, float)):
        if isinstance(value, float) and math.isinf(value):
            return None
        seconds = value / 1000 if abs(value) > 1e11 else value  # epoch ms or s
        try:
            out = datetime.fromtimestamp(seconds, tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            out = datetime.fromisoformat(text).date()
        except ValueError:
            try:
                out = date.fromisoformat(text[:10])
            except ValueError:
                return None
    if out is None or not _MIN_YEAR <= out.year <= _MAX_YEAR:
        return None
    return out


def _as_dates(value) -> list[date]:
    """Every date in a scalar or a list/tuple/array/Series of them, sorted."""
    if value is None or isinstance(value, (str, bytes)):
        items: Iterable = [value]
    elif isinstance(value, Iterable) and not isinstance(value, Mapping):
        items = value
    else:
        items = [value]
    found = {d for d in (coerce_date(v) for v in items) if d is not None}
    return sorted(found)


def parse_calendar(calendar) -> EventDates:
    """`Ticker.calendar` as an `EventDates`; empty for anything unrecognised.

    The calendar is a dict: ``"Earnings Date"`` is a list of one date (confirmed)
    or two (the window Yahoo estimates until the company announces), and
    ``"Ex-Dividend Date"`` is one date, present only for payers. Funds and
    delisted names answer ``{}``. Keys are matched case-insensitively and any
    other shape (None, a legacy DataFrame, a string) is "no data", not an error.
    """
    if not isinstance(calendar, Mapping):
        return EventDates()
    keyed = {str(k).strip().lower(): v for k, v in calendar.items()}
    earnings = _as_dates(keyed.get("earnings date"))
    ex_div = _as_dates(keyed.get("ex-dividend date"))
    return EventDates(
        earnings_date=earnings[0] if earnings else None,
        earnings_date_end=earnings[-1] if len(earnings) > 1 else None,
        ex_dividend_date=ex_div[0] if ex_div else None,
    )


def fetch_calendar(symbol: str) -> EventDates | None:
    """One symbol's dates from yfinance, or None when the vendor call failed.

    None (a failure, to be retried tomorrow) is not `EventDates()` (an answer:
    nothing scheduled), and `store` treats them differently.
    """
    try:
        import yfinance as yf  # deferred: the dashboard imports this module to read, never to fetch

        calendar = yf.Ticker(symbol).calendar
    except Exception as exc:  # yfinance is flaky; degrade per symbol
        log.warning("yfinance calendar failed for %s: %s", symbol, exc)
        return None
    return parse_calendar(calendar)


# ─────────────────────────── storage ───────────────────────────


def tracked_symbols(conn) -> list[str]:
    """Held plus watchlist symbols, by the collector's own rule. Benchmarks are
    neither, so an index future is never asked for."""
    from snapshot_prices import held_or_watched_symbols

    return held_or_watched_symbols(conn)


def store(conn, symbol: str, dates: EventDates) -> None:
    """Write one symbol's dates; see the module docstring for the overwrite rule."""
    if dates.empty:
        execute(
            conn,
            "INSERT INTO upcoming_events (symbol) VALUES (%s) ON CONFLICT (symbol) DO NOTHING",
            (symbol,),
        )
        return
    execute(
        conn,
        """
        INSERT INTO upcoming_events (symbol, earnings_date, earnings_date_end, ex_dividend_date, fetched_at)
        VALUES (%s, %s, %s, %s, now())
        ON CONFLICT (symbol) DO UPDATE
           SET earnings_date = EXCLUDED.earnings_date,
               earnings_date_end = EXCLUDED.earnings_date_end,
               ex_dividend_date = EXCLUDED.ex_dividend_date,
               fetched_at = EXCLUDED.fetched_at
        """,
        (symbol, dates.earnings_date, dates.earnings_date_end, dates.ex_dividend_date),
    )


def refresh(conn, symbols: Iterable[str], fetch=fetch_calendar, *, deadline: float | None = None) -> dict:
    """Fetch and store each symbol. Returns counts: ok, failed, skipped.

    Never raises for a vendor problem. `skipped` are symbols left unvisited
    because the deadline passed. A missing table is the one thing that does
    raise (`UndefinedTable`): it is not per-symbol, and the caller says how to fix it.
    """
    counts = {"ok": 0, "failed": 0, "skipped": 0}
    pending = list(symbols)
    for i, sym in enumerate(pending):
        if deadline is not None and time.monotonic() > deadline:
            counts["skipped"] = len(pending) - i
            log.warning("Deadline reached; %d symbol(s) left for the next run", counts["skipped"])
            break
        dates = fetch(sym)
        if dates is None:
            counts["failed"] += 1
            continue
        try:
            store(conn, sym, dates)
        except psycopg2.errors.UndefinedTable:
            conn.rollback()
            raise
        except psycopg2.Error as exc:
            conn.rollback()
            log.warning("could not store upcoming events for %s: %s", sym, exc)
            counts["failed"] += 1
            continue
        counts["ok"] += 1
    return counts


def fetch_rows(conn, symbols: Iterable[str] | None = None) -> list[dict]:
    """The stored rows, for readers. Raises when the table is missing or the
    read fails; each reader decides how to degrade."""
    sql = "SELECT symbol, earnings_date, earnings_date_end, ex_dividend_date, fetched_at FROM upcoming_events"
    params: tuple = ()
    if symbols is not None:
        sql += " WHERE symbol = ANY(%s)"
        params = (sorted(set(symbols)),)
    return fetch_all(conn, sql + " ORDER BY symbol", params)


# ─────────────────────────── the calendar, as readers want it ───────────────────────────


def _is_stale(fetched_at, now: datetime) -> bool:
    """Whether a row was last confirmed more than STALE_AFTER_DAYS ago. A row
    with no timestamp makes no claim either way."""
    if not isinstance(fetched_at, datetime):
        return False
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    return now - fetched_at > timedelta(days=STALE_AFTER_DAYS)


def build_calendar(rows: Iterable[Mapping], today: date, *, held: Iterable[str] = (),
                   soon_days: int = EARNINGS_SOON_DAYS, days_ahead: int | None = None,
                   now: datetime | None = None) -> list[dict]:
    """Stored rows as a flat, dated event list, soonest first.

    One entry per upcoming earnings report or ex-dividend date. A date before
    `today` is dropped. An earnings *window* (Yahoo's estimate before the
    company confirms) is kept while its end is still ahead, with `date` clamped
    to today once its start has passed; such an entry has `open` set, because
    "the report could be any day until `dateEnd`" is not "the report is today".
    `soon` is set on earnings only: the report is `soon_days` or fewer days
    away, today included, which is the flag the Alerts & News view shows.
    `days` is whole calendar days from `today`. `stale` marks a row the vendor
    last confirmed more than `STALE_AFTER_DAYS` ago, judged against `now`
    (default: the current time).
    """
    held_set = set(held)
    now = now or datetime.now(timezone.utc)
    out: list[dict] = []
    for r in rows:
        sym = r["symbol"]
        stale = _is_stale(r.get("fetched_at"), now)
        start, end = r.get("earnings_date"), r.get("earnings_date_end")
        if start is not None and max(start, end or start) >= today:
            when = max(start, today)
            days = (when - today).days
            out.append({
                "sym": sym, "kind": "earnings", "date": when.isoformat(),
                "dateEnd": end.isoformat() if end and end > when else None,
                "days": days, "soon": days <= soon_days, "held": sym in held_set,
                "open": start < today, "stale": stale,
            })
        ex = r.get("ex_dividend_date")
        if ex is not None and ex >= today:
            out.append({
                "sym": sym, "kind": "exdiv", "date": ex.isoformat(), "dateEnd": None,
                "days": (ex - today).days, "soon": False, "held": sym in held_set,
                "open": False, "stale": stale,
            })
    if days_ahead is not None:
        out = [e for e in out if e["days"] <= days_ahead]
    out.sort(key=lambda e: (e["date"], e["kind"] != "earnings", e["sym"]))
    return out


# ─────────────────────────── entry point ───────────────────────────


def _try_lock(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s, %s)", (LOCK_NAMESPACE, LOCK_EVENTS))
        got = bool(cur.fetchone()[0])
    conn.commit()
    return got


def _session_limits(conn) -> None:
    """Bound every statement, as the price collector does, so a stuck lock or
    query cannot outlive the run."""
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = '60s'")
        cur.execute("SET lock_timeout = '10s'")
    conn.commit()


def _parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Refresh upcoming earnings and ex-dividend dates.")
    ap.add_argument("--symbol", action="append", default=[], metavar="SYM",
                    help="Refresh only this symbol (repeatable). Default: held + watchlist.")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _parse_args(argv)
    requested = [s.strip().upper() for s in args.symbol if s.strip()]
    bad = [s for s in requested if not symbol_paths.is_safe_symbol(s)]
    if bad:
        log.error("Not a valid symbol: %s", ", ".join(bad))
        return 2

    conn = connect(load_config())
    try:
        _session_limits(conn)
        if not _try_lock(conn):
            log.warning("Another upcoming-events run is in progress — not starting a second one.")
            return 0
        symbols = requested or tracked_symbols(conn)
        conn.commit()  # end the read transaction before the network calls
        if not symbols:
            log.info("No held or watched symbols — nothing to refresh.")
            return 0
        known = {r["symbol"] for r in fetch_all(conn, "SELECT symbol FROM instruments WHERE symbol = ANY(%s)", (symbols,))}
        for missing in sorted(set(symbols) - known):
            log.warning("%s is not a registered instrument — skipped.", missing)
        symbols = [s for s in symbols if s in known]
        conn.commit()  # no transaction held open across the vendor calls
        try:
            counts = refresh(conn, symbols, deadline=time.monotonic() + RUN_DEADLINE_S)
        except psycopg2.errors.UndefinedTable:
            conn.rollback()
            log.error(
                "upcoming_events is missing — migration 008 has not been applied. Run: "
                "docker compose run --rm dashboard python app/apply_schema.py  (idempotent). "
                "Nothing else is affected."
            )
            return 1
        log.info("Upcoming events: %(ok)d refreshed, %(failed)d failed, %(skipped)d skipped.", counts)
        return 1 if counts["failed"] and not counts["ok"] else 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
