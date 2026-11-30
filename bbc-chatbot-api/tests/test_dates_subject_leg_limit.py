"""CodeRabbit's second round on the dates question after the contact (#301, 30 Nov 2026, 14:25), and two probes: what
the client's words say of the dates reaches the agent's card, and what they say of something else does not.

1, 2, 4. What the words are about. A phone's apostrophe reads as a keyboard's ("We aren’t flexible" is fixed). "Keep
   this airline" and "I'm not flexible on budget" say nothing of the dates: the lead keeps what it had. "Keep this
   date" keeps them; "not flexible on budget, but my dates are flexible" makes them flexible.
3, 6. Which leg moves. A range said of "outbound and return" is the whole trip's; "Do not keep the outbound" keeps no
   leg. "Keep the outbound" and a range of each leg's own stay as they were.
5, 7. Which limit was taken. "A day either side isn't a problem" takes it, "isn't enough" turns it down; capitals read
   as small letters ("A WEEK BEFORE OR TWO AFTER": a week before, two weeks after; "two days after" stays two).
Probes. A date turned down ("Return June 16; do not depart June 6; depart June 7") never becomes the departure, and
dates "etched in stone" (#3972) show Fixed.

Each is read as the answer to the question and said with no question asked, to the card the agent reads.
Every contact, route and date here is invented."""

import os
import sys
import time
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline import after_contact, date_ranges, entity_extractor  # noqa: E402
from app.pipeline.after_contact import CLEAR_DATES_FLEX  # noqa: E402
from app.pipeline.entity_extractor import extract_entities  # noqa: E402
from tests.test_after_contact_answers import _to_the_agent  # noqa: E402
from tests.test_after_email_chat import _ai_turn  # noqa: E402
from tests.test_dates_read_right import _flex_asked, _range_asked  # noqa: E402
from tests.test_two_legs_ranges import NOTE, TRIP, TWO_LEGS, _card, _on_the_lead  # noqa: E402

TURNED_DOWN = {"date_flexible": True, CLEAR_DATES_FLEX: True}
# The lead before the message: flexible by a day either side.
BEFORE = {"intent_signals": {"date_flexible": True, "dates_flex": "a day either side"}}
NO_DATES = {"departure_date": None, "return_date": None}
ANSWERS = (after_contact.ANSWER_KEY, after_contact.FOLLOWUP_ANSWER_KEY)


@pytest.fixture(autouse=True)
def _counts():
    saved = dict(after_contact.ANSWER_HEALTH)
    after_contact.ANSWER_HEALTH.update({k: 0 for k in saved})
    yield
    after_contact.ANSWER_HEALTH.clear()
    after_contact.ANSWER_HEALTH.update(saved)


async def _to_skye(text: str, meta: dict | None = None, lead: dict | None = None) -> tuple[dict, list[str], dict]:
    """One message in a chat with Skye: what it hands the lead, the answers it records on the conversation, and the
    lead after the write (what the agent's card reads)."""
    with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)) as record:
        ents, _ = await _ai_turn(text, meta=meta, lead={**TRIP, **(lead or {})})
    recorded = [k for c in record.await_args_list for k in c.args[1] if k in ANSWERS]
    return ents, recorded, await _on_the_lead(ents, lead=lead)


ASKED_OR_NOT = pytest.mark.parametrize("asked", [True, False], ids=["answer", "no-question"])


class TestWhatTheWordsAreAbout:
    @pytest.mark.parametrize("text", [
        "We aren’t flexible", "We aren't flexible", "We’re not very flexible with dates", "I‘m not flexible",
    ])
    def test_a_phones_apostrophe_reads_as_a_keyboards(self, text):
        assert extract_entities(text).date_flexible is False
        assert after_contact.dates_move(text, "flex") == {"date_flexible": False}

    @pytest.mark.parametrize("text", ["We are flexible", "My dates are flexible", "We’re flexible"])
    def test_control_flexible_stays_flexible(self, text):
        assert extract_entities(text).date_flexible is True
        assert after_contact.dates_move(text, "flex") == {"date_flexible": True}

    @pytest.mark.parametrize("text", [
        "Keep this date", "KEEP THIS DATE", "Keep this", "keep it, thanks", "Keep these dates please", "keep them",
        "Keep this one", "Keep it the same", "Keep this flight",
    ])
    def test_keep_this_date_keeps_them(self, text):
        assert after_contact.dates_move(text, "flex") == {"date_flexible": False}

    @pytest.mark.parametrize("text", ["Keep this airline", "KEEP THIS AIRLINE", "Keep this cabin", "Keep it simple",
                                      "keep those in mind"])
    def test_keep_this_airline_says_nothing_of_the_dates(self, text):
        assert after_contact.dates_move(text, "flex") == {}

    @pytest.mark.parametrize("text", [
        "I'm not flexible on budget", "I’m not flexible on budget", "My budget is flexible", "The price is fixed",
        "no flexibility on price", "We're flexible on the destination", "We aren’t flexible on price",
        "The price is set in stone", "a fixed price please",
    ])
    def test_something_else_flexible_or_fixed_says_nothing_of_the_dates(self, text):
        assert extract_entities(text).date_flexible is None
        assert after_contact.dates_move(text, "flex") == {}

    @pytest.mark.parametrize("text, flexible", [
        ("I’m not flexible on budget, but my dates are flexible", True),
        ("I'm flexible on price, the dates are fixed", False),
        ("not flexible on price or dates", False),
        ("flexible on dates and budget", True),
        ("flexible with airlines and dates", True),
    ])
    def test_said_of_the_dates_too_it_stays(self, text, flexible):
        assert extract_entities(text).date_flexible is flexible

    @pytest.mark.parametrize("text, flexible", [
        ("I’m not flexible on budget, but my dates are flexible", True),
        ("I'm flexible on price, the dates are fixed", False),
    ])
    def test_said_of_the_dates_too_it_stays_as_the_answer(self, text, flexible):
        assert after_contact.dates_move(text, "flex") == {"date_flexible": flexible}

    @pytest.mark.asyncio
    @ASKED_OR_NOT
    @pytest.mark.parametrize("before, dates", [(BEFORE, "Flexible · a day either side"),
                                               ({"intent_signals": {"date_flexible": False}}, "Fixed")])
    @pytest.mark.parametrize("text", ["Keep this airline", "I'm not flexible on budget"])
    async def test_on_the_card_the_dates_stay_as_they_were(self, text, before, dates, asked):
        _, recorded, lead = await _to_skye(text, meta=_flex_asked() if asked else None, lead=before)
        assert _card(lead)["Dates"] == dates
        assert recorded == []    # the question still waits for its answer

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text, asked, dates", [
        ("We aren’t flexible", True, "Fixed"),
        ("We aren’t flexible", False, "Fixed"),
        ("I’m not flexible on budget, but my dates are flexible", True, "Flexible"),
        ("I’m not flexible on budget, but my dates are flexible", False, "Flexible"),
        # A button's label written means what the tap means only under its question.
        ("Keep this date", True, "Fixed"),
        ("Keep this date", False, None),
    ])
    async def test_on_the_card(self, text, asked, dates):
        _, recorded, lead = await _to_skye(text, meta=_flex_asked() if asked else None)
        assert _card(lead)["Dates"] == dates
        assert recorded == ([after_contact.ANSWER_KEY] if asked else [])


class TestWhichLegMoves:
    @pytest.mark.parametrize("text, note", [
        ("Outbound and return, a day either side", "a day either side"),
        ("outbound and return a day either side", "a day either side"),
        ("Outbound and return: a day either side", "a day either side"),
        ("Outbound & return +/- 1 day", "1 day either side"),
        ("outbound/return ±1 day", "1 day either side"),
        ("a day either side for both outbound and return", "a day either side"),
        ("Departure and return dates can move 2 days either side", "2 days either side"),
    ])
    def test_a_range_said_of_both_legs_is_the_whole_trips(self, text, note):
        reading = date_ranges.read(text)
        assert (reading.note(), reading.legs()) == (note, {})
        assert after_contact.dates_move(text, "flex") == {"date_flexible": True, "dates_flex": note}
        e = extract_entities(text)
        assert (e.dates_flex, e.dates_legs) == (note, None)

    @pytest.mark.parametrize("text, note", [
        (TWO_LEGS, NOTE),
        ("Outbound a day either side and return two days either side",
         "outbound a day either side; return two days either side"),
        ("Return: a day either side", "return a day either side"),
        ("On the way back, a day before or two after", "return a day before or two days after"),
    ])
    def test_control_each_legs_own_range_stays_its_own(self, text, note):
        assert date_ranges.read(text).note() == note

    @pytest.mark.parametrize("text, said", [
        ("Do not keep the outbound; check nearby dates for both legs", {"date_flexible": True}),
        ("Don't keep the return, check nearby dates", {"date_flexible": True}),
        ("No need to keep the outbound, check nearby dates", {"date_flexible": True}),
        ("I don't want to keep the outbound", {}),
    ])
    def test_a_leg_not_kept_keeps_no_leg(self, text, said):
        assert after_contact.dates_move(text, "flex") == said

    @pytest.mark.parametrize("text, note", [
        ("Keep the outbound, check nearby dates for the return", "departure fixed, return can move"),
        ("Keep the outbound please", "departure fixed, return can move"),
        ("keep the return", "return fixed, departure can move"),
    ])
    def test_control_a_leg_kept(self, text, note):
        assert after_contact.dates_move(text, "flex") == {"date_flexible": True, "dates_flex": note}

    @pytest.mark.asyncio
    @ASKED_OR_NOT
    async def test_on_the_card_both_legs(self, asked):
        _, _, lead = await _to_skye("Outbound and return, a day either side", meta=_flex_asked() if asked else None)
        assert _card(lead) == {"Dates": "Flexible · a day either side", "Airlines": None, "Notes": []}

    @pytest.mark.asyncio
    async def test_on_the_card_a_leg_not_kept(self):
        _, recorded, lead = await _to_skye("Do not keep the outbound; check nearby dates for both legs",
                                           meta=_flex_asked())
        assert _card(lead)["Dates"] == "Flexible" and recorded == [after_contact.ANSWER_KEY]


class TestWhichLimitWasTaken:
    @pytest.mark.parametrize("text, note", [
        ("a day either side isn't a problem", "a day either side"),
        ("A DAY EITHER SIDE ISN'T A PROBLEM", "a day either side"),
        ("a day either side isn’t a problem", "a day either side"),
        ("a day either side won't be an issue", "a day either side"),
        ("a day either side wouldn't hurt", "a day either side"),
        ("2 days either side isn't too much", "2 days either side"),
    ])
    def test_a_limit_said_to_be_no_trouble_is_taken(self, text, note):
        assert date_ranges.read(text, bare=True).refused == ()
        assert after_contact.dates_move(text, "flex_range") == {"date_flexible": True, "dates_flex": note}

    @pytest.mark.parametrize("text", [
        "a day either side isn't enough", "A DAY EITHER SIDE ISN'T ENOUGH", "a day either side won't work",
        "No, a day either side isn't enough", "a day either side is too little",
    ])
    def test_control_a_limit_turned_down(self, text):
        assert date_ranges.read(text, bare=True).moves == ()
        assert after_contact.dates_move(text, "flex_range") == TURNED_DOWN

    @pytest.mark.parametrize("text, before, after, words", [
        ("A WEEK BEFORE OR TWO AFTER", 7, 14, "a week before or two weeks after"),
        ("a week before or two after", 7, 14, "a week before or two weeks after"),
        ("A WEEK BEFORE OR TWO DAYS AFTER", 7, 2, "a week before or two days after"),
        ("a week before or two days after", 7, 2, "a week before or two days after"),
        ("A DAY BEFORE OR TWO AFTER", 1, 2, "a day before or two days after"),
    ])
    def test_capitals_read_as_small_letters(self, text, before, after, words):
        move = date_ranges.read(text, bare=True).moves[0]
        assert (move.before, move.after, move.words) == (before, after, words)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text, dates", [
        ("a day either side isn't a problem", "Flexible · a day either side"),
        ("A WEEK BEFORE OR TWO AFTER", "Flexible · a week before or two weeks after"),
        ("a week before or two days after", "Flexible · a week before or two days after"),
    ])
    async def test_on_the_card_as_the_answer(self, text, dates):
        _, recorded, lead = await _to_skye(text, meta=_range_asked())
        assert _card(lead)["Dates"] == dates and recorded == [after_contact.FOLLOWUP_ANSWER_KEY]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text, dates", [
        ("A day either side isn't a problem for us", "Flexible · a day either side"),
        ("We can go A WEEK BEFORE OR TWO AFTER", "Flexible · a week before or two weeks after"),
    ])
    async def test_on_the_card_with_no_question(self, text, dates):
        _, _, lead = await _to_skye(text)
        assert _card(lead)["Dates"] == dates

    @pytest.mark.asyncio
    async def test_control_on_the_card_turned_down(self):
        _, _, lead = await _to_skye("a day either side isn't enough", meta=_range_asked(), lead=BEFORE)
        assert _card(lead)["Dates"] == "Flexible"


class TestADateTurnedDown:
    @pytest.mark.parametrize("text, out, back", [
        ("Return June 16; do not depart June 6; depart June 7.", "06-07", "06-16"),
        ("Return June 16; don’t depart June 6, depart June 7", "06-07", "06-16"),
        ("Not June 6 but June 7, return June 16", "06-07", "06-16"),
        ("we don't fly on June 6, we fly on June 7 and return June 16", "06-07", "06-16"),
        ("June 6 is not possible, June 7, back June 16", "06-07", "06-16"),
        ("June 6 won't work for us, June 7 then, return June 16", "06-07", "06-16"),
        ("I cannot travel on 6/6, 6/7 is fine", "06-07", None),
    ])
    def test_never_the_departure(self, text, out, back):
        e = extract_entities(text)
        assert e.departure_date[5:] == out
        assert (e.return_date[5:] if e.return_date else None) == back

    @pytest.mark.parametrize("text, out", [
        ("Return June 16; depart June 6", "06-06"),
        ("Depart June 6, return June 16", "06-06"),
        ("I can't wait to fly June 6, back June 16", "06-06"),
        ("We can't leave until June 7, back June 16", "06-07"),
        ("not before June 6", "06-06"),
        ("June 6 isn't a problem, return June 16", "06-06"),
    ])
    def test_control_a_date_kept(self, text, out):
        assert extract_entities(text).departure_date[5:] == out

    @pytest.mark.parametrize("text", ["Do not depart June 6", "Not June 6"])
    def test_turned_down_alone_it_is_no_date(self, text):
        assert extract_entities(text).departure_date is None

    @pytest.mark.asyncio
    async def test_on_the_lead(self):
        _, _, lead = await _to_skye("Return June 16; do not depart June 6; depart June 7.", lead=NO_DATES)
        assert (lead["departure_date"][5:], lead["return_date"][5:]) == ("06-07", "06-16")
        written, _ = await _to_the_agent("Return June 16; do not depart June 6; depart June 7.",
                                         lead={"id": "L1", **TRIP, **NO_DATES})
        assert (written["departure_date"][5:], written["return_date"][5:]) == ("06-07", "06-16")


class TestEtchedInStone:
    @pytest.mark.parametrize("text", ["My dates are etched in stone", "dates are etched in stone",
                                      "The dates are set in stone", "Our dates are carved in stone"])
    def test_fixed(self, text):
        assert extract_entities(text).date_flexible is False
        assert after_contact.dates_move(text, "flex") == {"date_flexible": False}

    @pytest.mark.parametrize("text", ["The price is set in stone", "the budget is etched in stone"])
    def test_control_something_else_in_stone(self, text):
        assert extract_entities(text).date_flexible is None
        assert after_contact.dates_move(text, "flex") == {}

    @pytest.mark.asyncio
    @ASKED_OR_NOT
    async def test_on_the_card(self, asked):
        _, _, lead = await _to_skye("My dates are etched in stone", meta=_flex_asked() if asked else None, lead=BEFORE)
        assert _card(lead)["Dates"] == "Fixed"

    @pytest.mark.asyncio
    async def test_said_to_an_agent(self):
        written, _ = await _to_the_agent("My dates are etched in stone", lead={"id": "L1", **TRIP})
        assert written["date_flexible"] is False


@pytest.mark.parametrize("text", [
    "not " * 500 + "June 6",
    "flexible on " * 180 + "budget",
    "the price is " + "very " * 390 + "x",
    "keep this " * 200,
    "outbound and return " * 100 + "a day either side",
    "do not keep the outbound " * 80,
    "a day either side isn't " * 90,
])
def test_a_long_message_is_read_in_one_pass(text):
    # A message may hold 2000 characters (#301): none of these patterns reads a run two ways.
    started = time.perf_counter()
    for _ in range(20):
        date_ranges.dates_words(text)
        date_ranges.read(text, bare=True)
        after_contact.dates_move(text, "flex")
        after_contact.dates_move(text, "flex_range")
        entity_extractor._turned_down_blanked(text)
    assert time.perf_counter() - started < 3.0
