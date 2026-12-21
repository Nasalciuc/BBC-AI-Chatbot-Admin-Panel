"""The marketing team's campaign feed (app/services/marketing_feed.py, app/api/marketing.py; contracts/marketing.md)."""

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import marketing as api
from app.services import marketing_feed as feed

NY = ZoneInfo("America/New_York")


def _conv(cid="c1", n=101, created="2026-12-04T15:00:00+00:00", **kw):
    row = {
        "id": cid, "chat_number": n, "created_at": created, "contact_at": None, "last_user_message_at": None,
        "has_email": False, "has_phone": False, "site": "bbc", "confirmed_at": None,
        "utm_source": "Kayak ", "utm_medium": "CPC", "utm_campaign": "cfmob", "utm_content": None, "utm_term": None,
        "gclid": None, "msclkid": None, "fbclid": None, "kayak_click_id": None,
        "page_url": "https://buybusinessclass.com/flights/london?email=a%40b.c&x=1", "referrer": "https://www.kayak.com/x",
        "card": "kayak", "user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)",
    }
    row.update(kw)
    return row


# ── What a chat carries ──

def test_attribution_is_normalised_and_keeps_no_query():
    a = feed.attribution(_conv())
    assert a["source"] == "kayak" and a["medium"] == "cpc" and a["campaign"] == "cfmob"
    assert a["landing_path"] == "/flights/london"            # the query (an e-mail here) never leaves
    assert a["referrer_host"] == "www.kayak.com"
    assert a["card"] == "kayak"


def test_a_chat_with_no_source_reads_as_none():
    a = feed.attribution(_conv(utm_source="  ", utm_medium=None, utm_campaign=None, page_url=None, referrer="::"))
    assert a["source"] is None and a["medium"] is None and a["campaign"] is None
    assert a["landing_path"] is None


def test_click_ids_only_those_present():
    assert feed.click_ids(_conv(gclid="G-1", msclkid="")) == {"gclid": "G-1"}
    assert feed.click_ids(_conv()) == {}


def test_googles_other_click_ids_and_chatgpts_travel_too():
    """gbraid and wbraid are Google's where it sets no gclid (Apple devices, apps): a lead without them cannot be tied
    to its click. The branch not taken: a chat whose link had none of them carries none."""
    conv = _conv(gbraid="GB-1", wbraid=" WB-1 ", oppref="OP-1", kayak_click_id="K-1")
    assert feed.click_ids(conv) == {"gbraid": "GB-1", "wbraid": "WB-1", "kayak_click_id": "K-1", "oppref": "OP-1"}
    assert feed.click_ids(_conv(gbraid=None, wbraid="", oppref="  ")) == {}
    assert len(feed.click_ids(_conv(gbraid="x" * 600))["gbraid"]) == 512
    # Each id the feed sends is one the read asks the database for, and one the contract names.
    from pathlib import Path

    from app.db import supabase as db
    contract = (Path(__file__).resolve().parents[2] / "contracts" / "marketing.md").read_text(encoding="utf-8")
    for k in feed.CLICK_ID_KEYS:
        assert f"{k}:metadata->>{k}" in db._MARKETING_CONV_BASE, k
        assert f"`{k}`" in contract, k


# ── What we have ──

def test_campaign_rows_count_what_came_of_each_chat_by_day_in_the_readers_zone():
    convs = [
        _conv("a", 1, "2026-12-04T15:00:00+00:00", last_user_message_at="x", has_email=True, confirmed_at="y"),
        _conv("b", 2, "2026-12-04T16:00:00+00:00", contact_at="2026-12-04T16:05:00+00:00"),  # contact by the trigger
        _conv("c", 3, "2026-12-05T03:00:00+00:00"),                       # 22:00 on 4 Dec in New York
        _conv("d", 4, "2026-12-04T17:00:00+00:00", utm_source=None, utm_medium=None, utm_campaign=None),
    ]
    leads = {"a": {"created_in_crm": True}, "b": {"created_in_crm": False}}
    rows = feed.campaign_rows(convs, leads, NY)
    by = {(r["date"], r["source"]): r for r in rows}
    k = by[("2026-12-04", "kayak")]
    assert (k["chats"], k["wrote"], k["contacts"], k["confirmed"], k["in_crm"]) == (3, 1, 2, 1, 1)
    assert by[("2026-12-04", None)]["chats"] == 1
    assert ("2026-12-05", "kayak") not in by
    # The same chats in UTC: the late one is the 5th.
    utc = {(r["date"], r["source"]): r["chats"] for r in feed.campaign_rows(convs, leads, ZoneInfo("UTC"))}
    assert utc[("2026-12-05", "kayak")] == 1 and utc[("2026-12-04", "kayak")] == 2


def test_rows_carry_no_personal_field():
    rows = feed.campaign_rows([_conv(has_email=True, has_phone=True)], {}, NY)
    assert set(rows[0]) == {"date", "site", "source", "medium", "campaign", "chats", "wrote", "contacts",
                            "confirmed", "in_crm"}


def test_window_defaults_and_limits():
    now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
    assert feed.window(None, None, NY, now) == (datetime(2026, 11, 29).date(), datetime(2026, 12, 5).date())
    assert feed.window("2026-12-01", "2026-12-01", NY, now)[0].isoformat() == "2026-12-01"
    with pytest.raises(feed.FeedError):
        feed.window("2026-12-05", "2026-12-01", NY, now)
    with pytest.raises(feed.FeedError):
        feed.window("2026-01-01", "2026-12-01", NY, now)
    with pytest.raises(feed.FeedError):
        feed.window("5 Dec", None, NY, now)
    with pytest.raises(feed.FeedError):
        feed.zone("Mars/Olympus")
    assert str(feed.zone(None)) == "UTC"


@pytest.mark.asyncio
async def test_campaigns_reads_the_window_in_the_zone_and_totals(monkeypatch):
    seen = {}

    async def fake(since, until):
        seen["args"] = (since, until)
        return [_conv(created="2026-11-04T15:00:00+00:00", last_user_message_at="x")], {"c1": {"created_in_crm": True}}, True

    feed._cache.clear()
    monkeypatch.setattr(feed.db, "get_marketing_chats", fake)
    out = await feed.campaigns("2026-11-04", "2026-11-04", "America/New_York")
    assert seen["args"] == ("2026-11-04T05:00:00Z", "2026-11-05T05:00:00Z")
    assert out["totals"] == {"chats": 1, "wrote": 1, "contacts": 0, "confirmed": 0, "in_crm": 1}
    assert out["tz"] == "America/New_York" and out["complete"] is True


# ── What comes ──

def test_cursor_round_trip_and_bad_cursor():
    pos = feed.start_cursor("2026-12-05T10:00:00Z")
    assert feed.decode_cursor(feed.encode_cursor(pos)) == pos
    bad_id = {k: ["2026-12-05T10:00:00Z", "x\",id.gt.0"] for k in feed.EVENT_TYPES}
    for bad in ("not-base64!!", feed.encode_cursor({"chat.started": ["x", ""]}), "e30", feed.encode_cursor(bad_id)):
        with pytest.raises(feed.FeedError):
            feed.decode_cursor(bad)
    with pytest.raises(feed.FeedError):
        feed.start_cursor("yesterday")


def _moments(rows):
    """The read as the database makes it: after the position (time, then id), up to the limit."""
    async def fake(kind, after, after_id, until, limit):
        a, u = feed._ts(after), feed._ts(until)
        out = [m for m in rows.get(kind, [])
               if feed._ts(m["at"]) <= u
               and (feed._ts(m["at"]) > a or (feed._ts(m["at"]) == a and m["conversation_id"] > after_id))]
        return sorted(out, key=lambda m: (feed._ts(m["at"]), m["conversation_id"]))[:limit]
    return fake


@pytest.mark.asyncio
async def test_read_events_merges_kinds_in_time_order_and_moves_each_cursor(monkeypatch):
    rows = {
        "chat.started": [{"conversation_id": "c1", "at": "2026-12-05T10:00:01+00:00"},
                         {"conversation_id": "c2", "at": "2026-12-05T10:00:03+00:00"}],
        "lead.in_crm": [{"conversation_id": "c1", "at": "2026-12-05T10:00:02+00:00"}],
        "contact.left": [{"conversation_id": "gone", "at": "2026-12-05T10:00:04+00:00"}],
    }
    convs = {"c1": _conv("c1", 11, gclid="G1"), "c2": _conv("c2", 12)}

    async def by_id(ids):
        return {i: convs[i] for i in ids if i in convs}, {"c1": {"created_in_crm": True, "origin_code": "JFK",
                                                                 "destination_code": "LHR", "passengers": 2}}

    monkeypatch.setattr(feed.db, "get_marketing_moments", _moments(rows))
    monkeypatch.setattr(feed.db, "get_marketing_chats_by_id", by_id)
    pos = feed.start_cursor("2026-12-05T10:00:00Z")
    now = datetime(2026, 12, 5, 11, tzinfo=timezone.utc)
    skipped = feed.MARKETING_HEALTH["events_skipped"]

    events, new, more = await feed.read_events(pos, feed.EVENT_TYPES, 10, now)
    assert more is False
    assert [e["id"] for e in events] == ["chat.started:11", "lead.in_crm:11", "chat.started:12"]
    assert events[1]["trip"] == {"origin": "JFK", "destination": "LHR", "cabin": None, "trip_type": None,
                                 "passengers": 2}
    assert events[0]["trip"] is None and events[0]["click_ids"] == {"gclid": "G1"}
    assert feed.MARKETING_HEALTH["events_skipped"] == skipped + 1        # the chat that could not be read
    assert new["contact.left"] == ["2026-12-05T10:00:04Z", "gone"]        # and the cursor moved past it

    # A page cut at the limit keeps the rest for the next page, nothing twice, nothing lost.
    first, mid, more1 = await feed.read_events(pos, feed.EVENT_TYPES, 2, now)
    second, _, _more2 = await feed.read_events(mid, feed.EVENT_TYPES, 2, now)
    assert more1 is True
    assert [e["id"] for e in first + second] == ["chat.started:11", "lead.in_crm:11", "chat.started:12"]

    # Read again from the end: nothing new.
    again, same, _more = await feed.read_events(new, feed.EVENT_TYPES, 10, now)
    assert again == [] and same == new


@pytest.mark.asyncio
async def test_two_events_at_one_instant_are_both_read_across_pages(monkeypatch):
    at = "2026-12-05T10:00:01+00:00"
    rows = {"chat.started": [{"conversation_id": "a", "at": at}, {"conversation_id": "b", "at": at}]}

    async def by_id(ids):
        return {i: _conv(i, ord(i)) for i in ids}, {}

    monkeypatch.setattr(feed.db, "get_marketing_moments", _moments(rows))
    monkeypatch.setattr(feed.db, "get_marketing_chats_by_id", by_id)
    now = datetime(2026, 12, 5, 11, tzinfo=timezone.utc)
    p1, c1, m1 = await feed.read_events(feed.start_cursor("2026-12-05T10:00:00Z"), ("chat.started",), 1, now)
    p2, c2, m2 = await feed.read_events(c1, ("chat.started",), 1, now)
    p3, _c3, m3 = await feed.read_events(c2, ("chat.started",), 1, now)
    assert [e["chat_number"] for e in p1 + p2] == [ord("a"), ord("b")] and p3 == []
    assert (m1, m2, m3) == (True, False, False)


@pytest.mark.asyncio
async def test_many_events_at_one_instant_are_all_read_one_by_one(monkeypatch):
    """CodeRabbit #315: the position (time, then id) is applied before the limit, so 60 events at one instant
    come out one page after another, none stuck behind the first ones."""
    at = "2026-12-05T10:00:01+00:00"
    ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(60)]
    rows = {"chat.started": [{"conversation_id": i, "at": at} for i in ids]}

    async def by_id(want):
        return {i: _conv(i, int(i[-12:])) for i in want}, {}

    monkeypatch.setattr(feed.db, "get_marketing_moments", _moments(rows))
    monkeypatch.setattr(feed.db, "get_marketing_chats_by_id", by_id)
    now = datetime(2026, 12, 5, 11, tzinfo=timezone.utc)
    pos, seen = feed.start_cursor("2026-12-05T10:00:00Z"), []
    for _ in range(70):
        events, pos, _more = await feed.read_events(pos, ("chat.started",), 1, now)
        if not events:
            break
        seen += [e["chat_number"] for e in events]
    assert seen == list(range(60))


@pytest.mark.asyncio
async def test_a_full_page_says_more_even_when_a_chat_could_not_be_read(monkeypatch):
    rows = {"chat.started": [{"conversation_id": "gone", "at": "2026-12-05T10:00:01+00:00"},
                             {"conversation_id": "c2", "at": "2026-12-05T10:00:02+00:00"}]}

    async def by_id(want):
        return {i: _conv(i, 2) for i in want if i == "c2"}, {}

    monkeypatch.setattr(feed.db, "get_marketing_moments", _moments(rows))
    monkeypatch.setattr(feed.db, "get_marketing_chats_by_id", by_id)
    now = datetime(2026, 12, 5, 11, tzinfo=timezone.utc)
    events, pos, more = await feed.read_events(feed.start_cursor("2026-12-05T10:00:00Z"), ("chat.started",), 1, now)
    assert events == [] and more is True                       # nothing to send, yet the next page is there
    events, _pos, more = await feed.read_events(pos, ("chat.started",), 1, now)
    assert [e["chat_number"] for e in events] == [2] and more is False


@pytest.mark.asyncio
async def test_an_empty_window_without_the_clock_says_wrote_null(monkeypatch):
    """CodeRabbit #315: with no chats, the totals still tell "no clock" (null) from "nobody wrote" (0)."""
    async def no_clock(since, until):
        return [], {}, False

    async def with_clock(since, until):
        return [], {}, True

    feed._cache.clear()
    monkeypatch.setattr(feed.db, "get_marketing_chats", no_clock)
    assert (await feed.campaigns("2026-11-04", "2026-11-04", "UTC"))["totals"]["wrote"] is None
    feed._cache.clear()
    monkeypatch.setattr(feed.db, "get_marketing_chats", with_clock)
    assert (await feed.campaigns("2026-11-04", "2026-11-04", "UTC"))["totals"]["wrote"] == 0


def test_wrote_is_null_without_the_activity_clock():
    conv = _conv()
    conv.pop("last_user_message_at")
    rows = feed.campaign_rows([conv], {}, NY)
    assert rows[0]["wrote"] is None and feed._totals(rows)["wrote"] is None
    # The control: with the clock, a number.
    assert feed.campaign_rows([_conv()], {}, NY)[0]["wrote"] == 0


def test_an_event_carries_no_personal_field():
    e = feed.build_event("chat.started", "2026-12-05T10:00:01+00:00", _conv(has_email=True), {})
    flat = json.dumps(e)
    assert "has_email" not in flat and "email=" not in flat
    assert set(e) == {"id", "type", "at", "chat_number", "chat_started_at", "site", "device", "attribution",
                      "click_ids", "trip"}
    assert e["device"] == "Phone" and e["at"] == "2026-12-05T10:00:01Z"


@pytest.mark.asyncio
async def test_events_page_checks_its_arguments(monkeypatch):
    for kw in ({"types": "chat.started,visit"}, {"types": " , "}, {"limit": 0}, {"limit": 501},
               {"cursor": "nope"}, {"since": "soon"}):
        args = {"cursor": None, "since": None, "types": None, "limit": None, **kw}
        with pytest.raises(feed.FeedError):
            await feed.events_page(**args)


# ── Posted to them ──

def test_signature_is_hmac_of_timestamp_and_body():
    body = b'{"events":[]}'
    want = "sha256=" + hmac.new(b"s3cret", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert feed.sign("s3cret", "1700000000", body) == want


class FakeRedis:
    def __init__(self, value=None, fail_get=False):
        self.value, self.fail_get, self.sets, self.z, self.locks = value, fail_get, [], {}, {}

    @property
    def sent(self):
        """Every posted id the fake holds, whichever type's sorted set it is in."""
        return {k: v for members in self.z.values() for k, v in members.items()}

    async def _lock(self, key, value, nx, ex):
        if nx and key in self.locks:
            return None
        self.locks[key] = value
        return True

    async def zadd(self, key, mapping):
        self.z.setdefault(key, {}).update(mapping)

    @staticmethod
    def _in(v, lo, hi):
        lo = float("-inf") if lo == "-inf" else float(lo)
        hi = float("inf") if hi == "+inf" else float(hi)
        return lo <= v <= hi

    async def zremrangebyscore(self, key, lo, hi):
        members = self.z.get(key, {})
        gone = [k for k, v in members.items() if self._in(v, lo, hi)]
        for k in gone:
            del members[k]
        return len(gone)

    async def zrangebyscore(self, key, lo, hi):
        return [k for k, v in self.z.get(key, {}).items() if self._in(v, lo, hi)]

    async def get(self, key):
        if self.fail_get:
            raise ConnectionError("down")
        return self.value

    async def set(self, key, value, nx=False, ex=None):
        if key == feed.WEBHOOK_LOCK_KEY:
            return await self._lock(key, value, nx, ex)
        self.sets.append((key, value))
        self.value = value

    async def eval(self, script, numkeys, *args):
        if script == feed._RELEASE_LOCK_LUA:
            key, token = args
            if self.locks.get(key) == token:
                del self.locks[key]
                return 1
            return 0
        key, lock_key, expected, new, token = args
        if self.locks.get(lock_key) != token:
            return -1
        # _SWAP_CURSOR_LUA: set only while the key still holds what the caller read or last wrote.
        assert script == feed._SWAP_CURSOR_LUA and numkeys == 2
        if (self.value is None and expected == "") or self.value == expected:
            self.sets.append((key, new))
            self.value = new
            return 1
        return 0


def _webhook_env(monkeypatch, redis, url="https://hooks.example.com/bbc", secret="s"):
    monkeypatch.setattr(feed, "flag", lambda name, default: True if name == "MARKETING_WEBHOOK" else default)
    monkeypatch.setattr(feed, "webhook_target", lambda: (url, secret) if url and url.startswith("https") else (None, None))
    monkeypatch.setattr(feed, "get_redis", lambda: redis)

    async def nothing_late(pos, sent):
        return []

    monkeypatch.setattr(feed, "read_late", nothing_late)


@pytest.mark.asyncio
async def test_webhook_off_and_not_configured(monkeypatch):
    monkeypatch.setattr(feed, "flag", lambda name, default: default)
    assert await feed.run_marketing_webhook() == {"state": "off"}
    _webhook_env(monkeypatch, FakeRedis(), url="http://plain.example.com")
    assert (await feed.run_marketing_webhook())["state"] == "not_configured"


def test_webhook_target_wants_https_and_a_secret(monkeypatch):
    from config.settings import settings

    for url, secret, ok in (("https://h.example.com/x", "k", True), ("http://h.example.com/x", "k", False),
                            ("https://h.example.com/x", "", False), ("", "k", False),
                            ("https://[", "k", False)):                       # CodeRabbit #315: malformed
        monkeypatch.setattr(settings, "marketing_webhook_url", url)
        monkeypatch.setattr(settings, "marketing_webhook_secret", secret)
        assert (feed.webhook_target()[0] is not None) is ok


@pytest.mark.asyncio
async def test_webhook_posts_new_events_and_keeps_the_cursor_only_when_taken(monkeypatch):
    redis = FakeRedis(feed.encode_cursor(feed.start_cursor("2026-12-05T10:00:00Z")))
    _webhook_env(monkeypatch, redis)
    events = [feed.build_event("chat.started", "2026-12-05T10:00:01+00:00", _conv(), {})]
    moved = feed.start_cursor("2026-12-05T10:00:01Z")

    async def read(pos, kinds, limit, now=None):
        return (events, moved, False) if pos != moved else ([], moved, False)

    monkeypatch.setattr(feed, "read_events", read)
    posted = []

    async def post_fail(url, secret, evs):
        posted.append(evs)
        return "HTTP 500"

    monkeypatch.setattr(feed, "_post", post_fail)
    failed = feed.MARKETING_HEALTH["webhook_failed"]
    out = await feed.run_marketing_webhook()
    assert out["state"] == "post_failed" and redis.sets == []          # not taken: the cursor stays
    assert feed.MARKETING_HEALTH["webhook_failed"] == failed + 1

    async def post_ok(url, secret, evs):
        posted.append(evs)
        return None

    monkeypatch.setattr(feed, "_post", post_ok)
    out = await feed.run_marketing_webhook()
    assert out == {"state": "sent", "sent": 1}
    assert feed.decode_cursor(redis.value) == moved                     # taken: the cursor moves past them
    assert len(posted) == 2
    # The next run has nothing to send.
    assert (await feed.run_marketing_webhook())["state"] == "empty"


@pytest.mark.asyncio
async def test_webhook_redis_down_sends_nothing(monkeypatch):
    _webhook_env(monkeypatch, FakeRedis(fail_get=True))

    async def boom(*a, **k):
        raise AssertionError("must not read")

    monkeypatch.setattr(feed, "read_events", boom)
    assert (await feed.run_marketing_webhook())["state"] == "redis_failed"


@pytest.mark.asyncio
async def test_webhook_first_run_keeps_where_it_started_before_posting(monkeypatch):
    """CodeRabbit #315: a first post that fails is tried again from where the first run started."""
    redis = FakeRedis(None)
    _webhook_env(monkeypatch, redis)
    starts = []

    async def read(pos, kinds, limit, now=None):
        starts.append(pos)
        return [feed.build_event("chat.started", "2026-12-05T10:00:01+00:00", _conv(), {})], \
            feed.start_cursor("2026-12-05T10:00:01Z"), False

    async def post_fail(url, secret, evs):
        return "HTTP 503"

    monkeypatch.setattr(feed, "read_events", read)
    monkeypatch.setattr(feed, "_post", post_fail)
    assert (await feed.run_marketing_webhook())["state"] == "post_failed"
    assert len(redis.sets) == 1 and feed.decode_cursor(redis.value) == starts[0]   # kept before the post
    assert (await feed.run_marketing_webhook())["state"] == "post_failed"
    assert starts[1] == starts[0]                                                   # the retry starts there too


@pytest.mark.asyncio
async def test_webhook_posts_nothing_when_its_start_cannot_be_kept(monkeypatch):
    class NoWrite(FakeRedis):
        """The lock is taken and released as usual; only the cursor write fails (CodeRabbit #315: the earlier fake
        failed at the lock and never reached the start)."""
        swaps = 0

        async def eval(self, script, numkeys, *args):
            if script == feed._SWAP_CURSOR_LUA:
                self.swaps += 1
                raise ConnectionError("read only")
            return await super().eval(script, numkeys, *args)

    redis = NoWrite(None)
    _webhook_env(monkeypatch, redis)

    async def boom(*a, **k):
        raise AssertionError("must not read")

    monkeypatch.setattr(feed, "read_events", boom)
    assert (await feed.run_marketing_webhook())["state"] == "redis_failed"
    assert redis.swaps == 1                                         # it got as far as keeping the start
    assert feed.WEBHOOK_LOCK_KEY not in redis.locks                 # and let the lock go


class _Racing(FakeRedis):
    """Another process keeps `theirs` between this run's GET and its write (a deploy overlaps two processes)."""

    def __init__(self, value, theirs):
        super().__init__(value)
        self.theirs = theirs

    async def eval(self, *a):
        if self.theirs is not None:
            self.value, self.theirs = self.theirs, None
        return await super().eval(*a)


@pytest.mark.asyncio
async def test_webhook_start_race_the_loser_goes_on_from_the_kept_start(monkeypatch):
    """CodeRabbit #315: two processes find no cursor; the second must not overwrite the first one's start."""
    theirs = feed.encode_cursor(feed.start_cursor("2026-12-05T09:00:00Z"))
    redis = _Racing(None, theirs)
    _webhook_env(monkeypatch, redis)
    starts = []

    async def read(pos, kinds, limit, now=None):
        starts.append(pos)
        return [], pos, False

    replayed = []

    async def late(pos, sent):
        replayed.append(pos)
        return []

    monkeypatch.setattr(feed, "read_events", read)
    monkeypatch.setattr(feed, "read_late", late)
    lost = feed.MARKETING_HEALTH["webhook_start_lost"]
    assert (await feed.run_marketing_webhook())["state"] == "empty"
    assert redis.sets == [] and redis.value == theirs                       # their start was not overwritten
    assert starts == [feed.decode_cursor(theirs)]                           # and this run went on from it
    assert replayed == [feed.decode_cursor(theirs)]                         # with the replay: it may have moved on
    assert feed.MARKETING_HEALTH["webhook_start_lost"] == lost + 1


@pytest.mark.asyncio
async def test_webhook_start_without_a_race_is_kept(monkeypatch):
    """The message that does NOT enter the race branch: nobody else wrote, so this run's start is kept."""
    redis = _Racing(None, None)
    _webhook_env(monkeypatch, redis)

    async def read(pos, kinds, limit, now=None):
        return [], pos, False

    async def late(pos, sent):
        raise AssertionError("a start this run kept itself has nothing behind it to replay")

    monkeypatch.setattr(feed, "read_events", read)
    monkeypatch.setattr(feed, "read_late", late)
    lost = feed.MARKETING_HEALTH["webhook_start_lost"]
    assert (await feed.run_marketing_webhook())["state"] == "empty"
    assert len(redis.sets) == 1 and feed.MARKETING_HEALTH["webhook_start_lost"] == lost


@pytest.mark.asyncio
async def test_webhook_unreadable_cursor_replaced_only_if_unchanged(monkeypatch):
    async def read(pos, kinds, limit, now=None):
        return [], pos, False

    monkeypatch.setattr(feed, "read_events", read)
    # Unchanged since read: replaced by a new start.
    redis = FakeRedis("garbage")
    _webhook_env(monkeypatch, redis)
    bad = feed.MARKETING_HEALTH["webhook_cursor_unreadable"]
    assert (await feed.run_marketing_webhook())["state"] == "empty"
    assert len(redis.sets) == 1 and feed.decode_cursor(redis.value)
    assert feed.MARKETING_HEALTH["webhook_cursor_unreadable"] == bad + 1
    # Another process fixed it meanwhile: its cursor stays and this run goes on from it.
    theirs = feed.encode_cursor(feed.start_cursor("2026-12-05T09:00:00Z"))
    redis = _Racing("garbage", theirs)
    _webhook_env(monkeypatch, redis)
    assert (await feed.run_marketing_webhook())["state"] == "empty"
    assert redis.sets == [] and redis.value == theirs


@pytest.mark.asyncio
async def test_webhook_cursor_changed_to_something_unreadable_posts_nothing(monkeypatch):
    redis = _Racing(None, "still garbage")
    _webhook_env(monkeypatch, redis)

    async def boom(*a, **k):
        raise AssertionError("must not read")

    monkeypatch.setattr(feed, "read_events", boom)
    assert (await feed.run_marketing_webhook())["state"] == "cursor_changed"
    assert redis.value == "still garbage"


@pytest.mark.asyncio
async def test_webhook_read_failure_is_counted_and_keeps_the_cursor(monkeypatch):
    redis = FakeRedis(feed.encode_cursor(feed.start_cursor("2026-12-05T10:00:00Z")))
    _webhook_env(monkeypatch, redis)

    async def read(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(feed, "read_events", read)
    before = feed.MARKETING_HEALTH["webhook_read_failed"]
    assert (await feed.run_marketing_webhook())["state"] == "read_failed"
    assert feed.MARKETING_HEALTH["webhook_read_failed"] == before + 1 and redis.sets == []


# ── The endpoints ──

@pytest.fixture
def client(monkeypatch):
    from config.settings import settings

    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    monkeypatch.setattr(settings, "marketing_api_key", "k-123")
    api._hits.clear()
    return TestClient(app)


def test_no_key_set_answers_503(client, monkeypatch):
    from config.settings import settings

    monkeypatch.setattr(settings, "marketing_api_key", "")
    assert client.get("/api/integration/marketing/campaigns", headers={"X-API-Key": "k-123"}).status_code == 503


def test_a_wrong_or_missing_key_is_refused(client):
    assert client.get("/api/integration/marketing/campaigns").status_code == 401
    assert client.get("/api/integration/marketing/events", headers={"X-API-Key": "k-12"}).status_code == 401


def test_the_right_key_reads(client, monkeypatch):
    async def fake(f, t, tz):
        return {"rows": [], "args": [f, t, tz]}

    monkeypatch.setattr(feed, "campaigns", fake)
    r = client.get("/api/integration/marketing/campaigns?from=2026-12-01&to=2026-12-04&tz=UTC",
                   headers={"X-API-Key": "k-123"})
    assert r.status_code == 200 and r.json()["args"] == ["2026-12-01", "2026-12-04", "UTC"]


def test_a_bad_request_is_400_and_a_failed_read_503(client, monkeypatch):
    async def bad(*a):
        raise feed.FeedError("dates are YYYY-MM-DD")

    async def down(*a):
        raise RuntimeError("db")

    monkeypatch.setattr(feed, "campaigns", bad)
    assert client.get("/api/integration/marketing/campaigns", headers={"X-API-Key": "k-123"}).status_code == 400
    monkeypatch.setattr(feed, "events_page", down)
    before = feed.MARKETING_HEALTH["events_read_failed"]
    assert client.get("/api/integration/marketing/events", headers={"X-API-Key": "k-123"}).status_code == 503
    assert feed.MARKETING_HEALTH["events_read_failed"] == before + 1


def test_rate_limited_after_the_minutes_budget(client, monkeypatch):
    monkeypatch.setattr(api, "RATE_PER_MINUTE", 2)

    async def fake(*a):
        return {"events": []}

    monkeypatch.setattr(feed, "events_page", fake)
    codes = [client.get("/api/integration/marketing/events", headers={"X-API-Key": "k-123"}).status_code
             for _ in range(3)]
    assert codes == [200, 200, 429]


# ── The post itself, through a fake transport ──

def _transport(monkeypatch, handler):
    import httpx

    monkeypatch.setattr(feed, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.mark.asyncio
async def test_post_signs_the_body_and_a_2xx_is_taken(monkeypatch):
    seen = {}

    def handler(request):
        seen["sig"], seen["ts"], seen["body"] = (request.headers["X-BBC-Signature"],
                                                 request.headers["X-BBC-Timestamp"], request.content)
        return __import__("httpx").Response(204)

    _transport(monkeypatch, handler)
    assert await feed._post("https://h.example.com/x", "s3cret", [{"id": "chat.started:1"}]) is None
    assert seen["sig"] == feed.sign("s3cret", seen["ts"], seen["body"])
    assert json.loads(seen["body"]) == {"events": [{"id": "chat.started:1"}]}


@pytest.mark.asyncio
async def test_post_refused_or_unreachable_is_an_error(monkeypatch):
    import httpx

    _transport(monkeypatch, lambda request: httpx.Response(500))
    assert await feed._post("https://h.example.com/x", "s", []) == "HTTP 500"
    _transport(monkeypatch, lambda request: httpx.Response(302, headers={"Location": "https://elsewhere.example.com"}))
    assert await feed._post("https://h.example.com/x", "s", []) == "HTTP 302"       # a redirect is not followed

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    _transport(monkeypatch, down)
    assert await feed._post("https://h.example.com/x", "s", []) == "ConnectError"


# ── The database reads: a column not there is a normal case ──

class _Missing(Exception):
    def __init__(self, column):
        super().__init__({"code": "42703", "message": f"column conversations.{column} does not exist"})


@pytest.mark.asyncio
async def test_marketing_read_retries_without_a_missing_decoy_marker_or_optional_column(monkeypatch):
    from app.db import supabase as sdb

    monkeypatch.setattr(sdb, "_decoy_column_readable", lambda table: True)
    downgraded = []
    monkeypatch.setattr(sdb, "_downgrade_decoy", lambda table, e: downgraded.append(table))
    calls = []

    async def read(hide, drop):
        calls.append((hide, set(drop)))
        if hide:
            raise _Missing("is_decoy")
        if "contact_at" not in drop:
            raise _Missing("contact_at")
        return ["row"]

    assert await sdb._marketing_read("conversations", read) == ["row"]
    assert calls == [(True, set()), (False, set()), (False, {"contact_at"})] and downgraded == ["conversations"]


@pytest.mark.asyncio
async def test_marketing_read_raises_any_other_failure(monkeypatch):
    from app.db import supabase as sdb

    monkeypatch.setattr(sdb, "_decoy_column_readable", lambda table: True)

    async def read(hide, drop):
        raise RuntimeError("timeout")

    with pytest.raises(RuntimeError):
        await sdb._marketing_read("conversations", read)

    async def other_column(hide, drop):
        raise _Missing("chat_number")

    with pytest.raises(_Missing):
        await sdb._marketing_read("conversations", other_column)


def test_decoys_are_hidden_whatever_the_switch_says(monkeypatch):
    """CodeRabbit #315: the marketing reads always filter decoys first, never by DECOYS_ENABLED."""
    import inspect

    from app.db import supabase as sdb

    src = inspect.getsource(sdb._marketing_read)
    assert "hide = True" in src and "_hide_decoys" not in src and "DECOYS_ENABLED" not in src.split('"""')[2]
    for fn in (sdb.get_marketing_chats, sdb.get_marketing_chats_by_id, sdb.get_marketing_moments,
               sdb._marketing_leads):
        assert "_hide_decoys" not in inspect.getsource(fn)


def test_the_limiter_forgets_an_address_idle_for_a_minute(monkeypatch):
    api._hits.clear()
    clock = [1000.0]
    monkeypatch.setattr(api.time, "monotonic", lambda: clock[0])
    for i in range(70):
        api._rate_limit(f"10.0.0.{i}")
    clock[0] += 61
    api._rate_limit("10.0.1.1")
    assert set(api._hits) == {"10.0.1.1"}


# ── Late commits: the replay window behind the cursor ──

@pytest.mark.asyncio
async def test_a_late_commit_behind_the_cursor_is_posted_once(monkeypatch):
    """CodeRabbit #315: a lead whose write committed after the cursor had passed its moment still goes out, once."""
    pos = feed.start_cursor("2026-12-05T10:10:00Z")
    rows = {"lead.in_crm": [{"conversation_id": "late", "at": "2026-12-05T10:05:00+00:00"}],
            "chat.started": [{"conversation_id": "late", "at": "2026-12-05T09:59:00+00:00"}]}

    async def by_id(ids):
        return {i: _conv(i, 77) for i in ids}, {}

    monkeypatch.setattr(feed.db, "get_marketing_moments", _moments(rows))
    monkeypatch.setattr(feed.db, "get_marketing_chats_by_id", by_id)
    first = await feed.read_late(pos, set())
    assert [e["id"] for e in first] == ["chat.started:77", "lead.in_crm:77"]
    again = await feed.read_late(pos, {"chat.started:77", "lead.in_crm:77"})
    assert again == []                                                # already sent: not again
    # The control: an event after the cursor is the forward read's, never the replay's.
    later = feed.start_cursor("2026-12-05T10:01:00Z")
    assert [e["id"] for e in await feed.read_late(later, set())] == ["chat.started:77"]


@pytest.mark.asyncio
async def test_the_replay_reads_every_page_of_its_window(monkeypatch):
    """CodeRabbit #315: a late event after the first page of the window is still found."""
    monkeypatch.setattr(feed, "REPLAY_PAGE", 3)
    pos = feed.start_cursor("2026-12-05T10:10:00Z")
    sent = [{"conversation_id": f"s{i}", "at": "2026-12-05T10:00:00+00:00"} for i in range(7)]   # 3 pages, ties
    rows = {"chat.started": sent + [{"conversation_id": "zlate", "at": "2026-12-05T10:08:00+00:00"}]}
    numbers = {f"s{i}": 100 + i for i in range(7)} | {"zlate": 999}

    async def by_id(ids):
        return {i: _conv(i, numbers[i]) for i in ids}, {}

    monkeypatch.setattr(feed.db, "get_marketing_moments", _moments(rows))
    monkeypatch.setattr(feed.db, "get_marketing_chats_by_id", by_id)
    capped = feed.MARKETING_HEALTH["webhook_replay_capped"]
    out = await feed.read_late(pos, {f"chat.started:{100 + i}" for i in range(7)})
    assert [e["id"] for e in out] == ["chat.started:999"]
    assert feed.MARKETING_HEALTH["webhook_replay_capped"] == capped          # the window ended: not capped


@pytest.mark.asyncio
async def test_the_replay_stops_at_its_page_cap_and_counts_it(monkeypatch):
    monkeypatch.setattr(feed, "REPLAY_PAGE", 2)
    monkeypatch.setattr(feed, "REPLAY_PAGES", 2)
    pos = feed.start_cursor("2026-12-05T10:10:00Z")
    rows = {"chat.started": [{"conversation_id": f"c{i}", "at": f"2026-12-05T10:0{i}:00+00:00"} for i in range(6)]}
    seen = []

    async def by_id(ids):
        seen.extend(ids)
        return {i: _conv(i, int(i[1:])) for i in ids}, {}

    monkeypatch.setattr(feed.db, "get_marketing_moments", _moments(rows))
    monkeypatch.setattr(feed.db, "get_marketing_chats_by_id", by_id)
    capped = feed.MARKETING_HEALTH["webhook_replay_capped"]
    await feed.read_late(pos, set())
    assert sorted(seen) == ["c0", "c1", "c2", "c3"]                           # two pages of two
    assert feed.MARKETING_HEALTH["webhook_replay_capped"] == capped + 1


@pytest.mark.asyncio
async def test_the_webhook_posts_late_events_and_remembers_them(monkeypatch):
    redis = FakeRedis(feed.encode_cursor(feed.start_cursor("2026-12-05T10:10:00Z")))
    _webhook_env(monkeypatch, redis)
    late = [feed.build_event("lead.in_crm", "2026-12-05T10:05:00+00:00", _conv(n=77), {})]

    async def read_late(pos, sent):
        return [e for e in late if e["id"] not in sent]

    async def read(pos, kinds, limit, now=None):
        return [], pos, False

    posted = []

    async def post_ok(url, secret, evs):
        posted.append([e["id"] for e in evs])
        return None

    monkeypatch.setattr(feed, "read_late", read_late)
    monkeypatch.setattr(feed, "read_events", read)
    monkeypatch.setattr(feed, "_post", post_ok)
    assert (await feed.run_marketing_webhook())["sent"] == 1
    assert (await feed.run_marketing_webhook())["state"] == "empty"   # remembered: not posted twice
    assert posted == [["lead.in_crm:77"]] and "lead.in_crm:77" in redis.sent


# ── Review round of 5 Dec 2026, 23:13 (CodeRabbit #315) ──

@pytest.mark.asyncio
async def test_read_events_stops_at_the_settle_cutoff(monkeypatch):
    now = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
    cutoff = now - timedelta(seconds=feed.SETTLE_SECONDS)
    rows = {"chat.started": [{"conversation_id": "at", "at": feed._iso(cutoff)},
                             {"conversation_id": "after", "at": feed._iso(cutoff + timedelta(seconds=1))}]}

    async def by_id(ids):
        return {i: _conv(i, 1 if i == "at" else 2) for i in ids}, {}

    monkeypatch.setattr(feed.db, "get_marketing_moments", _moments(rows))
    monkeypatch.setattr(feed.db, "get_marketing_chats_by_id", by_id)
    pos = feed.start_cursor("2026-12-05T09:00:00Z")
    events, _pos, more = await feed.read_events(pos, ("chat.started",), 10, now)
    assert [e["chat_number"] for e in events] == [1] and more is False     # at the cutoff: in; one second later: not yet


def test_attribution_leaves_out_an_address_or_a_phone():
    conv = _conv("c", 1)
    conv.update(utm_campaign="(212) 555-0100", utm_term="call +1 (555) 010-0199",
                utm_content="jane%40example.com", page_url="https://bbc.example/u/jane@example.com/x?e=1",
                referrer="https://www.kayak.com/s?email=a@b.co")
    a = feed.attribution(conv)
    assert a["campaign"] is None and a["term"] is None and a["content"] is None and a["landing_path"] is None
    assert a["referrer_host"] == "www.kayak.com"
    for tag in ("promo-jane.doe@example.com", "212.555.0100", "212-555-0100", "+373 69 123 456", "jane%40example.com"):
        conv.update(utm_campaign=tag)
        assert feed.attribution(conv)["campaign"] is None, tag
    # The message that does NOT enter the branch: ids and ordinary paths travel as they are.
    conv.update(utm_campaign="21345678901", utm_term="business class london", utm_content="cfmob-2026-12",
                page_url="https://bbc.example/flights/london?email=a@b.co")
    a = feed.attribution(conv)
    assert (a["campaign"], a["term"], a["content"], a["landing_path"]) == \
        ("21345678901", "business class london", "cfmob-2026-12", "/flights/london")


@pytest.mark.asyncio
async def test_a_late_backlog_bigger_than_a_run_keeps_the_cursor(monkeypatch):
    stored = feed.encode_cursor(feed.start_cursor("2026-12-05T10:00:00Z"))
    redis = FakeRedis(stored)
    _webhook_env(monkeypatch, redis)
    monkeypatch.setattr(feed, "WEBHOOK_BATCH", 2)
    monkeypatch.setattr(feed, "WEBHOOK_PAGES_PER_RUN", 2)
    late = [feed.build_event("chat.started", "2026-12-05T09:50:00+00:00", _conv(f"c{i}", i), {}) for i in range(5)]

    async def read_late(pos, sent):
        return [e for e in late if e["id"] not in sent]

    async def forward(*a, **k):
        raise AssertionError("the cursor must not move while late events wait")

    posted = []

    async def post(url, secret, evs):
        posted.append([e["id"] for e in evs])
        return None

    monkeypatch.setattr(feed, "read_late", read_late)
    monkeypatch.setattr(feed, "read_events", forward)
    monkeypatch.setattr(feed, "_post", post)
    out = await feed.run_marketing_webhook()
    assert out == {"state": "late_backlog", "sent": 4} and redis.value == stored
    assert posted == [["chat.started:0", "chat.started:1"], ["chat.started:2", "chat.started:3"]]

    # Next run: the one left goes, then the forward read (nothing new) runs as usual.
    async def nothing(pos, kinds, limit, now=None):
        return [], pos, False

    monkeypatch.setattr(feed, "read_events", nothing)
    out = await feed.run_marketing_webhook()
    assert out == {"state": "sent", "sent": 1} and posted[-1] == ["chat.started:4"]


@pytest.mark.asyncio
async def test_a_forward_write_never_overwrites_a_cursor_another_run_moved(monkeypatch):
    mine = feed.encode_cursor(feed.start_cursor("2026-12-05T10:00:00Z"))
    theirs = feed.encode_cursor(feed.start_cursor("2026-12-05T10:30:00Z"))

    class Moved(FakeRedis):
        async def get(self, key):
            v = self.value
            self.value = theirs          # the other run writes right after this one read
            return v

    redis = Moved(mine)
    _webhook_env(monkeypatch, redis)
    moved = feed.start_cursor("2026-12-05T10:00:01Z")

    async def read(pos, kinds, limit, now=None):
        return [feed.build_event("chat.started", "2026-12-05T10:00:01+00:00", _conv(), {})], moved, False

    async def post(url, secret, evs):
        return None

    monkeypatch.setattr(feed, "read_events", read)
    monkeypatch.setattr(feed, "_post", post)
    changed = feed.MARKETING_HEALTH["webhook_cursor_changed"]
    out = await feed.run_marketing_webhook()
    assert out["state"] == "cursor_changed" and redis.value == theirs and redis.sets == []
    assert feed.MARKETING_HEALTH["webhook_cursor_changed"] == changed + 1


@pytest.mark.asyncio
async def test_marketing_reads_try_the_decoy_filter_first(monkeypatch):
    """Even in the minute after a failed probe: a decoy must not reach a total or a posted event."""
    from app.db import supabase as sb
    monkeypatch.setattr(sb, "_decoy_column_readable", lambda table: False)
    seen = []

    async def read(hide, drop):
        seen.append(hide)
        return []

    assert await sb._marketing_read("conversations", read) == []
    assert seen == [True]


@pytest.mark.asyncio
async def test_one_webhook_run_at_a_time(monkeypatch):
    """CodeRabbit #315: a run whose replay post failed and a run moving the cursor past it cannot interleave."""
    redis = FakeRedis(feed.encode_cursor(feed.start_cursor("2026-12-05T10:00:00Z")))
    _webhook_env(monkeypatch, redis)
    redis.locks[feed.WEBHOOK_LOCK_KEY] = "other process"

    async def boom(*a, **k):
        raise AssertionError("a run without the lock reads nothing")

    monkeypatch.setattr(feed, "read_events", boom)
    busy = feed.MARKETING_HEALTH["webhook_busy"]
    assert await feed.run_marketing_webhook() == {"state": "busy"}
    assert feed.MARKETING_HEALTH["webhook_busy"] == busy + 1
    assert redis.locks[feed.WEBHOOK_LOCK_KEY] == "other process"       # not ours: left alone


@pytest.mark.asyncio
async def test_the_lock_is_released_after_a_run_even_a_failed_one(monkeypatch):
    redis = FakeRedis(feed.encode_cursor(feed.start_cursor("2026-12-05T10:00:00Z")))
    _webhook_env(monkeypatch, redis)

    async def nothing(pos, kinds, limit, now=None):
        return [], pos, False

    monkeypatch.setattr(feed, "read_events", nothing)
    assert (await feed.run_marketing_webhook())["state"] == "empty"
    assert feed.WEBHOOK_LOCK_KEY not in redis.locks

    async def fail(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(feed, "read_events", fail)
    assert (await feed.run_marketing_webhook())["state"] == "read_failed"
    assert feed.WEBHOOK_LOCK_KEY not in redis.locks                     # released on the way out


@pytest.mark.asyncio
async def test_a_run_that_outlived_its_lock_never_moves_the_cursor(monkeypatch):
    """CodeRabbit #315: B outlives its lock, A takes it and fails its post; B must not move the cursor past A's event."""
    mine = feed.encode_cursor(feed.start_cursor("2026-12-05T10:07:00Z"))
    redis = FakeRedis(mine)
    _webhook_env(monkeypatch, redis)

    async def read(pos, kinds, limit, now=None):
        redis.locks[feed.WEBHOOK_LOCK_KEY] = "process A"     # B's lock expired; A holds the lock now
        return [], feed.start_cursor("2026-12-05T10:10:01Z"), False

    monkeypatch.setattr(feed, "read_events", read)
    lost = feed.MARKETING_HEALTH["webhook_lock_lost"]
    assert (await feed.run_marketing_webhook())["state"] == "lock_lost"
    assert redis.value == mine and redis.sets == []                       # the cursor did not move
    assert redis.locks[feed.WEBHOOK_LOCK_KEY] == "process A"             # and A's lock was left alone
    assert feed.MARKETING_HEALTH["webhook_lock_lost"] == lost + 1


def test_a_doubly_encoded_address_is_caught_too():
    """CodeRabbit #315: "%2540" is "@" encoded twice."""
    conv = _conv("c", 1, page_url="https://bbc.example/flight/jane%2540example.com", utm_campaign="x%252B1%2520212%2520555%25200100")
    a = feed.attribution(conv)
    assert a["landing_path"] is None and a["campaign"] is None
    # The control: an ordinary encoded path still travels.
    conv.update(page_url="https://bbc.example/flights/new%20york")
    assert feed.attribution(conv)["landing_path"] == "/flights/new%20york"


def test_a_value_still_changing_after_the_decode_steps_travels_as_null():
    """CodeRabbit #315: "%252525252540" is "@" encoded six times, one more than the decodings checked."""
    assert feed._DECODE_STEPS == 5
    conv = _conv("c", 1, page_url="https://bbc.example/flight/jane%252525252540example.com")
    assert feed.attribution(conv)["landing_path"] is None
    # Harmless, but encoded six times: no tag or page of ours looks like that, so it does not travel either.
    conv.update(page_url="https://bbc.example/flights/new%252525252520york")
    assert feed.attribution(conv)["landing_path"] is None
    # The control: harmless and encoded five times, it still travels as it came.
    conv.update(page_url="https://bbc.example/flights/new%2525252520york")
    assert feed.attribution(conv)["landing_path"] == "/flights/new%2525252520york"


def test_a_referrer_given_as_an_ip_address_travels_as_null():
    """CodeRabbit #315: a referrer host that is an IP address could be the visitor's own."""
    for referrer in ("http://192.0.2.1/x", "https://[2001:db8::1]:8443/p?q=1", "http://203.0.113.7./", "http://[::1]/"):
        assert feed.referrer_host(referrer) is None, referrer
    # The control: host names travel, those that start with digits too.
    assert feed.referrer_host("https://www.kayak.com/s?x=1") == "www.kayak.com"
    assert feed.referrer_host("https://1password.com/") == "1password.com"


def test_an_ip_address_in_any_spelling_a_browser_reads_travels_as_null():
    """CodeRabbit #315: escaped, single-number, hex and octal spellings of 192.0.2.1 all reach the same address."""
    for referrer in ("http://%31%39%32.0.2.1/", "http://3221225985/", "http://0xC0.0.2.1/", "http://0300.0.2.1/",
                     "http://0xc0000201/", "http://192.0x00.2.1/", "http://example.123/",
                     "http://%2531%2539%2532.0.2.1/",    # escaped twice: no host name once read
                     "http://ex%20ample.com/", "http://ex%40ample.com/"):
        assert feed.referrer_host(referrer) is None, referrer
    # The control: names a browser reads as names travel, read the way it reads them.
    assert feed.referrer_host("https://%77ww.kayak.com/") == "www.kayak.com"
    assert feed.referrer_host("https://WWW.Kayak.COM./x") == "www.kayak.com"
    assert feed.referrer_host("https://my_sub.example.com/") == "my_sub.example.com"
    assert feed.referrer_host("https://0x.example.com/") == "0x.example.com"     # a number only as the last label


@pytest.mark.asyncio
async def test_sent_ids_stay_while_their_type_is_idle_and_go_once_it_moves_on():
    """CodeRabbit #315: an id scored by when it was sent aged out after two hours and an idle type posted it again."""
    redis = FakeRedis()
    pos = feed.start_cursor("2026-12-05T10:00:00Z")
    lead = feed.build_event("lead.in_crm", "2026-12-05T10:00:00+00:00", _conv("c", 7), {})
    chat = feed.build_event("chat.started", "2026-12-05T10:00:00+00:00", _conv("c", 7), {})
    await feed._remember(redis, [lead, chat], pos)
    # Hours later, no new lead: the lead cursor is where it was, so its id is still there for the replay to skip.
    assert await feed._sent_ids(redis, pos) == {lead["id"], chat["id"]}
    # The chats moved on two hours; the leads did not.
    later = {**pos, "chat.started": feed.start_cursor("2026-12-05T12:00:00Z")["chat.started"]}
    other = feed.build_event("chat.started", "2026-12-05T12:00:00+00:00", _conv("d", 8), {})
    await feed._remember(redis, [other], later)
    # The idle type keeps its own; the type that moved is trimmed by its own cursor, not held back by the idle one.
    assert set(redis.sent) == {lead["id"], other["id"]}
    assert await feed._sent_ids(redis, later) == {lead["id"], other["id"]}
    # The control: once the leads move on as well, their old id goes too.
    moved = feed.start_cursor("2026-12-05T12:00:00Z")
    newer = feed.build_event("lead.in_crm", "2026-12-05T12:00:00+00:00", _conv("d", 8), {})
    await feed._remember(redis, [newer], moved)
    assert set(redis.sent) == {other["id"], newer["id"]}


class _NoRecord(FakeRedis):
    """Redis answers the cursor, the lock and the reads, but refuses to record what was posted."""

    async def zadd(self, key, mapping):
        raise ConnectionError("OOM command not allowed")


@pytest.mark.asyncio
async def test_a_refused_record_is_counted_and_the_replay_posts_again(monkeypatch):
    """CodeRabbit #315: what the contract says happens when Redis refuses the sent record but answers the rest.
    The control, with the record kept, is test_the_webhook_posts_late_events_and_remembers_them."""
    redis = _NoRecord(feed.encode_cursor(feed.start_cursor("2026-12-05T10:10:00Z")))
    _webhook_env(monkeypatch, redis)
    late = [feed.build_event("lead.in_crm", "2026-12-05T10:05:00+00:00", _conv(n=77), {})]

    async def read_late(pos, sent):
        return [e for e in late if e["id"] not in sent]

    async def read(pos, kinds, limit, now=None):
        return [], pos, False

    posted = []

    async def post_ok(url, secret, evs):
        posted.append([e["id"] for e in evs])
        return None

    monkeypatch.setattr(feed, "read_late", read_late)
    monkeypatch.setattr(feed, "read_events", read)
    monkeypatch.setattr(feed, "_post", post_ok)
    failed = feed.MARKETING_HEALTH["webhook_redis_failed"]
    assert (await feed.run_marketing_webhook())["state"] == "sent"
    assert (await feed.run_marketing_webhook())["state"] == "sent"
    assert posted == [["lead.in_crm:77"], ["lead.in_crm:77"]]          # posted again; the receiver drops it by id
    assert feed.MARKETING_HEALTH["webhook_redis_failed"] == failed + 2


@pytest.mark.asyncio
async def test_a_refused_record_holds_a_late_backlog_until_it_is_kept(monkeypatch):
    """A backlog bigger than a run, with the record refused: each run posts the same first part and the cursor
    stays. The control, with the record kept, is test_a_late_backlog_bigger_than_a_run_keeps_the_cursor."""
    stored = feed.encode_cursor(feed.start_cursor("2026-12-05T10:00:00Z"))
    redis = _NoRecord(stored)
    _webhook_env(monkeypatch, redis)
    monkeypatch.setattr(feed, "WEBHOOK_BATCH", 2)
    monkeypatch.setattr(feed, "WEBHOOK_PAGES_PER_RUN", 1)
    late = [feed.build_event("chat.started", "2026-12-05T09:50:00+00:00", _conv(f"c{i}", i), {}) for i in range(3)]

    async def read_late(pos, sent):
        return [e for e in late if e["id"] not in sent]

    async def forward(*a, **k):
        raise AssertionError("the cursor must not move while late events wait")

    posted = []

    async def post(url, secret, evs):
        posted.append([e["id"] for e in evs])
        return None

    monkeypatch.setattr(feed, "read_late", read_late)
    monkeypatch.setattr(feed, "read_events", forward)
    monkeypatch.setattr(feed, "_post", post)
    for _ in range(2):
        assert await feed.run_marketing_webhook() == {"state": "late_backlog", "sent": 2}
    assert posted == [["chat.started:0", "chat.started:1"]] * 2 and redis.value == stored
