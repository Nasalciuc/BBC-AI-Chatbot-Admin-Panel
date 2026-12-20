"""PR-11 — the ASGI fail2ban guard: jails, fail-open, poisoned-ban, enforce."""

import asyncio
import os
import sys

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.security import ban_guard, ban_store, client_ip

_REAL_RECORD_BAN_ROW = ban_guard.record_ban_row


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    flags._reset_for_tests()
    ban_guard._reset_for_tests()
    ban_store._reset_for_tests()
    client_ip._reset_for_tests()
    # No REDIS_URL → memory store; IP trusted by default. The audit row is
    # exercised in its own test; elsewhere it would reach for a real client.
    monkeypatch.setattr(ban_guard, "record_ban_row",
                        __import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock())
    monkeypatch.setattr("app.services.email.send_ops_alert_email",
                        __import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock())
    yield
    ban_guard._reset_for_tests()
    ban_store._reset_for_tests()


class _App:
    def __init__(self):
        self.called = False

    async def __call__(self, scope, receive, send):
        self.called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _scope(path, headers=None, ip="203.0.113.9"):
    return {
        "type": "http",
        "path": path,
        "client": (ip, 12345),
        "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
    }


async def _run(mw, scope):
    sent = []

    async def send(m):
        sent.append(m)

    async def receive():
        return {"type": "http.request", "body": b""}

    await mw(scope, receive, send)
    return sent


def _status(sent):
    for m in sent:
        if m["type"] == "http.response.start":
            return m["status"]
    return None


@pytest.mark.asyncio
async def test_shadow_mode_counts_but_does_not_block(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    sent = await _run(mw, _scope("/.env"))
    assert app.called is True  # passed through
    assert _status(sent) == 200
    assert ban_guard.FAIL2BAN_HEALTH["would_ban"] == 1
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 0


@pytest.mark.asyncio
async def test_enforce_bans_from_the_next_request(monkeypatch):
    # The tripwire itself gets its normal answer; the next request is a 403.
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    sent = await _run(mw, _scope("/.env"))
    assert app.called is True and _status(sent) == 200
    app.called = False
    sent = await _run(mw, _scope("/api/chat/abc"))
    assert app.called is False and _status(sent) == 403
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 1
    assert ban_guard.FAIL2BAN_HEALTH["blocked"] == 1


@pytest.mark.asyncio
async def test_api_honeypot_path(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    mw = ban_guard.BanGuardMiddleware(_App())
    await _run(mw, _scope("/api/admin/export"))
    assert _status(await _run(mw, _scope("/"))) == 403
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"]["honeypot_api"] == 1


@pytest.mark.asyncio
async def test_segment_exact_not_prefix(monkeypatch):
    # /api/chats is a honeypot; /api/chat/x (the real chat) must pass.
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    sent = await _run(mw, _scope("/api/chat/abc"))
    assert app.called is True and _status(sent) == 200
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"] == {}


@pytest.mark.asyncio
async def test_basic_header_banned(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    mw = ban_guard.BanGuardMiddleware(_App())
    await _run(mw, _scope("/api/leads", {"authorization": "Basic Zm9vOmJhcg=="}))
    assert _status(await _run(mw, _scope("/api/leads"))) == 403


class _NotFoundApp(_App):
    async def __call__(self, scope, receive, send):
        self.called = True
        await send({"type": "http.response.start", "status": 404, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


@pytest.mark.asyncio
async def test_scan_jail_five_404s_ban(monkeypatch):
    # The 8 Sep replay: a burst of 404s on /api/* → ban; the next request 403.
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    mw = ban_guard.BanGuardMiddleware(_NotFoundApp())
    for i in range(4):
        await _run(mw, _scope(f"/api/nope{i}"))
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"].get("scan") is None
    await _run(mw, _scope("/api/nope4"))
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"]["scan"] == 1
    assert _status(await _run(mw, _scope("/api/chat/x"))) == 403


@pytest.mark.asyncio
async def test_staff_with_valid_jwt_never_banned(monkeypatch):
    import jwt as _jwt
    from config.settings import settings
    monkeypatch.setattr(settings, "jwt_secret", "test-secret-for-ban-guard-0123456789")
    tok = _jwt.encode({"sub": "u1"}, settings.jwt_secret, algorithm="HS256")
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    mw = ban_guard.BanGuardMiddleware(_NotFoundApp())
    hdr = {"authorization": f"Bearer {tok}"}
    for i in range(20):
        await _run(mw, _scope(f"/api/nope{i}", hdr))
    await _run(mw, _scope("/.env", hdr))
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 0
    assert ban_guard.FAIL2BAN_HEALTH["staff_alerts"] == 1
    # The same IP without the token is not banned either.
    app = _App()
    sent = await _run(ban_guard.BanGuardMiddleware(app), _scope("/api/chat/x"))
    assert _status(sent) == 200


@pytest.mark.asyncio
async def test_ignored_ip_never_banned(monkeypatch):
    from config.settings import settings
    monkeypatch.setattr(settings, "ban_ignore_ips", "198.51.100.7, 198.51.100.8")
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    mw = ban_guard.BanGuardMiddleware(_App())
    await _run(mw, _scope("/.env", ip="198.51.100.7"))
    assert _status(await _run(mw, _scope("/", ip="198.51.100.7"))) == 200
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 0


@pytest.mark.asyncio
async def test_decoy_key_bans_a_week(monkeypatch):
    from config.settings import settings
    monkeypatch.setattr(settings, "decoy_bundle_key", "bbc_live_DECOYKEY_abcdef")
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    client_ip.CLIENT_IP_HEALTH["ip_verified"] = True   # a passed IP self-test
    mw = ban_guard.BanGuardMiddleware(_App())
    await _run(mw, _scope("/api/leads", {"x-api-key": "bbc_live_DECOYKEY_abcdef"}))
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"]["decoy_key"] == 1
    store = ban_store.get_store()
    # PR-15: the decoy key never waits — it bans under the always: identity.
    assert store._mem["always:203.0.113.9"] - __import__("time").time() > 6 * 24 * 3600


@pytest.mark.asyncio
async def test_unban_lets_the_next_request_through(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    mw = ban_guard.BanGuardMiddleware(_App())
    await _run(mw, _scope("/.env"))
    assert _status(await _run(mw, _scope("/"))) == 403
    await ban_store.get_store().unban("203.0.113.9")
    assert _status(await _run(mw, _scope("/"))) == 200


@pytest.mark.asyncio
async def test_exception_inside_guard_lets_request_through(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    monkeypatch.setattr(ban_store, "get_store", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    app = _App()
    sent = await _run(ban_guard.BanGuardMiddleware(app), _scope("/.env"))
    assert app.called is True and _status(sent) == 200


@pytest.mark.asyncio
async def test_streaming_body_passes_untouched(monkeypatch):
    # SSE: many body chunks with more_body=True must pass through in order.
    class _Stream(_App):
        async def __call__(self, scope, receive, send):
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream")]})
            for i in range(3):
                await send({"type": "http.response.body", "body": f"data: {i}\n\n".encode(), "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    sent = await _run(ban_guard.BanGuardMiddleware(_Stream()), _scope("/api/chat/stream"))
    bodies = [m["body"] for m in sent if m["type"] == "http.response.body"]
    assert bodies[:3] == [b"data: 0\n\n", b"data: 1\n\n", b"data: 2\n\n"]


@pytest.mark.asyncio
async def test_revoke_sessions_old_token_rejected():
    import time as _t
    store = ban_store.get_store()
    await store.revoke_sessions("u-42")
    rb = ban_store.revoked_before_sync("u-42")
    assert rb is not None and rb <= int(_t.time())


@pytest.mark.asyncio
async def test_poisoned_cross_site_is_counted_not_banned(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    sent = await _run(mw, _scope("/.env", {"sec-fetch-site": "cross-site", "sec-fetch-mode": "no-cors"}))
    assert app.called is True and _status(sent) == 200
    assert ban_guard.FAIL2BAN_HEALTH["poisoned_skipped"] == 1


@pytest.mark.parametrize("mode", ["cors", "navigate", "same-origin", ""])
@pytest.mark.asyncio
async def test_any_cross_site_mode_is_counted_not_banned(monkeypatch, mode):
    # fetch() is cors, a link or redirect is navigate: the browser sends both.
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    headers = {"sec-fetch-site": "cross-site"}
    if mode:
        headers["sec-fetch-mode"] = mode
    sent = await _run(mw, _scope("/.env", headers))
    assert app.called is True and _status(sent) == 200
    assert ban_guard.FAIL2BAN_HEALTH["poisoned_skipped"] == 1


@pytest.mark.asyncio
async def test_excluded_paths_never_ban(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    for p in ("/health", "/api/cron/daily-learning", "/api/integration/x"):
        app.called = False
        sent = await _run(mw, _scope(p))
        assert app.called is True, p


@pytest.mark.asyncio
async def test_fail_open_when_ip_untrusted(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    client_ip.CLIENT_IP_HEALTH["ip_trusted"] = False
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    sent = await _run(mw, _scope("/.env"))
    assert app.called is True  # fail-open
    assert ban_guard.FAIL2BAN_HEALTH["degraded"] is True


@pytest.mark.asyncio
async def test_ban_doubles_capped_at_week():
    store = ban_store.BanStore(None)
    a, _ = await store.ban("1.1.1.1", "honeypot", 3600)
    store._mem.pop("1.1.1.1")  # the first ban ran out; the identity comes back
    b, created = await store.ban("1.1.1.1", "honeypot", 3600)
    assert created and b == 2 * a
    for _ in range(10):
        store._mem.pop("1.1.1.1", None)
        last, _ = await store.ban("1.1.1.1", "honeypot", 3600)
    assert last == 7 * 24 * 3600


@pytest.mark.asyncio
async def test_a_ban_already_held_is_neither_doubled_nor_recorded_twice():
    store = ban_store.BanStore(None)
    first = await store.ban("2.2.2.2", "honeypot", 3600)
    again = await store.ban("2.2.2.2", "honeypot", 3600)
    assert first == (3600, True)
    assert again[1] is False and again[0] <= 3600
    assert store._counts["2.2.2.2"] == 1


@pytest.mark.asyncio
async def test_parallel_trips_write_one_row_and_one_alert(monkeypatch):
    store = ban_store.BanStore(None)
    rows = AsyncMock()
    monkeypatch.setattr(ban_guard, "record_ban_row", rows)
    alert = AsyncMock()
    monkeypatch.setattr(ban_guard, "_ops_alert", alert)
    for _ in range(3):
        await ban_guard._ban_identity(store, "3.3.3.3", "honeypot", 3600, alert=True)
    assert rows.await_count == 1 and alert.await_count == 1
    assert ban_guard.FAIL2BAN_HEALTH["ban_already_held"] == 2


class _NxRedis:
    """Just enough Redis for ban(): every call yields to the loop first, so
    concurrent bans really interleave; SET NX is the only gate."""

    def __init__(self):
        self.keys: dict = {}
        self.incrs = 0

    async def set(self, key, value, nx=False, ex=None):
        await asyncio.sleep(0)
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    async def ttl(self, key):
        await asyncio.sleep(0)
        return 3500

    async def incr(self, key):
        await asyncio.sleep(0)
        self.incrs += 1
        return self.incrs

    async def eval(self, script, numkeys, key, arg):
        """The ban's repeat count, raised and given its month in one step."""
        assert script == ban_store._COUNT_BAN
        return await self.incr(key)

    async def expire(self, key, seconds):
        await asyncio.sleep(0)
        return True


@pytest.mark.asyncio
async def test_concurrent_trips_write_one_row_and_one_alert(monkeypatch):
    fake = _NxRedis()
    store = ban_store.BanStore(redis_client=fake)
    rows = AsyncMock()
    monkeypatch.setattr(ban_guard, "record_ban_row", rows)
    alert = AsyncMock()
    monkeypatch.setattr(ban_guard, "_ops_alert", alert)
    await asyncio.gather(*(
        ban_guard._ban_identity(store, "6.6.6.6", "honeypot", 3600, alert=True) for _ in range(5)
    ))
    assert rows.await_count == 1 and alert.await_count == 1
    assert fake.incrs == 1  # only the claimer counts the repeat
    assert ban_guard.FAIL2BAN_HEALTH["ban_already_held"] == 4


@pytest.mark.asyncio
async def test_redis_ban_claims_with_nx_and_only_the_winner_counts():
    fake = AsyncMock()
    fake.set.side_effect = [True, None]
    fake.eval.return_value = 1   # the repeat count, raised and given its month in one step (_COUNT_BAN)
    fake.ttl.return_value = 3500
    store = ban_store.BanStore(redis_client=fake)
    assert await store.ban("4.4.4.4", "honeypot", 3600) == (3600, True)
    assert await store.ban("4.4.4.4", "honeypot", 3600) == (3500, False)
    assert [c.args[0] for c in fake.eval.await_args_list] == [ban_store._COUNT_BAN], "counted once, by the winner"
    assert fake.eval.await_args_list[0].args[1:] == (1, "bancount:4.4.4.4", 30 * 24 * 3600)
    assert fake.set.await_args_list[0].kwargs == {"nx": True, "ex": 3600}


@pytest.mark.asyncio
async def test_a_failed_live_unban_is_reported():
    fake = AsyncMock()
    fake.delete.side_effect = RuntimeError("redis down")
    assert await ban_store.BanStore(redis_client=fake).unban("5.5.5.5") is False
    assert await ban_store.BanStore(None).unban("5.5.5.5") is True


@pytest.mark.asyncio
async def test_disabled_flag_is_noop(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENABLED", "false")
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    sent = await _run(mw, _scope("/.env"))
    assert app.called is True


@pytest.mark.asyncio
async def test_real_account_wrong_passwords_never_ban_ip(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    for _ in range(5):
        await ban_guard.note_login_failure("203.0.113.9", "dan@buybusinessclass.com")
    assert await ban_store.get_store().is_banned("203.0.113.9") is False


@pytest.mark.asyncio
async def test_four_distinct_emails_ban_ip(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    for e in ("a@x.com", "b@x.com", "c@x.com"):
        await ban_guard.note_login_failure("203.0.113.9", e)
    assert await ban_store.get_store().is_banned("203.0.113.9") is False
    await ban_guard.note_login_failure("203.0.113.9", "d@x.com")
    assert await ban_store.get_store().is_banned("203.0.113.9") is True


@pytest.mark.asyncio
async def test_decoy_login_and_form_trap_ban(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    await ban_guard.note_login_failure("203.0.113.10", "admin@buybusinessclass.com")
    assert await ban_store.get_store().is_banned("203.0.113.10") is True
    await ban_guard.note_login_failure("203.0.113.11", "x@y.com", form_trap=True)
    assert await ban_store.get_store().is_banned("203.0.113.11") is True


@pytest.mark.asyncio
async def test_missing_bans_table_logs_once_and_stays_quiet(monkeypatch):
    real = _REAL_RECORD_BAN_ROW

    calls = {"n": 0}

    async def _fail(fn, **kw):
        calls["n"] += 1
        err = RuntimeError('relation "security_bans" does not exist')
        err.code = "42P01"  # PostgREST's APIError carries the database's code
        raise err

    monkeypatch.setattr("app.db.supabase._run_sync", _fail)
    await real("203.0.113.9", "honeypot", 60)
    await real("203.0.113.9", "honeypot", 60)
    assert calls["n"] == 1
    assert ban_guard.FAIL2BAN_HEALTH["table_missing"] is True


@pytest.mark.asyncio
async def test_revocation_is_seen_even_when_the_sync_redis_is_down(monkeypatch):
    """Review fix: revoke_sessions also keeps the mark in memory, so the sync
    reader sees it when response_cache's Redis client is unavailable."""
    from unittest.mock import AsyncMock as _AM

    fake = _AM()
    store = ban_store.BanStore(redis_client=fake)
    monkeypatch.setattr("app.services.response_cache._get_redis", lambda: None)
    await store.revoke_sessions("u-77")
    assert ban_store.revoked_before_sync("u-77") is not None


@pytest.mark.asyncio
async def test_unban_endpoint_records_nothing_when_the_live_ban_stays(monkeypatch):
    from unittest.mock import MagicMock

    from app.api import security_bans

    monkeypatch.setattr(security_bans, "enforce_or_log", lambda *a, **k: True)
    fake_store = MagicMock()
    fake_store.unban = AsyncMock(return_value=False)
    monkeypatch.setattr("app.security.ban_store.get_store", lambda: fake_store)
    calls = []

    async def _run(fn, **kw):
        calls.append(kw.get("label"))
        return MagicMock(data=[{"identity": "6.6.6.6"}])

    monkeypatch.setattr(security_bans, "_run_sync", _run)
    monkeypatch.setattr(security_bans, "get_client", MagicMock())
    res = await security_bans.unban("ban-1", user={"id": "u0", "role": "owner"})
    assert res["success"] is False and res["error"] == "Unban failed"
    assert calls == ["security_bans"], "the row was stamped unbanned although the ban is live"


# ── 19 Dec 2026, after 92.118.39.37 (curl, ~119,000 requests): stricter ──

_CURL = {"user-agent": "curl/7.88.1"}
_CHROME = {"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/131.0.0.0 Safari/537.36"}
_FB_APP = {"user-agent": "Mozilla/5.0 (Linux; Android 14; SM-S918B Build/UP1A.231005.007; wv) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Version/4.0 Chrome/131.0.6778.104 Mobile Safari/537.36 "
                         "[FB_IAB/FB4A;FBAV/490.0.0.48.85;]"}


def _req(path, headers=None, ip="203.0.113.9", method="GET"):
    scope = _scope(path, headers, ip)
    scope["method"] = method
    return scope


def _ban_left(ip):
    return ban_store.get_store()._mem[ip] - __import__("time").time()


def test_tool_user_agents_and_routes():
    for ua in ("curl/7.88.1", "Python-urllib/3.10", "python-requests/2.32.3", "python-httpx/0.27.0",
               "Go-http-client/2.0", "GuzzleHttp/7", "Wget/1.21.4", "okhttp/4.12.0", "aiohttp/3.9"):
        assert ban_guard._is_tool_ua(ua), ua
    for ua in ("", _CHROME["user-agent"], _FB_APP["user-agent"], "GoogleOther",
               "meta-externalads/1.1 (+https://developers.facebook.com/docs/sharing/webmasters/crawler)"):
        assert not ban_guard._is_tool_ua(ua), ua
    for path in ("/api/chat", "/api/chat/init", "/api/chat/stream/abc", "/api/auth/login", "/api/auth/mfa"):
        assert ban_guard._tool_route(path), path
    # By segment (/api/chats is an API honeypot); the CRM's SSO exchange and the webhooks are no tool route.
    for path in ("/api/chats", "/api/chatbot", "/api/auth/sso/crm-exchange", "/api/channels/whatsapp/inbound",
                 "/api/leads", "/health", "/"):
        assert not ban_guard._tool_route(path), path


@pytest.mark.asyncio
async def test_enforcement_is_on_by_default(monkeypatch):
    monkeypatch.delenv("FAIL2BAN_ENFORCE", raising=False)
    assert ban_guard.fail2ban_enforced() is True
    mw = ban_guard.BanGuardMiddleware(_App())
    await _run(mw, _scope("/.env"))
    assert _status(await _run(mw, _scope("/"))) == 403
    # false keeps the shadow: counted, nothing blocked.
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    assert ban_guard.fail2ban_enforced() is False


@pytest.mark.asyncio
async def test_a_tool_on_the_chat_is_refused_every_time_and_banned_a_day_at_the_third(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    from app.services import email as em
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    sent = await _run(mw, _req("/api/chat/init", _CURL, method="POST"))
    assert app.called is False and _status(sent) == 403  # no conversation, no reply from the bot
    assert ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 1 and ban_guard.FAIL2BAN_HEALTH["blocked"] == 1
    # One stray tool bans nobody: a browser behind the same address still passes.
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 0
    sent = await _run(mw, _req("/api/chat/init", _CHROME, method="POST"))
    assert app.called is True and _status(sent) == 200
    # The login is a tool route too; the third tool request within the window bans the address a day.
    app.called = False
    sent = await _run(mw, _req("/api/auth/login", {"user-agent": "python-requests/2.32"}, method="POST"))
    assert app.called is False and _status(sent) == 403 and ban_guard.FAIL2BAN_HEALTH["banned"] == 0
    sent = await _run(mw, _req("/api/chat", _CURL, method="POST"))
    assert _status(sent) == 403
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"]["tool_client"] == 1 and ban_guard.FAIL2BAN_HEALTH["banned"] == 1
    assert 23 * 3600 < _ban_left("203.0.113.9") <= 24 * 3600
    # Banned by its IP now: a browser's user agent from it changes nothing.
    sent = await _run(mw, _req("/api/chat/init", _CHROME, method="POST"))
    assert app.called is False and _status(sent) == 403
    assert em.send_ops_alert_email.await_count == 1
    assert "jail=tool_client" in em.send_ops_alert_email.await_args.args[1]
    assert ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 3


@pytest.mark.asyncio
async def test_a_tool_is_refused_without_redis_or_a_proven_address_and_nobody_is_banned(monkeypatch):
    """The refusal needs no jail: with the address not proven (or Redis down) the jails stand down, as before, and the
    tool is still refused; a browser passes."""
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    client_ip.CLIENT_IP_HEALTH["ip_trusted"] = False
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    for _ in range(5):
        sent = await _run(mw, _req("/api/chat/init", _CURL, method="POST"))
        assert app.called is False and _status(sent) == 403
    assert ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 5 and ban_guard.FAIL2BAN_HEALTH["banned"] == 0
    assert ban_guard.FAIL2BAN_HEALTH["degraded"] is True
    sent = await _run(mw, _req("/api/chat/init", _CHROME, method="POST"))
    assert app.called is True and _status(sent) == 200
    sent = await _run(mw, _req("/.env", _CURL))  # no jail while degraded: the honeypot answers and bans nobody
    assert _status(sent) == 200 and ban_guard.FAIL2BAN_HEALTH["by_jail"] == {}


@pytest.mark.asyncio
async def test_a_tool_in_the_shadow_is_counted_not_refused(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    for _ in range(3):
        app.called = False
        sent = await _run(mw, _req("/api/chat/init", _CURL, method="POST"))
        assert app.called is True and _status(sent) == 200
    # Counted as a tool three times; the jail would have banned at the third; and each POST with no Origin is still
    # seen by the behaviour trap that watched it before this jail (3 + 1 would-be bans, none real).
    assert ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 3 and ban_guard.FAIL2BAN_HEALTH["would_ban"] == 4
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 0 and ban_guard.FAIL2BAN_HEALTH["blocked"] == 0


@pytest.mark.asyncio
async def test_no_header_makes_the_guard_skip_a_request(monkeypatch, caplog):
    """A byte that is no UTF-8 in any header (curl -H $'X-A: \\xff') once raised in the guard, which then let the
    request through: past the blocked network, the bans and the tool refusal."""
    import logging
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    odd = {"x-a": "\xff\xfe", **_CURL}
    scope = _req("/api/chat/init", None, "92.118.39.37", "POST")
    scope["headers"] = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in odd.items()]
    assert _status(await _run(mw, scope)) == 403 and ban_guard.FAIL2BAN_HEALTH["network_blocked"] == 1
    scope = _req("/api/chat/init", None, "198.51.100.90", "POST")
    scope["headers"] = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in odd.items()]
    assert _status(await _run(mw, scope)) == 403 and ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 1
    assert app.called is False and ban_guard.FAIL2BAN_HEALTH["skipped"] == 0
    # Whatever else fails in the guard lets the request through, counted and said once per kind (never silent).
    monkeypatch.setattr(ban_guard, "in_blocked_network", MagicMock(side_effect=RuntimeError("boom")))
    with caplog.at_level(logging.WARNING, logger="app.security.ban_guard"):
        for _ in range(3):
            assert _status(await _run(mw, _req("/", _CHROME))) == 200
    assert ban_guard.FAIL2BAN_HEALTH["skipped"] == 3
    assert sum("was not checked (RuntimeError" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.asyncio
async def test_what_is_no_tool_on_a_tool_route_passes(monkeypatch):
    """The other side of the jail: the CRM's server calls, the webhooks, the browsers, the in-app browsers, the
    crawlers, staff, the ignored IPs. Same IP throughout: one wrong ban would show as a 403 on the next."""
    import jwt as _jwt
    from config.settings import settings
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    monkeypatch.setattr(settings, "jwt_secret", "test-secret-for-ban-guard-0123456789")
    staff = {"authorization": f"Bearer {_jwt.encode({'sub': 'u1'}, settings.jwt_secret, algorithm='HS256')}",
             **_CURL}
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    cases = [
        ("/api/auth/sso/crm-exchange", {"user-agent": "Python-urllib/3.10"}, "POST"),
        ("/api/channels/whatsapp/inbound", {"user-agent": "GuzzleHttp/7"}, "POST"),
        ("/api/channels/messenger/inbound", _CURL, "POST"),
        ("/health", _CURL, "GET"),
        ("/api/chat/init", _CHROME, "POST"),
        ("/api/chat/init", _FB_APP, "POST"),
        ("/api/chat/init", {"user-agent": "GoogleOther"}, "POST"),
        ("/api/chat/init", {}, "POST"),
        ("/api/chat/init", staff, "POST"),
    ]
    for path, hdr, method in cases:
        app.called = False
        sent = await _run(mw, _req(path, hdr, method=method))
        assert app.called is True and _status(sent) == 200, (path, hdr)
    assert "tool_client" not in ban_guard.FAIL2BAN_HEALTH["by_jail"]
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 0 and ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 0
    monkeypatch.setattr(settings, "ban_ignore_ips", "198.51.100.7")
    sent = await _run(mw, _req("/api/chat/init", _CURL, "198.51.100.7", "POST"))
    assert _status(sent) == 200 and ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 0


@pytest.mark.asyncio
async def test_a_tool_on_an_api_honeypot_gets_the_honeypot_and_a_week(monkeypatch):
    # A honeypot's own request gets its normal answer (the attacker learns nothing) and bans a week, more than the
    # tool's day. Off the tool routes (/api/chats is no /api/chat/ route) a tool gets that answer too; on them
    # (/api/auth/token, and /api/chat/typing/x.sql, which looks like a honeypot and is a real route that runs its
    # handler) a tool is refused like anywhere on them, its strike counted, and the ban stands all the same.
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    for ip, path, answered in (("198.51.100.31", "/api/chats", True), ("198.51.100.32", "/api/auth/token", False)):
        app.called = False
        sent = await _run(mw, _req(path, _CURL, ip))
        assert app.called is answered and _status(sent) == (200 if answered else 403), path
        assert _ban_left(ip) > 6 * 24 * 3600, path
        assert _status(await _run(mw, _req("/", _CHROME, ip))) == 403
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"] == {"honeypot_api": 2}
    assert ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 1
    # spared as a planted request (cross-site), a tool on a real route under a honeypot's name is still refused
    app.called = False
    poisoned = {**_CURL, "sec-fetch-site": "cross-site"}
    sent = await _run(mw, _req("/api/chat/typing/x.sql", poisoned, "198.51.100.33", "POST"))
    assert app.called is False and _status(sent) == 403
    assert ban_guard.FAIL2BAN_HEALTH["poisoned_skipped"] == 1 and ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 2
    # ... and a browser there gets what it got before (the honeypot jail for the .sql, then the app)
    app.called = False
    sent = await _run(mw, _req("/api/chat/typing/x.sql", {**_CHROME, "sec-fetch-site": "cross-site"},
                               "198.51.100.34", "POST"))
    assert app.called is True and _status(sent) == 200


@pytest.mark.asyncio
async def test_a_tools_scan_is_banned_a_day_a_browsers_an_hour(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    mw = ban_guard.BanGuardMiddleware(_NotFoundApp())
    for ip, hdr in (("198.51.100.51", _CURL), ("198.51.100.52", _CHROME)):
        for i in range(5):
            await _run(mw, _req(f"/api/nope{i}", hdr, ip))
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"]["scan"] == 2
    assert 23 * 3600 < _ban_left("198.51.100.51") <= 24 * 3600
    assert 0 < _ban_left("198.51.100.52") <= 3600


@pytest.mark.asyncio
async def test_a_blocked_network_is_refused_on_every_path(monkeypatch, caplog):
    import logging
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")  # no jail needed: refused even in the shadow
    client_ip.CLIENT_IP_HEALTH["ip_trusted"] = False  # and even when the jails fail open
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    with caplog.at_level(logging.WARNING, logger="app.security.ban_guard"):
        for path, method in (("/", "GET"), ("/api/chat/init", "OPTIONS"),
                             ("/api/chat/init", "POST"), ("/api/cron/daily-learning", "POST")):
            sent = await _run(mw, _req(path, _CHROME, "92.118.39.37", method))
            assert app.called is False and _status(sent) == 403, (path, method)
    assert ban_guard.FAIL2BAN_HEALTH["network_blocked"] == 4
    # The platform's health check answers everyone and no address is read for it: it comes without the edge's
    # header, and reading it there would report that header missing at every start. It answers "ok", nothing else.
    with patch.object(ban_guard.BanGuardMiddleware, "_ip_from", side_effect=AssertionError("read")):
        assert _status(await _run(mw, _req("/health", _CHROME, "92.118.39.37"))) == 200
    assert ban_guard.FAIL2BAN_HEALTH["skipped"] == 0
    # The two health routes that take a secret are read like any path: a blocked network does not get to guess it.
    for path in ("/health/detail", "/health/ip-echo"):
        app.called = False
        assert _status(await _run(mw, _req(path, _CHROME, "92.118.39.37"))) == 403, path
    assert ban_guard.FAIL2BAN_HEALTH["network_blocked"] == 6
    assert sum("BLOCKED_NETWORKS" in r.getMessage() for r in caplog.records) == 1  # logged once per address
    sent = await _run(mw, _req("/", _CHROME, "::ffff:92.118.39.200"))
    assert _status(sent) == 403  # the same address written as IPv6
    # The neighbours outside the /24 pass.
    for ip in ("92.118.40.7", "92.118.38.255", "203.0.113.9"):
        app.called = False
        sent = await _run(mw, _req("/api/chat/init", _CHROME, ip, "POST"))
        assert app.called is True and _status(sent) == 200, ip


@pytest.mark.asyncio
async def test_blocked_networks_are_a_flag(monkeypatch, caplog):
    import logging
    from config.settings import settings
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    monkeypatch.setenv("BLOCKED_NETWORKS", "10.9.0.0/16, not-a-network 2001:db8::/32")
    with caplog.at_level(logging.WARNING, logger="app.security.ban_guard"):
        assert _status(await _run(mw, _req("/", _CHROME, "10.9.1.2"))) == 403
        assert _status(await _run(mw, _req("/", _CHROME, "2001:db8::5"))) == 403
        # The value replaces the default: the attack's /24 passes now.
        assert _status(await _run(mw, _req("/", _CHROME, "92.118.39.37"))) == 200
    assert any("not-a-network" in r.getMessage() for r in caplog.records)  # the bad part is named, the rest holds
    # A network wider than /16 (or /32 in IPv6) is a typo that would refuse everyone: left out, named.
    monkeypatch.setenv("BLOCKED_NETWORKS", "92.118.39.0/2 0.0.0.0/0 2001:db8::/16 198.51.100.0/24")
    with caplog.at_level(logging.WARNING, logger="app.security.ban_guard"):
        assert [str(n) for n in ban_guard.blocked_networks()] == ["198.51.100.0/24"]
    assert sum("is wider than" in r.getMessage() for r in caplog.records) == 3
    assert _status(await _run(mw, _req("/", _CHROME, "92.118.39.37"))) == 200
    # A list in the flags row is its parts (set as the row holds it: flag() would hand it over as its printed form,
    # of which no part is a network, and the block would be off without a word).
    flags._snapshot["BLOCKED_NETWORKS"] = ["10.9.0.0/16", "10.8.0.0/16"]
    assert [str(n) for n in ban_guard.blocked_networks()] == ["10.9.0.0/16", "10.8.0.0/16"]
    assert _status(await _run(mw, _req("/", _CHROME, "10.8.1.2"))) == 403
    # ... and so is a list somebody wrote as text.
    flags._snapshot["BLOCKED_NETWORKS"] = "['10.9.0.0/16', \"10.7.0.0/16\"]"
    assert [str(n) for n in ban_guard.blocked_networks()] == ["10.9.0.0/16", "10.7.0.0/16"]
    # A network written as IPv4 inside IPv6 holds the same addresses, by IPv4's own width limit.
    flags._snapshot["BLOCKED_NETWORKS"] = "::ffff:92.118.39.0/120 ::ffff:10.0.0.0/100"
    assert [str(n) for n in ban_guard.blocked_networks()] == ["92.118.39.0/24"]
    assert _status(await _run(mw, _req("/", _CHROME, "92.118.39.37"))) == 403
    # A value in which nothing is a network is a typo: the default stands, said loudly.
    # (a null or a number in the list is no word either: [null] must not read as "none" and switch the block off)
    for typo in ("92.118.39.0/33", "yes", ["nonsense"], "0.0.0.0/0", [None], [42], {"a": 1}, True):
        flags._snapshot["BLOCKED_NETWORKS"] = typo
        with caplog.at_level(logging.ERROR, logger="app.security.ban_guard"):
            assert [str(n) for n in ban_guard.blocked_networks()] == ["92.118.39.0/24"], typo
        assert any("names no network" in r.getMessage() for r in caplog.records), typo
        caplog.clear()
    # Switched off on purpose: empty, or a word that says so.
    for off in ("", "none", "OFF", []):
        flags._snapshot["BLOCKED_NETWORKS"] = off
        assert ban_guard.blocked_networks() == (), off
        assert _status(await _run(mw, _req("/", _CHROME, "92.118.39.37"))) == 200, off
    assert not any("names no network" in r.getMessage() for r in caplog.records)
    # A part that is no network beside one that is: the good one holds, the bad one is an error and is counted
    # (the network somebody meant to refuse is not refused).
    before = ban_guard.FAIL2BAN_HEALTH["networks_rejected"]
    flags._snapshot["BLOCKED_NETWORKS"] = "92.118.39.0/2a4, 10.9.0.0/16"
    with caplog.at_level(logging.ERROR, logger="app.security.ban_guard"):
        assert [str(n) for n in ban_guard.blocked_networks()] == ["10.9.0.0/16"]
    assert ban_guard.FAIL2BAN_HEALTH["networks_rejected"] == before + 1
    assert any("'92.118.39.0/2a4' is no network" in r.getMessage() and r.levelno == logging.ERROR
               for r in caplog.records)
    caplog.clear()
    del flags._snapshot["BLOCKED_NETWORKS"]
    monkeypatch.setenv("BLOCKED_NETWORKS", "")
    assert ban_guard.blocked_networks() == ()
    assert _status(await _run(mw, _req("/", _CHROME, "10.9.1.2"))) == 200
    # The exact IPs of BAN_IGNORE_IPS pass even inside a blocked network; FAIL2BAN_ENABLED false is a full rollback.
    monkeypatch.delenv("BLOCKED_NETWORKS")
    monkeypatch.setattr(settings, "ban_ignore_ips", "92.118.39.7")
    assert _status(await _run(mw, _req("/", _CHROME, "92.118.39.7"))) == 200
    assert _status(await _run(mw, _req("/", _CHROME, "::ffff:92.118.39.7"))) == 200  # however the edge writes it
    assert _status(await _run(mw, _req("/", _CHROME, "92.118.39.8"))) == 403
    assert _status(await _run(mw, _req("/", _CHROME, "::ffff:92.118.39.8"))) == 403
    monkeypatch.setenv("FAIL2BAN_ENABLED", "false")
    assert _status(await _run(mw, _req("/", _CHROME, "92.118.39.8"))) == 200
    assert ban_guard.in_blocked_network("unknown") is False and ban_guard.in_blocked_network("") is False


@pytest.mark.asyncio
async def test_ban_emails_one_per_jail_per_cooldown(monkeypatch):
    """Many addresses cannot fill the inbox or spend the Postmark quota: every ban lands, the emails of one jail
    wait out its cooldown and the next one counts those held back."""
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    from app.services import email as em
    mw = ban_guard.BanGuardMiddleware(_App())
    for i in range(3):
        await _run(mw, _req("/api/admin/export", _CURL, f"198.51.100.6{i}"))
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 3 and ban_guard.record_ban_row.await_count == 3
    assert em.send_ops_alert_email.await_count == 1
    assert ban_guard.FAIL2BAN_HEALTH["ban_alerts_held"] == 2
    # Another jail has its own cooldown.
    await _run(mw, _req("/api/leads", {"authorization": "Basic Zm9vOmJhcg=="}, "198.51.100.70"))
    assert em.send_ops_alert_email.await_count == 2
    # Past the cooldown, the next ban emails and counts the two held back.
    ban_guard._BAN_ALERT_STATE["honeypot_api"][0] -= ban_guard._BAN_ALERT_COOLDOWN + 1
    await _run(mw, _req("/api/admin/export", _CURL, "198.51.100.69"))
    assert em.send_ops_alert_email.await_count == 3
    body = em.send_ops_alert_email.await_args.args[1]
    # ... and names them, so an address that acted inside another's cooldown is not lost from the inbox.
    assert "jail=honeypot_api" in body and "+2 bans" in body
    assert "198.51.100.61, 198.51.100.62" in body
    # The two jails that never wait have the cooldown too: the decoy key is public, and many addresses carrying it
    # were as many emails. Every ban lands; the next email names those held.
    store = ban_store.get_store()
    for i in range(3):
        await ban_guard._ban_identity(store, f"always:198.51.100.8{i}", "decoy_key", 3600, alert=True)
    assert em.send_ops_alert_email.await_count == 4
    assert all(store._mem.get(f"always:198.51.100.8{i}") for i in range(3))
    assert ban_guard._BAN_ALERT_STATE["decoy_key"][1:] == [2, ["always:198.51.100.81", "always:198.51.100.82"]]


@pytest.mark.asyncio
async def test_a_failed_ban_email_keeps_its_addresses_for_the_next(monkeypatch):
    """What the cooldown held is let go only by an email that went: a Postmark call that fails loses no address."""
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    from app.services import email as em
    mw = ban_guard.BanGuardMiddleware(_App())
    await _run(mw, _req("/api/admin/export", _CURL, "198.51.100.100"))        # emailed
    for i in range(12):                                                         # held: more than can be named
        await _run(mw, _req("/api/admin/export", _CURL, f"198.51.100.{101 + i}"))
    assert em.send_ops_alert_email.await_count == 1 and ban_guard.FAIL2BAN_HEALTH["ban_alerts_held"] == 12
    # Past the cooldown the next ban's email fails: nothing is let go, its own ban is held too, and it is not tried
    # again at every ban (the quiet time started with the attempt).
    em.send_ops_alert_email.return_value = False
    ban_guard._BAN_ALERT_STATE["honeypot_api"][0] -= ban_guard._BAN_ALERT_COOLDOWN + 1
    await _run(mw, _req("/api/admin/export", _CURL, "198.51.100.120"))
    await _run(mw, _req("/api/admin/export", _CURL, "198.51.100.121"))
    assert em.send_ops_alert_email.await_count == 2 and ban_guard.FAIL2BAN_HEALTH["ban_alert_failures"] == 1
    assert ban_guard._BAN_ALERT_STATE["honeypot_api"][1] == 14
    # The next one that goes names the first ten and counts the rest.
    em.send_ops_alert_email.return_value = True
    ban_guard._BAN_ALERT_STATE["honeypot_api"][0] -= ban_guard._BAN_ALERT_COOLDOWN + 1
    await _run(mw, _req("/api/admin/export", _CURL, "198.51.100.130"))
    body = em.send_ops_alert_email.await_args.args[1]
    assert "ip=198.51.100.130" in body and "+14 bans" in body and "and 4 more" in body
    assert "198.51.100.101, 198.51.100.102" in body and "198.51.100.110" in body and "198.51.100.111" not in body
    assert ban_guard._BAN_ALERT_STATE["honeypot_api"][1:] == [0, []]
    # A sender that raises is a failed send too.
    em.send_ops_alert_email.side_effect = RuntimeError("postmark")
    ban_guard._BAN_ALERT_STATE["honeypot_api"][0] -= ban_guard._BAN_ALERT_COOLDOWN + 1
    await _run(mw, _req("/api/admin/export", _CURL, "198.51.100.140"))
    assert ban_guard._BAN_ALERT_STATE["honeypot_api"][1:] == [1, ["198.51.100.140"]]
    assert ban_guard.FAIL2BAN_HEALTH["ban_alert_failures"] == 2


@pytest.mark.asyncio
async def test_a_ban_that_arrives_while_the_email_is_sent_is_kept(monkeypatch):
    state = ban_guard._BAN_ALERT_STATE
    assert ban_guard._ban_alert_due("j", "198.51.100.1") == (True, 0, [])
    assert ban_guard._ban_alert_due("j", "198.51.100.2")[0] is False
    state["j"][0] -= ban_guard._BAN_ALERT_COOLDOWN + 1
    due, held, named = ban_guard._ban_alert_due("j", "198.51.100.3")
    assert (due, held, named) == (True, 1, ["198.51.100.2"])
    assert ban_guard._ban_alert_due("j", "198.51.100.4")[0] is False      # arrives during the send
    ban_guard._ban_alert_sent("j", "198.51.100.3", held, named, True)
    assert state["j"][1:] == [1, ["198.51.100.4"]]
    ban_guard._ban_alert_sent("never-seen", "198.51.100.3", 0, [], True)  # no state: nothing to do, nothing raised


def _deep_token():
    """A session token whose first part is a few thousand "[": PyJWT reads it as JSON before any check, and the
    JSON reader ends in RecursionError, which is no InvalidTokenError."""
    import base64
    return base64.urlsafe_b64encode(b"[" * 3000).decode().rstrip("=") + ".e30.x"


@pytest.mark.asyncio
async def test_no_session_token_makes_the_guard_skip_a_request(monkeypatch):
    """One Authorization header once raised in the guard, which then let the request through: a banned address was
    served again, and a tool on the chat got its answer."""
    from config.settings import settings
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    monkeypatch.setattr(settings, "jwt_secret", "test-secret-for-ban-guard-0123456789")
    deep = {"authorization": f"Bearer {_deep_token()}"}
    assert ban_guard._jwt_payload(deep) is None and ban_guard._has_valid_jwt(deep) is False
    assert ban_guard._jwt_sub(deep) == "" and ban_guard.FAIL2BAN_HEALTH["jwt_unreadable"] == 3
    long = {"authorization": "Bearer " + "a" * (ban_guard._TOKEN_MAX + 1)}
    with patch("jwt.decode") as read:
        assert ban_guard._has_valid_jwt(long) is False and not read.called     # too long: not read at all
        assert ban_guard._has_valid_jwt({"authorization": "Bearer " + "a" * ban_guard._TOKEN_MAX}) is not None
        assert read.call_count == 1                                              # at the limit it still is
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    await _run(mw, _req("/.env", _CHROME, "198.51.100.150"))      # banned
    for hdr in (deep, long, {"authorization": "Bearer x.y.z"}):
        app.called = False
        sent = await _run(mw, _req("/", {**_CHROME, **hdr}, "198.51.100.150"))
        assert app.called is False and _status(sent) == 403, hdr["authorization"][:20]
        sent = await _run(mw, _req("/api/chat", {**_CURL, **hdr}, "198.51.100.151", "POST"))
        assert app.called is False and _status(sent) == 403, hdr["authorization"][:20]
    assert ban_guard.FAIL2BAN_HEALTH["skipped"] == 0
    # A browser that sends such a header and is banned nowhere passes, as any request with no session.
    sent = await _run(mw, _req("/", {**_CHROME, **deep}, "198.51.100.152"))
    assert app.called is True and _status(sent) == 200


@pytest.mark.asyncio
async def test_a_tool_with_a_token_that_is_no_staff_session_is_refused(monkeypatch):
    import jwt as _jwt
    from config.settings import settings
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    monkeypatch.setattr(settings, "jwt_secret", "test-secret-for-ban-guard-0123456789")
    limited = _jwt.encode({"sub": "u1", "scope": "mfa"}, settings.jwt_secret, algorithm="HS256")
    forged = _jwt.encode({"sub": "u1"}, "another-secret-0123456789-0123456789", algorithm="HS256")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    for i, token in enumerate((limited, forged)):
        sent = await _run(mw, _req("/api/chat/init", {**_CURL, "authorization": f"Bearer {token}"},
                                   f"198.51.100.16{i}", "POST"))
        assert app.called is False and _status(sent) == 403, i
    assert ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 2


@pytest.mark.asyncio
async def test_a_tripwire_is_no_way_past_the_tools_refusal(monkeypatch):
    """The decoy key is in the panel's bundle for anyone to read, and with a forged cross-site header it only alerts:
    a tool that carried it (or a Basic header) once got the tripwire's "normal answer", which on the chat is a
    conversation."""
    from config.settings import settings
    monkeypatch.setattr(settings, "decoy_bundle_key", "bbc_live_DECOYKEY_abcdef")
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    client_ip.CLIENT_IP_HEALTH["ip_verified"] = True
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    decoy = {"x-api-key": "bbc_live_DECOYKEY_abcdef", "sec-fetch-site": "cross-site"}
    for _ in range(3):
        sent = await _run(mw, _req("/api/chat", {**_CURL, **decoy}, "198.51.100.170", "POST"))
        assert app.called is False and _status(sent) == 403
    assert ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 3 and ban_guard.FAIL2BAN_HEALTH["poisoned_skipped"] == 3
    # ... and its strikes count as anywhere on the tool routes: the third bans the address a day, so the tool is not
    # served from it with a browser's user agent either (the decoy jail itself only alerted: cross-site)
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"]["tool_client"] == 1
    assert 23 * 3600 < _ban_left("198.51.100.170") <= 24 * 3600
    assert _status(await _run(mw, _req("/", _CHROME, "198.51.100.170"))) == 403
    # the widget's bait, the same
    for _ in range(3):
        sent = await _run(mw, _req("/api/chat/v0/transcript-export", {**_CURL, "sec-fetch-site": "cross-site"},
                                   "198.51.100.174"))
        assert app.called is False and _status(sent) == 403
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"]["tool_client"] == 2
    sent = await _run(mw, _req("/api/chat", {**_CURL, "authorization": "Basic Zm9vOmJhcg=="}, "198.51.100.171", "POST"))
    assert app.called is False and _status(sent) == 403
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"]["basic"] == 1
    # What is no tool on a tool route keeps the tripwire's normal answer (the attacker learns nothing), as before.
    sent = await _run(mw, _req("/api/chat", {**_CHROME, **decoy}, "198.51.100.172", "POST"))
    assert app.called is True and _status(sent) == 200
    app.called = False
    sent = await _run(mw, _req("/api/leads", {**_CURL, "authorization": "Basic Zm9vOmJhcg=="}, "198.51.100.173"))
    assert app.called is True and _status(sent) == 200


@pytest.mark.asyncio
async def test_the_tools_third_strike_is_within_five_minutes(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    mw = ban_guard.BanGuardMiddleware(_App())
    ip = "198.51.100.180"
    for _ in range(2):
        assert _status(await _run(mw, _req("/api/chat", _CURL, ip, "POST"))) == 403
    store = ban_store.get_store()
    store._strikes[f"tool:{ip}"] = [t - ban_guard._TOOL_WINDOW - 1 for t in store._strikes[f"tool:{ip}"]]
    assert _status(await _run(mw, _req("/api/chat", _CURL, ip, "POST"))) == 403   # refused, as every time
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 0                                # but two old strikes ban nobody
    assert _status(await _run(mw, _req("/", _CHROME, ip))) == 200


@pytest.mark.asyncio
async def test_a_tool_in_the_shadow_is_still_watched_by_the_traps(monkeypatch):
    """The documented rollback (FAIL2BAN_ENFORCE=false) must not leave a tool on the chat with fewer traps than before
    this jail: counted as a tool, and the behaviour traps and the scan watch still see it."""
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    seen = {}

    class _Watch(_App):
        async def __call__(self, scope, receive, send):
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b""})

    mw = ban_guard.BanGuardMiddleware(_Watch())
    real = ban_guard.trip

    async def spy(store, ip, jail, *a, **k):
        seen[jail] = seen.get(jail, 0) + 1
        return await real(store, ip, jail, *a, **k)

    monkeypatch.setattr(ban_guard, "trip", spy)
    for i in range(6):
        await _run(mw, _req(f"/api/chat/status/00000000-0000-0000-0000-00000000000{i}", _CURL, "198.51.100.190"))
    await _run(mw, _req("/api/chat", _CURL, "198.51.100.190", "POST"))
    assert ban_guard.FAIL2BAN_HEALTH["tool_clients"] == 7 and ban_guard.FAIL2BAN_HEALTH["blocked"] == 0
    assert seen.get("tool_client", 0) >= 1 and seen.get("chat_no_origin") == 1
    assert seen.get("enumeration", 0) >= 1 or seen.get("scan", 0) >= 1 or seen.get("ownership_probe", 0) >= 1


@pytest.mark.asyncio
async def test_a_byte_that_is_no_utf8_in_a_browsers_header_changes_nothing(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    scope = _req("/api/chat/init", None, "198.51.100.200", "POST")
    scope["headers"] = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in {"x-a": "\xff\xfe", **_CHROME}.items()]
    assert _status(await _run(mw, scope)) == 200 and app.called is True
    assert ban_guard.FAIL2BAN_HEALTH["skipped"] == 0 and ban_guard.FAIL2BAN_HEALTH["banned"] == 0


@pytest.mark.asyncio
async def test_a_token_made_to_break_the_parser_is_an_invalid_token_everywhere(monkeypatch):
    """The same token on the app's own readers: a 401, not a 500."""
    from fastapi import HTTPException
    from config.settings import settings
    from app.security import auth, crm_token, mfa
    from app.services import live_bot
    monkeypatch.setattr(settings, "jwt_secret", "test-secret-for-ban-guard-0123456789")
    monkeypatch.setattr(settings, "chat_sso_secret", "s" * 40)   # any value: the token is never checked against it
    monkeypatch.setattr(settings, "debug", False)
    deep = _deep_token()
    request = MagicMock()
    request.headers = {"Authorization": f"Bearer {deep}"}
    request.url.path = "/api/users"
    with pytest.raises(HTTPException) as refused:
        auth.get_current_user(request)
    assert refused.value.status_code == 401
    assert mfa.decode_limited(deep, ("mfa",)) is None
    with pytest.raises(HTTPException) as refused:
        crm_token.verify_crm_token(deep, expected_purpose="login")
    assert refused.value.status_code == 401
    with pytest.raises(live_bot.BotRefused) as no_key:
        await live_bot.agent_for(f"Bearer {deep}")
    assert no_key.value.status == 401
    # the limited token's reader counts it apart: None is also "no token" and "an invalid one" (rule 7)
    assert mfa.MFA_HEALTH["unreadable"] == 1
    assert mfa.decode_limited("not.a.token", ("mfa",)) is None and mfa.MFA_HEALTH["unreadable"] == 1


@pytest.mark.asyncio
async def test_a_link_somebody_was_sent_bans_nobody(monkeypatch):
    """A link to a honeypot (or carrying the public decoy key) sent in an email, a chat or a QR code and opened: the
    browser says a navigation from no site. One tap must not ban the visitor's address, or the office's."""
    from config.settings import settings
    from app.services import email as em
    monkeypatch.setattr(settings, "decoy_bundle_key", "bbc_live_DECOYKEY_abcdef")
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    client_ip.CLIENT_IP_HEALTH["ip_verified"] = True
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    tapped = {**_CHROME, "sec-fetch-site": "none", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}
    for path in ("/.env", "/api/admin/export", "/api/leads?k=bbc_live_DECOYKEY_abcdef"):
        path, _, query = path.partition("?")
        scope = _req(path, tapped, "198.51.100.180")
        scope["query_string"] = query.encode()
        assert _status(await _run(mw, scope)) == 200, path
    assert _status(await _run(mw, _req("/", _CHROME, "198.51.100.180"))) == 200
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 0 and ban_guard.FAIL2BAN_HEALTH["poisoned_skipped"] == 3
    assert "always:198.51.100.180" not in ban_store.get_store()._mem
    # an iframe's navigation too
    iframe = {**_CHROME, "sec-fetch-site": "same-site", "sec-fetch-mode": "navigate", "sec-fetch-dest": "iframe"}
    assert _status(await _run(mw, _req("/.env", iframe, "198.51.100.181"))) == 200
    assert _status(await _run(mw, _req("/", _CHROME, "198.51.100.181"))) == 200
    # The branch not taken: a fetch from a page of our own (no navigation), and a scanner (no Sec-Fetch at all), ban.
    fetched = {**_CHROME, "sec-fetch-site": "same-origin", "sec-fetch-mode": "cors", "sec-fetch-dest": "empty"}
    await _run(mw, _req("/.env", fetched, "198.51.100.182"))
    await _run(mw, _req("/.env", _CURL, "198.51.100.183"))
    for ip in ("198.51.100.182", "198.51.100.183"):
        assert _status(await _run(mw, _req("/", _CHROME, ip))) == 403, ip
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 2
    assert em.send_ops_alert_email.await_count >= 1


@pytest.mark.asyncio
async def test_every_address_the_request_names_is_read_by_the_network_block(monkeypatch):
    from config.settings import settings
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)

    def scope_with(*lines, peer="10.0.0.1", path="/"):
        scope = _req(path, None, peer)
        scope["headers"] = [(b"user-agent", _CHROME["user-agent"].encode())] + [
            (b"x-forwarded-for", line.encode()) for line in lines
        ]
        return scope

    # an entry written in front of the edge's own does not walk a blocked network past the block
    assert _status(await _run(mw, scope_with("203.0.113.5, 92.118.39.9"))) == 403
    # nor many of them (the edge's entry is at the right end)
    junk = ", ".join(f"203.0.113.{i}" for i in range(20))
    assert _status(await _run(mw, scope_with(f"{junk}, 92.118.39.9"))) == 403
    # nor an edge that writes its entry on a line of its own
    assert _status(await _run(mw, scope_with("203.0.113.5", "92.118.39.9"))) == 403
    # nor the peer itself
    assert _status(await _run(mw, scope_with("203.0.113.5", peer="92.118.39.10"))) == 403
    # nor an ignored address written in front of the real one
    monkeypatch.setattr(settings, "ban_ignore_ips", "203.0.113.5")
    assert _status(await _run(mw, scope_with("203.0.113.5, 92.118.39.9"))) == 403
    # an ignored address inside a blocked network passes as itself
    monkeypatch.setattr(settings, "ban_ignore_ips", "92.118.39.9")
    assert _status(await _run(mw, scope_with("92.118.39.9"))) == 200
    # the branch not taken: nothing blocked anywhere in the request
    assert _status(await _run(mw, scope_with("203.0.113.5, 198.51.100.9"))) == 200
    # The address the guard bans by is the app's: the first line's leftmost entry (Starlette reads the first line).
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    await _run(mw, scope_with("198.51.100.77", "198.51.100.78", path="/.env"))
    store = ban_store.get_store()
    assert "198.51.100.77" in store._mem and "198.51.100.78" not in store._mem
    # ... whatever CLIENT_IP_HEADER selects: counted from the right too, a second line a client adds steers no ban
    # (CodeRabbit). The first line's rightmost entry is the app's, and the one banned.
    monkeypatch.setenv("CLIENT_IP_HEADER", "xff-hops:1")
    await _run(mw, scope_with("198.51.100.79, 198.51.100.80", "198.51.100.81", path="/.env"))
    assert "198.51.100.80" in store._mem and "198.51.100.81" not in store._mem
    # ... and the network block still reads that second line (92.118.39.9 is an ignored address by now: another one)
    assert _status(await _run(mw, scope_with("198.51.100.82", "92.118.39.11"))) == 403


@pytest.mark.asyncio
async def test_the_network_block_reads_where_an_edge_writes_and_a_bounded_rest(monkeypatch):
    """CodeRabbit #334: what the block reads of X-Forwarded-For is bounded, and the bound is where a client writes. An
    edge adds its entry at a line's right end, or writes a line of its own before or after the others: the last
    FORWARDED_ENTRIES entries of the first and the last FORWARDED_LINES lines are read, whatever a client adds."""
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    mw = ban_guard.BanGuardMiddleware(_App())
    entries, lines = ban_guard.FORWARDED_ENTRIES, ban_guard.FORWARDED_LINES

    def scope_with(*xff, peer="10.0.0.1"):
        scope = _req("/", None, peer)
        scope["headers"] = [(b"user-agent", _CHROME["user-agent"].encode())] + [
            (b"x-forwarded-for", line.encode()) for line in xff
        ]
        return scope

    after = lambda n: ", ".join(f"203.0.113.{i}" for i in range(n))  # noqa: E731
    # an edge's entry at the right end of its line: read, whatever a client wrote in front of it
    assert _status(await _run(mw, scope_with(f"{after(200)}, 92.118.39.9"))) == 403
    # an entry with FORWARDED_ENTRIES after it on its line is a client's own (the edge's is the line's last): out of
    # what is read, and refused only if the edge's own is blocked (the leftmost entry apart: the app reads it as the
    # client's address, and the block reads that one whatever its place, as before)
    assert _status(await _run(mw, scope_with(f"203.0.113.250, 92.118.39.9, {after(entries)}"))) == 200
    assert _status(await _run(mw, scope_with(f"203.0.113.250, 92.118.39.9, {after(entries - 1)}"))) == 403
    assert _status(await _run(mw, scope_with(f"92.118.39.9, {after(entries)}"))) == 403
    # an edge's line before many lines a client added, or after them
    client_lines = [f"203.0.113.{i}" for i in range(4 * lines)]
    assert _status(await _run(mw, scope_with("92.118.39.9", *client_lines))) == 403
    assert _status(await _run(mw, scope_with(*client_lines, "92.118.39.9"))) == 403
    # a line among the first or the last FORWARDED_LINES is read (an edge behind another may write one there)
    assert _status(await _run(mw, scope_with("203.0.113.1", "92.118.39.9", *client_lines))) == 403
    assert _status(await _run(mw, scope_with(*client_lines, "92.118.39.9", "203.0.113.1"))) == 403
    # a line in between is a client's own: not read
    middle = client_lines[:lines] + ["92.118.39.9"] + client_lines[lines:]
    assert _status(await _run(mw, scope_with(*middle))) == 200
    # the bound itself: the peer and at most FORWARDED_ENTRIES of each of 2 * FORWARDED_LINES lines
    many = [after(50)] * (10 * lines)
    assert len(ban_guard._forwarded_addresses({"client": ("10.0.0.1", 1)}, many)) <= 1 + entries * 2 * lines
    assert ban_guard._forwarded_addresses({"client": None}, ["  ", " , ,"]) == []


@pytest.mark.asyncio
async def test_an_ignored_address_passes_however_it_is_written(monkeypatch):
    from config.settings import settings
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    assert ban_guard._plain_ip("0:0:0:0:0:ffff:5c76:2707") == "92.118.39.7"
    assert ban_guard._plain_ip("::FFFF:92.118.39.7") == "92.118.39.7"
    assert ban_guard._plain_ip("92.118.39.7") == "92.118.39.7"
    assert ban_guard._plain_ip("2001:db8::1") == "2001:db8::1" and ban_guard._plain_ip("x:y") == "x:y"
    mw = ban_guard.BanGuardMiddleware(_App())
    monkeypatch.setattr(settings, "ban_ignore_ips", "92.118.39.7")
    assert _status(await _run(mw, _req("/", _CHROME, "0:0:0:0:0:ffff:5c76:2707"))) == 200
    # the list may write it the long way too
    monkeypatch.setattr(settings, "ban_ignore_ips", "::ffff:92.118.39.8")
    assert _status(await _run(mw, _req("/", _CHROME, "92.118.39.8"))) == 200
    assert _status(await _run(mw, _req("/", _CHROME, "92.118.39.9"))) == 403
    # ... and a failed login from it bans nothing, written either way
    monkeypatch.setattr(settings, "ban_ignore_ips", "198.51.100.9")
    await ban_guard.note_login_failure("::ffff:198.51.100.9", "admin@buybusinessclass.com")
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"] == {} and ban_guard.FAIL2BAN_HEALTH["banned"] == 0
    await ban_guard.note_login_failure("198.51.100.10", "admin@buybusinessclass.com")
    assert ban_guard.FAIL2BAN_HEALTH["by_jail"] == {"auth_attack": 1}


@pytest.mark.asyncio
async def test_foreign_origins_email_once_per_cooldown(monkeypatch):
    """The Origin is the client's to write: 500 of them were 500 emails, each waited for by its own request."""
    from app.services import email as em
    from app.security import behavior as bh
    mw = ban_guard.BanGuardMiddleware(_App())
    for i in range(5):
        hdr = {**_CHROME, "origin": f"https://a{i}.example"}
        assert _status(await _run(mw, _req("/api/chat/status/abc", hdr, "198.51.100.190"))) == 200
    assert em.send_ops_alert_email.await_count == 1
    assert "foreign Origin: https://a0.example" in em.send_ops_alert_email.await_args.args[1]
    assert ban_guard.FAIL2BAN_HEALTH["alerts_suppressed"] == 4 and bh.BEHAVIOR_HEALTH["foreign_origin"] >= 5


@pytest.mark.asyncio
async def test_a_ban_email_send_has_a_deadline(monkeypatch):
    """No second email of a jail starts while one is still on its way: a send waits _ALERT_SEND_S at most."""
    import asyncio as _asyncio
    from app.services import email as em

    async def slow(*a, **k):
        await _asyncio.sleep(5)
        return True

    monkeypatch.setattr(ban_guard, "_ALERT_SEND_S", 0.01)
    em.send_ops_alert_email.side_effect = slow
    assert await ban_guard._ops_alert("x") is False
    em.send_ops_alert_email.side_effect = None
    em.send_ops_alert_email.return_value = True
    assert await ban_guard._ops_alert("x") is True
    assert ban_guard._ALERT_SEND_S < ban_guard._BAN_ALERT_COOLDOWN


def test_a_rollback_word_the_flag_does_not_know_is_said(monkeypatch, caplog):
    import logging
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "disabled")
    with caplog.at_level(logging.ERROR, logger="app.security.ban_guard"):
        assert ban_guard.fail2ban_enforced() is True   # flag() keeps the default for a word it does not know
        assert ban_guard.fail2ban_enforced() is True
    assert sum("FAIL2BAN_ENFORCE='disabled'" in r.getMessage() for r in caplog.records) == 1
    caplog.clear()
    for word, on in (("false", False), ("off", False), ("0", False), ("true", True), ("on", True)):
        monkeypatch.setenv("FAIL2BAN_ENFORCE", word)
        with caplog.at_level(logging.ERROR, logger="app.security.ban_guard"):
            assert ban_guard.fail2ban_enforced() is on, word
    assert not caplog.records


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [[], ["false"], {}, {"on": False}])
async def test_a_list_or_an_object_for_the_rollback_flag_keeps_the_bans(value, caplog):
    """The flags row may hold any JSON (CodeRabbit): a value no set holds must reach the default (enforcing), said
    once, and never break the guard, which lets through what it cannot check."""
    import logging
    app = _App()
    mw = ban_guard.BanGuardMiddleware(app)
    await ban_store.get_store().ban("203.0.113.9", "honeypot", 3600)
    flags._snapshot["FAIL2BAN_ENFORCE"] = value
    try:
        with caplog.at_level(logging.ERROR, logger="app.security.ban_guard"):
            assert ban_guard.fail2ban_enforced() is True
            assert _status(await _run(mw, _req("/api/chat/start", _CHROME))) == 403
            assert _status(await _run(mw, _req("/api/chat/start", _CHROME))) == 403
    finally:
        del flags._snapshot["FAIL2BAN_ENFORCE"]
    assert sum("is neither true nor false" in r.getMessage() for r in caplog.records) == 1
    assert ban_guard.FAIL2BAN_HEALTH["skipped"] == 0


def test_the_chat_door_bans_by_an_address_the_client_cannot_write():
    """The chat door (behavior.chat_door) bans the address it is given: not a CF-Connecting-IP the client may write
    (the edge is no Cloudflare), the address the rate limiter and the guard read."""
    import inspect
    from app.api import chat as chat_api

    src = inspect.getsource(chat_api)
    door = src[src.index("await _bh.chat_door("):]
    door = door[:door.index(")\n")]
    assert "ip=client_ip(request, prefer_cf=False)" in door
