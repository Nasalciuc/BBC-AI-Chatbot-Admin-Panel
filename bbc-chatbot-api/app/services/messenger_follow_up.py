"""Skye writes once more on Messenger when a person went quiet before leaving a contact (every minute).

21 Dec 2026: two sales chats on Messenger stood in the line for hours. Skye had asked her question and the person
had not answered; she only ever speaks when spoken to, so nothing more was said, and neither chat had a route with a
contact for a lead. On the site a card or the form catches such a visitor again. On Messenger nothing does.

What goes out, with MESSENGER_FOLLOW_UP on: ONE message a chat, to a sales chat on Messenger that
- is open, in AI mode, held by no agent (an agent's chat is theirs to write in);
- has no e-mail and no phone (with a contact the chat is the agents' and the CRM's);
- last heard from the person between AFTER_MINUTES and WINDOW_HOURS ago: Messenger lets a Page write for 24 hours
  after a person's message, and WINDOW_HOURS stays an hour inside that;
- was not written in from the Page's inbox lately, while MESSENGER_INBOX_QUIET is on.
The words are fixed lines, never the model's: the contact when the lead already has the route, the route and the
dates when it does not. No price, no long dash.

MESSENGER_FOLLOW_UP (app.flags): "shadow" (the default: a chat that would be written to is counted and marked,
nothing is sent), "on", "off". A chat is decided once, whatever the answer: its metadata.messenger_follow_up says
when and what became of it (shadow, sending, sent, failed, unconfirmed), written BEFORE the send starts, so a
process that stops in the middle never writes twice. A send Messenger did not confirm is not said to have gone:
the agents get a line in the chat instead. Nothing here logs what a person wrote, a name or a contact.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.flags import flag

logger = logging.getLogger(__name__)

FLAG = "MESSENGER_FOLLOW_UP"
MODES = ("shadow", "on", "off")
KEY = "messenger_follow_up"
# How long the person has been quiet before Skye writes again, and how long after their last message she still may.
AFTER_MINUTES = 20
WINDOW_HOURS = 23
# Chats read a minute, the longest quiet first.
BATCH = 20
MODEL = "follow_up"

ASK_CONTACT = ("Hi again, it's Skye from BuyBusinessClass. I still have your trip here. What is the best e-mail or "
               "phone number for a consultant to send you the options?")
ASK_TRIP = ("Hi again, it's Skye from BuyBusinessClass. If you still need business class flights, tell me where you "
            "are flying from and to, and roughly when, and a consultant will check the options for you.")
UNCONFIRMED_NOTE = ("Skye's follow-up may not have reached the client on Messenger: Messenger did not confirm it. "
                    "It is not shown above.")

FOLLOW_UP_HEALTH: dict[str, int] = {
    "would_send": 0,     # shadow: chats that would have been written to (each counted once)
    "sent": 0,           # follow-ups Messenger took
    "failed": 0,         # follow-ups known not to have gone (the window closed, the person unreachable, the gateway)
    "unconfirmed": 0,    # follow-ups Messenger did not confirm: maybe with the person, never sent again
    "read_failed": 0,    # runs that could not read the chats, or a chat's lead
    "mark_failed": 0,    # chats whose decision could not be written: nothing sent, tried again next minute
    "row_unsaved": 0,    # follow-ups sent whose line could not be stored in the chat
    "no_target": 0,      # Messenger chats with no Page and person to write to
}


def health() -> dict:
    return {**FOLLOW_UP_HEALTH, "mode": mode()}


def mode() -> str:
    """shadow unless the flag says on or off: a value that is neither sends nothing."""
    raw = str(flag(FLAG, "shadow") or "").strip().lower()
    return raw if raw in MODES else "shadow"


def _when(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as e:
        logger.warning(f"[follow-up] a time that is not one ({e}), left out")
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def due(conv: dict, now: datetime) -> bool:
    """Whether this chat is owed the follow-up now (the read's own filters, checked again on the row: the row is what
    is acted on)."""
    from app.services import messenger_channel

    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    if meta.get("chat_channel") != "messenger" or meta.get(KEY):
        return False
    if conv.get("mode") not in (None, "ai") or conv.get("assigned_agent_id"):
        return False
    if (conv.get("tunnel") or "sales") != "sales" or conv.get("status") not in ("active", "needs_agent"):
        return False
    if (conv.get("visitor_email") or "").strip() or (conv.get("visitor_phone") or "").strip():
        return False
    wrote = _when(conv.get("last_user_message_at"))
    if wrote is None:
        return False
    quiet = now - wrote
    if quiet < timedelta(minutes=AFTER_MINUTES) or quiet >= timedelta(hours=WINDOW_HOURS):
        return False
    if messenger_channel.inbox_quiet() and messenger_channel._inbox_spoke(meta):
        return False
    return True


def words(lead: dict) -> str:
    """The contact when the trip is known, the trip when it is not."""
    return ASK_CONTACT if (lead.get("origin_code") and lead.get("destination_code")) else ASK_TRIP


async def run_messenger_follow_up() -> dict:
    """One run. Never raises: what fails is counted and, where nothing went out, tried again the next minute."""
    from app.db import supabase as db
    from app.services import messenger_channel

    how = mode()
    out = {"state": how, "would_send": 0, "sent": 0, "failed": 0}
    if how == "off" or not messenger_channel.enabled():
        return {**out, "state": "off"}
    now = datetime.now(timezone.utc)
    try:
        rows = await db.get_messenger_follow_up_candidates(
            (now - timedelta(hours=WINDOW_HOURS)).isoformat(), (now - timedelta(minutes=AFTER_MINUTES)).isoformat(),
            limit=BATCH)
    except Exception as e:
        FOLLOW_UP_HEALTH["read_failed"] += 1
        logger.error(f"[follow-up] the chats could not be read: {type(e).__name__}: {e}")
        return {**out, "state": "read_failed"}
    for conv in rows:
        if not due(conv, now):
            continue
        try:
            what = await _one(conv, how, now)
        except Exception as e:
            FOLLOW_UP_HEALTH["failed"] += 1
            what = "failed"
            logger.error(f"[follow-up] conv {conv.get('id')}: not followed up: {type(e).__name__}: {e}")
        if what in out:
            out[what] += 1
    return out


async def _one(conv: dict, how: str, now: datetime) -> Optional[str]:
    """One chat's follow-up: "would_send", "sent", "failed" (also not confirmed), or None when nothing was decided
    (its lead not read, its decision not written: the next minute tries again)."""
    from app.db import supabase as db
    from app.services import messenger_channel
    from app.services.conversation_service import add_message

    cid = conv["id"]
    meta = conv.get("metadata") or {}
    target = meta.get("messenger") if isinstance(meta.get("messenger"), dict) else {}
    if not (target.get("page_id") and target.get("psid")):
        FOLLOW_UP_HEALTH["no_target"] += 1
        logger.warning(f"[follow-up] conv {cid}: a Messenger chat with nobody to write to")
        return None
    if how == "shadow":
        if not await db.patch_conversation_presence(cid, {KEY: {"state": "shadow", "at": now.isoformat()}}):
            FOLLOW_UP_HEALTH["mark_failed"] += 1
            return None
        FOLLOW_UP_HEALTH["would_send"] += 1
        logger.info(f"[follow-up] conv {cid}: would be written to (shadow)")
        return "would_send"
    lead = await db.get_lead_trip(cid)
    if lead is None:
        FOLLOW_UP_HEALTH["read_failed"] += 1
        return None
    text = words(lead)
    # The decision first: a process that stops after this line never writes to the chat twice.
    if not await db.patch_conversation_presence(cid, {KEY: {"state": "sending", "at": now.isoformat()}}):
        FOLLOW_UP_HEALTH["mark_failed"] += 1
        logger.warning(f"[follow-up] conv {cid}: its decision not written, nothing sent")
        return None
    result = await messenger_channel.send(target["page_id"], target["psid"], [{"text": text}])
    kind = str((result.get("failed") or {}).get("kind") or "")
    if result.get("sent") and not kind:
        state = "sent"
    elif kind == "unknown" or result.get("parts_sent"):
        state = "unconfirmed"
    else:
        state = "failed"
    FOLLOW_UP_HEALTH[state] += 1
    if not await db.patch_conversation_presence(cid, {KEY: {"state": state, "at": now.isoformat(),
                                                           **({"why": kind} if kind else {})}}):
        # It reads "sending" for good: never sent again, which is the point of the mark.
        logger.warning(f"[follow-up] conv {cid}: what became of its follow-up ({state}) was not written")
    if state == "sent":
        if not await add_message(cid, "ai", text, model_used=MODEL, outbound=False):
            FOLLOW_UP_HEALTH["row_unsaved"] += 1
            logger.error(f"[follow-up] conv {cid}: sent, and its line was not stored in the chat")
        logger.info(f"[follow-up] conv {cid}: sent")
        return "sent"
    if state == "unconfirmed":
        await add_message(cid, "system", UNCONFIRMED_NOTE, model_used="template", outbound=False)
    logger.warning(f"[follow-up] conv {cid}: not sent ({kind or 'no answer'}, {state})")
    return "failed"
