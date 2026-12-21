"""Public lists of hostile networks before the jails (FAIL2BAN_DROP_LIST; app/security/net_lists.py).

The network of the attack of 19 Dec 2026 had been on Spamhaus DROP for weeks. Here: what of somebody else's file is
believed, when the list in use changes and when it does not, and what the guard does with a listed address in the
shadow, with the switch on, and with it off. The documentation ranges are among the ranges no list may name, so the
listed networks here are ones that were on DROP on 20 Dec 2026 (223.254.0.0/16, 223.169.0.0/16) and an IPv6 network
that stands in; the address that is on no list is a documentation one (203.0.113.9).
"""

import asyncio
import json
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
from app.infra import redis_client
from app.security import ban_guard, ban_store, client_ip, net_lists
from config.settings import settings

BROWSER = {"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/159.0", "accept-language": "en-US,en;q=0.9"}

HEALTH = net_lists.LISTS_HEALTH
LISTED, OTHER, CLEAN = "223.254.7.7", "223.169.2.9", "203.0.113.9"
V4 = ('{"cidr":"223.254.7.0/24","sblid":"SBL1","rir":"ripencc"}\n'
      '{"cidr":"223.169.9.0/25","sblid":"SBL2","rir":"arin"}\n'
      '{"type":"metadata","timestamp":1766188800,"size":2,"records":2}\n')
V6 = '{"cidr":"2a01:db8::/32","sblid":"SBL3","rir":"ripencc"}\n'


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for module in (flags, ban_guard, ban_store, client_ip, net_lists):
        module._reset_for_tests()
    monkeypatch.setattr(ban_guard, "record_ban_row", AsyncMock())
    monkeypatch.setattr("app.services.email.send_ops_alert_email", AsyncMock(return_value=True))
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "true")
    yield
    for module in (flags, ban_guard, ban_store, net_lists):
        module._reset_for_tests()


class Answers:
    """The app behind the guard: every request gets 200."""

    calls = 0

    async def __call__(self, scope, receive, send):
        self.calls += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


def guard():
    app = Answers()
    return ban_guard.BanGuardMiddleware(app), app


async def ask(mw, path, ip, headers=None, method="GET") -> int:
    sent = []

    async def send(m):
        sent.append(m)

    async def receive():
        return {"type": "http.request", "body": b""}

    scope = {"type": "http", "path": path, "method": method, "client": (ip, 1),
             "headers": [(k.encode(), v.encode()) for k, v in (BROWSER if headers is None else headers).items()]}
    await mw(scope, receive, send)
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


@pytest.fixture
def secret(monkeypatch):
    # Built at run time: a made-up value written out here reads as a key to the secret scanner.
    monkeypatch.setattr(settings, "jwt_secret", "-".join(["made", "up", "for", "these", "tests"] * 2))


def token() -> str:
    exp = datetime.now(timezone.utc) + timedelta(hours=1)
    return _jwt.encode({"sub": "u1", "role": "sales", "exp": exp}, settings.jwt_secret, "HS256")


def switch(monkeypatch, word):
    monkeypatch.setenv("FAIL2BAN_DROP_LIST", word)
    flags._reset_for_tests()


def use(*cidrs, at=None):
    """Put these networks in use, as a download at `at` (now) would."""
    nets, _ = net_lists.parse("\n".join(cidrs))
    net_lists._install(net_lists.build(nets), time.time() if at is None else at, "download")


@pytest.fixture
def downloads(monkeypatch):
    """What each list's address answers: text, or an exception to raise. `asked`: the addresses downloaded."""
    pages = {net_lists.DEFAULT_URLS[0]: V4, net_lists.DEFAULT_URLS[1]: V6}
    asked = []

    async def download(url):
        asked.append(url)
        if isinstance(pages[url], Exception):
            raise pages[url]
        return pages[url]

    monkeypatch.setattr(net_lists, "_download", download)
    download.pages, download.asked = pages, asked
    return download


class Redis:
    """Enough of Redis to keep the list; `down` makes every call fail."""

    def __init__(self):
        self.kept, self.ttl, self.down = {}, {}, False

    async def set(self, key, value, ex=None):
        if self.down:
            raise ConnectionError("redis is down")
        self.kept[key], self.ttl[key] = value, ex

    async def get(self, key):
        if self.down:
            raise ConnectionError("redis is down")
        return self.kept.get(key)


@pytest.fixture
def redis(monkeypatch):
    fake = Redis()
    monkeypatch.setattr(settings, "redis_url", "redis://cache.test:6379/0")
    redis_client.set_client_for_tests(fake)
    return fake


# ── the switch ────────────────────────────────────────────────────


@pytest.mark.parametrize("value,mode", [(None, "shadow"), ("on", "on"), (" ON", "on"), ("off", "off"),
                                         ("shadow", "shadow"), ("enabled", "shadow"), ("", "shadow")])
def test_the_switch_reads_three_words_and_a_typo_is_the_shadow(monkeypatch, value, mode):
    if value is not None:
        monkeypatch.setenv("FAIL2BAN_DROP_LIST", value)
    flags._reset_for_tests()
    assert net_lists.mode() == mode and HEALTH["mode"] == mode


def test_the_lists_are_spamhaus_drop_unless_others_are_named_and_only_https_ones(monkeypatch, caplog):
    assert net_lists.urls() == net_lists.DEFAULT_URLS
    assert all(u.startswith("https://www.spamhaus.org/drop/") for u in net_lists.DEFAULT_URLS)
    monkeypatch.setenv("FAIL2BAN_DROP_URLS", "https://lists.example.org/a.txt, http://lists.example.org/b.txt")
    with caplog.at_level("ERROR", logger="app.security.net_lists"):
        assert net_lists.urls() == ("https://lists.example.org/a.txt",)
        assert net_lists.urls() == ("https://lists.example.org/a.txt",)
    assert sum("not https" in r.getMessage() for r in caplog.records) == 1, "said once, not at every download"


def test_a_value_without_any_https_address_keeps_the_default_lists(monkeypatch):
    monkeypatch.setenv("FAIL2BAN_DROP_URLS", "http://lists.example.org/b.txt ftp://x.example.org/c")
    assert net_lists.urls() == net_lists.DEFAULT_URLS


# ── what of the file is believed ──────────────────────────────────


def test_the_json_lines_of_drop_are_read_and_its_note_about_itself_is_no_entry():
    nets, rejected = net_lists.parse(V4)
    assert [str(n) for n in nets] == ["223.254.7.0/24", "223.169.9.0/25"] and rejected == 0


def test_a_plain_text_list_is_read_too_with_its_comments():
    nets, rejected = net_lists.parse("; Spamhaus DROP\n# another note\n223.254.7.0/24 ; SBL1\n\n223.169.9.0/25#x\n")
    assert [str(n) for n in nets] == ["223.254.7.0/24", "223.169.9.0/25"] and rejected == 0


@pytest.mark.parametrize("line", [
    '{"cidr":"0.0.0.0/0"}', '{"cidr":"64.0.0.0/2"}', '{"cidr":"42.0.0.0/7"}',          # wider than /8
    '{"cidr":"10.1.0.0/16"}', '{"cidr":"172.16.5.0/24"}', '{"cidr":"192.168.0.0/16"}',  # private
    '{"cidr":"127.0.0.0/8"}', '{"cidr":"100.64.0.0/10"}', '{"cidr":"169.254.1.0/24"}',  # local
    '{"cidr":"172.0.0.0/8"}',                                                          # holds a private range
    '{"cidr":"192.0.2.0/24"}', '{"cidr":"198.51.100.0/24"}', '{"cidr":"203.0.113.128/25"}',  # documentation
    '{"cidr":"198.18.0.0/15"}', '{"cidr":"192.0.0.0/24"}', '{"cidr":"192.88.99.0/24"}', '{"cidr":"240.0.0.0/8"}',
    '{"cidr":"2001:db8::/32"}', '{"cidr":"2001:db8:5::/48"}', '{"cidr":"2002:c633:6400::/40"}', '{"cidr":"2001::/32"}',
    '{"cidr":"64:ff9b::/96"}', '{"cidr":"100::/64"}', '{"cidr":"3fff::/20"}', '{"cidr":"ff02::/16"}',
    '{"cidr":"64:ff9b:1::/48"}', '{"cidr":"5f00:1::/32"}',
    '{"cidr":"2000::/3"}', '{"cidr":"fd00::/8"}', '{"cidr":"fe80::/64"}', '{"cidr":"::1/128"}',
    '{"cidr":"not a network"}', '{"cidr":null}', '{"cidr":"223.254.7.0/33"}', '{broken', "words here",
])
def test_an_entry_too_wide_reserved_or_no_network_is_left_out_and_counted(line):
    nets, rejected = net_lists.parse(line + "\n" + V4)
    assert [str(n) for n in nets] == ["223.254.7.0/24", "223.169.9.0/25"] and rejected == 1


def test_the_widest_networks_still_believed_are_a_slash_8_and_a_slash_19():
    nets, rejected = net_lists.parse('{"cidr":"42.0.0.0/8"}\n{"cidr":"2a01:e000::/19"}\n')
    assert len(nets) == 2 and rejected == 0


def test_lists_that_would_refuse_too_much_of_the_internet_are_not_built():
    many = [f"{a}.0.0.0/8" for a in range(40, 48)]                 # 8 × 2^24 = 2^27: the most allowed
    nets, _ = net_lists.parse("\n".join(many))
    assert len(net_lists.build(nets)[4][0]) == 1, "eight neighbours are one network once merged"
    nets, _ = net_lists.parse("\n".join(many + ["223.254.7.0/24"]))
    with pytest.raises(net_lists.ListRefused):
        net_lists.build(nets)


def test_lists_with_too_many_networks_are_not_built(monkeypatch):
    monkeypatch.setattr(net_lists, "MAX_NETWORKS", 2)
    nets, _ = net_lists.parse("223.254.7.0/24\n223.169.9.0/25\n")
    assert net_lists.build(nets)[4][0]
    nets, _ = net_lists.parse("223.254.7.0/24\n223.169.9.0/25\n223.169.2.0/24\n")
    with pytest.raises(net_lists.ListRefused):
        net_lists.build(nets)


# ── is this address listed ────────────────────────────────────────


def test_an_address_is_listed_from_the_first_to_the_last_of_its_network_and_not_beside_it():
    use("223.254.7.0/24", "223.169.9.0/25", "2a01:db8::/32")
    for ip in ("223.254.7.0", "223.254.7.7", "223.254.7.255", "223.169.9.127", "::ffff:223.254.7.7",
               "2a01:db8::1", "2a01:db8:ffff:ffff:ffff:ffff:ffff:ffff"):
        assert net_lists.listed(ip), ip
    for ip in ("223.254.6.255", "223.254.8.0", "223.169.9.128", "223.169.8.255", "2a01:db7::1", "2a01:db9::",
               "0.0.0.1", "255.255.255.255", "", "unknown", "223.254.7.7:443"):
        assert not net_lists.listed(ip), ip


def test_networks_that_overlap_or_touch_are_one_and_the_addresses_between_two_are_not_listed():
    use("223.254.7.0/25", "223.254.7.128/25", "223.254.7.64/26", "223.169.2.0/24")
    assert HEALTH["networks"] == 2
    assert net_lists.listed("223.254.7.200") and net_lists.listed("223.169.2.1")
    assert not net_lists.listed("200.0.0.1")


def test_nothing_is_listed_while_there_is_no_list():
    assert not net_lists.listed(LISTED) and HEALTH["networks"] == 0 and HEALTH["loaded_at"] is None


def test_a_list_older_than_a_week_is_dropped_and_nothing_is_refused_by_it(caplog):
    now = time.time()
    use("223.254.7.0/24", at=now - net_lists.MAX_AGE_S + 60)
    assert net_lists.listed(LISTED, now) and HEALTH["stale_dropped"] == 0
    with caplog.at_level("ERROR", logger="app.security.net_lists"):
        assert not net_lists.listed(LISTED, now + 120)
        assert not net_lists.listed(LISTED, now + 240)
    assert HEALTH["stale_dropped"] == 1 and HEALTH["networks"] == 0 and HEALTH["loaded_at"] is None
    assert sum("dropped" in r.getMessage() for r in caplog.records) == 1


# ── the download ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_download_puts_both_lists_in_use_and_keeps_them_in_redis(downloads, redis):
    now = time.time()
    assert await net_lists.refresh(now) is True
    assert downloads.asked == list(net_lists.DEFAULT_URLS)
    assert net_lists.listed(LISTED) and net_lists.listed("2a01:db8::5") and not net_lists.listed(CLEAN)
    assert {k: HEALTH[k] for k in ("networks", "source", "downloads", "download_failures", "loaded_at")} == {
        "networks": 3, "source": "download", "downloads": 1, "download_failures": 0, "loaded_at": int(now)}
    kept = json.loads(redis.kept[net_lists._KEY])
    assert kept["at"] == now and sorted(kept["nets"]) == ["223.169.9.0/25", "223.254.7.0/24", "2a01:db8::/32"]
    assert redis.ttl[net_lists._KEY] == net_lists.MAX_AGE_S


@pytest.mark.asyncio
async def test_the_entries_left_out_of_the_last_download_are_counted(downloads):
    downloads.pages[net_lists.DEFAULT_URLS[0]] = V4 + '{"cidr":"10.0.0.0/8"}\n{"cidr":"0.0.0.0/0"}\n'
    assert await net_lists.refresh() is True and HEALTH["entries_rejected"] == 2
    downloads.pages[net_lists.DEFAULT_URLS[0]] = V4
    assert await net_lists.refresh() is True and HEALTH["entries_rejected"] == 0, "of the last download, not a sum"


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [ConnectionError("no route"), "", '{"type":"metadata"}\n',
                                    '{"cidr":"10.0.0.0/8"}\n'])
async def test_a_download_that_fails_or_is_empty_leaves_the_last_list_in_use(downloads, redis, broken):
    assert await net_lists.refresh(1000.0 + time.time()) is True
    was = redis.kept[net_lists._KEY]
    downloads.pages[net_lists.DEFAULT_URLS[1]] = broken            # the second list: the first one came good
    downloads.pages[net_lists.DEFAULT_URLS[0]] = V4.replace("223.254.7.0/24", "223.169.2.0/24")
    assert await net_lists.refresh() is False
    assert net_lists.listed(LISTED) and not net_lists.listed(OTHER), "half a download is not put in use"
    assert HEALTH["download_failures"] == 1 and HEALTH["downloads"] == 1 and redis.kept[net_lists._KEY] == was


@pytest.mark.asyncio
async def test_downloaded_lists_that_are_refused_leave_the_last_list_in_use_and_are_counted_apart(downloads):
    assert await net_lists.refresh() is True
    downloads.pages[net_lists.DEFAULT_URLS[0]] = "\n".join(f"{a}.0.0.0/8" for a in range(40, 49))
    assert await net_lists.refresh() is False
    assert HEALTH["lists_rejected"] == 1 and HEALTH["download_failures"] == 0
    assert net_lists.listed(LISTED) and not net_lists.listed("44.1.2.3")


@pytest.mark.asyncio
async def test_a_redis_that_does_not_keep_the_list_does_not_undo_the_download(downloads, redis):
    redis.down = True
    assert await net_lists.refresh() is True
    assert net_lists.listed(LISTED) and HEALTH["snapshot_errors"] == 1 and HEALTH["downloads"] == 1


@pytest.mark.asyncio
async def test_without_redis_a_download_is_in_use_all_the_same(downloads):
    assert await net_lists.refresh() is True and net_lists.listed(LISTED) and HEALTH["snapshot_errors"] == 0


# ── the copy in Redis ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_start_reads_the_list_from_redis_with_the_time_it_was_downloaded(downloads, redis):
    then = time.time() - 3600
    await net_lists.refresh(then)
    net_lists._reset_for_tests()                                   # a deploy: the process starts with nothing
    assert await net_lists.load_snapshot() is True
    assert net_lists.listed(LISTED) and HEALTH["source"] == "redis" and HEALTH["loaded_at"] == int(then)
    assert HEALTH["downloads"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kept,errors", [
    (None, 0),                                                                        # nothing kept
    (json.dumps({"at": 1.0, "nets": ["223.254.7.0/24"]}), 0),                        # too old
    (json.dumps({"at": 9e12, "nets": ["223.254.7.0/24"]}), 0),                       # from the future
    (json.dumps({"at": "now", "nets": ["223.254.7.0/24"]}), 1),
    (json.dumps({"nets": ["223.254.7.0/24"]}), 1),
    (json.dumps(["223.254.7.0/24"]), 1),
    ("{not json", 1),
])
async def test_a_copy_that_is_missing_old_or_unreadable_is_not_put_in_use(redis, kept, errors):
    if kept is not None:
        redis.kept[net_lists._KEY] = kept
    assert await net_lists.load_snapshot() is False
    assert not net_lists.listed(LISTED) and HEALTH["snapshot_errors"] == errors and HEALTH["networks"] == 0


@pytest.mark.asyncio
async def test_a_copy_in_redis_goes_through_the_same_checks_as_a_download(redis):
    now = time.time()
    redis.kept[net_lists._KEY] = json.dumps({"at": now, "nets": ["10.0.0.0/8", "0.0.0.0/0", "223.254.7.0/24"]})
    assert await net_lists.load_snapshot(now) is True
    assert net_lists.listed(LISTED) and not net_lists.listed("10.1.2.3") and not net_lists.listed(CLEAN)
    redis.kept[net_lists._KEY] = json.dumps({"at": now, "nets": [f"{a}.0.0.0/8" for a in range(40, 49)]})
    net_lists._reset_for_tests()
    assert await net_lists.load_snapshot(now) is False and HEALTH["snapshot_errors"] == 1
    assert not net_lists.listed("44.1.2.3")


@pytest.mark.asyncio
async def test_a_redis_that_does_not_answer_at_the_start_is_counted_and_nothing_is_in_use(redis):
    redis.down = True
    assert await net_lists.load_snapshot() is False and HEALTH["snapshot_errors"] == 1


# ── the background task's look ────────────────────────────────────


@pytest.mark.asyncio
async def test_with_the_switch_off_nothing_is_read_or_downloaded(monkeypatch, downloads, redis):
    redis.kept[net_lists._KEY] = json.dumps({"at": time.time(), "nets": ["223.254.7.0/24"]})
    switch(monkeypatch, "off")
    await net_lists.tick()
    assert downloads.asked == [] and not net_lists.listed(LISTED)


@pytest.mark.asyncio
async def test_a_fresh_copy_in_redis_spares_the_download(downloads, redis):
    now = time.time()
    redis.kept[net_lists._KEY] = json.dumps({"at": now - 3600, "nets": ["223.254.7.0/24"]})
    await net_lists.tick(now)
    assert downloads.asked == [] and net_lists.listed(LISTED) and HEALTH["source"] == "redis"


@pytest.mark.asyncio
async def test_a_copy_a_day_old_is_used_until_the_download_that_is_due_replaces_it(downloads, redis):
    now = time.time()
    redis.kept[net_lists._KEY] = json.dumps({"at": now - net_lists.REFRESH_S - 1, "nets": ["223.169.2.0/24"]})
    downloads.pages[net_lists.DEFAULT_URLS[0]] = ConnectionError("no route")
    await net_lists.tick(now)
    assert net_lists.listed(OTHER) and HEALTH["source"] == "redis", "the old copy holds while the download fails"
    downloads.pages[net_lists.DEFAULT_URLS[0]] = V4
    await net_lists.tick(now + net_lists.RETRY_S + 1)
    assert net_lists.listed(LISTED) and not net_lists.listed(OTHER) and HEALTH["source"] == "download"


@pytest.mark.asyncio
async def test_a_good_download_is_repeated_after_a_day_and_a_failed_one_after_an_hour(downloads):
    now = time.time()
    await net_lists.tick(now)
    await net_lists.tick(now + net_lists.REFRESH_S - 60)
    assert len(downloads.asked) == 2, "one download of the two lists in the first day"
    downloads.pages[net_lists.DEFAULT_URLS[0]] = ConnectionError("no route")
    await net_lists.tick(now + net_lists.REFRESH_S + 1)
    await net_lists.tick(now + net_lists.REFRESH_S + net_lists.RETRY_S - 60)
    assert len(downloads.asked) == 3 and HEALTH["download_failures"] == 1, "failed once: not asked again in the hour"
    await net_lists.tick(now + net_lists.REFRESH_S + net_lists.RETRY_S + 2)
    assert len(downloads.asked) == 4 and HEALTH["download_failures"] == 2


@pytest.mark.asyncio
async def test_switched_off_between_two_lists_the_second_is_not_downloaded_and_nothing_is_waited_out(
        monkeypatch, downloads):
    now = time.time()
    use("223.169.2.0/24", at=now - net_lists.REFRESH_S - 1)        # in use, and a download is due
    first = downloads.pages[net_lists.DEFAULT_URLS[0]]

    async def download(url):
        downloads.asked.append(url)
        switch(monkeypatch, "off")                                 # somebody switches it off while the first comes
        return first

    monkeypatch.setattr(net_lists, "_download", download)
    await net_lists.tick(now)
    assert downloads.asked == [net_lists.DEFAULT_URLS[0]], "the second list is not asked for"
    assert net_lists.listed(OTHER) and not net_lists.listed(LISTED), "the list in use stays"
    assert HEALTH["download_failures"] == 0 == HEALTH["downloads"], "stopped, not failed"
    switch(monkeypatch, "shadow")
    monkeypatch.setattr(net_lists, "_download", downloads)
    await net_lists.tick(now + 1)
    assert net_lists.listed(LISTED) and HEALTH["downloads"] == 1, "back on: downloaded at the next look, no hour waited"


@pytest.mark.asyncio
async def test_switched_off_while_the_last_list_comes_what_came_is_neither_put_in_use_nor_kept(
        monkeypatch, downloads, redis):
    now = time.time()
    await net_lists.refresh(now - net_lists.REFRESH_S - 1)         # in use and kept, and a download is due
    was = redis.kept[net_lists._KEY]
    pages = {net_lists.DEFAULT_URLS[0]: V4.replace("223.254.7.0/24", "223.169.2.0/24"), net_lists.DEFAULT_URLS[1]: V6}
    asked = []

    async def download(url):
        asked.append(url)
        if url == net_lists.DEFAULT_URLS[1]:
            switch(monkeypatch, "off")                             # while the last one comes
        return pages[url]

    monkeypatch.setattr(net_lists, "_download", download)
    await net_lists.tick(now)
    assert asked == list(net_lists.DEFAULT_URLS), "both were asked for: the switch went off during the second"
    assert net_lists.listed(LISTED) and not net_lists.listed(OTHER), "the list in use stays"
    assert redis.kept[net_lists._KEY] == was and HEALTH["downloads"] == 1 and HEALTH["download_failures"] == 0


@pytest.mark.asyncio
async def test_a_deploy_knows_the_listed_networks_at_once_and_only_the_download_waits(monkeypatch, redis):
    redis.kept[net_lists._KEY] = json.dumps({"at": time.time() - 60, "nets": ["223.254.7.0/24"]})
    known_at_first_sleep = []

    async def sleep(seconds):
        known_at_first_sleep.append((seconds, net_lists.listed(LISTED), HEALTH["source"]))
        raise asyncio.CancelledError()

    monkeypatch.setattr(net_lists.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await net_lists._refresh_forever()
    assert known_at_first_sleep == [(net_lists.FIRST_AFTER_S, True, "redis")]


@pytest.mark.asyncio
async def test_with_the_switch_off_a_deploy_does_not_read_the_copy(monkeypatch, redis):
    redis.kept[net_lists._KEY] = json.dumps({"at": time.time() - 60, "nets": ["223.254.7.0/24"]})
    switch(monkeypatch, "off")

    async def sleep(seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr(net_lists.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await net_lists._refresh_forever()
    assert not net_lists.listed(LISTED) and HEALTH["source"] is None


@pytest.mark.asyncio
async def test_a_first_read_that_breaks_is_counted_and_the_task_goes_on(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        raise asyncio.CancelledError()

    monkeypatch.setattr(net_lists.asyncio, "sleep", sleep)
    monkeypatch.setattr(net_lists, "load_snapshot", AsyncMock(side_effect=RuntimeError("broke")))
    with pytest.raises(asyncio.CancelledError):
        await net_lists._refresh_forever()
    assert waits == [net_lists.FIRST_AFTER_S] and HEALTH["snapshot_errors"] == 1


@pytest.mark.asyncio
async def test_the_task_waits_before_its_first_look_and_survives_a_look_that_breaks(monkeypatch):
    waits, looks = [], []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 4:
            raise asyncio.CancelledError()

    async def tick():
        looks.append(len(waits))
        if len(looks) == 1:
            raise RuntimeError("broke")

    monkeypatch.setattr(net_lists.asyncio, "sleep", sleep)
    monkeypatch.setattr(net_lists, "tick", tick)
    with pytest.raises(asyncio.CancelledError):
        await net_lists._refresh_forever()
    assert waits == [net_lists.FIRST_AFTER_S, net_lists.TICK_S, net_lists.TICK_S, net_lists.TICK_S]
    assert looks == [1, 2, 3] and HEALTH["download_failures"] == 1, "the look that broke is counted, the next ones run"


# ── the guard ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_in_the_shadow_a_listed_address_is_counted_and_let_through(caplog):
    use("223.254.7.0/24")
    mw, app = guard()
    with caplog.at_level("WARNING", logger="app.security.net_lists"):
        assert await ask(mw, "/api/chat/config", ip=LISTED) == 200
        assert await ask(mw, "/api/chat/config", ip=LISTED) == 200
    assert HEALTH["would_refuse"] == 2 and HEALTH["refused"] == 0 and app.calls == 2
    assert sum("listed network" in r.getMessage() for r in caplog.records) == 1, "its address is logged once"


@pytest.mark.asyncio
async def test_with_the_switch_on_a_listed_address_is_refused_at_its_first_request_and_others_are_not(monkeypatch):
    use("223.254.7.0/24")
    switch(monkeypatch, "on")
    mw, app = guard()
    assert await ask(mw, "/api/chat/config", ip=LISTED) == 403
    assert await ask(mw, "/", ip=LISTED, method="POST") == 403
    assert await ask(mw, "/api/chat/config", ip=CLEAN) == 200
    assert HEALTH["refused"] == 2 and HEALTH["would_refuse"] == 0 and app.calls == 1
    assert ban_guard.FAIL2BAN_HEALTH["banned"] == 0, "refused by the list: nobody is banned, no row, no email"


@pytest.mark.asyncio
async def test_with_the_switch_on_but_the_jails_in_their_shadow_nobody_is_refused(monkeypatch):
    use("223.254.7.0/24")
    switch(monkeypatch, "on")
    monkeypatch.setenv("FAIL2BAN_ENFORCE", "false")
    mw, app = guard()
    assert await ask(mw, "/api/chat/config", ip=LISTED) == 200
    assert HEALTH["would_refuse"] == 1 and HEALTH["refused"] == 0


@pytest.mark.asyncio
async def test_with_the_switch_off_a_listed_address_is_neither_refused_nor_counted(monkeypatch):
    use("223.254.7.0/24")
    switch(monkeypatch, "off")
    mw, app = guard()
    assert await ask(mw, "/api/chat/config", ip=LISTED) == 200
    assert HEALTH["would_refuse"] == 0 == HEALTH["refused"]


@pytest.mark.asyncio
async def test_an_address_named_in_the_forwarded_header_is_read_like_the_peer_s(monkeypatch):
    use("223.254.7.0/24")
    switch(monkeypatch, "on")
    mw, app = guard()
    assert await ask(mw, "/api/chat/config", ip=CLEAN, headers={**BROWSER, "x-forwarded-for": LISTED}) == 403
    assert await ask(mw, "/api/chat/config", ip=CLEAN, headers={**BROWSER, "x-forwarded-for": "203.0.113.50"}) == 200
    # ... and the peer's like the header's: a clean entry written in the header walks no listed peer past the list.
    assert await ask(mw, "/api/chat/config", ip=LISTED, headers={**BROWSER, "x-forwarded-for": "203.0.113.50"}) == 403
    assert HEALTH["refused"] == 2


@pytest.mark.asyncio
async def test_an_ignored_address_named_beside_another_one_is_not_what_refuses_the_request(monkeypatch):
    use("223.254.7.0/24")
    switch(monkeypatch, "on")
    monkeypatch.setattr(settings, "ban_ignore_ips", LISTED)
    mw, app = guard()
    assert await ask(mw, "/api/chat/config", ip=CLEAN, headers={**BROWSER, "x-forwarded-for": LISTED}) == 200
    assert await ask(mw, "/api/chat/config", ip=LISTED, headers={**BROWSER, "x-forwarded-for": CLEAN}) == 200
    assert await ask(mw, "/api/chat/config", ip=CLEAN, headers={**BROWSER, "x-forwarded-for": "223.254.7.8"}) == 403


@pytest.mark.asyncio
async def test_the_list_never_reaches_an_ignored_address_a_signed_in_operator_or_an_excluded_path(monkeypatch, secret):
    use("223.254.7.0/24")
    switch(monkeypatch, "on")
    mw, app = guard()
    for path in ("/health", "/health/detail", "/api/cron/sweep", "/api/integration/whatsapp/webhook"):
        assert await ask(mw, path, ip=LISTED) == 200, path
    assert await ask(mw, "/api/chat/config", ip=LISTED, method="OPTIONS") == 200
    signed_in = {**BROWSER, "authorization": f"Bearer {token()}"}
    assert await ask(mw, "/api/conversations", ip=LISTED, headers=signed_in) == 200
    assert await ask(mw, "/api/conversations", ip=LISTED, headers={**BROWSER, "authorization": "Bearer x.y.z"}) == 403
    monkeypatch.setattr(settings, "ban_ignore_ips", LISTED)
    assert await ask(mw, "/api/chat/config", ip=LISTED) == 200
    assert HEALTH["refused"] == 1 and HEALTH["would_refuse"] == 0


@pytest.mark.asyncio
async def test_a_network_of_blocked_networks_is_refused_whatever_the_list_s_switch_says(monkeypatch):
    switch(monkeypatch, "off")
    mw, app = guard()
    assert await ask(mw, "/api/chat/config", ip="92.118.39.37") == 403
    assert ban_guard.FAIL2BAN_HEALTH["network_blocked"] == 1 and HEALTH["refused"] == 0


# ── /health ───────────────────────────────────────────────────────


def test_health_shows_the_list_under_fail2ban():
    import inspect

    from app.api import health

    assert inspect.getsource(health).count('"net_lists": dict(LISTS_HEALTH)') == 2, "both health answers"
    assert set(HEALTH) == {"mode", "networks", "loaded_at", "source", "downloads", "download_failures",
                           "entries_rejected", "lists_rejected", "stale_dropped", "snapshot_errors",
                           "would_refuse", "refused"}
