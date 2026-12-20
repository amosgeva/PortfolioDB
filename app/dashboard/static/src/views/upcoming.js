// "Upcoming for your holdings" on Alerts & News: earnings and ex-dividend dates
// for held and watchlist symbols, soonest first. Earnings within seven days
// carry the warning tag and are named in a line above the list. The dates are
// the payload's (read from the database cache the collector fills); this view
// requests nothing.

import { $, setText } from '../core/dom.js';
import { html, setHTML } from '../core/html.js';
import { app } from '../core/state.js';
import * as F from '../core/format.js';
import { allEvents, dayLabel, whenLabel, earningsLabel } from '../core/events.js';
import { symOpenBtn } from '../ui/symbols.js';

const MAX_ROWS = 12;

function row(e) {
  const earn = e.kind === 'earnings';
  const tagCls = earn && e.soon ? 'tag--warn' : 'tag--neu';
  const when = earn ? earningsLabel(e) : dayLabel(e.date);
  const inner = html`<span class="tag ${tagCls}">${earn ? 'EARNINGS' : 'EX-DIV'}</span><span class="ulist__sym">${e.sym}</span>${e.held ? '' : html`<span class="ulist__watch">watching</span>`}${e.stale ? html`<span class="ulist__watch" data-stale>not refreshed lately</span>` : ''}<span class="ulist__when"><span class="num">${when}</span> · ${whenLabel(e)}</span>`;
  return html`<li class="ulist__row" data-sym="${e.sym}" data-soon="${earn && e.soon ? '1' : '0'}">${symOpenBtn(e.sym, inner)}</li>`;
}

export function renderUpcoming() {
  const host = $('#upcoming-list');
  if (!host) return;
  const events = allEvents();
  const soon = [];
  events.forEach((e) => { if (e.kind === 'earnings' && e.soon && soon.indexOf(e.sym) < 0) soon.push(e.sym); });
  setText($('#upcoming-sub'), events.length ? events.length + ' upcoming' : '');
  if (!events.length) {
    setHTML(host, html`<div class="empty" style="padding:14px 4px">No upcoming earnings or ex-dividend dates on file.</div>`);
  } else {
    const shown = events.slice(0, MAX_ROWS);
    const banner = soon.length
      ? html`<p class="upcoming-soon" role="status"><span class="tag tag--warn">THIS WEEK</span> ${soon.join(', ')} report${soon.length === 1 ? 's' : ''} earnings within 7 days.</p>`
      : '';
    const more = events.length > shown.length ? html`<p class="alerts-note">Showing the next ${shown.length} of ${events.length}.</p>` : '';
    setHTML(host, html`${banner}<ul class="ulist">${shown.map(row)}</ul>${more}`);
  }
  const t = Date.parse(String(app.D.eventsFetchedAt || ''));
  const staleSyms = [];
  events.forEach((e) => { if (e.stale && staleSyms.indexOf(e.sym) < 0) staleSyms.push(e.sym); });
  const staleNote = staleSyms.length
    ? ' Yahoo has not confirmed the dates for ' + staleSyms.join(', ') + ' in the last few days; they may have moved.'
    : '';
  setText($('#upcoming-note'), Number.isNaN(t)
    ? 'Dates come from Yahoo Finance through the collector, which fetches them once a day. None have been fetched yet.'
    : 'Dates come from Yahoo Finance through the collector, which fetches them once a day. Last fetched ' + F.fmtDate(t, 'dayTime') + '.' + staleNote + ' Confirm with the company before acting on one.');
}
