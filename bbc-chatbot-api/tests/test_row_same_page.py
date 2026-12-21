"""The row on the card's own page (app/services/proactive.py row_same_page; owner's plan of 21 Dec 2026, S1).

Pins: off at merge (ROW_SAME_PAGE_PERCENT 0): POST /chat/live names no arm and an ask that says `same_page` gets no
row; while it runs, /chat/live names the visitor's arm, the "on" arm's ask gets the row the quote moment gives today,
the "off" arm's a counted "no", both exposed at that ask and nowhere else; an answer that is not the row (the control
side, the quote moment off, no form) is the same for both arms and exposes nobody; test 1's row and the recovery's are
never answered by this test; and the branch not taken: without the word the quote moment answers exactly as before.
"""

import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.api.chat import ProactiveOfferRequest
from app.experiments import bucket
from app.services import proactive
from tests.test_proactive_visit_arm import _live

TRIP = None


def _visitor(arm: str, percent: int = 50, side: str = "proactive") -> str:
    """A visitor on the test's `arm` with ROW_SAME_PAGE_PERCENT at `percent`, on the proactive chat's `side` at 95."""
    for i in range(20000):
        vid = f"visitor-same-page-{i:05d}"
        if (bucket(proactive.ROW_SAME_PAGE_EXPERIMENT, vid) < percent) != (arm == "on"):
            continue
        if (bucket(proactive.EXPERIMENT, vid) < 95) == (side == "proactive"):
            return vid
    raise AssertionError((arm, side))


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    flags._reset_for_tests()
    for k in ("PROACTIVE_ENABLED", "PROACTIVE_PERCENT", "PROACTIVE_TRIGGERS", "FORM_LEFT_TEST", "ADS_RECOVERY_PERCENT",
              "ROW_SAME_PAGE_PERCENT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROACTIVE_ENABLED", "true")
    saved = {k: v for k, v in proactive.PROACTIVE_HEALTH.items() if isinstance(v, int)}
    yield
    proactive.PROACTIVE_HEALTH.update(saved)
    flags._reset_for_tests()


def _run(monkeypatch, percent=50):
    monkeypatch.setenv("ROW_SAME_PAGE_PERCENT", str(percent))
    flags._reset_for_tests()


def _ask(vid, **more):
    exposed = []
    with patch("app.ab.exposure.record", side_effect=lambda *a, **k: exposed.append((a, k))):
        kw = {"refused": ["email", "phone", "name"], "place": "form", "same_page": True, **more}
        out = proactive.offer(vid, "quote", TRIP, "bbc", **kw)
    mine = [a for a, _ in exposed if a[0] == proactive.ROW_SAME_PAGE_EXPERIMENT]
    return out, mine


# --- the arm ---------------------------------------------------------------------------------------------------------

def test_off_at_merge_no_arm_is_named_and_nothing_changes(monkeypatch):
    assert proactive.row_same_page_percent() == 0
    assert proactive.row_same_page_arm(_visitor("on")) is None


@pytest.mark.asyncio
async def test_live_names_the_arm_only_while_the_test_runs(monkeypatch):
    on, off = _visitor("on"), _visitor("off")
    assert "row_same_page" not in await _live(on)  # the branch not taken: off at merge
    _run(monkeypatch)
    assert (await _live(on))["row_same_page"] == "on"
    assert (await _live(off))["row_same_page"] == "off"
    # The proactive chat switched off: no card, so no page of a card.
    monkeypatch.setenv("PROACTIVE_ENABLED", "false")
    flags._reset_for_tests()
    assert "row_same_page" not in await _live(on)


@pytest.mark.parametrize("raw, percent", [("0", 0), ("50", 50), ("250", 100), ("-3", 0), ("", 0)])
def test_the_percent_is_kept_between_0_and_100(monkeypatch, raw, percent):
    monkeypatch.setenv("ROW_SAME_PAGE_PERCENT", raw)
    flags._reset_for_tests()
    assert proactive.row_same_page_percent() == percent


def test_a_percent_that_is_no_number_is_off_and_said(monkeypatch, caplog):
    with patch("app.flags.flag", return_value="half"), caplog.at_level("WARNING"):
        assert proactive.row_same_page_percent() == 0
        assert proactive.row_same_page_arm(_visitor("on")) is None
    assert "ROW_SAME_PAGE_PERCENT is no number" in caplog.text


def test_no_visitor_no_arm(monkeypatch):
    _run(monkeypatch)
    assert proactive.row_same_page_arm(None) is None and proactive.row_same_page_arm("") is None


# --- the answer ------------------------------------------------------------------------------------------------------

def test_the_on_arm_gets_the_row_the_quote_moment_gives_today(monkeypatch):
    _run(monkeypatch)
    vid = _visitor("on")
    today = proactive.offer(vid, "quote", TRIP, "bbc", refused=["email", "phone", "name"], place="form")
    assert today["show"] is True and today["variant"] == proactive.ROW
    before = dict(proactive.PROACTIVE_HEALTH)
    out, exposed = _ask(vid)
    # The same words, buttons and variant; only the arm's name and the test's word are its own.
    assert out == {**today, "arm": proactive.ROW_SAME_PAGE_ON, "row_same_page": "on"}
    assert [(a[1], a[2]) for a in exposed] == [(vid, "on")]
    assert proactive.PROACTIVE_HEALTH["row_same_page_offers"] == before["row_same_page_offers"] + 1
    assert proactive.PROACTIVE_HEALTH["row_same_page_shown"] == before["row_same_page_shown"] + 1
    assert proactive.PROACTIVE_HEALTH["shown"] == before["shown"] + 1


def test_the_off_arm_is_asked_counted_and_never_shown(monkeypatch):
    _run(monkeypatch)
    vid = _visitor("off")
    before = dict(proactive.PROACTIVE_HEALTH)
    out, exposed = _ask(vid)
    assert out == {"show": False, "arm": proactive.ROW_SAME_PAGE_OFF, "trigger": "quote", "message": None,
                   "quick_replies": [], "row_same_page": "off"}
    # Exposed as the "on" arm is, at the same ask: the two are compared over the visits that could have had the row.
    assert [(a[1], a[2]) for a in exposed] == [(vid, "off")]
    assert proactive.PROACTIVE_HEALTH["row_same_page_off"] == before["row_same_page_off"] + 1
    # No row came: none is counted as shown.
    assert proactive.PROACTIVE_HEALTH["shown"] == before["shown"]
    assert proactive.PROACTIVE_HEALTH["row_same_page_shown"] == before["row_same_page_shown"]


def test_the_word_with_the_test_off_gets_no_row(monkeypatch):
    """A widget that started its watch while the test ran, asked after it was switched off."""
    vid = _visitor("on")
    out, exposed = _ask(vid)
    assert out["show"] is False and out["arm"] == proactive.ROW_SAME_PAGE_NONE and out["reason"] == "test_off"
    assert exposed == []
    _run(monkeypatch)
    out, exposed = _ask(None)
    assert out["show"] is False and out["arm"] == proactive.ROW_SAME_PAGE_NONE and out["reason"] == "no_visitor_id"
    assert exposed == []


@pytest.mark.parametrize("arm", ["on", "off"])
def test_an_answer_that_is_not_the_row_is_the_same_for_both_arms_and_exposes_nobody(monkeypatch, arm):
    _run(monkeypatch)
    # The proactive chat's control side (5%): its "no", whatever this test's arm.
    monkeypatch.setenv("PROACTIVE_PERCENT", "95")
    flags._reset_for_tests()
    control = _visitor(arm, side="control")
    out, exposed = _ask(control)
    assert out["show"] is False and out["arm"] == "control" and out["row_same_page"] == arm
    assert exposed == []
    # The quote moment switched off.
    monkeypatch.setenv("PROACTIVE_TRIGGERS", "kayak,ads")
    flags._reset_for_tests()
    out, exposed = _ask(_visitor(arm))
    assert out["show"] is False and out["arm"] not in (proactive.ROW_SAME_PAGE_ON, proactive.ROW_SAME_PAGE_OFF)
    assert exposed == []


@pytest.mark.parametrize("arm", ["on", "off"])
def test_other_asks_are_never_answered_by_this_test(monkeypatch, arm):
    """The branch not taken: without the word, or on an ask with arms of its own, the answer is what it was."""
    _run(monkeypatch)
    vid = _visitor(arm)
    refused = ["email", "phone", "name"]
    plain = proactive.offer(vid, "quote", TRIP, "bbc", refused=refused, place="form")
    assert plain["show"] is True and plain["arm"] == "proactive" and "row_same_page" not in plain
    # No form to stand beside: the quote card's own answer, the word says nothing.
    no_form = proactive.offer(vid, "quote", TRIP, "bbc", refused=refused)
    assert proactive.offer(vid, "quote", TRIP, "bbc", refused=refused, same_page=True) == no_form
    # Test 1's row after a card, and the recovery's: their own arms answer.
    for more in ({"after_card": True}, {"recovery": proactive.ADS_RECOVERY}):
        with_word, exposed = _ask(vid, **more)
        without = proactive.offer(vid, "quote", TRIP, "bbc", refused=refused, place="form", **more)
        assert with_word == without and exposed == [], more
    # Another moment.
    assert proactive.offer(vid, "kayak", TRIP, "bbc", place="form", same_page=True) == \
        proactive.offer(vid, "kayak", TRIP, "bbc", place="form")


# --- the request -----------------------------------------------------------------------------------------------------

def test_the_request_reads_the_word_as_true_or_false_never_a_422():
    base = {"visitor_id": "visitor-same-page-req-1", "trigger": "quote"}
    assert ProactiveOfferRequest(**base).same_page is False
    assert ProactiveOfferRequest(**base, same_page=True).same_page is True
    for other in ("true", 1, "yes", None, {"a": 1}):
        assert ProactiveOfferRequest(**base, same_page=other).same_page is False


def test_the_test_is_declared_before_it_is_read():
    from app.ab import registry

    exp = {e.key: e for e in registry.EXPERIMENTS}[proactive.ROW_SAME_PAGE_EXPERIMENT]
    assert exp.arms == ("off", "on") and exp.unit == registry.VISITOR and exp.kind == registry.TEST
    assert exp.shares() == (100, 0)  # off at merge
    # No base rate measured yet: counts, never a verdict.
    assert exp.base_rate is None
