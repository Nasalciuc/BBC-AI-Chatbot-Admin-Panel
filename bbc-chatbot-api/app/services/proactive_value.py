"""What a card is worth at this moment of a visit, and whether a later one is worth more: the decider's numbers (owner,
19 Dec 2026: "Fă mai avansată logica că e prea slabă"; the RL track of Nov 2026: learn when the chat should appear,
knowing when a visitor is about to leave).

A visit has one card (the widget's one moment a visit): shown now, it is the visit's only one. Waiting can bring a
better moment, or lose the visitor. Two numbers per cell, a cell being the visit's source group and its age:

- card: the chance a card shown in that cell brings a contact in the chat (chat_channel_given after it). A Beta
  posterior: PostHog's 21 days to 18 Dec 2026 as the prior (at most PRIOR_WEIGHT cards of it, pulled POOL cards toward
  the age's mean over the groups, so a cell with few cards says little), plus this system's own cards since: the cards
  shown, counted per day in Redis (count_shown), and the contacts of the chats they opened, read from the conversations
  every REFRESH_S (the chat carries its cell, proactive_plan.card_tag). Learnt from every card, whoever decided it.
- stay: the chance the visit is still there at the next cell's age (measured, 21 days).

value_now = card(now) x (1 - own); value_wait = stay x card(next) x (1 - own), `own` being gen 3's latest score, the
chance of a contact without the chat: a contact the visitor would have left anyway is no gain.

What the measures said (21 days to 18 Dec 2026): a Kayak card at under 10 s of the visit brought a chat contact 2.5% of
the time, at 10-20 s 4.2% (79% of the visits there at 7 s are there at 15 s); an ads card 1.2% under 10 s, 0.3% at
10-20 s, 4.6% at 40-90 s; a card at the quote form 8% at 20-40 s and 14% at 40-90 s. A card shown later met visitors
who had stayed, and some of them came back to a tab they had left: the numbers mix that in. That is why the decider is
Claude reading the visit, these numbers among its facts, and why a close call is tried both ways (draw_now): what is
tried is counted, and the posterior moves.

Nothing here blocks /offer: the counts are read in the background (refresh_soon), a shown card is counted with a short
timeout, and every failure is logged and counted in /health ("proactive_value"), the last counts standing.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)

GROUPS = ("kayak", "ads", "social", "other", "quote")
# The visit's age at the moment, in seconds: the cell's letter from each lower bound.
BUCKETS = (("a", 0), ("b", 10), ("c", 20), ("d", 40), ("e", 90))
_NEXT = {"a": "b", "b": "c", "c": "d", "d": "e", "e": "e"}
# The age each cell stands for, as the model is told ("about 15 s").
REP_AGE_S = {"a": 7, "b": 15, "c": 30, "d": 60, "e": 120}

# PostHog, 28 Nov - 18 Dec 2026: (cards shown, cards followed by a contact in the chat) per source group and the
# visit's age at the card (from its first event). "quote" is the card at the quote form, whatever the source.
PRIOR_CARDS: dict = {
    ("kayak", "a"): (7716, 191), ("kayak", "b"): (2826, 119), ("kayak", "c"): (933, 40),
    ("kayak", "d"): (204, 11), ("kayak", "e"): (159, 9),
    ("ads", "a"): (1991, 23), ("ads", "b"): (2320, 7), ("ads", "c"): (468, 4),
    ("ads", "d"): (285, 13), ("ads", "e"): (219, 4),
    ("social", "a"): (2, 0), ("social", "b"): (97, 4), ("social", "c"): (27, 0),
    ("social", "d"): (20, 1), ("social", "e"): (26, 2),
    ("other", "a"): (34, 0), ("other", "b"): (143, 1), ("other", "c"): (161, 8),
    ("other", "d"): (54, 2), ("other", "e"): (68, 4),
    ("quote", "a"): (42, 1), ("quote", "b"): (146, 9), ("quote", "c"): (500, 40),
    ("quote", "d"): (759, 106), ("quote", "e"): (365, 62),
}
# The same 21 days: of the visits still there at the cell's age, the share still there at the next cell's (7 to 15 s,
# 15 to 30, 30 to 60, 60 to 120, 120 to 240). The quote form's visitors are counted as their source's.
STAY: dict = {
    "kayak": {"a": 0.788, "b": 0.713, "c": 0.588, "d": 0.550, "e": 0.552},
    "ads": {"a": 0.821, "b": 0.766, "c": 0.631, "d": 0.519, "e": 0.512},
    "social": {"a": 0.866, "b": 0.839, "c": 0.678, "d": 0.488, "e": 0.363},
    "other": {"a": 0.802, "b": 0.771, "c": 0.688, "d": 0.661, "e": 0.601},
}
PRIOR_WEIGHT = 300  # the most cards the prior counts as, so this system's own cards move it within weeks
POOL = 20           # cards' worth pulled toward the age's mean over the groups

REFRESH_S = 900
WINDOW_DAYS = 30
COUNT_TIMEOUT_S = 0.3
_KEY = "proactive:value:shown:{day}:{cell}"
_KEY_LIFE_S = (WINDOW_DAYS + 10) * 86400

# /health ("proactive_value"): the counts' reads, the shown cards counted, and the chats tagged with their cell.
VALUE_HEALTH: dict = {
    "reads": 0, "read_failures": 0, "last_read_at": None, "cells_with_cards": 0,
    "counted": 0, "count_failures": 0, "counted_in_memory": 0,
    # Cards not counted: the visitor's second of the day, and an address past its day's share (count_shown); and a
    # count Redis took and did not answer in time (it may have landed: counted nowhere else, so never twice).
    "repeat": 0, "ip_capped": 0, "count_unknown": 0,
    # Cards not counted because a guard table of this process's memory was full of today's guards (none is dropped).
    "guard_full": 0,
    # The last read's chats with a contact that were a second one of their cell from one address that day: one counts.
    "contacts_merged": 0,
}

# The route that counts a card is public: a script could count thousands of cards in a cell and teach the decider that
# cards are worth nothing there. One card a visitor a day counts (a visit gets one card), and at most IP_DAILY_CARDS
# from one address: skewing a cell then takes many addresses, not one.
_SEEN_KEY = "proactive:value:seen:{day}:{who}"
_IP_KEY = "proactive:value:ip:{day}:{ip}"
_GUARD_LIFE_S = 2 * 86400
IP_DAILY_CARDS = 20
_MEMORY_GUARD_MAX = 20_000
# The same two guards in this process's memory (bounded). The visitors Redis counted (or said were seen) are kept here
# too, and the last count Redis gave an address: memory and Redis are then one guard across Redis going away and coming
# back, whichever counted first (a visitor counted in Redis is no new visitor for the memory, nor the reverse).
_MEMORY_SEEN: dict = {}
_MEMORY_IP: dict = {}  # an address's attempts counted in memory
_MEMORY_IP_REDIS: dict = {}  # an address's attempts as Redis last counted them
_FULL_SAID: dict = {}  # {table: the day it was logged as full of that day's guards}

# {cell: (shown, contacts)} over the window, as last read; when; the read in flight.
_ONLINE: dict = {"counts": {}, "at": None, "task": None}
# Shown cards this process counted while Redis was not there (by day and cell): a process's own, gone at a restart.
_MEMORY_SHOWN: dict = {}


def group_of(source: Optional[str]) -> str:
    """The decider's source (proactive_decider.SOURCES) as a value group."""
    if source == "kayak":
        return "kayak"
    if source in ("google_ads", "bing_ads", "ads"):
        return "ads"
    if source == "social":
        return "social"
    return "other"


def bucket_of(age_s: Optional[float]) -> str:
    """The cell's letter for a visit `age_s` seconds old (no age: the first)."""
    if age_s is None or isinstance(age_s, bool) or not isinstance(age_s, (int, float)) or age_s != age_s:
        return "a"
    letter = "a"
    for name, lower in BUCKETS:
        if age_s >= lower:
            letter = name
    return letter


def cell(source: Optional[str], age_s: Optional[float], quote: bool = False) -> str:
    """"kayak:b", "quote:d": the group (the quote form's card is a group of its own) and the age's letter."""
    return f"{'quote' if quote else group_of(source)}:{bucket_of(age_s)}"


def _split(cell_key: str) -> tuple[str, str]:
    group, _, letter = (cell_key or "").partition(":")
    if group not in GROUPS or letter not in REP_AGE_S:
        return "other", "a"
    return group, letter


def known_cell(value: object) -> Optional[str]:
    """The cell when it is one of ours ("kayak:b"); anything else None."""
    if not isinstance(value, str):
        return None
    group, _, letter = value.partition(":")
    return value if group in GROUPS and letter in REP_AGE_S else None


def _pooled(group: str, letter: str) -> float:
    """The age's mean over the groups (the quote form's card apart: it pools with itself)."""
    peers = [g for g in GROUPS if (g == "quote") == (group == "quote")]
    n = sum(PRIOR_CARDS[(g, letter)][0] for g in peers)
    k = sum(PRIOR_CARDS[(g, letter)][1] for g in peers)
    return k / n if n else 0.03


def _prior(group: str, letter: str) -> tuple[float, float]:
    """The cell's measured cards (at most PRIOR_WEIGHT of them) on top of POOL cards at the age's mean: a cell with
    few cards stays near the mean (social under 10 s: 0 of 2 cards is not 0%), one with many keeps its own rate."""
    n, k = PRIOR_CARDS[(group, letter)]
    if n > PRIOR_WEIGHT:
        k, n = k * PRIOR_WEIGHT / n, PRIOR_WEIGHT
    mu = _pooled(group, letter)
    return max(k + POOL * mu, 0.05), max((n - k) + POOL * (1 - mu), 0.05)


def posterior(cell_key: str) -> tuple[float, float, int]:
    """(alpha, beta, cards this system counted) of the cell's card chance."""
    group, letter = _split(cell_key)
    a0, b0 = _prior(group, letter)
    shown, contacts = _ONLINE["counts"].get(f"{group}:{letter}", (0, 0))
    shown = max(0, int(shown))
    contacts = min(max(0, int(contacts)), shown)
    return a0 + contacts, b0 + shown - contacts, shown


def _mean(cell_key: str) -> float:
    a, b, _ = posterior(cell_key)
    return a / (a + b)


@dataclass(frozen=True)
class Value:
    """The cell's numbers at one moment. Chances in [0, 1]."""
    cell: str
    next_cell: str
    card_now: float
    stay: float
    card_next: float
    own: float
    value_now: float
    value_wait: float
    cards_now: int  # cards this system counted in the cell (the evidence beyond the prior)

    def as_prompt(self) -> dict:
        """Per 100 visits like this one, as the model reads them."""
        group, letter = _split(self.cell)
        _, nxt = _split(self.next_cell)
        return {
            "cell": self.cell,
            "visit_age_now_about_s": REP_AGE_S[letter],
            "next_age_about_s": REP_AGE_S[nxt],
            "chat_contacts_per_100_cards_now": round(100 * self.card_now, 1),
            "still_here_at_next_age_per_100": round(100 * self.stay, 1),
            "chat_contacts_per_100_cards_then": round(100 * self.card_next, 1),
            "own_contact_chance_gen3_per_100": round(100 * self.own, 1),
            "gain_per_100_if_card_now": round(100 * self.value_now, 2),
            "gain_per_100_if_wait": round(100 * self.value_wait, 2),
        }


def estimate(cell_key: str, own: Optional[float] = None, source: Optional[str] = None) -> Value:
    """The numbers of a moment in `cell_key`, `own` being gen 3's latest score (none: 0). At the quote form's moment
    the later card is the visit's own source's (a gen3 or a reading moment's), not another quote card: a wait there
    is weighed against that one, with `source`'s stay."""
    group, letter = _split(cell_key)
    here = f"{group}:{letter}"
    later_group = group_of(source) if group == "quote" else group
    nxt = f"{later_group}:{_NEXT[letter]}"
    p_own = own if isinstance(own, (int, float)) and not isinstance(own, bool) and 0 <= own <= 1 else 0.0
    stay = STAY[later_group][letter]
    card_now, card_next = _mean(here), _mean(nxt)
    _, _, cards = posterior(here)
    return Value(
        cell=here, next_cell=nxt, card_now=card_now, stay=stay, card_next=card_next, own=p_own,
        value_now=card_now * (1 - p_own), value_wait=stay * card_next * (1 - p_own), cards_now=cards,
    )


def draw_now(value: Value, rng: Optional[random.Random] = None) -> bool:
    """A close call tried by Thompson sampling: a draw of the card's chance now against the stay times a draw of it at
    the next age. The better cell wins more often as its cards are counted, and the other is still tried."""
    rng = rng or random
    a_now, b_now, _ = posterior(value.cell)
    a_next, b_next, _ = posterior(value.next_cell)
    return rng.betavariate(a_now, b_now) >= value.stay * rng.betavariate(a_next, b_next)


# --- this system's own cards -----------------------------------------------------------------------------------------

def _day(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%d")


def _hashed(text: Optional[str]) -> Optional[str]:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20] if text else None


def _slow_or_failed(where: str, e: BaseException) -> None:
    """A wait of our own that ran out (COUNT_TIMEOUT_S) says this call was slow, not that Redis is away: it must not
    start the shared client's cooldown, which the chat's locks and the live list read. Any other failure does."""
    if isinstance(e, asyncio.TimeoutError):
        return
    from app.infra.redis_client import redis_failed
    redis_failed(where, e)


def _refused(e: BaseException) -> bool:
    """Redis answered the command with an error (redis.exceptions.ResponseError, or one of its kinds: out of memory, no
    permission, a read-only replica): it was read and not applied. Any other failure once a command went (a wait that
    ran out, a connection closed before the reply) may have landed."""
    from redis.exceptions import ResponseError

    return isinstance(e, ResponseError)


def _room(table: dict, day: str, entry: tuple) -> bool:
    """Room in a guard table for `entry`, one of `day`'s. A full table drops the guards of the days before (they are
    over), never one of today's: a guard dropped would let its visitor count again, or reset its address's share
    (CodeRabbit). False when today's guards alone fill it."""
    if entry in table or len(table) < _MEMORY_GUARD_MAX:
        return True
    for k in [k for k in table if k[0] != day]:
        del table[k]
    return len(table) < _MEMORY_GUARD_MAX


def _full(table: str, day: str) -> bool:
    """A card not counted because a guard table is full of today's guards: counted in /health, logged once a day a
    table. False, the card's count."""
    VALUE_HEALTH["guard_full"] += 1
    if _FULL_SAID.get(table) != day:
        _FULL_SAID[table] = day
        logger.warning(f"[value] the memory's {table} guards are full of today's ({_MEMORY_GUARD_MAX}): not counted")
    return False


def _remember_seen(day: str, who: str) -> bool:
    """The visitor's place for the day in this process's memory. False when there is no room for it."""
    if not _room(_MEMORY_SEEN, day, (day, who)):
        return False
    _MEMORY_SEEN[(day, who)] = True
    return True


def _remember_ip(day: str, ip: str, n: int) -> bool:
    """The address's attempts as Redis counted them. False when there is no room for it."""
    if not _room(_MEMORY_IP_REDIS, day, (day, ip)):
        return False
    _MEMORY_IP_REDIS[(day, ip)] = max(n, _MEMORY_IP_REDIS.get((day, ip), 0))
    return True


def _count_in_memory(day: str, who: Optional[str], ip: Optional[str], key: str, reserved: bool = False) -> bool:
    """The card counted in this process's memory, by the memory's own guards. True when it counts. `reserved`: the
    visitor's place for the day is this count's own (taken on the Redis path before Redis failed), so the visitor's
    guard is passed."""
    if not _guards_in_memory(day, None if reserved else who, ip):
        return False
    _MEMORY_SHOWN[key] = _MEMORY_SHOWN.get(key, 0) + 1
    VALUE_HEALTH["counted_in_memory"] += 1
    return True


def _guards_in_memory(day: str, who: Optional[str], ip: Optional[str]) -> bool:
    """The two guards without Redis, with what Redis counted before it went away. True when the card counts."""
    if who:
        if (day, who) in _MEMORY_SEEN:
            VALUE_HEALTH["repeat"] += 1
            return False
        if not _remember_seen(day, who):
            return _full("visitor", day)
    if ip:
        if not _room(_MEMORY_IP, day, (day, ip)):
            return _full("address", day)
        n = _MEMORY_IP.get((day, ip), 0) + 1
        _MEMORY_IP[(day, ip)] = n
        if n + _MEMORY_IP_REDIS.get((day, ip), 0) > IP_DAILY_CARDS:
            VALUE_HEALTH["ip_capped"] += 1
            return False
    return True


async def count_shown(cell_key: Optional[str], visitor_id: Optional[str] = None, ip: Optional[str] = None) -> bool:
    """One more card shown in the cell today: in Redis, where every process counts, else in this process's memory
    (counted apart in /health). One card a visitor a day, and IP_DAILY_CARDS an address (both kept hashed). Never
    raises, never waits more than COUNT_TIMEOUT_S a call. True when the card was counted; False when it was not (no
    cell of ours, the visitor's second card of the day, an address past its share, a count whose fate is not known,
    or a guard table of this process's memory full of today's guards): the chat of a card not counted is no evidence
    of its cell's rate (proactive_plan.card_tag)."""
    here = known_cell(cell_key)
    if here is None:
        return False
    from app.infra.redis_client import get_redis

    day = _day()
    who, addr = _hashed(visitor_id), _hashed(ip)
    key = _KEY.format(day=day, cell=here)
    client = get_redis()
    if client is None:
        return _count_in_memory(day, who, addr, key)
    # The visitor's place for the day, taken in this process's memory before the first wait: a visitor counted in
    # memory while Redis was away is no new visitor for Redis either, and a count of the same visitor that overlaps
    # this one (Redis going away meanwhile, or the same card asked twice) is a repeat whatever Redis answers this one
    # (CodeRabbit). The place stays taken whatever comes of this count, as Redis's does. No room for it (memory full of
    # today's places): the card is not counted, rather than counted without the place that keeps it once.
    if who:
        if (day, who) in _MEMORY_SEEN:
            VALUE_HEALTH["repeat"] += 1
            return False
        if not _remember_seen(day, who):
            return _full("visitor", day)
    sent = False  # the cell's own INCR has gone to Redis
    ip_in_redis = False  # this card's attempt is in Redis's count for the address
    try:
        if who and not await asyncio.wait_for(
            client.set(_SEEN_KEY.format(day=day, who=who), "1", nx=True, ex=_GUARD_LIFE_S), COUNT_TIMEOUT_S,
        ):
            VALUE_HEALTH["repeat"] += 1
            return False
        if addr:
            ip_key = _IP_KEY.format(day=day, ip=addr)
            # The count and its life in one step: a key whose EXPIRE failed would live for ever (the reviewer of #333).
            pipe = client.pipeline(transaction=True)
            pipe.incr(ip_key)
            pipe.expire(ip_key, _GUARD_LIFE_S)
            n = int((await asyncio.wait_for(pipe.execute(), COUNT_TIMEOUT_S))[0])
            ip_in_redis = True
            # Kept for a Redis that goes away later; with no room for it, the address's share could not be kept then.
            if not _remember_ip(day, addr, n):
                return _full("address", day)
            # with the attempts this process counted in memory while Redis was away
            if n + _MEMORY_IP.get((day, addr), 0) > IP_DAILY_CARDS:
                VALUE_HEALTH["ip_capped"] += 1
                return False
        sent = True
        await asyncio.wait_for(client.incr(key), COUNT_TIMEOUT_S)
    except Exception as e:
        _slow_or_failed("proactive_value", e)
        VALUE_HEALTH["count_failures"] += 1
        if sent and not _refused(e):
            # The cell's INCR went and no answer came back (a wait that ran out, a connection closed before the reply):
            # it may have landed. Counted again in memory it could count twice (CodeRabbit), so it is counted nowhere
            # else, and its chat carries no cell.
            VALUE_HEALTH["count_unknown"] += 1
            logger.warning(f"[value] a shown card's count got no answer ({type(e).__name__}): not known if counted")
            return False
        # The count did not land (a guard before it failed, or Redis answered the INCR with an error): the card is kept
        # in this process's memory instead, by the memory's own guards (a Redis that is away must not let one visitor
        # or address count without end).
        logger.warning(f"[value] a shown card was not counted in Redis ({type(e).__name__}): kept in memory")
        # (the address's share was already checked with Redis's count when this card's attempt is in it, and the
        # visitor's place is this count's own)
        return _count_in_memory(day, who, None if ip_in_redis else addr, key, reserved=True)
    VALUE_HEALTH["counted"] += 1
    try:
        await asyncio.wait_for(client.expire(key, _KEY_LIFE_S), COUNT_TIMEOUT_S)
    except Exception as e:
        # Counted; only its life was not set now (the next card of the cell today sets it). Never counted twice.
        _slow_or_failed("proactive_value", e)
        logger.warning(f"[value] the day's count was kept without its life ({type(e).__name__})")
    return True


def refresh_soon() -> None:
    """Read the counts again in the background when they are older than REFRESH_S (or never read). Never waits and
    never raises: the decider reads what is cached (none yet: the prior alone)."""
    at = _ONLINE["at"]
    if at is not None and time.monotonic() - at < REFRESH_S:
        return
    task = _ONLINE["task"]
    if task is not None and not task.done():
        return
    try:
        _ONLINE["task"] = asyncio.get_running_loop().create_task(_refresh())
    except RuntimeError:  # noqa: silent — no running loop (a sync caller): the next request reads them
        return


async def _refresh() -> None:
    try:
        shown = await _read_shown()
        chats = await _read_contacts()
    except Exception as e:
        # A read that fails is not tried again before REFRESH_S; meanwhile the last counts stand.
        _ONLINE["at"] = time.monotonic()
        VALUE_HEALTH["read_failures"] += 1
        logger.warning(f"[value] counts not read ({type(e).__name__}: {e}): the last ones stand")
        return
    counts: dict = {}
    for key in set(shown) | set(chats):
        cards = shown.get(key, 0)
        # A chat whose card this system did not count (Redis away that day, another process's memory) is no evidence
        # of a rate: the contacts are capped at the cards counted.
        counts[key] = (cards, min(chats.get(key, 0), cards))
    _ONLINE["counts"] = counts
    _ONLINE["at"] = time.monotonic()
    VALUE_HEALTH.update({
        "reads": VALUE_HEALTH["reads"] + 1,
        "last_read_at": datetime.now(timezone.utc).isoformat(),
        "cells_with_cards": sum(1 for cards, _ in counts.values() if cards),
    })
    logger.info(f"[value] cards and chat contacts per cell over {WINDOW_DAYS} days: {counts}")


def _cells() -> list[str]:
    return [f"{g}:{letter}" for g in GROUPS for letter, _ in BUCKETS]


async def _read_shown() -> dict:
    """{cell: cards shown} over the window, from Redis's day keys plus this process's own memory."""
    from app.infra.redis_client import get_redis

    today = datetime.now(timezone.utc)
    days = [_day(today - timedelta(days=i)) for i in range(WINDOW_DAYS)]
    keys = [(c, _KEY.format(day=d, cell=c)) for c in _cells() for d in days]
    out: dict = {}
    for c, key in keys:
        if key in _MEMORY_SHOWN:
            out[c] = out.get(c, 0) + _MEMORY_SHOWN[key]
    client = get_redis()
    if client is None:
        return out
    try:
        values = await asyncio.wait_for(client.mget([k for _, k in keys]), 2.0)
    except Exception as e:
        _slow_or_failed("proactive_value", e)
        raise
    for (c, _), raw in zip(keys, values or []):
        try:
            n = int(raw or 0)
        except (TypeError, ValueError):  # noqa: silent — a value that is no count is no card shown
            n = 0
        if n > 0:
            out[c] = out.get(c, 0) + n
    return out


async def _read_contacts() -> dict:
    """{cell: chats with a contact} over the window: the chats a card opened carry the card's cell
    (metadata.value_cell, proactive_plan.card_tag); a chat with a contact has a phone or an email (the filter the CRM
    push reads, db.supabase). One contact a cell per address a day: the chats one address opens with a contact (a
    script, an office) count once, so the route being public cannot buy a cell's rate. The address is the one /offer
    read for the card (the rate limiter's, hashed: metadata.value_ip, server-made by proactive_plan.card_tag), not one
    /chat/init reads, which a client may write; a chat without it counts by itself. Only the id, the day, the cell and
    the hashed address come back: never the phone or the email themselves."""
    from app.db import supabase as db

    client = db.get_client()
    since = (datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)).isoformat()
    rows = await db._select_pages(
        lambda: client.table("conversations")
        .select("id, created_at, value_cell:metadata->>value_cell, value_ip:metadata->>value_ip")
        .not_.is_("metadata->>value_cell", "null")
        .gte("created_at", since)
        .or_(
            "and(visitor_phone.not.is.null,visitor_phone.neq.),"
            "and(visitor_email.not.is.null,visitor_email.neq.)"
        )
        .order("created_at")
        .order("id")
    )
    out: dict = {}
    seen: set = set()
    merged = 0
    for row in rows:
        here = known_cell(row.get("value_cell")) if isinstance(row, dict) else None
        if not here:
            continue
        ip = row.get("value_ip")
        who = ip if isinstance(ip, str) and ip else f"chat:{row.get('id')}"
        day = str(row.get("created_at") or "")[:10]
        if (here, who, day) in seen:
            merged += 1
            continue
        seen.add((here, who, day))
        out[here] = out.get(here, 0) + 1
    VALUE_HEALTH["contacts_merged"] = merged
    return out


def _reset_for_tests() -> None:
    _ONLINE.update({"counts": {}, "at": None, "task": None})
    _MEMORY_SHOWN.clear()
    _MEMORY_SEEN.clear()
    _MEMORY_IP.clear()
    _MEMORY_IP_REDIS.clear()
    VALUE_HEALTH.update({
        "reads": 0, "read_failures": 0, "last_read_at": None, "cells_with_cards": 0,
        "counted": 0, "count_failures": 0, "counted_in_memory": 0, "repeat": 0, "ip_capped": 0,
        "count_unknown": 0, "guard_full": 0, "contacts_merged": 0,
    })
    _FULL_SAID.clear()
