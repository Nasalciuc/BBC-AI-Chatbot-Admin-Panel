"""A client who chose email, then answered Skye's own questions (#3932, 29 Nov 2026).

She asked for the fares by email and gave it, said "max one stop, Business on every segment, dates flexible",
named Heraklion, gave a range of dates "but flexible for best price", said two seniors, answered Skye's
"A name to go with the booking…, what should I pass along?" with her first name, and gave a number when Skye
said she could. The template after the number asked her name again (the answer had not been read as one), the
number was taken for a call-back request over her email, the stop limit reached nobody, and the agent was shown
a fixed 70-day trip. Each test below is one of those turns, written with invented names, numbers and dates.
"""

import os
import sys
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.models.chat import VisitorInfo
from app.pipeline.generator import GeneratedResponse
from app.pipeline.orchestrator import _pipeline

_CID = "22222222-3333-4444-5555-666666666666"
# Skye's question in #3932, as it was asked.
SKYE_NAME_Q = ("Got it, two travelers. A name to go with the booking would help personalize everything, "
               "what should I pass along?")


class _StopAfterMerge(Exception):
    """Raised by the patched validate_response: the pipeline reached STEP 7."""


async def _ai_turn(message: str, *, history: list | None = None, meta: dict | None = None,
                   visitor: VisitorInfo | None = None, lead: dict | None = None) -> tuple[dict, MagicMock]:
    """One turn the model answers: the entities STEP 5 hands the lead ({} when nothing), and the generator mock
    (its call carries the prompt context the turn built)."""
    update = AsyncMock(return_value=True)
    generate = MagicMock(return_value=GeneratedResponse(text="Noted!", model_used="sonnet", tool_entities=None))
    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": dict(meta or {})}
    the_lead = {"id": "lead-b", "conversation_id": _CID, "notes": "", **(lead or {})}
    with ExitStack() as stack:
        for target, value in (
            ("app.services.conversation_service.get_or_create_conversation", AsyncMock(return_value=conv)),
            ("app.services.conversation_service.add_message", AsyncMock(return_value={"id": "m1"})),
            ("app.pipeline.orchestrator.db.get_recent_messages", AsyncMock(return_value=list(history or []))),
            ("app.services.moderation.moderate_message", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_conversation", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_lead", AsyncMock()),
            ("app.pipeline.orchestrator.lead_service.get_or_create_lead", AsyncMock(return_value=dict(the_lead))),
            ("app.pipeline.orchestrator.lead_service.update_lead_from_entities", update),
            ("app.pipeline.orchestrator.generate_response", generate),
        ):
            stack.enter_context(patch(target, new=value))
        stack.enter_context(patch("app.pipeline.intent.claude_classify", return_value=(None, 0.0)))
        stack.enter_context(patch("app.pipeline.orchestrator.validate_response",
                                  side_effect=_StopAfterMerge("stop after the merge")))
        with pytest.raises(_StopAfterMerge):
            await _pipeline(_CID, message, "sales", visitor or VisitorInfo(email="lena@example.com"), None,
                            _persist_state={"ai_persisted": False})
    calls = [c.args[1] for c in update.await_args_list]
    return (calls[0] if calls else {}), generate


# ── the name ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_first_name_given_to_skyes_own_question_is_kept():
    """#3932: the answer was read as free text, and the template after the number asked the name again."""
    ents, _ = await _ai_turn("Lena", history=[{"role": "ai", "content": SKYE_NAME_Q}])
    assert ents.get("name") == "Lena"


@pytest.mark.asyncio
async def test_a_word_after_a_question_that_asks_no_name_names_nobody():
    """Rule 5: free text never names the client; "Crete" after a question about the island is no name."""
    ents, _ = await _ai_turn("Crete", history=[{"role": "ai", "content": "Where in Greece are you headed?"}])
    assert not ents.get("name")


# ── the number after email ───────────────────────────────────────────────────

SKYE_NUMBER_OFFER = ("Lena, your fares will come to your email. If you'd like, you can also share a phone number "
                     "for your consultant.")


def _number_turn(message: str, *, lead_signals: dict | None = None, history: list | None = None):
    """One turn with a number in it (STEP 3.45): the reply, and the mocks of what it wrote and queued."""
    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": {},
            "visitor_email": "lena@example.com", "visitor_name": "Lena"}
    lead = {"id": "lead-b", "conversation_id": _CID, "notes": "", "origin_code": "STL", "destination_code": "HER",
            "departure_date": "2027-07-07", "passengers": 2, "intent_signals": dict(lead_signals or {})}
    mocks = {
        "update_conversation": AsyncMock(return_value={"id": _CID}),
        "update_lead": AsyncMock(),
        "update_lead_from_entities": AsyncMock(return_value=True),
        "queue_for_person": AsyncMock(),
        "task_from_callback": AsyncMock(),
        "withdraw_call_tasks": AsyncMock(return_value=0),
    }

    async def run():
        with ExitStack() as stack:
            for target, value in (
                ("app.services.conversation_service.get_or_create_conversation", AsyncMock(return_value=conv)),
                ("app.services.conversation_service.add_message", AsyncMock(return_value={"id": "m1"})),
                ("app.pipeline.orchestrator.db.get_recent_messages",
                 AsyncMock(return_value=list(history or [{"role": "ai", "content": SKYE_NUMBER_OFFER}]))),
                ("app.services.moderation.moderate_message", AsyncMock()),
                ("app.pipeline.orchestrator.db.update_conversation", mocks["update_conversation"]),
                ("app.pipeline.orchestrator.db.update_lead", mocks["update_lead"]),
                ("app.pipeline.orchestrator.lead_service.get_or_create_lead", AsyncMock(return_value=dict(lead))),
                ("app.pipeline.orchestrator.lead_service.update_lead_from_entities",
                 mocks["update_lead_from_entities"]),
                ("app.services.routing.queue_for_person", mocks["queue_for_person"]),
                ("app.services.tasks_service.task_from_callback", mocks["task_from_callback"]),
                ("app.services.tasks_service.withdraw_call_tasks", mocks["withdraw_call_tasks"]),
            ):
                stack.enter_context(patch(target, new=value))
            return await _pipeline(_CID, message, "sales", VisitorInfo(), None,
                                   _persist_state={"ai_persisted": False})

    return run, mocks


@pytest.mark.asyncio
async def test_a_number_after_email_is_kept_and_the_fares_still_go_by_email():
    """#3932: "your consultant will reach you on {number}", a call-back flag and a call task, over her email."""
    run, mocks = _number_turn("210-555-0100", lead_signals={"contact_channel": "email"})
    resp = await run()
    assert "+12105550100" in resp.message and "still come by email" in resp.message
    assert "reach you on" not in resp.message and "call" not in resp.message.lower()
    assert "name" not in resp.message.lower()
    mocks["update_conversation"].assert_any_await(_CID, {"visitor_phone": "+12105550100"})
    payload = mocks["update_lead"].await_args.args[1]
    assert payload["intent_signals"]["contact_channel"] == "email"
    assert not payload["intent_signals"].get("callback_requested")
    assert payload["notes"].startswith("CLIENT CHOSE EMAIL, GAVE A NUMBER TOO — +12105550100")
    mocks["task_from_callback"].assert_not_called()
    assert mocks["queue_for_person"].await_args.kwargs["reason"] == "number given"


@pytest.mark.asyncio
async def test_call_me_after_email_is_still_a_call():
    """Rule 5: she asks to be called, so she is."""
    run, mocks = _number_turn("please call me on 210-555-0100", lead_signals={"contact_channel": "email"})
    resp = await run()
    assert "call you on +12105550100" in resp.message
    assert mocks["update_lead"].await_args.args[1]["intent_signals"]["callback_requested"] is True
    assert mocks["queue_for_person"].await_args.kwargs["reason"] == "call-back request"


@pytest.mark.asyncio
async def test_a_bare_number_with_no_channel_chosen_is_as_before():
    """Rule 5: no email chosen, so the number is a way to reach her, as before."""
    run, mocks = _number_turn("210-555-0100")
    resp = await run()
    assert "reach you on +12105550100" in resp.message
    assert mocks["update_lead"].await_args.args[1]["intent_signals"]["callback_requested"] is True


# ── the stop limit ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_stop_limit_said_to_skye_reaches_the_lead():
    """#3932: "maximum one stop, Business on every segment, dates flexible" kept the cabin and the dates' wish,
    and lost the stops."""
    ents, _ = await _ai_turn("max 1 stop, business on every segment, dates flexible for best price")
    assert ents.get("max_stops") == 1
    assert ents.get("cabin_class") == "business"
    assert ents.get("date_flexible") is True


@pytest.mark.parametrize("text, stops", [
    ("maximum one stop please", 1), ("no more than one layover", 1), ("1 stop max", 1),
    ("one connection at most", 1), ("only one stop", 1), ("one stop or direct", 1), ("2 stops max is fine", 2),
])
def test_the_limit_in_the_ways_it_is_said(text, stops):
    from app.pipeline.entity_extractor import max_stops_of

    assert max_stops_of(text) == stops


@pytest.mark.parametrize("text", [
    "one stop shop for travel", "the flight has 1 stop in Doha", "we stop in Paris for one night", "stop asking me",
])
def test_a_stop_that_sets_no_limit(text):
    """Rule 5: a stop named is no limit."""
    from app.pipeline.entity_extractor import extract_entities

    assert extract_entities(text).max_stops is None


def test_direct_only_says_more_than_a_limit():
    from app.pipeline.entity_extractor import extract_entities

    e = extract_entities("nonstop only please, max 1 stop if nothing else")
    assert e.nonstop_only is True and e.max_stops is None


def test_the_limit_is_on_the_line_the_consultant_and_the_crm_read():
    from app.services.lead_service import build_chat_context_line, signals_from_entities

    signals = signals_from_entities({"max_stops": 1, "date_flexible": True})
    assert signals["max_stops"] == 1
    assert build_chat_context_line(signals) == "Chat: Dates=flexible | Max 1 stop"
    assert "Max" not in build_chat_context_line({"max_stops": 1, "nonstop_only": True})
