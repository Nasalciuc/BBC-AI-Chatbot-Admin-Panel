"""The widget's door and what never comes through it (20 Dec 2026, app/security/channel_ids.py).

A WhatsApp or Messenger chat's visitor id can be worked out from the phone number or the Page's id for the person.
The widget's routes refuse it wherever it is named; those chats are written by their channel alone, in-process.
Also here: the chats with no visitor id (counted, refused with OWNERLESS_CHATS_REFUSE), the message rows the
client's browser gets (no model, no cost), who may change the knowledge base, and a CRM token used twice.
"""

import os
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import jwt as _jwt
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import flags
from app.api import auth_routes, chat as chat_api, kb as kb_api
from app.deps import ownership
from app.security import channel_ids as door
from app.security.auth import get_current_user
from app.security.rate_limiter import check_rate_limit
from app.services import messenger_channel, whatsapp_channel
from config.settings import settings

CONV = "c0000000-0000-4000-8000-0000000000d1"
WEB = "5b6f0c1e-9a51-4c57-8f0e-2f6f3b1c7a10"
WA = whatsapp_channel.visitor_id_for("+12025550143")
MSGR = messenger_channel.visitor_id_for("1029384756", "5647382910")


@pytest.fixture(autouse=True)
def _clean():
    door._reset_for_tests()
    flags._reset_for_tests()
    kb_api.KB_GATE_HEALTH["refused"] = 0
    auth_routes._SSO_USED.clear()
    auth_routes._SSO_RUNNING.clear()
    for k in auth_routes.SSO_HEALTH:
        auth_routes.SSO_HEALTH[k] = 0
    yield
    flags._reset_for_tests()
    auth_routes._SSO_USED.clear()


@pytest.fixture
def widget():
    """The widget's router behind the door, as app.main mounts it."""
    app = FastAPI()
    app.include_router(chat_api.router, prefix="/api", dependencies=[Depends(door.refuse_channel_ids)])
    app.dependency_overrides[check_rate_limit] = lambda: None
    return TestClient(app)


# ── which ids are a channel's ─────────────────────────────────────


@pytest.mark.parametrize("value", [WA, MSGR, "WA-" + "a" * 40, "  msgr-" + "b" * 40, "wa-"])
def test_a_channels_id_is_known(value):
    assert door.is_channel_id(value) is True


@pytest.mark.parametrize("value", [WEB, "eval-0123456789ab", "", None, 12, "swa-1", "wa", "whatsapp-1"])
def test_a_widget_id_is_not_a_channels(value):
    assert door.is_channel_id(value) is False


def test_the_ids_the_channels_make_are_the_ones_refused():
    assert WA.startswith(door.CHANNEL_PREFIXES) and MSGR.startswith(door.CHANNEL_PREFIXES)


# ── the door: every place a widget route reads a visitor id from ──


@pytest.mark.parametrize("vid", [WA, MSGR])
def test_the_path_is_refused_before_the_chat_is_looked_up(widget, vid):
    with patch.object(chat_api.db, "get_client") as client:
        resp = widget.get(f"/api/chat/visitor/{vid}/active-conversation")
    assert resp.status_code == 403 and "conversation_id" not in resp.text
    client.assert_not_called()
    assert door.CHAT_DOOR_HEALTH["channel_id_refused"] == 1


def test_the_header_is_refused_before_the_messages_are_read(widget):
    with patch.object(chat_api.db, "get_messages_after", AsyncMock(return_value=[])) as read, \
            patch.object(ownership.db, "get_conversation_simple", AsyncMock(return_value={"visitor_id": WA})):
        resp = widget.get(f"/api/chat/messages/{CONV}", headers={"X-Visitor-Id": WA})
    assert resp.status_code == 403
    read.assert_not_awaited()
    assert door.CHAT_DOOR_HEALTH["channel_id_refused"] == 1


def test_the_query_is_refused(widget):
    with patch.object(chat_api.db, "get_messages_after", AsyncMock(return_value=[])) as read:
        resp = widget.get(f"/api/chat/messages/{CONV}?vid={MSGR}")
    assert resp.status_code == 403
    read.assert_not_awaited()


@pytest.mark.parametrize("path,body", [
    ("/api/chat", {"message": "hello", "conversation_id": CONV, "visitor_id": WA}),
    ("/api/chat/start", {"visitor_id": WA}),
    ("/api/chat/token", {"visitor_id": MSGR, "old_token": "x"}),
])
def test_the_body_is_refused_before_the_route_runs(widget, path, body):
    with patch.object(chat_api.db, "get_conversation_simple", AsyncMock()) as read, \
            patch.object(chat_api.db, "count_messages", AsyncMock(return_value=0)) as counted:
        resp = widget.post(path, json=body)
    assert resp.status_code == 403 and resp.json() == {"detail": "Access denied"}
    read.assert_not_awaited()
    counted.assert_not_awaited()
    assert door.CHAT_DOOR_HEALTH["channel_id_refused"] == 1


def test_a_widgets_own_id_goes_through_the_door(widget):
    rows = [{"id": "m1", "conversation_id": CONV, "role": "ai", "content": "Hi",
             "created_at": "2026-12-20T10:00:00Z"}]
    with patch.object(chat_api.db, "get_messages_after", AsyncMock(return_value=rows)), \
            patch.object(ownership.db, "get_conversation_simple", AsyncMock(return_value={"visitor_id": WEB})), \
            patch("app.security.visitor_token.check"):
        resp = widget.get(f"/api/chat/messages/{CONV}", headers={"X-Visitor-Id": WEB})
    assert resp.status_code == 200 and resp.json()["data"] == rows
    assert door.CHAT_DOOR_HEALTH["channel_id_refused"] == 0


def test_a_body_that_is_no_json_is_the_routes_to_refuse(widget):
    resp = widget.post("/api/chat", content=b"not json", headers={"Content-Type": "application/json"})
    assert resp.status_code == 422
    assert door.CHAT_DOOR_HEALTH["channel_id_refused"] == 0


def test_a_body_that_is_a_list_names_no_id(widget):
    resp = widget.post("/api/chat", json=[{"visitor_id": WA}])
    assert resp.status_code == 422
    assert door.CHAT_DOOR_HEALTH["channel_id_refused"] == 0


def test_the_app_mounts_the_door_on_the_widgets_routes_and_not_on_the_channels():
    from app.main import app

    def guarded(path: str) -> bool:
        routes = [r for r in app.routes if getattr(r, "path", "") == path]
        assert routes, path
        return all(any(d.call is door.refuse_channel_ids for d in r.dependant.dependencies) for r in routes)

    for path in ("/api/chat", "/api/chat/start", "/api/chat/init", "/api/chat/messages/{conversation_id}",
                 "/api/chat/visitor/{visitor_id}/active-conversation", "/api/chat/stream/{conversation_id}",
                 "/api/chat/proactive/offer", "/api/chat/live", "/api/chat/token"):
        assert guarded(path), path
    # The CRM's and the gateway's calls carry no visitor id; the channel makes it and calls the turn in-process.
    channel = [r for r in app.routes if getattr(r, "path", "").startswith("/api/channels/")]
    assert channel
    assert not any(d.call is door.refuse_channel_ids for r in channel for d in r.dependant.dependencies)


def test_the_channels_turn_is_a_call_and_not_a_request():
    """What keeps WhatsApp and Messenger working behind the door: they import the turn and call it."""
    import inspect

    for module in (whatsapp_channel, messenger_channel):
        src = inspect.getsource(module)
        assert "from app.api.chat import chat" in src and "await chat(req," in src, module.__name__


# ── a chat with no visitor id ─────────────────────────────────────


@pytest.mark.asyncio
async def test_a_chat_with_no_visitor_id_stays_open_and_is_counted():
    with patch.object(ownership.db, "get_conversation_simple", AsyncMock(return_value={"visitor_id": None})):
        assert await ownership.require_visitor_ownership(CONV, None, None, None, None) is None
    assert door.CHAT_DOOR_HEALTH == {"channel_id_refused": 0, "ownerless": 1, "ownerless_refused": 0}


@pytest.mark.asyncio
async def test_with_the_switch_on_it_is_refused():
    flags._apply({"OWNERLESS_CHATS_REFUSE": True})
    with patch.object(ownership.db, "get_conversation_simple", AsyncMock(return_value={"visitor_id": ""})):
        with pytest.raises(HTTPException) as refused:
            await ownership.require_visitor_ownership(CONV, WEB, None, None, None)
    assert refused.value.status_code == 403
    assert door.CHAT_DOOR_HEALTH["ownerless"] == 1 and door.CHAT_DOOR_HEALTH["ownerless_refused"] == 1


@pytest.mark.asyncio
async def test_a_chat_that_has_its_visitor_is_not_counted_with_the_switch_on_or_off():
    for on in (False, True):
        flags._apply({"OWNERLESS_CHATS_REFUSE": on})
        with patch.object(ownership.db, "get_conversation_simple", AsyncMock(return_value={"visitor_id": WEB})), \
                patch("app.security.visitor_token.check"):
            assert await ownership.require_visitor_ownership(CONV, WEB, None, None, None) is None
    assert door.CHAT_DOOR_HEALTH["ownerless"] == 0


@pytest.mark.asyncio
async def test_a_chat_that_is_not_there_is_not_counted():
    with patch.object(ownership.db, "get_conversation_simple", AsyncMock(return_value=None)):
        assert await ownership.require_visitor_ownership(CONV, None, None, None, None) is None
    assert door.CHAT_DOOR_HEALTH["ownerless"] == 0


def _post_into(widget, conv: dict):
    """A widget message into `conv`, stopped right after the owner check (the stored contact reads as blocked)."""
    with patch.object(chat_api.db, "count_messages", AsyncMock(return_value=1)), \
            patch.object(chat_api.db, "get_conversation_simple", AsyncMock(return_value=conv)), \
            patch.object(chat_api, "is_blocked", AsyncMock(side_effect=[False, True])):
        return widget.post("/api/chat", json={"message": "hello", "conversation_id": CONV, "visitor_id": WEB})


def test_a_message_into_a_chat_with_no_visitor_id_is_counted_and_goes_on(widget):
    resp = _post_into(widget, {"visitor_id": None})
    assert resp.status_code == 403 and resp.json()["detail"] == chat_api.BLOCK_REFUSAL, "past the owner check"
    assert door.CHAT_DOOR_HEALTH["ownerless"] == 1 and door.CHAT_DOOR_HEALTH["ownerless_refused"] == 0


def test_with_the_switch_on_the_message_is_refused(widget):
    flags._apply({"OWNERLESS_CHATS_REFUSE": True})
    resp = _post_into(widget, {"visitor_id": None})
    assert resp.status_code == 403 and resp.json()["detail"] == "Access denied"
    assert door.CHAT_DOOR_HEALTH["ownerless_refused"] == 1


def test_a_message_into_the_visitors_own_chat_is_not_counted(widget):
    resp = _post_into(widget, {"visitor_id": WEB})
    assert resp.json()["detail"] == chat_api.BLOCK_REFUSAL
    assert door.CHAT_DOOR_HEALTH["ownerless"] == 0


# ── what a message row says to the browser ────────────────────────


def test_the_browser_gets_the_words_and_never_the_model_or_the_cost():
    rows = [{"id": "m1", "conversation_id": CONV, "role": "ai", "content": "Hi", "model_used": "a-model",
             "cost": 0.0123, "created_at": "2026-12-20T10:00:00Z"}, "not a row"]
    assert chat_api._for_the_widget(rows) == [
        {"id": "m1", "conversation_id": CONV, "role": "ai", "content": "Hi", "created_at": "2026-12-20T10:00:00Z"}]


def test_the_public_read_drops_them_and_keeps_the_agents_name(widget):
    rows = [{"id": "m1", "conversation_id": CONV, "role": "agent", "content": "Hello", "model_used": "x", "cost": 1,
             "created_at": "2026-12-20T10:00:00Z"}]
    with patch.object(chat_api.db, "get_messages_after", AsyncMock(return_value=rows)), \
            patch.object(ownership.db, "get_conversation_simple", AsyncMock(return_value={"visitor_id": WEB})), \
            patch.object(chat_api.db, "get_conversation_agent_identity",
                         AsyncMock(return_value={"name": "Dana", "avatar_url": None})), \
            patch("app.security.visitor_token.check"):
        data = widget.get(f"/api/chat/messages/{CONV}", headers={"X-Visitor-Id": WEB}).json()["data"]
    assert data == [{"id": "m1", "conversation_id": CONV, "role": "agent", "content": "Hello",
                     "created_at": "2026-12-20T10:00:00Z", "agent_name": "Dana", "agent_avatar_url": None}]


# ── who changes the knowledge base ────────────────────────────────


def _panel(role: str) -> TestClient:
    app = FastAPI()
    app.include_router(kb_api.router, prefix="/api", dependencies=[Depends(get_current_user)])
    app.dependency_overrides[get_current_user] = lambda: {"id": "u1", "role": role}
    return TestClient(app)


@pytest.mark.parametrize("role", ["sales", "supervisor", "qa", "project_manager", ""])
def test_a_role_that_is_not_management_changes_nothing(role):
    panel = _panel(role)
    with patch.object(kb_api.db, "create_kb_entry", AsyncMock()) as made, \
            patch.object(kb_api.db, "update_kb_entry", AsyncMock()) as changed, \
            patch.object(kb_api.db, "delete_kb_entry", AsyncMock()) as gone, \
            patch.object(kb_api, "sync_kb_entries", AsyncMock()) as synced:
        new = {"category_id": "c1", "title": "Baggage", "content": "Two bags.", "tunnel": "sales"}
        answers = [panel.post("/api/kb/entries", json=new),
                   panel.patch("/api/kb/entries/e1", json={"title": "Bags"}),
                   panel.delete("/api/kb/entries/e1"), panel.post("/api/kb/sync")]
    assert [a.status_code for a in answers] == [403] * 4
    refusal = {"success": False, "data": None, "count": 0, "error": "Forbidden"}
    assert [a.json() for a in answers] == [refusal] * 4, "the admin routes' own envelope"
    for call in (made, changed, gone, synced):
        call.assert_not_awaited()
    assert kb_api.KB_GATE_HEALTH["refused"] == 4


@pytest.mark.parametrize("role", ["owner", "admin", "dev"])
def test_management_changes_it(role):
    with patch.object(kb_api.db, "delete_kb_entry", AsyncMock(return_value=True)) as gone:
        resp = _panel(role).delete("/api/kb/entries/e1")
    assert resp.status_code == 204
    gone.assert_awaited_once()
    assert kb_api.KB_GATE_HEALTH["refused"] == 0


def test_everyone_signed_in_still_reads_it():
    with patch.object(kb_api.db, "get_kb_categories", AsyncMock(return_value=[])):
        resp = _panel("sales").get("/api/kb/categories")
    assert resp.status_code == 200
    assert kb_api.KB_GATE_HEALTH["refused"] == 0


# ── a CRM token used twice ────────────────────────────────────────

_CHAT_SSO = "test-chat-sso-secret-shared-with-crm"
_USER = {"id": "op-1", "email": "operator@example.org", "name": "Ops", "role": "sales", "tunnel_scope": "sales",
         "is_active": True}


def _crm_token(**over) -> str:
    now = datetime.now(timezone.utc)
    payload = {"iss": "crm", "sub": "123", "email": "operator@example.org", "iat": now,
               "exp": now + timedelta(seconds=900), **over}
    return _jwt.encode(payload, _CHAT_SSO, algorithm="HS256")


@pytest.fixture
def sso():
    app = FastAPI()
    app.include_router(auth_routes.router)
    app.dependency_overrides[check_rate_limit] = lambda: None
    client = TestClient(app)
    with patch.object(settings, "chat_sso_secret", _CHAT_SSO), \
            patch.object(settings, "jwt_secret", "ours-only"), \
            patch.object(auth_routes.db, "get_user_by_email", AsyncMock(return_value=dict(_USER))) as lookup:
        yield (lambda token: client.post("/api/auth/sso/crm-exchange", json={"token": token})), lookup


def test_a_token_used_twice_is_counted_and_still_opens_the_session(sso):
    post, _ = sso
    token = _crm_token(sub="a")
    assert post(token).status_code == 200 and post(token).status_code == 200
    health = auth_routes.SSO_HEALTH
    assert health["ok"] == 2 and health["replayed"] == 1 and health["replay_refused"] == 0


def test_with_the_switch_on_the_second_use_is_refused(sso):
    post, lookup = sso
    flags._apply({"SSO_SINGLE_USE": True})
    token = _crm_token(sub="b")
    assert post(token).status_code == 200
    again = post(token)
    assert again.status_code == 401 and "already used" in again.json()["detail"]
    assert lookup.await_count == 1, "no account is looked up for a token used before"
    health = auth_routes.SSO_HEALTH
    assert health["ok"] == 1 and health["replayed"] == 1 and health["replay_refused"] == 1


def test_another_token_of_the_same_user_is_not_a_second_use(sso):
    post, _ = sso
    flags._apply({"SSO_SINGLE_USE": True})
    assert post(_crm_token(sub="c1")).status_code == 200 and post(_crm_token(sub="c2")).status_code == 200
    assert auth_routes.SSO_HEALTH["replayed"] == 0


def test_an_exchange_that_opened_no_session_did_not_use_the_token_up(sso):
    post, lookup = sso
    flags._apply({"SSO_SINGLE_USE": True})
    token = _crm_token(sub="d")
    lookup.return_value = None
    with patch.object(auth_routes.db, "user_lookup_failed", return_value=True):
        assert post(token).status_code == 502
    lookup.return_value = dict(_USER)
    assert post(token).status_code == 200, "the dock asks again with the same token after a failed lookup"
    assert auth_routes.SSO_HEALTH["replayed"] == 0
    assert post(token).status_code == 401, "and that one used it up"


def test_a_second_use_that_opens_no_session_does_not_free_the_token(sso):
    post, lookup = sso
    token = _crm_token(sub="f")
    assert post(token).status_code == 200
    lookup.return_value = None
    with patch.object(auth_routes.db, "user_lookup_failed", return_value=True):
        assert post(token).status_code == 502, "the switch is off: the second use is tried, and fails"
    lookup.return_value = dict(_USER)
    flags._apply({"SSO_SINGLE_USE": True})
    assert post(token).status_code == 401, "it stays the token that already opened a session"


def test_a_refused_second_use_does_not_free_the_token(sso):
    post, _ = sso
    flags._apply({"SSO_SINGLE_USE": True})
    token = _crm_token(sub="e")
    assert [post(token).status_code for _ in range(3)] == [200, 401, 401]


def test_a_use_is_forgotten_when_the_token_would_have_expired():
    key = auth_routes._sso_key("any.token.at-all")
    assert auth_routes._sso_seen(key) is False
    auth_routes._sso_used(key, time.time() + 60)
    assert auth_routes._sso_seen(key) is True
    auth_routes._SSO_USED[key] = time.time() - 1
    assert auth_routes._sso_seen(key) is False


def test_the_memory_of_used_tokens_is_bounded(monkeypatch):
    monkeypatch.setattr(auth_routes, "_SSO_USED_MAX", 10)
    soon = time.time() + 600
    for i in range(40):
        auth_routes._sso_used(f"t{i}", soon + i)
    assert len(auth_routes._SSO_USED) <= 10
    assert auth_routes._sso_seen("t39") is True, "the newest are the ones kept"
    assert auth_routes._sso_seen("t0") is False
    assert auth_routes.SSO_HEALTH["forgotten_live"] == 40 - len(auth_routes._SSO_USED), "each one counted"


def test_live_tokens_under_the_bound_are_all_kept(monkeypatch):
    monkeypatch.setattr(auth_routes, "_SSO_USED_MAX", 10)
    for i in range(8):
        auth_routes._sso_used(f"t{i}", time.time() + 600 + i)
    assert len(auth_routes._SSO_USED) == 8 and auth_routes.SSO_HEALTH["forgotten_live"] == 0


def test_every_live_token_forgotten_at_once_is_counted(monkeypatch):
    for i in range(9):
        auth_routes._sso_used(f"t{i}", time.time() + 600 + i)
    monkeypatch.setattr(auth_routes, "_SSO_USED_MAX", 4)
    auth_routes._sso_used("t9", time.time() + 900)
    assert len(auth_routes._SSO_USED) == 4 and auth_routes.SSO_HEALTH["forgotten_live"] == 6


def test_a_token_remembered_already_pushes_no_other_out(monkeypatch):
    monkeypatch.setattr(auth_routes, "_SSO_USED_MAX", 4)
    for i in range(4):
        auth_routes._sso_used(f"t{i}", time.time() + 600 + i)
    assert len(auth_routes._SSO_USED) == 4
    auth_routes._sso_used("t3", time.time() + 900)
    assert set(auth_routes._SSO_USED) == {"t0", "t1", "t2", "t3"} and auth_routes.SSO_HEALTH["forgotten_live"] == 0
    auth_routes._sso_used("t4", time.time() + 900)
    assert set(auth_routes._SSO_USED) == {"t1", "t2", "t3", "t4"} and auth_routes.SSO_HEALTH["forgotten_live"] == 1


def test_tokens_that_expired_are_dropped_without_being_counted(monkeypatch):
    monkeypatch.setattr(auth_routes, "_SSO_USED_MAX", 10)
    for i in range(8):
        auth_routes._SSO_USED[f"old{i}"] = time.time() - 1
    auth_routes._sso_used("new", time.time() + 600)
    assert set(auth_routes._SSO_USED) == {"new"} and auth_routes.SSO_HEALTH["forgotten_live"] == 0


def test_a_token_without_a_number_for_exp_is_kept_five_minutes():
    auth_routes._sso_used("odd", "soon")
    assert 290 < auth_routes._SSO_USED["odd"] - time.time() <= 300


def test_a_later_use_never_shortens_what_is_remembered():
    far = time.time() + 900
    auth_routes._sso_used("k", far)
    auth_routes._sso_used("k", time.time() + 5)
    assert auth_routes._SSO_USED["k"] == far


class _Lookups:
    """The account lookup of two exchanges of one token: the first waits until let go and then fails or finds the
    user, as the test says; the second answers at once."""

    def __init__(self, first_finds: bool):
        import asyncio

        self.calls, self.first_finds = 0, first_finds
        self.first_in, self.let_go = asyncio.Event(), asyncio.Event()

    async def __call__(self, _email):
        self.calls += 1
        if self.calls == 1:
            self.first_in.set()
            await self.let_go.wait()
            return dict(_USER) if self.first_finds else None
        return dict(_USER)


async def _two_at_once(first_finds: bool):
    """(the first exchange's outcome, the second's, the request, the exchanges still running once the second left),
    the second made while the first waits for its lookup."""
    import asyncio

    lookups = _Lookups(first_finds)
    req = auth_routes.CrmExchangeRequest(token=_crm_token(sub="two"))

    async def one():
        try:
            return (await auth_routes.crm_sso_exchange(req, None)).token is not None
        except HTTPException as e:
            return e.status_code

    with patch.object(settings, "chat_sso_secret", _CHAT_SSO), patch.object(settings, "jwt_secret", "ours-only"), \
            patch.object(auth_routes.db, "get_user_by_email", lookups), \
            patch.object(auth_routes.db, "user_lookup_failed", return_value=True):
        first = asyncio.create_task(one())
        await lookups.first_in.wait()
        second = await one()
        still_running = dict(auth_routes._SSO_RUNNING)
        lookups.let_go.set()
        return await first, second, req, still_running


@pytest.mark.asyncio
async def test_a_failed_exchange_does_not_erase_the_use_of_one_that_ran_beside_it():
    first, second, req, still_running = await _two_at_once(first_finds=False)
    assert (first, second) == (502, True)
    assert still_running == {auth_routes._sso_key(req.token): 1}, "the second left; the first is still running"
    health = auth_routes.SSO_HEALTH
    assert health["replayed"] == 1, "the second came while the first was running"
    assert auth_routes._sso_seen(auth_routes._sso_key(req.token)) is True, "the second's session is remembered"
    assert auth_routes._SSO_RUNNING == {}


@pytest.mark.asyncio
async def test_with_the_switch_on_only_one_of_two_at_once_opens_a_session():
    flags._apply({"SSO_SINGLE_USE": True})
    first, second, _req, _running = await _two_at_once(first_finds=True)
    assert (first, second) == (True, 401)
    assert auth_routes.SSO_HEALTH["ok"] == 1 and auth_routes.SSO_HEALTH["replay_refused"] == 1
    assert auth_routes._SSO_RUNNING == {}


@pytest.mark.asyncio
async def test_with_the_switch_on_a_refused_one_leaves_the_running_one_counted():
    """The refused exchange never joined the running ones, so it takes nothing off them when it leaves."""
    flags._apply({"SSO_SINGLE_USE": True})
    first, second, req, still_running = await _two_at_once(first_finds=False)
    assert (first, second) == (502, 401)
    assert still_running == {auth_routes._sso_key(req.token): 1}
    assert auth_routes._sso_seen(auth_routes._sso_key(req.token)) is False, "no session was opened: free to retry"


@pytest.mark.asyncio
async def test_health_names_the_door_and_the_gate():
    from app.api.health import health_detail

    door.CHAT_DOOR_HEALTH["channel_id_refused"] = 3
    kb_api.KB_GATE_HEALTH["refused"] = 2
    with patch("app.api.health.get_scheduler_health", return_value={}), \
            patch("app.api.health.supervisor_columns_status", return_value=True):
        payload = await health_detail()
    assert payload["chat_door"] == {"channel_id_refused": 3, "ownerless": 0, "ownerless_refused": 0}
    assert payload["kb_gate"] == {"refused": 2}
    assert {"replayed", "replay_refused", "forgotten_live"} <= set(payload["sso"])
