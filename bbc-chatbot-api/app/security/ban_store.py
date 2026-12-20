"""Ban state backing the ASGI guard (PR-11).

Redis (redis.asyncio) when REDIS_URL is set — shared across replicas and it
survives a restart; else an in-process dict (one worker, ADR-5), which is
enough for the shadow period. A ban doubles on each repeat of the same
identity within 30 days, capped at a week. Session revocation (revoked_before)
also lives here; the sync auth path reads it through revoked_before_sync.

Since 20 Dec 2026 (after the attack of 19 Dec):
- Redis failing no longer opens the door. Every ban Redis holds is kept in this process too, and while Redis does
  not answer the bans, the strikes and the distinct counts are read and written here (STORE_HEALTH counts each such
  answer). Before, a Redis outage lifted every ban and stopped every jail for as long as it lasted.
- A repeat offender (`escalate`, the guard's FAIL2BAN_ADVANCED "on"): the third ban of an identity within 30 days
  is at least a week, the fifth a month. Without it, the doubling capped at a week, as before.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

logger = logging.getLogger(__name__)

_MAX_BAN = 7 * 24 * 3600
_WEEK = 7 * 24 * 3600
_MONTH = 30 * 24 * 3600
# The third ban within 30 days, and the fifth (escalate).
_RECIDIVE_WEEK_AT = 3
_RECIDIVE_MONTH_AT = 5
# Bans and counters kept in this process: past this many keys the expired go, then the oldest.
_MEM_MAX = 50_000
_store: Optional["BanStore"] = None

# /health/detail → fail2ban.store. redis_failures: calls Redis did not answer; memory_answers: answers given from
# this process instead (a ban read, a strike, a distinct count, a ban set).
STORE_HEALTH: dict = {"redis_failures": 0, "memory_answers": 0}


def ban_length(seconds: int, n: int, escalate: bool) -> int:
    """How long the n-th ban of an identity within 30 days lasts."""
    eff = min(int(seconds) * (2 ** max(0, n - 1)), _MAX_BAN)
    if escalate and n >= _RECIDIVE_MONTH_AT:
        return _MONTH
    if escalate and n >= _RECIDIVE_WEEK_AT:
        return max(eff, _WEEK)
    return eff


class BanStore:
    def __init__(self, redis_client=None):
        self._redis = redis_client
        self._mem: dict[str, float] = {}      # ip -> expires_at (epoch)
        self._counts: dict[str, int] = {}     # ip -> ban count (memory mode)
        self._strikes: dict[str, list[float]] = {}  # key -> hit times (memory mode)
        self._auth_emails: dict[str, dict[str, float]] = {}  # ip -> {email: last seen}
        self._distinct: dict[str, dict[str, float]] = {}     # key -> {member: last seen}
        self._failed_logged: set = set()

    def _redis_failed(self, what: str, e: Exception) -> None:
        """Redis did not answer: this process answers instead (said once per kind of call and error)."""
        STORE_HEALTH["redis_failures"] += 1
        STORE_HEALTH["memory_answers"] += 1
        key = (what, type(e).__name__)
        if key not in self._failed_logged and len(self._failed_logged) < 50:
            self._failed_logged.add(key)
            logger.warning(f"[ban-store] {what}: Redis failed ({type(e).__name__}); answered from this process")

    def _room(self, table: dict, expiry) -> None:
        """Keep a memory table bounded: the expired go first, then the entries that end soonest."""
        if len(table) < _MEM_MAX:
            return
        now = time.time()
        for k in [k for k, v in table.items() if expiry(v) <= now]:
            del table[k]
        for k in sorted(table, key=lambda k: expiry(table[k]))[: max(0, len(table) - _MEM_MAX + 1)]:
            del table[k]

    def _remember(self, ip: str, seconds: int) -> None:
        self._room(self._mem, lambda until: until)
        self._mem[ip] = max(self._mem.get(ip, 0), time.time() + max(1, int(seconds)))

    async def is_banned(self, ip: str) -> bool:
        if not ip:
            return False
        if self._redis is not None:
            try:
                return bool(await self._redis.exists(f"ban:{ip}"))
            except Exception as e:
                logger.debug(f"[ban-store] is_banned: Redis failed: {type(e).__name__}")
                self._redis_failed("is_banned", e)
        exp = self._mem.get(ip)
        if exp is None:
            return False
        if exp < time.time():
            self._mem.pop(ip, None)
            return False
        return True

    async def ban(self, ip: str, jail: str, seconds: int, *, escalate: bool = False) -> tuple[int, bool]:
        """Ban ip; each repeat within 30d doubles, capped at a week (`escalate`: the third is at least a week, the
        fifth a month: ban_length).

        Returns (effective seconds, created). A scanner's parallel requests
        can all pass is_banned before the first ban lands; only the one that
        claims the ban (SET NX) counts the repeat, sets the length and gets
        created=True, so the others neither double the ban nor write a
        second row or alert.

        A Redis failure before the claim: the ban is claimed in this process
        instead (the same one-winner rule, there is no await in it), so the
        address is refused here until Redis answers again, and (0, False) is
        never read as "another request holds it" (rule 7). After the claim the
        ban stands; if the repeat count or the new length is not confirmed (a
        lost reply may still have applied), its length is what Redis reads
        back, or the base length when it can't. Every ban Redis holds is kept
        in this process too (is_banned reads it there while Redis is down)."""
        if not ip:
            return 0, False
        if self._redis is not None:
            try:
                claimed = await self._redis.set(f"ban:{ip}", jail, nx=True, ex=max(1, int(seconds)))
                if not claimed:
                    ttl = max(0, int(await self._redis.ttl(f"ban:{ip}") or 0))
                    if ttl:
                        self._remember(ip, ttl)
                    return ttl, False
            except Exception as e:
                logger.debug(f"[ban-store] ban: Redis failed: {type(e).__name__}")
                self._redis_failed("ban", e)
                return self._ban_here(ip, seconds, escalate)
            try:
                n = await self._redis.incr(f"bancount:{ip}")
                await self._redis.expire(f"bancount:{ip}", 30 * 24 * 3600)
                eff = ban_length(seconds, int(n), escalate)
                if eff != seconds:
                    await self._redis.expire(f"ban:{ip}", eff)
                self._remember(ip, eff)
                return eff, True
            except Exception as e:
                logger.warning(f"[ban-store] ban set, repeat count or length not confirmed: {type(e).__name__}")
                try:
                    ttl = int(await self._redis.ttl(f"ban:{ip}") or 0)
                except Exception as e2:
                    logger.warning(f"[ban-store] ban length unreadable, base length recorded: {type(e2).__name__}")
                    ttl = 0
                eff = ttl if ttl > 0 else int(seconds)
                self._remember(ip, eff)
                return eff, True
        return self._ban_here(ip, seconds, escalate)

    def _ban_here(self, ip: str, seconds: int, escalate: bool) -> tuple[int, bool]:
        """The ban in this process (no Redis, or Redis not answering). No await: one request claims it."""
        now = time.time()
        exp = self._mem.get(ip)
        if exp is not None and exp > now:
            return int(exp - now), False
        self._room(self._counts, lambda n: float("inf"))
        n = self._counts.get(ip, 0) + 1
        self._counts[ip] = n
        eff = ban_length(seconds, n, escalate)
        self._room(self._mem, lambda until: until)
        self._mem[ip] = now + eff
        return eff, True

    async def strike(self, key: str, window: int) -> int:
        """Count one strike for key inside a sliding-ish fixed window; returns
        the count so far (counted in this process while Redis does not answer)."""
        if self._redis is not None:
            try:
                n = await self._redis.incr(f"strike:{key}")
                if int(n) == 1:
                    await self._redis.expire(f"strike:{key}", window)
                return int(n)
            except Exception as e:
                logger.debug(f"[ban-store] strike: Redis failed: {type(e).__name__}")
                self._redis_failed("strike", e)
        now = time.time()
        hits = [t for t in self._strikes.get(key, []) if t > now - window]
        hits.append(now)
        self._room(self._strikes, lambda times: (times[-1] + window) if times else 0)
        self._strikes[key] = hits
        return len(hits)

    async def _seen_in_window(self, rkey: str, member: str, window: int) -> int:
        """Redis: the members seen under rkey in the last `window` seconds,
        each by its own last time (a sorted set scored by time), as the
        memory branches count. A plain set whose TTL every call renewed never
        let a member age out while traffic went on: visitors behind one NAT
        polling over hours added up as if in one window. Raises."""
        now = time.time()
        await self._redis.zadd(rkey, {member: now})
        await self._redis.zremrangebyscore(rkey, "-inf", f"({now - window}")  # older than the window, like the memory branch
        await self._redis.expire(rkey, window)
        return int(await self._redis.zcard(rkey))

    async def distinct(self, key: str, member: str, window: int) -> int:
        """How many different members were seen under key in the window (the
        enumeration trap: conversation ids asked about from one IP)."""
        if self._redis is not None:
            try:
                return await self._seen_in_window(f"seen:{key}", member, window)
            except Exception as e:
                logger.debug(f"[ban-store] distinct: Redis failed: {type(e).__name__}")
                self._redis_failed("distinct", e)
        now = time.time()
        self._room(self._distinct, lambda members: (max(members.values()) + window) if members else 0)
        seen = self._distinct.setdefault(key, {})
        for k in [k for k, t in seen.items() if t < now - window]:
            seen.pop(k, None)
        seen[member] = now
        return len(seen)

    async def note_auth_email(self, ip: str, email: str, window: int) -> int:
        """Record a failed login's email for ip; the distinct emails seen from
        it within window (0 on a Redis failure — fail-open)."""
        address = (email or "").strip().lower()
        if self._redis is not None:
            try:
                return await self._seen_in_window(f"seen:authmail:{ip}", address, window)
            except Exception as e:
                logger.warning(f"[ban-store] auth-email redis failed: {type(e).__name__}")
                return 0
        now = time.time()
        seen = self._auth_emails.setdefault(ip, {})
        for k in [k for k, t in seen.items() if t < now - window]:
            seen.pop(k, None)
        seen[address] = now
        return len(seen)

    async def unban(self, ip: str) -> bool:
        """False when the live ban could not be lifted: the caller must not
        record an unban that did not happen (the identity stays blocked)."""
        if self._redis is not None:
            try:
                await self._redis.delete(f"ban:{ip}")
            except Exception as e:
                logger.warning(f"[ban-store] unban redis failed: {type(e).__name__}")
                return False
        self._mem.pop(ip, None)
        return True

    async def revoke_sessions(self, user_id: str) -> None:
        ts = int(time.time())
        # Always in memory too (one process, ADR-5): the read path is sync and
        # goes through response_cache's client, which may be down even when
        # this async one works — a revocation must never be silently missed
        # (review fix).
        _MEM_REVOKED[user_id] = ts
        if self._redis is not None:
            try:
                await self._redis.set(f"revoked_before:{user_id}", ts)
            except Exception as e:
                logger.warning(f"[ban-store] revoke redis failed (memory still holds it): {type(e).__name__}")


# Session revocation read path is SYNC (auth.get_current_user runs under a
# threadpool Depends), so it uses a sync Redis client or the memory dict.
_MEM_REVOKED: dict[str, int] = {}


def revoked_before_sync(user_id: str) -> Optional[int]:
    """The latest revocation mark for the user, from Redis and from memory."""
    marks = [v for v in (_MEM_REVOKED.get(user_id),) if v]
    try:
        from app.services.response_cache import _get_redis
        r = _get_redis()
        if r is not None:
            v = r.get(f"revoked_before:{user_id}")
            if v:
                marks.append(int(v))
    except Exception as e:
        logger.debug(f"[ban-store] revoked_before_sync redis read failed: {type(e).__name__}")
    return max(marks) if marks else None


def get_store() -> Optional[BanStore]:
    """The ban store, or None when fail-open (no Redis AND nothing in memory is
    acceptable — memory store is always available, so this returns a store)."""
    global _store
    if _store is not None:
        return _store
    redis_client = None
    try:
        from config.settings import settings
        if settings.redis_url:
            import redis.asyncio as aioredis
            redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
    except Exception as e:
        logger.warning(f"[ban-store] redis.asyncio unavailable, using memory: {type(e).__name__}")
        redis_client = None
    _store = BanStore(redis_client)
    return _store


def _reset_for_tests() -> None:
    global _store
    _store = None
    _MEM_REVOKED.clear()
    STORE_HEALTH.update(redis_failures=0, memory_answers=0)
