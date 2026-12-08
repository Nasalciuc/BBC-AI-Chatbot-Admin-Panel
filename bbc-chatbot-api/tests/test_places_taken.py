"""The page's place a client took with the card goes on the lead as it leaves for the CRM (0.1, 8 Dec 2026).

A route page's card offers "the fares for Frankfurt"; the client leaves a contact in its field and goes. The page's
places stay off the lead until the client says them (#3823), so 39 of the month's 172 such chats reached the CRM as
"AAA → AAA". The contact left under the card is the client's yes to the place it named: when the client wrote nothing
after the question that followed, the lead takes the page's places for the sides it has none of, recorded as the
page's, and the CRM note says they were never confirmed in chat. (Names and addresses below are invented.)
"""

import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.db import supabase as db
from app.services import crm, lead_service, proactive

_PAGE = {"source": "route_page", "destination_code": "FRA", "destination_name": "Frankfurt", "cabin": "business"}
_ASK = {"next": "confirm", "code": "FRA", "place": "Frankfurt", "at": "2026-12-07T10:00:00+00:00",
        "user_message_id": "m-contact", "shown": "next"}


def _conv(ask=None, trip=None, **over) -> dict:
    meta = {"proactive_trip": dict(trip or _PAGE), "after_contact_ask": dict(ask or _ASK),
            "page_url": "https://buybusinessclass.com/business-class-flights/frankfurt"}
    return {"id": "conv-1", "visitor_email": "client@gmail.com", "visitor_phone": "", "metadata": meta, **over}


def _lead(**over) -> dict:
    page = {**_PAGE, "confirmed": False, "landed": ["cabin_class"]}
    return {"id": "lead-1", "conversation_id": "conv-1", "cabin_class": "business",
            "trip_notes": {"page_trip": page}, **over}


@pytest.fixture(autouse=True)
def _counters():
    for k in ("places_taken", "places_taken_failed", "places_taken_unread"):
        proactive.PROACTIVE_HEALTH[k] = 0
    yield


class _Db:
    """The reads and writes places_taken makes, as mocks."""

    def __init__(self, after=None, written=True, fresh=None, unread=False):
        self.after = AsyncMock(side_effect=RuntimeError("read failed")) if unread else AsyncMock(return_value=after or [])
        self.write = AsyncMock(return_value=written)
        self.mark = AsyncMock(return_value=None)
        self.fresh = AsyncMock(return_value=fresh)

    def __enter__(self):
        self._ps = [
            patch.object(db, "get_messages_after", self.after),
            patch.object(lead_service, "update_lead_from_entities", self.write),
            patch.object(proactive, "_mark_page_trip", self.mark),
            patch.object(lead_service, "get_or_create_lead", self.fresh),
        ]
        for p in self._ps:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._ps:
            p.stop()


class TestTaken:
    @pytest.mark.asyncio
    async def test_the_page_s_city_goes_on_the_lead(self):
        fresh = _lead(destination_code="FRA")
        with _Db(fresh=fresh) as d:
            out = await proactive.places_taken(_conv(), _lead())
        d.write.assert_awaited_once_with("conv-1", {"destination": "FRA"})
        assert d.after.await_args.args == ("conv-1", _ASK["at"])
        taken = d.mark.await_args.kwargs["taken"]
        assert taken["by"] == "card" and taken["ask"] == "confirm"
        assert out is fresh
        assert proactive.PROACTIVE_HEALTH["places_taken"] == 1

    @pytest.mark.asyncio
    async def test_a_route_page_gives_both_sides(self):
        trip = {"source": "route_page", "origin_code": "LAX", "origin_name": "Los Angeles",
                "destination_code": "BCN", "destination_name": "Barcelona"}
        with _Db(fresh=_lead()) as d:
            await proactive.places_taken(_conv(ask={**_ASK, "code": "BCN"}, trip=trip), _lead())
        d.write.assert_awaited_once_with("conv-1", {"destination": "BCN", "origin": "LAX"})

    @pytest.mark.asyncio
    async def test_only_the_side_the_lead_has_none_of(self):
        # The origin the client gave stays; the page's city fills the destination.
        with _Db(fresh=_lead()) as d:
            await proactive.places_taken(
                _conv(trip={**_PAGE, "origin_code": "JFK"}), _lead(origin_code="ORD"))
        d.write.assert_awaited_once_with("conv-1", {"destination": "FRA"})

    @pytest.mark.asyncio
    async def test_the_question_for_the_origin_city_counts_too(self):
        with _Db(fresh=_lead()) as d:
            await proactive.places_taken(_conv(ask={**_ASK, "next": "from_city"}), _lead())
        d.write.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_lead_read_again_fails_and_the_written_place_still_goes(self):
        with _Db(fresh=None):
            out = await proactive.places_taken(_conv(), _lead())
        assert out["destination_code"] == "FRA"


class TestNotTaken:
    """The paths that do not enter it (rule 5): each leaves the lead as it was, and writes nothing."""

    @pytest.mark.asyncio
    async def test_the_client_answered_the_question(self):
        with _Db(after=[{"role": "ai", "content": "…"}, {"role": "user", "content": "No, Dublin"}]) as d:
            out = await proactive.places_taken(_conv(), _lead())
        d.write.assert_not_awaited()
        assert out == _lead()

    @pytest.mark.asyncio
    async def test_only_our_messages_after_the_question_still_take(self):
        with _Db(after=[{"role": "ai", "content": "Before you go…"}], fresh=_lead()) as d:
            await proactive.places_taken(_conv(), _lead())
        d.write.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_lead_holds_another_destination(self):
        with _Db() as d:
            out = await proactive.places_taken(_conv(), _lead(destination_code="LIS"))
        d.after.assert_not_awaited()
        d.write.assert_not_awaited()
        assert out["destination_code"] == "LIS"

    @pytest.mark.asyncio
    async def test_the_lead_already_holds_the_page_s_city(self):
        with _Db() as d:
            await proactive.places_taken(_conv(), _lead(destination_code="FRA"))
        d.write.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ask", [
        None,
        {**_ASK, "next": "dates"},
        {**_ASK, "next": "extras", "code": None},
        {**_ASK, "user_message_id": None},     # the contact was not kept
        {**_ASK, "at": None},
        {**_ASK, "code": "MUC"},              # not the card's city
    ])
    async def test_no_question_that_named_the_page_s_place(self, ask):
        conv = _conv()
        if ask is None:
            del conv["metadata"]["after_contact_ask"]
        else:
            conv["metadata"]["after_contact_ask"] = ask
        with _Db() as d:
            out = await proactive.places_taken(conv, _lead())
        d.write.assert_not_awaited()
        assert out == _lead()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["kayak", "search"])
    async def test_a_search_the_visitor_ran_was_seeded_already(self, source):
        with _Db() as d:
            await proactive.places_taken(_conv(trip={**_PAGE, "source": source}), _lead())
        d.write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_lead_or_no_conversation(self):
        with _Db() as d:
            assert await proactive.places_taken(None, _lead()) == _lead()
            assert await proactive.places_taken(_conv(), None) is None
        d.write.assert_not_awaited()


class TestFailuresCounted:
    @pytest.mark.asyncio
    async def test_messages_unread_write_nothing_and_are_counted(self):
        with _Db(unread=True) as d:
            out = await proactive.places_taken(_conv(), _lead())
        d.write.assert_not_awaited()
        assert out == _lead()
        assert proactive.PROACTIVE_HEALTH["places_taken_unread"] == 1

    @pytest.mark.asyncio
    async def test_a_refused_write_is_counted_and_the_lead_goes_as_it_was(self):
        with _Db(written=False) as d:
            out = await proactive.places_taken(_conv(), _lead())
        d.mark.assert_not_awaited()
        assert out == _lead()
        assert proactive.PROACTIVE_HEALTH["places_taken_failed"] == 1
        assert proactive.PROACTIVE_HEALTH["places_taken"] == 0

    @pytest.mark.asyncio
    async def test_an_unreadable_trip_is_counted(self):
        conv = _conv()
        conv["metadata"]["proactive_trip"] = "FRA"
        with _Db() as d:
            await proactive.places_taken(conv, _lead())
        d.write.assert_not_awaited()
        assert proactive.PROACTIVE_HEALTH["places_taken_failed"] == 1


class TestTheDefaultsNote:
    """Which side the AAA stands for, once a lead can go with one side (rule 5: the lead with none keeps its line)."""

    @pytest.mark.parametrize("lead, line", [
        ({}, "route unknown — defaulted to AAA"),
        ({"destination_code": "FRA"}, "origin unknown — defaulted to AAA"),
        ({"origin_code": "JFK"}, "destination unknown — defaulted to AAA"),
    ])
    def test_the_side_defaulted(self, lead, line):
        assert line in crm.compute_defaults_notes(lead)

    def test_a_whole_route_defaults_nothing(self):
        notes = crm.compute_defaults_notes({"origin_code": "JFK", "destination_code": "FRA", "departure_date": "2027-05-01"})
        assert not any("defaulted to AAA" in n for n in notes)


class TestTheCrmNote:
    def test_the_note_says_how_the_place_came(self):
        lead = _lead(destination_code="FRA")
        lead["trip_notes"]["page_trip"].update(
            landed=["destination_code", "cabin_class"], taken={"by": "card", "ask": "confirm", "at": "x"})
        assert proactive.page_trip_note(lead) == (
            "Route from the page the client came from: the card offered its fares and the client left a contact "
            "under it, not confirmed in chat")
        # The record keeps how it was taken; the trip read back from it is the page's.
        assert proactive._unconfirmed_page_trip(lead).destination_code == "FRA"

    def test_a_seed_with_no_take_keeps_its_note(self):
        lead = _lead(destination_code="FRA")
        lead["trip_notes"]["page_trip"]["landed"] = ["destination_code", "cabin_class"]
        assert proactive.page_trip_note(lead) == (
            "Route and dates from the page the client came from, not confirmed in chat")


def _crm_client_ok():
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": {"id": "R-1"}}
    resp.text = ""
    client = MagicMock()
    client.post = AsyncMock(return_value=resp)
    return client


class TestTheCrmPush:
    @pytest.mark.asyncio
    async def test_the_row_carries_the_page_s_city_and_says_so(self):
        taken = _lead(destination_code="FRA")
        taken["trip_notes"]["page_trip"].update(
            landed=["destination_code", "cabin_class"], taken={"by": "card", "ask": "confirm", "at": "x"})
        client = _crm_client_ok()
        with _Db(fresh=taken), patch.object(crm, "_get_crm_client", return_value=client), \
                patch.object(crm.settings, "crm_api_url", "https://crm.test"), \
                patch.object(crm, "single_contact_ok", return_value=True):
            res = await crm.submit_abandoned_to_crm(_conv(), _lead())
        assert res.success
        payload = client.post.call_args.kwargs["json"]
        assert payload["flights"][0]["to"] == "FRA"
        note = payload.get("chat_context") or ""
        assert "the card offered its fares" in note
        assert "route unknown" not in note and "origin unknown — defaulted to AAA" in note

    @pytest.mark.asyncio
    async def test_a_client_who_answered_keeps_the_placeholder(self):
        client = _crm_client_ok()
        with _Db(after=[{"role": "user", "content": "Not sure yet"}]), \
                patch.object(crm, "_get_crm_client", return_value=client), \
                patch.object(crm.settings, "crm_api_url", "https://crm.test"), \
                patch.object(crm, "single_contact_ok", return_value=True):
            await crm.submit_abandoned_to_crm(_conv(), _lead())
        payload = client.post.call_args.kwargs["json"]
        assert payload["flights"][0]["to"] == "AAA"
        assert "route unknown" in (payload.get("chat_context") or "")
