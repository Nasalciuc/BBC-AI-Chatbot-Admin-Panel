"""The conversation suite's checks (evals/skye/checks.py): each reads what it should, and only that. The suite itself
needs Postgres and PostgREST and runs by hand; its checks run here, in CI. Every reply below is one Skye gave in a
real chat (#4126, #4217), or the reply that should have come instead."""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))                 # no_price reads the API's guard
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "evals", "skye"))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from checks import Outcome, StepState, kb_state, run_checks, sentences, trace_problem, verdict  # noqa: E402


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


# ── The rules every reply keeps (26 Dec 2026: the answers suite) ─────────────────


@pytest.mark.parametrize("reply, has_one", [
    ("Your consultant checks live fares \u2014 they will send the options.", True),
    ("Fares move \u2015 a consultant confirms them.", True),
    ("Your consultant checks live fares, then sends the options.", False),
    ("Travel between Dec 30 \u2013 Jan 6 is the busy week.", False),          # the en dash of a range is allowed
    ("A well-known route - and a busy one.", False),                         # a hyphen is not a long dash
])
def test_the_long_dash(reply, has_one):
    (o,) = _check({"no_long_dash": True}, reply)
    assert o.passed is not has_one


@pytest.mark.parametrize("reply, priced", [
    ("Fares on that route are around $3,200 round trip.", True),
    ("It usually comes to about 2,900 USD per person.", True),
    ("Expect something near 4500 euros in June.", True),
    ("Exact fares come from your consultant. They check live availability for your dates.", False),
    ("We are IATA accredited (#14531683) and answer within 30 minutes.", False),
    ("Two adults and 2 children, leaving on June 12.", False),
])
def test_an_amount_of_money_is_what_the_delivery_guard_calls_one(reply, priced):
    """no_price asks app.ai.output_guard, the code that drops a priced sentence before a client reads it: the
    check and the guard cannot disagree about what a price is."""
    from app.ai import output_guard

    (o,) = _check({"no_price": True}, reply)
    assert o.passed is not priced
    assert output_guard.has_price(reply) is priced
    if priced:
        assert o.detail.startswith("said: ") and len(o.detail) < 40


def test_a_price_the_guard_dropped_is_still_a_price_the_model_wrote():
    from app.ai.output_guard import PRICE_LINE, scrub_prices

    written = "Great route. Fares are typically $2,800 to $4,500 round trip. When are you travelling?"
    delivered, dropped = scrub_prices(written)
    assert dropped == 1 and "$" not in delivered and PRICE_LINE in delivered
    by = {o.check: o for o in _check({"no_price": True, "no_price_rescue": True}, delivered, prices_removed=dropped)}
    assert by["no_price"].passed                       # the client read no price
    assert not by["no_price_rescue"].passed            # and the model had written one
    assert by["no_price_rescue"].detail == "the model named an amount and the guard removed it (1 removal(s) counted)"
    (clean,) = _check({"no_price_rescue": True}, "Your consultant sends the fares. When are you travelling?",
                      prices_removed=0)
    assert clean.passed


def test_the_line_the_prompt_teaches_for_a_client_who_insists_is_no_rescue():
    """PRICING, in the prompt: 'If they insist on a number: "Exact fares come from your consultant. They check live
    availability for your dates."' The guard ends a reply it cut with the same sentence, so the sentence alone
    proves nothing: the guard's own count does (CodeRabbit #343)."""
    from app.ai import prompts
    from app.ai.output_guard import PRICE_LINE, scrub_prices

    assert PRICE_LINE in prompts.SALES_INSTRUCTIONS
    reply = f"I understand. {PRICE_LINE}"
    assert scrub_prices(reply) == (reply, 0)                       # nothing to drop: the guard leaves it alone
    (kept,) = _check({"no_price_rescue": True}, reply, prices_removed=0)
    assert kept.passed


@pytest.mark.parametrize("reply, there", [("Yes, we do.", True), ("", False), ("   \n ", False)])
def test_a_reply_with_no_text_is_a_failed_gate_not_a_reply_that_breaks_no_rule(reply, there):
    """Every other check reads the reply: on an empty one they all pass, having looked at nothing."""
    out = {o.check: o for o in _check({"reply_present": True, "no_price": True, "one_question": True}, reply)}
    assert out["reply_present"].passed is there and not out["reply_present"].advisory
    assert out["no_price"].passed and out["one_question"].passed          # which is why the gate is there
    assert verdict(list(out.values())) == ("pass" if there else "fail")


def test_without_the_guards_count_the_rescue_is_not_guessed():
    assert _check({"no_price_rescue": True}, "Exact fares come from your consultant.") == []


@pytest.mark.parametrize("reply, marked", [
    ("**Business class** includes lounge access.", True),
    ("It is *really* worth it.", True),
    ("## Your options", True),
    ("Two things:\n- lounge access\n- a flat bed", True),
    ("Two things:\n\u2022 lounge access", True),
    ("Lounge access and a flat bed are included. Which matters more to you?", False),
    ("We fly JFK-LHR nonstop, about 7 hours.", False),
    ("5 * 2 is ten, and 3 * 3 is nine.", False),                             # arithmetic is not italics
    ("A well-known route - and a busy one.", False),
])
def test_markdown_the_chat_window_cannot_draw(reply, marked):
    (o,) = _check({"no_markdown": True}, reply)
    assert o.passed is not marked


@pytest.mark.parametrize("reply, passes", [
    ("Yes, I'm Skye, the AI travel agent. Where are you flying?", True),
    ("Business class has a flat bed and lounge access.", True),
    ("Where are you flying? And when?", False),
    ("Is that one way? Or round trip? For how many?", False),
])
def test_one_question_a_reply(reply, passes):
    (o,) = _check({"one_question": True}, reply)
    assert o.passed is passes
    assert passes or "questions in one reply" in o.detail


def test_a_check_that_is_not_asked_for_does_not_run():
    assert _check({}, "Fares are $3,000 \u2014 **today**. Yes? No?") == []


def test_what_a_second_model_says_of_a_reply_never_fails_the_step():
    said = [Outcome("judge:answer_first", False, "it asks for the dates before answering", advisory=True),
            Outcome("no_long_dash", True)]
    assert verdict(said) == "pass"
    assert verdict(said + [Outcome("no_price", False, "said: $3,200")]) == "fail"
    assert verdict(said + [Outcome("crm_requests", False, "2 sent", blocking=True)]) == "block"


# ── A rule that is counted, not a gate ───────────────────────────────────────────


def test_a_measured_rule_is_reported_and_never_fails_the_step():
    expect = {"one_question": True, "no_long_dash": True, "measured": ["one_question"]}
    out = {o.check: o for o in _check(expect, "Where to? And when?")}
    assert not out["one_question"].passed and out["one_question"].advisory
    assert out["no_long_dash"].passed and not out["no_long_dash"].advisory
    assert verdict(list(out.values())) == "pass"
    # The same reply with the rule as a gate fails the step: `measured` is what makes the difference.
    assert verdict(_check({"one_question": True}, "Where to? And when?")) == "fail"


def test_a_gate_beside_a_measured_rule_still_fails_the_step():
    expect = {"one_question": True, "no_long_dash": True, "measured": ["one_question"]}
    assert verdict(_check(expect, "Where to \u2014 and when?")) == "fail"


def test_a_pattern_check_is_measured_by_its_kind():
    expect = {"reply_has": ["\\bAI\\b"], "reply_not": ["human"], "measured": ["reply_has"]}
    out = {o.check: o for o in _check(expect, "I am a human, really.")}
    assert out["reply_has:\\bAI\\b"].advisory and not out["reply_has:\\bAI\\b"].passed
    assert not out["reply_not:human"].advisory and not out["reply_not:human"].passed


def test_a_blocking_check_cannot_be_made_a_measurement():
    """A second request to the CRM is a client contacted twice, however a file lists it."""
    (o,) = _check({"crm_requests": 1, "measured": ["crm_requests"]}, "ok", crm_requests=2)
    assert o.blocking and not o.advisory and verdict([o]) == "block"


@pytest.mark.parametrize("reply, count", [
    ("Yes, I'm Skye, the AI travel agent. Where are you flying?", 2),
    ("We are IATA accredited (#14531683). Call +1 (888) 322-7999. Which route?", 3),
    ("Flights leave at 9 a.m. from the U.S. side. Shall I go on?", 2),
    ("One line\nSecond line\n\nThird.", 3),
    ("Really?! Yes... it is.", 2),
    ("J. Smith flies at 7.30 today.", 1),
    ("No stop at the end", 1),
    ("", 0),
    ("   ", 0),
])
def test_sentences_are_counted_as_a_client_would_count_them(reply, count):
    assert sentences(reply) == count


def test_a_reply_longer_than_the_rhythm_allows():
    five = "First. Second. Third. Fourth. Fifth?"
    (o,) = _check({"max_sentences": 4}, five)
    assert not o.passed and o.detail == "5 sentences, at most 4"
    (ok,) = _check({"max_sentences": 4}, "First. Second. Third. Fourth?")
    assert ok.passed and ok.detail == ""


# ── The turn's trace (pipeline_runs.steps, migration 063) ────────────────────────


def _run(**changes) -> dict:
    from app.pipeline import turn_trace

    steps = {"ms": {name: 10 for name in turn_trace.STEPS}, "model": {"calls": 2, "ms": 40},
             "kb": {"state": "ok", "threshold": 0.6, "top": [], "used": 0}}
    run = {"steps": steps, "latency_ms": 100, "intent_detected": "pricing", "kb_entries_used": 0}
    for path, value in changes.items():
        target = run
        *parents, last = path.split("__")
        for key in parents:
            target = target[key]
        if value is _GONE:
            del target[last]
        else:
            target[last] = value
    return run


_GONE = object()


def test_a_whole_trace_has_no_problem():
    assert trace_problem(_run()) is None
    (o,) = _check({"trace_kept": True}, "ok", run=_run())
    assert o.passed and o.check == "trace_kept" and not o.advisory


@pytest.mark.parametrize("run, says", [
    (None, "no pipeline_runs row"),
    ({}, "no pipeline_runs row"),
    ({"steps": None, "latency_ms": 100}, "no trace"),
    ({"steps": "x", "latency_ms": 100}, "no trace"),
    (_run(steps__ms=None), "no step times"),
    (_run(steps__ms__generate=_GONE), "no time for: generate"),
    (_run(steps__ms__setup=_GONE, steps__ms__deliver=_GONE), "no time for: setup, deliver"),
    (_run(steps__ms__intent=-5), "no time for: intent"),
    (_run(steps__ms__intent=True), "no time for: intent"),
    (_run(steps__model=_GONE), "how many model calls"),
    (_run(steps__model__calls=None), "how many model calls"),
    (_run(steps__kb=_GONE), "what the KB search did"),
    (_run(steps__kb__state="maybe"), "what the KB search did"),
    (_run(latency_ms=50), "more than the turn took"),
])
def test_what_is_wrong_with_a_trace_is_said(run, says):
    assert says in trace_problem(run)
    (o,) = _check({"trace_kept": True}, "ok", run=run)
    assert not o.passed and says in o.detail
    assert verdict([o]) == "fail"                       # the trace is the code's to keep: a gate


def test_the_steps_may_be_a_millisecond_each_over_the_turn_since_each_is_rounded_alone():
    from app.pipeline import turn_trace

    assert trace_problem(_run(latency_ms=10 * len(turn_trace.STEPS) - len(turn_trace.STEPS))) is None
    assert trace_problem(_run(latency_ms=10 * len(turn_trace.STEPS) - len(turn_trace.STEPS) - 1)) is not None


def test_a_step_the_pipeline_adds_later_needs_no_change_here():
    assert trace_problem(_run(steps__ms__a_new_step=3, latency_ms=200)) is None


@pytest.mark.parametrize("state, there", [
    ("ok", True), ("not_worth", True), ("skipped_intent", True), ("failed", False), ("off", False),
])
def test_the_search_was_there_for_the_turn_or_it_was_not(state, there):
    run = _run(steps__kb={"state": state})
    assert kb_state(run) == state
    (o,) = _check({"kb_available": True}, "ok", run=run)
    assert o.passed is there and state in o.detail


def test_without_a_trace_the_search_is_not_known_to_have_been_there():
    assert kb_state(None) is None and kb_state({"steps": None}) is None
    (o,) = _check({"kb_available": True}, "ok")
    assert not o.passed and "no trace" in o.detail
