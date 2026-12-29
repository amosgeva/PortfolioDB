// Figures that must explain themselves: the daily summary names what moved the
// total, and a value or weight says whether cash is in it.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mount, loadFixture, click } from './harness.mjs';

const $ = (page, s) => page.document.querySelector(s);
function withPage(change, fn) {
  const p = loadFixture('demo-payload.json');
  change(p);
  const page = mount(p);
  try { fn(page, p); assert.deepEqual(page.errors, []); } finally { page.close(); }
}
/** One share of each of two holdings: `up` rises and `down` falls by these dollars. */
function twoHoldings(rise, fall) {
  return (p) => {
    const [up, down] = p.holdings.map((h) => h.sym);
    p.holdings = p.holdings.slice(0, 2).map((h) => ({ ...h, qty: 1 }));
    Object.assign(p.stocks[up], { day: rise, dayPct: 3.51 });
    Object.assign(p.stocks[down], { day: -fall, dayPct: -1.18 });
    p.kpi.dayChange = rise - fall;
    p.kpi.dayChangePct = -0.06;
  };
}
const story = (page) => page.document.body.textContent.match(/(Up|Down) \$.{0,80}/)[0];

test('on a down day the summary names what pulled the total down, not the biggest riser', () => {
  // The riser moved more than any single faller; a third holding made the day negative.
  withPage((p) => { twoHoldings(10.74, 9.81)(p); p.kpi.dayChange = -4.12; }, (page, p) => {
    assert.match(story(page), new RegExp('dragged by ' + p.holdings[1].sym + ' .1\\.18%'));
    assert.doesNotMatch(story(page), /led by/);
  });
});

test('on an up day it names what lifted the total', () => {
  withPage((p) => { twoHoldings(9, 9.5)(p); p.kpi.dayChange = 2; }, (page, p) => {
    assert.match(story(page), new RegExp('led by ' + p.holdings[0].sym + ' .3\\.51%'));
    assert.doesNotMatch(story(page), /dragged by/);
  });
});

test('every value and weight that leaves cash out says so', () => withPage(() => {}, (page) => {
  assert.match($(page, '#pv-row .card .sub').textContent, /without cash/);
  assert.match($(page, '.kpi__spark-label').textContent, /^positions/);
  assert.match($(page, '#risk-sub').textContent, /weights exclude cash/);
  assert.match($(page, '#risk-card thead').textContent, /Weight ex-cash/);
  assert.equal($(page, '#alloc-sub').textContent, 'Share of total value, cash included');
  click(page.window, $(page, '#alloc-chips [data-dim="sector"]'));
  assert.equal($(page, '#alloc-sub').textContent, 'Share of positions, without cash');
}));

test('a fund shows no company figures', () => withPage((p) => {
  p.fundamentals[p.fdDefault] = { ...p.fundamentals[p.fdDefault], isEtf: true, metrics: null };
}, (page) => {
  click(page.window, $(page, '.nav a[data-view="fundamentals"]'));
  assert.match($(page, '#fd-body').textContent, /is an ETF \/ fund, so it has no company figures/);
  assert.doesNotMatch($(page, '#fd-body').textContent, /P\/E/);
}));
