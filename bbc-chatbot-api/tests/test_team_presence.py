"""The time promise reads the consultants online (#3932, 29 Nov 2026).

On a Sunday afternoon US Eastern the schedule said the team was away: the chat promised the fares "first thing
when our team is back", and an agent took the chat five minutes after the first request. Invented names, numbers
and dates.
"""

import os
import sys
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai import prompts
from app.services import card_words, closing

SUNDAY = datetime(2026, 11, 29, 20, 47, tzinfo=timezone.utc)   # 15:47 US Eastern, a Sunday
TUESDAY = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)    # 11:00 US Eastern


@pytest.fixture(autouse=True)
def _no_reading():
    closing._reset_presence_for_tests()
    yield
    closing._reset_presence_for_tests()


async def _read(online, *, fails=False):
    agents = AsyncMock(side_effect=RuntimeError("db down")) if fails else AsyncMock(
        return_value=[{"id": "a1"}] if online else [])
    with patch("app.services.closing.db.get_available_agents", new=agents):
        got = await closing.note_agents_online()
    return got, agents


# ── who is online ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_consultant_online_on_a_sunday_is_read_once_a_minute():
    got, agents = await _read(True)
    assert got is True and closing.agents_online_now() is True
    again, _ = await _read(False)
    assert again is True, "within the minute the reading stands"
    agents.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_read_is_counted_and_leaves_the_schedule_to_decide():
    before = closing.TEAM_PRESENCE_HEALTH["unknown"]
    got, _ = await _read(True, fails=True)
    assert got is False and closing.agents_online_now() is False
    assert closing.TEAM_PRESENCE_HEALTH["unknown"] == before + 1


@pytest.mark.asyncio
async def test_a_stale_reading_counts_as_none():
    await _read(True)
    closing._AGENTS_ONLINE["checked"] -= 3 * closing.AGENTS_ONLINE_TTL_S
    assert closing.agents_online_now() is False


def test_never_read_counts_as_nobody():
    assert closing.agents_online_now() is False


# ── the promise ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_outside_the_hours_with_a_consultant_online_the_promise_is_soon():
    """#3932: "first thing when our team is back", five minutes before an agent took the chat."""
    await _read(True)
    line = prompts.team_line(SUNDAY)
    assert line == prompts.TEAM_AGENT_ONLINE_LINE
    assert "soon" in line and "never a number of minutes" in line
    assert closing.when_we_reach_out(SUNDAY) == "soon"
    done = card_words.channel_done("email", "lena@example.com", None, False, agent_online=True)
    assert done.startswith("Done, an agent will email your fares to lena@example.com soon.")


@pytest.mark.asyncio
async def test_outside_the_hours_with_nobody_online_the_promise_is_as_before():
    """Rule 5: nobody online, the schedule decides."""
    await _read(False)
    assert prompts.team_line(SUNDAY) == prompts.TEAM_OFFLINE_LINE
    assert closing.when_we_reach_out(SUNDAY) == "first thing when the team is back"
    assert "first thing when our team is back" in card_words.channel_done("email", "lena@example.com", None, False)


@pytest.mark.asyncio
async def test_in_the_hours_the_hours_promise_stands():
    await _read(True)
    assert prompts.team_line(TUESDAY) == prompts.TEAM_ONLINE_LINE
    assert "within about 30 minutes" in card_words.channel_done("email", "lena@example.com", None, True,
                                                               agent_online=True)


@pytest.mark.parametrize("lang, soon", [("es", "en breve"), ("fr", "très bientôt")])
def test_soon_in_the_clients_language(lang, soon):
    assert card_words.when(lang, False, True) == soon
