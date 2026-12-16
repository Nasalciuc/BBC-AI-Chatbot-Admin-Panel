"""The chat's summary: conversations.summary, the panel's "What it understood", the WhatsApp hand-off and the leads
list read it.

#4716 (16 Dec 2026): the summary was due when len(history) + 2 was a multiple of 5, and the history the turn reads is
its last 10 messages. From the 10th message on the count stayed at 12, so the summary was written at the 5th and the
10th message and never again: 112 of the 381 chats of 1-16 Dec with five messages or more had more than 12, and kept
a summary of their first ten. Nathalie's said the travellers were not confirmed after she wrote "1", and read only
the last ten messages, so a long chat lost the route the client gave at the start.

Now the count is the chat's own (conversations.message_count, kept by the database at each message, read when the
turn starts), with the messages this turn added; and the summary is written with what the lead holds, so the route,
the dates and the travellers it says are the ones the agent finds on the trip card.
"""

import asyncio
import logging
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# A summary from the 5th message, then each time the chat's message count passes another multiple of 5.
EVERY = 5
# The last messages the summary reads; what came before is on the lead.
WINDOW = 10

SYSTEM = (
    "Summarize this business class flight booking conversation for the sales agent, in English, in exactly 2 "
    "sentences. Focus on: route, dates, passenger count, budget, and current status (browsing/interested/ready to "
    "book). The lines under 'Saved on the lead' are what the booking system holds: go by them over the messages. "
    "When it holds no route, say the route is not confirmed yet, even if the messages name one."
)

_LABELS = {"user": "Customer", "agent": "Agent", "system": "System note"}


def due(count_before, added: int) -> bool:
    """A summary is due this turn: the chat's message count passes a multiple of EVERY, from the EVERY-th message.

    `count_before`: conversations.message_count as read when the turn started (the client's message not saved yet);
    a value that is no count reads as 0, so the summary waits for the next multiple. `added`: the messages this turn
    saved (the client's, ours)."""
    try:
        before = max(int(count_before or 0), 0)
    except (TypeError, ValueError) as e:
        logger.info(f"summary: message_count is no count, read as 0 ({type(e).__name__}: {e})")
        before = 0
    after = before + max(int(added or 0), 0)
    return after >= EVERY and after // EVERY > before // EVERY


def lead_lines(lead: Optional[dict]) -> list[str]:
    """What the lead holds that a summary says: the route, the dates, the travellers, the cabin, the trip type."""
    lead = lead if isinstance(lead, dict) else {}
    origin, destination = lead.get("origin_code"), lead.get("destination_code")
    lines = [f"Route: {origin} → {destination}" if origin and destination
             else f"Route: from {origin}, destination not confirmed yet" if origin
             else f"Route: to {destination}, departure city not confirmed yet" if destination
             else "Route: not confirmed yet"]
    for key, label in (("departure_date", "Departure"), ("return_date", "Return"), ("passengers", "Travellers"),
                       ("cabin_class", "Cabin"), ("trip_type", "Trip type")):
        if lead.get(key) not in (None, ""):
            lines.append(f"{label}: {lead[key]}")
    return lines


def transcript(messages: list) -> str:
    """The messages the summary reads, one a line: the client is the Customer, a person of ours the Agent, a note of
    the system's a System note, the bot the Assistant."""
    out = []
    for m in (messages or [])[-WINDOW:]:
        if isinstance(m, dict) and m.get("content"):
            out.append(f"{_LABELS.get(m.get('role'), 'Assistant')}: {m['content']}")
    return "\n".join(out)


def prompt_input(lead: Optional[dict], messages: list) -> str:
    """The summary's input: what the lead holds, then the last messages."""
    saved = "\n".join(f"- {line}" for line in lead_lines(lead))
    return f"Saved on the lead:\n{saved}\n\nLast messages:\n{transcript(messages)}"


async def refresh(cid: str, lead: Optional[dict], summarize: Optional[Callable] = None) -> str:
    """Writes the chat's summary from its last WINDOW messages and `lead` (the lead as this turn left it).

    "written"; "nothing" when there is nothing to summarize or the model gave no text (the summary stays as it was);
    "failed" when a read, the model or the write broke (logged). The caller counts "failed" in /health."""
    from app.db import supabase as db

    summarize = summarize or _haiku
    messages: list = []
    text: Optional[str] = None
    cost: float = 0.0
    try:
        messages = await db.get_recent_messages(cid, limit=WINDOW, raise_errors=True)
    except Exception as e:
        logger.warning(f"[{cid}] summary: the messages could not be read ({type(e).__name__})")
        return "failed"
    if not transcript(messages):
        return "nothing"
    try:
        text, cost = await asyncio.to_thread(summarize, SYSTEM, prompt_input(lead, messages), "summary")
    except Exception as e:
        logger.warning(f"[{cid}] summary: the model failed ({type(e).__name__})")
        return "failed"
    if not (text or "").strip():
        logger.info(f"[{cid}] summary: the model gave no text, the summary stays as it was")
        return "nothing"
    saved = await db.update_conversation(cid, {"summary": text.strip()})
    if saved is None:
        logger.warning(f"[{cid}] summary: not saved (update_conversation answered nothing)")
        return "failed"
    logger.info(f"[{cid}] Summary updated ({len(messages)} messages read, cost=${cost or 0:.4f})")
    return "written"


def _haiku(system: str, user: str, task: str):
    from app.ai.claude import call_haiku

    return call_haiku(system, user, task)
