// Live updates (src/core/live.js): newer figures are drawn into the open page,
// and nothing the reader chose or was looking at is lost.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mount, makeParent, loadFixture, click, key, pointer } from './harness.mjs';

const demo = () => ({ ...loadFixture('demo-payload.json'), version: 1, checkedAt: null });
const $ = (page, s) => page.document.querySelector(s);
const $$ = (page, s) => Array.from(page.document.querySelectorAll(s));
const toast = (page) => $(page, '.toast span').textContent;

/** The demo a moment later: every price up 10%, and a new total. */
function later(change = () => {}) {
  const p = demo();
  Object.values(p.stocks).forEach((s) => { s.price *= 1.1; });
  p.kpi.totalValue = 123456.78;
  change(p);
  return p;
}
function deliver(page, message) {
  const w = page.parent.window;
  w.dispatchEvent(new w.CustomEvent('pdb-feed', { detail: JSON.stringify({ version: 2, checkedAt: null, pending: false, payload: null, ...message }) }));
}
function withPage(payload, fn, opts = {}) {
  const page = mount(payload, opts);
  try { fn(page); assert.deepEqual(page.errors, []); } finally { page.close(); }
}
const pause = (ms) => new Promise((r) => { setTimeout(r, ms); });

test('an update changes the figures in the same document, without a toast', () => withPage(demo(), (page) => {
  const sym = $(page, '#holdings tr[data-sym]').dataset.sym;
  const price = () => $$(page, '#holdings tr[data-sym]').find((r) => r.dataset.sym === sym).querySelector('td.price');
  const tape = $(page, '[data-tape]').textContent;
  const before = price().textContent;
  const said = toast(page);
  deliver(page, { payload: later() });
  assert.notEqual(price().textContent, before);
  assert.ok(price().classList.contains('flash-up'), 'the changed price flashes');
  assert.equal($(page, '#kpi-total').textContent, '$123,456.78');
  assert.notEqual($(page, '[data-tape]').textContent, tape);
  assert.equal(toast(page), said, 'nobody asked, so nothing is announced');
}));

test('the pane, chart choices, sort, filters and scroll survive an update', () => withPage(demo(), (page) => {
  const w = page.window;
  const active = (sel) => $$(page, sel).filter((c) => c.classList.contains('is-active')).map((c) => c.textContent);
  click(w, $(page, '#alloc-mode [data-mode="map"]'));
  click(w, $$(page, '#pv-chips [data-range]:not([disabled])').pop());
  click(w, $(page, '#ph-chips [data-phr="1M"]'));
  const sel = $(page, '#ph-symbol');
  sel.value = sel.options[sel.options.length - 1].value;
  sel.dispatchEvent(new w.Event('change'));
  click(w, $(page, '#holdings-tbl thead th[data-key="sym"]'));
  click(w, $(page, '.nav a[data-view="movers"]'));
  const sector = $$(page, '#sector-chips [data-sector]')[1].dataset.sector;
  click(w, $$(page, '#sector-chips [data-sector]')[1]);
  const state = () => ({
    view: $(page, '.view.is-active').dataset.viewPane,
    chips: active('#alloc-mode [data-mode], #pv-chips [data-range], #ph-chips [data-phr], #sector-chips [data-sector]'),
    symbol: sel.value,
    order: $$(page, '#holdings tr[data-sym]').map((r) => r.dataset.sym),
    map: $(page, '#alloc [role="img"]').getAttribute('aria-label'),
  });
  const before = state();
  assert.ok(before.chips.includes(sector));
  deliver(page, { payload: later() });
  assert.deepEqual(state(), before);
}));

test('an open drawer shows the new figures, and closing it returns the focus', () => withPage(demo(), (page) => {
  const w = page.window;
  const opener = $(page, '#holdings .sym-open');
  const sym = opener.closest('[data-sym]').dataset.sym;
  opener.focus();
  click(w, opener);
  const px = () => $(page, '.drawer__px').textContent;
  const before = px();
  $(page, '[data-drawer-close]').focus();
  $(page, '[data-drawer-bd]').scrollTop = 40;
  deliver(page, { payload: later() });
  assert.ok($(page, '[data-drawer]').classList.contains('open'));
  assert.notEqual(px(), before);
  assert.equal($(page, '[data-drawer-bd]').scrollTop, 40);
  assert.ok(page.document.activeElement.matches('[data-drawer-close]'), 'focus stayed on the replaced button');
  assert.ok(page.document.activeElement.isConnected);
  key(w, page.document.activeElement, 'Escape');
  assert.ok(!$(page, '[data-drawer]').classList.contains('open'));
  const now = page.document.activeElement;
  assert.ok(now.matches('#holdings .sym-open'), 'focus went back to the redrawn row');
  assert.equal(now.closest('[data-sym]').dataset.sym, sym);
}));

test('controls answer once after many updates', () => withPage(demo(), (page) => {
  for (let v = 2; v < 7; v++) deliver(page, { version: v, payload: later() });
  const dir = () => $(page, '#holdings-tbl th[data-key="sym"]').getAttribute('aria-sort');
  click(page.window, $(page, '#holdings-tbl th[data-key="sym"]'));
  const first = dir();
  click(page.window, $(page, '#holdings-tbl th[data-key="sym"]'));
  assert.notEqual(dir(), first, 'one click is one change of direction');
  assert.equal(page.parent.listenerCount('pdb-feed'), 1);
}));

test('Refresh is confirmed whether or not something changed, and says when prices are on their way', () => withPage(demo(), (page) => {
  const refresh = () => click(page.window, $(page, '[data-refresh]'));
  const stash = (k) => page.parent.window.sessionStorage.getItem(k);
  refresh();
  assert.equal(toast(page), 'Refreshing…');
  deliver(page, { version: 1, checkedAt: 'a' });
  assert.equal(toast(page), 'Updated just now');
  assert.equal(stash('pdb_refresh_view'), null, 'nothing is left for a later frame');
  assert.equal(stash('pdb_refreshed'), null);
  refresh();
  deliver(page, { version: 1, checkedAt: 'b', pending: true });
  assert.equal(toast(page), 'New prices are loading…');
  deliver(page, { version: 2, checkedAt: 'b', payload: later() });
  assert.equal(toast(page), 'Updated just now');
  assert.equal($(page, '#kpi-total').textContent, '$123,456.78');
}));

test('a page mounted while prices are prepared says so, then that they landed', () => withPage({ ...demo(), pricesPending: true }, (page) => {
  assert.equal(toast(page), 'New prices are loading…');
  deliver(page, { payload: later() });
  assert.equal(toast(page), 'Updated just now');
}));

test('an update waits while a chart is being read, and a click does not', async () => {
  const page = mount(demo());
  try {
    const total = () => $(page, '#kpi-total').textContent;
    const plot = $(page, '#pv-chart .pv-plot');
    key(page.window, plot, 'ArrowLeft');
    const before = total();
    deliver(page, { payload: later() });
    assert.equal(total(), before);
    assert.ok(plot.isConnected);
    key(page.window, plot, 'Escape');
    await pause(700);
    assert.equal(total(), '$123,456.78');
    key(page.window, $(page, '#pv-chart .pv-plot'), 'ArrowLeft');
    deliver(page, { version: 3, checkedAt: 'now', payload: later((p) => { p.kpi.totalValue = 5; }) });
    assert.equal(total(), '$5.00');
    assert.deepEqual(page.errors, []);
  } finally { page.close(); }
});

test('a finger-held reading is dismissed by a tap elsewhere, also after an update', () => withPage(demo(), (page) => {
  deliver(page, { payload: later() });
  const plot = $(page, '#pv-chart .pv-plot');
  plot.querySelector('svg').getBoundingClientRect = () => ({ left: 0, top: 0, width: 920, height: 240 });
  pointer(page.window, plot, 'pointerdown', { pointerType: 'touch', clientX: 100 });
  pointer(page.window, plot, 'pointerleave', { pointerType: 'touch' });
  assert.equal($(page, '.pv-tip').style.opacity, '1');
  pointer(page.window, page.document.body, 'pointerdown', { pointerType: 'touch' });
  assert.equal($(page, '.pv-tip').style.opacity, '0');
}));

test('views opened later draw from the newest figures', () => withPage(demo(), (page) => {
  deliver(page, { payload: later((p) => { p.histLots = p.histLots.slice(0, 1); p.symLots = {}; }) });
  click(page.window, $(page, '.nav a[data-view="history"]'));
  assert.equal($$(page, '#history-body section')[0].querySelectorAll('tbody tr').length, 1);
  deliver(page, { version: 3, payload: later((p) => { p.histLots = p.histLots.slice(0, 2); p.symLots = {}; }) });
  assert.equal($$(page, '#history-body section')[0].querySelectorAll('tbody tr').length, 2);
}));

test('an update delivered before the frame was listening is picked up', () => {
  const parent = makeParent();
  const d = parent.window.document;
  const box = d.createElement('div');
  box.className = 'st-key-pdb_feed';
  const feed = d.createElement('iframe');
  box.appendChild(feed);
  d.body.appendChild(box);
  const s = feed.contentDocument.createElement('script');
  s.type = 'application/json'; s.id = 'pdb-feed';
  s.textContent = JSON.stringify({ version: 2, checkedAt: null, pending: false, payload: later() });
  feed.contentDocument.body.appendChild(s);
  withPage(demo(), (page) => assert.equal($(page, '#kpi-total').textContent, '$123,456.78'), { parent });
});

test('an update that cannot be drawn is reported, not passed off as current', () => {
  const page = mount(demo());
  try {
    deliver(page, { checkedAt: 'now', payload: later((p) => { p.holdings = 7; }) });
    assert.match(toast(page), /could not be drawn/);
    assert.ok(page.errors.some((e) => e.includes('live update failed')));
  } finally { page.close(); }
});

test('Refresh after a failed draw draws that version again, and never calls it current before it is', () => {
  const page = mount(demo());
  try {
    const total = () => $(page, '#kpi-total').textContent;
    const failures = () => page.errors.filter((e) => e.includes('live update failed')).length;
    const broken = later((p) => { p.holdings = 7; });
    deliver(page, { payload: broken });
    assert.match(toast(page), /could not be drawn/);
    assert.equal(failures(), 1);
    // The same version again, still not drawable: tried again, and said again.
    click(page.window, $(page, '[data-refresh]'));
    deliver(page, { checkedAt: 'a', payload: broken });
    assert.equal(failures(), 2, 'the click tried again');
    assert.match(toast(page), /could not be drawn/);
    // Nothing to draw it from: still not current.
    click(page.window, $(page, '[data-refresh]'));
    deliver(page, { checkedAt: 'b' });
    assert.match(toast(page), /could not be drawn/);
    // The same version, drawable this time.
    deliver(page, { checkedAt: 'c', payload: later((p) => { p.kpi.totalValue = 5; }) });
    assert.equal(total(), '$5.00');
    assert.equal(toast(page), 'Updated just now');
    // Drawn now, so another click has nothing to draw.
    deliver(page, { checkedAt: 'd', payload: broken });
    assert.equal(toast(page), 'Updated just now');
    assert.equal(failures(), 2);
  } finally { page.close(); }
});

test('a newer version recovers a page whose last update failed', () => {
  const page = mount(demo());
  try {
    deliver(page, { payload: later((p) => { p.holdings = 7; }) });
    deliver(page, { checkedAt: 'a', payload: later((p) => { p.holdings = 7; }) });
    assert.match(toast(page), /could not be drawn/);
    const rows = $$(page, '#holdings tr[data-sym]').length;
    deliver(page, { version: 3, checkedAt: 'b', payload: later() });
    assert.equal($(page, '#kpi-total').textContent, '$123,456.78');
    assert.equal($$(page, '#holdings tr[data-sym]').length, rows);
    assert.equal(toast(page), 'Updated just now');
    deliver(page, { version: 3, checkedAt: 'c' });
    assert.equal(toast(page), 'Updated just now');
  } finally { page.close(); }
});

test('hostile text in an update stays text, and a broken message changes nothing', () => withPage(demo(), (page) => {
  const before = $(page, '#kpi-total').textContent;
  const w = page.parent.window;
  w.dispatchEvent(new w.CustomEvent('pdb-feed', { detail: '{not json' }));
  w.dispatchEvent(new w.CustomEvent('pdb-feed', { detail: 'null' }));
  assert.equal($(page, '#kpi-total').textContent, before);
  deliver(page, { payload: later((p) => { p.news = [{ sym: 'X', title: '<img src=x onerror=alert(1)>', src: 's', time: 't' }]; }) });
  assert.equal($$(page, '#feed img').length, 0);
  assert.ok($(page, '#feed').textContent.includes('<img src=x'));
}));
