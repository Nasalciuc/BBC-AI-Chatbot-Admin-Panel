"""The dates question after the contact (30 Nov 2026, the owner).

A London to Jakarta search, May 12 to June 1 2027, one adult in Business: the client left an email and read "Done, an
agent will email your fares ... Anything they should know?". The first sentence closed the request; the second left
the client to think of what else to say. With the route and the dates known, the new arm of the A/B says the contact
back for that quote and asks the one choice that makes it better, with three buttons: keep the dates, check nearby
dates, change the trip. A time is said only where the team can keep it, as the time of the first contact.

Every contact, route and date here is invented."""

import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags  # noqa: E402
from app.models.trip_context import TripContext  # noqa: E402
from app.pipeline import card_buttons  # noqa: E402
from app.services import card_words, closing  # noqa: E402
from app.services.card_words import TripDates  # noqa: E402
from tests.test_card_buttons import _buttons_patches, _conv, _req  # noqa: E402


def _next_year(month: int, day: int) -> date:
    return date(date.today().year + 1, month, day)


MAY12, JUNE1 = _next_year(5, 12), _next_year(6, 1)
# A search's dates stay within its 400 days ahead (TripContext) on the CI's run 120 days from now too.
OUT = date.today() + timedelta(days=60)
BACK = OUT + timedelta(days=20)
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")


def _said(d: date) -> str:
    return f"{_MONTHS[d.month - 1]} {d.day}"


@pytest.fixture(autouse=True)
def _clean():
    flags._reset_for_tests()
    closing._reset_presence_for_tests()
    saved = dict(card_buttons.CARD_BUTTONS_HEALTH)
    yield
    card_buttons.CARD_BUTTONS_HEALTH.clear()
    card_buttons.CARD_BUTTONS_HEALTH.update(saved)
    closing._reset_presence_for_tests()
    flags._reset_for_tests()


def _search(**over) -> TripContext:
    data = {"source": "kayak", "origin_code": "LHR", "destination_code": "CGK", "depart_date": OUT,
            "return_date": BACK, "trip_type": "round_trip", "cabin": "business", "adults": 1}
    data.update(over)
    return TripContext(**data)


class TestTheTripSaidBack:
    def test_the_clients_search(self):
        assert card_words.trip_dates(_search(), {}) == TripDates("London", "Jakarta", OUT, BACK)

    def test_the_leads_route_and_dates_come_first(self):
        lead = {"origin_code": "ORD", "destination_code": "LHR", "departure_date": MAY12.isoformat(),
                "return_date": JUNE1.isoformat()}
        assert card_words.trip_dates(_search(), lead) == TripDates("Chicago", "London", MAY12, JUNE1)

    def test_one_way_says_one_date(self):
        assert card_words.trip_dates(_search(trip_type="one_way", return_date=None), {}) == TripDates(
            "London", "Jakarta", OUT, None)

    def test_a_code_with_no_city_we_know_is_left_unnamed(self):
        lead = {"origin_code": "XYZ", "destination_code": "CGK", "departure_date": MAY12.isoformat()}
        assert card_words.trip_dates(None, lead) == TripDates(None, "Jakarta", MAY12, None)

    @pytest.mark.parametrize("trip, lead", [
        # The dates' move said already: fixed, flexible, a window.
        (_search(), {"intent_signals": {"date_flexible": False}}),
        (_search(), {"intent_signals": {"date_flexible": True}}),
        (_search(), {"intent_signals": {"dates_window": True}}),
        (_search(), {"dates_flexibility": "exact"}),
        # A trip of more legs, a rough time only, no dates, no route.
        (_search(), {"trip_type": "multi_city"}),
        (None, {"origin_code": "ORD", "destination_code": "LHR", "intent_signals": {"travel_when": "June"}}),
        (_search(depart_date=None, return_date=None), {}),
        (None, {"destination_code": "LHR", "departure_date": MAY12.isoformat()}),
        # A departure already gone.
        (None, {"origin_code": "ORD", "destination_code": "LHR",
                "departure_date": (date.today() - timedelta(days=1)).isoformat()}),
        # The page's own trip is not the client's until they say it (#3823).
        (_search(source="route_page"), {}),
        (_search(source="title"), {}),
    ])
    def test_control_no_dates_question(self, trip, lead):
        assert card_words.trip_dates(trip, lead) is None


class TestTheWords:
    _TRIP = TripDates("London", "Jakarta", MAY12, JUNE1)

    def test_the_owners_words(self):
        assert card_words.dates_question("email", "en", self._TRIP, True, agent_online=True) == (
            "Thanks. I've saved your email for the London to Jakarta quote. An agent will contact you within about 30 "
            "minutes. Should we keep May 12 and June 1, or check nearby dates too?")

    @pytest.mark.parametrize("kind, head", [
        ("sms", "Thanks. I've saved your number for the London to Jakarta quote."),
        ("whatsapp", "Thanks. I've saved your WhatsApp number for the London to Jakarta quote."),
        ("email", "Thanks. I've saved your email for the London to Jakarta quote."),
    ])
    def test_each_channel(self, kind, head):
        assert card_words.dates_question(kind, "en", self._TRIP, True, agent_online=True).startswith(head + " ")

    def test_one_way_and_a_city_we_cannot_name(self):
        text = card_words.dates_question("email", "en", TripDates(None, "Jakarta", MAY12, None), True,
                                         agent_online=True)
        assert text.startswith("Thanks. I've saved your email for your quote. ")
        assert text.endswith("Should we keep May 12, or check nearby dates too?")

    @pytest.mark.parametrize("team, agent, at, time", [
        # The team at its desks and an agent online now: the minutes, as the first contact.
        (True, True, None, "An agent will contact you within about 30 minutes."),
        # One of the two: no number.
        (True, False, None, "An agent will contact you soon."),
        (False, True, None, "An agent will contact you soon."),
        # Neither: the team's next hours. December is EST (UTC-5).
        (False, False, datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc), "Our team is back at 9 AM ET."),
        (False, False, datetime(2026, 12, 7, 23, 30, tzinfo=timezone.utc), "Our team is back tomorrow at 9 AM ET."),
        (False, False, datetime(2026, 12, 11, 23, 30, tzinfo=timezone.utc), "Our team is back on Monday at 9 AM ET."),
        (False, False, datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc), "Our team is back on Monday at 9 AM ET."),
        (False, False, datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), "Our team is back tomorrow at 9 AM ET."),
    ])
    def test_a_time_only_where_the_team_can_keep_it(self, team, agent, at, time):
        text = card_words.dates_question("email", "en", self._TRIP, team, agent_online=agent, now=at)
        assert text == (f"Thanks. I've saved your email for the London to Jakarta quote. {time} Should we keep May 12 "
                        f"and June 1, or check nearby dates too?")
        assert "fares" not in text and "—" not in text and text.endswith("?")

    def test_control_the_hours_unknown_say_no_time(self):
        # In the hours by the clock while the caller read them as over: no time rather than a wrong one.
        at = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
        assert card_words.contact_time("en", False, False, at) == ""

    def test_in_spanish_and_french(self):
        es = card_words.dates_question("email", "es", self._TRIP, True, agent_online=True)
        assert es == ("Gracias. He guardado su correo para la cotización de London a Jakarta. Un agente le contactará "
                      "en unos 30 minutos. ¿Mantenemos el 12 de mayo y el 1 de junio, o revisamos también fechas "
                      "cercanas?")
        fr = card_words.dates_question("sms", "fr", self._TRIP, False, agent_online=False,
                                       now=datetime(2026, 12, 11, 23, 30, tzinfo=timezone.utc))
        assert fr == ("Merci. J'ai noté votre numéro pour votre devis de London à Jakarta. Notre équipe revient lundi "
                      "à 9 h (heure de New York). Gardons-nous le 12 mai et le 1er juin, ou regardons-nous aussi les "
                      "dates proches ?")

    @pytest.mark.parametrize("lang, back, labels", [
        ("en", JUNE1, ["Keep these dates", "Check nearby dates", "Change trip"]),
        ("en", None, ["Keep this date", "Check nearby dates", "Change trip"]),
        ("es", JUNE1, ["Mantener las fechas", "Ver fechas cercanas", "Cambiar el viaje"]),
        ("fr", None, ["Garder cette date", "Dates proches", "Modifier le voyage"]),
    ])
    def test_the_three_buttons(self, lang, back, labels):
        buttons = card_words.dates_buttons(lang, TripDates("London", "Jakarta", MAY12, back))
        assert [b["kind"] for b in buttons] == ["keep_dates", "near_dates", "change_trip"]
        assert [b["label"] for b in buttons] == labels
        # Messenger's quick replies hold 20 characters (messenger_channel._quick_replies).
        assert all(len(b["label"]) <= 20 for b in buttons)


class TestTheTeamsHours:
    @pytest.mark.parametrize("at, back", [
        (datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc), "today"),       # Monday 7:00 ET
        (datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc), None),          # Wednesday 10:00 ET: at its desks
        (datetime(2026, 12, 9, 23, 30, tzinfo=timezone.utc), "tomorrow"),   # Wednesday 18:30 ET
        (datetime(2026, 12, 11, 23, 30, tzinfo=timezone.utc), "monday"),    # Friday 18:30 ET
        (datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc), "monday"),     # Saturday
        (datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), "tomorrow"),   # Sunday
    ])
    def test_when_the_team_is_back(self, at, back):
        assert closing.team_back(at) == back


def _patches(conv, lead, online=(), recorded=True):
    saved, ps = _buttons_patches(conv, lead=lead, online=online)
    record = AsyncMock(return_value=recorded)
    ps.append(patch("app.db.supabase.patch_conversation_presence", new=record))
    return saved, ps, record


async def _email_tap(monkeypatch, percent, conv, lead, online=()):
    monkeypatch.setenv("AFTER_CONTACT_NEXT_DETAIL_PERCENT", str(percent))
    saved, ps, record = _patches(conv, lead, online)
    for p in ps:
        p.start()
    try:
        out = await card_buttons.answer(_req("email", "Email: ana@example.com"), "Email: ana@example.com", {})
    finally:
        for p in ps:
            p.stop()
    return out, saved, record


def _searched_card():
    return _conv({"proactive_trigger": "kayak", "proactive_trip": _search().model_dump(mode="json")})


class TestAfterTheEmail:
    @pytest.mark.asyncio
    async def test_the_new_arm_asks_the_dates_with_three_buttons(self, monkeypatch):
        out, saved, record = await _email_tap(monkeypatch, 100, _searched_card(), {"id": "L1", "intent_signals": {}},
                                              online=[{"id": "agent-1"}])
        assert out.message == ("Thanks. I've saved your email for the London to Jakarta quote. An agent will contact "
                               f"you within about 30 minutes. Should we keep {_said(OUT)} and {_said(BACK)}, or check "
                               "nearby dates too?")
        assert [b["kind"] for b in out.buttons] == ["keep_dates", "near_dates", "change_trip"]
        assert out.quick_replies == ["Keep these dates", "Check nearby dates", "Change trip"]
        assert saved.rows[-1]["content"] == out.message
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert (ask["shown"], ask["next"], ask["awaits"]) == ("next", "flex", ["date_flexible"])
        assert ask["dates"] == {"depart": OUT.isoformat(), "back": BACK.isoformat()}

    @pytest.mark.asyncio
    async def test_no_agent_online_in_the_hours_says_soon(self, monkeypatch):
        out, _, _ = await _email_tap(monkeypatch, 100, _searched_card(), {"id": "L1", "intent_signals": {}})
        assert " An agent will contact you soon. Should we keep " in out.message

    @pytest.mark.asyncio
    async def test_the_team_away_says_its_hours(self, monkeypatch):
        with patch("app.services.closing.team_back", return_value="monday"):
            monkeypatch.setattr(card_buttons, "_team_online", lambda: False)
            out, _, _ = await _email_tap(monkeypatch, 100, _searched_card(), {"id": "L1", "intent_signals": {}})
        assert " Our team is back on Monday at 9 AM ET. Should we keep " in out.message

    @pytest.mark.asyncio
    async def test_control_the_other_arm_keeps_the_words_and_no_buttons(self, monkeypatch):
        out, _, record = await _email_tap(monkeypatch, 0, _searched_card(), {"id": "L1", "intent_signals": {}})
        assert out.message == ("Done, an agent will email your fares to ana@example.com within about 30 minutes. "
                               "Anything they should know, like flexible dates or an airline you prefer? Write it "
                               "here.")
        assert out.buttons is None
        # The control's record says what the new words would have asked, the funnel compares like with like.
        assert record.await_args.args[1][card_buttons.ASK_KEY]["next"] == "flex"

    @pytest.mark.asyncio
    async def test_control_dates_said_flexible_get_the_extras_question(self, monkeypatch):
        lead = {"id": "L1", "origin_code": "ORD", "destination_code": "LHR", "departure_date": MAY12.isoformat(),
                "intent_signals": {"date_flexible": True}}
        out, _, _ = await _email_tap(monkeypatch, 100, _conv(), lead)
        assert out.message.endswith("like a fixed arrival date or a limit on stops?")
        assert out.buttons is None
