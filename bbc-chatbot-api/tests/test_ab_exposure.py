"""Exposures: who met which arm, recorded for every arm alike where the arms part (3 Dec 2026). Ids are invented."""

import asyncio
import logging
import queue
import os
import sys
from collections import deque
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags  # noqa: E402
from app.ab import exposure, registry  # noqa: E402
from app.services import proactive  # noqa: E402
# Imported before any test patches app.flags.flag: a module that binds `flag` at import would otherwise keep the patch.
from app.services import agent_first_test, contact_field_test, yes_step_test  # noqa: E402,F401
from app.pipeline import card_buttons  # noqa: E402,F401


def _flags(**values):
    return patch("app.flags.flag", side_effect=lambda name, default: values.get(name, default))


@pytest.fixture(autouse=True)
def _clean():
    # The exposure points below run real card and offer code, which counts in its own /health dicts; other test
    # files read those counts as starting from zero, so they are put back as they were.
    counters = [card_buttons.CARD_BUTTONS_HEALTH, contact_field_test.CONTACT_FIELD_HEALTH,
                yes_step_test.YES_STEP_HEALTH, agent_first_test.AGENT_FIRST_HEALTH, proactive.PROACTIVE_HEALTH]
    saved = [(c, dict(c)) for c in counters]
    flags._reset_for_tests()
    exposure._reset_for_tests()
    yield
    exposure._reset_for_tests()
    flags._reset_for_tests()
    for c, before in saved:
        c.clear()
        c.update(before)


def _kayak_trip():
    """A trip still ahead whatever day the suite runs on (CI also runs it 120 days ahead)."""
    from app.models.trip_context import TripContext

    depart = date.today() + timedelta(days=60)
    return TripContext(source="kayak", origin_code="JFK", destination_code="CDG", depart_date=depart.isoformat(),
                       return_date=(depart + timedelta(days=10)).isoformat())


def _queued() -> list[dict]:
    return exposure._drain(10_000)


# ── the recorder ──────────────────────────────────────────────────────────

def test_a_unit_is_recorded_once_with_the_split_it_met():
    with _flags(ADS_RECOVERY_PERCENT=50):
        assert exposure.record("ads_recovery", "v1", "on", site="bbc", context="quote") is True
        assert exposure.record("ads_recovery", "v1", "on") is False
    rows = _queued()
    assert len(rows) == 1
    assert {k: rows[0][k] for k in ("experiment", "unit_id", "arm", "split", "site", "context")} == {
        "experiment": "ads_recovery", "unit_id": "v1", "arm": "on", "split": "50/50", "site": "bbc",
        "context": "quote"}
    assert exposure.AB_EXPOSURE_HEALTH["recorded"] == 1 and exposure.AB_EXPOSURE_HEALTH["repeat"] == 1


def test_nothing_is_recorded_while_a_test_does_not_run():
    with _flags(ADS_RECOVERY_PERCENT=0):
        assert exposure.record("ads_recovery", "v1", "off") is False
    with _flags(ADS_RECOVERY_PERCENT=100):
        assert exposure.record("ads_recovery", "v2", "on") is False
    assert _queued() == []
    assert exposure.AB_EXPOSURE_HEALTH["not_running"] == 2


def test_an_unknown_experiment_or_arm_is_a_logged_bug(caplog):
    with _flags(ADS_RECOVERY_PERCENT=50), caplog.at_level(logging.ERROR):
        assert exposure.record("nope", "v1", "on") is False
        assert exposure.record("ads_recovery", "v1", "maybe") is False
    assert exposure.AB_EXPOSURE_HEALTH["unknown"] == 2
    assert "nope:on" in caplog.text and "ads_recovery:maybe" in caplog.text
    assert _queued() == []


def test_rollouts_and_holdouts_are_not_exposures():
    with _flags(PIPELINE_GRAPH_PERCENT=50, CONTROL_GROUP_PERCENT=10):
        assert exposure.record("pipeline_graph", "c1", "graph") is False
        assert exposure.record("learning_control", "c1", "holdout") is False
    assert _queued() == []


def test_no_unit_no_record():
    with _flags(ADS_RECOVERY_PERCENT=50):
        assert exposure.record("ads_recovery", None, "on") is False
        assert exposure.record("ads_recovery", "v1", None) is False


def test_a_full_queue_drops_and_counts(monkeypatch):
    import queue

    monkeypatch.setattr(exposure, "_q", queue.Queue(maxsize=1))
    with _flags(ADS_RECOVERY_PERCENT=50):
        exposure.record("ads_recovery", "v1", "on")
        assert exposure.record("ads_recovery", "v2", "off") is False
    assert exposure.AB_EXPOSURE_HEALTH["dropped"] == 1


# ── the writer ────────────────────────────────────────────────────────────

def _client(execute):
    table = MagicMock()
    table.upsert.return_value.execute.side_effect = execute
    client = MagicMock()
    client.table.return_value = table
    return client, table


def _sync_run():
    return patch("app.db.supabase._run_sync", new=AsyncMock(side_effect=lambda fn, *a, **k: fn()))


@pytest.mark.asyncio
async def test_the_flush_writes_first_exposure_wins():
    with _flags(ADS_RECOVERY_PERCENT=50):
        exposure.record("ads_recovery", "v1", "on")
        exposure.record("ads_recovery", "v2", "off")
    client, table = _client(lambda: MagicMock(data=[]))
    with patch("app.db.supabase.get_client", return_value=client), _sync_run():
        assert await exposure.flush_once() == 2
    client.table.assert_called_with("experiment_exposures")
    rows = table.upsert.call_args.args[0]
    assert {r["unit_id"] for r in rows} == {"v1", "v2"}
    assert table.upsert.call_args.kwargs == {"on_conflict": "experiment,unit_id", "ignore_duplicates": True}
    assert exposure.AB_EXPOSURE_HEALTH["written"] == 2


@pytest.mark.asyncio
async def test_two_rows_of_one_unit_in_a_batch_keep_the_first():
    # A unit evicted from the seen-cache and met again before its first row is flushed queues a second row: the batch
    # keeps the first one's time and arm, as the table does.
    first = {"experiment": "ads_recovery", "unit_id": "v1", "arm": "on", "split": "50/50",
             "exposed_at": "2026-12-04T10:00:00+00:00"}
    later = {**first, "arm": "off", "exposed_at": "2026-12-04T10:05:00+00:00"}
    other = {**first, "unit_id": "v2"}
    client, table = _client(lambda: MagicMock(data=[]))
    with patch("app.db.supabase.get_client", return_value=client), _sync_run():
        await exposure._write([first, later, other])
    rows = table.upsert.call_args.args[0]
    assert rows == [first, other]
    assert exposure.AB_EXPOSURE_HEALTH["written"] == 2


@pytest.mark.asyncio
async def test_a_failed_write_goes_back_in_the_queue_and_is_counted(caplog):
    with _flags(ADS_RECOVERY_PERCENT=50):
        exposure.record("ads_recovery", "v1", "on")

    def boom():
        raise RuntimeError("connection reset")

    client, _ = _client(boom)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run(), pytest.raises(RuntimeError):
        await exposure.flush_once()
    assert exposure.AB_EXPOSURE_HEALTH["write_errors"] == 1
    assert exposure.health()["queued"] == 1
    assert "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_a_missing_table_drops_counts_and_says_so_once(caplog):
    class Missing(Exception):
        code = "42P01"

    with _flags(ADS_RECOVERY_PERCENT=50):
        exposure.record("ads_recovery", "v1", "on")
        exposure.record("ads_recovery", "v2", "on")

    def missing():
        raise Missing('relation "experiment_exposures" does not exist')

    client, _ = _client(missing)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run(), caplog.at_level(logging.WARNING):
        await exposure.flush_once()
    assert exposure.AB_EXPOSURE_HEALTH["table_missing"] is True
    assert exposure.AB_EXPOSURE_HEALTH["dropped"] == 2
    assert caplog.text.count("migration 059") == 1


def test_health_shows_the_counters():
    from app.api import health

    assert set(health._ab_exposure_health()) >= {"recorded", "written", "write_errors", "dropped", "queued",
                                                 "table_missing"}


# ── where the arms part: both arms recorded alike ──────────────────────────

def _ads(visitor_id):
    return proactive._ads_recovery_offer(visitor_id, "quote", None, "bbc", None, "form")


def test_the_bing_test_records_the_off_arm_as_it_records_the_on_arm():
    """The off arm shows nothing; it is exposed all the same, or the test compares those shown a row with nobody."""
    with _flags(ADS_RECOVERY_PERCENT=50, PROACTIVE_PERCENT=100):
        answers = {v: _ads(v) for v in (f"visitor-{i}" for i in range(400))}
    rows = {r["unit_id"]: r["arm"] for r in _queued()}
    assert set(rows) == set(answers)
    assert {a["ads_recovery"] for a in answers.values()} == {"on", "off"}
    assert all(rows[v] == a["ads_recovery"] for v, a in answers.items())
    on = sum(1 for arm in rows.values() if arm == "on")
    assert 150 < on < 250


def test_the_bing_test_records_nobody_outside_its_moment():
    with _flags(ADS_RECOVERY_PERCENT=50, PROACTIVE_PERCENT=0):
        _ads("visitor-1")
    with _flags(ADS_RECOVERY_PERCENT=0):
        _ads("visitor-2")
    assert _queued() == []


def test_the_proactive_split_records_its_control_arm():
    with _flags(PROACTIVE_PERCENT=50):
        for i in range(50):
            proactive.offer(f"visitor-{i}", "reader", None, "bbc")
    arms = {r["arm"] for r in _queued() if r["experiment"] == "proactive_chat"}
    assert arms == {"control", "proactive"}


def test_the_beat_and_trip_ask_tests_record_their_usual_words_too():
    trip = _kayak_trip()
    with _flags(KAYAK_CARD_BEAT=True):
        for i in range(60):
            proactive.beat_variant(f"visitor-{i}", trip)
    with _flags(KAYAK_TRIP_ASK_PERCENT=50):
        for i in range(60):
            proactive.trip_ask_variant(f"visitor-{i}", trip)
    by = {}
    for r in _queued():
        by.setdefault(r["experiment"], set()).add(r["arm"])
    assert by == {"kayak_card_beat": {"beat", "none"}, "kayak_trip_ask": {"trip_ask", "none"}}


@pytest.mark.asyncio
async def test_the_agent_first_test_records_alexs_side_too():
    from app.services import agent_first_test

    with patch.object(agent_first_test, "side", return_value=agent_first_test.ALEX), \
         patch.object(proactive, "enabled", return_value=True), \
         patch.object(proactive, "active_triggers", return_value={"reader"}), \
         patch.object(proactive, "arm_for", return_value="proactive"), \
         _flags(AGENT_FIRST_TEST_PERCENT=50):
        hold = await agent_first_test.offer_hold("visitor-1", "reader")
    assert hold == agent_first_test.Hold(None)
    assert [(r["experiment"], r["arm"]) for r in _queued()] == [("agent_first", "alex")]


@pytest.mark.asyncio
async def test_the_agent_first_test_records_nobody_whose_card_would_not_come():
    from app.services import agent_first_test

    with patch.object(agent_first_test, "side", return_value=agent_first_test.AGENT), \
         patch.object(proactive, "enabled", return_value=False), _flags(AGENT_FIRST_TEST_PERCENT=50):
        await agent_first_test.offer_hold("visitor-1", "reader")
    assert _queued() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["agent", "alex"])
async def test_the_agent_first_test_records_nobody_at_a_moment_whose_card_cannot_come(side):
    # An ads search that names no place, the early Kayak side after it closed: no card for either side, so the visitor
    # is neither exposed nor held (proactive.offer exposes nobody there either).
    from app.services import agent_first_test

    with patch.object(agent_first_test, "side", return_value=side), \
         patch.object(proactive, "enabled", return_value=True), \
         patch.object(proactive, "active_triggers", return_value={"ads", "kayak"}), \
         patch.object(proactive, "arm_for", return_value="proactive"), \
         _flags(AGENT_FIRST_TEST_PERCENT=50):
        hold = await agent_first_test.offer_hold("visitor-1", "ads", could_come=False)
        assert hold == agent_first_test.Hold(None)
        assert _queued() == []
        # The same moment when the card can come: exposed, on either side.
        await agent_first_test.offer_hold("visitor-2", "ads", could_come=True)
    assert [(r["experiment"], r["unit_id"]) for r in _queued()] == [("agent_first", "visitor-2")]


def test_a_card_could_come_except_on_a_placeless_ads_search_or_the_closed_early_side():
    from app.models.trip_context import TripContext

    placeless = TripContext(source="search")
    assert proactive.card_could_come("ads", placeless) is False
    assert proactive.card_could_come("ads", None) is False
    assert proactive.card_could_come("kayak", _kayak_trip(), "early", c4_open=False) is False
    # Not those: the card can come.
    assert proactive.card_could_come("kayak", _kayak_trip(), "early", c4_open=True) is True
    assert proactive.card_could_come("kayak", _kayak_trip(), "late", c4_open=False) is True
    assert proactive.card_could_come("kayak", _kayak_trip()) is True
    assert proactive.card_could_come("reader", None) is True
    assert proactive.card_could_come("ads", TripContext(source="search", destination_code="CDG")) is True


def test_the_yes_step_test_records_both_sides():
    from app.services import yes_step_test

    with _flags(KAYAK_YES_STEP_PERCENT=50):
        for i in range(60):
            yes_step_test.offered_side(f"visitor-{i}", "kayak", True, None, None, True, True)
        # Not offered (another moment): not exposed.
        yes_step_test.offered_side("visitor-x", "reader", True, None, None, True, True)
    rows = _queued()
    assert {r["arm"] for r in rows} == {"trip", "now"}
    assert "visitor-x" not in {r["unit_id"] for r in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("percent,arm", [(100, "next"), (0, "same")])
async def test_the_question_after_the_contact_records_its_arm(monkeypatch, percent, arm):
    from tests.test_after_contact_ask import _europe_card, _tap

    with patch("app.ab.exposure.record") as record:
        await _tap(monkeypatch, percent, _europe_card(), lead={"id": "L1", "intent_signals": {}})
    (experiment, unit, got), kw = record.call_args
    assert (experiment, got) == ("after_contact_next_detail", arm)
    assert unit and kw["context"] == "sms"


def test_the_contact_test_records_both_sides_where_the_card_names_them(monkeypatch):
    # contact_field_test reads the switch through its own import of app.flags.flag: set it where both read it.
    monkeypatch.setenv("CONTACT_FIELD_TEST_PERCENT", "50")

    trip = _kayak_trip()
    with _flags(CONTACT_FIELD_TEST_PERCENT=50, PROACTIVE_PERCENT=100):
        answers = {f"visitor-{i}": proactive.offer(f"visitor-{i}", "kayak", trip, "bbc", opens_field=True)
                   for i in range(60)}
        # A widget that cannot open the field takes no part in the test: not exposed.
        proactive.offer("visitor-x", "kayak", trip, "bbc", opens_field=False)
    rows = {r["unit_id"]: r["arm"] for r in _queued() if r["experiment"] == "contact_field"}
    named = {v: a["contact_test"] for v, a in answers.items() if a.get("contact_test")}
    assert named and rows == named
    assert set(rows.values()) == {"field", "choice"}
    assert "visitor-x" not in rows


# ── review fixes (CodeRabbit #314) ─────────────────────────────────────────

def test_a_unit_dropped_on_a_full_queue_is_recorded_on_its_next_exposure(monkeypatch):
    with _flags(ADS_RECOVERY_PERCENT=50):
        full = MagicMock(side_effect=queue.Full())
        monkeypatch.setattr(exposure._q, "put_nowait", full)
        assert exposure.record("ads_recovery", "v1", "on") is False
        monkeypatch.undo()
        assert exposure.record("ads_recovery", "v1", "on") is True
    assert exposure.AB_EXPOSURE_HEALTH["dropped"] == 1 and exposure.AB_EXPOSURE_HEALTH["repeat"] == 0
    assert [r["unit_id"] for r in _queued()] == ["v1"]


@pytest.mark.asyncio
async def test_a_write_cancelled_at_shutdown_puts_its_batch_back():
    from app.db import supabase as sb

    rows = [{"experiment": "ads_recovery", "unit_id": f"v{i}", "arm": "on"} for i in range(3)]
    with patch.object(sb, "get_client", return_value=MagicMock()), \
         patch.object(sb, "_run_sync", new=AsyncMock(side_effect=asyncio.CancelledError())):
        with pytest.raises(asyncio.CancelledError):
            await exposure._write(rows)
    assert sorted(r["unit_id"] for r in _queued()) == ["v0", "v1", "v2"]
    assert exposure.AB_EXPOSURE_HEALTH["dropped"] == 0


def test_no_exposure_where_neither_arm_could_show_its_variant():
    from app.models.trip_context import TripContext

    with _flags(PROACTIVE_PERCENT=50, ADS_RECOVERY_PERCENT=50, FORM_LEFT_TEST=True):
        for i in range(40):
            v = f"visitor-{i}"
            # An ads search that names no place: no card for either arm.
            proactive.offer(v, "ads", TripContext(source="ads"), "bbc")
            # The early Kayak side after it closed: the card comes at the usual moment instead.
            proactive.offer(v, "kayak", _kayak_trip(), "bbc", c4="early", c4_open=False)
            # The recovery row and the row after a card, with no form to stand beside.
            proactive._ads_recovery_offer(v, "quote", None, "bbc", None, None)
            proactive.offer(v, "quote", None, "bbc", after_card=True, place=None)
    assert _queued() == []


def test_the_same_moments_with_a_place_are_exposed():
    with _flags(PROACTIVE_PERCENT=50, ADS_RECOVERY_PERCENT=50, FORM_LEFT_TEST=True):
        for i in range(40):
            proactive.offer(f"visitor-{i}", "kayak", _kayak_trip(), "bbc")
            proactive._ads_recovery_offer(f"visitor-{i}", "quote", None, "bbc", None, "form")
            proactive.offer(f"visitor-{i}", "quote", None, "bbc", after_card=True, place="form")
    by = {}
    for r in _queued():
        by.setdefault(r["experiment"], set()).add(r["arm"])
    assert by["proactive_chat"] == {"control", "proactive"}
    assert by["ads_recovery"] == {"on", "off"}
    assert "form_left" in by


@pytest.mark.asyncio
async def test_units_dropped_while_the_table_is_missing_are_recorded_once_it_exists():
    """CodeRabbit #314: a dropped unit is not left marked as seen (its next exposure would read as a repeat)."""
    from app.db import supabase as sb

    class Missing(Exception):
        code = "42P01"

    with _flags(ADS_RECOVERY_PERCENT=50):
        assert exposure.record("ads_recovery", "v1", "on") is True
        with patch.object(sb, "get_client", return_value=MagicMock()), \
             patch.object(sb, "_run_sync", new=AsyncMock(side_effect=Missing("relation does not exist"))):
            await exposure.flush_once()
        assert exposure.record("ads_recovery", "v1", "on") is True
    assert exposure.AB_EXPOSURE_HEALTH["repeat"] == 0
    assert [r["unit_id"] for r in _queued()] == ["v1"]


@pytest.mark.asyncio
async def test_rows_that_cannot_be_requeued_release_their_units(monkeypatch):
    from app.db import supabase as sb

    with _flags(ADS_RECOVERY_PERCENT=50):
        for v in ("v1", "v2"):
            exposure.record("ads_recovery", v, "on")
        rows = _queued()
        real_put = exposure._q.put_nowait
        calls = {"n": 0}

        def put_once(r):
            calls["n"] += 1
            if calls["n"] > 1:
                raise queue.Full()
            real_put(r)

        monkeypatch.setattr(exposure._q, "put_nowait", put_once)
        with patch.object(sb, "get_client", return_value=MagicMock()), \
             patch.object(sb, "_run_sync", new=AsyncMock(side_effect=RuntimeError("timeout"))):
            with pytest.raises(RuntimeError):
                await exposure._write(rows)
        monkeypatch.undo()
        assert exposure.AB_EXPOSURE_HEALTH["dropped"] == 1
        # v1 went back in the queue: still a repeat. v2 did not fit: recordable again.
        assert exposure.record("ads_recovery", "v1", "on") is False
        assert exposure.record("ads_recovery", "v2", "on") is True


def test_a_long_unit_id_is_remembered_as_it_is_stored():
    with _flags(ADS_RECOVERY_PERCENT=50):
        long_id = "v" * 300
        assert exposure.record("ads_recovery", long_id, "on") is True
        (row,) = _queued()
        exposure._forget([row])
        assert exposure.record("ads_recovery", long_id, "on") is True


# ── the two Kayak wording tests never share a visitor (owner's decision, 3 Dec 2026) ─────────────────────

def _kayak_rows(n=200, **flag_values):
    out = {}
    with _flags(**flag_values), patch.object(proactive, "tests_started", return_value=True):
        for i in range(n):
            v = f"visitor-{i}"
            variant = proactive.kayak_variant(v, _kayak_trip())
            out[v] = variant
    seen = {}
    for r in _queued():
        seen.setdefault(r["unit_id"], set()).add(r["experiment"])
    return out, seen


def test_with_both_kayak_tests_on_no_visitor_is_in_both():
    variants, seen = _kayak_rows(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=50)
    assert all(len(tests) == 1 for tests in seen.values())
    beat_side = {v for v, t in seen.items() if t == {"kayak_card_beat"}}
    ask_side = {v for v, t in seen.items() if t == {"kayak_trip_ask"}}
    assert beat_side and ask_side and len(beat_side) + len(ask_side) == 200
    # A beat-side visitor never reads the trip-ask words, and the reverse.
    assert all(variants[v] in (proactive.BEAT, None) for v in beat_side)
    assert all(variants[v] in (proactive.TRIP_ASK, None) for v in ask_side)


def test_both_arms_of_each_kayak_test_run_on_its_side():
    with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=50), \
         patch.object(proactive, "tests_started", return_value=True):
        for i in range(300):
            proactive.kayak_variant(f"visitor-{i}", _kayak_trip())
    arms = {(r["experiment"], r["arm"]) for r in _queued()}
    assert arms == {("kayak_card_beat", "beat"), ("kayak_card_beat", "none"),
                    ("kayak_trip_ask", "trip_ask"), ("kayak_trip_ask", "none")}


def test_with_one_kayak_test_on_it_has_every_visitor():
    _, seen = _kayak_rows(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=0)
    assert len(seen) == 200 and all(t == {"kayak_card_beat"} for t in seen.values())
    exposure._reset_for_tests()
    _, seen = _kayak_rows(KAYAK_CARD_BEAT=False, KAYAK_TRIP_ASK_PERCENT=50)
    assert len(seen) == 200 and all(t == {"kayak_trip_ask"} for t in seen.values())


def test_visitors_met_before_the_layer_are_not_read_with_the_layered_period():
    """CodeRabbit #314: a visitor exposed to the beat test alone keeps that first exposure; once trip ask also runs,
    the layer may send them the trip-ask words. The layered period has its own split label, so the beat comparison
    of that period never counts them, and the earlier period's units stay under the earlier label."""
    with patch.object(proactive, "tests_started", return_value=True):
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=0):
            for i in range(50):
                proactive.kayak_variant(f"early-{i}", _kayak_trip())
            assert registry.get("kayak_card_beat").split_label() == "50/50"
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=50):
            for i in range(50):
                proactive.kayak_variant(f"early-{i}", _kayak_trip())   # already recorded: not moved
                proactive.kayak_variant(f"late-{i}", _kayak_trip())
            assert registry.get("kayak_card_beat").split_label() == "50/50+layered"
            assert registry.get("kayak_trip_ask").split_label() == "50/50+layered"
    rows = _queued()
    early = [r for r in rows if r["unit_id"].startswith("early-")]
    late = [r for r in rows if r["unit_id"].startswith("late-")]
    early_beat = [r for r in early if r["experiment"] == "kayak_card_beat"]
    # Each early visitor is in the beat test once, under the period it met: never in the layered beat comparison.
    assert len(early_beat) == 50 and all(r["split"] == "50/50" for r in early_beat)
    # Early visitors routed to trip ask meet that test for the first time in the layered period (assigned by its own
    # hash, both arms alike); the beat test's earlier period is not the one read while the layer runs.
    assert all(r["split"] == "50/50+layered" for r in early if r["experiment"] == "kayak_trip_ask")
    assert late and all(r["split"] == "50/50+layered" for r in late)


def test_one_kayak_test_alone_has_no_period_mark():
    with _flags(KAYAK_CARD_BEAT=False, KAYAK_TRIP_ASK_PERCENT=50):
        assert registry.get("kayak_trip_ask").split_label() == "50/50"
    with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=0):
        assert registry.get("kayak_card_beat").split_label() == "50/50"


def test_both_to_one_kayak_test_starts_a_new_period_again():
    """Both → one: the split label leaves "+layered" and comes back to "50/50"; ab_report reads that label's current
    stint only (after the last layered exposure), so the units met before the layer are never read again."""
    with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=50):
        assert registry.get("kayak_card_beat").split_label() == "50/50+layered"
    with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=0):
        assert registry.get("kayak_card_beat").split_label() == "50/50"
    with _flags(KAYAK_CARD_BEAT=False, KAYAK_TRIP_ASK_PERCENT=50):
        assert registry.get("kayak_trip_ask").split_label() == "50/50"


# ── period marks: a period ends when the switches change, whoever is exposed ──

def _rpc_client(result):
    """A client whose rpc() answers like ab_mark_period: True when a mark was written. Records each call."""
    calls: list[tuple[str, dict]] = []

    def rpc(name, params):
        calls.append((name, params))
        call = MagicMock()
        call.execute.side_effect = lambda: result(params) if callable(result) else MagicMock(data=result)
        return call

    client = MagicMock()
    client.rpc.side_effect = rpc
    return client, calls


def _marks(calls, key):
    return [p["p_split"] for name, p in calls if name == "ab_mark_period" and p["p_experiment"] == key]


@pytest.mark.asyncio
async def test_a_period_is_marked_when_the_split_changes_even_with_nobody_exposed():
    """CodeRabbit #314: beat alone → both → beat alone, with no beat exposure while both ran. The layered period is
    marked by the flusher itself, so ab_report's next "50/50" stint starts after it and never reads the visitors met
    before the layer, who may have seen the trip-ask words since."""
    client, calls = _rpc_client(True)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run():
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=0):
            await exposure.mark_periods()
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=50):
            await exposure.mark_periods()
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=0):
            await exposure.mark_periods()
    assert _marks(calls, "kayak_card_beat") == ["50/50", "50/50+layered", "50/50"]
    assert _marks(calls, "kayak_trip_ask") == ["off", "50/50+layered", "off"]
    assert _queued() == []   # nobody exposed: the marks alone end the periods
    assert all(p.get("p_at") for _, p in calls)


@pytest.mark.asyncio
async def test_an_unchanged_split_is_not_marked_again():
    client, calls = _rpc_client(True)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run():
        with _flags(KAYAK_CARD_BEAT=True):
            await exposure.mark_periods()
            first = len(calls)
            await exposure.mark_periods()
    assert first > 0 and len(calls) == first


@pytest.mark.asyncio
async def test_a_split_already_marked_by_another_process_is_not_counted_as_new():
    client, _ = _rpc_client(False)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run(), _flags(KAYAK_CARD_BEAT=True):
        assert await exposure.mark_periods() > 0
    assert exposure.AB_EXPOSURE_HEALTH["periods_marked"] == 0


@pytest.mark.asyncio
async def test_a_switch_that_does_not_read_marks_nothing():
    client, calls = _rpc_client(True)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run(), \
            _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT="not a number"):
        await exposure.mark_periods()
    assert _marks(calls, "kayak_trip_ask") == []


@pytest.mark.asyncio
async def test_a_failed_mark_is_counted_and_tried_again_next_tick(caplog):
    failing = {"on": True}

    def result(params):
        if failing["on"] and params["p_experiment"] == "kayak_card_beat":
            raise RuntimeError("connection reset")
        return MagicMock(data=True)

    client, calls = _rpc_client(result)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run(), _flags(KAYAK_CARD_BEAT=True):
        await exposure.mark_periods()
        assert exposure.AB_EXPOSURE_HEALTH["period_errors"] == 1
        assert "RuntimeError" in caplog.text
        failing["on"] = False
        await exposure.mark_periods()
    assert _marks(calls, "kayak_card_beat") == ["50/50", "50/50"]
    assert _marks(calls, "ads_recovery") == ["off"]   # the other tests were marked on the first tick


@pytest.mark.asyncio
async def test_missing_period_marks_are_counted_and_said_once(caplog):
    class Missing(Exception):
        code = "PGRST202"

    def result(params):
        raise Missing("Could not find the function public.ab_mark_period")

    client, calls = _rpc_client(result)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run(), caplog.at_level(logging.WARNING):
        await exposure.mark_periods()
        await exposure.mark_periods()
    assert exposure.AB_EXPOSURE_HEALTH["periods_missing"] is True
    assert len(calls) == 2            # one try per tick, not one per test
    assert caplog.text.count("ab_mark_period missing") == 1
    assert exposure.health()["periods_missing"] is True


@pytest.mark.asyncio
async def test_a_layered_period_whose_mark_failed_is_still_marked_after_the_switch_goes_back():
    """CodeRabbit #314 (b04ed71): beat alone → both, the layered mark fails while both run, the switch goes back to
    beat alone, then the database answers again. The layered period is still written, before the return to "50/50"
    and at the moment it was seen, so the second "50/50" stint never reads the visitors of the first."""
    down = {"on": False}
    landed: list[dict] = []

    def result(params):
        if down["on"]:
            raise RuntimeError("connection reset")
        landed.append(params)
        return MagicMock(data=True)

    client, calls = _rpc_client(result)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run():
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=0):
            await exposure.mark_periods()
        down["on"] = True
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=50):
            await exposure.mark_periods()
            await exposure.mark_periods()
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=0):
            await exposure.mark_periods()      # still down: nothing written, nothing forgotten
            down["on"] = False
            await exposure.mark_periods()
    written = [p for p in landed if p["p_experiment"] == "kayak_card_beat"]
    # The layered period lands after the outage, before the return, at the moment each was seen.
    assert [p["p_split"] for p in written] == ["50/50", "50/50+layered", "50/50"]
    assert written[1]["p_at"] < written[2]["p_at"]
    assert exposure.AB_EXPOSURE_HEALTH["period_errors"] >= 1
    assert exposure._pending["kayak_card_beat"] == deque()


@pytest.mark.asyncio
async def test_marks_seen_while_the_function_is_missing_are_written_once_it_exists():
    missing = {"on": True}

    class Missing(Exception):
        code = "PGRST202"

    def result(params):
        if missing["on"]:
            raise Missing("Could not find the function public.ab_mark_period")
        return MagicMock(data=True)

    client, calls = _rpc_client(result)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run(), _flags(KAYAK_CARD_BEAT=True):
        await exposure.mark_periods()
        missing["on"] = False
        await exposure.mark_periods()
    assert "50/50" in [p["p_split"] for _, p in calls[1:] if p["p_experiment"] == "kayak_card_beat"]
    assert exposure.AB_EXPOSURE_HEALTH["periods_missing"] is False


def test_unwritten_marks_are_bounded_and_the_oldest_dropped_counted(monkeypatch):
    monkeypatch.setattr(exposure, "_PENDING_MAX", 2)
    for percent in (0, 50, 0):
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=percent):
            exposure._observe()
    assert [s for s, _ in exposure._pending["kayak_card_beat"]] == ["50/50+layered", "50/50"]
    assert exposure.AB_EXPOSURE_HEALTH["periods_dropped"] >= 1


@pytest.mark.asyncio
async def test_an_unreadable_trip_ask_switch_neither_ends_nor_starts_a_kayak_period():
    """CodeRabbit #314: KAYAK_TRIP_ASK_PERCENT that does not read is not "trip ask off". The beat test has no split
    then (no exposure, no period mark) instead of a plain "50/50" that would end the layered period; an explicit 0 still
    gives the plain "50/50"."""
    client, calls = _rpc_client(True)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run():
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=50):
            await exposure.mark_periods()
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT="not a number"):
            assert registry.get("kayak_card_beat").split_label() is None
            assert exposure.record("kayak_card_beat", "v-unread", "beat") is False
            await exposure.mark_periods()
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=50):
            await exposure.mark_periods()
        with _flags(KAYAK_CARD_BEAT=True, KAYAK_TRIP_ASK_PERCENT=0):
            assert registry.get("kayak_card_beat").split_label() == "50/50"
    assert _marks(calls, "kayak_card_beat") == ["50/50+layered"]



@pytest.mark.asyncio
async def test_a_trip_ask_switch_set_to_nonsense_is_unreadable_through_the_real_flag_reader():
    """CodeRabbit #314: flag() reads "not a number" as the default, 0 ("off"). The registry reads what is set: a value
    that is not a number is unreadable, so the layered period is neither ended nor started; a real 0 is "50/50"."""
    client, calls = _rpc_client(True)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run():
        flags._apply({"KAYAK_CARD_BEAT": True, "KAYAK_TRIP_ASK_PERCENT": 50})
        await exposure.mark_periods()
        flags._apply({"KAYAK_CARD_BEAT": True, "KAYAK_TRIP_ASK_PERCENT": "not a number"})
        assert registry.get("kayak_card_beat").split_label() is None
        await exposure.mark_periods()
        flags._apply({"KAYAK_CARD_BEAT": True, "KAYAK_TRIP_ASK_PERCENT": 0})
        assert registry.get("kayak_card_beat").split_label() == "50/50"
        await exposure.mark_periods()
    assert _marks(calls, "kayak_card_beat") == ["50/50+layered", "50/50"]


def test_a_yes_no_switch_set_to_nonsense_is_unreadable_never_off():
    flags._apply({"KAYAK_CARD_BEAT": "maybe"})
    assert registry.get("kayak_card_beat").split_label() is None
    flags._apply({"KAYAK_CARD_BEAT": "off"})
    assert registry.get("kayak_card_beat").split_label() == "100/0"



@pytest.mark.asyncio
async def test_a_beat_switch_set_to_nonsense_neither_ends_nor_starts_the_trip_ask_period():
    """CodeRabbit #314: the layer reads KAYAK_CARD_BEAT too. "maybe" is not "off": trip ask has no split then (no
    exposure, no period mark), so True → "maybe" → True stays one layered period."""
    client, calls = _rpc_client(True)
    with patch("app.db.supabase.get_client", return_value=client), _sync_run():
        flags._apply({"KAYAK_CARD_BEAT": True, "KAYAK_TRIP_ASK_PERCENT": 50})
        await exposure.mark_periods()
        flags._apply({"KAYAK_CARD_BEAT": "maybe", "KAYAK_TRIP_ASK_PERCENT": 50})
        assert registry.get("kayak_trip_ask").split_label() is None
        await exposure.mark_periods()
        flags._apply({"KAYAK_CARD_BEAT": True, "KAYAK_TRIP_ASK_PERCENT": 50})
        await exposure.mark_periods()
        flags._apply({"KAYAK_CARD_BEAT": False, "KAYAK_TRIP_ASK_PERCENT": 50})
        assert registry.get("kayak_trip_ask").split_label() == "50/50"   # a real "off" still ends the layer
    assert _marks(calls, "kayak_trip_ask") == ["50/50+layered"]
