"""A message made to make a pattern try every way to cut it never holds the worker that answers every chat (#301).

A sweep of the patterns this PR added, on text up to the 2000 characters a message may hold, found five that tried
far more than once: the polite words before "call me" (two runs side by side: "do do do … x" took 17 s), and four
with a space run between two optional parts (a tenth of a second a call: "first", a cabin beside another, a date
right before "return", a month before a year). Each now has one way to read a space run. The bounds are wide: a
call takes a few milliseconds now, and took seconds before.

Every address and date here is invented."""

import os
import sys
import time
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline import contact_capture  # noqa: E402
from app.pipeline import entity_extractor as ee  # noqa: E402

_RUN = " " * 1990


def _seconds(fn, times: int) -> float:
    started = time.perf_counter()
    for _ in range(times):
        fn()
    return time.perf_counter() - started


@pytest.mark.parametrize("tail", ["x", "x call me"])
def test_polite_words_before_the_ask_to_be_reached(tail):
    text = "ana@example.com, " + "do " * 600 + tail
    assert _seconds(lambda: contact_capture.name_beside_contact(text), 1) < 2.0


@pytest.mark.parametrize("text, name", [
    # The asks of #293 (test_client_name), read as before the change: who is asked, how politely, and how.
    ("Ana Popescu, call me on +40 721 000 000", "Ana Popescu"),
    ("Ana, could someone please call me at +40 721 000 000", "Ana"),
    ("Kindly text me at +40 721 000 000 - Ana", "Ana"),
    ("Ana, can you please do call me back on +40 721 000 000", "Ana"),
    ("Will, call me at +1 312 555 0100", "Will"),
    ("Ana Popescu ana@example.com just email me", "Ana Popescu"),
    ("Could Someone call me on +40 721 000 000", None),
    ("+40 721 000 000, you can reach me there, Ana", None),
])
def test_the_ask_to_be_reached_reads_as_before(text, name):
    assert contact_capture.name_beside_contact(text) == name


@pytest.mark.parametrize("name, fn, times", [
    ("first, then a space run", lambda: ee.read_cabin("first" + _RUN + "x"), 20),
    ("a cabin beside another", lambda: ee.read_cabin("business" + _RUN + "x first"), 100),
    # As _return_named_at calls it, right after each date (the date pattern itself is older than this PR).
    ("a date right before return", lambda: ee._RETURN_RIGHT_AFTER_RE.match("June 5" + _RUN + "x", 6), 20),
    ("a month before a year", lambda: ee.travel_period("May" + _RUN + "x", date(2026, 11, 30)), 50),
])
def test_a_space_run_between_two_optional_parts(name, fn, times):
    assert _seconds(fn, times) < 0.5, name


@pytest.mark.parametrize("text, expected", [
    ("first class please", "first"),
    ("first - cabin", "first"),
    ("business or first", "business"),
    ("business , first", "business"),
])
def test_the_cabin_reads_as_before(text, expected):
    assert ee.read_cabin(text)[0] == expected


def test_the_return_and_the_year_read_as_before():
    assert ee._return_named_at("June 6 - return").group(0) == "June 6"
    assert ee._return_named_at("June 6: for the return").group(0) == "June 6"
    assert ee._return_named_at("June 6, then July 1") is None
    assert ee.travel_period("in June , 2027", date(2026, 11, 30)) == "June 2027"
    assert ee.travel_period("in June 2027", date(2026, 11, 30)) == "June 2027"
