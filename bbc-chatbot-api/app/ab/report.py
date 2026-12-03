"""The A/B report: every declared test, read the one way the plan allows (3 Dec 2026).

For each test that runs: the units each arm got under the split that holds now (exposures, migration 059), whether
that split is the one promised (SRM, read first: a broken split makes every other number meaningless), each treatment
against the control on the units whose outcome window has closed, and the verdict at a fixed horizon: no verdict
before each arm holds the planned number of units, and then one analysis only, on the first planned units of each arm
(by exposure time). Units exposed later never move it, and once every comparison is decided the verdict is saved
(experiment_decisions): an older exposure written late, after a retry, cannot change it either. The verdict a reader
saw stays the verdict; only a split found broken afterwards is still shown over it. A test with no measured base rate gets its counts and no verdict.
With more than one treatment the level is split between them (Bonferroni), so three arms are not three chances.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.ab import registry, stats

logger = logging.getLogger(__name__)

# How long after its exposure a unit's outcome is read: a contact or a CRM lead within a week, a detail after the
# contact within a day (it comes in minutes, before the agent writes).
OUTCOME_DAYS = {registry.CONTACT: 7, registry.IN_CRM: 7, registry.DETAIL_BEFORE_AGENT: 1}

AB_REPORT_HEALTH: dict[str, int] = {"reads": 0, "read_errors": 0, "table_missing": 0, "decisions_saved": 0,
                                     "decision_errors": 0, "decisions_stale": 0, "decision_saver_missing": 0}
DECISIONS = "experiment_decisions"
_FINAL = (stats.BETTER, stats.WORSE, stats.NO_DIFFERENCE)

NOT_RUNNING = "not_running"
UNPLANNED = "unplanned"
TABLE_MISSING = "table_missing"
READ_FAILED = "read_failed"


def _missing(e: Exception) -> bool:
    text = str(e).lower()
    code = str(getattr(e, "code", "") or "").upper()
    return code in ("42P01", "42883", "PGRST202", "PGRST205") or "ab_report" in text and "could not find" in text \
        or "experiment_exposures" in text and "does not exist" in text


async def _counts(e: registry.Experiment, split: str) -> list[dict]:
    from app.db.supabase import _run_sync, get_client

    # The fixed horizon: only the first planned units of each arm are analysed (none capped without a plan).
    params: dict[str, Any] = {
        "p_experiment": e.key, "p_split": split, "p_unit": e.unit, "p_metric": e.metric,
        "p_days": OUTCOME_DAYS[e.metric], "p_limit": e.needed_per_arm(),
    }
    # Units also exposed to a test this one excludes may have read its words: left out, whatever the period marks say
    # (sent only when there is one, so the other tests read with an ab_report that predates the parameter too).
    if e.exclusive_with:
        params["p_exclude"] = list(e.exclusive_with)
    res = await _run_sync(
        lambda: get_client().rpc("ab_report", params).execute(),
        label="ab_report",
    )
    return [r for r in (getattr(res, "data", None) or []) if isinstance(r, dict)]


def _ts(value: Any) -> datetime:
    """A timestamp from the database; ValueError when it is not one (the caller counts it as a failed read)."""
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


async def _decision(e: registry.Experiment, key: str) -> Optional[dict]:
    """The verdict saved for the current stint of this test's split, or None when none was reached yet.

    `key` is the split, or "split@period_from" for a stint after the first. The stint's verdict is the first one saved
    under that split (any of its stint keys) after the stint began: period_from can move later after the verdict, when
    a late exposure or period mark of the previous split is written, and the verdict must still be found (it was
    decided after any such row's own time). A verdict decided before period_from belongs to an earlier stint. Two reads
    racing across such a late write can save two verdicts under two keys: the first saved wins, for both and for every
    later read."""
    from app.db.supabase import _run_sync, get_client

    split, _, since = key.partition("@")
    def query():
        q = get_client().table(DECISIONS).select("split,report,decided_at").eq("experiment", e.key)
        if since:
            q = q.gt("decided_at", since)   # an earlier stint's verdicts never count against the row limit
        return q.order("decided_at", desc=False).limit(500).execute()

    res = await _run_sync(query, label="ab_decision")
    floor = _ts(since) if since else None
    for row in getattr(res, "data", None) or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("split") or "")
        if name != split and not name.startswith(split + "@"):
            continue
        if floor is not None and _ts(row.get("decided_at")) <= floor:
            continue
        return row
    return None


class StintChanged(Exception):
    """The test left its split (a period mark or an exposure under another split) after its counts were read: the
    verdict reached on them is not saved. The next read counts the stint that holds then."""


def _saver_missing(exc: Exception) -> bool:
    text = str(exc).lower()
    code = str(getattr(exc, "code", "") or "").upper()
    return code in ("42883", "PGRST202") or ("ab_save_decision" in text and "could not find" in text)


async def _save_decision(e: registry.Experiment, key: str, report: dict, *, read_at: Optional[str] = None) -> dict:
    """Save this stint's verdict unless one is there, and return the stint's verdict (ab_save_decision: one saver at a
    time per experiment and split, so two reads racing across a late write never save two). StintChanged when the test
    left its split after `read_at`, the moment its counts were read: nothing is saved then."""
    from app.db.supabase import _run_sync, get_client

    split, _, since = key.partition("@")
    res = await _run_sync(
        lambda: get_client().rpc("ab_save_decision", {
            "p_experiment": e.key, "p_split": split, "p_key": key, "p_since": since or None, "p_report": report,
            "p_read_at": read_at,
        }).execute(),
        idempotent=False,   # an insert is never repeated: a write that landed is found by the next read
        label="ab_decision_save",
    )
    rows = [r for r in (getattr(res, "data", None) or []) if isinstance(r, dict)]
    if not rows:
        raise StintChanged(f"{e.key} left split {split} after its counts were read")
    return rows[0]


def _comparisons(e: registry.Experiment, by_arm: dict[str, dict], shares: tuple[float, ...]) -> list[dict]:
    treatments = [a for a, s in zip(e.arms[1:], shares[1:]) if s > 0]
    alpha = stats.ALPHA / max(1, len(treatments))
    needed = e.needed_per_arm()
    control = by_arm[e.control]
    out = []
    for arm in treatments:
        t = by_arm[arm]
        if needed is None:
            c = stats.two_proportions(control["converted"], control["analysed"], t["converted"], t["analysed"],
                                      alpha=alpha)
            state = UNPLANNED
        else:
            # The split is checked once, on every unit exposed (read); these counts are capped at the horizon.
            v = stats.verdict(control["converted"], control["analysed"], t["converted"], t["analysed"], needed,
                              shares=None, alpha=alpha)
            c, state = v.comparison, v.state
        out.append({
            "arm": arm,
            "state": state,
            "alpha": alpha,
            "needed_per_arm": needed,
            "progress": min(1.0, min(control["analysed"], t["analysed"]) / needed) if needed else None,
            "diff": c.diff if c else None,
            "ci_low": c.ci_low if c else None,
            "ci_high": c.ci_high if c else None,
            "p_value": c.p_value if c else None,
            "method": c.method if c else None,
        })
    return out


async def read(e: registry.Experiment) -> dict[str, Any]:
    """One test's report. Never raises: a failed read is the test's state, counted and logged."""
    base: dict[str, Any] = {
        "key": e.key, "question": e.question, "unit": e.unit, "arms": list(e.arms), "metric": e.metric,
        "base_rate": e.base_rate, "min_effect": e.min_effect, "plan_source": e.plan_source,
        "needed_per_arm": e.needed_per_arm(), "outcome_days": OUTCOME_DAYS.get(e.metric) if e.metric else None,
    }
    shares = e.current_shares()
    split = e.split_label()
    # The moment the counts are read (the API's clock, as the period marks and exposures): a verdict reached on them is
    # saved only if the test did not leave this split after it (ab_save_decision).
    read_at = datetime.now(timezone.utc).isoformat()
    base.update({"shares": list(shares) if shares else None, "split": split})
    if not e.running() or split is None or shares is None:
        return {**base, "state": NOT_RUNNING}
    AB_REPORT_HEALTH["reads"] += 1
    try:
        rows = await _counts(e, split)
    except Exception as exc:
        if _missing(exc):
            AB_REPORT_HEALTH["table_missing"] += 1
            logger.warning(f"[ab] report for {e.key}: migration 059 not applied ({type(exc).__name__})")
            return {**base, "state": TABLE_MISSING}
        AB_REPORT_HEALTH["read_errors"] += 1
        logger.warning(f"[ab] report for {e.key} failed: {type(exc).__name__}: {exc}")
        return {**base, "state": READ_FAILED}
    by_arm = {a: {"arm": a, "units": 0, "mature": 0, "analysed": 0, "converted": 0, "first_at": None, "last_at": None}
              for a in e.arms}
    # The current stint of this split starts when the test last ran under another split, by its period marks or its
    # exposures (ab_report); a verdict is saved for the stint, so a split that comes back is decided again, never read
    # with its earlier stint.
    period_from = next((r.get("period_from") for r in rows if r.get("period_from")), None)
    decision_key = f"{split}@{period_from}" if period_from else split
    for r in rows:
        if r.get("arm") in by_arm:
            by_arm[r["arm"]].update({k: r.get(k) for k in ("units", "mature", "converted", "first_at", "last_at")})
            # An older ab_report (no p_limit) analyses every mature unit.
            by_arm[r["arm"]]["analysed"] = r.get("analysed", r.get("mature")) or 0
    for a in by_arm.values():
        a["rate"] = (a["converted"] / a["analysed"]) if a["analysed"] else None
    live = [(a, s) for a, s in zip(e.arms, shares) if s > 0]
    split_check = stats.srm([by_arm[a]["units"] for a, _ in live], [s for _, s in live])
    comparisons = _comparisons(e, by_arm, shares)
    if split_check is not None and split_check.broken:
        state = stats.SPLIT_BROKEN
    elif not e.planned:
        state = UNPLANNED
    elif any(c["state"] in (stats.BETTER, stats.WORSE) for c in comparisons):
        state = next(c["state"] for c in comparisons if c["state"] in (stats.BETTER, stats.WORSE))
    elif comparisons and all(c["state"] == stats.NO_DIFFERENCE for c in comparisons):
        state = stats.NO_DIFFERENCE
    else:
        state = stats.COLLECTING
    out = {
        **base,
        "state": state,
        "arms_counts": [by_arm[a] for a in e.arms],
        "srm": None if split_check is None else {"chi2": split_check.chi2, "p_value": split_check.p_value,
                                                 "broken": split_check.broken},
        "comparisons": comparisons,
        "decided_at": None,
        "period_from": period_from,
    }
    # No row: no unit exposed in this split's current stint, so no saved verdict can be this stint's. ab_report sends
    # period_from only with a row, so without one the plain key would wrongly pick up an earlier stint's verdict.
    if e.planned and rows:
        out = await _held_to_decision(e, decision_key, out, read_at=read_at)
    return out


async def _held_to_decision(e: registry.Experiment, split: str, out: dict[str, Any], *,
                            read_at: Optional[str] = None) -> dict[str, Any]:
    """The verdict shown is always the saved one: a verdict saved for this split is shown as saved (its comparisons and
    analysed counts; the units exposed and the split check stay today's), and a verdict reached now is saved and then
    read back, so two first reads racing both show the one that won. When the saved verdict cannot be read or saved,
    no verdict is shown (READ_FAILED, counted and logged): a verdict shown once must never change on a later read."""
    broken = bool(out["srm"] and out["srm"]["broken"])
    final = not broken and bool(out["comparisons"]) and all(c["state"] in _FINAL for c in out["comparisons"])
    saved = None
    try:
        saved = await _decision(e, split)
        if saved is None and final:
            saved = await _save_decision(e, split, {k: out[k] for k in ("state", "arms_counts", "comparisons")},
                                         read_at=read_at)
            AB_REPORT_HEALTH["decisions_saved"] += 1
            if not isinstance(saved, dict):
                saved = await _decision(e, split)
            if saved is None:
                raise LookupError("the verdict just saved is not there")
    except StintChanged as exc:
        # Not a failure: the counts were of a stint that ended while they were read. No verdict on them.
        AB_REPORT_HEALTH["decisions_stale"] += 1
        logger.info(f"[ab] {exc}: verdict not saved")
        return _withheld(out)
    except Exception as exc:
        if _saver_missing(exc):
            # The API runs before the part of migration 059 that holds ab_save_decision: no verdict until it does.
            AB_REPORT_HEALTH["decision_saver_missing"] += 1
            logger.warning(f"[ab] ab_save_decision missing (migration 059 not fully applied): {e.key} withheld")
            return _withheld(out)
        AB_REPORT_HEALTH["decision_errors"] += 1
        logger.warning(f"[ab] saved verdict for {e.key} not read or written: {type(exc).__name__}: {exc}")
        if final:
            return {**out, "state": READ_FAILED, "comparisons": [], "decided_at": None}
        return _withheld(out)
    if not (saved and isinstance(saved.get("report"), dict)):
        return _withheld(out)
    held = saved["report"]
    by_arm = {a["arm"]: a for a in held.get("arms_counts") or [] if isinstance(a, dict)}
    for a in out["arms_counts"]:
        h = by_arm.get(a["arm"])
        if h:
            a.update({k: h.get(k) for k in ("analysed", "converted", "rate")})
    return {**out, "comparisons": held.get("comparisons") or out["comparisons"],
            "state": stats.SPLIT_BROKEN if broken else held.get("state", out["state"]),
            "decided_at": saved.get("decided_at")}


def _withheld(out: dict[str, Any]) -> dict[str, Any]:
    """No verdict before the whole decision is saved: with three arms, a comparison that reached its horizon while
    the other still collects is shown as collecting (its gap and interval stay), since it is saved only with the other
    one and a late exposure could move it until then."""
    # A broken split keeps its own state, but its comparisons are not verdicts either: nothing is called on a split
    # that did not hold, and nothing unsaved is called at all.
    comparisons = [dict(c, state=stats.COLLECTING) if c["state"] in _FINAL else c for c in out["comparisons"]]
    state = stats.COLLECTING if out["state"] in _FINAL else out["state"]
    return {**out, "comparisons": comparisons, "state": state}


async def read_all() -> list[dict[str, Any]]:
    return [await read(e) for e in registry.EXPERIMENTS if e.kind == registry.TEST]


def find(key: str) -> Optional[registry.Experiment]:
    e = registry.get(key)
    return e if e is not None and e.kind == registry.TEST else None
