"""What a card is worth at a moment of a visit (app/services/proactive_value.py; owner, 19 Dec 2026).

Pins: the cells (source group and visit age; the quote form's card a group of its own); the prior is the measured
table, a cell with few cards pulled toward its age's mean; gen 3's own chance is no gain; this system's own cards move
the posterior (shown counted in Redis per day, contacts read from the chats that carry the cell, one a cell per address
a day), capped at the cards counted; a count says whether it counted, and a count Redis took without answering in time
is counted nowhere else (never twice); a close call's draw follows the posteriors; a count or a read that fails is
logged and counted, and never raises; nothing runs without a loop.
"""

import asyncio
import os
import random
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.infra import redis_client
from app.services import proactive_value as pv
from tests.fake_redis import FakeRedis


@pytest.fixture(autouse=True)
def _clean():
    pv._reset_for_tests()
    yield
    pv._reset_for_tests()
    redis_client.set_client_for_tests(None)


@pytest.fixture
def redis():
    fake = FakeRedis()
    redis_client.set_client_for_tests(fake)
    with patch("config.settings.settings.redis_url", "redis://fake"):
        yield fake
    redis_client.set_client_for_tests(None)


def test_the_cells():
    assert [pv.bucket_of(s) for s in (None, 0, 9.9, 10, 19, 20, 39, 40, 89, 90, 600)] == \
        ["a", "a", "a", "b", "b", "c", "c", "d", "d", "e", "e"]
    assert pv.cell("kayak", 7) == "kayak:a" and pv.cell("google_ads", 50) == "ads:d"
    assert pv.cell("bing_ads", 15) == "ads:b" and pv.cell("social", 30) == "social:c"
    assert pv.cell("direct", 100) == "other:e" and pv.cell(None, None) == "other:a"
    assert pv.cell("kayak", 45, quote=True) == "quote:d"
    assert pv.known_cell("kayak:b") == "kayak:b"
    assert pv.known_cell("kayak:z") is None and pv.known_cell("evil:a") is None and pv.known_cell(3) is None


def test_the_prior_is_the_measured_table():
    # a cell with many cards keeps its own rate (Kayak under 10 s: 191 of 7,716 cards, 2.5%)
    assert pv.estimate("kayak:a").card_now == pytest.approx(0.025, abs=0.002)
    assert pv.estimate("kayak:b").card_now == pytest.approx(0.042, abs=0.003)
    # ads cards are weak early and strong after 40 s, as measured
    assert pv.estimate("ads:b").card_now < 0.01 < 0.03 < pv.estimate("ads:d").card_now
    # the quote form's card is its own group, and the strongest
    assert pv.estimate("quote:d").card_now > 0.12
    # a cell with few cards is pulled toward its age's mean: social at 20-40 s had 0 of 27, and is not 0
    assert 0.01 < pv.estimate("social:c").card_now < 0.04


def test_the_numbers_of_a_moment():
    v = pv.estimate("kayak:a", own=0.2)
    assert (v.cell, v.next_cell, v.stay) == ("kayak:a", "kayak:b", 0.788)
    assert v.value_now == pytest.approx(v.card_now * 0.8)
    assert v.value_wait == pytest.approx(0.788 * v.card_next * 0.8)
    # gen 3's own chance is no gain: a buyer on their own is worth little to a card
    assert pv.estimate("kayak:a", own=0.9).value_now < pv.estimate("kayak:a", own=0.1).value_now / 5
    # the last age waits for itself; a bad own is none
    late = pv.estimate("ads:e", own=float("nan"))
    assert late.next_cell == "ads:e" and late.own == 0.0
    shown = late.as_prompt()
    assert shown["cell"] == "ads:e" and shown["visit_age_now_about_s"] == 120
    assert set(shown) == {"cell", "visit_age_now_about_s", "next_age_about_s", "chat_contacts_per_100_cards_now",
                          "still_here_at_next_age_per_100", "chat_contacts_per_100_cards_then",
                          "own_contact_chance_gen3_per_100", "gain_per_100_if_card_now", "gain_per_100_if_wait"}


def test_this_systems_own_cards_move_the_posterior():
    before = pv.estimate("ads:b").card_now
    pv._ONLINE["counts"] = {"ads:b": (400, 40)}
    after = pv.estimate("ads:b")
    assert after.card_now > 2 * before and after.cards_now == 400
    # contacts above the cards counted are capped at them; a malformed count is none
    pv._ONLINE["counts"] = {"ads:b": (10, 50)}
    a, b, n = pv.posterior("ads:b")
    assert n == 10 and a - pv._prior("ads", "b")[0] == 10


def test_a_close_call_is_drawn_from_the_posteriors():
    rng = random.Random(7)
    v = pv.estimate("kayak:a")
    draws = [pv.draw_now(v, rng) for _ in range(400)]
    # close for Kayak at 7 s against 15 s: both ways are tried
    assert 0.1 < sum(draws) / len(draws) < 0.9
    # a cell far better now than later is nearly always now
    pv._ONLINE["counts"] = {"ads:a": (3000, 900), "ads:b": (3000, 3)}
    v = pv.estimate("ads:a")
    assert sum(pv.draw_now(v, rng) for _ in range(200)) > 195


@pytest.mark.asyncio
async def test_a_shown_card_is_counted_per_day_in_redis(redis):
    assert await pv.count_shown("kayak:b") is True
    assert await pv.count_shown("kayak:b") is True
    assert await pv.count_shown("not-a-cell") is False
    key = pv._KEY.format(day=pv._day(), cell="kayak:b")
    assert redis.kv[key] == "2" and key in redis.expires
    assert pv.VALUE_HEALTH["counted"] == 2 and len(redis.kv) == 1


@pytest.mark.asyncio
async def test_redis_away_counts_in_memory_logged_and_counted(redis, caplog):
    redis.down = True
    # the visitor's guard is the first command: it failed before any count went, so the card counts in memory
    assert await pv.count_shown("ads:a", "visitor-away-1") is True
    assert pv.VALUE_HEALTH["count_failures"] == 1 and pv.VALUE_HEALTH["counted_in_memory"] == 1
    assert "not counted in Redis" in caplog.text
    assert sum(pv._MEMORY_SHOWN.values()) == 1


@pytest.mark.asyncio
async def test_one_card_a_visitor_a_day_and_an_address_has_its_share(redis):
    key = pv._KEY.format(day=pv._day(), cell="kayak:b")
    assert await pv.count_shown("kayak:b", "visitor-a", "203.0.113.5") is True
    assert await pv.count_shown("kayak:b", "visitor-a", "203.0.113.5") is False
    # another cell and address: still that visitor's day
    assert await pv.count_shown("ads:a", "visitor-a", "203.0.113.6") is False
    assert redis.kv[key] == "1" and pv.VALUE_HEALTH["repeat"] == 2 and pv.VALUE_HEALTH["counted"] == 1
    assert pv._KEY.format(day=pv._day(), cell="ads:a") not in redis.kv
    said = [await pv.count_shown("kayak:b", f"visitor-n-{i}", "203.0.113.9") for i in range(pv.IP_DAILY_CARDS + 3)]
    assert said == [True] * pv.IP_DAILY_CARDS + [False] * 3
    assert int(redis.kv[key]) == 1 + pv.IP_DAILY_CARDS and pv.VALUE_HEALTH["ip_capped"] == 3
    # another address counts on, and the guards' keys run out by themselves
    await pv.count_shown("kayak:b", "visitor-z", "203.0.113.10")
    assert int(redis.kv[key]) == 2 + pv.IP_DAILY_CARDS
    guards = [k for k in redis.kv if k != key]
    assert guards and all(k in redis.expires for k in guards)
    # the address's count gets its life with every card, in the same step: a lost EXPIRE never leaves it for ever
    ip_key = pv._IP_KEY.format(day=pv._day(), ip=pv._hashed("203.0.113.99"))
    await pv.count_shown("kayak:b", "visitor-life-1", "203.0.113.99")
    redis.expires.pop(ip_key)
    await pv.count_shown("kayak:b", "visitor-life-2", "203.0.113.99")
    assert redis.kv[ip_key] == "2" and ip_key in redis.expires
    # nothing kept names the visitor or the address
    assert all("visitor-" not in k and "203.0.113" not in k for k in redis.kv)


@pytest.mark.asyncio
async def test_the_guards_hold_without_redis_and_when_redis_is_away(redis):
    redis_client.set_client_for_tests(None)
    said = [await pv.count_shown("ads:a", "visitor-a", "203.0.113.5") for _ in range(3)]
    assert said == [True, False, False]
    assert pv.VALUE_HEALTH["counted_in_memory"] == 1 and pv.VALUE_HEALTH["repeat"] == 2
    for i in range(pv.IP_DAILY_CARDS + 2):
        await pv.count_shown("ads:a", f"visitor-n-{i}", "203.0.113.9")
    assert pv.VALUE_HEALTH["counted_in_memory"] == 1 + pv.IP_DAILY_CARDS and pv.VALUE_HEALTH["ip_capped"] == 2
    assert all("visitor-" not in str(k) and "203.0.113" not in str(k) for k in (*pv._MEMORY_SEEN, *pv._MEMORY_IP))
    # Redis there but not answering: the memory's guards are the only ones, and they hold
    redis_client.set_client_for_tests(redis)
    redis.down = True
    before = pv.VALUE_HEALTH["counted_in_memory"]
    for _ in range(3):
        await pv.count_shown("ads:b", "visitor-down", "203.0.113.77")
    # (after the first failure the shared client rests, and the next calls go to the memory at once)
    assert pv.VALUE_HEALTH["counted_in_memory"] == before + 1 and pv.VALUE_HEALTH["count_failures"] >= 1


@pytest.mark.asyncio
async def test_a_slow_answer_is_not_a_redis_that_is_away(redis):
    """Our own short wait running out must not start the shared client's cooldown (the chat's locks read it)."""
    async def slow(*a, **k):
        await asyncio.sleep(1)

    with patch("app.infra.redis_client.redis_failed") as failed:
        # a guard that answers too late: nothing of the count went yet, so it is counted in memory
        with patch.object(pv, "COUNT_TIMEOUT_S", 0.01), patch.object(redis, "set", slow):
            assert await pv.count_shown("ads:a", "visitor-slow-1") is True
        assert not failed.called and pv.VALUE_HEALTH["count_failures"] == 1
        assert pv.VALUE_HEALTH["counted_in_memory"] == 1 and pv.VALUE_HEALTH["count_unknown"] == 0
        with patch.object(redis, "mget", slow), patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()):
            with pytest.raises(asyncio.TimeoutError):
                await pv._read_shown()
        assert not failed.called
        # a Redis that does not answer at all is
        redis.down = True
        assert await pv.count_shown("ads:b", "visitor-slow-2") is True
        assert failed.call_count == 1 and pv.VALUE_HEALTH["counted_in_memory"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("late", ["ours", "the socket's", "the connection's"])
async def test_a_count_redis_took_without_answering_in_time_is_counted_nowhere_else(redis, caplog, late):
    """The cell's INCR went and no answer came back (a wait that ran out, a connection closed before the reply): it
    may have landed, so a count in memory as well could count the card twice. It is counted nowhere else, said, and
    its chat carries no cell (the False)."""
    from redis import exceptions as rx

    key = pv._KEY.format(day=pv._day(), cell="kayak:c")

    async def slow(*a, **k):
        await asyncio.sleep(1)

    async def socket_late(*a, **k):
        raise rx.TimeoutError("Timeout reading from socket")

    async def landed_then_dropped(k, *a, **kw):
        redis.kv[k] = str(int(redis.kv.get(k, 0)) + 1)  # Redis applied it ...
        raise rx.ConnectionError("Connection closed by server.")  # ... and the reply never came

    failing = {"ours": slow, "the socket's": socket_late, "the connection's": landed_then_dropped}[late]
    with patch.object(pv, "COUNT_TIMEOUT_S", 0.01), patch.object(redis, "incr", failing):
        assert await pv.count_shown("kayak:c", "visitor-late-1") is False
    assert pv.VALUE_HEALTH["count_unknown"] == 1 and pv.VALUE_HEALTH["count_failures"] == 1
    assert pv.VALUE_HEALTH["counted_in_memory"] == 0 and pv._MEMORY_SHOWN == {}
    assert "not known if counted" in caplog.text
    if late == "the connection's":
        # one card, one count: Redis's, never a second in memory (read once Redis answers again)
        redis_client.set_client_for_tests(redis)
        assert (await pv._read_shown()).get("kayak:c") == 1 and redis.kv[key] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ResponseError", "OutOfMemoryError", "NoPermissionError", "ReadOnlyError"])
async def test_a_count_redis_refused_with_an_answer_is_kept_in_memory(redis, caplog, kind):
    """The branch not taken: Redis answered the INCR with an error (read, not applied), its kinds too (CodeRabbit: OOM
    and NOPERM come as subclasses): the card is counted in memory."""
    from redis import exceptions as rx

    async def refused(*a, **k):
        raise getattr(rx, kind)("refused")

    with patch.object(redis, "incr", refused):
        assert await pv.count_shown("kayak:c", "visitor-refused-1") is True
    assert pv.VALUE_HEALTH["count_unknown"] == 0 and pv.VALUE_HEALTH["counted_in_memory"] == 1
    assert "kept in memory" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["redis", "memory"])
async def test_the_guards_are_one_across_redis_going_away_and_coming_back(redis, first):
    """CodeRabbit: a visitor counted in Redis must be no new visitor for the memory while Redis is away, nor the
    reverse, and an address's share counts the attempts of both."""
    key = pv._KEY.format(day=pv._day(), cell="kayak:b")

    def away():
        redis_client.set_client_for_tests(None)
        return patch("config.settings.settings.redis_url", "")

    if first == "redis":
        assert await pv.count_shown("kayak:b", "visitor-once", "203.0.113.5") is True
        with away():
            assert await pv.count_shown("kayak:b", "visitor-once", "203.0.113.5") is False
            # the branch not taken: a visitor neither has seen still counts in memory
            assert await pv.count_shown("kayak:b", "visitor-new-1", "203.0.113.6") is True
    else:
        with away():
            assert await pv.count_shown("kayak:b", "visitor-once", "203.0.113.5") is True
        redis_client.set_client_for_tests(redis)
        assert await pv.count_shown("kayak:b", "visitor-once", "203.0.113.5") is False
        assert await pv.count_shown("kayak:b", "visitor-new-1", "203.0.113.6") is True
    redis_client.set_client_for_tests(redis)
    # two visitors, two cards: Redis's and the memory's added once each
    assert (await pv._read_shown()).get("kayak:b") == 2 and pv.VALUE_HEALTH["repeat"] == 1
    assert int(redis.kv[key]) + sum(pv._MEMORY_SHOWN.values()) == 2
    # a visitor another process counted (Redis says seen): no new visitor for this process's memory either
    await redis.set(pv._SEEN_KEY.format(day=pv._day(), who=pv._hashed("visitor-elsewhere")), "1")
    assert await pv.count_shown("kayak:b", "visitor-elsewhere") is False
    with away():
        assert await pv.count_shown("kayak:b", "visitor-elsewhere") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["redis", "memory"])
async def test_an_address_share_counts_the_attempts_of_redis_and_memory(redis, first):
    def away():
        redis_client.set_client_for_tests(None)
        return patch("config.settings.settings.redis_url", "")

    with patch.object(pv, "IP_DAILY_CARDS", 2):
        if first == "redis":
            assert [await pv.count_shown("ads:a", f"visitor-r-{i}", "203.0.113.9") for i in range(2)] == [True] * 2
            with away():
                assert await pv.count_shown("ads:a", "visitor-m-1", "203.0.113.9") is False
                assert await pv.count_shown("ads:a", "visitor-m-2", "203.0.113.10") is True  # another address
        else:
            with away():
                said = [await pv.count_shown("ads:a", f"visitor-m-{i}", "203.0.113.9") for i in range(2)]
                assert said == [True] * 2
            redis_client.set_client_for_tests(redis)
            assert await pv.count_shown("ads:a", "visitor-r-1", "203.0.113.9") is False
            assert await pv.count_shown("ads:a", "visitor-r-2", "203.0.113.10") is True
    assert pv.VALUE_HEALTH["ip_capped"] == 1


@pytest.mark.asyncio
async def test_a_card_whose_address_redis_counted_is_not_counted_against_it_again_in_memory(redis):
    """The cell's INCR refused after the address's attempt went into Redis: the card is counted in memory, and the
    address's attempt is not counted a second time there."""
    from redis import exceptions as rx

    real_incr = redis.incr

    async def cell_refused(k, *a, **kw):
        if k.startswith("proactive:value:shown:"):
            raise rx.OutOfMemoryError("OOM command not allowed")
        return await real_incr(k, *a, **kw)

    with patch.object(redis, "incr", cell_refused):
        assert await pv.count_shown("kayak:d", "visitor-oom-1", "203.0.113.20") is True
    assert pv.VALUE_HEALTH["counted_in_memory"] == 1 and not pv._MEMORY_IP
    assert pv._MEMORY_IP_REDIS and list(pv._MEMORY_IP_REDIS.values()) == [1]
    # and the visitor is a repeat from now on, in Redis and in memory
    assert await pv.count_shown("kayak:d", "visitor-oom-1", "203.0.113.20") is False


class _Rows:
    """db._select_pages as the chats' read sees it: the query it builds (the filters asked for), then the rows."""

    def __init__(self, rows):
        self.rows = rows
        self.query = None

    async def __call__(self, build):
        self.query = build()
        return self.rows


@pytest.mark.asyncio
async def test_the_counts_are_read_from_redis_and_the_chats(redis):
    for _ in range(5):
        await pv.count_shown("kayak:a")
    await pv.count_shown("quote:d")
    day, next_day = "2026-12-18T10:00:00+00:00", "2026-12-19T09:00:00+00:00"
    ipk = "0123456789abcdef0123"  # the address /offer read for the card, hashed (proactive_plan.card_tag)
    rows = [
        {"id": "1", "created_at": day, "value_cell": "kayak:a", "value_ip": ipk},
        # the same address's second chat with a contact in that cell that day counts once
        {"id": "2", "created_at": day, "value_cell": "kayak:a", "value_ip": ipk},
        # ... another day, or another cell, is another contact
        {"id": "3", "created_at": next_day, "value_cell": "kayak:a", "value_ip": ipk},
        # a chat without the address counts by itself
        {"id": "6", "created_at": day, "value_cell": "kayak:a"},
        {"id": "7", "created_at": day, "value_cell": "kayak:a", "value_ip": ""},
        {"id": "4", "value_cell": "evil:x"},     # no cell of ours
        {"id": "5", "value_cell": "social:b", "value_ip": ipk},   # no card counted: capped at 0
        "not a row",
    ]
    read = _Rows(rows)
    client = MagicMock()
    with patch("app.db.supabase.get_client", return_value=client), patch("app.db.supabase._select_pages", read):
        await pv._refresh()
    assert pv._ONLINE["counts"] == {"kayak:a": (5, 4), "quote:d": (1, 0), "social:b": (0, 0)}
    assert pv.VALUE_HEALTH["reads"] == 1 and pv.VALUE_HEALTH["cells_with_cards"] == 2
    assert pv.VALUE_HEALTH["contacts_merged"] == 1
    # the read asks for the chats with a phone or an email, and brings back only the id, the day, the cell and the
    # hashed address /offer read (never the phone or the email, nor an address /chat/init read, which a client may
    # write)
    table = client.table.return_value
    assert table.select.call_args.args == (
        "id, created_at, value_cell:metadata->>value_cell, value_ip:metadata->>value_ip",)
    chain = table.select.return_value.not_.is_.return_value.gte.return_value
    assert "visitor_phone.not.is.null" in chain.or_.call_args.args[0]
    assert "visitor_email.not.is.null" in chain.or_.call_args.args[0]


@pytest.mark.asyncio
async def test_a_read_that_fails_keeps_the_last_counts_logged_and_counted(redis, caplog):
    pv._ONLINE["counts"] = {"kayak:a": (5, 2)}

    async def boom(build):
        raise RuntimeError("database away")

    with patch("app.db.supabase.get_client"), patch("app.db.supabase._select_pages", boom):
        await pv._refresh()
    assert pv._ONLINE["counts"] == {"kayak:a": (5, 2)} and pv.VALUE_HEALTH["read_failures"] == 1
    assert "the last ones stand" in caplog.text


@pytest.mark.asyncio
async def test_refresh_runs_in_the_background_at_most_every_refresh_s():
    calls = []

    async def fake_refresh():
        calls.append(1)
        pv._ONLINE["at"] = 0.0

    with patch.object(pv, "_refresh", fake_refresh), patch.object(pv, "time") as clock:
        clock.monotonic.return_value = 100.0
        pv.refresh_soon()
        await asyncio.sleep(0)
        pv.refresh_soon()  # read at 0.0, now 100.0: within REFRESH_S, not again
        await asyncio.sleep(0)
    assert calls == [1]


def test_no_loop_no_read():
    pv.refresh_soon()  # a sync caller: nothing happens, nothing raises
    assert pv._ONLINE["task"] is None


@pytest.mark.asyncio
async def test_a_count_on_its_way_holds_the_visitors_place_against_an_overlapping_one(redis):
    """CodeRabbit: Redis applies the cell's INCR but its answer is late; meanwhile Redis goes away for another reason
    and the same visitor's next card takes the memory's path. The visitor's place, taken before the first wait, makes
    that one a repeat: one card counted."""
    real_incr = redis.incr
    gate = asyncio.Event()

    async def late(k, *a, **kw):
        out = await real_incr(k, *a, **kw)
        await gate.wait()
        return out

    with patch.object(redis, "incr", late):
        first = asyncio.create_task(pv.count_shown("kayak:b", "visitor-overlap"))
        await asyncio.sleep(0.01)
        redis_client.set_client_for_tests(None)
        with patch("config.settings.settings.redis_url", ""):
            assert await pv.count_shown("kayak:b", "visitor-overlap") is False
        redis_client.set_client_for_tests(redis)
        gate.set()
        assert await first is True
    assert pv.VALUE_HEALTH["repeat"] == 1 and pv._MEMORY_SHOWN == {}
    assert (await pv._read_shown()).get("kayak:b") == 1


@pytest.mark.asyncio
async def test_a_duplicate_ask_never_costs_the_first_its_fallback(redis):
    """CodeRabbit: the same card asked twice; the first wins the visitor's place and its INCR is refused (read, not
    applied), so it goes to memory. The duplicate must not have taken that place from it: the first counts there."""
    from redis import exceptions as rx

    gate = asyncio.Event()

    async def refused_later(*a, **k):
        await gate.wait()
        raise rx.ResponseError("refused")

    with patch.object(redis, "incr", refused_later):
        first = asyncio.create_task(pv.count_shown("kayak:b", "visitor-twice"))
        await asyncio.sleep(0.01)
        assert await pv.count_shown("kayak:b", "visitor-twice") is False
        gate.set()
        assert await first is True
    assert pv.VALUE_HEALTH["counted_in_memory"] == 1 and pv.VALUE_HEALTH["repeat"] == 1


@pytest.mark.asyncio
async def test_a_count_whose_fate_is_unknown_keeps_the_visitors_place(redis):
    """CodeRabbit: the INCR landed and the connection dropped before its answer (the shared client then rests); the
    same visitor's next card, in memory meanwhile, is a repeat: Redis may have counted the first."""
    from redis import exceptions as rx

    async def landed_then_dropped(k, *a, **kw):
        redis.kv[k] = str(int(redis.kv.get(k, 0)) + 1)
        raise rx.ConnectionError("Connection closed by server.")

    with patch.object(redis, "incr", landed_then_dropped):
        assert await pv.count_shown("kayak:b", "visitor-unknown") is False
    # the shared client rests after the connection's failure: the next card goes to memory
    assert redis_client.get_redis() is None
    assert await pv.count_shown("kayak:b", "visitor-unknown") is False
    assert pv.VALUE_HEALTH["count_unknown"] == 1 and pv.VALUE_HEALTH["repeat"] == 1 and pv._MEMORY_SHOWN == {}
    # the branch not taken: another visitor still counts in memory while Redis rests
    assert await pv.count_shown("kayak:b", "visitor-other") is True


def _redis_away():
    redis_client.set_client_for_tests(None)
    return patch("config.settings.settings.redis_url", "")


@pytest.mark.asyncio
async def test_a_full_guard_table_drops_the_days_before_and_never_todays(redis, caplog):
    """CodeRabbit: a full table of the memory's guards was emptied whole, today's places with it: a visitor counted in
    Redis could then count again in memory while Redis was away. The days before are dropped; today's never are, and
    when today's alone fill the table the card is not counted (counted in /health, logged once a day)."""
    day = pv._day()
    with patch.object(pv, "_MEMORY_GUARD_MAX", 3):
        pv._MEMORY_SEEN.update({("20000101", f"old-{i}"): True for i in range(3)})
        # the days before fill the table: dropped for today's (the branch not taken: the card counts)
        assert await pv.count_shown("kayak:b", "visitor-a", "203.0.113.5") is True
        assert set(pv._MEMORY_SEEN) == {(day, pv._hashed("visitor-a"))}
        assert await pv.count_shown("kayak:b", "visitor-b") is True
        assert await pv.count_shown("kayak:b", "visitor-c") is True
        # today's places fill it: a new visitor's card is not counted, and no place is dropped for it
        assert await pv.count_shown("kayak:b", "visitor-d") is False
        assert pv.VALUE_HEALTH["guard_full"] == 1 and len(pv._MEMORY_SEEN) == 3
        assert (day, pv._hashed("visitor-d")) not in pv._MEMORY_SEEN
        # nothing of the card not counted reached Redis
        assert pv._SEEN_KEY.format(day=day, who=pv._hashed("visitor-d")) not in redis.kv
        assert redis.kv[pv._KEY.format(day=day, cell="kayak:b")] == "3"
        # Redis away: the first visitor's place still holds, so its next card does not count a second time
        with _redis_away():
            assert await pv.count_shown("kayak:b", "visitor-a") is False
            assert await pv.count_shown("kayak:b", "visitor-e") is False
    assert pv.VALUE_HEALTH["repeat"] == 1 and pv.VALUE_HEALTH["guard_full"] == 2 and pv._MEMORY_SHOWN == {}
    assert caplog.text.count("visitor guards are full") == 1


@pytest.mark.asyncio
async def test_a_full_address_table_never_resets_an_address_share(redis):
    """The same for the addresses: an address's attempts kept in memory, and Redis's last count of it, are never
    dropped for a new address of today (its share would start again); the days before are."""
    day = pv._day()
    with patch.object(pv, "_MEMORY_GUARD_MAX", 2), patch.object(pv, "IP_DAILY_CARDS", 2):
        for table in (pv._MEMORY_IP, pv._MEMORY_IP_REDIS):
            table.update({("20000101", "old-1"): 9, ("20000101", "old-2"): 9})
        # (cards with no visitor id: only the addresses' tables are in play)
        assert await pv.count_shown("ads:a", None, "203.0.113.1") is True
        assert await pv.count_shown("ads:a", None, "203.0.113.2") is True
        assert all(k[0] == day for k in pv._MEMORY_IP_REDIS)
        # a third address finds Redis's counts of today's two in the table: not counted, and both kept
        assert await pv.count_shown("ads:a", None, "203.0.113.3") is False
        assert pv.VALUE_HEALTH["guard_full"] == 1 and len(pv._MEMORY_IP_REDIS) == 2
        # an address already kept counts on (the branch not taken), and Redis's count of it is kept up to date
        assert await pv.count_shown("ads:a", None, "203.0.113.1") is True
        assert pv._MEMORY_IP_REDIS[(day, pv._hashed("203.0.113.1"))] == 2
        with _redis_away():
            # the first address used its share in Redis: it is still used in memory
            assert await pv.count_shown("ads:a", None, "203.0.113.1") is False
            assert pv.VALUE_HEALTH["ip_capped"] == 1
            # the memory's own table: the days before dropped, today's kept, a new address not counted
            assert await pv.count_shown("ads:a", None, "203.0.113.2") is True
            assert await pv.count_shown("ads:a", None, "203.0.113.4") is False
    assert pv.VALUE_HEALTH["guard_full"] == 2
    assert all(k[0] == day for k in pv._MEMORY_IP) and len(pv._MEMORY_IP) == 2
