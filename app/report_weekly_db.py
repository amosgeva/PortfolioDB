"""Generate a deterministic weekly PortfolioDB report from Postgres.

Purpose: provide the numeric source of truth for the Saturday weekly deep dive.
- Uses PortfolioDB snapshots, lots, and cash snapshots only.
- No hardcoded dates.
- No legacy SQLite fallback.
- Handles trades during the week by valuing start/end holdings as-of each snapshot date.
- States every quantity and price of the week in one unit basis (the end
  snapshot's), so a split inside the week is a share count, not a move.

Usage:
  python C:\\Install\\PortfolioDB\\app\\report_weekly_db.py
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

import fd_store
import holdings
import ledger_inputs
import portfolio_kpis as kpis
from db import connect, fetch_all, load_config
from portfolio import compute_fifo_merged
from reporting_utils import local_tz, money, pct, utf8_stdout

UTC = timezone.utc


def D(x) -> Decimal:
    if x is None:
        return Decimal("0")
    return Decimal(str(x))


def account_sort_key(acct: str | None) -> tuple[bool, str]:
    """Order accounts with the unnamed one first.

    The schema allows a NULL account and the CLIs allow omitting it, and
    Python will not order None against a string. Every place the report sorts
    accounts goes through this one key: 1.7.0 crashed in `positions_as_of`,
    1.7.2 fixed that helper and still crashed two sections later at the
    account-totals loop (re-audit N01). None and "" sort as distinct values.
    """
    return (acct is not None, acct or "")


def account_label(acct: str | None) -> str:
    """How an account is printed; the data keeps the stored value."""
    if acct is None:
        return "(no account)"
    if acct == "":
        return "(blank account)"
    return acct


def compact_money(x) -> str:
    if x is None:
        return "n/a"
    try:
        n = float(x)
    except (TypeError, ValueError):
        return "n/a"
    sign = "-" if n < 0 else ""
    n = abs(n)
    if n >= 1_000_000_000_000:
        return f"{sign}${n / 1_000_000_000_000:.2f}T"
    if n >= 1_000_000_000:
        return f"{sign}${n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{sign}${n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{sign}${n / 1_000:.2f}K"
    return f"{sign}${n:.2f}"


def fd_pct(x, digits: int = 1, signed: bool = False) -> str:
    """Format a fractional value as a percent. `signed=True` adds `+` for growth-style metrics."""
    if x is None:
        return "—"
    try:
        v = float(x) * 100
    except (TypeError, ValueError):
        return "—"
    fmt = f"{{:+.{digits}f}}%" if signed else f"{{:.{digits}f}}%"
    return fmt.format(v)


def fd_ratio(x, digits: int = 2) -> str:
    if x is None:
        return "—"
    try:
        return f"{float(x):.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def snapshot_at_or_after(conn, dt_utc: datetime, symbols=None):
    """First snapshot timestamp at or after ``dt_utc``.

    ``symbols`` restricts the search to rows quoting one of them. The market
    overview writes futures and index rows to price_snapshots at other times
    of day than the holdings collector, and a boundary that lands on one of
    those runs quotes nothing the ledger holds — the report then printed
    "Start securities: $0.00" and listed every holding as missing a price.
    """
    if symbols:
        rows = fetch_all(
            conn,
            "SELECT MIN(ts) AS ts FROM price_snapshots WHERE ts >= %s AND symbol = ANY(%s) AND last_price > 0",
            (dt_utc, sorted(symbols)),
        )
    else:
        rows = fetch_all(conn, "SELECT MIN(ts) AS ts FROM price_snapshots WHERE ts >= %s AND last_price > 0", (dt_utc,))
    return rows[0]["ts"] if rows and rows[0]["ts"] else None


def latest_snapshot(conn, symbols=None):
    """Newest snapshot timestamp, restricted like snapshot_at_or_after."""
    if symbols:
        rows = fetch_all(
            conn, "SELECT MAX(ts) AS ts FROM price_snapshots WHERE symbol = ANY(%s) AND last_price > 0", (sorted(symbols),)
        )
    else:
        rows = fetch_all(conn, "SELECT MAX(ts) AS ts FROM price_snapshots WHERE last_price > 0")
    return rows[0]["ts"] if rows and rows[0]["ts"] else None


def price_map(conn, ts: datetime, ledger: ledger_inputs.PreparedLedger | None = None) -> dict[str, Decimal]:
    """Quotes stamped at one snapshot, restated into ``ledger``'s units.

    The positions these are multiplied by come out of the prepared ledger in
    the end-of-week units, so a quote observed before a split that the ledger
    has applied must be restated too — otherwise the start-of-week quote is
    twice the end-of-week one for the same holding and the report prints a
    pure split as a 50% loss (1.7.2 re-audit, F03 case A). Without a ledger the
    raw quotes are returned.
    """
    # A zero quote is Yahoo's off-hours placeholder, not a price.
    rows = fetch_all(conn, "SELECT symbol, last_price FROM price_snapshots WHERE ts=%s AND last_price > 0", (ts,))
    points = [(ts, r["symbol"], float(r["last_price"])) for r in rows if r.get("last_price") is not None]
    if ledger is not None:
        points = ledger.price_points(points)
    return {sym: D(px) for _, sym, px in points}


def cash_entries_as_of(conn, ts: datetime) -> list[dict]:
    """Each account's latest cash entry at or before ``ts``, with its own
    timestamp and currency — the figure, and how old it is."""
    return fetch_all(
        conn,
        """
        SELECT DISTINCT ON (account) account, cash, ts, currency
        FROM cash_snapshots
        WHERE ts <= %s
        ORDER BY account, ts DESC
        """,
        (ts,),
    )


def usd_cash(entries: list[dict]) -> dict[str, Decimal]:
    """{account: cash} over USD entries; another currency is not dollars and
    is reported instead of summed (audit F-11)."""
    return {r["account"]: D(r["cash"]) for r in entries if kpis.currency_of(r) == kpis.BASE_CURRENCY}


def cash_as_of(conn, ts: datetime) -> dict[str, Decimal]:
    return usd_cash(cash_entries_as_of(conn, ts))


def stale_cash(entries: list[dict], since: datetime) -> list[dict]:
    """Cash entries last made before ``since`` (the week's start snapshot).

    The weekly change adds cash to securities, and cash is typed in by hand.
    An account whose balance was not re-entered during the week still shows
    last week's figure, so a purchase made this week appears as securities
    bought with money that never left cash — the change reads as a gain it is
    not (audit F-9). The report names those accounts next to the figure.
    """
    return [r for r in entries if r.get("ts") is not None and r["ts"] < since]


def positions_as_of(conn, asof_date) -> dict[tuple[str, str], Decimal]:
    """Return net qty by (account, symbol) for lots with trade_date <= asof_date.

    Quantities are engine-independent (net BUY−SELL == FIFO open qty), so this
    intentionally does NOT go through the FIFO engine — only cost attribution
    differs between engines, and cost comes from current_cost_by_symbol. It does
    go through the prepared ledger, so the quantities are in the units the
    prices they are multiplied by are quoted in: a raw pre-split share count
    against a post-split quote halved (or quartered) the position's value.
    """
    return positions_from(ledger_inputs.load(conn, as_of=asof_date).lots, asof_date)


def positions_from(lots, asof_date) -> dict[tuple[str, str], Decimal]:
    """positions_as_of for lots already prepared — the caller picks the units.

    main() prepares one ledger for the whole week and derives both the start
    and the end positions from it, so the two share counts it subtracts and
    the quotes it multiplies them by are all in the same units.
    """
    # The one net-quantity implementation (holdings.net_quantities): per
    # (symbol, account), same-day buys before sells, a sale truncated at the
    # open quantity — the engines' rules, so this agrees with the cost column
    # it is shown next to (audit R-1, F-1).
    out = {
        (account, symbol): qty
        for (symbol, account), qty in holdings.net_quantities(lots, as_of=asof_date).items()
    }
    # Sorted through account_sort_key (see there); the returned keys keep the
    # account exactly as stored, so None and "" stay distinct.
    ordered = sorted(out.items(), key=lambda kv: (*account_sort_key(kv[0][0]), kv[0][1]))
    return {k: q for k, q in ordered if abs(q) > Decimal("0.0000001")}


def value_positions(positions: dict[tuple[str, str], Decimal], prices: dict[str, Decimal]):
    by_symbol = defaultdict(Decimal)
    by_account = defaultdict(Decimal)
    missing = []
    for (acct, sym), qty in positions.items():
        px = prices.get(sym)
        if px is None:
            missing.append(sym)
            continue
        val = qty * px
        by_symbol[sym] += val
        by_account[acct] += val
    return by_symbol, by_account, sorted(set(missing))


def current_cost_by_symbol(conn, ledger: ledger_inputs.PreparedLedger | None = None) -> dict[str, Decimal]:
    """FIFO open cost per symbol with an open position.

    Routed through portfolio.compute_fifo_merged — the same engine the daily
    report and dashboard use — replacing the old buys-minus-sell-PROCEEDS
    approximation, which folded realized P&L into 'cost' and drifted from
    every other surface after any partial sell. Pass the full prepared ledger
    when the caller already holds one.
    """
    df = compute_fifo_merged((ledger or ledger_inputs.load(conn)).lots)
    out: dict[str, Decimal] = {}
    if not df.empty:
        for _, r in df.iterrows():
            if r["qty"] > 0:
                out[r["symbol"]] = D(r["open_cost"])
    return out


def trades_between(conn, start_date, end_date):
    return fetch_all(
        conn,
        """
        SELECT trade_date, account, side, symbol, quantity, price, fees, notes
        FROM lots
        WHERE trade_date >= %s AND trade_date <= %s
        ORDER BY trade_date, id
        """,
        (start_date, end_date),
    )


def qty_by_symbol(positions: dict[tuple[str, str], Decimal]) -> dict[str, Decimal]:
    out = defaultdict(Decimal)
    for (_acct, sym), qty in positions.items():
        out[sym] += qty
    return dict(out)


def main():
    utf8_stdout()

    tz = local_tz()
    now_il = datetime.now(tz)
    week_start_date = now_il.date() - timedelta(days=now_il.weekday())
    start_il = datetime.combine(week_start_date, time(16, 15)).replace(tzinfo=tz)
    start_utc = start_il.astimezone(UTC)

    cfg = load_config()
    # closing(): psycopg2's own `with conn` leaves the connection open (db.py);
    # the report only reads (audit R-6).
    with closing(connect(cfg)) as conn:
        # The week's boundaries are snapshots that quote a symbol HELD at that
        # end of the week, so neither a futures-only market-overview run nor a
        # quote of a symbol sold long ago (still collected on the watchlist)
        # can become the start or the end of the week — the same held-symbol
        # rule the daily and executive reports use (audit F-8; QA of PR #123).
        # Only when nothing is held at either end does any traded symbol do.
        ledger_all = ledger_inputs.load(conn)
        universe = {lot["symbol"] for lot in ledger_all.lots}
        held_start = {sym for (_a, sym) in positions_from(ledger_all.lots, week_start_date)}
        held_end = {sym for (_a, sym) in positions_from(ledger_all.lots, now_il.date())}
        start_ts = snapshot_at_or_after(conn, start_utc, held_start or held_end or universe)
        end_ts = latest_snapshot(conn, held_end or held_start or universe)
        if not start_ts or not end_ts:
            raise RuntimeError("Missing start or end price snapshot")

        start_date = start_ts.astimezone(tz).date()
        end_date = end_ts.astimezone(tz).date()

        # One prepared ledger for the week, in the end snapshot's units. Both
        # position snapshots, both quote maps and the week's trades are read
        # through it, so a split inside the week changes no value and
        # contributes nothing — it used to enter as a raw pre-split share
        # count against a post-split quote (F03 case A).
        ledger = ledger_inputs.load(conn, as_of=end_date)
        start_prices = price_map(conn, start_ts, ledger)
        end_prices = price_map(conn, end_ts, ledger)
        start_pos = positions_from(ledger.lots, start_date)
        end_pos = positions_from(ledger.lots, end_date)
        start_sym_val, start_acct_val, start_missing = value_positions(start_pos, start_prices)
        end_sym_val, end_acct_val, end_missing = value_positions(end_pos, end_prices)
        start_qty = qty_by_symbol(start_pos)
        end_qty = qty_by_symbol(end_pos)
        start_cash_entries = cash_entries_as_of(conn, start_ts)
        end_cash_entries = cash_entries_as_of(conn, end_ts)
        start_cash = usd_cash(start_cash_entries)
        end_cash = usd_cash(end_cash_entries)
        cash_not_updated = stale_cash(end_cash_entries, start_ts)

        start_sec = sum(start_sym_val.values(), Decimal("0"))
        end_sec = sum(end_sym_val.values(), Decimal("0"))
        start_cash_total = sum(start_cash.values(), Decimal("0"))
        end_cash_total = sum(end_cash.values(), Decimal("0"))
        start_total = start_sec + start_cash_total
        end_total = end_sec + end_cash_total
        delta = end_total - start_total
        delta_pct = (delta / start_total * Decimal("100")) if start_total else Decimal("0")

        cost = current_cost_by_symbol(conn, ledger_all)
        current_rows = []
        for sym, val in sorted(end_sym_val.items(), key=lambda x: x[1], reverse=True):
            c = cost.get(sym, Decimal("0"))
            pnl = val - c if c else Decimal("0")
            pnl_pct = (pnl / c * Decimal("100")) if c else Decimal("0")
            current_rows.append((sym, val, c, pnl, pnl_pct))

        # What was entered, for the listing: the calendar week. The P&L
        # arithmetic below uses the prepared rows (the week's units) of the
        # trades dated AFTER the start snapshot's day: a lot dated on that day
        # is already inside the opening position (positions_from keeps
        # trade_date <= start_date), so counting it again as a new trade added
        # its whole gain a second time (1.7.3 re-audit, N05 case B). The
        # ledger holds dates, not execution times, so the baseline day is the
        # cut and the header says so.
        trades = trades_between(conn, week_start_date, end_date)
        week_lots = [lot for lot in ledger.lots if start_date < lot["trade_date"] <= end_date]
        in_week = set(start_qty) | set(end_qty) | {lot["symbol"] for lot in week_lots}
        week_actions = [
            a for a in ledger.actions
            if a.symbol in in_week and start_date < a.ex_date <= end_date and a.ratio != 1
        ]

        # Contribution is market P&L, not capital moved between cash and
        # securities. It is one identity per symbol, computed as such:
        #
        #   end value − start value + sale proceeds − purchase outlays
        #
        # with fees counted once, everything in the week's units, and only the
        # trades after the baseline day. An endpoint with no shares is worth
        # zero and needs no quote — which matters, because the collector stops
        # quoting a symbol once it is sold, so a position closed during the
        # week normally has no closing quote. The previous version built the
        # figure from a per-trade decomposition that skipped every trade
        # without a closing quote, so a full sale printed $0 and a round trip
        # vanished from the list (1.7.4 re-audit, N05 remaining branch). An
        # endpoint that DOES hold shares but has no quote is unavailable, and
        # is printed as such rather than as $0.
        #
        # When both quotes exist the figure is also shown as two parts that
        # sum to it: the move on the opening shares, start_qty × (end − start),
        # and the trade P&L (for a buy qty × (end − buy) − fees, for a sale
        # qty × (sale − END) − fees; the START quote there was the 1.7.3
        # double count).
        proceeds: dict[str, Decimal] = defaultdict(Decimal)
        outlays: dict[str, Decimal] = defaultdict(Decimal)
        for t in week_lots:
            sym = t["symbol"]
            qty = D(t["quantity"])
            trade_px = D(t["price"])
            fees = D(t.get("fees"))
            if t["side"] == "BUY":
                outlays[sym] += qty * trade_px + fees
            elif t["side"] == "SELL":
                proceeds[sym] += qty * trade_px - fees

        def endpoint_value(qty_map, price_map_, sym):
            """qty × quote; zero shares need no quote; held shares without one is None."""
            q = qty_map.get(sym, Decimal("0"))
            if not q:
                return Decimal("0")
            px = price_map_.get(sym)
            return None if px is None else q * px

        all_symbols = sorted(set(start_qty) | set(end_qty) | set(proceeds) | set(outlays))
        contribs = []
        unpriced = []          # (symbol, which endpoint lacks a quote for a held position)
        for sym in all_symbols:
            sv = endpoint_value(start_qty, start_prices, sym)
            ev = endpoint_value(end_qty, end_prices, sym)
            if sv is None or ev is None:
                unpriced.append((sym, "start" if sv is None else "end"))
                continue
            d = ev - sv + proceeds.get(sym, Decimal("0")) - outlays.get(sym, Decimal("0"))
            sp = start_prices.get(sym)
            ep = end_prices.get(sym)
            if sp is not None and ep is not None:
                price_move = start_qty.get(sym, Decimal("0")) * (ep - sp)
                trade_pnl = d - price_move
            else:
                price_move = trade_pnl = None      # total is exact; the split of it is not
            p = (d / sv * Decimal("100")) if sv else Decimal("0")
            qty_delta = end_qty.get(sym, Decimal("0")) - start_qty.get(sym, Decimal("0"))
            contribs.append((sym, d, p, price_move, trade_pnl, qty_delta, sv, ev))
        contribs.sort(key=lambda x: x[1], reverse=True)

        market_pnl = sum((c[1] for c in contribs), Decimal("0"))
        net_outlay = sum(outlays.values(), Decimal("0")) - sum(proceeds.values(), Decimal("0"))

        print("📊 WEEKLY PORTFOLIO NUMBERS — PortfolioDB Source of Truth")
        print(f"Week: {week_start_date} → {end_date}")
        print(f"Start snapshot: {start_ts.astimezone(tz).strftime('%Y-%m-%d %H:%M IL')}")
        print(f"End snapshot:   {end_ts.astimezone(tz).strftime('%Y-%m-%d %H:%M IL')}")
        print()
        print("💰 WEEK IN NUMBERS")
        print(f"Start securities: {money(start_sec)} | cash: {money(start_cash_total)} | total: {money(start_total)}")
        print(f"End securities:   {money(end_sec)} | cash: {money(end_cash_total)} | total: {money(end_total)}")
        # A value change, not a return (audit F-9): deposits, withdrawals and
        # any cash balance that was not re-entered are all in it. The market
        # P&L line below is the flow-adjusted figure.
        print(f"Weekly change:    {money(delta)} ({pct(delta_pct)}) — change in securities + entered cash; not a return")
        print(f"Market P&L:       {money(market_pnl)} — Σ contributions below (trades netted out, quoted symbols only)")
        if net_outlay:
            print(f"Net trade outlay: {money(net_outlay)} — bought minus sold this week, fees included")
        for r in cash_not_updated:
            when = r["ts"].astimezone(tz).strftime("%Y-%m-%d")
            note = (f"; {len(week_lots)} trade(s) this week are not reflected in it, so the weekly "
                    "change counts their cash as a gain or loss") if week_lots else ""
            print(f"⚠️ Cash for {account_label(r['account'])} was last entered {when}, before this week began{note}.")
        # Every place a currency is recorded, not just cash: a security
        # registered in another currency is added to the dollar totals above
        # unconverted, and says so (audit F-11; QA of PR #123, B2).
        instruments = fetch_all(conn, "SELECT symbol, currency FROM instruments")
        for w in kpis.currency_warnings(
            instruments=instruments,
            traded_symbols=universe,
            held_symbols=set(start_qty) | set(end_qty),
            cash=end_cash_entries,
        ):
            print(f"⚠️ {w['message']}")
        print()
        print("🏦 ACCOUNT TOTALS")
        accounts = set(start_acct_val) | set(end_acct_val) | set(start_cash) | set(end_cash)
        for acct in sorted(accounts, key=account_sort_key):
            s = start_acct_val.get(acct, Decimal("0")) + start_cash.get(acct, Decimal("0"))
            e = end_acct_val.get(acct, Decimal("0")) + end_cash.get(acct, Decimal("0"))
            d = e - s
            print(f"{account_label(acct)}: {money(s)} → {money(e)} ({money(d)})")
        print()
        print("🟢 TOP CONTRIBUTORS")
        for sym, d, p, price_move, trade_pnl, qty_delta, sv, ev in contribs[:5]:
            trade_note = f" | trade P&L {money(trade_pnl)}" if trade_pnl else ""
            qty_note = f" | qty Δ {float(qty_delta):+.4f}" if qty_delta else ""
            print(f"{sym}: {money(d)} ({pct(p)}) | {money(sv)} → {money(ev)}{trade_note}{qty_note}")
        for sym, which in unpriced:
            qty = (start_qty if which == "start" else end_qty).get(sym, Decimal("0"))
            print(f"{sym}: n/a | {float(qty):.4f} shares held at the {which} of the week with no {which} quote")
        print()
        print("🔴 BOTTOM CONTRIBUTORS")
        for sym, d, p, price_move, trade_pnl, qty_delta, sv, ev in sorted(contribs, key=lambda x: x[1])[:5]:
            trade_note = f" | trade P&L {money(trade_pnl)}" if trade_pnl else ""
            qty_note = f" | qty Δ {float(qty_delta):+.4f}" if qty_delta else ""
            print(f"{sym}: {money(d)} ({pct(p)}) | {money(sv)} → {money(ev)}{trade_note}{qty_note}")
        print()
        print("📌 CURRENT POSITIONS")
        for sym, val, c, pnl, pnl_pct in current_rows:
            print(f"{sym}: value {money(val)} | cost {money(c)} | P&L {money(pnl)} ({pct(pnl_pct)})")
        print()
        if week_actions:
            print("🔀 CORPORATE ACTIONS THIS WEEK (every figure above is in post-action units)")
            for a in week_actions:
                print(f"{a.symbol}: {a.kind} ×{a.ratio.normalize():f} on {a.ex_date}")
            print()
        print(f"🧾 TRADES THIS WEEK (calendar week; contributions count trades after {start_date})")
        if trades:
            for t in trades:
                fees = D(t.get("fees"))
                note = f" — {t.get('notes')}" if t.get("notes") else ""
                print(f"{t['trade_date']} {account_label(t['account'])} {t['side']} {t['symbol']} {float(t['quantity']):.4f} @ ${float(t['price']):.2f} fees {money(fees)}{note}")
        else:
            print("No trades recorded this week.")
        print()
        _print_fundamental_context(conn, current_rows, week_start_date, end_date)
        if start_missing or end_missing:
            print()
            print(f"⚠️ Missing price data: start={start_missing}, end={end_missing}")


def _print_fundamental_context(conn, current_rows, week_start_date, end_date) -> None:
    """Per-symbol enrichment block, reading fd_store. No API calls."""
    held = [sym for sym, *_ in current_rows]
    funds = fd_store.fund_symbols(conn, held)
    held_equities = [sym for sym in held if sym not in funds]
    if not held_equities:
        return

    print("🧠 FUNDAMENTAL CONTEXT")
    missing: list[str] = []
    for sym in held_equities:
        facts = fd_store.latest_facts(conn, sym)
        metrics = fd_store.latest_metrics(conn, sym)
        income = fd_store.recent_financials(conn, sym, "income_statement", limit=1)
        cashflow = fd_store.recent_financials(conn, sym, "cash_flow_statement", limit=1)
        earnings = fd_store.recent_earnings(conn, sym, limit=1)
        filings = fd_store.recent_filings(conn, sym, limit=20)
        news = fd_store.recent_news(conn, sym, limit=10)

        if not (facts or metrics or income or earnings or filings or news):
            missing.append(sym)
            continue

        sector = (facts or {}).get("sector") or "—"
        print(f"{sym} ({sector})")

        if metrics:
            parts = [
                f"P/E {fd_ratio(metrics.get('pe_ratio'))}",
                f"EV/EBITDA {fd_ratio(metrics.get('ev_ebitda'))}",
                f"ROE {fd_pct(metrics.get('return_on_equity'))}",
                f"rev growth {fd_pct(metrics.get('revenue_growth'), signed=True)}",
                f"op margin {fd_pct(metrics.get('operating_margin'))}",
            ]
            print(f"  {' | '.join(parts)}")

        if income:
            inc = income[0]
            cf = (cashflow or [{}])[0]
            line = (
                f"  Latest {inc.get('fiscal_period') or inc.get('report_period')}: "
                f"rev {compact_money(inc.get('revenue'))} | "
                f"NI {compact_money(inc.get('net_income'))} | "
                f"FCF {compact_money(cf.get('free_cash_flow'))}"
            )
            print(line)

        if earnings:
            e = earnings[0]
            actual = e.get("eps_actual")
            estimate = e.get("eps_estimate")
            surprise = e.get("eps_surprise") or "—"
            eps_line = (
                f"  Earnings {e.get('fiscal_period') or e.get('report_period')}: "
                f"EPS {fd_ratio(actual)} vs est {fd_ratio(estimate)} ({surprise})"
            )
            rev_surprise = e.get("revenue_surprise")
            if rev_surprise:
                eps_line += f" | revenue {rev_surprise}"
            print(eps_line)

        week_filings = [
            f for f in filings
            if f.get("filing_date") and week_start_date <= f["filing_date"] <= end_date
        ]
        if week_filings:
            types = ", ".join(sorted({f.get("filing_type") or "?" for f in week_filings}))
            print(f"  Filings this week: {len(week_filings)} ({types})")

        # Most recent 2 news items, prefer those from this week.
        from datetime import datetime as _dt, time as _time
        week_start_dt = _dt.combine(week_start_date, _time.min)
        week_news = [
            n for n in news
            if n.get("published_at") and n["published_at"].replace(tzinfo=None) >= week_start_dt
        ]
        show_news = (week_news or news)[:2]
        for n in show_news:
            pub = n.get("published_at")
            when = pub.strftime("%Y-%m-%d") if pub else "—"
            title = (n.get("title") or "").strip()
            if len(title) > 110:
                title = title[:107] + "…"
            source = f" [{n['source']}]" if n.get("source") else ""
            print(f"  📰 {when}{source} {title}")

    if missing:
        print()
        print(f"⚠️ No FD data on file for: {', '.join(missing)}")
        print(f"   Run: python app/fd_weekly_enrichment.py --symbols {','.join(missing)} --force-refresh")


if __name__ == "__main__":
    main()
