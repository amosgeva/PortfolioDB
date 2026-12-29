"""The dashboard's payload cache: never wrong, and only then fast.

A cached payload that outlives the data behind it is a wrong figure on screen,
so most of this is about what must NOT be served from the cache.
"""

from __future__ import annotations

import threading
import time

import pytest

from dashboard import payload_cache as pc
from db import connect_for_tests


class Source:
    """A stand-in database: a fingerprint to move and builds to count."""

    def __init__(self):
        self.mark = pc.Fingerprint(("L", 1), ("P", 1))
        self.builds = 0
        self.now = 1000.0
        self.during_build = lambda: None

    def build(self):
        self.builds += 1
        n = self.builds
        self.during_build()
        return {"n": n}

    def cache(self, **kw):
        return pc.PayloadCache(self.build, lambda: self.mark, clock=lambda: self.now,
                               **{"prebuild": False, **kw})


@pytest.fixture
def src():
    return Source()


def test_unchanged_data_is_served_without_a_rebuild(src):
    c = src.cache()
    assert [c.get()["n"] for _ in range(3)] == [1, 1, 1]


def test_a_ledger_change_rebuilds_at_once_even_mid_collection(src):
    c = src.cache()
    c.get()
    src.mark = pc.Fingerprint(("L", 2), ("P", 1), collecting=True)
    assert c.get()["n"] == 2


def test_partial_prices_wait_for_the_run_to_end(src):
    c = src.cache()
    c.get()
    src.mark = pc.Fingerprint(("L", 1), ("P", 2), collecting=True)
    assert c.get()["n"] == 1
    src.mark = pc.Fingerprint(("L", 1), ("P", 3))
    assert c.get()["n"] == 2


def test_age_limit_holds_even_when_nothing_moved_or_a_run_hangs(src):
    c = src.cache()
    c.get()
    src.now += pc.MAX_AGE_S - 1
    assert c.get()["n"] == 1
    src.mark = pc.Fingerprint(("L", 1), ("P", 2), collecting=True)
    src.now += 1
    assert c.get()["n"] == 2


def test_a_write_during_the_build_is_not_hidden(src):
    c = src.cache()

    def write():
        src.mark = pc.Fingerprint(("L", 2), ("P", 1))
        src.during_build = lambda: None

    src.during_build = write
    c.get()
    assert c.get()["n"] == 2


def test_clear_forces_a_rebuild_and_discards_one_in_flight(src):
    c = src.cache()
    src.during_build = c.clear
    c.get()
    src.during_build = lambda: None
    assert c.get()["n"] == 2
    c.clear()
    assert c.get()["n"] == 3


def test_errors_reach_the_reader_and_are_not_cached(src):
    c = src.cache()
    c.get()

    def boom():
        raise RuntimeError("db down")

    src.during_build = boom
    src.mark = pc.Fingerprint(("L", 2), ("P", 1))
    with pytest.raises(RuntimeError):
        c.get()   # not the old payload: it no longer matches the ledger
    src.during_build = lambda: None
    assert c.get()["n"] == 3


def test_concurrent_readers_share_one_build(src):
    release = threading.Event()
    src.during_build = lambda: release.wait(5)
    c = src.cache()
    got = []
    threads = [threading.Thread(target=lambda: got.append(c.get()["n"])) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.1)
    release.set()
    for t in threads:
        t.join(5)
    assert got == [1, 1, 1, 1]


def _wait(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_background_thread_rebuilds_before_the_reader_survives_errors_and_stops(src, monkeypatch):
    monkeypatch.setattr(pc, "POLL_S", 0.01)
    c = src.cache(prebuild=True)
    c.get()
    fail = [True]

    def flaky():
        if fail:
            fail.clear()
            raise RuntimeError("once")

    src.during_build = flaky
    src.mark = pc.Fingerprint(("L", 1), ("P", 2))
    assert _wait(lambda: src.builds == 3)      # one failure, then a retry
    assert c.get()["n"] == 3                   # the click finds it done
    src.now += pc.REBUILD_AGE_S
    assert _wait(lambda: src.builds == 4)      # renewed ahead of the age limit
    src.now += pc.KEEP_WARM_S + 1
    assert _wait(lambda: c._thread is None)    # nobody is looking
    c.get()
    assert c._thread is not None


def _new_prices(src):
    src.mark = pc.Fingerprint(src.mark.ledger, ("P", 99))


def test_a_reader_does_not_wait_for_new_prices_and_is_told_when_they_land(src):
    release = threading.Event()
    c = src.cache(prebuild=True)
    first = c.read()
    assert not first.pending
    assert not c.replaced(first.version)
    src.during_build = lambda: release.wait(5)
    _new_prices(src)
    t0 = time.monotonic()
    shown = c.read()                            # wakes the thread, well before POLL_S
    assert time.monotonic() - t0 < 1
    assert shown.pending
    assert shown.payload == first.payload
    assert _wait(lambda: src.builds == 2, timeout=2)
    assert not c.replaced(shown.version)        # still building
    release.set()
    assert _wait(lambda: c.replaced(shown.version))
    landed = c.read()
    assert not landed.pending
    assert landed.payload["n"] == 2


def test_newer_is_true_only_for_a_payload_that_is_ready(src):
    c = src.cache()
    assert not c.newer(0)                       # nothing built yet
    shown = c.read()
    assert not c.newer(shown.version)
    src.now += pc.MAX_AGE_S
    assert not c.newer(shown.version)           # old, but there is nothing better
    c.read()
    assert c.newer(shown.version)
    c.clear()
    assert not c.newer(shown.version)


def test_a_pending_payload_is_never_past_the_ledger_or_the_age_limit(src, monkeypatch):
    c = src.cache(prebuild=True)
    monkeypatch.setattr(c, "_ensure_thread", lambda: None)    # a thread that never delivers
    c.read()
    _new_prices(src)
    shown = c.read()
    assert shown.pending
    src.now += pc.MAX_AGE_S
    assert c.replaced(shown.version)            # the page stops waiting...
    late = c.read()                             # ...and this read builds
    assert not late.pending
    assert late.payload["n"] == 2
    src.mark = pc.Fingerprint(("L", 2), ("P", 100))
    assert c.read().payload["n"] == 3           # a trade as well: build now


def test_without_the_thread_new_prices_are_built_on_demand(src):
    c = src.cache()
    c.read()
    _new_prices(src)
    found = c.read()
    assert not found.pending
    assert found.payload["n"] == 2


@pytest.mark.parametrize("raw, on", [("", True), ("1", True), ("0", False), ("off", False)])
def test_prebuild_switch(monkeypatch, raw, on):
    monkeypatch.setenv(pc.PREBUILD_ENV, raw)
    assert pc.prebuild_enabled() is on


# ── against Postgres, on temporary copies of the tables ──


@pytest.fixture
def conn():
    c = connect_for_tests(skip=pytest.skip, fail=pytest.fail)
    try:
        with c.cursor() as cur:
            for t in pc.LEDGER_TABLES + pc.COLLECTOR_TABLES:
                cur.execute(f"CREATE TEMP TABLE {t} (LIKE public.{t} INCLUDING DEFAULTS)")
        c.commit()
        yield c
    finally:
        c.rollback()
        c.close()


def _do(conn, statement):
    with conn.cursor() as cur:
        cur.execute(statement)
    conn.commit()


def test_every_kind_of_edit_moves_the_fingerprint(conn):
    insert = "INSERT INTO lots(id, symbol, trade_date, quantity, price) VALUES ({}, 'AAA', '2026-01-02', 1, 10)"
    seen = [pc.read_fingerprint(conn).ledger]
    for statement in (
        insert.format(1), insert.format(2),
        "UPDATE lots SET price = 11 WHERE id = 1",
        "DELETE FROM lots WHERE id = 1",
        "INSERT INTO cash_snapshots(account, cash) VALUES ('QA', 5)",
        "INSERT INTO settings(key, value) VALUES ('k', 'v')",
    ):
        _do(conn, statement)
        seen.append(pc.read_fingerprint(conn).ledger)
    assert len(set(seen)) == len(seen)
    assert pc.read_fingerprint(conn).ledger == seen[-1]


def test_a_benchmark_run_that_changes_no_flag_is_not_an_edit(conn, monkeypatch):
    import market_overview

    _do(conn, "CREATE UNIQUE INDEX ON instruments(symbol)")    # LIKE copies no index
    monkeypatch.setattr(market_overview, "configured", lambda: [("AAA", "A"), ("BBB", "B")])
    before = pc.read_fingerprint(conn).ledger
    market_overview.sync_flags(conn)
    conn.commit()
    flagged = pc.read_fingerprint(conn).ledger
    assert flagged != before
    market_overview.sync_flags(conn)
    conn.commit()
    assert pc.read_fingerprint(conn).ledger == flagged
    monkeypatch.setattr(market_overview, "configured", lambda: [("AAA", "A")])
    market_overview.sync_flags(conn)
    conn.commit()
    assert pc.read_fingerprint(conn).ledger != flagged


def test_a_benchmark_run_counts_as_collecting_while_it_holds_its_lock(conn):
    import snapshot_prices

    assert pc.COLLECTOR_LOCK_NAMESPACE == snapshot_prices.LOCK_NAMESPACE
    assert not pc.read_fingerprint(conn).collecting
    key = (snapshot_prices.LOCK_NAMESPACE, snapshot_prices.LOCK_BENCHMARKS)
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s, %s)", key)
        assert pc.read_fingerprint(conn).collecting
        cur.execute("SELECT pg_advisory_unlock(%s, %s)", key)
    assert not pc.read_fingerprint(conn).collecting


def test_a_price_backfill_and_a_run_are_seen(conn):
    _do(conn, "INSERT INTO price_snapshots(symbol, ts, last_price) VALUES ('AAA', '2026-06-01', 10)")
    before = pc.read_fingerprint(conn)
    _do(conn, "INSERT INTO price_snapshots(symbol, ts, last_price) VALUES ('AAA', '2025-06-01', 9)")
    after = pc.read_fingerprint(conn)
    assert after.prices != before.prices
    assert after.ledger == before.ledger
    _do(conn, "INSERT INTO snapshot_runs(id, ts_start, status) VALUES (1, now(), 'running')")
    assert pc.read_fingerprint(conn).collecting
    _do(conn, "UPDATE snapshot_runs SET status = 'ok'")
    assert not pc.read_fingerprint(conn).collecting


def test_previous_close_and_second_latest_pick_the_right_rows(conn, monkeypatch):
    from dashboard import queries

    monkeypatch.setattr(queries, "TZ_NAME", "Asia/Jerusalem")    # UTC+2 in December
    _do(conn, """INSERT INTO price_snapshots(symbol, ts, last_price) VALUES
        ('AAA','2026-12-01 21:59+00',100),   -- 23:59 local on the 1st: previous day
        ('AAA','2026-12-01 22:01+00',101),   -- 00:01 local on the 2nd: same day
        ('AAA','2026-12-02 15:00+00',102),
        ('AAA','2026-12-02 15:05+00',103),
        ('AAA','2026-12-02 15:03+00',0),     -- a zero is not a price
        ('AAA','2026-12-02 15:10+00',0),
        ('OLD','2026-11-02 15:00+00',50),    -- previous session long before
        ('OLD','2026-12-02 15:00+00',51),
        ('NEW','2026-12-02 15:00+00',7)      -- nothing before it""")
    prev = {r["symbol"]: float(r["last_price"]) for r in queries.prev_close(conn)}
    second = {r["symbol"]: float(r["last_price"]) for r in queries.second_latest_prices(conn)}
    assert prev == {"AAA": 100, "OLD": 50}
    assert second == {"AAA": 102, "OLD": 50}
