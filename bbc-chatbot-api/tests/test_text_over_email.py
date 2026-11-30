"""Asked for the email, the client named the text instead (#301, the audit of 16-30 Nov).

27 Nov: the client chose texts on the card and gave the number. Skye asked "What's the best email to send the options
to?"; the client wrote "Best to text"; Skye said "text only, no calls" (no calls was never said) and, two replies
later, asked for the email again. The text is now their channel and the email is turned down for the rest of the
chat, so it leaves "Still needed". Asked for the email once, without a choice of text, most clients who chose texts
still gave it (14 of 18 that fortnight): that ask stays.

Every name, number and address here is invented."""

import os
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai.prompts import build_conversational_prompt  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402
from app.pipeline.contact_capture import asks_for_email_only  # noqa: E402
from app.pipeline.entity_extractor import contact_channel_of  # noqa: E402
from tests.test_goodbye_without_contact import _Generated, _turn  # noqa: E402,F401


@pytest.mark.parametrize("text, channel", [
    ("Best to text", "text"),
    ("text is best", "text"),
    ("texting works better for me", "text"),
    ("I'd rather text", "text"),
    ("best to email", "email"),
    ("an email is better", "email"),
    # Controls: a channel said away is no wish.
    ("not best to text", None),
    ("I'd rather not text", None),
])
def test_the_channel_said_the_clients_way(text, channel):
    assert contact_channel_of(text) == channel


@pytest.mark.parametrize("question, email_only", [
    ("Lie-flat matters on a long trip. What's the best email to send the options to?", True),
    ("Where should your consultant send them, what's your email?", True),
    ("Before you go, where should an agent send you the fares: by text or by email?", False),   # a choice
    ("Your consultant can email the options. Where are you flying from?", False),             # named, not asked
    ("And a number for your consultant, would a text or a quick call suit you better?", False),
])
def test_the_question_for_the_email_alone(question, email_only):
    assert asks_for_email_only(question) is email_only


@pytest.mark.asyncio
async def test_best_to_text_to_the_email_question_turns_the_email_down():
    run, gen, _said = _turn("Best to text")
    await run()
    gen.assert_called_once()
    assert gen.call_args.kwargs["entities"]["contact_channel"] == "text, no email"


@pytest.mark.asyncio
@pytest.mark.parametrize("message, asked, channel", [
    # The same words to another question: the text wish, nothing turned down.
    ("Best to text", "Where are you flying from, and when?", "text"),
    # Both said: nothing turned down.
    ("text me, or an email is fine too", None, "text"),
    # The email given: nothing turned down.
    ("ana@example.com, but best to text", None, "text"),
])
async def test_control_nothing_is_turned_down(message, asked, channel):
    run, gen, _said = _turn(message, asked=asked)
    await run()
    gen.assert_called_once()
    assert gen.call_args.kwargs["entities"]["contact_channel"] == channel


def test_the_email_leaves_still_needed_once_turned_down():
    lead = {"origin_code": "SMF", "destination_code": "BKK", "departure_date": (date.today() + timedelta(days=40))
            .isoformat(), "return_date": (date.today() + timedelta(days=70)).isoformat(), "passengers": 1,
            "score": 60, "intent_signals": {"contact_channel": "text, no email"}}
    _static, dynamic = build_conversational_prompt(
        "sales", VisitorInfo(phone="+13125550100"), lead=lead, history=[], entities={"_metadata": {}},
    )
    assert "Contact wishes: text, no email" in dynamic
    assert "Still needed: name" in dynamic and "email" not in dynamic.split("Still needed: ", 1)[1].split("\n", 1)[0]
