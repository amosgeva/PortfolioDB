// Outbound research links for a symbol. Plain URLs, built here from the symbol
// alone: opening one is the reader's click, and nothing is fetched, logged or
// sent from this page. The drawer renders them as target="_blank" rel="noopener
// noreferrer" anchors.
//
// A share class is written differently by each site, checked against the live
// pages: BRK.B is `brk.b` on StockAnalysis, `BRK.B` on Earnings Whispers and
// Dataroma, but `brk-b` on WhaleWisdom and `BRK-B` on InsiderBolt (whose dotted
// form redirects). Yahoo spells it BRK-B, which is how a symbol arrives here, so
// each site names the separator it wants. A symbol that is not a US ticker
// (^VIX, ES=F, BTC-USD) gets no links rather than a guessed one. A listing
// suffix such as .L cannot be told from a share class here; the ledger refuses
// those symbols at entry (symbol_paths.foreign_listing_suffix).

import { item } from './dict.js';

// One to six letters/digits, optionally a one-letter share class after . or -.
const TICKER = /^([A-Z][A-Z0-9]{0,5})(?:[.-]([A-Z]))?$/;

/** { base, cls } for a US-style ticker, or null for anything else. */
export function parseTicker(sym) {
  const m = TICKER.exec(String(sym == null ? '' : sym).trim().toUpperCase());
  return m ? { base: item(m, 1), cls: item(m, 2) || '' } : null;
}

function named(t, sep, lower) {
  const s = t.cls ? t.base + sep + t.cls : t.base;
  return encodeURIComponent(lower ? s.toLowerCase() : s);
}

/**
 * [{ id, label, href }] for the symbol, or [] when it is not a plain ticker.
 * `etf` is true for a fund: StockAnalysis keeps those under /etf/. Every other
 * site serves funds and stocks from the same path.
 */
export function researchLinks(sym, { etf = false } = {}) {
  const t = parseTicker(sym);
  if (!t) return [];
  return [
    { id: 'stockanalysis', label: 'StockAnalysis',
      href: 'https://stockanalysis.com/' + (etf ? 'etf' : 'stocks') + '/' + named(t, '.', true) + '/' },
    { id: 'earningswhispers', label: 'Earnings Whispers',
      href: 'https://www.earningswhispers.com/stocks/' + named(t, '.', false) },
    { id: 'dataroma', label: 'Dataroma',
      href: 'https://www.dataroma.com/m/stock.php?sym=' + named(t, '.', false) },
    { id: 'whalewisdom', label: 'WhaleWisdom',
      href: 'https://whalewisdom.com/stock/' + named(t, '-', true) },
    { id: 'insiderbolt', label: 'InsiderBolt',
      href: 'https://insiderbolt.com/stock/' + named(t, '-', false) },
  ];
}

/** Whether the payload names this symbol a fund. */
export function isFund(D, sym) {
  const list = D && Array.isArray(D.etfSyms) ? D.etfSyms : [];
  return list.indexOf(sym) >= 0;
}
