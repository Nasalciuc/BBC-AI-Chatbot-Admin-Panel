"""The chat's public door (the widget's routes) and the ids that never come through it (20 Dec 2026).

A WhatsApp or Messenger chat's visitor id is made from the phone number or the Page's id for the person
(whatsapp_channel.visitor_id_for, messenger_channel.visitor_id_for): whoever knows the number can work the id out.
On the widget's routes that id was enough to find the chat, read it and write into it. Those chats are written only
by their channel, which calls the chat's turn in-process (never over HTTP), so a request that names such an id on a
widget route is never the client: it is refused here, before any route runs.

Also here: the chats with no visitor id at all ("ownerless": made by a caller that sent none; the widget always
sends one). They stay open as before and are counted; OWNERLESS_CHATS_REFUSE (app.flags, off) refuses them once the
count says nobody real uses them.
"""

import logging
from typing import Any, Optional

from fastapi import HTTPException, Request

from app.flags import flag

logger = logging.getLogger(__name__)

CHANNEL_PREFIXES = ("wa-", "msgr-")

# /health/detail → chat_door.
CHAT_DOOR_HEALTH: dict = {"channel_id_refused": 0, "ownerless": 0, "ownerless_refused": 0}


def is_channel_id(value: Any) -> bool:
    """Whether `value` is a visitor id only a channel makes (WhatsApp, Messenger)."""
    return isinstance(value, str) and value.strip().lower().startswith(CHANNEL_PREFIXES)


async def _named_ids(request: Request) -> list:
    """Every place a widget route reads a visitor id from: the path, the header, the query, the JSON body."""
    named = [request.path_params.get("visitor_id"), request.headers.get("x-visitor-id"),
             request.query_params.get("vid")]
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        try:
            body = await request.json()
        except Exception:  # noqa: silent — a body that is no JSON names no id; the route's own 422 follows
            body = None
        if isinstance(body, dict):
            named.append(body.get("visitor_id"))
    return named


async def refuse_channel_ids(request: Request) -> None:
    """FastAPI dependency of the widget's router: 403 for a request that names a channel's visitor id."""
    if any(is_channel_id(v) for v in await _named_ids(request)):
        CHAT_DOOR_HEALTH["channel_id_refused"] += 1
        logger.warning(f"[chat-door] a channel's visitor id on a widget route, refused: {request.method} "
                       f"{request.scope.get('route').path if request.scope.get('route') else 'route'}")
        raise HTTPException(status_code=403, detail="Access denied")


def ownerless(conversation_id: Optional[str]) -> None:
    """A chat with no visitor id is being read or written through the widget's door: counted, and refused (403)
    with OWNERLESS_CHATS_REFUSE on."""
    CHAT_DOOR_HEALTH["ownerless"] += 1
    if flag("OWNERLESS_CHATS_REFUSE", False):
        CHAT_DOOR_HEALTH["ownerless_refused"] += 1
        logger.warning(f"[chat-door] a chat with no visitor id, refused: {(conversation_id or '')[:8]}")
        raise HTTPException(status_code=403, detail="Access denied")


def _reset_for_tests() -> None:
    CHAT_DOOR_HEALTH.update(channel_id_refused=0, ownerless=0, ownerless_refused=0)
