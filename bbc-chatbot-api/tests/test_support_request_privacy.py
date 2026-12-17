"""What Ticketing / CS took down (app.services.support_desk, metadata.support) goes where the client's contact goes:
the agent with the chat reads it whole; a supervisor reads it masked, as the row's own contact; an agent sees a waiting
chat blind, without it, until Take. Every name, code and address here is invented."""

import os
import sys
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

with patch("app.db.supabase.get_client"):
    from app.main import app

from app.security.auth import get_current_user
from app.security.pii import mask_support_request, mask_visitor_row

AGENT = "aaaaaaaa-0000-4000-8000-0000000000a1"
DOT = "\u2022"

FIELDS = {
    "type": "name_correction", "client_code": "QX81ZZ", "booking_email": "ana.lopes@example.org",
    "booking_name": "Ana Lopes", "name_on_ticket": "Ana Lopz", "correct_name": "Ana Lopes",
    "agent_name": "Maria", "details": "the last name is misspelled", "contact_pref": "e-mail only",
}
SUPPORT = {"since": "2026-12-17T10:00:00+00:00", "fields": FIELDS, "faq": ["faq_phone"]}


def test_the_request_is_masked_as_the_contact_is():
    out = mask_support_request(SUPPORT)["fields"]
    assert out["client_code"] == f"{DOT * 3}ZZ" and out["booking_email"] == f"an{DOT * 3}@example.org"
    assert out["booking_name"] == f"{DOT * 3}es" and out["name_on_ticket"] == f"{DOT * 3}pz"
    # What they asked for, who served them and how they want to be reached stay for QA.
    for key in ("type", "agent_name", "details", "contact_pref"):
        assert out[key] == FIELDS[key]
    assert SUPPORT["fields"]["booking_name"] == "Ana Lopes", "the stored state is not touched"


@pytest.mark.parametrize("wish, masked", [
    ("call me on 202-555-0101", True),
    ("write to ana@example.org", True),
    ("WhatsApp, after 6 pm", False),
])
def test_a_wish_that_holds_an_address_or_a_number_is_masked(wish, masked):
    out = mask_support_request({"fields": {"contact_pref": wish}})["fields"]["contact_pref"]
    assert (out == DOT * 3) is masked and (out == wish) is (not masked)


def test_a_row_masks_the_request_and_a_row_without_one_gets_none():
    row = mask_visitor_row({"visitor_email": "ana@example.org", "metadata": {"site": "bbc", "support": SUPPORT}})
    assert row["metadata"]["support"]["fields"]["booking_email"] == f"an{DOT * 3}@example.org"
    plain = mask_visitor_row({"visitor_email": "ana@example.org", "metadata": {"site": "bbc"}})
    assert plain["metadata"] == {"site": "bbc"}


# ── the endpoints ─────────────────────────────────────────────────


def _as(role: str):
    app.dependency_overrides[get_current_user] = lambda: {
        "id": AGENT, "role": role, "email": f"{role}@example.test", "name": role,
        "tunnel_scope": "support" if role == "support" else "all",
    }


@pytest.fixture(autouse=True)
def _clear():
    yield
    app.dependency_overrides.clear()


def _chat(**over) -> dict:
    row = {"id": "c-1", "tunnel": "support", "status": "active", "mode": "ai", "assigned_agent_id": None,
           "queued_at": "2026-12-17T10:00:00+00:00", "team_id": "alpha", "visitor_name": "Ana Lopes",
           "metadata": {"site": "bbc", "support": SUPPORT}}
    row.update(over)
    return row


async def _list(role: str, chat: dict) -> dict:
    with (
        patch("app.db.supabase.get_conversations", new_callable=AsyncMock, return_value=([chat], 1)),
        patch("app.db.supabase.get_last_message_previews", new_callable=AsyncMock, return_value={}),
        # A supervisor's list is their team's: the chat's.
        patch("app.db.supabase.get_team_ids_for_supervisor", new_callable=AsyncMock, return_value=["alpha"]),
    ):
        _as(role)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.get("/api/conversations?tunnel=support&status=active")
    assert r.status_code == 200
    return r.json()["data"][0]


@pytest.mark.asyncio
async def test_a_waiting_chats_row_comes_to_an_agent_without_the_request():
    row = await _list("support", _chat())
    assert "support" not in row["metadata"] and row["metadata"]["site"] == "bbc"


@pytest.mark.asyncio
async def test_the_agents_own_chat_comes_with_the_request_whole():
    row = await _list("support", _chat(mode="human", assigned_agent_id=AGENT, queued_at=None))
    assert row["metadata"]["support"]["fields"] == FIELDS


@pytest.mark.asyncio
async def test_a_supervisor_reads_it_masked_and_the_owner_whole():
    masked = await _list("supervisor", _chat())
    assert masked["metadata"]["support"]["fields"]["booking_email"] == f"an{DOT * 3}@example.org"
    whole = await _list("owner", _chat())
    assert whole["metadata"]["support"]["fields"] == FIELDS
