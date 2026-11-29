"""The message that reaches a chat whose agent is offline keeps the client's contact.

22-29 Nov 2026: a closed chat, still assigned to an agent who had gone offline, was reopened by a message
with the client's email. The agent-offline branch saved the message and handed the chat back to Skye, but
the email never reached the conversation: the one request lost in chat that week. With an agent online the
same message goes through record_contact; now the offline branch does too, before the chat goes back, and
the contact is on the chat even when the client leaves after that message.

What the message held is not what was saved: the write can fail, and a number its country reads two ways is
kept for the agent to check. record_contact says both (ContactOutcome), and lead_service's contact report
says which of the conversation's fields landed. Names, emails and numbers here are invented.
"""

import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.api.chat import chat  # noqa: E402
from app.models.chat import ChatRequest, VisitorInfo  # noqa: E402
from app.pipeline import operator_contact  # noqa: E402
from app.services import lead_service  # noqa: E402
from app.services.handoff import _FALLBACK_MSG  # noqa: E402

CID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
EMAIL = "ana.popescu@example.com"


@pytest.fixture(autouse=True)
def _reset():
    operator_contact._reset_for_tests()
    yield
    operator_contact._reset_for_tests()


def _closed_chat_of_an_offline_agent() -> dict:
    """Closed, no closing sent (so it reopens), still assigned to an agent who is gone."""
    return {
        "id": CID, "status": "closed", "mode": "human", "assigned_agent_id": "agent-1",
        "metadata": {}, "visitor_id": "visitor-uuid-1",
    }


async def _reopen_with(message: str, *, writer=None):
    """The client writes `message` into the closed chat; the agent is offline. Returns the reply and what ran."""
    order: list[str] = []
    saved = AsyncMock(return_value={"id": "m1"})
    reopen = AsyncMock()

    async def _fallback(conversation_id):
        order.append("fallback")

    async def _write(conversation_id, entities, *, contact_report=None):
        order.append("contact")
        if contact_report is not None:
            contact_report.update({"saved": ["visitor_email"], "failed": False})
        return True

    write = AsyncMock(side_effect=writer or _write)
    pipeline = AsyncMock()
    body = ChatRequest(message=message, conversation_id=CID, tunnel="sales",
                       visitor=VisitorInfo(), visitor_id="visitor-uuid-1")
    request = MagicMock(headers={}, client=MagicMock(host="127.0.0.1"))
    conv = _closed_chat_of_an_offline_agent()
    with patch("app.api.chat.db.count_messages", new=AsyncMock(return_value=4)), \
         patch("app.api.chat.db.get_conversation_simple", new=AsyncMock(return_value=conv)), \
         patch("app.api.chat.db.update_conversation", new=reopen), \
         patch("app.api.chat._mark_client_active", new=AsyncMock()), \
         patch("app.security.behavior.chat_door", new=AsyncMock(return_value=None)), \
         patch("app.security.behavior.frustration_door", new=AsyncMock(return_value=None)), \
         patch("app.api.chat.lead_service.get_or_create_lead", new=AsyncMock(return_value=None)), \
         patch("app.api.chat.db.get_conversation_mode", new=AsyncMock(return_value="human")), \
         patch("app.services.handoff.is_agent_effectively_offline", new=AsyncMock(return_value=True)), \
         patch("app.services.conversation_service.add_message", new=saved), \
         patch("app.services.handoff.fall_back_to_ai", new=AsyncMock(side_effect=_fallback)), \
         patch("app.services.lead_service.update_lead_from_entities", new=write), \
         patch("app.db.supabase.get_recent_messages", new=AsyncMock(return_value=[])), \
         patch("app.api.chat.process_message", new=pipeline):
        resp = await chat(body, request, None)
    return resp, order, saved, write, reopen, pipeline


@pytest.mark.asyncio
async def test_a_closed_chat_reopened_with_an_email_keeps_it_on_the_conversation(caplog):
    with caplog.at_level(logging.INFO):
        resp, order, saved, write, reopen, pipeline = await _reopen_with(f"Hi again, my email is {EMAIL}")
    # The chat was reopened for the agent, then handed back to Skye.
    assert reopen.await_args.args[1] == {"status": "active", "mode": "human"}
    # One message saved, the client's, once.
    saved.assert_awaited_once()
    assert saved.await_args.kwargs["role"] == "user"
    # The contact on the same conversation, written before the chat goes back (FIX-C's answer reads it).
    write.assert_awaited_once()
    assert write.await_args.args == (CID, {"email": EMAIL})
    assert order == ["contact", "fallback"]
    # The reply stays the simple fallback; the pipeline does not run inside this request.
    assert resp.type == "fallback"
    assert resp.message == _FALLBACK_MSG
    pipeline.assert_not_awaited()
    assert operator_contact.OPERATOR_CONTACT_HEALTH == {"found": 1, "failures": 0, "not_saved": 0}
    assert "email from the client's message (agent offline), saved as visitor_email" in caplog.text
    assert EMAIL not in caplog.text


@pytest.mark.asyncio
async def test_a_message_without_a_contact_writes_nothing_and_still_falls_back():
    """Rule 5: the message the new call has nothing to do with."""
    resp, order, saved, write, _, _ = await _reopen_with("are you still there?")
    saved.assert_awaited_once()
    write.assert_not_awaited()
    assert order == ["fallback"]
    assert resp.type == "fallback"
    assert operator_contact.OPERATOR_CONTACT_HEALTH == {"found": 0, "failures": 0, "not_saved": 0}


@pytest.mark.asyncio
async def test_a_failed_write_is_counted_and_the_client_still_gets_the_reply(caplog):
    async def _refused(conversation_id, entities, *, contact_report=None):
        if contact_report is not None:
            contact_report.update({"saved": [], "failed": True})
        return False

    with caplog.at_level(logging.INFO):
        resp, order, _, write, _, _ = await _reopen_with(f"{EMAIL} is best", writer=_refused)
    write.assert_awaited_once()
    assert order == ["fallback"]  # the refused write never stops the chat going back to Skye
    assert resp.type == "fallback"
    assert operator_contact.OPERATOR_CONTACT_HEALTH == {"found": 1, "failures": 0, "not_saved": 1}
    assert "(agent offline), NOT saved" in caplog.text
    assert EMAIL not in caplog.text


# ── What was found against what was saved (lead_service's contact report) ──


class _Res:
    def __init__(self, data):
        self.data = data


class _Table:
    """One table: rows to read; an update is written down, or refused."""

    def __init__(self, rows=None, refuse_update=False, insert_returns=None):
        self.rows, self.refuse_update, self.insert_returns = rows or [], refuse_update, insert_returns
        self.updates, self.inserts, self._op = [], [], None

    def select(self, *_a, **_k):
        self._op = "select"
        return self

    def insert(self, payload):
        self._op = "insert"
        self.inserts.append(payload)
        return self

    def update(self, payload):
        self._op = "update"
        self._payload = payload
        return self

    def eq(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def execute(self):
        if self._op == "select":
            return _Res([dict(r) for r in self.rows])
        if self._op == "insert":
            return _Res(self.insert_returns or [])
        if self.refuse_update:
            raise RuntimeError("update refused")
        self.updates.append(self._payload)
        return _Res([])


async def _write(entities, *, leads, convs, presence=True):
    from app.db import supabase as db

    tables = {"leads": leads, "conversations": convs}
    client = MagicMock()
    client.table.side_effect = lambda name: tables[name]

    async def _sync(fn, *_a, **_k):
        return fn()

    report: dict = {}
    with patch.object(db, "get_client", return_value=client), patch.object(db, "_run_sync", _sync), \
         patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=presence)), \
         patch("app.services.lead_service._tell_the_panel", new=AsyncMock()):
        ok = await lead_service.update_lead_from_entities(CID, entities, contact_report=report)
    return ok, report


LEAD = {"id": "L1", "score": 0, "tier": "bronze"}


@pytest.mark.asyncio
async def test_the_email_lands_even_when_the_trip_write_fails():
    """Two writes: the conversation's (the contact) and the lead's (the trip). The report says the first."""
    ok, report = await _write(
        {"email": EMAIL, "passengers": 2},
        leads=_Table([LEAD], refuse_update=True), convs=_Table([{}]),
    )
    assert ok is False  # the lead's write failed, and the caller knows it
    assert report == {"saved": ["visitor_email"], "failed": False}


@pytest.mark.asyncio
async def test_a_refused_contact_write_is_reported_as_not_saved():
    ok, report = await _write({"email": EMAIL}, leads=_Table([LEAD]), convs=_Table([{}], refuse_update=True))
    assert ok is False
    assert report == {"saved": [], "failed": True}


@pytest.mark.asyncio
async def test_a_lead_that_cannot_be_created_reports_the_contact_not_saved():
    ok, report = await _write({"email": EMAIL}, leads=_Table([], insert_returns=[]), convs=_Table([{}]))
    assert ok is False
    assert report == {"saved": [], "failed": True}


@pytest.mark.asyncio
async def test_a_local_number_with_no_country_is_kept_for_the_agent_to_check():
    """Never dialled as a guess, never the client's phone: phone_to_check, and the report says so."""
    convs = _Table([{}])
    ok, report = await _write({"phone": "0712 345 678", "_phone_country": None}, leads=_Table([LEAD]), convs=convs)
    assert ok is True
    assert report == {"saved": ["phone_to_check"], "failed": False}
    assert not any("visitor_phone" in u for u in convs.updates)


@pytest.mark.asyncio
async def test_a_number_to_check_that_was_not_kept_is_reported_as_not_saved():
    ok, report = await _write({"phone": "0712 345 678", "_phone_country": None},
                              leads=_Table([LEAD]), convs=_Table([{}]), presence=False)
    assert ok is False
    assert report == {"saved": [], "failed": True}


@pytest.mark.asyncio
async def test_a_trip_alone_reports_no_contact():
    ok, report = await _write({"passengers": 2}, leads=_Table([LEAD]), convs=_Table([{}]))
    assert ok is True
    assert report == {"saved": [], "failed": False}


@pytest.mark.asyncio
async def test_record_contact_returns_what_it_found_and_what_landed():
    """The ambiguous number end to end: found as a phone, kept as one to check, nothing failed."""
    from app.db import supabase as db

    tables = {"leads": _Table([LEAD]), "conversations": _Table([{}])}
    client = MagicMock()
    client.table.side_effect = lambda name: tables[name]

    async def _sync(fn, *_a, **_k):
        return fn()

    with patch.object(db, "get_client", return_value=client), patch.object(db, "_run_sync", _sync), \
         patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)), \
         patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value={})), \
         patch("app.db.supabase.get_recent_messages", new=AsyncMock(return_value=[])), \
         patch("app.services.lead_service._tell_the_panel", new=AsyncMock()):
        outcome = await operator_contact.record_contact(CID, "call me on 0712 345 678", where="agent offline")
    assert outcome.found == frozenset({"phone"})
    assert outcome.saved == frozenset({"phone_to_check"})
    assert outcome.failed is False


# ── A support chat keeps the contact and starts no lead (CodeRabbit #294) ──
# Leads are a sales concept: ensure_lead never starts one for a support chat, and the shared writer, which
# every path reaches (record_contact here and in the agent-offline branch, the pipeline), does the same.

SUPPORT_CHAT = {"tunnel": "support"}


@pytest.mark.asyncio
async def test_a_support_chat_keeps_the_email_and_starts_no_lead():
    leads, convs = _Table([], insert_returns=[LEAD]), _Table([SUPPORT_CHAT])
    ok, report = await _write({"email": EMAIL, "passengers": 2}, leads=leads, convs=convs)
    assert ok is True
    assert report == {"saved": ["visitor_email"], "failed": False}
    assert convs.updates == [{"visitor_email": EMAIL}]
    assert leads.inserts == [] and leads.updates == []


@pytest.mark.asyncio
async def test_a_support_chat_s_trip_alone_writes_nothing():
    leads, convs = _Table([], insert_returns=[LEAD]), _Table([SUPPORT_CHAT])
    ok, report = await _write({"passengers": 2}, leads=leads, convs=convs)
    assert ok is True
    assert report == {"saved": [], "failed": False}
    assert leads.inserts == [] and leads.updates == [] and convs.updates == []


@pytest.mark.asyncio
async def test_a_support_chat_s_email_through_record_contact_starts_no_lead():
    """The offline branch's call end to end: the contact found, saved on the chat, no lead row."""
    from app.db import supabase as db

    leads, convs = _Table([], insert_returns=[LEAD]), _Table([SUPPORT_CHAT])
    client = MagicMock()
    client.table.side_effect = lambda name: {"leads": leads, "conversations": convs}[name]

    async def _sync(fn, *_a, **_k):
        return fn()

    with patch.object(db, "get_client", return_value=client), patch.object(db, "_run_sync", _sync), \
         patch("app.db.supabase.get_recent_messages", new=AsyncMock(return_value=[])), \
         patch("app.services.lead_service._tell_the_panel", new=AsyncMock()):
        outcome = await operator_contact.record_contact(CID, f"Hi again, my email is {EMAIL}", where="agent offline")
    assert outcome == operator_contact.ContactOutcome(
        found=frozenset({"email"}), saved=frozenset({"visitor_email"}), failed=False)
    assert leads.inserts == []


@pytest.mark.asyncio
async def test_a_sales_chat_still_starts_its_lead():
    """Rule 5: the chat the support check leaves alone."""
    leads, convs = _Table([], insert_returns=[LEAD]), _Table([{"tunnel": "sales"}])
    ok, report = await _write({"email": EMAIL, "passengers": 2}, leads=leads, convs=convs)
    assert ok is True
    assert report == {"saved": ["visitor_email"], "failed": False}
    assert leads.inserts == [{"conversation_id": CID}]
    assert any(u.get("passengers") == 2 for u in leads.updates)


@pytest.mark.asyncio
async def test_a_chat_that_cannot_be_read_is_taken_for_a_sales_chat():
    """The tunnel unread: the default, sales. A failed read never costs a sales chat its lead."""

    class _Unreadable(_Table):
        def execute(self):
            if self._op == "select":
                raise RuntimeError("read timed out")
            return super().execute()

    leads, convs = _Table([], insert_returns=[LEAD]), _Unreadable([SUPPORT_CHAT])
    ok, report = await _write({"email": EMAIL}, leads=leads, convs=convs)
    assert ok is True
    assert report == {"saved": ["visitor_email"], "failed": False}
    assert leads.inserts == [{"conversation_id": CID}]
