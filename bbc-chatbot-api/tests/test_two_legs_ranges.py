"""#3969 (30 Nov 2026): one message held a range for the outbound, another for the return, and the airlines preferred.
The lead kept none of it: the ranges were in signs ("+/- 1 day", "+ 2 days or -1 day"), the answer to the dates
question read one range only and put it on the whole trip, and "preferably" was no wish for the airline reader. The
agent could not start the offer from the card without asking for the dates again.

Now each leg's range reaches the agent's card, the days to check beside each leg's date, and both airlines: said
with no question asked, as the answer after "Check nearby dates", to an agent, and after the closing. Ranges whose
legs cannot be told apart keep the client's words, and the first range is never put on the return.

Every contact, route and date here is invented."""

import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline import after_contact, date_ranges  # noqa: E402
from app.pipeline.date_ranges import DEPARTURE, RETURN  # noqa: E402
from app.pipeline.entity_extractor import extract_entities, places_named  # noqa: E402
from tests.test_after_contact_answers import _CID, _to_the_agent  # noqa: E402
from tests.test_after_email_chat import _ai_turn, _lead_write  # noqa: E402

# The shape of #3969's message, in words of our own.
TWO_LEGS = ("Hi, thanks. Outbound can be +/- 1 day, return + 2 days or -1 day, preferably with Qatar Airways or "
            "Singapore Airlines")
NOTE = "outbound 1 day either side; return 1 day before or 2 days after"
LEGS = [{"leg": DEPARTURE, "words": "1 day either side", "before": 1, "after": 1},
        {"leg": RETURN, "words": "1 day before or 2 days after", "before": 1, "after": 2}]
AIRLINES = "Qatar Airways or Singapore Airlines"
TRIP = {"origin_code": "BER", "destination_code": "SYD", "departure_date": "2027-02-17", "return_date": "2027-04-01",
        "trip_type": "round_trip"}
LINES = ["Outbound: 17 Feb, 1 day either side; check 16–18 Feb (client-stated)",
         "Return: 1 Apr, 1 day before or 2 days after; check 31 Mar–3 Apr (client-stated)"]


@pytest.fixture(autouse=True)
def _counts():
    saved = dict(after_contact.ANSWER_HEALTH)
    after_contact.ANSWER_HEALTH.update({k: 0 for k in saved})
    yield
    after_contact.ANSWER_HEALTH.clear()
    after_contact.ANSWER_HEALTH.update(saved)


def _ago(minutes: float = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _nearby_tapped() -> dict:
    """The dates question asked, "Check nearby dates" tapped, "Would a day or two either side work?" waiting."""
    return {after_contact.ASK_KEY: {"arm": "next", "shown": "next", "next": "flex", "awaits": ["date_flexible"],
                                    "at": _ago(2)},
            after_contact.ANSWER_KEY: {"at": _ago(1), "got": ["date_flexible"], "path": "tap"},
            after_contact.FOLLOWUP_KEY: {"next": "flex_range", "shown": "next", "awaits": ["dates_flex"], "at": _ago(1)}}


async def _on_the_lead(entities: dict, lead: dict | None = None) -> dict:
    """The lead after update_lead_from_entities wrote `entities` on it: what the agent's card reads."""
    lead = {"intent_signals": {}, "notes": "", **TRIP, **(lead or {})}
    return {**lead, **await _lead_write(lead, entities)}


def _card(lead: dict) -> dict:
    """The rows the agent's card shows from these fields (bbc-admin-app chats/view.ts tripRows): Dates, Airlines,
    and a Note row for each line of the notes but our "Chat:" line."""
    signals = lead["intent_signals"]
    how = signals.get("dates_flex")
    return {
        "Dates": ("Flexible · " + how if how else "Flexible") if signals.get("date_flexible") is True
        else ("Fixed" if signals.get("date_flexible") is False else None),
        "Airlines": signals.get("airline_preference"),
        "Notes": [ln for ln in lead["notes"].splitlines() if ln.strip() and not ln.startswith("Chat: ")],
    }


class TestTheRangesRead:
    @pytest.mark.parametrize("text, note", [
        (TWO_LEGS, NOTE),
        ("Outbound +-1 day, return -1/+2 days", NOTE),
        ("Departure ±1 day. Return 1 day before or 2 days after", NOTE),
        ("A day either side on the way out, and on the way back a day before or two days after",
         "outbound a day either side; return a day before or two days after"),
        ("On the way out, a day either side; on the way back, a day before or two after",
         "outbound a day either side; return a day before or two days after"),
        ("a day either side for the outbound, and for the return a day before or two after",
         "outbound a day either side; return a day before or two days after"),
    ])
    def test_each_legs_range(self, text, note):
        reading = date_ranges.read(text)
        assert reading.note() == note
        assert {m.leg for m in reading.moves} == {DEPARTURE, RETURN}

    @pytest.mark.parametrize("text, note", [
        ("+/- 2 days", "2 days either side"),
        ("we can do a day either side", "a day either side"),
        ("give or take a day: 2 days before or after", "2 days either side"),
        ("the return can be a day either side", "return a day either side"),
    ])
    def test_one_range(self, text, note):
        assert date_ranges.read(text).note() == note

    def test_legs_that_cannot_be_told_apart_keep_the_clients_words(self):
        # Never the first range on the return, never a leg guessed: the agent reads what the client wrote.
        reading = date_ranges.read("a day either side, and the return up to 2 days later")
        assert reading.note() == 'as said: "a day either side, and the return up to 2 days later"'
        assert reading.leg_parts() == []

    def test_the_words_kept_carry_no_contact(self):
        reading = date_ranges.read("+/- 1 day ana@example.com or +2 days")
        assert reading.note() == 'as said: "+/- 1 day [contact] or +2 days"'

    @pytest.mark.parametrize("text", [
        "We are staying 3 days",                                     # a stay
        "we land two days later",                                    # a plan
        "We land a day before and leave two days after the wedding",
        "Flights on 2027-02-17, back Feb 16-18",                     # dates, not ranges
        "No, not a day or two either side",                          # a range turned down
        "a day or two either side won't work",
    ])
    def test_control_no_range_said_with_no_question(self, text):
        assert not date_ranges.read(text)

    @pytest.mark.parametrize("text", [
        "call me at +1-555-0100", "my number is +44 20 7946 0958",   # a phone number is no range
        "budget +/- 500 dollars", "price ±2%",                       # nor a budget or a share
        "leave 2.5 days",                                            # nor half of a decimal
    ])
    def test_control_numbers_that_are_no_range(self, text):
        assert not date_ranges.read(text) and not date_ranges.read(text, bare=True)

    @pytest.mark.parametrize("text, note", [("+/-1", "1 day either side"), ("+2/-1", "1 day before or 2 days after")])
    def test_signs_with_no_days_only_as_an_answer(self, text, note):
        assert date_ranges.read(text, bare=True).note() == note
        assert not date_ranges.read(text)

    @pytest.mark.parametrize("text, note", [
        ("3 days", "3 days either side"),
        ("a week later would also work", "a week later"),
        ("not more than a day either side", "a day either side"),
    ])
    def test_as_an_answer_an_amount_or_one_way_is_a_range(self, text, note):
        assert date_ranges.read(text, bare=True).note() == note
        assert not date_ranges.read(text) or text == "not more than a day either side"

    @pytest.mark.parametrize("first, last, said", [
        (date(2027, 2, 16), date(2027, 2, 18), "16–18 Feb"),
        (date(2027, 3, 31), date(2027, 4, 3), "31 Mar–3 Apr"),
        (date(2026, 12, 30), date(2027, 1, 2), "30 Dec 2026–2 Jan 2027"),
    ])
    def test_the_days_to_check(self, first, last, said):
        assert date_ranges.days_said(first, last) == said

    def test_the_lines_and_the_words_said_back(self):
        assert date_ranges.leg_lines(LEGS, date(2027, 2, 17), date(2027, 4, 1)) == LINES
        assert date_ranges.leg_lines(LEGS, None, None) == [
            "Outbound: 1 day either side (client-stated)", "Return: 1 day before or 2 days after (client-stated)"]
        assert date_ranges.said_to_client(LEGS, date(2027, 2, 17), date(2027, 4, 1)) == [
            "February 16–18 for the outbound", "March 31–April 3 for the return"]
        assert date_ranges.leg_lines([{"leg": "return", "words": "a few days", "before": None, "after": None}],
                                     None, date(2027, 4, 1)) == ["Return: 1 Apr, a few days (client-stated)"]


class TestTheAirlines:
    @pytest.mark.parametrize("text, preferred", [
        (TWO_LEGS, AIRLINES),
        ("Qatar Airways or Singapore Airlines preferred", AIRLINES),
        ("I prefer Qatar or Singapore Airlines", "Qatar or Singapore Airlines"),
        ("I never fly Spirit. Qatar Airways or Singapore Airlines preferred", AIRLINES),
        ("I prefer Emirates and never again Spirit", "Emirates"),
    ])
    def test_the_airlines_wished_for(self, text, preferred):
        assert extract_entities(text).airline_preference == preferred

    @pytest.mark.parametrize("text", [
        "Is Emirates flying that route?",          # named, no wish
        "We fly from Canada to Kansas",            # no airline inside another word
    ])
    def test_control_no_wish(self, text):
        e = extract_entities(text)
        assert e.airline_preference is None and e.airline_avoid is None

    def test_a_refusal_stays_with_its_own_airlines(self):
        e = extract_entities("I never fly Spirit. Qatar Airways or Singapore Airlines preferred")
        assert e.airline_avoid == "Spirit"

    @pytest.mark.parametrize("text", [TWO_LEGS, "Japan Airlines please", "Air France if possible"])
    def test_an_airlines_name_is_no_place(self, text):
        # "Singapore Airlines" is no trip to Singapore, "Japan Airlines" no area (the card's "Area: Japan").
        e = extract_entities(text)
        assert (e.origin_code, e.destination_code, e.destination_area) == (None, None, None)
        assert places_named(text) == []

    @pytest.mark.parametrize("text, place", [
        ("to Singapore with Singapore Airlines", "SIN"),
        ("Alaska Airlines from Seattle to Anchorage", "ANC"),
        ("fly Air France to Paris", "CDG"),
    ])
    def test_control_the_places_beside_it_stay(self, text, place):
        assert (place, "destination") in places_named(text)


class TestTheExtractorReadsThemWithNoQuestion:
    def test_the_message_of_3969(self):
        e = extract_entities(TWO_LEGS)
        assert (e.date_flexible, e.dates_flex, e.dates_legs, e.airline_preference) == (True, NOTE, LEGS, AIRLINES)

    @pytest.mark.parametrize("text", ["We are staying 3 days", "I need a hotel for two days later"])
    def test_control(self, text):
        e = extract_entities(text)
        assert e.dates_flex is None and e.dates_legs is None


class TestTheAgentsCard:
    @pytest.mark.asyncio
    async def test_said_with_no_question_in_a_chat_with_skye(self):
        """The first message of the chat, as #3969's was: no question waited."""
        ents, _ = await _ai_turn(TWO_LEGS, lead=TRIP)
        assert (ents["date_flexible"], ents["dates_flex"], ents["dates_legs"], ents["airline_preference"]) == (
            True, NOTE, LEGS, AIRLINES)
        card = _card(await _on_the_lead(ents))
        assert card == {"Dates": f"Flexible · {NOTE}", "Airlines": AIRLINES, "Notes": LINES}

    @pytest.mark.asyncio
    async def test_as_the_answer_after_check_nearby_dates(self):
        with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
            ents, _ = await _ai_turn(TWO_LEGS, meta=_nearby_tapped(), lead=TRIP)
        assert (ents["dates_flex"], ents["dates_legs"], ents["airline_preference"]) == (NOTE, LEGS, AIRLINES)
        assert after_contact.FOLLOWUP_ANSWER_KEY in record.await_args.args[1]
        card = _card(await _on_the_lead(ents))
        assert card["Notes"] == LINES and card["Airlines"] == AIRLINES

    @pytest.mark.asyncio
    async def test_said_to_an_agent(self):
        written, _ = await _to_the_agent(TWO_LEGS, lead={"id": "L1", **TRIP})
        assert (written["dates_flex"], written["dates_legs"], written["airline_preference"]) == (NOTE, LEGS, AIRLINES)

    @pytest.mark.asyncio
    async def test_after_the_closing_skye_says_back_the_days_to_check(self):
        update = AsyncMock(return_value=True)
        with patch("app.services.lead_service.update_lead_from_entities", new=update), \
                patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(return_value={"id": "L1", **TRIP})), \
                patch("app.db.supabase.get_conversation_simple",
                      new=AsyncMock(return_value={"id": _CID, "metadata": {}})), \
                patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)):
            saved = await after_contact.save_details(_CID, TWO_LEGS)
        written = update.await_args.args[1]
        assert (written["dates_flex"], written["dates_legs"], written["airline_preference"]) == (NOTE, LEGS, AIRLINES)
        assert after_contact.noted(saved) == (
            "Noted: February 16–18 for the outbound, March 31–April 3 for the return and Qatar Airways or Singapore "
            "Airlines preferred. Your consultant will see it with your request.")

    @pytest.mark.asyncio
    async def test_the_first_range_is_never_the_returns(self):
        # What the parser read before: one range, put on the whole trip.
        ents, _ = await _ai_turn(TWO_LEGS, meta=_nearby_tapped(), lead=TRIP)
        assert ents["dates_flex"] not in ("1 day either side", "a day or two either side", "2 days later")
        lead = await _on_the_lead(ents)
        assert not any(ln.startswith("Return:") and "either side" in ln for ln in lead["notes"].splitlines())


class TestSkyeAsksNoWindow:
    def test_dates_with_their_ranges_are_no_window(self):
        # 43 days apart and flexible would ask "or can the whole trip fall anywhere within that window?" (#3932's
        # question): the client said how far each date moves, they are the departure and the return.
        from app.ai.prompts import _window_check

        lead = {**TRIP, "intent_signals": {"date_flexible": True, "dates_flex": NOTE, "dates_legs": LEGS}}
        assert _window_check(lead, {}, []) is None

    def test_control_flexible_with_no_range_is_still_asked(self):
        from app.ai.prompts import _window_check

        assert _window_check({**TRIP, "intent_signals": {"date_flexible": True}}, {}, [])


class TestTheLinesFollowTheLead:
    @pytest.mark.asyncio
    async def test_a_date_changed_moves_the_days_to_check(self):
        lead = await _on_the_lead({"date_flexible": True, "dates_flex": NOTE, "dates_legs": LEGS})
        lead = {**lead, **await _lead_write(lead, {"departure_date": "2027-02-20"})}
        assert _card(lead)["Notes"] == ["Outbound: 20 Feb, 1 day either side; check 19–21 Feb (client-stated)", LINES[1]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("then, dates", [
        ({"date_flexible": False}, "Fixed"),                                          # "Keep these dates"
        ({"date_flexible": True, after_contact.CLEAR_DATES_FLEX: True}, "Flexible"),  # the limit turned down
        ({"date_flexible": True, "dates_flex": "a week either side"}, "Flexible · a week either side"),
    ])
    async def test_gone_with_the_ranges(self, then, dates):
        lead = await _on_the_lead({"date_flexible": True, "dates_flex": NOTE, "dates_legs": LEGS})
        lead = {**lead, **await _lead_write(lead, then)}
        assert _card(lead) == {"Dates": dates, "Airlines": None, "Notes": []}
        assert "dates_legs" not in lead["intent_signals"]

    @pytest.mark.asyncio
    async def test_control_the_same_preference_and_a_persons_lines_stay(self):
        lead = await _on_the_lead({"date_flexible": True, "dates_flex": NOTE, "dates_legs": LEGS},
                                  lead={"notes": "Return: via Doha if possible\nAgent: call after 5"})
        lead = {**lead, **await _lead_write(lead, {"date_flexible": True})}
        assert _card(lead)["Notes"] == ["Return: via Doha if possible", "Agent: call after 5", *LINES]
        lead = {**lead, **await _lead_write(lead, {"date_flexible": False})}
        assert _card(lead)["Notes"] == ["Return: via Doha if possible", "Agent: call after 5"]


@pytest.mark.parametrize("text", [
    "+/-" * 600 + "1",
    "+ 2" + " " * 1990 + "x",
    "- 1" + " " * 1990 + "+",
    "a day before" + " " * 1980 + "x",
    "outbound " * 220 + "x",
    "a day either side, " * 100 + "x",
    "1 day " * 330,
])
def test_a_long_message_is_read_in_one_pass(text):
    # A message may hold 2000 characters (#301): no pattern here reads a run of spaces two ways. (The extractor's
    # own route patterns take most of a second on such runs, before this change as after: their PR is apart.)
    started = time.perf_counter()
    for _ in range(20):
        date_ranges.read(text)
        date_ranges.read(text, bare=True)
        after_contact.dates_move(text, "flex_range")
        after_contact.may_answer(text)
        places_named(text)
    assert time.perf_counter() - started < 3.0
