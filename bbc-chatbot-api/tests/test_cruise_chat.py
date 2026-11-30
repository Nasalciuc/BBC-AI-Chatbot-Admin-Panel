"""The cruise chat of 29 Nov 2026, anonymised, through to its smile: the lead the agent reads at the end.

Its shape, from the stored chat (roles, which words each message held, the lead's fields; never its text): a
route page about Barcelona; two travellers in First from Indianapolis; a cruise that leaves on a day they must
land before, a return that is fixed; the email; then a wish ("overnight, lay down seats for bed"), the way back
from Rome, and ":)". The model answered the smile with a second goodbye, and the lead kept none of the wish, the
cruise or the way back. Every word, name and address below is invented; the dates are the shape, not the chat's.

The same three messages are read the same way in the three places a client writes after the contact: a chat
with Alex (the pipeline), a chat after the closing (_post_sale_reply) and a chat an agent holds (operator_card).
The lead is the real one (lead_service.update_lead_from_entities) over an in-memory table.
"""

import asyncio
import os
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

CID = "aaaaaaaa-bbbb-4ccc-8ddd-000000002911"

# Dates are relative to today: the suite also runs 120 days ahead (--as-of). The cruise sails on the 10th of a
# month seven months away; the client lands the day before and flies home on the 20th.
_AHEAD = datetime.now(timezone.utc).date() + timedelta(days=210)
_M = _AHEAD.strftime("%B")
SAILS_NOTE = f"Cruise sails 10 {_AHEAD.strftime('%b %Y')}: land by 9 {_AHEAD.strftime('%b')}"
HOME = _AHEAD.replace(day=20).isoformat()
PAGE = {"source": "route_page", "destination_code": "BCN", "destination_name": "Barcelona", "cabin": "business"}
META = {"site": "bbc", "proactive_trip": dict(PAGE)}
EMAIL = "client@example.com"

OPENING = "Hi, I'm Skye. Looking at business class to Barcelona? I can check today's fares for you."
CRUISE = (f"Our cruise leaves on the 10th of {_M}, so we need to arrive the day before. "
          f"We return on the 20th of {_M}.")
WISH = "We'd prefer to fly overnight, with lay down seats for bed in First class"
WAY_BACK = "Actually, the return is from Rome"
SMILE = ":)"

HISTORY = [
    {"role": "ai", "content": OPENING},
    {"role": "user", "content": "It's our 25th anniversary, the two of us would love to fly first class"},
    {"role": "ai", "content": "Congratulations! First is a lovely way to celebrate. Where will you fly from?"},
    {"role": "user", "content": "Indianapolis"},
    {"role": "ai", "content": "Indianapolis in First for two. When would you like to travel?"},
]


def _lead_before_the_cruise() -> dict:
    """The lead once the client gave the route's start, the travellers and the cabin."""
    return {"id": "L1", "conversation_id": CID, "origin_code": "IND", "destination_code": None,
            "cabin_class": "first", "passengers": 2, "trip_type": "round_trip", "departure_date": None,
            "return_date": None, "notes": None, "score": 30, "intent_signals": {"occasion": "anniversary"},
            "trip_notes": {"page_trip": {**PAGE, "confirmed": False, "landed": ["cabin_class"]},
                           "trip_type_source": "client"}}


class _Res:
    def __init__(self, data):
        self.data = data


class _Db:
    """The lead's and the conversation's rows, read and written as Supabase would."""

    def __init__(self, lead, conv):
        self.rows = {"leads": dict(lead), "conversations": dict(conv)}

    def table(self, name):
        return _Query(self, name)


class _Query:
    def __init__(self, db, name):
        self.db, self.name, self.op, self.payload = db, name, None, None

    def select(self, *_a, **_k):
        self.op = "select"
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def eq(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def execute(self):
        row = self.db.rows[self.name]
        if self.op == "select":
            return _Res([dict(row)])
        row.update(self.payload)
        return _Res([dict(row)])


@contextmanager
def _live(db):
    """The real lead writer over `db`; the panel's events written down."""
    from app.db import supabase
    from app.realtime.manager import manager
    from app.services import lead_service

    async def _sync(fn, *_a, **_k):
        await asyncio.sleep(0)
        return fn()

    events = []

    async def _push(channel, payload):
        events.append((channel, payload))

    async def _lead(cid, *_a, **_k):
        return dict(db.rows["leads"])

    with patch.object(supabase, "get_client", return_value=db), patch.object(supabase, "_run_sync", _sync), \
         patch.object(manager, "push", new=_push), \
         patch.object(lead_service, "get_or_create_lead", new=_lead), \
         patch("app.learning.outcomes.resolve_outcomes", new=AsyncMock()):
        yield events


class _Stop(Exception):
    """Raised at STEP 7 (validate_response): the turn's writes are done."""


async def _ai_turn(db, message, tool, history):
    """One message in a chat with Alex: the pipeline up to the merges, the model's turn being `tool`."""
    from app import flags
    from app.models.chat import VisitorInfo
    from app.pipeline.generator import GeneratedResponse
    from app.pipeline.orchestrator import _background_tasks, _pipeline

    conv = {"id": CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": dict(META),
            **{k: db.rows["conversations"].get(k) for k in ("visitor_name", "visitor_email", "visitor_phone")}}
    flags._reset_for_tests()
    with ExitStack() as stack:
        for target, value in (
            ("app.services.conversation_service.get_or_create_conversation", AsyncMock(return_value=conv)),
            ("app.services.conversation_service.add_message", AsyncMock(return_value={"id": "m-user"})),
            ("app.pipeline.orchestrator.db.get_recent_messages",
             AsyncMock(return_value=history + [{"role": "user", "content": message}])),
            ("app.services.moderation.moderate_message", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_conversation", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_lead", AsyncMock()),
            ("app.pipeline.orchestrator.db.get_today_cost", AsyncMock(return_value=0.0)),
        ):
            stack.enter_context(patch(target, new=value))
        stack.enter_context(patch("app.pipeline.intent.claude_classify", return_value=(None, 0.0)))
        stack.enter_context(patch("app.pipeline.orchestrator.validate_response", side_effect=_Stop()))
        stack.enter_context(patch(
            "app.pipeline.orchestrator.generate_response",
            return_value=GeneratedResponse(text="(the model's words)", model_used="sonnet", tool_entities=tool),
        ))
        with pytest.raises(_Stop):
            await _pipeline(CID, message, "sales", VisitorInfo(), None, _persist_state={"ai_persisted": False})
    for t in list(_background_tasks):
        t.cancel()
    flags._reset_for_tests()


def _ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


class _Rows:
    """The chat's messages for the chat route: read, and added to."""

    def __init__(self, rows):
        self.rows, self.added = list(rows), []

    async def recent(self, cid, limit=5, **_):
        return [dict(r) for r in self.rows[-limit:]]

    async def add(self, cid, role, content, model_used=None, cost=0.0, **_):
        row = {"id": f"m{len(self.rows)}", "role": role, "content": content, "created_at": _ago(0)}
        self.rows.append(row)
        self.added.append((role, content))
        return row


def _the_trip_the_agent_reads(db):
    lead = db.rows["leads"]
    return {
        "route": (lead["origin_code"], lead["destination_code"]),
        "page": lead["trip_notes"]["page_trip"]["destination_code"],
        "cabin": lead["cabin_class"],
        "travellers": lead["passengers"],
        "dates": (lead["departure_date"], lead["return_date"]),
        "must_haves": (lead.get("intent_signals") or {}).get("must_haves"),
        "notes": [ln for ln in (lead.get("notes") or "").splitlines() if not ln.startswith("Chat: ")],
        "email": db.rows["conversations"].get("visitor_email"),
    }


EXPECTED = {
    # The client never wrote Barcelona, nor said yes to it: it stays the page's (page_place, #3823), and the
    # agent's Trip card shows it as "From the page: To Barcelona". The route's start is the client's.
    "route": ("IND", None),
    "page": "BCN",
    "cabin": "first",
    "travellers": 2,
    # The departure is the agent's to set against the cruise: the day the ship sails was never the flight's.
    "dates": (None, HOME),
    "must_haves": "lie-flat seat; overnight flight",
    "notes": [SAILS_NOTE, "Return from Rome (airport not confirmed)"],
    "email": EMAIL,
}


@pytest.mark.asyncio
async def test_the_cruise_chat_with_alex_through_to_the_smile():
    db = _Db(_lead_before_the_cruise(), {"visitor_name": None, "visitor_email": None, "visitor_phone": None})
    history = list(HISTORY)
    with _live(db) as events:
        # The model's tool read the ship's day as the flight's, as it did in the chat: it is held.
        await _ai_turn(db, CRUISE, {"departure_date": _AHEAD.replace(day=9).isoformat(), "return_date": HOME},
                       history)
        history += [{"role": "user", "content": CRUISE},
                    {"role": "ai", "content": "Lovely. What's the best email for your consultant?"}]
        await _ai_turn(db, EMAIL, {}, history)
        history += [{"role": "user", "content": EMAIL},
                    {"role": "ai", "content": "Thank you! Your consultant will email you with First options."}]
        await _ai_turn(db, WISH, {"cabin_class": "first"}, history)
        history += [{"role": "user", "content": WISH},
                    {"role": "ai", "content": "Overnight with a lie-flat seat, noted."}]
        # The tool took "from Rome" for the trip's origin: held, and the way back is a note.
        await _ai_turn(db, WAY_BACK, {"origin": "FCO"}, history)
        history += [{"role": "user", "content": WAY_BACK},
                    {"role": "ai", "content": "Got it, your consultant will check flights home from Rome."}]

    rows = _Rows([{**m, "id": f"h{i}", "created_at": _ago(600 - i)} for i, m in enumerate(history)])
    from tests.test_after_contact import _chat  # the chat route with the contact on the chat

    resp, pipeline, _ = await _chat(SMILE, rows)
    assert resp.message == "" and rows.added == [("user", SMILE)]  # kept, and no second goodbye
    pipeline.assert_not_awaited()

    assert _the_trip_the_agent_reads(db) == EXPECTED
    # The agent's open chat was told what changed, by the columns' names, never their values.
    lead_events = [p for c, p in events if c == f"op:{CID}" and p.get("event") == "lead"]
    assert lead_events and all(set(p) == {"event", "fields"} for p in lead_events)
    assert any("intent_signals" in p["fields"] for p in lead_events)
    assert any("notes" in p["fields"] for p in lead_events)


@pytest.mark.asyncio
async def test_the_same_three_after_the_closing_are_named_back_and_saved():
    from app.api import chat as chat_api

    lead = {**_lead_before_the_cruise(), "return_date": HOME, "notes": SAILS_NOTE}
    db = _Db(lead, {"visitor_email": EMAIL})
    rows = _Rows([{"id": "a1", "role": "ai", "content": "Thank you! Your consultant will email you soon.",
                   "created_at": _ago(300)}])
    with _live(db), \
         patch.object(chat_api.db, "get_recent_messages", new=rows.recent), \
         patch.object(chat_api.conversation_service, "add_message", new=rows.add), \
         patch("app.services.closing.is_within_team_hours", return_value=True):
        replies = [(await chat_api._post_sale_reply(CID, m)).message for m in (WISH, WAY_BACK, SMILE)]

    assert replies == [
        "Noted: lie-flat seat and overnight flight. Your consultant will see it with your request.",
        "Noted: return from Rome. Your consultant will confirm the airport.",
        "",
    ]
    assert [r for r, _ in rows.added] == ["user", "ai", "user", "ai", "user"]  # the smile: no answer stored
    assert _the_trip_the_agent_reads(db) == EXPECTED


@pytest.mark.asyncio
async def test_the_same_three_to_an_agent_reach_the_card_and_say_nothing():
    from app.pipeline import operator_card

    lead = {**_lead_before_the_cruise(), "return_date": HOME, "notes": SAILS_NOTE}
    db = _Db(lead, {"visitor_email": EMAIL})
    with _live(db) as events:
        for message in (WISH, WAY_BACK, SMILE):
            await operator_card.extract_and_push(CID, message)
    assert _the_trip_the_agent_reads(db) == EXPECTED
    # No word to the client from this path; the card is told, by the columns' names.
    assert all(c == f"op:{CID}" for c, _ in events)
    assert {p.get("event") for _, p in events} == {"lead"}


@pytest.mark.asyncio
async def test_a_resend_of_the_wish_after_the_closing_saves_it_once():
    from app.api import chat as chat_api

    db = _Db({**_lead_before_the_cruise(), "return_date": HOME}, {"visitor_email": EMAIL})
    rows = _Rows([{"id": "a1", "role": "ai", "content": "Thank you!", "created_at": _ago(300)}])
    with _live(db), \
         patch.object(chat_api.db, "get_recent_messages", new=rows.recent), \
         patch.object(chat_api.conversation_service, "add_message", new=rows.add), \
         patch("app.services.closing.is_within_team_hours", return_value=True):
        for _ in range(2):
            await chat_api._post_sale_reply(CID, WAY_BACK)
            await chat_api._post_sale_reply(CID, WISH)
    lead = db.rows["leads"]
    assert lead["intent_signals"]["must_haves"] == "lie-flat seat; overnight flight"
    assert lead["notes"].count("Return from Rome (airport not confirmed)") == 1


# ── The lead writer's two new parts ──────────────────────────


@pytest.mark.asyncio
async def test_a_note_line_goes_once_and_before_our_chat_line():
    from app.services import lead_service

    db = _Db({"id": "L1", "notes": "Itinerary: IND → BCN\nChat: Occasion=anniversary", "score": 0}, {})
    with _live(db):
        for _ in range(2):
            await lead_service.update_lead_from_entities(CID, {"_note_lines": ["Return from Rome (airport not confirmed)"]})
    assert db.rows["leads"]["notes"] == ("Itinerary: IND → BCN\nReturn from Rome (airport not confirmed)\n"
                                         "Chat: Occasion=anniversary")


@pytest.mark.asyncio
async def test_the_panel_is_told_only_when_the_lead_changed():
    from app.services import lead_service

    db = _Db({"id": "L1", "notes": None, "score": 10}, {"visitor_email": None})
    with _live(db) as events:
        await lead_service.update_lead_from_entities(CID, {"email": EMAIL})  # the chat's row alone
        await lead_service.update_lead_from_entities(CID, {"must_haves": "aisle seat"})
    kinds = [p["event"] for _, p in events]
    assert kinds == ["contact", "lead"]
    assert events[1][1]["fields"] == ["intent_signals", "notes"]  # the columns, never "aisle seat"
    assert EMAIL not in str(events)


@pytest.mark.asyncio
async def test_a_lead_write_that_fails_tells_the_panel_nothing():
    from app.services import lead_service

    class _Failing(_Db):
        def table(self, name):
            q = _Query(self, name)
            if name == "leads":
                real = q.execute

                def execute():
                    if q.op == "update":
                        raise ConnectionError("write refused")
                    return real()
                q.execute = execute
            return q

    db = _Failing({"id": "L1", "notes": None, "score": 10}, {})
    with _live(db) as events:
        ok = await lead_service.update_lead_from_entities(CID, {"must_haves": "aisle seat"})
    assert ok is False and events == []


@pytest.mark.asyncio
async def test_the_trip_saved_is_told_even_when_the_chat_s_write_failed():
    """CodeRabbit #298: the conversation's write failed and the lead's landed. The trip is saved, so the open Trip
    card is told (the `lead` event); the contact was not, so no `contact` event, and the call still says False."""
    from app.services import lead_service

    class _ChatRefused(_Db):
        def table(self, name):
            q = _Query(self, name)
            if name == "conversations":
                real = q.execute

                def execute():
                    if q.op == "update":
                        raise ConnectionError("write refused")
                    return real()
                q.execute = execute
            return q

    db = _ChatRefused({"id": "L1", "notes": None, "score": 10}, {"visitor_email": None})
    with _live(db) as events:
        ok = await lead_service.update_lead_from_entities(CID, {"email": EMAIL, "must_haves": "aisle seat"})
    assert ok is False
    assert [p["event"] for _, p in events] == ["lead"]
    assert db.rows["leads"]["intent_signals"]["must_haves"] == "aisle seat"
