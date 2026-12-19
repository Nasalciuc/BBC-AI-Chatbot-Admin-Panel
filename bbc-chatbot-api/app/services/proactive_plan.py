"""What the decider said earlier in this visit, and the cards it showed (owner, 19 Dec 2026: "Fă mai avansată logica
că e prea slabă").

Each decided moment of a visit is kept for the visit's next ones (the last MAX_STEPS, for LIFE_S): the model reads what
was said before and why, so a visit gets one line of thought instead of a new one at every moment, and a "never" holds
for the rest of the visit (the quote form's moment apart: a press of the form is news; proactive_decider.decide). Each
card shown at a weighed moment is kept too, under an id of its own (new_card_id) that /offer's answer carries: the
widget sends it back at /chat/init with the chat that card opened, and that chat is tagged with the card's value cell
(card_tag). proactive_value counts the chat's contact against the cell when the card itself was counted there. A chat
names only the card it was opened from: a card the widget dropped (a trip that changed under it, a popup, a prompt)
tags no chat, and a card the decider does not weigh carries no id, so its chat names none.

In Redis, where every process sees it, else in this process's memory (bounded, counted in /health "proactive_plan").
The steps are a list and each card a key of its own, each written in one step: a step and a card written at the same
moment never undo each other. A write that fails is kept in this process's memory, and every read adds what the memory
holds to what Redis gave: a "never" whose write failed still holds once Redis answers again. The keys hold the widget's
random visitor id and a card's id and, for a card, the address /offer read for it, hashed (the contacts are counted
once an address a day by it: proactive_value._read_contacts). A read or a write never waits more than TIMEOUT_S and
never raises: without the memory a moment is decided as if it were the visit's first, and a chat is tagged with nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from typing import Any, Optional

logger = logging.getLogger(__name__)

STEPS_KEY = "proactive:plan:{vid}:steps"
CARD_KEY = "proactive:plan:{vid}:card:{cid}"
LIFE_S = 1800
# A card is kept for its chat longer than the visit's steps: the widget keeps the card's opening across the session's
# pages, and a visitor may answer it later (the reviewer of #333).
CARD_LIFE_S = 6 * 3600
MAX_STEPS = 6
# The cards of one visit this process's memory keeps (a write to Redis that failed); Redis keeps each for LIFE_S.
MAX_CARDS = 8
TIMEOUT_S = 0.3
MEMORY_MAX = 5000

PLAN_HEALTH: dict = {
    "reads": 0, "read_failures": 0, "writes": 0, "write_failures": 0, "in_memory": 0, "tagged": 0,
    # Chats that named a card still being counted (they wait for it), and the ones it did not reach in time.
    "pending_waits": 0, "pending_slow": 0,
}

# The cards /offer has answered with whose count and write are still on their way (proactive_decider.card_shown_soon),
# in this process: a chat that names one waits for it, PENDING_WAIT_S at most, instead of finding no card (CodeRabbit:
# the answer leaves before the write). The API runs one process (Dockerfile: --workers 1), where both requests land.
# PENDING_WAIT_S covers the count's and the write's own bounded waits (four Redis calls of COUNT_TIMEOUT_S and one of
# TIMEOUT_S: 1.5 s): it runs out only when the process itself stalls.
PENDING_WAIT_S = 2.0
PENDING_MAX = 5000
_PENDING: dict = {}  # (visitor id, card id) -> asyncio.Event

# visitor id -> (expires at, monotonic s; {"steps": [...], "cards": {id: {...}}}), oldest first: what this process
# keeps of a visit when Redis is not there, or when a write to it failed.
_MEMORY: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()

_STEP_KEYS = ("moment", "age_s", "t", "action", "reason", "by", "at")
# `id`: the card's own (new_card_id). `counted`: the card was counted in its value cell (proactive_value.count_shown);
# only such a card tags its chat's contact with the cell. `ip`: the address /offer read for the card (the rate
# limiter's), hashed.
_CARD_KEYS = ("id", "cell", "trigger", "by", "model", "at", "counted", "ip")

_CARD_ID = re.compile(r"[0-9a-f]{12}")
_HASHED = re.compile(r"[0-9a-f]{20}")


def new_card_id() -> str:
    """A shown card's own id, made by /offer and carried by its answer: the widget sends it back at /chat/init with the
    chat that card opened (card_tag)."""
    return secrets.token_hex(6)


def card_id(v: Any) -> Optional[str]:
    """A card's id as new_card_id makes them, or None (anything else a client sends)."""
    return v if isinstance(v, str) and _CARD_ID.fullmatch(v) else None


def card_pending(vid: Optional[str], cid: Any) -> bool:
    """A card whose answer is leaving now, before its count and its write: a chat that names it waits for card_settled.
    False when there is nothing to wait for (no visitor or no id of ours, or PENDING_MAX cards on their way)."""
    if not vid or card_id(cid) is None or len(_PENDING) >= PENDING_MAX:
        return False
    _PENDING[(vid, cid)] = asyncio.Event()
    return True


def card_settled(vid: Optional[str], cid: Any) -> None:
    """The card's count and write are over, whichever way: a chat waiting for it reads it now."""
    event = _PENDING.pop((vid, cid), None)
    if event is not None:
        event.set()


def _step(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    kept = {k: raw[k] for k in _STEP_KEYS if k in raw}
    return kept or None


def _card(raw: Any) -> Optional[dict]:
    """A card as the plan keeps it: its known keys, and an id of ours (a card without one could not be named)."""
    if not isinstance(raw, dict) or card_id(raw.get("id")) is None:
        return None
    return {k: raw[k] for k in _CARD_KEYS if k in raw}


def _counted(card: Optional[dict]) -> bool:
    return isinstance(card, dict) and card.get("counted") is True


def _memory_get(vid: str) -> dict:
    held = _MEMORY.get(vid)
    if held is None:
        return {}
    expires, plan = held
    if time.monotonic() > expires:
        _MEMORY.pop(vid, None)
        return {}
    return plan


def _memory_put(vid: str, plan: dict) -> None:
    _MEMORY[vid] = (time.monotonic() + LIFE_S, plan)
    _MEMORY.move_to_end(vid)
    while len(_MEMORY) > MEMORY_MAX:
        _MEMORY.popitem(last=False)
    PLAN_HEALTH["in_memory"] += 1


def _memory_step(vid: str, step: dict) -> None:
    plan = dict(_memory_get(vid))
    plan["steps"] = (list(plan.get("steps", [])) + [step])[-MAX_STEPS:]
    _memory_put(vid, plan)


def _memory_card(vid: str, card: dict) -> None:
    """The card under its id, beside the visit's others (the last MAX_CARDS)."""
    plan = dict(_memory_get(vid))
    cards = {k: v for k, v in plan.get("cards", {}).items() if k != card["id"]}
    cards[card["id"]] = card
    plan["cards"] = dict(list(cards.items())[-MAX_CARDS:])
    _memory_put(vid, plan)


def _merged(stored: list, held: dict) -> dict:
    """The steps Redis gave plus the ones this process's memory holds of the visit: each once, in the order they were
    said, the last MAX_STEPS."""
    # Each step once: a held step that Redis also has (its write landed though its answer came late) is not added again.
    steps = stored + [s for s in held.get("steps", []) if s not in stored]
    steps.sort(key=lambda s: s.get("at") if isinstance(s.get("at"), (int, float)) else 0)
    return {"steps": steps[-MAX_STEPS:]} if steps else {}


def _parsed(raw_steps: Any) -> list:
    """The steps as Redis holds them (the list's items) that read. What does not read is none, logged and counted
    once."""
    bad = False
    steps = []
    for raw in raw_steps if isinstance(raw_steps, list) else []:
        try:
            s = _step(json.loads(raw))
        except (TypeError, ValueError):  # noqa: silent — an unreadable step is none: counted and logged once below
            s = None
        if s is None:
            bad = True
        else:
            steps.append(s)
    if bad:
        PLAN_HEALTH["read_failures"] += 1
        logger.warning("[plan] a step of the visit's plan is unreadable: decided without it")
    return steps[-MAX_STEPS:]


async def read(vid: Optional[str]) -> dict:
    """The visit's plan ({"steps": [...]}), or {} (none yet, no Redis and no memory of it, a failure)."""
    if not vid:
        return {}
    from app.infra.redis_client import get_redis, redis_failed

    held = _memory_get(vid)
    client = get_redis()
    if client is None:
        return _merged([], held)
    try:
        raw_steps = await asyncio.wait_for(client.lrange(STEPS_KEY.format(vid=vid), 0, -1), TIMEOUT_S)
        PLAN_HEALTH["reads"] += 1
    except Exception as e:
        if not isinstance(e, asyncio.TimeoutError):  # our own short wait ran out: slow, not away
            redis_failed("proactive_plan", e)
        PLAN_HEALTH["read_failures"] += 1
        logger.warning(f"[plan] the visit's plan was not read ({type(e).__name__}): decided without it")
        return _merged([], held)
    return _merged(_parsed(raw_steps), held)


def _write_failed(e: BaseException) -> None:
    """Counted in /health; Redis's cooldown only for a Redis that failed (our own short wait running out is slow, not
    away). The caller logs it."""
    from app.infra.redis_client import redis_failed

    if not isinstance(e, asyncio.TimeoutError):
        redis_failed("proactive_plan", e)
    PLAN_HEALTH["write_failures"] += 1


async def note_step(vid: Optional[str], step: dict) -> None:
    """One decided moment more, kept for the visit's next ones: added to the visit's list in one step (the last
    MAX_STEPS kept, the list's life renewed)."""
    if not vid:
        return
    kept = _step(step)
    if kept is None:
        return
    from app.infra.redis_client import get_redis

    client = get_redis()
    if client is None:
        _memory_step(vid, kept)
        return
    key = STEPS_KEY.format(vid=vid)
    try:
        pipe = client.pipeline(transaction=True)
        pipe.rpush(key, json.dumps(kept, separators=(",", ":")))
        pipe.ltrim(key, -MAX_STEPS, -1)
        pipe.expire(key, LIFE_S)
        await asyncio.wait_for(pipe.execute(), TIMEOUT_S)
        PLAN_HEALTH["writes"] += 1
    except Exception as e:
        # It may have landed all the same (an answer that came late): a read then finds it in both places, and keeps
        # it once (_merged).
        _write_failed(e)
        logger.warning(f"[plan] a step of the visit was not written ({type(e).__name__}): kept in memory")
        _memory_step(vid, kept)


async def note_card(vid: Optional[str], card: dict) -> None:
    """A card the visit was shown, kept under its own id with its value cell for CARD_LIFE_S (in this process's memory,
    when Redis is away, for LIFE_S): the chat it opens names it at /chat/init (card_tag). Every card is kept, one the
    widget then dropped too: only a chat that card opened could name it, and none did. A card without an id of ours is
    not kept (nothing could name it)."""
    if not vid:
        return
    kept = _card(card)
    if kept is None:
        return
    from app.infra.redis_client import get_redis

    client = get_redis()
    if client is None:
        _memory_card(vid, kept)
        return
    try:
        await asyncio.wait_for(
            client.set(CARD_KEY.format(vid=vid, cid=kept["id"]), json.dumps(kept, separators=(",", ":")),
                       ex=CARD_LIFE_S),
            TIMEOUT_S,
        )
        PLAN_HEALTH["writes"] += 1
    except Exception as e:
        _write_failed(e)
        logger.warning(f"[plan] the visit's card was not written ({type(e).__name__}): kept in memory")
        _memory_card(vid, kept)


async def _read_card(vid: str, cid: str) -> Optional[dict]:
    """The card under its id: from this process's memory (its write to Redis failed), else from Redis. None when
    neither has it, or Redis does not answer (logged and counted)."""
    held = _memory_get(vid).get("cards", {}).get(cid)
    if held:
        return held
    from app.infra.redis_client import get_redis, redis_failed

    client = get_redis()
    if client is None:
        return None
    try:
        raw = await asyncio.wait_for(client.get(CARD_KEY.format(vid=vid, cid=cid)), TIMEOUT_S)
        PLAN_HEALTH["reads"] += 1
    except Exception as e:
        if not isinstance(e, asyncio.TimeoutError):  # our own short wait ran out: slow, not away
            redis_failed("proactive_plan", e)
        PLAN_HEALTH["read_failures"] += 1
        logger.warning(f"[plan] the chat's card was not read ({type(e).__name__}): the chat is not tagged")
        return None
    if not raw:
        return None
    try:
        card = _card(json.loads(raw))
    except (TypeError, ValueError):  # noqa: silent — an unreadable card is none: counted and logged just below
        card = None
    if card is None:
        PLAN_HEALTH["read_failures"] += 1
        logger.warning("[plan] the chat's card is unreadable: the chat is not tagged")
    return card


def said_never(plan: dict) -> Optional[dict]:
    """The step that said never in this visit, by Claude or by the plan, if any."""
    for step in reversed(plan.get("steps", [])):
        if step.get("action") == "never":
            return step
    return None


async def card_tag(vid: Optional[str], trigger: Optional[str] = None, cid: Optional[str] = None) -> dict:
    """What the chat a card opened carries of it: the card's value cell and the address /offer read for it, hashed
    (only for a card counted there: its contact is then evidence of the cell's rate), and who decided it. The chat
    names its card (`cid`: the id /offer's answer carried, sent back by the widget at /chat/init) and its moment
    (`trigger`, as /chat/init names it). {} for a chat that names no card (an older widget, a card the decider does not
    weigh, a tapped note), a card the plan does not have (past CARD_LIFE_S, Redis away and not this process's), or a
    card of another moment."""
    from app.services.proactive_value import known_cell

    cid = card_id(cid)
    if not vid or cid is None:
        return {}
    pending = _PENDING.get((vid, cid))
    if pending is not None:
        # The chat came before its card's count and write were over (a quick tap, a slow Redis): it waits for them.
        PLAN_HEALTH["pending_waits"] += 1
        try:
            await asyncio.wait_for(pending.wait(), PENDING_WAIT_S)
        except asyncio.TimeoutError as e:
            PLAN_HEALTH["pending_slow"] += 1
            logger.warning(f"[plan] the chat's card was still being counted ({type(e).__name__}): read as it is")
    card = await _read_card(vid, cid)
    if not card or card.get("id") != cid or (trigger is not None and card.get("trigger") != trigger):
        return {}
    out: dict = {}
    here = known_cell(card.get("cell"))
    if here and _counted(card):
        out["value_cell"] = here
        # The address /offer read for the card, as the server hashed it there: the contacts are counted once a cell an
        # address a day by this, never by an address /chat/init reads (which a client may write).
        if isinstance(card.get("ip"), str) and _HASHED.fullmatch(card["ip"]):
            out["value_ip"] = card["ip"]
    if here and card.get("by") in ("claude", "bandit", "plan", "rules", "guard"):
        out["decider_by"] = card["by"]
    if out:
        PLAN_HEALTH["tagged"] += 1
    return out


def _reset_for_tests() -> None:
    _MEMORY.clear()
    _PENDING.clear()
    for k in PLAN_HEALTH:
        PLAN_HEALTH[k] = 0
