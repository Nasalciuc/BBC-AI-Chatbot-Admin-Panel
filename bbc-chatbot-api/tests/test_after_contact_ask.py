"""The question after the contact (29 Nov 2026, the after-contact audit): the answer to a channel tap asks for the
detail the request lacks (card_words.next_detail, channel_done_next) in one arm of an A/B, the words as before in
the other (card_buttons.after_contact_arm), and the conversation keeps what was asked (metadata.after_contact_ask).

Every contact, route and date here is invented."""

import logging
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
from app.models.trip_context import TripContext
from app.pipeline import card_buttons
from app.services import card_words
from tests.test_card_buttons import _CID, _buttons_patches, _conv, _req


def _in(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    flags._reset_for_tests()
    saved = dict(card_buttons.CARD_BUTTONS_HEALTH)
    # From zero for each test, whatever ran before.
    card_buttons.CARD_BUTTONS_HEALTH.update({k: 0 for k in saved if k.startswith("after_contact_")})
    yield
    card_buttons.CARD_BUTTONS_HEALTH.clear()
    card_buttons.CARD_BUTTONS_HEALTH.update(saved)
    flags._reset_for_tests()


class TestTheDetailTheRequestLacks:
    """The audit's table: what the chat holds once the contact is saved, and what Skye asks next."""

    @pytest.mark.parametrize("trip, lead, kind, place, code", [
        (None, {}, "route", None, None),
        # Only "Europe" (the page's area): where from, and where in it.
        (TripContext(source="title", destination_name="Europe"), {}, "region", "Europe", None),
        # London only from the page's title (#3823: not the client's trip until they say it).
        (TripContext(source="title", destination_name="London"), {}, "confirm", "London", "LHR"),
        (TripContext(source="route_page", destination_code="LHR"), {}, "confirm", "London", "LHR"),
        (None, {"trip_notes": {"page_trip": {"destination_code": "BCN"}}}, "confirm", "Barcelona", "BCN"),
        # The client said London (their search, or the lead): where they fly from.
        (TripContext(source="search", destination_name="London"), {}, "origin", None, None),
        (None, {"destination_code": "LHR"}, "origin", None, None),
        # The route, no dates nor a rough time.
        (None, {"origin_code": "ORD", "destination_code": "LHR"}, "dates", None, None),
        # The route and the exact dates (the lead's, or the client's search): keep them, or check nearby dates too
        # (30 Nov 2026, the owner).
        (None, {"origin_code": "ORD", "destination_code": "LHR", "departure_date": _in(60)}, "flex", None, None),
        (TripContext(source="kayak", origin_code="JFK", destination_code="CDG", depart_date=_in(40)), {},
         "flex", None, None),
        # The route and a time the dates question has nothing to say back of, or dates whose move is said already:
        # what the agent should keep in mind.
        (None, {"origin_code": "ORD", "destination_code": "LHR", "intent_signals": {"travel_when": "June 2027"}},
         "extras", None, None),
        (None, {"origin_code": "ORD", "destination_code": "LHR", "departure_date": _in(60),
                "intent_signals": {"date_flexible": False}}, "extras", None, None),
        (None, {"origin_code": "ORD", "destination_code": "LHR", "departure_date": _in(60), "return_date": _in(90),
                "intent_signals": {"dates_window": True}}, "extras", None, None),
        # A country the client named without a city ("Japan in 2027").
        (None, {"intent_signals": {"destination_area": "Japan"}}, "region", "Japan", None),
        # The origin known, no destination: where to, or is it the page's city.
        (None, {"origin_code": "ORD"}, "destination", None, None),
        (TripContext(source="title", destination_name="Paris"), {"origin_code": "ORD"}, "confirm_only", "Paris", "CDG"),
        (TripContext(source="title", destination_name="Europe"), {"origin_code": "ORD"}, "region_city", "Europe", None),
    ])
    def test_the_next_question(self, trip, lead, kind, place, code):
        assert card_words.next_detail(trip, lead) == card_words.NextAsk(kind, place, code)

    @pytest.mark.parametrize("ask, place, tail", [
        ("route", None, "Where are you flying from, and where to? City names are fine."),
        ("region", "Europe", "Where are you flying from, and where in Europe are you headed? City names are fine."),
        ("region", "UK", "Where are you flying from, and where in the UK are you headed? City names are fine."),
        ("confirm", "London", "Are you looking to fly to London? If so, what city are you leaving from?"),
        ("origin", None, "What city will you be flying from?"),
        ("dates", None, "What month or dates should we check? A rough idea is fine."),
        ("extras", None, "Is there anything the agent should keep in mind, like a fixed arrival date or a limit on "
                         "stops?"),
        # A kind that names a place, with none to name: the same question without it.
        ("region", None, "Where are you flying from, and where to? City names are fine."),
    ])
    def test_the_contact_said_back_then_the_one_question(self, ask, place, tail):
        text = card_words.channel_done_next("sms", "+13125550100", "en", True, ask, place)
        assert text.startswith("I've saved +13125550100 for texts, and an agent will write to you within about "
                               "30 minutes. ")
        assert text.endswith(tail) and text.count("?") == tail.count("?")
        assert "—" not in text

    def test_the_channels_and_the_time_promised(self):
        assert card_words.channel_done_next("email", "ana@example.com", "en", False, "dates").startswith(
            "I've saved ana@example.com, and an agent will email you first thing when our team is back.")
        assert card_words.channel_done_next("whatsapp", "+13125550100", "en", False, "dates",
                                            agent_online=True).startswith(
            "I've saved +13125550100 for WhatsApp, and an agent will write to you there soon.")

    def test_in_spanish_and_french_the_area_takes_its_own_words(self):
        es = card_words.channel_done_next("email", "ana@example.com", "es", True, "region", "Japan")
        assert es.startswith("He guardado ana@example.com; un agente le escribirá en unos 30 minutos.")
        assert es.endswith("¿Desde qué ciudad vuela y a qué ciudad de Japón quiere ir? Basta con los nombres.")
        fr = card_words.channel_done_next("sms", "+33612345678", "fr", True, "region_city", "Europe")
        assert fr.endswith("Dans quelle ville d'Europe allez-vous ? Le nom suffit.")
        assert card_words.channel_done_next("sms", "+33612345678", "fr", True, "region", "Tuscany").endswith(
            "dans quelle ville de Tuscany allez-vous ? Le nom des villes suffit.")


def _tap_patches(conv, lead=None, recorded=True, lead_error=None):
    saved, ps = _buttons_patches(conv, lead=lead)
    if lead_error is not None:
        calls = []

        async def _lead(cid):
            # The channel's write reads the lead first and gets it; the question's read after it fails.
            calls.append(cid)
            if len(calls) > 1:
                raise lead_error
            return lead or {"id": "L1", "intent_signals": {}, "notes": None}

        ps[4] = patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(side_effect=_lead))
    record = AsyncMock(return_value=recorded)
    ps.append(patch("app.db.supabase.patch_conversation_presence", new=record))
    return saved, ps, record


async def _tap(monkeypatch, percent, conv, **kw):
    monkeypatch.setenv("AFTER_CONTACT_NEXT_DETAIL_PERCENT", str(percent))
    saved, ps, record = _tap_patches(conv, **kw)
    for p in ps:
        p.start()
    try:
        out = await card_buttons.answer(_req("sms", "Text message: +1 312 555 0100"), "Text message: +1 312 555 0100", {})
    finally:
        for p in ps:
            p.stop()
    return out, saved, record


def _europe_card():
    return _conv({"proactive_trigger": "ads",
                  "proactive_trip": TripContext(source="title", destination_name="Europe").model_dump(mode="json")})


class TestTheTwoArms:
    @pytest.mark.asyncio
    async def test_the_new_arm_asks_for_the_detail_and_records_it(self, monkeypatch):
        out, saved, record = await _tap(monkeypatch, 100, _europe_card(), lead={"id": "L1", "intent_signals": {}})
        assert out.message == ("I've saved +13125550100 for texts, and an agent will write to you within about 30 "
                               "minutes. Where are you flying from, and where in Europe are you headed? City names "
                               "are fine.")
        assert saved.rows[-1]["content"] == out.message
        ((cid, patch_), _) = record.await_args
        ask = patch_[card_buttons.ASK_KEY]
        assert cid == _CID
        assert {k: ask[k] for k in ("arm", "shown", "next", "awaits", "place", "code", "message_id")} == {
            "arm": "next", "shown": "next", "next": "region", "awaits": ["origin", "destination"],
            "place": "Europe", "code": None, "message_id": saved.rows[-1]["id"]}
        assert ask["at"]
        assert card_buttons.CARD_BUTTONS_HEALTH["after_contact_next"] == 1

    @pytest.mark.asyncio
    async def test_the_other_arm_keeps_the_words_and_still_records_the_question(self, monkeypatch):
        # The control's record says what the new words would have asked: the funnel compares like with like. Its
        # words follow their own rule: "Europe" names no city, so the trip is asked, not what the agent should know
        # (#301, the audit of 16-30 Nov: 11 such chats got "Anything they should know?").
        out, _, record = await _tap(monkeypatch, 0, _europe_card(), lead={"id": "L1", "intent_signals": {}})
        assert out.message == ("Done, an agent will text your fares to +13125550100 within about 30 minutes. "
                               "Where would you like to fly, and roughly when? Write it here.")
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert (ask["arm"], ask["shown"], ask["next"]) == ("same", "same", "region")
        assert card_buttons.CARD_BUTTONS_HEALTH["after_contact_same"] == 1

    @pytest.mark.asyncio
    async def test_control_a_city_page_in_the_old_words_asks_what_the_agent_should_know(self, monkeypatch):
        conv = _conv({"proactive_trigger": "ads",
                      "proactive_trip": TripContext(source="title", destination_name="Paris").model_dump(mode="json")})
        out, _, _ = await _tap(monkeypatch, 0, conv, lead={"id": "L1", "intent_signals": {}})
        assert out.message.endswith("Anything they should know, like flexible dates or an airline you prefer? "
                                    "Write it here.")

    @pytest.mark.parametrize("name, named", [("Europe", False), ("Greece", False), ("Asia", False),
                                             ("Paris", True), ("Heraklion", True), (None, False)])
    def test_a_country_or_region_is_no_destination(self, name, named):
        trip = TripContext(source="title", destination_name=name) if name else None
        assert card_buttons._names_a_destination(trip) is named
        assert card_buttons._names_a_destination(TripContext(source="title", destination_code="ATH")) is True

    @pytest.mark.asyncio
    async def test_a_lead_that_cannot_be_read_gets_the_words_as_before(self, monkeypatch, caplog):
        with caplog.at_level(logging.WARNING):
            out, _, record = await _tap(monkeypatch, 100, _conv(), lead_error=RuntimeError("down"))
        assert out.message.startswith("Done, an agent will text your fares to +13125550100")
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert (ask["arm"], ask["shown"]) == ("next", "same")
        assert card_buttons.CARD_BUTTONS_HEALTH["after_contact_lead_unread"] == 1
        assert "lead unread for the next question" in caplog.text

    @pytest.mark.asyncio
    async def test_an_ask_not_recorded_is_counted_and_the_client_still_answered(self, monkeypatch, caplog):
        with caplog.at_level(logging.WARNING):
            out, saved, _ = await _tap(monkeypatch, 100, _conv(), recorded=False,
                                       lead={"id": "L1", "origin_code": "JFK", "destination_code": "CDG"})
        # The card's own trip (Kayak: the route and the dates) is known: keep the dates, or check nearby ones too.
        assert out.message.endswith("or check nearby dates too?")
        assert card_buttons.CARD_BUTTONS_HEALTH["after_contact_unrecorded"] == 1
        assert "3125550100" not in caplog.text                                    # no contact in the log

    def test_the_arms_split_the_conversations_by_their_id(self, monkeypatch):
        monkeypatch.setenv("AFTER_CONTACT_NEXT_DETAIL_PERCENT", "50")
        ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(400)]
        arms = [card_buttons.after_contact_arm(i) for i in ids]
        assert 150 < arms.count("next") < 250
        assert arms == [card_buttons.after_contact_arm(i) for i in ids]          # the same chat, the same arm

    @pytest.mark.parametrize("value, arm", [("0", "same"), ("100", "next"), ("half", "same")])
    def test_the_switch(self, monkeypatch, value, arm):
        monkeypatch.setenv("AFTER_CONTACT_NEXT_DETAIL_PERCENT", value)
        assert card_buttons.after_contact_arm(_CID) == arm

    def test_on_by_default_for_half(self, monkeypatch):
        monkeypatch.delenv("AFTER_CONTACT_NEXT_DETAIL_PERCENT", raising=False)
        assert card_buttons.AFTER_CONTACT_PERCENT_DEFAULT == 50


class TestTheMessageTheQuestionNames:
    """The yes-step measure counts the contact the server kept, never a message's words alone
    (scripts/kayak_yes_step.sql, CodeRabbit #302): the question after the contact names the client's saved message."""

    @pytest.mark.asyncio
    async def test_the_question_names_the_message_with_the_contact_kept(self, monkeypatch):
        _, saved, record = await _tap(monkeypatch, 100, _europe_card(), lead={"id": "L1", "intent_signals": {}})
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        said = [r for r in saved.rows if r["role"] == "user"]
        assert [r["content"] for r in said] == ["Text message: +1 312 555 0100"]
        assert ask["user_message_id"] == said[0]["id"]
        assert ask["message_id"] == saved.rows[-1]["id"] != said[0]["id"]

    @pytest.mark.asyncio
    async def test_a_contact_message_not_saved_is_named_nowhere(self, monkeypatch):
        """The client's message lost after the contact was kept: the client is answered all the same, and the question
        names no message, so the measure shows the chat apart instead of timing an older attempt."""
        monkeypatch.setenv("AFTER_CONTACT_NEXT_DETAIL_PERCENT", "100")
        saved, ps, record = _tap_patches(_europe_card(), lead={"id": "L1", "intent_signals": {}})

        async def _add(cid, role, content, model_used=None, cost=0.0, live_extra=None):
            if role == "user":
                return None
            return await saved(cid, role, content, model_used=model_used, cost=cost, live_extra=live_extra)

        ps[2] = patch("app.services.conversation_service.add_message", new=_add)
        failures = card_buttons.CARD_BUTTONS_HEALTH["save_failures"]
        for p in ps:
            p.start()
        try:
            out = await card_buttons.answer(_req("sms", "Text message: +1 312 555 0100"),
                                            "Text message: +1 312 555 0100", {})
        finally:
            for p in ps:
                p.stop()
        assert out.message and [r["role"] for r in saved.rows] == ["ai"]
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert ask["user_message_id"] is None and ask["message_id"] == saved.rows[-1]["id"]
        assert card_buttons.CARD_BUTTONS_HEALTH["save_failures"] == failures + 1
