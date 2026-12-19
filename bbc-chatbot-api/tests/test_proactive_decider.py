"""gen 3 plus Claude decide when the chat opens by itself (app/services/proactive_decider.py; owner, 19 Dec 2026, and
"Fă mai avansată logica că e prea slabă").

Pins: what reaches the model is fixed words and numbers only (never the ad's search, a name or an address): the visit,
gen 3's scores, the visit's own events in words, the value of a card now and later, and the visit's earlier steps; the
answer is one of now, wait, never with a reason of the list and sure/close, from the tool or from JSON text; a gen3
moment is decided by the deep model, a card's moment by the fast one, each within its own time and by its flag; a close
call is tried both ways (the bandit) while exploring is on, and follows Claude's word when it is off; a visit that
already left a contact, or that Claude said never to, is answered without a call (the quote form's moment apart); no
answer in time, an error, a bad answer or the day's cap leave the decision to the rules, each counted apart; the offer
route follows the word while PROACTIVE_DECIDER is "on", only logs it while "shadow", and answers as today while "off"
(the branch not taken), never asks it for test 1, the row after a card or the recovery row, keeps each decision in the
visit's plan and counts each card shown in its value cell, whoever decided it; the chat a card opened is tagged with the
card's cell; the chat's prompt says why the chat opened and gen 3's band, from words of fixed lists.
"""

import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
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
              "PROACTIVE_DECIDER_PERCENT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROACTIVE_ENABLED", "true")
    monkeypatch.setenv("PROACTIVE_PERCENT", "100")
    saved = dict(decider.DECIDER_HEALTH)
    for k in decider.DECIDER_HEALTH:
        decider.DECIDER_HEALTH[k] = 0
    decider._day_count.update({"day": None, "n": 0})
    redis_client.set_client_for_tests(None)
    proactive_plan._reset_for_tests()
    proactive_value._reset_for_tests()
    proactive_value._ONLINE["at"] = time.monotonic()  # the counts are "fresh": no background read in these tests
    ab_exposure._reset_for_tests()
    yield
    ab_exposure._reset_for_tests()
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


async def _offer(req):
    with patch("app.services.closing.is_within_team_hours", return_value=True):
        return await proactive_offer(req, None)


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
    assert (decider._deep_timeout_s(), decider._timeout_s()) == (8.0, 1.5)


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


@pytest.mark.asyncio
async def test_the_days_cap_leaves_the_decision_to_the_rules_without_calling(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER_DAILY_MAX", "1")
    call = _model()
    with patch("app.ai.llm.call", call):
        first = await decider.decide(decider.Visit(trigger="kayak"))
        second = await decider.decide(decider.Visit(trigger="kayak"))
    assert first.by == "claude" and (second.by, second.fail) == ("rules", "capped")
    assert len(call.seen) == 1 and decider.DECIDER_HEALTH["capped"] == 1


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
async def test_off_answers_as_today_asks_no_one_and_still_counts_the_card(monkeypatch):
    call = _model()
    with patch("app.ai.llm.call", call), patch.object(proactive_plan, "read", wraps=proactive_plan.read) as read:
        out = await _offer(_req("kayak"))
        gen3 = await _offer(_req("gen3", card="kayak"))
    assert out["show"] is True and "decider" not in out
    assert gen3 == {"show": False, "arm": decider.GEN3_OFF, "trigger": "gen3", "message": None, "quick_replies": []}
    assert call.seen == [] and decider.DECIDER_HEALTH["gen3_off"] == 1
    # every card teaches the numbers, the rules' too: counted in its cell, kept for the chat it may open
    assert proactive_value.VALUE_HEALTH["counted_in_memory"] == 1
    assert read.await_count == 1  # the card's own write read the plan; the decider read none while off
    assert await proactive_plan.card_tag(VID, "kayak") == {"value_cell": "kayak:c", "decider_by": "rules"}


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
    assert out["decider"]["action"] == "now" and out["decider"]["reason"] == "paid_fast"
    assert await proactive_plan.card_tag(VID, "kayak") == {"value_cell": "kayak:c", "decider_by": "claude"}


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
    assert await proactive_plan.card_tag(VID, card) == {"value_cell": "kayak:c", "decider_by": "claude"}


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
async def test_shadow_only_logs_the_word(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "shadow")
    with patch("app.ai.llm.call", _model(_answer("wait", "too_early"))):
        kayak = await _offer(_req("kayak"))
        gen3 = await _offer(_req("gen3", card="kayak"))
    assert kayak["show"] is True and kayak["decider"]["action"] == "wait" and kayak["decider"]["mode"] == "shadow"
    assert gen3["show"] is False and gen3["arm"] == decider.DECIDER_SHADOW
    assert decider.DECIDER_HEALTH["shadow"] == 1


@pytest.mark.asyncio
async def test_the_running_tests_rows_and_a_visitor_without_cards_are_never_asked(monkeypatch):
    monkeypatch.setenv("PROACTIVE_DECIDER", "on")
    monkeypatch.setenv("FORM_LEFT_TEST", "true")
    call = _model(_answer("never", "other"))
    with patch("app.ai.llm.call", call):
        await _offer(_req("form_left"))
        await _offer(_req("quote", after_card=True))
        await _offer(_req("quote", recovery="ads_panel"))
        await _offer(_req("note"))
        assert call.seen == []
        monkeypatch.setenv("PROACTIVE_PERCENT", "0")
        flags._reset_for_tests()
        control = await _offer(_req("gen3", card="reader"))
        kayak = await _offer(_req("kayak"))
    assert call.seen == [] and control["arm"] == decider.GEN3_OFF
    # a moment that shows no card counts none in its cell, and leaves no card for a chat to be tagged with
    assert kayak["show"] is False and proactive_value.VALUE_HEALTH["counted_in_memory"] == 0
    assert await proactive_plan.card_tag(VID, "kayak") == {}


@pytest.mark.asyncio
async def test_the_chat_a_card_opened_is_tagged_with_its_cell():
    from app.api.chat import chat_init

    await proactive_plan.note_card(VID, {"cell": "ads:d", "trigger": "ads", "by": "bandit", "at": 1})
    req = MagicMock()
    req.headers = {}
    req.client = MagicMock(host="127.0.0.1")
    for trigger, expected in (("ads", {"value_cell": "ads:d", "decider_by": "bandit"}), ("note", None)):
        payload = ChatInitRequest(visitor_id=VID, proactive={"trigger": trigger})
        with patch("app.api.chat.is_blocked", new=AsyncMock(return_value=False)), \
             patch("app.services.proactive.note_enabled", return_value=True), \
             patch("app.services.conversation_service.get_or_create_conversation",
                   new=AsyncMock(return_value={"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"})), \
             patch("app.services.proactive.open_conversation",
                   new=AsyncMock(return_value={"content": "the opening", "created_at": "t"})) as opener:
            await chat_init(payload, req, None)
        assert opener.await_args.kwargs["contact"] == expected, trigger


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


def test_the_prompt_says_why_the_chat_opened_and_gen3s_band():
    prompt = _prompt({"opened_why": "stalled_form", "gen3_band": "high"})
    assert "Why the chat opened by itself: they started the quote form and stopped." in prompt
    assert "never mention it): high: they were close to sending a request" in prompt
    assert "they looked about to leave the site" in _prompt({"opened_why": "leaving_soon"})


def test_a_chat_without_them_has_neither_line():
    prompt = _prompt({"page_type": "route"})
    assert "Why the chat opened by itself" not in prompt and "a model of their visit" not in prompt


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
    assert await proactive_plan.card_tag(rules_vid, "kayak") == {"value_cell": "kayak:c", "decider_by": "rules"}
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
    elif mode == "shadow" or percent in (None, "100"):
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
