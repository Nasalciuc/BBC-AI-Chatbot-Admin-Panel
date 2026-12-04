"""Who was exposed to which arm, and when: the denominator of every A/B test (experiment_exposures, migration 059).

Until 3 Dec 2026 a test's arm was written only on a chat's metadata, so a test was read over the visitors who
started a chat. When the variant changes whether a visitor starts a chat at all, that compares two different
crowds. Now the arm is recorded where the unit meets the variant, for both arms alike, before the visitor does
anything: the report reads every exposed unit and what came of it.

record() is called on the request path and never waits, never raises: a bounded in-memory queue, written in batches
in the background (start_flusher, as app.ai.ledger does). The first exposure of a unit wins (the table's key is
(experiment, unit_id)): a later visit, or a visit after the split changed, never moves a unit to another arm or
another period. Nothing is recorded while a test does not run (registry: fewer than two arms with a share), nor for
rollouts and holdouts. Every row not written is counted in /health (ab_exposures), never silent.

The flusher also marks each test's split as it is now (mark_periods: experiment_periods, "off" while it does not run),
so a period ends when the switches change even if nobody is exposed under the next split: a test turned back to an
earlier split never reads its earlier stint again (ab_report's period_from).
"""

from __future__ import annotations

import asyncio
import logging
import queue
from collections import OrderedDict, deque
from datetime import datetime, timezone
from typing import Any, Optional

from app.ab import registry

logger = logging.getLogger(__name__)

TABLE = "experiment_exposures"
PERIODS_FN = "ab_mark_period"
OFF = "off"                 # the period mark of a test that does not run now
_QUEUE_MAX = 10_000
_FLUSH_EVERY_SECONDS = 3.0
_FLUSH_AT_ROWS = 200
_SEEN_MAX = 50_000          # units already queued by this process: a repeat costs nothing

_q: "queue.Queue[dict]" = queue.Queue(maxsize=_QUEUE_MAX)
_seen: "OrderedDict[tuple[str, str], None]" = OrderedDict()
_warned_missing = False
_warned_keys: set[str] = set()
_observed: dict[str, str] = {}  # experiment -> the split this process last saw it run under
# experiment -> the splits seen but not written yet, oldest first, each with the moment it was seen: a mark that fails
# stays here until written, so a period that came and went while the database was unreachable is still marked.
_pending: dict[str, "deque[tuple[str, str]]"] = {}
_PENDING_MAX = 100
_warned_periods_missing = False

AB_EXPOSURE_HEALTH: dict[str, Any] = {
    "recorded": 0,          # queued for writing
    "repeat": 0,            # the unit was already queued by this process: nothing to do
    "not_running": 0,       # the test does not run now (or its switch does not read): nothing recorded
    "unknown": 0,           # an experiment or arm the registry does not know: a bug, logged
    "dropped": 0,           # the queue was full
    "written": 0,
    "write_errors": 0,
    "table_missing": False,
    "periods_marked": 0,    # a test's split changed (or this process started) and the database had another one
    "period_errors": 0,     # a period mark not written: kept and retried on the next tick
    "periods_dropped": 0,   # unwritten marks past _PENDING_MAX for one test (the oldest go): a long outage
    "periods_missing": False,  # ab_mark_period / experiment_periods missing: periods end only at exposures
}


def _forget(rows: list[dict]) -> None:
    """Rows that were not written and will not be retried: their units may be recorded again on their next exposure
    (else that exposure is counted as a repeat and the unit is lost from the test for the life of the process)."""
    for r in rows:
        _seen.pop((r.get("experiment"), r.get("unit_id")), None)


def _remember(key: tuple[str, str]) -> bool:
    """True when this unit was not queued before by this process."""
    if key in _seen:
        _seen.move_to_end(key)
        return False
    _seen[key] = None
    if len(_seen) > _SEEN_MAX:
        _seen.popitem(last=False)
    return True


def record(experiment: str, unit_id: Optional[str], arm: Optional[str], *, site: Optional[str] = None,
           context: Optional[str] = None) -> bool:
    """The unit met the arm's variant now. True when queued. Never raises: a test is measured, never served, by
    this."""
    try:
        if not unit_id or not arm:
            return False
        exp = registry.get(experiment)
        if exp is None or arm not in exp.arms:
            AB_EXPOSURE_HEALTH["unknown"] += 1
            tag = f"{experiment}:{arm}"
            if tag not in _warned_keys:
                _warned_keys.add(tag)
                logger.error(f"[ab] exposure for {tag} not in the registry: not recorded (app/ab/registry.py)")
            return False
        if exp.kind != registry.TEST:
            return False
        split = exp.split_label()
        if split is None or not exp.running():
            AB_EXPOSURE_HEALTH["not_running"] += 1
            return False
        uid = str(unit_id)[:128]
        key = (experiment, uid)
        if key in _seen:
            _seen.move_to_end(key)
            AB_EXPOSURE_HEALTH["repeat"] += 1
            return False
        # Remembered only once queued: a unit dropped on a full queue is recorded on its next exposure.
        _q.put_nowait({
            "experiment": experiment,
            "unit_id": uid,
            "arm": arm,
            "split": split,
            "exposed_at": datetime.now(timezone.utc).isoformat(),
            "site": (site or None) and str(site)[:16],
            "context": (context or None) and str(context)[:64],
        })
        _remember(key)
        AB_EXPOSURE_HEALTH["recorded"] += 1
        return True
    except queue.Full as e:
        AB_EXPOSURE_HEALTH["dropped"] += 1
        if AB_EXPOSURE_HEALTH["dropped"] % 100 == 1:
            logger.warning(f"[ab] exposure queue full ({type(e).__name__}): {AB_EXPOSURE_HEALTH['dropped']} dropped so far")
        return False
    except Exception as e:
        AB_EXPOSURE_HEALTH["write_errors"] += 1
        logger.warning(f"[ab] exposure of {experiment} not recorded: {type(e).__name__}: {e}")
        return False


def _drain(limit: int) -> list[dict]:
    rows: list[dict] = []
    while len(rows) < limit:
        try:
            rows.append(_q.get_nowait())
        except queue.Empty:  # noqa: silent — an empty queue is where draining stops
            break
    return rows


def _missing_table(e: Exception) -> bool:
    text = str(e).lower()
    code = str(getattr(e, "code", "") or "").upper()
    return code in ("42P01", "PGRST205") or (TABLE in text and ("does not exist" in text or "could not find" in text))


async def _write(rows: list[dict]) -> None:
    global _warned_missing
    from app.db.supabase import _run_sync, get_client

    # First exposure wins, inside a batch as in the table: a unit evicted from _seen and met again before its first row
    # is flushed queues a second row, and that later row must not replace the first one's time and arm.
    first: dict[tuple[str, str], dict] = {}
    for r in rows:
        first.setdefault((r["experiment"], r["unit_id"]), r)
    unique = list(first.values())
    try:
        await _run_sync(
            lambda: get_client().table(TABLE).upsert(
                unique, on_conflict="experiment,unit_id", ignore_duplicates=True,
            ).execute(),
            idempotent=True,
            label="ab_exposures",
        )
        AB_EXPOSURE_HEALTH["written"] += len(unique)
        AB_EXPOSURE_HEALTH["table_missing"] = False
        _warned_missing = False
    except asyncio.CancelledError as e:
        # Shutdown cancelled the write in flight: the batch is no longer in the queue, so it goes back (the last flush
        # at shutdown writes it) or is counted as dropped, and the cancellation goes on.
        _requeue(unique, e)
        raise
    except Exception as e:
        if _missing_table(e):
            AB_EXPOSURE_HEALTH["table_missing"] = True
            AB_EXPOSURE_HEALTH["dropped"] += len(unique)
            # Once migration 059 is applied, these units are recorded on their next exposure.
            _forget(unique)
            if not _warned_missing:
                _warned_missing = True
                logger.warning(f"[ab] {TABLE} missing (migration 059 not applied): exposures dropped, counted")
            return
        AB_EXPOSURE_HEALTH["write_errors"] += 1
        _requeue(unique, e)
        raise


def _requeue(unique: list[dict], e: BaseException) -> None:
    """A batch not written goes back in the queue while there is room: a short outage loses nothing; what does not
    fit is counted as dropped."""
    put_back = 0
    for r in unique:
        try:
            _q.put_nowait(r)
            put_back += 1
        except queue.Full:  # noqa: silent — what does not fit is counted as dropped just below
            break
    AB_EXPOSURE_HEALTH["dropped"] += len(unique) - put_back
    # What did not fit is not retried: those units may be recorded again (the table's key stops a duplicate if the
    # failed write had in fact landed).
    _forget(unique[put_back:])
    logger.warning(f"[ab] {len(unique)} exposures not written ({type(e).__name__}: {e}); {put_back} queued again")


def _period_of(exp: "registry.Experiment") -> Optional[str]:
    """The split a test runs under now, OFF when it does not run, None when its switch does not read (nothing is
    marked: a switch read wrongly must not end a period)."""
    split = exp.split_label()
    if split is None:
        return None
    return split if exp.running() else OFF


def _missing_periods(e: Exception) -> bool:
    text = str(e).lower()
    code = str(getattr(e, "code", "") or "").upper()
    return code in ("42P01", "42883", "PGRST202", "PGRST205") or (
        ("experiment_periods" in text or PERIODS_FN in text)
        and ("does not exist" in text or "could not find" in text))


def _observe() -> None:
    """Each test's split as it is now; a change from the last one seen (or the first look of this process) is queued to
    be marked, with the moment it was seen."""
    now = datetime.now(timezone.utc).isoformat()
    for exp in registry.EXPERIMENTS:
        if exp.kind != registry.TEST:
            continue
        split = _period_of(exp)
        if split is None or _observed.get(exp.key) == split:
            continue
        _observed[exp.key] = split
        q = _pending.setdefault(exp.key, deque())
        if len(q) >= _PENDING_MAX:
            q.popleft()
            AB_EXPOSURE_HEALTH["periods_dropped"] += 1
            logger.warning(f"[ab] {exp.key}: {_PENDING_MAX} period marks unwritten, the oldest dropped")
        q.append((split, now))


async def mark_periods() -> int:
    """Each test's split as it is now, written to experiment_periods when it is not the last one marked there, after
    every earlier change this process saw and could not write yet (in order, each at the moment it was seen). The number
    of marks written or found already there. Never raises but for cancellation: a mark not written stays queued,
    counted, and is tried again on the next tick."""
    global _warned_periods_missing
    from app.db.supabase import _run_sync, get_client

    done = 0
    try:
        _observe()
    except Exception as e:
        AB_EXPOSURE_HEALTH["period_errors"] += 1
        logger.warning(f"[ab] test splits not read for period marks: {type(e).__name__}: {e}")
    for key, q in _pending.items():
        while q:
            split, at = q[0]
            try:
                res = await _run_sync(
                    lambda k=key, s=split, t=at: get_client().rpc(
                        PERIODS_FN, {"p_experiment": k, "p_split": s, "p_at": t}).execute(),
                    idempotent=True,   # a repeat of the same split writes nothing
                    label="ab_periods",
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _missing_periods(e):
                    AB_EXPOSURE_HEALTH["periods_missing"] = True
                    if not _warned_periods_missing:
                        _warned_periods_missing = True
                        logger.warning(f"[ab] {PERIODS_FN} missing (migration 059 not fully applied): periods end "
                                       f"only at exposures until it runs; marks kept ({type(e).__name__})")
                    return done  # every other mark would fail the same way this tick
                AB_EXPOSURE_HEALTH["period_errors"] += 1
                logger.warning(f"[ab] period mark of {key} ({split}) not written: {type(e).__name__}: {e}")
                break  # this test's later marks wait: they must land after this one
            q.popleft()
            if getattr(res, "data", None) is True:
                AB_EXPOSURE_HEALTH["periods_marked"] += 1
                logger.info(f"[ab] {key}: new period under split {split}")
            AB_EXPOSURE_HEALTH["periods_missing"] = False
            _warned_periods_missing = False
            done += 1
    return done


async def flush_once() -> int:
    """Write what is queued, in batches. The number of rows taken."""
    taken = 0
    while True:
        rows = _drain(_FLUSH_AT_ROWS)
        if not rows:
            return taken
        taken += len(rows)
        await _write(rows)


async def _flush_forever() -> None:
    while True:
        try:
            await asyncio.sleep(_FLUSH_EVERY_SECONDS)
            await mark_periods()
            await flush_once()
        except asyncio.CancelledError:
            try:
                await flush_once()
            except Exception as e:
                logger.warning(f"[ab] last exposure flush at shutdown failed: {type(e).__name__}")
            raise
        except Exception as e:
            # _write counted and logged it; the next tick retries what went back in the queue.
            logger.debug(f"[ab] exposure flush retried next tick: {type(e).__name__}")


def start_flusher():
    return asyncio.create_task(_flush_forever(), name="ab_exposure_flusher")


def health() -> dict:
    return {**AB_EXPOSURE_HEALTH, "queued": _q.qsize()}


def _reset_for_tests() -> None:
    global _warned_missing, _warned_periods_missing
    while True:
        try:
            _q.get_nowait()
        except queue.Empty:  # noqa: silent — tests only: the queue is empty, nothing reaches a client here
            break
    _seen.clear()
    _warned_keys.clear()
    _observed.clear()
    _pending.clear()
    _warned_missing = False
    _warned_periods_missing = False
    for k, v in AB_EXPOSURE_HEALTH.items():
        AB_EXPOSURE_HEALTH[k] = False if isinstance(v, bool) else 0
