"""ONNX through gen3_onnx.py vs LightGBM, on real test rows. Usage: python -I tests/test_python.py"""
import json
import os
import sys

B = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, B)
from gen3_onnx import Gen3Onnx  # noqa: E402

cases = json.load(open(os.path.join(B, "tests", "fixture.json")))
worst = 0.0
for variant in ("live_safe", "full"):
    scorer = Gen3Onnx(B, variant)
    for t, m in scorer.models.items():
        rows = cases[m["name"]]
        d = max(abs(scorer.predict(t, r["features"]) - r["p_lightgbm"]) for r in rows)
        worst = max(worst, d)
        print(f"{m['name']:15s} rows {len(rows):3d}  max |ONNX - LightGBM| {d:.1e}")
print(f"worst {worst:.1e}")
sys.exit(0 if worst < 1e-5 else 1)
