"""What the decider said earlier in the visit, and the card it showed (app/services/proactive_plan.py; owner, 19 Dec
2026).

Pins: the steps are kept for the visit (the last MAX_STEPS, LIFE_S) as a list in Redis, else in this process's bounded
memory; the card is a key of its own, so a step and a card written at once never undo each other; a write that fails is
kept in memory and read back beside what Redis holds once it answers again (a "never" is not lost), each step once; a
read or a write that fails is logged and counted and never raises (the moment is then decided as the visit's first);
a card counted in its value cell replaces the one kept, an uncounted one is kept only where none is; the chat a card
opened carries that card's cell only when the card was counted there, who decided it either way, and only a chat opened
by that card; a card the decider does not weigh makes the plan forget the earlier one.
"""

import asyncio
import json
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
STEPS = plan.STEPS_KEY.format(vid=VID)
CARD = plan.CARD_KEY.format(vid=VID)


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


def _step(i, action="wait"):
    return {"moment": "gen3", "age_s": 15 * i, "action": action, "reason": "warming_up", "by": "claude", "at": 100 + i}


@pytest.mark.asyncio
async def test_the_steps_are_kept_for_the_visit_as_a_list_in_redis(redis):
    for i in range(plan.MAX_STEPS + 2):
        await plan.note_step(VID, {**_step(i), "evil": "<script>"})
    kept = await plan.read(VID)
    assert len(kept["steps"]) == plan.MAX_STEPS and kept["steps"][-1]["age_s"] == 15 * (plan.MAX_STEPS + 1)
    assert "evil" not in kept["steps"][0]
    # the list itself holds no more than MAX_STEPS, and lives LIFE_S from its last step
    assert len(redis.kv[STEPS]) == plan.MAX_STEPS and redis.expires[STEPS] > 0
    assert plan.PLAN_HEALTH["writes"] == plan.MAX_STEPS + 2 and plan.PLAN_HEALTH["read_failures"] == 0
    # a step of no known keys is no step
    await plan.note_step(VID, {"evil": 1})
    assert len((await plan.read(VID))["steps"]) == plan.MAX_STEPS and plan.PLAN_HEALTH["writes"] == plan.MAX_STEPS + 2


@pytest.mark.asyncio
async def test_a_step_and_a_card_written_at_once_never_undo_each_other(redis):
    card = {"cell": "kayak:b", "trigger": "kayak", "by": "claude", "at": 101, "counted": True}
    await asyncio.gather(plan.note_step(VID, _step(1)), plan.note_card(VID, card),
                         plan.note_step(VID, _step(2, "now")))
    kept = await plan.read(VID)
    assert [s["action"] for s in kept["steps"]] == ["wait", "now"] and kept["card"] == card


@pytest.mark.asyncio
async def test_a_slow_answer_is_not_a_redis_that_is_away(redis):
    """Our own short wait running out must not start the shared client's cooldown; a Redis that fails does."""
    async def slow(*a, **k):
        await asyncio.sleep(1)

    with patch("app.infra.redis_client.redis_failed") as failed:
        with patch.object(plan, "TIMEOUT_S", 0.01), patch.object(redis, "lrange", slow), \
             patch.object(redis, "rpush", slow), patch.object(redis, "set", slow):
            await plan.note_step(VID, _step(1))
            await plan.note_card(VID, {"cell": "kayak:b", "trigger": "kayak", "by": "rules", "counted": True})
            kept = await plan.read(VID)
            # kept in memory meanwhile
            assert kept["steps"][0]["action"] == "wait" and kept["card"]["cell"] == "kayak:b"
        assert not failed.called and plan.PLAN_HEALTH["read_failures"] >= 1 and plan.PLAN_HEALTH["write_failures"] == 2
        redis.down = True
        await plan.read(VID)
        assert failed.call_count == 1


@pytest.mark.asyncio
async def test_a_never_whose_write_failed_still_holds_once_redis_answers_again(redis, caplog):
    await plan.note_step(VID, _step(1))
    with patch.object(redis, "rpush", side_effect=ConnectionError("refused")):
        await plan.note_step(VID, _step(2, "never"))
    assert plan.PLAN_HEALTH["write_failures"] == 1 and "not written" in caplog.text
    # Redis answers again (its cooldown over): the read gives its steps and the one memory kept, each once, in order
    redis_client.set_client_for_tests(redis)
    await plan.note_step(VID, _step(3))
    kept = await plan.read(VID)
    assert [s["action"] for s in kept["steps"]] == ["wait", "never", "wait"]
    assert plan.said_never(kept)["at"] == 102
    # a write that landed though its answer came late is in both places: read once
    plan._memory_step(VID, _step(3))
    assert [s["at"] for s in (await plan.read(VID))["steps"]] == [101, 102, 103]


@pytest.mark.asyncio
async def test_without_redis_the_process_remembers_bounded():
    await plan.note_step(VID, {"moment": "kayak", "action": "never", "reason": "low_interest", "by": "claude"})
    assert plan.said_never(await plan.read(VID))["reason"] == "low_interest"
    with patch.object(plan, "MEMORY_MAX", 3):
        for i in range(5):
            await plan.note_step(f"visitor-{i:012d}", {"moment": "kayak", "action": "wait"})
    assert len(plan._MEMORY) == 3 and plan.PLAN_HEALTH["in_memory"] == 6
    assert await plan.read("") == {} and await plan.read(None) == {}
    for _ in range(plan.MAX_STEPS + 2):
        await plan.note_step(VID, {"moment": "kayak", "action": "wait"})
    assert len((await plan.read(VID))["steps"]) == plan.MAX_STEPS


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
    await plan.note_card(VID, {"cell": "ads:c", "trigger": "ads", "by": "rules", "counted": True})
    redis_client.set_client_for_tests(redis)
    await plan.forget_card("visitor-other-0001")
    assert plan.PLAN_HEALTH["write_failures"] == 2 and "not written" in caplog.text
    # what could not be written is read from this process's memory meanwhile
    redis.down = False
    redis_client.set_client_for_tests(redis)
    kept = await plan.read(VID)
    assert kept["steps"][0]["moment"] == "gen3" and kept["card"]["cell"] == "ads:c"


@pytest.mark.asyncio
async def test_an_unreadable_part_is_none(redis, caplog):
    await redis.rpush(STEPS, "{not json", json.dumps(_step(1)), json.dumps(["x"]))
    assert await plan.read(VID) == {"steps": [_step(1)]}
    assert plan.PLAN_HEALTH["read_failures"] == 1 and "unreadable" in caplog.text
    # the card apart, beside steps that all read
    await redis.delete(STEPS)
    await redis.rpush(STEPS, json.dumps(_step(1)))
    await redis.set(CARD, "{not json")
    assert await plan.read(VID) == {"steps": [_step(1)]} and plan.PLAN_HEALTH["read_failures"] == 2
    await redis.set(CARD, "[1]")
    assert "card" not in await plan.read(VID) and plan.PLAN_HEALTH["read_failures"] == 3
    # what reads is no failure
    await redis.set(CARD, json.dumps({"cell": "kayak:b", "trigger": "kayak", "at": 1}))
    assert (await plan.read(VID))["card"] == {"cell": "kayak:b", "trigger": "kayak", "at": 1}
    assert plan.PLAN_HEALTH["read_failures"] == 3


@pytest.mark.asyncio
async def test_a_counted_card_replaces_the_one_kept_and_an_uncounted_one_only_none(redis):
    seen = {"cell": "kayak:b", "trigger": "kayak", "by": "rules", "at": 1, "counted": True}
    await plan.note_card(VID, seen)
    # the visitor's second card of the day (not counted), say one the widget dropped, does not take its place
    await plan.note_card(VID, {"cell": "kayak:c", "trigger": "kayak", "by": "claude", "at": 2, "counted": False})
    assert (await plan.read(VID))["card"] == seen
    other = "visitor-9999999999"
    await plan.note_card(other, {"cell": "ads:a", "trigger": "ads", "by": "claude", "at": 3, "counted": False})
    assert (await plan.read(other))["card"]["cell"] == "ads:a"
    await plan.note_card(other, {"cell": "ads:b", "trigger": "ads", "by": "claude", "at": 4, "counted": True})
    assert (await plan.read(other))["card"]["cell"] == "ads:b"
    # the same in this process's memory, without Redis
    redis_client.set_client_for_tests(None)
    with patch("config.settings.settings.redis_url", ""):
        await plan.note_card("visitor-memory-01", seen)
        await plan.note_card("visitor-memory-01", {**seen, "cell": "kayak:c", "counted": False})
        assert (await plan.read("visitor-memory-01"))["card"] == seen


@pytest.mark.asyncio
async def test_the_card_read_is_the_counted_one_else_the_later_one(redis):
    counted = {"cell": "kayak:b", "trigger": "kayak", "by": "rules", "at": 1, "counted": True}
    # a counted card whose write failed is kept in memory; Redis then takes an uncounted one (it held none)
    with patch.object(redis, "set", side_effect=ConnectionError("refused")):
        await plan.note_card(VID, counted)
    redis_client.set_client_for_tests(redis)
    await plan.note_card(VID, {**counted, "cell": "kayak:c", "at": 2, "counted": False})
    assert (await plan.read(VID))["card"] == counted
    # between two counted ones, the later
    other = "visitor-9999999999"
    await plan.note_card(other, counted)
    plan._memory_card(other, {**counted, "cell": "kayak:d", "at": 5})
    assert (await plan.read(other))["card"]["cell"] == "kayak:d"
    plan._memory_card(other, {**counted, "cell": "kayak:e", "at": 0})
    assert (await plan.read(other))["card"]["cell"] == "kayak:b"


@pytest.mark.asyncio
async def test_the_chat_a_card_opened_carries_its_cell_only_when_the_card_was_counted(redis):
    assert await plan.card_tag(VID, "kayak") == {}
    await plan.note_card(VID, {"cell": "kayak:b", "trigger": "kayak", "by": "bandit", "model": "haiku", "at": 1,
                               "counted": False})
    # not counted in its cell: its contact is no evidence of the cell's rate; who decided still goes with the chat
    assert await plan.card_tag(VID, "kayak") == {"decider_by": "bandit"}
    await plan.note_card(VID, {"cell": "kayak:b", "trigger": "kayak", "by": "bandit", "at": 2, "counted": True})
    assert await plan.card_tag(VID, "kayak") == {"value_cell": "kayak:b", "decider_by": "bandit"}
    # a chat another card opened (a tapped note, the quote form's row) is not this card's
    assert await plan.card_tag(VID, "note") == {}
    # a cell that is not one of ours is no tag
    await plan.note_card(VID, {"cell": "evil", "trigger": "kayak", "by": "claude", "at": 3, "counted": True})
    assert await plan.card_tag(VID, "kayak") == {}
    assert plan.PLAN_HEALTH["tagged"] == 2


@pytest.mark.asyncio
async def test_a_card_forgotten_tags_no_chat(redis):
    await plan.note_card(VID, {"cell": "quote:d", "trigger": "quote", "by": "rules", "at": 1, "counted": True})
    await plan.forget_card(VID)
    assert await plan.card_tag(VID, "quote") == {} and CARD not in redis.kv
    # an uncounted card may be kept again afterwards
    await plan.note_card(VID, {"cell": "quote:e", "trigger": "quote", "by": "rules", "at": 2, "counted": False})
    assert (await plan.read(VID))["card"]["cell"] == "quote:e"
    # in memory too
    redis_client.set_client_for_tests(None)
    with patch("config.settings.settings.redis_url", ""):
        await plan.note_card("visitor-memory-02", {"cell": "ads:c", "trigger": "ads", "at": 1, "counted": True})
        await plan.forget_card("visitor-memory-02")
        assert "card" not in await plan.read("visitor-memory-02")
        await plan.forget_card(None)
