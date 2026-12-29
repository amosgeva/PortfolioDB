// The payload and the few derived values every view reads.
//
// initState() runs at mount and again for every live update (core/live.js).
// Views read `app` when they draw and keep only the reader's choices (range,
// sort, filter) in their own module state, so an update cannot lose those.

import { readConfig } from './config.js';
import { item } from './dict.js';

export const app = {
  D: {},
  cfg: readConfig({}),
  stocks: {},
  cash: 0,
  // True while a live update redraws: figures change in place, no entrance motion.
  still: false,
};

export function initState(D) {
  app.D = D && typeof D === 'object' ? D : {};
  app.cfg = readConfig(app.D);
  // Without a config block, the symbol the server actually computed against
  // (returns.benchmarkSymbol / risk.benchmark) beats the SPY default.
  const c = app.D.config && typeof app.D.config === 'object' ? app.D.config : {};
  if (!c.benchmark_symbol) {
    const used = (app.D.returns || {}).benchmarkSymbol || (app.D.risk || {}).benchmark;
    if (typeof used === 'string' && used.trim()) {
      app.cfg.benchmarkSymbol = used.trim();
      if (!c.benchmark_label) app.cfg.benchmarkLabel = used.trim();
    }
  }
  app.stocks = app.D.stocks || {};
  app.cash = Number(app.D.cash) || 0;
}

export function get(sym) {
  return Object.hasOwn(app.stocks, sym) ? item(app.stocks, sym) : undefined;
}
export function list() { return Object.keys(app.stocks).map((k) => item(app.stocks, k)); }

/** Open positions joined to their latest quote. */
export function holdingRows() {
  return (app.D.holdings || []).map((h) => {
    const s = get(h.sym);
    if (!s) return null;
    const mktVal = s.price * h.qty, cost = h.avgCost * h.qty, gl = mktVal - cost;
    return { sym: s.sym, name: s.name, sector: s.sector, hist: s.hist || [], qty: h.qty, avgCost: h.avgCost,
      price: s.price, day: s.day, dayPct: s.dayPct, mktVal, cost, gl, glPct: cost ? (gl / cost) * 100 : 0 };
  }).filter(Boolean);
}

export function totals(rs) {
  const t = { mktVal: 0, day: 0, gl: 0, cost: 0 };
  rs.forEach((r) => { t.mktVal += r.mktVal; t.day += (r.day || 0) * r.qty; t.gl += r.gl; t.cost += r.cost; });
  return t;
}

// symLots carries every lot per symbol (payload builds it from the same rows
// the P&L engine uses), so a truncated list can state what it is truncating.
export function lotTotal(sym) { return (item(app.D.symLots || {}, sym) || []).length; }
export function lotTotalAll() {
  const m = app.D.symLots || {};
  let n = 0;
  Object.keys(m).forEach((k) => { n += item(m, k).length; });
  return n;
}

/** The price series used for the benchmark overlay, or null. */
export function benchmarkSeries() {
  const ph = app.D.priceHist || {};
  const s = item(ph, app.cfg.benchmarkSymbol);
  return Array.isArray(s) && s.length > 1 ? s : null;
}
