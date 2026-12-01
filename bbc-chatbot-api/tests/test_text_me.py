"""A client who asks to be texted is asked for the number, or promised the text (1 Dec 2026).

#3884 (28 Nov) wrote "Can you text me": the model handed them to a person, none was free, and the reply said "Our
consultants are offline right now … Anything they should know?". No number was asked, and the client left without
one. #3871 answered "text." to "a text or a quick call?" and was promised a text with no number on file. #3934 had
given the number, wrote "First text me", and got the same offline line.

Every name and number here is invented."""

import os
import sys
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai.prompts import build_conversational_prompt  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402
from app.pipeline.contact_capture import TEXT_NUMBER_ASK, asks_to_be_texted, text_asked_reply  # noqa: E402

_ASK_LINE = "Ask next: the number — this message asks for the fares by text and no number is on file."


@pytest.mark.parametrize("channel, phone_known, team_in, reply", [
    ("text", False, False, TEXT_NUMBER_ASK),
    ("text, no calls", False, True, TEXT_NUMBER_ASK),
    ("text", True, False, "Sure, your consultant will text you first thing when the team is back."),
    ("text", True, True, "Sure, your consultant will text you soon."),
    # Controls: this message asks for no text.
    (None, False, False, None),
    ("email", False, False, None),
    ("no texts", False, False, None),
    ("no calls", False, False, None),
])
def test_the_reply_to_a_text_asked_for(channel, phone_known, team_in, reply):
    assert text_asked_reply(channel, phone_known, team_in) == reply
    assert asks_to_be_texted(channel) is (reply is not None)


@pytest.mark.parametrize("lang, phone_known, team_in, reply", [
    ("es", False, True, "Claro. ¿A qué número le enviamos la cotización por SMS?"),
    ("es", True, True, "Claro, su consultor le escribirá por SMS en breve."),
    ("fr", True, False, "Bien sûr, votre conseiller vous écrira par SMS dès le retour de l'équipe."),
    ("pt", False, False, "Claro. Para qual número enviamos a cotação por SMS?"),
])
def test_the_reply_in_the_client_s_language(lang, phone_known, team_in, reply):
    """CodeRabbit #305: a Spanish client asked for a text got the English reply."""
    from app.pipeline.language import current_lang

    token = current_lang.set(lang)
    try:
        assert text_asked_reply("text", phone_known, team_in) == reply
    finally:
        current_lang.reset(token)


def _dynamic(message: str, channel, visitor: VisitorInfo) -> str:
    in40 = (date.today() + timedelta(days=40)).isoformat()
    lead = {"origin_code": "LAX", "destination_code": "SGN", "departure_date": in40, "passengers": 2,
            "cabin_class": "business", "score": 40}
    _static, dynamic = build_conversational_prompt(
        "sales", visitor, lead=lead, history=[{"role": "user", "content": message}],
        entities={"_raw_message": message, "contact_channel": channel},
    )
    return dynamic


def test_the_number_is_this_replys_question():
    dynamic = _dynamic("Can you text me", "text", VisitorInfo(email="ana@example.com"))
    assert _ASK_LINE in dynamic and TEXT_NUMBER_ASK in dynamic
    assert "never hand them to a person for it" in dynamic
    assert "Ask next: the email" not in dynamic   # one question per reply


@pytest.mark.parametrize("message, channel, visitor", [
    ("Only txt me", "text", VisitorInfo(phone="+12105550100")),      # the number is on file
    ("Email me the fares", "email", VisitorInfo()),                  # another channel
    ("no texts please", "no texts", VisitorInfo()),                  # a text turned down
    ("When do they open?", None, VisitorInfo()),                     # no channel at all
])
def test_control_no_number_ask(message, channel, visitor):
    assert _ASK_LINE not in _dynamic(message, channel, visitor)


# ── Through the pipeline: the model handed the client to a person and none was free ──

_LEAD = {"id": "lead-1", "conversation_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "origin_code": "LAX",
         "destination_code": "SGN", "departure_date": "2027-03-10", "passengers": 2, "cabin_class": "business",
         "trip_type": "round_trip", "notes": ""}


async def _handed_off(message: str, visitor: VisitorInfo, team_in: bool = False):
    from app.pipeline.generator import GeneratedResponse
    from app.pipeline.orchestrator import _pipeline
    from tests.test_corrections_complete import _CID, _patches

    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": {}}
    stub = GeneratedResponse(text="[HANDOFF_REQUESTED]", model_used="sonnet", tool_entities=None)
    queue = AsyncMock(return_value=True)
    with _patches(conv, dict(_LEAD)), \
            patch("app.pipeline.orchestrator.generate_response", return_value=stub), \
            patch("app.pipeline.orchestrator._taken_by_agent", new=AsyncMock(return_value=None)), \
            patch("app.services.handoff._handoff_phrase_recently_sent", new=AsyncMock(return_value=False)), \
            patch("app.services.routing.route_conversation", new=AsyncMock(return_value=None)), \
            patch("app.services.routing.queue_for_person", new=queue), \
            patch("app.services.closing.is_within_team_hours", return_value=team_in), \
            patch("app.pipeline.orchestrator._fire_and_forget", side_effect=lambda coro: coro.close()):
        resp = await _pipeline(_CID, message, "sales", visitor, None, _persist_state={"ai_persisted": False})
    return resp, queue


@pytest.mark.asyncio
async def test_asked_to_be_texted_with_no_number_the_number_is_asked():
    resp, queue = await _handed_off("Can you text me", VisitorInfo(email="ana@example.com"))
    assert resp.message == TEXT_NUMBER_ASK
    queue.assert_awaited()   # still queued for a person


@pytest.mark.asyncio
async def test_asked_to_be_texted_with_the_number_the_text_is_promised():
    resp, _ = await _handed_off("First text me I will send you my email", VisitorInfo(phone="+12105550100"))
    assert resp.message == "Sure, your consultant will text you first thing when the team is back."


@pytest.mark.asyncio
async def test_control_a_person_asked_for_gets_the_no_agent_line():
    resp, _ = await _handed_off("Can I talk to a real person?", VisitorInfo(email="ana@example.com"))
    assert resp.message.startswith("Our consultants are offline right now")


_UNREADABLE = "This message: it has an email address that could not be read, so it is NOT saved."


def test_a_masked_address_with_a_text_asked_for_leaves_the_number_the_one_question():
    """CodeRabbit #305: the number and the address to type again made two questions in one reply."""
    message = "Text me the quote; my email is j***@gmail.com"
    dynamic = _dynamic(message, "text", VisitorInfo())
    assert _ASK_LINE in dynamic and _UNREADABLE in dynamic
    assert "type it again" not in dynamic
    assert "Never say the email was saved, captured or noted" in dynamic     # never said to be saved, either way


def test_control_a_masked_address_alone_is_asked_again():
    dynamic = _dynamic("my email is j***@gmail.com", None, VisitorInfo())
    assert "type it again" in dynamic and _ASK_LINE not in dynamic
