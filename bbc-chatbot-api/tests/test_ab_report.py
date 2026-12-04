"""The A/B report: the split first, a verdict only at the planned size, unplanned tests without one (3 Dec 2026)."""

import logging
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags  # noqa: E402
from app.ab import registry, report, stats  # noqa: E402


def _flags(**values):
    return patch("app.flags.flag", side_effect=lambda name, default: values.get(name, default))


def _rows(**arms):
    """arm=(units, mature, converted)."""
    return [{"arm": a, "units": u, "mature": m, "converted": c, "first_at": None, "last_at": None}
            for a, (u, m, c) in arms.items()]


@pytest.fixture(autouse=True)
def _clean():
    flags._reset_for_tests()
    for k in report.AB_REPORT_HEALTH:
        report.AB_REPORT_HEALTH[k] = 0
    yield
    flags._reset_for_tests()


SAVED: dict = {}


async def _read(key, rows=None, error=None, saved=None, **flag_values):
    """report.read with the counts given; `saved`: a verdict already saved for this split (None: none yet). The
    verdicts it saves land in SAVED."""
    e = registry.get(key)
    counts = AsyncMock(return_value=rows or [], side_effect=error)
    SAVED.clear()
    store = {} if saved is None else {(key, "*"): saved}

    async def decision(exp, split):
        return store.get((exp.key, "*"))

    async def save(exp, split, rep, **kw):
        SAVED[(exp.key, split)] = rep
        store.setdefault((exp.key, "*"), {"report": rep, "decided_at": "2026-12-03T12:00:00Z"})

    with _flags(**flag_values), patch.object(report, "_counts", new=counts), \
         patch.object(report, "_decision", new=decision), \
         patch.object(report, "_save_decision", new=save):
        out = await report.read(e)
    return out, counts


@pytest.mark.asyncio
async def test_a_test_that_does_not_run_is_not_read():
    out, counts = await _read("ads_recovery", ADS_RECOVERY_PERCENT=0)
    assert out["state"] == report.NOT_RUNNING
    counts.assert_not_awaited()


async def _read_applied(key, values):
    """report.read with the switches set as the flags table would hold them (the real parser, so an unreadable value
    stays unreadable)."""
    flags._apply(values)
    counts = AsyncMock(return_value=[])
    with patch.object(report, "_counts", new=counts):
        out = await report.read(registry.get(key))
    return out, counts


@pytest.mark.asyncio
async def test_a_switch_that_does_not_read_is_a_failed_read_never_not_running(caplog):
    out, counts = await _read_applied("ads_recovery", {"ADS_RECOVERY_PERCENT": "half"})
    assert out["state"] == report.READ_FAILED and out["shares"] is None
    counts.assert_not_awaited()
    assert report.AB_REPORT_HEALTH["config_unreadable"] == 1 and "does not read" in caplog.text


@pytest.mark.asyncio
async def test_a_period_that_does_not_read_is_a_failed_read_while_the_test_runs():
    # The beat runs (50/50) but the layer's other switch does not read: which period holds now is not known.
    out, counts = await _read_applied("kayak_card_beat", {"KAYAK_CARD_BEAT": True, "KAYAK_TRIP_ASK_PERCENT": "half"})
    assert out["state"] == report.READ_FAILED and out["split"] is None
    counts.assert_not_awaited()
    assert report.AB_REPORT_HEALTH["config_unreadable"] == 1


@pytest.mark.asyncio
async def test_a_stopped_test_is_not_running_even_when_its_period_does_not_read():
    out, counts = await _read_applied("kayak_card_beat", {"KAYAK_CARD_BEAT": False, "KAYAK_TRIP_ASK_PERCENT": "half"})
    assert out["state"] == report.NOT_RUNNING
    counts.assert_not_awaited()
    assert report.AB_REPORT_HEALTH["config_unreadable"] == 0


@pytest.mark.asyncio
async def test_before_the_planned_size_it_is_collecting_whatever_the_gap():
    out, counts = await _read("ads_recovery", _rows(off=(60, 50, 5), on=(62, 50, 20)), ADS_RECOVERY_PERCENT=50)
    assert counts.await_args.args[1] == "50/50"
    assert out["state"] == stats.COLLECTING
    (c,) = out["comparisons"]
    assert c["p_value"] < 0.01 and c["needed_per_arm"] == 247 and c["progress"] < 1
    assert [a["rate"] for a in out["arms_counts"]] == [0.1, 0.4]


@pytest.mark.asyncio
async def test_at_the_planned_size_it_decides():
    out, _ = await _read("ads_recovery", _rows(off=(300, 250, 37), on=(300, 250, 70)), ADS_RECOVERY_PERCENT=50)
    assert out["state"] == stats.BETTER
    assert out["comparisons"][0]["ci_low"] > 0


@pytest.mark.asyncio
async def test_no_difference_at_the_planned_size():
    out, _ = await _read("ads_recovery", _rows(off=(300, 250, 37), on=(300, 250, 40)), ADS_RECOVERY_PERCENT=50)
    assert out["state"] == stats.NO_DIFFERENCE


@pytest.mark.asyncio
async def test_a_broken_split_is_read_before_the_rates():
    out, _ = await _read("ads_recovery", _rows(off=(500, 300, 37), on=(300, 300, 70)), ADS_RECOVERY_PERCENT=50)
    assert out["srm"]["broken"] is True
    assert out["state"] == stats.SPLIT_BROKEN


@pytest.mark.asyncio
async def test_an_uneven_split_is_checked_against_its_own_shares():
    # 70/30 promised and given: no alarm.
    out, counts = await _read("ads_recovery", _rows(off=(700, 600, 80), on=(300, 260, 40)), ADS_RECOVERY_PERCENT=30)
    assert counts.await_args.args[1] == "70/30"
    assert out["srm"]["broken"] is False


@pytest.mark.asyncio
async def test_a_test_with_no_measured_base_shows_counts_and_no_verdict():
    out, _ = await _read("agent_first", _rows(alex=(400, 300, 30), agent=(400, 300, 60)), AGENT_FIRST_TEST_PERCENT=50)
    assert out["state"] == report.UNPLANNED
    assert out["comparisons"][0]["state"] == report.UNPLANNED
    assert out["comparisons"][0]["p_value"] is not None


@pytest.mark.asyncio
async def test_three_arms_split_the_level_between_two_comparisons():
    out, _ = await _read("form_left", _rows(off=(340, 300, 30), a=(330, 300, 40), b=(330, 300, 45)),
                         FORM_LEFT_TEST=True)
    assert [c["arm"] for c in out["comparisons"]] == ["a", "b"]
    assert all(c["alpha"] == pytest.approx(0.025) for c in out["comparisons"])


@pytest.mark.asyncio
async def test_an_arm_with_no_rows_reads_zero():
    out, _ = await _read("ads_recovery", _rows(off=(10, 0, 0)), ADS_RECOVERY_PERCENT=50)
    on = out["arms_counts"][1]
    assert (on["arm"], on["units"], on["rate"]) == ("on", 0, None)


@pytest.mark.asyncio
async def test_a_missing_migration_says_so_and_is_counted(caplog):
    class Missing(Exception):
        code = "PGRST202"

    with caplog.at_level(logging.WARNING):
        out, _ = await _read("ads_recovery", error=Missing("Could not find the function public.ab_report"),
                             ADS_RECOVERY_PERCENT=50)
    assert out["state"] == report.TABLE_MISSING
    assert report.AB_REPORT_HEALTH["table_missing"] == 1
    assert "migration 059" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_read_is_the_tests_state_never_an_error_page(caplog):
    with caplog.at_level(logging.WARNING):
        out, _ = await _read("ads_recovery", error=RuntimeError("timeout"), ADS_RECOVERY_PERCENT=50)
    assert out["state"] == report.READ_FAILED
    assert report.AB_REPORT_HEALTH["read_errors"] == 1
    assert "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_the_report_reads_the_right_metric_and_window():
    from app.db import supabase as sb

    calls = []

    class _Rpc:
        def __init__(self, name, params):
            calls.append((name, params))

        def execute(self):
            return type("R", (), {"data": []})()

    client = type("C", (), {"rpc": lambda self, name, params: _Rpc(name, params)})()
    with _flags(AFTER_CONTACT_NEXT_DETAIL_PERCENT=50), patch.object(sb, "get_client", return_value=client), \
         patch.object(sb, "_run_sync", new=AsyncMock(side_effect=lambda fn, *a, **k: fn())), \
         patch.object(report, "_decision", new=AsyncMock(return_value=None)):
        await report.read(registry.get("after_contact_next_detail"))
    needed = registry.get("after_contact_next_detail").needed_per_arm()
    assert needed
    assert calls == [("ab_report", {"p_experiment": "after_contact_next_detail", "p_split": "50/50",
                                    "p_unit": "conversation", "p_metric": "detail_before_agent", "p_days": 1,
                                    "p_limit": needed})]


def test_the_endpoint_lists_the_tests_and_never_a_rollout():
    from app.api.experiments import router
    from app.security.auth import get_current_user

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: {"id": "u1", "role": "owner"}
    with _flags(), patch.object(report, "_counts", new=AsyncMock(return_value=[])), \
         patch.object(report, "_decision", new=AsyncMock(return_value=None)):
        body = TestClient(app).get("/api/experiments").json()
        one = TestClient(app).get("/api/experiments/ads_recovery").json()
        rollout = TestClient(app).get("/api/experiments/pipeline_graph").json()
    keys = [t["key"] for t in body["data"]]
    assert body["success"] and "ads_recovery" in keys and "pipeline_graph" not in keys
    assert one["success"] and one["data"]["key"] == "ads_recovery"
    assert rollout["success"] is False
    # Every admin answer carries count (bbc-chatbot-api/CLAUDE.md): the list's length, 1 for one test, 0 for none.
    assert body["count"] == len(body["data"]) and one["count"] == 1 and rollout["count"] == 0


def test_the_endpoint_refuses_a_role_outside_management_with_a_count_of_zero():
    from app.api.experiments import router
    from app.security.auth import get_current_user

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: {"id": "u2", "role": "agent"}
    with patch("app.api.experiments.enforce_or_log", return_value=False):
        many = TestClient(app).get("/api/experiments").json()
        one = TestClient(app).get("/api/experiments/ads_recovery").json()
    assert many == {"success": False, "data": [], "count": 0, "error": "Forbidden"}
    assert one == {"success": False, "data": None, "count": 0, "error": "Forbidden"}


@pytest.mark.asyncio
async def test_the_verdict_is_read_on_the_analysed_units_only():
    """The fixed horizon: ab_report caps each arm at the planned units; the rates and the verdict use those, never the
    mature units that came after (CodeRabbit #314: a verdict must not move on later reads)."""
    rows = [{"arm": "off", "units": 600, "mature": 500, "analysed": 247, "converted": 36, "first_at": None,
             "last_at": None},
            {"arm": "on", "units": 600, "mature": 500, "analysed": 247, "converted": 38, "first_at": None,
             "last_at": None}]
    out, _ = await _read("ads_recovery", rows, ADS_RECOVERY_PERCENT=50)
    assert [a["rate"] for a in out["arms_counts"]] == [36 / 247, 38 / 247]
    (c,) = out["comparisons"]
    assert out["state"] == stats.NO_DIFFERENCE and c["progress"] == 1.0
    # A split with uneven shares is not "broken" because the capped counts are equal.
    out, _ = await _read("ads_recovery", [dict(rows[0], units=700), dict(rows[1], units=300)], ADS_RECOVERY_PERCENT=30)
    assert out["srm"]["broken"] is False and out["state"] != stats.SPLIT_BROKEN


@pytest.mark.asyncio
async def test_an_unplanned_three_arm_row_shows_bounds_at_its_own_alpha():
    out, _ = await _read("form_left", _rows(off=(340, 300, 30), a=(330, 300, 40), b=(330, 300, 45)),
                         FORM_LEFT_TEST=True)
    c = out["comparisons"][0]
    plain = stats.two_proportions(30, 300, 40, 300)
    assert c["alpha"] == pytest.approx(0.025)
    assert c["ci_low"] < plain.ci_low and c["ci_high"] > plain.ci_high  # 97.5% is wider than 95%


@pytest.mark.asyncio
async def test_a_verdict_reached_is_saved_once():
    out, _ = await _read("ads_recovery", _rows(off=(300, 250, 37), on=(300, 250, 70)), ADS_RECOVERY_PERCENT=50)
    assert out["state"] == stats.BETTER
    (saved,) = SAVED.values()
    assert saved["state"] == stats.BETTER and saved["comparisons"][0]["arm"] == "on"
    assert report.AB_REPORT_HEALTH["decisions_saved"] == 1


@pytest.mark.asyncio
async def test_nothing_is_saved_while_collecting_or_with_a_broken_split():
    await _read("ads_recovery", _rows(off=(60, 50, 5), on=(62, 50, 20)), ADS_RECOVERY_PERCENT=50)
    await _read("ads_recovery", _rows(off=(500, 300, 37), on=(300, 300, 70)), ADS_RECOVERY_PERCENT=50)
    assert SAVED == {} and report.AB_REPORT_HEALTH["decisions_saved"] == 0


@pytest.mark.asyncio
async def test_a_saved_verdict_holds_when_a_late_older_exposure_changes_the_counts():
    """CodeRabbit #314: an older exposure written late (a retried write) can rank inside the cap; the verdict already
    reached is the one shown."""
    first, _ = await _read("ads_recovery", _rows(off=(300, 250, 37), on=(300, 250, 70)), ADS_RECOVERY_PERCENT=50)
    held = {"report": SAVED[("ads_recovery", "50/50")], "decided_at": "2026-12-03T10:00:00Z"}
    # The same analysed size, but a late row swapped one converter out of the treatment: today's counts alone would
    # read no difference.
    later, _ = await _read("ads_recovery", _rows(off=(302, 252, 37), on=(302, 252, 40)), saved=held,
                           ADS_RECOVERY_PERCENT=50)
    assert later["state"] == stats.BETTER and later["decided_at"] == "2026-12-03T10:00:00Z"
    assert later["comparisons"] == first["comparisons"]
    assert [a["units"] for a in later["arms_counts"]] == [302, 302]  # today's exposures still shown
    assert [a["converted"] for a in later["arms_counts"]] == [37, 70]
    assert SAVED == {}  # nothing saved a second time


@pytest.mark.asyncio
async def test_a_split_broken_after_the_verdict_still_shows():
    _, _ = await _read("ads_recovery", _rows(off=(300, 250, 37), on=(300, 250, 70)), ADS_RECOVERY_PERCENT=50)
    held = {"report": SAVED[("ads_recovery", "50/50")], "decided_at": "2026-12-03T10:00:00Z"}
    out, _ = await _read("ads_recovery", _rows(off=(700, 250, 37), on=(300, 250, 70)), saved=held,
                         ADS_RECOVERY_PERCENT=50)
    assert out["state"] == stats.SPLIT_BROKEN


async def _read_with(decision, save, rows):
    e = registry.get("ads_recovery")
    with _flags(ADS_RECOVERY_PERCENT=50), patch.object(report, "_counts", new=AsyncMock(return_value=rows)), \
         patch.object(report, "_decision", new=decision), patch.object(report, "_save_decision", new=save):
        return await report.read(e)


DECIDED = _rows(off=(300, 250, 37), on=(300, 250, 70))


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["read", "save"])
async def test_no_verdict_is_shown_when_the_saved_one_cannot_be_read_or_saved(caplog, failing):
    """CodeRabbit #314: a verdict shown must never change later, so without its saved copy none is shown."""
    decision = AsyncMock(side_effect=RuntimeError("timeout")) if failing == "read" else AsyncMock(return_value=None)
    save = AsyncMock(side_effect=RuntimeError("timeout")) if failing == "save" else AsyncMock()
    with caplog.at_level(logging.WARNING):
        out = await _read_with(decision, save, DECIDED)
    assert out["state"] == report.READ_FAILED and out["comparisons"] == []
    assert report.AB_REPORT_HEALTH["decision_errors"] == 1 and "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_decision_read_while_collecting_still_shows_the_progress():
    out = await _read_with(AsyncMock(side_effect=RuntimeError("timeout")), AsyncMock(),
                           _rows(off=(60, 50, 5), on=(62, 50, 20)))
    assert out["state"] == stats.COLLECTING and out["comparisons"]


@pytest.mark.asyncio
async def test_two_first_reads_racing_both_show_the_verdict_that_won():
    """The losing insert is ignored by the database; its read shows the saved verdict, not its own."""
    winner = {"state": stats.NO_DIFFERENCE, "arms_counts": [], "comparisons": [{"arm": "on", "state": "no_difference"}]}
    reads = iter([None, {"report": winner, "decided_at": "2026-12-03T12:00:00Z"}])
    out = await _read_with(AsyncMock(side_effect=lambda *a: next(reads)), AsyncMock(), DECIDED)
    assert out["state"] == stats.NO_DIFFERENCE and out["decided_at"] == "2026-12-03T12:00:00Z"
    assert out["comparisons"] == winner["comparisons"]


@pytest.mark.asyncio
async def test_a_planned_three_arm_test_shows_no_verdict_until_both_comparisons_are_decided():
    """CodeRabbit #314: one comparison at its horizon while the other still collects is not saved yet, so it is not
    shown as a verdict either (a late exposure could still move it)."""
    plan = dict(base_rate=0.12, min_effect=0.10)
    e = registry.get("form_left")
    planned = registry.Experiment(**{**{f: getattr(e, f) for f in e.__dataclass_fields__}, **plan})
    needed = planned.needed_per_arm()
    rows = _rows(off=(400, needed, 20), a=(400, needed, 80), b=(400, needed // 3, 10))
    with _flags(FORM_LEFT_TEST=True), patch.object(report, "_counts", new=AsyncMock(return_value=rows)), \
         patch.object(report, "_decision", new=AsyncMock(return_value=None)), \
         patch.object(report, "_save_decision", new=AsyncMock()) as save:
        out = await report.read(planned)
    assert out["state"] == stats.COLLECTING
    assert [c["state"] for c in out["comparisons"]] == [stats.COLLECTING, stats.COLLECTING]
    assert out["comparisons"][0]["p_value"] < 0.001  # the gap is still shown, only not called
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_broken_split_with_no_saved_verdict_calls_no_comparison():
    """CodeRabbit #314: the state stays split_broken, and its comparisons are not shown as better/worse (unsaved, a
    late exposure could move them)."""
    out, _ = await _read("ads_recovery", _rows(off=(700, 250, 37), on=(300, 250, 70)), ADS_RECOVERY_PERCENT=50)
    assert out["state"] == stats.SPLIT_BROKEN
    assert [c["state"] for c in out["comparisons"]] == [stats.COLLECTING]
    assert SAVED == {}
    # A second read after a late older exposure moved the treatment's counts: still nothing called, nothing saved.
    later, _ = await _read("ads_recovery", _rows(off=(702, 252, 37), on=(301, 252, 41)), ADS_RECOVERY_PERCENT=50)
    assert later["state"] == stats.SPLIT_BROKEN
    assert [c["state"] for c in later["comparisons"]] == [stats.COLLECTING]
    assert SAVED == {}


@pytest.mark.asyncio
async def test_a_verdict_is_saved_for_the_current_stint_of_its_split():
    """A split that comes back ("50/50", then "50/50+layered", then "50/50") is a new stint: ab_report reads only its
    exposures (period_from) and the verdict is saved under that stint, not the earlier one's."""
    rows = [dict(r, period_from="2026-12-10T08:00:00+00:00")
            for r in _rows(off=(300, 250, 37), on=(300, 250, 70))]
    store: dict = {}
    looked: list = []

    async def decision(exp, key):
        looked.append(key)
        return store.get((exp.key, key))

    async def save(exp, key, rep, **kw):
        store[(exp.key, key)] = {"report": rep, "decided_at": "2026-12-20T09:00:00+00:00"}

    with _flags(ADS_RECOVERY_PERCENT=50), patch.object(report, "_counts", new=AsyncMock(return_value=rows)), \
         patch.object(report, "_decision", new=decision), patch.object(report, "_save_decision", new=save):
        out = await report.read(registry.get("ads_recovery"))
    assert out["period_from"] == "2026-12-10T08:00:00+00:00"
    # Written under the stint's key, and the verdict shown is the one read back from there.
    assert list(store) == [("ads_recovery", "50/50@2026-12-10T08:00:00+00:00")]
    assert set(looked) == {"50/50@2026-12-10T08:00:00+00:00"}
    assert out["state"] == stats.BETTER and out["decided_at"] == "2026-12-20T09:00:00+00:00"


@pytest.mark.asyncio
async def test_a_split_with_one_stint_keeps_its_plain_key():
    keys = []

    async def decision(exp, split):
        keys.append(split)
        return None

    with _flags(ADS_RECOVERY_PERCENT=50), \
         patch.object(report, "_counts", new=AsyncMock(return_value=_rows(off=(300, 250, 37), on=(300, 250, 70)))), \
         patch.object(report, "_decision", new=decision), patch.object(report, "_save_decision", new=AsyncMock()):
        out = await report.read(registry.get("ads_recovery"))
    assert out["period_from"] is None and set(keys) == {"50/50"}


def _rpc_capture():
    from unittest.mock import MagicMock

    calls: list[tuple[str, dict]] = []

    def rpc(name, params):
        calls.append((name, params))
        call = MagicMock()
        call.execute.return_value = MagicMock(data=[])
        return call

    client = MagicMock()
    client.rpc.side_effect = rpc
    run = patch("app.db.supabase._run_sync", new=AsyncMock(side_effect=lambda fn, *a, **k: fn()))
    return client, calls, run


@pytest.mark.asyncio
async def test_the_kayak_tests_leave_out_the_units_of_each_other():
    """CodeRabbit #314: a period mark can be lost (an API process stopped before it could write it), and a report can
    be read while one waits to be written. A unit in both Kayak tests is one the layer moved to the other test's words:
    ab_report leaves it out whatever the marks say."""
    client, calls, run = _rpc_capture()
    with patch("app.db.supabase.get_client", return_value=client), run:
        await report._counts(registry.get("kayak_card_beat"), "50/50")
        await report._counts(registry.get("kayak_trip_ask"), "50/50")
        await report._counts(registry.get("ads_recovery"), "50/50")
    assert calls[0][1]["p_exclude"] == ["kayak_trip_ask"]
    assert calls[1][1]["p_exclude"] == ["kayak_card_beat"]
    # A test with no partner sends no p_exclude: it reads with an ab_report from before the parameter too.
    assert "p_exclude" not in calls[2][1]


def test_tests_kept_apart_name_each_other():
    for e in registry.EXPERIMENTS:
        for other in e.exclusive_with:
            assert registry.get(other) is not None, (e.key, other)
            assert e.key in registry.get(other).exclusive_with, (e.key, other)


@pytest.mark.asyncio
async def test_a_stint_with_no_exposure_yet_shows_no_earlier_verdict():
    """CodeRabbit #314: a planned test that reached a verdict, then turned off and on again. The new stint has no unit
    yet, so ab_report returns no row and no period_from; the plain split key would pick up the first stint's verdict.
    With no row there is no verdict to show."""
    first, _ = await _read("ads_recovery", _rows(off=(300, 250, 37), on=(300, 250, 70)), ADS_RECOVERY_PERCENT=50)
    held = {"report": SAVED[("ads_recovery", "50/50")], "decided_at": "2026-12-03T10:00:00Z"}
    assert first["state"] == stats.BETTER
    again, _ = await _read("ads_recovery", [], saved=held, ADS_RECOVERY_PERCENT=50)
    assert again["state"] == stats.COLLECTING
    assert again["decided_at"] is None
    assert all(c["state"] == stats.COLLECTING for c in again["comparisons"])
    assert SAVED == {}


@pytest.mark.asyncio
async def test_the_stints_verdict_is_looked_up_by_split_and_stint_start_in_the_database():
    """The rules (first verdict after the stint began, never one whose stint ended after its counts were read, a late
    mark included; never another split's) live in ab_decision and are checked in ci/test_ab_periods.sql."""
    from unittest.mock import MagicMock

    found = {"split": "50/50@2026-12-10T08:00:00+00:00", "report": {"state": "better"},
             "decided_at": "2026-12-20T09:00:00+00:00"}
    calls = []

    def rpc(name, params):
        calls.append((name, params))
        call = MagicMock()
        call.execute.return_value = MagicMock(data=[found] if params["p_since"] else [])
        return call

    client = MagicMock()
    client.rpc.side_effect = rpc
    with patch("app.db.supabase.get_client", return_value=client), \
         patch("app.db.supabase._run_sync", new=AsyncMock(side_effect=lambda fn, *a, **k: fn())):
        assert await report._decision(registry.get("ads_recovery"), "50/50@2026-12-11T07:30:00+00:00") is found
        assert await report._decision(registry.get("ads_recovery"), "50/50") is None
    assert calls == [
        ("ab_decision", {"p_experiment": "ads_recovery", "p_split": "50/50",
                         "p_since": "2026-12-11T07:30:00+00:00"}),
        ("ab_decision", {"p_experiment": "ads_recovery", "p_split": "50/50", "p_since": None}),
    ]


@pytest.mark.asyncio
async def test_a_verdict_is_saved_through_the_one_saver_at_a_time_and_the_stints_verdict_comes_back():
    """CodeRabbit #314: two reads racing across a late write must not save two verdicts. The save goes through
    ab_save_decision (a lock per experiment and split, in the database), which returns the stint's verdict: the one just
    saved, or the one another read saved first (ci/test_ab_periods.sql checks the function itself)."""
    from unittest.mock import MagicMock

    winner = {"split": "50/50@2026-12-10T08:00:00+00:00", "report": {"state": "better"},
              "decided_at": "2026-12-20T09:00:00+00:00"}
    calls = []

    def rpc(name, params):
        calls.append((name, params))
        call = MagicMock()
        call.execute.return_value = MagicMock(data=[winner])
        return call

    client = MagicMock()
    client.rpc.side_effect = rpc
    with patch("app.db.supabase.get_client", return_value=client), \
         patch("app.db.supabase._run_sync", new=AsyncMock(side_effect=lambda fn, *a, **k: fn())):
        got = await report._save_decision(registry.get("ads_recovery"), "50/50@2026-12-11T07:30:00+00:00",
                                          {"state": "no_difference"})
    assert got is winner
    assert calls == [("ab_save_decision", {
        "p_experiment": "ads_recovery", "p_split": "50/50", "p_key": "50/50@2026-12-11T07:30:00+00:00",
        "p_since": "2026-12-11T07:30:00+00:00", "p_report": {"state": "no_difference"}, "p_read_at": None})]


@pytest.mark.asyncio
async def test_the_verdict_shown_after_a_save_is_the_one_the_saver_returned():
    rows = _rows(off=(300, 250, 37), on=(300, 250, 70))
    won = [{"arm": "on", "state": stats.NO_DIFFERENCE, "diff": 0.01}]
    counts = [{"arm": "off", "analysed": 247, "converted": 30, "rate": 30 / 247},
              {"arm": "on", "analysed": 247, "converted": 33, "rate": 33 / 247}]
    other = {"report": {"state": stats.NO_DIFFERENCE, "arms_counts": counts, "comparisons": won},
             "decided_at": "2026-12-20T09:00:00+00:00"}
    with _flags(ADS_RECOVERY_PERCENT=50), patch.object(report, "_counts", new=AsyncMock(return_value=rows)), \
         patch.object(report, "_decision", new=AsyncMock(return_value=None)), \
         patch.object(report, "_save_decision", new=AsyncMock(return_value=other)):
        out = await report.read(registry.get("ads_recovery"))
    # Today's counts say "better", but another read saved first: its verdict is the one shown, whole.
    assert out["state"] == stats.NO_DIFFERENCE and out["decided_at"] == "2026-12-20T09:00:00+00:00"
    assert out["comparisons"] == won
    assert [(a["analysed"], a["converted"]) for a in out["arms_counts"]] == [(247, 30), (247, 33)]
    assert [a["units"] for a in out["arms_counts"]] == [300, 300]   # today's exposures still shown


def _saver(result=None, error=None):
    from unittest.mock import MagicMock

    calls = []

    def rpc(name, params):
        calls.append((name, params))
        call = MagicMock()
        if error is not None:
            call.execute.side_effect = error
        else:
            call.execute.return_value = MagicMock(data=result)
        return call

    client = MagicMock()
    client.rpc.side_effect = rpc
    run = AsyncMock(side_effect=lambda fn, *a, **k: fn())
    return client, calls, run


@pytest.mark.asyncio
async def test_the_verdict_insert_is_never_retried_and_carries_the_moment_the_counts_were_read():
    client, calls, run = _saver([{"split": "50/50", "report": {}, "decided_at": "2026-12-20T09:00:00+00:00"}])
    with patch("app.db.supabase.get_client", return_value=client), patch("app.db.supabase._run_sync", new=run):
        await report._save_decision(registry.get("ads_recovery"), "50/50", {}, read_at="2026-12-20T08:59:59+00:00")
    assert run.await_args.kwargs["idempotent"] is False
    assert calls[0][1]["p_read_at"] == "2026-12-20T08:59:59+00:00"


@pytest.mark.asyncio
async def test_a_stint_that_ended_while_its_counts_were_read_saves_nothing_and_shows_no_verdict():
    """CodeRabbit #314: the counts were read under "50/50", then the test went off before the save. ab_save_decision
    returns no row; the verdict reached on those counts is not shown, and nothing is called a failure."""
    client, calls, run = _saver([])
    rows = _rows(off=(300, 250, 37), on=(300, 250, 70))
    with _flags(ADS_RECOVERY_PERCENT=50), patch.object(report, "_counts", new=AsyncMock(return_value=rows)), \
         patch.object(report, "_decision", new=AsyncMock(return_value=None)), \
         patch("app.db.supabase.get_client", return_value=client), patch("app.db.supabase._run_sync", new=run):
        out = await report.read(registry.get("ads_recovery"))
    assert out["state"] == stats.COLLECTING and out["decided_at"] is None
    assert report.AB_REPORT_HEALTH["decisions_stale"] == 1 and report.AB_REPORT_HEALTH["decision_errors"] == 0
    assert calls[0][1]["p_read_at"]   # the moment the counts were read went with the save


@pytest.mark.asyncio
async def test_a_missing_saver_is_the_migration_not_applied_yet_never_a_failed_read():
    class Missing(Exception):
        code = "PGRST202"

    client, _, run = _saver(error=Missing("Could not find the function public.ab_save_decision"))
    rows = _rows(off=(300, 250, 37), on=(300, 250, 70))
    with _flags(ADS_RECOVERY_PERCENT=50), patch.object(report, "_counts", new=AsyncMock(return_value=rows)), \
         patch.object(report, "_decision", new=AsyncMock(return_value=None)), \
         patch("app.db.supabase.get_client", return_value=client), patch("app.db.supabase._run_sync", new=run):
        out = await report.read(registry.get("ads_recovery"))
    assert out["state"] == stats.COLLECTING and out["state"] != report.READ_FAILED
    assert report.AB_REPORT_HEALTH["decision_saver_missing"] == 1
