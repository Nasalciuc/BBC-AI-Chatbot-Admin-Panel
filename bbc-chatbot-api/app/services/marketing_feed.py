"""The marketing team's campaign feed (5 Dec 2026; contracts/marketing.md).

The owner asked for one place where the marketing team's campaign monitoring sees what the chat brought, campaign by
campaign: what we have (the results of a window, read when they ask) and what comes (each new event, posted to them
as it happens). Two endpoints read with their key (app/api/marketing.py), and one job posts the new events
(run_marketing_webhook, every minute while MARKETING_WEBHOOK is on and the address and secret are set).

Where a chat came from and what came of it, never who: no name, no e-mail, no phone, no address, no message. The
e-mail and the phone are read only to become "has a contact" (app/db/supabase._marketing_strip). The click ids
(gclid, msclkid, fbclid, kayak_click_id) are sent in the events, so the team can tell their ad platforms which click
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
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse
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
# authenticator role has statement_timeout and lock_timeout of 8 s (checked 5 Dec 2026): two minutes is many times
# the longest a write can take to commit (CodeRabbit #315).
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
    "webhook_not_configured": 0,
    "webhook_last_ok_at": None,
    "webhook_last_error": None,
}


class FeedError(ValueError):
    """A request the feed cannot answer as asked (a bad date, zone or cursor): the API answers 400."""


# ── What a chat carries ──────────────────────────────────────────────────────

def _text(raw: Any, n: int = _TEXT_MAX) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    t = " ".join(raw.split())
    return t[:n] if t else None


def _lower(raw: Any) -> Optional[str]:
    t = _text(raw, 80)
    return t.lower() if t else None


def landing_path(url: Any) -> Optional[str]:
    """The page the chat started on, without its query (which can carry anything)."""
    t = _text(url, 2000)
    if not t:
        return None
    try:
        path = urlparse(t).path or "/"
    except ValueError:  # noqa: silent — an unparseable page URL travels as null; nothing is written or lost
        return None
    return path[:_TEXT_MAX]


def referrer_host(url: Any) -> Optional[str]:
    t = _text(url, 2000)
    if not t:
        return None
    try:
        host = urlparse(t).hostname
    except ValueError:  # noqa: silent — an unparseable referrer travels as null; nothing is written or lost
        return None
    return host[:120] if host else None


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


def click_ids(conv: dict) -> dict:
    out = {}
    for k in ("gclid", "msclkid", "fbclid", "kayak_click_id"):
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


def campaign_rows(convs: list[dict], leads: dict[str, dict], tz: ZoneInfo) -> list[dict]:
    """One row per day, site, source, medium and campaign, with what came of the chats started there. `wrote` is
    null when the database has no activity clock (last_user_message_at, migration 024) to count it from."""
    acc: dict[tuple, dict] = {}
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


def _totals(rows: list[dict]) -> dict:
    out = {k: sum(r[k] for r in rows) for k in ("chats", "contacts", "confirmed", "in_crm")}
    out["wrote"] = None if any(r["wrote"] is None for r in rows) else sum(r["wrote"] for r in rows)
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
    convs, leads = await db.get_marketing_chats(_iso(since), _iso(until))
    rows = campaign_rows(convs, leads, tz)
    out = {
        "from": d_from.isoformat(),
        "to": d_to.isoformat(),
        "tz": str(tz),
        "generated_at": _iso(datetime.now(timezone.utc)),
        "complete": until <= datetime.now(timezone.utc),
        "rows": rows,
        "totals": _totals(rows),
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


async def run_marketing_webhook() -> dict:
    """Every minute: post the events since the last one taken, up to WEBHOOK_PAGES_PER_RUN batches."""
    state = "off"
    sent = 0
    if not flag("MARKETING_WEBHOOK", False):
        return {"state": state}
    url, secret = webhook_target()
    if not url:
        MARKETING_HEALTH["webhook_not_configured"] += 1
        return {"state": "not_configured"}
    r = get_redis()
    if r is None:
        MARKETING_HEALTH["webhook_redis_failed"] += 1
        return {"state": "no_redis"}
    MARKETING_HEALTH["webhook_runs"] += 1
    try:
        raw = await r.get(WEBHOOK_CURSOR_KEY)
    except Exception as e:  # noqa: BLE001 — any Redis failure: this run sends nothing, the next one tries again
        redis_failed("marketing webhook cursor read", e)
        logger.warning(f"[marketing] webhook cursor read failed: {type(e).__name__}: {e}")
        MARKETING_HEALTH["webhook_redis_failed"] += 1
        return {"state": "redis_failed"}
    try:
        pos = decode_cursor(raw) if raw else None
    except FeedError as e:
        logger.error(f"[marketing] webhook cursor not readable ({e}); starting {FIRST_LOOKBACK} back")
        pos = None
    if pos is None:
        # Where it starts is kept before anything is posted: a first post that fails is tried again from there,
        # not from an hour before each later run (CodeRabbit #315). Not kept, nothing is posted.
        pos = start_cursor(None)
        try:
            await r.set(WEBHOOK_CURSOR_KEY, encode_cursor(pos))
        except Exception as e:  # noqa: BLE001 — no start kept: this run posts nothing, the next one tries again
            redis_failed("marketing webhook cursor write", e)
            logger.warning(f"[marketing] webhook start not kept: {type(e).__name__}: {e}")
            MARKETING_HEALTH["webhook_redis_failed"] += 1
            return {"state": "redis_failed", "sent": sent}
    state = "empty"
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
            MARKETING_HEALTH["webhook_posts"] += 1
            MARKETING_HEALTH["webhook_events"] += len(events)
            MARKETING_HEALTH["webhook_last_ok_at"] = _iso(datetime.now(timezone.utc))
            sent += len(events)
            state = "sent"
        if new_pos != pos:
            try:
                await r.set(WEBHOOK_CURSOR_KEY, encode_cursor(new_pos))
            except Exception as e:  # noqa: BLE001 — what went is posted again next run, and dropped by its id there
                redis_failed("marketing webhook cursor write", e)
                logger.warning(f"[marketing] webhook cursor write failed: {type(e).__name__}: {e}")
                MARKETING_HEALTH["webhook_redis_failed"] += 1
                return {"state": "redis_failed", "sent": sent}
        pos = new_pos
        if not more:
            break
    return {"state": state, "sent": sent}


def health() -> dict:
    url, _secret = webhook_target()
    return {**MARKETING_HEALTH, "webhook_on": bool(flag("MARKETING_WEBHOOK", False)), "webhook_configured": bool(url)}
