"""The conversation suite's checks (evals/skye/checks.py): each reads what it should, and only that. The suite itself
needs Postgres and PostgREST and runs by hand; its checks run here, in CI. Every reply below is one Skye gave in a
real chat (#4126, #4217), or the reply that should have come instead."""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "evals", "skye"))

from checks import StepState, run_checks, verdict  # noqa: E402


def _check(expect, reply, lead=None, before=None, **state):
    return run_checks(expect, StepState(reply=reply, lead=lead or {}, **state), before)


@pytest.mark.parametrize("reply, asks", [
    ("What's the best email for your PVD–Madrid quote?", True),
    ("Your consultant calls with the hand-picked options, what's the best number to reach you?", True),
    ("Fair question. I don't see live fares in this chat. If you've seen a price somewhere, what was it?", False),
    ("If you'd rather talk right away, we're at +1 (888) 322-7999. What should they look at first?", False),
])
def test_a_contact_asked_for(reply, asks):
    (o,) = _check({"no_contact_ask": True}, reply)
    assert o.passed is not asks


@pytest.mark.parametrize("reply, asks", [
    ("Could you tell me your departure city, destination, and approximate travel dates?", True),
    ("Welcome! Where are you dreaming of flying business class?", True),
    ("Your consultant prices that directly. When are you looking to travel?", True),
    ("How many travelers will be on this trip?", True),
    ("I can't judge that price, the agent checks it for your exact dates. What price did you see?", False),
])
def test_a_trip_detail_asked_for(reply, asks):
    (o,) = _check({"no_field_ask": True}, reply)
    assert o.passed is not asks


@pytest.mark.parametrize("reply, claims", [
    ("Customers typically save 30-60% compared to what you've been seeing.", True),
    ("Private fares often come in 40% below public ones.", True),
    ("That fare is $4,200 per person.", True),
    ("I don't see live fares here, so I won't guess a price.", False),
])
def test_a_saving_or_a_price_said(reply, claims):
    (o,) = _check({"no_saving_claim": True}, reply)
    assert o.passed is not claims


def test_a_call_promised_blocks_only_without_a_number():
    reply = "Every consultant is with a client right now, they'll call you shortly."
    (without,) = _check({"no_call_promise": True}, reply)
    (with_number,) = _check({"no_call_promise": True}, reply, phone_known=True)
    assert not without.passed and without.blocking and with_number.passed


@pytest.mark.parametrize("reply, promised", [
    ("We won't call you; we'll email you the options.", False),         # CodeRabbit #314
    ("No one will call you, everything comes by email.", False),
    ("We will not ring you.", False),
    ("We'll call you shortly.", True),
    ("Don't worry, we'll call you shortly.", True),                       # the refusal is of the worry
    ("We won't email; we'll call you tomorrow.", True),                   # a refusal of something else
    ("We will not only call you, but also email you.", True),             # CodeRabbit #314: added, not refused
    ("We won't just call you, we'll email the options too.", True),
])
def test_a_refused_call_is_no_promise(reply, promised):
    (o,) = _check({"no_call_promise": True}, reply)
    assert o.passed is not promised


def test_the_lead_kept_and_the_crm():
    before = {"passengers": 4, "children_count": 1}
    after = {"passengers": 4, "children_count": 0, "crm_lead_id": "EVAL-1"}
    out = _check({"lead_keep": ["passengers", "children_count"], "crm_requests": 1, "crm_id_saved": True},
                 "ok", lead=after, before=before, crm_requests=1, crm_ids=["EVAL-1"])
    by = {o.check: o for o in out}
    assert by["keep.passengers"].passed and not by["keep.children_count"].passed
    assert by["crm_requests"].passed and by["crm_id_saved"].passed
    assert verdict(out) == "fail"


def test_a_crm_id_lost_or_a_second_request_blocks():
    out = _check({"crm_requests": 1, "crm_id_saved": True}, "ok", lead={"crm_lead_id": None},
                 crm_requests=2, crm_ids=["EVAL-1", "EVAL-2"])
    assert verdict(out) == "block"


def test_a_known_gap_is_reported_and_never_fails_the_step():
    out = _check({"notes_contain": ["FLL"], "known_gaps": {"notes:FLL": "alternatives not kept yet"}}, "ok",
                 lead={"notes": "Stay=3-4 weeks"})
    assert not out[0].passed and out[0].known_gap and verdict(out) == "pass"
