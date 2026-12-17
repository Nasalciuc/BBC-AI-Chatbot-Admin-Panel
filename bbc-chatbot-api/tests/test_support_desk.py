"""Ticketing / CS (app.services.support_desk): a booking the client already has is not a sales chat.

Here: what moves a chat to support and what does not, what Skye asks and in what order, when the request is e-mailed
to customer service (at once with nobody online; when the chat ends, nobody takes it or the client writes again),
what the e-mail says, the sweep, and WhatsApp's side. Every code, name, number and address here is invented. The model
is never called: call_haiku_extract is a fake.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from fastapi import HTTPException  # noqa: E402

from app import flags  # noqa: E402
from app.services import support_desk as sd  # noqa: E402
from config.settings import settings  # noqa: E402

CONV = "c0000000-0000-4000-8000-0000000000b2"
UTC = timezone.utc


def iso(**delta) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for k in sd.SUPPORT_HEALTH:
        sd.SUPPORT_HEALTH[k] = 0
    monkeypatch.setenv("SUPPORT_DESK", "1")
    monkeypatch.setattr(settings, "cs_email", "cs@example.org")
    flags._reset_for_tests()
    yield
    flags._reset_for_tests()


class Desk:
    """The database, the model and the e-mail as the tests set them."""

    def __init__(self, conv=None, agents=None, reads=None, emails_ok=True):
        self.conv = conv or {"id": CONV, "chat_number": 4242, "tunnel": "sales", "mode": "ai", "status": "active",
                             "assigned_agent_id": None, "metadata": {}}
        self.rows: list[dict] = []
        self.updates: list[dict] = []
        self.enqueued = 0
        self.agents = agents or []
        self.reads = list(reads or [])
        self.prompts: list[str] = []
        self.emails: list[tuple] = []
        self.emails_ok = emails_ok
        self.order: list[str] = []

    async def add_message(self, conversation_id, role, content, model_used=None, cost=0.0, **kw):
        row = {"id": f"r{len(self.rows) + 1}", "role": role, "content": content,
               "created_at": iso(seconds=len(self.rows))}
        self.rows.append(row)
        self.order.append(f"{role}:{content[:20]}")
        return row

    async def simple(self, conversation_id):
        return json.loads(json.dumps(self.conv))

    async def update(self, conversation_id, fields):
        self.updates.append(fields)
        self.conv.update(fields)
        return {"id": conversation_id, **fields}

    async def patch(self, conversation_id, fields):
        self.conv["metadata"] = {**self.conv.get("metadata", {}), **json.loads(json.dumps(fields))}
        return True

    async def enqueue(self, conversation_id):
        self.enqueued += 1
        return True

    async def recent(self, conversation_id, limit=5, raise_errors=False):
        return [dict(r) for r in self.rows][-limit:]

    def model(self, system, user, task="extract", max_tokens=600):
        self.prompts.append(user)
        out = self.reads.pop(0) if self.reads else {}
        return (None, 0.0) if out is None else (json.dumps(out), 0.001)

    async def email(self, subject, text, body):
        self.order.append("email")
        self.emails.append((subject, text, body))
        return self.emails_ok

    def start(self):
        self._ps = [
            patch("app.services.conversation_service.add_message", new=self.add_message),
            patch("app.db.supabase.get_conversation_simple", new=self.simple),
            patch("app.db.supabase.update_conversation", new=self.update),
            patch("app.db.supabase.patch_conversation_presence", new=self.patch),
            patch("app.db.supabase.enqueue_conversation", new=self.enqueue),
            patch("app.db.supabase.get_available_agents", new=AsyncMock(side_effect=lambda **kw: list(self.agents))),
            patch("app.db.supabase.get_recent_messages", new=self.recent),
            patch("app.pipeline.operator_contact.record_contact", new=AsyncMock()),
            patch("app.ai.claude.call_haiku_extract", new=self.model),
            patch("app.services.email.send_cs_request_email", new=self.email),
            patch("app.services.whatsapp_channel._wants_a_person", new=AsyncMock(return_value=None)),
        ]
        for p in self._ps:
            p.start()
        return self

    def stop(self):
        for p in self._ps:
            p.stop()

    @property
    def state(self):
        return self.conv["metadata"].get("support")

    def said(self):
        return [r["content"] for r in self.rows if r["role"] == "ai"]


@pytest.fixture
def desk():
    d = Desk().start()
    yield d
    d.stop()


def req(**over):
    return SimpleNamespace(conversation_id=CONV, **over)


EN = sd.LINES


# ── what moves a chat, and what does not ──────────────────────────


@pytest.mark.parametrize("text", [
    "I need a refund for my cancelled flight",
    "What is the status of my booking? Reference AB12CD",
    "Hi, I need a name correction on the ticket",
    "My flight was cancelled by the airline",
])
def test_booking_words_are_seen(text):
    assert sd.looks_like_support(text)


@pytest.mark.parametrize("text", [
    "I need a quote for business class to Paris",
    "Is the ticket refundable?",
    "Two adults from Chicago to London in May",
])
def test_sales_words_are_not(text):
    assert not sd.looks_like_support(text)


@pytest.mark.asyncio
async def test_off_the_turn_is_sales(desk, monkeypatch):
    monkeypatch.setenv("SUPPORT_DESK", "0")
    flags._reset_for_tests()
    assert await sd.turn(req(), "I need a refund for my booking") is None
    assert desk.rows == [] and desk.prompts == []


@pytest.mark.asyncio
async def test_a_sales_message_is_let_go_without_a_read(desk):
    with patch("app.db.supabase.get_conversation_simple", new=AsyncMock()) as read:
        assert await sd.turn(req(), "Two adults to London in May", dict(desk.conv)) is None
    read.assert_not_awaited()
    assert desk.prompts == [] and desk.rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [{"has_booking": False}, {}, {"type": "refund"}])
async def test_booking_words_for_a_new_trip_stay_sales(desk, read):
    desk.reads = [read]
    assert await sd.turn(req(), "I want to book my ticket to Paris") is None
    assert desk.rows == [] and desk.updates == []
    assert sd.SUPPORT_HEALTH["not_support"] == 1


@pytest.mark.asyncio
async def test_the_model_failing_on_the_first_message_leaves_it_sales(desk):
    desk.reads = [None]
    assert await sd.turn(req(), "I need a refund") is None
    assert desk.rows == [] and sd.SUPPORT_HEALTH["classify_failed"] == 1


@pytest.mark.asyncio
async def test_a_chat_an_agent_holds_is_not_touched(desk):
    desk.conv.update({"mode": "human", "assigned_agent_id": "agent-1"})
    assert await sd.turn(req(), "I need a refund for my booking") is None
    assert desk.prompts == []


# ── the intake ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_refund_without_a_code_moves_the_chat_and_asks_for_it(desk):
    desk.reads = [{"has_booking": True, "type": "refund"}]
    out = await sd.turn(req(), "I need a refund for my cancelled flight")
    assert desk.order[0].startswith("user:"), "the client's words are kept first"
    assert desk.conv["tunnel"] == "support" and desk.conv["queued_at"] is None, "out of every line: nobody online"
    assert desk.enqueued == 0
    assert out.message == EN["ask_code"]["en"] and out.type == "template" and out.message_id == "r2"
    assert desk.state["fields"] == {"type": "refund"} and desk.state["asked"] == "ask_code"
    assert sd.SUPPORT_HEALTH["started"] == 1 and desk.emails == []


@pytest.mark.asyncio
async def test_an_agent_online_puts_the_chat_in_the_ticketing_line(desk):
    desk.agents = [{"id": "agent-1"}]
    desk.reads = [{"has_booking": True, "type": "refund"}]
    await sd.turn(req(), "I need a refund for my booking")
    assert desk.conv["tunnel"] == "support" and desk.enqueued == 1


@pytest.mark.asyncio
async def test_with_everything_and_nobody_online_the_request_is_emailed_and_the_chat_done(desk):
    desk.reads = [{"has_booking": True, "type": "refund"}, {"client_code": "BB7Q2Z"}]
    await sd.turn(req(), "Where is my refund? My flight was cancelled")
    out = await sd.turn(req(), "BB7Q2Z")
    assert out.message == EN["sent"]["en"]
    subject, text, body = desk.emails[0]
    assert "Refund" in subject and "BB7Q2Z" in subject and "#4242" in subject and "Incomplete" not in subject
    assert "Booking code: BB7Q2Z" in text and "Client: Where is my refund?" in text
    assert desk.conv["status"] == "completed" and desk.state["emailed_at"] and desk.state["done"]
    assert desk.order.index("email") < len(desk.order) - 1, "e-mailed before the last line was said"
    assert sd.SUPPORT_HEALTH["emailed"] == 1
    assert '"type": "refund"' in desk.prompts[1], "the model reads the new message with what is known"


@pytest.mark.asyncio
async def test_with_everything_and_an_agent_online_the_chat_waits_and_nothing_is_emailed_yet(desk):
    desk.agents = [{"id": "agent-1"}]
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}]
    out = await sd.turn(req(), "Refund status for booking BB7Q2Z please")
    assert out.message == EN["waiting"]["en"] and desk.emails == []
    assert desk.state["done"] and desk.state["agent_online_at_done"] is True
    assert desk.conv["status"] == "active" and sd.SUPPORT_HEALTH["to_agents"] == 1


@pytest.mark.asyncio
async def test_a_name_correction_needs_both_names(desk):
    desk.reads = [
        {"has_booking": True, "type": "name_correction", "client_code": "QX81"},
        {"name_on_ticket": "Jon Smiht"},
        {"correct_name": "John Smith"},
    ]
    first = await sd.turn(req(), "I need a name correction on the ticket, code QX81")
    assert first.message == EN["ask_names"]["en"]
    second = await sd.turn(req(), "It says Jon Smiht")
    assert second.message == EN["ask_names"]["en"]
    third = await sd.turn(req(), "Passport: John Smith")
    assert third.message == EN["sent"]["en"]
    text = desk.emails[0][1]
    assert "Name on the ticket now: Jon Smiht" in text and "Correct name (as in the passport): John Smith" in text


@pytest.mark.asyncio
async def test_no_code_then_the_name_on_the_booking(desk):
    desk.reads = [{"has_booking": True, "type": "change"}, {"no_code": True}, {"booking_name": "Ana Lopes"}]
    await sd.turn(req(), "I need to change my booking")
    second = await sd.turn(req(), "I don't have a code")
    assert second.message == EN["ask_name"]["en"]
    third = await sd.turn(req(), "Ana Lopes")
    assert third.message == EN["ask_change"]["en"]


@pytest.mark.asyncio
async def test_the_code_is_asked_again_once_in_other_words(desk):
    desk.reads = [{"has_booking": True}, {}]
    first = await sd.turn(req(), "Question about my booking")
    second = await sd.turn(req(), "hmm")
    assert first.message == EN["ask_code"]["en"] and second.message == EN["ask_code_again"]["en"]


@pytest.mark.asyncio
async def test_a_person_asked_for_ends_the_intake_with_what_is_known(desk):
    desk.reads = [{"has_booking": True, "type": "refund"}]
    await sd.turn(req(), "I need a refund for my booking")
    out = await sd.turn(req(), "Can I talk to a real person?")
    assert out.message == EN["sent"]["en"]
    subject, text, _ = desk.emails[0]
    assert "Incomplete" in subject and "Still missing: the booking code or the booking e-mail." in text
    assert "Skye stopped asking: a person asked for." in text


@pytest.mark.asyncio
async def test_the_model_failing_later_ends_the_intake_and_the_team_reads_the_conversation(desk):
    desk.reads = [{"has_booking": True, "type": "refund"}, None]
    await sd.turn(req(), "I need a refund for my booking")
    out = await sd.turn(req(), "code is ZZ99")
    assert out.message == EN["sent"]["en"] and "Client: code is ZZ99" in desk.emails[0][1]
    assert sd.SUPPORT_HEALTH["extract_failed"] == 1


@pytest.mark.asyncio
async def test_a_new_trip_after_all_goes_back_to_sales(desk):
    desk.reads = [{"has_booking": True}, {"has_booking": False}]
    await sd.turn(req(), "About my booking")
    out = await sd.turn(req(), "Sorry, I have no booking, I want a quote to Rome")
    assert out.message == EN["new_trip"]["en"]
    assert desk.conv["tunnel"] == "sales" and desk.state is None and desk.emails == []
    assert await sd.turn(req(), "Two adults in May", dict(desk.conv)) is None, "the next message is sales"


@pytest.mark.asyncio
async def test_too_many_messages_send_what_is_known(desk):
    desk.reads = [{"has_booking": True}] + [{}] * (sd.MAX_TURNS - 1)
    await sd.turn(req(), "About my booking")
    out = None
    for i in range(sd.MAX_TURNS - 1):
        out = await sd.turn(req(), f"not sure {i}")
    assert out.message == EN["sent"]["en"] and "Skye stopped asking: too many messages." in desk.emails[0][1]


@pytest.mark.asyncio
async def test_a_message_after_the_request_is_kept_for_a_follow_up(desk):
    desk.agents = [{"id": "agent-1"}]
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}]
    await sd.turn(req(), "Refund status for booking BB7Q2Z")
    out = await sd.turn(req(), "Also my wife is on the booking")
    assert out.message == EN["added"]["en"] and desk.rows[-2]["content"] == "Also my wife is on the booking"
    assert len(desk.prompts) == 1, "no model for it"
    assert sd.SUPPORT_HEALTH["followups_added"] == 1


@pytest.mark.asyncio
async def test_a_done_support_chat_written_to_again(desk):
    desk.conv.update({"tunnel": "support", "status": "completed",
                      "metadata": {"support": {"fields": {"type": "refund"}, "done": iso(), "emailed_at": iso()}}})
    out = await sd.after_end(req(), "Any news?", dict(desk.conv))
    assert out.message == EN["added"]["en"] and [r["role"] for r in desk.rows] == ["user", "ai"]
    desk.conv["tunnel"] = "sales"
    assert await sd.after_end(req(), "Any news?", dict(desk.conv)) is None, "a sales chat's ack is the sales one"


@pytest.mark.asyncio
async def test_spanish_gets_the_spanish_lines(desk):
    desk.reads = [{"has_booking": True, "type": "refund"}]
    out = await sd.turn(req(), "Hola, necesito el reembolso de mi reserva, gracias")
    assert out.message == EN["ask_code"]["es"] and desk.state["lang"] == "es"


@pytest.mark.asyncio
async def test_a_message_not_saved_is_a_503(desk):
    desk.reads = [{"has_booking": True, "type": "refund"}]
    with patch("app.services.conversation_service.add_message", new=AsyncMock(return_value=None)):
        with pytest.raises(HTTPException) as err:
            await sd.turn(req(), "I need a refund for my booking")
    assert err.value.status_code == 503 and desk.updates == []


@pytest.mark.asyncio
async def test_an_email_that_fails_is_counted_and_owed(desk):
    desk.emails_ok = False
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}]
    out = await sd.turn(req(), "Refund status for booking BB7Q2Z")
    assert out.message == EN["sent"]["en"]
    assert "emailed_at" not in desk.state and sd.SUPPORT_HEALTH["email_failed"] == 1
    assert sd.due(desk.conv, desk.state, datetime.now(UTC)) == "now"


# ── reading the model's answer ────────────────────────────────────


def test_the_models_object_is_kept_to_its_fields():
    out = sd._parse('Sure: {"type": "upgrade", "client_code": "AB 12-CD", "booking_email": "Mail: X@Example.ORG", '
                    '"urgent": "yes", "has_booking": true, "booking_name": "  Ana   Lopes ", "extra": 1}')
    assert out == {"client_code": "AB 12-CD", "booking_email": "x@example.org", "booking_name": "Ana Lopes",
                   "has_booking": True}
    assert sd._parse("no json here") is None and sd._parse("{not json}") is None
    assert sd._parse('{"client_code": "<script>"}') == {}


@pytest.mark.parametrize("fields, gaps", [
    ({}, ["code", "type"]),
    ({"type": "refund", "client_code": "A1B2"}, []),
    ({"type": "refund", "booking_email": "a@example.org"}, []),
    ({"type": "refund", "no_code": True}, ["name"]),
    ({"type": "refund", "no_code": True, "booking_name": "Ana"}, []),
    ({"type": "name_correction", "client_code": "A1B2", "correct_name": "Ana"}, ["names"]),
    ({"type": "change", "client_code": "A1B2"}, ["change"]),
    ({"type": "cancellation", "client_code": "A1B2"}, ["details"]),
    ({"type": "other", "client_code": "A1B2", "details": "seat"}, []),
])
def test_what_is_still_missing(fields, gaps):
    assert sd.missing(fields) == gaps


# ── the e-mail ────────────────────────────────────────────────────


def test_the_email_says_what_the_team_needs():
    conv = {"id": CONV, "chat_number": 77, "visitor_name": "Ana", "visitor_email": "ana@example.org",
            "visitor_phone": "+12025550101", "metadata": {"chat_channel": "whatsapp"}}
    state = {"fields": {"type": "change", "client_code": "QX81", "change_wanted": "fly on 3 Feb", "urgent": True},
             "lang": "pt"}
    rows = [{"role": "user", "content": "Need to <change> my flight", "created_at": "2026-12-17T10:00:00+00:00"},
            {"role": "ai", "content": "What would you like to change?", "created_at": "2026-12-17T10:00:05+00:00"}]
    subject, text, body = sd.compose(conv, state, rows, "followup")
    assert subject == "[URGENT · Follow-up] Ticketing / CS: Change to the booking · QX81 · chat #77"
    assert "from the WhatsApp, chat #77" in text and "Change wanted: fly on 3 Feb" in text
    assert "Client's contact in the chat: Ana, ana@example.org, +12025550101" in text and "Language: pt" in text
    assert "[17 Dec 10:00 UTC] Client: Need to <change> my flight" in text
    assert f"/chats?highlight={CONV}" in text
    assert "&lt;change&gt;" in body and "<change>" not in body
    assert "—" not in text


# ── after the turn: the sweep ─────────────────────────────────────


NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def at(**delta) -> str:
    return (NOW + timedelta(**delta)).isoformat()


@pytest.mark.parametrize("conv, state, owed", [
    ({"status": "closed", "mode": "human"}, {"since": at(minutes=-5)}, "ended"),
    ({"status": "active", "mode": "human", "assigned_agent_id": "a1", "last_user_message_at": at(hours=-3)},
     {"since": at(hours=-3)}, None),
    ({"status": "active", "mode": "ai", "last_user_message_at": at(minutes=-1)},
     {"done": at(minutes=-6), "agent_online_at_done": True}, "unanswered"),
    ({"status": "active", "mode": "ai", "last_user_message_at": at(minutes=-1)},
     {"done": at(minutes=-2), "agent_online_at_done": True}, None),
    ({"status": "completed", "mode": "ai"}, {"done": at(minutes=-1), "agent_online_at_done": False}, "now"),
    ({"status": "active", "mode": "ai"}, {"done": at(minutes=-1), "agent_online_at_done": False}, "now"),
    ({"status": "active", "mode": "ai", "last_user_message_at": at(minutes=-31)}, {"since": at(minutes=-40)}, "ended"),
    ({"status": "active", "mode": "ai", "last_user_message_at": at(minutes=-29)}, {"since": at(minutes=-40)}, None),
    ({"status": "completed", "last_user_message_at": at(minutes=-11)},
     {"emailed_at": at(hours=-1), "emailed_through": at(hours=-1)}, "followup"),
    ({"status": "completed", "last_user_message_at": at(minutes=-2)},
     {"emailed_at": at(hours=-1), "emailed_through": at(hours=-1)}, None),
    ({"status": "completed", "last_user_message_at": at(hours=-1)},
     {"emailed_at": at(hours=-1), "emailed_through": at(hours=-1)}, None),
])
def test_what_the_sweep_owes(conv, state, owed):
    assert sd.due(conv, state, NOW) == owed


@pytest.mark.asyncio
async def test_the_sweep_emails_what_is_owed_and_closes_a_quiet_chat(desk):
    quiet = {**desk.conv, "tunnel": "support", "last_user_message_at": iso(minutes=-45),
             "metadata": {"support": {"since": iso(minutes=-50), "fields": {"type": "refund"}}}}
    held = {**quiet, "id": "c-held", "mode": "human", "assigned_agent_id": "a1"}
    legacy = {**quiet, "id": "c-legacy", "metadata": {}}
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=[quiet, held, legacy])):
        out = await sd.run_support_sweep()
    assert out == {"state": "ran", "read": 3, "sent": 1, "closed": 1}
    assert "The chat ended" in desk.emails[0][1] and desk.conv["status"] == "completed"
    assert desk.state["emailed_at"] and sd.SUPPORT_HEALTH["closed_by_sweep"] == 1


@pytest.mark.asyncio
async def test_the_sweep_counts_what_it_could_not_do(desk):
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=None)):
        assert await sd.run_support_sweep() == {"state": "read_failed"}
    desk.emails_ok = False
    owed = {**desk.conv, "tunnel": "support", "status": "closed",
            "metadata": {"support": {"since": iso(minutes=-50), "fields": {}}}}
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=[owed])):
        out = await sd.run_support_sweep()
    assert out["sent"] == 0 and sd.SUPPORT_HEALTH["email_failed"] == 1 and sd.SUPPORT_HEALTH["sweep_read_failed"] == 1


@pytest.mark.asyncio
async def test_the_sweep_is_off_with_the_desk(desk, monkeypatch):
    monkeypatch.setenv("SUPPORT_DESK", "0")
    flags._reset_for_tests()
    assert await sd.run_support_sweep() == {"state": "off"}


def test_health_carries_the_counters():
    out = sd.health()
    assert set(out) >= {"started", "emailed", "email_failed", "followups", "sweep_errors", "enabled"}
    assert out["enabled"] is True
