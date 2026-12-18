"""The idle backstop: open chats nobody will answer leave "All active" (every 10 minutes).

18 Dec 2026, "All active" held 27 chats and none was waiting for anyone. The site's own closes read the client
leaving the page (stale presence) or send the chat's lead (the abandoned sweep): a chat with no presence signal and
no contact passed both and stayed open for days (#4512 since 10 Dec). WhatsApp chats are left alone by both, so the
ones handed to the CRM's people stayed open too, shown as "AI is answering".

What closes here (status closed, closed_at; only while no agent holds the chat, as the sweep's close):
- a WhatsApp chat the CRM has (handed over, or closed by the CRM's refusal): at once;
- a WhatsApp chat quiet for whatsapp_channel.THREAD_DAYS: the thread is over, the next message starts a new chat;
- a site or Messenger chat with no contact, quiet for IDLE_HOURS.
A chat with a contact on the site is the abandoned sweep's and the agents': never closed here. Closed is not the end
of a chat: a client who writes again opens it (app.api.chat), and a WhatsApp or Messenger message goes on in it while
the thread lasts.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)

IDLE_HOURS = 24
READ_LIMIT = 500

IDLE_CLOSE_HEALTH: dict[str, int] = {
    "whatsapp_crm": 0,        # WhatsApp chats the CRM has, closed in the panel
    "whatsapp_quiet": 0,      # WhatsApp chats quiet past the thread's days
    "no_contact_quiet": 0,    # site or Messenger chats with no contact, quiet IDLE_HOURS
    "taken_meanwhile": 0,     # an agent took the chat between the read and the close: left open
    "close_failed": 0,        # closes that failed (tried again at the next run)
    "read_failed": 0,         # runs that could not read the chats
    "read_full": 0,           # runs that read as many chats as they may: the newest wait for a later run
}


def health() -> dict:
    return dict(IDLE_CLOSE_HEALTH)


def _when(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as e:
        logger.warning(f"[idle] a time that is not one ({e}), left out")
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _last_activity(conv: dict) -> Optional[datetime]:
    times = [t for t in (_when(conv.get(k)) for k in ("created_at", "last_user_message_at", "last_reply_at")) if t]
    return max(times) if times else None


def reason(conv: dict, now: datetime) -> Optional[str]:
    """Why this open chat is closed now (an IDLE_CLOSE_HEALTH key), or None to leave it open."""
    from app.services import whatsapp_channel

    if conv.get("status") == "needs_agent":
        return None  # a client who asked for a person waits for one: the queue's, never closed here
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    last = _last_activity(conv)
    quiet = (now - last) if last else None
    if whatsapp_channel.is_whatsapp(meta):
        if meta.get(whatsapp_channel.STATE_KEY) in ("handover", "closed"):
            return "whatsapp_crm"
        if quiet is not None and quiet >= timedelta(days=whatsapp_channel.THREAD_DAYS):
            return "whatsapp_quiet"
        return None
    if (conv.get("visitor_email") or "").strip() or (conv.get("visitor_phone") or "").strip():
        return None
    if quiet is not None and quiet >= timedelta(hours=IDLE_HOURS):
        return "no_contact_quiet"
    return None


async def run_close_idle_chats() -> dict:
    """One run of the backstop. Never raises: a failed read or close is counted and tried again next run."""
    from app.db import supabase as db

    now = datetime.now(timezone.utc)
    closed = 0
    try:
        rows = await db.get_idle_open_conversations((now - timedelta(hours=1)).isoformat(), limit=READ_LIMIT)
    except Exception as e:
        IDLE_CLOSE_HEALTH["read_failed"] += 1
        logger.error(f"[idle] the open chats could not be read: {type(e).__name__}: {e}")
        return {"closed": 0, "read_failed": True}
    if len(rows) >= READ_LIMIT:
        # Oldest first: chats never closed here (a contact, a client waiting) could hold every place of the read.
        IDLE_CLOSE_HEALTH["read_full"] += 1
        logger.warning(f"[idle] {len(rows)} open chats read, the most a run reads: newer ones wait for a later run")
    for conv in rows:
        why = reason(conv, now)
        if why is None:
            continue
        outcome, _code = await db.close_conversation_if_unowned(conv["id"], {
            "status": "closed",
            "closed_at": now.isoformat(),
        })
        if outcome == "closed":
            closed += 1
            IDLE_CLOSE_HEALTH[why] += 1
            logger.info(f"[idle] conv {conv['id']}: closed ({why})")
        elif outcome == "owned":
            IDLE_CLOSE_HEALTH["taken_meanwhile"] += 1
        else:
            IDLE_CLOSE_HEALTH["close_failed"] += 1
    return {"closed": closed}
