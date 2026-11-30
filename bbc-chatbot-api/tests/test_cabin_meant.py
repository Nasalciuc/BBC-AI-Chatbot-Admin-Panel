"""The cabin the client means, not only the word (entity_extractor.read_cabin).

A cabin word read alone set the lead's cabin: "the first week of March" asked for first class, "it's a business trip"
for business, "not premium economy, business please" for premium economy, and so did "What does Premium Economy
mean?". And "Business if the price is good, otherwise premium economy" kept business and lost the fallback the agent
needed to know about. Messages here are invented.
"""

import inspect
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline.entity_extractor import asks_what_a_cabin_is, extract_entities, read_cabin  # noqa: E402
from app.services import lead_service  # noqa: E402


@pytest.mark.parametrize("message, cabin, also", [
    # The cabin asked for, as before.
    ("I want business class to London", "business", None),
    ("first class JFK to DXB", "first", None),
    ("premium economy, thanks", "premium_economy", None),
    ("Premium economy?", "premium_economy", None),  # the tentative answer to "which cabin?"
    ("Can we do premium economy instead?", "premium_economy", None),  # a question that asks for one
    ("How much is premium economy?", "premium_economy", None),  # a cabin to price is a cabin wanted
    ("First", "first", None),
    ("first please", "first", None),
    ("We fly first", "first", None),
    ("upgrade to first", "first", None),
    ("Prices for business?", "business", None),
    ("Two first-class tickets to London", "first", None),  # the hyphen (CodeRabbit #298)
    ("Can we do premium economy instead? Can you explain the difference?", "premium_economy", None),
    # The fallback kept beside the cabin asked for.
    ("Business if it's a good price, otherwise premium economy", "business", "premium_economy"),
    ("If business is too expensive, premium economy", "business", "premium_economy"),
    ("business or premium economy is fine", "business", "premium_economy"),
    ("business or first", "business", "first"),
    # "not available" is a condition, not the fallback said not to be wanted (CodeRabbit #298), comma or not.
    ("If business is not available premium economy is fine", "business", "premium_economy"),
    ("If business is not available, premium economy is fine", "business", "premium_economy"),
    # A word that is no cabin.
    ("we want to fly the first week of March", None, None),
    # An ordinal whatever stands before it, when what it counts follows (CodeRabbit #301); alone it is the cabin.
    ("We prefer first week of June", None, None),
    ("we want first thing in the morning", None, None),
    ("book the first available", None, None),
    ("We prefer first", "first", None),
    ("We prefer first, week of June 5", "first", None),
    ("the first-time flyer discount", None, None),
    ("it's my first time flying business", "business", None),
    ("It's a business trip for 2", None, None),
    ("travelling for business, 2 people", None, None),
    ("first, can you check dates", None, None),
    # A cabin said not to be wanted.
    ("not premium economy, business please", "business", None),
    # A phone's apostrophe (U+2019) refuses it as the straight one does (CodeRabbit #301).
    ("I don’t want business class; economy please", "economy", None),
    ("I don't want business class; economy please", "economy", None),
    ("business instead of premium economy", "business", None),
    ("business, but not premium economy", "business", None),  # "not" right before the cabin still negates it
    # A question about a cabin chooses none.
    ("What does Premium Economy mean?", None, None),
    ("Can you explain premium economy?", None, None),  # "can you" asks for an explanation (CodeRabbit #298)
    ("Could you please tell me more about first class?", None, None),
    # "describe" and "tell us about" ask for one too, and so does a closing "please" (CodeRabbit #298, again).
    ("Can you describe premium economy?", None, None),
    ("Can you tell us about premium economy?", None, None),
    ("Could you describe premium economy, please?", None, None),
    ("What's the difference between business and first?", None, None),
    ("Is business worth it?", None, None),
    ("What do you get in premium economy?", None, None),
])
def test_the_cabin_the_client_means(message, cabin, also):
    assert read_cabin(message) == (cabin, also)


def test_the_fallback_reaches_the_agent_by_its_name():
    e = extract_entities("Business if it's a good price, otherwise premium economy")
    assert e.cabin_class == "business"
    assert e.cabin_alternative == "Premium Economy"
    signals = lead_service.signals_from_entities({"cabin_alternative": e.cabin_alternative})
    assert signals == {"cabin_alternative": "Premium Economy"}
    assert "Also OK: Premium Economy" in lead_service.build_chat_context_line(signals)


def test_a_message_with_one_cabin_keeps_no_fallback():
    e = extract_entities("premium economy for two, JFK to LHR")
    assert e.cabin_class == "premium_economy"
    assert e.cabin_alternative is None


@pytest.mark.parametrize("message, asks", [
    ("What does Premium Economy mean?", True),
    ("Which is better, business or first?", True),
    ("What does premium economy include?", True),
    ("What's the price difference between business and premium economy?", True),
    ("How much is premium economy?", False),
    ("Can we do premium economy instead?", False),
    ("Can you explain premium economy?", True),
    ("Can you describe premium economy?", True),
    ("Can you tell us about premium economy?", True),
    ("Could you describe premium economy, please?", True),
    ("Can you book premium economy for us?", False),  # "can you" asking for the cabin
    ("Premium economy please?", False),  # a "please" with no explanation asked for is still the request
    ("Premium economy?", False),
    ("What does the fare include?", False),  # no cabin in it
    ("premium economy please", False),
])
def test_a_question_about_a_cabin(message, asks):
    assert asks_what_a_cabin_is(message) is asks


def test_the_tools_cabin_is_not_taken_from_a_question_about_one():
    """The extraction tool reads the same message: its cabin is skipped there too."""
    from app.pipeline import orchestrator

    src = inspect.getsource(orchestrator._pipeline)
    assert "if asks_what_a_cabin_is(message):" in src


# ── The page said Business; the client asks for Premium Economy ──


class _Res:
    def __init__(self, data):
        self.data = data


class _Table:
    def __init__(self, rows):
        self.rows, self.updates, self._op = rows, [], None

    def select(self, *_a, **_k):
        self._op = "select"
        return self

    def update(self, payload):
        self._op = "update"
        self.updates.append(payload)
        return self

    def eq(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def execute(self):
        return _Res([dict(r) for r in self.rows] if self._op == "select" else [])


@pytest.mark.asyncio
async def test_the_clients_premium_economy_replaces_the_pages_business():
    from app.db import supabase as db
    from app.services import proactive

    page = {"source": "kayak", "destination_code": "ICN", "cabin": "business", "confirmed": False,
            "landed": ["destination_code", "cabin_class"]}
    lead = {"id": "L1", "score": 10, "destination_code": "ICN", "cabin_class": "business",
            "trip_notes": {"page_trip": page}}
    tables = {"leads": _Table([lead]), "conversations": _Table([{}])}
    client = MagicMock()
    client.table.side_effect = lambda name: tables[name]

    async def _sync(fn, *_a, **_k):
        return fn()

    entities = {"cabin_class": extract_entities("Actually premium economy please").cabin_class}
    with patch.object(db, "get_client", return_value=client), patch.object(db, "_run_sync", _sync):
        assert await lead_service.update_lead_from_entities("c1", entities) is True
    written = [u for u in tables["leads"].updates if "cabin_class" in u]
    assert written and written[0]["cabin_class"] == "premium_economy"
    # The page's Business is no longer said to Skye as the client's: the client's words won.
    assert proactive.page_trip_line({**lead, "cabin_class": "premium_economy"}) is None
