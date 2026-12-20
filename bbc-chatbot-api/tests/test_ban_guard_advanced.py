"""fail2ban, the jails the attack of 19 Dec 2026 showed were missing (FAIL2BAN_ADVANCED; app/security/ban_guard.py,
ban_store.py).

92.118.39.37 sent ~119,000 requests in two hours. Nine in ten wore a made-up browser name, ~18,500 answers were 401
and ~9,200 were 405 (only a 404 counted as a scan), everything hung on one address, a Redis outage would have lifted
every ban, and nobody knew for two hours. Here: the probe jail, the fake browser, the network ban, the repeat
offender, the attack alarm, and the store that goes on answering when Redis does not.
"""

import asyncio
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import jwt as _jwt
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.security import ban_guard, ban_store, client_ip
from config.settings import settings

HEALTH = ban_guard.FAIL2BAN_HEALTH
IP = "203.0.113.9"
BROWSER = {"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/159.0", "accept-language": "en-US,en;q=0.9"}
FAKE = {"user-agent": "Mozilla/5.0 (BBC recon)"}
HOUR, DAY, WEEK, MONTH = 3600, 24 * 3600, 7 * 24 * 3600, 30 * 24 * 3600


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    flags._reset_for_tests()
    ban_guard._reset_for_tests()
    ban_store._reset_for_tests()
    client_ip._reset_for_tests()
    monkeypatch.setattr(ban_guard, "record_ban_row", AsyncMock())
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    yield
    ban_guard._reset_for_tests()
    ban_store._reset_for_tests()
    flags._reset_for_tests()


@pytest.fixture
def emails(monkeypatch):
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr("app.services.email.send_ops_alert_email", sent)
    return sent


@pytest.fixture(autouse=True)
def _no_real_email(monkeypatch):
    monkeypatch.setattr("app.services.email.send_ops_alert_email", AsyncMock(return_value=True))


def store_health(redis_failures=0, memory_answers=0, lifted_meanwhile=0, evicted_live=0) -> dict:
    """What /health says of the store, the counts not named being 0."""
    return {"redis_failures": redis_failures, "memory_answers": memory_answers,
            "lifted_meanwhile": lifted_meanwhile, "evicted_live": evicted_live}


def on(monkeypatch, mode="on"):
    monkeypatch.setenv("FAIL2BAN_ADVANCED", mode)
    flags._reset_for_tests()


class Answers:
    """The app behind the guard: every request gets `status`."""

    def __init__(self, status=200):
        self.status, self.calls = status, 0

    async def __call__(self, scope, receive, send):
        self.calls += 1
        await send({"type": "http.response.start", "status": self.status, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


def scope(path, headers=None, ip=IP, method="GET"):
    return {"type": "http", "path": path, "method": method, "client": (ip, 1),
            "headers": [(k.encode(), v.encode()) for k, v in (BROWSER if headers is None else headers).items()]}


async def ask(mw, path, **kw) -> int:
    sent = []

    async def send(m):
        sent.append(m)

    async def receive():
        return {"type": "http.request", "body": b""}

    await mw(scope(path, **kw), receive, send)
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


def guard(status=200):
    app = Answers(status)
    return ban_guard.BanGuardMiddleware(app), app


async def left(ip=IP) -> float:
    """Seconds left of the address's ban in the memory store (0: not banned)."""
    return max(0.0, ban_store.get_store()._mem.get(ip, 0) - time.time())


def token(secret=None, expired=False, **claims) -> str:
    now = datetime.now(timezone.utc)
    exp = now - timedelta(hours=9) if expired else now + timedelta(hours=1)
    return _jwt.encode({"sub": "u1", "role": "sales", "exp": exp, **claims}, secret or settings.jwt_secret, "HS256")


@pytest.fixture
def secret(monkeypatch):
    # Built at run time: a made-up value written out here reads as a key to the secret scanner.
    monkeypatch.setattr(settings, "jwt_secret", "-".join(["made", "up", "for", "these", "tests"] * 2))


# ── the switch ────────────────────────────────────────────────────


@pytest.mark.parametrize("value,mode", [(None, "shadow"), ("on", "on"), ("ON ", "on"), ("off", "off"),
                                         ("shadow", "shadow"), ("enabled", "shadow"), ("", "shadow")])
def test_the_switch_reads_three_words_and_a_typo_is_the_shadow(monkeypatch, value, mode):
    if value is not None:
        monkeypatch.setenv("FAIL2BAN_ADVANCED", value)
    flags._reset_for_tests()
    assert ban_guard.advanced() == mode and HEALTH["advanced"] == mode


def test_on_enforces_only_while_fail2ban_itself_enforces(monkeypatch):
    on(monkeypatch)
    assert ban_guard.advanced_enforced() is True
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    flags._reset_for_tests()
    assert ban_guard.advanced_enforced() is False


# ── probe: many different paths answered 401, 404 or 405 ──────────


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 405])
async def test_the_fifteenth_different_path_is_a_probe_and_the_next_request_is_refused(monkeypatch, status):
    on(monkeypatch)
    mw, app = guard(status)
    for i in range(14):
        assert await ask(mw, f"/api/leads/word{i}") == status
    assert "probe" not in HEALTH["by_jail"] and await left() == 0
    assert await ask(mw, "/api/leads/word14") == status, "the request that trips it gets its own answer"
    assert HEALTH["by_jail"]["probe"] == 1 and 0 < await left() <= HOUR
    assert await ask(mw, "/api/chat/init") == 403 and app.calls == 15


@pytest.mark.asyncio
async def test_in_the_shadow_a_probe_is_counted_and_nobody_is_banned():
    mw, app = guard(401)
    for i in range(20):
        await ask(mw, f"/api/leads/word{i}")
    assert HEALTH["by_jail"]["probe"] == 6 and HEALTH["would_ban"] == 6, "the 15th and each one after it"
    assert await left() == 0 and HEALTH["banned"] == 0
    assert await ask(mw, "/api/chat/init") == 401 and app.calls == 21


@pytest.mark.asyncio
async def test_off_counts_nothing(monkeypatch):
    on(monkeypatch, "off")
    mw, _ = guard(401)
    for i in range(20):
        await ask(mw, f"/api/leads/word{i}", headers=FAKE)
    assert "probe" not in HEALTH["by_jail"] and HEALTH["would_ban"] == 0 and HEALTH["fake_browsers"] == 0


@pytest.mark.asyncio
async def test_one_path_asked_again_and_again_is_no_probe(monkeypatch):
    on(monkeypatch)
    mw, _ = guard(401)
    for _ in range(60):
        await ask(mw, "/api/agent/heartbeat")
    assert "probe" not in HEALTH["by_jail"] and await left() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 403, 422, 500])
async def test_other_answers_are_no_probe(monkeypatch, status):
    on(monkeypatch)
    mw, _ = guard(status)
    for i in range(30):
        await ask(mw, f"/api/leads/word{i}")
    assert "probe" not in HEALTH["by_jail"]


@pytest.mark.asyncio
async def test_paths_outside_the_api_are_not_counted(monkeypatch):
    on(monkeypatch)
    mw, _ = guard(401)
    for i in range(30):
        await ask(mw, f"/assets/file{i}.js")
    assert "probe" not in HEALTH["by_jail"]


@pytest.mark.asyncio
async def test_the_panel_after_a_night_is_no_probe(monkeypatch, secret):
    """A session of ours that ran out: the panel asks its usual routes and each answers 401."""
    on(monkeypatch)
    mw, _ = guard(401)
    headers = {**BROWSER, "authorization": f"Bearer {token(expired=True)}"}
    for i in range(30):
        await ask(mw, f"/api/panel/route{i}", headers=headers)
    assert "probe" not in HEALTH["by_jail"] and await left() == 0


@pytest.mark.asyncio
async def test_a_token_that_is_not_ours_is_still_a_probe(monkeypatch, secret):
    on(monkeypatch)
    mw, _ = guard(401)
    headers = {**BROWSER, "authorization": f"Bearer {token(secret='-'.join(['not', 'ours'] * 5))}"}
    for i in range(15):
        await ask(mw, f"/api/panel/route{i}", headers=headers)
    assert HEALTH["by_jail"]["probe"] == 1 and await left() > 0


@pytest.mark.asyncio
async def test_staff_with_a_session_is_never_a_probe(monkeypatch, secret):
    on(monkeypatch)
    mw, _ = guard(404)
    headers = {**BROWSER, "authorization": f"Bearer {token()}"}
    for i in range(30):
        await ask(mw, f"/api/panel/route{i}", headers=headers)
    assert HEALTH["by_jail"] == {} and await left() == 0


@pytest.mark.asyncio
async def test_a_session_of_ours_that_ran_out_is_still_no_session(monkeypatch, secret):
    """Reading "ours, whenever it ran out" is the probe jail's alone: for every other jail it is nobody's session."""
    on(monkeypatch)
    mw, _ = guard(404)
    headers = {**BROWSER, "authorization": f"Bearer {token(expired=True)}"}
    assert ban_guard._has_valid_jwt(headers) is False
    assert ban_guard._jwt_payload(headers, expired_ok=True)["sub"] == "u1"
    for i in range(5):
        await ask(mw, f"/api/nope{i}", headers=headers)
    assert HEALTH["by_jail"]["scan"] == 1 and await left() > 0, "five 404s are a scan, expired session or not"


@pytest.mark.asyncio
async def test_on_with_fail2ban_in_its_shadow_only_counts(monkeypatch):
    on(monkeypatch)
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    flags._reset_for_tests()
    mw, _ = guard(401)
    for i in range(15):
        await ask(mw, f"/api/leads/word{i}")
    assert HEALTH["by_jail"]["probe"] == 1 and HEALTH["would_ban"] == 1 and await left() == 0


@pytest.mark.asyncio
async def test_a_tools_probe_is_a_day(monkeypatch):
    on(monkeypatch)
    mw, _ = guard(401)
    for i in range(15):
        await ask(mw, f"/api/leads/word{i}", headers={"user-agent": "curl/7.88.1"})
    assert HOUR < await left() <= DAY


@pytest.mark.asyncio
async def test_past_the_limit_the_paths_are_no_longer_kept(monkeypatch):
    """A dictionary of 80,000 paths must not sit in the store: after the trip the address is tripped by memory."""
    mw, _ = guard(401)
    store = ban_store.get_store()
    for i in range(15):
        await ask(mw, f"/api/leads/word{i}")
    kept = len(store._distinct[f"probe:{IP}"])
    for i in range(15, 60):
        await ask(mw, f"/api/leads/word{i}")
    assert len(store._distinct[f"probe:{IP}"]) == kept == 15
    assert HEALTH["by_jail"]["probe"] == 46, "each one after it is still counted"


@pytest.mark.asyncio
async def test_a_long_path_is_kept_short(monkeypatch):
    mw, _ = guard(401)
    await ask(mw, "/api/" + "a" * 5000)
    assert max(len(m) for m in ban_store.get_store()._distinct[f"probe:{IP}"]) == 200


@pytest.mark.asyncio
async def test_two_addresses_are_counted_apart(monkeypatch):
    on(monkeypatch)
    mw, _ = guard(401)
    for i in range(14):
        await ask(mw, f"/api/leads/word{i}")
        await ask(mw, f"/api/leads/other{i}", ip="203.0.113.10")
    assert "probe" not in HEALTH["by_jail"]


# ── a browser's name on something that is no browser ──────────────


@pytest.mark.parametrize("headers,fake", [
    (FAKE, True),
    ({"user-agent": "Mozilla/5.0"}, True),
    ({"user-agent": "mozilla/5.0 (X11; Linux x86_64)", "accept-language": "  "}, True),
    (BROWSER, False),
    ({"user-agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"}, False),
    ({"user-agent": "Mozilla/5.0 (compatible; UptimeRobot/2.0)"}, False),
    ({"user-agent": "curl/7.88.1"}, False),
    ({"user-agent": "Python-urllib/3.11"}, False),
    ({}, False),
])
def test_what_a_fake_browser_is(headers, fake):
    assert ban_guard._fake_browser(headers) is fake


@pytest.mark.asyncio
async def test_in_the_shadow_a_fake_browser_is_counted_and_answered():
    mw, app = guard()
    assert await ask(mw, "/api/chat/init", headers=FAKE) == 200
    assert HEALTH["fake_browsers"] == 1 and HEALTH["tool_clients"] == 0 and app.calls == 1


@pytest.mark.asyncio
async def test_on_a_fake_browser_is_refused_on_the_tool_routes_like_curl(monkeypatch):
    on(monkeypatch)
    mw, app = guard()
    assert await ask(mw, "/api/chat/init", headers=FAKE) == 403
    assert app.calls == 0 and HEALTH["tool_clients"] == 1 and HEALTH["fake_browsers"] == 1
    assert await ask(mw, "/api/chat/init", headers=FAKE) == 403
    assert await ask(mw, "/api/auth/login", headers=FAKE) == 403
    assert HEALTH["by_jail"]["tool_client"] == 1 and await left() > HOUR, "the third within 5 minutes bans a day"


@pytest.mark.asyncio
async def test_on_a_real_browser_goes_through(monkeypatch):
    on(monkeypatch)
    mw, app = guard()
    for _ in range(5):
        assert await ask(mw, "/api/chat/init") == 200
    assert HEALTH["fake_browsers"] == 0 and app.calls == 5 and await left() == 0


@pytest.mark.asyncio
async def test_on_a_fake_browser_off_the_tool_routes_is_answered(monkeypatch):
    on(monkeypatch)
    mw, app = guard()
    assert await ask(mw, "/api/channels/whatsapp/inbound", headers=FAKE) == 200
    assert app.calls == 1 and HEALTH["fake_browsers"] == 1 and HEALTH["tool_clients"] == 0


@pytest.mark.asyncio
async def test_staff_with_a_session_is_never_a_fake_browser(monkeypatch, secret):
    on(monkeypatch)
    mw, app = guard()
    assert await ask(mw, "/api/auth/me", headers={**FAKE, "authorization": f"Bearer {token()}"}) == 200
    assert HEALTH["fake_browsers"] == 0 and app.calls == 1


# ── three banned addresses of one network ─────────────────────────


async def _ban(mw, ip):
    await ask(mw, "/.env", ip=ip)          # a honeypot: banned a day
    assert await left(ip) > 0


@pytest.mark.parametrize("ip,net", [
    ("198.51.100.37", "198.51.100.0/24"),
    ("::ffff:198.51.100.37", "198.51.100.0/24"),
    ("2001:db8:12:34ff::1", "2001:db8:12:3400::/56"),
    ("10.0.3.4", ""), ("192.168.1.1", ""), ("100.64.0.9", ""), ("127.0.0.1", ""), ("fd00::1", ""),
    ("unknown", ""), ("", ""),
])
def test_the_network_of_an_address(ip, net):
    assert ban_guard._network_of(ip) == net


@pytest.mark.asyncio
async def test_the_third_banned_address_bans_its_network_for_a_day(monkeypatch, emails):
    on(monkeypatch)
    mw, app = guard()
    await _ban(mw, "198.51.100.1")
    await _ban(mw, "198.51.100.2")
    assert HEALTH["network_banned"] == 0
    assert await ask(mw, "/api/chat/init", ip="198.51.100.77") == 200, "two are not a network"
    await _ban(mw, "198.51.100.3")
    assert HEALTH["network_banned"] == 1 and HEALTH["by_jail"]["network"] == 1
    assert DAY - 60 < await left("net:198.51.100.0/24") <= DAY
    assert await ask(mw, "/api/chat/init", ip="198.51.100.200") == 403, "an address of it never seen before"
    assert await ask(mw, "/api/chat/init", ip="198.51.101.200") == 200, "the network next to it"
    ban_guard.record_ban_row.assert_any_await("net:198.51.100.0/24", "network", DAY)
    assert any("jail=network net=198.51.100.0/24" in c.args[1] for c in emails.await_args_list)


@pytest.mark.asyncio
async def test_the_same_address_banned_three_times_is_one_address(monkeypatch):
    on(monkeypatch)
    mw, _ = guard()
    store = ban_store.get_store()
    for _ in range(3):
        await _ban(mw, "198.51.100.1")
        await store.unban("198.51.100.1")
    assert HEALTH["network_banned"] == 0


@pytest.mark.asyncio
async def test_in_the_shadow_the_network_is_counted_and_answered(emails):
    mw, _ = guard()
    for n in (1, 2, 3):
        await _ban(mw, f"198.51.100.{n}")
    assert HEALTH["network_would_ban"] == 1 and HEALTH["network_banned"] == 0
    assert await left("net:198.51.100.0/24") == 0
    assert await ask(mw, "/api/chat/init", ip="198.51.100.200") == 200


@pytest.mark.asyncio
async def test_off_the_network_is_not_even_counted(monkeypatch):
    on(monkeypatch, "off")
    mw, _ = guard()
    for n in (1, 2, 3):
        await _ban(mw, f"198.51.100.{n}")
    assert HEALTH["network_would_ban"] == 0 and HEALTH["network_banned"] == 0
    assert not any(k.startswith("netbans:") for k in ban_store.get_store()._distinct)


@pytest.mark.asyncio
async def test_staff_inside_a_banned_network_still_works(monkeypatch, secret):
    on(monkeypatch)
    mw, _ = guard()
    for n in (1, 2, 3):
        await _ban(mw, f"198.51.100.{n}")
    headers = {**BROWSER, "authorization": f"Bearer {token()}"}
    assert await ask(mw, "/api/conversations", ip="198.51.100.50", headers=headers) == 200


@pytest.mark.asyncio
async def test_an_address_of_ban_ignore_ips_inside_a_banned_network_still_works(monkeypatch):
    on(monkeypatch)
    monkeypatch.setattr(settings, "ban_ignore_ips", "198.51.100.50", raising=False)
    mw, _ = guard()
    for n in (1, 2, 3):
        await _ban(mw, f"198.51.100.{n}")
    assert await ask(mw, "/api/chat/init", ip="198.51.100.50") == 200


@pytest.mark.asyncio
async def test_a_private_network_is_never_banned(monkeypatch):
    on(monkeypatch)
    mw, _ = guard()
    for n in (1, 2, 3, 4):
        await _ban(mw, f"10.0.0.{n}")
    assert HEALTH["network_banned"] == 0 and await ask(mw, "/api/chat/init", ip="10.0.0.9") == 200


@pytest.mark.asyncio
async def test_a_store_that_fails_on_the_network_leaves_the_address_banned(monkeypatch):
    on(monkeypatch)
    mw, _ = guard()
    await _ban(mw, "198.51.100.1")
    await _ban(mw, "198.51.100.2")
    monkeypatch.setattr(ban_store.get_store(), "distinct", AsyncMock(side_effect=RuntimeError("down")))
    await _ban(mw, "198.51.100.3")
    assert HEALTH["network_banned"] == 0 and HEALTH["banned"] == 3
    assert HEALTH["skipped"] == 0, "the failure stayed in the network's own step: the guard skipped no request"


@pytest.mark.asyncio
async def test_identities_that_are_no_address_are_left_alone(monkeypatch):
    on(monkeypatch)
    store = ban_store.get_store()
    spy = AsyncMock(return_value=9)
    monkeypatch.setattr(store, "distinct", spy)
    await ban_guard._note_network(store, "always:198.51.100.1")
    await ban_guard._note_network(store, "net:198.51.100.0/24")
    spy.assert_not_awaited()
    assert HEALTH["network_banned"] == 0


# ── the repeat offender ───────────────────────────────────────────


@pytest.mark.parametrize("n,plain,escalated", [
    (1, HOUR, HOUR), (2, 2 * HOUR, 2 * HOUR), (3, 4 * HOUR, WEEK), (4, 8 * HOUR, WEEK), (5, 16 * HOUR, MONTH),
    (9, WEEK, MONTH),
])
def test_how_long_the_nth_ban_lasts(n, plain, escalated):
    assert ban_store.ban_length(HOUR, n, False) == plain
    assert ban_store.ban_length(HOUR, n, True) == escalated


def test_a_week_long_ban_is_not_shortened_by_the_third():
    assert ban_store.ban_length(WEEK, 3, True) == WEEK and ban_store.ban_length(DAY, 3, True) == WEEK


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [("on", WEEK), ("shadow", 4 * HOUR)])
async def test_the_third_ban_of_an_address_is_a_week_only_when_on(monkeypatch, mode, expected):
    on(monkeypatch, mode)
    store = ban_store.get_store()
    for _ in range(3):
        store._mem.pop(IP, None)
        await ban_guard.trip(store, IP, "scan", HOUR, alert=False, staff=False)
    assert expected - 60 < await left() <= expected


# ── the store when Redis does not answer ──────────────────────────


class DeadRedis:
    """Every call fails, as during an outage."""

    def __getattr__(self, name):
        async def fail(*a, **kw):
            raise ConnectionError("redis is down")
        return fail


class LiveRedis:
    """Enough of Redis for a ban; `down` makes every call fail."""

    def __init__(self):
        self.keys, self.values, self.down = {}, {}, False

    def _check(self):
        if self.down:
            raise ConnectionError("redis is down")

    async def set(self, key, value, nx=False, ex=None):
        self._check()
        if nx and key in self.keys:
            return None
        self.keys[key] = ex
        self.values[key] = value
        return True

    async def get(self, key):
        self._check()
        return self.values.get(key) if key in self.keys else None

    async def eval(self, script, numkeys, key, arg):
        """The store's two scripts, each as Redis would run it: in one step."""
        self._check()
        self.evals = getattr(self, "evals", 0) + 1
        assert numkeys == 1
        if script == ban_store._STRIKE:
            self.keys[key] = (self.keys.get(key) or 0) + 1
            ends = getattr(self, "ends", None)
            if ends is not None and key not in ends:
                ends[key] = arg
            return self.keys[key]
        if script == ban_store._COUNT_BAN:
            n = await self.incr(key)
            self.count_ends = {**getattr(self, "count_ends", {}), key: arg}
            return n
        assert script == ban_store._DROP_OWN_CLAIM
        if key in self.keys and self.values.get(key) == arg:
            del self.keys[key]
            return 1
        return 0

    async def exists(self, key):
        self._check()
        return int(key in self.keys)

    async def ttl(self, key):
        self._check()
        return self.keys.get(key) or -2

    async def incr(self, key):
        self._check()
        self.keys[key] = (self.keys.get(key) or 0) + 1
        return self.keys[key]

    async def expire(self, key, seconds):
        self._check()
        if key.startswith("ban:"):
            self.keys[key] = seconds
        return True

    async def delete(self, key):
        self._check()
        self.keys.pop(key, None)


@pytest.mark.asyncio
async def test_with_redis_down_a_ban_is_claimed_here_once():
    store = ban_store.BanStore(DeadRedis())
    assert await store.ban(IP, "scan", HOUR) == (HOUR, True)
    again = await store.ban(IP, "scan", HOUR)
    assert again[1] is False and 0 < again[0] <= HOUR
    assert await store.is_banned(IP) is True and await store.is_banned("203.0.113.10") is False
    # (the first ban and the two reads; the second ban finds the claim made here and does not ask Redis)
    assert ban_store.STORE_HEALTH["redis_failures"] == 3 == ban_store.STORE_HEALTH["memory_answers"]


@pytest.mark.asyncio
async def test_with_redis_down_the_jails_go_on_counting():
    store = ban_store.BanStore(DeadRedis())
    assert [await store.strike("scan:x", 300) for _ in range(3)] == [1, 2, 3]
    assert [await store.distinct("probe:x", m, 600) for m in ("a", "b", "a", "c")] == [1, 2, 2, 3]


@pytest.mark.asyncio
async def test_a_ban_redis_holds_is_still_refused_when_redis_goes_down():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    assert await store.ban(IP, "scan", HOUR) == (HOUR, True)
    assert ban_store.STORE_HEALTH["memory_answers"] == 0
    redis.down = True
    assert await store.is_banned(IP) is True
    assert ban_store.STORE_HEALTH == store_health(1, 1, 0)


@pytest.mark.asyncio
async def test_while_redis_answers_it_is_the_one_believed():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    redis.keys.pop(f"ban:{IP}")              # lifted in Redis (an unban from the panel)
    assert await store.is_banned(IP) is False and ban_store.STORE_HEALTH["memory_answers"] == 0


@pytest.mark.asyncio
async def test_a_ban_another_request_holds_in_redis_is_remembered_here_too():
    redis = LiveRedis()
    redis.keys[f"ban:{IP}"] = 900
    store = ban_store.BanStore(redis)
    assert await store.ban(IP, "scan", HOUR) == (900, False)
    redis.down = True
    assert await store.is_banned(IP) is True


@pytest.mark.asyncio
async def test_an_unban_clears_this_process_too():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    assert await store.unban(IP) is True
    redis.down = True
    assert await store.is_banned(IP) is False


@pytest.mark.asyncio
async def test_an_unban_redis_did_not_take_keeps_the_ban_here():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    redis.down = True
    assert await store.unban(IP) is False and await store.is_banned(IP) is True


@pytest.mark.asyncio
async def test_what_this_process_keeps_is_bounded(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    store = ban_store.BanStore(None)
    for i in range(100):
        await store.ban(f"203.0.{i // 250}.{i % 250}", "scan", HOUR + i)
        await store.strike(f"scan:{i}", 300)
        await store.distinct(f"probe:{i}", "a", 600)
    assert len(store._mem) <= 20 and len(store._strikes) <= 20 and len(store._distinct) <= 20
    assert len(store._counts) <= 20
    assert await store.is_banned("203.0.0.99") is True, "the newest stay"
    assert await store.is_banned("203.0.0.0") is False


@pytest.mark.asyncio
async def test_the_guard_refuses_a_banned_address_through_a_redis_outage(monkeypatch):
    redis = LiveRedis()
    monkeypatch.setattr(ban_store, "_store", ban_store.BanStore(redis))
    mw, app = guard()
    await ask(mw, "/.env")
    assert await ask(mw, "/api/chat/init") == 403
    redis.down = True
    assert await ask(mw, "/api/chat/init") == 403 and app.calls == 1
    assert await ask(mw, "/api/chat/init", ip="203.0.113.10") == 200, "and nobody else"


@pytest.mark.asyncio
async def test_the_guard_bans_a_scan_through_a_redis_outage(monkeypatch):
    monkeypatch.setattr(ban_store, "_store", ban_store.BanStore(DeadRedis()))
    mw, _ = guard(404)
    for i in range(5):
        await ask(mw, f"/api/nope{i}")
    assert await ask(mw, "/api/chat/init") == 403 and HEALTH["ban_errors"] == 0


# ── what the review of #338 found (20 Dec 2026) ───────────────────


@pytest.mark.asyncio
async def test_a_banned_network_is_not_refused_while_fail2ban_is_in_its_shadow(monkeypatch):
    """ADVANCED on, FAIL2BAN_ENFORCE off, the behaviour traps enforcing: the network's ban must not be refused
    through the traps' switch."""
    on(monkeypatch)
    mw, app = guard()
    for n in (1, 2, 3):
        await _ban(mw, f"198.51.100.{n}")
    assert await ask(mw, "/api/chat/init", ip="198.51.100.200") == 403
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    monkeypatch.setenv("BEHAVIOR_TRAPS_ENFORCE", "true")
    flags._reset_for_tests()
    assert await ask(mw, "/api/chat/init", ip="198.51.100.200") == 200
    assert await ask(mw, "/api/chat/init", ip="198.51.100.1") == 403, "its own ban is still the traps' to refuse"


@pytest.mark.asyncio
async def test_the_probe_latch_is_set_once_and_not_renewed():
    mw, _ = guard(401)
    for i in range(15):
        await ask(mw, f"/api/leads/word{i}")
    until = ban_guard._PROBE_TRIPPED[IP]
    for _ in range(5):
        await ask(mw, "/api/leads/word0")
    assert ban_guard._PROBE_TRIPPED[IP] == until


@pytest.mark.asyncio
async def test_after_the_latch_runs_out_a_quiet_address_is_no_probe_again(monkeypatch):
    on(monkeypatch)
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")       # watch the counting, not the ban
    flags._reset_for_tests()
    mw, _ = guard(401)
    for i in range(15):
        await ask(mw, f"/api/leads/word{i}")
    assert HEALTH["by_jail"]["probe"] == 1
    ban_guard._PROBE_TRIPPED[IP] = time.monotonic() - 1                       # the ten minutes passed …
    ban_store.get_store()._distinct.pop(f"probe:{IP}")                        # … and so did the paths' window
    await ask(mw, "/api/leads/word0")
    assert HEALTH["by_jail"]["probe"] == 1, "one 401 is not fifteen paths"


@pytest.mark.asyncio
async def test_a_ban_made_before_a_restart_is_learned_when_read_and_holds_through_an_outage():
    redis = LiveRedis()
    redis.keys[f"ban:{IP}"] = 900
    store = ban_store.BanStore(redis)                    # a new process: nothing in its memory
    assert await store.is_banned(IP) is True
    redis.down = True
    assert await store.is_banned(IP) is True
    assert 0 < store._mem[IP] - time.time() <= 900


@pytest.mark.asyncio
async def test_a_ban_claimed_here_during_an_outage_outlives_redis_coming_back():
    redis = LiveRedis()
    redis.down = True
    store = ban_store.BanStore(redis)
    assert await store.ban(IP, "scan", HOUR) == (HOUR, True)
    redis.down = False                                   # Redis is back and never heard of this ban
    assert await store.is_banned(IP) is True
    store._mem[IP] = time.time() - 1                     # its hour ran out
    assert await store.is_banned(IP) is False and IP not in store._local


@pytest.mark.asyncio
async def test_an_unban_forgets_that_the_ban_was_claimed_here():
    redis = LiveRedis()
    redis.down = True
    store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    redis.down = False
    assert await store.unban(IP) is True and IP not in store._local
    await store.ban(IP, "scan", HOUR)                    # banned again, this time in Redis
    redis.keys.pop(f"ban:{IP}")                          # … and lifted there
    assert await store.is_banned(IP) is False, "Redis is believed again for this address"


@pytest.mark.asyncio
async def test_a_ban_redis_set_is_dropped_here_when_redis_says_it_is_gone():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    redis.keys.pop(f"ban:{IP}")
    assert await store.is_banned(IP) is False and IP not in store._mem


@pytest.mark.asyncio
async def test_a_late_reply_of_a_ban_does_not_bring_a_lifted_ban_back():
    store = ban_store.BanStore(LiveRedis())
    await store.ban(IP, "scan", HOUR)
    seen_before = store._started()                       # a call that read the ban before …
    assert await store.unban(IP) is True                 # … the unban
    store._remember(IP, HOUR, seen_before)               # … and whose reply comes after it
    assert IP not in store._mem
    store._remember(IP, HOUR, store._started())          # one that started after the unban is believed
    assert IP in store._mem


class LostClaim(LiveRedis):
    """Another request holds the ban (SET NX says no) and the read of its length fails."""

    async def set(self, key, value, nx=False, ex=None):
        return None

    async def ttl(self, key):
        raise ConnectionError("reply lost")


@pytest.mark.asyncio
async def test_a_claim_known_lost_is_never_claimed_here_when_its_length_cannot_be_read():
    store = ban_store.BanStore(LostClaim())
    assert await store.ban(IP, "scan", HOUR) == (0, False)
    assert ban_store.STORE_HEALTH["memory_answers"] == 0
    assert 0 < store._mem[IP] - time.time() <= 60, "held a minute here, not the hour this call asked for"
    assert IP not in store._local and IP not in store._counts
    assert ban_store.STORE_HEALTH["redis_failures"] == 1, "the failed read is counted; nothing answered in its place"


@pytest.mark.asyncio
async def test_the_repeat_count_redis_kept_is_counted_on_during_an_outage():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    for _ in range(2):
        await store.ban(IP, "scan", HOUR, escalate=True)
        await store.unban(IP)
    redis.down = True
    assert await store.ban(IP, "scan", HOUR, escalate=True) == (WEEK, True), "the third, not the first"


@pytest.mark.asyncio
async def test_making_room_never_throws_out_a_live_long_count_for_a_short_one(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    store = ban_store.BanStore(None)
    await store.distinct("netbans:198.51.100.0/24", "198.51.100.1", DAY)
    store._distinct["netbans:198.51.100.0/24"]["198.51.100.1"] = time.time() - HOUR   # an hour ago, of its day
    await store.strike("lock:x", DAY)
    store._strikes["lock:x"] = [time.time() - HOUR]
    for i in range(60):
        await store.distinct(f"probe:{i}", "a", 600)
        await store.strike(f"scan:{i}", 300)
    assert "netbans:198.51.100.0/24" in store._distinct and "lock:x" in store._strikes
    assert len(store._distinct) <= 20 and len(store._strikes) <= 20


@pytest.mark.asyncio
async def test_a_key_already_kept_needs_no_room_and_a_new_one_frees_a_tenth(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    store = ban_store.BanStore(None)
    for i in range(20):
        await store.strike(f"scan:{i}", 300)
    await store.strike("scan:0", 300)
    assert len(store._strikes) == 20, "a hit on a key already there throws nobody out"
    await store.strike("scan:new", 300)
    assert len(store._strikes) == 19 and "scan:new" in store._strikes, "two went (a tenth), one came"
    assert "scan:0" in store._strikes, "the one just hit ends last"


@pytest.mark.asyncio
async def test_the_windows_kept_do_not_outgrow_their_tables(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    store = ban_store.BanStore(None)
    for i in range(3000):
        await store.strike(f"scan:{i}", 300)
    assert len(store._windows) <= 2 * 20 + 1000 + 1


CROSS_SITE = {**BROWSER, "sec-fetch-site": "cross-site", "sec-fetch-mode": "no-cors", "sec-fetch-dest": "image"}


@pytest.mark.asyncio
async def test_requests_another_site_planted_are_never_a_probe_of_the_visitor(monkeypatch):
    """Fifteen <img> on someone else's page, each to another /api path, each answered 401."""
    on(monkeypatch)
    mw, _ = guard(401)
    for i in range(30):
        await ask(mw, f"/api/leads/{i}", headers=CROSS_SITE)
    assert "probe" not in HEALTH["by_jail"] and await left() == 0 and HEALTH["poisoned_skipped"] == 30
    assert await ask(mw, "/api/chat/init") == 401, "the visitor's own widget still works"
    assert list(ban_store.get_store()._distinct[f"probe:{IP}"]) == ["/api/chat/init"], "only their own request"


@pytest.mark.asyncio
async def test_planted_requests_still_count_toward_the_attack_alarm(monkeypatch, emails):
    monkeypatch.setenv("FAIL2BAN_ATTACK_PER_MIN", "30")
    flags._reset_for_tests()
    mw, _ = guard(401)
    for i in range(40):
        await ask(mw, f"/api/leads/{i}", headers=CROSS_SITE, ip=f"203.0.113.{i}")
    assert HEALTH["attacks"] == 1


@pytest.mark.asyncio
async def test_a_network_banned_again_is_banned_a_day_again_never_two(monkeypatch):
    on(monkeypatch)
    mw, _ = guard()
    store = ban_store.get_store()
    for round_ in range(3):
        for n in (1, 2, 3):
            ip = f"198.51.100.{10 * round_ + n}"
            await _ban(mw, ip)
        assert DAY - 60 < await left("net:198.51.100.0/24") <= DAY, f"round {round_}"
        await store.unban("net:198.51.100.0/24")
        store._distinct.pop("netbans:198.51.100.0/24")
    assert "net:198.51.100.0/24" not in store._counts, "a network's bans are not counted as repeats"


@pytest.mark.asyncio
async def test_a_ban_without_repeat_is_its_own_length_in_redis_too():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    for _ in range(3):
        assert await store.ban("net:x", "network", DAY, repeat=False) == (DAY, True)
        await store.unban("net:x")
    assert "bancount:net:x" not in redis.keys
    assert (await store.ban("net:x", "network", DAY, repeat=False))[1] is True
    assert (await store.ban("net:x", "network", DAY, repeat=False))[1] is False, "still one claim at a time"


class CountFails(LiveRedis):
    """The ban is claimed; the repeat count fails, and so does the read of its length when `ttl_fails`."""

    def __init__(self, ttl_fails):
        super().__init__()
        self.ttl_fails = ttl_fails

    async def incr(self, key):
        raise ConnectionError("down")

    async def ttl(self, key):
        if self.ttl_fails:
            raise ConnectionError("down")
        return await super().ttl(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl_fails,health", [(False, {"redis_failures": 1, "memory_answers": 0}),
                                              (True, {"redis_failures": 2, "memory_answers": 1})])
async def test_redis_failing_after_the_claim_is_counted(ttl_fails, health):
    store = ban_store.BanStore(CountFails(ttl_fails))
    assert await store.ban(IP, "scan", HOUR) == (HOUR, True)
    assert ban_store.STORE_HEALTH == {**health, "lifted_meanwhile": 0, "evicted_live": 0}


# ── under attack ──────────────────────────────────────────────────


def test_an_attack_starts_when_the_limit_falls_within_a_minute(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ATTACK_PER_MIN", "30")
    flags._reset_for_tests()
    assert [ban_guard._attack_note(100.0 + i) for i in range(29)] == [False] * 29
    assert ban_guard._attack_note(130.0) is True
    assert HEALTH["attacks"] == 1 and HEALTH["attack_last"]
    assert not any(ban_guard._attack_note(131.0 + i * 0.1) for i in range(200)), "one period, one start"


def test_the_same_number_spread_over_longer_is_no_attack(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ATTACK_PER_MIN", "30")
    flags._reset_for_tests()
    assert not any(ban_guard._attack_note(100.0 + i * 2.5) for i in range(200))
    assert HEALTH["attacks"] == 0


def test_after_the_period_another_attack_can_start(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_ATTACK_PER_MIN", "30")
    flags._reset_for_tests()
    assert any(ban_guard._attack_note(100.0 + i) for i in range(30))
    later = 130.0 + ban_guard._ATTACK_HOLD + 1
    assert any(ban_guard._attack_note(later + i) for i in range(30)) and HEALTH["attacks"] == 2


@pytest.mark.parametrize("value,limit", [("30", 30), ("5", 30), ("1000", 1000), ("many", 300), (None, 300)])
def test_the_limit_has_a_floor_and_a_default(monkeypatch, value, limit):
    if value is not None:
        monkeypatch.setenv("FAIL2BAN_ATTACK_PER_MIN", value)
    flags._reset_for_tests()
    assert ban_guard._attack_limit() == limit


def test_under_attack_only_while_the_period_runs_and_the_jails_enforce(monkeypatch):
    ban_guard._ATTACK["until"] = 500.0
    assert ban_guard.under_attack(400.0) is False, "the shadow never tightens anything"
    on(monkeypatch)
    assert ban_guard.under_attack(400.0) is True and ban_guard.under_attack(500.0) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "on"])
async def test_one_email_says_an_attack_is_on_in_the_shadow_too(monkeypatch, emails, mode):
    on(monkeypatch, mode)
    monkeypatch.setenv("FAIL2BAN_ATTACK_PER_MIN", "30")
    flags._reset_for_tests()
    mw, _ = guard(401)
    for i in range(90):
        await ask(mw, "/api/leads", ip=f"203.0.113.{i}")     # many addresses, one path each: no jail sees them
    said = [c.args[1] for c in emails.await_args_list if "under attack" in c.args[1]]
    assert len(said) == 1 and HEALTH["attacks"] == 1
    assert ("limits halved" in said[0]) is (mode == "on") and f"FAIL2BAN_ADVANCED={mode}" in said[0]


@pytest.mark.asyncio
async def test_answers_that_are_fine_start_no_attack(monkeypatch, emails):
    monkeypatch.setenv("FAIL2BAN_ATTACK_PER_MIN", "30")
    flags._reset_for_tests()
    mw, _ = guard(200)
    for i in range(90):
        await ask(mw, "/api/chat/init", ip=f"203.0.113.{i}")
    assert HEALTH["attacks"] == 0 and emails.await_count == 0


@pytest.mark.asyncio
async def test_under_attack_the_probe_trips_at_the_eighth_path_and_bans_a_day(monkeypatch):
    on(monkeypatch)
    ban_guard._ATTACK["until"] = time.monotonic() + 600
    mw, _ = guard(401)
    for i in range(7):
        await ask(mw, f"/api/leads/word{i}")
    assert "probe" not in HEALTH["by_jail"]
    await ask(mw, "/api/leads/word7")
    assert HEALTH["by_jail"]["probe"] == 1 and HOUR < await left() <= DAY


@pytest.mark.asyncio
async def test_under_attack_the_scan_trips_at_the_third_404_and_bans_a_day(monkeypatch):
    on(monkeypatch)
    ban_guard._ATTACK["until"] = time.monotonic() + 600
    mw, _ = guard(404)
    await ask(mw, "/api/nope0")
    await ask(mw, "/api/nope1")
    assert "scan" not in HEALTH["by_jail"]
    await ask(mw, "/api/nope2")
    assert HEALTH["by_jail"]["scan"] == 1 and HOUR < await left() <= DAY


@pytest.mark.asyncio
async def test_in_the_shadow_an_attack_period_tightens_nothing(monkeypatch):
    ban_guard._ATTACK["until"] = time.monotonic() + 600
    mw, _ = guard(404)
    for i in range(4):
        await ask(mw, f"/api/nope{i}")
    assert "scan" not in HEALTH["by_jail"], "the scan's own limit of five, as before"
    await ask(mw, "/api/nope4")
    assert HEALTH["by_jail"]["scan"] == 1 and 0 < await left() <= HOUR


# ── /health ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_health_says_the_mode_the_counts_and_the_store():
    from unittest.mock import patch

    from app.api.health import health_detail

    HEALTH["fake_browsers"] = 4
    ban_store.STORE_HEALTH["redis_failures"] = 2
    with patch("app.api.health.get_scheduler_health", return_value={}), \
            patch("app.api.health.supervisor_columns_status", return_value=True):
        out = (await health_detail())["fail2ban"]
    assert out["fake_browsers"] == 4
    assert out["store"] == store_health(2, 0, 0)
    assert {"advanced", "network_would_ban", "network_banned", "attacks", "attack_last"} <= set(out)


# ── the second control of #338 (20 Dec 2026) ──────────────────────


@pytest.mark.asyncio
async def test_under_attack_requests_another_site_planted_keep_the_scan_s_own_limit_and_hour(monkeypatch):
    """Three <img> on someone else's page to paths we do not have, during an attack: not a day's ban of the visitor."""
    on(monkeypatch)
    ban_guard._ATTACK["until"] = time.monotonic() + 600
    mw, _ = guard(404)
    for i in range(4):
        await ask(mw, f"/api/nope{i}", headers=CROSS_SITE)
    assert "scan" not in HEALTH["by_jail"] and await left() == 0, "three is a scanner's limit, not a planted <img>'s"
    await ask(mw, "/api/nope4", headers=CROSS_SITE)
    assert HEALTH["by_jail"]["scan"] == 1 and 0 < await left() <= HOUR, "the scan's own five and its hour, as before"


class TtlSays(LiveRedis):
    """A ban whose time left Redis reports as `says` (0: about to go; -1: no end set)."""

    def __init__(self, says):
        super().__init__()
        self.says = says

    async def ttl(self, key):
        self._check()
        return self.says


@pytest.mark.asyncio
@pytest.mark.parametrize("says,at_most,more_than", [(0, 1, 0), (-1, 7 * DAY, 6 * DAY), (900, 900, 890)])
async def test_a_ban_about_to_end_in_redis_is_kept_a_second_not_a_week(says, at_most, more_than):
    redis = TtlSays(says)
    store = ban_store.BanStore(redis)
    assert await store.is_banned(IP) is True
    assert more_than < store._mem[IP] - time.time() <= at_most


class UnbannedWhileSetting(LiveRedis):
    """The ban's SET fails, and while it was on its way the address was unbanned (when `unban`)."""

    def __init__(self, unban):
        super().__init__()
        self.store, self.unban = None, unban

    async def delete(self, key):
        self.keys.pop(key, None)

    async def set(self, key, value, nx=False, ex=None):
        if self.unban:
            assert await self.store.unban(IP) is True
        raise ConnectionError("reply lost")


@pytest.mark.asyncio
async def test_a_ban_whose_set_fails_is_not_claimed_here_once_the_address_was_unbanned_meanwhile():
    redis = UnbannedWhileSetting(unban=True)
    store = redis.store = ban_store.BanStore(redis)
    assert await store.ban(IP, "scan", HOUR) == (0, False)
    assert IP not in store._mem and IP not in store._local
    assert ban_store.STORE_HEALTH["lifted_meanwhile"] == 1, "said apart from a ban another request holds"


@pytest.mark.asyncio
async def test_a_ban_whose_set_fails_is_claimed_here_when_nobody_unbanned_the_address():
    redis = UnbannedWhileSetting(unban=False)
    store = redis.store = ban_store.BanStore(redis)
    assert await store.unban("203.0.113.99") is True       # another address's unban says nothing about this one
    assert await store.ban(IP, "scan", HOUR) == (HOUR, True)
    assert IP in store._mem and ban_store.STORE_HEALTH["lifted_meanwhile"] == 0


@pytest.mark.asyncio
async def test_bans_claimed_here_keep_their_mark_when_the_marks_reach_their_bound(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    redis = LiveRedis()
    redis.down = True
    store = ban_store.BanStore(redis)
    for i in range(25):
        await store.ban(f"198.51.100.{i}", "scan", HOUR + i)
    assert store._local == set(store._mem) and 0 < len(store._local) <= 20, "a mark per ban still held, no other"
    redis.down = False                                     # Redis is back and never heard of these bans
    assert await store.is_banned("198.51.100.23") is True, "not lifted before its time"
    assert await store.is_banned("198.51.100.0") is False, "the one that left the memory at the bound"


@pytest.mark.asyncio
async def test_a_new_distinct_count_keeps_its_window_when_the_windows_are_trimmed(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    store = ban_store.BanStore()
    store._windows.update({f"gone:{i}": 300 for i in range(2 * 20 + 1000 + 1)})   # counts that left their tables
    assert await store.distinct("netbans:198.51.100.0/24", "198.51.100.1", DAY) == 1
    assert store._windows == {"netbans:198.51.100.0/24": DAY}
    assert store._counter_ends("netbans:198.51.100.0/24", 1000.0) == 1000.0 + DAY


@pytest.mark.asyncio
async def test_an_unban_forgotten_at_the_bound_still_stops_a_reply_older_than_it(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    store = ban_store.BanStore(LiveRedis())
    await store.ban(IP, "scan", HOUR)
    before = store._started()                              # a call that read the ban before …
    assert await store.unban(IP) is True                   # … the unban
    for i in range(20):
        await store.unban(f"198.51.100.{i}")               # … which the table then forgets, at its bound
    assert IP not in store._unbans
    store._remember(IP, HOUR, before)                      # … and whose reply comes after all that
    assert IP not in store._mem, "an unban it can no longer look up is not read as no unban"
    assert store._ban_here(IP, HOUR, False, True, before) == (0, False)
    store._remember(IP, HOUR, store._started())            # a call that started after them all is believed
    assert IP in store._mem


@pytest.mark.asyncio
async def test_unbanning_an_address_again_at_the_bound_forgets_nobody(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 3)
    store = ban_store.BanStore()
    for ip in ("a", "b", "c", "c", "a"):
        await store.unban(ip)
    assert set(store._unbans) == {"a", "b", "c"} and store._unban_floor == 0
    assert store._unbans["a"] == 5 == store._started()


class UnbannedWhileReading(LiveRedis):
    """The read of a ban's time left answers "900", but the address was unbanned while it was on its way."""

    store = None

    async def ttl(self, key):
        assert await self.store.unban(IP) is True
        return 900


@pytest.mark.asyncio
async def test_a_read_older_than_an_unban_is_not_kept_in_this_process():
    redis = UnbannedWhileReading()
    store = redis.store = ban_store.BanStore(redis)
    await store.is_banned(IP)
    assert IP not in store._mem, "or an outage would bring the lifted ban back"


# ── the third control of #338 (20 Dec 2026) ───────────────────────


@pytest.mark.asyncio
async def test_under_attack_two_planted_404s_and_one_of_the_visitor_s_own_are_not_a_scanner_s_three(monkeypatch):
    on(monkeypatch)
    ban_guard._ATTACK["until"] = time.monotonic() + 600
    mw, _ = guard(404)
    await ask(mw, "/api/nope0", headers=CROSS_SITE)
    await ask(mw, "/api/nope1", headers=CROSS_SITE)
    await ask(mw, "/api/nope2", headers=BROWSER)
    assert "scan" not in HEALTH["by_jail"] and await left() == 0
    await ask(mw, "/api/nope3", headers=BROWSER)
    assert "scan" not in HEALTH["by_jail"], "two of their own"
    await ask(mw, "/api/nope4", headers=BROWSER)
    assert HEALTH["by_jail"]["scan"] == 1 and HOUR < await left() <= DAY, "three of their own, under attack: a day"


@pytest.mark.asyncio
async def test_under_attack_the_scan_s_own_five_reached_mostly_by_planted_requests_is_an_hour(monkeypatch):
    on(monkeypatch)
    ban_guard._ATTACK["until"] = time.monotonic() + 600
    mw, _ = guard(404)
    for i in range(4):
        await ask(mw, f"/api/nope{i}", headers=CROSS_SITE)
    await ask(mw, "/api/nope4", headers=BROWSER)
    assert HEALTH["by_jail"]["scan"] == 1 and 0 < await left() <= HOUR


@pytest.mark.asyncio
async def test_the_visitor_s_own_404s_are_not_counted_apart_while_nothing_enforces_them(monkeypatch):
    mw, _ = guard(404)                                     # the shadow
    await ask(mw, "/api/nope0", headers=BROWSER)
    assert f"scan:{IP}" in ban_store.get_store()._strikes and f"scan-own:{IP}" not in ban_store.get_store()._strikes


class OneSetWaits(LiveRedis):
    """Two calls ban the same address at once: the first one's SET waits at Redis (then succeeds, or fails when
    `first_fails`), the second one's fails at once."""

    def __init__(self, first_fails):
        super().__init__()
        self.first_fails, self.sets, self.go = first_fails, 0, asyncio.Event()

    async def set(self, key, value, nx=False, ex=None):
        self.sets += 1
        if self.sets > 1:
            raise ConnectionError("reply lost")
        await self.go.wait()
        if self.first_fails:
            raise ConnectionError("down")
        return await super().set(key, value, nx=nx, ex=ex)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_fails", [False, True])
async def test_a_ban_whose_set_fails_is_not_claimed_here_while_a_parallel_call_is_at_redis(first_fails):
    redis = OneSetWaits(first_fails)
    store = ban_store.BanStore(redis)
    first = asyncio.ensure_future(store.ban(IP, "scan", HOUR))
    await asyncio.sleep(0)                                 # the first is at its SET
    assert await store.ban(IP, "scan", HOUR) == (HOUR, False), "the ban is the first call's to record"
    assert IP not in store._local
    assert 0 < store._mem[IP] - time.time() <= 60, "refused here meanwhile, a minute at most"
    redis.down = True
    assert await store.is_banned(IP) is True, "even if the next read of Redis fails too"
    redis.down = False
    redis.go.set()
    assert await first == (HOUR, True), "claimed once: in Redis, or here when its SET failed too"
    assert store._claiming == {} and (IP in store._local) is first_fails
    assert store._provisional == set(), "the hold gave way: to the ban Redis holds, or to the one claimed here"
    assert HOUR - 60 < store._mem[IP] - time.time() <= HOUR, "the ban's own length, not the minute"
    # (one of each is the failed read of the ban above)
    assert ban_store.STORE_HEALTH["memory_answers"] == (2 if first_fails else 1)
    assert ban_store.STORE_HEALTH["redis_failures"] == (3 if first_fails else 2), "each failed SET is counted"


@pytest.mark.asyncio
async def test_a_ban_another_request_holds_is_held_here_no_longer_than_this_call_asked():
    store = ban_store.BanStore(LostClaim())
    assert await store.ban(IP, "scan", 20) == (0, False)
    assert 0 < store._mem[IP] - time.time() <= 20


@pytest.mark.asyncio
@pytest.mark.parametrize("days,third", [(29, WEEK), (31, HOUR)])
async def test_the_repeat_count_kept_here_lapses_after_thirty_days_like_redis_s(days, third):
    store = ban_store.BanStore()
    for _ in range(2):
        await store.ban(IP, "scan", HOUR, escalate=True)
        store._mem.pop(IP)
    store._counts_at[IP] = time.time() - days * DAY        # the second ban was that long ago
    assert await store.ban(IP, "scan", HOUR, escalate=True) == (third, True)


@pytest.mark.asyncio
async def test_a_lapsed_count_kept_here_does_not_outvote_redis_s_fresh_one():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    store._counts[IP], store._counts_at[IP] = 4, time.time() - 31 * DAY
    assert await store.ban(IP, "scan", HOUR) == (HOUR, True)
    assert store._counts[IP] == 1 and time.time() - store._counts_at[IP] < 5


@pytest.mark.asyncio
async def test_the_times_of_the_repeat_counts_stay_bounded_with_them(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    store = ban_store.BanStore()
    for i in range(60):
        await store.ban(f"198.51.100.{i}", "scan", HOUR)
    assert len(store._counts) <= 20 and len(store._counts_at) <= 21
    assert set(store._counts) <= set(store._counts_at)


@pytest.mark.asyncio
async def test_three_of_the_address_s_own_404s_are_no_scan_outside_an_attack_period(monkeypatch):
    on(monkeypatch)
    mw, _ = guard(404)
    for i in range(4):
        await ask(mw, f"/api/nope{i}", headers=BROWSER)
    assert "scan" not in HEALTH["by_jail"] and await left() == 0, "the lower limit is the attack period's alone"


class TwoSetsWait(LiveRedis):
    """The first two SETs wait at Redis, each for its own go; every later one fails at once."""

    def __init__(self):
        super().__init__()
        self.sets, self.go = 0, [asyncio.Event(), asyncio.Event()]

    async def set(self, key, value, nx=False, ex=None):
        self.sets += 1
        if self.sets > 2:
            raise ConnectionError("reply lost")
        await self.go[self.sets - 1].wait()
        return await super().set(key, value, nx=nx, ex=ex)


@pytest.mark.asyncio
async def test_one_parallel_call_returning_leaves_the_other_s_mark_in_place():
    redis = TwoSetsWait()
    store = ban_store.BanStore(redis)
    first = asyncio.ensure_future(store.ban(IP, "scan", HOUR))
    second = asyncio.ensure_future(store.ban(IP, "scan", HOUR))
    await asyncio.sleep(0)                                 # both are at their SET
    redis.go[0].set()
    assert await first == (HOUR, True)
    redis.keys.pop(f"ban:{IP}")                            # (so that the second, too, could still claim)
    store._mem.pop(IP)
    assert await store.ban(IP, "scan", HOUR) == (HOUR, False), "the second is still at Redis: not claimed here"
    assert IP not in store._local
    redis.go[1].set()
    await second
    assert store._claiming == {}


@pytest.mark.asyncio
async def test_a_count_grown_here_during_an_outage_is_not_lowered_by_redis_s_smaller_one():
    store = ban_store.BanStore(LiveRedis())
    store._counts[IP], store._counts_at[IP] = 3, time.time() - DAY     # three bans, two of them only Redis missed
    # Redis counts its first; it is this address's fourth, and with the repeat offender's rule that is a week.
    assert await store.ban(IP, "scan", HOUR, escalate=True) == (WEEK, True)
    assert store._counts[IP] == 4


# ── the fourth control of #338 (20 Dec 2026) ──────────────────────


class StrikesInRedis(LiveRedis):
    """`ends`: the windows of the strike counts (a count in `keys` with none has no end: TTL -1)."""

    def __init__(self):
        super().__init__()
        self.ends = {}


@pytest.mark.asyncio
async def test_a_strike_in_redis_is_counted_and_given_its_window_in_one_step():
    redis = StrikesInRedis()
    store = ban_store.BanStore(redis)
    assert await store.strike("scan:x", 300) == 1 and redis.ends == {"strike:scan:x": 300}
    assert redis.evals == 1 and "scan:x" not in store._strikes, "one call to Redis, no second count here"
    script = ban_store._STRIKE
    assert script.index("'incr', KEYS[1]") < script.index("'ttl', KEYS[1]) == -1") < script.index("'expire', KEYS[1]")


@pytest.mark.asyncio
async def test_a_strike_count_left_without_an_end_is_given_its_window_at_the_next_strike():
    redis = StrikesInRedis()
    redis.keys["strike:scan-own:x"] = 1                    # counted once, its window lost
    store = ban_store.BanStore(redis)
    assert await store.strike("scan-own:x", 300) == 2
    assert redis.ends["strike:scan-own:x"] == 300


@pytest.mark.asyncio
async def test_a_strike_count_that_has_its_window_keeps_it():
    redis = StrikesInRedis()
    store = ban_store.BanStore(redis)
    await store.strike("scan:x", 300)
    redis.ends["strike:scan:x"] = 120                      # 120 seconds of its window are left
    assert await store.strike("scan:x", 300) == 2
    assert redis.ends["strike:scan:x"] == 120, "a later strike does not start the window again"


@pytest.mark.asyncio
async def test_a_strike_redis_does_not_answer_is_counted_here():
    redis = StrikesInRedis()
    redis.down = True
    store = ban_store.BanStore(redis)
    assert await store.strike("scan:x", 300) == 1 and await store.strike("scan:x", 300) == 2
    assert ban_store.STORE_HEALTH == store_health(2, 2, 0)


@pytest.mark.asyncio
async def test_a_hold_while_a_parallel_claim_is_pending_does_not_replace_a_ban_already_known():
    redis = OneSetWaits(first_fails=False)
    store = ban_store.BanStore(redis)
    store._mem[IP] = time.time() + DAY                     # already banned a day, known here
    first = asyncio.ensure_future(store.ban(IP, "scan", HOUR))
    await asyncio.sleep(0)
    assert await store.ban(IP, "scan", HOUR) == (HOUR, False)
    assert IP not in store._provisional and store._mem[IP] - time.time() > HOUR
    redis.go.set()
    await first


@pytest.mark.asyncio
async def test_a_hold_while_a_parallel_claim_is_pending_ends_with_an_unban_or_with_redis_saying_no():
    redis = OneSetWaits(first_fails=False)
    store = ban_store.BanStore(redis)
    first = asyncio.ensure_future(store.ban(IP, "scan", HOUR))
    await asyncio.sleep(0)
    await store.ban(IP, "scan", HOUR)
    assert IP in store._provisional
    assert await store.is_banned(IP) is False, "Redis answers and has no such ban yet"
    assert IP not in store._provisional and IP not in store._mem
    redis.go.set()
    assert await first == (HOUR, True)
    assert await store.unban(IP) is True and IP not in store._provisional


@pytest.mark.asyncio
async def test_an_unban_ends_the_hold_kept_while_a_parallel_claim_is_pending():
    redis = OneSetWaits(first_fails=False)
    store = ban_store.BanStore(redis)
    first = asyncio.ensure_future(store.ban(IP, "scan", HOUR))
    await asyncio.sleep(0)
    await store.ban(IP, "scan", HOUR)
    assert IP in store._provisional and IP in store._mem
    assert await store.unban(IP) is True
    assert IP not in store._provisional and IP not in store._mem
    redis.go.set()
    await first


# ── the fifth control of #338 (20 Dec 2026) ───────────────────────


@pytest.mark.asyncio
async def test_a_hold_kept_meanwhile_gives_way_to_the_shorter_time_redis_confirms():
    redis = OneSetWaits(first_fails=False)
    store = ban_store.BanStore(redis)
    first = asyncio.ensure_future(store.ban(IP, "scan", HOUR))
    await asyncio.sleep(0)
    await store.ban(IP, "scan", HOUR)                      # held here a minute meanwhile
    store._remember(IP, 5, store._started())               # Redis: five seconds are left of it
    assert 0 < store._mem[IP] - time.time() <= 5 and IP not in store._provisional
    store._remember(IP, 2, store._started())               # known now: a later, shorter reading does not cut it
    assert 2 < store._mem[IP] - time.time() <= 5
    redis.go.set()
    await first


@pytest.mark.asyncio
async def test_a_ban_claimed_here_during_an_outage_is_not_claimed_again_when_redis_is_back():
    redis = LiveRedis()
    redis.down = True
    store = ban_store.BanStore(redis)
    assert await store.ban(IP, "scan", HOUR) == (HOUR, True)
    redis.down = False                                     # a request that was already inside trips the jail too
    again = await store.ban(IP, "scan", HOUR)
    assert again[1] is False and HOUR - 60 < again[0] <= HOUR
    assert f"ban:{IP}" not in redis.keys and store._counts[IP] == 1, "one ban: one count, one row"


@pytest.mark.asyncio
async def test_a_claim_made_here_that_ran_out_can_be_claimed_in_redis_again():
    redis = LiveRedis()
    redis.down = True
    store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    redis.down = False
    store._mem[IP] = time.time() - 1                       # its hour ran out
    assert await store.ban(IP, "scan", HOUR) == (2 * HOUR, True), "a new ban, the address's second"
    assert f"ban:{IP}" in redis.keys


class UnbanOvertakenBySet(LiveRedis):
    """The address is unbanned while the ban's SET is on its way, and Redis applies the SET after the DELETE."""

    store, other_holds = None, False

    async def set(self, key, value, nx=False, ex=None):
        assert await self.store.unban(IP) is True
        claimed = await super().set(key, value, nx=nx, ex=ex)
        if self.other_holds:
            self.values[key] = "scan:another-claim"         # (as if another request's claim replaced it since)
        return claimed


@pytest.mark.asyncio
async def test_a_claim_redis_applied_after_an_unban_is_taken_back():
    redis = UnbanOvertakenBySet()
    store = redis.store = ban_store.BanStore(redis)
    assert await store.ban(IP, "scan", HOUR) == (0, False)
    assert f"ban:{IP}" not in redis.keys and f"bancount:{IP}" not in redis.keys
    assert await store.is_banned(IP) is False and ban_store.STORE_HEALTH["lifted_meanwhile"] == 1


@pytest.mark.asyncio
async def test_a_claim_overtaken_by_an_unban_takes_back_no_key_but_its_own():
    redis = UnbanOvertakenBySet()
    redis.other_holds = True
    store = redis.store = ban_store.BanStore(redis)
    assert await store.ban(IP, "scan", HOUR) == (0, False)
    assert f"ban:{IP}" in redis.keys, "another request's ban is not this claim's to lift"


@pytest.mark.asyncio
async def test_a_network_s_claim_overtaken_by_an_unban_is_taken_back_too():
    redis = UnbanOvertakenBySet()
    store = redis.store = ban_store.BanStore(redis)
    assert await store.ban(IP, "network", DAY, repeat=False) == (0, False)
    assert f"ban:{IP}" not in redis.keys and IP not in store._mem


@pytest.mark.asyncio
async def test_each_claim_in_redis_carries_its_own_name():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    first = redis.values[f"ban:{IP}"]
    await store.unban(IP)
    await store.ban(IP, "scan", HOUR)
    assert first.startswith("scan:") and redis.values[f"ban:{IP}"] != first


def test_the_take_back_is_one_compare_and_delete_in_redis():
    script = ban_store._DROP_OWN_CLAIM
    assert "redis.call('get', KEYS[1]) == ARGV[1]" in script and "redis.call('del', KEYS[1])" in script


class TakeBackFails(UnbanOvertakenBySet):
    """… and the take-back fails while `evals_fail`. The unban comes once, with the first SET."""

    evals_fail, unbanned = True, False

    async def set(self, key, value, nx=False, ex=None):
        if self.unbanned:
            return await LiveRedis.set(self, key, value, nx=nx, ex=ex)
        self.unbanned = True
        return await super().set(key, value, nx=nx, ex=ex)

    async def eval(self, script, numkeys, key, name):
        if self.evals_fail:
            raise ConnectionError("down")
        return await super().eval(script, numkeys, key, name)


@pytest.mark.asyncio
async def test_a_claim_overtaken_by_an_unban_that_cannot_be_taken_back_is_counted_and_kept_by_name():
    redis = TakeBackFails()
    store = redis.store = ban_store.BanStore(redis)
    assert await store.ban(IP, "scan", HOUR) == (0, False)
    assert ban_store.STORE_HEALTH == store_health(1, 0, 1)
    assert store._overtaken[IP][0] == redis.values[f"ban:{IP}"] and f"ban:{IP}" in redis.keys


@pytest.mark.asyncio
async def test_an_overtaken_claim_still_in_redis_is_not_believed_and_is_taken_back_at_the_next_read():
    redis = TakeBackFails()
    store = redis.store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    assert await store.is_banned(IP) is False and IP not in store._mem, "Redis shows the lifted claim: not believed"
    redis.evals_fail = False
    assert await store.is_banned(IP) is False
    assert f"ban:{IP}" not in redis.keys and store._overtaken == {}


@pytest.mark.asyncio
async def test_an_overtaken_claim_is_taken_back_before_the_address_is_banned_again():
    redis = TakeBackFails()
    store = redis.store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    redis.evals_fail = False
    assert (await store.ban(IP, "scan", HOUR))[1] is True, "the lifted claim does not answer 'held' for the new one"
    assert store._overtaken == {} and await store.is_banned(IP) is True


@pytest.mark.asyncio
async def test_the_take_back_of_an_overtaken_claim_leaves_another_request_s_ban_alone():
    redis = TakeBackFails()
    store = redis.store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    redis.evals_fail = False
    redis.values[f"ban:{IP}"] = "scan:another-claim"       # since then the key is another request's ban
    assert await store.is_banned(IP) is True and f"ban:{IP}" in redis.keys and store._overtaken == {}


@pytest.mark.asyncio
async def test_an_overtaken_claim_that_ended_by_itself_is_forgotten_and_an_unban_forgets_it_too():
    redis = TakeBackFails()
    store = redis.store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    name = store._overtaken[IP][0]
    store._overtaken[IP] = (name, time.time() - 1)         # its hour ran out: Redis dropped the key by itself
    redis.keys.pop(f"ban:{IP}")
    assert await store.is_banned(IP) is False and store._overtaken == {}, "no call to Redis for it, none needed"
    store._overtaken[IP] = (name, time.time() + HOUR)
    assert await store.unban(IP) is True and store._overtaken == {}


@pytest.mark.asyncio
async def test_a_hold_for_a_ban_another_request_holds_gives_way_to_the_time_redis_confirms_but_is_never_claimed_over():
    store = ban_store.BanStore(LostClaim())
    assert await store.ban(IP, "scan", HOUR) == (0, False)
    assert IP in store._unconfirmed and IP not in store._provisional
    assert store._ban_here(IP, HOUR, False)[1] is False, "somebody's ban: an outage call writes no second row"
    store._remember(IP, 5, store._started())               # Redis: five seconds are left of it
    assert 0 < store._mem[IP] - time.time() <= 5 and IP not in store._unconfirmed


@pytest.mark.asyncio
async def test_a_ban_known_here_is_not_cut_to_a_minute_when_another_request_s_claim_cannot_be_read():
    store = ban_store.BanStore(LostClaim())
    store._mem[IP] = time.time() + DAY
    await store.ban(IP, "scan", HOUR)
    assert IP not in store._unconfirmed and store._mem[IP] - time.time() > HOUR


@pytest.mark.asyncio
async def test_many_members_leaving_one_key_at_once_do_not_cost_their_square():
    store = ban_store.BanStore()
    old = time.time() - 700
    store._distinct["enum:flood"] = {f"c{i}": old for i in range(80_000)}
    store._windows["enum:flood"] = 600
    started = time.perf_counter()
    assert await store.distinct("enum:flood", "new", 600) == 1
    assert time.perf_counter() - started < 1, "the reviewer measured 1.9 s for 80,000 with the first key asked again"


@pytest.mark.asyncio
async def test_the_strikes_kept_here_for_one_key_are_one_list_that_loses_only_its_old_ones():
    store = ban_store.BanStore()
    assert await store.strike("scan:x", 300) == 1
    kept = store._strikes["scan:x"]
    kept.appendleft(time.time() - 301)                     # one that left the window
    kept.appendleft(time.time() - 400)
    assert await store.strike("scan:x", 300) == 2 and store._strikes["scan:x"] is kept, "not built again"
    assert len(kept) == 2 and kept[0] <= kept[-1]


@pytest.mark.asyncio
async def test_a_flood_of_strikes_on_one_key_during_an_outage_does_not_cost_its_square():
    store = ban_store.BanStore(DeadRedis())
    started = time.perf_counter()
    for _ in range(20_000):
        await store.strike("scan:flood", 300)
    assert len(store._strikes["scan:flood"]) == ban_store._PER_KEY_MAX, "and the key itself stays bounded"
    assert time.perf_counter() - started < 5, "the reviewer measured 9 s for 20,000 with the list built per strike"


@pytest.mark.asyncio
async def test_the_members_kept_here_for_one_key_leave_from_the_oldest_and_a_member_seen_again_stays():
    store = ban_store.BanStore()
    for m in ("a", "b", "c"):
        await store.distinct("probe:x", m, 600)
    seen = store._distinct["probe:x"]
    seen["a"] = seen["b"] = time.time() - 601              # both left the window …
    assert await store.distinct("probe:x", "a", 600) == 2  # … and "a" is seen again
    assert list(seen) == ["c", "a"], "b went; a is the newest"
    seen["c"] = time.time() - 601
    assert await store.distinct("probe:x", "d", 600) == 2 and list(seen) == ["a", "d"]


@pytest.mark.asyncio
async def test_a_flood_of_different_members_on_one_key_does_not_cost_its_square():
    store = ban_store.BanStore()
    started = time.perf_counter()
    for i in range(20_000):
        await store.distinct("probe:flood", f"/api/p{i}", 600)
    assert time.perf_counter() - started < 5
    kept = store._distinct["probe:flood"]
    assert len(kept) == ban_store._PER_KEY_MAX and list(kept)[0] == "/api/p19000" and list(kept)[-1] == "/api/p19999"


@pytest.mark.asyncio
async def test_at_the_bound_a_distinct_count_ends_by_its_newest_member_not_its_oldest(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    store = ban_store.BanStore()
    now = time.time()
    for i in range(19):
        store._distinct[f"enum:{i}"], store._windows[f"enum:{i}"] = {"m": now - 650}, 600   # all out of their window
    store._distinct["probe:live"], store._windows["probe:live"] = {"old": now - 700, "new": now}, 600
    await store.distinct("probe:newcomer", "m", 600)
    assert "probe:live" in store._distinct and "enum:0" not in store._distinct


# ── the seventh control of #338 (20 Dec 2026) ─────────────────────


@pytest.mark.asyncio
async def test_the_bound_of_one_key_is_far_above_every_jail_s_limit():
    assert ban_store._PER_KEY_MAX >= 20 * max(ban_guard._PROBE_THRESHOLD, ban_guard._SCAN_THRESHOLD,
                                              ban_guard._TOOL_THRESHOLD, ban_guard._NET_THRESHOLD)
    store = ban_store.BanStore()
    for i in range(ban_guard._PROBE_THRESHOLD):
        n = await store.distinct("probe:x", f"/api/p{i}", 600)
    assert n == ban_guard._PROBE_THRESHOLD, "a count below the bound is the count"


class TakeBackWaits(TakeBackFails):
    """The take-back of the kept claim waits at Redis until `go`, then succeeds."""

    def __init__(self):
        super().__init__()
        self.go = asyncio.Event()

    async def eval(self, script, numkeys, key, name):
        if not self.evals_fail and script == ban_store._DROP_OWN_CLAIM:
            await self.go.wait()
        return await super().eval(script, numkeys, key, name)


@pytest.mark.asyncio
async def test_a_take_back_that_ends_late_does_not_forget_a_later_overtaken_claim():
    redis = TakeBackWaits()
    store = redis.store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)                      # claim A: overtaken, kept by name
    redis.evals_fail = False
    reading = asyncio.ensure_future(store.is_banned(IP))   # takes A back … and waits at Redis
    await asyncio.sleep(0)
    store._overtaken[IP] = ("scan:claim-b", time.time() + HOUR)   # meanwhile: an unban, and claim B overtaken
    redis.keys[f"ban:{IP}"], redis.values[f"ban:{IP}"] = HOUR, "scan:claim-b"   # … and B is under the key
    answered = ban_store.STORE_HEALTH["memory_answers"]
    redis.go.set()
    await reading
    assert store._overtaken[IP][0] == "scan:claim-b", "B is still in Redis: its record stays"
    assert reading.result() is False and IP not in store._mem, "and what Redis shows under the key is not believed"
    assert ban_store.STORE_HEALTH["memory_answers"] == answered + 1, "this process answered, and that is counted"


@pytest.mark.asyncio
async def test_a_hold_kept_meanwhile_becomes_somebody_s_ban_once_redis_says_another_request_holds_it():
    store = ban_store.BanStore(LostClaim())
    store._mem[IP] = time.time() + 30                      # held meanwhile for a parallel claim …
    store._provisional.add(IP)
    assert await store.ban(IP, "scan", HOUR) == (0, False)   # … and Redis: another request holds it
    assert IP in store._unconfirmed and IP not in store._provisional
    assert store._ban_here(IP, HOUR, False)[1] is False, "no longer claimed over: no second row, no second count"
    assert IP not in store._counts


@pytest.mark.asyncio
async def test_a_ban_while_an_overtaken_claim_cannot_be_taken_back_is_made_here_and_redis_is_not_believed():
    redis = TakeBackFails()
    store = redis.store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)                      # overtaken, its take-back fails: the claim stays in Redis
    failures = ban_store.STORE_HEALTH["redis_failures"]
    assert await store.ban(IP, "scan", HOUR) == (HOUR, True), "a new offence: banned here, recorded once"
    assert IP in store._local and IP in store._overtaken
    assert ban_store.STORE_HEALTH["redis_failures"] == failures + 1
    assert await store.is_banned(IP) is True
    assert await store.unban(IP) is True                   # the operator lifts it: nothing brings it back
    assert await store.is_banned(IP) is False and IP not in store._mem


# ── the eighth control of #338 (20 Dec 2026) ──────────────────────


class LengthNotSet(LiveRedis):
    """The ban is claimed and counted, but the EXPIRE that would lengthen it fails (the count's own EXPIRE works)."""

    async def expire(self, key, seconds):
        if key.startswith("ban:"):
            raise ConnectionError("reply lost")
        return True


@pytest.mark.asyncio
async def test_a_repeat_offender_s_longer_ban_holds_here_when_redis_kept_the_base_length():
    redis = LengthNotSet()
    redis.keys[f"bancount:{IP}"] = 2                       # two bans within the month
    store = ban_store.BanStore(redis)
    assert await store.ban(IP, "scan", HOUR, escalate=True) == (WEEK, True), "the third: a week, recorded as one"
    assert redis.keys[f"ban:{IP}"] == HOUR and WEEK - 60 < store._mem[IP] - time.time() <= WEEK
    assert await store.is_banned(IP) is True
    redis.keys.pop(f"ban:{IP}")                            # an hour on: Redis's key ran out
    assert await store.is_banned(IP) is True, "the week still holds here"
    assert await store.unban(IP) is True and await store.is_banned(IP) is False


@pytest.mark.asyncio
async def test_a_first_ban_whose_count_could_not_be_kept_is_the_base_length_and_redis_s_to_end():
    redis = LengthNotSet()
    store = ban_store.BanStore(redis)
    redis.keys[f"bancount:{IP}"] = 0
    assert await store.ban(IP, "scan", HOUR, escalate=True) == (HOUR, True)
    assert IP not in store._local, "nothing longer here than in Redis: Redis's 'gone' ends it"


class UnbannedWhileLengthening(LiveRedis):
    """The EXPIRE that would lengthen the ban fails, and meanwhile the address was unbanned."""

    store = None

    async def expire(self, key, seconds):
        if key.startswith("ban:"):
            assert await self.store.unban(IP) is True
            raise ConnectionError("reply lost")
        return True


@pytest.mark.asyncio
async def test_a_longer_length_that_could_not_be_set_is_not_kept_here_once_the_address_was_unbanned():
    redis = UnbannedWhileLengthening()
    redis.keys[f"bancount:{IP}"] = 2
    store = redis.store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR, escalate=True)
    assert IP not in store._local and IP not in store._mem and await store.is_banned(IP) is False


# ── the ninth control of #338 (20 Dec 2026) ───────────────────────


@pytest.mark.asyncio
async def test_a_ban_s_repeat_count_is_raised_and_given_its_month_in_one_step():
    redis = LiveRedis()
    store = ban_store.BanStore(redis)
    await store.ban(IP, "scan", HOUR)
    assert redis.keys[f"bancount:{IP}"] == 1 and redis.count_ends == {f"bancount:{IP}": MONTH}
    script = ban_store._COUNT_BAN
    assert script.index("'incr', KEYS[1]") < script.index("'expire', KEYS[1], ARGV[1]") < script.index("return n")


@pytest.mark.asyncio
async def test_entries_still_running_that_leave_a_full_memory_are_counted_and_said_once(monkeypatch, caplog):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    redis = LiveRedis()
    redis.down = True
    store = ban_store.BanStore(redis)
    with caplog.at_level("WARNING", logger="app.security.ban_store"):
        for i in range(20):
            await store.ban(f"198.51.100.{i}", "scan", HOUR + i)
        assert ban_store.STORE_HEALTH["evicted_live"] == 0, "room for all twenty: nobody left"
        await store.ban("198.51.100.20", "scan", HOUR)     # the twenty-first: the two that end soonest go
        await store.ban("198.51.100.21", "scan", HOUR)
        await store.ban("198.51.100.22", "scan", HOUR)     # full again: two more
    assert ban_store.STORE_HEALTH["evicted_live"] == 8, "twice two bans, and twice two of their repeat counts"
    assert sum("memory full" in r.getMessage() for r in caplog.records) == 1
    assert await store.is_banned("198.51.100.22") is True and await store.is_banned("198.51.100.0") is False


@pytest.mark.asyncio
async def test_expired_entries_that_leave_a_full_memory_are_not_counted_as_running(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    store = ban_store.BanStore()
    store._mem.update({f"198.51.100.{i}": time.time() - 1 for i in range(20)})
    await store.ban("203.0.113.50", "scan", HOUR)
    assert ban_store.STORE_HEALTH["evicted_live"] == 0 and len(store._mem) == 1


# ── the threads of #338 answered after the eleventh control (20 Dec 2026) ──────────────────────


class StrikesArriveTogether(StrikesInRedis):
    """Each strike waits on the network before Redis runs its script; `started`: the windows Redis began."""

    started = 0

    async def eval(self, script, numkeys, key, arg):
        await asyncio.sleep(0)
        had = key in self.ends
        n = await super().eval(script, numkeys, key, arg)
        self.started += (not had) and key in self.ends
        return n


@pytest.mark.asyncio
async def test_two_strikes_at_once_on_one_key_are_both_counted_and_its_window_is_started_once():
    redis = StrikesArriveTogether()
    store = ban_store.BanStore(redis)
    counts = await asyncio.gather(store.strike("scan-own:x", 300), store.strike("scan-own:x", 300))
    assert sorted(counts) == [1, 2] and redis.keys["strike:scan-own:x"] == 2
    assert redis.started == 1 and redis.ends == {"strike:scan-own:x": 300}
    assert redis.evals == 2 and "scan-own:x" not in store._strikes, "one step in Redis each, nothing counted here"


@pytest.mark.asyncio
async def test_two_strikes_at_once_on_a_count_left_without_an_end_give_it_one_window():
    redis = StrikesArriveTogether()
    redis.keys["strike:scan:x"] = 4                        # counted four times, its window lost
    store = ban_store.BanStore(redis)
    counts = await asyncio.gather(store.strike("scan:x", 300), store.strike("scan:x", 300))
    assert sorted(counts) == [5, 6] and redis.started == 1 and redis.ends == {"strike:scan:x": 300}


@pytest.mark.asyncio
async def test_an_overtaken_claim_is_kept_by_name_also_when_the_table_is_full_of_claims_still_running(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    redis = TakeBackFails()
    store = redis.store = ban_store.BanStore(redis)
    soon = time.time() + 60
    store._overtaken.update({f"198.51.100.{i}": (f"scan:old{i}", soon + i) for i in range(20)})
    assert await store.ban(IP, "scan", HOUR) == (0, False)
    assert store._overtaken[IP][0] == redis.values[f"ban:{IP}"], "the claim that is in Redis now is the one kept"
    assert len(store._overtaken) == 19 and ban_store.STORE_HEALTH["evicted_live"] == 2
    assert "198.51.100.0" not in store._overtaken and "198.51.100.2" in store._overtaken, "the soonest to end went"
    redis.evals_fail = True
    assert await store.is_banned(IP) is False, "still in Redis, and still not believed"


@pytest.mark.asyncio
async def test_a_full_table_of_overtaken_claims_that_ended_makes_room_without_dropping_a_running_one(monkeypatch):
    monkeypatch.setattr(ban_store, "_MEM_MAX", 20)
    redis = TakeBackFails()
    store = redis.store = ban_store.BanStore(redis)
    store._overtaken.update({f"198.51.100.{i}": (f"scan:old{i}", time.time() - 1) for i in range(19)})
    store._overtaken["203.0.113.77"] = ("scan:running", time.time() + HOUR)
    assert await store.ban(IP, "scan", HOUR) == (0, False)
    assert set(store._overtaken) == {"203.0.113.77", IP} and ban_store.STORE_HEALTH["evicted_live"] == 0

