"""ONNX through gen3_onnx.py vs LightGBM, on real test rows. Usage: python -I tests/test_python.py"""
import json
import math
import os
import sys

B = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, B)
from gen3_onnx import Gen3Onnx  # noqa: E402

# The ten models the bundle must hold, named here rather than read from the models.json under test.
EXPECTED = {f"{variant}_t{t}" for variant in ("live_safe", "full") for t in (0, 15, 30, 60, 120)}
cases = json.load(open(os.path.join(B, "tests", "fixture.json")))
failed = []
worst = 0.0
scorers = {variant: Gen3Onnx(B, variant) for variant in ("live_safe", "full")}
loaded = {m["name"] for s in scorers.values() for m in s.models.values()}
if loaded != EXPECTED:
    failed.append(f"models: missing {sorted(EXPECTED - loaded)}, unexpected {sorted(loaded - EXPECTED)}")
for variant, scorer in scorers.items():   # score_visit(t) picks by moment_s: each moment must hold its own model
    wrong = {t: m["name"] for t, m in scorer.models.items() if m["name"] != f"{variant}_t{t}"}
    if wrong or set(scorer.models) != {0, 15, 30, 60, 120}:
        failed.append(f"{variant}: moments {sorted(scorer.models)}, models at the wrong moment {wrong}")
for scorer in scorers.values():
    for t, m in scorer.models.items():
        rows = cases.get(m["name"]) or []
        if not rows:
            failed.append(f"{m['name']}: no fixture rows")
            continue
        diffs = [abs(scorer.predict(t, r["features"]) - r["p_lightgbm"]) for r in rows]
        bad = sum(1 for d in diffs if not math.isfinite(d))
        if bad:
            failed.append(f"{m['name']}: {bad} predictions are not finite")
            continue
        d = max(diffs)
        worst = max(worst, d)
        print(f"{m['name']:15s} rows {len(rows):3d}  max |ONNX - LightGBM| {d:.1e}")
print(f"worst {worst:.1e}")
if worst >= 1e-5:
    failed.append(f"largest difference {worst:.1e}")

# The offline models refuse to guess the visitor's history, country and channel type; the site models need none.
STATIC = {"start_unix": 1796585132, "landing_path": "/", "device": "Desktop", "os": "Windows", "browser": "Chrome",
          "viewport_width": 1920, "country": "US", "channel_type": "Direct"}
full, site = scorers["full"], scorers["live_safe"]


def refused(*args):
    try:
        full.score_visit(*args)
    except ValueError:
        return True
    return False


SEQ, FIRST = "V:0 q:4.1", {"visit_no": 1, "prior_contact": 0}
without = {k: {f: v for f, v in STATIC.items() if f != k} for k in ("country", "channel_type")}
inputs_ok = (refused(15, SEQ, STATIC) and refused(15, SEQ, STATIC, {"visit_no": 1})
             and refused(15, SEQ, STATIC, {"visit_no": 3, "prior_contact": 0})
             # a key with no value is no history either (CodeRabbit #321)
             and refused(15, SEQ, STATIC, {"visit_no": 1, "prior_contact": None})
             and refused(15, SEQ, STATIC, {"visit_no": None, "prior_contact": 0})
             and refused(15, SEQ, STATIC, {"visit_no": 3, "prior_contact": 0, "prev_gap_h": None})
             and refused(15, SEQ, STATIC, {"visit_no": 3, "prior_contact": 0, "prev_gap_h": float("nan")})
             and refused(15, SEQ, without["country"], FIRST) and refused(15, SEQ, without["channel_type"], FIRST)
             and refused(15, SEQ, dict(STATIC, country=None), FIRST) and refused(15, SEQ, dict(STATIC, country=""), FIRST)
             and refused(15, SEQ, dict(STATIC, channel_type=None), FIRST)
             and full.score_visit(15, SEQ, dict(STATIC, country="unknown", channel_type=""), FIRST)["eligible"] is True
             and full.score_visit(15, SEQ, STATIC, FIRST)["eligible"] is True
             and full.score_visit(15, SEQ, STATIC, {"visit_no": 3, "prior_contact": 1, "prev_gap_h": 26.5})["eligible"] is True
             and site.score_visit(15, SEQ, {"start_unix": 1796585132})["eligible"] is True)
print(f"offline models refuse a missing or empty history, country or channel type; site models need none: {inputs_ok}")
if not inputs_ok:
    failed.append("score_visit inputs")
for f in failed:
    print("FAILED:", f)
sys.exit(1 if failed else 0)
