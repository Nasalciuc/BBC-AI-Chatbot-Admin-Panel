"""The three buttons under the dates question after the contact (30 Nov 2026, the owner): "Keep these dates", "Check
nearby dates", "Change trip". Each tap has a result: the client's words saved first, the choice put on the lead the
agent reads and said back only once it is kept, and the one question after it.

Every contact, route and date here is invented."""

import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags  # noqa: E402
from app.models.chat import ChatRequest  # noqa: E402
from app.pipeline import after_contact, card_buttons  # noqa: E402
from tests.test_card_buttons import _buttons_patches, _conv, _req  # noqa: E402

MAY12 = date(date.today().year + 1, 5, 12)
JUNE1 = date(date.today().year + 1, 6, 1)


@pytest.fixture(autouse=True)
def _clean():
    flags._reset_for_tests()
    saved = dict(card_buttons.CARD_BUTTONS_HEALTH)
    answers = dict(after_contact.ANSWER_HEALTH)
    card_buttons.CARD_BUTTONS_HEALTH.update({k: 0 for k in saved})
    after_contact.ANSWER_HEALTH.update({k: 0 for k in answers})
    yield
    card_buttons.CARD_BUTTONS_HEALTH.clear()
    card_buttons.CARD_BUTTONS_HEALTH.update(saved)
    after_contact.ANSWER_HEALTH.clear()
    after_contact.ANSWER_HEALTH.update(answers)
    flags._reset_for_tests()


def _ago(minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _asked(minutes=1.0, **over) -> dict:
    ask = {"arm": "next", "shown": "next", "next": "flex", "awaits": ["date_flexible"], "place": None, "code": None,
           "dates": {"depart": MAY12.isoformat(), "back": JUNE1.isoformat()}, "at": _ago(minutes), "message_id": "m0"}
    ask.update(over)
    return ask


async def _press(kind, label, meta=None, saves=True, recorded=True, user_saved=True):
    conv = _conv({after_contact.ASK_KEY: _asked(), **(meta or {})})
    saved, ps = _buttons_patches(conv, saves=saves)
    if not user_saved:
        ps[2] = patch("app.services.conversation_service.add_message", new=AsyncMock(return_value=None))
    record = AsyncMock(return_value=recorded)
    ps.append(patch("app.db.supabase.patch_conversation_presence", new=record))
    started = [p.start() for p in ps]
    try:
        out = await card_buttons.answer(_req(kind, label), label, {})
    finally:
        for p in ps:
            p.stop()
    return out, saved, started[3], record


class TestTheButtonsReachTheServer:
    @pytest.mark.parametrize("kind", ["keep_dates", "near_dates", "change_trip"])
    def test_each_kind_is_kept(self, kind):
        assert ChatRequest(message="x", button=kind).button == kind

    def test_control_an_unknown_kind_is_answered_as_typed(self):
        assert ChatRequest(message="x", button="keep_everything").button is None

    def test_every_server_button_is_one_the_request_keeps(self):
        assert all(ChatRequest(message="x", button=b).button == b for b in card_buttons.BUTTONS)


class TestKeepTheseDates:
    @pytest.mark.asyncio
    async def test_the_dates_are_fixed_and_said_back(self):
        out, saved, write, record = await _press("keep_dates", "Keep these dates")
        assert [r["role"] for r in saved.rows] == ["user", "ai"]                  # the client's words first
        assert saved.rows[0]["content"] == "Keep these dates"
        write.assert_awaited_once()
        assert write.await_args.args[1] == {"date_flexible": False}
        assert out.message == f"I'll keep May {MAY12.day} and June {JUNE1.day} fixed for the quote."
        assert out.buttons is None
        patch_ = record.await_args.args[1]
        assert patch_[after_contact.TAP_KEY]["kind"] == "keep_dates" and patch_[after_contact.TAP_KEY]["saved"]
        # The tap's own message, for the funnel to tell taps from words typed.
        assert patch_[after_contact.TAP_KEY]["user_message_id"] == saved.rows[0]["id"]
        assert (patch_[after_contact.ANSWER_KEY]["got"], patch_[after_contact.ANSWER_KEY]["path"]) == (
            ["date_flexible"], "tap")
        assert after_contact.FOLLOWUP_KEY not in patch_
        assert card_buttons.CARD_BUTTONS_HEALTH["keep_dates"] == 1 and after_contact.ANSWER_HEALTH["tap"] == 1

    @pytest.mark.asyncio
    async def test_in_spanish(self):
        out, _, _, _ = await _press("keep_dates", "Mantener las fechas", meta={"client_lang": "es"})
        assert out.message == "Mantendré el 12 de mayo y el 1 de junio fijos para la cotización."

    @pytest.mark.asyncio
    async def test_a_lead_that_does_not_take_it_says_nothing_kept(self, caplog):
        with caplog.at_level(logging.ERROR):
            out, saved, _, record = await _press("keep_dates", "Keep these dates", saves=False)
        assert out.message == "Thanks. Your agent will see your answer in this chat."
        assert saved.rows[0]["content"] == "Keep these dates"
        patch_ = record.await_args.args[1]
        assert patch_[after_contact.TAP_KEY]["saved"] is False and after_contact.ANSWER_KEY not in patch_
        assert card_buttons.CARD_BUTTONS_HEALTH["dates_not_kept"] == 1
        assert "is not on the lead" in caplog.text


class TestCheckNearbyDates:
    @pytest.mark.asyncio
    async def test_the_dates_may_move_and_one_limit_is_asked(self):
        out, _, write, record = await _press("near_dates", "Check nearby dates")
        assert write.await_args.args[1] == {"date_flexible": True}
        assert out.message == "Would a day or two either side work?"
        follow = record.await_args.args[1][after_contact.FOLLOWUP_KEY]
        assert (follow["next"], follow["shown"], follow["awaits"]) == ("flex_range", "next", ["dates_flex"])
        assert record.await_args.args[1][after_contact.ANSWER_KEY]["path"] == "tap"


class TestChangeTrip:
    @pytest.mark.asyncio
    async def test_the_change_is_asked_and_nothing_written(self):
        out, _, write, record = await _press("change_trip", "Change trip")
        write.assert_not_awaited()
        assert out.message == "Of course. What would you like to change?"
        patch_ = record.await_args.args[1]
        assert patch_[after_contact.FOLLOWUP_KEY]["next"] == "change"
        assert after_contact.ANSWER_KEY not in patch_ and patch_[after_contact.TAP_KEY]["saved"] is False


class TestControlsTheModelAnswers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("meta", [
        {after_contact.ASK_KEY: _asked(minutes=45)},                                   # no longer waiting
        {after_contact.ASK_KEY: _asked(shown="same")},                                 # the old words were shown
        {after_contact.ASK_KEY: _asked(next="region")},                                # another question
        {after_contact.ANSWER_KEY: {"at": _ago(0.5), "got": ["date_flexible"], "path": "ai"}},  # answered already
    ])
    async def test_a_tap_with_no_dates_question_waiting(self, meta):
        out, saved, write, record = await _press("keep_dates", "Keep these dates", meta=meta)
        assert out is None and saved.rows == []
        write.assert_not_awaited()
        record.assert_not_awaited()
        assert card_buttons.CARD_BUTTONS_HEALTH["dates_unasked"] == 1

    @pytest.mark.asyncio
    async def test_the_tap_not_saved_goes_to_the_model(self):
        out, _, write, _ = await _press("keep_dates", "Keep these dates", user_saved=False)
        assert out is None
        write.assert_not_awaited()


class TestTheQuestionAfterTheTap:
    def test_the_question_a_tap_opened_comes_first(self):
        meta = {after_contact.ASK_KEY: _asked(),
                after_contact.ANSWER_KEY: {"at": _ago(0.5), "got": ["date_flexible"], "path": "tap"},
                after_contact.FOLLOWUP_KEY: {"next": "flex_range", "shown": "next", "at": _ago(0.5)}}
        ask = after_contact.ask_open(meta)
        assert (ask["next"], ask["followup"]) == ("flex_range", True)

    def test_once_answered_the_first_question_is_back_if_it_still_waits(self):
        meta = {after_contact.ASK_KEY: _asked(),
                after_contact.FOLLOWUP_KEY: {"next": "change", "shown": "next", "at": _ago(0.5)},
                after_contact.FOLLOWUP_ANSWER_KEY: {"at": _ago(0.2), "got": ["departure_date"], "path": "ai"}}
        ask = after_contact.ask_open(meta)
        assert ask["next"] == "flex" and "followup" not in ask

    def test_control_both_too_old(self):
        meta = {after_contact.ASK_KEY: _asked(minutes=50),
                after_contact.FOLLOWUP_KEY: {"next": "change", "shown": "next", "at": _ago(40)}}
        assert after_contact.ask_open(meta) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ask, key", [
        ({"next": "flex_range", "followup": True}, after_contact.FOLLOWUP_ANSWER_KEY),
        ({"next": "flex"}, after_contact.ANSWER_KEY),
        (None, after_contact.ANSWER_KEY),
    ])
    async def test_its_answer_is_recorded_apart(self, ask, key):
        record = AsyncMock(return_value=True)
        with patch("app.db.supabase.patch_conversation_presence", new=record):
            assert await after_contact.record_answer("c1", ["dates_flex"], "ai", ask)
        assert list(record.await_args.args[1]) == [key]
