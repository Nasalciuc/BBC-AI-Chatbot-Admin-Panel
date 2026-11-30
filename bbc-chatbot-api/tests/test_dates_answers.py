"""The dates question after the contact answered in words, not with a button (30 Nov 2026, the owner: "the client can
also write freely"). "Keep them", "nearby is fine", "only the return", "3 days either side" get the button's result
on the lead the agent reads, in a chat with Skye, one an agent holds and one after the closing; so does the answer to
"Would a day or two either side work?".

Every contact, route and date here is invented."""

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai.prompts import build_conversational_prompt  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402
from app.pipeline import after_contact  # noqa: E402
from app.pipeline.entity_extractor import extract_entities  # noqa: E402
from app.services.lead_service import build_chat_context_line  # noqa: E402
from tests.test_after_contact_answers import _CID, _to_the_agent  # noqa: E402
from tests.test_after_email_chat import _ai_turn  # noqa: E402


@pytest.fixture(autouse=True)
def _counts():
    saved = dict(after_contact.ANSWER_HEALTH)
    after_contact.ANSWER_HEALTH.update({k: 0 for k in saved})
    yield
    after_contact.ANSWER_HEALTH.clear()
    after_contact.ANSWER_HEALTH.update(saved)


def _ago(minutes: float = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _flex_asked(shown="next") -> dict:
    return {after_contact.ASK_KEY: {"arm": "next", "shown": shown, "next": "flex", "awaits": ["date_flexible"],
                                    "dates": {"depart": "2027-05-12", "back": "2027-06-01"}, "at": _ago()}}


def _range_asked() -> dict:
    return {**_flex_asked(),
            after_contact.ANSWER_KEY: {"at": _ago(0.5), "got": ["date_flexible"], "path": "tap"},
            after_contact.FOLLOWUP_KEY: {"next": "flex_range", "shown": "next", "awaits": ["dates_flex"],
                                         "at": _ago(0.5)}}


class TestWhatTheWordsSay:
    @pytest.mark.parametrize("text", [
        "Keep these dates", "keep them", "Keep", "let's stick with those dates", "those dates are fine",
        "the dates are fixed", "no flexibility, sorry", "Mantener las fechas", "Garder ces dates",
    ])
    def test_the_dates_kept(self, text):
        assert after_contact.dates_move(text, "flex") == {"date_flexible": False}

    @pytest.mark.parametrize("text, note", [
        ("Check nearby dates", None),
        ("nearby is fine", None),
        ("I'm flexible", None),
        ("they aren't fixed", None),
        ("Ver fechas cercanas", None),
        ("3 days either side", "3 days either side"),
        ("+/- 2 days", "2 days either side"),
        ("a week later would also work", "a week later"),
        ("2-3 days earlier is ok", "2-3 days earlier"),
        ("only the return", "departure fixed, return can move"),
        ("just the outbound, 2 days", "return fixed, departure 2 days either side"),
        ("the departure is fixed, the return can be flexible", "departure fixed, return can move"),
    ])
    def test_the_dates_move(self, text, note):
        expected = {"date_flexible": True, **({"dates_flex": note} if note else {})}
        assert after_contact.dates_move(text, "flex") == expected

    @pytest.mark.parametrize("text, note", [
        ("Yes", "a day or two either side"),
        ("that works", "a day or two either side"),
        ("either side is fine", "a day or two either side"),
        # One leg said: the leg, and no limit the client did not take (CodeRabbit #301).
        ("only the return", "departure fixed, return can move"),
        ("Yes, only the return", "departure fixed, return a day or two either side"),
        ("3 days would be better", "3 days either side"),
        ("no, more like a week", "a week either side"),
    ])
    def test_the_limit_after_nearby_dates(self, text, note):
        assert after_contact.dates_move(text, "flex_range") == {"date_flexible": True, "dates_flex": note}

    def test_after_nearby_dates_they_may_still_keep_them(self):
        assert after_contact.dates_move("no, keep them fixed", "flex_range") == {"date_flexible": False}

    @pytest.mark.parametrize("text, kind", [
        ("Yes", "flex"),                          # a yes to a choice of two says neither
        ("No", "flex"),                           # so does a no (to the second question: test_dates_read_right)
        ("thanks!", "flex"),
        ("keep me posted", "flex"),
        ("Can you check business class too?", "flex"),
        ("Chicago", "flex"),
        ("", "flex"),
    ])
    def test_control_neither(self, text, kind):
        assert after_contact.dates_move(text, kind) == {}

    def test_both_legs_said_fixed_are_kept(self):
        assert after_contact.dates_move("the departure is fixed and the return is fixed", "flex") == {
            "date_flexible": False}


class TestTheQuestionReadsIt:
    def test_the_answer_to_the_question(self):
        assert after_contact.answer_to_ask("keep them", {"next": "flex"}) == {"date_flexible": False}
        assert after_contact.answer_to_ask("Yes", {"next": "flex_range"}) == {
            "date_flexible": True, "dates_flex": "a day or two either side"}
        # "Change trip": the trip's own reading takes the change, nothing here.
        assert after_contact.answer_to_ask("make it June 3", {"next": "change"}) == {}

    def test_only_a_question_the_client_saw(self):
        text = "keep them"
        e = extract_entities(text)
        assert after_contact.trip_fills(text, e, {}, {"next": "flex", "shown": "next"}) == {"date_flexible": False}
        assert after_contact.trip_fills(text, e, {}, {"next": "flex", "shown": "same"}) == {}

    @pytest.mark.parametrize("text, reads", [
        ("keep them", True), ("only the return", True), ("3 days", True), ("yes", True),
        ("I also need a hotel", False), ("thanks for the help", False),
    ])
    def test_the_question_is_read_for_these_words(self, text, reads):
        assert after_contact.may_answer(text) is reads

    def test_dates_kept_are_an_answer(self):
        assert after_contact.answered({"date_flexible": False}) == ["date_flexible"]
        assert after_contact.answered({"dates_flex": "3 days either side", "date_flexible": True}) == [
            "date_flexible", "dates_flex"]
        # Control: another signal said False is no answer.
        assert after_contact.answered({"destination_open": False}) == []


class TestOnEachPath:
    @pytest.mark.asyncio
    async def test_in_a_chat_with_skye(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            ents, _ = await _ai_turn("keep them", meta=_flex_asked())
        assert ents["date_flexible"] is False
        answer = record.await_args.args[1][after_contact.ANSWER_KEY]
        assert answer["got"] == ["date_flexible"] and answer["path"] == "ai"

    @pytest.mark.asyncio
    async def test_the_limit_in_a_chat_with_skye_is_recorded_apart(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            ents, _ = await _ai_turn("only the return", meta=_range_asked())
        assert (ents["date_flexible"], ents["dates_flex"]) == (True, "departure fixed, return can move")
        assert after_contact.FOLLOWUP_ANSWER_KEY in record.await_args.args[1]

    @pytest.mark.asyncio
    async def test_control_the_old_words_shown(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            ents, _ = await _ai_turn("keep them", meta=_flex_asked(shown="same"))
        assert "date_flexible" not in ents or ents["date_flexible"] is None
        record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_to_an_agent(self):
        written, answer = await _to_the_agent("only the return, 3 days", meta=_flex_asked())
        assert written["date_flexible"] is True and written["dates_flex"] == "departure fixed, return 3 days either side"
        assert answer["path"] == "agent"

    @pytest.mark.asyncio
    async def test_after_the_closing(self):
        update = AsyncMock(return_value=True)
        record = AsyncMock(return_value=True)
        with patch("app.services.lead_service.update_lead_from_entities", new=update), \
                patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(return_value={"id": "L1"})), \
                patch("app.db.supabase.get_conversation_simple",
                      new=AsyncMock(return_value={"id": _CID, "metadata": _flex_asked()})), \
                patch("app.db.supabase.patch_conversation_presence", new=record):
            saved = await after_contact.save_details(_CID, "keep them")
        assert update.await_args.args[1] == {"date_flexible": False}
        assert after_contact.noted(saved) == "Noted: fixed dates. Your consultant will see it with your request."
        assert record.await_args.args[1][after_contact.ANSWER_KEY]["path"] == "post_sale"


class TestWhatTheAgentReads:
    def test_the_note_beside_flexible_dates(self):
        line = build_chat_context_line({"date_flexible": True, "dates_flex": "departure fixed, return can move"})
        assert "Dates=flexible (departure fixed, return can move)" in line
        # Kept after all: fixed, never the older note.
        assert "Dates=fixed" in build_chat_context_line({"date_flexible": False, "dates_flex": "3 days either side"})
        assert "3 days" not in build_chat_context_line({"date_flexible": False, "dates_flex": "3 days either side"})


class TestWhatSkyeIsTold:
    def _dynamic(self, meta):
        _static, dynamic = build_conversational_prompt(
            "sales", VisitorInfo(email="ana@example.com"), lead={"origin_code": "LHR", "destination_code": "CGK",
                                                                 "score": 60, "intent_signals": {}},
            history=[{"role": "user", "content": "keep them"}], entities={"_metadata": meta},
        )
        return dynamic

    def test_while_the_dates_question_waits(self):
        assert "You asked whether to keep their dates or check nearby dates too." in self._dynamic(_flex_asked())
        assert "You asked whether a day or two either side works" in self._dynamic(_range_asked())

    @pytest.mark.parametrize("meta", [{}, _flex_asked(shown="same")])
    def test_control_no_question_seen(self, meta):
        dynamic = self._dynamic(meta)
        assert "keep their dates" not in dynamic and "either side works" not in dynamic


@pytest.mark.parametrize("text", [
    "keep" + " " * 1990 + "x",
    "those" + " " * 900 + "dates" + " " * 900 + "x",
    "2" + " " * 1990 + "x",
    "a day or two " * 150 + "x",
    "only the " * 220 + "x",
    "no " * 660 + "flexible",
    "+/" * 990 + "x",
])
def test_a_long_message_is_read_in_one_pass(text):
    # A message may hold 2000 characters; each pattern here has one way to read a space run (#301).
    import time

    started = time.perf_counter()
    for _ in range(20):
        after_contact.dates_move(text, "flex")
        after_contact.dates_move(text, "flex_range")
        after_contact.may_answer(text)
    assert time.perf_counter() - started < 2.0
