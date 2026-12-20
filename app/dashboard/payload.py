"""Dashboard payload composition — pure functions over an open connection.

`build_payload_data` assembles the one JSON payload the embedded front-end
(static/app.js) consumes; `build_fundamentals` builds the Fundamentals view's
per-symbol enrichment. Callers own the connection lifecycle and caching
(streamlit_app.py wraps both in st.cache_data).
"""

from __future__ import annotations

import base64
import logging
import os
from collections import OrderedDict, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import benchmark
import fd_store
import holdings as holdings_module
import ledger_inputs
import market_overview
import market_window
import period_stats
import portfolio_kpis as kpis
import symbol_paths
import twr
import upcoming_events
from portfolio import compute_fifo_merged

from . import queries

log = logging.getLogger(__name__)

_LOGO_DIR = Path(__file__).resolve().parent / "static" / "logos"

# What the risk block's series is, stated in the payload (and in the UI
# caption): today's positions over historical closes. A price-risk view of the
# current basket, deliberately not the actual history the value chart shows.
RISK_BASIS = "current positions over historical closes (price-risk view, not a backtest)"


def _logo_data_uris(symbols) -> dict[str, str]:
    """Self-hosted ticker logos (cached by fetch_ticker_logos.py) as data
    URIs, so the dashboard makes zero third-party requests for symbols we
    have. Missing symbols simply aren't in the map — the browser falls back
    to the CDN."""
    out: dict[str, str] = {}
    for sym in symbols:
        # None for anything that does not look like a symbol: a path separator
        # in an operator-entered symbol must not read a file from outside the
        # cache into the page.
        p = symbol_paths.logo_path(_LOGO_DIR, sym)
        if p is not None and p.is_file():
            out[sym] = "data:image/png;base64," + base64.b64encode(p.read_bytes()).decode("ascii")
    return out

TZ_NAME = queries.TZ_NAME
MAX_SERIES_POINTS = 180   # downsample PV ranges to keep the payload small
SPARK_POINTS = 40         # trailing snapshots per symbol for the 30-day spark


# ═══════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════


def _format_age(fetched_at) -> str:
    if fetched_at is None:
        return "—"
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    secs = (datetime.now(timezone.utc) - fetched_at).total_seconds()
    if secs < 60:
        return "just now"
    mins = int(secs // 60)
    if mins < 60:
        return f"{mins}m ago"
    hours = int(secs // 3600)
    if hours < 24:
        return f"{hours}h ago"
    # Hours used to run to 48, so a two-day-old headline read "35.2h ago" — a
    # unit nobody holds in their head, at a precision (0.1h is six minutes)
    # that means nothing on a story that old. This labels one thing, the
    # publication time of a news item, where the reader wants an ordering and
    # not a duration; past a day, the day count is the whole answer.
    return f"{int(hours // 24)}d ago"


def _in_snapshot_window(now_local) -> bool:
    """Whether the collector should be running now.

    Delegates to market_window so the freshness warning below can never
    disagree with the guard the collector actually applies — this used to
    restate the 15:15–23:15 rule and drifted from it by construction.
    """
    return market_window.is_open(now_local)


def _clean(v):
    """Recursively coerce DB values (Decimal / date / datetime) to JSON-safe."""
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def _series_gaps(pairs: list, since=None) -> list[dict]:
    """Stretches of a value series where a collection was owed and missing.

    A closed market is not a gap -- it is the calendar. Hatching every weekend
    would put ~52 marks on a 1Y chart and teach the reader to ignore the
    pattern, so the test is how many minutes of the COLLECTOR WINDOW the gap
    covers, not how long it is.

    `since` is when run tracking began. Earlier history is sparse because the
    collector was not running yet, not because it missed: on this install that
    alone was the difference between 86 marks on the 1Y chart and the handful
    that are actually misses.
    """
    out: list[dict] = []
    for (ms_a, _va), (ms_b, _vb) in zip(pairs, pairs[1:]):
        a = datetime.fromtimestamp(ms_a / 1000, tz=timezone.utc)
        b = datetime.fromtimestamp(ms_b / 1000, tz=timezone.utc)
        if since is not None and b <= since:
            continue
        owed = market_window.open_minutes_between(max(a, since) if since else a, b)
        if owed >= market_window.GAP_MINUTES:
            out.append({"from": ms_a, "to": ms_b, "openMinutes": owed})
    return out


def _downsample_pairs(pairs: list, cap: int = MAX_SERIES_POINTS) -> list:
    if len(pairs) <= cap:
        return pairs
    step = len(pairs) / cap
    out = [pairs[int(i * step)] for i in range(cap)]
    out[-1] = pairs[-1]
    return out


def _build_risk(price_by_day: dict, qty_map: dict, stocks: dict, held_syms: list,
                bench: str = benchmark.DEFAULT_BENCHMARK) -> dict:
    """Risk & analytics block: beta / vol / Sharpe / max drawdown / correlation.

    Works off the same daily-close buckets the TWR engine uses (last snapshot
    per reporting-local day, forward-filled across gaps). Like the PV chart, the
    portfolio series applies CURRENT quantities to historical prices — a
    price-risk view, not a full backtest. Needs ~20 trading days to activate.
    Beta is measured against `bench`, the configured benchmark (U-3).
    """
    from math import sqrt

    ANN = sqrt(252)
    MIN_OBS = 20
    syms = [s for s in held_syms if s in stocks and qty_map.get(s)]
    days = sorted(price_by_day.keys())[-380:]
    if not syms or len(days) < 3:
        return {"ok": False, "days": len(days), "benchmark": bench}

    track = syms + ([bench] if bench not in syms else [])
    filled: dict[str, list] = {s: [] for s in track}
    last: dict[str, float | None] = {s: None for s in track}
    for d in days:
        bucket = price_by_day.get(d) or {}
        for s in track:
            if bucket.get(s) is not None:
                last[s] = bucket[s]
            filled[s].append(last[s])

    rets: dict[str, list] = {}
    for s in track:
        seq = filled[s]
        rets[s] = [None] + [
            (seq[i] / seq[i - 1] - 1) if (seq[i] is not None and seq[i - 1]) else None
            for i in range(1, len(seq))
        ]

    def _mean(v):
        return sum(v) / len(v)

    def _cov(xs, ys):
        mx, my = _mean(xs), _mean(ys)
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (len(xs) - 1)

    def _pair(a_r, b_r):
        return [(x, y) for x, y in zip(a_r, b_r) if x is not None and y is not None]

    def _vol_sharpe(r_series):
        v = [x for x in r_series if x is not None]
        if len(v) < MIN_OBS:
            return None, None
        sd = sqrt(_cov(v, v))
        if sd == 0:
            return 0.0, None
        return sd * ANN * 100, _mean(v) / sd * ANN

    def _beta(r_series):
        p = _pair(r_series, rets.get(bench, []))
        if len(p) < MIN_OBS:
            return None
        xs = [a for a, _ in p]
        ys = [b for _, b in p]
        vy = _cov(ys, ys)
        return _cov(xs, ys) / vy if vy else None

    # portfolio value series on the aligned grid (current qty × filled price)
    pvals = [
        sum(qty_map[s] * filled[s][i] for s in syms)
        if all(filled[s][i] is not None for s in syms) else None
        for i in range(len(days))
    ]
    prets = [None] + [
        (pvals[i] / pvals[i - 1] - 1) if (pvals[i] is not None and pvals[i - 1]) else None
        for i in range(1, len(pvals))
    ]
    p_vol, p_sharpe = _vol_sharpe(prets)
    if p_vol is None:
        return {"ok": False, "days": sum(1 for r in prets if r is not None), "benchmark": bench}

    peak, max_dd = None, 0.0
    for v in pvals:
        if v is None:
            continue
        peak = v if peak is None or v > peak else peak
        if peak:
            max_dd = max(max_dd, (peak - v) / peak)

    # concentration over the invested book (cash excluded)
    mv = {s: qty_map[s] * stocks[s]["price"] for s in syms}
    book = sum(mv.values())
    by_weight = sorted(syms, key=lambda s: mv[s], reverse=True)
    weights = {s: (mv[s] / book * 100 if book else 0.0) for s in syms}

    per_symbol = []
    for s in by_weight:
        s_vol, s_sharpe = _vol_sharpe(rets[s])
        s_beta = _beta(rets[s])
        per_symbol.append({
            "sym": s,
            "weight": round(weights[s], 2),
            "beta": round(s_beta, 2) if s_beta is not None else None,
            "vol": round(s_vol, 1) if s_vol is not None else None,
            "sharpe": round(s_sharpe, 2) if s_sharpe is not None else None,
        })

    corr_syms = by_weight[:8]
    matrix = []
    for a in corr_syms:
        row = []
        for b in corr_syms:
            if a == b:
                row.append(1.0)
                continue
            p = _pair(rets[a], rets[b])
            if len(p) < MIN_OBS:
                row.append(None)
                continue
            xs = [x for x, _ in p]
            ys = [y for _, y in p]
            va, vb = _cov(xs, xs), _cov(ys, ys)
            row.append(round(_cov(xs, ys) / sqrt(va * vb), 2) if va and vb else None)
        matrix.append(row)

    p_beta = _beta(prets)
    return {
        "ok": True,
        "benchmark": bench,
        "days": sum(1 for r in prets if r is not None),
        "portfolio": {
            "beta": round(p_beta, 2) if p_beta is not None else None,
            "vol": round(p_vol, 1),
            "sharpe": round(p_sharpe, 2) if p_sharpe is not None else None,
            "maxDD": round(max_dd * 100, 1),
        },
        "perSymbol": per_symbol,
        "concentration": {
            "top1": {"sym": by_weight[0], "pct": round(weights[by_weight[0]], 1)} if by_weight else None,
            "top3Pct": round(sum(weights[s] for s in by_weight[:3]), 1),
            "positions": len(syms),
        },
        "corr": {"syms": corr_syms, "m": matrix},
    }


def _safe_url(u) -> str:
    """Only allow http(s) links through — blocks javascript:/data: scheme XSS
    in externally-sourced news URLs before they reach an href."""
    if isinstance(u, str):
        s = u.strip()
        if s[:7].lower() == "http://" or s[:8].lower() == "https://":
            return s
    return ""


# ═══════════════════════════════════════════════════════════
# Main payload
# ═══════════════════════════════════════════════════════════


# `build_payload_data` runs the section builders below in dependency order.
# Each is a plain function of the rows it is handed, so a figure on the
# dashboard can be traced to the query rows that produced it.


def _cash_total(cash_rows) -> float:
    """Latest USD cash balance per account, summed.

    A balance entered in another currency is left out — it is not dollars —
    and reported by the payload's `currencyWarnings` instead (audit F-11).
    """
    cash_latest: dict[str, float] = {}
    for r in cash_rows:
        if kpis.currency_of(r) != kpis.BASE_CURRENCY:
            continue
        acct = r["account"] or "(merged)"
        if acct not in cash_latest:
            cash_latest[acct] = float(r["cash"])
    return sum(cash_latest.values()) if cash_latest else 0.0


def _cash_accounts(cash_rows) -> list[dict]:
    """Each account's latest cash entry, with when it was entered.

    The one KPI that is not derived from anything: it is a figure the operator
    typed. Its evidence is therefore which account it belongs to, when it was
    last entered and in which currency — which only the server knows. `as_of`
    is the snapshot timestamp (the UI labels the tile "Cash (as entered) ·
    <date>", audit U-4); `asOf` is the same value under its pre-1.8 name.
    """
    out = []
    for r in cash_rows:
        as_of = r["ts"].isoformat() if r.get("ts") is not None else None
        currency = kpis.currency_of(r)
        out.append({
            "account": r["account"],
            "cash": round(float(r["cash"]), 2),
            "as_of": as_of,
            "asOf": as_of,
            "currency": currency,
            "inTotal": currency == kpis.BASE_CURRENCY,
        })
    return out


def _spark_history(hist_rows) -> dict[str, list[float]]:
    """Trailing prices per symbol for the sparklines, capped to SPARK_POINTS."""
    sym_hist: dict[str, list[float]] = defaultdict(list)
    for r in hist_rows:
        if r.get("last_price") is not None:
            sym_hist[r["symbol"]].append(float(r["last_price"]))
    return {s: v[-SPARK_POINTS:] for s, v in sym_hist.items()}


def _held(fifo) -> tuple[dict[str, float], dict[str, float]]:
    """Open quantity and average cost per held symbol, from the FIFO frame."""
    qty_map: dict[str, float] = {}
    avgcost_map: dict[str, float] = {}
    if not fifo.empty:
        for _, row in fifo.iterrows():
            q = float(row["qty"])
            if q > 0:
                qty_map[row["symbol"]] = q
                avgcost_map[row["symbol"]] = float(row["avg_cost"])
    return qty_map, avgcost_map


def _sector_for(facts: dict, sym: str) -> str:
    if sym in fd_store.ETF_SYMBOLS:
        return "ETF"
    sec = (facts.get(sym) or {}).get("sector")
    return sec or "Other"


def _name_for(facts: dict, sym: str) -> str:
    nm = (facts.get(sym) or {}).get("name")
    return nm or sym


def _build_stocks(latest_rows, active_syms: set, prev_map: dict, sym_hist: dict, facts: dict) -> dict[str, dict]:
    """Quote card per actively-snapshotted symbol (held + watchlist).

    Old price_snapshots rows persist for sold symbols, but those are stale (no
    recent quote → 0% day change), so they are excluded from movers / breadth /
    heatmap / ticker.
    """
    stocks: dict[str, dict] = {}
    for r in latest_rows:
        sym = r["symbol"]
        if sym not in active_syms or r.get("last_price") is None:
            continue
        price = float(r["last_price"])
        # No prior-session price (brand-new symbol) → day change is unknown:
        # emit nulls so the UI shows "n/a" instead of a fake flat 0.00%.
        prev = prev_map.get(sym)
        if prev:
            day = round(price - prev, 4)
            day_pct = round(day / prev * 100, 2)
        else:
            prev = None
            day = None
            day_pct = None
        hist = sym_hist.get(sym) or [prev if prev is not None else price, price]
        stocks[sym] = {
            "sym": sym,
            "name": _name_for(facts, sym),
            "sector": _sector_for(facts, sym),
            "prev": round(prev, 4) if prev is not None else None,
            "price": round(price, 4),
            "day": day,
            "dayPct": day_pct,
            "hist": [round(h, 4) for h in hist],
        }
    return stocks


def _ts_prices(hist_rows) -> "OrderedDict[object, dict[str, float]]":
    """Price per symbol at each snapshot timestamp, in timestamp order."""
    ts_prices: "OrderedDict[object, dict[str, float]]" = OrderedDict()
    for r in hist_rows:
        if r.get("last_price") is None:
            continue
        ts_prices.setdefault(r["ts"], {})[r["symbol"]] = float(r["last_price"])
    return ts_prices


def _historical_series(ts_prices, lot_rows) -> list[tuple]:
    """(ts, portfolio value) at every snapshot, valuing the holdings actually
    held at that instant at the prices known then.

    This used to be today's share counts times the price at each snapshot,
    which is a hypothetical, not a history: a position bought last month
    appeared to have been held all year, one sold at a loss vanished from the
    record, and buying more rewrote every earlier point (audit F07). The
    reconstruction is the one ``twr`` and the MCP value-history tool already
    use, with a symbol's last known price carried across a snapshot it was
    missing from, so a single failed quote is not a cliff in the chart.
    """
    valued = holdings_module.value_series(
        lot_rows, list(ts_prices.items()), carry_forward=True
    )
    # Drop only the points before anything was held. After that a zero is a
    # fact — the securities were sold — and belongs on the chart as a flat
    # line at zero; dropping it (as `val > 0` did) made the chart bridge from
    # the last funded day straight to a re-entry and left the gap detector
    # nothing to stand on (re-audit F07).
    out: list[tuple] = []
    funded = False
    for ts, val in valued:
        if val > 0:
            funded = True
        if funded:
            out.append((ts, val))
    return out


def _series_since(full_series, jer, today_jer, now_utc, cutoff_days=None, today_only=False) -> list:
    """[epoch_ms, value] pairs for one chart range, so hover can show date/value."""
    out = []
    for ts, val in full_series:
        tsa = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        if today_only:
            keep = tsa.astimezone(jer).date() == today_jer
        else:
            keep = cutoff_days is None or tsa >= now_utc - timedelta(days=cutoff_days)
        if keep:
            out.append([int(tsa.timestamp() * 1000), round(val, 2)])
    return out


def _value_ranges(conn, full_series, jer, today_jer, now_utc) -> tuple[dict, dict, list, dict]:
    """Portfolio-value series per chart range and the collection gaps.

    Returns (pv, pv_gaps, gaps_all, pv_basis). `pv_basis` says what each range
    actually covers, so a 1Y chart that fell back to the whole history is
    labelled as such instead of passing for a year (audit F-14).
    """
    def since(cutoff_days=None, today_only=False):
        return _series_since(full_series, jer, today_jer, now_utc, cutoff_days, today_only)

    # Gaps are measured on the FULL series and downsampling happens after, or
    # the thinning applied to a long range would read as an outage: 1Y keeps
    # every Nth point, and the distance between two kept points says nothing
    # about whether a collection was missed between them.
    pv_full = {
        "1D": since(today_only=True),
        "1W": since(7),
        "1M": since(30),
        "1Y": since(365),
    }
    pv = {k: _downsample_pairs(v) for k, v in pv_full.items()}
    # A narrow window is left EMPTY when it has no points, never backfilled from a
    # wider one. Substituting silently made the chart label lie: before the day's
    # first snapshot — every morning, and all weekend, when the gap is ~64h — "1D"
    # was drawing up to a year of history and reporting its change as the day's.
    # The client picks the narrowest range that actually has data.
    # 1Y is the one exception: it stands in for "everything", so an install whose
    # history predates the window still has a chart to show.
    pv_basis = {"1D": "today", "1W": "trailing_7d", "1M": "trailing_30d", "1Y": "trailing_365d"}
    if len(pv["1Y"]) < 2:
        pv_full["1Y"] = since(None)
        pv["1Y"] = _downsample_pairs(pv_full["1Y"])
        pv_basis["1Y"] = "all_history"

    runs_since = queries.first_snapshot_run_ts(conn)
    if runs_since is not None and runs_since.tzinfo is None:
        runs_since = runs_since.replace(tzinfo=timezone.utc)
    # Scanned once over the whole history rather than once per range. A range
    # is a contiguous tail of the same series, so every gap inside it is a gap
    # of the full series; filtering by its first timestamp gives the identical
    # answer, and the same list then serves the per-symbol price chart, whose
    # ranges are its own. A collection gap is a property of the collector, not
    # of any one symbol or window.
    # Over the whole history, not the 1Y window: the price chart has an ALL
    # range, and basing this on a year would have silently reported no gaps
    # before it while showing the data that has them.
    gaps_all = _series_gaps(since(None), runs_since)
    pv_gaps = {
        k: [g for g in gaps_all if v and g["from"] >= v[0][0]]
        for k, v in pv_full.items()
    }
    return pv, pv_gaps, gaps_all, pv_basis


def _symbol_lists(holdings, watch_rows, stocks, qty_map) -> tuple[list, list, list, list]:
    """Held symbols by market value, watchlist symbols, ticker tape and rail."""
    held_syms = [h["sym"] for h in sorted(
        holdings, key=lambda h: qty_map.get(h["sym"], 0) * stocks[h["sym"]]["price"], reverse=True
    )]
    watch_syms = [r["symbol"] for r in watch_rows if r["symbol"] in stocks]
    tape_syms = list(dict.fromkeys(held_syms + watch_syms + list(stocks.keys())))[:14]
    rail_watch = (watch_syms or held_syms)[:8]
    return held_syms, watch_syms, tape_syms, rail_watch


def _market_overview(conn) -> tuple[list, str | None]:
    """Benchmark strip, and the reason it is missing when it is.

    Read through its own module and its own query, deliberately isolated from
    `stocks`/`holdings`: benchmarks must not be able to reach allocation,
    movers, risk or the news universe. They have no lots either, so the P&L
    engines cannot see them at all.

    A context strip is never worth failing the whole dashboard for — but an
    empty strip that says nothing is the failure the audit called out: the
    page looked complete while a query had died. The second value is what the
    payload's `degraded` list carries to the banner.
    """
    try:
        return market_overview.overview(conn), None
    except Exception as e:
        log.exception("market overview unavailable")
        return [], f"market overview: {type(e).__name__}"


def _news_feed(conn, held_syms, watch_syms, stocks) -> tuple[list[dict], str | None]:
    """News rows for the held + watchlist universe, shaped for the feed, and
    the reason they are missing when they are (see _market_overview)."""
    news_universe = list(dict.fromkeys(held_syms + watch_syms)) or list(stocks.keys())
    try:
        news_rows = fd_store.recent_news(conn, news_universe, limit=24) if news_universe else []
    except Exception as e:
        log.exception("news feed unavailable")
        return [], f"news: {type(e).__name__}"
    news = []
    for r in news_rows:
        body = r.get("summary") or r.get("description") or ""
        news.append({
            "sym": r.get("symbol") or "",
            "title": r.get("title") or "—",
            "body": body[:280] if isinstance(body, str) else "",
            "src": r.get("source") or "News",
            "time": _format_age(r.get("published_at")),
            "url": _safe_url(r.get("url")),
        })
    return news, None


def _upcoming_events(conn, held_syms, watch_syms, today) -> tuple[list[dict], str | None, str | None]:
    """Upcoming earnings / ex-dividend dates for held + watchlist symbols, when
    the newest of them was fetched, and the reason they are missing when they
    are (see _market_overview). Read from the `upcoming_events` cache the
    collector fills; nothing here calls Yahoo."""
    universe = set(held_syms) | set(watch_syms)
    try:
        rows = [r for r in queries.upcoming_events(conn) if r["symbol"] in universe]
    except Exception as e:
        log.exception("upcoming events unavailable")
        return [], None, f"upcoming events: {type(e).__name__}"
    events = upcoming_events.build_calendar(rows, today, held=held_syms)
    stamps = [r["fetched_at"] for r in rows if r.get("fetched_at") is not None]
    return events, (max(stamps).isoformat() if stamps else None), None


def _fund_symbols(instr_attr_rows, syms) -> list[str]:
    """Symbols that are funds (ETFs and the like), for outbound research links
    that differ by asset type. An instrument whose asset_type is anything but
    'stock' is a fund, as is a symbol on the Financial Datasets ETF list; a
    symbol with neither on record is treated as a stock."""
    typed = {r["symbol"]: str(r.get("asset_type") or "").strip().lower() for r in instr_attr_rows}
    return sorted(
        s for s in syms
        if s in fd_store.ETF_SYMBOLS or typed.get(s, "stock") not in ("", "stock")
    )


def _realized_by_symbol(fifo) -> list[dict]:
    # Per symbol as well as in total: the Realized P&L panel was the one that
    # could show no rows behind its number. Symbols that never sold contribute
    # exactly zero and are left out rather than listed as a row of noughts.
    if fifo.empty:
        return []
    rows = [
        {"sym": r["symbol"], "realized": round(float(r["realized_pnl"]), 2)}
        for _i, r in fifo.iterrows()
        if abs(float(r["realized_pnl"])) >= 0.005
    ]
    rows.sort(key=lambda d: d["realized"], reverse=True)
    return rows


def _income_totals(income_rows, today_jer) -> tuple[float, float]:
    """All-time and trailing-twelve-month income (dividends/interest).

    Handed USD rows only: build_payload_data splits the income by currency
    first, so a dividend recorded in another currency is never added to a
    dollar total (audit Q-8).
    """
    total_income = sum(float(r["amount"]) for r in income_rows if r.get("amount") is not None)
    ttm_cut = today_jer - timedelta(days=365)
    ttm_income = sum(
        float(r["amount"]) for r in income_rows
        if r.get("amount") is not None and r.get("pay_date") and r["pay_date"] >= ttm_cut
    )
    return total_income, ttm_income


def _position_rows(fifo, latest_map: dict) -> list[dict]:
    """FIFO rows with their latest quote (None when unpriced), for the roll-up."""
    if fifo.empty:
        return []
    return [
        {"symbol": r["symbol"], "qty": r["qty"], "open_cost": r["open_cost"],
         "realized_pnl": r["realized_pnl"], "last_price": latest_map.get(r["symbol"])}
        for _i, r in fifo.iterrows()
    ]


def _kpi_block(
    fifo, qty_map, latest_map, stocks, second_rows, lot_rows, income_rows,
    cash_rows, cash, holdings, watch_rows, today_jer,
) -> dict:
    """Portfolio-level roll-ups, computed server-side.

    Market value, cost and P&L come from portfolio_kpis, the definitions the
    Advisor snapshot and the executive report use too. A held position with no
    quote is left out of market value and unrealized P&L and its cost is
    reported as `unpricedCostBasis` (audit F-12 / Q-2); total return is over
    peak net invested capital (audit F-5 / Q-4). See docs/methodology.md.
    """
    total_fees = sum(float(r["fees"]) for r in lot_rows if r.get("fees") is not None)
    # Income (dividends/interest), a SEPARATE additive return term.
    total_income, ttm_income = _income_totals(income_rows, today_jer)
    s = kpis.summary(_position_rows(fifo, latest_map), lot_rows, income=kpis.to_dec(total_income))
    total_market = float(s["market_value"])
    held = [sym for sym in qty_map if sym in stocks]
    # Day-change roll-ups only over symbols with a known prior close.
    with_prev = [sym for sym in held if stocks[sym]["prev"] is not None]
    prev_value = sum(qty_map[sym] * stocks[sym]["prev"] for sym in with_prev)
    day_change = sum(qty_map[sym] * (stocks[sym]["price"] - stocks[sym]["prev"]) for sym in with_prev)
    # Restricted to symbols that appear in BOTH snapshots, so the two sides have
    # to be summed over that same set -- a portfolio total taken from the value
    # series is a different figure over a different set, and the dashboard used
    # to derive one that missed this by ~40c while presenting it as the terms.
    second_latest = {r["symbol"]: float(r["last_price"]) for r in second_rows if r.get("last_price") is not None}
    delta_syms = [sym for sym in held if sym in second_latest]
    delta_prev = sum(qty_map[sym] * second_latest[sym] for sym in delta_syms)
    delta_curr = sum(qty_map[sym] * stocks[sym]["price"] for sym in delta_syms)
    invested = s["invested_capital"]

    def money(x) -> float:
        return round(float(x), 2)

    def ratio(x) -> float | None:
        return kpis.as_float(x, 2)

    return {
        "totalValue": round(total_market + cash, 2),
        "marketValue": money(s["market_value"]),
        "cash": round(cash, 2),
        "cashAccounts": _cash_accounts(cash_rows),
        # Open cost of every held position, priced or not, and its two parts.
        # unrealized = marketValue - pricedCostBasis; the unpriced part has no
        # market value to compare against and is not a loss.
        "costBasis": money(s["cost_basis"]),
        "pricedCostBasis": money(s["priced_cost_basis"]),
        "unpricedCostBasis": money(s["unpriced_cost_basis"]),
        "unpricedSymbols": s["unpriced_symbols"],
        "dayChange": round(day_change, 2),
        # Null, not 0.0, when no held position has a priced previous close:
        # there is no day move to report (the MCP's daily_change_pct agrees).
        "dayChangePct": round(day_change / prev_value * 100, 2) if prev_value else None,
        "unrealized": money(s["unrealized_pnl"]),
        "unrealizedPct": ratio(s["unrealized_pct"]),
        "realized": money(s["realized_pnl"]),
        "realizedBySymbol": _realized_by_symbol(fifo),
        "investedCapital": money(invested),
        "totalReturnPct": ratio(s["total_return_pct"]),
        "totalReturnBasis": kpis.TOTAL_RETURN_BASIS,
        "totalReturnPartial": s["total_return_partial"],
        "deltaLast": round(delta_curr - delta_prev, 2),
        "deltaLastPrev": round(delta_prev, 2),
        "deltaLastCurr": round(delta_curr, 2),
        "deltaLastSyms": len(delta_syms),
        # Every open position (quantity > 0), priced or not — the MCP's
        # active_symbols. `holdings` lists only the priced ones.
        "activeCount": len(qty_map),
        "watchlistCount": len(watch_rows),
        "totalFees": round(total_fees, 2),
        # Lifetime fees over the same lifetime denominator as total return; over
        # the cost still open, selling most of the book made it explode.
        "feeDragPct": ratio(kpis.pct(kpis.to_dec(total_fees), invested)),
        "dividends": round(total_income, 2),
        "dividendsTtm": round(ttm_income, 2),
        # Yield on cost is trailing income over what the open positions cost.
        "yieldOnCostPct": ratio(kpis.pct(kpis.to_dec(ttm_income), s["cost_basis"])),
        "totalReturnWithIncomePct": ratio(s["total_return_with_income_pct"]),
    }


def _price_by_day(ts_prices, jer) -> dict:
    """Per-day price map for the TWR engine, keyed by local date."""
    price_by_day: dict = {}
    for ts, pr in ts_prices.items():
        tsa = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        bucket = price_by_day.setdefault(tsa.astimezone(jer).date(), {})
        for s, p in pr.items():
            bucket[s] = p
    return price_by_day


def _returns_and_stats(lot_rows, income_rows, price_by_day, today_jer,
                       bench: str = benchmark.DEFAULT_BENCHMARK,
                       bench_label: str | None = None) -> tuple[dict, dict]:
    """Multi-period TIME-WEIGHTED returns against the configured benchmark, and
    the period statistics.

    TWR reconstructs historical holdings, so a contribution is not mistaken
    for a gain nor a sale for a loss. See app/twr.py for the day-level
    convention (purchases start-weighted, proceeds end-weighted). The
    benchmark is `bench`: PORTFOLIODB_BENCHMARK_SYMBOL, resolved by
    app/benchmark.py exactly as the MCP resolves it (audit U-3).
    """
    twr_lots = [
        {"symbol": r["symbol"], "side": r["side"], "trade_date": r["trade_date"],
         "quantity": float(r["quantity"]), "price": float(r["price"]),
         "fees": float(r["fees"] or 0),
         # The holdings walk matches per (symbol, account) in processing
         # order, as the engines do (audit R-1, F-1).
         "id": r.get("id"), "account": r.get("account")}
        for r in lot_rows
    ]
    twr_divs = [
        {"pay_date": r["pay_date"], "amount": float(r["amount"])}
        for r in income_rows if r.get("pay_date") and r.get("amount") is not None
    ]
    records = twr.build_daily_records(twr_lots, price_by_day, twr_divs)
    pv_ret = twr.period_returns(records, today_jer)
    # Period statistics ride the same growth curve as the returns strip, so
    # "best month" and the MTD figure can never disagree.
    stats_block = period_stats.build(twr.growth_curve(records), today=today_jer)
    bench_records = twr.benchmark_records(price_by_day, bench)
    bench_ret = twr.period_returns(bench_records, today_jer)
    returns_strip = {
        "basis": "Time-weighted return (contributions and withdrawals are not gains or losses).",
        "benchmark": f"{bench_label or bench} (price return, excl. its dividends)",
        "benchmarkSymbol": bench,
        # False when no quote of the benchmark is on file: its column is then
        # empty because nothing collects it, not because it returned nothing.
        "benchmarkAvailable": bool(bench_records),
        "periods": [
            {"period": p, "portfolio": pv_ret.get(p), "benchmark": bench_ret.get(p)}
            for p in ("1D", "WTD", "MTD", "YTD", "1Y", "MAX")
        ],
    }
    return returns_strip, stats_block


def _allocations(qty_map, stocks, instr_attr_rows, fact_rows, facts) -> dict:
    """Market-value weights by sector, asset class, currency and region.

    All three dims read off `instruments` (enriched by enrich_instruments.py);
    fd_company_facts.sector is only a fallback for un-enriched equities.
    """
    attr_map = {r["symbol"]: r for r in instr_attr_rows}
    fd_sector_map = {r["symbol"]: r.get("sector") for r in fact_rows}

    def sector_of(sym: str) -> str | None:
        return (attr_map.get(sym) or {}).get("sector") or fd_sector_map.get(sym) or _sector_for(facts, sym)

    def attr(key: str):
        return lambda s: (attr_map.get(s) or {}).get(key)

    def alloc(dim_fn):
        buckets: dict[str, float] = {}
        for sym, q in qty_map.items():
            if sym not in stocks:
                continue
            mv = q * stocks[sym]["price"]
            if mv <= 0:
                continue
            key = dim_fn(sym) or "Unknown"
            buckets[key] = buckets.get(key, 0.0) + mv
        total = sum(buckets.values())
        return [
            {"key": k, "value": round(v, 2),
             "pct": round(v / total * 100, 2) if total else 0.0}
            for k, v in sorted(buckets.items(), key=lambda kv: kv[1], reverse=True)
        ]

    return {
        "sector": alloc(sector_of),
        "asset_class": alloc(attr("asset_type")),
        "currency": alloc(attr("currency")),
        "region": alloc(attr("country")),
    }


def _latest_prices_table(latest_rows, jer) -> list[dict]:
    out = []
    for r in latest_rows:
        tsa = r["ts"]
        out.append({
            "symbol": r["symbol"],
            "last": float(r["last_price"]) if r.get("last_price") is not None else None,
            "bid": float(r["bid"]) if r.get("bid") is not None else None,
            "ask": float(r["ask"]) if r.get("ask") is not None else None,
            "source": r.get("source") or "—",
            "ts": tsa.astimezone(jer).strftime("%Y-%m-%d %H:%M") if tsa else "—",
        })
    return out


def _price_charts(hist_rows, lot_rows, chart_syms: set, jer) -> tuple[dict, dict]:
    """Per-symbol price history and trade markers for the rich chart."""
    sym_series: dict[str, list] = defaultdict(list)
    for r in hist_rows:
        if r["symbol"] in chart_syms and r.get("last_price") is not None:
            tsa = r["ts"] if r["ts"].tzinfo else r["ts"].replace(tzinfo=timezone.utc)
            sym_series[r["symbol"]].append([int(tsa.timestamp() * 1000), round(float(r["last_price"]), 4)])
    price_hist = {s: _downsample_pairs(v) for s, v in sym_series.items()}

    sym_lots: dict[str, list] = defaultdict(list)
    for r in lot_rows:
        td = r.get("trade_date")
        sym_lots[r["symbol"]].append({
            "side": r["side"],
            "ts": int(datetime(td.year, td.month, td.day, tzinfo=jer).timestamp() * 1000) if td else None,
            "qty": float(r["quantity"]),
            "price": float(r["price"]),
        })
    return price_hist, sym_lots


def _history_tables(hist_lot_rows, snaplog_rows, jer) -> tuple[list, list]:
    hist_lots = [{
        "id": r["id"], "symbol": r["symbol"], "account": r["account"] or "(none)",
        "side": r["side"], "date": r["trade_date"].isoformat() if r.get("trade_date") else "—",
        "qty": float(r["quantity"]), "price": float(r["price"]),
        "fees": float(r["fees"]) if r.get("fees") is not None else 0.0,
        "notes": r.get("notes") or "",
    } for r in hist_lot_rows]
    snap_log = [{
        "ts": r["ts"].astimezone(jer).strftime("%Y-%m-%d %H:%M") if r["ts"] else "—",
        "symbols": int(r["symbols"]), "source": r.get("source") or "—",
    } for r in snaplog_rows]
    return hist_lots, snap_log


def _snapshot_status(snaprun_rows, jer) -> dict:
    """Last snapshot-run status (ports the old sidebar widget)."""
    if not snaprun_rows:
        return {"text": "No snapshots recorded yet", "level": "none"}
    run = snaprun_rows[0]
    now_jer = datetime.now(jer)
    ts_end = run.get("ts_end")
    ts_end_jer = ts_end.astimezone(jer) if ts_end else None
    when = ts_end_jer.strftime("%Y-%m-%d %H:%M") if ts_end_jer else "in progress"
    status = run.get("status")
    if status == "running":
        return {"text": "Snapshot in progress", "level": "info"}
    if status == "failed":
        return {"text": f"Snapshot failed · {when}", "level": "error"}
    if status == "partial":
        return {
            "text": f"Partial · {run.get('symbols_ok')}/{run.get('symbols_total')} · {when}",
            "level": "error",
        }
    level = "ok"
    if ts_end_jer and _in_snapshot_window(now_jer) and (now_jer - ts_end_jer).total_seconds() / 60 > 60:
        level = "warn"
    return {"text": f"Last snapshot {when} · {run.get('symbols_ok') or 0} symbols", "level": level}


_TRUTHY = {"1", "true", "yes", "on"}


def _config(tz_name: str) -> dict:
    """Settings the front end must follow rather than assume.

    `benchmark_symbol` is resolved by app/benchmark.py, the same rule the MCP
    uses (audit U-3); `logo_cdn` is PORTFOLIODB_LOGO_CDN (truthy -> true,
    default false), whether the browser may fetch a logo the server has not
    cached from a third-party CDN.
    """
    bench = benchmark.benchmark_symbol()
    return {
        "benchmark_symbol": bench,
        "benchmark_label": benchmark.benchmark_label(bench),
        "reporting_tz": tz_name,
        "currency": kpis.BASE_CURRENCY,
        "logo_cdn": (os.getenv("PORTFOLIODB_LOGO_CDN") or "").strip().lower() in _TRUTHY,
    }


def _alerts(alert_rows, latest_rows, ledger) -> list[dict]:
    """Active price alerts, each evaluated against its symbol's latest quote.

    `level` is what the operator entered. A split recorded after the alert was
    created restates it with the same actions as the quote (the prepared
    ledger, as for every other price), so a 2:1 does not trip every "below"
    alert on the symbol; `effective_level` is the figure actually compared.
    `triggered` is None when the symbol has no quote: unknown, not false.
    """
    latest = {
        r["symbol"]: r for r in latest_rows if r.get("last_price") is not None
    }
    out = []
    for r in alert_rows:
        sym = str(r["symbol"]).upper()
        level = float(r["level"])
        created = r.get("created_at")
        effective = level
        if created is not None:
            (_w, _s, effective), = ledger.price_points([(created, sym, level)])
        q = latest.get(sym)
        last = float(q["last_price"]) if q else None
        if last is None:
            triggered = None
        elif r["direction"] == "above":
            triggered = last >= effective
        else:
            triggered = last <= effective
        out.append({
            "id": r["id"],
            "symbol": sym,
            "direction": r["direction"],
            "level": level,
            "effective_level": round(effective, 8),
            "note": r.get("note"),
            "created_at": created.isoformat() if created is not None else None,
            "last_price": last,
            "last_price_ts": q["ts"].isoformat() if q and q.get("ts") is not None else None,
            "triggered": triggered,
        })
    return out


def _currency_warnings(instr_attr_rows, lot_rows, qty_map, income_rows, cash_rows) -> list[dict]:
    """Anything recorded in a currency other than USD (audit F-11 / Q-8)."""
    return kpis.currency_warnings(
        instruments=instr_attr_rows,
        traded_symbols={r["symbol"] for r in lot_rows},
        held_symbols=set(qty_map),
        income=income_rows,
        cash=cash_rows,
    )


def build_payload_data(conn, fundamentals_loader) -> dict:
    """Assemble the live PDB-shaped feed consumed by the embedded design.

    `fundamentals_loader` is called with a tuple of symbols and must return
    the fundamentals dict — the Streamlit shell passes its cached
    load_fundamentals so the 900s TTL is preserved.
    """
    # Lots and every price series come through the prepared ledger: restated
    # into post-split units with the recorded corporate actions, the same rows
    # the MCP tools and the reports compute from. Before this, the dashboard
    # ran the shared FIFO engine over raw rows and disagreed with the MCP side
    # the day a split was recorded (audit F03). recent_lots stays raw: it is
    # the Manage page's trade-history table and shows what was entered.
    ledger = ledger_inputs.load(conn)
    lot_rows = ledger.lots
    latest_rows = ledger.price_rows(queries.latest_prices(conn))
    prev_rows = ledger.price_rows(queries.prev_close(conn))
    hist_rows = ledger.price_rows(queries.price_history(conn))
    fact_rows = queries.company_facts(conn)
    watch_rows = queries.watchlist_symbols(conn)
    cash_rows = queries.latest_cash_per_account(conn)
    # Income in another currency is not dollars: it is left out of every total
    # (KPIs and the TWR) and reported in currencyWarnings (audit Q-8).
    all_income_rows = queries.income_rows(conn)
    income_rows, _foreign_income = kpis.split_by_currency(all_income_rows)
    instr_attr_rows = queries.instrument_attrs(conn)
    second_rows = ledger.price_rows(queries.second_latest_prices(conn))
    hist_lot_rows = queries.recent_lots(conn)
    snaplog_rows = queries.snapshot_log(conn)
    snaprun_rows = queries.last_snapshot_run(conn)
    alert_rows = queries.price_alerts(conn)

    fifo = compute_fifo_merged(lot_rows)
    facts = {r["symbol"]: r for r in fact_rows}
    prev_map = {r["symbol"]: float(r["last_price"]) for r in prev_rows if r.get("last_price") is not None}
    cash = _cash_total(cash_rows)
    sym_hist = _spark_history(hist_rows)
    qty_map, avgcost_map = _held(fifo)

    # The universe of stocks is held + watchlist: the actively-snapshotted set.
    active_syms = set(qty_map) | {r["symbol"] for r in watch_rows}
    stocks = _build_stocks(latest_rows, active_syms, prev_map, sym_hist, facts)

    # holdings (qty > 0, priced)
    holdings = [
        {"sym": sym, "qty": qty, "avgCost": round(avgcost_map.get(sym, 0.0), 4)}
        for sym, qty in qty_map.items() if sym in stocks
    ]

    jer = ZoneInfo(TZ_NAME)
    today_jer = datetime.now(jer).date()
    now_utc = datetime.now(timezone.utc)

    # portfolio-value series per range: the holdings actually held at each
    # snapshot, at the prices known then (see _historical_series).
    ts_prices = _ts_prices(hist_rows)
    pv, pv_gaps, gaps_all, pv_basis = _value_ranges(
        conn, _historical_series(ts_prices, lot_rows), jer, today_jer, now_utc
    )

    held_syms, watch_syms, tape_syms, rail_watch = _symbol_lists(holdings, watch_rows, stocks, qty_map)
    # Sections that may fail without failing the page return their reason
    # alongside; the `degraded` list below is what the banner shows.
    markets, markets_problem = _market_overview(conn)
    news, news_problem = _news_feed(conn, held_syms, watch_syms, stocks)
    events, events_fetched_at, events_problem = _upcoming_events(conn, held_syms, watch_syms, today_jer)
    degraded = [p for p in (markets_problem, news_problem, events_problem) if p]
    latest_map = {r["symbol"]: r["last_price"] for r in latest_rows if r.get("last_price") is not None}
    kpi = _kpi_block(
        fifo, qty_map, latest_map, stocks, second_rows, lot_rows, income_rows,
        cash_rows, cash, holdings, watch_rows, today_jer,
    )
    config = _config(TZ_NAME)
    bench = config["benchmark_symbol"]

    price_by_day = _price_by_day(ts_prices, jer)
    returns_strip, stats_block = _returns_and_stats(
        lot_rows, income_rows, price_by_day, today_jer, bench, config["benchmark_label"]
    )
    alloc = _allocations(qty_map, stocks, instr_attr_rows, fact_rows, facts)
    # risk & analytics (beta / vol / Sharpe / drawdown / correlation). Unlike
    # the value chart above, this applies the CURRENT basket to historical
    # closes — a price-risk view, not a backtest — and the payload says so, as
    # the caption in the UI does, so a reader never mistakes it for history.
    risk = _build_risk(price_by_day, qty_map, stocks, held_syms, bench)
    risk["basis"] = RISK_BASIS
    latest_prices = _latest_prices_table(latest_rows, jer)

    chart_syms = set(qty_map) | set(watch_syms) | {bench}
    price_hist, sym_lots = _price_charts(hist_rows, lot_rows, chart_syms, jer)
    chart_sym_options = [s for s in held_syms if s in price_hist] + \
                        [s for s in watch_syms if s in price_hist and s not in qty_map]
    hist_lots, snap_log = _history_tables(hist_lot_rows, snaplog_rows, jer)
    snapshot_status = _snapshot_status(snaprun_rows, jer)

    # fundamentals (FD enrichment, cached separately)
    fd_universe = sorted(set(facts.keys()) | set(qty_map.keys()) | set(watch_syms))
    fundamentals = fundamentals_loader(tuple(fd_universe)) if fd_universe else {}
    fd_default = held_syms[0] if (held_syms and held_syms[0] in fundamentals) else (fd_universe[0] if fd_universe else None)

    return {
        # Settings the front end follows (benchmark, timezone, currency, logo
        # CDN). Added in 1.8.0; the front end tolerates its absence.
        "config": config,
        "stocks": stocks,
        "reportingTz": TZ_NAME,
        "logos": _logo_data_uris(stocks.keys()),
        "holdings": holdings,
        "cash": round(cash, 2),
        "pv": pv,
        "pvBasis": pv_basis,
        "pvGaps": pv_gaps,
        "gapsAll": gaps_all,
        "returns": returns_strip,
        "stats": stats_block,
        "alloc": alloc,
        "risk": risk,
        "markets": markets,
        "news": news,
        # Upcoming earnings and ex-dividend dates (cache table, migration 008),
        # soonest first; `soon` flags earnings within 7 days, `open` an
        # unconfirmed earnings window that has started, `stale` a date the
        # vendor has not confirmed lately. The front end tolerates their absence.
        "events": events,
        "eventsFetchedAt": events_fetched_at,
        # Funds among the displayed symbols: the research links point an ETF
        # at a different page than a stock.
        "etfSyms": _fund_symbols(instr_attr_rows, stocks.keys()),
        # Sections that failed and were left empty, named for the banner.
        "degraded": degraded,
        # Money recorded in another currency: what it is and what was done
        # with it (left out of totals, or included unconverted).
        "currencyWarnings": _currency_warnings(
            instr_attr_rows, lot_rows, qty_map, all_income_rows, cash_rows
        ),
        # Persistent price alerts (table price_alerts), evaluated on read.
        "alerts": _alerts(alert_rows, latest_rows, ledger),
        "tapeSyms": tape_syms,
        "watchSyms": rail_watch,
        # The engine every number on the shell was computed with. Labelled in
        # the UI because Data Health offers a FIFO/Average selector, and two
        # screens showing a different avg cost with neither saying which is
        # the failure this names away. Sourced here, next to the call.
        "engine": "FIFO",
        "kpi": kpi,
        "latestPrices": latest_prices,
        "priceHist": price_hist,
        "symLots": sym_lots,
        "chartSyms": chart_sym_options,
        "histLots": hist_lots,
        "snapLog": snap_log,
        "snapshot": snapshot_status,
        "fundamentals": fundamentals,
        "fdUniverse": fd_universe,
        "fdDefault": fd_default,
        "updatedAt": now_utc.isoformat(),
        "asOf": datetime.now(jer).strftime("%Y-%m-%d %H:%M"),
    }


# ═══════════════════════════════════════════════════════════
# Fundamentals view
# ═══════════════════════════════════════════════════════════


def build_fundamentals(conn, universe: tuple[str, ...]) -> dict:
    """Per-symbol Financial Datasets enrichment for the Fundamentals view.

    ETFs carry news only (no fundamentals) and are flagged accordingly.
    """
    out: dict[str, dict] = {}
    for sym in universe:
        is_etf = sym in fd_store.ETF_SYMBOLS
        facts = fd_store.latest_facts(conn, sym) or {}
        entry = {
            "name": facts.get("name") or sym,
            "sector": facts.get("sector") or ("ETF" if is_etf else "—"),
            "industry": facts.get("industry") or "—",
            "exchange": facts.get("exchange") or "—",
            "isEtf": is_etf,
            "metrics": None, "trend": [], "earnings": [],
            "filings": [], "insiders": [], "holders": [],
        }
        if is_etf:
            out[sym] = entry
            continue

        metrics = fd_store.latest_metrics(conn, sym)
        if metrics:
            entry["metrics"] = _clean({k: metrics.get(k) for k in (
                "pe_ratio", "ps_ratio", "ev_ebitda", "return_on_equity", "gross_margin",
                "operating_margin", "net_margin", "debt_to_equity", "current_ratio",
                "revenue_growth", "earnings_growth", "free_cash_flow_yield", "market_cap",
            )})

        income = fd_store.recent_financials(conn, sym, "income_statement", limit=8)
        cashflow = fd_store.recent_financials(conn, sym, "cash_flow_statement", limit=8)
        trend: dict[str, dict] = {}
        for r in income:
            p = r.get("report_period")
            if p is None:
                continue
            key = p.isoformat() if hasattr(p, "isoformat") else str(p)
            trend.setdefault(key, {"period": key})
            trend[key]["revenue"] = _clean(r.get("revenue"))
            trend[key]["net_income"] = _clean(r.get("net_income"))
        for r in cashflow:
            p = r.get("report_period")
            if p is None:
                continue
            key = p.isoformat() if hasattr(p, "isoformat") else str(p)
            trend.setdefault(key, {"period": key})
            trend[key]["fcf"] = _clean(r.get("free_cash_flow"))
        entry["trend"] = sorted(trend.values(), key=lambda d: d["period"])[-8:]

        entry["earnings"] = [_clean({
            "period": r.get("fiscal_period") or r.get("report_period"),
            "filing": r.get("filing_date"),
            "eps_actual": r.get("eps_actual"), "eps_estimate": r.get("eps_estimate"),
            "eps_surprise": r.get("eps_surprise"),
            "revenue_actual": r.get("revenue_actual"), "revenue_surprise": r.get("revenue_surprise"),
        }) for r in fd_store.recent_earnings(conn, sym, limit=8)]

        entry["filings"] = [_clean({
            "date": r.get("filing_date"), "type": r.get("filing_type"), "url": _safe_url(r.get("url")),
        }) for r in fd_store.recent_filings(conn, sym, limit=8)]

        entry["insiders"] = [_clean({
            "date": r.get("transaction_date"), "name": r.get("name"),
            "title": r.get("title") or ("Director" if r.get("is_board_director") else "—"),
            "type": r.get("transaction_type"),
            "shares": r.get("transaction_shares"), "price": r.get("transaction_price_per_share"),
            "value": r.get("transaction_value"),
        }) for r in fd_store.recent_insiders(conn, sym, limit=15)]

        entry["holders"] = [_clean({
            "investor": r.get("investor"), "period": r.get("report_period"),
            "shares": r.get("shares"), "value": r.get("market_value"), "price": r.get("price"),
        }) for r in fd_store.top_holders(conn, sym, limit=10)]

        out[sym] = entry
    return out
