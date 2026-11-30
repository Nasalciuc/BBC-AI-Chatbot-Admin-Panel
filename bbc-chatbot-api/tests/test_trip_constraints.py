"""A cruise's days and a way back from another city are never the trip's dates or route (trip_constraints).

The cruise chat (29 Nov 2026): the day the ship sails read as the day the flight leaves, and "the return is from
Rome" as a new origin. Every message here is invented; the shapes are the chat's.
"""

import os

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from datetime import date, timedelta  # noqa: E402

from app.pipeline import trip_constraints as tc  # noqa: E402
from app.pipeline.entity_extractor import extract_entities  # noqa: E402

# Dates are relative to today: the suite also runs 120 days ahead (--as-of). A month seven months away, its days
# written the way a client writes them ("the 10th of June"), the day each one reads as, and how the note says it.
_AHEAD = date.today() + timedelta(days=210)
M = _AHEAD.strftime("%B")


def day(n: int) -> str:
    return _AHEAD.replace(day=n).isoformat()


def long(n: int) -> str:
    return f"{n} {_AHEAD.strftime('%b %Y')}"


def short(n: int) -> str:
    return f"{n} {_AHEAD.strftime('%b')}"

# A trip from Indianapolis on a page about Barcelona: the page's place kept apart, unconfirmed (page_place).
LEAD = {"origin_code": "IND", "destination_code": None, "trip_notes": {"page_trip": {"destination_code": "BCN"}}}


def _read(message, lead=LEAD):
    said = tc.read(message, lead)
    return said, said.on(extract_entities(message))


# ── The ship's days ──────────────────────────────────────────


def test_the_day_the_ship_sails_is_no_departure_and_the_return_said_apart_stands():
    said, e = _read(f"Our cruise leaves on the 10th of {M}, so we need to arrive the day before. "
                    f"We return on the 20th of {M}.")
    assert e.departure_date is None and e.return_date == day(20) and e.trip_type == "round_trip"
    assert said.notes == [f"Cruise sails {long(10)}: land by {short(9)}"]


@pytest.mark.parametrize("message, land_by", [
    (f"the cruise leaves on {M} 10, we need to be there the day before", 9),
    (f"We need to arrive two days early for our cruise on {M} 10", 8),
    (f"our ship sails {M} 10 and we'd like to get there 3 days before", 7),
])
def test_how_early_the_client_wants_to_land(message, land_by):
    said, e = _read(message)
    assert e.departure_date is None and e.return_date is None
    assert said.notes == [f"Cruise sails {long(10)}: land by {short(land_by)}"]
    # The day before is the client's deadline, not a flight date either: the tool's reading of it is held.
    assert said.blocks("departure_date", day(10)) and said.blocks("departure_date", day(land_by))


def test_the_port_the_ship_leaves_from_is_named_in_the_note():
    said, _ = _read(f"the cruise leaves Barcelona on {M} 10, we need to be there the day before")
    assert said.notes == [f"Cruise sails {long(10)}, from Barcelona: land by {short(9)}"]


def test_a_flight_date_said_beside_the_ship_is_the_flight_s():
    said, e = _read(f"We fly out {M} 8, the cruise leaves {M} 10")
    assert e.departure_date == day(8) and e.return_date is None
    # The extractor took the ship's day for a return, and inferred a round trip from it: both go.
    assert e.trip_type is None
    assert said.notes == [f"Cruise sails {long(10)}: the flight lands before it"]


def test_the_ship_s_end_is_no_return_flight():
    said, e = _read(f"the ship docks back on {M} 20 so we fly home after")
    assert e.departure_date is None and e.return_date is None
    assert said.notes == [f"Cruise ends {long(20)}: the flight home leaves after it"]


@pytest.mark.parametrize("message", [f"cruise {M} 10-20", f"the cruise is from {M} 10 to {M} 20"])
def test_the_ship_s_whole_stay(message):
    said, e = _read(message)
    assert e.departure_date is None and e.return_date is None and e.trip_type is None
    assert said.notes == [f"Cruise sails {long(10)}: the flight lands before it",
                          f"Cruise ends {long(20)}: the flight home leaves after it"]


def test_the_ship_s_stay_and_the_flight_home():
    """The flight home said apart from the ship is the return, never a departure (CodeRabbit #298)."""
    said, e = _read(f"the cruise is from {M} 10 to {M} 20, we fly back {M} 21")
    assert e.return_date == day(21) and e.departure_date is None
    assert not said.blocks("return_date", day(21)) and said.blocks("return_date", day(20))


def test_the_travellers_departure_said_beside_the_ship_is_theirs():
    """ "we depart June 8" is the flight's, not the end of a cruise that sails on the 10th (CodeRabbit #298)."""
    said, e = _read(f"The cruise sails {M} 10 and we depart {M} 8")
    assert e.departure_date == day(8) and e.return_date is None
    assert said.sails == day(10) and said.ends is None
    assert not said.blocks("departure_date", day(8)) and said.blocks("departure_date", day(10))


@pytest.mark.parametrize("message", [f"the cruise departs {M} 10", f"our ship leaves {M} 10"])
def test_the_ship_s_own_departure_stays_the_ship_s(message):
    """Rule 5: the ship leaving is still the ship's day, whatever word it leaves with."""
    said, e = _read(message)
    assert said.sails == day(10) and e.departure_date is None


def test_a_date_written_before_the_ship_is_the_ship_s():
    said, e = _read(f"On {M} 10 our cruise leaves from Barcelona")
    assert e.departure_date is None
    assert said.sails == day(10) and said.port == "Barcelona"


def test_a_flight_date_said_as_such_stands_on_the_day_to_land_by():
    """ "We depart June 9 and arrive the day before": the 9th is the client's departure, though it is also the day
    to land by (CodeRabbit #301), and the tool's reading of it is taken too. Only as the departure: the 9th is no
    return, and the ship's day no departure."""
    said, e = _read(f"Our cruise leaves {M} 10. We depart {M} 9 and arrive the day before")
    assert e.departure_date == day(9) and said.land_by == day(9)
    assert not said.blocks("departure_date", day(9))
    assert said.blocks("return_date", day(9)) and said.blocks("departure_date", day(10))


def test_a_date_a_flight_word_governs_is_not_the_ship_s():
    """ "We fly out June 8 for our cruise": the 8th is the flight's, and the ship's day is the one said apart
    (CodeRabbit #301: the 8th became the sailing and the departure was lost)."""
    said, e = _read(f"We fly out {M} 8 for our cruise. The ship sails {M} 10")
    assert e.departure_date == day(8) and said.sails == day(10)
    assert said.notes == [f"Cruise sails {long(10)}: the flight lands before it"]


@pytest.mark.parametrize("message", [
    f"We fly to Miami and on {M} 10 our cruise leaves",
    # A comma right after the date is no clause of its own (CodeRabbit #301, round 2: the ship's day became the
    # departure).
    f"We fly to Miami and on {M} 10, our cruise leaves",
])
def test_a_date_past_a_clause_break_after_a_flight_word_is_still_the_ship_s(message):
    said, e = _read(message)
    assert said.sails == day(10) and e.departure_date is None


def test_a_comma_after_the_flight_s_own_date_keeps_it_the_flight_s():
    said, e = _read(f"We fly out {M} 8, for our cruise")
    assert e.departure_date == day(8) and said.sails is None


# ── What it leaves alone (rule 5) ────────────────────────────


@pytest.mark.parametrize("message", [
    "we're going on a cruise",                      # a ship, no day of it
    f"JFK to LHR {M} 15-22",                        # no ship at all
    f"we fly out {M} 8 and return {M} 21",
])
def test_a_message_with_no_day_of_a_ship_keeps_its_dates(message):
    said, e = _read(message)
    plain = extract_entities(message)
    assert not said.flight_dates and not said.ship_dates and said.notes == []
    assert (e.departure_date, e.return_date, e.trip_type) == (plain.departure_date, plain.return_date, plain.trip_type)


def test_an_airport_is_no_ship():
    said, _ = _read(f"We land at the airport on {M} 10")
    assert not said


# ── The way back ─────────────────────────────────────────────


def test_the_way_back_from_another_city_is_a_note_and_never_the_route():
    said, e = _read("Actually, the return is from Rome")
    assert said.notes == ["Return from Rome (airport not confirmed)"]
    # The tool reads "from Rome" as an origin, or as the destination of a trip still on the page's city.
    assert said.blocks("origin", "FCO") and said.blocks("destination", "fco")
    assert not said.blocks("origin", "IND") and not said.blocks("destination", "BCN")
    assert e.origin_code is None and e.destination_code is None


def test_the_way_back_s_date_is_the_return():
    said, e = _read(f"the return is from Rome on {M} 20")
    assert e.return_date == day(20) and e.departure_date is None
    assert said.blocks("departure_date", day(20)) and not said.blocks("return_date", day(20))


def test_a_way_back_to_another_city_too():
    said, _ = _read("we fly back from Lisbon to Boston")
    assert said.notes == ["Return from Lisbon to Boston (airports not confirmed)"]
    assert said.blocks("origin", "LIS") and said.blocks("destination", "BOS")


def test_a_port_the_city_list_does_not_know_is_still_noted():
    said, _ = _read("we fly back from Civitavecchia")
    assert said.notes == ["Return from Civitavecchia (airport not confirmed)"] and not said.not_origin


def test_a_trip_with_no_destination_yet_may_still_take_it():
    """No destination on the lead and no page: "from Rome" may well be where they go. Never the origin."""
    said, _ = _read("Actually, the return is from Rome", {"origin_code": "IND"})
    assert said.blocks("origin", "FCO") and not said.blocks("destination", "FCO")


@pytest.mark.parametrize("message, lead", [
    # Before the trip has its start, "returning from Barcelona to New York" is the trip itself.
    ("returning from Barcelona to New York on Dec 5", {}),
    ("Actually, the return is from Rome", None),
    # Words that name no place: where the client is, not a flight.
    ("I'm coming back from Paris next week", LEAD),
    ("return trip from work", LEAD),
    ("the return from Indianapolis", LEAD),
])
def test_no_way_back_to_note(message, lead):
    said = tc.read(message, lead)
    assert said.notes == [] and not said.not_origin and not said.not_destination


@pytest.mark.parametrize("message, lead, code", [
    # The way back from the trip's own destination is the round trip the lead already says: no note, but the
    # place is never the trip's origin (CodeRabbit #298: "the return is from BCN" made IND→BCN into BCN→BCN).
    ("returning from Barcelona", LEAD, "BCN"),
    ("the return is from Rome", {"origin_code": "IND", "destination_code": "FCO"}, "FCO"),
    ("the return is from BCN", {"origin_code": "IND", "destination_code": "BCN"}, "BCN"),
])
def test_the_round_trip_s_own_way_back_is_no_note_and_never_the_origin(message, lead, code):
    said = tc.read(message, lead)
    assert said.notes == [] and said.not_origin == {code} and not said.not_destination
    assert said.on(extract_entities(message)).origin_code is None
    assert not said.blocks("destination", code)


def test_the_round_trip_s_own_way_back_still_gives_its_date():
    said, e = _read(f"the return from Rome is on {M} 20", {"origin_code": "IND", "destination_code": "FCO"})
    assert e.return_date == day(20) and e.departure_date is None and said.notes == []


def test_mentions_way_back():
    assert tc.mentions_way_back("Actually, the return is from Rome")
    assert not tc.mentions_way_back("We'd prefer to fly overnight")
    assert not tc.mentions_way_back(None)
