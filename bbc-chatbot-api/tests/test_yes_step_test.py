"""The yes-step test on the Kayak card (30 Nov 2026, app.services.yes_step_test): on the TRIP side the yes's instant
answer is one line that ties the address to the trip ("Where should we email your New York–Paris quote?") and the
field's button says "Send my request"; the NOW side, and every card outside the test, keep the words as they are.

Every contact, route and visitor here is invented."""

import os
import sys
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.ai.output_guard import has_price
from app.api.chat import ChatInitRequest, ProactiveOfferRequest, proactive_offer
from app.models.chat import ChatRequest
from app.models.trip_context import TripContext
from app.pipeline import card_buttons
from app.services import card_words, contact_field_test, proactive, yes_step_test

_CID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_TRIP_LINE = "Where should we email your New York–Paris quote?"


def _in(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _trip(**over) -> TripContext:
    data = {"source": "kayak", "origin_code": "JFK", "destination_code": "CDG", "depart_date": _in(40),
            "return_date": _in(50), "trip_type": "round_trip", "cabin": "business", "adults": 2}
    data.update(over)
    return TripContext(**data)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    flags._reset_for_tests()
    for k in ("PROACTIVE_ENABLED", "PROACTIVE_PERCENT", "PROACTIVE_TRIGGERS", "KAYAK_CARD_BEAT", "KAYAK_EARLY_TEST",
              "CONTACT_FIELD_TEST_PERCENT", "CONTACT_FIELD_PHONE_CHANNEL", yes_step_test.PERCENT_FLAG):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROACTIVE_ENABLED", "true")
    monkeypatch.setenv("PROACTIVE_PERCENT", "100")
    monkeypatch.setenv("KAYAK_CARD_BEAT", "false")
    monkeypatch.setattr(proactive, "_c4_redis", None)
    monkeypatch.setattr(proactive, "_c4_redis_failed", True)
    saved_buttons = dict(card_buttons.CARD_BUTTONS_HEALTH)
    saved_steps = dict(yes_step_test.YES_STEP_HEALTH)
    for k in yes_step_test.YES_STEP_HEALTH:
        yes_step_test.YES_STEP_HEALTH[k] = 0
    # The contact test counts every card answer it names: put back as it was, for the suites that read it.
    saved_sides = dict(contact_field_test.CONTACT_FIELD_HEALTH)
    yield
    card_buttons.CARD_BUTTONS_HEALTH.clear()
    card_buttons.CARD_BUTTONS_HEALTH.update(saved_buttons)
    contact_field_test.CONTACT_FIELD_HEALTH.clear()
    contact_field_test.CONTACT_FIELD_HEALTH.update(saved_sides)
    yes_step_test.YES_STEP_HEALTH.clear()
    yes_step_test.YES_STEP_HEALTH.update(saved_steps)
    flags._reset_for_tests()


def _visitor(side: str, contact: str = contact_field_test.FIELD) -> str:
    """A visitor id on `side` of the yes-step test at its default 50, and on `contact` of the contact test at 50 (a
    field visitor at 50 is on the field at the base's 100 too)."""
    from app.experiments import in_arm

    for i in range(2000):
        vid = f"visitor-{i:010d}"
        if (in_arm(yes_step_test.EXPERIMENT, vid, 50) == (side == yes_step_test.TRIP)
                and in_arm(contact_field_test.EXPERIMENT, vid, 50) == (contact == contact_field_test.FIELD)):
            return vid
    raise AssertionError(f"no visitor on the {side} side")


@pytest.fixture
def trip_v():
    return _visitor(yes_step_test.TRIP)


@pytest.fixture
def now_v():
    return _visitor(yes_step_test.NOW)


def _offer(vid, trip=None, **kw):
    kw = {"device": "phone", "team_online": True, "opens_field": True, "send_label": True, **kw}
    return proactive.offer(vid, kw.pop("trigger", "kayak"), _trip() if trip is None else trip, "bbc", **kw)


# ══════════════════════════════════════════════════════════════
# The side
# ══════════════════════════════════════════════════════════════

class TestSide:
    def test_half_the_visitors_each_side_and_a_visitor_keeps_theirs(self, trip_v, now_v):
        assert yes_step_test.percent() == 50
        assert yes_step_test.side(trip_v) == "trip" and yes_step_test.side(trip_v) == "trip"
        assert yes_step_test.side(now_v) == "now"
        sides = [yes_step_test.side(f"visitor-{i:010d}") for i in range(400)]
        assert 140 < sides.count("trip") < 260, "about half"

    def test_salted_by_its_own_name(self):
        from app.experiments import bucket
        ids = [f"visitor-{i:010d}" for i in range(200)]
        mine = [bucket(yes_step_test.EXPERIMENT, v) for v in ids]
        for other in (contact_field_test.EXPERIMENT, "agent_first", "form_left", "kayak_card_beat"):
            assert mine != [bucket(other, v) for v in ids], other

    @pytest.mark.parametrize("value, expected", [("0", None), ("100", "trip"), ("-5", None), ("250", "trip")])
    def test_the_switch_stops_it_or_gives_everyone_the_trip_line(self, monkeypatch, now_v, value, expected):
        monkeypatch.setenv(yes_step_test.PERCENT_FLAG, value)
        flags._reset_for_tests()
        assert yes_step_test.side(now_v) == expected

    def test_no_visitor_id_no_side(self):
        assert yes_step_test.side(None) is None and yes_step_test.side("") is None

    def test_the_chat_takes_the_side_it_was_told_only_when_it_is_the_visitors(self, trip_v, now_v):
        for vid, said in ((trip_v, "trip"), (now_v, "now")):
            meta: dict = {}
            yes_step_test.tag(meta, vid, said)
            assert meta == {"yes_step": said}
        for vid, said in ((now_v, "trip"), (trip_v, "now")):
            meta = {}
            yes_step_test.tag(meta, vid, said)
            assert meta == {}, "a side the server did not give this visitor"
        assert yes_step_test.YES_STEP_HEALTH["not_tagged"] == 2
        # Nothing said (a card out of the test, a widget from before), or a word that is no side: nothing, not counted.
        for said in (None, "", "field", "TRIP"):
            meta = {}
            yes_step_test.tag(meta, trip_v, said)
            assert meta == {}
        assert yes_step_test.YES_STEP_HEALTH["not_tagged"] == 2

    def test_the_chats_side(self):
        assert yes_step_test.of({"yes_step": "trip"}) == "trip"
        assert yes_step_test.of({"yes_step": "now"}) == "now"
        assert yes_step_test.of({"yes_step": "other"}) is None
        assert yes_step_test.of({}) is None and yes_step_test.of(None) is None


# ══════════════════════════════════════════════════════════════
# The card's answer (/chat/proactive/offer)
# ══════════════════════════════════════════════════════════════

class TestOffer:
    def test_the_trip_side_names_the_routes_quote_and_the_button_sends_the_request(self, trip_v):
        out = _offer(trip_v)
        assert out["yes_step"] == "trip"
        assert out["confirm"]["message"] == _TRIP_LINE
        assert out["confirm"]["send"] == "Send my request"
        assert out["confirm"]["field"] == "email"
        # Everything else after the yes is as it was: its buttons one Back away, the card's own channel button.
        assert [b["kind"] for b in out["confirm"]["buttons"]] == ["sms", "email", "wait", "change"]
        assert out["channel"] == {"kind": "sms", "label": "Fares by text"}
        assert yes_step_test.YES_STEP_HEALTH["trip"] == 1

    def test_the_card_itself_is_the_same_on_both_sides(self, trip_v, now_v):
        trip, now = _offer(trip_v), _offer(now_v)
        for key in ("message", "quick_replies", "headline", "card_text", "channel", "contact_test"):
            assert trip[key] == now[key], key
        assert trip["quick_replies"][0] == "Yes, email me the fares"

    def test_the_now_side_keeps_the_words_and_the_button(self, now_v):
        out = _offer(now_v)
        assert out["yes_step"] == "now"
        assert "send" not in out["confirm"]
        assert out["confirm"] == _offer(now_v, send_label=False)["confirm"], "as a widget out of the test sees them"
        assert out["confirm"]["message"].startswith("Got it, New York → Paris")
        assert out["confirm"]["message"].endswith("What's your email address?")
        assert yes_step_test.YES_STEP_HEALTH["now"] == 1

    def test_with_the_sms_field_the_trip_line_asks_for_the_number(self, monkeypatch, trip_v):
        monkeypatch.setenv("CONTACT_FIELD_PHONE_CHANNEL", "sms")
        flags._reset_for_tests()
        out = _offer(trip_v)
        assert out["confirm"]["field"] == "sms"
        assert out["confirm"]["message"] == "What number should we text your New York–Paris quote to?"

    def test_on_a_computer_too(self, trip_v):
        out = _offer(trip_v, device="computer")
        assert out["confirm"]["message"] == _TRIP_LINE and out["yes_step"] == "trip"

    def test_a_widget_that_does_not_draw_the_servers_button_is_on_neither_side(self, trip_v):
        out = _offer(trip_v, send_label=False)
        assert "yes_step" not in out and "send" not in out["confirm"]
        assert out["confirm"]["message"].startswith("Got it, New York → Paris")
        assert yes_step_test.YES_STEP_HEALTH == {"trip": 0, "now": 0, "words_missing": 0, "not_tagged": 0}

    @pytest.mark.parametrize("trigger, trip", [
        ("ads", None),                                                  # another card
        ("quote", None),                                                # the quote card
        ("kayak", "part"),                                              # a Kayak card that knows part of the trip
    ])
    def test_other_cards_are_not_in_it(self, trip_v, trigger, trip):
        trip_ctx = _trip(depart_date=None, return_date=None) if trip == "part" else _trip()
        out = _offer(trip_v, trip_ctx, trigger=trigger)
        assert "yes_step" not in out
        assert "send" not in (out.get("confirm") or {})

    @pytest.mark.parametrize("lang", ["es", "fr"])
    def test_in_spanish_and_french_no_side_yet_and_counted(self, trip_v, lang):
        out = _offer(trip_v, lang=lang)
        assert "yes_step" not in out and "send" not in out["confirm"]
        assert "New York–Paris quote" not in out["confirm"]["message"]
        assert yes_step_test.YES_STEP_HEALTH["words_missing"] == 1
        assert yes_step_test.YES_STEP_HEALTH["trip"] == 0

    def test_the_cards_own_tested_sentence_keeps_its_words(self, monkeypatch, trip_v):
        monkeypatch.setattr(proactive, "beat_variant", lambda vid, trip: proactive.BEAT)
        out = _offer(trip_v)
        assert "yes_step" not in out
        assert out["confirm"]["message"].endswith("beat the price you saw, and email you. What's your email address?")

    def test_the_choice_side_of_the_contact_test_opens_no_field_and_is_not_in_it(self, monkeypatch):
        monkeypatch.setenv("CONTACT_FIELD_TEST_PERCENT", "50")
        flags._reset_for_tests()
        vid = _visitor(yes_step_test.TRIP, contact_field_test.CHOICE)
        out = _offer(vid)
        assert out["contact_test"] == "choice" and "yes_step" not in out
        assert out["confirm"]["message"].endswith("Where should they write: by text or by email?")

    def test_stopped_no_side_named(self, monkeypatch, trip_v):
        monkeypatch.setenv(yes_step_test.PERCENT_FLAG, "0")
        flags._reset_for_tests()
        out = _offer(trip_v)
        assert "yes_step" not in out and out["confirm"]["message"].startswith("Got it, New York → Paris")

    @pytest.mark.asyncio
    async def test_the_endpoint_takes_part_only_for_a_widget_that_says_so(self, trip_v):
        req = ProactiveOfferRequest(visitor_id=trip_v, trigger="kayak", trip=_trip(), site="bbc", device="phone",
                                    opens_field=True, send_label=True)
        assert req.send_label is True
        out = await proactive_offer(req)
        assert (out["yes_step"], out["confirm"]["message"]) == ("trip", _TRIP_LINE)
        for odd in ("yes", 1, "true", None):
            assert ProactiveOfferRequest(visitor_id=trip_v, trigger="kayak", send_label=odd).send_label is False
        old = ProactiveOfferRequest(visitor_id=trip_v, trigger="kayak", trip=_trip(), site="bbc", device="phone",
                                    opens_field=True)
        assert "yes_step" not in await proactive_offer(old)


# ══════════════════════════════════════════════════════════════
# The words
# ══════════════════════════════════════════════════════════════

class TestWords:
    def test_the_route_by_its_cities(self):
        assert proactive.route_words(_trip()) == "New York–Paris"
        assert proactive.route_words(_trip(origin_name="Toronto", origin_code="YYZ", destination_code="BUD")) == (
            "Toronto–Budapest")
        assert proactive.route_words(_trip(origin_code=None)) == "Paris", "no origin: the destination alone"
        assert proactive.route_words(None) == ""

    def test_email_sms_and_a_field_the_words_do_not_know(self):
        assert card_words.confirm_trip("Toronto–Budapest", "email") == (
            "Where should we email your Toronto–Budapest quote?")
        assert card_words.confirm_trip("Toronto–Budapest", "sms") == (
            "What number should we text your Toronto–Budapest quote to?")
        assert card_words.confirm_trip("X–Y", "fax") == card_words.confirm_trip("X–Y", "email")

    def test_no_amount_and_no_long_dash(self):
        for field in ("email", "sms"):
            text = card_words.confirm_trip(proactive.route_words(_trip()), field)
            assert not has_price(text) and "—" not in text


# ══════════════════════════════════════════════════════════════
# /chat/init: the side lands with the opening's label
# ══════════════════════════════════════════════════════════════

class TestInit:
    def test_init_takes_the_side_and_drops_anything_else(self):
        assert ChatInitRequest(proactive={"trigger": "kayak", "yes_step": "trip"}).proactive.yes_step == "trip"
        for odd in ("field", "TRIP", 1, None):
            assert ChatInitRequest(proactive={"trigger": "kayak", "yes_step": odd}).proactive.yes_step is None

    @pytest.mark.asyncio
    async def test_init_hands_the_checked_side_to_the_opening(self, trip_v, now_v):
        from app.api.chat import chat_init

        req = MagicMock()
        req.headers = {}
        req.client = MagicMock(host="127.0.0.1")
        for vid, said, expected in (
            (trip_v, "trip", {"yes_step": "trip"}),
            (now_v, "now", {"yes_step": "now"}),
            (now_v, "trip", None),   # not this visitor's side: not believed, the words as before
            (trip_v, None, None),    # out of the test, or a widget from before
        ):
            payload = ChatInitRequest(visitor_id=vid, proactive={"trigger": "kayak", "yes_step": said})
            with patch("app.api.chat.is_blocked", new=AsyncMock(return_value=False)), \
                 patch("app.services.conversation_service.get_or_create_conversation",
                       new=AsyncMock(return_value={"id": _CID})), \
                 patch("app.services.proactive.open_conversation",
                       new=AsyncMock(return_value={"content": "the opening", "created_at": "t"})) as opener:
                await chat_init(payload, req, None)
            assert opener.await_args.kwargs["contact"] == expected, said


# ══════════════════════════════════════════════════════════════
# The yes, answered and stored with the words the widget showed
# ══════════════════════════════════════════════════════════════

def _conv(meta=None):
    return {"id": _CID, "status": "active", "mode": "ai", "visitor_email": None, "visitor_phone": None,
            "metadata": {"proactive_trigger": "kayak", "proactive_trip": _trip().model_dump(mode="json"),
                         "site": "bbc", "contact_test": "field", "contact_field": "email", **(meta or {})}}


class _Saved:
    def __init__(self):
        self.rows = []

    async def __call__(self, cid, role, content, model_used=None, cost=0.0, live_extra=None):
        row = {"id": f"m{len(self.rows) + 1}", "role": role, "content": content,
               "created_at": f"2026-11-30T10:00:0{len(self.rows)}+00:00", "model_used": model_used}
        self.rows.append(row)
        return row


async def _yes(conv, message="Yes, email me the fares"):
    saved = _Saved()
    req = ChatRequest(message=message, conversation_id=_CID, visitor_id="visitor-0000000001", button="yes")
    with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value=conv)), \
         patch("app.db.supabase.count_messages", new=AsyncMock(return_value=0)), \
         patch("app.services.conversation_service.add_message", new=saved), \
         patch("app.services.closing.is_within_team_hours", return_value=True):
        out = await card_buttons.answer(req, message, {})
    return out, saved


class TestYes:
    @pytest.mark.asyncio
    async def test_the_trip_sides_yes_stores_the_line_the_widget_showed(self, trip_v):
        shown = _offer(trip_v)["confirm"]["message"]
        out, saved = await _yes(_conv({"yes_step": "trip"}))
        assert [r["role"] for r in saved.rows] == ["user", "ai"], "the tap is saved first"
        assert out.message == saved.rows[1]["content"] == shown == _TRIP_LINE
        assert [b["kind"] for b in out.buttons] == ["sms", "email", "wait", "change"]
        assert card_buttons.CARD_BUTTONS_HEALTH["yes"] == 1

    @pytest.mark.asyncio
    async def test_with_the_sms_field(self):
        out, _ = await _yes(_conv({"yes_step": "trip", "contact_field": "sms"}))
        assert out.message == "What number should we text your New York–Paris quote to?"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("meta", [{"yes_step": "now"}, {}, {"yes_step": "other"}])
    async def test_the_now_side_and_a_chat_out_of_the_test_keep_the_words(self, now_v, meta):
        out, saved = await _yes(_conv(meta))
        assert out.message == saved.rows[1]["content"]
        assert out.message.startswith("Got it, New York → Paris")
        assert out.message.endswith("What's your email address?")
        if meta.get("yes_step") == "now":
            assert out.message == _offer(now_v)["confirm"]["message"], "what the widget showed on the now side"

    @pytest.mark.asyncio
    async def test_the_trip_side_with_no_field_open_keeps_the_choice(self):
        conv = _conv({"yes_step": "trip"})
        conv["metadata"].pop("contact_test")
        conv["metadata"].pop("contact_field")
        out, _ = await _yes(conv, "Yes, send me fares")
        assert out.message.endswith("Where should they write: by text or by email?")
