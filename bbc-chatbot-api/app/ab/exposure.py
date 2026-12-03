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
"""

from __future__ import annotations

import asyncio
import logging
import queue
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Optional

from app.ab import registry

logger = logging.getLogger(__name__)

TABLE = "experiment_exposures"
_QUEUE_MAX = 10_000
_FLUSH_EVERY_SECONDS = 3.0
_FLUSH_AT_ROWS = 200
_SEEN_MAX = 50_000          # units already queued by this process: a repeat costs nothing

_q: "queue.Queue[dict]" = queue.Queue(maxsize=_QUEUE_MAX)
_seen: "OrderedDict[tuple[str, str], None]" = OrderedDict()
_warned_missing = False
_warned_keys: set[str] = set()

AB_EXPOSURE_HEALTH: dict[str, Any] = {
    "recorded": 0,          # queued for writing
    "repeat": 0,            # the unit was already queued by this process: nothing to do
    "not_running": 0,       # the test does not run now (or its switch does not read): nothing recorded
    "unknown": 0,           # an experiment or arm the registry does not know: a bug, logged
    "dropped": 0,           # the queue was full
    "written": 0,
    "write_errors": 0,
    "table_missing": False,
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

    unique = list({(r["experiment"], r["unit_id"]): r for r in rows}.values())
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
    global _warned_missing
    while True:
        try:
            _q.get_nowait()
        except queue.Empty:  # noqa: silent — tests only: the queue is empty, nothing reaches a client here
            break
    _seen.clear()
    _warned_keys.clear()
    _warned_missing = False
    for k in AB_EXPOSURE_HEALTH:
        AB_EXPOSURE_HEALTH[k] = False if k == "table_missing" else 0
