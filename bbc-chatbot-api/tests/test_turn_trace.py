"""The turn's trace (26 Dec 2026): where a reply's time went, how many model calls it took, what the KB search saw.

app/pipeline/turn_trace.py keeps it for the turn; the AI ledger and the KB search add their part; the pipeline stores
it on the turn's pipeline_runs row (`steps`, migration 063), and a database without the column gets the row it always
got. Each piece is tested where it lives, with the branch that is taken and the one that is not.
"""

import asyncio
import os
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags  # noqa: E402
from app.ai import ledger  # noqa: E402
from app.db import qdrant  # noqa: E402
from app.db import supabase as db  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402
from app.pipeline import turn_trace  # noqa: E402
from app.pipeline.intent import Intent  # noqa: E402

CONV = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OTHER = "11111111-2222-4333-8444-555555555555"
MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "063_pipeline_runs_steps.sql"


@pytest.fixture
def turn():
    """A turn's trace, ended after the test whatever it did."""
    token = turn_trace.begin(CONV)
    try:
        yield turn_trace.current()
    finally:
        turn_trace.end(token)


@pytest.fixture(autouse=True)
def _no_trace_left_behind():
    yield
    assert turn_trace.current() is None, "a test left a turn's trace in the context"


# ── the trace itself ─────────────────────────────────────────────


class TestOutsideATurn:
    def test_every_call_is_a_no_op_and_nothing_is_kept(self):
        turn_trace.mark("setup", time.perf_counter())
        turn_trace.model_call(1200)
        turn_trace.kb_state("ok")
        turn_trace.kb_searched(0.6, [("e1", 0.9)])
        turn_trace.set_conversation(CONV)
        assert turn_trace.current() is None
        assert turn_trace.snapshot() is None
        assert turn_trace.conversation_id() is None


class TestATurn:
    def test_a_fresh_trace_is_empty_and_already_storable(self, turn):
        assert turn_trace.snapshot() == {"ms": {}, "model": {"calls": 0, "ms": 0}}

    def test_a_step_is_the_time_since_it_began_and_a_repeated_step_adds_up(self, turn):
        turn.add_step("intent", 740.4)
        turn.add_step("intent", 59.6)
        turn.add_step("crm", 1.5)
        assert turn_trace.snapshot()["ms"] == {"intent": 800, "crm": 2}

    def test_mark_measures_from_the_moment_it_is_given(self, turn):
        turn_trace.mark("generate", time.perf_counter() - 2.0)
        turn_trace.mark("validate", time.perf_counter())
        ms = turn_trace.snapshot()["ms"]
        assert 1990 <= ms["generate"] <= 2500
        assert 0 <= ms["validate"] <= 200

    def test_a_clock_that_went_backwards_is_zero_not_a_negative_time(self, turn):
        turn.add_step("setup", -35.0)
        assert turn_trace.snapshot()["ms"] == {"setup": 0}

    def test_step_names_are_bounded_in_length_and_in_number(self, turn):
        turn.add_step("x" * 80, 1)
        for i in range(40):
            turn.add_step(f"step{i}", 1)
        names = list(turn_trace.snapshot()["ms"])
        assert names[0] == "x" * 24
        assert len(names) == 16
        turn.add_step("step0", 5)                      # a name already kept still adds up when the table is full
        assert turn_trace.snapshot()["ms"]["step0"] == 6

    def test_model_calls_are_counted_with_and_without_a_latency(self, turn):
        turn_trace.model_call(2100)
        turn_trace.model_call(None)                    # a call recorded without its time is still a call
        turn_trace.model_call(-5)
        turn_trace.model_call(1900.9)
        assert turn_trace.snapshot()["model"] == {"calls": 4, "ms": 4000}

    def test_the_snapshot_is_a_copy(self, turn):
        turn.add_step("setup", 10)
        turn_trace.kb_searched(0.6, [("e1", 0.7)])
        first = turn_trace.snapshot()
        first["ms"]["setup"] = 999
        first["kb"]["top"][0]["score"] = 0.0
        again = turn_trace.snapshot()
        assert again["ms"] == {"setup": 10} and again["kb"]["top"] == [{"id": "e1", "score": 0.7}]


class TestWhatTheSearchSaw:
    def test_a_state_is_kept_only_if_it_is_one_of_ours(self, turn):
        turn_trace.kb_state("nonsense")
        assert "kb" not in turn_trace.snapshot()
        for state in turn_trace.KB_STATES:
            turn_trace.kb_state(state)
            assert turn_trace.snapshot()["kb"] == {"state": state}

    def test_candidates_are_kept_with_their_scores_also_those_under_the_threshold(self, turn):
        turn_trace.kb_searched(0.6, [("e1", 0.61234567), ("e2", 0.6), ("e3", 0.5999), ("e4", 0.2)])
        assert turn_trace.snapshot()["kb"] == {
            "state": "ok", "threshold": 0.6, "used": 2,
            "top": [{"id": "e1", "score": 0.61234567}, {"id": "e2", "score": 0.6}, {"id": "e3", "score": 0.5999},
                    {"id": "e4", "score": 0.2}],
        }

    def test_a_score_just_under_the_threshold_is_not_rounded_onto_it(self, turn):
        """0.59999 is refused by the search and rounds to 0.6: a rounded trace would say the model was handed an
        entry it never saw (CodeRabbit #343). Whoever reads the trace reaches the search's own decision."""
        turn_trace.kb_searched(0.6, [("e1", 0.59999), ("e2", 0.5999999999), ("e3", 0.6)])
        kb = turn_trace.snapshot()["kb"]
        assert [c["score"] for c in kb["top"]] == [0.59999, 0.5999999999, 0.6]
        assert kb["used"] == 1
        assert [c["id"] for c in kb["top"] if c["score"] >= kb["threshold"]] == ["e3"]

    def test_a_score_that_is_no_json_number_is_left_out(self, turn):
        """NaN in a jsonb column is a refused insert: the turn would lose its whole run row for one candidate."""
        import json

        turn_trace.kb_searched(0.6, [("e1", float("nan")), ("e2", float("inf")), ("e3", 0.7)])
        kb = turn_trace.snapshot()["kb"]
        assert kb["top"] == [{"id": "e3", "score": 0.7}] and kb["used"] == 1
        json.dumps(turn_trace.snapshot(), allow_nan=False)

    def test_a_search_that_found_nothing_is_ok_with_no_candidates_not_a_missing_search(self, turn):
        turn_trace.kb_searched(0.6, [])
        assert turn_trace.snapshot()["kb"] == {"state": "ok", "threshold": 0.6, "used": 0, "top": []}

    def test_the_searchs_own_time_is_kept_when_it_is_given_for_a_search_and_for_a_failure(self, turn):
        turn_trace.kb_searched(0.6, [("e1", 0.7)], took_ms=239.6)
        assert turn_trace.snapshot()["kb"]["ms"] == 240
        turn_trace.kb_state("failed", took_ms=5012.2)
        assert turn_trace.snapshot()["kb"] == {"state": "failed", "ms": 5012}
        turn_trace.kb_state("off", took_ms=-3)                       # a clock that went backwards is zero
        assert turn_trace.snapshot()["kb"] == {"state": "off", "ms": 0}
        turn_trace.kb_state("not_worth")                             # nothing ran: no time to keep
        assert turn_trace.snapshot()["kb"] == {"state": "not_worth"}

    def test_at_most_five_candidates_and_a_score_that_is_not_a_number_is_left_out(self, turn):
        turn_trace.kb_searched(0.6, [("bad", None), ("worse", "high")] + [(f"e{i}", 0.5) for i in range(9)])
        top = turn_trace.snapshot()["kb"]["top"]
        assert [c["id"] for c in top] == ["e0", "e1", "e2", "e3", "e4"]

    def test_an_id_is_kept_as_text_and_cut(self, turn):
        turn_trace.kb_searched(0.6, [(12345, 0.9), ("z" * 200, 0.9)])
        assert [c["id"] for c in turn_trace.snapshot()["kb"]["top"]] == ["12345", "z" * 64]

    def test_a_candidate_says_what_it_is_when_the_index_said_so(self, turn):
        """The index holds FAQ answers and pages of the site that scripts wrote straight into it: no table can be
        asked about their ids, so the trace keeps the title and the source beside the score."""
        turn_trace.kb_searched(0.6, [
            {"id": "e1", "score": 0.81, "title": "FAQ: Business class vs first class", "source": "jivo_faq"},
            {"id": "e2", "score": 0.64, "title": "How Pricing Works", "source": None},
            {"id": "e3", "score": 0.61, "title": "t" * 300, "source": "website_crawl" * 9},
            {"id": "e4", "score": 0.2},
        ])
        top = turn_trace.snapshot()["kb"]["top"]
        assert top[0] == {"id": "e1", "score": 0.81, "title": "FAQ: Business class vs first class",
                          "source": "jivo_faq"}
        assert top[1] == {"id": "e2", "score": 0.64, "title": "How Pricing Works"}       # the database's: no source
        assert len(top[2]["title"]) == 80 and len(top[2]["source"]) == 24
        assert top[3] == {"id": "e4", "score": 0.2}
        assert turn_trace.snapshot()["kb"]["used"] == 3

    def test_a_candidate_that_cannot_be_read_is_left_out(self, turn):
        turn_trace.kb_searched(0.6, [{"id": "e1"}, ("e2",), None, {"id": "e3", "score": "high"}, ("e4", 0.7)])
        assert turn_trace.snapshot()["kb"]["top"] == [{"id": "e4", "score": 0.7}]


class TestTheChatsId:
    def test_only_a_uuid_is_a_chats_id(self):
        for value in ("unknown", "", None, "chat-1", CONV + "x", 42):
            token = turn_trace.begin(value)
            try:
                assert turn_trace.conversation_id() is None
            finally:
                turn_trace.end(token)

    def test_a_first_message_gets_its_id_once_the_chat_exists(self):
        token = turn_trace.begin(None)
        try:
            turn_trace.set_conversation("unknown")
            assert turn_trace.conversation_id() is None
            turn_trace.set_conversation(CONV)
            assert turn_trace.conversation_id() == CONV
            turn_trace.set_conversation(None)          # nothing better to say: the id stays
            assert turn_trace.conversation_id() == CONV
        finally:
            turn_trace.end(token)

    def test_a_turn_inside_a_turn_puts_the_outer_one_back(self, turn):
        inner = turn_trace.begin(OTHER)
        assert turn_trace.conversation_id() == OTHER
        turn_trace.end(inner)
        assert turn_trace.conversation_id() == CONV and turn_trace.current() is turn

    def test_ending_twice_clears_and_does_not_raise(self):
        token = turn_trace.begin(CONV)
        turn_trace.end(token)
        turn_trace.end(token)
        assert turn_trace.current() is None


class TestTasksAndThreadsOfTheTurn:
    """What the pipeline relies on: the KB search runs in a task and then in a worker thread, the ledger is called
    from wherever the model call ran, and all of them write to the turn's one trace."""

    @pytest.mark.asyncio
    async def test_a_task_and_a_thread_started_in_the_turn_write_to_its_trace(self):
        token = turn_trace.begin(CONV)
        try:
            async def in_a_task():
                turn_trace.mark("kb_search", time.perf_counter())
                await asyncio.to_thread(turn_trace.kb_searched, 0.6, [("e1", 0.4)])

            await asyncio.create_task(in_a_task())
            await asyncio.to_thread(turn_trace.model_call, 700)
            row = turn_trace.snapshot()
        finally:
            turn_trace.end(token)
        assert "kb_search" in row["ms"] and row["model"] == {"calls": 1, "ms": 700}
        assert row["kb"]["top"] == [{"id": "e1", "score": 0.4}]

    @pytest.mark.asyncio
    async def test_a_task_started_before_the_turn_does_not_see_it(self):
        seen = []

        async def earlier():
            await asyncio.sleep(0)
            seen.append(turn_trace.current())

        task = asyncio.create_task(earlier())
        token = turn_trace.begin(CONV)
        try:
            await task
        finally:
            turn_trace.end(token)
        assert seen == [None]


# ── the AI ledger ────────────────────────────────────────────────


@pytest.fixture
def clean_ledger():
    flags._reset_for_tests()
    ledger._reset_for_tests()
    yield
    ledger._reset_for_tests()
    flags._reset_for_tests()


def _queued() -> list[dict]:
    return ledger._drain(100)


class TestTheLedgerAndTheTurn:
    def test_a_call_in_a_turn_is_counted_on_it_and_carries_the_chats_id(self, clean_ledger, turn):
        ledger.record_ai_call(task="sales_reply", model="claude-sonnet-4-6", cost=0.01, latency_ms=2100)
        ledger.record_ai_call(task="sales_reply", model="claude-sonnet-4-6", cost=0.01)      # no latency given
        assert turn_trace.snapshot()["model"] == {"calls": 2, "ms": 2100}
        assert [r["conversation_id"] for r in _queued()] == [CONV, CONV]

    def test_an_id_the_caller_names_wins_over_the_turns(self, clean_ledger, turn):
        ledger.record_ai_call(task="summary", model="claude-haiku-4-5-20251001", cost=0.0, conversation_id=OTHER)
        assert [r["conversation_id"] for r in _queued()] == [OTHER]
        assert turn_trace.snapshot()["model"]["calls"] == 1

    def test_a_call_outside_a_turn_is_recorded_as_before(self, clean_ledger):
        ledger.record_ai_call(task="learn_map", model="claude-sonnet-4-6", cost=0.02, latency_ms=900)
        assert [r["conversation_id"] for r in _queued()] == [None]

    def test_a_turn_without_a_chat_id_yet_names_none(self, clean_ledger):
        token = turn_trace.begin(None)
        try:
            ledger.record_ai_call(task="classify", model="claude-haiku-4-5-20251001", cost=0.0, latency_ms=700)
            assert turn_trace.snapshot()["model"] == {"calls": 1, "ms": 700}
        finally:
            turn_trace.end(token)
        assert [r["conversation_id"] for r in _queued()] == [None]

    def test_the_turn_counts_the_call_even_with_the_ledger_switched_off(self, clean_ledger, turn):
        with patch.object(ledger, "flag", lambda name, default=None: False if name == "AI_LEDGER_ENABLED" else default):
            ledger.record_ai_call(task="sales_reply", model="claude-sonnet-4-6", cost=0.01, latency_ms=1500)
        assert turn_trace.snapshot()["model"] == {"calls": 1, "ms": 1500}
        assert _queued() == []


# ── the KB search ────────────────────────────────────────────────


def _qdrant_answer(*points, status=200):
    request = httpx.Request("POST", "https://q.invalid/collections/kb_entries/points/query")
    body = {"result": {"points": [{"id": i, "score": s, "payload": {"title": f"T-{i}", "content": f"C-{i}"}}
                                  for i, s in points]}}
    return httpx.Response(status, json=body, request=request)


@pytest.fixture
def qdrant_state():
    before = dict(qdrant.QDRANT_HEALTH)
    logged = qdrant._QUERY_BODY_LOGGED
    yield qdrant.QDRANT_HEALTH
    qdrant.QDRANT_HEALTH.clear()
    qdrant.QDRANT_HEALTH.update(before)
    qdrant._QUERY_BODY_LOGGED = logged


class TestTheSearchKeepsWhatItSaw:
    def test_the_best_candidates_come_back_whatever_their_score_and_the_cut_is_ours(self, qdrant_state, turn):
        client = MagicMock()
        client.post.return_value = _qdrant_answer(("e1", 0.72), ("e2", 0.6), ("e3", 0.41))
        with patch.object(qdrant, "_get_client", return_value=client):
            found = qdrant._search_sync("do you match prices", tunnel="sales", limit=3)
        sent = client.post.call_args.kwargs["json"]
        assert "score_threshold" not in sent and sent["limit"] == 3 and sent["with_payload"] is True
        assert sent["filter"] == {"must": [{"key": "tunnel", "match": {"value": "sales"}}]}
        # What reaches the reply is what reached it before: the entries at or above the threshold, in order.
        assert [(r["id"], r["score"], r["title"], r["content"]) for r in found] == [
            ("e1", 0.72, "T-e1", "C-e1"), ("e2", 0.6, "T-e2", "C-e2")]
        kb = turn_trace.snapshot()["kb"]
        took = kb.pop("ms")
        assert isinstance(took, int) and 0 <= took < 5000              # the search's own time, in whole ms
        assert kb == {
            "state": "ok", "threshold": qdrant.SCORE_THRESHOLD, "used": 2,
            "top": [{"id": "e1", "score": 0.72, "title": "T-e1"}, {"id": "e2", "score": 0.6, "title": "T-e2"},
                    {"id": "e3", "score": 0.41, "title": "T-e3"}]}

    def test_a_point_a_script_wrote_into_the_index_is_named_by_its_source(self, qdrant_state, turn):
        request = httpx.Request("POST", "https://q.invalid/collections/kb_entries/points/query")
        body = {"result": {"points": [
            {"id": "c1", "score": 0.66, "payload": {"title": "Flights to Amman", "content": "A page of the site.",
                                                    "tunnel": "sales", "source": "website_crawl"}},
            {"id": "f1", "score": 0.52, "payload": {"title": "FAQ: Service fee?", "content": "No.",
                                                    "source": "jivo_faq"}},
            {"id": "x1", "score": 0.3, "payload": None},
        ]}}
        client = MagicMock()
        client.post.return_value = httpx.Response(200, json=body, request=request)
        with patch.object(qdrant, "_get_client", return_value=client):
            found = qdrant._search_sync("amman jordan", tunnel="sales")
        assert [r["id"] for r in found] == ["c1"]
        assert turn_trace.snapshot()["kb"]["top"] == [
            {"id": "c1", "score": 0.66, "title": "Flights to Amman", "source": "website_crawl"},
            {"id": "f1", "score": 0.52, "title": "FAQ: Service fee?", "source": "jivo_faq"},
            {"id": "x1", "score": 0.3}]

    def test_nothing_above_the_threshold_is_an_empty_answer_with_the_near_misses_kept(self, qdrant_state, turn):
        client = MagicMock()
        client.post.return_value = _qdrant_answer(("e7", 0.58), ("e9", 0.33))
        with patch.object(qdrant, "_get_client", return_value=client):
            assert qdrant._search_sync("payment plan?", tunnel="sales") == []
        kb = turn_trace.snapshot()["kb"]
        assert kb["state"] == "ok" and kb["used"] == 0
        assert kb["top"] == [{"id": "e7", "score": 0.58, "title": "T-e7"}, {"id": "e9", "score": 0.33, "title": "T-e9"}]

    def test_the_threshold_is_the_one_production_has_had(self):
        assert qdrant.SCORE_THRESHOLD == 0.60

    def test_a_refused_search_is_failed_not_an_empty_search(self, qdrant_state, turn):
        client = MagicMock()
        client.post.return_value = _qdrant_answer(status=400)
        with patch.object(qdrant, "_get_client", return_value=client):
            assert qdrant._search_sync("do you fly to Rome", tunnel="sales") == []
        kb = turn_trace.snapshot()["kb"]
        assert kb["state"] == "failed" and isinstance(kb["ms"], int) and set(kb) == {"state", "ms"}
        assert qdrant_state["failed"] >= 1

    def test_no_qdrant_at_all_is_off(self, qdrant_state, turn):
        with patch.object(qdrant, "_get_client", return_value=None):
            assert qdrant._search_sync("do you fly to Rome", tunnel="sales") == []
        assert turn_trace.snapshot()["kb"] == {"state": "off"}

    @pytest.mark.asyncio
    async def test_a_button_tap_is_not_searched_and_says_so(self, qdrant_state):
        token = turn_trace.begin(CONV)
        try:
            with patch.object(qdrant, "_search_sync", side_effect=AssertionError("searched")):
                assert await qdrant.search_kb("ok thanks", tunnel="sales") == []
            assert turn_trace.snapshot()["kb"] == {"state": "not_worth"}
        finally:
            turn_trace.end(token)

    @pytest.mark.asyncio
    async def test_a_real_question_is_searched_and_its_trace_is_the_turns(self, qdrant_state):
        client = MagicMock()
        client.post.return_value = _qdrant_answer(("e1", 0.9))
        token = turn_trace.begin(CONV)
        try:
            with patch.object(qdrant, "_get_client", return_value=client):
                found = await qdrant.search_kb("do you match prices from other agencies", tunnel="sales")
            assert [r["id"] for r in found] == ["e1"]
            # written from the worker thread the search ran in
            assert turn_trace.snapshot()["kb"]["top"] == [{"id": "e1", "score": 0.9, "title": "T-e1"}]
        finally:
            turn_trace.end(token)

    def test_outside_a_turn_the_search_answers_the_same_and_keeps_nothing(self, qdrant_state):
        client = MagicMock()
        client.post.return_value = _qdrant_answer(("e1", 0.9), ("e2", 0.1))
        with patch.object(qdrant, "_get_client", return_value=client):
            assert [r["id"] for r in qdrant._search_sync("lounge access?", tunnel="support")] == ["e1"]
        assert turn_trace.snapshot() is None


class TestTheEmbeddedTextHasOneHome:
    def test_an_entry_is_embedded_as_its_title_a_dash_and_its_content(self):
        assert qdrant.embedded_text("Payment Options", "Card or wire.") == "Payment Options — Card or wire."

    def test_the_upsert_sends_that_text(self):
        client = MagicMock()
        client.put.return_value = httpx.Response(200, json={}, request=httpx.Request("PUT", "https://q.invalid/p"))
        with patch.object(qdrant, "_get_client", return_value=client):
            assert qdrant._upsert_sync("e1", "Payment Options", "Card or wire.", "sales", None) is True
        point = client.put.call_args.kwargs["json"]["points"][0]
        assert point["vector"]["text"] == qdrant.embedded_text("Payment Options", "Card or wire.")

    def test_no_other_place_in_the_search_code_builds_that_text_by_hand(self):
        source = Path(qdrant.__file__).read_text(encoding="utf-8")
        assert source.count(' — {') == 1               # the one in embedded_text


# ── the row ──────────────────────────────────────────────────────


class _Refused(Exception):
    """An error shaped like PostgREST's APIError: a code and a message."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


NO_STEPS = _Refused("PGRST204", "Could not find the 'steps' column of 'pipeline_runs' in the schema cache")


class _FakeTable:
    def __init__(self, script):
        self.script = list(script)      # per insert: None (stored) or an exception to raise
        self.rows: list[dict] = []

    def table(self, name):
        assert name == "pipeline_runs"
        return self

    def insert(self, values):
        self._values = dict(values)
        return self

    def execute(self):
        self.rows.append(self._values)
        outcome = self.script.pop(0) if self.script else None
        if outcome is not None:
            raise outcome
        return MagicMock(data=[{"id": f"run-{len(self.rows)}", **self._values}])


@pytest.fixture
def run_rows(monkeypatch):
    """create_pipeline_run on a scripted table; its counters and its memory of the column start clean."""
    monkeypatch.setattr(db, "_pipeline_steps_refused_at", None)
    for key in db.PIPELINE_RUN_HEALTH:
        monkeypatch.setitem(db.PIPELINE_RUN_HEALTH, key, 0)

    async def direct(fn, idempotent=True, *, label="other"):
        assert idempotent is False, "an insert must never be retried by the transport"
        return fn()

    monkeypatch.setattr(db, "_run_sync", direct)

    def use(*script):
        fake = _FakeTable(script)
        monkeypatch.setattr(db, "get_client", lambda: fake)
        return fake

    return use


ROW = {"message_id": "m1", "conversation_id": CONV, "step_name": "orchestrator_v1", "latency_ms": 5400}
STEPS = {"ms": {"setup": 100}, "model": {"calls": 2, "ms": 4200}}


class TestTheRowKeepsTheTrace:
    @pytest.mark.asyncio
    async def test_with_the_column_there_the_row_carries_the_trace(self, run_rows):
        table = run_rows()
        stored = await db.create_pipeline_run({**ROW, "steps": STEPS})
        assert stored["id"] == "run-1" and table.rows == [{**ROW, "steps": STEPS}]
        assert db.pipeline_run_status() == {"written": 1, "failed": 0, "steps_refused": 0, "steps_left_out": 0,
                                            "steps_column": "ok"}

    @pytest.mark.asyncio
    async def test_a_database_without_the_column_gets_the_row_it_always_got(self, run_rows, caplog):
        table = run_rows(NO_STEPS)
        with caplog.at_level("ERROR"):
            stored = await db.create_pipeline_run({**ROW, "steps": STEPS})
        assert stored is not None
        assert table.rows == [{**ROW, "steps": STEPS}, ROW]            # refused whole, then stored without the trace
        status = db.pipeline_run_status()
        assert (status["written"], status["failed"], status["steps_refused"]) == (1, 0, 1)
        assert status["steps_column"] == "missing (migration 063)"
        assert sum("063_pipeline_runs_steps.sql" in r.getMessage() for r in caplog.records) == 1

    @pytest.mark.asyncio
    async def test_while_the_column_is_known_missing_it_is_not_sent_and_nothing_is_logged_again(self, run_rows, caplog):
        table = run_rows(NO_STEPS)
        await db.create_pipeline_run({**ROW, "steps": STEPS})
        caplog.clear()                                  # the first refusal is said (tested above); the rest is silent
        with caplog.at_level("WARNING"):
            await db.create_pipeline_run({**ROW, "message_id": "m2", "steps": STEPS})
            await db.create_pipeline_run({**ROW, "message_id": "m3", "steps": STEPS})
        assert [("steps" in r) for r in table.rows] == [True, False, False, False]
        status = db.pipeline_run_status()
        assert (status["written"], status["steps_refused"], status["steps_left_out"]) == (3, 1, 2)
        assert caplog.records == []

    @pytest.mark.asyncio
    async def test_after_a_minute_the_column_is_tried_again_and_a_migration_applied_meanwhile_heals(
            self, run_rows, monkeypatch):
        table = run_rows(NO_STEPS)
        await db.create_pipeline_run({**ROW, "steps": STEPS})
        monkeypatch.setattr(db, "_pipeline_steps_refused_at", time.time() - db.OPTIONAL_COLUMNS_RETRY_SECONDS - 1)
        await db.create_pipeline_run({**ROW, "message_id": "m2", "steps": STEPS})        # 063 applied in between
        assert table.rows[-1] == {**ROW, "message_id": "m2", "steps": STEPS}
        assert db.pipeline_run_status()["steps_column"] == "ok"

    @pytest.mark.asyncio
    async def test_still_missing_after_a_minute_is_refused_again_counted_and_logged_once_only(
            self, run_rows, monkeypatch, caplog):
        table = run_rows(NO_STEPS, None, NO_STEPS)
        await db.create_pipeline_run({**ROW, "steps": STEPS})
        monkeypatch.setattr(db, "_pipeline_steps_refused_at", time.time() - db.OPTIONAL_COLUMNS_RETRY_SECONDS - 1)
        caplog.clear()
        with caplog.at_level("ERROR"):
            stored = await db.create_pipeline_run({**ROW, "message_id": "m2", "steps": STEPS})
        assert stored is not None and len(table.rows) == 4
        assert db.pipeline_run_status()["steps_refused"] == 2
        assert caplog.records == []                                                     # said once, the first time

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [
        TimeoutError("read timed out"),
        _Refused("PGRST204", "Could not find the 'tunnel' column of 'pipeline_runs' in the schema cache"),
        _Refused("23503", "insert or update violates foreign key constraint (steps)"),
        _Refused(None, "steps"),
    ])
    async def test_any_other_failure_is_one_attempt_counted_and_no_row(self, run_rows, error):
        table = run_rows(error)
        assert await db.create_pipeline_run({**ROW, "steps": STEPS}) is None
        assert len(table.rows) == 1
        status = db.pipeline_run_status()
        assert (status["written"], status["failed"], status["steps_refused"]) == (0, 1, 0)
        assert status["steps_column"] == "ok"

    @pytest.mark.asyncio
    async def test_a_row_without_a_trace_that_fails_is_not_tried_twice(self, run_rows):
        table = run_rows(NO_STEPS)
        assert await db.create_pipeline_run(dict(ROW)) is None
        assert len(table.rows) == 1 and db.pipeline_run_status()["failed"] == 1

    @pytest.mark.asyncio
    async def test_the_second_insert_failing_is_counted_and_gives_no_row(self, run_rows):
        table = run_rows(NO_STEPS, TimeoutError("read timed out"))
        assert await db.create_pipeline_run({**ROW, "steps": STEPS}) is None
        status = db.pipeline_run_status()
        assert len(table.rows) == 2 and (status["written"], status["failed"], status["steps_refused"]) == (0, 1, 1)

    @pytest.mark.asyncio
    async def test_postgres_own_missing_column_code_is_read_the_same(self, run_rows):
        table = run_rows(_Refused("42703", 'column "steps" of relation "pipeline_runs" does not exist'))
        assert await db.create_pipeline_run({**ROW, "steps": STEPS}) is not None
        assert table.rows[-1] == ROW

    @pytest.mark.asyncio
    async def test_the_callers_dict_is_left_as_it_was(self, run_rows):
        run_rows(NO_STEPS)
        payload = {**ROW, "steps": STEPS}
        await db.create_pipeline_run(payload)
        assert payload == {**ROW, "steps": STEPS}


class TestTheMigration:
    def test_063_adds_one_nullable_jsonb_column_and_does_not_queue_behind_a_lock(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        body = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
        assert "ADD COLUMN IF NOT EXISTS steps jsonb;" in body
        assert "NOT NULL" not in body and "DEFAULT" not in body
        assert "SET LOCAL lock_timeout = '5s';" in body and body.count("ALTER TABLE") == 1

    def test_063_says_it_is_not_applied_and_that_the_code_runs_without_it(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        assert "APPLIED: nu" in sql and "runs without it" in sql


# ── the pipeline ─────────────────────────────────────────────────


VISITOR = VisitorInfo(name="Test", email="t@example.org", phone="+12025550143")


async def _a_turn(intent, *, qdrant_on=False, search=None, detect=None):
    """One turn through process_message with the database, the model and the stream faked: the row it would store.
    `detect` replaces the intent step's function (it runs in a worker thread, as the classifier does)."""
    from app.pipeline import orchestrator
    from app.pipeline.generator import GeneratedResponse

    gen = GeneratedResponse(text="Happy to help with that.", model_used="sonnet", cost=0.01)

    async def add_message(**kwargs):
        return {"id": "ai-1", "content": kwargs.get("content")} if kwargs.get("role") == "ai" else {"id": "user-1"}

    create_run = AsyncMock(return_value=None)
    extra = []
    if search is not None:
        extra.append(patch("app.db.qdrant.search_kb", search))
    with (
        patch.object(orchestrator.conversation_service, "get_or_create_conversation", new_callable=AsyncMock,
                     return_value={"id": CONV}),
        patch.object(orchestrator.conversation_service, "add_message", new_callable=AsyncMock,
                     side_effect=add_message),
        patch.object(orchestrator.db, "get_recent_messages", new_callable=AsyncMock, return_value=[]),
        patch.object(orchestrator.lead_service, "get_or_create_lead", new_callable=AsyncMock, return_value={}),
        patch.object(orchestrator.lead_service, "update_lead_from_entities", new_callable=AsyncMock),
        patch.object(orchestrator, "detect_intent", side_effect=detect or (lambda *a, **k: intent)),
        patch.object(orchestrator.db, "get_today_cost", new_callable=AsyncMock, return_value=0.0),
        patch.object(orchestrator.asyncio, "to_thread", new_callable=AsyncMock, return_value=gen),
        patch.object(orchestrator, "validate_response", side_effect=lambda t: t),
        patch.object(orchestrator.db, "get_conversation_mode", new_callable=AsyncMock, return_value="ai"),
        patch.object(orchestrator.db, "create_pipeline_run", create_run),
        patch.object(orchestrator.manager, "push_stream_end", new_callable=AsyncMock),
        patch.object(orchestrator.settings, "qdrant_enabled", qdrant_on),
        patch.object(orchestrator.settings, "qdrant_url", "https://q.invalid" if qdrant_on else ""),
    ):
        for p in extra:
            p.start()
        try:
            response = await orchestrator.process_message(CONV, "hello there", "sales", VISITOR)
        finally:
            for p in extra:
                p.stop()
    return response, create_run


class TestThePipelineStoresTheTrace:
    @pytest.mark.asyncio
    async def test_a_reply_s_row_carries_every_step_and_the_turn_is_over_afterwards(self):
        response, create_run = await _a_turn(Intent.GREETING)
        assert response.type != "template_fallback"
        assert create_run.call_count == 1
        row = create_run.call_args.args[0]
        assert list(row["steps"]["ms"]) == list(turn_trace.STEPS)
        assert all(isinstance(v, int) and v >= 0 for v in row["steps"]["ms"].values())
        assert sum(row["steps"]["ms"].values()) <= row["latency_ms"] + len(turn_trace.STEPS)
        assert row["steps"]["model"] == {"calls": 0, "ms": 0}          # the model is faked: no call was recorded
        assert turn_trace.current() is None

    @pytest.mark.asyncio
    async def test_the_intent_steps_model_call_is_the_turns_though_it_runs_in_another_thread(self, clean_ledger):
        """The classifier runs through run_in_executor, which alone does not carry the turn's context: without the
        copy the call would be nobody's (not counted on the turn, and no chat id on its ai_calls row)."""
        import threading

        main = threading.get_ident()
        ran_in = []

        def classify(*args, **kwargs):
            ran_in.append(threading.get_ident())
            ledger.record_ai_call(task="classify", model="claude-haiku-4-5-20251001", cost=0.0, latency_ms=700)
            return Intent.GREETING

        _, create_run = await _a_turn(Intent.GREETING, detect=classify)
        assert ran_in and ran_in[0] != main
        assert create_run.call_args.args[0]["steps"]["model"] == {"calls": 1, "ms": 700}
        assert [r["conversation_id"] for r in _queued()] == [CONV]

    @pytest.mark.asyncio
    async def test_a_greeting_is_not_searched_and_the_row_says_why(self):
        _, create_run = await _a_turn(Intent.GREETING, qdrant_on=True,
                                      search=AsyncMock(side_effect=AssertionError("searched")))
        assert create_run.call_args.args[0]["steps"]["kb"] == {"state": "skipped_intent"}

    @pytest.mark.asyncio
    async def test_a_question_with_qdrant_switched_off_says_off(self):
        _, create_run = await _a_turn(Intent.GENERAL_QUESTION, qdrant_on=False,
                                      search=AsyncMock(side_effect=AssertionError("searched")))
        assert create_run.call_args.args[0]["steps"]["kb"] == {"state": "off"}

    @pytest.mark.asyncio
    async def test_a_question_that_is_searched_keeps_what_the_search_says_not_off_or_skipped(self):
        async def search(message, tunnel="sales", limit=3):
            turn_trace.kb_searched(0.6, [("e1", 0.44)])
            return []

        _, create_run = await _a_turn(Intent.GENERAL_QUESTION, qdrant_on=True, search=search)
        assert create_run.call_args.args[0]["steps"]["kb"] == {
            "state": "ok", "threshold": 0.6, "used": 0, "top": [{"id": "e1", "score": 0.44}]}

    @pytest.mark.asyncio
    async def test_a_search_that_raises_is_failed_and_the_reply_still_goes_out(self):
        response, create_run = await _a_turn(Intent.GENERAL_QUESTION, qdrant_on=True,
                                             search=AsyncMock(side_effect=RuntimeError("down")))
        assert response.type != "template_fallback"
        assert create_run.call_args.args[0]["steps"]["kb"] == {"state": "failed"}

    @pytest.mark.asyncio
    async def test_a_turn_that_crashes_still_ends_its_trace(self):
        from app.pipeline import orchestrator

        with (
            patch.object(orchestrator, "_pipeline", new_callable=AsyncMock, side_effect=RuntimeError("boom")),
            patch.object(orchestrator.conversation_service, "add_message", new_callable=AsyncMock,
                         return_value={"id": "fb-1"}),
        ):
            response = await orchestrator.process_message(CONV, "hello", "sales", VISITOR)
        assert response.type == "template_fallback"
        assert turn_trace.current() is None

    @pytest.mark.asyncio
    async def test_a_turn_that_crashes_leaves_the_steps_it_finished_in_the_log(self, caplog):
        """No row is written for a turn cut short, so its trace goes to the log: which steps it finished and how
        long each took. The step it died in is the first one missing."""
        from app.pipeline import orchestrator

        async def dies_in_generate(*_a, **_k):
            turn_trace.mark("setup", time.perf_counter() - 0.040)
            turn_trace.mark("intent", time.perf_counter() - 0.300)
            turn_trace.model_call(280)
            turn_trace.kb_state("skipped_intent")
            raise RuntimeError("boom in generate")

        with (
            patch.object(orchestrator, "_pipeline", side_effect=dies_in_generate),
            patch.object(orchestrator.conversation_service, "add_message", new_callable=AsyncMock,
                         return_value={"id": "fb-1"}),
            caplog.at_level("ERROR"),
        ):
            response = await orchestrator.process_message(CONV, "a client's own words", "sales", VISITOR)
        assert response.type == "template_fallback"
        (line,) = [r.getMessage() for r in caplog.records if "trace up to the fatal error" in r.getMessage()]
        assert CONV in line and "'setup': 4" in line and "'intent': 30" in line
        assert "'calls': 1" in line and "'state': 'skipped_intent'" in line
        assert "generate" not in line                     # the step it never finished
        assert "a client's own words" not in line         # nothing the client wrote is in a trace

    @pytest.mark.asyncio
    async def test_a_turn_that_times_out_leaves_them_too(self, caplog):
        from app.pipeline import orchestrator

        async def hangs_in_generate(*_a, **_k):
            turn_trace.mark("setup", time.perf_counter() - 0.050)
            turn_trace.mark("extraction", time.perf_counter() - 0.120)
            await asyncio.sleep(5)

        with (
            patch.object(orchestrator, "_pipeline", side_effect=hangs_in_generate),
            patch.object(orchestrator.settings, "pipeline_timeout", 0.05),
            patch.object(orchestrator.conversation_service, "add_message", new_callable=AsyncMock,
                         return_value={"id": "fb-2"}),
            caplog.at_level("ERROR"),
        ):
            response = await orchestrator.process_message(CONV, "hello", "sales", VISITOR)
        assert response.type == "template_fallback" and turn_trace.current() is None
        (line,) = [r.getMessage() for r in caplog.records if "trace up to the timeout" in r.getMessage()]
        assert "'setup': 5" in line and "'extraction': 12" in line and "generate" not in line

    @pytest.mark.asyncio
    async def test_a_trace_that_cannot_be_logged_never_costs_the_fallback_reply(self, caplog):
        from app.pipeline import orchestrator

        with (
            patch.object(orchestrator, "_pipeline", new_callable=AsyncMock, side_effect=RuntimeError("boom")),
            patch.object(orchestrator.turn_trace, "snapshot", side_effect=ValueError("bad trace")),
            patch.object(orchestrator.conversation_service, "add_message", new_callable=AsyncMock,
                         return_value={"id": "fb-3"}) as stored,
            caplog.at_level("WARNING"),
        ):
            response = await orchestrator.process_message(CONV, "hello", "sales", VISITOR)
        assert response.type == "template_fallback" and stored.await_count == 1
        assert "could not be logged: ValueError" in caplog.text and "bad trace" not in caplog.text

    @pytest.mark.asyncio
    async def test_the_pipeline_called_on_its_own_stores_the_row_without_a_trace(self):
        """Outside process_message there is no turn: the row is the one of before, with no `steps` key at all."""
        from app.pipeline import orchestrator
        from app.pipeline.generator import GeneratedResponse

        gen = GeneratedResponse(text="Hi.", model_used="sonnet", cost=0.01)
        create_run = AsyncMock(return_value=None)

        async def add_message(**kwargs):
            return {"id": "ai-1", "content": kwargs.get("content")} if kwargs.get("role") == "ai" else {"id": "u-1"}

        with (
            patch.object(orchestrator.conversation_service, "get_or_create_conversation", new_callable=AsyncMock,
                         return_value={"id": CONV}),
            patch.object(orchestrator.conversation_service, "add_message", new_callable=AsyncMock,
                         side_effect=add_message),
            patch.object(orchestrator.db, "get_recent_messages", new_callable=AsyncMock, return_value=[]),
            patch.object(orchestrator.lead_service, "get_or_create_lead", new_callable=AsyncMock, return_value={}),
            patch.object(orchestrator.lead_service, "update_lead_from_entities", new_callable=AsyncMock),
            patch.object(orchestrator, "detect_intent", return_value=Intent.GREETING),
            patch.object(orchestrator.db, "get_today_cost", new_callable=AsyncMock, return_value=0.0),
            patch.object(orchestrator.asyncio, "to_thread", new_callable=AsyncMock, return_value=gen),
            patch.object(orchestrator, "validate_response", side_effect=lambda t: t),
            patch.object(orchestrator.db, "get_conversation_mode", new_callable=AsyncMock, return_value="ai"),
            patch.object(orchestrator.db, "create_pipeline_run", create_run),
            patch.object(orchestrator.manager, "push_stream_end", new_callable=AsyncMock),
        ):
            await orchestrator._pipeline(CONV, "hello", "sales", VISITOR, None, _persist_state={"ai_persisted": False})
        assert create_run.call_count == 1 and "steps" not in create_run.call_args.args[0]


class TestHealthShowsIt:
    def test_the_status_names_the_counters_and_the_column(self, monkeypatch):
        monkeypatch.setattr(db, "_pipeline_steps_refused_at", None)
        assert set(db.pipeline_run_status()) == {"written", "failed", "steps_refused", "steps_left_out",
                                                 "steps_column"}
        monkeypatch.setattr(db, "_pipeline_steps_refused_at", time.time())
        assert db.pipeline_run_status()["steps_column"] == "missing (migration 063)"

    def test_health_detail_carries_it_in_both_of_its_answers(self):
        source = (Path(__file__).resolve().parent.parent / "app" / "api" / "health.py").read_text(encoding="utf-8")
        assert source.count('"reply_trace": pipeline_run_status(),') == 2
