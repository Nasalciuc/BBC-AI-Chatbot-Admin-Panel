"""The decider's words kept in their table (app/services/proactive_decisions.py, migration 061; owner, 21 Dec 2026).

Pins: off at merge, nothing is written and nothing of it runs; on, each word of the shadow and of "on" is one row with
the visit's PostHog session when the widget names it, what the rules did beside it, and the model's own numbers; only
fixed words and numbers go in; a session that is no UUID is dropped, never a 422; nothing the visitor gets waits for a
row or changes with one; a row that cannot be written is counted, the missing table apart (rules 2 and 7); and the
branch not taken: with the switch off the route answers exactly as with it on.
"""

import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.api.chat import proactive_offer
from app.services import proactive_decider as decider
from app.services import proactive_decisions as decisions
# The decider's own fixture (the switches, the counters, the background work) and its request and model stand-ins.
from tests.test_proactive_decider import VID, _answer, _model, _offer, _req, _switches, _visit  # noqa: F401

SID = "0193b2c0-7a1e-7c3d-9e5f-0a1b2c3d4e5f"
MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "061_proactive_decisions.sql"


@pytest.fixture(autouse=True)
def _log(monkeypatch, _switches):
    monkeypatch.delenv("PROACTIVE_DECISIONS_LOG", raising=False)
    decisions._reset_for_tests()
    yield
    decisions._reset_for_tests()


def _on(monkeypatch, mode="shadow"):
    monkeypatch.setenv("PROACTIVE_DECISIONS_LOG", "true")
    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    flags._reset_for_tests()


def _kept():
    """Collects the rows instead of writing them."""
    rows: list[dict] = []

    async def write(row):
        rows.append(row)
        decider.DECIDER_HEALTH["logged"] += 1
        return True
    return rows, write


# --- the session ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, kept", [
    (SID, SID), (SID.upper(), SID), (f"  {SID} ", SID),
    ("", None), (None, None), (5, None), ("not-a-session", None), (SID + "0", None), (SID[:-1], None),
    ("0193b2c0-7a1e-7c3d-9e5f-0a1b2c3d4e5g", None), ({"sid": SID}, None),
])
def test_only_a_uuid_is_a_session(raw, kept):
    assert decisions.session_of(raw) == kept


def test_a_session_that_is_no_uuid_is_dropped_from_the_request_never_a_422():
    assert _req("gen3", card="kayak", session=SID).session == SID
    for bad in ("x", 5, {"a": 1}, "<script>", SID + "-more"):
        assert _req("gen3", card="kayak", session=bad).session is None
    # The branch not taken: a widget from before this field sends none.
    assert _req("kayak").session is None


# --- the row -------------------------------------------------------------------------------------------------------

def test_the_row_holds_the_word_the_numbers_and_the_session_and_nothing_the_visitor_typed():
    visit = _visit("gen3", card="kayak")
    word = decider.Decision(action="wait", reason="too_early", by="claude", ms=812, model="sonnet",
                            confidence="close", cell="kayak:c", value_now=0.031, value_wait=0.044, stream_n=7,
                            budget_ms=6000, late=True)
    row = decisions.row_of(VID, SID, "bbc", "shadow", "gen3", visit, word, rules_showed=False)
    assert row["visitor_id"] == VID and row["session_id"] == SID and row["site"] == "bbc"
    assert (row["mode"], row["moment"], row["card"], row["rules_showed"]) == ("shadow", "gen3", "kayak", False)
    assert (row["action"], row["reason"], row["confidence"], row["decided_by"]) == ("wait", "too_early", "close", "claude")
    assert (row["model"], row["ms"], row["budget_ms"], row["late"]) == ("sonnet", 812, 6000, True)
    assert (row["cell"], row["value_now"], row["value_wait"], row["stream_n"]) == ("kayak:c", 0.031, 0.044, 7)
    # The visit's gen 3 scores as the model read them, by second.
    assert row["gen3"] == {str(int(t)): round(float(p), 4) for t, p in visit.scores} and row["gen3"]
    assert (row["source"], row["device"], row["visible_s"]) == (visit.source, visit.device, visit.visible_s)
    # Fixed words and numbers only: no route, no page address, no codes of the visit, no text.
    assert set(row) == {
        "visitor_id", "session_id", "site", "mode", "moment", "card", "rules_showed", "action", "reason",
        "confidence", "claude_action", "decided_by", "fail", "model", "ms", "budget_ms", "late", "cell", "value_now",
        "value_wait", "gen3", "source", "device", "page_type", "visible_s", "age_s", "stream_n"}


def test_the_rows_columns_are_the_tables():
    sql = MIGRATION.read_text(encoding="utf-8")
    row = decisions.row_of(VID, SID, "bbc", "on", "kayak", _visit("kayak"),
                           decider.Decision(action="now", reason="paid_fast", by="claude", ms=1))
    for column in row:
        assert f"    {column} " in sql, column
    assert "APPLIED: da" in sql and sql.count("BEGIN;") == sql.count("COMMIT;") == 1
    assert "ENABLE ROW LEVEL SECURITY" in sql and "REVOKE ALL ON public.proactive_decisions FROM anon, authenticated" in sql


def test_a_word_of_the_rules_is_kept_with_why_no_word_came():
    word = decider.Decision(action=None, reason=None, by="rules", ms=1500, fail="timeout", model="haiku")
    row = decisions.row_of(VID, None, "bct", "on", "kayak", _visit("kayak"), word)
    assert (row["action"], row["decided_by"], row["fail"], row["session_id"], row["site"]) == \
        (None, "rules", "timeout", None, "bct")


@pytest.mark.parametrize("visitor, mode", [(None, "shadow"), ("", "on"), (VID, "off"), (VID, "anything")])
def test_no_row_without_a_visitor_or_in_a_mode_we_do_not_keep(visitor, mode):
    assert decisions.row_of(visitor, SID, "bbc", mode, "kayak", _visit("kayak"),
                            decider.Decision(action="now", reason="paid_fast", by="claude", ms=1)) is None


def test_a_site_we_do_not_know_and_a_session_that_is_none_are_left_empty():
    row = decisions.row_of(VID, "nope", "elsewhere", "on", "kayak", _visit("kayak"),
                           decider.Decision(action="now", reason="paid_fast", by="claude", ms=1))
    assert row["site"] is None and row["session_id"] is None


# --- the write -----------------------------------------------------------------------------------------------------

def _db(error=None):
    calls: list = []

    async def run_sync(fn, *, idempotent, label=None):
        calls.append({"idempotent": idempotent, "label": label})
        if error:
            raise error
    return calls, run_sync


@pytest.mark.asyncio
async def test_a_row_is_inserted_once_never_retried_and_counted():
    calls, run_sync = _db()
    with patch("app.db.supabase._run_sync", run_sync):
        assert await decisions.write({"visitor_id": VID}) is True
    # A retry after a disconnect that fell after the server wrote would double the row.
    assert calls == [{"idempotent": False, "label": "proactive_decisions"}]
    assert decider.DECIDER_HEALTH["logged"] == 1 and decider.DECIDER_HEALTH["log_failed"] == 0


@pytest.mark.asyncio
async def test_the_missing_table_is_a_normal_case_counted_apart_and_said_once(caplog):
    class Missing(Exception):
        code = "PGRST205"

    _, run_sync = _db(Missing("Could not find the table 'public.proactive_decisions' in the schema cache"))
    with patch("app.db.supabase._run_sync", run_sync), caplog.at_level("WARNING"):
        assert await decisions.write({"visitor_id": VID}) is False
        assert await decisions.write({"visitor_id": VID}) is False
    assert decider.DECIDER_HEALTH["log_no_table"] == 2
    assert decider.DECIDER_HEALTH["log_failed"] == 0 and decider.DECIDER_HEALTH["logged"] == 0
    assert sum("migration 061 not applied" in r.message for r in caplog.records) == 1


@pytest.mark.asyncio
async def test_a_failed_write_is_counted_and_logged_never_raised(caplog):
    _, run_sync = _db(RuntimeError("connection reset"))
    with patch("app.db.supabase._run_sync", run_sync), caplog.at_level("WARNING"):
        assert await decisions.write({"visitor_id": VID}) is False
    assert decider.DECIDER_HEALTH["log_failed"] == 1 and decider.DECIDER_HEALTH["log_no_table"] == 0
    assert "a decision was not kept (RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_off_at_merge_nothing_is_started(monkeypatch):
    rows, write = _kept()
    with patch.object(decisions, "write", write):
        assert decisions.log_soon({"visitor_id": VID}) is False
        await decider.drain_for_tests()
    assert rows == []
    monkeypatch.setenv("PROACTIVE_DECISIONS_LOG", "true")
    flags._reset_for_tests()
    with patch.object(decisions, "write", write):
        assert decisions.log_soon(None) is False  # no row: nothing to keep
        assert decisions.log_soon({"visitor_id": VID}) is True
        await decider.drain_for_tests()
    assert rows == [{"visitor_id": VID}]


@pytest.mark.asyncio
async def test_past_the_bound_a_row_is_dropped_and_counted(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECISIONS_LOG", "true")
    flags._reset_for_tests()
    monkeypatch.setattr(decisions, "MAX_PENDING", 2)
    rows, write = _kept()
    with patch.object(decisions, "write", write):
        started = [decisions.log_soon({"visitor_id": f"v{i}"}) for i in range(5)]
        await decider.drain_for_tests()
    assert started == [True, True, False, False, False]
    assert len(rows) == 2 and decider.DECIDER_HEALTH["log_dropped"] == 3


# --- the route -----------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_shadow_keeps_each_word_beside_what_the_rules_did(monkeypatch):
    _on(monkeypatch, "shadow")
    rows, write = _kept()
    with patch("app.ai.llm.call", _model(_answer("wait", "too_early"))), patch.object(decisions, "write", write):
        kayak = await _offer(_req("kayak", session=SID, site="bbc"))
        gen3 = await _offer(_req("gen3", card="kayak", session=SID, site="bbc"))
    assert kayak["show"] is True and gen3["arm"] == decider.DECIDER_SHADOW
    assert [(r["moment"], r["mode"], r["rules_showed"], r["action"], r["reason"], r["decided_by"]) for r in rows] == [
        ("kayak", "shadow", True, "wait", "too_early", "claude"),
        ("gen3", "shadow", False, "wait", "too_early", "claude"),
    ]
    assert all(r["session_id"] == SID and r["site"] == "bbc" and r["visitor_id"] == VID for r in rows)
    assert decider.DECIDER_HEALTH["logged"] == 2


@pytest.mark.asyncio
async def test_on_keeps_the_word_that_decided(monkeypatch):
    _on(monkeypatch, "on")
    rows, write = _kept()
    with patch("app.ai.llm.call", _model(_answer("never", "low_interest"))), patch.object(decisions, "write", write):
        out = await _offer(_req("gen3", card="kayak", session=SID, site="bbc"))
    assert out["arm"] == decider.DECIDER_NEVER
    assert [(r["moment"], r["mode"], r["action"], r["reason"], r["rules_showed"]) for r in rows] == [
        ("gen3", "on", "never", "low_interest", None)]
    assert rows[0]["session_id"] == SID


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "on"])
async def test_the_answer_is_the_same_with_the_table_on_off_or_broken(monkeypatch, mode):
    """The branch not taken, and the one that breaks: what the visitor gets never depends on the row."""
    async def ask():
        with patch("app.ai.llm.call", _model(_answer("now", "paid_fast"))):
            out = await _offer(_req("kayak", session=SID, site="bbc"))
        return {k: v for k, v in out.items() if k not in ("card_id", "decider")}

    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    flags._reset_for_tests()
    off = await ask()
    assert decider.DECIDER_HEALTH["logged"] == 0
    monkeypatch.setenv("PROACTIVE_DECISIONS_LOG", "true")
    flags._reset_for_tests()
    with patch("app.db.supabase._run_sync", AsyncMock(side_effect=RuntimeError("down"))):
        broken = await ask()
    assert broken == off and decider.DECIDER_HEALTH["log_failed"] == 1


@pytest.mark.asyncio
async def test_no_row_while_the_decider_is_off(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECISIONS_LOG", "true")
    flags._reset_for_tests()
    rows, write = _kept()
    with patch("app.ai.llm.call", _model(_answer("now"))), patch.object(decisions, "write", write):
        await _offer(_req("kayak", session=SID))
        await _offer(_req("gen3", card="kayak", session=SID))
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "on"])
async def test_same_page_says_nothing_on_an_ask_that_is_not_the_rows(monkeypatch, mode):
    """`same_page` is the word of the row asked on the card's own page (the quote moment, beside the form). On any
    other ask it changes nothing: a gen3 moment that carries it is weighed and answered as one without it
    (CodeRabbit #340). The widget never sends it there; the request's model accepts it."""
    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    flags._reset_for_tests()

    async def ask(**more):
        call = _model(_answer("wait", "too_early"))
        with patch("app.ai.llm.call", call):
            out = await _offer(_req("gen3", card="kayak", **more))
        return {k: v for k, v in out.items() if k != "decider"}, len(call.seen)

    plain = await ask()
    assert plain[1] == 1 and plain[0]["arm"] != "gen3_off"
    decider._reset_for_tests()
    assert await ask(same_page=True) == plain
    decider._reset_for_tests()
    assert await ask(same_page=True, place="form") == plain


@pytest.mark.asyncio
async def test_the_row_asked_on_the_cards_own_page_is_never_weighed(monkeypatch):
    """The branch taken: that row has arms of its own, and the decider is not asked about it."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    flags._reset_for_tests()
    call = _model(_answer("never", "low_interest"))
    with patch("app.ai.llm.call", call):
        out = await _offer(_req("quote", place="form", same_page=True, refused=["email"]))
    assert call.seen == [] and "decider" not in out
