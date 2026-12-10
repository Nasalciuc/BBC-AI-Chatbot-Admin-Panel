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


def test_a_call_in_a_comment_or_a_string_sends_nothing_and_one_over_lines_is_found():
    # CodeRabbit #321: a call commented out is no emitter; a call whose name is on the next line still is.
    gen = _generator()
    source = "\n".join([
        "// posthog?.capture('chat_channel_given', {})",
        "/* posthog.capture('chat_closed') */ const s = \"posthog.capture('proactive_shown')\"",
        "posthog?.capture(",
        "  'chat_message_sent', { tunnel })",
        "posthog?.capture(on",
        "  ? 'proactive_card_aside'",
        "  : 'proactive_card_back', {})",
        "const url = 'https://x.test/a' // capture('live_hello_shown')",
    ])
    assert gen.sends_in(source) == [
        ("chat_message_sent", 3), ("proactive_card_aside", 5), ("proactive_card_back", 5),
    ]
    # Control: a call on one line, as most are.
    assert gen.sends_in("posthog?.capture('call_initiated', { entry_point: 'widget_form' })") == [
        ("call_initiated", 1),
    ]


def test_generation_succeeds_before_the_widget_s_call_is_added_and_check_still_holds_them(monkeypatch, capsys):
    # CodeRabbit #321: the README's order is generate, then add the call. --check is where they must agree.
    gen = _generator()
    monkeypatch.setattr(gen, "outputs", lambda reg: {})
    monkeypatch.setattr(gen, "widget_problems", lambda reg: ["registry.json: new_event_sent has no call yet"])
    assert gen.main([]) == 0
    assert gen.main(["--check"]) == 1
    assert "no call yet" in capsys.readouterr().out
    # Control: with the calls in place, --check passes.
    monkeypatch.setattr(gen, "widget_problems", lambda reg: [])
    assert gen.main(["--check"]) == 0


def _registry():
    return json.loads(REGISTRY.read_text(encoding="utf-8"))


@pytest.mark.skipif(not REGISTRY.exists(), reason="the registry lives at the repository's root")
def test_a_prop_named_by_a_python_keyword_is_refused():
    # CodeRabbit #321: `from: str` in a TypedDict's body is a syntax error: the API's module would not import.
    gen = _generator()
    reg = _registry()
    reg["events"]["chat_closed"]["props"]["from"] = "string"
    assert any("chat_closed.props.from: a Python keyword" in p for p in gen.problems(reg))
    # Control: a name that only starts like one is fine.
    reg = _registry()
    reg["events"]["chat_closed"]["props"]["from_page"] = "string"
    assert gen.problems(reg) == []


@pytest.mark.skipif(not REGISTRY.exists(), reason="the registry lives at the repository's root")
def test_the_envelope_s_tables_are_lists_of_distinct_texts():
    # CodeRabbit #321: "string" would give the engine a table of its letters.
    gen = _generator()
    for field, value in (("site", "string"), ("consent", []), ("cabin", ["business", "business"])):
        reg = _registry()
        reg["envelope"][field]["type"] = value
        assert any(p.startswith(f"envelope.{field}: the engine builds a table") for p in gen.problems(reg)), field
    assert gen.problems(_registry()) == []


def test_rust_literals_are_escaped_as_rust_reads_them():
    # CodeRabbit #321: JSON writes a NUL as \u0000, and \b; Rust reads neither.
    gen = _generator()
    assert gen._rs_str('a\0b\x08"q"\\\n\té') == '"a\\0b\\u{8}\\"q\\"\\\\\\n\\té"'
    # Control: a plain value is written as JSON would.
    assert gen._rs_str("premium economy") == json.dumps("premium economy")


def test_an_identifier_prop_is_a_string_to_the_api():
    assert get_type_hints(contract.QuotePriceSeenProps)["request_id"] is str
    assert contract.PROPS["quote_price_seen"]["lead_id"] == "id"
