"""What the decider said earlier in this visit, and the card it showed (owner, 19 Dec 2026: "Fă mai avansată logica
că e prea slabă").

Each decided moment of a visit is kept for the visit's next ones (the last MAX_STEPS, for LIFE_S): the model reads what
was said before and why, so a visit gets one line of thought instead of a new one at every moment, and a "never" holds
for the rest of the visit (the quote form's moment apart: a press of the form is news; proactive_decider.decide). The
card shown is kept too, with its value cell: the chat the card opens is tagged with it at /chat/init (card_tag), and
proactive_value counts that chat's contact against the cell when the card itself was counted there.

In Redis, where every process sees it, else in this process's memory (bounded, counted in /health "proactive_plan").
The steps are a list and the card a key of its own, each written in one step: a step and a card written at the same
moment never undo each other. A write that fails is kept in this process's memory, and every read adds what the memory
holds to what Redis gave: a "never" whose write failed still holds once Redis answers again. The keys hold the widget's
random visitor id and nothing else of the visitor. A read or a write never waits more than TIMEOUT_S and never raises:
without the memory a moment is decided as if it were the visit's first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from typing import Any, Optional

logger = logging.getLogger(__name__)

STEPS_KEY = "proactive:plan:{vid}:steps"
CARD_KEY = "proactive:plan:{vid}:card"
LIFE_S = 1800
MAX_STEPS = 6
TIMEOUT_S = 0.3
MEMORY_MAX = 5000

PLAN_HEALTH: dict = {
    "reads": 0, "read_failures": 0, "writes": 0, "write_failures": 0, "in_memory": 0, "tagged": 0,
}

# visitor id -> (expires at, monotonic s; {"steps": [...], "card": {...}}), oldest first: what this process keeps of a
# visit when Redis is not there, or when a write to it failed.
_MEMORY: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()

_STEP_KEYS = ("moment", "age_s", "t", "action", "reason", "by", "at")
# `counted`: the card was counted in its value cell (proactive_value.count_shown); only such a card tags its chat's
# contact with the cell.
_CARD_KEYS = ("cell", "trigger", "by", "model", "at", "counted")


def _step(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    kept = {k: raw[k] for k in _STEP_KEYS if k in raw}
    return kept or None


def _card(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    kept = {k: raw[k] for k in _CARD_KEYS if k in raw}
    return kept or None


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
    """The card kept by the rule Redis follows (note_card): a counted card replaces any, an uncounted one only none."""
    plan = dict(_memory_get(vid))
    if _counted(card) or not plan.get("card"):
        plan["card"] = card
        _memory_put(vid, plan)


def _merged(stored: dict, held: dict) -> dict:
    """What Redis gave plus what this process's memory holds of the visit: the steps of both (each once, in the order
    they were said), the last MAX_STEPS; the card counted in its cell over one that was not, else the later one."""
    steps = list(stored.get("steps", []))
    for s in held.get("steps", []):
        if s not in steps:
            steps.append(s)
    steps.sort(key=lambda s: s.get("at") if isinstance(s.get("at"), (int, float)) else 0)
    out: dict = {}
    if steps:
        out["steps"] = steps[-MAX_STEPS:]
    cards = [c for c in (stored.get("card"), held.get("card")) if c]
    if cards:
        def _rank(c: dict) -> tuple:
            return _counted(c), c.get("at") if isinstance(c.get("at"), (int, float)) else 0
        out["card"] = max(cards, key=_rank)
    return out


def _parsed(raw_steps: Any, raw_card: Any) -> dict:
    """The plan as Redis holds it: the steps that read (the list's items) and the card. What does not read is none,
    logged and counted once."""
    out: dict = {}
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
    if steps:
        out["steps"] = steps[-MAX_STEPS:]
    if raw_card:
        try:
            card = _card(json.loads(raw_card))
        except (TypeError, ValueError):  # noqa: silent — an unreadable card is none: counted and logged once below
            card = None
        if card is None:
            bad = True
        else:
            out["card"] = card
    if bad:
        PLAN_HEALTH["read_failures"] += 1
        logger.warning("[plan] a part of the visit's plan is unreadable: decided without it")
    return out


async def read(vid: Optional[str]) -> dict:
    """The visit's plan ({"steps": [...], "card": {...}}), or {} (none yet, no Redis and no memory of it, a failure)."""
    if not vid:
        return {}
    from app.infra.redis_client import get_redis, redis_failed

    held = _memory_get(vid)
    client = get_redis()
    if client is None:
        return held
    try:
        pipe = client.pipeline(transaction=False)
        pipe.lrange(STEPS_KEY.format(vid=vid), 0, -1)
        pipe.get(CARD_KEY.format(vid=vid))
        raw_steps, raw_card = await asyncio.wait_for(pipe.execute(), TIMEOUT_S)
        PLAN_HEALTH["reads"] += 1
    except Exception as e:
        if not isinstance(e, asyncio.TimeoutError):  # our own short wait ran out: slow, not away
            redis_failed("proactive_plan", e)
        PLAN_HEALTH["read_failures"] += 1
        logger.warning(f"[plan] the visit's plan was not read ({type(e).__name__}): decided without it")
        return held
    return _merged(_parsed(raw_steps, raw_card), held)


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
    """The card the visit was shown, with its value cell (the chat it opens is tagged with it). A card counted in its
    cell replaces the one kept; a card that was not counted (the visitor's second of the day, an address past its share)
    is kept only where none is: a card the widget dropped can no longer take the place of the one the visitor saw."""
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
            client.set(CARD_KEY.format(vid=vid), json.dumps(kept, separators=(",", ":")), ex=LIFE_S,
                       nx=not _counted(kept)),
            TIMEOUT_S,
        )
        PLAN_HEALTH["writes"] += 1
    except Exception as e:
        _write_failed(e)
        logger.warning(f"[plan] the visit's card was not written ({type(e).__name__}): kept in memory")
        _memory_card(vid, kept)


async def forget_card(vid: Optional[str]) -> None:
    """The visit was shown a card the decider does not weigh (test 1's, a row, the recovery's) or one without a cell:
    the card kept before is no longer the one the visit's chat would be opened from."""
    if not vid:
        return
    plan = _memory_get(vid)
    if plan.get("card"):
        _memory_put(vid, {k: v for k, v in plan.items() if k != "card"})
    from app.infra.redis_client import get_redis

    client = get_redis()
    if client is None:
        return
    try:
        await asyncio.wait_for(client.delete(CARD_KEY.format(vid=vid)), TIMEOUT_S)
        PLAN_HEALTH["writes"] += 1
    except Exception as e:
        # The card lives LIFE_S at most; this process no longer reads it from its memory meanwhile.
        _write_failed(e)
        logger.warning(f"[plan] the visit's card was not forgotten in Redis ({type(e).__name__})")


def said_never(plan: dict) -> Optional[dict]:
    """The step that said never in this visit, by Claude or by the plan, if any."""
    for step in reversed(plan.get("steps", [])):
        if step.get("action") == "never":
            return step
    return None


async def card_tag(vid: Optional[str], trigger: Optional[str] = None) -> dict:
    """What the chat a card opened carries of it: the card's value cell (only for a card counted there: its contact is
    then evidence of the cell's rate) and who decided it. {} when this visit was shown no card the plan kept (the
    memory gone, Redis away, an older widget), or when the chat was opened by another card than the one kept
    (`trigger`: the opening's, as /chat/init names it; a tapped note is no card of a moment)."""
    from app.services.proactive_value import known_cell

    plan = await read(vid)
    card = plan.get("card") or {}
    if not card or (trigger is not None and card.get("trigger") != trigger):
        return {}
    out: dict = {}
    here = known_cell(card.get("cell"))
    if here and _counted(card):
        out["value_cell"] = here
    if here and card.get("by") in ("claude", "bandit", "plan", "rules", "guard"):
        out["decider_by"] = card["by"]
    if out:
        PLAN_HEALTH["tagged"] += 1
    return out


def _reset_for_tests() -> None:
    _MEMORY.clear()
    for k in PLAN_HEALTH:
        PLAN_HEALTH[k] = 0
