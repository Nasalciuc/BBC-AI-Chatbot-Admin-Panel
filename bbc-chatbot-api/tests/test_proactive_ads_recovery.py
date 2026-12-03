"""The recovery test: the row in place of an untouched Ads panel (app/services/proactive.py, ads_recovery; the handover
plan of 2 Dec 2026, part 2).

Pins: two arms stable per visitor, salted apart from every other test, "on" for the first ADS_RECOVERY_PERCENT buckets
(a first batch grows without moving anyone off "on"); at 0 no arm is named, /chat/live says nothing and a recovery ask
gets a "no" that is neither arm; the "off" arm is asked and counted, never shown; the "on" arm gets the row as the quote
moment writes it today; nothing is written; the word is kept to the one the widget says; and the branch not taken: the
quote moment and its row, asked as today, answer exactly as they did.
"""

import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.api.chat import ProactiveOfferRequest, chat_live, LivePassRequest, proactive_offer
from app.experiments import bucket
from app.models.trip_context import TripContext
from app.services import card_words, proactive

_TRIP = TripContext(source="ads", destination_code="FCO")
_RECOVERY = dict(place="form", recovery=proactive.ADS_RECOVERY)


def _visitor(arm: str, percent: int = 50) -> str:
    """A visitor id on `arm` ("on", "off") with the test at `percent`."""
    for i in range(1000):
        vid = f"visitor-ads-recovery-{i:04d}"
        if (bucket(proactive.ADS_RECOVERY_EXPERIMENT, vid) < percent) == (arm == "on"):
            return vid
    raise AssertionError(arm)


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    flags._reset_for_tests()
    for k in ("PROACTIVE_ENABLED", "PROACTIVE_PERCENT", "PROACTIVE_TRIGGERS", "FORM_LEFT_TEST", "ADS_RECOVERY_PERCENT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROACTIVE_ENABLED", "true")
    monkeypatch.setenv("PROACTIVE_PERCENT", "100")
    saved = {k: (dict(v) if isinstance(v, dict) else v) for k, v in proactive.PROACTIVE_HEALTH.items()}
    for k, v in proactive.PROACTIVE_HEALTH.items():
        if isinstance(v, dict):
            for kk in v:
                v[kk] = 0
        elif isinstance(v, int):
            proactive.PROACTIVE_HEALTH[k] = 0
    yield
    proactive.PROACTIVE_HEALTH.clear()
    proactive.PROACTIVE_HEALTH.update(saved)
    flags._reset_for_tests()


def _on(monkeypatch, percent: int = 50):
    monkeypatch.setenv("ADS_RECOVERY_PERCENT", str(percent))


# --- the arms -------------------------------------------------------------

def test_the_arms_are_stable_and_half_each_at_fifty(monkeypatch):
    _on(monkeypatch)
    ids = [f"v-{i:05d}-xyzw" for i in range(10_000)]
    arms = [proactive.ads_recovery_arm(v) for v in ids]
    assert arms == [proactive.ads_recovery_arm(v) for v in ids]
    assert set(arms) == {"on", "off"}
    assert 0.47 < arms.count("on") / len(ids) < 0.53
    # Salted apart: neither test 1's buckets nor the proactive chat's decide this arm.
    for other in (proactive.FORM_LEFT_EXPERIMENT, proactive.EXPERIMENT):
        assert [bucket(other, v) < 50 for v in ids[:2000]] != [a == "on" for a in arms[:2000]]


def test_a_first_batch_grows_without_moving_anyone_off_on(monkeypatch):
    ids = [f"v-{i:05d}-xyzw" for i in range(5_000)]
    _on(monkeypatch, 10)
    first = {v for v in ids if proactive.ads_recovery_arm(v) == "on"}
    assert 0.07 < len(first) / len(ids) < 0.13
    monkeypatch.setenv("ADS_RECOVERY_PERCENT", "50")
    flags._reset_for_tests()
    grown = {v for v in ids if proactive.ads_recovery_arm(v) == "on"}
    assert first < grown


@pytest.mark.parametrize("raw", [None, "0", "-5", "abc", ""])
def test_no_arm_while_the_test_is_off(monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv("ADS_RECOVERY_PERCENT", raw)
    assert proactive.ads_recovery_percent() == 0
    assert proactive.ads_recovery_arm(_visitor("on")) is None


def test_no_arm_without_a_visitor_and_the_percent_stops_at_a_hundred(monkeypatch):
    _on(monkeypatch)
    assert proactive.ads_recovery_arm(None) is None
    assert proactive.ads_recovery_arm("") is None
    monkeypatch.setenv("ADS_RECOVERY_PERCENT", "250")
    flags._reset_for_tests()
    assert proactive.ads_recovery_percent() == 100
    assert proactive.ads_recovery_arm(_visitor("off")) == "on"


# --- the answers ----------------------------------------------------------

def test_the_off_arm_is_asked_and_counted_never_shown(monkeypatch):
    _on(monkeypatch)
    with patch("app.db.supabase.get_client", side_effect=AssertionError("offer wrote")):
        out = proactive.offer(_visitor("off"), "quote", _TRIP, refused=["email"], **_RECOVERY)
    assert out == {"show": False, "arm": proactive.ADS_RECOVERY_OFF, "trigger": "quote", "message": None,
                   "quick_replies": [], "ads_recovery": "off"}
    assert proactive.PROACTIVE_HEALTH["ads_recovery_offers"] == 1
    assert proactive.PROACTIVE_HEALTH["ads_recovery_off"] == 1
    assert proactive.PROACTIVE_HEALTH["ads_recovery_shown"] == 0
    assert proactive.PROACTIVE_HEALTH["shown"] == 0


@pytest.mark.parametrize("lang", [None, "es"])
def test_the_on_arm_gets_the_row_as_the_quote_moment_writes_it(monkeypatch, lang):
    _on(monkeypatch)
    vid = _visitor("on")
    today = proactive.offer(vid, "quote", _TRIP, refused=["email"], lang=lang, place="form")
    assert (today["show"], today["variant"], today["arm"]) == (True, proactive.ROW, "proactive")
    with patch("app.db.supabase.get_client", side_effect=AssertionError("offer wrote")):
        row = proactive.offer(vid, "quote", _TRIP, refused=["email"], lang=lang, **_RECOVERY)
    assert row["arm"] == proactive.ADS_RECOVERY_ON
    assert row["ads_recovery"] == "on"
    # The same words, buttons and language: only the arm's name and the test's key differ.
    assert {k: v for k, v in row.items() if k not in ("arm", "ads_recovery")} == \
        {k: v for k, v in today.items() if k != "arm"}
    assert row["buttons"] == card_words.row_buttons(lang)
    assert proactive.PROACTIVE_HEALTH["ads_recovery_shown"] == 1
    assert proactive.PROACTIVE_HEALTH["ads_recovery_off"] == 0
    assert proactive.PROACTIVE_HEALTH["shown"] == 2


def test_no_form_to_stand_beside_no_row_and_the_arm_stays_the_visitors(monkeypatch):
    _on(monkeypatch)
    out = proactive.offer(_visitor("on"), "quote", _TRIP, recovery=proactive.ADS_RECOVERY)
    assert (out["show"], out["arm"], out["reason"]) == (False, proactive.ADS_RECOVERY_ON, "no_row")
    assert proactive.PROACTIVE_HEALTH["ads_recovery_shown"] == 0


def test_a_no_that_is_neither_arm_when_there_is_none_to_name(monkeypatch):
    # The test off, asked by a widget that kept its arm from before: no row, no arm on record.
    out = proactive.offer(_visitor("on"), "quote", _TRIP, **_RECOVERY)
    assert out == {"show": False, "arm": proactive.ADS_RECOVERY_NONE, "trigger": "quote", "message": None,
                   "quick_replies": [], "reason": "test_off"}
    _on(monkeypatch)
    assert proactive.offer(None, "quote", _TRIP, **_RECOVERY)["reason"] == "no_visitor_id"
    # The quote moment switched off: neither arm had its moment.
    monkeypatch.setenv("PROACTIVE_TRIGGERS", "kayak,ads")
    flags._reset_for_tests()
    for arm in ("on", "off"):
        out = proactive.offer(_visitor(arm), "quote", _TRIP, **_RECOVERY)
        assert (out["show"], out["arm"], out["reason"]) == (False, proactive.ADS_RECOVERY_NONE, "trigger_off")
    assert proactive.PROACTIVE_HEALTH["ads_recovery_off"] == 0
    assert proactive.PROACTIVE_HEALTH["ads_recovery_shown"] == 0


def test_the_feature_off_and_the_proactive_chats_control_see_no_row(monkeypatch):
    _on(monkeypatch)
    monkeypatch.setenv("PROACTIVE_PERCENT", "0")
    out = proactive.offer(_visitor("on"), "quote", _TRIP, **_RECOVERY)
    assert (out["show"], out["arm"], out["ads_recovery"]) == (False, "control", "on")
    monkeypatch.setenv("PROACTIVE_ENABLED", "false")
    flags._reset_for_tests()
    assert proactive.offer(_visitor("on"), "quote", _TRIP, **_RECOVERY)["arm"] == "off"


def test_the_branch_not_taken_the_quote_moment_and_its_row_answer_as_before(monkeypatch):
    """ADS_RECOVERY_PERCENT on changes nothing for a moment asked as today (no `recovery`), on either arm, and the
    word says nothing on a moment that is not the quote's."""
    asks = [
        ("quote", dict(refused=["email"])), ("quote", dict(place="form")), ("quote", dict(refused=["email"], place="form")),
        ("ads", dict()), ("kayak", dict()), ("reader", dict()), ("note", dict()),
    ]
    for arm in ("on", "off"):
        vid = _visitor(arm)
        before = [proactive.offer(vid, t, _TRIP, **kw) for t, kw in asks]
        _on(monkeypatch)
        flags._reset_for_tests()
        after = [proactive.offer(vid, t, _TRIP, **kw) for t, kw in asks]
        assert after == before, arm
        worded = [proactive.offer(vid, t, _TRIP, recovery=proactive.ADS_RECOVERY, **kw) for t, kw in asks if t != "quote"]
        assert worded == [a for a, (t, _) in zip(after, asks) if t != "quote"], arm
        monkeypatch.delenv("ADS_RECOVERY_PERCENT")
        flags._reset_for_tests()
    assert proactive.PROACTIVE_HEALTH["ads_recovery_offers"] == 0


def test_test_1s_row_after_a_card_is_still_test_1s(monkeypatch):
    """The two tests ask for the same row by different words: `after_card` alone stays test 1's answer."""
    _on(monkeypatch)
    monkeypatch.setenv("FORM_LEFT_TEST", "true")
    flags._reset_for_tests()
    vid = next(v for v in (f"visitor-both-{i:04d}" for i in range(2000))
               if proactive.form_left_arm(v) == "a" and proactive.ads_recovery_arm(v) == "off")
    row = proactive.offer(vid, "quote", _TRIP, place="form", after_card=True)
    assert (row["show"], row["arm"]) == (True, "form_left_a")
    assert proactive.PROACTIVE_HEALTH["ads_recovery_offers"] == 0
    # Asked as the recovery, the same visitor gets the recovery test's answer: its "off" arm.
    out = proactive.offer(vid, "quote", _TRIP, **_RECOVERY)
    assert (out["show"], out["arm"]) == (False, proactive.ADS_RECOVERY_OFF)
    assert proactive.PROACTIVE_HEALTH["form_left_offers"] == 1


# --- what the widget sends, and what it is told ----------------------------

def test_the_word_is_kept_to_the_one_the_widget_says_never_a_422():
    ask = dict(visitor_id="visitor-0123456789", trigger="quote")
    assert ProactiveOfferRequest(**ask, recovery="ads_panel").recovery == "ads_panel"
    for other in ("bing", "", True, 1, ["ads_panel"], {"a": 1}):
        assert ProactiveOfferRequest(**ask, recovery=other).recovery is None
    assert ProactiveOfferRequest(**ask).recovery is None


@pytest.mark.asyncio
async def test_the_route_answers_a_recovery_ask_by_the_arms(monkeypatch):
    _on(monkeypatch)
    with patch("app.services.closing.is_within_team_hours", return_value=True):
        row = await proactive_offer(ProactiveOfferRequest(
            visitor_id=_visitor("on"), trigger="quote", place="form", refused=["email"], recovery="ads_panel"), None)
        no = await proactive_offer(ProactiveOfferRequest(
            visitor_id=_visitor("off"), trigger="quote", place="form", refused=["email"], recovery="ads_panel"), None)
        today = await proactive_offer(ProactiveOfferRequest(
            visitor_id=_visitor("off"), trigger="quote", place="form", refused=["email"]), None)
    assert (row["show"], row["arm"], row["variant"]) == (True, proactive.ADS_RECOVERY_ON, proactive.ROW)
    assert (no["show"], no["arm"]) == (False, proactive.ADS_RECOVERY_OFF)
    # The "off" arm's own quote row, asked as today, still comes: the test holds back only the row in the panel's place.
    assert (today["show"], today["arm"], today["variant"]) == (True, "proactive", proactive.ROW)


def _live_request():
    req = MagicMock()
    req.headers = {}
    req.client.host = "203.0.113.7"
    return req


@pytest.mark.asyncio
@pytest.mark.parametrize("percent", [0, 50])
async def test_chat_live_names_the_arm_only_while_the_test_runs(monkeypatch, percent):
    _on(monkeypatch, percent)
    monkeypatch.setenv("FORM_LEFT_TEST", "true")
    vid = _visitor("on")
    with patch("app.services.live_visitors.widget_pass", AsyncMock(return_value={"enabled": False})), \
         patch("app.services.agent_first_test.side", return_value=None):
        res = await chat_live(LivePassRequest(visitor_id=vid), _live_request())
    body = json.loads(res.body)
    # Test 1's arm rides beside it, as before.
    assert body["form_left"] in ("off", "a", "b")
    if percent:
        assert body["ads_recovery"] == "on"
    else:
        assert "ads_recovery" not in body


@pytest.mark.asyncio
async def test_chat_live_names_the_arm_on_the_agent_first_tests_alex_side_too(monkeypatch):
    from app.services import agent_first_test

    _on(monkeypatch)
    with patch("app.services.agent_first_test.side", return_value=agent_first_test.ALEX), \
         patch("app.services.visit_registry.registry_enabled", return_value=False):
        res = await chat_live(LivePassRequest(visitor_id=_visitor("off")), _live_request())
    assert json.loads(res.body) == {"enabled": False, "test": agent_first_test.ALEX, "ads_recovery": "off"}
