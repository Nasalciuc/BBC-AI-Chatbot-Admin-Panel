"""Ticketing / CS (app.services.support_desk): a booking the client already has is not a sales chat.

Here: what moves a chat to support and what does not, what Skye answers herself and what she asks, in what order,
when the request is e-mailed to customer service (at once with nobody online; when the chat ends, nobody takes it or
the client writes again), what the e-mail says, the sweep, and WhatsApp's side. The phrasings are those of the 21
chats about a booking the client already had (22 May to 17 Dec 2026), reworded; every code, name, number and address
here is invented. The model is never called: call_haiku_extract is a fake.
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
from app.ai.prompts import get_brand_vars  # noqa: E402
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
    sd._UNSAVED.clear()
    sd._RETRY.clear()
    monkeypatch.setenv("SUPPORT_DESK", "1")
    monkeypatch.setattr(settings, "cs_email", "cs@example.org")
    # The lookup is signed with the shared key unless a test sets the lookup its own: a CRM_BOOKING_LOOKUP_KEY in
    # the environment of whoever runs the tests must not decide what they sign with.
    monkeypatch.setattr(settings, "crm_booking_lookup_key", "")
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

    async def record(self, conversation_id, message, where=None):
        """operator_contact's part: an e-mail the client writes lands on the chat."""
        if "@" in message:
            self.conv["visitor_email"] = message.strip()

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
            patch("app.pipeline.operator_contact.record_contact", new=self.record),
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


def reach(desk):
    """The chat has a way to reach the client (an e-mail given earlier)."""
    desk.conv["visitor_email"] = "ana@example.org"


def req(**over):
    return SimpleNamespace(conversation_id=CONV, **over)


EN = sd.LINES


def two(first: str, second: str, lang: str = "en") -> str:
    return f"{EN[first][lang]} {EN[second][lang]}"


# ── what moves a chat, and what does not ──────────────────────────


@pytest.mark.parametrize("text", [
    "I need a refund for my cancelled flight",
    "What is the status of my booking? Reference AB12CD",
    "Hi, I need a name correction on the ticket",
    "My flight was cancelled by the airline",
    "Hi, I need help with an existing booking",
    "I need to make a change on a reservation that I already have",
    "I am already booked but cant check in",
    "Flight cancelled, help",
    "Did my booking payment go through?",
    "I need a customer support",
    "Can I get an upgrade on our already purchased tickets",
    "I haven't received my e-ticket yet",
    "I was charged twice",
    "Please confirm my booking",
])
def test_booking_words_are_seen(text):
    assert sd.looks_like_support(text)


@pytest.mark.parametrize("text", [
    "I need a quote for business class to Paris",
    "Is the ticket refundable?",
    "Two adults from Chicago to London in May",
    "Hi, I'd like a quote for business class. My reference is BBC-ABC234",
    "What is the price for business class to Tokyo",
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
    reach(desk)
    desk.reads = [{"has_booking": True, "type": "refund"}, {"client_code": "BB7Q2Z"}]
    await sd.turn(req(), "Where is my refund? My flight was cancelled")
    out = await sd.turn(req(), "BB7Q2Z")
    assert out.message == EN["sent"]["en"]
    subject, text, body = desk.emails[0]
    assert "Refund" in subject and "BB7Q2Z" in subject and "#4242" in subject and "Incomplete" not in subject
    assert "Booking reference: BB7Q2Z" in text and "Client: Where is my refund?" in text
    assert desk.conv["status"] == "completed" and desk.state["emailed_at"] and desk.state["done"]
    assert desk.order.index("email") < len(desk.order) - 1, "e-mailed before the last line was said"
    assert sd.SUPPORT_HEALTH["emailed"] == 1
    assert '"type": "refund"' in desk.prompts[1], "the model reads the new message with what is known"
    assert EN["ask_agent"]["en"] not in desk.said(), "with a reference, the agent's name is not asked"


@pytest.mark.asyncio
async def test_with_everything_and_an_agent_online_the_chat_waits_and_nothing_is_emailed_yet(desk):
    reach(desk)
    desk.agents = [{"id": "agent-1"}]
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}]
    out = await sd.turn(req(), "Refund status for booking BB7Q2Z please")
    assert out.message == EN["waiting"]["en"] and desk.emails == []
    assert desk.state["done"] and desk.state["agent_online_at_done"] is True
    assert desk.conv["status"] == "active" and sd.SUPPORT_HEALTH["to_agents"] == 1


@pytest.mark.asyncio
async def test_a_name_correction_needs_both_names(desk):
    reach(desk)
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
async def test_without_a_contact_skye_asks_for_one_and_an_email_written_ends_the_intake(desk):
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}, {}]
    first = await sd.turn(req(), "Refund status for booking BB7Q2Z")
    assert first.message == EN["ask_contact"]["en"] and desk.emails == []
    second = await sd.turn(req(), "ana@example.org")
    assert second.message == EN["sent"]["en"]
    assert "Client's contact in the chat: ana@example.org" in desk.emails[0][1]


@pytest.mark.asyncio
async def test_the_booking_email_is_a_contact_and_finds_the_booking(desk):
    desk.reads = [{"has_booking": True, "type": "status", "booking_email": "ana@example.org"}]
    out = await sd.turn(req(), "Did my booking payment go through? I booked with ana@example.org")
    assert out.message == EN["sent"]["en"], "no contact asked, no agent asked"
    assert "Ticket or booking status · ana@example.org" in desk.emails[0][0]


@pytest.mark.asyncio
async def test_a_client_who_will_not_give_a_contact_is_not_asked_again(desk):
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}, {"no_contact": True}]
    await sd.turn(req(), "Refund status for booking BB7Q2Z")
    out = await sd.turn(req(), "I'd rather not share that")
    assert out.message == EN["sent"]["en"]
    assert "did not want to give an e-mail or a phone: answer them in the chat" in desk.emails[0][1]


@pytest.mark.asyncio
async def test_on_messenger_the_chat_itself_reaches_the_client(desk):
    desk.conv["metadata"] = {"chat_channel": "messenger"}
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}]
    out = await sd.turn(req(), "Refund status for booking BB7Q2Z")
    assert out.message == EN["sent"]["en"]
    assert "answer them in the chat, it reaches them on Messenger" in desk.emails[0][1]


@pytest.mark.asyncio
async def test_without_a_reference_the_agents_name_is_asked_once(desk):
    reach(desk)
    desk.reads = [{"has_booking": True, "type": "refund", "no_code": True, "booking_name": "Ana Lopes"},
                  {"agent_name": "Maria"}]
    first = await sd.turn(req(), "Where is my refund? I don't have the code, the booking is under Ana Lopes")
    assert first.message == EN["ask_agent"]["en"] and desk.state["agent_asked"] is True
    second = await sd.turn(req(), "Maria I think")
    assert second.message == EN["sent"]["en"]
    assert "Agent who helped them (as the client says): Maria" in desk.emails[0][1]


@pytest.mark.asyncio
async def test_a_thanks_to_the_last_question_sends_the_request(desk):
    reach(desk)
    desk.reads = [{"has_booking": True, "type": "refund", "no_code": True, "booking_name": "Ana Lopes"}]
    await sd.turn(req(), "Where is my refund? No code, the booking is under Ana Lopes")
    out = await sd.turn(req(), "Thanks!")
    assert out.message == EN["sent"]["en"] and len(desk.prompts) == 1, "no model for a thanks"


@pytest.mark.asyncio
async def test_an_ok_while_the_client_looks_for_the_code_gets_no_answer(desk):
    desk.reads = [{"has_booking": True, "type": "refund"}]
    await sd.turn(req(), "I need a refund for my booking")
    rows = len(desk.rows)
    out = await sd.turn(req(), "ok")
    assert out.message == "" and len(desk.rows) == rows + 1 and desk.rows[-1]["role"] == "user"
    assert len(desk.prompts) == 1 and sd.SUPPORT_HEALTH["quiet"] == 1


@pytest.mark.asyncio
async def test_a_flight_tomorrow_is_urgent_whatever_the_model_reads(desk):
    desk.reads = [{"has_booking": True, "type": "status"}]
    await sd.turn(req(), "My flight is tomorrow and I never received my e-ticket")
    assert desk.state["fields"]["urgent"] is True


@pytest.mark.asyncio
async def test_a_person_asked_for_ends_the_intake_with_what_is_known(desk):
    desk.reads = [{"has_booking": True, "type": "refund"}]
    await sd.turn(req(), "I need a refund for my booking")
    out = await sd.turn(req(), "Can I talk to a real person?")
    assert out.message == EN["sent"]["en"]
    subject, text, _ = desk.emails[0]
    assert "Incomplete" in subject and "Still missing: the booking reference or the booking e-mail" in text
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
    reach(desk)
    desk.agents = [{"id": "agent-1"}]
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}]
    await sd.turn(req(), "Refund status for booking BB7Q2Z")
    out = await sd.turn(req(), "Also my wife is on the booking")
    assert out.message == EN["added"]["en"] and desk.rows[-2]["content"] == "Also my wife is on the booking"
    assert len(desk.prompts) == 1, "no model for it"
    assert sd.SUPPORT_HEALTH["followups_added"] == 1
    thanks = await sd.turn(req(), "Thank you so much")
    assert thanks.message == "" and sd.SUPPORT_HEALTH["followups_added"] == 1, "a thanks is no follow-up"


@pytest.mark.asyncio
async def test_a_done_support_chat_written_to_again(desk):
    desk.conv.update({"tunnel": "support", "status": "completed",
                      "metadata": {"support": {"fields": {"type": "refund"}, "done": iso(), "emailed_at": iso()}}})
    out = await sd.after_end(req(), "Any news?", dict(desk.conv))
    assert out.message == EN["added"]["en"] and [r["role"] for r in desk.rows] == ["user", "ai"]
    thanks = await sd.after_end(req(), "Thanks!", dict(desk.conv))
    assert thanks.message == "" and [r["role"] for r in desk.rows] == ["user", "ai", "user"]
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
    reach(desk)
    desk.emails_ok = False
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}]
    out = await sd.turn(req(), "Refund status for booking BB7Q2Z")
    assert out.message == EN["sent"]["en"]
    assert "emailed_at" not in desk.state and sd.SUPPORT_HEALTH["email_failed"] == 1
    assert sd.due(desk.conv, desk.state, datetime.now(UTC)) == "now"


# ── the general questions Skye answers herself ────────────────────


@pytest.mark.parametrize("text, key", [
    ("Where can I find my booking reference?", "faq_find_ref"),
    ("I don't have my confirmation number", "faq_find_ref"),
    ("How do I check in?", "faq_check_in"),
    ("Can I choose my seat?", "faq_extras"),
    ("How can I add my frequent flyer number?", "faq_extras"),
    ("Can I see my booking online?", "faq_manage_online"),
    ("What's your phone number?", "faq_phone"),
    ("Can I call you?", "faq_phone"),
    ("I can't check in", None),
    ("I booked on your website", None),
    ("My phone number is 202-555-0101", None),
    ("I tried to call you, nobody answered", None),
    ("I need to change my seat on booking ABC123", None),
])
def test_which_general_question(text, key):
    assert sd.faq_key(text) == key


def test_a_general_answer_is_given_once():
    assert sd.faq_key("How do I check in?", ["faq_check_in"]) is None
    assert sd.faq_key("How do I check in?", ["faq_phone"]) == "faq_check_in"


@pytest.mark.asyncio
async def test_a_general_question_alone_is_answered_and_nothing_is_taken_down(desk):
    desk.reads = [{"has_booking": True}]
    out = await sd.turn(req(), "I already booked with you, how do I check in online?")
    assert out.message == two("faq_check_in", "faq_more")
    assert desk.state["faq"] == ["faq_check_in"] and desk.state.get("asked") is None
    thanks = await sd.turn(req(), "ok thanks")
    assert thanks.message == "" and desk.emails == [] and len(desk.prompts) == 1
    assert sd.SUPPORT_HEALTH["answered"] == 1 and sd.SUPPORT_HEALTH["quiet"] == 1


@pytest.mark.asyncio
async def test_a_general_question_beside_a_request_leads_the_next_question(desk):
    desk.conv["metadata"] = {"site": "bct"}
    desk.reads = [{"has_booking": True, "type": "refund"}]
    out = await sd.turn(req(), "I need a refund for my booking. Can I call you?")
    phone = get_brand_vars("bct")["contact_phone"]
    assert out.message == f"{EN['faq_phone']['en'].format(phone=phone)} {EN['ask_code']['en']}"
    assert phone in out.message and "{phone}" not in out.message


@pytest.mark.asyncio
async def test_found_it_after_a_general_answer_gets_no_answer_but_still_lost_goes_on(desk):
    desk.reads = [{"has_booking": True}, {}, {"no_code": True}]
    await sd.turn(req(), "I already booked, where do I find my booking reference?")
    found = await sd.turn(req(), "Got it, I'll look in the e-mail")
    assert found.message == "" and desk.emails == []
    lost = await sd.turn(req(), "Actually I still can't find it anywhere")
    assert lost.message == EN["ask_name"]["en"]


@pytest.mark.asyncio
async def test_the_same_general_question_again_takes_a_request_down(desk):
    desk.reads = [{"has_booking": True}, {}]
    await sd.turn(req(), "I already booked, how do I check in?")
    again = await sd.turn(req(), "How do I check in? It does not work")
    assert again.message == EN["ask_code"]["en"]


# ── reading the model's answer ────────────────────────────────────


def test_the_models_object_is_kept_to_its_fields():
    out = sd._parse('Sure: {"type": "upgrade", "client_code": "AB 12-CD", "booking_email": "Mail: X@Example.ORG", '
                    '"urgent": "yes", "has_booking": true, "booking_name": "  Ana   Lopes ", "extra": 1, '
                    '"agent_name": "Maria", "no_contact": "no", "contact_pref": " e-mail only "}')
    assert out == {"client_code": "AB 12-CD", "booking_email": "x@example.org", "booking_name": "Ana Lopes",
                   "has_booking": True, "agent_name": "Maria", "contact_pref": "e-mail only"}
    assert sd._parse("no json here") is None and sd._parse("{not json}") is None
    assert sd._parse('{"client_code": "<script>"}') == {}
    assert sd._parse('{"type": "extras", "no_contact": true}') == {"type": "extras", "no_contact": True}


@pytest.mark.parametrize("fields, gaps", [
    ({}, ["code", "type"]),
    ({"type": "refund", "client_code": "A1B2"}, []),
    ({"type": "status", "client_code": "A1B2"}, []),
    ({"type": "refund", "booking_email": "a@example.org"}, []),
    ({"type": "refund", "no_code": True}, ["name"]),
    ({"type": "refund", "no_code": True, "booking_name": "Ana"}, []),
    ({"type": "name_correction", "client_code": "A1B2", "correct_name": "Ana"}, ["names"]),
    ({"type": "change", "client_code": "A1B2"}, ["change"]),
    ({"type": "cancellation", "client_code": "A1B2"}, ["details"]),
    ({"type": "extras", "client_code": "A1B2"}, ["details"]),
    ({"type": "payment", "client_code": "A1B2"}, ["details"]),
    ({"type": "other", "client_code": "A1B2", "details": "seat"}, []),
])
def test_what_is_still_missing(fields, gaps):
    assert sd.missing(fields) == gaps


@pytest.mark.parametrize("fields, has_contact, agent_asked, gaps", [
    ({"type": "refund", "client_code": "A1"}, False, True, ["contact"]),
    ({"type": "refund", "client_code": "A1"}, True, True, []),
    ({"type": "refund", "booking_email": "a@example.org"}, False, True, []),
    ({"type": "refund", "client_code": "A1", "no_contact": True}, False, True, []),
    ({"type": "refund", "no_code": True, "booking_name": "Ana"}, True, False, ["agent"]),
    ({"type": "refund", "no_code": True, "booking_name": "Ana", "agent_name": "Maria"}, True, False, []),
    ({"type": "refund", "client_code": "A1"}, True, False, []),
    ({"type": "refund", "no_code": True, "booking_name": "Ana"}, False, False, ["contact", "agent"]),
])
def test_what_is_still_missing_with_the_chat(fields, has_contact, agent_asked, gaps):
    assert sd.missing(fields, has_contact, agent_asked) == gaps


@pytest.mark.parametrize("text, urgent", [
    ("My flight is tomorrow and I have no ticket", True),
    ("I'm at the airport and they can't find my booking", True),
    ("My flight was cancelled", True),
    ("We leave tonight", True),
    ("I can't check in", True),
    ("I cancelled my booking last month, where is my refund", False),
    ("I'll send the code tomorrow", False),
    ("Where is my refund?", False),
])
def test_urgent_words(text, urgent):
    assert bool(sd._URGENT_RE.search(text)) is urgent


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
    assert "request from WhatsApp, chat #77" in text and "Change wanted: fly on 3 Feb" in text
    assert "Client's contact in the chat: Ana, ana@example.org, +12025550101" in text and "Language: pt" in text
    assert "[17 Dec 10:00 UTC] Client: Need to <change> my flight" in text
    assert f"/chats?highlight={CONV}" in text
    assert "&lt;change&gt;" in body and "<change>" not in body
    assert "—" not in text


def test_the_email_names_the_agent_the_wish_and_what_skye_already_said():
    conv = {"id": CONV, "chat_number": 78, "metadata": {"chat_channel": "messenger"}}
    state = {"fields": {"type": "extras", "client_code": "QX81", "details": "add a KTN", "agent_name": "Maria",
                        "contact_pref": "e-mail only, cannot take calls"},
             "faq": ["faq_extras", "faq_phone"]}
    subject, text, _ = sd.compose(conv, state, [], "now")
    assert subject == "Ticketing / CS: Seats, meals, frequent flyer or upgrade · QX81 · chat #78"
    assert "Agent who helped them (as the client says): Maria" in text
    assert "How to reach them: e-mail only, cannot take calls" in text
    assert "Skye already told them, in general terms: seats and frequent flyer numbers, our phone number." in text
    assert "answer them in the chat, it reaches them on Messenger" in text and "Still missing" not in text
    assert "request from Facebook Messenger, chat #78" in text and "no Ticketing / CS agent was online" in text


def test_a_whatsapp_request_says_the_crm_team_has_the_chat():
    # A WhatsApp chat is never offered to the panel's agents: the e-mail says where it went, not that nobody was online.
    state = {"fields": {"type": "change", "client_code": "QX7P2L", "change_wanted": "return on 8 Feb"}}
    conv = {"id": CONV, "chat_number": 79, "visitor_phone": "+12025550149", "metadata": {"chat_channel": "whatsapp"}}
    _, text, _ = sd.compose(conv, state, [], "now")
    assert "request from WhatsApp, chat #79." in text
    assert "handed over to the team in the CRM" in text and "no Ticketing / CS agent was online" not in text


def test_a_site_request_names_the_site_chat():
    state = {"fields": {"type": "refund", "client_code": "QX7P2L"}}
    conv = {"id": CONV, "chat_number": 80, "visitor_email": "ana@example.org", "metadata": {"site": "bbc"}}
    _, text, _ = sd.compose(conv, state, [], "now")
    assert "request from the site chat (buybusinessclass.com), chat #80." in text
    assert "no Ticketing / CS agent was online" in text and "team in the CRM" not in text


# ── after the turn: the sweep ─────────────────────────────────────


NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def at(**delta) -> str:
    return (NOW + timedelta(**delta)).isoformat()


REFUND = {"type": "refund"}
FAQ = ["faq_check_in"]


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
    ({"status": "active", "mode": "ai", "last_user_message_at": at(minutes=-31)},
     {"since": at(minutes=-40), "fields": REFUND}, "ended"),
    ({"status": "active", "mode": "ai", "last_user_message_at": at(minutes=-29)},
     {"since": at(minutes=-40), "fields": REFUND}, None),
    # Nothing to send: nothing taken down, and no way to reach the client, or only a general question answered.
    ({"status": "active", "mode": "ai", "last_user_message_at": at(minutes=-31)}, {"since": at(minutes=-40)}, "close"),
    ({"status": "active", "mode": "ai", "visitor_email": "a@example.org", "last_user_message_at": at(minutes=-31)},
     {"since": at(minutes=-40), "faq": FAQ}, "close"),
    ({"status": "active", "mode": "ai", "last_user_message_at": at(minutes=-29)}, {"faq": FAQ}, None),
    ({"status": "closed", "mode": "ai"}, {"faq": FAQ}, None),
    # ... but a way to reach a client who asked for help is sent, and so is a chat an agent had.
    ({"status": "active", "mode": "ai", "visitor_phone": "+12025550101", "last_user_message_at": at(minutes=-31)},
     {"since": at(minutes=-40)}, "ended"),
    ({"status": "closed", "mode": "human", "assigned_agent_id": "a1"}, {"faq": FAQ}, "ended"),
    ({"status": "closed", "mode": "ai", "metadata": {"closed_by_agent_id": "a1"}}, {"faq": FAQ}, "ended"),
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
    # Saved at once: nothing held for a later sweep, nothing waiting to be tried again.
    assert sd._UNSAVED == {} and sd._RETRY == {} and sd.SUPPORT_HEALTH["resaved"] == 0


@pytest.mark.asyncio
async def test_the_sweep_closes_a_chat_with_nothing_to_send_without_an_email(desk):
    answered = {**desk.conv, "tunnel": "support", "queued_at": iso(minutes=-50), "last_user_message_at":
                iso(minutes=-45), "metadata": {"support": {"since": iso(minutes=-50), "faq": ["faq_check_in"]}}}
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=[answered])):
        out = await sd.run_support_sweep()
    assert out == {"state": "ran", "read": 1, "sent": 0, "closed": 1} and desk.emails == []
    assert desk.conv["status"] == "closed" and desk.conv["queued_at"] is None
    assert sd.SUPPORT_HEALTH["closed_quiet"] == 1 and sd.SUPPORT_HEALTH["closed_by_sweep"] == 0


@pytest.mark.asyncio
async def test_a_chat_the_sweep_could_not_close_is_counted(desk):
    answered = {**desk.conv, "tunnel": "support", "last_user_message_at": iso(minutes=-45),
                "metadata": {"support": {"since": iso(minutes=-50), "faq": ["faq_check_in"]}}}
    owed = {**answered, "id": "c-owed",
            "metadata": {"support": {"since": iso(minutes=-50), "fields": {"type": "refund"}}}}
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=[answered, owed])), \
            patch("app.db.supabase.update_conversation", new=AsyncMock(return_value=None)):
        out = await sd.run_support_sweep()
    assert out["closed"] == 0 and out["sent"] == 1 and sd.SUPPORT_HEALTH["close_failed"] == 2
    assert sd.SUPPORT_HEALTH["closed_quiet"] == 0 and sd.SUPPORT_HEALTH["closed_by_sweep"] == 0


@pytest.mark.asyncio
async def test_the_sweep_counts_what_it_could_not_do(desk):
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=None)):
        assert await sd.run_support_sweep() == {"state": "read_failed"}
    desk.emails_ok = False
    owed = {**desk.conv, "tunnel": "support", "status": "closed",
            "metadata": {"support": {"since": iso(minutes=-50), "fields": {"type": "refund"}}}}
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=[owed])):
        out = await sd.run_support_sweep()
    assert out["sent"] == 0 and sd.SUPPORT_HEALTH["email_failed"] == 1 and sd.SUPPORT_HEALTH["sweep_read_failed"] == 1


def owed_row(desk, **over):
    """A support chat the sweep owes its e-mail: it ended, with a refund taken down."""
    return {**desk.conv, "tunnel": "support", "status": "closed",
            "metadata": {"support": {"since": iso(minutes=-50), "fields": {"type": "refund"}}}, **over}


@pytest.mark.asyncio
async def test_an_emailed_request_whose_state_did_not_save_is_saved_again_not_emailed_twice(desk):
    # A database that reads but does not write: without the held state, the same e-mail would go every minute.
    owed = owed_row(desk)
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=[owed])), \
            patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=False)):
        first = await sd.run_support_sweep()
        again = await sd.run_support_sweep()
    assert first["sent"] == 1 and again["sent"] == 0 and len(desk.emails) == 1
    assert sd._UNSAVED[CONV]["emailed_at"] and sd.SUPPORT_HEALTH["unsaved"] == 2
    # It writes again: the held state is saved, and still no second e-mail.
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=[owed])):
        last = await sd.run_support_sweep()
    assert last["sent"] == 0 and len(desk.emails) == 1 and sd._UNSAVED == {}
    assert desk.state["emailed_at"] and sd.SUPPORT_HEALTH["resaved"] == 1


@pytest.mark.asyncio
async def test_a_request_emailed_at_once_whose_state_did_not_save_is_not_taken_down_again(desk):
    reach(desk)
    desk.reads = [{"has_booking": True, "type": "refund", "client_code": "BB7Q2Z"}]
    with patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=False)):
        out = await sd.turn(req(), "Refund status for booking BB7Q2Z")
    assert out.message == EN["sent"]["en"] and len(desk.emails) == 1
    assert sd._UNSAVED[CONV]["emailed_at"] and desk.state is None
    # The client writes again to the finished chat: added for a follow-up, not a sales chat and not a second e-mail.
    again = await sd.after_end(req(), "The passenger is my wife, Maria Test", desk.conv)
    assert again.message == EN["added"]["en"] and len(desk.emails) == 1


@pytest.mark.asyncio
async def test_a_send_that_failed_waits_before_the_sweep_tries_again(desk):
    desk.emails_ok = False
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=[owed_row(desk)])):
        await sd.run_support_sweep()
        await sd.run_support_sweep()  # a minute later: still waiting
        assert len(desk.emails) == 1 and sd._RETRY[CONV][0] == 1
        assert timedelta(minutes=4) < sd._RETRY[CONV][1] - datetime.now(UTC) <= timedelta(minutes=5)
        sd._RETRY[CONV] = (1, datetime.now(UTC) - timedelta(seconds=1))  # the wait is over
        await sd.run_support_sweep()
        assert len(desk.emails) == 2 and sd._RETRY[CONV][0] == 2
        assert sd._RETRY[CONV][1] - datetime.now(UTC) > timedelta(minutes=9)
        desk.emails_ok = True
        sd._RETRY[CONV] = (2, datetime.now(UTC) - timedelta(seconds=1))
        out = await sd.run_support_sweep()
    assert out["sent"] == 1 and CONV not in sd._RETRY and sd.SUPPORT_HEALTH["email_failed"] == 2


@pytest.mark.asyncio
async def test_the_wait_after_failed_sends_stops_growing_at_an_hour(desk):
    desk.emails_ok = False
    sd._RETRY[CONV] = (30, datetime.now(UTC))
    assert await sd.email_request(CONV, desk.conv, {"fields": {"type": "refund"}}, "now") is False
    tries, when = sd._RETRY[CONV]
    assert tries == 31 and timedelta(minutes=59) < when - datetime.now(UTC) <= timedelta(hours=1)


@pytest.mark.asyncio
async def test_a_sweep_that_reads_its_limit_is_counted(desk, monkeypatch):
    monkeypatch.setattr(sd, "SWEEP_LIMIT", 2)
    sent = {**desk.conv, "tunnel": "support", "status": "completed",
            "metadata": {"support": {"emailed_at": iso(hours=-1), "emailed_through": iso(hours=-1)}}}
    read = AsyncMock(return_value=[sent, {**sent, "id": "c-second"}])
    with patch("app.db.supabase.get_support_conversations", new=read):
        await sd.run_support_sweep()
    assert sd.SUPPORT_HEALTH["sweep_full"] == 1 and read.await_args.kwargs == {"limit": 2}
    with patch("app.db.supabase.get_support_conversations", new=AsyncMock(return_value=[sent])):
        await sd.run_support_sweep()
    assert sd.SUPPORT_HEALTH["sweep_full"] == 1


@pytest.mark.asyncio
async def test_the_sweep_is_off_with_the_desk(desk, monkeypatch):
    monkeypatch.setenv("SUPPORT_DESK", "0")
    flags._reset_for_tests()
    assert await sd.run_support_sweep() == {"state": "off"}


def test_health_carries_the_counters():
    out = sd.health()
    assert set(out) >= {"started", "emailed", "email_failed", "followups", "sweep_errors", "answered", "quiet",
                        "closed_quiet", "close_failed", "enabled"}
    assert out["enabled"] is True


def test_no_long_dash_in_what_skye_says():
    for key, lines in sd.LINES.items():
        for lang, text in lines.items():
            assert "—" not in text and "–" not in text, (key, lang)


# ── WhatsApp, contract v2: on by default, the CRM's booking lookup, the handover payload, no e-mail ──


WA_PHONE = "+14155550123"


def wa_desk(reads=None) -> Desk:
    conv = {"id": CONV, "chat_number": 4343, "tunnel": "sales", "mode": "ai", "status": "active",
            "assigned_agent_id": None, "visitor_phone": WA_PHONE, "metadata": {"chat_channel": "whatsapp"}}
    return Desk(conv=conv, reads=reads).start()


def booking(**over) -> dict:
    data = {"reference": "AB12CD", "segments": [{"from": "JFK", "to": "CDG", "date": "2027-03-10"}],
            "cabin": "business", "passengers": 1, "status": "ticketed",
            "refund": {"status": "none", "amount": None, "currency": "USD", "date": None},
            "agent_first_name": "Dennis", "travel_within_3_days": False}
    data.update(over)
    return sd._clean_booking(data)


async def wa_turn(message: str, lookup=None):
    """One WhatsApp turn of the desk, with the CRM's lookup as the test sets it. (reply, the WhatsApp turn, lookup)."""
    from app.services import whatsapp_channel as wa

    lookup = lookup or AsyncMock(return_value=("not_found", []))
    with patch.object(sd, "booking_lookup", new=lookup), wa._collecting(CONV) as turn:
        turn.phone = WA_PHONE
        resp = await sd.turn(req(), message)
    return resp, turn, lookup


def test_the_desk_is_on_for_whatsapp_by_default_and_off_elsewhere(monkeypatch):
    monkeypatch.delenv("SUPPORT_DESK", raising=False)
    flags._reset_for_tests()
    assert sd.enabled(whatsapp=True) is True
    assert sd.enabled() is False, "the site and Messenger keep today's behaviour"


@pytest.mark.parametrize("value", ["0", "false", "off"])
def test_an_explicit_false_turns_whatsapp_off(monkeypatch, value):
    monkeypatch.setenv("SUPPORT_DESK", value)
    flags._reset_for_tests()
    assert sd.enabled(whatsapp=True) is False and sd.enabled() is False


def test_app_settings_false_wins_over_the_whatsapp_default(monkeypatch):
    monkeypatch.delenv("SUPPORT_DESK", raising=False)
    flags._apply({"SUPPORT_DESK": False})
    assert sd.enabled(whatsapp=True) is False
    flags._apply({"SUPPORT_DESK": True})
    assert sd.enabled(whatsapp=True) is True and sd.enabled() is True


def test_whatsapp_needs_no_cs_email(monkeypatch):
    monkeypatch.delenv("SUPPORT_DESK", raising=False)
    monkeypatch.setattr(settings, "cs_email", "")
    flags._reset_for_tests()
    assert sd.enabled(whatsapp=True) is True


@pytest.mark.asyncio
async def test_by_default_a_site_chat_is_still_sales(desk, monkeypatch):
    monkeypatch.delenv("SUPPORT_DESK", raising=False)
    flags._reset_for_tests()
    assert await sd.turn(req(), "I need a refund for my booking") is None
    assert desk.rows == [] and desk.prompts == []


@pytest.mark.asyncio
async def test_by_default_a_messenger_chat_is_still_sales(monkeypatch):
    monkeypatch.delenv("SUPPORT_DESK", raising=False)
    flags._reset_for_tests()
    d = Desk(conv={"id": CONV, "tunnel": "sales", "mode": "ai", "status": "active", "assigned_agent_id": None,
                   "metadata": {"chat_channel": "messenger"}}).start()
    try:
        assert await sd.turn(req(), "I need a refund for my booking", dict(d.conv)) is None
        assert d.rows == []
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_by_default_a_whatsapp_booking_is_taken_by_the_desk(monkeypatch):
    monkeypatch.delenv("SUPPORT_DESK", raising=False)
    flags._reset_for_tests()
    d = wa_desk(reads=[{"has_booking": True, "type": "refund"}])
    try:
        resp, turn, lookup = await wa_turn("I need a refund for my booking")
        assert resp is not None and resp.message == EN["ask_code"]["en"], "lookup found nothing: today's flow"
        lookup.assert_awaited_once_with(WA_PHONE, None, None)
        assert turn.handover is None
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_a_status_found_in_the_crm_is_answered_then_anything_else():
    d = wa_desk(reads=[{"has_booking": True, "type": "status", "client_code": "AB12CD"}])
    try:
        found = AsyncMock(return_value=("found", [booking()]))
        resp, turn, lookup = await wa_turn("What is the status of my booking? Reference AB12CD", found)
        lookup.assert_awaited_once_with(WA_PHONE, None, None)  # the number's own booking: no second lookup
        assert resp.message == ("I found your booking AB12CD (JFK-CDG, 2027-03-10). Your ticket is issued. "
                                + EN["crm_more"]["en"])
        assert turn.handover is None and d.emails == []
        assert d.state["crm_answered"] and sd.SUPPORT_HEALTH["answered_from_crm"] == 1
        # "No thanks": a goodbye, no handover, no e-mail.
        resp2, turn2, _ = await wa_turn("no thanks", found)
        assert resp2.message == EN["crm_bye"]["en"] and turn2.handover is None
        assert d.state["resolved"] and d.emails == []
        assert found.await_count == 1, "the booking is not looked up again"
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_a_client_who_needs_more_after_the_answer_is_handed_over():
    d = wa_desk(reads=[{"has_booking": True, "type": "refund", "client_code": "AB12CD"},
                       {"details": "wants to know why it takes so long"}])
    try:
        found = AsyncMock(return_value=("found", [booking(refund={"status": "in_progress", "amount": 1200,
                                                                    "currency": "USD", "date": "2026-12-10"})]))
        resp, _turn, _ = await wa_turn("Where is my refund? AB12CD", found)
        assert "The refund is in progress. Date: 2026-12-10." in resp.message
        assert "1200" not in resp.message and "1,200" not in resp.message, "never an amount"
        resp2, turn2, _ = await wa_turn("Why is it taking so long?", found)
        assert turn2.handover and turn2.handover_said and turn2.support["type"] == "refund"
        assert "needs more" in turn2.support["summary"] and d.emails == []
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_a_failed_or_empty_lookup_keeps_todays_flow_and_hands_over_with_v2():
    d = wa_desk(reads=[{"has_booking": True, "type": "refund"}, {"client_code": "ZZ9Y8X"}])
    try:
        failed = AsyncMock(side_effect=[("failed", []), ("not_found", [])])
        resp, turn, _ = await wa_turn("I need a refund for my booking", failed)
        assert resp.message == EN["ask_code"]["en"] and turn.handover is None
        resp2, turn2, _ = await wa_turn("ZZ9Y8X", failed)
        assert failed.await_count == 2, "looked up again with the new reference"
        assert resp2.message == EN["sent"]["en"]
        assert turn2.handover == "support request taken down" and turn2.handover_said
        support = turn2.support
        assert support["type"] == "refund" and support["reference"] == "ZZ9Y8X" and support["email"] is None
        assert support["urgent"] is False and support["language"] == "en"
        assert "no single matching booking" in support["summary"]
        # No CS e-mail from here on WhatsApp, and nothing left for the sweep's retry.
        assert d.emails == [] and sd._RETRY == {} and sd.SUPPORT_HEALTH["email_failed"] == 0
        assert sd.SUPPORT_HEALTH["handed_to_crm"] == 1
        assert sd.due(d.conv, d.state, datetime.now(UTC) + timedelta(hours=2)) is None
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_a_booking_within_3_days_is_urgent_and_handed_over():
    d = wa_desk(reads=[{"has_booking": True, "type": "status", "client_code": "AB12CD"}])
    try:
        found = AsyncMock(return_value=("found", [booking(status="pending", travel_within_3_days=True)]))
        resp, turn, _ = await wa_turn("Is my ticket issued? AB12CD", found)
        assert resp.message.startswith("I found your booking AB12CD")
        assert "The booking is pending" in resp.message and resp.message.endswith(EN["sent"]["en"])
        assert turn.handover and turn.support["urgent"] is True
        assert "travels within 3 days" in turn.support["summary"] and d.emails == []
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_a_change_on_a_found_booking_says_an_agent_handles_it_and_collects_first():
    d = wa_desk(reads=[{"has_booking": True, "type": "change"}, {"change_wanted": "return on 20 March"}])
    try:
        found = AsyncMock(return_value=("found", [booking()]))
        resp, turn, lookup = await wa_turn("I want to change my booking", found)
        lookup.assert_awaited_once_with(WA_PHONE, None, None)
        assert resp.message == ("I found your booking AB12CD. A ticketing agent will handle this request. "
                                + EN["ask_change"]["en"])
        assert turn.handover is None
        resp2, turn2, _ = await wa_turn("return on 20 March", found)
        support = turn2.support
        assert support["type"] == "change" and support["reference"] == "AB12CD"
        assert support["fields"]["change_wanted"] == "return on 20 March"
        assert support["fields"]["crm_booking"]["status"] == "ticketed"
        assert "CRM booking lookup: found AB12CD" in support["summary"] and d.emails == []
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_two_bookings_and_no_reference_ask_for_it():
    d = wa_desk(reads=[{"has_booking": True, "type": "status"}])
    try:
        two_found = AsyncMock(return_value=("found", [booking(), booking(reference="QW34ER")]))
        resp, turn, _ = await wa_turn("What is the status of my booking?", two_found)
        assert resp.message == EN["ask_code"]["en"] and turn.handover is None
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_a_rate_limited_lookup_hands_over():
    d = wa_desk(reads=[{"has_booking": True, "type": "refund", "client_code": "AB12CD"}])
    try:
        busy = AsyncMock(return_value=("rate_limited", []))
        resp, turn, _ = await wa_turn("Where is my refund? AB12CD", busy)
        assert turn.handover and turn.support["type"] == "refund" and d.emails == []
    finally:
        d.stop()


def test_the_payload_maps_extras_and_never_carries_a_card_number():
    state = {"fields": {"type": "extras", "details": "charge it to 4111 1111 1111 1111 please"}, "lang": "es"}
    out = sd.handover_payload(state)
    assert out["type"] == "extra" and out["language"] == "es" and out["reference"] is None
    assert "4111" not in json.dumps(out)
    assert sd.handover_payload({"fields": {}})["type"] == "other"


def test_the_sweep_owes_a_whatsapp_chat_nothing():
    conv = {"id": CONV, "status": "completed", "mode": "ai", "metadata": {"chat_channel": "whatsapp"}}
    assert sd.due(conv, {"done": iso(minutes=-30), "fields": {"type": "refund"}}, datetime.now(UTC)) is None
    assert sd.due({**conv, "status": "active"}, {"since": iso(hours=-3), "fields": {"type": "refund"}},
                  datetime.now(UTC)) is None


@pytest.mark.parametrize("text,ends", [("no", True), ("No, thank you!", True), ("that's all", True),
                                       ("No, and can I change the date?", False), ("I have no idea", False)])
def test_what_ends_after_anything_else(text, ends):
    assert bool(sd._NO_MORE_RE.fullmatch(text.strip())) is ends


# ── what the review of #329 found (18 Dec) ────────────────────────


@pytest.mark.asyncio
async def test_a_booking_found_only_by_the_typed_reference_is_not_told_to_the_client():
    d = wa_desk(reads=[{"has_booking": True, "type": "status", "client_code": "AB12CD"}])
    try:
        # The number has another booking; only the reference the client typed finds AB12CD.
        lookup = AsyncMock(side_effect=[("found", [booking(reference="QW34ER")]), ("found", [booking()])])
        resp, turn, _ = await wa_turn("What is the status of my booking? Reference AB12CD", lookup)
        assert [c.args for c in lookup.await_args_list] == [(WA_PHONE, None, None), (WA_PHONE, "AB12CD", None)]
        assert resp.message == EN["sent"]["en"], "nothing about the booking: no reference, route, date or status"
        assert turn.handover == "support request taken down" and turn.support["reference"] == "AB12CD"
        assert turn.support["fields"]["crm_booking"]["status"] == "ticketed"
        assert "not by their WhatsApp number" in turn.support["summary"]
        assert sd.SUPPORT_HEALTH["not_told"] == 1 and sd.SUPPORT_HEALTH["answered_from_crm"] == 0
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_a_booking_found_only_by_the_typed_reference_never_ends_the_intake_sooner():
    """20 Dec 2026: an intake that handed over at once only for a reference that exists and flies within 3 days told
    a stranger both. The client sees today's next question; the agent gets URGENT at the handover."""
    d = wa_desk(reads=[{"has_booking": True, "type": "change", "client_code": "AB12CD"},
                       {"change_wanted": "one day later"}])
    try:
        lookup = AsyncMock(side_effect=[("not_found", []), ("found", [booking(travel_within_3_days=True)])])
        resp, turn, _ = await wa_turn("I want to change my booking AB12CD", lookup)
        assert resp.message == EN["ask_change"]["en"], "the same next question as for a reference nobody has"
        assert turn.handover is None and "AB12CD" not in resp.message
        assert sd.SUPPORT_HEALTH["not_told"] == 1
        resp2, turn2, _ = await wa_turn("One day later please", lookup)
        assert resp2.message == EN["sent"]["en"]
        assert turn2.handover == "support request taken down" and turn2.support["urgent"] is True
        assert "URGENT" in turn2.support["summary"]
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_the_same_words_for_a_reference_nobody_has_read_the_same():
    d = wa_desk(reads=[{"has_booking": True, "type": "change", "client_code": "AB12CD"}])
    try:
        lookup = AsyncMock(return_value=("not_found", []))
        resp, turn, _ = await wa_turn("I want to change my booking AB12CD", lookup)
        assert resp.message == EN["ask_change"]["en"] and turn.handover is None
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_the_number_stored_on_the_chat_asks_the_crm_nothing_without_a_whatsapp_turn():
    """20 Dec 2026: the lookup's number is the one the running WhatsApp turn came from. A message that reached a
    WhatsApp chat any other way is never answered with the stored number's booking."""
    d = wa_desk(reads=[{"has_booking": True, "type": "status"}])
    try:
        lookup = AsyncMock(return_value=("found", [booking()]))
        with patch.object(sd, "booking_lookup", new=lookup):
            resp = await sd.turn(req(), "What is the status of my booking?")
        lookup.assert_not_awaited()
        assert resp is None or "AB12CD" not in resp.message
        assert sd._phone(CONV, d.conv) is None and d.conv["visitor_phone"] == WA_PHONE
    finally:
        d.stop()


def test_the_running_turns_number_is_the_lookups():
    from app.services import whatsapp_channel as wa

    with wa._collecting(CONV) as turn:
        turn.phone = WA_PHONE
        assert sd._phone(CONV, {"visitor_phone": "+12025550199"}) == WA_PHONE
        assert sd._phone("c0000000-0000-4000-8000-00000000ffff", {"visitor_phone": WA_PHONE}) is None
        turn.phone = "not a number"
        assert sd._phone(CONV, {"visitor_phone": WA_PHONE}) is None


@pytest.mark.asyncio
async def test_a_reference_that_names_one_of_the_numbers_bookings_is_told():
    d = wa_desk(reads=[{"has_booking": True, "type": "status"}, {"client_code": "AB12CD"}])
    try:
        lookup = AsyncMock(side_effect=[("found", [booking(), booking(reference="QW34ER")]), ("found", [booking()])])
        resp, _turn, _ = await wa_turn("What is the status of my booking?", lookup)
        assert resp.message == EN["ask_code"]["en"], "two bookings on the number: which one"
        resp2, _turn2, _ = await wa_turn("AB12CD", lookup)
        assert resp2.message.startswith("I found your booking AB12CD") and "Your ticket is issued." in resp2.message
        assert d.state["crm"]["by_phone"] is True and sd.SUPPORT_HEALTH["not_told"] == 0
        assert "AB12CD" not in json.dumps(d.state["crm"]["phone_refs"]), "the number's references are not kept readable"
    finally:
        d.stop()


@pytest.mark.parametrize("text,kept", [
    ("e-ticket 0161234567890", True),            # 13 digits: an e-ticket number
    ("e-ticket 016 1234567899", True),           # an e-ticket number that passes Luhn: 13 digits, so kept
    ("travel 2026-12-20 2027-01-05", True),      # two dates side by side
    ("call me on +86 138 0013 8000", True),      # a phone with its "+"
    ("ref 1234 5678 9012 3456", True),           # 16 digits that fail the Luhn check
    ("card 4111 1111 1111 1111", False),
    ("card 4111-1111-1111-1111", False),
])
def test_only_card_numbers_are_blanked_in_the_handover(text, kept):
    assert (sd._no_card(text) == text) is kept
    assert sd._no_card({"fields": {"details": text}})["fields"]["details"] == sd._no_card(text)


@pytest.mark.asyncio
async def test_after_a_cancelled_booking_the_goodbye_wishes_no_trip():
    d = wa_desk(reads=[{"has_booking": True, "type": "status", "client_code": "AB12CD"}])
    try:
        found = AsyncMock(return_value=("found", [booking(status="cancelled")]))
        resp, _turn, _ = await wa_turn("What is the status of my booking? AB12CD", found)
        assert "The booking is cancelled." in resp.message
        resp2, _turn2, _ = await wa_turn("no thanks", found)
        assert resp2.message == EN["crm_bye_neutral"]["en"] and "trip" not in resp2.message
    finally:
        d.stop()


def _answered(hours_ago: float) -> dict:
    return {"since": iso(hours=-hours_ago - 1), "fields": {"type": "status", "client_code": "AB12CD"},
            "crm_answered": iso(hours=-hours_ago), "resolved": iso(hours=-hours_ago),
            "crm": {"booking": booking(), "by_phone": True}}


@pytest.mark.asyncio
async def test_a_chat_answered_from_the_crm_long_ago_goes_back_to_sales_for_a_new_trip():
    d = wa_desk()
    d.conv["tunnel"] = "support"
    d.conv["metadata"]["support"] = _answered(3)
    try:
        resp, turn, lookup = await wa_turn("Hi, I'd like a quote to Paris in March")
        assert resp is None and turn.handover is None, "the sales turn answers it, and keeps the message"
        assert d.conv["tunnel"] == "sales" and d.state is None and d.rows == []
        assert sd.SUPPORT_HEALTH["back_to_sales_after_crm"] == 1 and lookup.await_count == 0
    finally:
        d.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("hours_ago,message", [(0.1, "Hi, I'd like a quote to Paris in March"),
                                               (3, "My refund has not arrived yet")])
async def test_soon_after_the_answer_or_about_the_booking_it_stays_with_the_team(hours_ago, message):
    d = wa_desk(reads=[{}])
    d.conv["tunnel"] = "support"
    d.conv["metadata"]["support"] = _answered(hours_ago)
    try:
        resp, turn, _ = await wa_turn(message)
        assert resp is not None and turn.handover == "support request taken down"
        assert "needs more" in turn.support["summary"] and d.conv["tunnel"] == "support"
        assert sd.SUPPORT_HEALTH["back_to_sales_after_crm"] == 0
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_a_person_asked_for_in_the_first_message_is_handed_over_at_once():
    d = wa_desk(reads=[{"has_booking": True, "type": "refund"}])
    try:
        resp, turn, lookup = await wa_turn("I want to talk to an agent about my refund")
        assert resp.message == EN["sent"]["en"] and turn.handover == "support request taken down"
        assert turn.support["type"] == "refund" and "a person asked for" in turn.support["summary"]
        assert lookup.await_count == 0
    finally:
        d.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("translated,kept", [
    ("Ich habe Ihre Buchung AB12CD (JFK-CDG, 2027-03-10) gefunden. Ihr Ticket ist ausgestellt.", True),
    ("Ich habe Ihre Buchung AB12CO (JFK-CDG, 10.03.2027) gefunden. Ihr Ticket ist ausgestellt.", False),
])
async def test_a_translated_answer_keeps_the_crms_facts_or_goes_in_english(translated, kept):
    async def localized(lines, lang, sample=""):
        return translated if lines["en"].startswith("I found your booking") else lines["en"]

    d = wa_desk(reads=[{"has_booking": True, "type": "status", "client_code": "AB12CD"}])
    try:
        found = AsyncMock(return_value=("found", [booking()]))
        with patch("app.services.whatsapp_channel.localized", new=localized):
            resp, _turn, _ = await wa_turn("What is the status of my booking? AB12CD", found)
        english = "I found your booking AB12CD (JFK-CDG, 2027-03-10). Your ticket is issued."
        assert resp.message.startswith(translated if kept else english)
        assert sd.SUPPORT_HEALTH["facts_in_english"] == (0 if kept else 1)
    finally:
        d.stop()


@pytest.mark.asyncio
async def test_a_translated_agent_note_that_lost_the_reference_goes_in_english():
    async def localized(lines, lang, sample=""):
        return "Ich habe Ihre Buchung gefunden." if "ticketing agent" in lines["en"] else lines["en"]

    d = wa_desk(reads=[{"has_booking": True, "type": "change"}])
    found = AsyncMock(return_value=("found", [booking()]))
    try:
        with patch("app.services.whatsapp_channel.localized", new=localized):
            resp, _turn, _ = await wa_turn("I want to change my booking", found)
        assert resp.message.startswith("I found your booking AB12CD. A ticketing agent will handle this request.")
        assert sd.SUPPORT_HEALTH["facts_in_english"] == 1
    finally:
        d.stop()


def test_the_team_is_told_the_details_are_not_verified():
    state = {"fields": {"type": "name_correction", "client_code": "AB12CD"}}
    assert sd.UNVERIFIED in sd.handover_payload(state)["summary"]
    _subject, text, _html = sd.compose({"id": CONV, "chat_number": 7, "metadata": {}}, state, [], "now")
    assert sd.UNVERIFIED in text


# ── the lookup call itself ────────────────────────────────────────


def _transport(monkeypatch, handler):
    import httpx

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


@pytest.mark.asyncio
async def test_the_lookup_is_signed_as_the_whatsapp_channel_signs(monkeypatch):
    import hashlib
    import hmac

    import httpx

    monkeypatch.setattr(settings, "crm_chat_api_key", "lookup-secret")
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = request.content
        return httpx.Response(200, json={"found": True, "bookings": [
            {"reference": "AB12CD", "segments": [{"from": "JFK", "to": "CDG", "date": "2027-03-10"}],
             "status": "ticketed", "refund": {"status": "none", "amount": None, "currency": "USD", "date": None},
             "travel_within_3_days": False}]})

    _transport(monkeypatch, handler)
    how, bookings = await sd.booking_lookup(WA_PHONE, "AB12CD", None)
    assert how == "found" and bookings[0]["reference"] == "AB12CD" and bookings[0]["status"] == "ticketed"
    assert seen["url"] == "https://crm.buybusinessclass.com/api/channels/whatsapp/booking-lookup"
    assert json.loads(seen["body"]) == {"phone": WA_PHONE, "reference": "AB12CD", "email": None}
    unix = seen["headers"]["x-gateway-time"]
    expected = "sha256=" + hmac.new(b"lookup-secret", f"{unix}.".encode() + seen["body"], hashlib.sha256).hexdigest()
    assert seen["headers"]["x-gateway-signature"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("status,headers,body,how", [
    (200, {}, {"found": False, "bookings": []}, "not_found"),
    (429, {"Retry-After": "60"}, {}, "rate_limited"),
    (503, {"X-WhatsApp-Off": "1"}, {}, "failed"),
    (401, {}, {}, "failed"),
    (200, {}, {"bookings": []}, "failed"),
])
async def test_what_the_lookup_makes_of_each_answer(monkeypatch, status, headers, body, how):
    import httpx

    monkeypatch.setattr(settings, "crm_chat_api_key", "lookup-secret")
    _transport(monkeypatch, lambda request: httpx.Response(status, json=body, headers=headers))
    assert (await sd.booking_lookup(WA_PHONE, None, None))[0] == how


def _signed_with(seen, key: bytes) -> bool:
    import hashlib
    import hmac

    unix = seen["headers"]["x-gateway-time"]
    expected = "sha256=" + hmac.new(key, f"{unix}.".encode() + seen["body"], hashlib.sha256).hexdigest()
    return seen["headers"]["x-gateway-signature"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("own,shared,signs,which", [
    ("lookup-only", "webhook-and-all", b"lookup-only", "own"),     # its own key: the webhook's key reads no booking
    ("  lookup-only \n", "webhook-and-all", b"lookup-only", "own"),
    ("", "webhook-and-all", b"webhook-and-all", "shared"),          # none set: as before
    ("   ", "webhook-and-all", b"webhook-and-all", "shared"),
])
async def test_the_lookup_is_signed_with_its_own_key_when_one_is_set(monkeypatch, own, shared, signs, which):
    import httpx

    monkeypatch.setattr(settings, "crm_booking_lookup_key", own)
    monkeypatch.setattr(settings, "crm_chat_api_key", shared)
    seen = {}

    def handler(request: httpx.Request):
        seen.update(headers=dict(request.headers), body=request.content)
        return httpx.Response(200, json={"found": False, "bookings": []})

    _transport(monkeypatch, handler)
    assert (await sd.booking_lookup(WA_PHONE, None, None))[0] == "not_found"
    assert _signed_with(seen, signs)
    assert not _signed_with(seen, b"webhook-and-all" if which == "own" else b"lookup-only")
    assert sd.health()["lookup_key"] == which and sd.lookup_key() == (signs, which)


@pytest.mark.asyncio
async def test_the_webhook_keeps_its_key_when_the_lookup_has_its_own(monkeypatch):
    from app.services import whatsapp_channel as wa_channel

    monkeypatch.setattr(settings, "crm_booking_lookup_key", "lookup-only")
    monkeypatch.setattr(settings, "crm_chat_api_key", "webhook-and-all")
    assert wa_channel._secret() == b"webhook-and-all"


@pytest.mark.asyncio
async def test_with_no_key_at_all_the_lookup_is_not_called_and_health_says_none(monkeypatch):
    monkeypatch.setattr(settings, "crm_booking_lookup_key", "")
    monkeypatch.setattr(settings, "crm_chat_api_key", "")
    _transport(monkeypatch, lambda request: pytest.fail("the CRM was called without a key"))
    assert await sd.booking_lookup(WA_PHONE, None, None) == ("failed", [])
    assert sd.health()["lookup_key"] == "none" and sd.SUPPORT_HEALTH["lookup_failed"] == 1
    assert sd.SUPPORT_HEALTH["lookup_unauthorized"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status,unauthorized", [(401, 1), (403, 1), (422, 0), (500, 0), (503, 0)])
async def test_a_key_the_crm_refuses_is_counted_apart_from_other_failures(monkeypatch, caplog, status, unauthorized):
    import httpx

    monkeypatch.setattr(settings, "crm_booking_lookup_key", "lookup-only")
    monkeypatch.setattr(settings, "crm_chat_api_key", "webhook-and-all")
    _transport(monkeypatch, lambda request: httpx.Response(status, json={}))
    with caplog.at_level("WARNING", logger="app.services.support_desk"):
        assert await sd.booking_lookup(WA_PHONE, None, None) == ("failed", [])
    assert sd.SUPPORT_HEALTH["lookup_failed"] == 1 and sd.SUPPORT_HEALTH["lookup_unauthorized"] == unauthorized
    said = " ".join(r.getMessage() for r in caplog.records)
    assert ("the key in use: own" in said) is bool(unauthorized)
    assert "lookup-only" not in said and "webhook-and-all" not in said, "which key, never the key"


@pytest.mark.asyncio
async def test_a_lookup_that_errors_is_counted_not_raised(monkeypatch):
    import httpx

    monkeypatch.setattr(settings, "crm_chat_api_key", "lookup-secret")

    def boom(request):
        raise httpx.ConnectError("down")

    _transport(monkeypatch, boom)
    assert await sd.booking_lookup(WA_PHONE, None, None) == ("failed", [])
    assert sd.SUPPORT_HEALTH["lookup_failed"] == 1
