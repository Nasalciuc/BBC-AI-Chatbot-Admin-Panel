"""What the decider said earlier in this visit, and the card it showed (owner, 19 Dec 2026: "Fă mai avansată logica
că e prea slabă").

Each decided moment of a visit is kept for the visit's next ones (the last MAX_STEPS, for LIFE_S): the model reads what
was said before and why, so a visit gets one line of thought instead of a new one at every moment, and a "never" holds
for the rest of the visit (the quote form's moment apart: a press of the form is news; proactive_decider.decide). The
card shown is kept too, with its value cell: the chat the card opens is tagged with it at /chat/init (card_tag), and
proactive_value counts that chat's contact against the cell.

In Redis, where every process sees it, else in this process's memory (bounded, counted in /health "proactive_plan").
The key holds the widget's random visitor id and nothing else of the visitor. A read or a write never waits more than
TIMEOUT_S and never raises: without the memory a moment is decided as if it were the visit's first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from typing import Any, Optional

logger = logging.getLogger(__name__)

KEY = "proactive:plan:{vid}"
LIFE_S = 1800
MAX_STEPS = 6
TIMEOUT_S = 0.3
MEMORY_MAX = 5000

PLAN_HEALTH: dict = {
    "reads": 0, "read_failures": 0, "writes": 0, "write_failures": 0, "in_memory": 0, "tagged": 0,
}

# visitor id -> (expires at, monotonic s; the plan), oldest first: this process's memory when Redis is not there.
_MEMORY: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()

_STEP_KEYS = ("moment", "age_s", "t", "action", "reason", "by", "at")
_CARD_KEYS = ("cell", "trigger", "by", "model", "at")


def _clean(raw: Any) -> dict:
    """A plan as stored: its steps (dicts of the known keys, the last MAX_STEPS) and its card. Anything else none."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    steps = raw.get("steps")
    if isinstance(steps, list):
        kept = [{k: s[k] for k in _STEP_KEYS if k in s} for s in steps if isinstance(s, dict)]
        if kept:
            out["steps"] = kept[-MAX_STEPS:]
    card = raw.get("card")
    if isinstance(card, dict):
        kept_card = {k: card[k] for k in _CARD_KEYS if k in card}
        if kept_card:
            out["card"] = kept_card
    return out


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


async def read(vid: Optional[str]) -> dict:
    """The visit's plan ({"steps": [...], "card": {...}}), or {} (none yet, no Redis and no memory of it, a failure)."""
    if not vid:
        return {}
    from app.infra.redis_client import get_redis, redis_failed

    client = get_redis()
    if client is None:
        return _memory_get(vid)
    try:
        raw = await asyncio.wait_for(client.get(KEY.format(vid=vid)), TIMEOUT_S)
        PLAN_HEALTH["reads"] += 1
    except Exception as e:
        if not isinstance(e, asyncio.TimeoutError):  # our own short wait ran out: slow, not away
            redis_failed("proactive_plan", e)
        PLAN_HEALTH["read_failures"] += 1
        logger.warning(f"[plan] the visit's plan was not read ({type(e).__name__}): decided without it")
        return _memory_get(vid)
    if not raw:
        return _memory_get(vid)
    try:
        return _clean(json.loads(raw))
    except (TypeError, ValueError) as e:
        PLAN_HEALTH["read_failures"] += 1
        logger.warning(f"[plan] the visit's plan is unreadable ({type(e).__name__}): decided without it")
        return {}


async def _write(vid: str, plan: dict) -> None:
    from app.infra.redis_client import get_redis, redis_failed

    client = get_redis()
    if client is None:
        _memory_put(vid, plan)
        return
    try:
        await asyncio.wait_for(
            client.set(KEY.format(vid=vid), json.dumps(plan, separators=(",", ":")), ex=LIFE_S), TIMEOUT_S,
        )
        PLAN_HEALTH["writes"] += 1
    except Exception as e:
        if not isinstance(e, asyncio.TimeoutError):  # our own short wait ran out: slow, not away
            redis_failed("proactive_plan", e)
        PLAN_HEALTH["write_failures"] += 1
        logger.warning(f"[plan] the visit's plan was not written ({type(e).__name__}): kept in memory")
        _memory_put(vid, plan)


async def note_step(vid: Optional[str], step: dict) -> None:
    """One decided moment more, kept for the visit's next ones."""
    if not vid:
        return
    plan = await read(vid)
    steps = list(plan.get("steps", [])) + [{k: step[k] for k in _STEP_KEYS if k in step}]
    plan["steps"] = steps[-MAX_STEPS:]
    await _write(vid, plan)


async def note_card(vid: Optional[str], card: dict) -> None:
    """The card the visit was shown, with its value cell (the chat it opens is tagged with it)."""
    if not vid:
        return
    plan = await read(vid)
    plan["card"] = {k: card[k] for k in _CARD_KEYS if k in card}
    await _write(vid, plan)


def said_never(plan: dict) -> Optional[dict]:
    """The step that said never in this visit, by Claude or by the plan, if any."""
    for step in reversed(plan.get("steps", [])):
        if step.get("action") == "never":
            return step
    return None


async def card_tag(vid: Optional[str], trigger: Optional[str] = None) -> dict:
    """What the chat a card opened carries of it: the card's value cell and who decided it. {} when this visit was
    shown no card the plan kept (the memory gone, Redis away, an older widget), or when the chat was opened by another
    card than the one kept (`trigger`: the opening's, as /chat/init names it; a tapped note is no card of a moment)."""
    from app.services.proactive_value import known_cell

    plan = await read(vid)
    card = plan.get("card") or {}
    here = known_cell(card.get("cell"))
    if not here or (trigger is not None and card.get("trigger") != trigger):
        return {}
    PLAN_HEALTH["tagged"] += 1
    out = {"value_cell": here}
    if card.get("by") in ("claude", "bandit", "plan", "rules", "guard"):
        out["decider_by"] = card["by"]
    return out


def _reset_for_tests() -> None:
    _MEMORY.clear()
    for k in PLAN_HEALTH:
        PLAN_HEALTH[k] = 0
