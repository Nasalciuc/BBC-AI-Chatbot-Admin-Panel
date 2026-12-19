"""What a card is worth at a moment of a visit (app/services/proactive_value.py; owner, 19 Dec 2026).

Pins: the cells (source group and visit age; the quote form's card a group of its own); the prior is the measured
table, a cell with few cards pulled toward its age's mean; gen 3's own chance is no gain; this system's own cards move
the posterior (shown counted in Redis per day, contacts read from the chats that carry the cell), capped at the cards
counted; a close call's draw follows the posteriors; a count or a read that fails is logged and counted, and never
raises; nothing runs without a loop.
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
    await pv.count_shown("kayak:b")
    await pv.count_shown("kayak:b")
    await pv.count_shown("not-a-cell")
    key = pv._KEY.format(day=pv._day(), cell="kayak:b")
    assert redis.kv[key] == "2" and key in redis.expires
    assert pv.VALUE_HEALTH["counted"] == 2 and len(redis.kv) == 1


@pytest.mark.asyncio
async def test_redis_away_counts_in_memory_logged_and_counted(redis, caplog):
    redis.down = True
    await pv.count_shown("ads:a")
    assert pv.VALUE_HEALTH["count_failures"] == 1 and pv.VALUE_HEALTH["counted_in_memory"] == 1
    assert "not counted in Redis" in caplog.text
    assert sum(pv._MEMORY_SHOWN.values()) == 1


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
    rows = [
        {"id": "1", "value_cell": "kayak:a"},
        {"id": "2", "value_cell": "kayak:a"},
        {"id": "4", "value_cell": "evil:x"},     # no cell of ours
        {"id": "5", "value_cell": "social:b"},   # no card counted: capped at 0
        "not a row",
    ]
    read = _Rows(rows)
    client = MagicMock()
    with patch("app.db.supabase.get_client", return_value=client), patch("app.db.supabase._select_pages", read):
        await pv._refresh()
    assert pv._ONLINE["counts"] == {"kayak:a": (5, 2), "quote:d": (1, 0), "social:b": (0, 0)}
    assert pv.VALUE_HEALTH["reads"] == 1 and pv.VALUE_HEALTH["cells_with_cards"] == 2
    # the read asks for the chats with a phone or an email, and brings back only the id and the cell
    table = client.table.return_value
    assert table.select.call_args.args == ("id, value_cell:metadata->>value_cell",)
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
