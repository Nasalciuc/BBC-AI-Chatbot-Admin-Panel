"""What the decider said earlier in the visit, and the cards it showed (app/services/proactive_plan.py; owner, 19 Dec
2026).

Pins: the steps are kept for the visit (the last MAX_STEPS, LIFE_S) as a list in Redis, else in this process's bounded
memory; each card is a key of its own under its id, so a step and a card written at once never undo each other; a
write that fails is kept in memory and read back beside what Redis holds once it answers again (a "never" is not lost),
each step once; a read or a write that fails is logged and counted and never raises (the moment is then decided as the
visit's first, the chat is tagged with nothing); every card is kept under its id, and the chat a card opened carries
the cell of the card it names, only when that card was counted there, who decided it either way, and nothing for a
chat that names no card, a card the plan does not have or a card of another moment (CodeRabbit #333: a counted card
the widget dropped, then an uncounted one shown in its place, must not give the second one's chat the first one's
cell).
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
CID = "0123456789ab"
CARD = plan.CARD_KEY.format(vid=VID, cid=CID)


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


def _card(cid=CID, **more):
    return {"id": cid, "cell": "kayak:b", "trigger": "kayak", "by": "rules", "at": 101, "counted": True, **more}


def test_a_card_id_is_ours_or_none():
    made = {plan.new_card_id() for _ in range(50)}
    assert len(made) == 50 and all(plan.card_id(c) == c for c in made)
    for odd in (None, "", "0123456789AB", "0123456789a", "0123456789abc", "../../etc", 123456789012, ["0123456789ab"]):
        assert plan.card_id(odd) is None, odd


def test_the_cards_on_their_way_are_bounded_and_settled_once():
    with patch.object(plan, "PENDING_MAX", 2):
        assert plan.card_pending(VID, "aaaaaaaaaaaa") and plan.card_pending(VID, "bbbbbbbbbbbb")
        assert plan.card_pending(VID, "cccccccccccc") is False
    assert plan.card_pending(None, "dddddddddddd") is False and plan.card_pending(VID, "not-an-id") is False
    plan.card_settled(VID, "aaaaaaaaaaaa")
    plan.card_settled(VID, "eeeeeeeeeeee")  # none on its way: nothing
    assert set(plan._PENDING) == {(VID, "bbbbbbbbbbbb")}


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
    await asyncio.gather(plan.note_step(VID, _step(1)), plan.note_card(VID, {**_card(), "evil": "<script>"}),
                         plan.note_step(VID, _step(2, "now")))
    kept = await plan.read(VID)
    assert [s["action"] for s in kept["steps"]] == ["wait", "now"] and "card" not in kept
    # the card under its own key, its known keys only, for CARD_LIFE_S (longer than the visit's steps: the widget keeps
    # the card's opening across the session's pages)
    assert json.loads(redis.kv[CARD]) == _card()
    assert redis.expires[CARD] - redis.clock() > plan.LIFE_S and plan.CARD_LIFE_S > plan.LIFE_S
    assert await plan.card_tag(VID, "kayak", CID) == {"value_cell": "kayak:b", "decider_by": "rules"}


@pytest.mark.asyncio
async def test_a_slow_answer_is_not_a_redis_that_is_away(redis):
    """Our own short wait running out must not start the shared client's cooldown; a Redis that fails does."""
    async def slow(*a, **k):
        await asyncio.sleep(1)

    with patch("app.infra.redis_client.redis_failed") as failed:
        with patch.object(plan, "TIMEOUT_S", 0.01), patch.object(redis, "lrange", slow), \
             patch.object(redis, "rpush", slow), patch.object(redis, "set", slow), patch.object(redis, "get", slow):
            await plan.note_step(VID, _step(1))
            await plan.note_card(VID, _card())
            kept = await plan.read(VID)
            # kept in memory meanwhile: the steps for the decider, the card for its chat
            assert kept["steps"][0]["action"] == "wait"
            assert (await plan.card_tag(VID, "kayak", CID))["value_cell"] == "kayak:b"
            # a card memory does not have is asked of Redis, which is slow: no tag, and no cooldown
            assert await plan.card_tag(VID, "kayak", "ba9876543210") == {}
        assert not failed.called and plan.PLAN_HEALTH["read_failures"] == 2 and plan.PLAN_HEALTH["write_failures"] == 2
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
    # the branch not taken: the same step said twice in Redis is two steps (only the memory's copy is dropped)
    other = "visitor-9999999999"
    await plan.note_step(other, _step(4))
    await plan.note_step(other, _step(4))
    assert len((await plan.read(other))["steps"]) == 2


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
    # a visit's cards: the last MAX_CARDS, each under its id
    ids = [f"{i:012x}" for i in range(plan.MAX_CARDS + 2)]
    for cid in ids:
        await plan.note_card(VID, _card(cid))
    assert await plan.card_tag(VID, "kayak", ids[0]) == {} and await plan.card_tag(VID, "kayak", ids[1]) == {}
    assert [(await plan.card_tag(VID, "kayak", cid)).get("value_cell") for cid in ids[2:]] == ["kayak:b"] * (
        plan.MAX_CARDS)
    # the same card noted again is one card, the latest
    await plan.note_card(VID, _card(ids[2], cell="kayak:c"))
    assert len(plan._memory_get(VID)["cards"]) == plan.MAX_CARDS
    assert (await plan.card_tag(VID, "kayak", ids[2]))["value_cell"] == "kayak:c"
    # no visitor id, no card id: nothing kept, nothing read
    await plan.note_card(None, _card())
    await plan.note_card("visitor-noid-0001", {**_card(), "id": None})
    assert plan._memory_get("visitor-noid-0001") == {} and await plan.card_tag(None, "kayak", CID) == {}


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
    await plan.note_card(VID, _card(cell="ads:c", trigger="ads"))
    redis_client.set_client_for_tests(redis)
    await plan.note_step("visitor-other-0001", {"moment": "gen3", "action": "wait"})
    assert plan.PLAN_HEALTH["write_failures"] == 2 and "not written" in caplog.text
    # a card Redis cannot give: no tag, logged and counted
    redis_client.set_client_for_tests(redis)
    assert await plan.card_tag(VID, "ads", "ba9876543210") == {}
    assert plan.PLAN_HEALTH["read_failures"] == 2 and "card was not read" in caplog.text
    # what could not be written is read from this process's memory meanwhile
    redis.down = False
    redis_client.set_client_for_tests(redis)
    kept = await plan.read(VID)
    assert kept["steps"][0]["moment"] == "gen3"
    assert await plan.card_tag(VID, "ads", CID) == {"value_cell": "ads:c", "decider_by": "rules"}


@pytest.mark.asyncio
async def test_an_unreadable_part_is_none(redis, caplog):
    await redis.rpush(STEPS, "{not json", json.dumps(_step(1)), json.dumps(["x"]))
    assert await plan.read(VID) == {"steps": [_step(1)]}
    assert plan.PLAN_HEALTH["read_failures"] == 1 and "unreadable" in caplog.text
    # a card apart: what does not read is no card (no tag), counted and logged
    await redis.set(CARD, "{not json")
    assert await plan.card_tag(VID, "kayak", CID) == {} and plan.PLAN_HEALTH["read_failures"] == 2
    await redis.set(CARD, "[1]")
    assert await plan.card_tag(VID, "kayak", CID) == {} and plan.PLAN_HEALTH["read_failures"] == 3
    await redis.set(CARD, json.dumps({**_card(), "id": "not-an-id"}))
    assert await plan.card_tag(VID, "kayak", CID) == {} and plan.PLAN_HEALTH["read_failures"] == 4
    assert "card is unreadable" in caplog.text
    # a card under another id than its key's is no card of this chat (not a failure)
    await redis.set(CARD, json.dumps(_card("ba9876543210")))
    assert await plan.card_tag(VID, "kayak", CID) == {} and plan.PLAN_HEALTH["read_failures"] == 4
    # what reads is no failure
    await redis.set(CARD, json.dumps(_card()))
    assert await plan.card_tag(VID, "kayak", CID) == {"value_cell": "kayak:b", "decider_by": "rules"}
    assert plan.PLAN_HEALTH["read_failures"] == 4


@pytest.mark.asyncio
async def test_the_chat_names_its_card_and_a_card_the_widget_dropped_tags_no_other(redis):
    """CodeRabbit #333: the ads card counted in its cell, then dropped by the widget (the trip changed under it); the
    retry shown in its place was the visitor's second card of the day, not counted. The retry's chat must not get the
    dropped card's cell."""
    dropped = _card("aaaaaaaaaaaa", cell="ads:b", trigger="ads", counted=True)
    retry = _card("bbbbbbbbbbbb", cell="ads:c", trigger="ads", counted=False, at=102)
    await plan.note_card(VID, dropped)
    await plan.note_card(VID, retry)
    # the retry's chat: its own card, not counted (no cell); who decided still goes with it
    assert await plan.card_tag(VID, "ads", "bbbbbbbbbbbb") == {"decider_by": "rules"}
    # the branch not taken: a chat the counted card had opened gets its cell
    assert await plan.card_tag(VID, "ads", "aaaaaaaaaaaa") == {"value_cell": "ads:b", "decider_by": "rules"}
    # the order the two were written in changes nothing
    other = "visitor-9999999999"
    await plan.note_card(other, retry)
    await plan.note_card(other, dropped)
    assert await plan.card_tag(other, "ads", "bbbbbbbbbbbb") == {"decider_by": "rules"}
    # a chat that names no card (an older widget, a card the decider does not weigh), a card this visit was not shown,
    # one of another visit, one of another moment, or no id of ours: nothing
    for vid, trigger, cid in ((VID, "ads", None), (VID, "ads", "cccccccccccc"), ("visitor-1111111111", "ads",
                              "aaaaaaaaaaaa"), (VID, "note", "aaaaaaaaaaaa"), (VID, "ads", "AAAAAAAAAAAA")):
        assert await plan.card_tag(vid, trigger, cid) == {}, (vid, trigger, cid)
    # without Redis, the same in this process's memory
    redis_client.set_client_for_tests(None)
    with patch("config.settings.settings.redis_url", ""):
        await plan.note_card("visitor-memory-01", dropped)
        await plan.note_card("visitor-memory-01", retry)
        assert await plan.card_tag("visitor-memory-01", "ads", "bbbbbbbbbbbb") == {"decider_by": "rules"}
        assert (await plan.card_tag("visitor-memory-01", "ads", "aaaaaaaaaaaa"))["value_cell"] == "ads:b"


@pytest.mark.asyncio
async def test_the_chat_a_card_opened_carries_its_cell_only_when_the_card_was_counted(redis):
    assert await plan.card_tag(VID, "kayak", CID) == {}
    await plan.note_card(VID, _card(by="bandit", model="haiku", counted=False))
    # not counted in its cell: its contact is no evidence of the cell's rate; who decided still goes with the chat
    assert await plan.card_tag(VID, "kayak", CID) == {"decider_by": "bandit"}
    await plan.note_card(VID, _card("111111111111", by="bandit"))
    assert await plan.card_tag(VID, "kayak", "111111111111") == {"value_cell": "kayak:b", "decider_by": "bandit"}
    # a cell that is not one of ours is no tag
    await plan.note_card(VID, _card("222222222222", cell="evil", by="claude"))
    assert await plan.card_tag(VID, "kayak", "222222222222") == {}
    assert plan.PLAN_HEALTH["tagged"] == 2
    # a counted card keeps the address /offer read for it, hashed, for its chat (the contacts are counted once an
    # address a day by it); anything that is no such hash is left out
    ipk = "0123456789abcdef0123"
    await plan.note_card(VID, _card("333333333333", cell="ads:b", trigger="ads", ip=ipk))
    assert await plan.card_tag(VID, "ads", "333333333333") == {"value_cell": "ads:b", "decider_by": "rules",
                                                               "value_ip": ipk}
    await plan.note_card(VID, _card("444444444444", cell="ads:b", trigger="ads", ip="198.51.100.7"))
    assert "value_ip" not in await plan.card_tag(VID, "ads", "444444444444")
    # an uncounted card's chat carries neither
    await plan.note_card(VID, _card("555555555555", cell="ads:b", trigger="ads", counted=False, ip=ipk))
    assert await plan.card_tag(VID, "ads", "555555555555") == {"decider_by": "rules"}
    # a moment the chat does not name (/chat/init always names one; a direct call may not) reads the card alone
    assert (await plan.card_tag(VID, None, "333333333333"))["value_cell"] == "ads:b"
