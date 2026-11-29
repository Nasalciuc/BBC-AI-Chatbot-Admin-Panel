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
