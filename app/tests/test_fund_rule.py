"""One rule for what a fund is (fd_store.is_fund), and what follows from it: no
company figures are shown for a fund, and none are bought."""

from __future__ import annotations

import fd_store
import fd_weekly_enrichment as enrich
import pytest
from dashboard import payload

ROWS = [{"symbol": "SCHD", "asset_type": "ETF"}, {"symbol": "NVDA", "asset_type": "stock"}]


@pytest.mark.parametrize("symbol, asset_type, fund", [
    ("SCHD", "ETF", True), ("SCHD", " etf ", True), ("BTCX", "Crypto", True),
    ("GLD", None, True), ("gld", "stock", True),       # on the built-in list
    ("NVDA", "stock", False), ("NVDA", "Stock", False), ("NVDA", None, False), ("NVDA", "", False),
])
def test_is_fund(symbol, asset_type, fund):
    assert fd_store.is_fund(symbol, asset_type) is fund


def test_fund_symbols_reads_the_recorded_type(monkeypatch):
    monkeypatch.setattr(fd_store, "_fetch_all", lambda conn, sql, params=None: ROWS)
    assert fd_store.fund_symbols(None, ["schd", "NVDA", "VOO", "NEW"]) == {"SCHD", "VOO"}


def test_the_fundamentals_view_shows_no_company_figures_for_a_fund(monkeypatch):
    # Rows stored from before the fund was recognised are the trust's figures.
    monkeypatch.setattr(fd_store, "_fetch_all", lambda conn, sql, params=None: ROWS)
    monkeypatch.setattr(fd_store, "latest_facts", lambda conn, sym: {"name": sym + " name"})
    monkeypatch.setattr(fd_store, "latest_metrics", lambda conn, sym: {"pe_ratio": 512.66})
    monkeypatch.setattr(fd_store, "recent_financials", lambda *a, **k: [])
    for name in ("recent_earnings", "recent_filings", "recent_insiders", "top_holders"):
        monkeypatch.setattr(fd_store, name, lambda *a, **k: [])
    out = payload.build_fundamentals(None, ("SCHD", "NVDA"))
    assert out["SCHD"]["isEtf"] is True and out["SCHD"]["metrics"] is None
    assert out["SCHD"]["name"] == "SCHD name"
    assert out["NVDA"]["isEtf"] is False and out["NVDA"]["metrics"]["pe_ratio"] == 512.66


def test_only_news_is_bought_for_a_fund(monkeypatch):
    monkeypatch.setattr(enrich, "read_cache", lambda sym, section: (None, False))
    _total, rows = enrich.build_plan(["SCHD", "NVDA"], funds={"SCHD"})
    assert [sec for sym, sec, _c, _s in rows if sym == "SCHD"] == ["news"]
    assert [sec for sym, sec, _c, _s in rows if sym == "NVDA"] == enrich.DEFAULT_EQUITY_SECTIONS
    assert enrich.sections_for("SCHD", profile="daily-light", funds={"SCHD"}) == []


def test_without_a_database_the_built_in_list_still_counts(monkeypatch, capsys):
    def down():
        raise RuntimeError("no password")
    monkeypatch.setattr(enrich, "load_config", down)
    assert enrich.funds_from_db(["VOO", "SCHD", "NVDA"]) == {"VOO"}
    assert "built-in ETF list" in capsys.readouterr().out
