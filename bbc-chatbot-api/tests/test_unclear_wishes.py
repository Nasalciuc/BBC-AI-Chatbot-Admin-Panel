"""A wish said both ways is asked about, and a remark that would change the trip is asked about (#301, the audit of
16-30 Nov).

"No flat bed", answered to "Is there an airline you prefer, or anything else your consultant should keep in mind?",
reads as "no, a flat bed" or as "no flat bed": the reply said "Flat bed is a must, your consultant will filter to
airlines that offer fully flat beds". "I can buy London separate", answered to the question about the return, was
said back as a one-way trip. Both are asked about now, in a few words, before anything is noted or changed.

Every name and route here is invented, or a city pair from the prompt's own examples."""

import os
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai.prompts import build_conversational_prompt  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402
from app.pipeline.entity_extractor import needs_of, unclear_need  # noqa: E402

_ANYTHING_ELSE = {"role": "ai", "content": "Your consultant will test the surrounding dates. Is there an airline you "
                                           "prefer, or anything else your consultant should keep in mind?"}


def _in(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _dynamic(text: str) -> str:
    lead = {"origin_code": "LAX", "destination_code": "LHR", "departure_date": _in(40), "return_date": _in(60),
            "passengers": 1, "cabin_class": "business", "score": 60}
    _static, dynamic = build_conversational_prompt(
        "sales", VisitorInfo(email="ana@example.com"), lead=lead,
        history=[_ANYTHING_ELSE, {"role": "user", "content": text}], entities={"_raw_message": text},
    )
    return dynamic


@pytest.mark.parametrize("text, label", [
    ("No flat bed", "lie-flat seat"),
    ("no flat bed please", "lie-flat seat"),
    ("No lie flat.", "lie-flat seat"),
    ("no travel insurance", "travel insurance"),
    ("No aisle seat thanks", "aisle seat"),
])
def test_a_bare_no_in_front_of_a_wish_says_it_both_ways(text, label):
    assert unclear_need(text) == label
    assert needs_of(text) is None                   # nothing kept until the client says which


@pytest.mark.parametrize("text", [
    "No, flat bed please",                          # the comma: "no" answers the question, the bed is asked for
    "I don't need a flat bed",                      # said away, plainly
    "No flat bed needed",
    "No flat bed but a window seat",
    "no", "", None,
    "No flat bed for me on the way out, I sleep anyway on short legs",   # long: read as it is
])
def test_control_these_say_what_they_mean(text):
    assert unclear_need(text) is None


def test_the_reply_asks_which_and_claims_nothing():
    dynamic = _dynamic("No flat bed")
    assert 'This message: "no" in front of a wish (lie-flat seat) can mean either way.' in dynamic
    assert "do you need a lie-flat seat, or is a reclining seat okay?" in dynamic
    assert "Until they answer, it is neither noted nor a must." in dynamic


def test_control_a_wish_said_plainly_gets_no_such_line():
    dynamic = _dynamic("No, flat bed please")
    assert "can mean either way" not in dynamic
    assert needs_of("No, flat bed please") == "lie-flat seat"


def test_the_rule_for_a_remark_that_would_change_the_trip():
    static, _dynamic_part = build_conversational_prompt("sales", VisitorInfo())
    assert "A remark that would change the trip (a leg they will buy separately" in static
    assert "Never decide it for them." in static
    assert ('You: "Understood. So should your consultant price Atlanta to Paris one-way, or with a return from '
            'Paris?"') in static
