"""Upcoming earnings and ex-dividend dates: yfinance calendar parsing, the
7-day earnings flag, the refresh loop, and (against a real Postgres) the
overwrite rule of the cache table.

The parsing tests are about the odd shapes the vendor serves: an empty dict for
a fund, a two-date earnings window, NaN and NaT cells, epoch numbers, legacy
frames. The flag tests pin the boundary days. Neither needs a database; the
storage tests at the end skip without one, as the other SQL tests do.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone

import psycopg2.errors
import pytest

import upcoming_events as ue
from upcoming_events import EventDates, build_calendar, coerce_date, parse_calendar

TODAY = date(2026, 12, 18)


# ─────────────────────────── coerce_date ───────────────────────────


@pytest.mark.parametrize("value,expected", [
    (date(2027, 1, 28), date(2027, 1, 28)),
    (datetime(2027, 1, 28, 21, 30), date(2027, 1, 28)),
    (datetime(2027, 1, 28, 21, 30, tzinfo=timezone.utc), date(2027, 1, 28)),
    ("2027-01-28", date(2027, 1, 28)),
    (" 2027-01-28 ", date(2027, 1, 28)),
    ("2027-01-28T21:30:00", date(2027, 1, 28)),
    ("2027-01-28T21:30:00Z", date(2027, 1, 28)),
    ("2027-01-28 garbage", date(2027, 1, 28)),
    (1801440000, date(2027, 2, 1)),            # epoch seconds
    (1801440000000, date(2027, 2, 1)),         # epoch milliseconds
    (1801440000.0, date(2027, 2, 1)),
])
def test_coerce_date_accepts_the_shapes_yfinance_has_served(value, expected):
    assert coerce_date(value) == expected


@pytest.mark.parametrize("value", [
    None, "", "   ", "soon", "N/A", "2027-13-45", "28/01/2027", True, False,
    float("nan"), float("inf"), -float("inf"), 0, -1, 10**30, 1e30,
    date(1999, 12, 31), date(2101, 1, 1), "1970-01-01", [], {}, object(),
])
def test_coerce_date_is_none_for_anything_that_is_not_a_plausible_date(value):
    assert coerce_date(value) is None


def test_coerce_date_handles_pandas_nat_and_timestamps():
    pd = pytest.importorskip("pandas")
    assert coerce_date(pd.NaT) is None
    assert coerce_date(pd.Timestamp("2027-01-28 21:30", tz="UTC")) == date(2027, 1, 28)
    assert coerce_date(pd.Timestamp("2027-01-28")) == date(2027, 1, 28)


# ─────────────────────────── parse_calendar ───────────────────────────


def test_a_dividend_payer_with_a_confirmed_report():
    """The real shape for AAPL: one earnings date, an ex-dividend date, and the
    estimate columns this module ignores."""
    out = parse_calendar({
        "Dividend Date": date(2026, 11, 16), "Ex-Dividend Date": date(2026, 11, 12),
        "Earnings Date": [date(2027, 1, 28)], "Earnings High": 3.18, "Revenue Average": 156576228620,
    })
    assert out == EventDates(earnings_date=date(2027, 1, 28), earnings_date_end=None,
                             ex_dividend_date=date(2026, 11, 12))
    assert not out.empty


def test_an_unconfirmed_report_is_a_window():
    out = parse_calendar({"Earnings Date": [date(2027, 2, 2), date(2027, 1, 27)]})
    assert out.earnings_date == date(2027, 1, 27), "sorted, earliest first"
    assert out.earnings_date_end == date(2027, 2, 2)
    assert out.ex_dividend_date is None


def test_a_window_of_one_day_is_not_a_window():
    out = parse_calendar({"Earnings Date": [date(2027, 1, 28), date(2027, 1, 28)]})
    assert out.earnings_date == date(2027, 1, 28)
    assert out.earnings_date_end is None


def test_a_non_payer_has_no_ex_dividend_date():
    out = parse_calendar({"Earnings Date": [date(2027, 3, 1)], "Earnings Average": 5.4})
    assert out == EventDates(earnings_date=date(2027, 3, 1))


def test_a_payer_with_no_scheduled_report():
    out = parse_calendar({"Ex-Dividend Date": date(2026, 12, 30)})
    assert out == EventDates(ex_dividend_date=date(2026, 12, 30))
    assert not out.empty


@pytest.mark.parametrize("calendar", [
    {},                                  # a fund, a delisted name, or a throttled answer
    None,
    "",
    "not a calendar",
    [],
    [date(2027, 1, 28)],                 # a list is not the dict
    42,
    {"Dividend Date": date(2026, 11, 16)},   # a key this module does not read
    {"Earnings Date": []},
    {"Earnings Date": None, "Ex-Dividend Date": None},
    {"Earnings Date": [None, float("nan")], "Ex-Dividend Date": float("nan")},
    {"Earnings Date": ["soon", "later"], "Ex-Dividend Date": "N/A"},
])
def test_missing_or_unreadable_calendars_are_empty_not_errors(calendar):
    out = parse_calendar(calendar)
    assert out == EventDates()
    assert out.empty


def test_one_bad_cell_does_not_cost_the_other_date():
    out = parse_calendar({"Earnings Date": ["garbage"], "Ex-Dividend Date": date(2026, 12, 30)})
    assert out == EventDates(ex_dividend_date=date(2026, 12, 30))
    out = parse_calendar({"Earnings Date": [date(2027, 1, 28), "garbage", None], "Ex-Dividend Date": float("nan")})
    assert out == EventDates(earnings_date=date(2027, 1, 28))


def test_dates_arrive_as_scalars_strings_datetimes_or_epochs():
    assert parse_calendar({"Earnings Date": date(2027, 1, 28)}).earnings_date == date(2027, 1, 28)
    assert parse_calendar({"Earnings Date": "2027-01-28"}).earnings_date == date(2027, 1, 28)
    assert parse_calendar({"Earnings Date": (datetime(2027, 1, 28, 21), datetime(2027, 2, 2, 21))}).earnings_date_end == date(2027, 2, 2)
    assert parse_calendar({"Ex-Dividend Date": 1801440000}).ex_dividend_date == date(2027, 2, 1)


def test_keys_match_case_and_padding_insensitively():
    out = parse_calendar({" earnings date ": [date(2027, 1, 28)], "EX-DIVIDEND DATE": date(2026, 12, 30)})
    assert out == EventDates(date(2027, 1, 28), None, date(2026, 12, 30))


def test_pandas_containers_are_read_like_lists():
    pd = pytest.importorskip("pandas")
    series = pd.Series([pd.Timestamp("2027-01-27"), pd.Timestamp("2027-02-02")])
    out = parse_calendar({"Earnings Date": series, "Ex-Dividend Date": pd.NaT})
    assert out == EventDates(date(2027, 1, 27), date(2027, 2, 2), None)


def test_a_legacy_frame_is_no_data_rather_than_a_crash():
    pd = pytest.importorskip("pandas")
    legacy = pd.DataFrame({0: [pd.Timestamp("2027-01-28")], 1: [pd.Timestamp("2027-02-02")]}, index=["Earnings Date"])
    assert parse_calendar(legacy).empty


# ─────────────────────────── fetch_calendar ───────────────────────────


class _Ticker:
    def __init__(self, symbol, calendar=None, error=None):
        self._calendar, self._error = calendar, error

    @property
    def calendar(self):
        if self._error:
            raise self._error
        return self._calendar


def _patch_yf(monkeypatch, **kw):
    import yfinance
    monkeypatch.setattr(yfinance, "Ticker", lambda sym: _Ticker(sym, **kw))


def test_fetch_calendar_parses_what_yfinance_returns(monkeypatch):
    _patch_yf(monkeypatch, calendar={"Earnings Date": [date(2027, 1, 28)]})
    assert ue.fetch_calendar("AAPL") == EventDates(earnings_date=date(2027, 1, 28))


def test_fetch_calendar_distinguishes_an_empty_answer_from_a_failure(monkeypatch):
    _patch_yf(monkeypatch, calendar={})
    empty = ue.fetch_calendar("SPY")
    assert empty is not None and empty.empty, "an answer: nothing scheduled"
    for error in (RuntimeError("boom"), ConnectionError("down"), KeyError("x"), ValueError("bad json")):
        _patch_yf(monkeypatch, error=error)
        assert ue.fetch_calendar("AAPL") is None, f"{error!r} is a failure, to retry tomorrow"


def test_fetch_calendar_logs_a_failure_and_does_not_raise(monkeypatch, caplog):
    _patch_yf(monkeypatch, error=RuntimeError("Too Many Requests"))
    with caplog.at_level(logging.WARNING, logger="upcoming_events"):
        assert ue.fetch_calendar("AAPL") is None
    assert "Too Many Requests" in caplog.text


# ─────────────────────────── build_calendar: the 7-day flag ───────────────────────────


def _row(sym, earnings=None, end=None, exdiv=None):
    return {"symbol": sym, "earnings_date": earnings, "earnings_date_end": end, "ex_dividend_date": exdiv,
            "fetched_at": datetime(2026, 12, 18, 5, 30, tzinfo=timezone.utc)}


def _earn(events):
    return {e["sym"]: e for e in events if e["kind"] == "earnings"}


@pytest.mark.parametrize("offset,soon", [
    (0, True),      # today
    (1, True),
    (6, True),
    (7, True),      # the seventh day is inside "within the next 7 days"
    (8, False),     # the eighth is not
    (30, False),
])
def test_earnings_within_seven_days_are_flagged(offset, soon):
    from datetime import timedelta
    day = TODAY + timedelta(days=offset)
    (ev,) = build_calendar([_row("NVDA", earnings=day)], TODAY, held=["NVDA"])
    assert ev["days"] == offset
    assert ev["soon"] is soon
    assert ev["date"] == day.isoformat()


def test_a_past_report_is_dropped():
    assert build_calendar([_row("NVDA", earnings=date(2026, 12, 17))], TODAY, held=["NVDA"]) == []


def test_a_window_still_running_is_kept_and_counts_as_today():
    (ev,) = build_calendar([_row("NVDA", earnings=date(2026, 12, 16), end=date(2026, 12, 20))], TODAY, held=["NVDA"])
    assert ev["date"] == "2026-12-18" and ev["days"] == 0 and ev["soon"] is True
    assert ev["dateEnd"] == "2026-12-20"
    assert ev["open"] is True, "a window that has started is open, which is not 'reports today'"


def test_only_a_window_that_has_started_is_open():
    rows = [_row("A", earnings=TODAY), _row("B", earnings=date(2026, 12, 24), end=date(2027, 1, 5)),
            _row("C", earnings=TODAY, end=date(2026, 12, 22)), _row("D", exdiv=TODAY)]
    assert [e["open"] for e in build_calendar(rows, TODAY)] == [False, False, False, False]


NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("fetched,stale", [
    (NOW, False),
    (datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc), False),   # exactly three days
    (datetime(2026, 12, 15, 11, 59, tzinfo=timezone.utc), True),
    (datetime(2026, 11, 1, tzinfo=timezone.utc), True),
    (datetime(2026, 11, 1), True),                                   # naive is read as UTC
    (None, False),                                                   # no timestamp, no claim
])
def test_a_row_the_vendor_has_not_confirmed_lately_is_stale(fetched, stale):
    row = {"symbol": "AAPL", "earnings_date": date(2027, 1, 28), "earnings_date_end": None,
           "ex_dividend_date": date(2026, 12, 30), "fetched_at": fetched}
    events = build_calendar([row], TODAY, now=NOW)
    assert [e["stale"] for e in events] == [stale, stale], "both of a row's events share its age"


def test_staleness_defaults_to_the_current_time():
    row = {"symbol": "AAPL", "earnings_date": date(2100, 1, 1), "earnings_date_end": None,
           "ex_dividend_date": None, "fetched_at": datetime(2020, 1, 1, tzinfo=timezone.utc)}
    assert build_calendar([row], TODAY)[0]["stale"] is True


def test_main_holds_no_transaction_open_across_the_vendor_calls(monkeypatch):
    """The run commits after its last read, so a slow or failing vendor never
    leaves the session idle in a transaction, and it bounds its statements."""
    log = []

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            log.append(" ".join(sql.split()))

        def fetchone(self):
            return (True,)

        def fetchall(self):
            return [{"symbol": "AAPL"}]

    class _MainConn:
        def cursor(self, *a, **k):
            return _Cur()

        def commit(self):
            log.append("COMMIT")

        def rollback(self):
            log.append("ROLLBACK")

        def close(self):
            log.append("CLOSE")

    monkeypatch.setattr(ue, "load_config", lambda: None)
    monkeypatch.setattr(ue, "connect", lambda cfg: _MainConn())

    def refresh(conn, symbols, **kw):
        log.append("REFRESH")
        return {"ok": 1, "failed": 0, "skipped": 0}

    monkeypatch.setattr(ue, "refresh", refresh)
    assert ue.main(["--symbol", "AAPL"]) == 0
    assert "SET statement_timeout = '60s'" in log and "SET lock_timeout = '10s'" in log
    at = log.index("REFRESH")
    assert log[at - 1] == "COMMIT", "the instruments lookup is committed before any vendor call"


def test_a_window_that_has_closed_is_dropped():
    assert build_calendar([_row("NVDA", earnings=date(2026, 12, 10), end=date(2026, 12, 17))], TODAY, held=[]) == []


def test_a_window_starting_next_week_is_flagged_by_its_start():
    (ev,) = build_calendar([_row("AMD", earnings=date(2026, 12, 24), end=date(2027, 1, 5))], TODAY, held=[])
    assert ev["days"] == 6 and ev["soon"] is True and ev["dateEnd"] == "2027-01-05"


def test_a_one_day_window_collapses():
    (ev,) = build_calendar([_row("AMD", earnings=date(2026, 12, 24), end=date(2026, 12, 24))], TODAY, held=[])
    assert ev["dateEnd"] is None


def test_ex_dividend_dates_are_listed_but_never_flagged_soon():
    events = build_calendar([_row("AAPL", exdiv=TODAY), _row("JNJ", exdiv=date(2026, 12, 19)),
                             _row("MSFT", exdiv=date(2026, 12, 17))], TODAY, held=["AAPL"])
    assert [(e["sym"], e["kind"], e["days"], e["soon"]) for e in events] == [
        ("AAPL", "exdiv", 0, False), ("JNJ", "exdiv", 1, False)]


def test_events_are_soonest_first_and_earnings_lead_on_a_tie():
    rows = [_row("ZZZ", earnings=date(2026, 12, 21)), _row("AAA", exdiv=date(2026, 12, 21)),
            _row("MMM", earnings=date(2026, 12, 21)), _row("BBB", earnings=date(2026, 12, 19))]
    got = [(e["date"], e["kind"], e["sym"]) for e in build_calendar(rows, TODAY, held=[])]
    assert got == [("2026-12-19", "earnings", "BBB"), ("2026-12-21", "earnings", "MMM"),
                   ("2026-12-21", "earnings", "ZZZ"), ("2026-12-21", "exdiv", "AAA")]


def test_a_row_can_yield_both_kinds_and_held_comes_from_the_ledger():
    events = build_calendar([_row("AAPL", earnings=date(2027, 1, 28), exdiv=date(2026, 12, 30)),
                             _row("AMD", earnings=date(2027, 1, 27))], TODAY, held=["AAPL"])
    assert {(e["sym"], e["kind"]): e["held"] for e in events} == {
        ("AAPL", "exdiv"): True, ("AAPL", "earnings"): True, ("AMD", "earnings"): False}


def test_days_ahead_drops_the_far_ones():
    rows = [_row("A", earnings=date(2026, 12, 20)), _row("B", earnings=date(2027, 3, 1))]
    assert [e["sym"] for e in build_calendar(rows, TODAY, held=[], days_ahead=30)] == ["A"]
    assert [e["sym"] for e in build_calendar(rows, TODAY, held=[], days_ahead=None)] == ["A", "B"]
    assert [e["sym"] for e in build_calendar(rows, TODAY, held=[], days_ahead=2)] == ["A"]
    assert build_calendar(rows, TODAY, held=[], days_ahead=1) == []


def test_soon_days_is_a_parameter_and_defaults_to_seven():
    row = [_row("A", earnings=date(2026, 12, 24))]   # 6 days out
    assert ue.EARNINGS_SOON_DAYS == 7
    assert build_calendar(row, TODAY, held=[])[0]["soon"] is True
    assert build_calendar(row, TODAY, held=[], soon_days=5)[0]["soon"] is False


def test_empty_rows_and_all_null_rows_give_no_events():
    assert build_calendar([], TODAY, held=[]) == []
    assert build_calendar([_row("SPY")], TODAY, held=["SPY"]) == []


# ─────────────────────────── refresh ───────────────────────────


class _Conn:
    def __init__(self):
        self.rollbacks = 0

    def rollback(self):
        self.rollbacks += 1


def test_refresh_stores_each_answer_and_counts_failures(monkeypatch):
    stored = {}
    monkeypatch.setattr(ue, "store", lambda conn, sym, dates: stored.setdefault(sym, dates))
    answers = {"AAPL": EventDates(earnings_date=date(2027, 1, 28)), "SPY": EventDates(), "BAD": None}
    counts = ue.refresh(_Conn(), ["AAPL", "BAD", "SPY"], fetch=answers.get)
    assert counts == {"ok": 2, "failed": 1, "skipped": 0}
    assert set(stored) == {"AAPL", "SPY"}, "a failed fetch writes nothing"


def test_one_failing_symbol_does_not_stop_the_rest(monkeypatch):
    stored = []
    monkeypatch.setattr(ue, "store", lambda conn, sym, dates: stored.append(sym))
    fetch = {"A": None, "B": None, "C": EventDates(ex_dividend_date=date(2026, 12, 30))}.get
    assert ue.refresh(_Conn(), ["A", "B", "C"], fetch=fetch)["ok"] == 1
    assert stored == ["C"]


def test_a_database_error_on_one_symbol_is_a_failure_not_a_crash(monkeypatch):
    def store(conn, sym, dates):
        if sym == "B":
            raise psycopg2.errors.CheckViolation("boom")
    monkeypatch.setattr(ue, "store", store)
    conn = _Conn()
    counts = ue.refresh(conn, ["A", "B", "C"], fetch=lambda s: EventDates(earnings_date=date(2027, 1, 28)))
    assert counts == {"ok": 2, "failed": 1, "skipped": 0}
    assert conn.rollbacks == 1


def test_a_missing_table_is_not_swallowed_per_symbol(monkeypatch):
    def store(conn, sym, dates):
        raise psycopg2.errors.UndefinedTable("relation upcoming_events does not exist")
    monkeypatch.setattr(ue, "store", store)
    with pytest.raises(psycopg2.errors.UndefinedTable):
        ue.refresh(_Conn(), ["A", "B"], fetch=lambda s: EventDates(earnings_date=date(2027, 1, 28)))


def test_the_deadline_leaves_the_rest_for_the_next_run(monkeypatch):
    monkeypatch.setattr(ue, "store", lambda *a: None)
    fetched = []

    def fetch(sym):
        fetched.append(sym)
        return EventDates()

    counts = ue.refresh(_Conn(), ["A", "B", "C"], fetch=fetch, deadline=float("-inf"))
    assert counts == {"ok": 0, "failed": 0, "skipped": 3}
    assert fetched == []


def test_refresh_with_nothing_to_do():
    assert ue.refresh(_Conn(), [], fetch=lambda s: None) == {"ok": 0, "failed": 0, "skipped": 0}


# ─────────────────────────── the table (live database) ───────────────────────────

TEST_SYMBOL = "TST_UPEV"


@pytest.fixture
def conn():
    from db import connect_for_tests

    c = connect_for_tests(skip=pytest.skip, fail=pytest.fail)
    try:
        with c.cursor() as cur:
            cur.execute("DELETE FROM instruments WHERE symbol = %s", (TEST_SYMBOL,))
            cur.execute("INSERT INTO instruments(symbol) VALUES (%s)", (TEST_SYMBOL,))
        c.commit()
        yield c
    finally:
        c.rollback()
        with c.cursor() as cur:
            cur.execute("DELETE FROM instruments WHERE symbol = %s", (TEST_SYMBOL,))
        c.commit()
        c.close()


def _stored(conn):
    return [r for r in ue.fetch_rows(conn, [TEST_SYMBOL])]


def test_store_inserts_then_replaces_in_place(conn):
    ue.store(conn, TEST_SYMBOL, EventDates(date(2027, 1, 27), date(2027, 2, 2), date(2026, 12, 30)))
    (row,) = _stored(conn)
    assert (row["earnings_date"], row["earnings_date_end"], row["ex_dividend_date"]) == (
        date(2027, 1, 27), date(2027, 2, 2), date(2026, 12, 30))
    ue.store(conn, TEST_SYMBOL, EventDates(earnings_date=date(2027, 1, 29)))
    (row,) = _stored(conn)
    assert (row["earnings_date"], row["earnings_date_end"], row["ex_dividend_date"]) == (date(2027, 1, 29), None, None), (
        "a confirmed date replaces the estimated window"
    )


def test_an_empty_answer_never_blanks_dates_already_stored(conn):
    ue.store(conn, TEST_SYMBOL, EventDates(earnings_date=date(2027, 1, 28), ex_dividend_date=date(2026, 12, 30)))
    before = _stored(conn)
    ue.store(conn, TEST_SYMBOL, EventDates())
    assert _stored(conn) == before


def test_an_empty_answer_still_records_that_the_symbol_was_checked(conn):
    ue.store(conn, TEST_SYMBOL, EventDates())
    (row,) = _stored(conn)
    assert row["earnings_date"] is None and row["fetched_at"] is not None


def test_the_table_refuses_a_window_that_ends_before_it_starts(conn):
    with pytest.raises(psycopg2.errors.CheckViolation):
        ue.store(conn, TEST_SYMBOL, EventDates(earnings_date=date(2027, 2, 2), earnings_date_end=date(2027, 1, 27)))
    conn.rollback()
    with conn.cursor() as cur, pytest.raises(psycopg2.errors.CheckViolation):
        cur.execute("INSERT INTO upcoming_events(symbol, earnings_date_end) VALUES (%s, '2027-01-27')", (TEST_SYMBOL,))
    conn.rollback()


def test_deleting_an_instrument_takes_its_cached_dates_with_it(conn):
    ue.store(conn, TEST_SYMBOL, EventDates(earnings_date=date(2027, 1, 28)))
    with conn.cursor() as cur:
        cur.execute("DELETE FROM instruments WHERE symbol = %s", (TEST_SYMBOL,))
    conn.commit()
    assert _stored(conn) == []


def test_refresh_end_to_end_against_the_table(conn):
    counts = ue.refresh(conn, [TEST_SYMBOL], fetch=lambda s: EventDates(earnings_date=date(2027, 1, 28)))
    assert counts["ok"] == 1
    assert _stored(conn)[0]["earnings_date"] == date(2027, 1, 28)


def test_fetch_rows_filters_by_symbol(conn):
    ue.store(conn, TEST_SYMBOL, EventDates(earnings_date=date(2027, 1, 28)))
    assert [r["symbol"] for r in ue.fetch_rows(conn, ["NOT_THERE"])] == []
    assert TEST_SYMBOL in [r["symbol"] for r in ue.fetch_rows(conn)]


def test_the_dashboard_query_reads_the_same_rows(conn):
    from dashboard import queries

    ue.store(conn, TEST_SYMBOL, EventDates(earnings_date=date(2027, 1, 28)))
    assert TEST_SYMBOL in [r["symbol"] for r in queries.upcoming_events(conn)]


def test_the_dashboard_query_reads_a_missing_table_as_no_events(conn):
    from dashboard import queries

    # The rename is never committed. Postgres DDL is transactional, this
    # connection sees its own uncommitted rename, and the query rolls back on
    # UndefinedTable, which puts the table back. A committed rename would leave
    # the database without the table if the run were killed before the restore.
    with conn.cursor() as cur:
        cur.execute("ALTER TABLE upcoming_events RENAME TO upcoming_events_off")
    try:
        assert queries.upcoming_events(conn) == []
    finally:
        conn.rollback()
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.upcoming_events'), to_regclass('public.upcoming_events_off')")
        assert cur.fetchone() == ("upcoming_events", None), "the table is back under its own name"
    conn.rollback()
