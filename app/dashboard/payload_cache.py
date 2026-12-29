"""The dashboard's one cached payload, checked against the database on every read.

Building the payload reads a year of snapshots and takes seconds, and the
Refresh button used to pay that on every click, whether or not anything had
changed. Here a read first takes a *fingerprint* of every table the payload is
made from. The stored payload is served only while the fingerprint still
matches and the payload is under ``MAX_AGE_S`` old; otherwise it is rebuilt.

The fingerprint is each table's row count and the sum of its rows' ``xmin``
(the transaction that wrote each row version). An insert, a delete and an
in-place edit all move it, so a backfill behind the newest snapshot or a
corrected row is seen, which "newest timestamp" would miss.

One deliberate delay: while a collector run is in progress its prices arrive
one symbol at a time. The stored payload stays valid through those partial
batches and is replaced when the run ends. Any other change (a trade, cash, a
split) still counts at once, and ``MAX_AGE_S`` bounds the wait.

A background thread makes the same check every few seconds and rebuilds ahead
of the reader, so a click normally finds the work done. When new prices landed
moments ago and the rebuild is still going, ``read()`` hands out the stored
payload marked ``pending`` instead of making the reader wait: the page says new
prices are loading and redraws when ``replaced()`` turns true. Only prices are
handed out that way, never a payload the ledger has moved past, and never one
over ``MAX_AGE_S`` old. The thread stops when nobody
has opened the dashboard for ``KEEP_WARM_S`` and starts again on the next read.
``PORTFOLIODB_DASHBOARD_PREBUILD=0`` turns it off; reads stay just as correct.

No Streamlit in here. The payload is shared between sessions: do not mutate it.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from psycopg2 import sql

from db import fetch_all

log = logging.getLogger(__name__)

MAX_AGE_S = 120.0            # never serve a payload older than this
REBUILD_AGE_S = 90.0         # the background thread renews it before that
POLL_S = 5.0
KEEP_WARM_S = 8 * 3600.0
PREBUILD_ENV = "PORTFOLIODB_DASHBOARD_PREBUILD"

# Written by the price collector, row by row, during a run.
COLLECTOR_TABLES = ("price_snapshots", "snapshot_runs")
# Everything else build_payload_data reads. The per-symbol fundamentals tables
# are absent on purpose: they have their own 900s cache.
LEDGER_TABLES = (
    "lots", "corporate_actions", "income", "cash_snapshots", "instruments",
    "settings", "price_alerts", "upcoming_events", "fd_company_facts", "fd_news",
)


# snapshot_prices.LOCK_NAMESPACE, repeated because importing the collector would
# load yfinance into the dashboard. A test holds the two equal.
COLLECTOR_LOCK_NAMESPACE = 7_210_402


@dataclass(frozen=True)
class Fingerprint:
    ledger: tuple
    prices: tuple
    collecting: bool = False    # a collector run is in progress


@dataclass(frozen=True)
class _Entry:
    payload: dict
    mark: Fingerprint
    built_at: float
    version: int = 0


@dataclass(frozen=True)
class Read:
    payload: dict
    version: int
    pending: bool = False       # newer prices are stored; a rebuild is on its way


def read_fingerprint(conn) -> Fingerprint:
    """The state of every table the payload reads, in one statement."""
    names = LEDGER_TABLES + COLLECTOR_TABLES
    present = {
        r["name"] for r in fetch_all(
            conn,
            "SELECT name FROM unnest(%s::text[]) AS name WHERE to_regclass(name) IS NOT NULL",
            (list(names),),
        )
    }
    parts = [
        sql.SQL("SELECT {} AS name, count(*) AS n, sum(xmin::text::bigint) AS v FROM {}").format(
            sql.Literal(t), sql.Identifier(t))
        for t in names if t in present
    ]
    rows = fetch_all(conn, sql.SQL(" UNION ALL ").join(parts)) if parts else []
    state = {r["name"]: (r["n"], r["v"]) for r in rows}
    # A benchmark run records nothing in snapshot_runs, but every collector run
    # holds its lock from the first price to the last.
    collecting = bool(fetch_all(
        conn,
        "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted AND classid = %s "
        "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) LIMIT 1",
        (COLLECTOR_LOCK_NAMESPACE,),
    ))
    if not collecting and "snapshot_runs" in present:
        last = fetch_all(conn, "SELECT status FROM snapshot_runs ORDER BY id DESC LIMIT 1")
        collecting = bool(last) and last[0]["status"] == "running"
    return Fingerprint(
        ledger=tuple((t, state.get(t)) for t in LEDGER_TABLES),
        prices=tuple((t, state.get(t)) for t in COLLECTOR_TABLES),
        collecting=collecting,
    )


def prebuild_enabled() -> bool:
    return (os.getenv(PREBUILD_ENV) or "1").strip().lower() not in ("0", "false", "no", "off")


class PayloadCache:
    """One payload, one build at a time, shared by every session."""

    def __init__(self, build: Callable[[], dict], fingerprint: Callable[[], Fingerprint],
                 *, prebuild: bool = True, clock: Callable[[], float] = time.monotonic):
        self._build = build
        self._fingerprint = fingerprint
        self._prebuild = prebuild
        self._clock = clock
        self._lock = threading.Lock()         # guards the fields below
        self._build_lock = threading.Lock()   # held for the length of a build
        self._entry: _Entry | None = None
        self._generation = 0
        self._version = 0
        self._last_read = clock()
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()

    def get(self) -> dict:
        """``read()`` for a caller that only wants the payload."""
        return self.read().payload

    def read(self) -> Read:
        """The payload for the database as it is now, or one waiting only for
        newer prices (``pending``). Raises what the build raises."""
        with self._lock:
            self._last_read = self._clock()
        found = self._current(MAX_AGE_S, allow_pending=self._prebuild)
        if self._prebuild:
            self._ensure_thread()
            if found.pending:
                self._wake.set()
        return found

    def newer(self, version: int) -> bool:
        """Whether a payload newer than ``version`` is ready to be handed out."""
        with self._lock:
            return self._entry is not None and self._entry.version > version

    def replaced(self, version: int) -> bool:
        """Whether a page showing ``version`` should be drawn again: a newer
        payload is ready, or this one is too old to go on waiting with."""
        with self._lock:
            entry = self._entry
        return (entry is None or entry.version != version
                or self._clock() - entry.built_at >= MAX_AGE_S)

    def clear(self) -> None:
        """Force the next read to rebuild. A build already in flight is not kept."""
        with self._lock:
            self._entry = None
            self._generation += 1

    def _usable(self, mark: Fingerprint, max_age: float, allow_pending: bool) -> Read | None:
        with self._lock:
            entry = self._entry
        if entry is None or self._clock() - entry.built_at >= max_age:
            return None
        if entry.mark.ledger != mark.ledger:
            return None
        pending = entry.mark.prices != mark.prices and not mark.collecting
        if pending and not allow_pending:
            return None
        return Read(entry.payload, entry.version, pending)

    def _current(self, max_age: float, *, allow_pending: bool = False) -> Read:
        found = self._usable(self._fingerprint(), max_age, allow_pending)
        if found is not None:
            return found
        with self._build_lock:
            # Taken again: another thread may have built while this one waited.
            # And taken BEFORE the build, so a row written during it leaves a
            # mark that no longer matches, and the next read rebuilds.
            mark = self._fingerprint()
            found = self._usable(mark, max_age, allow_pending)
            if found is not None:
                return found
            with self._lock:
                generation = self._generation
            started = self._clock()
            payload = self._build()
            with self._lock:
                self._version += 1
                version = self._version
                if generation == self._generation:
                    self._entry = _Entry(payload, mark, started, version)
            return Read(payload, version)

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._keep_warm, name="pdb-payload", daemon=True)
            self._thread.start()

    def _keep_warm(self) -> None:
        while True:
            self._wake.wait(POLL_S)
            self._wake.clear()
            with self._lock:
                if self._clock() - self._last_read > KEEP_WARM_S:
                    self._thread = None    # under the lock, so a read cannot miss it
                    return
            try:
                self._current(REBUILD_AGE_S)
            except Exception:
                # The page reports a failure when somebody asks for the payload.
                log.warning("background payload build failed; retrying", exc_info=True)
