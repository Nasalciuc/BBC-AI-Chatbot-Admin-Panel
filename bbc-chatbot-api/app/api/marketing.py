"""The marketing team's campaign feed, read with their key (contracts/marketing.md; app/services/marketing_feed.py).

GET /api/integration/marketing/campaigns  what the chat brought in a window, by day, site, source, medium, campaign
GET /api/integration/marketing/events     the events after a cursor (the same ones the webhook posts)

Auth: `X-API-Key: <MARKETING_API_KEY>`, compared in constant time. No key set: 503 for every request, so a feed
nobody set up never answers. Read only: nothing here writes, and no answer carries a name, an e-mail or a phone.
"""

import hmac
import logging
import time
from collections import defaultdict
from threading import Lock
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from config.settings import settings
from app.security.client_ip import client_ip
from app.services import marketing_feed as feed

logger = logging.getLogger(__name__)

router = APIRouter()

# Their monitoring polls; a minute of this is far more than it needs, and still bounds a leaked key.
RATE_PER_MINUTE = 120
_hits: dict[str, list[float]] = defaultdict(list)
_hits_lock = Lock()


def _rate_limit(ip: str) -> None:
    now = time.monotonic()
    with _hits_lock:
        hits = _hits[ip]
        hits[:] = [t for t in hits if t > now - 60]
        if len(hits) >= RATE_PER_MINUTE:
            feed.MARKETING_HEALTH["rate_limited"] += 1
            raise HTTPException(429, "Too many requests")
        hits.append(now)
        # An address idle for a minute is forgotten, so callers that came once never pile up (CodeRabbit #315).
        if len(_hits) > 64:
            for k in [k for k, v in _hits.items() if not v or v[-1] <= now - 60]:
                _hits.pop(k, None)


async def require_marketing_key(request: Request) -> None:
    expected = (settings.marketing_api_key or "").strip()
    if not expected:
        feed.MARKETING_HEALTH["not_configured"] += 1
        raise HTTPException(503, "Marketing feed not set up")
    _rate_limit(client_ip(request, prefer_cf=False) or "unknown")
    given = (request.headers.get("x-api-key") or "").strip()
    if not given or not hmac.compare_digest(given.encode(), expected.encode()):
        feed.MARKETING_HEALTH["unauthorized"] += 1
        raise HTTPException(401, "Invalid API key")


@router.get("/integration/marketing/campaigns", dependencies=[Depends(require_marketing_key)])
async def marketing_campaigns(
    date_from: Optional[str] = Query(None, alias="from", description="First day, YYYY-MM-DD (default: 6 days before `to`)"),
    date_to: Optional[str] = Query(None, alias="to", description="Last day, YYYY-MM-DD, included (default: today)"),
    tz: Optional[str] = Query(None, description="IANA time zone the days are counted in (default: UTC)"),
):
    try:
        out = await feed.campaigns(date_from, date_to, tz)
    except feed.FeedError as e:
        feed.MARKETING_HEALTH["bad_request"] += 1
        raise HTTPException(400, str(e)) from e
    except Exception as e:  # noqa: BLE001 — a failed read is a 503 and counted; a partial total is never sent
        feed.MARKETING_HEALTH["read_failed"] += 1
        logger.error(f"[marketing] campaigns read failed: {type(e).__name__}: {e}")
        raise HTTPException(503, "Could not read the results, try again") from e
    feed.MARKETING_HEALTH["reads"] += 1
    return out


@router.get("/integration/marketing/events", dependencies=[Depends(require_marketing_key)])
async def marketing_events(
    cursor: Optional[str] = Query(None, max_length=2000, description="`next_cursor` of the previous page"),
    since: Optional[str] = Query(None, max_length=64, description="With no cursor: start here (ISO 8601; default: an hour ago)"),
    types: Optional[str] = Query(None, max_length=200, description="Comma-separated event types (default: all)"),
    limit: Optional[int] = Query(None, description=f"1 to {feed.EVENTS_MAX_LIMIT} (default {feed.EVENTS_DEFAULT_LIMIT})"),
):
    try:
        out = await feed.events_page(cursor, since, types, limit)
    except feed.FeedError as e:
        feed.MARKETING_HEALTH["bad_request"] += 1
        raise HTTPException(400, str(e)) from e
    except Exception as e:  # noqa: BLE001 — a failed read is a 503 and counted; the reader asks again, same cursor
        feed.MARKETING_HEALTH["events_read_failed"] += 1
        logger.error(f"[marketing] events read failed: {type(e).__name__}: {e}")
        raise HTTPException(503, "Could not read the events, try again") from e
    feed.MARKETING_HEALTH["events_reads"] += 1
    return out
