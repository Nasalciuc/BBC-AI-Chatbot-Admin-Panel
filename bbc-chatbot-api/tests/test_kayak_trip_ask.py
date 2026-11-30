"""The exact-trip invitation on the Kayak card (30 Nov 2026, proactive.TRIP_ASK; prepared, off): one question with the trip
inside it, "Want an agent to check Business Class fares for New York to Paris, <dates>?", and no title over it, for the
KAYAK_TRIP_ASK_PERCENT share of the Kayak visitors whose card says the whole trip back, in English. Off by default; the
card's buttons, its yes and what follows are as they are.

Every route and visitor here is invented."""

import os
import sys
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.ai.output_guard import has_price
from app.api.chat import ChatInitRequest
from app.models.chat import ChatRequest
from app.models.trip_context import TripContext
from app.pipeline import card_buttons
from app.services import contact_field_test, proactive, proactive_i18n, yes_step_test

_CID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _in(days: int) -> date:
    return date.today() + timedelta(days=days)


def _trip(**over) -> TripContext:
    data = {"source": "kayak", "origin_code": "JFK", "destination_code": "CDG", "depart_date": _in(40).isoformat(),
            "return_date": _in(50).isoformat(), "trip_type": "round_trip", "cabin": "business", "adults": 2}
    data.update(over)
    return TripContext(**data)


_DATES = f"{proactive._day(_in(40))}–{proactive._day(_in(50))}"
_ASK = f"Want an agent to check Business Class fares for New York to Paris, {_DATES}?"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    flags._reset_for_tests()
    for k in ("PROACTIVE_ENABLED", "PROACTIVE_PERCENT", "PROACTIVE_TRIGGERS", "KAYAK_CARD_BEAT", "KAYAK_EARLY_TEST",
              "CONTACT_FIELD_TEST_PERCENT", "CONTACT_FIELD_PHONE_CHANNEL", proactive.TRIP_ASK_FLAG,
              yes_step_test.PERCENT_FLAG):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROACTIVE_ENABLED", "true")
    monkeypatch.setenv("PROACTIVE_PERCENT", "100")
    monkeypatch.setenv("KAYAK_CARD_BEAT", "false")
    monkeypatch.setattr(proactive, "_c4_redis", None)
    monkeypatch.setattr(proactive, "_c4_redis_failed", True)
    saved = dict(card_buttons.CARD_BUTTONS_HEALTH)
    # The counters these cards move, put back as they were for the suites that read them.
    saved_sides = dict(contact_field_test.CONTACT_FIELD_HEALTH)
    saved_steps = dict(yes_step_test.YES_STEP_HEALTH)
    yield
    card_buttons.CARD_BUTTONS_HEALTH.clear()
    card_buttons.CARD_BUTTONS_HEALTH.update(saved)
    contact_field_test.CONTACT_FIELD_HEALTH.clear()
    contact_field_test.CONTACT_FIELD_HEALTH.update(saved_sides)
    yes_step_test.YES_STEP_HEALTH.clear()
    yes_step_test.YES_STEP_HEALTH.update(saved_steps)
    flags._reset_for_tests()


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(proactive.TRIP_ASK_FLAG, "100")
    flags._reset_for_tests()


_V = "visitor-0000000042"


def _offer(trip=None, vid=_V, **kw):
    kw = {"device": "phone", "team_online": True, "opens_field": True, "send_label": True, **kw}
    return proactive.offer(vid, kw.pop("trigger", "kayak"), _trip() if trip is None else trip, "bbc", **kw)


class TestOff:
    def test_off_by_default_the_card_is_as_it_was(self):
        out = _offer()
        assert "variant" not in out
        assert out["headline"].startswith("New York → Paris")
        assert out["card_text"] == "Want an agent to check private fares for exactly this trip?"
        assert proactive.trip_ask_variant(_V, _trip()) is None


class TestOn:
    def test_one_question_with_the_trip_inside_it_and_no_title(self, on):
        out = _offer()
        assert out["variant"] == "trip_ask"
        assert out["card_text"] == _ASK
        assert "headline" not in out
        assert out["message"] == f"Hi, I'm Skye from BuyBusinessClass. {_ASK}"
        # The buttons, the yes and what follows it are the card's as they were.
        assert out["quick_replies"] == ["Yes, email me the fares", "Change details", "Not now"]
        assert out["channel"] == {"kind": "sms", "label": "Fares by text"}
        assert out["confirm"]["message"].startswith("Got it, New York → Paris")

    def test_its_visitors_are_outside_the_yes_step_test(self, on):
        out = _offer()
        assert "yes_step" not in out and "send" not in out["confirm"]

    @pytest.mark.parametrize("over, words", [
        ({"cabin": "first"}, "First Class fares for New York to Paris"),
        ({"cabin": "premium_economy"}, "Premium Economy fares for New York to Paris"),
        ({"cabin": None}, "Business Class fares for New York to Paris"),
        ({"trip_type": "one_way", "return_date": None}, f"Business Class fares for New York to Paris, {proactive._day(_in(40))}, one-way"),
        ({"origin_name": "Toronto", "origin_code": "YYZ", "destination_code": "BUD"}, "Business Class fares for Toronto to Budapest"),
    ])
    def test_the_words(self, on, over, words):
        assert _offer(_trip(**over))["card_text"].startswith(f"Want an agent to check {words}")

    def test_half_the_visitors_at_50_and_a_visitor_keeps_theirs(self, monkeypatch):
        monkeypatch.setenv(proactive.TRIP_ASK_FLAG, "50")
        flags._reset_for_tests()
        got = [proactive.trip_ask_variant(f"visitor-{i:010d}", _trip()) for i in range(400)]
        assert 140 < got.count("trip_ask") < 260
        assert [proactive.trip_ask_variant(f"visitor-{i:010d}", _trip()) for i in range(400)] == got
        from app.experiments import bucket
        ids = [f"visitor-{i:010d}" for i in range(200)]
        assert [bucket(proactive.TRIP_ASK_EXPERIMENT, v) for v in ids] != [bucket(yes_step_test.EXPERIMENT, v) for v in ids]

    @pytest.mark.parametrize("lang", ["es", "fr"])
    def test_in_spanish_and_french_the_card_as_it_was(self, on, lang):
        out = _offer(lang=lang)
        assert "variant" not in out and "headline" in out

    def test_a_card_that_knows_part_of_the_trip_or_another_card_is_not_in_it(self, on):
        assert "variant" not in _offer(_trip(depart_date=None, return_date=None))
        assert _offer(trigger="ads").get("variant") is None
        assert proactive.trip_ask_variant(None, _trip()) is None

    def test_the_beat_sentence_comes_first_when_its_test_runs_again(self, on, monkeypatch):
        monkeypatch.setattr(proactive, "beat_variant", lambda vid, trip: proactive.BEAT)
        assert _offer()["variant"] == proactive.BEAT

    def test_no_amount_and_no_long_dash(self, on):
        out = _offer()
        for text in (out["card_text"], out["message"]):
            assert not has_price(text) and "—" not in text


class TestChat:
    def test_the_variant_comes_back_at_init(self):
        assert proactive.known_variant("trip_ask") == "trip_ask"
        assert ChatInitRequest(proactive={"trigger": "kayak", "variant": "trip_ask"}).proactive.variant == "trip_ask"
        # A card that knew part of the trip did not use it.
        assert proactive.applied_variant("kayak", _trip(depart_date=None), "trip_ask") is None
        assert proactive.applied_variant("ads", _trip(), "trip_ask") is None

    def test_the_chat_opens_with_the_words_the_card_showed_and_is_counted_for_them(self, on):
        shown = _offer()["message"]
        text, _ = proactive.compose("kayak", _trip(), "bbc", "trip_ask", None)
        assert text == shown
        assert proactive.init_metadata("kayak", _trip(), "trip_ask")["proactive_variant"] == "trip_ask"
        # Asked in another language (a widget that sent it back anyway): the words as they were, never a missing key.
        es, _ = proactive.compose("kayak", _trip(), "bbc", "trip_ask", "es")
        assert es == proactive.compose("kayak", _trip(), "bbc", None, "es")[0]
        assert proactive.card_face("kayak", _trip(), "trip_ask", "es")["headline"]
        assert "ask_full_trip_ask" in proactive_i18n.SENTENCES["en"]

    @pytest.mark.asyncio
    async def test_its_yes_is_answered_as_every_kayak_cards(self):
        conv = {"id": _CID, "status": "active", "mode": "ai", "visitor_email": None, "visitor_phone": None,
                "metadata": {"proactive_trigger": "kayak", "proactive_trip": _trip().model_dump(mode="json"),
                             "proactive_variant": "trip_ask", "site": "bbc", "contact_test": "field",
                             "contact_field": "email"}}
        rows = []

        async def saved(cid, role, content, model_used=None, cost=0.0, live_extra=None):
            rows.append({"id": f"m{len(rows) + 1}", "role": role, "content": content, "created_at": "t"})
            return rows[-1]

        req = ChatRequest(message="Yes, email me the fares", conversation_id=_CID, visitor_id=_V, button="yes")
        with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value=conv)), \
             patch("app.db.supabase.count_messages", new=AsyncMock(return_value=0)), \
             patch("app.services.conversation_service.add_message", new=saved), \
             patch("app.services.closing.is_within_team_hours", return_value=True):
            out = await card_buttons.answer(req, "Yes, email me the fares", {})
        assert out.message.startswith("Got it, New York → Paris")
        assert out.message.endswith("What's your email address?")
