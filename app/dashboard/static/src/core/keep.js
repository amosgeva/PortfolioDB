// Keeping the reader's place while the figures under it are redrawn.
//
// A live update replaces the markup inside most cards. The page must not move:
// the scroll position, a table's sideways scroll and the keyboard focus are
// noted before the redraw and put back after it.

import { $all, bySym, FOCUSABLE } from './dom.js';
import { item } from './dict.js';

const hostOf = (el) => el.closest('[id],[data-drawer]');
const findHost = (id) => (id ? document.getElementById(id) : document.querySelector('[data-drawer]'));

/** Remember a focusable element so it can be focused again after its markup
 *  was replaced: by its symbol when it has one, by its position otherwise. */
export function focusMark(el) {
  if (!el || el === document.body || !el.closest) return () => {};
  const host = hostOf(el.parentElement || el) || el;
  const id = host.id;
  const symEl = el.closest('[data-sym]');
  const sym = symEl && host.contains(symEl) ? symEl.getAttribute('data-sym') : null;
  const at = $all(FOCUSABLE, host).indexOf(el);
  return () => {
    let to = el;
    if (!el.isConnected) {
      const now = findHost(id);
      if (!now) return;
      const row = sym == null ? null : bySym(now, '[data-sym]', sym);
      if (row) to = row.matches(FOCUSABLE) ? row : row.querySelector(FOCUSABLE);
      else to = sym == null && at >= 0 ? item($all(FOCUSABLE, now), at) : null;
    }
    if (to && to.focus) to.focus({ preventScroll: true });
  };
}

/** Run `redraw` without moving the page under the reader. */
export function keepPlace(redraw) {
  const x = window.scrollX, y = window.scrollY;
  const sideways = $all('.tbl-wrap').map((w) => w.scrollLeft);
  const active = document.activeElement;
  const refocus = focusMark(active);
  try { redraw(); } finally {
    $all('.tbl-wrap').forEach((w, i) => { if (item(sideways, i)) w.scrollLeft = item(sideways, i); });
    if (active && !active.isConnected) refocus();
    if (window.scrollX !== x || window.scrollY !== y) window.scrollTo({ left: x, top: y, behavior: 'instant' });
  }
}
