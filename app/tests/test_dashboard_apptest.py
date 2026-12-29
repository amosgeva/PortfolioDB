"""The dashboard script, run end to end by Streamlit's own test harness.

Nothing else executes streamlit_app.py or modern2_native.py: the payload and
query modules are tested, but not the page that calls st.* on top of them. A
Streamlit upgrade that removed or changed an API the page uses (st.iframe,
st.query_params, the cache decorators, the forms on Manage) would pass the
whole suite and show a red traceback on :8501.

Every view reads Postgres, so this needs the real database and follows the
same gate as the other SQL modules: skip without one, fail when
PORTFOLIODB_TESTS_REQUIRE_DB is set. Read-only: the one button pressed is
Refresh, in a locked session, which writes nothing and starts no news fetch.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from dashboard import payload_cache
from db import connect_for_tests

SCRIPT = Path(__file__).resolve().parent.parent / "streamlit_app.py"
VIEWS = ("portfolio", "manage", "health", "advisor")


@pytest.fixture(scope="module", autouse=True)
def live_db():
    connect_for_tests(skip=pytest.skip, fail=pytest.fail).close()


@pytest.fixture(autouse=True)
def restore_environ():
    # The script loads every key in the repo-root .env into os.environ (API
    # keys, the collector window). Put the process back so later tests see
    # the environment the suite pinned, not the operator's.
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def require_ro_role() -> None:
    """Data Health reads through the MCP's SELECT-only role (app/mcp/deps.py
    refuses to run without it), so on a fresh database the page correctly
    says "Could not build the data-quality report". Say why here instead of
    failing on that message: skip without the role, fail when a database is
    required (CI creates the role before this job's tests)."""
    if (os.getenv("PORTFOLIODB_MCP_RO_USER") or "").strip():
        return
    msg = ("Data Health needs the read-only MCP role: run app/create_ro_role.py --generate "
           "and export PORTFOLIODB_MCP_RO_USER / PORTFOLIODB_MCP_RO_PASSWORD")
    required = (os.getenv("PORTFOLIODB_TESTS_REQUIRE_DB") or "").strip().lower() in ("1", "true", "yes")
    (pytest.fail if required else pytest.skip)(msg)


def _run(view: str) -> AppTest:
    at = AppTest.from_file(str(SCRIPT), default_timeout=120)
    at.query_params["view"] = view
    return at.run()


@pytest.mark.parametrize("view", VIEWS)
def test_view_renders_without_an_error(view):
    if view == "health":
        require_ro_role()
    at = _run(view)
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]


def test_portfolio_view_embeds_the_live_payload():
    at = _run("portfolio")
    # st.iframe has no typed accessor in AppTest; it is reachable by type.
    # One frame, not two: the first-paint skeleton must have been replaced.
    frames = at.get("iframe")
    assert len(frames) == 1
    html = frames[0].proto.srcdoc
    for placeholder in ("__DATA_JSON__", "__APP_JS__", "__CSS__"):
        assert placeholder not in html
    assert '"initialView": "portfolio"' in html
    assert '"stocks":' in html


def _frames(at: AppTest) -> list[str]:
    assert not at.exception, [e.value for e in at.exception]
    return [f.proto.srcdoc for f in at.get("iframe")]


def _message(feed: str) -> dict:
    return json.loads(feed.split('id="pdb-feed">')[1].split("</script>")[0])


def test_refresh_answers_beside_the_frame_and_leaves_it_alone():
    # Streamlit keeps an iframe whose HTML is identical: that is what keeps the
    # reader's place. The answer to a click goes to the hidden feed frame.
    at = _run("portfolio")
    (frame,) = _frames(at)
    at.button(key="bg_refresh").click().run()
    kept, feed = _frames(at)
    assert kept == frame
    first = _message(feed)
    assert first["checkedAt"]
    assert first["payload"] is None    # nothing changed: only the confirmation
    at.run()                           # any other rerun repeats the same message
    assert _frames(at) == [frame, feed]
    at.button(key="bg_refresh").click().run()
    assert _message(_frames(at)[1])["checkedAt"] != first["checkedAt"]


def test_a_newer_payload_goes_to_the_open_frame(monkeypatch):
    at = _run("portfolio")
    (frame,) = _frames(at)
    real = payload_cache.PayloadCache.read

    def newer(self):
        found = real(self)
        news = [{"sym": "X", "title": "</script><b>new</b>"}]
        return payload_cache.Read({**found.payload, "news": news}, found.version + 1)

    monkeypatch.setattr(payload_cache.PayloadCache, "read", newer)
    at.run()
    kept, feed = _frames(at)
    assert kept == frame
    assert "</script><b>" not in feed
    message = _message(feed)
    assert message["payload"]["news"][0]["title"] == "</script><b>new</b>"
    assert message["checkedAt"] is None


def test_a_failed_live_update_keeps_the_page_and_a_failed_click_reports(monkeypatch):
    at = _run("portfolio")
    frames = _frames(at)

    def down(self):
        raise RuntimeError("database is away")

    monkeypatch.setattr(payload_cache.PayloadCache, "read", down)
    at.session_state["_live_rerun"] = True
    at.run()
    assert _frames(at) == frames
    assert not at.error
    at.button(key="bg_refresh").click().run()
    assert any("database is away" in e.value for e in at.error)
    monkeypatch.undo()
    at.run()
    assert not at.error
    assert '"stocks":' in _frames(at)[0]
