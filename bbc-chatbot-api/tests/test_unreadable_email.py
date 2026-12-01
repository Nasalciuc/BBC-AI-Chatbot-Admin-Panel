"""An email address the chat cannot read is never said to be saved (1 Dec 2026).

#3831 (27 Nov 2026) typed the address with a space before the @, as a phone's keyboard leaves it: nothing was kept,
and the reply said the fares would go "to that address". #3680 (25 Nov) gave a masked "j*********@gmail.com" and heard
"Email's captured". Neither address was on the lead. The first is read now (entity_extractor.SPACED_EMAIL_RE); one that
still cannot be read gets a line in the prompt: ask for it again, never say it was saved.

Every address here is invented."""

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
from app.pipeline.entity_extractor import email_in, unreadable_email  # noqa: E402

_LINE = "This message: it has an email address that could not be read, so it is NOT saved."
_ASKED = {"role": "ai", "content": "Private fares aren't published, so an agent checks them for exactly this trip and "
                                   "emails them to you. What's your email address?"}


@pytest.mark.parametrize("text", [
    "j*********@gmail.com",
    "Email: j***@gmail.com",
    "jane @gmail.com and joe @yahoo.com",   # two addresses at a spaced @: which one is theirs is not guessed
    "j***doe @gmail.com",                   # CodeRabbit #305: "doe@gmail.com" was read out of the mask
    "j***doe@gmail.com",
    "ja•••oe@gmail.com",
])
def test_an_address_that_cannot_be_read(text):
    assert unreadable_email(text) and email_in(text) is None


@pytest.mark.parametrize("text", [
    "jane.doe@gmail.com",
    "jane.doe @gmail.com",                  # read now: #3831
    "meet @ 5pm", "budget @ 4.5k", "my insta is @janedoe", "", None,
    "yes please",
])
def test_control_an_address_read_or_none_at_all(text):
    assert not unreadable_email(text)


@pytest.mark.parametrize("text,address", [
    ("email:jane@example.com", "jane@example.com"),
    ("(jane@example.com)", "jane@example.com"),
    ("email=jane@example.com", "jane@example.com"),
    ("write to Jane.Doe@example.org.", "jane.doe@example.org"),
    ("jane.doe @gmail.com", "jane.doe@gmail.com"),
])
def test_control_an_address_after_a_mark_is_read_whole(text, address):
    assert email_in(text) == address


def _dynamic(text: str, **lead_over) -> str:
    in40 = (date.today() + timedelta(days=40)).isoformat()
    lead = {"origin_code": "MEL", "destination_code": "LHR", "departure_date": in40, "passengers": 1,
            "cabin_class": "business", "score": 40, **lead_over}
    _static, dynamic = build_conversational_prompt(
        "sales", VisitorInfo(), lead=lead, history=[_ASKED, {"role": "user", "content": text}],
        entities={"_raw_message": text},
    )
    return dynamic


def test_the_reply_asks_again_and_never_says_saved():
    dynamic = _dynamic("it's j*********@gmail.com")
    assert _LINE in dynamic
    assert "Never say the email was saved, captured or noted" in dynamic


@pytest.mark.parametrize("text", ["jane.doe@gmail.com", "jane.doe @gmail.com", "Melbourne to London in June"])
def test_control_no_such_line_for_an_address_read_or_none(text):
    assert _LINE not in _dynamic(text)


_RETURN_CHECK = "Check the dates: the return is the day after departure"


def test_the_address_to_type_again_is_the_reply_s_one_question():
    """CodeRabbit #305: the return checked in the same reply made two questions."""
    day_after = (date.today() + timedelta(days=41)).isoformat()
    dynamic = _dynamic("it's j*********@gmail.com", return_date=day_after)
    assert _LINE in dynamic and _RETURN_CHECK not in dynamic


def test_control_the_return_is_checked_when_the_address_was_read():
    day_after = (date.today() + timedelta(days=41)).isoformat()
    assert _RETURN_CHECK in _dynamic("it's jane.doe@gmail.com", return_date=day_after)


@pytest.mark.parametrize("text", ["my email is “jane.doe@gmail.com”", "‘jane.doe@gmail.com’", "«jane.doe@gmail.com»"])
def test_an_address_in_curly_quotes_is_read(text):
    """CodeRabbit #305: the opening quotation mark kept it from being read, and the client was asked again."""
    assert email_in(text) == "jane.doe@gmail.com" and not unreadable_email(text)


def test_control_a_masked_address_in_curly_quotes_stays_unreadable():
    assert unreadable_email("“j***doe@gmail.com”") and email_in("“j***doe@gmail.com”") is None
