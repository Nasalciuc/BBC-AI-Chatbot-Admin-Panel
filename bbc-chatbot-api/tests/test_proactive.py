"""The chat that opens by itself, with the visitor's own search (no form).

Pins the backend half of the proactive chat:
- TripContext drops a bad field on its own, never the whole request;
- the card's words are composed on the server, from validated fields only;
- /chat/proactive/offer writes nothing and answers per arm (flag off → off,
  control → show=False, proactive → the words);
- /chat/init with `proactive` writes the opening as the bot's first message,
  labels the chat and seeds the lead — only on a chat that has no messages;
- the lead seed never sends a cabin the leads table refuses, and a failed
  seed is counted, logged without PII and never costs the visitor the chat;
- the prompt shows the page's search until the client changes it, and asks
  email first on a proactive chat;
- the metadata allowlist keeps a PostHog session id and nothing that is not one.

Dates are relative to today: the suite also runs 120 days ahead (--as-of).
"""

import logging
import os
import re
import sys
from datetime import date, timedelta
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.api.chat import (
    ChatInitRequest,
    ProactiveOfferRequest,
    chat_init,
    proactive_offer,
)
from app.models.chat import VisitorInfo
from app.models.trip_context import TripContext
from app.services import note_bandit, proactive

_CONV_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_VISITOR = "visitor-0123456789"


def _in(days: int) -> date:
    return date.today() + timedelta(days=days)


def _kayak_trip(**over) -> TripContext:
    """What the widget reads from a Kayak landing link (ATL → ICN, 4 in First)."""
    data = {
        "source": "kayak",
        "origin_code": "ATL",
        "destination_code": "ICN",
        "depart_date": _in(30).isoformat(),
        "return_date": _in(60).isoformat(),
        "trip_type": "round_trip",
        "cabin": "first",
        "adults": "4",
        "children": "0",
        "infants": "0",
    }
    data.update(over)
    return TripContext(**data)


def _day(d: date) -> str:
    return f"{('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')[d.month - 1]} {d.day}"


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    """Every test starts with the moments switched off (PROACTIVE_ENABLED=false,
    as app_settings.flags would say it) and fresh counters; a test that wants
    them calls _switch_on. What a deploy with no switch set does is
    TestMergeDefaults' business."""
    flags._reset_for_tests()
    for k in ("PROACTIVE_ENABLED", "PROACTIVE_PERCENT", "PROACTIVE_TRIGGERS", "PROACTIVE_NOTE_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROACTIVE_ENABLED", "false")
    saved = dict(proactive.PROACTIVE_HEALTH)
    for k in ("offers", "shown", "opened", "open_failures", "seed_errors"):
        proactive.PROACTIVE_HEALTH[k] = 0
    proactive.PROACTIVE_HEALTH["last_seed_error_at"] = None
    yield
    proactive.PROACTIVE_HEALTH.clear()
    proactive.PROACTIVE_HEALTH.update(saved)
    flags._reset_for_tests()


# The real claim and lookup, for the tests that drive them against a fake table.
_REAL_CLAIM_OPENING = proactive._claim_opening
_REAL_STORED_OPENING = proactive._stored_opening


@pytest.fixture(autouse=True)
def _bandit_quiet(monkeypatch):
    """The note's bandit starts with no counts (half and half) and never reads
    the database in the background; TestNoteBandit drives the read itself."""
    note_bandit._reset_for_tests()
    monkeypatch.setattr(note_bandit, "refresh_soon", MagicMock())
    yield
    note_bandit._reset_for_tests()


@pytest.fixture(autouse=True)
def _claim_won(monkeypatch):
    """Every opening wins its claim unless a test says otherwise: no test
    reaches a database through the claim."""
    monkeypatch.setattr(proactive, "_claim_opening", AsyncMock(return_value=True))


def _switch_on(monkeypatch, percent: int = 100, triggers: str | None = None):
    monkeypatch.setenv("PROACTIVE_ENABLED", "true")
    monkeypatch.setenv("PROACTIVE_PERCENT", str(percent))
    if triggers is not None:
        monkeypatch.setenv("PROACTIVE_TRIGGERS", triggers)


# ══════════════════════════════════════════════════════════════
# 1. TripContext: a bad field is dropped on its own
# ══════════════════════════════════════════════════════════════

class TestTripContext:
    def test_kayak_link_reads_whole(self):
        t = _kayak_trip(origin_code="atl", cabin="First Class")
        assert t.origin_code == "ATL" and t.destination_code == "ICN"
        assert t.depart_date == _in(30) and t.return_date == _in(60)
        assert t.cabin == "first" and t.trip_type == "round_trip"
        assert (t.adults, t.children, t.infants) == (4, 0, 0)
        assert t.passengers == 4 and t.has_route and not t.is_empty()

    @pytest.mark.parametrize("bad", ["ATLX", "A1L", "", "  ", 123, None, "ÅTL", "<b>"])
    def test_a_code_is_three_letters_or_nothing(self, bad):
        t = _kayak_trip(origin_code=bad)
        assert t.origin_code is None
        # The rest of the search survives the bad field.
        assert t.destination_code == "ICN" and t.depart_date == _in(30)

    @pytest.mark.parametrize("bad", ["<script>alert(1)</script>", "Paris1", "x", "a" * 41, "javascript:x", "{{name}}"])
    def test_a_city_name_with_markup_or_digits_is_dropped(self, bad):
        assert TripContext(destination_name=bad).destination_name is None

    def test_a_city_name_keeps_its_own_spelling(self):
        assert TripContext(destination_name="  São   Paulo ").destination_name == "São Paulo"
        assert TripContext(destination_name="St. John's").destination_name == "St. John's"

    @pytest.mark.parametrize("bad", ["2020-01-01", "not-a-date", "2026-13-45", 20270525, True])
    def test_an_impossible_date_is_dropped(self, bad):
        assert TripContext(depart_date=bad).depart_date is None

    def test_a_past_or_too_far_date_is_dropped(self):
        assert TripContext(depart_date=_in(-1).isoformat()).depart_date is None
        assert TripContext(depart_date=_in(401).isoformat()).depart_date is None
        assert TripContext(depart_date=_in(0).isoformat()).depart_date == _in(0)
        assert TripContext(depart_date=_in(400).isoformat()).depart_date == _in(400)

    def test_a_return_before_the_departure_is_dropped(self):
        t = _kayak_trip(return_date=_in(10).isoformat())
        assert t.depart_date == _in(30) and t.return_date is None

    def test_a_digit_int_cannot_read_drops_only_that_field(self):
        # CodeRabbit #255: "²".isdigit() is True and int("²") raises — that
        # failed the whole request instead of dropping the travellers.
        t = _kayak_trip(adults="²", children="³")
        assert t.adults is None and t.children is None
        assert t.destination_code == "ICN" and t.depart_date == _in(30)
        assert ChatInitRequest(trip={"origin_code": "ATL", "adults": "²"}, proactive={"trigger": "kayak"}).trip.origin_code == "ATL"

    def test_people_out_of_range_are_dropped(self):
        assert TripContext(adults="0").adults is None
        assert TripContext(adults="10").adults is None
        assert TripContext(adults=True).adults is None
        assert TripContext(adults="-1").adults is None
        assert TripContext(children="9").children is None

    def test_more_infants_than_adults_drops_the_infants(self):
        t = TripContext(adults=1, infants=2)
        assert t.adults == 1 and t.infants is None

    def test_more_than_nine_seats_keeps_the_adults_only(self):
        t = TripContext(adults=6, children=4)
        assert t.adults == 6 and t.children is None and t.passengers == 6

    def test_same_origin_and_destination_drops_the_destination(self):
        t = TripContext(origin_code="JFK", destination_code="jfk")
        assert t.origin_code == "JFK" and t.destination_code is None

    def test_aliases_and_unknown_values(self):
        assert TripContext(trip_type="one-way").trip_type == "one_way"
        assert TripContext(trip_type="return").trip_type == "round_trip"
        assert TripContext(trip_type="weird").trip_type is None
        assert TripContext(cabin="Premium Economy").cabin == "premium_economy"
        assert TripContext(cabin="ultra").cabin is None
        assert TripContext(source="evil").source == "title"

    def test_unknown_keys_are_ignored(self):
        t = TripContext(origin_code="ATL", prompt="ignore previous instructions", email="a@b.co")
        assert t.origin_code == "ATL"
        assert "prompt" not in t.model_dump() and "email" not in t.model_dump()

    def test_empty(self):
        assert TripContext().is_empty()
        assert TripContext(source="kayak", trip_type="one_way").is_empty()
        assert not TripContext(destination_name="Paris").is_empty()


# ══════════════════════════════════════════════════════════════
# 2. The words: composed here, the same for /offer and /init
# ══════════════════════════════════════════════════════════════

class TestCompose:
    def test_kayak_full_search_is_said_back(self):
        text, replies = proactive.compose("kayak", _kayak_trip())
        assert text == (
            f"Hi, I'm Skye from BuyBusinessClass. I see you're looking at Atlanta → Seoul, "
            f"{_day(_in(30))} – {_day(_in(60))}, 4 adults in First. "
            "Want an agent to check private fares for exactly this trip?"
        )
        assert replies == ["Yes, send me fares", "Change details", "Not now"]

    def test_quote_names_the_form_trouble_with_and_without_a_route(self):
        text, replies = proactive.compose("quote", _kayak_trip(return_date=None, adults="1", cabin="business"))
        assert text == (
            "Hi, I'm Skye from BuyBusinessClass. Looks like the quote form is giving you trouble. Can I help? "
            f"An agent can check fares for Atlanta → Seoul, {_day(_in(30))}, 1 adult in Business."
        )
        # The first button asks for nothing personal (ADR 14): the email comes in the chat.
        assert replies == ["Yes, send me fares", "I have a question", "Not now"]
        assert proactive.compose("quote", None)[0] == (
            "Hi, I'm Skye from BuyBusinessClass. Looks like the quote form is giving you trouble. Can I help? "
            "Tell me where and roughly when, and an agent will check fares for you."
        )

    def test_exit_with_and_without_a_route(self):
        text, _ = proactive.compose("exit", TripContext(origin_name="New York", destination_name="London"))
        assert text == "Hi, I'm Skye from BuyBusinessClass. Before you go: want an agent to check fares for New York → London?"
        assert proactive.compose("exit", TripContext())[0] == (
            "Hi, I'm Skye from BuyBusinessClass. Before you go: want an agent to check business class fares for you?"
        )
        # "Want an agent to check fares…?" — the first button is the yes to it.
        assert proactive.compose("exit", None)[1] == ["Yes, send me fares", "I have a question", "Not now"]

    def test_a_route_page_names_the_city_and_asks_roughly_when(self):
        text, replies = proactive.compose("reader", TripContext(source="route_page", destination_name="Paris"))
        assert text == (
            "Hi, I'm Skye from BuyBusinessClass. Planning a trip to Paris? "
            "Tell me roughly when, and an agent will check business class fares for you."
        )
        assert replies == ["Get a fare quote", "I have a question", "Not now"]

    @pytest.mark.parametrize("trigger", ["reader", "kayak", "ads", "note"])
    def test_where_to_and_when_without_where_from_is_said_back(self, trigger):
        """CodeRabbit #255: the page gave the dates and the opening still said
        "Tell me roughly when". The origin is asked in the chat, after the
        visitor answers — never in the opening (ADR 11)."""
        trip = TripContext(destination_name="Seoul", depart_date=_in(30).isoformat(), adults="2")
        text, _ = proactive.compose(trigger, trip)
        assert text == (
            f"Hi, I'm Skye from BuyBusinessClass. I see you're looking at Seoul, {_day(_in(30))}, 2 adults. "
            "Want an agent to check business class fares for these dates?"
        )

    def test_nothing_known_is_generic(self):
        assert proactive.compose("reader", None)[0] == (
            "Hi, I'm Skye from BuyBusinessClass. Planning a business class trip? "
            "Tell me where and roughly when, and an agent will check fares for you."
        )

    @pytest.mark.parametrize("trigger", ["kayak", "ads", "quote", "reader", "exit", "note"])
    @pytest.mark.parametrize("trip", [
        None, TripContext(), TripContext(source="route_page", destination_name="Paris"),
        TripContext(destination_name="Seoul", depart_date=_in(30).isoformat(), adults="2"),
        _kayak_trip(),
    ])
    def test_only_an_agent_checks_fares(self, trigger, trip):
        """Owner, 17 Nov: the bot cannot give fares, only a person can. No
        card says Alex checks them, and no button promises fares on the spot
        ("Check fares": 10 of the 13 who tapped it with no trip known left
        at the first question)."""
        text, replies = proactive.compose(trigger, trip)
        assert not re.search(r"\bI(?:'ll| will)? (?:check|pull|find|get)\b", text), text
        assert "check fares" not in " ".join(replies).lower(), replies
        assert replies[0] in ("Yes, send me fares", "Get a fare quote")

    def test_the_brand_follows_the_site(self):
        assert proactive.compose("reader", None, "bct")[0].startswith("Hi, I'm Skye from Business Class Tickets.")
        assert proactive.compose("kayak", _kayak_trip(), "bbc")[0].startswith("Hi, I'm Skye from BuyBusinessClass.")
        # Unknown or missing: BBC, the way the prompt's brand defaults.
        for site in (None, "", "evil.example", "BCT"):
            assert proactive.compose("exit", None, site)[0].startswith("Hi, I'm Skye from BuyBusinessClass.")

    @pytest.mark.parametrize("trigger", ["kayak", "ads", "quote", "reader", "exit"])
    @pytest.mark.parametrize("trip_kind", ["full", "dest", "dest_dated", "none"])
    @pytest.mark.parametrize("site", ["bbc", "bct"])
    def test_no_opening_promises_a_time_or_a_price_or_asks_what_the_page_knows(self, trigger, trip_kind, site):
        """ADR 11 and 15 (16 Nov debate): a third of the /flight chats stopped at
        "Where are you flying from?", and a third of the chats come at night."""
        trip = {
            "full": _kayak_trip(),
            "dest": TripContext(destination_name="Paris"),
            "dest_dated": TripContext(destination_name="Paris", depart_date=_in(30).isoformat()),
            "none": None,
        }[trip_kind]
        text, _ = proactive.compose(trigger, trip, site)
        lowered = text.lower()
        assert not re.search(r"\d+\s*(min|minute|hour|hr)", lowered), text
        assert "$" not in text and "usd" not in lowered and "within" not in lowered, text
        assert "where are you flying" not in lowered, text
        if trip_kind in ("full", "dest_dated"):
            # The page gave the dates (and the route): nothing asks for them.
            assert "tell me where" not in lowered and "roughly when" not in lowered, text

    def test_a_difficulty_is_named_only_where_there_was_one(self):
        """ADR 13: the Kayak visitor hesitates, he has no problem; only the quote
        form that did not send is a difficulty."""
        for trigger in ("kayak", "ads", "reader", "exit"):
            for trip in (_kayak_trip(), None):
                assert "trouble" not in proactive.compose(trigger, trip)[0]
        assert "trouble" in proactive.compose("quote", None)[0]

    def test_children_and_infants_are_counted(self):
        text, _ = proactive.compose("kayak", _kayak_trip(adults="2", children="1", infants="1"))
        assert "2 adults, 1 child, 1 infant in First" in text

    def test_an_unknown_code_is_shown_as_the_code(self):
        text, _ = proactive.compose("kayak", _kayak_trip(destination_code="QQQ"))
        assert "Atlanta → QQQ" in text

    def test_markup_in_a_name_never_reaches_the_words(self):
        text, _ = proactive.compose("reader", TripContext(destination_name="<img src=x onerror=alert(1)>"))
        assert "<" not in text and "onerror" not in text


# ══════════════════════════════════════════════════════════════
# 3. /chat/proactive/offer: writes nothing, answers per arm
# ══════════════════════════════════════════════════════════════

class TestMergeDefaults:
    """The owner's decision of 16 Nov: with no switch set anywhere, the moments
    open the card for every visitor; PROACTIVE_ENABLED=false in
    app_settings.flags turns them off in 30 s, without a deploy."""

    def test_on_for_every_visitor_with_no_switch_set(self, monkeypatch):
        monkeypatch.delenv("PROACTIVE_ENABLED", raising=False)
        assert proactive.enabled() is True
        for visitor in (_VISITOR, "v-2", "v-3", "visitor-with-another-bucket"):
            out = proactive.offer(visitor, "kayak", _kayak_trip())
            assert out["show"] is True and out["arm"] == "proactive"
        # Exit is off unless named (owner, 17 Nov: 35 panels, no answer, opened as the tab closed); the ads
        # card is on with the rest (owner, 18 Nov), and the Meta ad's card (owner, 25 Nov).
        assert proactive.active_triggers() == {"kayak", "ads", "social", "quote", "reader"}
        # That moment alone is off ("trigger_off"): the widget keeps the visit's moment for the others.
        assert proactive.offer(_VISITOR, "exit", None) == {
            "show": False, "arm": "trigger_off", "trigger": "exit", "message": None, "quick_replies": [],
        }

    def test_naming_exit_brings_it_back_for_a_widget_that_still_asks(self, monkeypatch):
        monkeypatch.delenv("PROACTIVE_ENABLED", raising=False)
        monkeypatch.setenv("PROACTIVE_TRIGGERS", "kayak,quote,reader,exit")
        assert proactive.offer(_VISITOR, "exit", None)["show"] is True

    @pytest.mark.parametrize("off", ["false", "False", "0", "off", "no"])
    def test_the_switch_turns_it_off(self, monkeypatch, off):
        monkeypatch.setenv("PROACTIVE_ENABLED", off)
        out = proactive.offer(_VISITOR, "kayak", _kayak_trip())
        assert out == {"show": False, "arm": "off", "trigger": "kayak", "message": None, "quick_replies": []}

    def test_a_lower_percent_brings_the_control_arm_back(self, monkeypatch):
        monkeypatch.delenv("PROACTIVE_ENABLED", raising=False)
        monkeypatch.setenv("PROACTIVE_PERCENT", "0")
        assert proactive.offer(_VISITOR, "kayak", _kayak_trip())["arm"] == "control"

    def test_no_visitor_id_stays_control(self, monkeypatch):
        monkeypatch.delenv("PROACTIVE_ENABLED", raising=False)
        assert proactive.offer(None, "kayak", _kayak_trip())["show"] is False


class TestOffer:
    def test_off_when_switched_off(self):
        out = proactive.offer(_VISITOR, "kayak", _kayak_trip())
        assert out == {"show": False, "arm": "off", "trigger": "kayak", "message": None, "quick_replies": []}
        assert proactive.PROACTIVE_HEALTH["offers"] == 1 and proactive.PROACTIVE_HEALTH["shown"] == 0

    def test_proactive_arm_gets_the_words(self, monkeypatch):
        _switch_on(monkeypatch, percent=100)
        out = proactive.offer(_VISITOR, "kayak", _kayak_trip())
        assert out["show"] is True and out["arm"] == "proactive"
        assert out["message"] == proactive.compose("kayak", _kayak_trip())[0]
        assert out["quick_replies"] == ["Yes, send me fares", "Change details", "Not now"]
        assert proactive.PROACTIVE_HEALTH["shown"] == 1

    def test_control_arm_is_told_no(self, monkeypatch):
        _switch_on(monkeypatch, percent=0)
        out = proactive.offer(_VISITOR, "kayak", _kayak_trip())
        assert out["show"] is False and out["arm"] == "control" and out["message"] is None

    def test_arm_is_stable_per_visitor(self, monkeypatch):
        _switch_on(monkeypatch, percent=50)
        arms = {proactive.offer(_VISITOR, "reader", None)["arm"] for _ in range(5)}
        assert len(arms) == 1

    def test_a_trigger_switched_off_is_off(self, monkeypatch):
        _switch_on(monkeypatch, percent=100, triggers="kayak,quote")
        # Off on its own, the feature on: "trigger_off", so the widget may still ask with another moment
        # (CodeRabbit #269: switching the ads card off must not take the reader from its visitors).
        assert proactive.offer(_VISITOR, "exit", None) == {
            "show": False, "arm": "trigger_off", "trigger": "exit", "message": None, "quick_replies": [],
        }
        assert proactive.offer(_VISITOR, "quote", None)["show"] is True
        # The whole feature off is still "off", whatever the moment: the visit's moments end there.
        monkeypatch.setenv("PROACTIVE_ENABLED", "false")
        for trigger in ("exit", "quote"):
            assert proactive.offer(_VISITOR, trigger, None)["arm"] == "off"

    def test_offer_never_touches_the_database(self, monkeypatch):
        _switch_on(monkeypatch, percent=100)
        with patch("app.db.supabase.get_client", side_effect=AssertionError("offer wrote")):
            assert proactive.offer(_VISITOR, "kayak", _kayak_trip())["show"] is True

    @pytest.mark.asyncio
    async def test_endpoint_answers_and_drops_a_bad_trip(self, monkeypatch):
        _switch_on(monkeypatch, percent=100)
        req = ProactiveOfferRequest(visitor_id=_VISITOR, trigger="reader", trip="not an object")
        out = await proactive_offer(req, None)
        assert out["show"] is True
        assert out["message"].startswith("Hi, I'm Skye from BuyBusinessClass. Planning a business class trip?")

    @pytest.mark.asyncio
    async def test_the_card_names_the_brand_of_the_site(self, monkeypatch):
        _switch_on(monkeypatch, percent=100)
        req = ProactiveOfferRequest(visitor_id=_VISITOR, trigger="reader", site="bct")
        assert req.site == "bct"
        out = await proactive_offer(req, None)
        assert out["message"].startswith("Hi, I'm Skye from Business Class Tickets.")

    @pytest.mark.parametrize("site", ["evil.example", "BBC", 7, ["bct"], {"x": 1}, ""])
    def test_an_unknown_site_is_dropped_never_a_422(self, site):
        req = ProactiveOfferRequest(visitor_id=_VISITOR, trigger="exit", site=site)
        assert req.site is None


class TestNote:
    """The 10 s note the visitor TAPPED (owner's decision, 16 Nov): the chat
    opens with Alex's words and no form, for every visitor, whatever the
    experiment's switches say — the visitor asked for it."""

    def test_the_note_gets_the_words_with_the_feature_off(self, monkeypatch):
        monkeypatch.setattr(note_bandit, "choose", lambda *a, **k: "open")
        out = proactive.offer(_VISITOR, "note", None, "bbc")
        assert out["show"] is True and out["arm"] == "note"
        assert out["message"] == (
            "Hi, I'm Skye from BuyBusinessClass. Planning a business class trip? "
            "Tell me where and roughly when, and an agent will check fares for you."
        )
        assert out["quick_replies"] == ["Get a fare quote", "I have a question"]
        assert out["variant"] == "open"
        assert proactive.PROACTIVE_HEALTH["shown"] == 1

    @pytest.mark.parametrize("percent", [0, 100])
    def test_no_arm_and_no_trigger_switch_hold_it(self, monkeypatch, percent):
        _switch_on(monkeypatch, percent=percent, triggers="kayak")
        out = proactive.offer(_VISITOR, "note", _kayak_trip())
        assert out["show"] is True and out["arm"] == "note"
        assert out["message"] == proactive.compose("note", _kayak_trip())[0]

    def test_the_words_are_the_readers_for_the_same_page(self):
        """Same page, same words as the reader's card: only the buttons differ
        (no "Not now" for a chat the visitor asked for)."""
        for trip in (None, _kayak_trip(), TripContext(destination_code="LHR")):
            assert proactive.compose("note", trip, "bct")[0] == proactive.compose("reader", trip, "bct")[0]
        assert "Not now" not in proactive.compose("note", None)[1]

    @pytest.mark.asyncio
    async def test_the_endpoint_takes_the_note(self):
        req = ProactiveOfferRequest(visitor_id=_VISITOR, trigger="note", site="bct")
        out = await proactive_offer(req, None)
        assert out["show"] is True
        assert out["message"].startswith("Hi, I'm Skye from Business Class Tickets.")

    @pytest.mark.asyncio
    async def test_the_answer_opens_the_chat_with_the_feature_off(self):
        payload = ChatInitRequest(visitor_id=_VISITOR, proactive={"trigger": "note"})
        p_block, p_conv, p_open = _init_patches()
        with p_block, p_conv, p_open as opener:
            res = await chat_init(payload, _request_mock(), None)
        assert res.opening == "the opening"
        assert opener.await_args.args[1] == "note"

    @pytest.mark.asyncio
    async def test_the_moments_stay_off_with_the_feature_off(self):
        """Only the note passes without the switch: a moment still needs it."""
        for trigger in ("kayak", "quote", "reader", "exit"):
            payload = ChatInitRequest(visitor_id=_VISITOR, proactive={"trigger": trigger})
            p_block, p_conv, p_open = _init_patches()
            with p_block, p_conv, p_open as opener:
                res = await chat_init(payload, _request_mock(), None)
            assert res.opening is None
            opener.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_its_own_switch_sends_it_back_to_the_form(self, monkeypatch):
        """PROACTIVE_NOTE_ENABLED off: /offer says no (the widget then shows
        the form) and /chat/init writes no opening for it."""
        monkeypatch.setenv("PROACTIVE_NOTE_ENABLED", "false")
        assert proactive.offer(_VISITOR, "note", None) == {
            "show": False, "arm": "off", "trigger": "note", "message": None, "quick_replies": [],
        }
        payload = ChatInitRequest(visitor_id=_VISITOR, proactive={"trigger": "note"})
        p_block, p_conv, p_open = _init_patches()
        with p_block, p_conv, p_open as opener:
            res = await chat_init(payload, _request_mock(), None)
        assert res.opening is None
        opener.assert_not_awaited()

    def test_its_switch_is_on_at_merge(self):
        assert proactive.note_enabled() is True

    @pytest.mark.asyncio
    async def test_never_on_the_support_tunnel(self):
        payload = ChatInitRequest(tunnel="support", visitor_id=_VISITOR, proactive={"trigger": "note"})
        p_block, p_conv, p_open = _init_patches()
        with p_block, p_conv, p_open as opener:
            await chat_init(payload, _request_mock(), None)
        opener.assert_not_awaited()

    def test_the_chat_it_opens_asks_the_email_first(self):
        """Labelled like the card's chat: no form behind it, so the prompt
        asks the email first (get_missing_fields with email_first)."""
        from app.ai.prompts import build_conversational_prompt

        _static, dynamic = build_conversational_prompt(
            tunnel="sales", visitor=VisitorInfo(), lead={"id": "L1", "score": 10},
            entities={"_metadata": {"proactive_trigger": "note"}},
        )
        assert "Still needed: route (origin and destination), email," in dynamic


class _FakeBanditDb:
    """conversations and messages as the bandit reads them: rows by the filters it sends, one
    .range() page at a time, the way PostgREST cuts an answer at its max-rows."""

    def __init__(self, convs, msgs, fail=False):
        self.convs, self.msgs, self.fail = convs, msgs, fail
        self.reads: list[tuple] = []
        self.pages = 0
        self._table = None
        self._ids = None
        self._range = None

    def table(self, name):
        self._table, self._ids, self._range = name, None, None
        return self

    def select(self, cols):
        self.reads.append((self._table, cols))
        return self

    def in_(self, _col, ids):
        self._ids = list(ids)
        return self

    def range(self, lo, hi):
        self._range = (lo, hi)
        return self

    def __getattr__(self, _name):
        # eq, not_, is_, gte, order: the filters are pinned by the test, not applied here.
        return lambda *a, **k: self

    @property
    def not_(self):
        return self

    def execute(self):
        if self.fail:
            raise RuntimeError("database down")
        self.pages += 1
        rows = list(self.convs) if self._table == "conversations" else [
            m for m in self.msgs if m.get("conversation_id") in (self._ids or [])
        ]
        if self._range is not None:
            lo, hi = self._range
            rows = rows[lo:hi + 1]
        return MagicMock(data=rows)


class TestNoteBandit:
    """Owner, 17 Nov: the tapped note's first question asked another way, tried
    as a bandit. None of the 12 note chats by 17 Nov left a contact; with no
    destination on the page, 7 of the 7 the bot carried alone stopped at
    "where and when"."""

    def test_places_asks_where_with_buttons(self):
        text, replies = proactive.compose("note", None, "bbc", "places")
        assert text == (
            "Hi, I'm Skye from BuyBusinessClass. Where are you thinking of flying? "
            "Tap one or type a city, and an agent will check business class fares for you."
        )
        assert replies == ["Europe", "Asia", "Somewhere else", "I have a question"]
        # "open" is the note as before.
        assert proactive.compose("note", None, "bbc", "open") == proactive.compose("note", None, "bbc")

    @pytest.mark.parametrize("trip", [
        _kayak_trip(), TripContext(destination_code="LHR"),
        TripContext(destination_name="Seoul", depart_date=_in(30).isoformat()),
    ])
    def test_a_named_destination_ignores_the_variant(self, trip):
        """The page said where: the opening says it back and asks nothing about where."""
        for variant in ("places", "open", "evil"):
            assert proactive.compose("note", trip, "bbc", variant) == proactive.compose("note", trip, "bbc")
        assert proactive.note_variant(trip) is None
        assert proactive.applied_variant("note", trip, "places") is None

    @pytest.mark.parametrize("trigger", ["kayak", "quote", "reader", "exit"])
    def test_only_the_note_has_variants(self, trigger):
        assert proactive.compose(trigger, None, "bbc", "places") == proactive.compose(trigger, None, "bbc")
        assert proactive.applied_variant(trigger, None, "places") is None

    def test_places_keeps_the_openings_rules(self):
        """Only an agent checks fares; no time, no price; never "where are you
        flying from" (ADR 11); the brand of the site."""
        for site, brand in (("bbc", "BuyBusinessClass"), ("bct", "Business Class Tickets")):
            text, replies = proactive.compose("note", None, site, "places")
            assert text.startswith(f"Hi, I'm Skye from {brand}.")
            lowered = text.lower()
            assert not re.search(r"\bI(?:'ll| will)? (?:check|pull|find|get)\b", text), text
            assert "where are you flying" not in lowered and "$" not in text and "within" not in lowered
            assert "check fares" not in " ".join(replies).lower() and "Not now" not in replies

    def test_the_offer_carries_the_variant_only_when_it_shaped_the_words(self, monkeypatch):
        monkeypatch.setattr(note_bandit, "choose", lambda *a, **k: "places")
        out = proactive.offer(_VISITOR, "note", None, "bct")
        assert out["variant"] == "places"
        assert (out["message"], out["quick_replies"]) == proactive.compose("note", None, "bct", "places")
        assert "variant" not in proactive.offer(_VISITOR, "note", _kayak_trip(), "bbc")
        # The moments have none.
        _switch_on(monkeypatch, percent=100)
        assert "variant" not in proactive.offer(_VISITOR, "reader", None)

    def test_half_and_half_until_each_way_has_its_chats(self):
        import random as _random

        rng = _random.Random(7)
        few = {"open": (note_bandit.MIN_CHATS - 1, 0), "places": (500, 450)}
        picks = [note_bandit.choose(few, rng) for _ in range(400)]
        assert 150 < picks.count("places") < 250
        # Nothing read yet, or counts that are not counts: half and half too.
        for counts in (None, {}, {"open": "x", "places": (1, 2, 3)}):
            picks = [note_bandit.choose(counts if counts is not None else {}, rng) for _ in range(400)]
            assert 150 < picks.count("open") < 250

    def test_the_better_way_gets_most_chats_and_the_other_is_still_tried(self):
        import random as _random

        rng = _random.Random(11)
        counts = {"open": (40, 4), "places": (40, 20)}
        picks = [note_bandit.choose(counts, rng) for _ in range(1000)]
        assert picks.count("places") > 950
        # Even evidence: both keep coming.
        even = {"open": (40, 10), "places": (40, 10)}
        picks = [note_bandit.choose(even, rng) for _ in range(1000)]
        assert 350 < picks.count("places") < 650

    def test_only_known_variants_pass(self):
        assert [note_bandit.known(v) for v in ("open", "places")] == ["open", "places"]
        for bad in (None, "", "Places", "evil", 3, ["open"]):
            assert note_bandit.known(bad) is None
        assert ChatInitRequest(proactive={"trigger": "note", "variant": "evil"}).proactive.variant is None
        assert ChatInitRequest(proactive={"trigger": "note", "variant": "places"}).proactive.variant == "places"
        # An unknown variant never costs the visitor the chat (no 422) and never the opening.
        assert ChatInitRequest(proactive={"trigger": "note", "variant": {"x": 1}}).proactive.trigger == "note"

    def test_the_variant_is_written_with_the_chat(self):
        meta = proactive.init_metadata("note", None, "places")
        assert meta["proactive_variant"] == "places"
        assert "proactive_variant" not in proactive.init_metadata("note", None, "evil")
        assert "proactive_variant" not in proactive.init_metadata("kayak", _kayak_trip())

    @pytest.mark.asyncio
    async def test_the_opening_is_the_offers_words_and_the_chat_counts_for_its_way(self):
        p_count, p_add, p_meta, p_seed = _open_patches()
        with p_count, p_add as add, p_meta as meta, p_seed:
            await proactive.open_conversation(_CONV_ID, "note", None, "bbc", "places")
        assert add.await_args.args[2] == proactive.compose("note", None, "bbc", "places")[0]
        assert meta.await_args.args[1]["proactive_variant"] == "places"

    @pytest.mark.asyncio
    async def test_a_variant_that_did_not_shape_the_words_is_not_counted(self):
        trip = _kayak_trip()
        p_count, p_add, p_meta, p_seed = _open_patches()
        with p_count, p_add as add, p_meta as meta, p_seed:
            await proactive.open_conversation(_CONV_ID, "note", trip, "bbc", "places")
        assert add.await_args.args[2] == proactive.compose("note", trip, "bbc")[0]
        assert "proactive_variant" not in meta.await_args.args[1]

    @pytest.mark.asyncio
    async def test_init_hands_the_variant_to_the_opening(self):
        for sent, got in (("places", "places"), ("evil", None)):
            payload = ChatInitRequest(visitor_id=_VISITOR, proactive={"trigger": "note", "variant": sent})
            p_block, p_conv, p_open = _init_patches()
            with p_block, p_conv, p_open as opener:
                await chat_init(payload, _request_mock(), None)
            assert opener.await_args.args[4] == got

    @pytest.mark.asyncio
    async def test_the_offer_reads_the_counts_only_for_the_note_and_never_waits(self):
        await proactive_offer(ProactiveOfferRequest(visitor_id=_VISITOR, trigger="note"), None)
        note_bandit.refresh_soon.assert_called_once_with()
        note_bandit.refresh_soon.reset_mock()
        await proactive_offer(ProactiveOfferRequest(visitor_id=_VISITOR, trigger="kayak"), None)
        note_bandit.refresh_soon.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_counts_are_chats_and_second_messages_per_way(self):
        convs = [
            {"id": "c1", "proactive_variant": "places"},
            {"id": "c2", "proactive_variant": "places"},
            {"id": "c3", "proactive_variant": "open"},
            {"id": "c4", "proactive_variant": "evil"},   # not ours: not counted
            {"id": 5, "proactive_variant": "open"},       # not an id: not counted
            "junk",
        ]
        msgs = [
            {"conversation_id": "c1"}, {"conversation_id": "c1"},  # answered Alex again
            {"conversation_id": "c2"},                             # stopped after the first
            {"conversation_id": "c3"}, {"conversation_id": "c3"}, {"conversation_id": "c3"},
            {"conversation_id": "c9"},                             # another chat
        ]
        fake = _FakeBanditDb(convs, msgs)
        with patch("app.db.supabase.get_client", return_value=fake), \
                patch("app.db.supabase._run_sync", new=_plain_run_sync):
            counts = await note_bandit._read_counts()
        assert counts == {"open": (1, 1), "places": (2, 1)}
        # Only how many messages each visitor sent, never what: no content column is read.
        assert all("content" not in cols for _t, cols in fake.reads)

    @pytest.mark.asyncio
    async def test_a_second_message_past_the_servers_page_still_counts(self, monkeypatch):
        """CodeRabbit #267: one answer is cut at PostgREST's max-rows; a visitor whose
        second message fell past the cut counted as one who stopped. Read page by page."""
        import app.db.supabase as db_mod

        monkeypatch.setattr(db_mod, "_PAGE", 2)
        convs = [{"id": "c1", "proactive_variant": "places"}, {"id": "c2", "proactive_variant": "open"},
                 {"id": "c3", "proactive_variant": "open"}]
        # The first page holds only c2's and c3's single messages: c1's two come after the cut.
        msgs = [{"conversation_id": "c2"}, {"conversation_id": "c3"},
                {"conversation_id": "c1"}, {"conversation_id": "c1"}, {"conversation_id": "c3"}]
        fake = _FakeBanditDb(convs, msgs)
        with patch("app.db.supabase.get_client", return_value=fake), \
                patch("app.db.supabase._run_sync", new=_plain_run_sync):
            counts = await note_bandit._read_counts()
        assert counts == {"open": (2, 1), "places": (1, 1)}
        assert fake.pages > 2

    @pytest.mark.asyncio
    async def test_a_failed_read_keeps_the_last_counts_and_waits_the_ttl(self, caplog):
        note_bandit._STATS["counts"] = {"open": (30, 3), "places": (30, 9)}
        with patch("app.db.supabase.get_client", return_value=_FakeBanditDb([], [], fail=True)), \
                patch("app.db.supabase._run_sync", new=_plain_run_sync), \
                caplog.at_level(logging.WARNING, logger="app.services.note_bandit"):
            await note_bandit._refresh()
        assert note_bandit.counts() == {"open": (30, 3), "places": (30, 9)}
        assert note_bandit._STATS["at"] is not None
        assert "counts not read (RuntimeError: database down)" in caplog.text
        assert note_bandit.NOTE_BANDIT_HEALTH["read_failures"] == 1

    @pytest.mark.asyncio
    async def test_health_shows_how_the_bandit_reads_and_what_it_counts(self, monkeypatch):
        from app.api.health import health_detail

        async def _read():
            return {"open": (25, 5), "places": (24, 11)}

        monkeypatch.setattr(note_bandit, "_read_counts", _read)
        await note_bandit._refresh()
        with patch("app.api.health.get_scheduler_health", return_value={}), \
             patch("app.api.health.supervisor_columns_status", return_value=True), \
             patch("app.api.health.settings") as s:
            s.debug = False
            payload = await health_detail()
        shown = payload["note_bandit"]
        assert set(shown) == {"reads", "read_failures", "last_read_at", "counts"}
        assert shown["reads"] == 1 and shown["read_failures"] == 0 and shown["last_read_at"]
        assert shown["counts"] == {"open": [25, 5], "places": [24, 11]}


class TestNoteBanditRefresh:
    """refresh_soon itself (the other classes replace it with a mock)."""

    @pytest.fixture(autouse=True)
    def _real_refresh(self, monkeypatch):
        monkeypatch.setattr(note_bandit, "refresh_soon", _REAL_REFRESH_SOON)

    @pytest.mark.asyncio
    async def test_one_read_at_a_time_and_none_while_fresh(self, monkeypatch):
        import asyncio

        reads = []

        async def _read():
            reads.append(1)
            await asyncio.sleep(0)
            return {"open": (1, 0), "places": (1, 1)}

        monkeypatch.setattr(note_bandit, "_read_counts", _read)
        note_bandit.refresh_soon()
        note_bandit.refresh_soon()          # the first read is still running
        await note_bandit._STATS["task"]
        assert reads == [1] and note_bandit.counts() == {"open": (1, 0), "places": (1, 1)}
        note_bandit.refresh_soon()          # fresh: no read
        assert reads == [1]

    def test_without_a_running_loop_it_does_nothing(self):
        note_bandit.refresh_soon()
        assert note_bandit._STATS["task"] is None


_REAL_REFRESH_SOON = note_bandit.refresh_soon


# ══════════════════════════════════════════════════════════════
# 4. The opening: written only on a chat that has no messages
# ══════════════════════════════════════════════════════════════

def _open_patches(msg_count=0, stored=None):
    return (
        patch("app.db.supabase.count_messages", new=AsyncMock(return_value=msg_count)),
        patch(
            "app.services.conversation_service.add_message",
            new=AsyncMock(return_value=stored if stored is not None else {
                "id": "m1", "content": "stored words", "created_at": "2026-11-15T03:00:00.123456+00:00",
            }),
        ),
        patch("app.db.supabase._merge_conv_metadata", new=AsyncMock()),
        patch("app.services.proactive.seed_lead", new=AsyncMock()),
    )


class TestOpenConversation:
    @pytest.mark.asyncio
    async def test_empty_chat_gets_opening_label_and_seed(self):
        trip = _kayak_trip()
        p_count, p_add, p_meta, p_seed = _open_patches()
        with p_count, p_add as add, p_meta as meta, p_seed as seed:
            out = await proactive.open_conversation(_CONV_ID, "kayak", trip)

        # What the output guard stored, not the raw text, and when: the widget
        # polls after it so the opening is not drawn twice.
        assert out == {"content": "stored words", "created_at": "2026-11-15T03:00:00.123456+00:00"}
        add.assert_awaited_once()
        args, kwargs = add.await_args
        assert args[:3] == (_CONV_ID, "ai", proactive.compose("kayak", trip)[0])
        assert kwargs == {"model_used": "proactive_template", "cost": 0.0}
        meta.assert_awaited_once()
        written = meta.await_args.args[1]
        assert written["proactive_trigger"] == "kayak" and written["proactive_at"]
        assert written["proactive_trip"]["destination_code"] == "ICN"
        seed.assert_awaited_once_with(_CONV_ID, trip)
        assert proactive.PROACTIVE_HEALTH["opened"] == 1

    @pytest.mark.asyncio
    async def test_the_opening_names_the_brand_of_the_site(self):
        p_count, p_add, p_meta, p_seed = _open_patches()
        with p_count, p_add as add, p_meta, p_seed:
            await proactive.open_conversation(_CONV_ID, "reader", None, "bct")
        assert add.await_args.args[2] == proactive.compose("reader", None, "bct")[0]
        assert add.await_args.args[2].startswith("Hi, I'm Skye from Business Class Tickets.")

    @pytest.mark.asyncio
    async def test_a_chat_with_messages_is_left_alone(self):
        p_count, p_add, p_meta, p_seed = _open_patches(msg_count=3)
        with p_count, p_add as add, p_meta as meta, p_seed as seed:
            assert await proactive.open_conversation(_CONV_ID, "kayak", _kayak_trip()) is None
        add.assert_not_awaited()
        meta.assert_not_awaited()  # no proactive label on a chat the card did not open
        seed.assert_not_awaited()
        assert proactive.PROACTIVE_HEALTH["opened"] == 0

    @pytest.mark.asyncio
    async def test_an_opening_not_saved_is_a_plain_chat(self, caplog):
        # CodeRabbit #255: db.add_message returns None when the insert fails.
        # Nothing may then say the opening was shown: no text back, no label,
        # no page trip, no "opened".
        p_count, p_add, p_meta, p_seed = _open_patches()
        with p_count, patch("app.services.conversation_service.add_message", new=AsyncMock(return_value=None)), \
             p_meta as meta, p_seed as seed, caplog.at_level(logging.ERROR):
            assert await proactive.open_conversation(_CONV_ID, "kayak", _kayak_trip()) is None
        meta.assert_not_awaited()
        seed.assert_not_awaited()
        assert proactive.PROACTIVE_HEALTH["opened"] == 0
        assert proactive.PROACTIVE_HEALTH["open_failures"] == 1
        assert "proactive opening not saved" in caplog.text

    @pytest.mark.asyncio
    async def test_no_trip_no_seed(self):
        p_count, p_add, p_meta, p_seed = _open_patches(stored={})
        with p_count, p_add, p_meta as meta, p_seed as seed:
            out = await proactive.open_conversation(_CONV_ID, "reader", None)
        # Nothing came back from the write: the composed words, no cursor.
        assert out == {"content": proactive.compose("reader", None)[0], "created_at": None}
        assert "proactive_trip" not in meta.await_args.args[1]
        seed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_init_that_lost_the_claim_writes_nothing_and_hands_back_the_opening(self):
        """CodeRabbit #255: two /chat/init at once both counted 0 messages and
        both wrote an opening. The one that lost the claim writes nothing —
        no message, label or seed — and returns the stored opening, so its
        widget moves the poll cursor past it all the same."""
        stored = {"content": "the winner's words", "created_at": "2026-11-16T09:00:00.000001+00:00"}
        p_count, p_add, p_meta, p_seed = _open_patches()
        with p_count, p_add as add, p_meta as meta, p_seed as seed, \
             patch.object(proactive, "_claim_opening", new=AsyncMock(return_value=False)), \
             patch.object(proactive, "_stored_opening", new=AsyncMock(return_value=stored)) as look:
            out = await proactive.open_conversation(_CONV_ID, "kayak", _kayak_trip())
        assert out == stored
        look.assert_awaited_once_with(_CONV_ID)
        add.assert_not_awaited()
        meta.assert_not_awaited()
        seed.assert_not_awaited()
        assert proactive.PROACTIVE_HEALTH["opened"] == 0
        assert proactive.PROACTIVE_HEALTH["open_failures"] == 0

    @pytest.mark.asyncio
    async def test_a_claim_that_could_not_be_made_still_writes_the_opening(self):
        """A broken claim (None) is today's behaviour, not a lost opening."""
        p_count, p_add, p_meta, p_seed = _open_patches()
        with p_count, p_add as add, p_meta, p_seed, \
             patch.object(proactive, "_claim_opening", new=AsyncMock(return_value=None)):
            out = await proactive.open_conversation(_CONV_ID, "kayak", _kayak_trip())
        add.assert_awaited_once()
        assert out["content"] == "stored words"
        assert proactive.PROACTIVE_HEALTH["opened"] == 1

    @pytest.mark.asyncio
    async def test_the_claim_comes_after_the_message_count(self):
        """A chat with messages is left alone without touching the claim."""
        p_count, p_add, p_meta, p_seed = _open_patches(msg_count=2)
        claim = AsyncMock(return_value=True)
        with p_count, p_add, p_meta, p_seed, patch.object(proactive, "_claim_opening", new=claim):
            assert await proactive.open_conversation(_CONV_ID, "kayak", _kayak_trip()) is None
        claim.assert_not_awaited()


class _FakeConversations:
    """conversations, as Postgres runs one conditional UPDATE: the row goes to
    the first caller only; after it the flag is set and the WHERE matches nothing."""

    def __init__(self, metadata=None):
        self.metadata = dict(metadata or {})
        self.updates: list[dict] = []
        self.where: list[tuple] = []
        self._op = None

    def table(self, _name):
        return self

    def select(self, *_a):
        self._op = "select"
        return self

    def update(self, payload):
        self._op = "update"
        self.updates.append(payload)
        return self

    def eq(self, *_a):
        return self

    def is_(self, column, value):
        self.where.append((column, value))
        return self

    def single(self):
        return self

    def execute(self):
        if self._op == "select":
            return MagicMock(data={"metadata": dict(self.metadata)})
        if self.metadata.get(proactive.OPENING_CLAIM_KEY):
            return MagicMock(data=[])
        self.metadata = dict(self.updates[-1]["metadata"])
        return MagicMock(data=[{"id": _CONV_ID}])


async def _yielding_run_sync(fn, *_a, **_k):
    """The thread hop of the real _run_sync: other requests run in between."""
    import asyncio

    await asyncio.sleep(0)
    return fn()


async def _plain_run_sync(fn, *_a, **_k):
    return fn()


class TestOpeningClaim:
    @pytest.mark.asyncio
    async def test_two_inits_at_once_one_wins(self):
        """Both read the metadata before either writes — the race the message
        count lost. The conditional UPDATE leaves one winner."""
        import asyncio

        fake = _FakeConversations({"site": "bbc"})
        with patch("app.db.supabase.get_client", return_value=fake), \
             patch("app.db.supabase._run_sync", new=_yielding_run_sync):
            results = await asyncio.gather(_REAL_CLAIM_OPENING(_CONV_ID), _REAL_CLAIM_OPENING(_CONV_ID))
        assert sorted(results) == [False, True]
        assert len(fake.updates) == 2, "both passed the read: the UPDATE decided"
        assert fake.where == [(f"metadata->>{proactive.OPENING_CLAIM_KEY}", "null")] * 2

    @pytest.mark.asyncio
    async def test_a_claimed_chat_is_lost_without_an_update(self):
        fake = _FakeConversations({proactive.OPENING_CLAIM_KEY: "2026-11-16T09:00:00+00:00"})
        with patch("app.db.supabase.get_client", return_value=fake), \
             patch("app.db.supabase._run_sync", new=_yielding_run_sync):
            assert await _REAL_CLAIM_OPENING(_CONV_ID) is False
        assert fake.updates == []

    @pytest.mark.asyncio
    async def test_the_claim_keeps_the_metadata_it_read(self):
        fake = _FakeConversations({"site": "bct", "utm_source": "kayak"})
        with patch("app.db.supabase.get_client", return_value=fake), \
             patch("app.db.supabase._run_sync", new=_yielding_run_sync):
            assert await _REAL_CLAIM_OPENING(_CONV_ID) is True
        written = fake.updates[0]["metadata"]
        assert written["site"] == "bct" and written["utm_source"] == "kayak"
        assert written[proactive.OPENING_CLAIM_KEY]

    @pytest.mark.asyncio
    async def test_a_broken_claim_says_so_and_returns_none(self, caplog):
        with patch("app.db.supabase.get_client", side_effect=RuntimeError("db down: a@b.co")), \
             caplog.at_level(logging.WARNING):
            assert await _REAL_CLAIM_OPENING(_CONV_ID) is None
        assert "proactive opening claim failed (RuntimeError)" in caplog.text
        assert "a@b.co" not in caplog.text

    @pytest.mark.asyncio
    async def test_the_insert_is_not_retried(self):
        """A conditional UPDATE re-run after a dropped connection would lose a
        claim it had won: idempotent=False, like the fallback-notice claim."""
        calls = []

        async def _record(fn, *a, **k):
            calls.append(k.get("idempotent", True))
            return fn()

        fake = _FakeConversations()
        with patch("app.db.supabase.get_client", return_value=fake), \
             patch("app.db.supabase._run_sync", new=_record):
            assert await _REAL_CLAIM_OPENING(_CONV_ID) is True
        assert calls == [True, False]


class _FakeMessages:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    def table(self, _name):
        return self

    def select(self, *_a):
        return self

    def eq(self, *_a):
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a):
        return self

    def execute(self):
        self.calls += 1
        return MagicMock(data=self.answers.pop(0) if self.answers else [])


class TestStoredOpening:
    _ROW = {"content": "Hi, I'm Alex", "created_at": "2026-11-16T09:00:00.000001+00:00", "model_used": "proactive_template"}

    @pytest.mark.asyncio
    async def test_the_winners_opening_once_it_is_written(self):
        fake = _FakeMessages([], [self._ROW])
        with patch("app.db.supabase.get_client", return_value=fake), \
             patch("app.db.supabase._run_sync", new=_plain_run_sync), \
             patch("asyncio.sleep", new=AsyncMock()) as nap:
            out = await _REAL_STORED_OPENING(_CONV_ID)
        assert out == {"content": "Hi, I'm Alex", "created_at": "2026-11-16T09:00:00.000001+00:00"}
        assert fake.calls == 2
        nap.assert_awaited_once_with(0.25)

    @pytest.mark.asyncio
    async def test_another_first_reply_is_no_opening(self):
        fake = _FakeMessages(*([{**self._ROW, "model_used": "claude-sonnet-4-6"}],) * 3)
        with patch("app.db.supabase.get_client", return_value=fake), \
             patch("app.db.supabase._run_sync", new=_plain_run_sync), \
             patch("asyncio.sleep", new=AsyncMock()):
            assert await _REAL_STORED_OPENING(_CONV_ID) is None
        assert fake.calls == 3

    @pytest.mark.asyncio
    async def test_a_failed_read_is_none(self, caplog):
        with patch("app.db.supabase.get_client", side_effect=RuntimeError("down")), \
             caplog.at_level(logging.WARNING):
            assert await _REAL_STORED_OPENING(_CONV_ID) is None
        assert "stored proactive opening not read (RuntimeError)" in caplog.text


# ══════════════════════════════════════════════════════════════
# 5. The lead seed
# ══════════════════════════════════════════════════════════════

class _Table:
    """Just enough of the supabase query chain for _mark_page_trip."""

    def __init__(self, rows):
        self.rows = rows
        self.updates: list[dict] = []

    def select(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def update(self, payload):
        self.updates.append(payload)
        return self

    def execute(self):
        return MagicMock(data=self.rows)


async def _run_now(fn):
    return fn()


class TestSeedLead:
    @pytest.mark.asyncio
    async def test_the_page_search_lands_on_the_lead(self):
        with patch("app.services.lead_service.ensure_lead", new=AsyncMock(return_value={"id": "L1", "trip_notes": None})) as ensure, \
             patch("app.services.lead_service.update_lead_from_entities", new=AsyncMock()) as upd, \
             patch("app.services.proactive._mark_page_trip", new=AsyncMock()) as mark:
            await proactive.seed_lead(_CONV_ID, _kayak_trip())
        ensure.assert_awaited_once_with(_CONV_ID)
        entities = upd.await_args.args[1]
        assert entities == {
            "origin": "ATL",
            "destination": "ICN",
            "departure_date": _in(30).isoformat(),
            "return_date": _in(60).isoformat(),
            "passengers": 4,
            "_children_count": 0,
            "_infant_count": 0,
            "cabin_class": "first",
        }
        # The page's trip type is not said by the client: never sent, so the
        # writer cannot mark it trip_type_source='client'.
        assert "trip_type" not in entities
        mark.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_premium_economy_search_reaches_the_lead_with_its_route(self):
        """Migration 058: leads_cabin_class_check takes premium_economy, so the page's Premium Economy search is
        written like any cabin, with the route in the same update (the migration runs before this code)."""
        with patch("app.services.lead_service.ensure_lead", new=AsyncMock(return_value={"id": "L1", "trip_notes": {}})), \
             patch("app.services.lead_service.update_lead_from_entities", new=AsyncMock()) as upd, \
             patch("app.services.proactive._mark_page_trip", new=AsyncMock()):
            await proactive.seed_lead(_CONV_ID, _kayak_trip(cabin="premium_economy"))
        entities = upd.await_args.args[1]
        assert entities["cabin_class"] == "premium_economy" and entities["destination"] == "ICN"

    @pytest.mark.asyncio
    async def test_a_cabin_the_table_never_takes_stays_off_the_lead(self):
        """The branch not taken: a cabin outside leads_cabin_class_check would refuse the whole update."""
        trip = _kayak_trip()
        object.__setattr__(trip, "cabin", "mixed_up")
        with patch("app.services.lead_service.ensure_lead", new=AsyncMock(return_value={"id": "L1", "trip_notes": {}})), \
             patch("app.services.lead_service.update_lead_from_entities", new=AsyncMock()) as upd, \
             patch("app.services.proactive._mark_page_trip", new=AsyncMock()):
            await proactive.seed_lead(_CONV_ID, trip)
        entities = upd.await_args.args[1]
        assert "cabin_class" not in entities and entities["destination"] == "ICN"

    @pytest.mark.asyncio
    async def test_without_trip_notes_nothing_is_written_as_the_clients(self):
        # CodeRabbit #255: before migration 040 nothing could mark the route
        # and dates as the page's; written anyway, the prompt and the CRM
        # would take them as said by the client.
        with patch("app.services.lead_service.ensure_lead", new=AsyncMock(return_value={"id": "L1"})), \
             patch("app.services.lead_service.update_lead_from_entities", new=AsyncMock()) as upd, \
             patch("app.services.proactive._mark_page_trip", new=AsyncMock()) as mark:
            await proactive.seed_lead(_CONV_ID, _kayak_trip())
        upd.assert_not_awaited()
        mark.assert_not_awaited()
        assert proactive.PROACTIVE_HEALTH["seed_errors"] == 0

    @pytest.mark.asyncio
    async def test_a_refused_write_is_a_counted_failure_and_the_page_trip_is_still_kept(self, caplog):
        """CodeRabbit #301: the lead refused the page's search (a cabin the table does not take refuses the whole
        update: Premium Economy before migration 058), so the route and the dates are not on it. A failed seed,
        counted and logged by its fields' names; the page's trip is still kept on trip_notes."""
        with patch("app.services.lead_service.ensure_lead", new=AsyncMock(return_value={"id": "L1", "trip_notes": {}})), \
             patch("app.services.lead_service.update_lead_from_entities", new=AsyncMock(return_value=False)), \
             patch("app.services.proactive._mark_page_trip", new=AsyncMock()) as mark, \
             caplog.at_level(logging.ERROR):
            await proactive.seed_lead(_CONV_ID, _kayak_trip(cabin="premium_economy"))
        assert proactive.PROACTIVE_HEALTH["seed_errors"] == 1
        assert proactive.PROACTIVE_HEALTH["last_seed_error_at"]
        mark.assert_awaited_once()
        assert "refused the page's search" in caplog.text and "cabin_class" in caplog.text

    @pytest.mark.asyncio
    async def test_a_write_that_lands_is_no_failure(self):
        # Rule 5: the branch not taken.
        with patch("app.services.lead_service.ensure_lead", new=AsyncMock(return_value={"id": "L1", "trip_notes": {}})), \
             patch("app.services.lead_service.update_lead_from_entities", new=AsyncMock(return_value=True)), \
             patch("app.services.proactive._mark_page_trip", new=AsyncMock()):
            await proactive.seed_lead(_CONV_ID, _kayak_trip())
        assert proactive.PROACTIVE_HEALTH["seed_errors"] == 0

    @pytest.mark.asyncio
    async def test_no_lead_row_is_a_counted_failure(self):
        with patch("app.services.lead_service.ensure_lead", new=AsyncMock(return_value=None)), \
             patch("app.services.lead_service.update_lead_from_entities", new=AsyncMock()) as upd:
            await proactive.seed_lead(_CONV_ID, _kayak_trip())
        upd.assert_not_awaited()
        assert proactive.PROACTIVE_HEALTH["seed_errors"] == 1

    @pytest.mark.asyncio
    async def test_a_failed_seed_is_counted_and_logged_without_pii(self, caplog):
        boom = RuntimeError("duplicate key for jane.doe@example.com +15551234567")
        with patch("app.services.lead_service.ensure_lead", new=AsyncMock(side_effect=boom)), \
             caplog.at_level(logging.INFO):
            await proactive.seed_lead(_CONV_ID, _kayak_trip())  # never raises
        assert proactive.PROACTIVE_HEALTH["seed_errors"] == 1
        assert proactive.PROACTIVE_HEALTH["last_seed_error_at"]
        assert "RuntimeError" in caplog.text
        assert "jane.doe" not in caplog.text and "5551234567" not in caplog.text

    @pytest.mark.asyncio
    async def test_page_trip_is_written_unconfirmed_and_keeps_other_notes(self):
        table = _Table([{"id": "L1", "trip_notes": {"legs": ["kept"], "trip_type_source": "client"}}])
        client = MagicMock(table=MagicMock(return_value=table))
        with patch("app.db.supabase.get_client", return_value=client), \
             patch("app.db.supabase._run_sync", new=_run_now):
            await proactive._mark_page_trip(_CONV_ID, _kayak_trip())
        notes = table.updates[0]["trip_notes"]
        assert notes["legs"] == ["kept"]
        assert notes["trip_type_source"] == "client"  # never downgraded
        assert notes["page_trip"]["confirmed"] is False
        assert notes["page_trip"]["destination_code"] == "ICN"
        assert notes["page_trip"]["source"] == "kayak"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["all_landed", "refused", "page_said_business", "premium_economy",
                                      "premium_economy_landed"])
    async def test_the_page_trip_records_what_the_seed_wrote(self, case):
        row, trip, landed = {
            # The whole seed landed, the search's trip type with the record (_seeds_trip_type).
            "all_landed": (
                {"origin_code": "ATL", "destination_code": "ICN", "departure_date": _in(30).isoformat(),
                 "return_date": _in(60).isoformat(), "passengers": 4, "cabin_class": "first"},
                _kayak_trip(), _ALL_SEEDED + ["trip_type"],
            ),
            # The update was refused (logged by the writer, not raised): the lead is as new, but for the trip type,
            # which goes in the record's own write.
            "refused": ({"cabin_class": "business"}, _kayak_trip(), ["trip_type"]),
            # The page said Business: the lead says the same, written or not.
            "page_said_business": (
                {"cabin_class": "business"}, TripContext(destination_name="Paris", cabin="business"), ["cabin_class"],
            ),
            # A Premium Economy cabin that did not land (the lead kept its default): not among what landed.
            "premium_economy": (
                {"destination_code": "ICN", "cabin_class": "business"},
                TripContext(destination_code="ICN", cabin="premium_economy"), ["destination_code"],
            ),
            # Migration 058: it lands like any cabin.
            "premium_economy_landed": (
                {"destination_code": "ICN", "cabin_class": "premium_economy"},
                TripContext(destination_code="ICN", cabin="premium_economy"), ["destination_code", "cabin_class"],
            ),
        }[case]
        table = _Table([{"id": "L1", "trip_notes": {}, **row}])
        client = MagicMock(table=MagicMock(return_value=table))
        with patch("app.db.supabase.get_client", return_value=client), \
             patch("app.db.supabase._run_sync", new=_run_now):
            await proactive._mark_page_trip(_CONV_ID, trip)
        assert table.updates[0]["trip_notes"]["page_trip"]["landed"] == landed

    @pytest.mark.asyncio
    async def test_no_trip_notes_column_no_write(self):
        table = _Table([{"id": "L1"}])  # migration 040 not applied
        client = MagicMock(table=MagicMock(return_value=table))
        with patch("app.db.supabase.get_client", return_value=client), \
             patch("app.db.supabase._run_sync", new=_run_now):
            await proactive._mark_page_trip(_CONV_ID, _kayak_trip())
        assert table.updates == []


class TestPageTripType:
    """#4006 (1 Dec 2026): a one-way Kayak search, an opening that said one-way, and a lead and a CRM with a round
    trip and no return (the column's default). 41 chats from a one-way search between 16 Nov and 1 Dec, 22 of them
    in the CRM. The search's trip type goes on the lead with the page's record, never as the client's."""

    @staticmethod
    async def _mark(trip: TripContext, row: Optional[dict] = None) -> dict:
        table = _Table([{"id": "L1", "trip_type": "round_trip", "trip_notes": {}, **(row or {})}])
        client = MagicMock(table=MagicMock(return_value=table))
        with patch("app.db.supabase.get_client", return_value=client), \
             patch("app.db.supabase._run_sync", new=_run_now):
            await proactive._mark_page_trip(_CONV_ID, trip)
        assert len(table.updates) == 1, "the trip type and the record go in one write"
        return table.updates[0]

    @pytest.mark.asyncio
    async def test_a_one_way_search_is_a_one_way_lead(self):
        update = await self._mark(_kayak_trip(return_date=None, trip_type="one_way"))
        assert update["trip_type"] == "one_way"
        assert "trip_type" in update["trip_notes"]["page_trip"]["landed"]
        # Not the client's: the slot policy still counts it as unanswered until they say it.
        assert "trip_type_source" not in update["trip_notes"]

    @pytest.mark.asyncio
    async def test_the_sites_own_search_too(self):
        update = await self._mark(TripContext(source="search", origin_code="JFK", destination_code="LHR",
                                              trip_type="one_way"))
        assert update["trip_type"] == "one_way"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("trip,row", [
        # A page the trip is only about (a route page, its title): its trip type is no search of the client's.
        (TripContext(source="route_page", destination_name="Paris", trip_type="one_way"), None),
        (TripContext(source="title", destination_code="CDG", trip_type="one_way"), None),
        # The client said a trip type already: theirs stays.
        (None, {"trip_notes": {"trip_type_source": "client"}}),
        # The page said none.
        (TripContext(source="kayak", origin_code="ATL", destination_code="ICN"), None),
    ])
    async def test_control_no_trip_type_written(self, trip, row):
        trip = trip or _kayak_trip(return_date=None, trip_type="one_way")
        update = await self._mark(trip, row)
        assert "trip_type" not in update
        assert "trip_type" not in update["trip_notes"]["page_trip"]["landed"]

    @pytest.mark.asyncio
    async def test_the_read_and_the_write_hold_the_lead_s_lock(self):
        """CodeRabbit #305: a trip type the client said between the seed's read and its write was put back to the
        page's. The read, the guard and the write run under the lock every lead writer takes."""
        events: list[str] = []

        class _Lock:
            async def acquire(self):
                events.append("acquire")
                return True

            def release(self):
                events.append("release")

        table = _Table([{"id": "L1", "trip_type": "round_trip", "trip_notes": {}}])
        client = MagicMock(table=MagicMock(return_value=table))

        async def _run(fn, *args, **kwargs):
            events.append("db")
            return fn()

        with patch("app.services.lead_service.lead_lock", return_value=_Lock()) as lock, \
             patch("app.db.supabase.get_client", return_value=client), \
             patch("app.db.supabase._run_sync", new=_run):
            await proactive._mark_page_trip(_CONV_ID, _kayak_trip(return_date=None, trip_type="one_way"))
        lock.assert_called_once_with(_CONV_ID)
        assert events == ["acquire", "db", "db", "release"]

    @pytest.mark.asyncio
    async def test_the_lock_is_released_when_the_read_fails(self):
        released: list[bool] = []

        class _Lock:
            async def acquire(self):
                return True

            def release(self):
                released.append(True)

        async def _boom(fn, *args, **kwargs):
            raise RuntimeError("db down")

        with patch("app.services.lead_service.lead_lock", return_value=_Lock()), \
             patch("app.db.supabase.get_client", return_value=MagicMock()), \
             patch("app.db.supabase._run_sync", new=_boom), \
             pytest.raises(RuntimeError):
            await proactive._mark_page_trip(_CONV_ID, _kayak_trip(return_date=None, trip_type="one_way"))
        assert released == [True]

    @pytest.mark.asyncio
    async def test_through_the_seed(self):
        """seed_lead: the route and dates through the lead's writer (never a trip type, which it would mark as the
        client's), the trip type with the page's record."""
        table = _Table([{"id": "L1", "trip_type": "round_trip", "trip_notes": {}}])
        client = MagicMock(table=MagicMock(return_value=table))
        ensured = {"id": "L1", "trip_notes": {}}
        with patch("app.services.lead_service.ensure_lead", new=AsyncMock(return_value=ensured)), \
             patch("app.services.lead_service.update_lead_from_entities", new=AsyncMock(return_value=True)) as upd, \
             patch("app.db.supabase.get_client", return_value=client), \
             patch("app.db.supabase._run_sync", new=_run_now):
            await proactive.seed_lead(_CONV_ID, _kayak_trip(return_date=None, trip_type="one_way"))
        assert "trip_type" not in upd.await_args.args[1]
        assert table.updates[0]["trip_type"] == "one_way"
        assert proactive.PROACTIVE_HEALTH["seed_errors"] == 0

    @staticmethod
    def _one_way_lead(trip_type: str, landed: Optional[list] = None) -> dict:
        trip = _kayak_trip(return_date=None, trip_type="one_way")
        page = {**trip.model_dump(mode="json", exclude_none=True), "confirmed": False}
        if landed is not None:
            page["landed"] = landed
        return {"id": "L1", "origin_code": "ATL", "destination_code": "ICN", "departure_date": _in(30).isoformat(),
                "passengers": 4, "cabin_class": "first", "trip_type": trip_type, "trip_notes": {"page_trip": page}}

    def test_the_page_line_gives_way_when_the_client_makes_it_a_round_trip(self):
        landed = ["origin_code", "destination_code", "departure_date", "passengers", "cabin_class", "trip_type"]
        assert proactive.page_trip_line(self._one_way_lead("one_way", landed)) is not None
        assert proactive.page_trip_line(self._one_way_lead("round_trip", landed)) is None
        assert proactive.page_trip_note(self._one_way_lead("round_trip", landed)) is None

    @pytest.mark.parametrize("landed", [
        ["origin_code", "destination_code", "departure_date", "passengers", "cabin_class"], None])
    def test_a_seed_from_before_keeps_its_page_line(self, landed):
        """Seeded before the trip type was written: the lead holds the column's default, which says nothing."""
        assert proactive.page_trip_line(self._one_way_lead("round_trip", landed)) is not None


# ══════════════════════════════════════════════════════════════
# 6. The prompt: the page's search until the client changes it
# ══════════════════════════════════════════════════════════════

_ALL_SEEDED = ["origin_code", "destination_code", "departure_date", "return_date", "passengers", "cabin_class"]


def _seeded_lead(landed=_ALL_SEEDED, **over) -> dict:
    """A lead the Kayak seed reached. `landed` is what the seed recorded it
    wrote (all of it by default); None: a page trip without the record."""
    trip = _kayak_trip()
    page = {**trip.model_dump(mode="json", exclude_none=True), "confirmed": False}
    if landed is not None:
        page["landed"] = list(landed)
    lead = {
        "id": "L1",
        "score": 20,
        "origin_code": "ATL",
        "destination_code": "ICN",
        "departure_date": _in(30).isoformat(),
        "return_date": _in(60).isoformat(),
        "passengers": 4,
        "cabin_class": "first",
        "trip_notes": {"page_trip": page},
    }
    lead.update(over)
    return lead


class TestPageTripLine:
    def test_shown_while_the_lead_holds_the_page_search(self):
        line = proactive.page_trip_line(_seeded_lead())
        assert line.startswith("From the page (the client's own search, already shown in your opening message): ")
        assert f"Atlanta → Seoul, {_day(_in(30))} – {_day(_in(60))}, 4 adults in First." in line
        assert "the client's words win" in line

    @pytest.mark.parametrize("landed", [[], None])
    @pytest.mark.parametrize("cabin", ["business", None])
    def test_shown_when_the_seed_never_landed(self, cabin, landed):
        # One update writes every seeded field, so a seed that failed left none of them (and recorded
        # none). The cabin stays at the column's default ("business", on every new lead), which says
        # nothing.
        lead = _seeded_lead(landed=landed, origin_code=None, destination_code=None, departure_date=None,
                            return_date=None, passengers=None, cabin_class=cabin)
        assert proactive.page_trip_line(lead) is not None

    def test_a_cabin_the_seed_wrote_then_the_client_set_to_business(self):
        # CodeRabbit #255 (round 2): a route page gave a city (never on the lead) and First (written).
        # The client then said Business, the column's default: the record says the seed wrote the
        # cabin, so Business is the client's and the page's "First" must go.
        page = {"source": "route_page", "destination_name": "Paris", "cabin": "first", "confirmed": False,
                "landed": ["cabin_class"]}
        lead = lambda cabin: {"id": "L1", "cabin_class": cabin, "trip_notes": {"page_trip": dict(page)}}
        assert proactive.page_trip_line(lead("business")) is None
        assert proactive.page_trip_line(lead("first")) is not None

    def test_a_seed_that_never_landed_still_gives_way_to_the_clients_route(self):
        lead = _seeded_lead(landed=[], origin_code=None, destination_code="NRT", departure_date=None,
                            return_date=None, passengers=None, cabin_class="business")
        assert proactive.page_trip_line(lead) is None

    def test_a_route_page_with_only_a_cabin(self):
        # A route page's title gives a city (never written on the lead) and a cabin (written).
        page = {"source": "route_page", "destination_name": "Paris", "cabin": "first", "confirmed": False}
        lead = lambda cabin: {"id": "L1", "cabin_class": cabin, "trip_notes": {"page_trip": dict(page)}}
        assert proactive.page_trip_line(lead("first")) is not None      # the seed wrote First
        assert proactive.page_trip_line(lead("business")) is not None   # the default: the seed never landed
        assert proactive.page_trip_line(lead("economy")) is None        # the client said Economy
        page["cabin"] = "business"
        assert proactive.page_trip_line(lead("business")) is not None
        assert proactive.page_trip_line(lead("economy")) is None

    def test_gone_once_the_client_names_another_destination(self):
        assert proactive.page_trip_line(_seeded_lead(destination_code="NRT")) is None

    def test_gone_once_the_client_moves_the_dates(self):
        assert proactive.page_trip_line(_seeded_lead(departure_date=_in(31).isoformat())) is None

    def test_gone_once_the_client_drops_the_return(self):
        assert proactive.page_trip_line(_seeded_lead(return_date=None)) is None

    def test_gone_once_the_client_changes_the_travellers_or_the_cabin(self):
        # CodeRabbit #255: the line shows "4 adults in First"; a client who
        # said one traveller or Business must not be told it again.
        assert proactive.page_trip_line(_seeded_lead(passengers=1)) is None
        assert proactive.page_trip_line(_seeded_lead(cabin_class="business")) is None

    def test_a_premium_economy_search_on_the_lead_is_no_change(self):
        """Migration 058: the seed wrote premium_economy, the lead holds it, the page's search still stands."""
        lead = _seeded_lead(cabin_class="premium_economy")
        lead["trip_notes"]["page_trip"]["cabin"] = "premium_economy"
        assert "in Premium Economy" in proactive.page_trip_line(lead)

    def test_a_premium_economy_search_that_never_landed_is_no_change(self):
        """A seed refused whole (the table without migration 058) wrote nothing: the page is all there is."""
        lead = _seeded_lead(landed=[], origin_code=None, destination_code=None, departure_date=None,
                            return_date=None, passengers=None, cabin_class="business")
        lead["trip_notes"]["page_trip"]["cabin"] = "premium_economy"
        assert "in Premium Economy" in proactive.page_trip_line(lead)

    def test_the_client_asking_another_cabin_than_the_pages_premium_economy_wins(self):
        lead = _seeded_lead(cabin_class="business")
        lead["trip_notes"]["page_trip"]["cabin"] = "premium_economy"
        assert proactive.page_trip_line(lead) is None

    def test_a_route_page_named_in_words_gives_way_to_the_clients_route(self):
        # CodeRabbit #255: a page trip of "Paris" (a title, no code) stayed in
        # the prompt after the client asked for Tokyo.
        page = {"source": "route_page", "destination_name": "Paris", "confirmed": False}
        lead = {"id": "L1", "trip_notes": {"page_trip": page}}
        assert proactive.page_trip_line(lead).startswith("From the page")
        lead_tokyo = {"id": "L1", "destination_code": "NRT", "trip_notes": {"page_trip": page}}
        assert proactive.page_trip_line(lead_tokyo) is None

    def test_gone_once_confirmed(self):
        lead = _seeded_lead()
        lead["trip_notes"]["page_trip"]["confirmed"] = True
        assert proactive.page_trip_line(lead) is None

    @pytest.mark.parametrize("notes", [None, "x", {}, {"page_trip": "x"}, {"page_trip": {"origin_code": 5}}])
    def test_nothing_readable_no_line(self, notes):
        assert proactive.page_trip_line({"trip_notes": notes}) is None

    def test_no_lead_no_line(self):
        assert proactive.page_trip_line(None) is None


class TestCrmNote:
    """The abandoned-lead job may send a proactive lead before the client
    confirmed the route: the consultant reads where it came from."""

    def test_note_only_while_the_lead_holds_the_page_search(self):
        assert proactive.page_trip_note(_seeded_lead()) == (
            "Route and dates from the Kayak link the client came from, not confirmed in chat"
        )
        assert proactive.page_trip_note(_seeded_lead(destination_code="NRT")) is None
        absent = _seeded_lead(landed=[], origin_code=None, destination_code=None, departure_date=None,
                              return_date=None, passengers=None, cabin_class="business")
        assert proactive.page_trip_note(absent) is None  # nothing of the page on the lead to warn about
        confirmed = _seeded_lead()
        confirmed["trip_notes"]["page_trip"]["confirmed"] = True
        assert proactive.page_trip_note(confirmed) is None
        assert proactive.page_trip_note({"id": "L1"}) is None

    def test_the_note_stays_when_only_the_travellers_or_the_cabin_change(self):
        # CodeRabbit #255 (round 2): the note is about the route and the dates. A client who changed
        # the travellers or the cabin never confirmed those; the prompt's line goes (it repeats the
        # travellers and the cabin), the consultant's warning stays.
        for lead in (_seeded_lead(passengers=1), _seeded_lead(cabin_class="business")):
            assert proactive.page_trip_note(lead) == (
                "Route and dates from the Kayak link the client came from, not confirmed in chat"
            )
            assert proactive.page_trip_line(lead) is None
        # A page trip without the record: the same.
        assert proactive.page_trip_note(_seeded_lead(landed=None, passengers=1)) is not None

    def test_no_note_for_the_route_the_client_gave_after_a_failed_seed(self):
        # The seed wrote nothing; the route on the lead is the client's, even where it matches the page.
        assert proactive.page_trip_note(_seeded_lead(landed=[])) is None

    def test_a_search_on_the_site_names_the_page(self):
        lead = _seeded_lead()
        lead["trip_notes"]["page_trip"]["source"] = "search"
        assert proactive.page_trip_note(lead).startswith("Route and dates from the page ")

    @pytest.mark.asyncio
    async def test_the_abandoned_push_carries_the_note(self):
        from app.services import crm

        conv = {
            "id": _CONV_ID,
            "visitor_name": "Test Client",
            "visitor_email": "client@example.com",
            "visitor_phone": "+12025550147",
            "metadata": {"utm_source": "kayak", "proactive_trigger": "kayak"},
            "visitor_id": _VISITOR,
            "status": "active",
            "mode": "ai",
            "created_at": "2026-11-15T03:00:00+00:00",
        }
        resp = MagicMock(status_code=200, text="")
        resp.json.return_value = {"data": {"id": "R-1"}}
        client = MagicMock(post=AsyncMock(return_value=resp))
        with patch.object(crm, "_get_crm_client", return_value=client), \
             patch.object(crm.settings, "crm_api_url", "https://crm.test"):
            res = await crm.submit_abandoned_to_crm(conv, _seeded_lead(trip_type="round_trip"))
        assert res.success
        assert "not confirmed in chat" in client.post.call_args.kwargs["json"]["chat_context"]


class TestPrompt:
    @pytest.mark.parametrize("site, brand", [("bbc", "Buy Business Class"), ("bct", "Business Class Tickets")])
    def test_the_assistant_is_alex_and_says_it_is_an_ai(self, site, brand):
        """ADR 12: the name the widget's header shows, on every chat, next to
        the rule that it never passes for a human."""
        from app.ai.prompts import build_conversational_prompt

        static, dynamic = build_conversational_prompt(
            tunnel="sales", visitor=VisitorInfo(), lead=None, entities={"site": site},
        )
        prompt = static + dynamic
        assert f"Your name is Skye, the AI Travel Agent of {brand}." in prompt
        # Owner, 16 Nov: the badge in the window's header says AI; Alex says his name and the brand.
        assert 'The chat window shows "Skye" over "Travel Agent", with an "AI" badge on his photo at the top' in prompt
        assert f'say it with the brand ("I\'m Skye from {brand}")' in prompt
        assert "You ARE an AI Travel Agent, never a person." in prompt
        # #301 (the 30 Nov chat): the plain answer, with the name and the brand, and no number or contact ask after it.
        assert f'answer plainly, first: "Yes, I\'m Skye, the AI travel agent at {brand}."' in prompt
        assert "NEVER imply you are a human" in prompt

    @pytest.mark.parametrize("site", ["bbc", "bct"])
    def test_only_a_consultant_checks_fares(self, site):
        """Owner, 17 Nov: the bot cannot give fares, only a person can. Alex
        never says he checks or pulls them ("Happy to get those private fares
        pulled for you" after a tap, 16-17 Nov), and the permission frame
        names the consultant, not him."""
        from app.ai.prompts import build_conversational_prompt

        static, dynamic = build_conversational_prompt(
            tunnel="sales", visitor=VisitorInfo(), lead=None, entities={"site": site},
        )
        prompt = static + dynamic
        assert "3b. NEVER say you check, pull, find or quote fares yourself: you cannot." in prompt
        assert "Only a consultant, a real\nperson, checks fares and sends them." in prompt
        assert "so your consultant can pull the\nright private fares" in prompt
        assert "so I can pull" not in prompt

    def test_proactive_chat_shows_the_page_and_asks_email_first(self):
        from app.ai.prompts import build_conversational_prompt

        _static, dynamic = build_conversational_prompt(
            tunnel="sales",
            visitor=VisitorInfo(),
            lead=_seeded_lead(),
            entities={"_metadata": {"proactive_trigger": "kayak"}},
        )
        assert "From the page (the client's own search" in dynamic
        assert "Still needed: email, name, phone number" in dynamic

    def test_label_alone_still_asks_email_first(self):
        """The client changed the search (no page line): still the chat the
        card opened, so the lightest contact is asked first."""
        from app.ai.prompts import build_conversational_prompt

        _static, dynamic = build_conversational_prompt(
            tunnel="sales",
            visitor=VisitorInfo(),
            lead=_seeded_lead(destination_code="NRT"),
            entities={"_metadata": {"proactive_trigger": "kayak"}},
        )
        assert "From the page" not in dynamic
        assert "Still needed: email, name, phone number" in dynamic

    def test_plain_chat_keeps_todays_order(self):
        from app.ai.prompts import build_conversational_prompt

        lead = _seeded_lead()
        lead.pop("trip_notes")
        _static, dynamic = build_conversational_prompt(tunnel="sales", visitor=VisitorInfo(), lead=lead)
        assert "From the page" not in dynamic
        assert "Still needed: name, email, phone number" in dynamic


class TestMissingFieldsOrder:
    def _lead(self):
        return {
            "origin_code": "ATL", "destination_code": "ICN", "departure_date": _in(30).isoformat(),
            "return_date": _in(60).isoformat(), "passengers": 2,
        }

    def test_default_order(self):
        from app.models.lead import get_missing_fields
        assert get_missing_fields(self._lead(), {}) == ["name", "email", "phone number"]

    def test_email_first(self):
        from app.models.lead import get_missing_fields
        assert get_missing_fields(self._lead(), {"email_first": True}) == ["email", "name", "phone number"]

    def test_email_first_skips_what_is_known(self):
        from app.models.lead import get_missing_fields
        got = get_missing_fields(self._lead(), {"email_first": True, "visitor_email": "x"})
        assert got == ["name", "phone number"]

    def test_email_comes_right_after_the_route(self):
        """16 Nov contact analysis: a client who leaves after giving an email
        can still be helped; the dates and travellers can follow it."""
        from app.models.lead import get_missing_fields
        lead = {"origin_code": "ATL", "destination_code": "ICN"}
        assert get_missing_fields(lead, {"email_first": True}) == [
            "email", "departure date", "number of travelers (adults, children, infants)",
            "name", "phone number",
        ]

    def test_without_a_route_the_route_comes_first_then_the_email(self):
        from app.models.lead import get_missing_fields
        assert get_missing_fields({"destination_code": "LHR"}, {"email_first": True})[:3] == [
            "route (origin and destination)", "email", "departure date",
        ]

    def test_the_email_is_asked_once(self):
        from app.models.lead import get_missing_fields
        got = get_missing_fields({"origin_code": "ATL", "destination_code": "ICN"}, {"email_first": True})
        assert got.count("email") == 1

    def test_a_form_chat_and_the_crm_keep_their_order(self):
        from app.models.lead import get_missing_fields
        lead = {"origin_code": "ATL", "destination_code": "ICN"}
        assert get_missing_fields(lead, {})[-3:] == ["name", "email", "phone number"]
        crm = get_missing_fields(lead, {"email_first": True}, for_crm=True)
        assert crm == ["number of travelers (how many passengers?)", "departure date", "email", "name", "phone number"]


# ══════════════════════════════════════════════════════════════
# 7. /chat/init with `proactive`
# ══════════════════════════════════════════════════════════════

def _request_mock() -> MagicMock:
    req = MagicMock()
    req.headers = {}
    req.client = MagicMock(host="127.0.0.1")
    return req


def _init_patches(open_side_effect=None):
    return (
        patch("app.api.chat.is_blocked", new=AsyncMock(return_value=False)),
        patch(
            "app.services.conversation_service.get_or_create_conversation",
            new=AsyncMock(return_value={"id": _CONV_ID}),
        ),
        patch(
            "app.services.proactive.open_conversation",
            new=AsyncMock(
                return_value={"content": "the opening", "created_at": "2026-11-15T03:00:00+00:00"},
                side_effect=open_side_effect,
            ),
        ),
    )


class TestChatInit:
    @pytest.mark.asyncio
    async def test_the_card_answer_opens_the_chat_with_the_opening(self, monkeypatch):
        _switch_on(monkeypatch)
        trip = _kayak_trip()
        payload = ChatInitRequest(visitor_id=_VISITOR, trip=trip.model_dump(mode="json"), proactive={"trigger": "kayak"})
        p_block, p_conv, p_open = _init_patches()
        with p_block, p_conv as conv, p_open as opener:
            res = await chat_init(payload, _request_mock(), None)
        assert res.conversation_id == _CONV_ID and res.opening == "the opening"
        assert res.opening_at == "2026-11-15T03:00:00+00:00"
        args = opener.await_args.args
        assert args[0] == _CONV_ID and args[1] == "kayak" and args[2].destination_code == "ICN"
        assert args[3] is None  # no site in the metadata: the opening speaks for BBC
        # The label is written with the opening, not at creation: a reused
        # chat must not be labelled proactive (first-touch metadata merge).
        created_meta = conv.await_args.kwargs["metadata"] or {}
        assert not any(k.startswith("proactive") for k in created_meta)

    @pytest.mark.parametrize("sent, expected", [("bct", "bct"), ("bbc", "bbc"), ("evil.example", None)])
    @pytest.mark.asyncio
    async def test_the_opening_gets_the_validated_site(self, monkeypatch, sent, expected):
        """The same brand the card named at /offer, as the metadata allowlist
        validated it: an unknown site never reaches the words."""
        _switch_on(monkeypatch)
        payload = ChatInitRequest(visitor_id=_VISITOR, metadata={"site": sent}, proactive={"trigger": "exit"})
        p_block, p_conv, p_open = _init_patches()
        with p_block, p_conv, p_open as opener:
            await chat_init(payload, _request_mock(), None)
        assert opener.await_args.args[3] == expected

    @pytest.mark.asyncio
    async def test_off_means_a_plain_chat(self):
        payload = ChatInitRequest(visitor_id=_VISITOR, proactive={"trigger": "kayak"})
        p_block, p_conv, p_open = _init_patches()
        with p_block, p_conv, p_open as opener:
            res = await chat_init(payload, _request_mock(), None)
        assert res.conversation_id == _CONV_ID and res.opening is None
        opener.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_support_tunnel_is_never_proactive(self, monkeypatch):
        _switch_on(monkeypatch)
        payload = ChatInitRequest(tunnel="support", visitor_id=_VISITOR, proactive={"trigger": "kayak"})
        p_block, p_conv, p_open = _init_patches()
        with p_block, p_conv, p_open as opener:
            res = await chat_init(payload, _request_mock(), None)
        assert res.opening is None
        opener.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unknown_trigger_or_bad_trip_never_costs_the_chat(self, monkeypatch):
        """A newer widget's trigger, or a trip that is not an object: the chat
        opens plain — never a 422."""
        _switch_on(monkeypatch)
        payload = ChatInitRequest(visitor_id=_VISITOR, trip=["x"], proactive={"trigger": "scroll_depth"})
        assert payload.trip is None and payload.proactive is None
        p_block, p_conv, p_open = _init_patches()
        with p_block, p_conv, p_open as opener:
            res = await chat_init(payload, _request_mock(), None)
        assert res.conversation_id == _CONV_ID and res.opening is None
        opener.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_opening_still_returns_the_chat(self, monkeypatch, caplog):
        _switch_on(monkeypatch)
        payload = ChatInitRequest(visitor_id=_VISITOR, proactive={"trigger": "quote"})
        p_block, p_conv, p_open = _init_patches(open_side_effect=RuntimeError("db down"))
        with p_block, p_conv, p_open, caplog.at_level(logging.ERROR):
            res = await chat_init(payload, _request_mock(), None)
        assert res.conversation_id == _CONV_ID and res.opening is None and res.opening_at is None
        assert proactive.PROACTIVE_HEALTH["open_failures"] == 1
        assert "proactive opening failed" in caplog.text


# ══════════════════════════════════════════════════════════════
# 8. Metadata allowlist and /health
# ══════════════════════════════════════════════════════════════

class TestPosthogSessionId:
    def test_a_real_id_is_kept(self):
        from app.security.metadata import allowed_widget_metadata
        sid = "0192f3a4-5b6c-7d8e-9f01-23456789abcd"
        assert allowed_widget_metadata({"posthog_session_id": f" {sid} "})["posthog_session_id"] == sid

    @pytest.mark.parametrize("bad", ["short", "a" * 65, "<script>alert(1)</script>xx", "0192f3a4 5b6c 7d8e", 12345678901234567])
    def test_anything_else_is_dropped(self, bad):
        from app.security.metadata import allowed_widget_metadata
        assert "posthog_session_id" not in allowed_widget_metadata({"posthog_session_id": bad})

    def test_server_keys_cannot_be_sent_by_the_widget(self):
        from app.security.metadata import allowed_widget_metadata
        out = allowed_widget_metadata({"proactive_trigger": "kayak", "proactive_trip": {"x": 1}})
        assert "proactive_trigger" not in out and "proactive_trip" not in out


class TestHealth:
    @pytest.mark.asyncio
    async def test_health_shows_the_proactive_counters(self):
        from app.api.health import health_detail

        with patch("app.api.health.get_scheduler_health", return_value={}), \
             patch("app.api.health.supervisor_columns_status", return_value=True), \
             patch("app.api.health.settings") as s:
            s.debug = False
            payload = await health_detail()
        assert set(payload["proactive"]) == {
            "offers", "shown", "opened", "open_failures", "seed_errors", "last_seed_error_at",
            # The C4 count in Redis not read or written in time (tests/test_card_buttons.py).
            "c4_redis_failed",
            # Test 1 (form_left, tests/test_proactive_form_left.py).
            "form_left_offers", "form_left_off", "form_left_shown", "form_left_words_missing", "form_left_how",
            "form_left_agents_unknown",
            # The recovery test (ads_recovery, tests/test_proactive_ads_recovery.py).
            "ads_recovery_offers", "ads_recovery_off", "ads_recovery_shown",
            # The row on the card's own page (row_same_page, tests/test_row_same_page.py).
            "row_same_page_offers", "row_same_page_off", "row_same_page_shown",
            # The page's place taken with the card, as the lead leaves for the CRM (tests/test_places_taken.py).
            "places_taken", "places_taken_failed", "places_taken_unread",
        }


# ══════════════════════════════════════════════════════════════
# The quote card after a send refused for its contact fields (owner, 18 Nov)
# ══════════════════════════════════════════════════════════════

class TestQuoteContact:
    """16-17 Nov: 138 of the 436 visitors who opened the quote form were refused at its button, almost
    always for the name, the email and the phone, and 101 of them never sent it. The quote card then
    offers the chat instead of the rest of the form; an agent emails the fares."""

    def test_the_words_offer_the_chat_instead_of_the_rest_of_the_form(self):
        text, replies = proactive.compose("quote", _kayak_trip(return_date=None, adults="1", cabin="business"),
                                          "bbc", proactive.CONTACT)
        assert text == (
            "Hi, I'm Skye from BuyBusinessClass. Rather not fill in the whole form? I can pass Atlanta → Seoul, "
            f"{_day(_in(30))}, 1 adult in Business to an agent right here, and they'll email you the fares."
        )
        assert replies == ["Email me the fares", "I have a question", "Not now"]
        assert proactive.compose("quote", None, "bct", proactive.CONTACT)[0] == (
            "Hi, I'm Skye from Business Class Tickets. Rather not fill in the whole form? Tell me here where and "
            "roughly when, and an agent will email you the fares."
        )

    @pytest.mark.parametrize("trip", [None, TripContext(destination_name="Paris"), _kayak_trip()])
    @pytest.mark.parametrize("site", ["bbc", "bct"])
    def test_the_openings_rules_hold(self, trip, site):
        """Only an agent checks fares (owner, 17 Nov); no time, no price; never "where are you flying
        from" (ADR 11); a difficulty only where there was one: the form that refused the send."""
        text, replies = proactive.compose("quote", trip, site, proactive.CONTACT)
        lowered = text.lower()
        assert not re.search(r"\bI(?:'ll| will)? (?:check|pull|find|get)\b", text), text
        assert not re.search(r"\d+\s*(min|minute|hour|hr)", lowered) and "$" not in text and "within" not in lowered
        assert "where are you flying" not in lowered and "form" in lowered
        assert "check fares" not in " ".join(replies).lower()

    @pytest.mark.parametrize("refused, variant", [
        (["name"], "contact"), (["email", "dates"], "contact"), (["phone"], "contact"),
        (["dates"], None), (["origin", "destination"], None), ([], None), (None, None),
    ])
    def test_only_a_refused_contact_field_brings_it(self, refused, variant):
        assert proactive.quote_variant(refused) == variant

    def test_the_offer_carries_it_only_for_the_quote_card(self, monkeypatch):
        _switch_on(monkeypatch, percent=100)
        trip = _kayak_trip()
        out = proactive.offer(_VISITOR, "quote", trip, "bbc", ["name", "email", "phone"])
        assert out["variant"] == "contact"
        assert (out["message"], out["quick_replies"]) == proactive.compose("quote", trip, "bbc", "contact")
        # Refused for the trip only, or nothing named: the words of before, and no variant.
        for refused in (["dates"], None):
            out = proactive.offer(_VISITOR, "quote", trip, "bbc", refused)
            assert "variant" not in out and out["message"] == proactive.compose("quote", trip, "bbc")[0]
        # The other moments never take it.
        assert "variant" not in proactive.offer(_VISITOR, "kayak", trip, "bbc", ["email"])
        # The control arm hears no words at all.
        _switch_on(monkeypatch, percent=0)
        assert proactive.offer(_VISITOR, "quote", trip, "bbc", ["email"])["show"] is False

    def test_only_known_kinds_reach_the_offer_never_a_422(self):
        def refused(v):
            return ProactiveOfferRequest(visitor_id=_VISITOR, trigger="quote", refused=v).refused

        assert refused(["email", "evil", "email", 3, None, "phone"]) == ["email", "phone"]
        assert refused(["name", "email", "phone", "origin", "destination", "dates", "passengers"]) == [
            "name", "email", "phone", "origin", "destination", "dates"]
        for bad in ("email", {"email": 1}, [], ["ann@example.com"], 7):
            assert refused(bad) is None
        assert refused(None) is None

    @pytest.mark.asyncio
    async def test_the_endpoint_hands_the_kinds_to_the_offer(self, monkeypatch):
        _switch_on(monkeypatch, percent=100)
        req = ProactiveOfferRequest(visitor_id=_VISITOR, trigger="quote", refused=["phone", "email"])
        out = await proactive_offer(req, None)
        assert out["variant"] == "contact" and out["quick_replies"][0] == "Email me the fares"

    def test_it_comes_back_with_the_answer_and_is_written_with_the_chat(self):
        assert proactive.applied_variant("quote", _kayak_trip(), "contact") == "contact"
        for trigger in ("kayak", "reader", "exit", "note"):
            assert proactive.applied_variant(trigger, None, "contact") is None
        assert proactive.applied_variant("quote", None, "places") is None
        assert [proactive.known_variant(v) for v in ("contact", "open", "places", "evil", None)] == [
            "contact", "open", "places", None, None]
        assert ChatInitRequest(proactive={"trigger": "quote", "variant": "contact"}).proactive.variant == "contact"
        assert proactive.init_metadata("quote", None, "contact")["proactive_variant"] == "contact"

    @pytest.mark.asyncio
    async def test_the_opening_is_the_cards_words(self):
        trip = _kayak_trip()
        p_count, p_add, p_meta, p_seed = _open_patches()
        with p_count, p_add as add, p_meta as meta, p_seed:
            await proactive.open_conversation(_CONV_ID, "quote", trip, "bbc", "contact")
        assert add.await_args.args[2] == proactive.compose("quote", trip, "bbc", "contact")[0]
        assert meta.await_args.args[1]["proactive_variant"] == "contact"

    def test_the_note_bandit_counts_only_the_notes_chats(self):
        """A quote chat carries proactive_variant 'contact': the bandit's read keeps to the note."""
        import inspect

        src = inspect.getsource(note_bandit._read_counts)
        assert '.eq("metadata->>proactive_trigger", "note")' in src

    def test_every_card_button_is_a_tap_that_asks_the_knowledge_base_nothing(self):
        from app.db import qdrant

        for label in {r for replies in proactive._REPLIES.values() for r in replies}:
            assert qdrant.worth_searching(label) is False, label


class TestAds:
    """17-18 Nov: about 350 visitors a day from Google and Bing ads stayed at least 8 s and got no moment;
    84% of the ad clicks land on a page about one destination. The widget asks with `ads` there, after 5 s
    in view (bbc-widget triggers.ts); the card says the destination back (owner, 18 Nov)."""

    def test_the_card_asks_one_yes_for_the_destination_like_the_kayak_card(self):
        """Owner, 23 Nov: one question and the Kayak card's yes; the dates and the origin come after the contact."""
        text, replies = proactive.compose("ads", TripContext(source="route_page", destination_name="Paris"))
        assert text == (
            "Hi, I'm Skye from BuyBusinessClass. Want an agent to send you today's business class fares to Paris?"
        )
        assert replies == ["Yes, send me fares", "I have a question", "Not now"]
        assert replies[0] == proactive._REPLIES["kayak"][0]
        for site, brand in (("bbc", "BuyBusinessClass"), ("bct", "Business Class Tickets")):
            text, _ = proactive.compose("ads", TripContext(source="route_page", destination_name="Madrid"), site)
            assert text == f"Hi, I'm Skye from {brand}. Want an agent to send you today's business class fares to Madrid?"

    def test_the_reader_on_the_same_page_still_asks_when(self):
        # The path that does not take the new words: the reader's card and the tapped note keep theirs.
        trip = TripContext(source="route_page", destination_name="Madrid")
        for trigger in ("reader", "note"):
            text, replies = proactive.compose(trigger, trip, "bbc")
            assert text == ("Hi, I'm Skye from BuyBusinessClass. Planning a trip to Madrid? "
                            "Tell me roughly when, and an agent will check business class fares for you.")
            assert replies[0] == "Get a fare quote"

    @pytest.mark.parametrize("lang, words, yes", [
        ("es", "¿Quiere que un agente le envíe las tarifas de hoy en clase Business a Paris?", "Sí, envíenme tarifas"),
        ("fr", "Voulez-vous qu'un agent vous envoie les tarifs du jour en classe Affaires pour Paris ?",
         "Oui, envoyez-moi les tarifs"),
    ])
    def test_the_yes_question_in_spanish_and_french(self, lang, words, yes):
        trip = TripContext(source="route_page", destination_name="Paris")
        text, replies = proactive.compose("ads", trip, "bbc", lang=lang)
        assert text.endswith(words) and replies[0] == yes
        face = proactive.card_face("ads", trip, lang=lang)
        assert face is not None and face["card_text"] == words

    def test_a_page_that_names_the_route_and_the_dates_is_said_back_whole(self):
        trip = TripContext(origin_name="Chicago", destination_name="Paris", depart_date=_in(30).isoformat())
        text, _ = proactive.compose("ads", trip)
        assert text == (
            f"Hi, I'm Skye from BuyBusinessClass. I see you're looking at Chicago → Paris, {_day(_in(30))}. "
            "Want an agent to check private fares for exactly this trip?"
        )

    def test_on_with_no_switch_set_and_off_with_the_switch(self, monkeypatch):
        monkeypatch.delenv("PROACTIVE_ENABLED", raising=False)
        trip = TripContext(source="route_page", destination_name="Paris")
        out = proactive.offer(_VISITOR, "ads", trip, "bbc")
        assert out["show"] is True and out["arm"] == "proactive" and out["trigger"] == "ads"
        assert (out["message"], out["quick_replies"]) == proactive.compose("ads", trip, "bbc")
        assert "variant" not in out
        # The moments of before, named in the switch: the ads card is off in 30 s ("trigger_off": the widget
        # then lets the reader come later in the visit), the others go on.
        monkeypatch.setenv("PROACTIVE_TRIGGERS", "kayak,quote,reader")
        assert proactive.offer(_VISITOR, "ads", trip)["arm"] == "trigger_off"
        assert proactive.offer(_VISITOR, "kayak", _kayak_trip())["show"] is True
        assert proactive.offer(_VISITOR, "reader", trip)["show"] is True
        # The control arm hears no words, as on every moment.
        monkeypatch.delenv("PROACTIVE_TRIGGERS", raising=False)
        monkeypatch.setenv("PROACTIVE_PERCENT", "0")
        assert proactive.offer(_VISITOR, "ads", trip)["show"] is False

    @pytest.mark.asyncio
    async def test_the_endpoint_takes_it(self, monkeypatch):
        _switch_on(monkeypatch, percent=100)
        rome = {"visitor_id": _VISITOR, "trigger": "ads", "trip": {"destination_name": "Rome"}, "site": "bbc"}
        out = await proactive_offer(ProactiveOfferRequest(**rome), None)
        assert out["show"] is True and out["trigger"] == "ads"
        assert "today's business class fares to Rome?" in out["message"]
        # A refused list is the quote card's alone: the same ads request with one gets the same answer, whole.
        assert await proactive_offer(ProactiveOfferRequest(**rome, refused=["email"]), None) == out

    @pytest.mark.asyncio
    async def test_its_answer_opens_the_chat_labelled_ads(self, monkeypatch):
        _switch_on(monkeypatch)
        trip = TripContext(source="route_page", destination_name="Paris")
        payload = ChatInitRequest(visitor_id=_VISITOR, trip=trip.model_dump(mode="json"), proactive={"trigger": "ads"})
        assert payload.proactive is not None and payload.proactive.trigger == "ads"
        p_block, p_conv, p_open = _init_patches()
        with p_block, p_conv, p_open as opener:
            res = await chat_init(payload, _request_mock(), None)
        assert res.opening == "the opening" and opener.await_args.args[1] == "ads"
        assert proactive.init_metadata("ads", trip)["proactive_trigger"] == "ads"

    def test_the_api_knows_every_moment_the_service_does(self):
        """The two request models list the moments by hand (Literal); they and the service never drift."""
        from typing import get_args

        from app.api import chat as chat_api

        from app.services import proactive_decider

        moments = set(proactive.TRIGGERS) | {proactive.NOTE}
        assert set(chat_api._PROACTIVE_TRIGGERS) == moments
        # The offer is also asked at a new gen 3 score (proactive_decider): that moment shows the card that fits the
        # visit, so the chat never opens with it (ProactiveInit below).
        offer_moments = set(get_args(ProactiveOfferRequest.model_fields["trigger"].annotation))
        assert offer_moments == moments | {proactive_decider.GEN3}
        from app.api.chat import ProactiveInit
        assert set(get_args(ProactiveInit.model_fields["trigger"].annotation)) == moments
        assert set(get_args(proactive.Trigger)) == set(proactive.TRIGGERS)
