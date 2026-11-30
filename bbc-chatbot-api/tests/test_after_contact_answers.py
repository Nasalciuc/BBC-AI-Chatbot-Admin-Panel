"""The answers after the contact reach the lead (29 Nov 2026, the after-contact audit).

The answer to the question after the contact goes where it was asked (after_contact.answer_to_ask): "Chicago" to
"What city will you be flying from?", "No, Dublin" to a page about Barcelona. A side of the trip said on its own
fills the side the lead has none of (after_contact.trip_fills), in a chat with Skye, one an agent holds and one
after the closing. And the four conversations the audit named, written again with invented details:

- "SEA to FLL", two codes in one line, told to an agent (20 Nov: the route stayed empty);
- the destination corrected against the landing page (Dublin, not Barcelona);
- the route given as the agent joins (the agent wrote a second after the client);
- a whole itinerary with the way back from another city (24 Nov: the dates kept, the route and the way back not).

Every contact, route and date here is invented."""

import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline import after_contact, operator_card
from app.pipeline.entity_extractor import extract_entities
from tests.test_after_email_chat import _ai_turn

_CID = "33333333-4444-5555-6666-777777777777"


@pytest.fixture(autouse=True)
def _counts():
    # From zero for each test: other suites' messages to an agent count questions they could not read too.
    saved = dict(after_contact.ANSWER_HEALTH)
    after_contact.ANSWER_HEALTH.update({k: 0 for k in saved})
    yield
    after_contact.ANSWER_HEALTH.clear()
    after_contact.ANSWER_HEALTH.update(saved)


def _asked(kind: str, *, minutes_ago: int = 1, **more) -> dict:
    at = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    from app.services.card_words import NEXT_AWAITS

    return {after_contact.ASK_KEY: {"arm": "next", "shown": "next", "next": kind,
                                    "awaits": list(NEXT_AWAITS[kind]), "at": at, **more}}


class TestTheAnswerGoesWhereItWasAsked:
    @pytest.mark.parametrize("text, ask, known, fills", [
        ("Chicago", {"next": "origin"}, {"destination_code": "LHR"}, {"origin": "ORD"}),
        ("Yes", {"next": "confirm", "code": "LHR"}, {}, {"destination": "LHR"}),
        # "from Chicago" says its own side (trip_fills reads it: below); the yes makes the page's city the trip's.
        ("Yes, from Chicago", {"next": "confirm", "code": "LHR"}, {}, {"destination": "LHR"}),
        ("Chicago", {"next": "confirm", "code": "LHR"}, {}, {"destination": "LHR", "origin": "ORD"}),
        ("No, Dublin", {"next": "confirm", "code": "BCN"}, {}, {"destination": "DUB"}),
        ("Dublin, not Barcelona", {"next": "confirm", "code": "BCN"}, {}, {"destination": "DUB"}),
        ("Rome", {"next": "confirm_only", "code": "CDG"}, {"origin_code": "ORD"}, {"destination": "FCO"}),
        ("Paris", {"next": "confirm_only", "code": "CDG"}, {"origin_code": "ORD"}, {"destination": "CDG"}),
        ("Chicago, Rome", {"next": "region", "place": "Europe"}, {}, {"origin": "ORD", "destination": "FCO"}),
        ("Rome", {"next": "region", "place": "Europe"}, {}, {"destination": "FCO"}),
        ("Chicago", {"next": "region", "place": "Europe"}, {}, {"origin": "ORD"}),
        # The Middle East is Western Asia: Dubai answers "where in Asia?" as the place (CodeRabbit #301).
        ("Dubai", {"next": "region", "place": "Asia"}, {}, {"destination": "DXB"}),
        ("Dubai", {"next": "region", "place": "Middle East"}, {}, {"destination": "DXB"}),
        ("Chicago, Doha", {"next": "region", "place": "Asia"}, {}, {"origin": "ORD", "destination": "DOH"}),
        ("Tokyo", {"next": "region_city", "place": "Japan"}, {"origin_code": "ORD"}, {"destination": "NRT"}),
        ("Chicago, Rome", {"next": "route"}, {}, {"origin": "ORD", "destination": "FCO"}),
        ("Rome", {"next": "destination"}, {"origin_code": "ORD"}, {"destination": "FCO"}),
        ("May", {"next": "dates"}, {"origin_code": "ORD", "destination_code": "FCO"}, {"travel_when": "May"}),
    ])
    def test_the_answer(self, text, ask, known, fills):
        assert after_contact.answer_to_ask(text, ask, known) == fills

    @pytest.mark.parametrize("text, ask, known", [
        # A city elsewhere, alone, to a page's city: the origin or the city corrected (Athens to a page about
        # Amsterdam, in the audit): neither is guessed.
        ("Athens", {"next": "confirm", "code": "AMS"}, {}),
        ("No", {"next": "confirm", "code": "BCN"}, {}),
        ("Chicago", {"next": "route"}, {}),                                    # one place: from, or to?
        ("Tbilisi", {"next": "region", "place": "Europe"}, {}),                # in Europe, or not: unknown
        ("Rome", {"next": "region", "place": "Atlantis"}, {}),                 # an area this does not know
        ("London", {"next": "origin"}, {"destination_code": "LHR"}),           # the destination said back
        ("Boston", {"next": "origin"}, {"origin_code": "ORD"}),                # a side held is never filled again
        ("Thanks!", {"next": "dates"}, {}),
        ("Chicago", {"next": "extras"}, {}),
    ])
    def test_no_answer_is_guessed(self, text, ask, known):
        assert after_contact.answer_to_ask(text, ask, known) == {}

    def test_a_side_said_on_its_own_fills_only_an_empty_one(self):
        e = extract_entities("From Chicago")
        assert after_contact.trip_fills("From Chicago", e, {}) == {"origin": "ORD"}
        assert after_contact.trip_fills("From Chicago", e, {"origin_code": "BOS"}) == {}
        # What the extractor read is the caller's: nothing to fill.
        assert after_contact.trip_fills("SEA to FLL", extract_entities("SEA to FLL"), {}) == {}
        # The side said and the question's answer together.
        text = "Yes, from Chicago"
        assert after_contact.trip_fills(text, extract_entities(text), {}, {"next": "confirm", "code": "LHR",
                                                                            "shown": "next"}) == {
            "origin": "ORD", "destination": "LHR"}

    def test_a_question_the_client_did_not_see_is_not_answered(self):
        # The control's record says what the new words would have asked, for the funnel; the client saw the words
        # as before ("Anything they should know…?"): "Rome" after them fills nothing (CodeRabbit #301). The question
        # seen still takes it, and a side said in so many words fills in either arm.
        e = extract_entities("Rome")
        unseen = {"next": "region", "place": "Europe", "shown": "same"}
        assert after_contact.trip_fills("Rome", e, {}, unseen) == {}
        assert after_contact.trip_fills("Rome", e, {}, {**unseen, "shown": "next"}) == {"destination": "FCO"}
        assert after_contact.trip_fills("From Chicago", extract_entities("From Chicago"), {}, unseen) == {
            "origin": "ORD"}

    @pytest.mark.parametrize("text", ["Yes", "Yes please", "That's right"])
    def test_the_page_s_city_is_never_the_trip_s_when_the_client_flies_from_it(self, text):
        # "Are you looking to fly to Chicago?" asked of a client who flies from Chicago: a yes makes no trip from
        # Chicago to Chicago (CodeRabbit #301), as no other branch does.
        assert after_contact.answer_to_ask(text, {"next": "confirm_only", "code": "ORD"}, {"origin_code": "ORD"}) == {}
        assert after_contact.answer_to_ask(text, {"next": "confirm", "code": "ORD"}, {"origin_code": "ORD"}) == {}
        # The page's city elsewhere still takes the yes.
        assert after_contact.answer_to_ask(text, {"next": "confirm_only", "code": "CDG"}, {"origin_code": "ORD"}) == {
            "destination": "CDG"}

    def test_the_question_waits_half_an_hour_and_for_one_answer(self, caplog):
        assert after_contact.ask_open(_asked("origin"))["next"] == "origin"
        assert after_contact.ask_open(_asked("origin", minutes_ago=31)) is None
        assert after_contact.ask_open({**_asked("origin"), after_contact.ANSWER_KEY: {"got": ["origin"]}}) is None
        assert after_contact.ask_open({}) is None and after_contact.ask_open(None) is None
        with caplog.at_level(logging.WARNING):
            assert after_contact.ask_open({after_contact.ASK_KEY: {"next": "origin", "at": "yesterday"}}) is None
        assert "unreadable" in caplog.text

    @pytest.mark.asyncio
    async def test_a_question_that_cannot_be_read_is_counted(self, caplog):
        with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(side_effect=RuntimeError("down"))), \
                caplog.at_level(logging.WARNING):
            assert await after_contact.open_ask(_CID) is None
        assert after_contact.ANSWER_HEALTH["ask_unread"] == 1


async def _to_the_agent(message: str, *, lead: dict | None = None, meta: dict | None = None):
    """One client message in a chat an agent holds (operator_card.extract_and_push): what it wrote on the lead,
    and the answer recorded on the conversation (None when none)."""
    update = AsyncMock(return_value=True)
    record = AsyncMock(return_value=True)
    with patch("app.services.lead_service.update_lead_from_entities", new=update), \
            patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(return_value=dict(lead or {"id": "L1"}))), \
            patch("app.db.supabase.get_conversation_simple",
                  new=AsyncMock(return_value={"id": _CID, "metadata": dict(meta or {})})), \
            patch("app.db.supabase.patch_conversation_presence", new=record), \
            patch("app.realtime.manager.manager.push", new=AsyncMock()):
        await operator_card.extract_and_push(_CID, message)
    written = update.await_args.args[1] if update.await_args else {}
    answer = record.await_args.args[1].get(after_contact.ANSWER_KEY) if record.await_args else None
    return written, answer


class TestTheFourConversations:
    @pytest.mark.asyncio
    async def test_two_codes_in_one_line_told_to_an_agent(self):
        """1170a055 (20 Nov): "SEA to FLL" to the agent, who wrote a second later. The route stayed empty: the
        extraction did not yet run in a chat an agent holds. Both ends reach the lead."""
        written, _ = await _to_the_agent("SEA to FLL")
        assert (written["origin"], written["destination"]) == ("SEA", "FLL")

    @pytest.mark.asyncio
    async def test_the_route_given_as_the_agent_joins_is_saved_before_the_turn_is_given_up(self):
        """The same race in a chat with Skye: the turn the agent takes mid-way (orchestrator._taken_by_agent, after
        the merges) has already put the route on the lead."""
        written, _ = await _ai_turn("SEA to FLL")
        assert (written["origin"], written["destination"]) == ("SEA", "FLL")

    @pytest.mark.asyncio
    async def test_the_destination_corrected_against_the_landing_page(self):
        """959b1621: the page was about Barcelona, the client wanted Dublin. Told to an agent after Skye asked
        "Are you looking to fly to Barcelona? If so, what city are you leaving from?", the correction is the
        destination, and the page's city never the trip's."""
        lead = {"id": "L1", "trip_notes": {"page_trip": {"destination_code": "BCN"}}}
        written, answer = await _to_the_agent("Dublin, not Barcelona", lead=lead,
                                              meta=_asked("confirm", place="Barcelona", code="BCN"))
        assert written["destination"] == "DUB" and "origin" not in written
        assert answer["got"] == ["destination"] and answer["path"] == "agent"
        # In a chat with Skye, the same answer.
        ents, _ = await _ai_turn("No, Dublin, from Boston", lead=lead,
                                 meta=_asked("confirm", place="Barcelona", code="BCN"))
        assert (ents["origin"], ents["destination"]) == ("BOS", "DUB")

    @pytest.mark.asyncio
    async def test_a_whole_itinerary_with_the_way_back_from_another_city(self):
        """b5f1c1f8 (24 Nov), told to an agent: the dates were kept, the route and the way back were not. The way
        back is a note for the agent, never the trip's route."""
        written, _ = await _to_the_agent(
            "We will be flying out of Louisville Kentucky on June 2nd to Paris France CDG airport and return from "
            "Nice on June 15th back to Louisville")
        assert (written["origin"], written["destination"]) == ("SDF", "CDG")
        assert written["departure_date"].endswith("-06-02") and written["return_date"].endswith("-06-15")
        assert written["_note_lines"] == ["Return from Nice (airport not confirmed)"]

    @pytest.mark.asyncio
    async def test_the_same_itinerary_in_a_chat_with_skye_keeps_its_way_back(self):
        ents, _ = await _ai_turn("Chicago to Rome on May 5, returning from Venice on May 20")
        assert (ents["origin"], ents["destination"]) == ("ORD", "FCO")
        assert ents["_note_lines"] == ["Return from Venice (airport not confirmed)"]


class TestTheAnswerOnEachPath:
    @pytest.mark.asyncio
    async def test_to_an_agent_the_answer_is_kept_and_recorded(self):
        written, answer = await _to_the_agent("Chicago", lead={"id": "L1", "destination_code": "LHR"},
                                              meta=_asked("origin"))
        assert written["origin"] == "ORD"
        assert answer["got"] == ["origin"] and answer["path"] == "agent"
        assert after_contact.ANSWER_HEALTH["agent"] == 1

    @pytest.mark.asyncio
    async def test_the_control_s_question_is_no_question_to_an_agent_either(self):
        meta = _asked("region", place="Europe")
        meta[after_contact.ASK_KEY]["shown"] = "same"
        written, answer = await _to_the_agent("Rome", lead={"id": "L1", "origin_code": "ORD"}, meta=meta)
        assert "destination" not in written and answer is None
        # The question seen: the same answer is the destination.
        written, answer = await _to_the_agent("Rome", lead={"id": "L1", "origin_code": "ORD"},
                                              meta=_asked("region", place="Europe"))
        assert written["destination"] == "FCO" and answer["got"] == ["destination"]

    @pytest.mark.asyncio
    async def test_without_the_question_a_place_alone_stays_a_place(self):
        # Rule 5: the branch not taken. No question waits: "Chicago" alone fills nothing.
        written, answer = await _to_the_agent("Chicago", lead={"id": "L1", "destination_code": "LHR"})
        assert "origin" not in written and answer is None

    @pytest.mark.asyncio
    async def test_in_a_chat_with_skye(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            ents, _ = await _ai_turn("Chicago", lead={"destination_code": "LHR"}, meta=_asked("origin"))
        assert ents["origin"] == "ORD"
        answer = record.await_args.args[1][after_contact.ANSWER_KEY]
        assert answer["got"] == ["origin"] and answer["path"] == "ai"
        assert after_contact.ANSWER_HEALTH["ai"] == 1

    @pytest.mark.asyncio
    async def test_an_answer_not_recorded_is_counted(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=False)):
            ents, _ = await _ai_turn("Chicago", lead={"destination_code": "LHR"}, meta=_asked("origin"))
        assert ents["origin"] == "ORD"                                     # the lead has it all the same
        assert after_contact.ANSWER_HEALTH["unrecorded"] == 1

    @pytest.mark.asyncio
    async def test_the_time_and_the_area_reach_the_lead(self):
        ents, _ = await _ai_turn("Japan in 2027", meta=_asked("route"))
        assert (ents["destination_area"], ents["travel_when"]) == ("Japan", "2027")
        written, _ = await _to_the_agent("Flexible dates, sometime in June")
        assert written["date_flexible"] is True and written["travel_when"] == "June"

    @pytest.mark.asyncio
    async def test_after_the_closing(self):
        update = AsyncMock(return_value=True)
        record = AsyncMock(return_value=True)
        with patch("app.services.lead_service.update_lead_from_entities", new=update), \
                patch("app.services.lead_service.get_or_create_lead",
                      new=AsyncMock(return_value={"id": "L1", "destination_code": "LHR"})), \
                patch("app.db.supabase.get_conversation_simple",
                      new=AsyncMock(return_value={"id": _CID, "metadata": _asked("origin")})), \
                patch("app.db.supabase.patch_conversation_presence", new=record):
            saved = await after_contact.save_details(_CID, "Chicago")
        assert update.await_args.args[1] == {"origin": "ORD"}
        assert after_contact.noted(saved).startswith("Noted: from Chicago.")
        assert record.await_args.args[1][after_contact.ANSWER_KEY]["path"] == "post_sale"

    @pytest.mark.asyncio
    async def test_after_the_closing_a_route_that_disagrees_with_the_lead_stays_the_agents(self):
        update = AsyncMock(return_value=True)
        with patch("app.services.lead_service.update_lead_from_entities", new=update), \
                patch("app.services.lead_service.get_or_create_lead",
                      new=AsyncMock(return_value={"id": "L1", "origin_code": "IND", "destination_code": None})):
            saved = await after_contact.save_details(_CID, "SEA to FLL")
        update.assert_not_awaited()
        assert saved.labels == []

    @pytest.mark.asyncio
    async def test_after_the_closing_a_route_on_an_empty_lead_is_kept(self):
        update = AsyncMock(return_value=True)
        with patch("app.services.lead_service.update_lead_from_entities", new=update), \
                patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(return_value={"id": "L1"})), \
                patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value={"id": _CID, "metadata": {}})):
            saved = await after_contact.save_details(_CID, "SEA to FLL")
        assert update.await_args.args[1] == {"origin": "SEA", "destination": "FLL"}
        assert after_contact.noted(saved).startswith("Noted: from Seattle and to Fort Lauderdale.")


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [False, True])
async def test_health_detail_shows_the_answers(full):
    from app.api import health

    after_contact.ANSWER_HEALTH["agent"] = 2
    with patch.object(health, "get_scheduler_health", return_value={}), \
            patch.object(health, "supervisor_columns_status", return_value={}):
        out = await health.health_detail(full=full)
    assert out["after_contact_answers"]["agent"] == 2
    # "tap": a button under the dates question after the contact (30 Nov 2026).
    assert set(out["after_contact_answers"]) == {"ai", "agent", "post_sale", "tap", "unrecorded", "ask_unread"}


class TestWhatSkyeIsTold:
    """VISITOR CONTEXT carries what the client said that no column holds yet, and the sales rules say not to ask
    again what the form or the chat already gave ("I already filled it out")."""

    def _context(self, lead: dict) -> str:
        from app.ai.prompts import build_conversational_prompt
        from app.models.chat import VisitorInfo

        static, dynamic = build_conversational_prompt("sales", VisitorInfo(email="ana@example.com"),
                                                      lead={"id": "L1", "score": 10, **lead}, history=[])
        return static + "\n" + dynamic

    def test_the_area_the_time_and_an_open_destination(self):
        text = self._context({"intent_signals": {"destination_area": "Japan", "travel_when": "2027",
                                                 "destination_open": True}})
        assert "Area: Japan (the client's own words, no city yet): ask where in Japan they're headed" in text
        assert "When: 2027 (the client's rough time, no dates yet)" in text
        assert "Destination: open (the client is open to ideas)" in text

    def test_a_city_and_dates_say_more(self):
        # Rule 5: the lines not taken once the lead holds the city and the dates.
        text = self._context({"destination_code": "NRT", "departure_date": "2027-05-01",
                              "intent_signals": {"destination_area": "Japan", "travel_when": "2027",
                                                 "destination_open": True}})
        assert "Area: Japan" not in text and "When: 2027" not in text and "Destination: open" not in text

    def test_already_filled_it_out(self):
        from app.ai.prompts import SALES_INSTRUCTIONS

        assert '"I already filled it out"' in SALES_INSTRUCTIONS
        assert "ask only\nfor the one detail still missing" in SALES_INSTRUCTIONS
