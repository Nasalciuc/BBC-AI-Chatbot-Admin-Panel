"""Public lists of hostile networks, read before every jail (FAIL2BAN_DROP_LIST; the attack of 19 Dec 2026).

92.118.39.0/24, the network of that attack, had been on Spamhaus DROP for weeks: networks hijacked or leased to
criminals, from which no visitor and no operator comes. The jails need an address to misbehave before they ban it;
a list refuses it at its first request.

  * FAIL2BAN_DROP_LIST = "shadow" (default) | "on" | "off". In the shadow a listed address is counted
    (/health/detail → fail2ban.net_lists.would_refuse) and let through; "on" refuses it, and only while
    FAIL2BAN_ENFORCE is on too. "off" neither downloads nor reads. A word it does not know is the shadow.
  * FAIL2BAN_DROP_URLS: the lists (https only; spaces or commas between them). Default: Spamhaus DROP, IPv4 and IPv6.
    One network per line, as JSON ({"cidr": "1.2.3.0/24", ...}) or as plain text ("1.2.3.0/24 ; note").

The list is somebody else's file, so it is not believed whole:
  * a network wider than /8 (IPv6: /19), or one that touches a private, local, documentation or otherwise
    special-purpose range (_NEVER), is left out;
  * a list that would refuse more than 1/32 of the IPv4 internet, or holds more than MAX_NETWORKS, is not used;
  * a download that fails, or in which one list is empty, changes nothing: the last good list stays;
  * a list older than MAX_AGE_S is dropped (networks leave DROP when they are returned to honest owners), and
    from then on nothing is refused by it: fail open, counted (stale_dropped).

Downloaded once a day by one background task, a minute after the start; kept in Redis so that a deploy reads it
from there instead of downloading again. Never downloaded on a request.
"""

from __future__ import annotations

import asyncio
import bisect
import ipaddress
import json
import logging
import re
import time
from typing import Any, Optional

from app.flags import flag

logger = logging.getLogger(__name__)

DEFAULT_URLS = ("https://www.spamhaus.org/drop/drop_v4.json", "https://www.spamhaus.org/drop/drop_v6.json")
REFRESH_S = 24 * 3600          # a good list is downloaded again after a day
RETRY_S = 3600                 # a failed download is tried again after an hour
FIRST_AFTER_S = 60.0           # the first look, after the start
TICK_S = 300.0                 # how often the task looks whether a download is due (the switch may have changed)
MAX_AGE_S = 7 * 24 * 3600      # a list older than this is not used
MAX_BYTES = 4 * 1024 * 1024    # of one downloaded list
MAX_NETWORKS = 20_000
FETCH_TIMEOUT_S = 15.0
# A network wider than this in somebody else's file is a mistake or an attack on the list: left out.
_MIN_PREFIX = {4: 8, 6: 19}
# All the IPv4 networks of the lists together may cover this many addresses (1/32 of the IPv4 internet); DROP covers
# a fraction of that. A list past it would refuse visitors: not used.
MAX_V4_ADDRESSES = 2 ** 27
_KEY = "f2b:netlist:drop"
_MODES = ("off", "shadow", "on")
# Ranges no public list may name: this deployment's own networks and the ones that are nobody's on the internet
# (IANA's special-purpose registries: private, shared, loopback, link-local, protocol assignments, documentation,
# benchmarking, relays and translation, multicast, reserved).
_NEVER = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/3",
    "::/8", "100::/64", "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20", "5f00::/16",   # ::/8 holds 64:ff9b::
    "fc00::/7", "fe80::/10", "ff00::/8",
))

LISTS_HEALTH: dict[str, Any] = {
    "mode": "shadow",          # FAIL2BAN_DROP_LIST as last read: off | shadow | on
    "networks": 0,             # networks in use now
    "loaded_at": None,         # when the list in use was downloaded (unix time)
    "source": None,            # where it came from: "download" | "redis"
    "downloads": 0,            # good downloads
    "download_failures": 0,    # downloads that failed or brought an empty list: the last good list stays
    "entries_rejected": 0,     # lines of the last download that are no network, too wide, or a reserved range
    "lists_rejected": 0,       # whole lists not used: too many networks, or too much of the internet
    "stale_dropped": 0,        # times a list grew older than MAX_AGE_S and was dropped: nothing refused by it since
    "snapshot_errors": 0,      # the copy in Redis could not be written or read (the list in use is not touched)
    "would_refuse": 0,         # requests from a listed network, let through (the shadow)
    "refused": 0,              # requests from a listed network, refused
}

# The list in use: per IP version the first and the last address of every (merged) network, sorted, as integers.
_EMPTY: dict = {4: ([], []), 6: ([], [])}
_STATE: dict[str, Any] = {"tables": _EMPTY, "at": 0.0, "next_try": 0.0}
_LOGGED: set[str] = set()


class ListRefused(Exception):
    """The lists together are not usable (too many networks, or too much of the internet)."""


def mode() -> str:
    """FAIL2BAN_DROP_LIST: "shadow" (default), "on", "off". A word it does not know is the shadow: a typo neither
    refuses anybody nor switches the counting off."""
    raw = str(flag("FAIL2BAN_DROP_LIST", "shadow")).strip().lower()
    said = raw if raw in _MODES else "shadow"
    LISTS_HEALTH["mode"] = said
    return said


def urls() -> tuple:
    """The lists to download (FAIL2BAN_DROP_URLS). Only https: a list read over plain HTTP could be rewritten on its
    way. A value in which nothing is an https address keeps the default, logged."""
    raw = str(flag("FAIL2BAN_DROP_URLS", "") or "")
    said = [p for p in re.split(r"[\s,\[\]'\"]+", raw) if p]
    good = tuple(p for p in said if p.lower().startswith("https://"))
    if said and len(good) != len(said) and "urls" not in _LOGGED:
        _LOGGED.add("urls")
        logger.error(f"[net-lists] FAIL2BAN_DROP_URLS: {len(said) - len(good)} of {len(said)} are not https "
                     "addresses, left out" + ("" if good else " (the default lists stand)"))
    return good or DEFAULT_URLS


def parse(text: str) -> tuple[list, int]:
    """The networks written in one list, and how many of its lines were left out. A JSON line without "cidr" (the
    list's own note about itself) and a comment are no entries and are not counted."""
    nets: list = []
    rejected = 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in "#;":
            continue
        if line[0] == "{":
            try:
                row = json.loads(line)
            except ValueError as e:
                rejected += 1
                logger.debug(f"[net-lists] a line that is no JSON, left out: {type(e).__name__}")
                continue
            if not isinstance(row, dict) or "cidr" not in row:
                continue
            word = row["cidr"]
        else:
            word = re.split(r"[\s;#]", line, maxsplit=1)[0]
        try:
            net = ipaddress.ip_network(str(word), strict=False)
        except ValueError as e:
            rejected += 1
            logger.debug(f"[net-lists] an entry that is no network, left out: {type(e).__name__}")
            continue
        if net.prefixlen < _MIN_PREFIX[net.version] or any(
                net.version == never.version and net.overlaps(never) for never in _NEVER):
            rejected += 1
            continue
        nets.append(net)
    return nets, rejected


def build(nets: list) -> dict:
    """The lookup tables of these networks. ListRefused when they are too many or cover too much."""
    tables: dict = {4: ([], []), 6: ([], [])}
    if len(nets) > MAX_NETWORKS:
        raise ListRefused(f"{len(nets)} networks, more than {MAX_NETWORKS}")
    for version in (4, 6):
        merged = sorted(ipaddress.collapse_addresses(n for n in nets if n.version == version))
        if version == 4 and sum(n.num_addresses for n in merged) > MAX_V4_ADDRESSES:
            raise ListRefused(f"its IPv4 networks cover more than {MAX_V4_ADDRESSES} addresses")
        tables[version] = ([int(n.network_address) for n in merged], [int(n.broadcast_address) for n in merged])
    return tables


def _install(tables: dict, at: float, source: str) -> None:
    _STATE.update(tables=tables, at=at)
    LISTS_HEALTH.update(networks=len(tables[4][0]) + len(tables[6][0]), loaded_at=int(at), source=source)


def _drop_if_stale(now: float) -> None:
    if _STATE["at"] and now - _STATE["at"] > MAX_AGE_S:
        age_days = int((now - _STATE["at"]) // 86400)
        _STATE.update(tables=_EMPTY, at=0.0)
        LISTS_HEALTH.update(networks=0, loaded_at=None, source=None)
        LISTS_HEALTH["stale_dropped"] += 1
        logger.error(f"[net-lists] the list is {age_days} days old and could not be downloaded again: dropped, "
                     "nothing is refused by it until a download succeeds")


def listed(ip: str, now: Optional[float] = None) -> bool:
    """The address is in a network of the list in use. False for no address, and while there is no list."""
    if not _STATE["at"] or not ip:
        return False
    _drop_if_stale(time.time() if now is None else now)
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:  # noqa: silent — no address (a forged header, "unknown"): no network holds it
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped  # ::ffff:92.118.39.37 is 92.118.39.37
    starts, ends = _STATE["tables"][addr.version]
    at = bisect.bisect_right(starts, int(addr)) - 1
    return at >= 0 and int(addr) <= ends[at]


def note(ip: str, refused: bool) -> None:
    """One request from a listed address: counted, and its address logged once."""
    LISTS_HEALTH["refused" if refused else "would_refuse"] += 1
    if ip not in _LOGGED and len(_LOGGED) < 1000:
        _LOGGED.add(ip)
        logger.warning(f"[net-lists] {ip} is in a listed network (Spamhaus DROP): "
                       + ("refused" if refused else "let through, FAIL2BAN_DROP_LIST is in the shadow"))


async def _download(url: str) -> str:
    """One list's text. Raises when it cannot be had or is larger than MAX_BYTES."""
    import httpx

    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT_S, follow_redirects=False) as client:
        async with client.stream("GET", url, headers={"user-agent": "bbc-chatbot-api net-lists"}) as resp:
            resp.raise_for_status()
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ValueError(f"larger than {MAX_BYTES} bytes")
    return body.decode("utf-8", "replace")


async def _save(nets: list, at: float) -> None:
    from app.infra.redis_client import get_redis

    redis = get_redis()
    if redis is None:
        return
    try:
        await redis.set(_KEY, json.dumps({"at": at, "nets": [str(n) for n in nets]}), ex=MAX_AGE_S)
    except Exception as e:
        LISTS_HEALTH["snapshot_errors"] += 1
        logger.warning(f"[net-lists] the list could not be kept in Redis (the next start downloads it): "
                       f"{type(e).__name__}")


async def load_snapshot(now: Optional[float] = None) -> bool:
    """The list kept in Redis by the last download, read through the same checks as a download. False when there is
    none, it is too old, or it could not be read (snapshot_errors tells the last apart)."""
    from app.infra.redis_client import get_redis

    redis = get_redis()
    if redis is None:
        return False
    now = time.time() if now is None else now
    try:
        raw = await redis.get(_KEY)
        if not raw:
            return False
        kept = json.loads(raw)
        at = float(kept["at"])
        nets, _ = parse("\n".join(str(n) for n in kept["nets"]))
        if not nets or at > now or now - at > MAX_AGE_S:
            return False
        _install(build(nets), at, "redis")
    except Exception as e:
        LISTS_HEALTH["snapshot_errors"] += 1
        logger.warning(f"[net-lists] the list kept in Redis could not be read: {type(e).__name__}: {e}")
        return False
    return True


def _switched_off() -> bool:
    """The switch went off while the lists were coming: nothing more is downloaded, the list in use and its copy
    stay as they are."""
    if mode() != "off":
        return False
    logger.info("[net-lists] FAIL2BAN_DROP_LIST went off during a download: stopped")
    return True


async def refresh(now: Optional[float] = None) -> bool:
    """Download the lists and put them in use. False, and the list in use untouched, when a download fails, one list
    is empty, or the lists together are refused (download_failures / lists_rejected say which)."""
    now = time.time() if now is None else now
    nets: list = []
    rejected = 0
    for url in urls():
        if _switched_off():
            return False
        try:
            got, left_out = parse(await _download(url))
        except Exception as e:
            LISTS_HEALTH["download_failures"] += 1
            logger.warning(f"[net-lists] {url[:120]} could not be downloaded, the last list stays: "
                           f"{type(e).__name__}: {str(e)[:200]}")
            return False
        if not got:
            LISTS_HEALTH["download_failures"] += 1
            logger.warning(f"[net-lists] {url[:120]} holds no network, the last list stays")
            return False
        nets += got
        rejected += left_out
    if _switched_off():   # during the last list's download: what came is neither put in use nor kept
        return False
    try:
        tables = build(nets)
    except ListRefused as e:
        LISTS_HEALTH["lists_rejected"] += 1
        logger.error(f"[net-lists] the downloaded lists are not used ({e}): the last list stays")
        return False
    _install(tables, now, "download")
    LISTS_HEALTH["downloads"] += 1
    LISTS_HEALTH["entries_rejected"] = rejected
    logger.info(f"[net-lists] {LISTS_HEALTH['networks']} networks in use ({rejected} entries left out)")
    await _save(nets, now)
    return True


async def tick(now: Optional[float] = None) -> None:
    """One look of the background task: a download when the switch is not off and one is due."""
    now = time.time() if now is None else now
    if mode() == "off":
        return
    _drop_if_stale(now)
    if not _STATE["at"] and not LISTS_HEALTH["downloads"] and await load_snapshot(now):
        logger.info(f"[net-lists] {LISTS_HEALTH['networks']} networks read from Redis")
    if now < _STATE["next_try"] or (_STATE["at"] and now - _STATE["at"] < REFRESH_S):
        return
    ok = await refresh(now)
    if mode() == "off":
        return  # stopped by the switch, not failed: nothing to wait out when it comes back on
    _STATE["next_try"] = now + (REFRESH_S if ok else RETRY_S)


async def _refresh_forever() -> None:
    # The copy in Redis is read at once: a deploy must not leave a minute in which no listed network is known.
    # Only the download waits.
    try:
        if mode() != "off" and await load_snapshot():
            logger.info(f"[net-lists] {LISTS_HEALTH['networks']} networks read from Redis")
    except Exception as e:
        LISTS_HEALTH["snapshot_errors"] += 1
        logger.error(f"[net-lists] the first read from Redis failed: {type(e).__name__}: {e}")
    await asyncio.sleep(FIRST_AFTER_S)
    while True:
        try:
            await tick()
        except Exception as e:
            LISTS_HEALTH["download_failures"] += 1
            logger.error(f"[net-lists] the refresh failed: {type(e).__name__}: {e}")
        await asyncio.sleep(TICK_S)


def start_refresher() -> asyncio.Task:
    """Started from the app's startup hook; cancelled on shutdown."""
    return asyncio.create_task(_refresh_forever(), name="net_lists_refresher")


def _reset_for_tests() -> None:
    _STATE.update(tables=_EMPTY, at=0.0, next_try=0.0)
    _LOGGED.clear()
    LISTS_HEALTH.update(mode="shadow", networks=0, loaded_at=None, source=None, downloads=0, download_failures=0,
                        entries_rejected=0, lists_rejected=0, stale_dropped=0, snapshot_errors=0,
                        would_refuse=0, refused=0)
