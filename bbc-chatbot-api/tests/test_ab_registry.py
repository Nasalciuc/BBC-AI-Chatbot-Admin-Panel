"""Every split the app makes is declared in app.ab.registry, and every declared test reads the way its plan says."""

import ast
import os
import pathlib
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.ab import registry, stats  # noqa: E402

APP = pathlib.Path(__file__).resolve().parents[1] / "app"
SPLITTERS = {"in_arm", "bucket"}


def _keys_split_in(path: pathlib.Path) -> list[tuple[int, object]]:
    """(line, key) for each in_arm()/bucket() from app.experiments called in a module; key is the string, or the
    expression when it does not resolve to a module-level string."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: dict[str, str] = {}      # local name -> experiments function
    consts: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "app.experiments":
            for alias in node.names:
                if alias.name in SPLITTERS:
                    names[alias.asname or alias.name] = alias.name
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    consts[t.id] = node.value.value
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in names and node.args:
            a = node.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                out.append((node.lineno, a.value))
            elif isinstance(a, ast.Name) and a.id in consts:
                out.append((node.lineno, consts[a.id]))
            else:
                out.append((node.lineno, ast.dump(a)))
    return out


def _all_splits() -> list[tuple[str, int, object]]:
    found = []
    for path in APP.rglob("*.py"):
        if path.name == "experiments.py" and path.parent == APP:
            continue
        for line, key in _keys_split_in(path):
            found.append((str(path.relative_to(APP.parent)), line, key))
    return found


def test_the_scan_finds_the_known_splits():
    keys = {k for _, _, k in _all_splits()}
    assert {"ads_recovery", "after_contact_next_detail", "contact_field", "learning_control"} <= keys


def test_every_split_in_the_app_is_declared():
    """A new in_arm()/bucket() key must be declared (with its plan, or as a rollout) before it ships: otherwise its
    result is read on raw rates again, with no horizon and no split check."""
    undeclared = [f"{f}:{line} {key}" for f, line, key in _all_splits() if key not in registry.BY_KEY]
    assert undeclared == [], undeclared


def test_keys_are_unique_and_arms_named():
    keys = [e.key for e in registry.EXPERIMENTS]
    assert len(keys) == len(set(keys))
    for e in registry.EXPERIMENTS:
        assert len(e.arms) >= 2 and len(set(e.arms)) == len(e.arms), e.key
        assert e.unit in (registry.VISITOR, registry.CONVERSATION), e.key
        assert e.kind in (registry.TEST, registry.ROLLOUT, registry.HOLDOUT, registry.LAYER), e.key
        if e.kind == registry.TEST:
            assert e.metric in registry.METRICS, e.key


def test_a_planned_test_has_its_horizon():
    ads = registry.get("ads_recovery")
    assert ads.planned
    assert ads.needed_per_arm() == stats.sample_size_per_arm(0.146, 0.10) == 247
    after = registry.get("after_contact_next_detail")
    assert after.planned and after.needed_per_arm() > 0


def test_a_test_with_no_measured_base_is_unplanned():
    """No base rate is made up: the report shows its counts and no verdict until the plan is filled in."""
    agent = registry.get("agent_first")
    assert not agent.planned
    assert agent.needed_per_arm() is None


@pytest.mark.parametrize("value,shares,running,label", [
    (0, (100, 0), False, "100/0"),
    (50, (50, 50), True, "50/50"),
    (100, (0, 100), False, "0/100"),
])
def test_shares_follow_the_switch(value, shares, running, label):
    e = registry.get("ads_recovery")
    with patch("app.flags.flag", side_effect=lambda name, default: value if name == "ADS_RECOVERY_PERCENT" else default):
        assert e.current_shares() == shares
        assert e.running() is running
        assert e.split_label() == label


def test_an_unreadable_switch_is_not_running_and_is_logged(caplog):
    e = registry.get("ads_recovery")
    with patch("app.flags.flag", side_effect=lambda name, default: "fifty" if name == "ADS_RECOVERY_PERCENT" else default):
        assert e.current_shares() is None
        assert e.running() is False
    assert "ADS_RECOVERY_PERCENT unreadable" in caplog.text


def test_a_boolean_switch_gives_its_fixed_split():
    e = registry.get("form_left")
    with patch("app.flags.flag", side_effect=lambda name, default: True if name == "FORM_LEFT_TEST" else default):
        assert e.current_shares() == (34.0, 33.0, 33.0)
        assert e.split_label() == "34/33/33"
    with patch("app.flags.flag", side_effect=lambda name, default: False if name == "FORM_LEFT_TEST" else default):
        assert e.running() is False


def test_the_registry_split_is_the_code_split():
    """The registry's shares describe what in_arm does: the first `percent` buckets are the treatment."""
    from app.experiments import in_arm

    ids = [f"v{i}" for i in range(4000)]
    share = sum(in_arm("ads_recovery", i, 30) for i in ids) / len(ids)
    with patch("app.flags.flag", side_effect=lambda name, default: 30 if name == "ADS_RECOVERY_PERCENT" else default):
        control, treatment = registry.get("ads_recovery").current_shares()
    assert treatment == 30 and abs(share - 0.30) < 0.03
