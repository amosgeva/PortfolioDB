// Upcoming earnings and ex-dividend dates, as the payload carries them
// (payload.events: soonest first, dates are ISO YYYY-MM-DD, computed against the
// reporting-zone date on the server). Read from a table the collector fills;
// this page makes no request for them.

import { app } from './state.js';
import { item } from './dict.js';

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** "Jan 28" for an ISO date. A date has no zone, so it is read as written
 *  rather than through a timestamp that could land on the day before. */
export function dayLabel(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso || ''));
  if (!m) return '—';
  const month = item(MONTHS, Number(item(m, 2)) - 1);
  return month ? month + ' ' + Number(item(m, 3)) : '—';
}

/** "today", "tomorrow", "in 5 days". */
export function inDays(n) {
  if (!Number.isFinite(n)) return '';
  if (n <= 0) return 'today';
  return n === 1 ? 'tomorrow' : 'in ' + n + ' days';
}

/** How far off an event is. An earnings window that has already started is
 *  "window open", not "today": the report may come any day up to its end. */
export function whenLabel(e) {
  return e && e.open ? 'window open' : inDays(e ? e.days : NaN);
}

/** Every event in the payload, or [] when the server sent none. */
export function allEvents() {
  return Array.isArray(app.D.events) ? app.D.events : [];
}

/** One symbol's events: { earnings, exdiv }, each an event or null. */
export function eventsFor(sym) {
  const out = { earnings: null, exdiv: null };
  allEvents().forEach((e) => {
    if (e.sym !== sym) return;
    if (e.kind === 'earnings' && !out.earnings) out.earnings = e;
    if (e.kind === 'exdiv' && !out.exdiv) out.exdiv = e;
  });
  return out;
}

/** An earnings date, or its window ("Jan 28 – Feb 2") while unconfirmed. */
export function earningsLabel(e) {
  return e.dateEnd ? dayLabel(e.date) + ' – ' + dayLabel(e.dateEnd) : dayLabel(e.date);
}
