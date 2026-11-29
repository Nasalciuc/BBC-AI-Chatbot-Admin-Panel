"""A cruise's days and a way back from another city are never the trip's dates or route (trip_constraints).

The cruise chat (29 Nov 2026): the day the ship sails read as the day the flight leaves, and "the return is from
Rome" as a new origin. Every message here is invented; the shapes are the chat's.
"""

import os

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline import trip_constraints as tc  # noqa: E402
from app.pipeline.entity_extractor import extract_entities  # noqa: E402

# A trip from Indianapolis on a page about Barcelona: the page's place kept apart, unconfirmed (page_place).
LEAD = {"origin_code": "IND", "destination_code": None, "trip_notes": {"page_trip": {"destination_code": "BCN"}}}


def _read(message, lead=LEAD):
    said = tc.read(message, lead)
    return said, said.on(extract_entities(message))


# ── The ship's days ──────────────────────────────────────────


def test_the_day_the_ship_sails_is_no_departure_and_the_return_said_apart_stands():
    said, e = _read("Our cruise leaves on the 10th of March, so we need to arrive the day before. "
                    "We return on the 20th of March.")
    assert e.departure_date is None and e.return_date == "2027-03-20" and e.trip_type == "round_trip"
    assert said.notes == ["Cruise sails 10 Mar 2027: land by 9 Mar"]


@pytest.mark.parametrize("message, land_by", [
    ("the cruise leaves on March 10, we need to be there the day before", "9 Mar"),
    ("We need to arrive two days early for our cruise on March 10", "8 Mar"),
    ("our ship sails March 10 and we'd like to get there 3 days before", "7 Mar"),
])
def test_how_early_the_client_wants_to_land(message, land_by):
    said, e = _read(message)
    assert e.departure_date is None and e.return_date is None
    assert said.notes == [f"Cruise sails 10 Mar 2027: land by {land_by}"]
    # The day before is the client's deadline, not a flight date either: the tool's reading of it is held.
    assert said.blocks("departure_date", "2027-03-10") and said.blocks("departure_date", f"2027-03-0{land_by[0]}")


def test_the_port_the_ship_leaves_from_is_named_in_the_note():
    said, _ = _read("the cruise leaves Barcelona on March 10, we need to be there the day before")
    assert said.notes == ["Cruise sails 10 Mar 2027, from Barcelona: land by 9 Mar"]


def test_a_flight_date_said_beside_the_ship_is_the_flight_s():
    said, e = _read("We fly out March 8, the cruise leaves March 10")
    assert e.departure_date == "2027-03-08" and e.return_date is None
    # The extractor took the ship's day for a return, and inferred a round trip from it: both go.
    assert e.trip_type is None
    assert said.notes == ["Cruise sails 10 Mar 2027: the flight lands before it"]


def test_the_ship_s_end_is_no_return_flight():
    said, e = _read("the ship docks back on March 20 so we fly home after")
    assert e.departure_date is None and e.return_date is None
    assert said.notes == ["Cruise ends 20 Mar 2027: the flight home leaves after it"]


@pytest.mark.parametrize("message", ["cruise March 10-20", "the cruise is from March 10 to March 20"])
def test_the_ship_s_whole_stay(message):
    said, e = _read(message)
    assert e.departure_date is None and e.return_date is None and e.trip_type is None
    assert said.notes == ["Cruise sails 10 Mar 2027: the flight lands before it",
                          "Cruise ends 20 Mar 2027: the flight home leaves after it"]


def test_the_ship_s_stay_and_the_flight_home():
    said, e = _read("the cruise is from March 10 to March 20, we fly back March 21")
    assert e.departure_date == "2027-03-21" or e.return_date == "2027-03-21"
    assert not said.blocks("return_date", "2027-03-21") and said.blocks("return_date", "2027-03-20")


def test_a_date_written_before_the_ship_is_the_ship_s():
    said, e = _read("On March 10 our cruise leaves from Barcelona")
    assert e.departure_date is None
    assert said.sails == "2027-03-10" and said.port == "Barcelona"


# ── What it leaves alone (rule 5) ────────────────────────────


@pytest.mark.parametrize("message", [
    "we're going on a cruise",                      # a ship, no day of it
    "JFK to LHR March 15-22",                       # no ship at all
    "we fly out March 8 and return March 21",
])
def test_a_message_with_no_day_of_a_ship_keeps_its_dates(message):
    said, e = _read(message)
    plain = extract_entities(message)
    assert not said.flight_dates and not said.ship_dates and said.notes == []
    assert (e.departure_date, e.return_date, e.trip_type) == (plain.departure_date, plain.return_date, plain.trip_type)


def test_an_airport_is_no_ship():
    said, _ = _read("We land at the airport on March 10")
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
    said, e = _read("the return is from Rome on March 20")
    assert e.return_date == "2027-03-20" and e.departure_date is None
    assert said.blocks("departure_date", "2027-03-20") and not said.blocks("return_date", "2027-03-20")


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
    # The way back from the trip's own destination is the round trip the lead already says.
    ("returning from Barcelona", LEAD),
    ("the return is from Rome", {"origin_code": "IND", "destination_code": "FCO"}),
    # Words that name no place: where the client is, not a flight.
    ("I'm coming back from Paris next week", LEAD),
    ("return trip from work", LEAD),
    ("the return from Indianapolis", LEAD),
])
def test_no_way_back_to_note(message, lead):
    said = tc.read(message, lead)
    assert said.notes == [] and not said.not_origin and not said.not_destination


def test_the_round_trip_s_own_way_back_still_gives_its_date():
    said, e = _read("the return from Rome is on March 20", {"origin_code": "IND", "destination_code": "FCO"})
    assert e.return_date == "2027-03-20" and e.departure_date is None and said.notes == []


def test_mentions_way_back():
    assert tc.mentions_way_back("Actually, the return is from Rome")
    assert not tc.mentions_way_back("We'd prefer to fly overnight")
    assert not tc.mentions_way_back(None)
