"""The cabin changed after "Change trip" is counted as the answer it is (CodeRabbit #301, point 5, 30 Nov 2026).

"Change trip" asks "Of course. What would you like to change?". A client with Business on the lead who answered
"Make it First class" had the change on the card, and the funnel counted no answer: the cabin was no field an answer
could fill. It is now, for that question only, when the write landed and the cabin is another than the lead's. A
question about a cabin, the lead's own cabin said again, a write that failed, and a cabin said under any other
question count nothing: answered() counts every question's answers, and a broad fix would swell the funnel.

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

from app.pipeline import after_contact, operator_card  # noqa: E402
from tests.test_after_contact_answers import _CID  # noqa: E402
from tests.test_after_email_chat import _ai_turn  # noqa: E402

BUSINESS = {"origin_code": "LHR", "destination_code": "CGK", "cabin_class": "business"}


@pytest.fixture(autouse=True)
def _counts():
    saved = dict(after_contact.ANSWER_HEALTH)
    after_contact.ANSWER_HEALTH.update({k: 0 for k in saved})
    yield
    after_contact.ANSWER_HEALTH.clear()
    after_contact.ANSWER_HEALTH.update(saved)


def _ago(minutes: float = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _change_asked() -> dict:
    """The dates question asked, "Change trip" tapped, and its question waiting."""
    return {after_contact.ASK_KEY: {"arm": "next", "shown": "next", "next": "flex", "awaits": ["date_flexible"],
                                    "at": _ago(2), "message_id": "m0"},
            after_contact.TAP_KEY: {"kind": "change_trip", "at": _ago(1), "saved": False},
            after_contact.FOLLOWUP_KEY: {"next": "change", "shown": "next",
                                         "awaits": list(after_contact.FOLLOWUP_AWAITS["change"]), "at": _ago(1)}}


def _flex_asked() -> dict:
    return {after_contact.ASK_KEY: {"arm": "next", "shown": "next", "next": "flex", "awaits": ["date_flexible"],
                                    "at": _ago(1)}}


def _answers(record: AsyncMock) -> list[dict]:
    """Every answer recorded on the conversation, the change's (after_contact_followup_answer) first."""
    out = []
    for call in record.await_args_list:
        for key in (after_contact.FOLLOWUP_ANSWER_KEY, after_contact.ANSWER_KEY):
            if key in call.args[1]:
                out.append({"key": key, **call.args[1][key]})
    return out


class TestWhatCountsAsTheChange:
    CHANGE = {"next": "change", "followup": True}

    def test_a_cabin_changed_under_the_change_question(self):
        assert after_contact.answered({"cabin_class": "first"}, self.CHANGE, BUSINESS, "Make it first class") == [
            "cabin_class"]

    def test_a_cabin_where_the_lead_had_none(self):
        assert after_contact.answered({"cabin_class": "first"}, self.CHANGE, {"cabin_class": None},
                                      "First class please") == ["cabin_class"]

    @pytest.mark.parametrize("ask, prior, text", [
        ({"next": "change", "followup": True}, BUSINESS, "Business class"),              # the lead's own, again
        ({"next": "change", "followup": True}, BUSINESS, "Is first class much more expensive?"),  # a question
        ({"next": "change", "followup": True}, None, "Make it first class"),             # the lead not read
        ({"next": "flex"}, BUSINESS, "Make it first class"),                             # another question
        ({"next": "flex_range", "followup": True}, BUSINESS, "Make it first class"),
        (None, BUSINESS, "Make it first class"),                                          # no question waiting
    ])
    def test_control_no_count(self, ask, prior, text):
        cabin = "business" if text == "Business class" else "first"
        assert after_contact.answered({"cabin_class": cabin}, ask, prior, text) == []

    def test_the_other_answers_count_as_before(self):
        # The question's own answers need no lead: the dates kept are counted with no `prior`, as before.
        assert after_contact.answered({"date_flexible": False, "cabin_class": "first"}) == ["date_flexible"]


class TestInAChatWithSkye:
    @pytest.mark.asyncio
    async def test_business_to_first_is_the_changes_answer(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            ents, _ = await _ai_turn("Make it first class", meta=_change_asked(), lead=BUSINESS)
        assert ents["cabin_class"] == "first"
        answers = _answers(record)
        assert [(a["key"], a["got"], a["path"]) for a in answers] == [
            (after_contact.FOLLOWUP_ANSWER_KEY, ["cabin_class"], "ai")]
        assert after_contact.ANSWER_HEALTH["ai"] == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", ["What does First include?", "Is first class much more expensive?"])
    async def test_control_a_question_about_the_cabin(self, text):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            await _ai_turn(text, meta=_change_asked(), lead=BUSINESS)
        assert _answers(record) == []

    @pytest.mark.asyncio
    async def test_control_the_cabin_already_saved(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            await _ai_turn("Business class", meta=_change_asked(), lead=BUSINESS)
        assert _answers(record) == []

    @pytest.mark.asyncio
    async def test_control_the_write_failed(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            await _ai_turn("Make it first class", meta=_change_asked(), lead=BUSINESS, written=False)
        assert _answers(record) == []

    @pytest.mark.asyncio
    async def test_control_another_question_waits(self):
        # "Should we keep May 12 and June 1, or check nearby dates too?" asks no cabin.
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            await _ai_turn("Make it first class", meta=_flex_asked(), lead=BUSINESS)
        assert _answers(record) == []


class TestInAnAgentsChat:
    async def _say(self, message: str, lead: dict):
        update = AsyncMock(return_value=True)
        record = AsyncMock(return_value=True)
        with patch("app.services.lead_service.update_lead_from_entities", new=update), \
                patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(return_value=dict(lead))), \
                patch("app.db.supabase.get_conversation_simple",
                      new=AsyncMock(return_value={"id": _CID, "metadata": _change_asked()})), \
                patch("app.db.supabase.patch_conversation_presence", new=record), \
                patch("app.realtime.manager.manager.push", new=AsyncMock()):
            await operator_card.extract_and_push(_CID, message)
        return update, record

    @pytest.mark.asyncio
    async def test_business_to_first(self):
        update, record = await self._say("Make it first class", {"id": "L1", **BUSINESS})
        assert update.await_args.args[1]["cabin_class"] == "first"
        assert [(a["got"], a["path"]) for a in _answers(record)] == [(["cabin_class"], "agent")]

    @pytest.mark.asyncio
    async def test_control_the_same_cabin(self):
        _, record = await self._say("Business class", {"id": "L1", **BUSINESS})
        assert _answers(record) == []
