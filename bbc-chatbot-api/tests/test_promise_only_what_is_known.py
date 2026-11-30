"""What Skye may promise (#301, the audit of 16-30 Nov).

29 Nov: asked when the options would come, Skye answered "your consultant will be in touch first thing Monday
morning. That's when the private fares for all six of you get unlocked", while the chat held a request and a call
to make, no fares. Other replies promised a cabin feature before anyone had checked ("your consultant will filter to
airlines that offer fully flat beds"). The rule says what is known, and when the consultant contacts them.

Nothing here names a client."""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai.prompts import build_conversational_prompt  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402


@pytest.fixture(scope="module")
def static() -> str:
    text, _dynamic = build_conversational_prompt("sales", VisitorInfo())
    return text


@pytest.mark.parametrize("phrase", [
    "PROMISE ONLY WHAT IS KNOWN",
    "their consultant checks live fares, the cabin and the seats for their dates and contacts them at",
    "Never that the options or the fares arrive at a time",
    "feature or availability is there before the consultant has checked",
    'Visitor (after the contact, the team offline): "When will I get the options?"',
    'You: "Your request is in. Your consultant checks live fares for your dates and contacts you first thing when '
    'the team is back."',
])
def test_the_rule_and_its_example(static, phrase):
    assert phrase in static
