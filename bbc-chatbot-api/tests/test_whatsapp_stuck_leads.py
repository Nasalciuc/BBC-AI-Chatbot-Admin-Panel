"""WhatsApp chats that stopped with the trip known, and the chats nobody will answer (18 Dec 2026).

Fifteen WhatsApp chats waited "collecting": four had the route, the dates and the travellers and stopped at the
e-mail or the name; one was told "your request is all set, within about 30 minutes" while its lead waited for an
e-mail; one was asked for its WhatsApp number on WhatsApp. "All active" held 27 chats and none waited for anyone.
Here: the contact rule on WhatsApp, the prompt's WhatsApp line, a sentence said twice around the tool call, and the
idle backstop. Every name, number and text is invented.
"""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai import claude  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402
from app.models.lead import get_missing_fields  # noqa: E402
from app.services import idle_close  # noqa: E402

LEAD = {"origin_code": "PHX", "destination_code": "NRT", "departure_date": "2027-11-17",
        "return_date": "2027-12-01", "trip_type": "round_trip"}
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


# ── the contact on WhatsApp ───────────────────────────────────────


def test_whatsapp_asks_no_email_and_no_number_and_the_name_last():
    missing = get_missing_fields(dict(LEAD), {"visitor_phone": "+12025550101", "whatsapp": True})
    assert "email" not in missing and "phone number" not in missing
    assert missing[-1] == "name"


def test_whatsapp_never_asks_the_email_first():
    missing = get_missing_fields({"origin_code": "PHX", "destination_code": "NRT"},
                                 {"whatsapp": True, "email_first": True})
    assert "email" not in missing


def test_a_site_chat_still_asks_the_contact():
    missing = get_missing_fields(dict(LEAD), {"visitor_phone": None})
    assert missing[-3:] == ["name", "email", "phone number"]
    first = get_missing_fields({"origin_code": "PHX", "destination_code": "NRT"}, {"email_first": True})
    assert first[0] == "email"


def _prompt(channel):
    from app.ai.prompts import build_conversational_prompt

    static, dynamic = build_conversational_prompt(
        tunnel="sales", visitor=VisitorInfo(phone="+12025550101"), lead=dict(LEAD, passengers=4),
        entities={"_chat_channel": channel},
    )
    return static + dynamic


def test_the_whatsapp_prompt_says_the_number_is_the_contact_and_promises_nothing():
    prompt = _prompt("whatsapp")
    assert "Channel: WhatsApp." in prompt
    assert "Never ask for a phone or WhatsApp number" in prompt and "never promise a time" in prompt
    assert "Still needed: name" in prompt and "email" not in prompt.split("Still needed:")[1].split("\n")[0]


@pytest.mark.parametrize("channel", [None, "messenger"])
def test_another_chat_has_no_whatsapp_line(channel):
    assert "Channel: WhatsApp." not in _prompt(channel)


# ── a sentence said twice around the tool call ────────────────────


def test_the_question_written_before_and_after_the_tool_is_said_once():
    before = "PHX to Tokyo in business class, noted.\n\nWhen are you looking to depart?"
    assert claude._join_reply(before, "When are you looking to depart?") == before


def test_a_paragraph_said_again_keeps_only_what_is_new():
    first = "Exact fares come from your consultant, who checks live first class availability for your dates."
    joined = claude._join_reply(first, f"{first} Papeete to Los Angeles is a long flight. When do you fly?")
    assert joined.count("Exact fares") == 1
    assert joined.endswith("Papeete to Los Angeles is a long flight. When do you fly?")


def test_different_sentences_are_all_kept():
    assert claude._join_reply("Noted, JFK to Miami.", "When are you looking to travel?") == \
        "Noted, JFK to Miami. When are you looking to travel?"
    assert claude._join_reply("Noted.", "Noted. Two adults?") == "Noted. Two adults?"


def _blocks(*texts):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=t) for t in texts])


def test_two_text_blocks_saying_the_same_question_say_it_once():
    out = claude._text_from_blocks(_blocks("Lovely route. When are you looking to depart?",
                                           " When are you looking to depart?"))
    assert out == "Lovely route. When are you looking to depart?"


def test_text_blocks_with_nothing_repeated_are_joined_as_before():
    assert claude._text_from_blocks(_blocks("Hello", " there.")) == "Hello there."


# ── the idle backstop ─────────────────────────────────────────────


def _conv(**over):
    conv = {"id": "c1", "metadata": {"site": "bbc"}, "created_at": (NOW - timedelta(days=3)).isoformat(),
            "last_user_message_at": None, "last_reply_at": None, "visitor_email": None, "visitor_phone": None}
    conv.update(over)
    return conv


def _wa(state, days_quiet):
    at = (NOW - timedelta(days=days_quiet)).isoformat()
    return _conv(metadata={"chat_channel": "whatsapp", "whatsapp_state": state}, created_at=at,
                 last_user_message_at=at, visitor_phone="+12025550101")


@pytest.mark.parametrize("conv, why", [
    (_wa("handover", 0.1), "whatsapp_crm"),
    (_wa("closed", 0.1), "whatsapp_crm"),
    (_wa("collecting", 8), "whatsapp_quiet"),
    (_conv(), "no_contact_quiet"),
    (_conv(metadata={"chat_channel": "messenger"}), "no_contact_quiet"),
])
def test_what_the_backstop_closes(conv, why):
    assert idle_close.reason(conv, NOW) == why


@pytest.mark.parametrize("conv", [
    _wa("collecting", 2),                                                     # the thread still lasts
    _conv(visitor_email="client@example.org"),                                # a contact: the sweep's and agents'
    _conv(visitor_phone="+12025550102"),
    _conv(last_user_message_at=(NOW - timedelta(hours=3)).isoformat()),       # the client wrote today
    _conv(last_reply_at=(NOW - timedelta(hours=23)).isoformat()),
    _conv(status="needs_agent"),                                              # waiting for a person
    {**_wa("handover", 0.1), "status": "needs_agent"},
])
def test_what_the_backstop_leaves_open(conv):
    assert idle_close.reason(conv, NOW) is None


@pytest.fixture(autouse=True)
def fresh():
    for k in idle_close.IDLE_CLOSE_HEALTH:
        idle_close.IDLE_CLOSE_HEALTH[k] = 0
    yield


@pytest.mark.asyncio
async def test_a_run_closes_only_what_it_should_and_counts_why():
    rows = [_wa("handover", 0.1), _conv(id="c2"), _conv(id="c3", visitor_email="client@example.org"),
            _conv(id="c4")]
    rows[0]["id"] = "c1"
    close = AsyncMock(side_effect=[("closed", ""), ("closed", ""), ("owned", "")])
    with patch("app.db.supabase.get_idle_open_conversations", new=AsyncMock(return_value=rows)), \
            patch("app.db.supabase.close_conversation_if_unowned", new=close):
        out = await idle_close.run_close_idle_chats()
    assert out == {"closed": 2}
    assert [c.args[0] for c in close.await_args_list] == ["c1", "c2", "c4"]
    assert close.await_args_list[0].args[1]["status"] == "closed"
    health = idle_close.health()
    assert health["whatsapp_crm"] == 1 and health["no_contact_quiet"] == 1 and health["taken_meanwhile"] == 1


@pytest.mark.asyncio
async def test_a_read_that_fails_is_counted_and_closes_nothing():
    close = AsyncMock()
    with patch("app.db.supabase.get_idle_open_conversations", new=AsyncMock(side_effect=RuntimeError("db"))), \
            patch("app.db.supabase.close_conversation_if_unowned", new=close):
        out = await idle_close.run_close_idle_chats()
    assert out == {"closed": 0, "read_failed": True}
    close.assert_not_awaited()
    assert idle_close.health()["read_failed"] == 1


@pytest.mark.asyncio
async def test_a_close_that_fails_is_counted():
    with patch("app.db.supabase.get_idle_open_conversations", new=AsyncMock(return_value=[_conv()])), \
            patch("app.db.supabase.close_conversation_if_unowned", new=AsyncMock(return_value=("failed", "x"))):
        out = await idle_close.run_close_idle_chats()
    assert out == {"closed": 0} and idle_close.health()["close_failed"] == 1


@pytest.mark.asyncio
async def test_a_full_read_is_counted_and_a_short_one_is_not():
    """Oldest first: a read that comes back full may leave newer chats for a later run, so it is counted."""
    close = AsyncMock(return_value=("closed", ""))
    with patch.object(idle_close, "READ_LIMIT", 2), \
            patch("app.db.supabase.get_idle_open_conversations",
                  new=AsyncMock(side_effect=[[_conv(id="a"), _conv(id="b")], [_conv(id="c")]])) as read, \
            patch("app.db.supabase.close_conversation_if_unowned", new=close):
        await idle_close.run_close_idle_chats()
        assert idle_close.health()["read_full"] == 1
        assert read.await_args_list[0].kwargs["limit"] == 2
        await idle_close.run_close_idle_chats()
    assert idle_close.health()["read_full"] == 1
    assert close.await_count == 3
