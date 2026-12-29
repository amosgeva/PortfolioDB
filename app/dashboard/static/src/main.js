// Entry point. Bundled by build.mjs into app.js (an IIFE), which shell.html
// runs after `const DATA = <payload>`: one mount per frame. Newer payloads are
// drawn into the same frame by update(), so wiring (init*) and drawing (render*,
// draw*, sync*) are kept apart - only drawing may run twice.

import { $ } from './core/dom.js';
import { initState, app } from './core/state.js';
import { configureFormat } from './core/format.js';
import { beginMount, onParent, fitFrame, brandParent, session } from './core/host.js';
import { keepPlace } from './core/keep.js';
import { initLive } from './core/live.js';
import { initToast, toast } from './ui/toast.js';
import { initTheme, onThemeChange, toggleTheme } from './ui/theme.js';
import { initShell, drawShell, initRefresh } from './ui/shell.js';
import { initNav, switchView, goTo, onFirstShow, wasShown, currentView, restoreView, VIEWS } from './ui/nav.js';
import { initDrawer, openDrawer, refreshDrawer, setDrawerHooks } from './ui/drawer.js';
import { initPalette, isPaletteOpen } from './ui/cmdk.js';
import { initFolds } from './ui/folds.js';
import { renderKPIs } from './views/kpis.js';
import { renderMarkets, renderReturns, renderAlloc, renderTable, renderAttribution, renderWaterfall,
  initPortfolioControls, flashChangedPrices } from './views/portfolio.js';
import { initPVRange, syncPVRange, renderPV } from './views/pv-chart.js';
import { renderRisk } from './views/risk.js';
import { initPriceChart, syncPriceChart, renderLatestPrices } from './views/price-chart.js';
import { renderStats } from './views/stats.js';
import { initMovers, drawMovers, renderHeat } from './views/movers.js';
import { initAlerts, drawAlerts, markAllRead } from './views/alerts.js';
import { renderFundamentals, syncFundamentals } from './views/fundamentals.js';
import { renderHistory, exportPositions } from './views/history.js';

function openFundamentalsFor(sym) {
  switchView('fundamentals');
  const sel = $('#fd-symbol');
  if (sel && sel.options.length) { sel.value = sym; renderFundamentals(); }
}

function staticCommands(refreshBtn) {
  return [
    // Every rail entry, both halves, in rail order (nav.json).
    ...VIEWS.map((v) => ({ sect: 'Views', label: v.label, run: () => goTo(v.id) })),
    { sect: 'Actions', label: 'Refresh data', run: () => { if (refreshBtn) refreshBtn.click(); } },
    { sect: 'Actions', label: 'Toggle dark mode', run: toggleTheme },
    { sect: 'Actions', label: 'Mark all alerts read', run: markAllRead },
    { sect: 'Actions', label: 'Export positions CSV', run: exportPositions },
  ];
}

/** Draw a newer payload into the open page, leaving the reader where they are:
 *  same pane, scroll position, range, sort, filters and open drawer. */
export function update(payload) {
  initState(payload);
  configureFormat(app.cfg);
  app.still = true;
  try {
    keepPlace(() => {
      drawShell();
      brandParent((app.D.kpi || {}).dayChangePct);
      renderKPIs(); renderMarkets(); renderReturns(); syncPVRange(true); renderPV(); renderAlloc();
      renderTable(); renderAttribution(); renderWaterfall(); renderRisk();
      syncPriceChart(); renderLatestPrices();
      drawMovers(); renderStats(); drawAlerts();
      if (wasShown('fundamentals')) syncFundamentals();
      if (wasShown('history')) renderHistory();
      refreshDrawer();
    });
  } finally { app.still = false; }
  flashChangedPrices();
}

export function mount(payload) {
  beginMount();
  initState(payload);
  configureFormat(app.cfg);
  initToast();
  initTheme();
  initShell();
  initNav();
  const refreshBtn = initRefresh(currentView);
  setDrawerHooks({ switchView, openFundamentalsFor, isPaletteOpen });
  initDrawer();
  initPalette(() => staticCommands(refreshBtn), openDrawer);
  // A logo that fails to load removes itself and the letter badge shows. One
  // capture-phase listener instead of an inline onerror on every <img>.
  document.addEventListener('error', (e) => {
    const t = e.target;
    if (t && t.classList && t.classList.contains('sym-logo')) t.remove();
  }, true);

  const pos = $('#pos-csv');
  if (pos) pos.addEventListener('click', exportPositions);
  initFolds();
  fitFrame();
  onParent('resize', fitFrame);
  brandParent((app.D.kpi || {}).dayChangePct);

  renderKPIs(); renderMarkets(); renderReturns(); initPVRange(); renderPV(); renderAlloc();
  initPortfolioControls(); renderTable(); renderAttribution(); renderWaterfall(); renderRisk();
  initPriceChart(); renderLatestPrices();
  initMovers();
  renderStats();
  initAlerts();
  onThemeChange(() => { renderHeat(); renderRisk(); });
  onFirstShow('fundamentals', renderFundamentals);
  onFirstShow('history', renderHistory);

  restoreView();
  const refreshed = session.take('pdb_refreshed');
  if (app.D.pricesPending) {
    // Drawn from the stored payload while the server prepares newer prices;
    // core/live.js draws them when they are ready and says "Updated".
    toast('New prices are loading…');
  } else if (refreshed) toast('Updated just now');
  flashChangedPrices();
  initLive(app.D, update);
}

mount(typeof DATA !== 'undefined' ? DATA : {});
