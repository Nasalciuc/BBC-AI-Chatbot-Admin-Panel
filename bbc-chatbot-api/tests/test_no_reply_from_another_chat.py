"""No answer is taken from another chat by the words alone (app.api.chat, 1 Dec 2026).

#4007 answered "no" to "is there anything specific they should know, like seating or meals for the kids?" and got
"Thanks for catching that, what should I fix: the route, the dates, or the passengers?" from the response cache: the
answer another chat's "no" had been given to its summary. No summary was on #4007's screen. Every answer the cache gave
in the 60 days before depended on the chat it was made in (a name, a route, a summary waiting for a yes), and it kept
only template answers, which cost nothing to make again. The cache is gone: these words go to the pipeline, and
nothing is read from Redis or written to it for them. Every text here is invented."""

import json
import os
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.api.chat import chat  # noqa: E402
from app.models.chat import ChatRequest, ChatResponse, VisitorInfo  # noqa: E402

CONV = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
ANOTHER_CHATS_ANSWER = "Thanks for catching that, what should I fix: the route, the dates, or the passengers?"


def _request() -> MagicMock:
    req = MagicMock()
    req.headers = {}
    req.client = MagicMock(host="127.0.0.1")
    return req


async def _send(message: str):
    """One widget message on an AI chat, with Redis holding the answer another chat got for the same words (what
    the cache had kept for an hour). Returns (the answer, the pipeline mock, the Redis mock)."""
    conv = {"id": CONV, "status": "active", "mode": "ai", "visitor_id": "visitor-1", "metadata": {"site": "bbc"}}
    redis = MagicMock()
    redis.get.return_value = json.dumps({"message": ANOTHER_CHATS_ANSWER, "intent": "general_question"})
    pipeline = AsyncMock(return_value=ChatResponse(conversation_id=CONV, message="You're all set.", type="ai",
                                                   model_used="sonnet"))
    with ExitStack() as stack:
        for target, kw in (
            ("app.api.chat.db.count_messages", {"new_callable": AsyncMock, "return_value": 9}),
            ("app.api.chat.db.get_conversation_simple", {"new_callable": AsyncMock, "return_value": conv}),
            ("app.api.chat.db.get_conversation", {"new_callable": AsyncMock, "return_value": conv}),
            ("app.api.chat.db.get_conversation_mode", {"new_callable": AsyncMock, "return_value": "ai"}),
            ("app.api.chat.lead_service.get_or_create_lead", {"new_callable": AsyncMock, "return_value": None}),
            ("app.api.chat.is_blocked", {"new_callable": AsyncMock, "return_value": False}),
            ("app.security.behavior.chat_door", {"new_callable": AsyncMock, "return_value": None}),
            ("app.security.behavior.frustration_door", {"new_callable": AsyncMock, "return_value": None}),
            ("app.api.chat._fire_and_forget", {"side_effect": lambda coro: coro.close()}),
            ("app.api.chat._after_contact_ack", {"new_callable": AsyncMock, "return_value": None}),
            ("app.services.response_cache._get_redis", {"return_value": redis}),
        ):
            stack.enter_context(patch(target, **kw))
        stack.enter_context(patch("app.api.chat.process_message", new=pipeline))
        resp = await chat(ChatRequest(message=message, conversation_id=CONV, tunnel="sales", visitor=VisitorInfo(),
                                      visitor_id="visitor-1"), _request(), None)
    return resp, pipeline, redis


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["no", "noooo", "thank you", "Hello"])
async def test_the_pipeline_answers_never_another_chats_words(message):
    resp, pipeline, redis = await _send(message)
    pipeline.assert_awaited_once()
    assert resp.message == "You're all set." and resp.model_used == "sonnet"
    assert ANOTHER_CHATS_ANSWER not in resp.message
    # Nothing read for these words, nothing kept for the next chat.
    redis.get.assert_not_called()
    redis.setex.assert_not_called()


def test_the_cache_is_gone_and_its_redis_client_stays():
    """The ban store and the login guard reach Redis through the same module: its client stays."""
    from app.services import response_cache

    assert not hasattr(response_cache, "get_cached") and not hasattr(response_cache, "set_cached")
    assert callable(response_cache._get_redis)
