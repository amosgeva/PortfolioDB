"""Fundamentals service tests — covers fd_store passthrough + ETF handling."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _fund_types(monkeypatch):
    """instruments.asset_type as these tests see it: SCHD is a fund that is not
    on the built-in list, everything else a stock."""
    import fd_store
    monkeypatch.setattr(fd_store, "fund_symbols", lambda conn, syms: {s for s in syms if s in ("SCHD", "GLD")})


def test_a_fund_returns_no_company_data_even_when_rows_are_stored(env_token, fake_db, monkeypatch):
    # The vendor files a fund's figures under the trust that runs it.
    from app.mcp.services import fundamentals
    import fd_store
    row = {"symbol": "X", "pe_ratio": 512.66, "revenue": 1}
    monkeypatch.setattr(fd_store, "latest_facts", lambda conn, sym: dict(row))
    monkeypatch.setattr(fd_store, "latest_metrics", lambda conn, sym: dict(row))
    monkeypatch.setattr(fd_store, "recent_financials", lambda conn, sym, kind, limit=4: [dict(row)])
    for name in ("recent_earnings", "recent_filings", "recent_insiders", "top_holders"):
        monkeypatch.setattr(fd_store, name, lambda conn, sym, limit=4: [dict(row)])

    def reads(sym):
        return [
            fundamentals.company_facts(sym), fundamentals.financial_metrics(sym),
            fundamentals.financial_statements(sym, "income_statement"), fundamentals.earnings_history(sym),
            fundamentals.filings(sym), fundamentals.insider_trades(sym), fundamentals.top_holders(sym),
        ]
    assert fundamentals.is_etf("schd")
    assert not any(reads("schd"))
    assert all(reads("NVDA"))


def test_is_etf_recognizes_known_etfs(env_token, fake_db):
    from app.mcp.services import fundamentals
    assert fundamentals.is_etf("GLD")
    assert fundamentals.is_etf("voo")  # case-insensitive
    assert not fundamentals.is_etf("NVDA")


def test_company_facts_returns_none_for_missing(env_token, fake_db, monkeypatch):
    from app.mcp.services import fundamentals
    import fd_store
    monkeypatch.setattr(fd_store, "latest_facts", lambda conn, sym: None)
    assert fundamentals.company_facts("NOPE") is None


def test_company_facts_scrubs_dates_and_decimals(env_token, fake_db, monkeypatch):
    from app.mcp.services import fundamentals
    import fd_store
    payload = {
        "symbol": "NVDA",
        "name": "Nvidia",
        "sector": "Information Technology",
        "fetched_at": datetime(2026, 5, 18, 12, 0, tzinfo=timezone.utc),
        "raw": {"any": "json"},
    }
    monkeypatch.setattr(fd_store, "latest_facts", lambda conn, sym: payload)
    out = fundamentals.company_facts("nvda")
    assert out["symbol"] == "NVDA"
    assert isinstance(out["fetched_at"], str)
    # The vendor's raw payload is never returned wholesale (audit M-6), and
    # its free-text columns come back marked as untrusted data.
    assert "raw" not in out
    assert out["name"] == {"untrusted_text": "Nvidia", "truncated": False}
    assert out["sector"] == "Information Technology"


def test_financial_statements_rejects_bad_type(env_token):
    from app.mcp.services import fundamentals
    with pytest.raises(ValueError):
        fundamentals.financial_statements("NVDA", "owner_earnings")


def test_news_with_empty_universe_returns_empty(env_token, monkeypatch):
    from app.mcp.services import fundamentals
    # No symbols → no DB hit, no rows.
    monkeypatch.setattr(fundamentals, "_default_news_universe", lambda: [])
    assert fundamentals.news() == []


def test_freshness_includes_all_fd_sections(env_token, fake_db):
    from app.mcp.services import fundamentals
    fake_db(
        responses=[(["max", "count"], [(datetime(2026, 5, 18, tzinfo=timezone.utc), 12)]) for _ in range(8)],
    )
    out = fundamentals.freshness()
    assert out["symbol"] is None
    assert set(out["sections"].keys()) == {
        "facts", "metrics", "statements", "earnings",
        "filings", "insiders", "ownership", "news",
    }
    facts = out["sections"]["facts"]
    assert facts["row_count"] == 12


def test_freshness_scopes_to_symbol(env_token, fake_db):
    from app.mcp.services import fundamentals
    fake_db(
        responses=[(["max", "count"], [(None, 0)]) for _ in range(8)],
    )
    out = fundamentals.freshness("AAPL")
    assert out["symbol"] == "AAPL"
    for s in out["sections"].values():
        assert s.get("row_count", 0) == 0


# ───────────────────────── upcoming events ─────────────────────────


def _today():
    from datetime import datetime
    from app.mcp.services.cutoff import LOCAL_TZ
    return datetime.now(LOCAL_TZ).date()


def _event_rows(today):
    from datetime import timedelta
    stamp = datetime(2026, 12, 18, 5, 30, tzinfo=timezone.utc)
    cols = ["symbol", "earnings_date", "earnings_date_end", "ex_dividend_date", "fetched_at"]
    rows = [
        ("AAPL", today + timedelta(days=40), None, today + timedelta(days=5), stamp),
        ("NVDA", today + timedelta(days=3), None, None, stamp),
        ("SPY", None, None, today + timedelta(days=10), stamp),
        ("OLD", today - timedelta(days=2), None, today - timedelta(days=9), stamp),
    ]
    return cols, rows


def test_upcoming_events_reads_the_cache_for_held_and_watched_symbols(env_token, fake_db):
    from app.mcp.services import fundamentals
    cols, rows = _event_rows(_today())
    fake_db(responses=[
        (["symbol", "held"], [("AAPL", True), ("NVDA", True), ("SPY", False), ("OLD", False)], "lot_open_quantities"),
        (cols, rows, "FROM upcoming_events"),
    ], cycle=False)
    out = fundamentals.upcoming_events()
    assert [(e["symbol"], e["kind"]) for e in out["events"]] == [
        ("NVDA", "earnings"), ("AAPL", "ex_dividend"), ("SPY", "ex_dividend"), ("AAPL", "earnings")]
    nvda = out["events"][0]
    assert nvda["days_until"] == 3 and nvda["earnings_within_soon_days"] is True and nvda["held"] is True
    assert out["events"][-1]["earnings_within_soon_days"] is False
    assert out["events"][2]["held"] is False, "SPY is only on the watchlist"
    assert out["earnings_soon_days"] == 7
    assert out["fetched_at"] == "2026-12-18T05:30:00+00:00"
    assert out["days_ahead"] == 90 and out["events"][0]["date_end"] is None
    assert out["stale_after_days"] == 3
    assert nvda["window_open"] is False
    assert nvda["fetched_at"] == "2026-12-18T05:30:00+00:00"
    assert isinstance(nvda["stale"], bool)


def test_upcoming_events_days_ahead_and_symbol_filter(env_token, fake_db):
    from app.mcp.services import fundamentals
    cols, rows = _event_rows(_today())
    fake_db(responses=[
        (["symbol", "held"], [("AAPL", True), ("NVDA", True)]),
        (cols, rows[:2], "ANY(%s)"),
    ], cycle=False)
    out = fundamentals.upcoming_events(["aapl", "nvda"], days_ahead=10)
    assert [(e["symbol"], e["kind"]) for e in out["events"]] == [("NVDA", "earnings"), ("AAPL", "ex_dividend")]


def test_upcoming_events_with_nothing_tracked_is_empty_not_an_error(env_token, fake_db):
    from app.mcp.services import fundamentals
    fake_db(responses=[(["symbol", "held"], [])], cycle=False)
    out = fundamentals.upcoming_events()
    assert out["events"] == [] and out["fetched_at"] is None


def test_upcoming_events_rejects_a_bad_window_and_bad_symbols(env_token):
    import pytest
    from app.mcp.services import fundamentals
    for days in (0, -1, 366, True, "90"):
        with pytest.raises(ValueError):
            fundamentals.upcoming_events(None, days)
    with pytest.raises(ValueError):
        fundamentals.upcoming_events([""], 30)
    with pytest.raises(ValueError):
        fundamentals.upcoming_events(["A"] * (fundamentals.MAX_NEWS_SYMBOLS + 1), 30)


def test_upcoming_events_is_a_registered_read_tool(env_token, fake_db):
    import asyncio
    from fastmcp import FastMCP
    from app.mcp.tools import fundamentals_tools

    mcp = FastMCP(name="t")
    fundamentals_tools.register(mcp)
    tools = asyncio.run(mcp.list_tools())
    tool = next(t for t in tools if t.name == "get_upcoming_events")
    props = tool.parameters["properties"]
    assert set(props) == {"symbols", "days_ahead"}
    assert props["days_ahead"]["maximum"] == 365
