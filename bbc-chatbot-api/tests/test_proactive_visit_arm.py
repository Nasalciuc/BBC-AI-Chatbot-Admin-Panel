"""The proactive chat's side on the whole visit (app/services/proactive.py visit_arm; owner, 21 Dec 2026: 5% of the
visitors see no card, and the visits with a lead are counted per side).

Pins: POST /chat/live names the visitor's side ("proactive_chat") only while some visitors get no card
(PROACTIVE_PERCENT below 100); the side is arm_for's, so the cards and the word never disagree; nothing is named while
everyone gets cards, while the proactive chat is off, with no visitor id or with a percent that is no number; and the
branch not taken: at 100 the answer is exactly what it was, and the cards answer as before whatever the word says.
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
from app.api.chat import LivePassRequest, chat_live
from app.experiments import bucket
from app.services import proactive


def _visitor(arm: str, percent: int = 95) -> str:
    """A visitor id on `arm` ("proactive", "control") with PROACTIVE_PERCENT at `percent`."""
    for i in range(5000):
        vid = f"visitor-visit-arm-{i:04d}"
        if (bucket(proactive.EXPERIMENT, vid) < percent) == (arm == "proactive"):
            return vid
    raise AssertionError(arm)


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    flags._reset_for_tests()
    for k in ("PROACTIVE_ENABLED", "PROACTIVE_PERCENT", "FORM_LEFT_TEST", "ADS_RECOVERY_PERCENT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROACTIVE_ENABLED", "true")
    yield
    flags._reset_for_tests()


def _live_request():
    req = MagicMock()
    req.headers = {}
    req.client.host = "203.0.113.7"
    return req


async def _live(vid: str) -> dict:
    with patch("app.services.live_visitors.widget_pass", AsyncMock(return_value={"enabled": False})), \
         patch("app.services.agent_first_test.side", return_value=None):
        res = await chat_live(LivePassRequest(visitor_id=vid), _live_request())
    return json.loads(res.body)


# --- the word itself ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("arm", ["proactive", "control"])
def test_the_side_is_arm_fors_while_some_visitors_get_no_card(monkeypatch, arm):
    monkeypatch.setenv("PROACTIVE_PERCENT", "95")
    vid = _visitor(arm)
    assert proactive.visit_arm(vid) == arm == proactive.arm_for(vid)


def test_about_five_in_a_hundred_are_on_the_control_side(monkeypatch):
    monkeypatch.setenv("PROACTIVE_PERCENT", "95")
    sides = [proactive.visit_arm(f"visitor-share-{i:05d}") for i in range(4000)]
    assert set(sides) == {"proactive", "control"}
    assert 0.03 < sides.count("control") / len(sides) < 0.07


@pytest.mark.parametrize("percent", ["100", "150"])
def test_no_side_while_everyone_gets_cards(monkeypatch, percent):
    monkeypatch.setenv("PROACTIVE_PERCENT", percent)
    assert proactive.visit_arm(_visitor("control")) is None
    assert proactive.visit_arm(_visitor("proactive")) is None


def test_no_side_with_the_flag_unset(monkeypatch):
    # Unset is 100: today's state, nothing to compare.
    assert proactive.visit_arm(_visitor("control")) is None


def test_at_zero_everyone_is_named_control(monkeypatch):
    monkeypatch.setenv("PROACTIVE_PERCENT", "0")
    assert proactive.visit_arm(_visitor("proactive")) == "control"


def test_no_side_while_the_proactive_chat_is_off(monkeypatch):
    monkeypatch.setenv("PROACTIVE_PERCENT", "95")
    monkeypatch.setenv("PROACTIVE_ENABLED", "false")
    assert proactive.visit_arm(_visitor("control")) is None


@pytest.mark.parametrize("vid", [None, ""])
def test_no_side_without_a_visitor(monkeypatch, vid):
    monkeypatch.setenv("PROACTIVE_PERCENT", "95")
    assert proactive.visit_arm(vid) is None


def test_a_percent_that_is_no_number_names_no_side_and_says_so(monkeypatch, caplog):
    # flag() turns a bad value into the default, so the int() is reached only if that ever changes: the word then
    # names no side and logs it, where a raise would cost the visitor their /chat/live answer.
    with patch("app.flags.flag", side_effect=lambda name, default: True if name == "PROACTIVE_ENABLED" else "many"):
        with caplog.at_level("WARNING"):
            assert proactive.visit_arm(_visitor("control")) is None
    assert any("PROACTIVE_PERCENT" in r.message for r in caplog.records)


# --- POST /chat/live ---------------------------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["proactive", "control"])
async def test_chat_live_names_the_side_while_some_visitors_get_no_card(monkeypatch, arm):
    monkeypatch.setenv("PROACTIVE_PERCENT", "95")
    body = await _live(_visitor(arm))
    assert body["proactive_chat"] == arm


@pytest.mark.asyncio
async def test_chat_live_says_nothing_of_it_at_a_hundred(monkeypatch):
    # The branch not taken: with everyone on cards the answer is exactly what it was before this word existed.
    monkeypatch.setenv("PROACTIVE_PERCENT", "100")
    assert await _live(_visitor("control")) == {"enabled": False}


@pytest.mark.asyncio
async def test_chat_live_names_the_side_on_the_agent_first_tests_alex_side_too(monkeypatch):
    from app.services import agent_first_test

    monkeypatch.setenv("PROACTIVE_PERCENT", "95")
    with patch("app.services.agent_first_test.side", return_value=agent_first_test.ALEX), \
         patch("app.services.visit_registry.registry_enabled", return_value=False):
        res = await chat_live(LivePassRequest(visitor_id=_visitor("control")), _live_request())
    assert json.loads(res.body) == {"enabled": False, "test": agent_first_test.ALEX, "proactive_chat": "control"}


@pytest.mark.asyncio
async def test_the_other_tests_arms_ride_beside_it(monkeypatch):
    monkeypatch.setenv("PROACTIVE_PERCENT", "95")
    monkeypatch.setenv("FORM_LEFT_TEST", "true")
    body = await _live(_visitor("proactive"))
    assert body["form_left"] in ("off", "a", "b")
    assert body["proactive_chat"] == "proactive"


# --- the cards do not read the word --------------------------------------------------------------------------------

def test_the_control_side_still_gets_no_card(monkeypatch):
    from app.models.trip_context import TripContext

    monkeypatch.setenv("PROACTIVE_PERCENT", "95")
    monkeypatch.setenv("PROACTIVE_TRIGGERS", "kayak")
    trip = TripContext(source="kayak", origin_code="JFK", destination_code="LHR")
    with patch("app.services.proactive._exposed"):
        out = proactive.offer(_visitor("control"), "kayak", trip, site="bbc")
    assert (out["show"], out["arm"]) == (False, "control")
