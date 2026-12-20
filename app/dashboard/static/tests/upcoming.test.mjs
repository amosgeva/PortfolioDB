// Outbound research links and the upcoming earnings / ex-dividend calendar:
// the pure helpers, then the drawer, Alerts & News and Fundamentals views
// rendering them from the payload.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mount, click } from './harness.mjs';
import { demo } from './fixtures.mjs';
import { researchLinks, parseTicker, isFund } from '../src/core/research.js';
import { dayLabel, inDays, earningsLabel, whenLabel } from '../src/core/events.js';

const $ = (page, s) => page.document.querySelector(s);
const $$ = (page, s) => Array.from(page.document.querySelectorAll(s));

function withPage(payload, fn) {
  const page = mount(payload, {});
  try { fn(page); assert.deepEqual(page.errors, [], 'page errors'); } finally { page.close(); }
}

const byId = (links) => Object.fromEntries(links.map((l) => [l.id, l.href]));

// ── research links ──────────────────────────────────────────────────────

test('research links for a stock use the five documented URLs', () => {
  assert.deepEqual(byId(researchLinks('NVDA')), {
    stockanalysis: 'https://stockanalysis.com/stocks/nvda/',
    earningswhispers: 'https://www.earningswhispers.com/stocks/NVDA',
    dataroma: 'https://www.dataroma.com/m/stock.php?sym=NVDA',
    whalewisdom: 'https://whalewisdom.com/stock/nvda',
    insiderbolt: 'https://insiderbolt.com/stock/NVDA',
  });
});

test('an ETF moves only the StockAnalysis link, to /etf/', () => {
  const stock = byId(researchLinks('VOO'));
  const etf = byId(researchLinks('VOO', { etf: true }));
  assert.equal(etf.stockanalysis, 'https://stockanalysis.com/etf/voo/');
  assert.equal(stock.stockanalysis, 'https://stockanalysis.com/stocks/voo/');
  for (const id of ['earningswhispers', 'dataroma', 'whalewisdom', 'insiderbolt']) assert.equal(etf[id], stock[id], id);
});

test('case and padding in the symbol do not change the links', () => {
  assert.deepEqual(researchLinks(' nvda '), researchLinks('NVDA'));
});

test('a share class is written the way each site expects, from either spelling', () => {
  for (const sym of ['BRK-B', 'BRK.B', 'brk-b']) {
    assert.deepEqual(byId(researchLinks(sym)), {
      stockanalysis: 'https://stockanalysis.com/stocks/brk.b/',
      earningswhispers: 'https://www.earningswhispers.com/stocks/BRK.B',
      dataroma: 'https://www.dataroma.com/m/stock.php?sym=BRK.B',
      whalewisdom: 'https://whalewisdom.com/stock/brk-b',
      insiderbolt: 'https://insiderbolt.com/stock/BRK-B',
    }, sym);
  }
});

test('anything that is not a plain ticker gets no links, never a guessed or injected URL', () => {
  const bad = ['^VIX', 'ES=F', 'BTC-USD', '', null, undefined, '../etc', 'A/B', 'NVDA?x=1', 'NVDA#f', 'NV DA', 'NVDA&sym=2',
    '<script>', 'javascript:alert(1)', 'TOOLONGSYMBOL', '1ABC', 'ABC.', 'A..B', 'NVDA%2F'];
  for (const s of bad) assert.deepEqual(researchLinks(s), [], String(s));
  assert.equal(parseTicker('^VIX'), null);
  assert.deepEqual(parseTicker('brk.b'), { base: 'BRK', cls: 'B' });
});

test('every link is https and carries only characters a URL needs', () => {
  for (const sym of ['NVDA', 'BRK-B', 'A', 'GOOGL', 'BF.B']) {
    for (const l of researchLinks(sym, { etf: sym === 'GOOGL' })) {
      assert.match(l.href, /^https:\/\/[a-z.]+\/[A-Za-z0-9./?=_-]+$/, l.href);
    }
  }
});

test('isFund reads the payload list and tolerates its absence', () => {
  assert.equal(isFund({ etfSyms: ['SPY'] }, 'SPY'), true);
  assert.equal(isFund({ etfSyms: ['SPY'] }, 'AAPL'), false);
  assert.equal(isFund({}, 'SPY'), false);
  assert.equal(isFund(null, 'SPY'), false);
});

// ── date labels ─────────────────────────────────────────────────────────

test('dates are read as written, never shifted by a time zone', () => {
  assert.equal(dayLabel('2027-01-28'), 'Jan 28');
  assert.equal(dayLabel('2026-12-01'), 'Dec 1');
  for (const bad of ['', null, undefined, 'soon', '2027-13-01', '2027-1-1']) assert.equal(dayLabel(bad), '—', String(bad));
  assert.equal(inDays(0), 'today');
  assert.equal(inDays(-2), 'today');
  assert.equal(inDays(1), 'tomorrow');
  assert.equal(inDays(5), 'in 5 days');
  assert.equal(inDays(NaN), '');
  assert.equal(earningsLabel({ date: '2027-01-28', dateEnd: '2027-02-02' }), 'Jan 28 – Feb 2');
  assert.equal(earningsLabel({ date: '2027-01-28', dateEnd: null }), 'Jan 28');
});

test('a started earnings window reads "window open", never "today"', () => {
  assert.equal(whenLabel({ days: 0, open: true }), 'window open');
  assert.equal(whenLabel({ days: 0, open: false }), 'today');
  assert.equal(whenLabel({ days: 0 }), 'today');
  assert.equal(whenLabel({ days: 5 }), 'in 5 days');
  assert.equal(whenLabel(null), '');
});

// ── the views ───────────────────────────────────────────────────────────

const EVENTS = [
  { sym: 'NVDA', kind: 'earnings', date: '2026-12-21', dateEnd: null, days: 3, soon: true, held: true },
  { sym: 'AAPL', kind: 'exdiv', date: '2026-12-30', dateEnd: null, days: 12, soon: false, held: true },
  { sym: 'AMD', kind: 'earnings', date: '2027-01-27', dateEnd: '2027-02-02', days: 40, soon: false, held: false },
  { sym: 'AAPL', kind: 'earnings', date: '2027-01-28', dateEnd: null, days: 41, soon: false, held: true },
];

function withEvents(extra = {}) {
  return { ...demo(), events: EVENTS, eventsFetchedAt: '2026-12-18T06:00:00+00:00', etfSyms: ['SPY', 'VOO'], ...extra };
}

test('the drawer lists the research links as plain new-tab anchors', () => withPage(withEvents(), (page) => {
  click(page.window, $(page, '#holdings .sym-open'));
  const links = $$(page, '[data-drawer-bd] a[data-research]');
  assert.equal(links.length, 5);
  for (const a of links) {
    assert.equal(a.getAttribute('target'), '_blank');
    assert.equal(a.getAttribute('rel'), 'noopener noreferrer');
    assert.match(a.getAttribute('href'), /^https:\/\//);
  }
  const sym = $(page, '[data-drawer-hd] b').textContent;
  assert.ok(links[0].getAttribute('href').includes(sym.toLowerCase()), 'the links are for the open symbol');
}));

test('the drawer points a fund at StockAnalysis /etf/ and a stock at /stocks/', () => withPage(withEvents(), (page) => {
  page.window.document.querySelector('.nav a[data-view="portfolio"]');
  const open = (sym) => {
    const row = $$(page, '[data-sym]').find((e) => e.getAttribute('data-sym') === sym);
    click(page.window, row);
    return $$(page, '[data-drawer-bd] a[data-research]').map((a) => a.getAttribute('href'));
  };
  assert.equal(open('VOO')[0], 'https://stockanalysis.com/etf/voo/');
  assert.equal(open('AAPL')[0], 'https://stockanalysis.com/stocks/aapl/');
}));

test('the drawer shows that symbol’s upcoming dates, flagging earnings inside 7 days', () => withPage(withEvents(), (page) => {
  const open = (sym) => {
    click(page.window, $$(page, '[data-sym]').find((e) => e.getAttribute('data-sym') === sym));
    return $(page, '[data-drawer-bd] .drawer__ev');
  };
  const nvda = open('NVDA');
  assert.ok(nvda.textContent.includes('Dec 21') && nvda.textContent.includes('in 3 days'));
  assert.ok(nvda.querySelector('.tag--warn'), 'a report inside a week is flagged');
  const aapl = open('AAPL');
  assert.ok(aapl.textContent.includes('Jan 28') && aapl.textContent.includes('Dec 30'));
  assert.equal(aapl.querySelector('.tag--warn'), null);
  assert.equal(open('JNJ'), null, 'no dates, no section');
}));

test('Alerts & News lists upcoming dates soonest first and names this week’s reporters', () => withPage(withEvents(), (page) => {
  click(page.window, $(page, '.nav a[data-view="alerts"]'));
  const rows = $$(page, '#upcoming-list .ulist__row');
  assert.deepEqual(rows.map((r) => r.querySelector('.ulist__sym').textContent), ['NVDA', 'AAPL', 'AMD', 'AAPL']);
  assert.deepEqual(rows.map((r) => r.dataset.soon), ['1', '0', '0', '0']);
  assert.match($(page, '.upcoming-soon').textContent, /NVDA reports earnings within 7 days/);
  assert.ok(rows[2].textContent.includes('watching'), 'a watchlist symbol is marked');
  assert.ok(rows[2].textContent.includes('Jan 27 – Feb 2'), 'an unconfirmed window shows both ends');
  assert.equal($(page, '#upcoming-sub').textContent, '4 upcoming');
  assert.match($(page, '#upcoming-note').textContent, /Last fetched/);
  click(page.window, rows[0].querySelector('.sym-open'));
  assert.ok($(page, '[data-drawer]').classList.contains('open'), 'a row opens the symbol drawer');
}));

test('Alerts & News without a soon report shows no banner; without events, an empty state', () => {
  withPage(withEvents({ events: EVENTS.slice(1) }), (page) => {
    assert.equal($(page, '.upcoming-soon'), null);
    assert.equal($$(page, '#upcoming-list .ulist__row').length, 3);
  });
  withPage(demo(), (page) => {
    assert.match($(page, '#upcoming-list').textContent, /No upcoming earnings or ex-dividend dates on file/);
    assert.match($(page, '#upcoming-note').textContent, /None have been fetched yet/);
  });
});

test('an open window and a stale date say so in every view', () => {
  const events = [
    { sym: 'NVDA', kind: 'earnings', date: '2026-12-18', dateEnd: '2026-12-22', days: 0, soon: true, held: true, open: true, stale: false },
    { sym: 'AAPL', kind: 'exdiv', date: '2026-12-30', dateEnd: null, days: 12, soon: false, held: true, open: false, stale: true },
  ];
  withPage(withEvents({ events }), (page) => {
    click(page.window, $(page, '.nav a[data-view="alerts"]'));
    const rows = $$(page, '#upcoming-list .ulist__row');
    assert.ok(rows[0].textContent.includes('window open') && !rows[0].textContent.includes('today'));
    assert.equal(rows[0].querySelector('[data-stale]'), null);
    assert.ok(rows[1].querySelector('[data-stale]'), 'the stale row is marked');
    assert.match($(page, '#upcoming-note').textContent, /not confirmed the dates for AAPL/);
    const open = (sym) => {
      click(page.window, $$(page, '[data-sym]').find((e) => e.getAttribute('data-sym') === sym));
      return $(page, '[data-drawer-bd] .drawer__ev').textContent;
    };
    assert.ok(open('NVDA').includes('window open'));
    assert.ok(open('AAPL').includes('not refreshed lately'));
  });
  withPage(withEvents(), (page) => {
    click(page.window, $(page, '.nav a[data-view="alerts"]'));
    assert.equal($$(page, '#upcoming-list [data-stale]').length, 0);
    assert.doesNotMatch($(page, '#upcoming-note').textContent, /not confirmed/);
  });
});

test('a long calendar is capped and says how much it left out', () => {
  const many = Array.from({ length: 15 }, (_, i) => ({ sym: 'AAPL', kind: 'exdiv', date: '2027-02-' + String(i + 1).padStart(2, '0'), dateEnd: null, days: 50 + i, soon: false, held: true }));
  withPage(withEvents({ events: many }), (page) => {
    assert.equal($$(page, '#upcoming-list .ulist__row').length, 12);
    assert.match($(page, '#upcoming-list').textContent, /Showing the next 12 of 15/);
  });
});

test('Fundamentals shows the next earnings and ex-dividend date, for a fund too', () => withPage(withEvents(), (page) => {
  click(page.window, $(page, '.nav a[data-view="fundamentals"]'));
  const sel = $(page, '#fd-symbol');
  sel.value = 'AAPL'; sel.dispatchEvent(new page.window.Event('change'));
  const card = $(page, '[data-upcoming-card]');
  assert.ok(card.textContent.includes('Jan 28') && card.textContent.includes('Dec 30'));
  sel.value = 'NVDA'; sel.dispatchEvent(new page.window.Event('change'));
  const nvda = $(page, '[data-upcoming-card]');
  assert.ok(nvda.textContent.includes('WITHIN 7 DAYS'));
  assert.ok(!nvda.textContent.includes('Next ex-dividend'), 'no ex-dividend date, no empty box');
  sel.value = 'SPY'; sel.dispatchEvent(new page.window.Event('change'));
  assert.equal($(page, '[data-upcoming-card]'), null, 'nothing on file, no card');
}));

test('Fundamentals shows the dates for a symbol with no Financial Datasets data', () => {
  const p = withEvents();
  delete p.fundamentals.AMD;
  withPage(p, (page) => {
    click(page.window, $(page, '.nav a[data-view="fundamentals"]'));
    const sel = $(page, '#fd-symbol');
    sel.value = 'AMD'; sel.dispatchEvent(new page.window.Event('change'));
    assert.ok($(page, '#fd-body').textContent.includes('No fundamentals on file for AMD'));
    assert.ok($(page, '[data-upcoming-card]').textContent.includes('Jan 27 – Feb 2'));
  });
});

test('a payload without the new keys still renders every view', () => {
  const p = demo();
  for (const k of ['events', 'eventsFetchedAt', 'etfSyms']) assert.equal(k in p, false);
  withPage(p, (page) => {
    click(page.window, $(page, '#holdings .sym-open'));
    assert.equal($$(page, '[data-drawer-bd] a[data-research]').length, 5);
    assert.equal($(page, '[data-drawer-bd] .drawer__ev'), null);
  });
});

test('hostile event text renders as text', () => {
  const evil = [{ sym: '<img src=x onerror=alert(1)>', kind: 'earnings', date: '2026-12-21"><b>', dateEnd: null, days: 3, soon: true, held: true }];
  withPage(withEvents({ events: evil }), (page) => {
    click(page.window, $(page, '.nav a[data-view="alerts"]'));
    assert.equal($$(page, '#upcoming-list img, #upcoming-list b').length, 0);
    assert.ok($(page, '#upcoming-list').textContent.includes('<img src=x'));
  });
});
