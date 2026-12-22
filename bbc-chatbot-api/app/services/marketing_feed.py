"""The marketing team's campaign feed (5 Dec 2026; contracts/marketing.md).

The owner asked for one place where the marketing team's campaign monitoring sees what the chat brought, campaign by
campaign: what we have (the results of a window, read when they ask) and what comes (each new event, posted to them
as it happens). Two endpoints read with their key (app/api/marketing.py), and one job posts the new events
(run_marketing_webhook, every minute while MARKETING_WEBHOOK is on and the address and secret are set).

Where a chat came from and what came of it, never who: no name, no e-mail, no phone, no address, no message. The
e-mail and the phone are read only to become "has a contact" (app/db/supabase._marketing_strip). The click ids
(gclid, gbraid, wbraid, msclkid, fbclid, kayak_click_id, oppref) are sent in the events, so the team can tell their ad platforms which click
became a lead; the counts carry none.

Events are delivered at least once: a post the receiver does not answer with 2xx is posted again on the next run,
and a deploy can run two processes for a minute. Each event has a stable id (`<type>:<chat number>`) to drop the
second copy by.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.db import supabase as db
from app.flags import flag
from app.infra.redis_client import get_redis, redis_failed
from app.services.owner_dashboard import device_of

logger = logging.getLogger(__name__)

EVENT_TYPES = ("chat.started", "contact.left", "lead.in_crm")
# An event becomes readable this long after its moment: a row is committed after the moment it carries (contact_at
# is the trigger's now(), the start of its transaction; created_in_crm_at is stamped by the API just before the
# write), and a cursor already past that moment would never see it. Every write goes through PostgREST, whose
# authenticator role has statement_timeout and lock_timeout of 8 s (checked 5 Dec 2026), so once sent a write commits
# within seconds. The wait before it is sent (a thread pool queue) has no such bound: a later commit is caught only by
# the webhook's REPLAY window, and is otherwise missed (CodeRabbit #315).
SETTLE_SECONDS = 120
MAX_WINDOW_DAYS = 92
DEFAULT_WINDOW_DAYS = 7
CACHE_SECONDS = 60
EVENTS_MAX_LIMIT = 500
EVENTS_DEFAULT_LIMIT = 100
# Where a cursor starts when the reader gives none: an hour back.
FIRST_LOOKBACK = timedelta(hours=1)
WEBHOOK_BATCH = 100
WEBHOOK_PAGES_PER_RUN = 5
WEBHOOK_TIMEOUT_SECONDS = 10.0
WEBHOOK_CURSOR_KEY = "marketing:webhook:cursor"
# What was posted: one sorted set per type (_sent_key), the event ids ("<type>:<chat number>") scored by the event's
# own moment. Each run reads again the REPLAY window behind the cursor and posts what is not in it: a write that
# committed later than the settle delay (a thread pool queue before the request, CodeRabbit #315) still goes out.
# An id is kept for as long as its moment can still be in its type's replay window (_sent_floor): scored by when it
# was sent, a type with no new events for hours had its last events posted again once their ids aged out (CodeRabbit
# #315). Per type, so an idle type keeps only its own last window and the busy ones are trimmed by their own cursors.
# Not caught: a write that commits more than REPLAY after its moment, or one past REPLAY_PAGES pages of a window
# (each run starts the window again, so the cap is not walked past). A full guarantee needs a commit-ordered source
# (a plain sequence id is not one: a lower id can commit later); the contract says so.
WEBHOOK_SENT_KEY = "marketing:webhook:sent"
REPLAY = timedelta(minutes=30)
REPLAY_PAGE = 1000   # PostgREST's max rows per read
REPLAY_PAGES = 5     # per type and run: 5,000 events in 30 minutes is far beyond the traffic; reaching it is counted
SENT_MARGIN = timedelta(minutes=1)
# The cursor is written only while it still holds what this run read or last wrote (for a start: nothing, or a value
# it could not read). Two processes running at once (a deploy overlaps them) never overwrite each other: the one that
# finds the cursor changed stops, or goes on from the start the other kept (CodeRabbit #315). Returns 1 when written,
# 0 when the cursor had changed. It also checks, in the same step, that this run still holds the webhook lock
# (KEYS[2] = its token): a run that outlived its lock never moves the cursor (-1), even past a run that took the lock
# meanwhile and failed without moving it (CodeRabbit #315).
_SWAP_CURSOR_LUA = """
if redis.call('GET', KEYS[2]) ~= ARGV[3] then
  return -1
end
local v = redis.call('GET', KEYS[1])
if (v == false and ARGV[1] == '') or v == ARGV[1] then
  redis.call('SET', KEYS[1], ARGV[2])
  return 1
end
return 0
"""
# One run at a time across processes (a deploy overlaps two): a run whose replay post failed and a run that moves
# the cursor past that event can no longer interleave (CodeRabbit #315). Held for at most WEBHOOK_LOCK_SECONDS, longer
# than a run can take (ten posts of 10 s and their reads); the compare-and-set above still guards a run that outlives
# it.
WEBHOOK_LOCK_KEY = "marketing:webhook:lock"
WEBHOOK_LOCK_SECONDS = 300
_RELEASE_LOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""
_TEXT_MAX = 200
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

# Counted, never silent (CLAUDE.md rule 2): a read the team asked for that failed, a post they did not take.
MARKETING_HEALTH: dict[str, Any] = {
    "reads": 0,
    "read_failed": 0,
    "events_reads": 0,
    "events_read_failed": 0,
    "bad_request": 0,
    "unauthorized": 0,
    "not_configured": 0,
    "rate_limited": 0,
    "events_skipped": 0,       # a moment whose chat could no longer be read (left out, the cursor moves on)
    "webhook_runs": 0,
    "webhook_posts": 0,
    "webhook_events": 0,
    "webhook_failed": 0,       # posts not answered with 2xx (posted again next run)
    "webhook_read_failed": 0,
    "webhook_redis_failed": 0,
    "webhook_late": 0,         # events posted from the replay window: committed after the cursor had passed them
    "webhook_replay_capped": 0,  # times a replay filled REPLAY_PAGES pages, once per type and run (events past it may be missed)
    "webhook_busy": 0,         # a run skipped: another process held the webhook lock
    "webhook_lock_lost": 0,    # a run that outlived its lock and so did not move the cursor
    "webhook_cursor_changed": 0,  # a forward write refused: another process had moved or restarted the cursor
    "webhook_start_lost": 0,  # another process kept its start first; this run went on from that one
    "webhook_cursor_unreadable": 0,  # a cursor that could not be read (replaced, or this run posted nothing)
    "webhook_not_configured": 0,
    "webhook_last_ok_at": None,
    "webhook_last_error": None,
}


class FeedError(ValueError):
    """A request the feed cannot answer as asked (a bad date, zone or cursor): the API answers 400."""


# ── What a chat carries ──────────────────────────────────────────────────────

# A visitor's address or phone written into a campaign tag or a page path (a form that put the e-mail in the URL, a
# tag typed by hand): such a value is left out, never sent (CodeRabbit #315). Checked after percent-decoding, so
# "a%40b.com" is caught too. A phone is a "+" and 7 or more digits, or 7 or more digits written the way phones are,
# in groups with spaces, dots, dashes or brackets ("(212) 555-0100"). A bare run of digits passes: campaign ids are
# bare numbers. A name cannot be told from a word, so a free-text value is not proof of none (contract).
_EMAIL = re.compile(r"[^\s@/]+@[^\s@/]+\.[a-z]{2,}", re.IGNORECASE)
_PHONE_RUN = re.compile(r"\+?\(?\d[\d\s().-]{5,}\d")
# How many percent-decodings a value is checked through. One still changing after that is no tag or page of ours
# and counts as carrying an address: it travels as null (CodeRabbit #315: "%252525252540" needs six).
_DECODE_STEPS = 5


def _looks_like_phone(t: str) -> bool:
    for m in _PHONE_RUN.finditer(t):
        run = m.group(0)
        digits = sum(ch.isdigit() for ch in run)
        if digits >= 7 and (run.startswith("+") or any(ch in run for ch in " ().-")):
            return True
    return False


def _carries_pii(t: str) -> bool:
    """The value, and each percent-decoding of it until it stops changing ("%2540" is "@" encoded twice). Still
    changing after _DECODE_STEPS decodings: true, whatever it holds."""
    forms = [t]
    while True:
        decoded = unquote(forms[-1])
        if decoded == forms[-1]:
            break
        if len(forms) > _DECODE_STEPS:
            return True
        forms.append(decoded)
    return any(_EMAIL.search(v) or _looks_like_phone(v) for v in forms)


def _plain(raw: Any, n: int) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    t = " ".join(raw.split())
    return t[:n] if t else None


def _text(raw: Any, n: int = _TEXT_MAX) -> Optional[str]:
    """A value that is sent as it is: null when it carries an address or a phone."""
    t = _plain(raw, 2000)
    if not t or _carries_pii(t):
        return None
    return t[:n]


def _lower(raw: Any) -> Optional[str]:
    t = _text(raw, 80)
    return t.lower() if t else None


def landing_path(url: Any) -> Optional[str]:
    """The page the chat started on, without its query (which can carry anything)."""
    t = _plain(url, 2000)
    if not t:
        return None
    try:
        path = urlparse(t).path or "/"
    except ValueError:  # noqa: silent — an unparseable page URL travels as null; nothing is written or lost
        return None
    # The query was cut; a path segment can still carry an address: the whole path then travels as null.
    if _carries_pii(path):
        return None
    return path[:_TEXT_MAX]


# A host name, once read the way a browser reads it (percent-decoded, lower case, no final dot): letters, digits,
# dots, dashes and underscores. A browser sends one host in punycode, so anything else is no host name.
_HOST_NAME = re.compile(r"[a-z0-9_.-]+")
# A last label a browser reads as a number, which makes the whole host an IPv4 address: decimal, octal or hex.
_NUMBER_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")


def referrer_host(url: Any) -> Optional[str]:
    """The site that sent the visitor, by its host name, read the way a browser reads it. A host that is an IP
    address in any spelling travels as null: it names no site a campaign can use, and it could be the visitor's own
    (CodeRabbit #315). So does one with characters no host name has."""
    t = _plain(url, 2000)
    if not t:
        return None
    try:
        host = urlparse(t).hostname
    except ValueError:  # noqa: silent — an unparseable referrer travels as null; nothing is written or lost
        return None
    host = unquote(host or "").lower().rstrip(".")
    if not host or _is_ip_address(host) or not _HOST_NAME.fullmatch(host):
        return None
    return host[:120]


def _is_ip_address(host: str) -> bool:
    """IPv6 (a colon: no host name has one), or a host a browser reads as IPv4, whose last label is a number:
    "192.0.2.1", "3221225985", "0xc0.0.2.1", "0300.0.2.1", "%31%39%32.0.2.1" once decoded. No top-level domain is
    a number. `host` is already decoded, in lower case and without a final dot."""
    return ":" in host or _NUMBER_LABEL.fullmatch(host.rsplit(".", 1)[-1]) is not None


def attribution(conv: dict) -> dict:
    return {
        "source": _lower(conv.get("utm_source")),
        "medium": _lower(conv.get("utm_medium")),
        "campaign": _text(conv.get("utm_campaign")),
        "content": _text(conv.get("utm_content")),
        "term": _text(conv.get("utm_term")),
        "landing_path": landing_path(conv.get("page_url")),
        "referrer_host": referrer_host(conv.get("referrer")),
        "card": _text(conv.get("card"), 40),
    }


# The click ids a chat's event carries, each only when the visit's link had it. gbraid and wbraid are Google's where it
# sets no gclid (Apple devices and apps): without them those leads cannot be tied to their click, so Google Ads never
# learns they converted. oppref is ChatGPT's ad click.
CLICK_ID_KEYS = ("gclid", "gbraid", "wbraid", "msclkid", "fbclid", "kayak_click_id", "oppref")


def click_ids(conv: dict) -> dict:
    out = {}
    for k in CLICK_ID_KEYS:
        v = _text(conv.get(k), 512)
        if v:
            out[k] = v
    return out


def has_contact(conv: dict) -> bool:
    return bool(conv.get("has_email") or conv.get("has_phone") or conv.get("contact_at"))


def _ts(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:  # noqa: silent — a timestamp that is not ISO reads as absent; the caller skips that row
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ── What we have: the results of a window, by day and campaign ───────────────

def zone(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo((name or "UTC").strip() or "UTC")
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise FeedError(f"unknown time zone: {name!r}") from e


def window(date_from: Optional[str], date_to: Optional[str], tz: ZoneInfo,
           now: Optional[datetime] = None) -> tuple[date, date]:
    """The days asked for, both included, in the reader's zone. None: the last DEFAULT_WINDOW_DAYS up to today."""
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    try:
        d_to = date.fromisoformat(date_to) if date_to else today
        d_from = date.fromisoformat(date_from) if date_from else d_to - timedelta(days=DEFAULT_WINDOW_DAYS - 1)
    except ValueError as e:
        raise FeedError("dates are YYYY-MM-DD") from e
    if d_from > d_to:
        raise FeedError("from is after to")
    if (d_to - d_from).days + 1 > MAX_WINDOW_DAYS:
        raise FeedError(f"at most {MAX_WINDOW_DAYS} days at a time")
    return d_from, d_to


def campaign_rows(convs: list[dict], leads: dict[str, dict], tz: ZoneInfo,
                  clock: Optional[bool] = None) -> list[dict]:
    """One row per day, site, source, medium and campaign, with what came of the chats started there. `wrote` is
    null when the database has no activity clock (last_user_message_at, migration 024) to count it from."""
    acc: dict[tuple, dict] = {}
    if clock is None:
        clock = all("last_user_message_at" in c for c in convs)
    for c in convs:
        started = _ts(c.get("created_at"))
        if started is None:
            continue
        a = attribution(c)
        key = (started.astimezone(tz).date().isoformat(), _text(c.get("site"), 40), a["source"], a["medium"],
               a["campaign"])
        row = acc.get(key)
        if row is None:
            row = acc[key] = {
                "date": key[0], "site": key[1], "source": key[2], "medium": key[3], "campaign": key[4],
                "chats": 0, "wrote": 0, "contacts": 0, "confirmed": 0, "in_crm": 0,
            }
        lead = leads.get(c.get("id")) or {}
        row["chats"] += 1
        if clock:
            row["wrote"] += 1 if c.get("last_user_message_at") else 0
        row["contacts"] += 1 if has_contact(c) else 0
        row["confirmed"] += 1 if c.get("confirmed_at") else 0
        row["in_crm"] += 1 if lead.get("created_in_crm") else 0
    if not clock:
        for row in acc.values():
            row["wrote"] = None
    return sorted(acc.values(), key=lambda r: tuple("" if r[k] is None else str(r[k])
                                                    for k in ("date", "site", "source", "medium", "campaign")))


def _totals(rows: list[dict], clock: bool = True) -> dict:
    out = {k: sum(r[k] for r in rows) for k in ("chats", "contacts", "confirmed", "in_crm")}
    no_clock = not clock or any(r["wrote"] is None for r in rows)
    out["wrote"] = None if no_clock else sum(r["wrote"] for r in rows)
    return {k: out[k] for k in ("chats", "wrote", "contacts", "confirmed", "in_crm")}


_cache: dict[tuple, tuple[float, dict]] = {}


async def campaigns(date_from: Optional[str], date_to: Optional[str], tz_name: Optional[str]) -> dict:
    """The campaign results of a window (raises FeedError for a bad request, anything else for a failed read)."""
    tz = zone(tz_name)
    d_from, d_to = window(date_from, date_to, tz)
    key = (d_from, d_to, str(tz))
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    since = datetime.combine(d_from, datetime.min.time(), tz)
    until = datetime.combine(d_to + timedelta(days=1), datetime.min.time(), tz)
    # Only chats settled SETTLE_SECONDS ago are counted: a chat still committing could land between two pages of
    # the read and be counted twice or not at all (CodeRabbit #315). It is counted on a read a little later.
    settled = datetime.now(timezone.utc) - timedelta(seconds=SETTLE_SECONDS)
    convs, leads, clock = await db.get_marketing_chats(_iso(since), _iso(min(until, settled)))
    rows = campaign_rows(convs, leads, tz, clock)
    out = {
        "from": d_from.isoformat(),
        "to": d_to.isoformat(),
        "tz": str(tz),
        "generated_at": _iso(datetime.now(timezone.utc)),
        "complete": until <= datetime.now(timezone.utc),
        "rows": rows,
        "totals": _totals(rows, clock),
    }
    _cache[key] = (time.monotonic(), out)
    if len(_cache) > 64:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:32]:
            _cache.pop(k, None)
    return out


# ── What comes: the events after a cursor ────────────────────────────────────

def encode_cursor(pos: dict[str, list]) -> str:
    raw = json.dumps(pos, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(token: str) -> dict[str, list]:
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        pos = json.loads(raw)
    except (ValueError, TypeError) as e:
        raise FeedError("cursor not readable") from e
    if not isinstance(pos, dict):
        raise FeedError("cursor not readable")
    out: dict[str, list] = {}
    for kind in EVENT_TYPES:
        v = pos.get(kind)
        # The id goes into the read's filter: an id or nothing, never anything else.
        if not (isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and isinstance(v[1], str)
                and _ts(v[0]) is not None and (v[1] == "" or _UUID.match(v[1]))):
            raise FeedError("cursor not readable")
        out[kind] = [_iso(_ts(v[0])), v[1]]
    return out


def start_cursor(since: Optional[str], now: Optional[datetime] = None) -> dict[str, list]:
    """Where a reader with no cursor starts: `since` (ISO), else FIRST_LOOKBACK ago."""
    if since:
        t = _ts(since)
        if t is None:
            raise FeedError("since is an ISO 8601 time")
    else:
        t = (now or datetime.now(timezone.utc)) - FIRST_LOOKBACK
    return {kind: [_iso(t), ""] for kind in EVENT_TYPES}


def _after(moment: dict, pos: list) -> bool:
    at, last = _ts(moment["at"]), _ts(pos[0])
    if at is None or last is None:
        return False
    return at > last or (at == last and str(moment["conversation_id"]) > pos[1])


def _trip(lead: dict) -> Optional[dict]:
    if not lead:
        return None
    trip = {
        "origin": _text(lead.get("origin_code"), 8),
        "destination": _text(lead.get("destination_code"), 8),
        "cabin": _text(lead.get("cabin_class"), 40),
        "trip_type": _text(lead.get("trip_type"), 40),
        "passengers": lead.get("passengers") if isinstance(lead.get("passengers"), int) else None,
    }
    return trip if any(v is not None for v in trip.values()) else None


def build_event(kind: str, at: str, conv: dict, lead: dict) -> dict:
    number = conv.get("chat_number")
    return {
        "id": f"{kind}:{number}",
        "type": kind,
        "at": _iso(_ts(at) or datetime.now(timezone.utc)),
        "chat_number": number,
        "chat_started_at": _iso(_ts(conv.get("created_at"))) if _ts(conv.get("created_at")) else None,
        "site": _text(conv.get("site"), 40),
        "device": device_of(conv.get("user_agent")),
        "attribution": attribution(conv),
        "click_ids": click_ids(conv),
        "trip": _trip(lead) if kind == "lead.in_crm" else None,
    }


async def read_events(pos: dict[str, list], kinds: tuple[str, ...], limit: int,
                      now: Optional[datetime] = None) -> tuple[list[dict], dict[str, list], bool]:
    """Up to `limit` events after the cursor, oldest first, the cursor after them, and whether more were there to
    read (from the moments read, not the events sent: a chat that could not be read still moves the cursor). Raises
    on a failed read: the cursor never moves past what was not read."""
    until = _iso((now or datetime.now(timezone.utc)) - timedelta(seconds=SETTLE_SECONDS))
    moments: list[tuple[str, dict]] = []
    more = False
    for kind in kinds:
        rows = await db.get_marketing_moments(kind, pos[kind][0], pos[kind][1], until, limit + 1)
        more = more or len(rows) > limit
        moments.extend((kind, m) for m in rows if _after(m, pos[kind]))
    moments.sort(key=lambda km: (_ts(km[1]["at"]), km[0], str(km[1]["conversation_id"])))
    more = more or len(moments) > limit
    moments = moments[:limit]
    new_pos = {k: list(v) for k, v in pos.items()}
    if not moments:
        return [], new_pos, more
    ids = sorted({str(m["conversation_id"]) for _, m in moments})
    convs, leads = await db.get_marketing_chats_by_id(ids)
    events: list[dict] = []
    for kind, m in moments:
        cid = str(m["conversation_id"])
        new_pos[kind] = [_iso(_ts(m["at"])), cid]
        conv = convs.get(cid)
        if conv is None:
            # A decoy, or a chat removed since: nothing to tell, and the cursor moves past it.
            MARKETING_HEALTH["events_skipped"] += 1
            continue
        events.append(build_event(kind, m["at"], conv, leads.get(cid) or {}))
    return events, new_pos, more


async def events_page(cursor: Optional[str], since: Optional[str], types: Optional[str],
                      limit: Optional[int]) -> dict:
    pos = decode_cursor(cursor) if cursor else start_cursor(since)
    kinds = EVENT_TYPES
    if types:
        wanted = tuple(t.strip() for t in types.split(",") if t.strip())
        unknown = [t for t in wanted if t not in EVENT_TYPES]
        if unknown or not wanted:
            raise FeedError(f"types are {', '.join(EVENT_TYPES)}")
        kinds = tuple(k for k in EVENT_TYPES if k in wanted)
    n = EVENTS_DEFAULT_LIMIT if limit is None else limit
    if not 1 <= n <= EVENTS_MAX_LIMIT:
        raise FeedError(f"limit is 1 to {EVENTS_MAX_LIMIT}")
    events, new_pos, more = await read_events(pos, kinds, n)
    return {"events": events, "next_cursor": encode_cursor(new_pos), "more": more}


# ── What comes, posted to them ───────────────────────────────────────────────

def sign(secret: str, timestamp: str, body: bytes) -> str:
    """X-BBC-Signature: sha256=<hex HMAC-SHA256(secret, "<timestamp>." + body)>."""
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


_client: Optional[httpx.AsyncClient] = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS, follow_redirects=False,
                                    limits=httpx.Limits(max_connections=2, max_keepalive_connections=1))
    return _client


def webhook_target() -> tuple[Optional[str], Optional[str]]:
    """The address and secret when both are set and the address is https, else (None, None)."""
    from config.settings import settings

    url = (settings.marketing_webhook_url or "").strip()
    secret = (settings.marketing_webhook_secret or "").strip()
    if not url or not secret:
        return None, None
    try:
        parts = urlparse(url)
        host = parts.hostname
    except ValueError:  # noqa: silent — a malformed address is "not set up", counted as webhook_not_configured
        return None, None
    if parts.scheme != "https" or not host:
        return None, None
    return url, secret


async def _post(url: str, secret: str, events: list[dict]) -> Optional[str]:
    """None when the receiver took the batch (2xx), else what went wrong."""
    body = json.dumps({"events": events}, separators=(",", ":"), ensure_ascii=False).encode()
    stamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "bbc-chatbot-marketing-feed/1",
        "X-BBC-Timestamp": stamp,
        "X-BBC-Signature": sign(secret, stamp, body),
    }
    try:
        resp = await _http().post(url, content=body, headers=headers)
    except httpx.HTTPError as e:
        logger.warning(f"[marketing] webhook post failed: {type(e).__name__}")
        return type(e).__name__
    if 200 <= resp.status_code < 300:
        return None
    logger.warning(f"[marketing] webhook answered HTTP {resp.status_code}")
    return f"HTTP {resp.status_code}"


async def read_late(pos: dict[str, list], sent: set[str]) -> list[dict]:
    """The events of the REPLAY window behind the cursor that were never posted (a write that committed after the
    cursor had passed its moment), by their ids against what was posted (_sent_ids). Raises on a failed read."""
    late: list[tuple[str, dict]] = []
    for kind in EVENT_TYPES:
        at = _ts(pos[kind][0])
        if at is None:
            continue
        # Every page of the window, not only the first: a late event after the first REPLAY_PAGE rows is still
        # found (CodeRabbit #315). Paged by (time, id) like the forward read.
        after_iso, after_id = _iso(at - REPLAY), ""
        for _ in range(REPLAY_PAGES):
            rows = await db.get_marketing_moments(kind, after_iso, after_id, _iso(at), REPLAY_PAGE)
            late.extend((kind, m) for m in rows if not _after(m, pos[kind]))
            if len(rows) < REPLAY_PAGE:
                break
            after_iso, after_id = _iso(_ts(rows[-1]["at"])), str(rows[-1]["conversation_id"])
        else:
            # Far beyond 30 minutes of traffic: counted. The next run starts the window again, so what lies past the cap
            # is missed (a last page of exactly REPLAY_PAGE rows counts too, with nothing missed).
            MARKETING_HEALTH["webhook_replay_capped"] += 1
            logger.warning(f"[marketing] webhook replay of {kind} stopped at {REPLAY_PAGES * REPLAY_PAGE} rows")
    if not late:
        return []
    convs, leads = await db.get_marketing_chats_by_id(sorted({str(m["conversation_id"]) for _, m in late}))
    events = []
    for kind, m in sorted(late, key=lambda km: (_ts(km[1]["at"]), km[0], str(km[1]["conversation_id"]))):
        conv = convs.get(str(m["conversation_id"]))
        if conv is None:
            continue
        e = build_event(kind, m["at"], conv, leads.get(str(m["conversation_id"])) or {})
        if e["id"] not in sent:
            events.append(e)
    return events


def _sent_key(kind: str) -> str:
    return f"{WEBHOOK_SENT_KEY}:{kind}"


def _sent_floor(pos: dict[str, list], kind: str) -> float:
    """The earliest moment the replay window of this type can reach from this cursor: ids of its events before it
    are no longer needed. A type whose cursor stays put keeps its floor, and so its ids, where they are."""
    at = _ts(pos[kind][0]) if kind in pos else None
    start = at.timestamp() if at is not None else time.time()
    return start - (REPLAY + SENT_MARGIN).total_seconds()


async def _sent_ids(r, pos: dict[str, list]) -> set[str]:
    """The posted ids that a replay window of this cursor can still reach. Raises on a failed Redis read."""
    ids: set[str] = set()
    for kind in EVENT_TYPES:
        ids.update(await r.zrangebyscore(_sent_key(kind), _sent_floor(pos, kind), "+inf") or [])
    return ids


async def _remember(r, events: list[dict], pos: dict[str, list]) -> None:
    """What was posted goes into its type's sorted set, by its moment. A failure only risks posting it again
    (dropped by its id)."""
    if not events:
        return
    now = time.time()
    by_kind: dict[str, dict[str, float]] = {}
    for e in events:
        by_kind.setdefault(e["type"], {})[e["id"]] = (_ts(e["at"]) or datetime.now(timezone.utc)).timestamp()
    try:
        for kind, ids in by_kind.items():
            await r.zadd(_sent_key(kind), ids)
            await r.zremrangebyscore(_sent_key(kind), "-inf", min(_sent_floor(pos, kind), now))
    except Exception as e:  # noqa: BLE001 — not remembered: at worst the replay posts it once more
        redis_failed("marketing webhook sent write", e)
        logger.warning(f"[marketing] webhook could not remember what it sent: {type(e).__name__}: {e}")
        MARKETING_HEALTH["webhook_redis_failed"] += 1


async def run_marketing_webhook() -> dict:
    """Every minute: post the events since the last one taken, up to WEBHOOK_PAGES_PER_RUN batches."""
    if not flag("MARKETING_WEBHOOK", False):
        return {"state": "off"}
    url, secret = webhook_target()
    if not url:
        MARKETING_HEALTH["webhook_not_configured"] += 1
        return {"state": "not_configured"}
    r = get_redis()
    if r is None:
        MARKETING_HEALTH["webhook_redis_failed"] += 1
        return {"state": "no_redis"}
    MARKETING_HEALTH["webhook_runs"] += 1
    token = secrets.token_hex(16)
    try:
        held = await r.set(WEBHOOK_LOCK_KEY, token, nx=True, ex=WEBHOOK_LOCK_SECONDS)
    except Exception as e:  # noqa: BLE001 — no lock, no run: the next one tries again
        redis_failed("marketing webhook lock", e)
        logger.warning(f"[marketing] webhook lock not taken: {type(e).__name__}: {e}")
        MARKETING_HEALTH["webhook_redis_failed"] += 1
        return {"state": "redis_failed"}
    if not held:
        MARKETING_HEALTH["webhook_busy"] += 1
        return {"state": "busy"}
    try:
        return await _run_webhook(r, url, secret, token)
    finally:
        try:
            await r.eval(_RELEASE_LOCK_LUA, 1, WEBHOOK_LOCK_KEY, token)
        except Exception as e:  # noqa: BLE001 — the lock expires by itself after WEBHOOK_LOCK_SECONDS
            redis_failed("marketing webhook unlock", e)
            logger.warning(f"[marketing] webhook lock not released: {type(e).__name__}: {e}")
            MARKETING_HEALTH["webhook_redis_failed"] += 1


def _lock_lost(sent: int) -> dict:
    """The run outlived its lock (WEBHOOK_LOCK_SECONDS): the cursor stays as it is; what went is dropped by its id."""
    MARKETING_HEALTH["webhook_lock_lost"] += 1
    logger.warning("[marketing] webhook run outlived its lock; the cursor was not moved")
    return {"state": "lock_lost", "sent": sent}


async def _run_webhook(r, url: str, secret: str, token: str) -> dict:
    """One run, under the lock (run_marketing_webhook)."""
    sent = 0
    try:
        raw = await r.get(WEBHOOK_CURSOR_KEY)
    except Exception as e:  # noqa: BLE001 — any Redis failure: this run sends nothing, the next one tries again
        redis_failed("marketing webhook cursor read", e)
        logger.warning(f"[marketing] webhook cursor read failed: {type(e).__name__}: {e}")
        MARKETING_HEALTH["webhook_redis_failed"] += 1
        return {"state": "redis_failed"}
    pos: Optional[dict[str, list]] = None
    stored = raw or ""      # what the cursor key holds as far as this run knows: every write compares against it
    try:
        pos = decode_cursor(raw) if raw else None
    except FeedError as e:
        logger.error(f"[marketing] webhook cursor not readable ({e}); starting {FIRST_LOOKBACK} back")
        MARKETING_HEALTH["webhook_cursor_unreadable"] += 1
    fresh = pos is None
    if pos is None:
        # Where it starts is kept before anything is posted: a first post that fails is tried again from there,
        # not from an hour before each later run (CodeRabbit #315). Not kept, nothing is posted.
        start = start_cursor(None)
        kept = 0
        try:
            stored = encode_cursor(start)
            kept = int(await r.eval(_SWAP_CURSOR_LUA, 2, WEBHOOK_CURSOR_KEY, WEBHOOK_LOCK_KEY, raw or "", stored, token))
            if kept == 0:
                raw = await r.get(WEBHOOK_CURSOR_KEY)
        except Exception as e:  # noqa: BLE001 — no start kept: this run posts nothing, the next one tries again
            redis_failed("marketing webhook cursor write", e)
            logger.warning(f"[marketing] webhook start not kept: {type(e).__name__}: {e}")
            MARKETING_HEALTH["webhook_redis_failed"] += 1
            return {"state": "redis_failed", "sent": sent}
        if kept < 0:
            return _lock_lost(sent)
        if kept:
            pos = start
        else:
            stored = raw or ""
            # Another process kept its start between our read and our write: go on from that one. It may already
            # have moved it on, past a write that commits late, so the replay runs as for any kept cursor
            # (CodeRabbit #315). Only a start this run kept itself skips the replay.
            MARKETING_HEALTH["webhook_start_lost"] += 1
            fresh = False
            try:
                pos = decode_cursor(raw) if raw else None
            except FeedError as e:
                logger.error(f"[marketing] webhook cursor changed and is not readable ({e})")
                MARKETING_HEALTH["webhook_cursor_unreadable"] += 1
            if pos is None:
                # Gone or unreadable again: nothing is posted from a start nobody kept; the next run tries again.
                logger.warning("[marketing] webhook cursor changed under this run; nothing posted this run")
                return {"state": "cursor_changed", "sent": sent}
    state = "empty"
    if not fresh:
        # Late commits first: what the replay window holds that never went.
        try:
            recent = await _sent_ids(r, pos)
        except Exception as e:  # noqa: BLE001 — without what went, the replay could not tell old from new: skipped
            redis_failed("marketing webhook sent read", e)
            logger.warning(f"[marketing] webhook sent list not read: {type(e).__name__}: {e}")
            MARKETING_HEALTH["webhook_redis_failed"] += 1
            return {"state": "redis_failed", "sent": sent}
        try:
            late = await read_late(pos, recent)
        except Exception as e:  # noqa: BLE001 — a failed read posts nothing; the next run reads the window again
            logger.error(f"[marketing] webhook late read failed: {type(e).__name__}: {e}")
            MARKETING_HEALTH["webhook_read_failed"] += 1
            return {"state": "read_failed", "sent": sent}
        # Every late event goes before the cursor moves on: one left over could otherwise fall behind the window
        # once the cursor has moved (CodeRabbit #315). More than this run can post: the rest goes next run, which
        # finds the same window (the cursor has not moved) and leaves out what went.
        for i in range(0, min(len(late), WEBHOOK_BATCH * WEBHOOK_PAGES_PER_RUN), WEBHOOK_BATCH):
            batch = late[i:i + WEBHOOK_BATCH]
            error = await _post(url, secret, batch)
            if error:
                MARKETING_HEALTH["webhook_failed"] += 1
                MARKETING_HEALTH["webhook_last_error"] = error
                return {"state": "post_failed", "sent": sent, "error": error}
            await _remember(r, batch, pos)
            MARKETING_HEALTH["webhook_posts"] += 1
            MARKETING_HEALTH["webhook_events"] += len(batch)
            MARKETING_HEALTH["webhook_late"] += len(batch)
            sent += len(batch)
            state = "sent"
        if len(late) > WEBHOOK_BATCH * WEBHOOK_PAGES_PER_RUN:
            return {"state": "late_backlog", "sent": sent}
    for _ in range(WEBHOOK_PAGES_PER_RUN):
        try:
            events, new_pos, more = await read_events(pos, EVENT_TYPES, WEBHOOK_BATCH)
        except Exception as e:  # noqa: BLE001 — a failed read sends nothing and keeps the cursor
            logger.error(f"[marketing] webhook read failed: {type(e).__name__}: {e}")
            MARKETING_HEALTH["webhook_read_failed"] += 1
            return {"state": "read_failed", "sent": sent}
        if events:
            error = await _post(url, secret, events)
            if error:
                MARKETING_HEALTH["webhook_failed"] += 1
                MARKETING_HEALTH["webhook_last_error"] = error
                return {"state": "post_failed", "sent": sent, "error": error}
            await _remember(r, events, pos)
            MARKETING_HEALTH["webhook_posts"] += 1
            MARKETING_HEALTH["webhook_events"] += len(events)
            MARKETING_HEALTH["webhook_last_ok_at"] = _iso(datetime.now(timezone.utc))
            sent += len(events)
            state = "sent"
        if new_pos != pos:
            moved = encode_cursor(new_pos)
            try:
                swapped = int(await r.eval(_SWAP_CURSOR_LUA, 2, WEBHOOK_CURSOR_KEY, WEBHOOK_LOCK_KEY, stored, moved, token))
            except Exception as e:  # noqa: BLE001 — what went is posted again next run, and dropped by its id there
                redis_failed("marketing webhook cursor write", e)
                logger.warning(f"[marketing] webhook cursor write failed: {type(e).__name__}: {e}")
                MARKETING_HEALTH["webhook_redis_failed"] += 1
                return {"state": "redis_failed", "sent": sent}
            if swapped < 0:
                return _lock_lost(sent)
            if not swapped:
                # Another process moved or restarted the cursor meanwhile: its position stands, this run stops.
                MARKETING_HEALTH["webhook_cursor_changed"] += 1
                logger.warning("[marketing] webhook cursor changed under this run; left as the other run wrote it")
                return {"state": "cursor_changed", "sent": sent}
            stored = moved
        pos = new_pos
        if not more:
            break
    return {"state": state, "sent": sent}


def health() -> dict:
    url, _secret = webhook_target()
    return {**MARKETING_HEALTH, "webhook_on": bool(flag("MARKETING_WEBHOOK", False)), "webhook_configured": bool(url)}
