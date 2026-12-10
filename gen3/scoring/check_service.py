"""The scoring service as Railway runs it, against the Python reference (gen3/onnx/gen3_onnx.py).

Usage: python -I gen3/scoring/check_service.py <service url>      (the service started from gen3/scoring, e.g. on :3999)

1. The service's copies are the repository's: gen3_tracker.js, gen3_onnx.js and the five site models byte for byte, and
   its models/models.json says what gen3/onnx/models.json says of them (version, vocabulary, features, categories).
   The service folder stays whole so that Railway can build it alone; this keeps its copies from drifting.
2. /health names the five site models and the same version.
3. Every parity visit (gen3/parity, 31 visits of 4-7 Dec) at 0, 15, 30, 60 and 120 s gets from the service the
   eligibility and the score the Python reference gives, to float32 precision.
"""
import json
import os
import sys
import urllib.request
from dataclasses import asdict

SCORING = os.path.dirname(os.path.abspath(__file__))
GEN3 = os.path.dirname(SCORING)
sys.path.insert(0, GEN3)
sys.path.insert(0, os.path.join(GEN3, "tests"))
sys.path.insert(0, os.path.join(GEN3, "onnx"))
from gen3_features import Visit, tokens_to_string  # noqa: E402
from gen3_onnx import Gen3Onnx  # noqa: E402
from parity_data import load_v2_visits  # noqa: E402

MOMENTS = (0, 15, 30, 60, 120)
URL = sys.argv[1].rstrip("/")
failed = []


def same_bytes(a, b):
    with open(a, "rb") as fa, open(b, "rb") as fb:
        if fa.read() != fb.read():
            failed.append(f"{os.path.relpath(b, GEN3)} is not {os.path.relpath(a, GEN3)}")


same_bytes(os.path.join(GEN3, "gen3_tracker.js"), os.path.join(SCORING, "gen3_tracker.js"))
same_bytes(os.path.join(GEN3, "onnx", "gen3_onnx.js"), os.path.join(SCORING, "gen3_onnx.js"))
for t in MOMENTS:
    same_bytes(os.path.join(GEN3, "onnx", "site", f"live_safe_t{t}.onnx"),
               os.path.join(SCORING, "models", f"live_safe_t{t}.onnx"))
repo = json.load(open(os.path.join(GEN3, "onnx", "models.json"), encoding="utf-8"))
service = json.load(open(os.path.join(SCORING, "models", "models.json"), encoding="utf-8"))
for key in ("version", "vocab"):
    if repo[key] != service[key]:
        failed.append(f"models.json: {key} differs")
for name, m in service["models"].items():
    for key in ("moment_s", "features", "categorical"):
        if repo["models"].get(name, {}).get(key) != m.get(key):
            failed.append(f"models.json: {name}.{key} differs")


def call(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(URL + path, data=data, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


health = call("/health")
if sorted(health["models"]) != sorted(f"live_safe_t{t}" for t in MOMENTS) or health["version"] != repo["version"]:
    failed.append(f"/health: {health}")

scorer = Gen3Onnx(os.path.join(GEN3, "onnx"))
scored = worst = 0
for v in load_v2_visits(os.path.join(GEN3, "parity")):
    visit = Visit()
    for e in v["events"]:
        visit.add(e["uuid"], e["event"], e["props"], e["chain"])
    seq, static = tokens_to_string(visit.tokens()), asdict(visit.static())
    for t in MOMENTS:
        want = scorer.score_visit(t, seq, static)
        got = call("/score", {"t": t, "seq": seq, "static": static})
        if got["model"] != want["model"] or got["eligible"] != want["eligible"]:
            failed.append(f"{v['visit_key']} at {t} s: service {got}, Python {want}")
        elif want["eligible"]:
            scored += 1
            worst = max(worst, abs(got["p"] - want["p"]))
if worst > 1e-6:
    failed.append(f"largest score difference {worst:.1e}")
print(f"copies and models.json checked; {scored} scores of 31 parity visits, largest difference {worst:.1e}")
for f in failed:
    print("FAILED:", f)
sys.exit(1 if failed else 0)
