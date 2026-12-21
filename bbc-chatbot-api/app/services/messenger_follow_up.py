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
nothing is sent), "on", "off". A chat is decided once, whatever the answer, shadow's included (a chat shadow marked
gets no follow-up after the switch goes on): its metadata.messenger_follow_up says when and what became of it
(shadow, sending, sent, failed, unconfirmed), written BEFORE the send starts, so a process that stops in the middle
never writes twice. The chat is read again right before that mark, on a new clock: one an agent took, or whose
person wrote, or whose 23 hours ran out while its lead was read, is left alone. (Read, then marked: two steps, not
one. An agent who takes the chat between them still sees Skye's line arrive, once.) A send Messenger did not
confirm is not said to have gone: the agents get a line in the chat instead, owed until it is stored. A follow-up
left at "sending" (the process stopped in the middle, or what became of it could not be written) is never sent
again either: after STALE_MINUTES the agents get a line that says its end is not known. Nothing here logs what a
person wrote, a name or a contact.
"""

from __future__ import annotations

import logging
import uuid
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
# Chats written to a minute at the most, the longest quiet first, and the pages of BATCH rows read to find them:
# a row with a contact, or not a sales chat, is told only on the row (due), and must not stand in the way of one
# behind it.
BATCH = 20
PAGES = 10
# A follow-up still "sending" after this long is not in flight any more: how it ended was not written.
STALE_MINUTES = 5
MODEL = "follow_up"
# What _one answers when a switch changed under the run: nothing more is decided or sent this minute.
STOP = "stop"

ASK_CONTACT = ("Hi again, it's Skye from BuyBusinessClass. I still have your trip here. What is the best e-mail or "
               "phone number for a consultant to send you the options?")
ASK_TRIP = ("Hi again, it's Skye from BuyBusinessClass. If you still need business class flights, tell me where you "
            "are flying from and to, and roughly when, and a consultant will check the options for you.")
UNCONFIRMED_NOTE = ("Skye's follow-up may not have reached the client on Messenger: Messenger did not confirm it. "
                    "It is not shown above.")
UNRECORDED_NOTE = ("Skye's follow-up to this client on Messenger was started and how it ended was not recorded. "
                   "It may or may not have reached the client.")

FOLLOW_UP_HEALTH: dict[str, int] = {
    "would_send": 0,     # shadow: chats that would have been written to (each counted once)
    "sent": 0,           # follow-ups Messenger took
    "failed": 0,         # follow-ups known not to have gone (the window closed, the person unreachable, the gateway)
    "unconfirmed": 0,    # follow-ups Messenger did not confirm: maybe with the person, never sent again
    "read_failed": 0,    # runs that could not read the chats, or a chat's lead
    "mark_failed": 0,    # chats whose decision could not be written: nothing sent, tried again next minute
    "row_unsaved": 0,    # tries to store the line of a follow-up that went that failed: owed, tried again next minute
    "no_target": 0,      # Messenger chats with no Page and person to write to
    "note_unsaved": 0,   # tries to store the agents' line about a follow-up that failed: owed, tried again next minute
    "unrecorded": 0,     # follow-ups left at "sending" whose end is not known: the agents were told, never sent again
}


def health() -> dict:
    return {**FOLLOW_UP_HEALTH, "mode": mode()}


def mode() -> str:
    """shadow unless the flag says on or off: a value that is neither sends nothing."""
    raw = str(flag(FLAG, "shadow") or "").strip().lower()
    return raw if raw in MODES else "shadow"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def line_id(conversation_id: str) -> str:
    """The id of Skye's follow-up line in a chat: one a chat, so a save made again never shows it twice."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"messenger-follow-up-line:{conversation_id}"))


def note_id(conversation_id: str) -> str:
    """The id of a chat's "not confirmed" line: one a chat, so a save made again never shows it twice."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"messenger-follow-up-note:{conversation_id}"))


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
    await _owed_notes()
    now = _now()
    after = (now - timedelta(hours=WINDOW_HOURS)).isoformat()
    before = (now - timedelta(minutes=AFTER_MINUTES)).isoformat()
    after_id: Optional[str] = None
    seen: set = set()
    taken = 0
    for _ in range(PAGES):
        try:
            rows = await db.get_messenger_follow_up_candidates(after, before, limit=BATCH, after_id=after_id)
        except Exception as e:
            FOLLOW_UP_HEALTH["read_failed"] += 1
            logger.error(f"[follow-up] the chats could not be read: {type(e).__name__}: {e}")
            return {**out, "state": "read_failed"}
        for conv in rows:
            if conv.get("id") in seen or taken >= BATCH:
                continue
            seen.add(conv.get("id"))
            if not due(conv, now):
                continue
            taken += 1
            try:
                what = await _one(conv, how)
            except Exception as e:
                FOLLOW_UP_HEALTH["failed"] += 1
                what = "failed"
                logger.error(f"[follow-up] conv {conv.get('id')}: not followed up: {type(e).__name__}: {e}")
            if what == STOP:
                return out
            if what in out:
                out[what] += 1
        # The next page starts after this one's last row: the read is in the order of the person's last message,
        # then of the id, so chats of one instant on either side of a page's end are not passed over.
        last = rows[-1].get("last_user_message_at") if rows else None
        last_id = rows[-1].get("id") if rows else None
        if taken >= BATCH or len(rows) < BATCH or not last or (last, last_id) == (after, after_id):
            break
        after, after_id = last, last_id
    return out


async def _mark(cid: str, mark: dict) -> bool:
    from app.db import supabase as db

    return bool(await db.patch_conversation_presence(cid, {KEY: mark}))


async def _one(conv: dict, how: str) -> Optional[str]:
    """One chat's follow-up: "would_send", "sent", "failed" (also not confirmed), None when nothing was decided
    (its lead or the chat not read, its decision not written: the next minute tries again; or the chat is no longer
    owed it), or STOP when a switch changed since the run began."""
    from app.db import supabase as db
    from app.services import messenger_channel

    cid = conv["id"]
    meta = conv.get("metadata") or {}
    target = meta.get("messenger") if isinstance(meta.get("messenger"), dict) else {}
    if not (target.get("page_id") and target.get("psid")):
        FOLLOW_UP_HEALTH["no_target"] += 1
        logger.warning(f"[follow-up] conv {cid}: a Messenger chat with nobody to write to")
        return None
    text = ""
    if how != "shadow":
        lead = await db.get_lead_trip(cid)
        if lead is None:
            FOLLOW_UP_HEALTH["read_failed"] += 1
            return None
        text = words(lead)
    # The chat as it is NOW, on a new clock: the row in hand was read before this chat's turn came (other chats'
    # sends, this one's lead). An agent may have taken it since, its person may have written, its window closed.
    # In shadow too: its mark is a decision like any other.
    fresh = await db.get_messenger_follow_up_chat(cid)
    if fresh is None:
        FOLLOW_UP_HEALTH["read_failed"] += 1
        return None
    at = _now()
    if not due(fresh, at):
        logger.info(f"[follow-up] conv {cid}: no longer owed it, left alone")
        return None
    # The switches as they are now, not as the run found them: the flags are read again while a run waits on the
    # database and on Messenger. Turned off or changed, nothing more is decided: no chat's one decision is spent.
    if mode() != how or not messenger_channel.enabled():
        logger.info("[follow-up] a switch changed under the run: nothing more this minute")
        return STOP
    if how == "shadow":
        if not await _mark(cid, {"state": "shadow", "at": at.isoformat()}):
            FOLLOW_UP_HEALTH["mark_failed"] += 1
            return None
        FOLLOW_UP_HEALTH["would_send"] += 1
        logger.info(f"[follow-up] conv {cid}: would be written to (shadow)")
        return "would_send"
    # The decision first: a process that stops after this line never writes to the chat twice.
    # ("note": "owed" from here: if what became of the send is never written, _owed_notes finds the chat.)
    if not await _mark(cid, {"state": "sending", "at": at.isoformat(), "note": "owed"}):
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
    # Sent or not confirmed, a line is owed to the chat until it is stored: Skye's own, or the agents'.
    mark = {"state": state, "at": at.isoformat(), **({"why": kind} if kind else {}),
            **({"note": "owed"} if state in ("sent", "unconfirmed") else {}),
            **({"words": "contact" if text == ASK_CONTACT else "trip"} if state == "sent" else {})}
    if not await _mark(cid, mark):
        # It reads "sending" for good: never sent again, which is the point of the mark. In STALE_MINUTES the
        # agents are told its end is not known (_owed_notes).
        logger.warning(f"[follow-up] conv {cid}: what became of its follow-up ({state}) was not written")
    if state == "sent":
        if not await _keep(cid, mark):
            FOLLOW_UP_HEALTH["row_unsaved"] += 1
            logger.error(f"[follow-up] conv {cid}: sent, and its line was not stored in the chat: owed")
        logger.info(f"[follow-up] conv {cid}: sent")
        return "sent"
    if state == "unconfirmed":
        await _say(cid, mark)
    logger.warning(f"[follow-up] conv {cid}: not sent ({kind or 'no answer'}, {state})")
    return "failed"


async def _keep(cid: str, mark: dict, late: bool = False) -> bool:
    """Skye's line of a follow-up that went, stored in the chat under its one id (a save made again brings the row
    stored before) and shown live. True once it is stored: the mark then stops saying it is owed. Not stored, a
    later run stores it (_owed_notes, `late`): only the line, never the send, and under the time it went, so a
    person's answer that came meanwhile stays after it in the thread."""
    from app.services.conversation_service import add_message

    text = ASK_CONTACT if mark.get("words") == "contact" else ASK_TRIP
    went = _when(mark.get("at")) if late else None
    row = await add_message(cid, "ai", text, model_used=MODEL, outbound=False, message_id=line_id(cid),
                            **({"created_at": went.isoformat()} if went else {}))
    if not row:
        return False
    await _show(cid, row)
    if not await _mark(cid, {**mark, "note": "said"}):
        logger.warning(f"[follow-up] conv {cid}: its line is stored, and that was not written: kept again next minute")
    return True


async def _show(cid: str, row: dict) -> None:
    """Skye's stored line to the panel that has the chat open: add_message publishes no AI row (a reply's own
    stream brings it), and a panel on the live stream does not poll, so without this the agent saw the line only
    after the next refetch."""
    try:
        from app.realtime.manager import manager
        await manager.push_stream_end(cid, dict(row))
    except Exception as e:
        logger.warning(f"[follow-up] conv {cid}: its line is stored and was not shown live: {type(e).__name__}: {e}")


async def _say(cid: str, mark: dict, note: str = UNCONFIRMED_NOTE) -> bool:
    """The agents' line about a follow-up that is not known to have gone, under the chat's one id for it (a save
    made again brings the row stored before). True once it is stored AND the mark says so: until then the mark
    keeps saying it is owed, and the next minute tries (the line is never shown twice)."""
    from app.services.conversation_service import add_message

    if not await add_message(cid, "system", note, model_used="template", outbound=False, message_id=note_id(cid)):
        FOLLOW_UP_HEALTH["note_unsaved"] += 1
        logger.warning(f"[follow-up] conv {cid}: the agents' line about its follow-up was not stored, owed")
        return False
    if not await _mark(cid, {**mark, "note": "said"}):
        logger.warning(f"[follow-up] conv {cid}: its line is stored, and that was not written: said again next minute")
        return False
    return True


async def _owed_notes() -> None:
    """The lines still owed to a chat: Skye's own for a follow-up that went and could not be stored then, the
    agents' for one Messenger did not confirm, and for one left at "sending" for STALE_MINUTES (its end never
    written). Only the line, never the send."""
    from app.db import supabase as db

    try:
        rows = await db.get_messenger_follow_up_notes_owed(limit=BATCH)
    except Exception as e:
        FOLLOW_UP_HEALTH["read_failed"] += 1
        logger.warning(f"[follow-up] the lines still owed could not be read: {type(e).__name__}: {e}")
        return
    for conv in rows:
        meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
        mark = meta.get(KEY) if isinstance(meta.get(KEY), dict) else {}
        if not conv.get("id") or mark.get("note") != "owed":
            continue
        try:
            if mark.get("state") == "sent":
                if not await _keep(conv["id"], mark, late=True):
                    FOLLOW_UP_HEALTH["row_unsaved"] += 1
                continue
            if mark.get("state") != "sending":
                await _say(conv["id"], mark)
                continue
            began = _when(mark.get("at"))
            if began is not None and _now() - began < timedelta(minutes=STALE_MINUTES):
                continue        # in flight: its own run writes what became of it
            if await _say(conv["id"], {**mark, "state": "unrecorded"}, UNRECORDED_NOTE):
                FOLLOW_UP_HEALTH["unrecorded"] += 1
                logger.error(f"[follow-up] conv {conv['id']}: left at sending, its end not known: the agents told")
        except Exception as e:
            FOLLOW_UP_HEALTH["note_unsaved"] += 1
            logger.warning(f"[follow-up] conv {conv.get('id')}: its owed line failed: {type(e).__name__}: {e}")
