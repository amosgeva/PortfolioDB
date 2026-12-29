// Live updates: newer figures drawn into the page that is already open.
//
// The server keeps this frame's HTML the same for the whole visit, so a rerun
// no longer replaces it. What changed arrives beside it, in a hidden same-origin
// frame (streamlit_app.py, _feed_html) that raises a `pdb-feed` event on the
// parent page. A message is
//   { version, checkedAt, pending, payload }
// where `payload` is null while the version is the one this frame was built
// with, `checkedAt` is the time of the last Refresh click, and `pending` says
// newer prices are stored and still being prepared.

import { onParent, parentDoc, session, STREAMLIT } from './host.js';
import { isInspecting } from '../charts/inspect.js';
import { toast } from '../ui/toast.js';

// A redraw under a pointer that is reading a chart or selecting text would take
// away what is being read, so it waits, but not for a mouse left lying there.
const RETRY_MS = 500;
const PATIENCE_MS = 10 * 1000;
const NOT_DRAWN = 'This update could not be drawn. Reload the page.';

// `received` is the newest version that arrived; `drawn` is the one the page
// shows in full, null after a draw that failed part of the way.
let received = null, drawn = null, checked = null, awaiting = false, pointerDown = false;
let draw = () => {};
let queued = null, timer = null, since = 0;

function busy() {
  if (pointerDown || isInspecting()) return true;
  const s = window.getSelection ? window.getSelection() : null;
  return Boolean(s && !s.isCollapsed && String(s).trim());
}

/** Draw what is queued. False when it could not be drawn. */
function flush(now) {
  clearTimeout(timer); timer = null;
  if (!queued) return true;
  if (!now && busy() && Date.now() - since < PATIENCE_MS) { timer = setTimeout(() => flush(false), RETRY_MS); return true; }
  const next = queued;
  queued = null;
  try { draw(next.payload); drawn = next.version; } catch (e) {
    // Part of the page may show the old figures and part the new: say so
    // rather than let them pass for one moment's figures.
    drawn = null;
    awaiting = false;
    console.error('live update failed', e);
    toast(NOT_DRAWN);
    return false;
  }
  if (awaiting && !next.pending) { awaiting = false; toast('Updated just now'); }
  return true;
}

export function receive(text) {
  let m;
  try { m = JSON.parse(text); } catch (e) { return; }
  if (!m || typeof m !== 'object') return;
  const clicked = Boolean(m.checkedAt) && m.checkedAt !== checked;
  // A click also tries again a version that arrived but could not be drawn.
  if (m.payload && (m.version !== received || (clicked && m.version !== drawn))) {
    if (!queued) since = Date.now();
    received = m.version;
    queued = { payload: m.payload, version: m.version, pending: Boolean(m.pending) };
  }
  if (clicked) {
    checked = m.checkedAt;
    // Stashed for a new frame; this one is still here and needs neither.
    session.take('pdb_refresh_view');
    session.take('pdb_refreshed');
    awaiting = false;
  }
  if (!flush(clicked) || !clicked) return;
  if (drawn !== received) { toast(NOT_DRAWN); return; }
  if (m.pending) { awaiting = true; toast('New prices are loading…'); } else toast('Updated just now');
}

/** Start listening. `apply(payload)` redraws the page from a new payload. */
export function initLive(D, apply) {
  received = D.version == null ? null : D.version;
  drawn = received;
  checked = D.checkedAt || null;
  awaiting = Boolean(D.pricesPending);
  draw = apply;
  document.addEventListener('pointerdown', () => { pointerDown = true; }, true);
  ['pointerup', 'pointercancel'].forEach((t) => document.addEventListener(t, () => { pointerDown = false; }, true));
  onParent('pdb-feed', (e) => receive(e.detail));
  // One that was delivered before this frame was listening.
  try {
    const feed = parentDoc().querySelector(STREAMLIT.feed);
    receive(feed.contentDocument.getElementById('pdb-feed').textContent);
  } catch (e) { /* nothing delivered yet */ }
}
