"""The event contract's generated module for the API (0.6 of the tracking list, contracts/events/README.md).

The module is generated from contracts/events/registry.json; this checks that the API holds what the registry
gives, and what the API will lean on: the lead events are money, PostHog's old names map one way back.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Literal, Optional, get_type_hints

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.contract import events_gen as contract

REPO = Path(__file__).resolve().parents[2]
REGISTRY = REPO / "contracts" / "events" / "registry.json"


def _generator():
    spec = importlib.util.spec_from_file_location("events_generate", REPO / "contracts" / "events" / "generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not REGISTRY.exists(), reason="the registry lives at the repository's root")
def test_the_module_is_what_the_registry_gives():
    gen = _generator()
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    assert gen.problems(registry) == []
    assert Path(contract.__file__).read_text(encoding="utf-8") == gen.render_py(registry)


def test_the_leads_are_money():
    for event in ("quote_form_submitted", "chat_channel_given", "contact_clicked", "call_initiated"):
        assert contract.CATEGORY[event] == "money"
    assert contract.CATEGORY["chat_message_failed"] == "tech"
    assert contract.CATEGORY["proactive_shown"] == "product"


def test_posthog_names_map_back_one_way():
    assert contract.FROM_POSTHOG_NAME["proactive_eligible"] == "proactive_qualified"
    assert contract.FROM_POSTHOG_NAME["$pageview"] == "page_viewed"
    assert contract.POSTHOG_NAME["session_started"] is None  # new: PostHog never had it
    assert len(contract.FROM_POSTHOG_NAME) == sum(1 for v in contract.POSTHOG_NAME.values() if v)


def test_every_event_has_its_types():
    assert contract.CONTRACT_VERSION == 1
    assert set(contract.EVENTS) == set(contract.CATEGORY) == set(contract.PROPS) == set(contract.EMITTERS)
    assert get_type_hints(contract.QuoteFormSubmittedProps)["lead_score"] is int
    assert get_type_hints(contract.ChatChannelGivenProps)["tunnel"] == Literal["sales", "support"]
    assert get_type_hints(contract.QuotePriceSeenProps)["price"] == Optional[int]
    # The trip goes in the envelope, never as props.
    assert "quote_form_submitted" in contract.TRIP_EVENTS
    assert "cabin" not in contract.PROPS["quote_form_submitted"]
