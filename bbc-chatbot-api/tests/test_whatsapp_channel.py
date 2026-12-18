"""WhatsApp, the chatbot's side (app.services.whatsapp_channel, the CRM-chatbot
WhatsApp contract v1 of 14 Dec 2026).

The CRM is the gateway: it signs each call with the shared chat lead key, waits for the answer and sends the replies.
Here: the call it signs, the person's chat, the widget's own turn, when the lead is ready and what the CRM gets for
it, when a person is wanted, the reminder, that nothing pushes a WhatsApp chat to the CRM, and the switch. Every
number, name and text here is invented. The model is never called: the turn is a fake, or generate_response is.
"""

import json
import os
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import flags  # noqa: E402
from app.infra import redis_client  # noqa: E402
from app.models.chat import ChatResponse, VisitorInfo  # noqa: E402
from app.services import whatsapp_channel as wa  # noqa: E402
from app.services.crm import CRMResult  # noqa: E402
from config.settings import settings  # noqa: E402
from tests.fake_redis import FakeRedis  # noqa: E402

PHONE = "+14155550123"
CONV = "c0000000-0000-4000-8000-0000000000a1"
SECRET = "shared-chat-key-for-tests"
VID = wa.visitor_id_for(PHONE)


def now_iso(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def event(**over) -> wa.InboundEvent:
    data = {"event_id": "SM0001", "kind": "message", "crm_conversation_id": 1234, "phone": PHONE,
            "profile_name": "Johnny", "text": "Hi, I need business class to Paris", "attachments": [],
            "site": "bbc", "timestamp": 1797260000}
    data.update(over)
    return wa.InboundEvent(**data)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for k in wa.WHATSAPP_HEALTH:
        wa.WHATSAPP_HEALTH[k] = 0
    wa._ANSWERS.clear()
    wa._RUNNING.clear()
    wa._PERSON.clear()
    monkeypatch.delenv("WHATSAPP_CHANNEL", raising=False)
    monkeypatch.setattr(settings, "crm_chat_api_key", SECRET)
    flags._reset_for_tests()
    yield
    flags._reset_for_tests()


@pytest.fixture
def redis():
    r = FakeRedis()
    redis_client.set_client_for_tests(r)
    with patch("config.settings.settings.redis_url", "redis://fake"):
        yield r
    redis_client.set_client_for_tests(None)


class Chat:
    """The database and the chat's turn as the tests set them."""

    def __init__(self, latest=None, conv=None, lead=None):
        self.rows: list[dict] = []
        self.latest = {} if latest is None else latest
        self.conv = conv or {"id": CONV, "status": "active", "mode": "ai",
                             "metadata": {"chat_channel": "whatsapp", "whatsapp_state": "collecting"}}
        self.lead = lead if lead is not None else {"id": "lead-1", "conversation_id": CONV}
        self.requests: list = []
        self.patches: list[dict] = []
        self.updates: list[dict] = []
        self.answer = None
        self.marked = AsyncMock(return_value={"id": "lead-1"})

    async def add_message(self, conversation_id, role, content, model_used=None, cost=0.0, *, message_id=None,
                          on_stored=None):
        from app.db.supabase import StoredBefore

        before = next((r for r in self.rows if message_id and r["id"] == message_id), None)
        if before is not None:
            return StoredBefore(before)
        row = {"id": message_id or f"r{len(self.rows) + 1}", "conversation_id": conversation_id, "role": role,
               "content": content, "model_used": model_used, "created_at": now_iso(seconds=len(self.rows))}
        self.rows.append(row)
        if on_stored is not None:
            on_stored(row)
        return row

    async def recent(self, conversation_id, limit=5, raise_errors=False):
        return [dict(r) for r in self.rows][-limit:]

    async def turn(self, req, request, _rate, token):
        self.requests.append((req, token))
        from app.services.conversation_service import add_message

        await add_message(req.conversation_id, "user", req.message)
        return await self.answer(req, add_message)

    async def patch(self, conversation_id, fields):
        self.patches.append(fields)
        self.conv["metadata"] = {**self.conv.get("metadata", {}), **fields}
        return True

    async def update(self, conversation_id, fields):
        self.updates.append(fields)
        return {"id": conversation_id, **fields}

    async def simple(self, conversation_id):
        return dict(self.conv)

    def start(self):
        self.created = AsyncMock(return_value=self.conv)
        ps = [
            patch("app.db.supabase.add_message", new=self.add_message),
            patch("app.realtime.manager.manager.push", new=AsyncMock()),
            patch("app.db.supabase.latest_conversation_of_visitor", new=AsyncMock(return_value=self.latest)),
            patch("app.services.conversation_service.get_or_create_conversation", new=self.created),
            patch("app.db.supabase.patch_conversation_presence", new=self.patch),
            patch("app.db.supabase.update_conversation", new=self.update),
            patch("app.db.supabase.get_recent_messages", new=self.recent),
            patch("app.db.supabase.get_conversation_simple", new=self.simple),
            patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(side_effect=lambda cid: self.lead)),
            patch("app.db.supabase.mark_lead_created_in_crm", new=self.marked),
            patch("app.api.chat.chat", new=self.turn),
        ]
        for p in ps:
            p.start()
        self._ps = ps
        return self

    def stop(self):
        for p in self._ps:
            p.stop()


async def skye(req, add_message):
    row = await add_message(req.conversation_id, "ai", "Happy to help! Where are you flying from, and when?",
                            model_used="claude")
    return ChatResponse(conversation_id=req.conversation_id, message=row["content"], type="ai", model_used="claude")


@pytest.fixture
def chat():
    c = Chat()
    c.answer = skye
    c.start()
    yield c
    c.stop()


def _app():
    from app.api.channels import router

    app = FastAPI()
    app.include_router(router, prefix="/api")
    return TestClient(app)


def _post(client, body: bytes, secret: str = SECRET, at=None):
    unix = int(at if at is not None else time.time())
    return client.post("/api/channels/whatsapp/inbound", content=body, headers={
        "X-Gateway-Time": str(unix), "X-Gateway-Signature": wa.sign(secret.encode(), unix, body)})


# ── the call ──────────────────────────────────────────────────────


def test_the_signature_is_the_messenger_scheme():
    """HMAC-SHA256(secret, "<unix>." + body), as the Messenger gateway signs (the same test vector's shape)."""
    import hashlib
    import hmac

    body = b'{"event_id":"SM1"}'
    expected = "sha256=" + hmac.new(SECRET.encode(), b"1700000000." + body, hashlib.sha256).hexdigest()
    assert wa.sign(SECRET.encode(), 1700000000, body) == expected


def test_a_signed_call_is_checked_for_its_key_and_its_time():
    body = b'{"kind":"message"}'
    now = 1_800_000_000
    good = wa.sign(SECRET.encode(), now, body)
    assert wa.valid_signed(str(now), good, body, now=now)
    assert wa.valid_signed(str(now), good, body, now=now - 300)
    assert not wa.valid_signed(str(now), good, body, now=now + 301), "an old timestamp"
    assert not wa.valid_signed(str(now), good, body, now=now - 301), "a timestamp from the future"
    assert not wa.valid_signed(str(now), good, body + b" ", now=now), "another body"
    assert not wa.valid_signed(str(now), wa.sign(b"another-key", now, body), body, now=now), "another key"
    assert not wa.valid_signed("soon", good, body, now=now)
    assert not wa.valid_signed(str(now), good.upper(), body, now=now)
    assert not wa.valid_signed(None, good, body, now=now)


def test_no_key_signs_nothing(monkeypatch):
    monkeypatch.setattr(settings, "crm_chat_api_key", "")
    body = b"{}"
    assert not wa.valid_signed("1", wa.sign(b"", 1, body), body, now=1)


def test_the_route_answers_the_crm_only():
    client = _app()
    body = event().model_dump_json().encode()
    answer = {"replies": [{"text": "Hi"}], "state": "collecting", "remind_after_s": 1800, "lead": None}
    with patch.object(wa, "handle", new=AsyncMock(return_value=answer)) as handle:
        assert _post(client, body).json() == answer
        assert _post(client, body, secret="another").status_code == 401
        assert _post(client, body, at=time.time() - 400).status_code == 401, "an old timestamp"
        res = client.post("/api/channels/whatsapp/inbound", content=body)
        assert res.status_code == 401, "no signature at all"
        assert _post(client, b'{"kind":"call me"}').status_code == 422
        assert _post(client, json.dumps({**json.loads(body), "phone": "0712345678"}).encode()).status_code == 422
        assert handle.await_count == 1
    assert wa.WHATSAPP_HEALTH["bad_signature"] == 3 and wa.WHATSAPP_HEALTH["unreadable"] == 2
    with patch.object(wa, "handle", new=AsyncMock(side_effect=wa.StillAnswering())):
        assert _post(client, body).status_code == 503
    with patch.object(wa, "handle", new=AsyncMock(side_effect=RuntimeError("db"))):
        res = _post(client, body)
        assert res.status_code == 503 and "x-whatsapp-off" not in res.headers
    assert wa.WHATSAPP_HEALTH["turns_failed"] == 1
    assert _post(client, b"x" * ((1 << 20) + 1)).status_code == 413


def test_the_channel_is_on_by_default_and_turned_off_by_the_flag(monkeypatch):
    client = _app()
    body = event().model_dump_json().encode()
    assert wa.enabled() is True, "on when deployed, with nothing set"
    # Off in app_settings.flags (the admin's switch, no restart): 503 with X-WhatsApp-Off, nothing read.
    flags._apply({"WHATSAPP_CHANNEL": False})
    assert wa.enabled() is False
    with patch.object(wa, "handle", new=AsyncMock()) as handle:
        res = _post(client, body)
    assert res.status_code == 503 and res.headers.get("x-whatsapp-off") == "1"
    handle.assert_not_awaited()
    assert wa.WHATSAPP_HEALTH["off"] == 1
    flags._reset_for_tests()
    # Or in the environment.
    monkeypatch.setenv("WHATSAPP_CHANNEL", "false")
    assert wa.enabled() is False
    monkeypatch.setenv("WHATSAPP_CHANNEL", "true")
    assert wa.enabled() is True
    monkeypatch.setattr(settings, "crm_chat_api_key", "  ")
    assert wa.enabled() is False, "no key: off, whatever the switch says"


def test_health_carries_the_channels_counters():
    src = open(os.path.join(os.path.dirname(__file__), "..", "app", "api", "health.py")).read()
    assert '"whatsapp": whatsapp_channel.health()' in src
    out = wa.health()
    assert set(out) >= {"events", "lead_ready", "handover", "reminders", "push_refused", "sweep_skipped", "enabled"}
    assert out["enabled"] is True


# ── the chat and the turn ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_first_message_starts_a_whatsapp_chat_and_takes_the_widgets_turn(chat):
    out = await wa.handle(event())
    assert out == {"replies": [{"text": "Happy to help! Where are you flying from, and when?"}],
                   "state": "collecting", "remind_after_s": 1800, "lead": None}
    args, kwargs = chat.created.await_args
    assert args[:2] == (None, "sales")
    assert kwargs["visitor_id"] == VID and VID.startswith("wa-") and len(VID) == 43
    assert PHONE not in VID
    meta = kwargs["metadata"]
    assert meta["chat_channel"] == "whatsapp" and meta["utm_source"] == "whatsapp" and meta["site"] == "bbc"
    assert meta["whatsapp"] == {"crm_conversation_id": 1234} and meta["whatsapp_state"] == "collecting"
    # The phone is on the chat from its start (visitor_phone), and on every turn's request.
    assert args[2].phone == PHONE
    req, _token = chat.requests[0]
    assert (req.message, req.conversation_id, req.visitor_id, req.tunnel) == (
        "Hi, I need business class to Paris", CONV, VID, "sales")
    assert req.visitor.phone == PHONE and req.button is None
    assert wa.WHATSAPP_HEALTH["turns"] == 1 and wa.WHATSAPP_HEALTH["replies"] == 1


@pytest.mark.asyncio
async def test_a_thread_goes_on_for_seven_days_then_a_new_chat_starts():
    cases = (
        ({"id": CONV, "status": "closed", "updated_at": now_iso(days=-2), "metadata": {}}, False, False),
        ({"id": CONV, "status": "closed", "updated_at": now_iso(days=-9),
          "last_user_message_at": now_iso(days=-1), "metadata": {}}, False, False),
        ({"id": CONV, "status": "active", "updated_at": now_iso(days=-8), "metadata": {}}, True, True),
        ({"id": CONV, "status": "closed", "updated_at": now_iso(days=-8), "metadata": {}}, True, False),
    )
    for latest, made, closed_first in cases:
        c = Chat(latest=latest)
        c.answer = skye
        c.start()
        try:
            await wa.handle(event(event_id=f"SM-{len(c.rows)}-{latest['updated_at']}"))
        finally:
            c.stop()
        assert c.created.await_count == (1 if made else 0), latest
        assert any(u.get("status") == "closed" for u in c.updates) is closed_first, latest
        wa._ANSWERS.clear()


@pytest.mark.asyncio
async def test_a_chat_not_readable_fails_the_call():
    c = Chat(latest=None)
    c.start()
    try:
        with patch("app.db.supabase.latest_conversation_of_visitor", new=AsyncMock(return_value=None)):
            with pytest.raises(RuntimeError):
                await wa.handle(event())
    finally:
        c.stop()


# ── idempotency on event_id ───────────────────────────────────────


@pytest.mark.asyncio
async def test_the_same_event_gets_the_same_answer_and_no_second_turn(chat, redis):
    first = await wa.handle(event())
    again = await wa.handle(event())
    assert again == first and len(chat.requests) == 1
    assert wa.WHATSAPP_HEALTH["duplicates"] == 1
    # Another process (this one's memory empty) finds the answer in Redis.
    wa._ANSWERS.clear()
    assert await wa.handle(event()) == first and len(chat.requests) == 1
    # A new event is a new turn.
    await wa.handle(event(event_id="SM0002", text="From New York"))
    assert len(chat.requests) == 2


@pytest.mark.asyncio
async def test_without_redis_the_process_still_answers_an_event_once(chat):
    first = await wa.handle(event())
    assert await wa.handle(event()) == first and len(chat.requests) == 1
    assert wa.WHATSAPP_HEALTH["no_dedupe"] == 1


@pytest.mark.asyncio
async def test_a_call_made_again_while_the_first_runs_waits_for_its_answer(chat):
    import asyncio

    gate = asyncio.Event()

    async def slow(req, add_message):
        await gate.wait()
        return await skye(req, add_message)

    chat.answer = slow
    first = asyncio.create_task(wa.handle(event()))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(wa.handle(event()))
    await asyncio.sleep(0.01)
    gate.set()
    a, b = await asyncio.gather(first, second)
    assert a == b and len(chat.requests) == 1


@pytest.mark.asyncio
async def test_another_process_still_answering_is_waited_for_then_503(chat, redis, monkeypatch):
    monkeypatch.setattr(wa, "WAIT_S", 0.05)
    monkeypatch.setattr(wa, "WAIT_STEP_S", 0.01)
    await redis.set(f"wa:event:{event().key()}", "pending", ex=120)
    with pytest.raises(wa.StillAnswering):
        await wa.handle(event())
    assert chat.requests == []


@pytest.mark.asyncio
async def test_a_turn_that_fails_lets_the_call_made_again_answer(chat, redis):
    async def broken(req, add_message):
        raise HTTPException(status_code=503, detail="not saved")

    chat.answer = broken
    with pytest.raises(HTTPException):
        await wa.handle(event())
    assert await redis.get(f"wa:event:{event().key()}") is None, "the claim let go of"
    chat.answer = skye
    out = await wa.handle(event())
    assert out["replies"] and len(chat.requests) == 2


# ── no phone asked, no channel card ───────────────────────────────


def test_the_phone_is_never_a_missing_field_on_whatsapp():
    from app.models.lead import get_missing_fields

    visitor = VisitorInfo(phone=PHONE)
    missing = get_missing_fields({}, {"visitor_phone": visitor.phone})
    assert "phone number" not in missing
    assert "name" in missing and "email" in missing
    assert wa.required_known({"origin_code": "JFK", "destination_code": "CDG", "departure_date": "2028-03-10"},
                             VisitorInfo(name="John Smith", email="john@example.com")), "no phone needed"


@pytest.mark.asyncio
async def test_no_sms_or_email_card_on_whatsapp():
    from app.models.chat import ChatRequest
    from app.pipeline import card_buttons

    meta = {"chat_channel": "whatsapp", "proactive_trigger": "kayak"}
    with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value={"id": CONV, "metadata": meta})):
        req = ChatRequest(message="SMS", conversation_id=CONV, button="sms")
        assert await card_buttons.answer(req, "SMS") is None
    # The goodbye with no contact never asks where to write on WhatsApp (even before the number is read).
    assert await card_buttons.goodbye_without_contact(CONV, meta, VisitorInfo(), None) is None
    # The message that does NOT take the branch: a site chat with no contact is still asked.
    with patch.object(card_buttons, "_claim", new=AsyncMock(return_value=True)), \
            patch.object(card_buttons, "_save", new=AsyncMock(return_value={"id": "m1"})):
        bye = await card_buttons.goodbye_without_contact(CONV, {}, VisitorInfo(), None)
    assert bye is not None and bye.buttons


@pytest.mark.asyncio
async def test_the_turn_never_routes_a_whatsapp_chat_to_a_panel_agent():
    from app.services import routing

    with wa._collecting(CONV):
        out = await routing.route_conversation("sales", visitor=None, visitor_id=VID)
    assert out["agent_id"] is None and out["reason"] == "whatsapp"


# ── the lead ──────────────────────────────────────────────────────

FULL_LEAD = {"id": "lead-1", "conversation_id": CONV, "origin_code": "JFK", "destination_code": "CDG",
             "departure_date": "2028-03-10", "return_date": "2028-03-20", "trip_type": "round_trip",
             "passengers": 1}
JOHN = VisitorInfo(name="John Smith", email="john@example.com", phone=PHONE)
WA_META = {"chat_channel": "whatsapp"}


@pytest.mark.asyncio
@pytest.mark.parametrize("lead", [
    {**FULL_LEAD, "origin_code": None},
    {**FULL_LEAD, "destination_code": None},
    {**FULL_LEAD, "departure_date": None},
])
async def test_a_lead_without_the_route_or_the_date_is_not_ready(lead):
    with patch("app.db.supabase.mark_lead_created_in_crm", new=AsyncMock()) as mark, \
            patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)):
        assert await wa.lead_ready_reply(CONV, lead, JOHN, dict(WA_META), None) is None
    mark.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_lead_with_no_email_is_ready_the_number_is_the_contact():
    """18 Dec 2026, #4755: the trip, the dates, two travellers and the name, "WhatsApp only", and the lead waited for
    an e-mail the client had refused."""
    with patch("app.db.supabase.mark_lead_created_in_crm", new=AsyncMock(return_value={"id": "lead-1"})) as mark:
        with wa._collecting(CONV) as turn:
            text = await wa.lead_ready_reply(CONV, FULL_LEAD, VisitorInfo(name="John Smith", phone=PHONE),
                                             dict(WA_META), None)
    assert text == "Thank you! An agent will contact you shortly with your quote." and turn.lead_ready
    mark.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_lead_with_no_name_asks_it_once_then_goes_without_it():
    """#4762: the route, the dates, four travellers and the e-mail; the name asked, the client gone quiet."""
    meta = dict(WA_META)
    nameless = VisitorInfo(email="john@example.com", phone=PHONE)
    with patch("app.db.supabase.mark_lead_created_in_crm", new=AsyncMock(return_value={"id": "lead-1"})) as mark, \
            patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)):
        assert await wa.lead_ready_reply(CONV, FULL_LEAD, nameless, meta, None) is None, "asked once"
        mark.assert_not_awaited()
        with wa._collecting(CONV):
            assert await wa.lead_ready_reply(CONV, FULL_LEAD, nameless, meta, None)
    mark.assert_awaited_once()


def test_the_extras_never_hold_an_email_or_a_number():
    missing = wa._extras_missing({**FULL_LEAD, "passengers": None}, VisitorInfo(phone=PHONE))
    assert "name" in missing and any(m.startswith("number of travelers") for m in missing)
    assert "email" not in missing and "phone number" not in missing


@pytest.mark.asyncio
async def test_a_ready_lead_gets_the_closing_and_is_marked_as_sent():
    with patch("app.db.supabase.mark_lead_created_in_crm", new=AsyncMock(return_value={"id": "lead-1"})) as mark:
        with wa._collecting(CONV) as turn:
            text = await wa.lead_ready_reply(CONV, FULL_LEAD, JOHN, dict(WA_META), None)
    assert text == "Thank you! An agent will contact you shortly with your quote."
    assert turn.lead_ready
    mark.assert_awaited_once()
    assert mark.await_args.args[0] == "lead-1" and mark.await_args.kwargs["crm_lead_id"] is None


@pytest.mark.asyncio
async def test_the_closing_speaks_the_clients_language():
    with patch("app.db.supabase.mark_lead_created_in_crm", new=AsyncMock(return_value={"id": "lead-1"})):
        text = await wa.lead_ready_reply(CONV, FULL_LEAD, JOHN, dict(WA_META), "es")
    assert text.startswith("¡Gracias!")


@pytest.mark.asyncio
async def test_another_language_is_translated_by_the_model_mocked():
    with patch("app.db.supabase.mark_lead_created_in_crm", new=AsyncMock(return_value={"id": "lead-1"})), \
            patch("app.ai.claude.call_haiku", return_value=("Mulțumim! Un agent vă va contacta în curând.", 0.0)) as h:
        text = await wa.lead_ready_reply(CONV, FULL_LEAD, JOHN, dict(WA_META), None,
                                         "Mulțumesc, adresa mea este john@example.com")
    assert text.startswith("Mulțumim") and h.call_count == 1
    # Plain ASCII words are never sent for translation.
    with patch("app.db.supabase.mark_lead_created_in_crm", new=AsyncMock(return_value={"id": "lead-1"})), \
            patch("app.ai.claude.call_haiku") as h2:
        text = await wa.lead_ready_reply(CONV, FULL_LEAD, JOHN, dict(WA_META), None, "JFK to Paris March 10")
    assert text.startswith("Thank you") and h2.call_count == 0


@pytest.mark.asyncio
async def test_travellers_missing_are_asked_once_then_default_to_one_adult():
    lead = {k: v for k, v in FULL_LEAD.items() if k != "passengers"}
    meta = dict(WA_META)
    patched = AsyncMock(return_value=True)
    with patch("app.db.supabase.mark_lead_created_in_crm", new=AsyncMock(return_value={"id": "lead-1"})) as mark, \
            patch("app.db.supabase.patch_conversation_presence", new=patched):
        first = await wa.lead_ready_reply(CONV, lead, JOHN, meta, None)
        assert first is None, "the turn's answer asks for the travellers"
        assert wa.EXTRAS_ASKED_KEY in patched.await_args.args[1]
        mark.assert_not_awaited()
        second = await wa.lead_ready_reply(CONV, lead, JOHN, meta, None)
    assert second and second.startswith("Thank you")
    mark.assert_awaited_once()
    trip = wa.trip_of(lead)
    assert trip["passengers"] == {"adults": 1, "children": 0, "infants": 0} and trip["cabin"] == "business"


@pytest.mark.asyncio
async def test_a_site_chat_never_takes_the_whatsapp_closing():
    with patch("app.db.supabase.mark_lead_created_in_crm", new=AsyncMock()) as mark:
        assert await wa.lead_ready_reply(CONV, FULL_LEAD, JOHN, {}, None) is None
        assert await wa.lead_ready_reply(CONV, FULL_LEAD, JOHN, {"chat_channel": "messenger"}, None) is None
    mark.assert_not_awaited()


def _ready_turn(chat):
    async def ready(req, add_message):
        meta = dict(chat.conv["metadata"])
        text = await wa.lead_ready_reply(req.conversation_id, chat.lead, JOHN, meta, None, req.message)
        row = await add_message(req.conversation_id, "ai", text, model_used="template")
        return ChatResponse(conversation_id=req.conversation_id, message=row["content"], type="template",
                            model_used="template")
    return ready


@pytest.mark.asyncio
async def test_lead_ready_answer_carries_the_lead_for_the_crm(chat):
    chat.lead = dict(FULL_LEAD, intent_signals={"date_flexible": True})
    chat.conv.update(visitor_name="John Smith", visitor_email="John@Example.com", visitor_phone=PHONE,
                     summary="Anniversary trip to Paris.")
    chat.answer = _ready_turn(chat)
    with patch("app.services.crm.submit_to_crm", new=AsyncMock()) as submit, \
            patch("app.services.crm_leads_api.send_for_agent", new=AsyncMock()) as chat_api:
        out = await wa.handle(event(text="John Smith, john@example.com, JFK to Paris 10-20 March"))
    submit.assert_not_awaited()
    chat_api.assert_not_awaited()
    assert out["state"] == "lead_ready" and out["remind_after_s"] is None
    assert out["replies"] == [{"text": "Thank you! An agent will contact you shortly with your quote."}]
    lead = out["lead"]
    assert set(lead) == {"name", "email", "phone", "trip", "note", "transcript", "language"}
    assert (lead["name"], lead["email"], lead["phone"], lead["language"]) == (
        "John Smith", "john@example.com", PHONE, "en")
    assert lead["trip"] == {
        "type": "round_trip",
        "segments": [{"from": "JFK", "to": "CDG", "date": "2028-03-10"},
                     {"from": "CDG", "to": "JFK", "date": "2028-03-20"}],
        "cabin": "business", "passengers": {"adults": 1, "children": 0, "infants": 0}, "flexible_dates": True,
    }
    assert isinstance(lead["note"], str) and "JFK-CDG" in lead["note"] and "Anniversary" in lead["note"]
    assert [t["from"] for t in lead["transcript"]] == ["client", "bot"]
    assert all(isinstance(t["at"], int) and t["at"] > 0 for t in lead["transcript"])
    # The chat's lead is marked as sent, and the chat closed with its state kept.
    chat.marked.assert_awaited_once()
    assert chat.conv["metadata"]["whatsapp_state"] == "lead_ready"
    assert any(u.get("status") == "completed" for u in chat.updates)
    assert wa.WHATSAPP_HEALTH["lead_ready"] == 1


@pytest.mark.asyncio
async def test_after_lead_ready_a_message_is_kept_and_not_answered(chat):
    chat.lead = dict(FULL_LEAD)
    chat.conv["metadata"]["whatsapp_state"] = "lead_ready"
    chat.latest = {**chat.conv, "updated_at": now_iso(hours=-1)}
    with patch("app.db.supabase.latest_conversation_of_visitor", new=AsyncMock(return_value=chat.latest)):
        out = await wa.handle(event(event_id="SM-late", text="Also, window seats please"))
    assert out["replies"] == [] and out["state"] == "lead_ready" and out["lead"]["trip"]["segments"]
    assert chat.requests == [], "no turn"
    assert chat.rows[-1]["role"] == "user" and chat.rows[-1]["content"] == "Also, window seats please"
    for state in ("handover", "closed"):
        chat.latest["metadata"] = {"chat_channel": "whatsapp", "whatsapp_state": state}
        with patch("app.db.supabase.latest_conversation_of_visitor", new=AsyncMock(return_value=chat.latest)):
            out = await wa.handle(event(event_id=f"SM-{state}", text="Hello?"))
        assert out == {"replies": [], "state": state, "remind_after_s": None, "lead": None}


def _pipeline_patches(conv, lead):
    return [
        patch("app.services.conversation_service.get_or_create_conversation", new=AsyncMock(return_value=conv)),
        patch("app.services.conversation_service.add_message",
              new=AsyncMock(side_effect=lambda **kw: {"id": "m1", "content": kw.get("content")})),
        patch("app.pipeline.orchestrator.db.get_recent_messages", new=AsyncMock(return_value=[])),
        patch("app.services.moderation.moderate_message", new=AsyncMock()),
        patch("app.pipeline.orchestrator.db.update_conversation", new=AsyncMock()),
        patch("app.pipeline.orchestrator.db.patch_conversation_presence", new=AsyncMock(return_value=True)),
        patch("app.pipeline.orchestrator.lead_service.get_or_create_lead", new=AsyncMock(return_value=dict(lead))),
        patch("app.pipeline.orchestrator.check_crm_ready", return_value=True),
        patch("app.pipeline.orchestrator.generate_response",
              return_value=SimpleNamespace(text="(main answer)", model_used="sonnet", cost=0.001,
                                           route_card=None, tool_entities=None)),
        patch("app.pipeline.orchestrator.db.update_lead", new=AsyncMock()),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["whatsapp", None])
async def test_the_pipeline_closes_a_ready_whatsapp_lead_and_never_submits_it(channel):
    """The orchestrator's Step 6.2 sends nothing for a WhatsApp chat and Step 7.5 says the closing; a site chat with
    the same lead (no confirmation yet) still gets its summary, and its confirmed push path is unchanged."""
    from app.pipeline.orchestrator import _pipeline

    conv = {"id": CONV, "mode": "ai", "status": "active", "tunnel": "sales",
            "metadata": ({"chat_channel": channel, "confirmed_at": now_iso(minutes=-1)} if channel
                         else {"confirmed_at": now_iso(minutes=-1), "summary_shown_at": now_iso(minutes=-2)})}
    with ExitStack() as stack:
        for p in _pipeline_patches(conv, FULL_LEAD):
            stack.enter_context(p)
        submit = stack.enter_context(patch("app.pipeline.orchestrator.submit_to_crm",
                                           new=AsyncMock(return_value=CRMResult(success=True, request_id="R-1"))))
        mark = stack.enter_context(patch("app.db.supabase.mark_lead_created_in_crm",
                                         new=AsyncMock(return_value={"id": "lead-1"})))
        stack.enter_context(patch("app.services.closing.claim_closing_sent", new=AsyncMock(return_value=False)))
        stack.enter_context(patch.object(settings, "crm_api_url", "https://crm.example.test"))
        resp = await _pipeline(CONV, "yes", "sales", JOHN, None, _persist_state={"ai_persisted": False})
    if channel == "whatsapp":
        submit.assert_not_awaited()
        assert resp.message == "Thank you! An agent will contact you shortly with your quote."
        assert mark.await_args.kwargs.get("set_by") == wa.SET_BY
    else:
        submit.assert_awaited()
        assert resp.message != "Thank you! An agent will contact you shortly with your quote."


# ── nothing pushes a WhatsApp chat to the CRM ─────────────────────


@pytest.mark.asyncio
async def test_the_abandoned_sweep_skips_whatsapp_chats_and_still_pushes_the_others():
    from app.api import cron

    whatsapp = {"id": "conv-wa", "visitor_phone": PHONE, "visitor_email": "john@example.com", "mode": "ai",
                "status": "active", "metadata": {"chat_channel": "whatsapp"}}
    site = {"id": "conv-site", "visitor_phone": "+14155550999", "visitor_email": "ana@example.com", "mode": "ai",
            "status": "active", "metadata": {}}
    with patch.object(cron.db, "get_abandoned_conversations", new=AsyncMock(return_value=[whatsapp, site])), \
            patch.object(cron, "get_or_create_lead",
                         new=AsyncMock(return_value={"id": "L1", "created_in_crm": False})), \
            patch.object(cron, "submit_abandoned_to_crm",
                         new=AsyncMock(return_value=CRMResult(success=True, request_id="crm-1"))) as submit, \
            patch.object(cron.db, "mark_lead_created_in_crm", new=AsyncMock(return_value={"id": "L1"})), \
            patch.object(cron.db, "update_conversation", new=AsyncMock()), \
            patch.object(cron.db, "add_message", new=AsyncMock()), \
            patch.object(cron.db, "update_lead_crm_push_state", new=AsyncMock()), \
            patch.object(settings, "abandoned_cron_enabled", True):
        await cron.run_abandoned_crm()
    pushed = [c.args[0]["id"] for c in submit.await_args_list]
    assert "conv-wa" not in pushed and "conv-site" in pushed
    assert wa.WHATSAPP_HEALTH["sweep_skipped"] == 1


@pytest.mark.asyncio
async def test_the_orphan_backstop_skips_whatsapp_chats():
    from app.api import cron
    from app.db import supabase as sb
    from app.services import crm

    orphan = {"id": "lead-1", "conversation_id": CONV, "crm_push_attempts": 0}
    with patch.object(sb, "get_crm_orphan_leads", new=AsyncMock(return_value=[orphan])), \
            patch.object(sb, "get_conversation_simple",
                         new=AsyncMock(return_value={"id": CONV, "metadata": {"chat_channel": "whatsapp"}})), \
            patch.object(crm, "push_lead_to_crm", new=AsyncMock()) as push:
        out = await cron.run_crm_orphan_backstop()
    push.assert_not_awaited()
    assert out["results"][0]["reason"] == "whatsapp"
    # The lead that does NOT take the branch: a site chat is still pushed.
    with patch.object(sb, "get_crm_orphan_leads", new=AsyncMock(return_value=[orphan])), \
            patch.object(sb, "get_conversation_simple", new=AsyncMock(return_value={"id": CONV, "metadata": {}})), \
            patch.object(crm, "push_lead_to_crm",
                         new=AsyncMock(return_value=CRMResult(success=True, request_id="R-9"))) as push:
        await cron.run_crm_orphan_backstop()
    push.assert_awaited_once()


@pytest.mark.asyncio
async def test_every_crm_submit_refuses_a_whatsapp_chat():
    from app.services import crm

    with patch("app.services.crm_leads_api.send_for_agent", new=AsyncMock()) as chat_api, \
            patch.object(crm, "_get_crm_client") as client, \
            patch.object(settings, "crm_api_url", "https://crm.example.test"):
        res = await crm.submit_to_crm(FULL_LEAD, JOHN, CONV, conv_metadata={"chat_channel": "whatsapp"})
        assert not res.success and res.error == "whatsapp_channel"
        res = await crm.submit_abandoned_to_crm(
            {"id": CONV, "visitor_phone": PHONE, "metadata": {"chat_channel": "whatsapp"}}, FULL_LEAD)
        assert not res.success and res.error == "whatsapp_channel"
    chat_api.assert_not_awaited()
    client.assert_not_called()
    assert wa.WHATSAPP_HEALTH["push_refused"] == 2


# ── a person wanted ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_asking_for_a_person_in_the_turn_hands_over(chat):
    async def asks(req, add_message):
        from app.services.routing import queue_for_person

        assert await queue_for_person(req.conversation_id, reason="HANDOFF: agent request #1") is True
        row = await add_message(req.conversation_id, "ai", "Let me connect you with a specialist.")
        return ChatResponse(conversation_id=req.conversation_id, message=row["content"], type="ai", model_used="x")

    chat.answer = asks
    with patch("app.db.supabase.mark_needs_agent", new=AsyncMock(return_value=("queued", ""))) as needs:
        out = await wa.handle(event(text="Can I talk to a real agent?"))
    needs.assert_not_awaited()  # the panel's line is left alone
    assert out["state"] == "handover" and out["remind_after_s"] is None and out["lead"] is None
    assert out["replies"] == [{"text": "Thank you. One of our travel specialists will reply to you here shortly."}]
    assert chat.conv["metadata"]["whatsapp_state"] == "handover"
    assert wa.WHATSAPP_HEALTH["handover"] == 1


@pytest.mark.asyncio
async def test_queue_for_person_outside_a_whatsapp_turn_is_unchanged():
    from app.services.routing import queue_for_person

    with patch("app.db.supabase.mark_needs_agent", new=AsyncMock(return_value=("queued", ""))) as needs:
        assert await queue_for_person(CONV, reason="x", dispatch=False) is True
    needs.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "What is the status of my booking? Reference AB12CD",
    "I need a refund for the flight",
    "This is ridiculous, waste of my time",
])
async def test_with_the_desk_off_an_existing_booking_or_an_angry_client_is_handed_over_before_any_turn(
        chat, text, monkeypatch):
    # SUPPORT_DESK said off explicitly: v1 exactly (the desk is on for WhatsApp by default since contract v2).
    monkeypatch.setenv("SUPPORT_DESK", "0")
    flags._reset_for_tests()
    out = await wa.handle(event(text=text))
    assert out["state"] == "handover" and chat.requests == []
    assert chat.rows[0]["role"] == "user" and chat.rows[0]["content"] == text, "kept first"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "I need a quote for business class to Paris",
    "Can I change the return date to the 20th?",
    "Two adults from Chicago to London in May",
])
async def test_an_ordinary_request_is_skyes_not_a_handover(chat, text):
    out = await wa.handle(event(text=text))
    assert out["state"] == "collecting" and len(chat.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("resp_type", ["queued", "template_fallback"])
async def test_an_agent_holding_the_chat_or_skye_failing_hands_over(chat, resp_type):
    async def other(req, add_message):
        return ChatResponse(conversation_id=req.conversation_id, message="One moment please", type=resp_type,
                            model_used="none")

    chat.answer = other
    out = await wa.handle(event())
    assert out["state"] == "handover"


@pytest.mark.asyncio
@pytest.mark.parametrize("status, state", [(403, "closed"), (429, "handover")])
async def test_a_turn_the_chat_refuses(chat, status, state):
    async def refused(req, add_message):
        raise HTTPException(status_code=status, detail="no")

    chat.answer = refused
    out = await wa.handle(event())
    assert out == {"replies": [], "state": state, "remind_after_s": None, "lead": None}


# ── the reminder ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_one_reminder_after_skyes_message_then_none(chat):
    await wa.handle(event())
    out = await wa.handle(event(event_id="reminder-1234-1", kind="reminder", text=None))
    assert out["state"] == "collecting" and out["remind_after_s"] is None
    assert len(out["replies"]) == 1 and "still planning" in out["replies"][0]["text"]
    assert chat.rows[-1]["role"] == "ai" and chat.rows[-1]["content"] == out["replies"][0]["text"]
    assert len(chat.requests) == 1, "a reminder takes no turn"
    again = await wa.handle(event(event_id="reminder-1234-2", kind="reminder", text=None))
    assert again["replies"] == [] and wa.WHATSAPP_HEALTH["reminders"] == 1


@pytest.mark.asyncio
async def test_no_reminder_when_the_client_wrote_since(chat):
    await wa.handle(event())
    await chat.add_message(CONV, "user", "Let me check with my wife")
    out = await wa.handle(event(event_id="reminder-1234-1", kind="reminder", text=None))
    assert out["replies"] == [] and out["state"] == "collecting"


@pytest.mark.asyncio
async def test_at_the_reminder_a_known_trip_goes_as_a_lead_in_the_chats_language(chat):
    """#4685: the route, the dates and four travellers, quiet at the e-mail. The CRM asks nothing after this one
    reminder: the lead goes now, the closing line stored first."""
    chat.lead = dict(FULL_LEAD)
    chat.conv["metadata"]["client_lang"] = "fr"
    await chat.add_message(CONV, "user", "4")
    await chat.add_message(CONV, "ai", "Quel est votre nom ?")
    out = await wa.handle(event(event_id="reminder-1234-1", kind="reminder", text=None))
    assert out["state"] == "lead_ready" and out["replies"] == [{"text": wa._LINES["closing"]["fr"]}]
    assert out["lead"]["phone"] == PHONE and out["lead"]["email"] == "" and out["lead"]["trip"]["segments"]
    assert chat.rows[-1]["content"] == wa._LINES["closing"]["fr"]
    chat.marked.assert_awaited_once()
    assert chat.conv["metadata"]["whatsapp_state"] == "lead_ready"
    assert chat.updates[-1]["status"] == "completed"
    assert wa.WHATSAPP_HEALTH["lead_at_reminder"] == 1 and wa.WHATSAPP_HEALTH["lead_ready"] == 1
    again = await wa.handle(event(event_id="reminder-1234-2", kind="reminder", text=None))
    assert again["replies"] == [] and again["state"] == "lead_ready"


@pytest.mark.asyncio
async def test_a_closing_line_not_stored_at_the_reminder_sends_no_lead(chat):
    chat.lead = dict(FULL_LEAD)
    await chat.add_message(CONV, "ai", "How many travelers?")

    async def lost(*a, **k):
        return None

    with patch("app.db.supabase.add_message", new=lost):
        with pytest.raises(RuntimeError):
            await wa._reminder(CONV, dict(chat.conv["metadata"]), "collecting", PHONE)
    chat.marked.assert_not_awaited()
    assert chat.conv["metadata"]["whatsapp_state"] == "collecting"


@pytest.mark.asyncio
async def test_a_reminder_with_the_route_known_asks_for_the_dates(chat):
    chat.lead = {**FULL_LEAD, "departure_date": None, "return_date": None}
    await chat.add_message(CONV, "ai", "When are you looking to depart?")
    out = await wa.handle(event(event_id="reminder-1234-1", kind="reminder", text=None))
    assert out["state"] == "collecting" and out["replies"][0]["text"] == wa._LINES["remind_dates"]["en"]
    assert "email" not in out["replies"][0]["text"].lower()
    chat.marked.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [
    "Already booked but thank you.", "Too late.", "No I already got tickets", "No need, thanks",
    "Not interested", "We booked it elsewhere", "We already have our flights",
])
async def test_no_reminder_to_a_client_with_no_trip_and_the_chat_is_closed(chat, said):
    await chat.add_message(CONV, "user", said)
    await chat.add_message(CONV, "ai", "Glad you're all set!")
    out = await wa.handle(event(event_id="reminder-1234-1", kind="reminder", text=None))
    assert out == {"replies": [], "state": "collecting", "remind_after_s": None, "lead": None}
    assert chat.updates[-1]["status"] == "closed"
    assert chat.conv["metadata"]["whatsapp_state"] == "collecting", "a message from the client opens it again"
    assert wa.WHATSAPP_HEALTH["closed_not_buying"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [
    "Already booked but cant check in",       # a booking they have: Ticketing / CS's
    "Definitely will tell you everything",    # nothing about a trip already had
    "We already have the dates",              # "already have" about the trip still to quote
    "One way, no need for a return",          # "no need" about a leg, not the trip
    "Not interested in economy",              # a cabin turned down, not the trip
    "Return not needed",
])
async def test_a_client_still_with_a_trip_gets_the_reminder(chat, said):
    await chat.add_message(CONV, "user", said)
    await chat.add_message(CONV, "ai", "Where are you flying to?")
    out = await wa.handle(event(event_id="reminder-1234-1", kind="reminder", text=None))
    assert out["replies"][0]["text"] == wa._LINES["remind_trip"]["en"]
    assert not any(u.get("status") == "closed" for u in chat.updates)
    assert wa.WHATSAPP_HEALTH["closed_not_buying"] == 0


@pytest.mark.asyncio
async def test_no_reminder_for_a_chat_the_crm_has(chat):
    chat.conv["metadata"]["whatsapp_state"] = "handover"
    await chat.add_message(CONV, "ai", "Thank you.")
    out = await wa.handle(event(event_id="reminder-1234-1", kind="reminder", text=None))
    assert out == {"replies": [], "state": "handover", "remind_after_s": None, "lead": None}


# ── the rest ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_photo_is_kept_then_skye_asks_for_words(chat):
    out = await wa.handle(event(text=None, attachments=["image"]))
    assert out["replies"] == [{"text": "Thanks! I can only read text here. Could you type your question?"}]
    assert out["state"] == "collecting" and out["remind_after_s"] == 1800
    assert [r["content"] for r in chat.rows] == ["[photo]", out["replies"][0]["text"]]
    assert chat.requests == []


def test_long_answers_are_cut_to_three_messages_of_1500():
    parts = wa._pieces(["a " * 1000, "b"])
    assert len(parts) == 3 and all(len(p) <= 1500 for p in parts)
    assert wa._pieces(["one", "two", "three", "four"]) == ["one", "two", "three"]
    assert wa.WHATSAPP_HEALTH["replies_cut"] == 1


@pytest.mark.asyncio
async def test_a_streamed_answer_is_the_row_the_turn_stored(chat):
    async def streamed(req, add_message):
        await add_message(req.conversation_id, "ai", "Streamed words, stored whole.")
        return ChatResponse(conversation_id=req.conversation_id, message="", streaming=True, type="ai",
                            model_used="claude")

    chat.answer = streamed
    out = await wa.handle(event())
    assert out["replies"] == [{"text": "Streamed words, stored whole."}]


# ── Ticketing / CS (support_desk) ────────────────────────────────


@pytest.mark.asyncio
async def test_with_the_support_desk_on_a_booking_takes_the_turn(chat, monkeypatch):
    monkeypatch.setenv("SUPPORT_DESK", "1")
    flags._reset_for_tests()
    out = await wa.handle(event(text="I need a refund for my booking"))
    assert out["state"] == "collecting" and len(chat.requests) == 1, "the turn takes it down, no handover yet"


@pytest.mark.asyncio
async def test_with_the_support_desk_on_an_angry_client_still_goes_to_a_person(chat, monkeypatch):
    monkeypatch.setenv("SUPPORT_DESK", "1")
    flags._reset_for_tests()
    out = await wa.handle(event(text="This is ridiculous, waste of my time"))
    assert out["state"] == "handover" and chat.requests == []


@pytest.mark.asyncio
async def test_a_handover_the_turn_already_said_adds_no_line(chat):
    async def taken_down(req, add_message):
        row = await add_message(req.conversation_id, "ai", "Thank you, I've passed everything to our team.")
        assert wa.hand_over(req.conversation_id, "support request taken down", said=True) is True
        return ChatResponse(conversation_id=req.conversation_id, message=row["content"], type="template",
                            model_used="template")

    chat.answer = taken_down
    out = await wa.handle(event(text="Here it is: BB7Q2Z"))
    assert out["state"] == "handover"
    assert out["replies"] == [{"text": "Thank you, I've passed everything to our team."}]
    assert chat.conv["metadata"]["whatsapp_state"] == "handover" and wa.WHATSAPP_HEALTH["handover"] == 1


@pytest.mark.asyncio
async def test_a_reminder_in_a_support_intake_hands_the_request_over_and_none_once_done(chat):
    from app.services import support_desk

    before = support_desk.SUPPORT_HEALTH["handed_quiet"]
    chat.conv["metadata"]["support"] = {"fields": {"type": "refund"}, "asked": "ask_code"}
    await chat.add_message(CONV, "ai", "Please send me your booking code.")
    out = await wa.handle(event(event_id="reminder-cs-1", kind="reminder", text=None))
    # The CRM asks nothing after its one reminder: the request goes to its people now, as far as it got.
    assert out["replies"] == [{"text": support_desk.LINES["handed_quiet"]["en"]}]
    assert out["state"] == "handover" and out["handover_to"] == "support"
    assert out["support"]["type"] == "refund" and "went quiet" in out["support"]["summary"]
    assert chat.conv["metadata"]["whatsapp_state"] == "handover" and chat.conv["metadata"]["support"]["done"]
    assert chat.rows[-1]["content"] == support_desk.LINES["handed_quiet"]["en"]
    assert support_desk.SUPPORT_HEALTH["handed_quiet"] == before + 1
    # A request already taken down: no reminder and no second handover.
    chat.conv["metadata"].update(whatsapp_state="collecting",
                                 support={"fields": {"type": "refund"}, "done": now_iso()})
    await chat.add_message(CONV, "ai", "Thank you, I have everything.")
    again = await wa.handle(event(event_id="reminder-cs-2", kind="reminder", text=None))
    assert again["replies"] == [] and again["state"] == "collecting"


@pytest.mark.asyncio
async def test_a_handover_line_not_stored_at_the_reminder_leaves_the_intake_as_it_was(chat):
    chat.conv["metadata"]["support"] = {"fields": {"type": "refund"}, "asked": "ask_code"}
    await chat.add_message(CONV, "ai", "Please send me your booking code.")
    with patch("app.db.supabase.add_message", new=AsyncMock(return_value=None)), pytest.raises(Exception):
        await wa.handle(event(event_id="reminder-cs-3", kind="reminder", text=None))
    assert "done" not in chat.conv["metadata"]["support"], "the CRM's retry of the reminder does it all again"
    assert chat.conv["metadata"]["whatsapp_state"] == "collecting"


@pytest.mark.asyncio
async def test_an_upset_client_in_a_support_intake_is_handed_over_with_the_request(chat):
    chat.conv["metadata"]["support"] = {"fields": {"type": "refund", "client_code": "BB7Q2Z"}, "asked": "ask_contact"}
    out = await wa.handle(event(text="This is ridiculous, waste of my time"))
    assert out["state"] == "handover" and out["handover_to"] == "support" and chat.requests == []
    assert out["support"]["type"] == "refund" and out["support"]["reference"] == "BB7Q2Z"
    assert "upset" in out["support"]["summary"] and chat.conv["metadata"]["support"]["done"]


@pytest.mark.asyncio
async def test_an_upset_first_message_about_a_booking_is_ticketing_s(chat):
    out = await wa.handle(event(text="This is ridiculous, where is my refund"))
    assert out["state"] == "handover" and out["handover_to"] == "support" and chat.requests == []
    assert out["support"]["type"] == "other" and "upset" in out["support"]["summary"]
    assert "support" not in chat.conv["metadata"], "no intake was under way: nothing kept on the chat"


@pytest.mark.asyncio
async def test_by_default_a_booking_takes_the_desk_turn(chat, monkeypatch):
    monkeypatch.delenv("SUPPORT_DESK", raising=False)
    flags._reset_for_tests()
    out = await wa.handle(event(text="I need a refund for my booking"))
    assert out["state"] == "collecting" and len(chat.requests) == 1, "the desk takes it down (contract v2)"


@pytest.mark.asyncio
async def test_a_support_handover_carries_the_v2_request(chat):
    payload = {"type": "refund", "reference": "BB7Q2Z", "email": None, "urgent": False, "summary": "Refund.",
               "fields": {}, "language": "en"}

    async def taken_down(req, add_message):
        row = await add_message(req.conversation_id, "ai", "Thank you, I've passed everything to our team.")
        assert wa.hand_over(req.conversation_id, "support request taken down", said=True, support=payload)
        assert wa.current_turn(req.conversation_id).phone == PHONE
        return ChatResponse(conversation_id=req.conversation_id, message=row["content"], type="template",
                            model_used="template")

    chat.answer = taken_down
    out = await wa.handle(event(text="Here it is: BB7Q2Z"))
    assert out["state"] == "handover" and out["handover_to"] == "support" and out["support"] == payload
    # After the handover: replies [] and the same state, as in v1.
    again = await wa.handle(event(event_id="SM0002", text="thanks"))
    assert again["replies"] == [] and again["state"] == "handover"


@pytest.mark.asyncio
async def test_a_sales_handover_has_no_handover_to(chat, monkeypatch):
    out = await wa.handle(event(text="This is ridiculous, waste of my time"))
    assert out["state"] == "handover" and "handover_to" not in out and "support" not in out


@pytest.mark.asyncio
async def test_no_reminder_after_a_crm_answer(chat):
    chat.conv["metadata"]["support"] = {"fields": {"type": "status"}, "crm_answered": now_iso(), "asked": "crm_more"}
    await chat.add_message(CONV, "ai", "Your ticket is issued. Is there anything else I can help you with?")
    out = await wa.handle(event(event_id="reminder-crm-1", kind="reminder", text=None))
    assert out["replies"] == []
