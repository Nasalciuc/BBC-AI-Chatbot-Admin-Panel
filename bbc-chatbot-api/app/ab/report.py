"""The A/B report: every declared test, read the one way the plan allows (3 Dec 2026).

For each test that runs: the units each arm got under the split that holds now (exposures, migration 059), whether
that split is the one promised (SRM, read first: a broken split makes every other number meaningless), each treatment
against the control on the units whose outcome window has closed, and the verdict at a fixed horizon: no verdict
before each arm holds the planned number of units, and then one analysis only, on the first planned units of each arm
(by exposure time). Units exposed later never move it, so the verdict a reader saw stays the verdict. A test with no measured base rate gets its counts and no verdict.
With more than one treatment the level is split between them (Bonferroni), so three arms are not three chances.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from app.ab import registry, stats

logger = logging.getLogger(__name__)

# How long after its exposure a unit's outcome is read: a contact or a CRM lead within a week, a detail after the
# contact within a day (it comes in minutes, before the agent writes).
OUTCOME_DAYS = {registry.CONTACT: 7, registry.IN_CRM: 7, registry.DETAIL_BEFORE_AGENT: 1}

AB_REPORT_HEALTH: dict[str, int] = {"reads": 0, "read_errors": 0, "table_missing": 0}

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
    res = await _run_sync(
        lambda: get_client().rpc("ab_report", {
            "p_experiment": e.key, "p_split": split, "p_unit": e.unit, "p_metric": e.metric,
            "p_days": OUTCOME_DAYS[e.metric], "p_limit": e.needed_per_arm(),
        }).execute(),
        label="ab_report",
    )
    return [r for r in (getattr(res, "data", None) or []) if isinstance(r, dict)]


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
    return {
        **base,
        "state": state,
        "arms_counts": [by_arm[a] for a in e.arms],
        "srm": None if split_check is None else {"chi2": split_check.chi2, "p_value": split_check.p_value,
                                                 "broken": split_check.broken},
        "comparisons": comparisons,
    }


async def read_all() -> list[dict[str, Any]]:
    return [await read(e) for e in registry.EXPERIMENTS if e.kind == registry.TEST]


def find(key: str) -> Optional[registry.Experiment]:
    e = registry.get(key)
    return e if e is not None and e.kind == registry.TEST else None
