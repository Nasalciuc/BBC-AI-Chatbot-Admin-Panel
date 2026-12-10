"""ONNX through gen3_onnx.py vs LightGBM, on real test rows. Usage: python -I tests/test_python.py"""
import hashlib
import json
import math
import os
import sys
import tarfile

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

# Each model's lightgbm_sha256 names the LightGBM text model it was converted from: the one in gen3/models/lightgbm.tar.gz,
# whose manifest gen3/models/models.json says the same. make_fixture.py takes test rows only from that model.
G = os.path.dirname(B)
with tarfile.open(os.path.join(G, "models", "lightgbm.tar.gz"), "r:gz") as tf:
    shipped = {m.name[:-len(".txt")]: hashlib.sha256(tf.extractfile(m).read()).hexdigest()
               for m in tf.getmembers() if m.isfile() and m.name.endswith(".txt")}
for path in (os.path.join(B, "models.json"), os.path.join(G, "models", "models.json")):
    pinned = {n: m.get("lightgbm_sha256") for n, m in json.load(open(path))["models"].items()}
    if set(shipped) != EXPECTED or pinned != shipped:
        failed.append(f"{os.path.relpath(path, G)}: lightgbm_sha256 is not that of lightgbm.tar.gz for "
                      f"{sorted(n for n in EXPECTED | set(pinned) if pinned.get(n) != shipped.get(n))}")
print(f"lightgbm_sha256 of both manifests is that of lightgbm.tar.gz: {not any('lightgbm_sha256' in f for f in failed)}")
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
             # a first visit has no earlier visit: no contact before it and no gap; a returning one has no negative gap
             and refused(15, SEQ, STATIC, {"visit_no": 1, "prior_contact": 1})
             and refused(15, SEQ, STATIC, {"visit_no": 1, "prior_contact": 0, "prev_gap_h": 24})
             and refused(15, SEQ, STATIC, {"visit_no": 2, "prior_contact": 0, "prev_gap_h": -1})
             and full.score_visit(15, SEQ, STATIC, {"visit_no": 2, "prior_contact": 0, "prev_gap_h": 0})["eligible"] is True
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

# A visit with a contact by the scoring moment is not scored, by either kind of model, at t itself too; a contact after
# t is none yet at t, and a visit without one is scored (CodeRabbit #321)
START = {"start_unix": 1796585132}
contact_ok = (site.score_visit(15, "V:0 q:4.1 D:9.8", START) == {"model": "live_safe_t15", "eligible": False, "p": None}
              and site.score_visit(15, "V:0 O:15", START) == {"model": "live_safe_t15", "eligible": False, "p": None}
              and full.score_visit(15, "V:0 U:3.2", STATIC, FIRST) == {"model": "full_t15", "eligible": False, "p": None}
              and site.score_visit(15, "V:0 q:4.1 D:15.1", START)["eligible"] is True
              and isinstance(site.score_visit(15, SEQ, START)["p"], float))
print(f"a visit with a contact by t is not scored, one without is: {contact_ok}")
if not contact_ok:
    failed.append("score_visit after a contact")

# score_visit from end to end (features built from the sequence, the entry fields and the history) against the
# probability LightGBM gave for the same visit: tests/end_to_end.json, written by tests/make_end_to_end.py from the text
# models in gen3/models/lightgbm.tar.gz with the features of gen3_features.features_at, without ONNX or gen3_onnx.encode.
# Each case names the sha256 of the model that gave it, which must be the one the archive holds: after a retrain an old
# file is refused here, not compared with the old run's probabilities (CodeRabbit #321). Both kinds of model at 15 s,
# and a moment other than 15 s with a code between the two, which a score_visit that read the codes at 15 s whatever
# its moment would miss (CodeRabbit #321)
E2E = json.load(open(os.path.join(B, "tests", "end_to_end.json")))
moments = [(c["variant"], c["t"]) for c in E2E["cases"]]
end_to_end = ("full", 15) in moments and ("live_safe", 15) in moments and any(t != 15 for _, t in moments)
if not end_to_end:
    print(f"end_to_end.json holds {moments}: both kinds of model at 15 s and another moment are needed")
for c in E2E["cases"]:
    name = f"{c['variant']}_t{c['t']}"
    if c["lightgbm_sha256"] != shipped.get(name):
        print(f"end_to_end.json {name}: written from another LightGBM model than lightgbm.tar.gz holds; run "
              "tests/make_end_to_end.py")
        end_to_end = False
        continue
    r = scorers[c["variant"]].score_visit(c["t"], c["sequence"], E2E["visit"], c["history"])
    ok = r["model"] == name and r["eligible"] is True and abs(r["p"] - c["p_lightgbm"]) < 1e-6
    print(f"score_visit {name}: p {r['p']:.7f}, LightGBM {c['p_lightgbm']:.7f}: {ok}")
    end_to_end = end_to_end and ok
if not end_to_end:
    failed.append("score_visit against LightGBM")

# tests/make_fixture.py keeps of a model's test rows those with no value that looks like personal data, the model
# listing the value or not, also encoded more than once; writes an unlisted value as missing and a listed plain one as
# it is; and stops before writing when a model is left with no row, while a sample under 300 rows is fine
# (CodeRabbit #321)
sys.path.insert(0, os.path.join(B, "tests"))
from make_fixture import fixture_rows, require_rows  # noqa: E402

LISTED = {"src": {"google", "traveler%2540example.org", "jane.doe%40mail.com"}}
RECS = [{"src": "traveler%2540example.org", "n_V": 1}, {"src": "jane.doe%40mail.com", "n_V": 2},
        {"src": "google", "n_V": 3}, {"src": "unlisted-x", "n_V": 4}, {"src": float("nan"), "n_V": 5}]
kept, n_out = fixture_rows(RECS, [0.1, 0.2, 0.3, 0.4, 0.5], LISTED)


def stops(cases):
    try:
        require_rows(cases)
    except SystemExit as e:
        return str(e)
    return None


fixture_ok = (n_out == 2 and [r["features"]["src"] for r in kept] == ["google", None, None]
              and [r["p_lightgbm"] for r in kept] == [0.3, 0.4, 0.5]
              and fixture_rows(RECS, [0.1, 0.2, 0.3, 0.4, 0.5], LISTED, limit=1)[0] == kept[:1]
              and fixture_rows(RECS[:2], [0.1, 0.2], LISTED) == ([], 2)
              and "live_safe_t0" in (stops({"live_safe_t0": [], "full_t0": kept[:1]}) or "")
              and "full_t0" not in (stops({"live_safe_t0": [], "full_t0": kept[:1]}) or "full_t0")
              and stops({"full_t0": kept[:1], "live_safe_t0": kept}) is None)
print(f"make_fixture.py leaves out rows with values that look like personal data, listed or not, and a model with no "
      f"row stops it: {fixture_ok}")
if not fixture_ok:
    failed.append("make_fixture.py rows")
for f in failed:
    print("FAILED:", f)
sys.exit(1 if failed else 0)
