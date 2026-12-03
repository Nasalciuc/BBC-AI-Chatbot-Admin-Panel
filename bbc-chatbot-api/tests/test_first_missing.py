"""The first detail the request lacks, by one table (the handover plan of 2 Dec 2026, part 3), behind
AFTER_CONTACT_FIRST_MISSING, off.

Of the 71 conversations that started beside the quote form between 26 Nov and 2 Dec, the contact was the client's only
message in 46: the question that goes out with "saved" is the only one most of them read. The table gives it one thing
to ask: a city only the page named asks where from (with a button for another destination); an area asks its city
alone; the route with no time asks the time; the route and the time with nobody counted ask how many travel; a request
that can be quoted asks whether the dates move.

Off: every question as it is. On, for the new arm only; the control's record still says what the new words would have
asked.

The probes are the conversations the plan names, as shapes: a page about Amsterdam and one about Istanbul with no
origin, a search from Sydney to Rome with its dates and travellers. Every contact, route and date here is invented."""

import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags  # noqa: E402
from app.models.trip_context import TripContext  # noqa: E402
from app.pipeline import after_contact, card_buttons  # noqa: E402
from app.services import card_words, closing  # noqa: E402
from tests.test_after_contact_ask import _tap  # noqa: E402
from tests.test_card_buttons import _conv  # noqa: E402
from tests.test_dates_question import BACK, OUT, _said, _search  # noqa: E402

SAVED = "I've saved +13125550100 for texts, and an agent will write to you within about 30 minutes."
FLAG = "AFTER_CONTACT_FIRST_MISSING"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    flags._reset_for_tests()
    closing._reset_presence_for_tests()
    for k in (FLAG, "AFTER_CONTACT_CITY_FIRST"):
        monkeypatch.delenv(k, raising=False)
    saved = dict(card_buttons.CARD_BUTTONS_HEALTH)
    answers = dict(after_contact.ANSWER_HEALTH)
    card_buttons.CARD_BUTTONS_HEALTH.update({k: 0 for k in saved})
    after_contact.ANSWER_HEALTH.update({k: 0 for k in answers})
    yield
    card_buttons.CARD_BUTTONS_HEALTH.clear()
    card_buttons.CARD_BUTTONS_HEALTH.update(saved)
    after_contact.ANSWER_HEALTH.clear()
    after_contact.ANSWER_HEALTH.update(answers)
    closing._reset_presence_for_tests()
    flags._reset_for_tests()


def _on(monkeypatch):
    monkeypatch.setenv(FLAG, "true")
    flags._reset_for_tests()


def _page(name: str, **meta):
    """A chat that started on a page about `name` (its title: not the client's trip until they say so)."""
    return _conv({"proactive_trigger": "quote", "proactive_variant": "row",
                  "proactive_trip": TripContext(source="title", destination_name=name).model_dump(mode="json"), **meta})


def _card(**over):
    """A chat a card opened over the client's own search."""
    return _conv({"proactive_trigger": "kayak", "proactive_trip": _search(**over).model_dump(mode="json")})


_ROUTE = {"id": "L1", "intent_signals": {}, "origin_code": "PHX", "destination_code": "FRA"}


# ── The table, as the rule reads it ─────────────────────────────────────────

class TestTheTable:
    def test_the_switch_is_off_unless_the_flag_says_so(self, monkeypatch):
        assert card_words.first_missing() is False
        _on(monkeypatch)
        assert card_words.first_missing() is True
        with patch("app.flags.flag", side_effect=RuntimeError("flags down")):
            assert card_words.first_missing() is False

    def test_off_every_kind_is_as_it_was(self):
        area = TripContext(source="title", destination_name="Asia")
        assert card_words.next_detail(area, {}) == card_words.NextAsk("region", "Asia")
        assert card_words.next_detail(area, {"origin_code": "ORD"}) == card_words.NextAsk("region_city", "Asia")
        # The route and exact dates with nobody counted: the dates question, as today. Never "passengers".
        dated = {**_ROUTE, "departure_date": OUT.isoformat(), "return_date": BACK.isoformat()}
        assert card_words.next_detail(None, dated).kind == "flex"
        assert card_words.next_detail(None, {**_ROUTE, "intent_signals": {"travel_when": "June"}}).kind == "extras"
        assert card_words.city_first() is False

    def test_on_an_area_asks_its_city_alone(self, monkeypatch):
        _on(monkeypatch)
        area = TripContext(source="title", destination_name="Asia")
        assert card_words.next_detail(area, {}) == card_words.NextAsk("region_city", "Asia")
        assert card_words.next_detail(area, {"origin_code": "ORD"}) == card_words.NextAsk("region_city", "Asia")
        said = {"intent_signals": {"destination_area": "Japan"}}
        assert card_words.next_detail(None, said) == card_words.NextAsk("region_city", "Japan")
        assert card_words.NEXT_AWAITS["region_city"] == ("destination",)

    def test_on_the_route_and_the_time_with_nobody_counted_ask_how_many(self, monkeypatch):
        _on(monkeypatch)
        dated = {**_ROUTE, "departure_date": OUT.isoformat(), "return_date": BACK.isoformat()}
        assert card_words.next_detail(None, dated) == card_words.NextAsk("passengers")
        rough = {**_ROUTE, "intent_signals": {"travel_when": "June"}}
        assert card_words.next_detail(None, rough) == card_words.NextAsk("passengers")
        window = {**_ROUTE, "intent_signals": {"dates_window": True}}
        assert card_words.next_detail(None, window) == card_words.NextAsk("passengers")
        assert card_words.NEXT_AWAITS["passengers"] == ("passengers",)

    def test_on_somebody_counted_keeps_the_question_that_followed(self, monkeypatch):
        """The branch not taken: the lead's count, travellers said by leg, or the client's own search."""
        _on(monkeypatch)
        dated = {**_ROUTE, "departure_date": OUT.isoformat(), "return_date": BACK.isoformat()}
        assert card_words.next_detail(None, {**dated, "passengers": 2}).kind == "flex"
        by_leg = {**dated, "trip_notes": {"leg_groups": {"out": {"adults": 2}, "back": {"adults": 1}}}}
        assert card_words.next_detail(None, by_leg).kind == "flex"
        assert card_words.next_detail(None, {**dated, "trip_notes": {"leg_groups": {}}}).kind == "passengers"
        assert card_words.next_detail(None, {**_ROUTE, "passengers": 1, "intent_signals": {"travel_when": "June"}}).kind == "extras"
        # A search names its travellers; one without them (the site's search with no count) does not.
        assert card_words.next_detail(_search(adults=2), {}).kind == "flex"
        assert card_words.next_detail(_search(adults=None), {}).kind == "passengers"

    def test_on_what_comes_before_the_travellers_is_asked_first(self, monkeypatch):
        _on(monkeypatch)
        assert card_words.next_detail(None, {}).kind == "route"
        assert card_words.next_detail(None, {"origin_code": "ORD"}).kind == "destination"
        assert card_words.next_detail(None, {"destination_code": "IST"}).kind == "origin"
        assert card_words.next_detail(None, dict(_ROUTE)).kind == "dates"
        page = TripContext(source="title", destination_name="Amsterdam")
        assert card_words.next_detail(page, {}) == card_words.NextAsk("confirm", "Amsterdam", "AMS")

    def test_on_the_city_question_comes_with_the_table(self, monkeypatch):
        assert card_words.city_first() is False
        _on(monkeypatch)
        assert card_words.city_first() is True


# ── The words ───────────────────────────────────────────────────────────────

class TestTheWords:
    @pytest.mark.parametrize("lang, question", [
        ("en", " How many people are traveling?"),
        ("es", " ¿Cuántas personas viajan?"),
        ("fr", " Combien de personnes voyagent ?"),
    ])
    def test_how_many_travel_in_three_languages(self, lang, question):
        text = card_words.channel_done_next("email", "ana@example.com", lang, True, "passengers", agent_online=True)
        assert text.endswith(question)
        assert "ana@example.com" in text
        assert "—" not in text

    def test_one_question_and_no_price(self):
        for lang in ("en", "es", "fr"):
            text = card_words.channel_done_next("sms", "+13125550100", lang, True, "passengers", agent_online=True)
            assert text.count("?") == 1
            assert "$" not in text


# ── The question that goes out with "saved" ─────────────────────────────────

class TestTheQuestionAsked:
    @pytest.mark.asyncio
    async def test_probe_amsterdam_one_question_a_city_answers(self, monkeypatch):
        _on(monkeypatch)
        out, _, record = await _tap(monkeypatch, 100, _page("Amsterdam"), lead={"id": "L1", "intent_signals": {}})
        assert out.message == SAVED + " For Amsterdam, what city would you fly from?"
        assert [(b["kind"], b["label"]) for b in out.buttons] == [("change_trip", "Different destination")]
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert (ask["shown"], ask["next"], ask["place"], ask["code"]) == ("next", "from_city", "Amsterdam", "AMS")

    @pytest.mark.asyncio
    async def test_probe_amsterdam_off_asks_as_before(self, monkeypatch):
        out, _, record = await _tap(monkeypatch, 100, _page("Amsterdam"), lead={"id": "L1", "intent_signals": {}})
        assert out.message == SAVED + " Are you looking to fly to Amsterdam? If so, what city are you leaving from?"
        assert out.buttons is None
        assert record.await_args.args[1][card_buttons.ASK_KEY]["next"] == "confirm"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("on", [False, True])
    async def test_probe_istanbul_the_destination_kept_asks_where_from(self, monkeypatch, on):
        """A destination already on the request (the client's, not only the page's): where from, with or without the
        table."""
        if on:
            _on(monkeypatch)
        out, _, record = await _tap(monkeypatch, 100, _page("Istanbul", site="bct"),
                                    lead={"id": "L1", "intent_signals": {}, "destination_code": "IST"})
        assert out.message == SAVED + " What city will you be flying from?"
        assert record.await_args.args[1][card_buttons.ASK_KEY]["next"] == "origin"

    @pytest.mark.asyncio
    async def test_an_area_is_asked_for_its_city_alone(self, monkeypatch):
        _on(monkeypatch)
        out, _, record = await _tap(monkeypatch, 100, _page("Germany", site="bct"), lead={"id": "L1", "intent_signals": {}})
        assert out.message == SAVED + " Where in Germany are you headed? A city name is fine."
        assert out.message.count("?") == 1
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert (ask["next"], ask["awaits"], ask["place"]) == ("region_city", ["destination"], "Germany")

    @pytest.mark.asyncio
    async def test_probe_sydney_rome_a_request_that_can_be_quoted_asks_about_its_dates(self, monkeypatch):
        """The route, the dates and the travellers known (the client's own search): the dates question, table or not."""
        card = _card(origin_code="SYD", destination_code="FCO", adults=2)
        for on in (False, True):
            if on:
                _on(monkeypatch)
            out, _, record = await _tap(monkeypatch, 100, card, lead={"id": "L1", "intent_signals": {}})
            assert f"Should we keep {_said(OUT)} and {_said(BACK)}, or check nearby dates too?" in out.message, on
            assert "Sydney to Rome" in out.message
            assert [b["kind"] for b in out.buttons] == ["keep_dates", "near_dates", "change_trip"]
            assert record.await_args.args[1][card_buttons.ASK_KEY]["next"] == "flex"

    @pytest.mark.asyncio
    async def test_the_route_and_the_dates_with_nobody_counted_ask_how_many(self, monkeypatch):
        _on(monkeypatch)
        out, _, record = await _tap(monkeypatch, 100, _card(adults=None), lead={"id": "L1", "intent_signals": {}})
        assert out.message == SAVED + " How many people are traveling?"
        assert out.buttons is None
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert (ask["arm"], ask["shown"], ask["next"], ask["awaits"]) == ("next", "next", "passengers", ["passengers"])
        assert card_buttons.CARD_BUTTONS_HEALTH["after_contact_next"] == 1

    @pytest.mark.asyncio
    async def test_the_same_request_off_gets_the_dates_question(self, monkeypatch):
        out, _, record = await _tap(monkeypatch, 100, _card(adults=None), lead={"id": "L1", "intent_signals": {}})
        assert "or check nearby dates too?" in out.message
        assert record.await_args.args[1][card_buttons.ASK_KEY]["next"] == "flex"

    @pytest.mark.asyncio
    async def test_the_other_arm_keeps_its_words_and_records_what_the_table_asks(self, monkeypatch):
        _on(monkeypatch)
        out, _, record = await _tap(monkeypatch, 0, _card(adults=None), lead={"id": "L1", "intent_signals": {}})
        assert "How many people" not in out.message and out.buttons is None
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert (ask["arm"], ask["shown"], ask["next"]) == ("same", "same", "passengers")
        assert card_buttons.CARD_BUTTONS_HEALTH["after_contact_same"] == 1


# ── The answer ──────────────────────────────────────────────────────────────

class TestTheAnswer:
    @pytest.mark.parametrize("text, count", [("2", 2), ("3, all adults", 3), ("just me", 1), ("two of us", 2)])
    def test_a_count_said_alone_is_the_travellers(self, text, count):
        from app.pipeline.entity_extractor import extract_entities

        assert extract_entities(text).passengers == count

    def test_it_counts_as_the_answer_to_the_question(self):
        ask = {"arm": "next", "shown": "next", "next": "passengers", "awaits": ["passengers"]}
        assert after_contact.answered({"passengers": 3}, ask) == ["passengers"]
        # The branch not taken: nothing counted, nothing answered.
        assert after_contact.answered({"passengers": None}, ask) == []
