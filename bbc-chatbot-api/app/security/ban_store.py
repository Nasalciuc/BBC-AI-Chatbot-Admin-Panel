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
import uuid
from collections import deque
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
# The strike times, or the members, kept in this process for ONE key: past this many the oldest go. Far above every
# jail's limit (the largest is in the tens), so no count that matters is cut; without it one address could grow its
# own key for a whole window while Redis is down.
_PER_KEY_MAX = 1000
# A ban another request holds whose time left could not be read: kept here this long at most, so the address stays
# refused if Redis goes on failing, and not for the length THIS call asked for (the holder's may be far shorter).
_PROVISIONAL_HOLD = 60
# Deletes ban:<ip> only while it still holds the one claim named (compare and delete in one step: between a GET and
# a DELETE another unban and a new claim could come, and the new claim would be the one deleted).
_DROP_OWN_CLAIM = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
# One strike: counted, and the count given its window if it has none (its first strike, or a count whose window was
# lost), in one step. Two requests at once can then neither leave a count without an end nor start its window twice;
# a count that has its window keeps it.
_STRIKE = ("local n = redis.call('incr', KEYS[1]) "
           "if redis.call('ttl', KEYS[1]) == -1 then redis.call('expire', KEYS[1], ARGV[1]) end "
           "return n")
# One more ban of an identity: its repeat count raised and given its month again, in one step (a count raised but
# left without an end would be read by a ban years later as that many repeats).
_COUNT_BAN = "local n = redis.call('incr', KEYS[1]) redis.call('expire', KEYS[1], ARGV[1]) return n"
_store: Optional["BanStore"] = None

# /health/detail → fail2ban.store. redis_failures: calls Redis did not answer; memory_answers: answers given from
# this process instead (a ban read, a strike, a distinct count, a ban set). lifted_meanwhile: bans not claimed here
# because the address was unbanned while the call to Redis was on its way (said apart from "another request holds it").
# evicted_live: entries still running (a ban, a count) that left this process's memory because it was full (_room).
STORE_HEALTH: dict = {"redis_failures": 0, "memory_answers": 0, "lifted_meanwhile": 0, "evicted_live": 0}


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
        self._counts_at: dict[str, float] = {}  # ip -> when that count last grew (it lapses after 30 days, as Redis's)
        self._claiming: dict[str, int] = {}   # ip -> ban() calls now between their SET to Redis and their return
        # Addresses refused here for a minute at most while a parallel call's claim is still on its way: nobody's
        # ban yet, so a call that has to claim in this process claims over it (_ban_here).
        self._provisional: set = set()
        # Addresses held here a minute at most because another request holds their ban in Redis and its time left
        # could not be read. Unlike a provisional hold the ban is somebody's (never claimed over); like it, the
        # time Redis confirms next replaces the minute, shorter too.
        self._unconfirmed: set = set()
        # ip -> (the claim's name, when it ends): claims of this process that an unban overtook and that could not
        # be taken back from Redis. Not believed when Redis shows them, and taken back at the next call.
        self._overtaken: dict[str, tuple[str, float]] = {}
        self._strikes: dict[str, deque] = {}  # key -> hit times, oldest first (memory mode)
        self._auth_emails: dict[str, dict[str, float]] = {}  # ip -> {email: last seen}
        self._distinct: dict[str, dict[str, float]] = {}     # key -> {member: last seen}
        self._windows: dict[str, int] = {}    # a strike's or a distinct count's key -> its own window (seconds)
        self._local: set = set()              # bans claimed here while Redis did not answer (Redis never had them)
        # Unbans are numbered across all addresses. ip -> the number of its last unban; a call notes the number
        # reached when it starts (_started) and is older than any unban numbered above that. When the table is
        # emptied at its bound, _unban_floor keeps the highest number it held: a call that started before that is
        # read as older than an unban it can no longer look up (its knowledge is dropped, never trusted).
        self._unbans: dict[str, int] = {}
        self._unban_seq = 0
        self._unban_floor = 0
        self._failed_logged: set = set()

    def _redis_failed(self, what: str, e: Exception) -> None:
        """Redis did not answer: this process answers instead (said once per kind of call and error)."""
        STORE_HEALTH["redis_failures"] += 1
        STORE_HEALTH["memory_answers"] += 1
        key = (what, type(e).__name__)
        if key not in self._failed_logged and len(self._failed_logged) < 50:
            self._failed_logged.add(key)
            logger.warning(f"[ban-store] {what}: Redis failed ({type(e).__name__}); answered from this process")

    def _room(self, table: dict, key: str, expiry) -> None:
        """Room for a NEW key in a memory table (a key it already holds needs none). At the bound the expired go,
        and if that frees nothing a tenth of the table goes at once, the entries that end soonest first: one sort
        per _MEM_MAX / 10 new keys, not one per write (the reviewer of #338). `expiry(key, value)` is when an
        entry ends."""
        if key in table or len(table) < _MEM_MAX:
            return
        now = time.time()
        for k in [k for k, v in table.items() if expiry(k, v) <= now]:
            del table[k]
        if len(table) < _MEM_MAX:
            return
        # Full of entries still running. The memory stays bounded on purpose: an attack from more addresses than
        # the bound must not take the process down with it, and a ban that cannot be kept for the newest offender
        # is no better than one dropped for the offender whose ban ends soonest. So those go, counted and said
        # (evicted_live in /health): with Redis answering they are still held there; only while it is down are
        # they let in again before their time.
        out = sorted(table, key=lambda k: expiry(k, table[k]))[: max(1, _MEM_MAX // 10)]
        for k in out:
            del table[k]
        STORE_HEALTH["evicted_live"] += len(out)
        if "evicted_live" not in self._failed_logged:
            self._failed_logged.add("evicted_live")
            logger.warning(f"[ban-store] memory full ({_MEM_MAX} entries still running): the {len(out)} that end "
                           "soonest were dropped; counted in /health as fail2ban.store.evicted_live")

    def _counter_ends(self, key: str, last: float) -> float:
        """When a strike's or a distinct count's entry ends: its last hit plus ITS OWN window, not the window of
        whichever call happens to make room (a 5-minute strike must not throw out a live 24-hour count)."""
        return last + self._windows.get(key, 0)

    def _started(self) -> int:
        """Noted by a call before it awaits Redis: the number of the last unban so far."""
        return self._unban_seq

    def _lifted_since(self, ip: str, started: Optional[int]) -> bool:
        """Was the address unbanned (or may it have been: the floor) after the call that noted `started` began?"""
        return started is not None and started < max(self._unbans.get(ip, 0), self._unban_floor)

    def _count_so_far(self, ip: str, now: float) -> int:
        """The repeat count kept here, or 0 once its last ban is older than the 30 days Redis keeps bancount: for."""
        if ip in self._counts and now - self._counts_at.get(ip, 0) > _MONTH:
            self._counts.pop(ip, None)
            self._counts_at.pop(ip, None)
        return self._counts.get(ip, 0)

    def _count(self, ip: str, n: int, now: float) -> None:
        """Keep the address's repeat count and when it grew."""
        self._room(self._counts, ip, lambda k, v: self._counts_at.get(k, 0) + _MONTH)
        self._counts[ip] = n
        self._counts_at[ip] = now
        if len(self._counts_at) > _MEM_MAX:
            self._counts_at = {k: t for k, t in self._counts_at.items() if k in self._counts}

    def _remember(self, ip: str, seconds: int, started: Optional[int] = None) -> None:
        """Keep a ban Redis holds in this process too. `started`: what _started() said when the call that learned
        of the ban began; if the address was unbanned since, that knowledge is older than the unban and is
        dropped (a late reply must not bring a lifted ban back)."""
        if self._lifted_since(ip, started):
            return
        # What was only held meanwhile gives way to what is known now, shorter too; a ban already known keeps
        # the longer of the two ends.
        held = 0 if ip in self._provisional or ip in self._unconfirmed else self._mem.get(ip, 0)
        self._provisional.discard(ip)
        self._unconfirmed.discard(ip)
        self._room(self._mem, ip, lambda k, until: until)
        self._mem[ip] = max(held, time.time() + max(1, int(seconds)))

    async def is_banned(self, ip: str) -> bool:
        if not ip:
            return False
        if self._redis is not None:
            unbans = self._started()
            ttl = None
            try:
                if ip in self._overtaken:
                    await self._take_back(ip)
                # Still an overtaken claim on record (another one came while the take-back waited): what Redis
                # shows under the key may be that lifted claim, so Redis is not read; this process answers.
                if ip not in self._overtaken:
                    # The time left, not just "is it there": a ban this process never set (made before a restart,
                    # or by a ban's late reply) is learned here, so it still holds if Redis fails later. -2: no
                    # such key.
                    ttl = int(await self._redis.ttl(f"ban:{ip}") or 0)
            except Exception as e:
                logger.debug(f"[ban-store] is_banned: Redis failed: {type(e).__name__}")
                self._redis_failed("is_banned", e)
            else:
                if ttl is None:
                    STORE_HEALTH["memory_answers"] += 1
                elif ttl == -2:
                    if ip not in self._local:
                        self._mem.pop(ip, None)   # Redis says it is gone (expired, or lifted elsewhere)
                        self._provisional.discard(ip)
                        self._unconfirmed.discard(ip)
                        return False
                    # Claimed here during an outage: Redis never had it, so its "no" says nothing. Kept its time.
                else:
                    # 0: Redis is about to drop the key (under a second left), so it is kept a second, not a week.
                    # -1: a ban with no end set (never made here): kept as long as a ban can last.
                    self._remember(ip, ttl if ttl > 0 else (1 if ttl == 0 else _MAX_BAN), unbans)
                    return True
        exp = self._mem.get(ip)
        if exp is None:
            return False
        if exp < time.time():
            self._mem.pop(ip, None)
            self._local.discard(ip)
            self._provisional.discard(ip)
            self._unconfirmed.discard(ip)
            return False
        return True

    async def ban(self, ip: str, jail: str, seconds: int, *, escalate: bool = False,
                  repeat: bool = True) -> tuple[int, bool]:
        """Ban ip; each repeat within 30d doubles, capped at a week (`escalate`: the third is at least a week, the
        fifth a month: ban_length). `repeat=False`: exactly `seconds`, every time, and no repeat is counted (a
        network's ban).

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
        if self._redis is None:
            return self._ban_here(ip, seconds, escalate, repeat)
        # Marked for as long as this call is between its SET and its return: a parallel call whose own SET fails
        # must not claim the ban here while this one may already hold it in Redis (two rows for one ban).
        self._claiming[ip] = self._claiming.get(ip, 0) + 1
        try:
            return await self._ban_in_redis(ip, jail, seconds, escalate, repeat)
        finally:
            left = self._claiming.get(ip, 1) - 1
            if left > 0:
                self._claiming[ip] = left
            else:
                self._claiming.pop(ip, None)

    async def _take_back(self, ip: str, mine: Optional[str] = None) -> None:
        """Delete from Redis a claim of this process that an unban overtook: `mine`, or the one kept in _overtaken.
        Only that claim (_DROP_OWN_CLAIM). Raises when Redis does not answer; the claim then stays in _overtaken
        until it is taken back or would have ended by itself."""
        if mine is not None:
            await self._redis.eval(_DROP_OWN_CLAIM, 1, f"ban:{ip}", mine)
            return
        name, until = self._overtaken.get(ip, (None, 0.0))
        if name is not None and until > time.time():   # (else it ended by itself: nothing of it is left in Redis)
            await self._redis.eval(_DROP_OWN_CLAIM, 1, f"ban:{ip}", name)
        # Only the record of the claim just dealt with: while the call above waited, an unban may have cleared it
        # and a later overtaken claim taken its place, and that one is still in Redis.
        if self._overtaken.get(ip, (None, 0.0))[0] == name:
            self._overtaken.pop(ip, None)

    async def _ban_in_redis(self, ip: str, jail: str, seconds: int, escalate: bool, repeat: bool) -> tuple[int, bool]:
        unbans = self._started()
        if ip in self._overtaken:
            # A lifted claim of ours still in Redis would answer the SET NX below "held": out with it first.
            try:
                await self._take_back(ip)
            except Exception as e:
                # The lifted claim may still be under the key: Redis's "held" for it, or its time left, would be
                # that claim's, not a ban's. Redis is not asked further; the ban is made as when it does not answer.
                logger.warning(f"[ban-store] an overtaken claim still not taken back: {type(e).__name__}")
                return self._set_failed(ip, seconds, escalate, repeat, unbans, e)
        left = self._mem.get(ip, 0) - time.time()
        if ip in self._local and left > 0:
            # Claimed in this process while Redis did not answer, and still running: Redis never had it, so its
            # SET NX would say "yours" and the same ban would be counted and recorded a second time.
            return max(1, int(left)), False
        # The value names this one claim (nothing reads the jail from it), so that a claim an unban overtook can
        # take back its own key and no other.
        mine = f"{jail}:{uuid.uuid4().hex}"
        try:
            claimed = await self._redis.set(f"ban:{ip}", mine, nx=True, ex=max(1, int(seconds)))
        except Exception as e:
            logger.debug(f"[ban-store] ban: the SET to Redis failed: {type(e).__name__}")
            return self._set_failed(ip, seconds, escalate, repeat, unbans, e)
        if not claimed:
            # Another request holds it: that is known, whatever the next read does. Never claimed here.
            try:
                ttl = max(0, int(await self._redis.ttl(f"ban:{ip}") or 0))
            except Exception as e:
                STORE_HEALTH["redis_failures"] += 1   # no answer from this process stands in for it
                logger.warning(f"[ban-store] a ban another request holds: its length unreadable "
                               f"({type(e).__name__})")
                # A hold kept meanwhile (provisional) is somebody's ban from here on: Redis said so. Only a ban already
                # known here keeps its own time.
                if ((self._mem.get(ip, 0) <= time.time() or ip in self._provisional)
                        and not self._lifted_since(ip, unbans)):
                    self._remember(ip, min(max(1, int(seconds)), _PROVISIONAL_HOLD), unbans)
                    if len(self._unconfirmed) >= _MEM_MAX:
                        self._unconfirmed.intersection_update(self._mem)
                    self._unconfirmed.add(ip)
                return 0, False
            if ttl:
                self._remember(ip, ttl, unbans)
            return ttl, False
        if self._lifted_since(ip, unbans):
            # The address was unbanned while the SET was on its way, and Redis may have applied the SET after
            # the unban's DELETE: the lifted ban would be back. This claim's own key is taken away again; no
            # count, no row, said apart (lifted_meanwhile).
            STORE_HEALTH["lifted_meanwhile"] += 1
            try:
                await self._take_back(ip, mine)
            except Exception as e:
                # Kept by name: not believed when Redis shows it (is_banned), taken back at the next call.
                STORE_HEALTH["redis_failures"] += 1
                # Always kept, also when the table is full of claims still running: this one is in Redis now, and
                # forgotten it would be believed at the next read (the lifted ban back). Room is made like for
                # any other table: the ended go, then the ones that end soonest, counted (evicted_live).
                self._room(self._overtaken, ip, lambda _k, claim: claim[1])
                self._overtaken[ip] = (mine, time.time() + max(1, int(seconds)))
                logger.warning(f"[ban-store] a ban claimed after an unban could not be taken back: {type(e).__name__}")
            return 0, False
        if not repeat:
            self._remember(ip, seconds, unbans)
            return int(seconds), True
        wanted = 0   # the length this ban should have, once its count is known
        try:
            n = await self._redis.eval(_COUNT_BAN, 1, f"bancount:{ip}", _MONTH)
            # Kept here too: a ban made during a later outage counts on from it (the repeat offender's week).
            # Redis missed the bans made here while it did not answer: this ban is one more than the larger of the
            # two counts, and its length follows that (the count goes on in this process; Redis keeps its own).
            now = time.time()
            n = max(self._count_so_far(ip, now) + 1, int(n))
            self._count(ip, n, now)
            # Worked out as soon as the count is known: whichever call to Redis fails after this, the length holds.
            eff = wanted = ban_length(seconds, n, escalate)
            if eff != seconds:
                await self._redis.expire(f"ban:{ip}", eff)
            self._remember(ip, eff, unbans)
            return eff, True
        except Exception as e:
            STORE_HEALTH["redis_failures"] += 1
            logger.warning(f"[ban-store] ban set, repeat count or length not confirmed: {type(e).__name__}")
            try:
                ttl = int(await self._redis.ttl(f"ban:{ip}") or 0)
            except Exception as e2:
                # The length is then this process's own answer: counted as one.
                STORE_HEALTH["redis_failures"] += 1
                STORE_HEALTH["memory_answers"] += 1
                logger.warning(f"[ban-store] ban length unreadable, base length recorded: {type(e2).__name__}")
                ttl = 0
            eff = ttl if ttl > 0 else int(seconds)
            if wanted > eff and not self._lifted_since(ip, unbans):
                # The count was taken and the longer length worked out, but Redis kept the base one (the EXPIRE
                # failed). The longer one holds in this process, past the end of Redis's key: marked like a ban
                # claimed here, so that Redis's "gone" after the base length does not lift it.
                eff = wanted
                self._mark_local(ip)
            self._remember(ip, eff, unbans)
            return eff, True

    def _set_failed(self, ip: str, seconds: int, escalate: bool, repeat: bool, unbans: int,
                    e: Exception) -> tuple[int, bool]:
        """The ban's SET to Redis failed (or Redis could not be asked): who records the ban, and what holds here."""
        if self._claiming.get(ip, 0) > 1:
            # Another call for this address is at Redis right now and may hold the claim: the ban is its to
            # record. If it fails too it is alone by then (this one has returned) and claims here, once.
            STORE_HEALTH["redis_failures"] += 1
            logger.debug(f"[ban-store] ban: Redis failed ({type(e).__name__}); a parallel call has the claim")
            # Until that call's claim lands the address is refused here all the same, for a minute at most.
            if self._mem.get(ip, 0) <= time.time() and not self._lifted_since(ip, unbans):
                self._remember(ip, min(max(1, int(seconds)), _PROVISIONAL_HOLD), unbans)
                if len(self._provisional) >= _MEM_MAX:
                    self._provisional.intersection_update(self._mem)
                self._provisional.add(ip)
            return int(seconds), False
        logger.debug(f"[ban-store] ban: Redis failed: {type(e).__name__}")
        self._redis_failed("ban", e)
        return self._ban_here(ip, seconds, escalate, repeat, unbans)

    def _ban_here(self, ip: str, seconds: int, escalate: bool, repeat: bool = True,
                  started: Optional[int] = None) -> tuple[int, bool]:
        """The ban in this process (no Redis, or Redis not answering). No await: one request claims it.
        `started`: as in _remember. An address unbanned while the call to Redis was on its way is not banned again
        here by that older call: (0, False), no row, and counted apart (lifted_meanwhile)."""
        if self._lifted_since(ip, started):
            STORE_HEALTH["lifted_meanwhile"] += 1
            logger.warning("[ban-store] ban not claimed here: the address was unbanned while Redis did not answer")
            return 0, False
        now = time.time()
        exp = self._mem.get(ip)
        if exp is not None and exp > now and ip not in self._provisional:
            return int(exp - now), False
        self._provisional.discard(ip)
        self._mem.pop(ip, None)   # a provisional hold gives way to the ban's own length
        if repeat:
            n = self._count_so_far(ip, now) + 1
            self._count(ip, n, now)
            eff = ban_length(seconds, n, escalate)
        else:
            eff = int(seconds)
        self._room(self._mem, ip, lambda k, until: until)
        self._mem[ip] = now + eff
        if self._redis is not None:
            self._mark_local(ip)
        return eff, True

    def _mark_local(self, ip: str) -> None:
        """The ban's time in this process is not Redis's to end (claimed here, or longer here than Redis kept)."""
        if len(self._local) >= _MEM_MAX:
            # Only the marks of bans that left the memory go: a live one keeps its mark, or Redis coming back
            # ("no such key": it never had it) would lift it before its time.
            self._local.intersection_update(self._mem)
        self._local.add(ip)

    async def strike(self, key: str, window: int) -> int:
        """Count one strike for key inside a sliding-ish fixed window; returns
        the count so far (counted in this process while Redis does not answer)."""
        if self._redis is not None:
            try:
                return int(await self._redis.eval(_STRIKE, 1, f"strike:{key}", max(1, int(window))))
            except Exception as e:
                logger.debug(f"[ban-store] strike: Redis failed: {type(e).__name__}")
                self._redis_failed("strike", e)
        now = time.time()
        # The times of one key, oldest first: those that left the window go from the front, the new one comes at
        # the back. Never rebuilt per strike: a flood on one key while Redis is down would cost its square on the
        # event loop (the reviewer of #338).
        hits = self._strikes.get(key)
        if not isinstance(hits, deque):
            self._room(self._strikes, key, lambda k, times: self._counter_ends(k, times[-1] if times else 0))
            hits = self._strikes[key] = deque(hits or (), maxlen=_PER_KEY_MAX)
        while hits and hits[0] <= now - window:
            hits.popleft()
        hits.append(now)
        self._windows[key] = window
        self._trim_windows()
        return len(hits)

    def _trim_windows(self) -> None:
        """The windows of entries that left their tables leave too."""
        if len(self._windows) > 2 * _MEM_MAX + 1000:
            self._windows = {k: w for k, w in self._windows.items() if k in self._strikes or k in self._distinct}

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
        # The members of one key in the order they were last seen (the one seen now goes to the back): those that
        # left the window go from the front. Never all read per call, for the same reason as the strikes.
        self._room(self._distinct, key,
                   lambda k, members: self._counter_ends(k, next(reversed(members.values())) if members else 0))
        self._windows[key] = window
        seen = self._distinct.setdefault(key, {})
        seen.pop(member, None)
        seen[member] = now
        # Read once from the front, then deleted: asking a dict for its first key again after each deletion walks
        # the deleted ones every time (the square again, the reviewer of #338).
        # From the front go those that left the window, and past the bound (_PER_KEY_MAX) the oldest still in it.
        over = len(seen) - _PER_KEY_MAX
        gone = []
        for k, t in seen.items():
            if len(gone) >= over and t >= now - window:
                break
            gone.append(k)
        for k in gone:
            del seen[k]
        self._trim_windows()   # after the count is in its table: the trim keeps only the windows of counts held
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
        self._local.discard(ip)
        self._provisional.discard(ip)
        self._unconfirmed.discard(ip)
        self._overtaken.pop(ip, None)   # the DELETE above took whatever was under the key, that claim too
        # A ban's reply still on its way was read before this: it must not put the ban back (_remember).
        if ip not in self._unbans and len(self._unbans) >= _MEM_MAX:
            self._unban_floor = self._unban_seq   # every unban forgotten here is numbered at most this
            self._unbans.clear()
        self._unban_seq += 1
        self._unbans[ip] = self._unban_seq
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
    STORE_HEALTH.update(redis_failures=0, memory_answers=0, lifted_meanwhile=0, evicted_live=0)
