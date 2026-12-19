"""What the decider said earlier in the visit, and the card it showed (app/services/proactive_plan.py; owner, 19 Dec
2026).

Pins: the steps are kept for the visit (the last MAX_STEPS, LIFE_S) in Redis, else in this process's bounded memory;
a read or a write that fails is logged and counted and never raises (the moment is then decided as the visit's first);
the chat a card opened is tagged with that card's value cell and who decided it, and only a chat opened by that card.
"""

import asyncio
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.infra import redis_client
from app.services import proactive_plan as plan
from tests.fake_redis import FakeRedis

VID = "visitor-0123456789"


@pytest.fixture(autouse=True)
def _clean():
    plan._reset_for_tests()
    yield
    plan._reset_for_tests()
    redis_client.set_client_for_tests(None)


@pytest.fixture
def redis():
    fake = FakeRedis()
    redis_client.set_client_for_tests(fake)
    with patch("config.settings.settings.redis_url", "redis://fake"):
        yield fake
    redis_client.set_client_for_tests(None)


@pytest.mark.asyncio
async def test_the_steps_are_kept_for_the_visit_in_redis(redis):
    for i in range(plan.MAX_STEPS + 2):
        await plan.note_step(VID, {"moment": "gen3", "age_s": 15 * i, "action": "wait", "reason": "warming_up",
                                   "by": "claude", "at": 1, "evil": "<script>"})
    kept = await plan.read(VID)
    assert len(kept["steps"]) == plan.MAX_STEPS and kept["steps"][-1]["age_s"] == 15 * (plan.MAX_STEPS + 1)
    assert "evil" not in kept["steps"][0]
    assert redis.expires[plan.KEY.format(vid=VID)] > 0
    assert plan.PLAN_HEALTH["writes"] == plan.MAX_STEPS + 2 and plan.PLAN_HEALTH["read_failures"] == 0


@pytest.mark.asyncio
async def test_a_slow_answer_is_not_a_redis_that_is_away(redis):
    """Our own short wait running out must not start the shared client's cooldown; a Redis that fails does."""
    async def slow(*a, **k):
        await asyncio.sleep(1)

    step = {"moment": "kayak", "action": "wait", "reason": "too_early", "by": "claude"}
    with patch("app.infra.redis_client.redis_failed") as failed:
        with patch.object(plan, "TIMEOUT_S", 0.01), patch.object(redis, "get", slow), patch.object(redis, "set", slow):
            await plan.note_step(VID, step)
            assert (await plan.read(VID))["steps"][0]["action"] == "wait"   # kept in memory meanwhile
        assert not failed.called and plan.PLAN_HEALTH["read_failures"] >= 1 and plan.PLAN_HEALTH["write_failures"] == 1
        redis.down = True
        await plan.read(VID)
        assert failed.call_count == 1


@pytest.mark.asyncio
async def test_without_redis_the_process_remembers_bounded():
    await plan.note_step(VID, {"moment": "kayak", "action": "never", "reason": "low_interest", "by": "claude"})
    assert plan.said_never(await plan.read(VID))["reason"] == "low_interest"
    with patch.object(plan, "MEMORY_MAX", 3):
        for i in range(5):
            await plan.note_step(f"visitor-{i:012d}", {"moment": "kayak", "action": "wait"})
    assert len(plan._MEMORY) == 3 and plan.PLAN_HEALTH["in_memory"] == 6
    assert await plan.read("") == {} and await plan.read(None) == {}


@pytest.mark.asyncio
async def test_redis_away_is_logged_counted_and_never_raises(redis, caplog):
    redis.down = True
    assert await plan.read(VID) == {}
    assert plan.PLAN_HEALTH["read_failures"] == 1 and "not read" in caplog.text
    # Redis is then skipped for its cooldown (app.infra.redis_client): the plan goes to this process's memory
    await plan.note_step(VID, {"moment": "gen3", "action": "wait"})
    assert plan.PLAN_HEALTH["in_memory"] == 1 and plan.PLAN_HEALTH["write_failures"] == 0
    # a write Redis refuses, outside the cooldown, is logged, counted and kept in memory too
    redis_client.set_client_for_tests(redis)
    await plan._write(VID, {"steps": [{"moment": "kayak", "action": "wait"}]})
    assert plan.PLAN_HEALTH["write_failures"] == 1 and "not written" in caplog.text
    # what could not be written is read from this process's memory meanwhile
    redis.down = False
    redis_client.set_client_for_tests(redis)
    assert (await plan.read(VID))["steps"][0]["moment"] == "kayak"


@pytest.mark.asyncio
async def test_an_unreadable_plan_is_none(redis, caplog):
    await redis.set(plan.KEY.format(vid=VID), "{not json")
    assert await plan.read(VID) == {}
    assert plan.PLAN_HEALTH["read_failures"] == 1 and "unreadable" in caplog.text
    await redis.set(plan.KEY.format(vid=VID), '{"steps": "x", "card": [1]}')
    assert await plan.read(VID) == {}


@pytest.mark.asyncio
async def test_the_chat_a_card_opened_carries_its_cell(redis):
    assert await plan.card_tag(VID, "kayak") == {}
    await plan.note_card(VID, {"cell": "kayak:b", "trigger": "kayak", "by": "bandit", "model": "haiku", "at": 1})
    assert await plan.card_tag(VID, "kayak") == {"value_cell": "kayak:b", "decider_by": "bandit"}
    # a chat another card opened (a tapped note, the quote form's row) is not this card's
    assert await plan.card_tag(VID, "note") == {}
    # a cell that is not one of ours is no tag
    await plan.note_card(VID, {"cell": "evil", "trigger": "kayak"})
    assert await plan.card_tag(VID, "kayak") == {}
    assert plan.PLAN_HEALTH["tagged"] == 1
