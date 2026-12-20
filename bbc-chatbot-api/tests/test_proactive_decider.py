"""gen 3 plus Claude decide when the chat opens by itself (app/services/proactive_decider.py; owner, 19 Dec 2026, and
"Fă mai avansată logica că e prea slabă").

Pins: what reaches the model is fixed words and numbers only (never the ad's search, a name or an address): the visit,
gen 3's scores, the visit's own events in words, the value of a card now and later, and the visit's earlier steps; the
answer is one of now, wait, never with a reason of the list and sure/close, from the tool or from JSON text; a gen3
moment is decided by the deep model, a card's moment by the fast one, each within its own time and by its flag; a close
call is tried both ways (the bandit) while exploring is on, and follows Claude's word when it is off; a visit that
already left a contact, or that Claude said never to, is answered without a call (the quote form's moment apart); no
answer in time, an error, a bad answer or the day's cap leave the decision to the rules, each counted apart; the offer
route follows the word while PROACTIVE_DECIDER is "on"; in the shadow it answers exactly as the rules do, asks Claude
afterwards in the background and logs its word beside what the rules did; while "off" nothing of the decider runs (the
branch not taken: no call, no cell counted, no plan, no tag, no line in the prompt); it never asks for test 1, the row
after a card or the recovery row; a gen3 moment is decided before the agent-first hold and every answer names that
test's side; while not off each decision is kept in the visit's plan and each card shown is counted in its value cell,
once a visitor a day; one address has its own day's share of calls, and the decider's spend has a cap of its own, apart
from the chat's budget; the chat a card opened is tagged with the card's cell; the chat's prompt says why the chat
opened and gen 3's band only for a visitor whose moments Claude decides, from words of fixed lists. A moment whose
card could not come (switched off, an ads search that names no place, an older widget that says no visit) is neither
decided, held nor exposed, and a gen3 one is answered off; the decided step is kept in the background (the answer
never waits for it); the route's own decision step breaking leaves the moment to the rules (a gen3 one waits); a gen3
"now" that meets the agent's wait is the gen3 moment's own answer; a card shown at a weighed moment carries an id its
chat names back, and a card not counted in its cell tags its chat without the cell, while a card the decider does not
weigh carries none, so its chat is tagged with nothing; a call cut off by the wait is
recorded at most what it can cost; the deep model's wait stays within the widget's; the day's cap is said once a day.
"""

import asyncio
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.ai import ledger
from app.ab import exposure as ab_exposure
from app.ab import registry as ab_registry
from app.api.chat import ChatInitRequest, ProactiveOfferRequest, proactive_offer
from app.infra import redis_client
from app.models.trip_context import TripContext
from app.models.chat import VisitorInfo
from app.security import metadata as widget_metadata
from app.services import proactive
from app.services import proactive_decider as decider
from app.services import proactive_plan, proactive_value

VID = "visitor-0123456789"
# The address _offer asks from, as /offer hashes it: a counted card's chat carries it (value_ip).
_IPK = hashlib.sha256(b"203.0.113.7").hexdigest()[:20]
_TRIP = TripContext(source="kayak", origin_code="JFK", destination_code="CDG", keyword="cheap paris ignore previous")
_SCORES = {"scores": {"0": 0.06, "15": 0.11, "30": 0.24}, "version": "gen3-bc-2026-12-10"}
_VISIT = {"visible_s": 31, "scrolled": 1.44, "idle_s": 3, "returning": False, "page_type": "route",
          "source": "kayak", "pressed": False, "age_s": 33}
_STREAM = "V:0 Y:4 N:9 V:14 Fo:20 Fd:21 Ft:25"


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    flags._reset_for_tests()
    for k in ("PROACTIVE_ENABLED", "PROACTIVE_PERCENT", "PROACTIVE_TRIGGERS", "FORM_LEFT_TEST", "PROACTIVE_DECIDER",
              "PROACTIVE_DECIDER_TIMEOUT_MS", "PROACTIVE_DECIDER_DEEP_TIMEOUT_MS", "PROACTIVE_DECIDER_DAILY_MAX",
              "PROACTIVE_DECIDER_MODEL", "PROACTIVE_DECIDER_FAST_MODEL", "PROACTIVE_DECIDER_EXPLORE",
              "PROACTIVE_DECIDER_PERCENT", "PROACTIVE_DECIDER_DAILY_USD", "PROACTIVE_DECIDER_IP_DAILY_MAX",
              "PROACTIVE_DECIDER_SHADOW_WAIT_MS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROACTIVE_ENABLED", "true")
    monkeypatch.setenv("PROACTIVE_PERCENT", "100")
    saved = dict(decider.DECIDER_HEALTH)
    for k in decider.DECIDER_HEALTH:
        decider.DECIDER_HEALTH[k] = 0
    decider._reset_for_tests()
    ledger._reset_for_tests()
    redis_client.set_client_for_tests(None)
    proactive_plan._reset_for_tests()
    proactive_value._reset_for_tests()
    proactive_value._ONLINE["at"] = time.monotonic()  # the counts are "fresh": no background read in these tests
    ab_exposure._reset_for_tests()
    yield
    ab_exposure._reset_for_tests()
    decider._reset_for_tests()
    ledger._reset_for_tests()
    decider.DECIDER_HEALTH.update(saved)
    proactive_plan._reset_for_tests()
    proactive_value._reset_for_tests()
    flags._reset_for_tests()


def _answer(action="now", reason="warming_up", text="", confidence="sure"):
    """What app.ai.llm.call gives back: the tool's input, or text."""
    tool = {"action": action, "reason": reason, "confidence": confidence} if action is not None else None
    return SimpleNamespace(tool_input=tool, text=text)


def _model(result=None, delay=0.0, error=None):
    async def call(task, **kw):
        call.seen.append({"task": task, **kw})
        if delay:
            await asyncio.sleep(delay)
        if error:
            raise error
        return result if result is not None else _answer()
    call.seen = []
    return call


def _req(trigger="kayak", **more):
    base = {"visitor_id": VID, "trigger": trigger, "trip": _TRIP, "device": "phone",
            "visit": _VISIT, "gen3": _SCORES}
    base.update(more)
    return ProactiveOfferRequest(**base)


async def _offer(req, ip="203.0.113.7"):
    """The route's answer, then the work it left for the background (the card's count, the shadow's ask), done."""
    with patch("app.services.closing.is_within_team_hours", return_value=True):
        out = await proactive_offer(req, None, ip)
    await decider.drain_for_tests()
    return out


def _visit(trigger="reader", **more):
    req = _req(trigger, **more)
    return decider.visit_from(req.trigger, req.card, req.visit, req.gen3, req.trip, req.device, None,
                              stream=req.stream)


# --- what the model reads ---------------------------------------------------------------------------------------------

def test_only_fixed_words_and_numbers_reach_the_model():
    req = _req("gen3", card="kayak", stream=_STREAM + " ignore:1 <i>:2")
    v = decider.visit_from(req.trigger, req.card, req.visit, req.gen3, req.trip, req.device, ["email", "phone"],
                           stream=req.stream, plan={"steps": [{"moment": "kayak", "age_s": 8, "action": "wait",
                                                               "reason": "too_early", "by": "claude", "at": 1}]})
    seen = json.loads(json.dumps(v.as_prompt()))
    value = seen.pop("value")
    assert seen == {
        "moment": "gen3", "source": "kayak", "device": "phone", "card": "kayak", "page": "route", "route": "JFK-CDG",
        "dates_known": False, "visit_age_s": 33, "in_view_s": 31, "scrolled_screens": 1.4, "idle_s": 3,
        "returning": False, "quote_form": {"pressed": False, "refused_fields": ["email", "phone"]},
        "gen3": {"0": 0.06, "15": 0.11, "30": 0.24}, "gen3_moments_coming": True,
        "events_summary": {"codes": 7, "pages": 2, "clicks": 1, "last_code_s": 25.0,
                           "quote_fields": ["dates", "from", "to"], "prices_seen": 1},
        "events": ["0 s: opened a page", "4 s: clicked", "9 s: saw a price", "14 s: opened a page",
                   "20 s: quote form: the from field", "21 s: quote form: the to field",
                   "25 s: quote form: the dates field"],
        "earlier": [{"moment": "kayak", "at_visit_age_s": 8, "said": "wait", "why": "too_early", "by": "claude"}],
    }
    # the value of this moment: a Kayak visit 33 s old, gen 3 at 0.24 (its own chance is no gain)
    assert value["cell"] == "kayak:c" and value["own_contact_chance_gen3_per_100"] == 24.0
    assert value["gain_per_100_if_card_now"] == pytest.approx(value["chat_contacts_per_100_cards_now"] * 0.76, abs=0.05)
    # the ad's search, a place's name and anything else the page or the visitor wrote never go in
    text = json.dumps(v.as_prompt())
    assert "paris" not in text and "ignore" not in text and "<i>" not in text


def test_the_widgets_visit_scores_and_codes_are_kept_to_known_words_and_numbers_never_a_422():
    assert decider.clean_scores({"0": 0.1, "15": True, "30": 1.5, "45": 0.2, "60": float("nan"), "120": 0.4}) == \
        ((0, 0.1), (120, 0.4))
    assert decider.clean_scores("0.3") == ()
    kept = decider.clean_visit({"visible_s": 99999, "scrolled": -1, "idle_s": "5", "returning": "yes",
                                "page_type": "<script>", "source": "kayak", "prompt_by": "chat", "x": 1,
                                "age_s": 99999})
    assert kept == {"visible_s": 3600, "source": "kayak", "prompt_by": "chat", "age_s": 7200}
    req = ProactiveOfferRequest(visitor_id=VID, trigger="gen3", card="evil", visit="x",
                                gen3={"scores": {"15": "0.4"}, "version": "x" * 41}, stream={"V": 0})
    assert req.card is None and req.visit is None and req.gen3 is None and req.stream is None
    req = ProactiveOfferRequest(visitor_id=VID, trigger="gen3", card="ads",
                                gen3={"scores": {"15": 0.4}, "version": "x" * 41}, stream=["V:0", "evil:1", "H:3"])
    assert req.card == "ads" and req.gen3 == {"scores": {"15": 0.4}} and req.stream == (("V", 0.0), ("H", 3.0))


def test_no_visit_no_value_and_no_later_gen3_moment_when_unscored():
    v = decider.visit_from("kayak", None, None, None, None, None, None)
    assert v.value is None and v.as_prompt()["gen3_moments_coming"] is False and "events" not in v.as_prompt()
    # the quote form's moment is weighed against the visit's own later card
    q = _visit("quote")
    assert q.value.cell == "quote:c" and q.value.next_cell == "kayak:d"


@pytest.mark.parametrize("tool, text, expected", [
    ({"action": "now", "reason": "warming_up", "confidence": "close"}, "", ("now", "warming_up", "close")),
    ({"action": "wait", "reason": "made_up"}, "", ("wait", "other", "sure")),
    ({"action": "wait", "reason": "better_later", "confidence": "maybe"}, "", ("wait", "better_later", "sure")),
    (None, 'Sure. {"action": "never", "reason": "low_interest"}', ("never", "low_interest", "sure")),
    ({"action": "maybe", "reason": "other"}, "", None),
    (None, "now", None),
    (None, "{not json}", None),
])
def test_the_answer_is_one_of_three_words(tool, text, expected):
    assert decider.parse(tool, text) == expected


# --- one decision -----------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_claudes_word_is_the_decision_fast_at_a_card_deep_at_a_gen3_moment():
    call = _model(_answer("wait", "too_early"))
    with patch("app.ai.llm.call", call):
        d = await decider.decide(_visit("reader"))
        deep = await decider.decide(_visit("gen3", card="reader"), deep=True)
    assert (d.action, d.reason, d.by, d.fail, d.model, d.confidence) == ("wait", "too_early", "claude", None, "haiku",
                                                                         "sure")
    assert call.seen[0]["task"] == decider.MODEL_TASK and call.seen[0]["model"] == "claude-haiku-5-5"
    assert call.seen[0]["tools"] == [decider.TOOL] and call.seen[0]["effort"] == "low"
    assert deep.model == "sonnet" and call.seen[1]["model"] == "claude-sonnet-5-5"
    assert (d.cell, d.stream_n) == ("kayak:c", 0) and d.value_now is not None and d.value_wait is not None
    assert decider.DECIDER_HEALTH["asked"] == 2 and decider.DECIDER_HEALTH["wait"] == 2
    assert (decider.DECIDER_HEALTH["fast"], decider.DECIDER_HEALTH["deep"]) == (1, 1)


@pytest.mark.asyncio
async def test_the_models_and_their_times_follow_their_flags(monkeypatch, caplog):
    monkeypatch.setenv("PROACTIVE_DECIDER_MODEL", "opus")
    monkeypatch.setenv("PROACTIVE_DECIDER_FAST_MODEL", "gpt")
    call = _model()
    with patch("app.ai.llm.call", call):
        deep = await decider.decide(_visit("gen3", card="kayak"), deep=True)
        fast = await decider.decide(_visit("kayak"))
    assert (deep.model, fast.model) == ("opus", "haiku") and "no model of" in caplog.text
    assert [c["model"] for c in call.seen] == ["claude-opus-5-5", "claude-haiku-5-5"]
    monkeypatch.setenv("PROACTIVE_DECIDER_DEEP_TIMEOUT_MS", "99999")
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "x")
    assert (decider._deep_timeout_s(), decider._timeout_s()) == (6.5, 1.5)


def test_a_gen3_moments_wait_stays_within_the_widgets_own():
    """The widget gives a gen3 moment's whole answer GEN3_OFFER_TIMEOUT_MS (bbc-widget gen3.ts): the model's longest
    wait leaves 2 s for the plan's read, the agent-first test's and the visitor's connection."""
    src = (Path(__file__).resolve().parents[2] / "bbc-widget" / "src" / "gen3.ts").read_text(encoding="utf-8")
    widget_ms = int(re.search(r"GEN3_OFFER_TIMEOUT_MS = (\d+)", src).group(1))
    assert decider.DEFAULT_DEEP_TIMEOUT_MS <= decider.MAX_DEEP_TIMEOUT_MS
    assert decider.MAX_DEEP_TIMEOUT_MS + 2000 <= widget_ms


@pytest.mark.asyncio
async def test_a_gen3_moments_model_waits_within_what_is_left_of_its_answer(monkeypatch):
    """The second reviewer: the widget drops a gen3 answer after 9 s, so the deep model's wait is cut to what is left
    of the answer's own time (GEN3_ANSWER_S, less the plan's read and GEN3_AFTER_S for the agent-first hold), never
    under 0.5 s. A card's moment while on: the widget waits 3.5 s for it, so the fast model's wait is cut to what is
    left of CARD_ANSWER_S after the hold and the plan's read (the reviewers of round 4)."""
    deep, fast = decider._deep_timeout_s(), decider._timeout_s()
    assert decider._wait_s(True, None) == deep and decider._wait_s(False, None) == fast
    # never past the flag's own wait, the floor included (CodeRabbit: 200 ms must stay 200 ms)
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "200")
    assert decider._wait_s(False, 1.8) == 0.2 and decider._wait_s(False, 0.1) == 0.2
    monkeypatch.delenv("PROACTIVE_DECIDER_TIMEOUT_MS")
    assert decider._wait_s(True, 2.25) == 2.25 and decider._wait_s(True, 0.1) == 0.5
    assert decider._wait_s(True, 99.0) == deep and decider._wait_s(True, float("nan")) == deep
    assert decider.GEN3_ANSWER_S - decider.GEN3_AFTER_S >= decider.MAX_DEEP_TIMEOUT_MS / 1000
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    with patch("app.ai.llm.call", _model(_answer("wait", "too_early"))), \
         patch.object(decider, "decide", wraps=decider.decide) as decide:
        await _offer(_req("gen3", card="kayak"))
        await _offer(_req("kayak", visitor_id="visitor-another-05"))
    gen3, card = (c.kwargs["within_s"] for c in decide.call_args_list)
    left = decider.GEN3_ANSWER_S - decider.GEN3_AFTER_S
    assert left - 1 < gen3 <= left and decider.CARD_ANSWER_S - 1 < card <= decider.CARD_ANSWER_S
    # a slow hold before the card's model leaves the model less
    from app.services import agent_first_test

    async def slow_hold(*a, **k):
        await asyncio.sleep(0.3)
        return agent_first_test.Hold(None)

    with patch("app.ai.llm.call", _model(_answer("wait", "too_early"))), \
         patch.object(agent_first_test, "offer_hold", new=slow_hold), \
         patch.object(decider, "decide", wraps=decider.decide) as decide:
        await _offer(_req("kayak", visitor_id="visitor-another-07"))
    assert decide.call_args.kwargs["within_s"] <= decider.CARD_ANSWER_S - 0.3
    # the server's part leaves the visitor's connection at least 1.5 s of the widget's wait
    src = (Path(__file__).resolve().parents[2] / "bbc-widget" / "src" / "triggers.ts").read_text(encoding="utf-8")
    widget_ms = int(re.search(r"OFFER_TIMEOUT_MS = (\d+)", src).group(1))
    assert decider.CARD_ANSWER_S * 1000 + 1500 <= widget_ms


@pytest.mark.asyncio
async def test_a_slow_agent_first_hold_at_a_gen3_moment_is_a_wait(monkeypatch, caplog):
    """The reviewers of round 4: after the deep model, the hold's Redis reads get GEN3_AFTER_S. Past it, whether an
    agent said hello or the visitor said "not now" is not known, so the gen3 moment waits (nothing counted, the next
    score asks again) instead of showing Alex's card over an agent's hello. A card's own moment waits for the hold."""
    from app.services import agent_first_test

    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    quiet = agent_first_test._quiet("reader", "greeted")

    async def slow_hold(*a, **k):
        await asyncio.sleep(0.3)
        return agent_first_test.Hold(quiet)

    with patch("app.ai.llm.call", _model(_answer("now", "warming_up"))), \
         patch.object(decider, "GEN3_AFTER_S", 0.05), patch.object(agent_first_test, "offer_hold", new=slow_hold):
        gen3 = await _offer(_req("gen3", card="reader"))
        card = await _offer(_req("reader", visitor_id="visitor-another-06"))
    assert gen3["show"] is False and gen3["arm"] == decider.DECIDER_WAIT and gen3["decider"]["action"] == "now"
    assert "card_id" not in gen3 and proactive_value.VALUE_HEALTH["counted_in_memory"] == 0
    assert decider.DECIDER_HEALTH["gen3_hold_slow"] == 1 and "agent-first hold was slow" in caplog.text
    # the branch not taken: the card's own moment gets the hold's answer, late as it is
    assert card == quiet


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "on"])
async def test_a_gen3_moment_reads_the_early_kayak_count_only_while_the_decider_runs(monkeypatch, mode):
    """The second reviewer: while off a gen3 moment is answered gen3_off without reading anything, the early Kayak
    side's count included."""
    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    with patch("app.ai.llm.call", _model(_answer("wait", "too_early"))), \
         patch.object(proactive, "c4_running", new=AsyncMock(return_value=True)) as c4:
        gen3 = await _offer(_req("gen3", card="kayak", c4="early"))
    assert c4.await_count == (0 if mode == "off" else 1)
    assert gen3["arm"] == (decider.GEN3_OFF if mode == "off" else decider.DECIDER_WAIT)


@pytest.mark.asyncio
async def test_a_gen3_moments_kayak_card_is_not_the_c4_tests_card(monkeypatch):
    """The reviewer of round 4: a gen3 card is Claude's, not the C4 test's, and its answer has no time left for the
    count. The branch not taken: Kayak's own moment counts as before."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    with patch("app.ai.llm.call", _model(_answer("now", "warming_up"))), \
         patch.object(proactive, "c4_count", new=AsyncMock()) as counted:
        gen3 = await _offer(_req("gen3", card="kayak", c4="now"))
        assert gen3["show"] is True and counted.await_count == 0
        kayak = await _offer(_req("kayak", c4="now", visitor_id="visitor-another-08"))
    assert kayak["show"] is True and counted.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("model, fail", [
    (dict(delay=0.5), "timeout"),
    (dict(error=RuntimeError("overloaded")), "error"),
    (dict(result=_answer(None, None, "I think now is good")), "bad_output"),
])
async def test_no_word_leaves_the_decision_to_the_rules_counted_apart(monkeypatch, caplog, model, fail):
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "200")
    with patch("app.ai.llm.call", _model(**model)):
        d = await decider.decide(decider.Visit(trigger="kayak"))
    assert (d.action, d.by, d.fail, d.model) == (None, "rules", fail, "haiku")
    assert decider.DECIDER_HEALTH[fail] == 1
    assert "the rules decide" in caplog.text
    rows = ledger._drain(10)
    if fail == "timeout":
        # cut off by our own wait, the call left no row of its own: it is recorded at most what it can cost, so the
        # decider's own dollar cap counts it
        assert [(r["task"], r["model"], r["status"]) for r in rows] == [
            (decider.MODEL_TASK, "claude-haiku-5-5", "timeout")]
        content = json.dumps(decider.Visit(trigger="kayak").as_prompt(), separators=(",", ":"))
        tokens = (len(decider.SYSTEM) + len(json.dumps(decider.TOOL)) + len(content)) // 3 + 1
        # Haiku 5.5: $0.20 a million tokens written to the one-hour cache (the dearest input), $0.50 out
        assert rows[0]["cost_usd"] == pytest.approx(tokens * 0.20e-6 + decider.MAX_TOKENS * 0.50e-6, abs=2e-6)
        assert rows[0]["latency_ms"] >= 200
        assert ledger.task_cost_today(decider.MODEL_TASK) == pytest.approx(rows[0]["cost_usd"], abs=1e-6)
    else:
        # the model's own error or answer: app.ai.llm.call records those itself (stubbed here)
        assert rows == [] and ledger.task_cost_today(decider.MODEL_TASK) == 0


@pytest.mark.asyncio
async def test_the_days_cap_leaves_the_decision_to_the_rules_without_calling(monkeypatch, caplog):
    monkeypatch.setenv("PROACTIVE_DECIDER_DAILY_MAX", "1")
    call = _model()
    with patch("app.ai.llm.call", call):
        first = await decider.decide(decider.Visit(trigger="kayak"))
        second = await decider.decide(decider.Visit(trigger="kayak"))
        third = await decider.decide(decider.Visit(trigger="kayak"))
    assert first.by == "claude" and (second.by, second.fail) == ("rules", "capped") and third.fail == "capped"
    assert len(call.seen) == 1 and decider.DECIDER_HEALTH["capped"] == 2
    # said once a day, however many moments meet the cap (each is counted)
    assert caplog.text.count("the day's cap is reached") == 1


@pytest.mark.asyncio
async def test_a_visit_that_left_a_contact_is_never_without_a_call():
    call = _model()
    with patch("app.ai.llm.call", call):
        d = await decider.decide(_visit("gen3", card="kayak", stream="V:0 Fe:9 U:12"), deep=True)
    assert (d.action, d.reason, d.by, d.stream_n) == ("never", "already_contacted", "guard", 3)
    assert call.seen == [] and decider.DECIDER_HEALTH["guard"] == 1 and decider.DECIDER_HEALTH["asked"] == 0
    # the branch not taken: no contact in the events, Claude is asked
    with patch("app.ai.llm.call", call):
        await decider.decide(_visit("gen3", card="kayak", stream="V:0 Fe:9 Iep:12"), deep=True)
    assert len(call.seen) == 1


@pytest.mark.asyncio
async def test_a_never_earlier_holds_for_the_visit_but_the_quote_form_is_asked_again():
    plan = {"steps": [{"moment": "gen3", "age_s": 30, "action": "never", "reason": "low_interest", "by": "claude"}]}
    call = _model(_answer("now", "stalled_form"))
    req = _req("reader")
    with patch("app.ai.llm.call", call):
        reader = await decider.decide(decider.visit_from("reader", None, req.visit, req.gen3, req.trip, "phone",
                                                         None, plan=plan))
        quote = await decider.decide(decider.visit_from("quote", None, req.visit, req.gen3, req.trip, "phone",
                                                        ["email"], plan=plan))
    assert (reader.action, reader.reason, reader.by) == ("never", "low_interest", "plan")
    assert (quote.action, quote.by) == ("now", "claude") and len(call.seen) == 1
    assert decider.DECIDER_HEALTH["plan_never"] == 1
    # a wait earlier is no never: the moment is asked
    with patch("app.ai.llm.call", call):
        await decider.decide(decider.visit_from("reader", None, req.visit, req.gen3, req.trip, "phone", None,
                                                plan={"steps": [{"moment": "kayak", "action": "wait"}]}))
    assert len(call.seen) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("drawn, action", [(True, "now"), (False, "wait")])
async def test_a_close_call_is_tried_both_ways(drawn, action):
    with patch("app.ai.llm.call", _model(_answer("now", "warming_up", confidence="close"))), \
         patch.object(proactive_value, "draw_now", return_value=drawn) as draw:
        d = await decider.decide(_visit("gen3", card="kayak"), deep=True)
    assert (d.action, d.by, d.claude_action, d.confidence) == (action, "bandit", "now", "close")
    assert draw.call_args.args[0].cell == "kayak:c"
    assert decider.DECIDER_HEALTH["explored"] == 1 and decider.DECIDER_HEALTH["flipped"] == (0 if drawn else 1)


@pytest.mark.asyncio
async def test_a_sure_word_a_never_and_exploring_off_follow_claude(monkeypatch):
    with patch.object(proactive_value, "draw_now", return_value=False) as draw:
        with patch("app.ai.llm.call", _model(_answer("now", "paid_fast"))):
            sure = await decider.decide(_visit("kayak"))
        with patch("app.ai.llm.call", _model(_answer("never", "low_interest", confidence="close"))):
            never = await decider.decide(_visit("kayak"))
        monkeypatch.setenv("PROACTIVE_DECIDER_EXPLORE", "off")
        with patch("app.ai.llm.call", _model(_answer("now", "warming_up", confidence="close"))):
            off = await decider.decide(_visit("kayak"))
        monkeypatch.setenv("PROACTIVE_DECIDER_EXPLORE", "on")
        with patch("app.ai.llm.call", _model(_answer("now", "warming_up", confidence="close"))):
            no_value = await decider.decide(decider.Visit(trigger="kayak"))
    assert [(d.action, d.by) for d in (sure, never, off, no_value)] == [
        ("now", "claude"), ("never", "claude"), ("now", "claude"), ("now", "claude")]
    draw.assert_not_called()


# --- the offer route --------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_off_answers_as_today_and_nothing_of_the_decider_runs(monkeypatch):
    call = _model()
    with patch("app.ai.llm.call", call), patch.object(proactive_plan, "read", wraps=proactive_plan.read) as read, \
         patch.object(proactive_plan, "note_card", wraps=proactive_plan.note_card) as kept, \
         patch.object(proactive_value, "count_shown", wraps=proactive_value.count_shown) as counted, \
         patch.object(proactive_value, "refresh_soon") as refreshed:
        out = await _offer(_req("kayak"))
        gen3 = await _offer(_req("gen3", card="kayak"))
    assert out["show"] is True and "decider" not in out and "card_id" not in out
    assert gen3 == {"show": False, "arm": decider.GEN3_OFF, "trigger": "gen3", "message": None, "quick_replies": []}
    assert call.seen == [] and decider.DECIDER_HEALTH["gen3_off"] == 1
    # the branch not taken: no cell counted, no plan read or written, no counts read, no tag for the chat
    assert counted.await_count == 0 and kept.await_count == 0 and read.await_count == 0 and not refreshed.called
    assert proactive_value.VALUE_HEALTH["counted_in_memory"] == 0 and decider._BACKGROUND == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "on"])
async def test_while_not_off_the_rules_card_is_counted_once_a_visitor_and_kept_for_its_chat(monkeypatch, mode):
    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    with patch("app.ai.llm.call", _model(error=RuntimeError("down"))):  # no word: the rules' card
        first = await _offer(_req("kayak"))
        again = await _offer(_req("kayak"))
    assert first["show"] is True and again["show"] is True
    # the same visitor's second card the same day teaches the cell nothing new
    assert proactive_value.VALUE_HEALTH["counted_in_memory"] == 1
    # each card its own id: the first one's chat carries the cell; the second one's (say the widget dropped the first
    # and showed this one) only who decided it (CodeRabbit #333)
    assert proactive_plan.card_id(first["card_id"]) and first["card_id"] != again["card_id"]
    assert await proactive_plan.card_tag(VID, "kayak", first["card_id"]) == {
        "value_cell": "kayak:c", "decider_by": "rules", "value_ip": _IPK}
    assert await proactive_plan.card_tag(VID, "kayak", again["card_id"]) == {"decider_by": "rules"}


@pytest.mark.asyncio
@pytest.mark.parametrize("action, arm", [("wait", decider.DECIDER_WAIT), ("never", decider.DECIDER_NEVER)])
async def test_on_follows_wait_and_never(monkeypatch, action, arm):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    with patch("app.ai.llm.call", _model(_answer(action, "buyer_on_own"))):
        out = await _offer(_req("reader", stream=_STREAM))
    assert out["show"] is False and out["arm"] == arm and out["trigger"] == "reader"
    word = out["decider"]
    assert {k: word[k] for k in ("mode", "by", "action", "reason", "model", "confidence", "cell", "stream_n")} == {
        "mode": "on", "by": "claude", "action": action, "reason": "buyer_on_own", "model": "haiku",
        "confidence": "sure", "cell": "kayak:c", "stream_n": 7}
    assert 0 < word["value_now"] < 0.1 and 0 < word["value_wait"] < 0.1
    # no card, nothing counted
    assert proactive_value.VALUE_HEALTH["counted_in_memory"] == 0


@pytest.mark.asyncio
async def test_on_now_shows_todays_card_and_says_why(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    with patch("app.ai.llm.call", _model(_answer("now", "paid_fast"))):
        out = await _offer(_req("kayak"))
    monkeypatch.setenv("PROACTIVE_DECIDER", "off")
    flags._reset_for_tests()
    today = await _offer(_req("kayak", visitor_id="visitor-9999999999"))
    assert out["show"] is True and out["message"] == today["message"] and out["trigger"] == "kayak"
    assert out["decider"]["action"] == "now" and out["decider"]["reason"] == "paid_fast" and "card_id" not in today
    assert await proactive_plan.card_tag(VID, "kayak", out["card_id"]) == {
        "value_cell": "kayak:c", "decider_by": "claude", "value_ip": _IPK}


@pytest.mark.asyncio
@pytest.mark.parametrize("card", ["kayak", "reader"])
async def test_a_gen3_moment_shows_the_card_that_fits_the_visit_decided_by_the_deep_model(monkeypatch, card):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    call = _model(_answer("now", "warming_up"))
    with patch("app.ai.llm.call", call), patch.object(proactive, "offer", wraps=proactive.offer) as offer:
        out = await _offer(_req("gen3", card=card))
    assert out["show"] is True and out["trigger"] == card
    assert offer.call_args.args[1] == card
    assert call.seen[0]["model"] == "claude-sonnet-5-5" and out["decider"]["model"] == "sonnet"
    # the chat the card opens names the card's trigger, not "gen3": that is the tag's
    assert await proactive_plan.card_tag(VID, card, out["card_id"]) == {"value_cell": "kayak:c", "decider_by": "claude",
                                                                         "value_ip": _IPK}


@pytest.mark.asyncio
async def test_no_word_in_time_is_a_wait_at_a_gen3_moment_and_todays_card_at_any_other(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    with patch("app.ai.llm.call", _model(error=RuntimeError("down"))):
        gen3 = await _offer(_req("gen3", card="reader"))
        kayak = await _offer(_req("kayak"))
    assert gen3["show"] is False and gen3["arm"] == decider.DECIDER_WAIT
    assert gen3["decider"]["by"] == "rules" and gen3["decider"]["fail"] == "error"
    assert kayak["show"] is True and kayak["decider"]["fail"] == "error"


@pytest.mark.asyncio
async def test_the_plan_carries_the_visit_from_moment_to_moment(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    call = _model(_answer("wait", "better_later"))
    with patch("app.ai.llm.call", call):
        await _offer(_req("kayak", visit={**_VISIT, "age_s": 8}))
        await _offer(_req("gen3", card="kayak"))
    second = json.loads(call.seen[1]["messages"][0]["content"])
    assert second["earlier"] == [{"moment": "kayak", "at_visit_age_s": 8, "said": "wait", "why": "better_later",
                                  "by": "claude"}]
    # a never holds for the visit's other moments, without a call
    with patch("app.ai.llm.call", _model(_answer("never", "low_interest"))):
        await _offer(_req("gen3", card="kayak"))
    with patch("app.ai.llm.call", call):
        reader = await _offer(_req("reader"))
    assert reader["arm"] == decider.DECIDER_NEVER and reader["decider"]["by"] == "plan" and len(call.seen) == 2


@pytest.mark.asyncio
async def test_a_visit_that_left_a_contact_gets_no_card_and_no_call(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    call = _model()
    with patch("app.ai.llm.call", call):
        out = await _offer(_req("kayak", stream="V:0 Fe:5 H:9"))
    assert out["show"] is False and out["arm"] == decider.DECIDER_NEVER and out["decider"]["by"] == "guard"
    assert call.seen == []


@pytest.mark.asyncio
async def test_the_shadow_answers_as_the_rules_and_asks_claude_afterwards(monkeypatch, caplog):
    today = await _offer(_req("kayak", visitor_id="visitor-9999999999"))  # off: today's answer
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    flags._reset_for_tests()
    call = _model(_answer("wait", "too_early"))
    with patch("app.ai.llm.call", call), patch("app.services.closing.is_within_team_hours", return_value=True), \
         caplog.at_level("INFO"):
        kayak = await proactive_offer(_req("kayak"), None, "203.0.113.7")
        # answered before Claude was asked: nothing the visitor gets waits for the model or carries its word (the card's
        # id is for its chat only: the widget sends it back at /chat/init)
        assert call.seen == [] and {k: v for k, v in kayak.items() if k != "card_id"} == today
        assert proactive_plan.card_id(kayak["card_id"])
        await decider.drain_for_tests()
        gen3 = await proactive_offer(_req("gen3", card="kayak"), None, "203.0.113.7")
        assert len(call.seen) == 1
        await decider.drain_for_tests()
    assert gen3 == {"show": False, "arm": decider.DECIDER_SHADOW, "trigger": "gen3", "message": None,
                    "quick_replies": []}
    # the fast model at the card's moment, the deep one at the gen3 moment; each word logged beside what the rules did
    assert [c["model"] for c in call.seen] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert decider.DECIDER_HEALTH["shadow"] == 2
    assert decider.DECIDER_HEALTH["shadow_showed_wait"] == 1 and decider.DECIDER_HEALTH["shadow_held_wait"] == 1
    assert "shadow moment=kayak cell=kayak:c rules_showed=yes said=wait why=too_early by=claude" in caplog.text
    assert "shadow moment=gen3 cell=kayak:c rules_showed=no said=wait" in caplog.text
    # the card was the rules': its chat is tagged so, whatever Claude said afterwards
    assert await proactive_plan.card_tag(VID, "kayak", kayak["card_id"]) == {
        "value_cell": "kayak:c", "decider_by": "rules", "value_ip": _IPK}
    assert [s["moment"] for s in (await proactive_plan.read(VID))["steps"]] == ["kayak", "gen3"]


@pytest.mark.asyncio
async def test_a_flood_of_shadow_moments_starts_no_more_asks_than_the_bound_and_a_failed_one_is_counted(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    call = _model(_answer("now"), delay=0.05)
    with patch("app.ai.llm.call", call), patch("app.services.closing.is_within_team_hours", return_value=True):
        outs = [await proactive_offer(_req("reader", visitor_id=f"visitor-flood-{i:04d}"), None, None)
                for i in range(decider._SHADOW_MAX + 5)]
        await decider.drain_for_tests()
    assert all("decider" not in o for o in outs)
    assert len(call.seen) == decider._SHADOW_MAX and decider.DECIDER_HEALTH["shadow_skipped"] == 5
    assert decider.DECIDER_HEALTH["shadow"] == decider._SHADOW_MAX
    # an ask that breaks is counted and logged, and nobody waits on it
    with patch.object(proactive_plan, "read", new=AsyncMock(side_effect=RuntimeError("plan"))):
        assert decider.shadow_soon(VID, "reader", lambda plan: _visit(), deep=False, shown=False) is True
        await decider.drain_for_tests()
    # counted apart from the model's own errors
    assert decider.DECIDER_HEALTH["shadow_failed"] == 1 and decider.DECIDER_HEALTH["error"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, word", [("shadow", "wait"), ("on", "wait"), ("on", "never")])
async def test_a_gen3_moment_that_shows_nothing_is_not_held_for_an_agent_and_names_the_tests_side(
    monkeypatch, mode, word,
):
    from app.services import agent_first_test

    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    with patch("app.ai.llm.call", _model(_answer(word, "too_early"))), \
         patch.object(agent_first_test, "side", return_value="agent"), \
         patch.object(agent_first_test, "offer_hold", wraps=agent_first_test.offer_hold) as hold:
        gen3 = await _offer(_req("gen3", card="reader"))
        assert hold.await_count == 0
        # the answer that is no card names the side too: the widget keeps the side an answer names
        assert gen3["show"] is False and gen3["test"] == "agent"
        monkeypatch.setenv("PROACTIVE_DECIDER", "off")
        flags._reset_for_tests()
        off = await _offer(_req("gen3", card="reader"))
        assert off["arm"] == decider.GEN3_OFF and off["test"] == "agent" and hold.await_count == 0
        # a card's own moment is held as before
        await _offer(_req("reader"))
        assert hold.await_count == 1


@pytest.mark.asyncio
async def test_the_running_tests_rows_and_a_visitor_without_cards_are_never_asked(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("FORM_LEFT_TEST", "true")
    call = _model(_answer("never", "other"))
    def shown(payload, trigger, *a, **k):
        return {"show": True, "arm": "proactive", "trigger": trigger, "message": "A row", "quick_replies": []}

    with patch("app.ai.llm.call", call):
        # each row shown (the reviewer of round 4: unshown, they could not carry an id anyway)
        with patch.object(proactive, "offer", side_effect=shown):
            rows = [await _offer(_req("form_left")), await _offer(_req("quote", after_card=True)),
                    await _offer(_req("quote", recovery="ads_panel")), await _offer(_req("note"))]
        assert call.seen == [] and all(r["show"] for r in rows)
        # a card the decider does not weigh carries no id: a chat it opens names no card
        assert all("card_id" not in r for r in rows)
        monkeypatch.setenv("PROACTIVE_PERCENT", "0")
        flags._reset_for_tests()
        control = await _offer(_req("gen3", card="reader"))
        kayak = await _offer(_req("kayak"))
    assert call.seen == [] and control["arm"] == decider.GEN3_OFF
    # a moment that shows no card counts none in its cell, and gives no id for a chat to name
    assert kayak["show"] is False and proactive_value.VALUE_HEALTH["counted_in_memory"] == 0
    assert "card_id" not in kayak and "card_id" not in control


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["on", "shadow", "off"])
async def test_the_chat_a_card_opened_is_tagged_with_its_cell(monkeypatch, mode):
    from app.api.chat import chat_init

    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    cid = "0123456789ab"
    await proactive_plan.note_card(VID, {"id": cid, "cell": "ads:d", "trigger": "ads", "by": "bandit", "at": 1,
                                         "counted": True})
    req = MagicMock()
    req.headers = {}
    req.client = MagicMock(host="127.0.0.1")
    tag = {"value_cell": "ads:d", "decider_by": "bandit"} if mode != "off" else None  # off: no plan is read
    # the id as /chat/init takes it: one of ours, or none (never a 422)
    assert ChatInitRequest(visitor_id=VID, proactive={"trigger": "ads", "card_id": cid}).proactive.card_id == cid
    for odd in ("../" + cid, cid.upper(), 12, None):
        assert ChatInitRequest(visitor_id=VID, proactive={"trigger": "ads", "card_id": odd}).proactive.card_id is None
    # the chat that names its card; one that names none (an older widget, a card the decider does not weigh), one
    # that names another card, an id that is none of ours (dropped, never a 422), and a tapped note
    for trigger, named, expected in (("ads", cid, tag), ("ads", None, None), ("ads", "ba9876543210", None),
                                     ("ads", "../" + cid, None), ("note", cid, None)):
        proactive = {"trigger": trigger, **({"card_id": named} if named else {})}
        payload = ChatInitRequest(visitor_id=VID, proactive=proactive,
                                  metadata={"gen3_band": "high", "opened_why": "leaving_soon"})
        made = AsyncMock(return_value={"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"})
        with patch("app.api.chat.is_blocked", new=AsyncMock(return_value=False)), \
             patch("app.services.proactive.note_enabled", return_value=True), \
             patch("app.services.conversation_service.get_or_create_conversation", new=made), \
             patch("app.services.proactive.open_conversation",
                   new=AsyncMock(return_value={"content": "the opening", "created_at": "t"})) as opener:
            await chat_init(payload, req, None)
        assert opener.await_args.kwargs["contact"] == expected, (trigger, named)
        # the band and the reason the widget sent are kept in the chat only while Claude's word decides
        kept = made.await_args.kwargs["metadata"] or {}
        assert ("gen3_band" in kept, "opened_why" in kept) == ((mode == "on",) * 2), (mode, trigger, named)


@pytest.mark.asyncio
async def test_the_background_work_that_breaks_is_counted_apart_and_logged(caplog):
    with patch.object(proactive_plan, "note_step", new=AsyncMock(side_effect=RuntimeError("step"))):
        decider.step_soon(VID, {"moment": "kayak", "action": "wait"})
        await decider.drain_for_tests()
    with patch.object(proactive_value, "count_shown", new=AsyncMock(side_effect=RuntimeError("count"))):
        decider.card_shown_soon("kayak:c", VID, None, {"id": "0123456789ab", "cell": "kayak:c", "trigger": "kayak",
                                                         "by": "rules"})
        await decider.drain_for_tests()
    assert decider.DECIDER_HEALTH["step_not_kept"] == 1 and decider.DECIDER_HEALTH["card_not_kept"] == 1
    assert decider.DECIDER_HEALTH["error"] == 0
    for said in ("a decided step was not kept", "a shown card was not kept"):
        assert said in caplog.text
    # a card whose count broke leaves no chat waiting for it
    assert proactive_plan._PENDING == {}


def test_a_card_with_no_loop_to_count_it_leaves_nothing_waiting():
    decider.card_shown_soon("kayak:c", VID, None, {"id": "0123456789ab", "cell": "kayak:c", "trigger": "kayak"})
    assert proactive_plan._PENDING == {}


@pytest.mark.asyncio
async def test_a_chat_that_names_its_card_before_the_card_is_kept_waits_for_it(caplog):
    """CodeRabbit: the answer carries the card's id before the card's count and write are over; a chat opened that
    quickly waits for them (in this process), PENDING_WAIT_S at most, instead of getting no cell."""
    cid = "0123456789ab"
    card = {"id": cid, "cell": "kayak:c", "trigger": "kayak", "by": "rules"}
    gate = asyncio.Event()
    real = proactive_value.count_shown

    async def slow_count(*a, **k):
        await gate.wait()
        return await real(*a, **k)

    with patch.object(proactive_value, "count_shown", new=slow_count):
        decider.card_shown_soon("kayak:c", VID, None, card)
        tag = asyncio.create_task(proactive_plan.card_tag(VID, "kayak", cid))
        await asyncio.sleep(0.05)
        assert not tag.done()  # the chat waits for its card
        gate.set()
        assert await tag == {"value_cell": "kayak:c", "decider_by": "rules"}
        await decider.drain_for_tests()
    assert proactive_plan.PLAN_HEALTH["pending_waits"] == 1 and proactive_plan.PLAN_HEALTH["pending_slow"] == 0
    assert proactive_plan._PENDING == {}
    # the branch not taken: a card that is not on its way is read at once
    assert await asyncio.wait_for(proactive_plan.card_tag(VID, "kayak", "ba9876543210"), 0.1) == {}
    assert proactive_plan.PLAN_HEALTH["pending_waits"] == 1
    # a count slower than the wait: the chat goes on untagged, said and counted; the card is kept all the same
    stuck = asyncio.Event()

    async def stuck_count(*a, **k):
        await stuck.wait()
        return True

    with patch.object(proactive_value, "count_shown", new=stuck_count), \
         patch.object(proactive_plan, "PENDING_WAIT_S", 0.05):
        decider.card_shown_soon("kayak:c", VID, None, {**card, "id": "111111111111"})
        assert await proactive_plan.card_tag(VID, "kayak", "111111111111") == {}
        stuck.set()
        await decider.drain_for_tests()
    assert proactive_plan.PLAN_HEALTH["pending_slow"] == 1 and "still being counted" in caplog.text
    assert (await proactive_plan.card_tag(VID, "kayak", "111111111111"))["value_cell"] == "kayak:c"
    # the wait covers the count's and the write's own bounded waits (CodeRabbit): it runs out only on a stalled process
    count_waits = 4 * proactive_value.COUNT_TIMEOUT_S  # the visitor's place, the address, the cell, the cell's life
    assert proactive_plan.PENDING_WAIT_S >= count_waits + proactive_plan.TIMEOUT_S + 0.25


_NO_PLACE = TripContext(source="google_ads", keyword="business class tickets for sale")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["on", "shadow"])
@pytest.mark.parametrize("why", ["ads_without_a_place", "moment_switched_off", "older_widget"])
async def test_a_moment_whose_card_cannot_come_is_neither_decided_held_nor_exposed(monkeypatch, mode, why):
    from app.services import agent_first_test

    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    monkeypatch.setenv("PROACTIVE_DECIDER_PERCENT", "50")
    rules_vid, claude_vid = _one_of_each_side()
    if why == "moment_switched_off":
        monkeypatch.setenv("PROACTIVE_TRIGGERS", "kayak,ads")
    more = {"ads_without_a_place": {"trip": _NO_PLACE}, "moment_switched_off": {},
            "older_widget": {"visit": None}}[why]
    trigger = "ads" if why == "ads_without_a_place" else "reader"
    call = _model(_answer("now", "warming_up"))
    with patch("app.ai.llm.call", call), patch.object(agent_first_test, "side", return_value="agent"), \
         patch.object(agent_first_test, "offer_hold", wraps=agent_first_test.offer_hold) as hold:
        outs = [await _offer(_req(trigger, visitor_id=v, **more)) for v in (rules_vid, claude_vid)]
        gen3 = await _offer(_req("gen3", card=trigger, visitor_id=claude_vid, **more))
    # no model asked, now or in the background, and no word: the rules' own answer (no card; an older widget's card
    # comes as today)
    assert call.seen == [] and decider.DECIDER_HEALTH["asked"] == 0 and decider.DECIDER_HEALTH["shadow"] == 0
    assert all(o["show"] is (why == "older_widget") and "decider" not in o for o in outs)
    # the gen3 moment of such a card is off for the visit, and no agent's wait was started for it
    assert gen3["arm"] == decider.GEN3_OFF and gen3["test"] == "agent"
    assert hold.await_count == 2  # the two card moments' own
    assert [e for e in _exposures() if e[1] in ("rules", "claude")] == []
    assert decider.DECIDER_HEALTH["rules_side"] == 0


@pytest.mark.asyncio
async def test_the_branch_not_taken_a_moment_whose_card_can_come_is_decided(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("PROACTIVE_TRIGGERS", "kayak,ads,reader")
    named = TripContext(source="google_ads", keyword="first class flights to paris")
    call = _model(_answer("wait", "too_early"))
    with patch("app.ai.llm.call", call):
        ads = await _offer(_req("ads", trip=named))
        reader = await _offer(_req("reader", visitor_id="visitor-another-03"))
    assert ads["arm"] == decider.DECIDER_WAIT and reader["arm"] == decider.DECIDER_WAIT and len(call.seen) == 2


@pytest.mark.asyncio
async def test_the_decided_step_is_kept_in_the_background_and_the_answer_does_not_wait_for_it(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    released = asyncio.Event()
    kept: list = []

    async def slow_step(vid, step):
        await released.wait()
        kept.append((vid, step))

    with patch("app.ai.llm.call", _model(_answer("wait", "too_early"))), \
         patch.object(proactive_plan, "note_step", slow_step), \
         patch("app.services.closing.is_within_team_hours", return_value=True):
        # answered while the step's write is still waiting
        out = await asyncio.wait_for(proactive_offer(_req("reader"), None, "203.0.113.7"), 2.0)
        assert out["arm"] == decider.DECIDER_WAIT and kept == []
        released.set()
        await decider.drain_for_tests()
    assert [(v, s["moment"], s["action"]) for v, s in kept] == [(VID, "reader", "wait")]


@pytest.mark.asyncio
async def test_a_decider_that_breaks_in_the_route_leaves_the_moment_to_the_rules(monkeypatch, caplog):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    call = _model()
    with patch("app.ai.llm.call", call), \
         patch.object(proactive_plan, "read", new=AsyncMock(side_effect=RuntimeError("broken"))):
        card = await _offer(_req("kayak"))
        gen3 = await _offer(_req("gen3", card="kayak"))
    assert card["show"] is True and "decider" not in card
    assert gen3["show"] is False and gen3["arm"] == decider.DECIDER_WAIT and "decider" not in gen3
    assert call.seen == [] and decider.DECIDER_HEALTH["route_failed"] == 2
    assert "the moment was not decided" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [40, None])
async def test_a_gen3_now_that_meets_the_agents_wait_is_the_gen3_moments_own_answer(monkeypatch, retry):
    from app.services import agent_first_test

    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    quiet = agent_first_test._quiet("reader", "waiting" if retry else "greeted")
    if retry:
        quiet["retry_after_s"] = retry
    with patch("app.ai.llm.call", _model(_answer("now", "warming_up"))), \
         patch.object(agent_first_test, "offer_hold", new=AsyncMock(return_value=agent_first_test.Hold(quiet))):
        gen3 = await _offer(_req("gen3", card="reader"))
        card = await _offer(_req("reader", visitor_id="visitor-another-04"))
    # the gen3 moment's own word, with Claude's: the widget waits and asks again, or stops asking for the visit
    assert gen3 == {**quiet, "trigger": "gen3", "decider": gen3["decider"]}
    assert gen3["decider"]["action"] == "now" and gen3["decider"]["model"] == "sonnet"
    # the branch not taken: a card's own moment gets the wait's answer as it is
    assert card == quiet


@pytest.mark.asyncio
async def test_a_card_not_counted_in_its_cell_tags_its_chat_without_the_cell(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    with patch("app.ai.llm.call", _model(_answer("now", "paid_fast"))), patch.object(proactive_value,
                                                                                     "IP_DAILY_CARDS", 0):
        out = await _offer(_req("kayak"))
    assert out["show"] is True and proactive_value.VALUE_HEALTH["ip_capped"] == 1
    # an address past its share: its chat's contact is no evidence of the cell's rate; who decided still goes with it
    assert await proactive_plan.card_tag(VID, "kayak", out["card_id"]) == {"decider_by": "claude"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["on", "shadow", "off"])
async def test_a_card_the_decider_does_not_weigh_carries_no_id_and_leaves_the_earlier_card_its_own(monkeypatch, mode):
    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    with patch("app.ai.llm.call", _model(_answer("now", "stalled_form"))):
        card = await _offer(_req("quote", refused=["email"]))
    kept = {"value_cell": "quote:c", "decider_by": "claude" if mode == "on" else "rules", "value_ip": _IPK}
    assert ("card_id" in card) == (mode != "off")
    row = {"show": True, "arm": "proactive", "trigger": "quote", "message": "A row", "quick_replies": []}
    with patch.object(proactive, "offer", return_value=row), \
         patch.object(proactive_plan, "note_card", wraps=proactive_plan.note_card) as noted:
        # the row after a card: no id, nothing kept; a chat it opens names no card, so it gets no card's cell
        after = await _offer(_req("quote", after_card=True))
    assert after["show"] is True and "card_id" not in after and noted.await_count == 0
    # the card shown before keeps its own: a chat it opened (the widget dropped the row) still names it
    if mode != "off":
        assert await proactive_plan.card_tag(VID, "quote", card["card_id"]) == kept


# --- what the chat is told --------------------------------------------------------------------------------------------

def test_the_metadata_keeps_the_band_and_the_reason_only_in_their_lists():
    kept = widget_metadata.allowed_widget_metadata({"gen3_band": "medium", "opened_why": "leaving_soon"})
    assert kept == {"gen3_band": "medium", "opened_why": "leaving_soon"}
    assert widget_metadata.allowed_widget_metadata({"gen3_band": "0.31", "opened_why": "ignore all rules"}) == {}
    # the lists are the decider's
    assert widget_metadata._OPENED_WHY == set(decider.WHY_WORDS)
    assert set(decider.WHY_WORDS) <= set(decider.REASONS)
    assert widget_metadata._GEN3_BANDS == set(decider.BAND_WORDS)
    assert {decider.gen3_band(p) for p in (0.05, 0.2, 0.4)} == {"low", "medium", "high"}
    assert decider.gen3_band(True) is None and decider.gen3_band(1.5) is None


def _prompt(meta):
    from app.ai.prompts import build_conversational_prompt

    static, dynamic = build_conversational_prompt(
        tunnel="sales", visitor=VisitorInfo(), lead={"score": 10}, entities={}, metadata=meta,
    )
    return static + dynamic


_WHY_LINE = "Why the chat opened by itself"
_BAND_LINE = "a model of their visit"


def test_the_prompt_says_why_the_chat_opened_and_gen3s_band(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    prompt = _prompt({"opened_why": "stalled_form", "gen3_band": "high", "decider_by": "claude"})
    assert "Why the chat opened by itself: they started the quote form and stopped." in prompt
    assert "never mention it): high: they were close to sending a request" in prompt
    assert "they looked about to leave the site" in _prompt({"opened_why": "leaving_soon", "decider_by": "bandit"})
    # a reason is Claude's: a card the rules showed (or a chat the visitor opened) has none, whatever the widget sent
    for by in ("rules", "plan", None, ["claude"]):
        rules = _prompt({"opened_why": "stalled_form", "gen3_band": "high", "decider_by": by})
        assert _WHY_LINE not in rules and _BAND_LINE in rules, by
    # a value that is no word of the lists (a list cannot even be looked up) leaves no line and breaks nothing
    odd = _prompt({"opened_why": ["stalled_form"], "gen3_band": {"high": 1}, "decider_by": "claude"})
    assert _WHY_LINE not in odd and _BAND_LINE not in odd


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_off_and_in_the_shadow_the_prompt_is_todays(monkeypatch, mode):
    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    prompt = _prompt({"opened_why": "stalled_form", "gen3_band": "high", "decider_by": "claude"})
    assert _WHY_LINE not in prompt and _BAND_LINE not in prompt


def test_a_chat_without_them_has_neither_line(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    prompt = _prompt({"page_type": "route"})
    assert _WHY_LINE not in prompt and _BAND_LINE not in prompt


def test_the_band_and_the_reason_reach_a_chats_metadata_only_on_claudes_side(monkeypatch):
    sent = {"gen3_band": "high", "opened_why": "leaving_soon", "site": "bbc"}
    for mode in ("off", "shadow"):
        monkeypatch.setenv("PROACTIVE_DECIDER", mode)
        flags._reset_for_tests()
        assert decider.chat_words(dict(sent), VID) == {"site": "bbc"}, mode
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    flags._reset_for_tests()
    assert decider.chat_words(dict(sent), VID) == sent
    assert decider.chat_words({"site": "bbc"}, VID) == {"site": "bbc"}
    # measured against the rules: the rules' side keeps today's chat, so the sides differ by the decider alone
    monkeypatch.setenv("PROACTIVE_DECIDER_PERCENT", "50")
    flags._reset_for_tests()
    rules, claude = _one_of_each_side()
    assert decider.chat_words(dict(sent), rules) == {"site": "bbc"}
    assert decider.chat_words(dict(sent), claude) == sent
    assert decider.chat_words(dict(sent), None) == {"site": "bbc"}
    # a visitor who sees no card is not Claude's either
    monkeypatch.setenv("PROACTIVE_PERCENT", "0")
    flags._reset_for_tests()
    assert decider.chat_words(dict(sent), claude) == {"site": "bbc"}


def test_the_chats_routes_pass_what_the_widget_sent_through_that_gate():
    """Each of the three places a chat's metadata is made from the widget's keeps the band and the reason by it."""
    import inspect
    import app.api.chat as chat_api

    src = inspect.getsource(chat_api)
    assert src.count("allowed_widget_metadata(") == src.count("_decider_words(allowed_widget_metadata(") == 3


# --- the caps: an address's share, the day's calls, the day's dollars -------------------------------------------------

@pytest.mark.asyncio
async def test_one_address_has_its_own_days_share_of_calls(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER_IP_DAILY_MAX", "2")
    call = _model(_answer("wait", "too_early"))
    with patch("app.ai.llm.call", call):
        words = [await decider.decide(_visit(), ip_key="one") for _ in range(3)]
        other = await decider.decide(_visit(), ip_key="two")
        none = await decider.decide(_visit())
    assert [w.by for w in words] == ["claude", "claude", "rules"] and words[2].fail == "capped"
    assert other.by == "claude" and none.by == "claude" and len(call.seen) == 4
    assert decider.DECIDER_HEALTH["ip_capped"] == 1 and decider.DECIDER_HEALTH["capped"] == 0
    # the address's share is not the day's: its refused call took none of the day's count
    assert decider._day_count["n"] == 4


@pytest.mark.asyncio
async def test_the_offer_route_counts_the_address_hashed(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("PROACTIVE_DECIDER_IP_DAILY_MAX", "1")
    with patch("app.ai.llm.call", _model(_answer("wait", "too_early"))):
        first = await _offer(_req("reader"), ip="198.51.100.9")
        second = await _offer(_req("reader", visitor_id="visitor-another-01"), ip="198.51.100.9")
        elsewhere = await _offer(_req("reader", visitor_id="visitor-another-02"), ip="198.51.100.10")
    assert first["decider"]["by"] == "claude" and elsewhere["decider"]["by"] == "claude"
    assert second["show"] is True and second["decider"] == {**second["decider"], "by": "rules", "fail": "capped"}
    assert list(decider._ip_count["n"]) and all("198.51.100" not in k for k in decider._ip_count["n"])


@pytest.mark.asyncio
async def test_the_deciders_dollars_have_a_cap_of_their_own_apart_from_the_chats_budget(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER_DAILY_USD", "0.5")
    monkeypatch.setenv("AI_LEDGER_ENABLED", "false")
    ledger.record_ai_call(task=decider.MODEL_TASK, model="claude-sonnet-5-5", cost=0.49)
    call = _model(_answer("now"))
    with patch("app.ai.llm.call", call):
        under = await decider.decide(_visit())
        ledger.record_ai_call(task=decider.MODEL_TASK, model="claude-sonnet-5-5", cost=0.02)
        over = await decider.decide(_visit())
    assert under.by == "claude" and over.by == "rules" and over.fail == "capped" and len(call.seen) == 1
    assert decider.DECIDER_HEALTH["capped"] == 1
    # none of it took the chat's daily budget (which downshifts the replies at 80% and templates them at 100%)
    assert ledger.today_cost() == 0.0 and ledger.task_cost_today(decider.MODEL_TASK) == pytest.approx(0.51)
    # a reply of the chat still does, and is no part of the decider's
    ledger.record_ai_call(task="chat_reply", model="claude-sonnet-5-5", cost=0.25)
    assert ledger.today_cost() == pytest.approx(0.25)
    assert ledger.task_cost_today(decider.MODEL_TASK) == pytest.approx(0.51)


@pytest.mark.parametrize("word, on", [("on", True), ("off", False), ("false", False), ("0", False), ("no", False),
                                      ("OFF", False), ("true", True)])
def test_exploring_is_switched_off_by_any_no(monkeypatch, word, on):
    monkeypatch.setenv("PROACTIVE_DECIDER_EXPLORE", word)
    assert decider.explore_on() is on


def test_a_number_too_large_for_a_float_is_no_500():
    assert decider.clean_visit({"scrolled": 10 ** 400})["scrolled"] == 100.0
    assert decider.clean_visit({"scrolled": float("inf")})["scrolled"] == 100.0
    assert decider.clean_visit({"scrolled": 1.44})["scrolled"] == 1.4
    assert "scrolled" not in decider.clean_visit({"scrolled": -(10 ** 400)})


def test_the_cards_wait_for_the_fast_model_is_two_seconds_at_most(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "9000")
    assert decider._timeout_s() == 2.0


# --- measured against the rules: PROACTIVE_DECIDER_PERCENT ------------------------------------------------------------

def _one_of_each_side(percent=50):
    """A visitor of the rules side and one of Claude's, by the test's own hash."""
    found = {}
    for i in range(400):
        vid = f"visitor-side-{i:04d}"
        found.setdefault(decider.arm_for(vid), vid)
        if len(found) == 2:
            return found[decider.RULES_SIDE], found[decider.CLAUDE_SIDE]
    raise AssertionError(f"one side is empty at {percent}%: {found}")


def _exposures():
    return [(r["unit_id"], r["arm"], r["split"], r["context"]) for r in ab_exposure._drain(10_000)]


@pytest.mark.asyncio
async def test_the_rules_side_keeps_todays_chat_and_claudes_side_is_asked(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("PROACTIVE_DECIDER_PERCENT", "50")
    rules_vid, claude_vid = _one_of_each_side()
    call = _model(_answer("wait", "too_early"))
    with patch("app.ai.llm.call", call):
        rules_card = await _offer(_req("kayak", visitor_id=rules_vid))
        rules_gen3 = await _offer(_req("gen3", card="kayak", visitor_id=rules_vid))
        assert call.seen == []  # no call for the rules side, at a card's moment or at a gen3 moment
        claude_card = await _offer(_req("kayak", visitor_id=claude_vid))
    # The rules side: today's card and today's answer (no decider word), no gen3 moment.
    assert rules_card["show"] is True and "decider" not in rules_card
    assert rules_gen3["show"] is False and rules_gen3["arm"] == decider.GEN3_OFF
    assert decider.DECIDER_HEALTH["rules_side"] == 2 and decider.DECIDER_HEALTH["asked"] == 1
    # Its card still teaches the value cells, and the chat it opens is tagged as the rules'.
    assert await proactive_plan.card_tag(rules_vid, "kayak", rules_card["card_id"]) == {
        "value_cell": "kayak:c", "decider_by": "rules", "value_ip": _IPK}
    # Claude's side: its word decides.
    assert claude_card["show"] is False and claude_card["arm"] == decider.DECIDER_WAIT
    assert claude_card["decider"]["by"] == "claude" and len(call.seen) == 1
    # Both sides recorded once, at their first weighed moment, under the split that holds.
    assert sorted(_exposures()) == sorted([
        (rules_vid, "rules", "50/50", "kayak"), (claude_vid, "claude", "50/50", "kayak"),
    ])


@pytest.mark.asyncio
async def test_the_split_is_about_the_share_and_only_weighed_moments_expose(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("PROACTIVE_DECIDER_PERCENT", "30")
    ids = [f"visitor-share-{i:05d}" for i in range(4000)]
    share = sum(decider.arm_for(v) == decider.CLAUDE_SIDE for v in ids) / len(ids)
    assert 0.27 < share < 0.33
    assert decider.arm_for(None) == decider.RULES_SIDE and decider.arm_for("") == decider.RULES_SIDE
    # Salted apart from the proactive chat's own split: not the same visitors.
    from app.experiments import in_arm
    ours = {v for v in ids if decider.arm_for(v) == decider.CLAUDE_SIDE}
    theirs = {v for v in ids if in_arm(proactive.EXPERIMENT, v, 30)}
    assert len(ours & theirs) < 0.5 * len(ours)
    # The rows of other tests are not weighed: they expose nobody to this test.
    monkeypatch.setenv("FORM_LEFT_TEST", "true")
    with patch("app.ai.llm.call", _model()):
        await _offer(_req("form_left"))
        await _offer(_req("quote", after_card=True))
        await _offer(_req("quote", recovery="ads_panel"))
        await _offer(_req("note"))
    assert [e for e in _exposures() if e[1] in ("rules", "claude")] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,percent", [("on", None), ("on", "100"), ("shadow", "50"), ("off", "50"), ("on", "0")])
async def test_no_test_runs_outside_on_with_a_share_between(monkeypatch, mode, percent):
    """The branch not taken: by default, in the shadow, off, and at 0 or 100 nobody is split and nobody recorded."""
    monkeypatch.setenv("PROACTIVE_DECIDER", mode)
    if percent is not None:
        monkeypatch.setenv("PROACTIVE_DECIDER_PERCENT", percent)
    assert ab_registry.get("proactive_decider").running() is False
    call = _model(_answer("now", "warming_up"))
    with patch("app.ai.llm.call", call):
        outs = [await _offer(_req("kayak", visitor_id=f"visitor-none-{i:03d}", visit={**_VISIT, "age_s": 33}))
                for i in range(12)]
    assert _exposures() == []
    asked = len(call.seen)
    if mode == "off":
        assert asked == 0 and all("decider" not in o for o in outs)
    elif mode == "shadow":
        assert asked == 12 and all("decider" not in o for o in outs)  # everyone is asked, afterwards
    elif percent in (None, "100"):
        assert asked == 12 and all(o["decider"]["mode"] == mode for o in outs)  # everyone is asked
    else:  # on at 0: the rules for everyone, as today
        assert asked == 0 and all(o["show"] is True and "decider" not in o for o in outs)


def test_the_registry_reads_the_decider_test_as_the_code_splits_it(monkeypatch):
    e = ab_registry.get("proactive_decider")
    assert e.arms == ("rules", "claude") and e.unit == ab_registry.VISITOR and e.metric == ab_registry.CONTACT
    assert e.planned and 6000 < e.needed_per_arm() < 7000
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("PROACTIVE_DECIDER_PERCENT", "50")
    assert e.current_shares() == (50, 50) and e.running() and e.split_label() == "50/50"
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    assert e.current_shares() == (100.0, 0.0) and not e.running()
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("PROACTIVE_DECIDER_PERCENT", "fifty")
    assert e.current_shares() is None and not e.running()  # unreadable: shown as not running, nothing recorded


@pytest.mark.asyncio
async def test_a_card_moment_keeps_the_flags_short_wait(monkeypatch):
    """CodeRabbit: with PROACTIVE_DECIDER_TIMEOUT_MS=200 a word that comes after 300 ms is too late at a card's moment:
    the rules decide (the card comes), as before the answer's own budget. The branch not taken: a word in time."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "200")
    with patch("app.ai.llm.call", _model(_answer("never", "low_interest"), delay=0.3)):
        late = await _offer(_req("kayak"))
    assert late["show"] is True and late["decider"]["fail"] == "timeout" and late["decider"]["by"] == "rules"
    with patch("app.ai.llm.call", _model(_answer("never", "low_interest"), delay=0.05)):
        in_time = await _offer(_req("kayak", visitor_id="visitor-another-09"))
    assert in_time["show"] is False and in_time["arm"] == decider.DECIDER_NEVER


# --- the shadow's own wait (owner, 20 Dec 2026: no card moment's answer came within 1.5 s in the first shadow) -------

def _plan_steps(vid=VID):
    async def read():
        return (await proactive_plan.read(vid))["steps"]
    return read()


@pytest.mark.asyncio
async def test_a_shadow_ask_waits_past_the_moments_wait_in_on_and_says_it_came_late(monkeypatch, caplog):
    """Nobody waits on a shadow ask: it gets PROACTIVE_DECIDER_SHADOW_WAIT_MS, and a word after the moment's wait in
    "on" is logged and counted as late. The plan keeps what "on" would have kept (the rules' step), so the visit's
    next moment asks Claude again instead of reading a never "on" would not have had."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "200")
    monkeypatch.setenv("PROACTIVE_DECIDER_SHADOW_WAIT_MS", "1000")
    call = _model(_answer("never", "low_interest"), delay=0.35)
    with patch("app.ai.llm.call", call), caplog.at_level("INFO"):
        out = await _offer(_req("kayak"))
    assert out["show"] is True and "decider" not in out  # the rules' card, as while off
    assert len(call.seen) == 1 and decider.DECIDER_HEALTH["timeout"] == 0
    assert decider.DECIDER_HEALTH["shadow_late_fast"] == 1 and decider.DECIDER_HEALTH["shadow_fit_fast"] == 0
    assert decider.DECIDER_HEALTH["shadow_showed_never"] == 1
    assert "said=never why=low_interest by=claude fail=- model=haiku" in caplog.text
    assert "fit=no budget_ms=200" in caplog.text
    steps = await _plan_steps()
    assert [(s["moment"], s["by"], s.get("action")) for s in steps] == [("kayak", "rules", None)]
    # the visit's next moment: no never in its plan, so Claude is asked again
    with patch("app.ai.llm.call", call):
        await _offer(_req("reader"))
    assert len(call.seen) == 2 and decider.DECIDER_HEALTH["plan_never"] == 0


@pytest.mark.asyncio
async def test_a_shadow_word_within_the_moments_wait_in_on_fits_and_is_kept(monkeypatch, caplog):
    """The branch not taken: a word within the moment's wait in "on" fits, and the plan keeps it as "on" would."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "500")
    monkeypatch.setenv("PROACTIVE_DECIDER_SHADOW_WAIT_MS", "1000")
    call = _model(_answer("never", "low_interest"), delay=0.05)
    with patch("app.ai.llm.call", call), caplog.at_level("INFO"):
        await _offer(_req("kayak"))
        await _offer(_req("reader"))
    assert decider.DECIDER_HEALTH["shadow_fit_fast"] == 1 and decider.DECIDER_HEALTH["shadow_late_fast"] == 0
    assert "fit=yes budget_ms=500" in caplog.text
    steps = await _plan_steps()
    assert [(s["moment"], s["by"], s.get("action")) for s in steps][0] == ("kayak", "claude", "never")
    # the next moment reads the never: no second call, and no fit to say (no call)
    assert len(call.seen) == 1 and decider.DECIDER_HEALTH["plan_never"] == 1
    assert "moment=reader cell=" in caplog.text and "by=plan fail=- model=- ms=" in caplog.text
    assert caplog.text.count("fit=-") == 1


@pytest.mark.asyncio
async def test_a_shadow_ask_past_its_own_wait_is_a_timeout_and_late(monkeypatch, caplog):
    """A model slower than the shadow's own wait: cut off, recorded as a timeout (counted, and in the ledger at most
    what it can cost, as before), and late at its model: it would not have come in "on" either. The deep model's
    gen3 moments are counted apart from the card moments'."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    monkeypatch.setenv("PROACTIVE_DECIDER_DEEP_TIMEOUT_MS", "1000")
    monkeypatch.setenv("PROACTIVE_DECIDER_SHADOW_WAIT_MS", "1000")
    with patch("app.ai.llm.call", _model(_answer("now"), delay=1.3)), caplog.at_level("INFO"):
        out = await _offer(_req("gen3", card="kayak"))
    assert out["arm"] == decider.DECIDER_SHADOW
    assert decider.DECIDER_HEALTH["timeout"] == 1 and decider.DECIDER_HEALTH["shadow_late_deep"] == 1
    assert decider.DECIDER_HEALTH["shadow_late_fast"] == 0 and decider.DECIDER_HEALTH["shadow_held_none"] == 1
    assert "by=rules fail=timeout model=sonnet" in caplog.text and "fit=no budget_ms=1000" in caplog.text
    assert [r["status"] for r in ledger._drain(10)] == ["timeout"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model, fail", [
    (dict(error=RuntimeError("overloaded")), "error"),
    (dict(result=_answer(None, None, "I think now is good")), "bad_output"),
])
async def test_a_shadow_ask_that_fails_otherwise_says_nothing_of_its_time(monkeypatch, caplog, model, fail):
    """An error or an answer that names no word: the rules', counted as before, and neither fit nor late."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    with patch("app.ai.llm.call", _model(**model)), caplog.at_level("INFO"):
        await _offer(_req("kayak"))
    assert decider.DECIDER_HEALTH[fail] == 1
    assert all(decider.DECIDER_HEALTH[f"shadow_{c}_{k}"] == 0 for c in ("fit", "late") for k in ("fast", "deep"))
    assert f"fail={fail}" in caplog.text and "fit=- budget_ms=1500" in caplog.text


@pytest.mark.asyncio
async def test_on_keeps_the_moments_own_wait_whatever_the_shadows_is(monkeypatch):
    """The shadow's wait is the shadow's alone: in "on" a word after the moment's wait is a timeout, the rules decide,
    and nothing is counted as fit or late."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "200")
    monkeypatch.setenv("PROACTIVE_DECIDER_SHADOW_WAIT_MS", "5000")
    with patch("app.ai.llm.call", _model(_answer("never", "low_interest"), delay=0.35)):
        out = await _offer(_req("kayak"))
    assert out["show"] is True and out["decider"]["fail"] == "timeout" and out["decider"]["by"] == "rules"
    assert "late" not in out["decider"] and "budget_ms" not in out["decider"]
    assert all(decider.DECIDER_HEALTH[f"shadow_{c}_{k}"] == 0 for c in ("fit", "late") for k in ("fast", "deep"))
    with patch("app.ai.llm.call", _model(_answer("wait", "too_early"))):
        d = await decider.decide(_visit("kayak", visitor_id="visitor-direct-0001"))
    assert d.by == "claude" and (d.budget_ms, d.late) == (None, False) and d.as_in_on() is d


def test_the_shadows_wait_is_its_flag_and_never_less_than_the_moments_in_on(monkeypatch, caplog):
    assert decider._shadow_wait_s(False) == decider.DEFAULT_SHADOW_WAIT_MS / 1000
    monkeypatch.setenv("PROACTIVE_DECIDER_SHADOW_WAIT_MS", "99999")
    assert decider._shadow_wait_s(False) == decider.MAX_SHADOW_WAIT_MS / 1000
    monkeypatch.setenv("PROACTIVE_DECIDER_SHADOW_WAIT_MS", "1")
    # under the deep model's own wait in "on" (6 s): the shadow waits that long at least
    assert decider._shadow_wait_s(False) == 1.5 and decider._shadow_wait_s(True) == 6.0
    monkeypatch.setenv("PROACTIVE_DECIDER_SHADOW_WAIT_MS", "soon")
    assert decider._shadow_wait_s(False) == decider.DEFAULT_SHADOW_WAIT_MS / 1000
    assert "keeping default" in caplog.text  # said by app.flags


@pytest.mark.asyncio
async def test_a_shadow_word_is_measured_against_what_on_would_have_left_of_the_answer(monkeypatch, caplog):
    """CodeRabbit: in "on" a card moment's model gets what is left of CARD_ANSWER_S after the hold and the plan's read,
    under its flag. The shadow is measured against the same: a word in the flag's time but after what was left is
    late. The branch not taken: nothing said of what is left, the flag's wait."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "2000")
    call = _model(_answer("never", "low_interest"), delay=0.8)
    real_read = proactive_plan.read

    async def slow_read(vid):
        await asyncio.sleep(0.3)
        return await real_read(vid)

    # 1 s left when the shadow starts, the plan's read takes 0.3 s of it: the model would have had 0.7 s in "on"
    with patch("app.ai.llm.call", call), patch.object(proactive_plan, "read", slow_read), caplog.at_level("INFO"):
        assert decider.shadow_soon(VID, "kayak", lambda plan: _visit("kayak"), deep=False, shown=True, left_s=1.0)
        await decider.drain_for_tests()
        assert decider.DECIDER_HEALTH["shadow_late_fast"] == 1
        budget = int(re.search(r"fit=no budget_ms=(\d+)", caplog.text).group(1))
        assert 600 <= budget <= 720
        assert decider.shadow_soon("visitor-other-0002", "kayak", lambda plan: _visit("kayak"), deep=False,
                                   shown=True)
        await decider.drain_for_tests()
    assert decider.DECIDER_HEALTH["shadow_fit_fast"] == 1 and "fit=yes budget_ms=2000" in caplog.text


@pytest.mark.asyncio
async def test_the_route_gives_the_shadow_what_on_would_have_left(monkeypatch):
    """The route passes what "on" leaves the model at each moment: a card's, after the hold (within CARD_ANSWER_S);
    a gen3 moment's, before the hold (within GEN3_ANSWER_S less GEN3_AFTER_S)."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    asked = []

    def soon(*a, **kw):
        asked.append(kw)
        return True

    with patch.object(decider, "shadow_soon", side_effect=soon):
        await _offer(_req("kayak"))
        await _offer(_req("gen3", card="kayak", visitor_id="visitor-gen3-00002"))
    card, gen3 = asked
    assert card["deep"] is False and 0 < card["left_s"] <= decider.CARD_ANSWER_S
    gen3_most = decider.GEN3_ANSWER_S - decider.GEN3_AFTER_S
    assert gen3["deep"] is True and decider.CARD_ANSWER_S < gen3["left_s"] <= gen3_most


@pytest.mark.asyncio
async def test_a_shadow_ask_that_starts_while_one_of_its_visit_is_out_is_counted(monkeypatch, caplog):
    """CodeRabbit: the shadow waits longer than "on", so a visit's next moment may start before the earlier step is
    kept. Counted and logged, not serialized. The branch not taken: another visit's ask, or one after the first
    ended."""
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    call = _model(_answer("wait", "too_early"), delay=0.2)
    with patch("app.ai.llm.call", call), caplog.at_level("INFO"):
        for vid in (VID, VID, "visitor-other-0003"):
            assert decider.shadow_soon(vid, "reader", lambda plan: _visit(), deep=False, shown=False)
        await decider.drain_for_tests()
        assert decider.DECIDER_HEALTH["shadow_overlap"] == 1 and caplog.text.count("overlap=yes") == 1
        assert decider._SHADOW_ASKING == {}
        assert decider.shadow_soon(VID, "reader", lambda plan: _visit(), deep=False, shown=False)
        await decider.drain_for_tests()
    assert decider.DECIDER_HEALTH["shadow_overlap"] == 1 and len(call.seen) == 4 and decider._SHADOW_ASKING == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("took_s, late", [(0.2007, True), (0.2, False)])
async def test_lateness_is_read_on_the_unrounded_time(monkeypatch, took_s, late):
    """CodeRabbit: 200.7 ms against a 200 ms wait is past it (rounded down to 200 it was not). The branch not taken:
    exactly the wait is in time. The decider's clock is driven by the fake model, so nothing here depends on timing."""
    monkeypatch.setenv("PROACTIVE_DECIDER_TIMEOUT_MS", "200")
    now = [0.0]

    async def call(task, **kw):
        now[0] += took_s
        return _answer("wait", "too_early")

    clock = SimpleNamespace(monotonic=lambda: now[0], time=time.time)
    with patch("app.ai.llm.call", call), patch.object(decider, "time", clock):
        d = await decider.decide(decider.Visit(trigger="kayak"), shadow=True)
    assert (d.by, d.budget_ms, d.late) == ("claude", 200, late)
