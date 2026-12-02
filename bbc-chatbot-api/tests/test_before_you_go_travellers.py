"""The before-you-go message says the travellers as the lead holds them: adults, children and infants.

#4126 (2 Dec 2026): a Kayak search for 3 adults and 1 child. The opening said "3 adults, 1 child in First"; as the
client left, the message said "the fares for PVD → Madrid, Dec 6 – Dec 8, 4 adults". The lead held the child (22 of
22 leads from a search with children did, 20 Nov - 2 Dec): only the line lost it, reading the lead's total as adults.
(Routes and dates below are invented.)
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from datetime import date, timedelta

import pytest

from app.pipeline.card_buttons import _lead_travellers, _lead_trip
from app.services import card_words, proactive

_OUT = (date.today() + timedelta(days=40)).isoformat()
_BACK = (date.today() + timedelta(days=47)).isoformat()


def _lead(**over) -> dict:
    return {"origin_code": "BOS", "destination_code": "MAD", "departure_date": _OUT, "return_date": _BACK,
            "passengers": 4, "children_count": 1, "infant_count": 0, **over}


def _line(lead: dict, lang=None) -> str:
    return proactive.trip_line(_lead_trip(lead), lang) or ""


def test_the_child_is_said_as_a_child():
    line = _line(_lead())
    assert "3 adults, 1 child" in line, line
    assert "4 adults" not in line
    text, buttons = card_words.before_you_go(line)
    assert "3 adults, 1 child" in text and [b["kind"] for b in buttons]


@pytest.mark.parametrize("lead,said", [
    (_lead(passengers=4, children_count=2, infant_count=0), "2 adults, 2 children"),
    (_lead(passengers=3, children_count=0, infant_count=1), "2 adults, 1 infant"),
    (_lead(passengers=5, children_count=2, infant_count=1), "2 adults, 2 children, 1 infant"),
])
def test_children_and_infants_each_by_their_name(lead, said):
    assert said in _line(lead), _line(lead)


def test_the_other_languages_say_them_too():
    assert "3 adultos, 1 niño" in _line(_lead(), "es"), _line(_lead(), "es")
    assert "3 adultes, 1 enfant" in _line(_lead(), "fr"), _line(_lead(), "fr")


@pytest.mark.parametrize("lead,said", [
    # The branch not taken: adults only, as it always read.
    (_lead(passengers=2, children_count=0, infant_count=0), "2 adults"),
    (_lead(passengers=2, children_count=None, infant_count=None), "2 adults"),
    (_lead(passengers=1, children_count=0, infant_count=0), "1 adult"),
    # Counts that do not add up are said as the one total, never as a guess: no adult left, an infant with no adult
    # of its own, a count that is no number.
    (_lead(passengers=2, children_count=2, infant_count=0), "2 adults"),
    (_lead(passengers=3, children_count=0, infant_count=2), "3 adults"),
    (_lead(passengers=3, children_count="1", infant_count=0), "3 adults"),
    (_lead(passengers=3, children_count=-1, infant_count=0), "3 adults"),
    # One count that cannot be read makes the other no better: the total alone (CodeRabbit #312).
    (_lead(passengers=4, children_count="1", infant_count=1), "4 adults"),
    (_lead(passengers=4, children_count=1, infant_count="1"), "4 adults"),
    (_lead(passengers=4, children_count=True, infant_count=1), "4 adults"),
    (_lead(passengers=4, children_count=1, infant_count=-1), "4 adults"),
])
def test_the_branch_not_taken_and_counts_that_do_not_add_up(lead, said):
    line = _line(lead)
    assert "child" not in line and "infant" not in line, line
    assert line.endswith(said), line


def test_the_split_itself():
    assert _lead_travellers(_lead()) == (3, 1, None)
    assert _lead_travellers(_lead(passengers=5, children_count=2, infant_count=1)) == (2, 2, 1)
    assert _lead_travellers(_lead(passengers=None)) == (None, None, None)
    assert _lead_travellers(_lead(passengers=True)) == (True, None, None)
    assert _lead_travellers({"passengers": 2}) == (2, None, None)
    assert _lead_travellers(_lead(passengers=4, children_count="1", infant_count=1)) == (4, None, None)
    # A count the lead does not hold is none of them, and the other is still said.
    assert _lead_travellers(_lead(passengers=4, children_count=None, infant_count=1)) == (3, None, 1)


def test_a_lead_without_a_destination_has_no_line_as_before():
    assert _lead_trip({"origin_code": "BOS", "passengers": 4, "children_count": 1}) is None
    assert _lead_trip(None) is None
