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


def _taken_lead(**over) -> dict:
    """The lead as the one write leaves it: the page's city, and the record that says how it came."""
    lead = _lead(destination_code="FRA", **over)
    lead["trip_notes"]["page_trip"].update(
        landed=["destination_code", "cabin_class"],
        taken={"by": "card", "ask": "confirm", "at": "x", "sides": ["destination_code"]})
    return lead


_TAKEN = object()  # the default write: _taken_lead()


class _Db:
    """The reads and writes places_taken makes, as mocks. `written`: what the one write of the places returns (the
    lead as the write left it; PlacesFilled(row, False) for nothing to write, the row as read under the lock; None for
    a failed write). `fresh`: a second read of the lead, which places_taken must never need."""

    def __init__(self, after=None, written=_TAKEN, fresh=None, unread=False):
        self.after = AsyncMock(side_effect=RuntimeError("read failed")) if unread else AsyncMock(return_value=after or [])
        filled = lead_service.PlacesFilled(_taken_lead(), True) if written is _TAKEN else written
        self.fill = AsyncMock(return_value=filled)
        self.fresh = AsyncMock(return_value=fresh)

    def __enter__(self):
        self._ps = [
            patch.object(db, "get_messages_after", self.after),
            patch.object(lead_service, "fill_route_from_page", self.fill),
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
        with _Db() as d:
            out = await proactive.places_taken(_conv(), _lead())
        assert d.fill.await_args.args == ("conv-1", None, "FRA")
        assert d.after.await_args.args == ("conv-1", _ASK["at"])
        # The record that goes in the same write: the page's trip, what landed of it, and how the client took it.
        notes = d.fill.await_args.kwargs["notes_for"](_lead(destination_code="FRA"), {"destination_code": "FRA"})
        page = notes["page_trip"]
        assert page["taken"]["by"] == "card" and page["taken"]["ask"] == "confirm"
        assert page["taken"]["sides"] == ["destination_code"]
        assert "destination_code" in page["landed"] and page["confirmed"] is False
        assert d.fill.await_args.kwargs["contacts"]["visitor_email"] == "client@gmail.com"
        # The lead that goes is the one the write left; it is never read again.
        assert out is d.fill.return_value.lead
        d.fresh.assert_not_awaited()
        assert proactive.PROACTIVE_HEALTH["places_taken"] == 1

    @pytest.mark.asyncio
    async def test_a_route_page_gives_both_sides(self):
        trip = {"source": "route_page", "origin_code": "LAX", "origin_name": "Los Angeles",
                "destination_code": "BCN", "destination_name": "Barcelona"}
        with _Db() as d:
            await proactive.places_taken(_conv(ask={**_ASK, "code": "BCN"}, trip=trip), _lead())
        assert d.fill.await_args.args == ("conv-1", "LAX", "BCN")

    @pytest.mark.asyncio
    async def test_a_lead_with_the_page_s_city_still_takes_the_page_s_origin(self):
        with _Db() as d:
            await proactive.places_taken(_conv(trip={**_PAGE, "origin_code": "JFK"}), _lead(destination_code="FRA"))
        assert d.fill.await_args.args == ("conv-1", "JFK", "FRA")

    @pytest.mark.asyncio
    async def test_the_question_for_the_origin_city_counts_too(self):
        with _Db() as d:
            await proactive.places_taken(_conv(ask={**_ASK, "next": "from_city"}), _lead())
        d.fill.assert_awaited_once()

    def test_the_record_keeps_the_trip_type_the_seed_wrote(self):
        lead = _lead(destination_code="FRA", trip_type="one_way")
        lead["trip_notes"]["page_trip"]["landed"] = ["cabin_class", "trip_type"]
        trip = proactive.TripContext(**_PAGE)
        page = proactive._taken_notes(lead, trip, {"by": "card"})["page_trip"]
        assert "trip_type" in page["landed"] and "destination_code" in page["landed"]
        # Rule 5: a seed that wrote no trip type records none here either.
        page = proactive._taken_notes(_lead(destination_code="FRA"), trip, {"by": "card"})["page_trip"]
        assert "trip_type" not in page["landed"]

    @pytest.mark.asyncio
    async def test_the_place_never_goes_without_the_record_that_it_is_the_page_s(self):
        # CodeRabbit #321: a second read that failed sent the new route with the old trip_notes, and the CRM note took
        # the page's city for the client's. The lead that goes is the write's, route and record together.
        with _Db() as d:
            out = await proactive.places_taken(_conv(), _lead())
        d.fresh.assert_not_awaited()
        assert out["destination_code"] == "FRA"
        assert proactive.page_trip_note(out) == (
            "Destination from the page the client came from: the card offered its fares and the client left a "
            "contact under it, not confirmed in chat")


class TestNotTaken:
    """The paths that do not enter it (rule 5): each leaves the lead as it was, and writes nothing."""

    @pytest.mark.asyncio
    async def test_the_client_answered_the_question(self):
        with _Db(after=[{"role": "ai", "content": "…"}, {"role": "user", "content": "No, Dublin"}]) as d:
            out = await proactive.places_taken(_conv(), _lead())
        d.fill.assert_not_awaited()
        assert out == _lead()

    @pytest.mark.asyncio
    async def test_only_our_messages_after_the_question_still_take(self):
        with _Db(after=[{"role": "ai", "content": "Before you go…"}], fresh=_lead()) as d:
            await proactive.places_taken(_conv(), _lead())
        d.fill.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_lead_holds_another_destination(self):
        with _Db() as d:
            out = await proactive.places_taken(_conv(), _lead(destination_code="LIS"))
        d.after.assert_not_awaited()
        d.fill.assert_not_awaited()
        assert out["destination_code"] == "LIS"

    @pytest.mark.asyncio
    async def test_the_lead_already_holds_the_page_s_city(self):
        with _Db() as d:
            await proactive.places_taken(_conv(), _lead(destination_code="FRA"))
        d.fill.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_trip_notes_column_takes_nothing(self):
        # CodeRabbit #321: nothing could say the places are the page's (migration 040), so none go on the lead.
        lead = {k: v for k, v in _lead().items() if k != "trip_notes"}
        with _Db() as d:
            out = await proactive.places_taken(_conv(), lead)
        d.after.assert_not_awaited()
        d.fill.assert_not_awaited()
        assert out == lead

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
        d.fill.assert_not_awaited()
        assert out == _lead()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["kayak", "search"])
    async def test_a_search_the_visitor_ran_was_seeded_already(self, source):
        with _Db() as d:
            await proactive.places_taken(_conv(trip={**_PAGE, "source": source}), _lead())
        d.fill.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_lead_or_no_conversation(self):
        with _Db() as d:
            assert await proactive.places_taken(None, _lead()) == _lead()
            assert await proactive.places_taken(_conv(), None) is None
        d.fill.assert_not_awaited()


class TestFailuresCounted:
    @pytest.mark.asyncio
    async def test_messages_unread_write_nothing_and_are_counted(self):
        with _Db(unread=True) as d:
            out = await proactive.places_taken(_conv(), _lead())
        d.fill.assert_not_awaited()
        assert out == _lead()
        assert proactive.PROACTIVE_HEALTH["places_taken_unread"] == 1

    @pytest.mark.asyncio
    async def test_a_failed_write_is_counted_and_the_lead_goes_as_it_was(self):
        with _Db(written=None) as d:
            out = await proactive.places_taken(_conv(), _lead())
        d.fresh.assert_not_awaited()
        assert out == _lead()
        assert proactive.PROACTIVE_HEALTH["places_taken_failed"] == 1
        assert proactive.PROACTIVE_HEALTH["places_taken"] == 0

    @pytest.mark.asyncio
    async def test_control_nothing_left_to_fill_is_no_failure(self):
        # Rule 7: the lead as it stands under the lock had nothing to fill; that is not a failed write.
        with _Db(written=lead_service.PlacesFilled(_lead(), False)) as d:
            out = await proactive.places_taken(_conv(), _lead())
        d.fresh.assert_not_awaited()
        assert out == _lead()
        assert proactive.PROACTIVE_HEALTH["places_taken_failed"] == 0
        assert proactive.PROACTIVE_HEALTH["places_taken"] == 0

    @pytest.mark.asyncio
    async def test_a_destination_the_client_wrote_since_the_read_goes_to_the_crm(self):
        # CodeRabbit #321: the caller read the lead before the client's turn wrote Lisbon. The row under the lock has
        # it: nothing of the page's is written, and that row goes, never the older copy. Not counted as taken.
        now = _lead(destination_code="LIS")
        with _Db(written=lead_service.PlacesFilled(now, False)):
            out = await proactive.places_taken(_conv(), _lead())
        assert out is now and out["destination_code"] == "LIS"
        assert (proactive.PROACTIVE_HEALTH["places_taken"], proactive.PROACTIVE_HEALTH["places_taken_failed"]) == (0, 0)

    @pytest.mark.asyncio
    async def test_no_lead_row_under_the_lock_sends_the_lead_as_it_was(self):
        with _Db(written=lead_service.PlacesFilled({}, False)):
            out = await proactive.places_taken(_conv(), _lead())
        assert out == _lead()
        assert proactive.PROACTIVE_HEALTH["places_taken"] == 0

    @pytest.mark.asyncio
    async def test_an_unreadable_trip_is_counted(self):
        conv = _conv()
        conv["metadata"]["proactive_trip"] = "FRA"
        with _Db() as d:
            await proactive.places_taken(conv, _lead())
        d.fill.assert_not_awaited()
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
        # A record without "sides": the sides of the page's trip that landed.
        assert proactive.page_trip_note(lead) == (
            "Destination from the page the client came from: the card offered its fares and the client left a "
            "contact under it, not confirmed in chat")
        # The record keeps how it was taken; the trip read back from it is the page's.
        assert proactive._unconfirmed_page_trip(lead).destination_code == "FRA"

    def test_a_seed_with_no_take_keeps_its_note(self):
        lead = _lead(destination_code="FRA")
        lead["trip_notes"]["page_trip"]["landed"] = ["destination_code", "cabin_class"]
        assert proactive.page_trip_note(lead) == (
            "Route and dates from the page the client came from, not confirmed in chat")


_JFK_FRA = {"source": "route_page", "origin_code": "JFK", "origin_name": "New York",
            "destination_code": "FRA", "destination_name": "Frankfurt"}


def _taken_on(lead_after: dict, sides: list) -> dict:
    """The lead as places_taken leaves it on a JFK → FRA route page, its record written by _taken_notes."""
    trip = proactive.TripContext(**_JFK_FRA)
    notes = proactive._taken_notes(lead_after, trip, {"by": "card", "ask": "confirm", "at": "x", "sides": sides})
    return {**lead_after, "trip_notes": notes}


class TestTheTakenSides:
    """CodeRabbit #321: each side the card's write put on the lead keeps its line, whatever the client said of the
    other side; the line goes when the client replaces the side taken."""

    def test_a_destination_taken_beside_the_client_s_own_origin_keeps_its_line(self):
        lead = _taken_on(_lead(origin_code="ORD", destination_code="FRA"), ["destination_code"])
        assert proactive.page_trip_note(lead) == (
            "Destination from the page the client came from: the card offered its fares and the client left a "
            "contact under it, not confirmed in chat")

    def test_a_taken_destination_the_client_replaced_has_no_line(self):
        lead = _taken_on(_lead(origin_code="ORD", destination_code="FRA"), ["destination_code"])
        assert proactive.page_trip_note({**lead, "destination_code": "LIS"}) is None

    def test_control_both_sides_taken_are_the_route(self):
        lead = _taken_on(_lead(origin_code="JFK", destination_code="FRA"), ["destination_code", "origin_code"])
        assert proactive.page_trip_note(lead).startswith("Route from the page the client came from: the card")

    @pytest.mark.parametrize("replaced, kept", [
        ({"origin_code": "ORD"}, "Destination"),
        ({"destination_code": "LIS"}, "Origin"),
    ])
    def test_both_taken_and_one_replaced_keeps_the_line_for_the_other(self, replaced, kept):
        # CodeRabbit #321: the side the client did not replace is still the page's, never confirmed in chat.
        lead = _taken_on(_lead(origin_code="JFK", destination_code="FRA"), ["destination_code", "origin_code"])
        assert proactive.page_trip_note({**lead, **replaced}) == (
            f"{kept} from the page the client came from: the card offered its fares and the client left a contact "
            "under it, not confirmed in chat")

    def test_both_taken_and_both_replaced_has_no_line(self):
        lead = _taken_on(_lead(origin_code="JFK", destination_code="FRA"), ["destination_code", "origin_code"])
        assert proactive.page_trip_note({**lead, "origin_code": "ORD", "destination_code": "LIS"}) is None

    @pytest.mark.asyncio
    async def test_the_crm_row_says_the_destination_was_not_confirmed(self):
        # The whole path: the client's ORD stays, the page's FRA fills the destination, and the CRM note names it.
        lead = _taken_on(_lead(origin_code="ORD", destination_code="FRA"), ["destination_code"])
        client = _crm_client_ok()
        with _Db(written=lead_service.PlacesFilled(lead, True)), patch.object(crm, "_get_crm_client", return_value=client), \
                patch.object(crm.settings, "crm_api_url", "https://crm.test"), \
                patch.object(crm, "single_contact_ok", return_value=True):
            res = await crm.submit_abandoned_to_crm(_conv(trip=_JFK_FRA), _lead(origin_code="ORD"))
        assert res.success
        payload = client.post.call_args.kwargs["json"]
        assert (payload["flights"][0]["from"], payload["flights"][0]["to"]) == ("ORD", "FRA")
        assert "Destination from the page the client came from" in (payload.get("chat_context") or "")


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
        # The lead the write left goes to the CRM as it is, and no read of the lead stands in between (CodeRabbit #321).
        client = _crm_client_ok()
        with _Db(fresh=_lead()) as d, patch.object(crm, "_get_crm_client", return_value=client), \
                patch.object(crm.settings, "crm_api_url", "https://crm.test"), \
                patch.object(crm, "single_contact_ok", return_value=True):
            res = await crm.submit_abandoned_to_crm(_conv(), _lead())
        d.fresh.assert_not_awaited()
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

    @pytest.mark.asyncio
    async def test_the_client_s_destination_written_since_the_read_is_what_the_crm_gets(self):
        # CodeRabbit #321: the caller read the lead with no destination; the client's turn wrote Lisbon before the
        # lock. Nothing of the page's is written, and the CRM gets LIS, never the AAA placeholder of the older copy.
        now = _lead(destination_code="LIS")
        client = _crm_client_ok()
        with _Db(written=lead_service.PlacesFilled(now, False)), \
                patch.object(crm, "_get_crm_client", return_value=client), \
                patch.object(crm.settings, "crm_api_url", "https://crm.test"), \
                patch.object(crm, "single_contact_ok", return_value=True):
            res = await crm.submit_abandoned_to_crm(_conv(), _lead())
        assert res.success
        assert client.post.call_args.kwargs["json"]["flights"][0]["to"] == "LIS"
        assert proactive.PROACTIVE_HEALTH["places_taken"] == 0

    @pytest.mark.asyncio
    async def test_a_route_that_now_ends_where_it_starts_is_refused(self):
        # CodeRabbit #321: the lead the page's places left passes the same hygiene as the lead before them.
        same = _lead(origin_code="FRA", destination_code="FRA")
        client = _crm_client_ok()
        with _Db(written=lead_service.PlacesFilled(same, True)), patch.object(crm, "_get_crm_client", return_value=client), \
                patch.object(crm.settings, "crm_api_url", "https://crm.test"), \
                patch.object(crm, "single_contact_ok", return_value=True):
            res = await crm.submit_abandoned_to_crm(_conv(), _lead())
        assert not res.success and res.error == "gate:same_route"
        client.post.assert_not_called()


_STORED = {"id": "lead-1", "updated_at": "2026-12-08T20:00:00+00:00"}


def _table(rows, *, updated=True):
    """The leads table as the fill reads and writes it: a read gives `rows`; an update answers with the row as stored
    (here only the columns the database sets itself), or with none (`updated=False`), as when it matched nothing."""
    t = MagicMock()
    for name in ("select", "eq", "limit", "update"):
        getattr(t, name).return_value = t
    t.execute.side_effect = [MagicMock(data=rows), MagicMock(data=[dict(_STORED)] if updated else [])]
    return t


async def _run_now(fn, *args, **kwargs):
    return fn()


async def _fill(row, origin=None, destination="FRA", *, updated=True, contacts=None):
    """lead_service.fill_route_from_page on a lead row as it stands; returns (result, table, lock order)."""
    order = []
    table = _table([row] if row is not None else [], updated=updated)
    client = MagicMock()
    client.table.return_value = table
    lock = MagicMock()
    lock.acquire = AsyncMock(side_effect=lambda: order.append("acquire"))
    lock.release = MagicMock(side_effect=lambda: order.append("release"))
    with patch("app.db.supabase.get_client", return_value=client), \
            patch("app.db.supabase._run_sync", side_effect=_run_now), \
            patch.object(lead_service, "lead_lock", return_value=lock), \
            patch.object(lead_service, "_tell_the_panel_lead", new=AsyncMock()):
        out = await lead_service.fill_route_from_page(
            "conv-1", origin, destination, notes_for=lambda after, wrote: {"page_trip": {"to": after.get("destination_code"), "sides": sorted(wrote)}},
            contacts=contacts)
    return out, table, order


class TestTheOneWrite:
    """lead_service.fill_route_from_page: the places and their record in one write, decided under the lead's lock from
    the row as it stands then (CodeRabbit #321)."""

    @pytest.mark.asyncio
    async def test_the_places_and_their_record_go_in_one_update_under_the_lock(self):
        filled, table, order = await _fill(_lead(), origin="JFK", contacts={"visitor_email": "client@gmail.com"})
        out = filled.lead
        assert filled.written
        # The lead as the write left it: the row read under the lock, the update, and what the database answered.
        assert (out["origin_code"], out["destination_code"], out["route_display"]) == ("JFK", "FRA", "JFK → FRA")
        assert out["trip_notes"] == {"page_trip": {"to": "FRA", "sides": ["destination_code", "origin_code"]}}
        assert (out["cabin_class"], out["updated_at"]) == ("business", _STORED["updated_at"])
        assert order == ["acquire", "release"]
        table.update.assert_called_once()
        payload = table.update.call_args.args[0]
        assert payload["destination_code"] == "FRA" and payload["origin_code"] == "JFK"
        assert payload["trip_notes"] == {"page_trip": {"to": "FRA", "sides": ["destination_code", "origin_code"]}}
        assert payload["route_display"] == "JFK → FRA"
        assert payload["score"] == 25  # the whole route (15) and the email (10)

    @pytest.mark.asyncio
    async def test_a_side_the_client_wrote_since_is_never_written_over(self):
        # The caller read the lead before the client's turn wrote Lisbon; the row under the lock has it, and is what
        # comes back, for the caller to send (CodeRabbit #321).
        out, table, _ = await _fill(_lead(destination_code="LIS"), origin="JFK")
        assert out == (_lead(destination_code="LIS"), False)
        table.update.assert_not_called()

    @pytest.mark.asyncio
    async def test_control_the_origin_the_client_wrote_stays_and_the_destination_fills(self):
        out, table, _ = await _fill(_lead(origin_code="ORD"), origin="JFK")
        assert (out.lead["origin_code"], out.lead["destination_code"], out.written) == ("ORD", "FRA", True)
        assert "origin_code" not in table.update.call_args.args[0]

    @pytest.mark.asyncio
    async def test_never_a_route_that_ends_where_it_starts(self):
        out, table, _ = await _fill(_lead(origin_code="FRA"))
        assert out == (_lead(origin_code="FRA"), False)
        table.update.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_trip_notes_column_writes_nothing(self):
        row = {k: v for k, v in _lead().items() if k != "trip_notes"}
        out, table, order = await _fill(row)
        assert out == (row, False)
        table.update.assert_not_called()
        assert order == ["acquire", "release"]

    @pytest.mark.asyncio
    async def test_no_lead_row_writes_nothing(self):
        out, table, _ = await _fill(None)
        assert out == ({}, False)
        table.update.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_update_that_matched_nothing_is_a_failure_counted(self):
        before = lead_service.LEAD_WRITE_HEALTH["errors_since_boot"]
        out, _, order = await _fill(_lead(), updated=False)
        assert out is None
        assert lead_service.LEAD_WRITE_HEALTH["errors_since_boot"] == before + 1
        assert order == ["acquire", "release"]

    @pytest.mark.asyncio
    async def test_a_failed_read_is_a_failure_counted_and_the_lock_released(self):
        lock = MagicMock()
        lock.acquire = AsyncMock()
        before = lead_service.LEAD_WRITE_HEALTH["errors_since_boot"]
        with patch("app.db.supabase.get_client", side_effect=RuntimeError("down")), \
                patch.object(lead_service, "lead_lock", return_value=lock):
            out = await lead_service.fill_route_from_page("conv-1", None, "FRA", notes_for=lambda after, wrote: {})
        assert out is None
        lock.release.assert_called_once()
        assert lead_service.LEAD_WRITE_HEALTH["errors_since_boot"] == before + 1

    @pytest.mark.asyncio
    async def test_the_score_is_never_lowered(self):
        _, table, _ = await _fill(_lead(score=90))
        assert "score" not in table.update.call_args.args[0]
