"""The five findings CodeRabbit made on the dates question after the contact (#301, 30 Nov 2026), points 1 to 4: what
the client writes reaches the lead the agent reads with the meaning it has.

1. A no is never read as a yes: "No need to check nearby dates" keeps the dates; "No, not a day or two either side"
   saves no "a day or two"; "No" to "Would a day or two either side work?" turns the limit down and the dates still
   move. One leg said keeps no limit the client did not take.
2. A button's label written says what the tap says: "Keep this date" (one way), and "Keep the outbound, check nearby
   dates for the return" moves the return only.
3. A trip of more legs gets no dates question, the client's own search deciding when the lead holds no type.
4. Dates said fixed take the older limit with them: "a day or two either side", "Keep these dates", "flexible" shows no
   limit the client no longer said.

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

from app.pipeline import after_contact  # noqa: E402
from app.pipeline.after_contact import CLEAR_DATES_FLEX  # noqa: E402
from app.pipeline.entity_extractor import extract_entities  # noqa: E402
from app.services import card_words  # noqa: E402
from tests.test_after_contact_answers import _CID, _to_the_agent  # noqa: E402
from tests.test_after_email_chat import _ai_turn, _lead_write  # noqa: E402
from tests.test_dates_question import OUT, BACK, _conv, _email_tap, _search  # noqa: E402

TURNED_DOWN = {"date_flexible": True, CLEAR_DATES_FLEX: True}


@pytest.fixture(autouse=True)
def _counts():
    saved = dict(after_contact.ANSWER_HEALTH)
    after_contact.ANSWER_HEALTH.update({k: 0 for k in saved})
    yield
    after_contact.ANSWER_HEALTH.clear()
    after_contact.ANSWER_HEALTH.update(saved)


def _ago(minutes: float = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _flex_asked() -> dict:
    return {after_contact.ASK_KEY: {"arm": "next", "shown": "next", "next": "flex", "awaits": ["date_flexible"],
                                    "dates": {"depart": "2027-05-12", "back": "2027-06-01"}, "at": _ago()}}


def _range_asked() -> dict:
    return {**_flex_asked(),
            after_contact.ANSWER_KEY: {"at": _ago(0.5), "got": ["date_flexible"], "path": "tap"},
            after_contact.FOLLOWUP_KEY: {"next": "flex_range", "shown": "next", "awaits": ["dates_flex"],
                                         "at": _ago(0.5)}}


class TestANoIsNoYes:
    @pytest.mark.parametrize("text", [
        "No need to check nearby dates",
        "don't check nearby dates, keep them",
        "not nearby, keep them",
        "no nearby dates",
        "no need for nearby dates",
        "I don't want to look at other dates",
        "nearby dates aren't needed",
        "We're not very flexible",
        "we aren't flexible",
    ])
    def test_nearby_dates_turned_down_are_dates_kept(self, text):
        assert after_contact.dates_move(text, "flex") == {"date_flexible": False}

    @pytest.mark.parametrize("text", [
        # The no that answers the question is a clause of its own: it asks for the nearby dates (rule 5: the
        # messages that do not enter the branch).
        "No, check nearby dates",
        "No. Check nearby dates",
        "I don't mind nearby dates",
        "If it's not too expensive check nearby dates",
    ])
    def test_control_nearby_dates_asked_for(self, text):
        assert after_contact.dates_move(text, "flex") == {"date_flexible": True}

    @pytest.mark.parametrize("text", [
        "No", "Nope", "No, not a day or two either side", "a day or two either side won't work", "No, I'm flexible",
    ])
    def test_the_limit_turned_down_moves_the_dates_with_no_limit(self, text):
        # "No" to "Would a day or two either side work?": the dates still move (the tap said so), with no limit, and
        # none kept from before.
        assert after_contact.dates_move(text, "flex_range") == TURNED_DOWN

    @pytest.mark.parametrize("text, note", [
        ("No, a week either side", "a week either side"),
        ("Only the return", "departure fixed, return can move"),
        ("No, only the return", "departure fixed, return can move"),
        ("Yes, only the return", "departure fixed, return a day or two either side"),
        ("That would work", "a day or two either side"),
    ])
    def test_control_a_limit_said_or_taken(self, text, note):
        assert after_contact.dates_move(text, "flex_range") == {"date_flexible": True, "dates_flex": note}

    @pytest.mark.parametrize("text", ["Not sure", "No", "thanks"])
    def test_control_the_first_question_takes_no_bare_no(self, text):
        # A no to a choice of two says neither; "Not sure" says nothing to either question.
        assert after_contact.dates_move(text, "flex") == {}
        if text != "No":
            assert after_contact.dates_move(text, "flex_range") == {}

    def test_after_nearby_dates_they_may_still_keep_them(self):
        assert after_contact.dates_move("No need for nearby dates after all", "flex_range") == {
            "date_flexible": False}

    def test_a_no_reads_the_question_in_an_agents_chat(self):
        # The answer read where an agent holds the chat, or after the closing: "No" reads the question first.
        assert after_contact.may_answer("No") and after_contact.may_answer("Nope")


class TestTheExtractorReadsNoYesEither:
    @pytest.mark.parametrize("text", [
        "I'm not flexible", "we're not very flexible", "We aren't flexible", "the dates are not flexible",
        "not flexible on the dates",
    ])
    def test_not_flexible_is_fixed(self, text):
        assert extract_entities(text).date_flexible is False

    @pytest.mark.parametrize("text, flexible", [
        ("we're flexible", True), ("dates are flexible", True), ("flexible dates please", True),
        # The destination left open says nothing of the dates.
        ("I'm not flexible on the destination", None),
    ])
    def test_control(self, text, flexible):
        assert extract_entities(text).date_flexible is flexible


class TestTheButtonsWordsWritten:
    @pytest.mark.parametrize("text", [
        "Keep this date", "Keep these dates", "Mantener la fecha", "Mantener las fechas", "Garder cette date",
        "Garder ces dates", "Don't change the dates",
    ])
    def test_keep_written_is_the_tap(self, text):
        # The tap writes {"date_flexible": False} (card_buttons._dates_choice): so do the words.
        assert after_contact.dates_move(text, "flex") == {"date_flexible": False}

    @pytest.mark.parametrize("text", ["Check nearby dates", "Ver fechas cercanas", "Dates proches"])
    def test_nearby_written_is_the_tap(self, text):
        assert after_contact.dates_move(text, "flex") == {"date_flexible": True}

    @pytest.mark.parametrize("text, note", [
        ("Keep the outbound, check nearby dates for the return", "departure fixed, return can move"),
        ("Keep the return, check nearby dates for the outbound", "return fixed, departure can move"),
        ("keep the departure, flexible on the way back", "departure fixed, return can move"),
    ])
    def test_one_leg_kept_and_the_other_moving(self, text, note):
        assert after_contact.dates_move(text, "flex") == {"date_flexible": True, "dates_flex": note}

    @pytest.mark.parametrize("text", ["Change trip", "keep this in mind: an aisle seat", "keep it in mind"])
    def test_control_nothing_said_of_the_dates(self, text):
        # "Change trip" writes nothing on a tap either; "keep this in mind" keeps no dates.
        assert after_contact.dates_move(text, "flex") == {}


class TestOnEachPath:
    @pytest.mark.asyncio
    async def test_a_chat_with_skye_keeps_the_dates(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            ents, _ = await _ai_turn("No need to check nearby dates", meta=_flex_asked())
        assert ents["date_flexible"] is False
        assert record.await_args.args[1][after_contact.ANSWER_KEY]["got"] == ["date_flexible"]

    @pytest.mark.asyncio
    async def test_a_limit_turned_down_in_a_chat_with_skye(self):
        # The extractor reads "a day or two" as flexible dates; the answer's reading wins, and no limit is written.
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            ents, _ = await _ai_turn("No, not a day or two either side", meta=_range_asked())
        assert ents["date_flexible"] is True and ents[CLEAR_DATES_FLEX] is True
        assert not ents.get("dates_flex")
        assert after_contact.FOLLOWUP_ANSWER_KEY in record.await_args.args[1]

    @pytest.mark.asyncio
    async def test_to_an_agent(self):
        written, answer = await _to_the_agent("No need to check nearby dates", meta=_flex_asked())
        assert written["date_flexible"] is False and answer["path"] == "agent"

    @pytest.mark.asyncio
    async def test_after_the_closing(self):
        update = AsyncMock(return_value=True)
        with patch("app.services.lead_service.update_lead_from_entities", new=update), \
                patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(return_value={"id": "L1"})), \
                patch("app.db.supabase.get_conversation_simple",
                      new=AsyncMock(return_value={"id": _CID, "metadata": _range_asked()})), \
                patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)):
            saved = await after_contact.save_details(_CID, "No")
        assert update.await_args.args[1] == TURNED_DOWN
        assert after_contact.noted(saved) == "Noted: flexible dates. Your consultant will see it with your request."


async def _steps(*writes: dict) -> list[dict]:
    """update_lead_from_entities, one write after another on the same lead: the lead after each."""
    lead: dict = {"intent_signals": {}, "notes": ""}
    after: list[dict] = []
    for entities in writes:
        payload = await _lead_write(lead, entities)
        lead = {**lead, **payload}
        after.append(lead)
    return after


class TestTheLeadKeepsNoOldLimit:
    @pytest.mark.asyncio
    async def test_a_limit_then_fixed_then_flexible(self):
        limit, fixed, flexible = await _steps(
            {"date_flexible": True, "dates_flex": "a day or two either side"},
            {"date_flexible": False},
            {"date_flexible": True},
        )
        # What the card reads (intent_signals: Flexible · a day or two either side, Fixed, Flexible) and the line.
        assert limit["intent_signals"]["dates_flex"] == "a day or two either side"
        assert "Dates=flexible (a day or two either side)" in limit["notes"]
        assert fixed["intent_signals"]["date_flexible"] is False and "dates_flex" not in fixed["intent_signals"]
        assert "Dates=fixed" in fixed["notes"]
        assert flexible["intent_signals"]["date_flexible"] is True and "dates_flex" not in flexible["intent_signals"]
        assert "Dates=flexible" in flexible["notes"] and "a day or two" not in flexible["notes"]

    @pytest.mark.asyncio
    async def test_the_limit_turned_down_goes(self):
        _, turned_down = await _steps({"date_flexible": True, "dates_flex": "3 days either side"}, TURNED_DOWN)
        assert "dates_flex" not in turned_down["intent_signals"] and "3 days" not in turned_down["notes"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("again", [
        {"date_flexible": True},                                           # the same preference said again
        {"date_flexible": True, "dates_flex": "3 days either side"},       # the same message read twice
        {"origin": "ORD"},                                                 # nothing said of the dates
    ])
    async def test_control_a_limit_still_said_stays(self, again):
        _, after = await _steps({"date_flexible": True, "dates_flex": "3 days either side"}, again)
        assert after["intent_signals"]["dates_flex"] == "3 days either side"


class TestATripOfMoreLegs:
    def test_the_clients_multi_city_search_gets_no_dates_question(self):
        assert card_words.trip_dates(_search(trip_type="multi_city"), {}) is None

    def test_control_the_leads_own_type_comes_first(self):
        # The client confirmed a round trip on the lead: the search's type is no longer theirs.
        lead = {"trip_type": "round_trip"}
        assert card_words.trip_dates(_search(trip_type="multi_city"), lead) == card_words.TripDates(
            "London", "Jakarta", OUT, BACK)

    @pytest.mark.asyncio
    async def test_after_the_email_the_route_and_no_dates_question(self, monkeypatch):
        card = _conv({"proactive_trigger": "kayak",
                      "proactive_trip": _search(trip_type="multi_city").model_dump(mode="json")})
        out, _, record = await _email_tap(monkeypatch, 100, card, {"id": "L1", "intent_signals": {}})
        assert out.buttons is None and "Should we keep" not in out.message
        assert record.await_args.args[1][after_contact.ASK_KEY]["next"] == "extras"
