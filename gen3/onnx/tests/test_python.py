"""ONNX through gen3_onnx.py vs LightGBM, on real test rows. Usage: python -I tests/test_python.py"""
import ast
import contextlib
import gc
import gzip
import hashlib
import io
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone

B = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, B)
sys.path.insert(0, os.path.dirname(B))   # gen3/, for gen3_features
from gen3_features import Visit, VisitStatic, kept_tokens, parse_sequence, static_features  # noqa: E402
from gen3_onnx import Gen3Onnx, encode, sequence_at  # noqa: E402
import gen3_onnx  # noqa: E402

# The ten models the bundle must hold, named here rather than read from the models.json under test.
EXPECTED = {f"{variant}_t{t}" for variant in ("live_safe", "full") for t in (0, 15, 30, 60, 120)}
# fixture.json read once, as bytes: its rows are parsed from them, and the digest end_to_end.json is checked against
# (pair_problem) is theirs, never a second read's, which a publication between the two could have replaced (CodeRabbit
# #321). A bundle without it is reported so, with the step that makes it, before anything is read: the open's
# FileNotFoundError stopped the runner before its own word on it (CodeRabbit #321)
try:
    with open(os.path.join(B, "tests", "fixture.json"), "rb") as fixture_file:
        FIXTURE_BYTES = fixture_file.read()
except FileNotFoundError:
    print("FAILED: no fixture.json beside end_to_end.json: make both from the training run the bundle was converted "
          "from (python -I tests/make_fixture.py <run dir>, onnx/README.md)")
    sys.exit(1)
cases = json.loads(FIXTURE_BYTES)
failed = []
worst = 0.0
scorers = {variant: Gen3Onnx(B, variant) for variant in ("live_safe", "full")}
loaded = {m["name"] for s in scorers.values() for m in s.models.values()}
if loaded != EXPECTED:
    failed.append(f"models: missing {sorted(EXPECTED - loaded)}, unexpected {sorted(loaded - EXPECTED)}")

# Each model's lightgbm_sha256 names the LightGBM text model it was converted from: the one in gen3/models/lightgbm.tar.gz,
# whose manifest gen3/models/models.json says the same. make_fixture.py takes test rows only from that model.
G = os.path.dirname(B)
sys.path.insert(0, os.path.join(B, "tests"))
import make_end_to_end  # noqa: E402

# read as make_end_to_end.py reads it, a name held twice refused (archive_texts) (CodeRabbit #321). It is read once: the
# checks below that need its texts take them from this read, and are skipped when it failed, reported here once, so a
# second read never stops the run before its report (CodeRabbit #321)
# A read that fails in another way is reported so too: no archive (OSError), or one that is no tar archive
# (tarfile.TarError), which stopped the run before its report (CodeRabbit #321)
try:
    SHIPPED_TEXTS = make_end_to_end.archive_texts(os.path.join(G, "models", "lightgbm.tar.gz"))
except (ValueError, OSError, tarfile.TarError) as e:
    SHIPPED_TEXTS = None
    failed.append(f"lightgbm.tar.gz: {e}")
shipped = {name: hashlib.sha256(text).hexdigest() for name, text in (SHIPPED_TEXTS or {}).items()}


def pin_mismatch(pinned, archive):
    """The models a manifest's pins (`pinned`) and the archive's (`archive`, each name's sha256) disagree on, sorted:
    one of the ten either lacks, or whose pins differ, and every name past the ten either holds, a model the archive
    alone holds among them (spare_t15 beside the ten), which the report left out, giving "for []" (CodeRabbit #321)."""
    return sorted(n for n in EXPECTED | set(pinned) | set(archive)
                  if n not in EXPECTED or n not in pinned or n not in archive or pinned[n] != archive[n])


for path in (os.path.join(B, "models.json"), os.path.join(G, "models", "models.json")):
    pinned = {n: m.get("lightgbm_sha256") for n, m in json.load(open(path))["models"].items()}
    if SHIPPED_TEXTS is not None and (set(shipped) != EXPECTED or pinned != shipped):
        failed.append(f"{os.path.relpath(path, G)}: lightgbm_sha256 is not that of lightgbm.tar.gz for "
                      f"{pin_mismatch(pinned, shipped)}")
# the report checked: the ten alike name none; a model the archive alone holds, one the manifest or both lack, one
# pinned otherwise, and one past the ten both hold alike, are each named (CodeRabbit #321)
TEN = {n: hashlib.sha256(n.encode()).hexdigest() for n in EXPECTED}
WITHOUT_FULL_T0 = {n: x for n, x in TEN.items() if n != "full_t0"}
pin_report_ok = (pin_mismatch(TEN, TEN) == [] and pin_mismatch(TEN, dict(TEN, spare_t15="0" * 64)) == ["spare_t15"]
                 and pin_mismatch(WITHOUT_FULL_T0, TEN) == ["full_t0"]
                 and pin_mismatch(WITHOUT_FULL_T0, WITHOUT_FULL_T0) == ["full_t0"]
                 and pin_mismatch(dict(TEN, full_t0="0" * 64), TEN) == ["full_t0"]
                 and pin_mismatch(dict(TEN, spare_t15="0" * 64), dict(TEN, spare_t15="0" * 64)) == ["spare_t15"])
if not pin_report_ok:
    failed.append("the pins' report names the wrong models")
# the comparison's verdict, never a match it did not make: with the archive unread it was skipped, and says so; the
# read's failure is reported above (CodeRabbit #321)
PINS_SAID = ("skipped: lightgbm.tar.gz could not be read" if SHIPPED_TEXTS is None
             else str(not any("lightgbm_sha256" in f for f in failed)))
print(f"lightgbm_sha256 of both manifests is that of lightgbm.tar.gz: {PINS_SAID}")
print(f"the models a mismatch of the pins is reported for, those the archive alone holds among them: {pin_report_ok}")
import make_fixture  # noqa: E402


def fixture_pins_problem(fixture, archive_pins):
    """Why fixture.json (`fixture`, as read) is not the archive's models' rows (`archive_pins`, each model's sha256), or
    None: it names the LightGBM model each model's rows were scored with (make_fixture.PINS), and each must be the
    archive's. A model changed since whose probabilities on the sampled rows stayed within 1e-5 passed with rows of the
    model before it (CodeRabbit #321)."""
    named = fixture.get(make_fixture.PINS) if isinstance(fixture, dict) else None
    if not isinstance(named, dict):
        return "fixture.json names no LightGBM model its rows were scored with: run tests/make_fixture.py"
    # the names as well as the pins: a name the archive has not, its pin null, passed, as get() gave None for both
    # (CodeRabbit #321)
    other = sorted(n for n in EXPECTED | set(named) | set(archive_pins)
                   if n not in named or n not in archive_pins or named[n] != archive_pins[n])
    return (f"fixture.json's rows of {other} were scored with other LightGBM models than lightgbm.tar.gz holds: run "
            "tests/make_fixture.py") if other else None


# ... checked before the rows are compared, and the check checked: ten pins pass, one model's pin changed is named, and
# a fixture that names none is refused (CodeRabbit #321). The check's own cases are of ten made-up pins (TEN), the
# archive's comparison alone of the archive's: an archive without full_t0 failed the cases too, as their supposedly
# right input, beside the archive's own report (CodeRabbit #321, round 45)
if SHIPPED_TEXTS is not None:
    FIXTURE_PINS = fixture_pins_problem(cases, shipped)
    if FIXTURE_PINS:
        failed.append(FIXTURE_PINS)
pins_checked = (fixture_pins_problem({make_fixture.PINS: dict(TEN)}, TEN) is None
                and "['live_safe_t120']" in (fixture_pins_problem(
                    {make_fixture.PINS: dict(TEN, live_safe_t120="0" * 64)}, TEN) or "")
                and "names no LightGBM model" in (fixture_pins_problem({}, TEN) or "")
                # ... and a name of no model of the archive, its pin null, beside the ten right ones (CodeRabbit #321)
                and "['retired_t15']" in (fixture_pins_problem({make_fixture.PINS: dict(TEN, retired_t15=None)}, TEN)
                                          or "")
                # ... and one model the archive lacks is named, the fixture's pins whole (CodeRabbit #321, round 45)
                and "['full_t0']" in (fixture_pins_problem({make_fixture.PINS: dict(TEN)},
                                                           {n: v for n, v in TEN.items() if n != "full_t0"}) or ""))
if not pins_checked:
    failed.append("fixture.json's pins: the check of them failed its own cases")
print(f"fixture.json's rows scored with the archive's LightGBM models: "
      f"{FIXTURE_PINS is None if SHIPPED_TEXTS is not None else 'not compared (no archive)'}, the check checked: "
      f"{pins_checked}")
# ... and built with the bundle's vocabulary, models.json's lists its features come from (make_fixture.py names them,
# make_end_to_end.vocab_sha256): rows of other lists passed while their models' pins matched (CodeRabbit #321)
BUNDLE_VOCAB = json.load(open(os.path.join(B, "models.json"), encoding="utf-8")).get("vocab")
FIXTURE_VOCAB_OK = (isinstance(cases, dict)
                    and cases.get(make_end_to_end.FIXTURE_VOCAB) == make_end_to_end.vocab_sha256(BUNDLE_VOCAB))
if not FIXTURE_VOCAB_OK:
    failed.append("fixture.json was built with other lists than models.json's vocabulary: run tests/make_fixture.py")
print(f"fixture.json's rows built with models.json's vocabulary: {FIXTURE_VOCAB_OK}")
# ... and laid out for models.json's inputs, model by model: each model's features and the levels of each categorical
# one, in order (make_end_to_end.layout_sha256): a manifest that lost viewport_width from a model, its pins and lists
# the same, passed beside rows laid out with it (CodeRabbit #321, round 48). Each model of models.json: one it lacks
# is the inventory's to report (models, below)
BUNDLE_MODELS = json.load(open(os.path.join(B, "models.json"), encoding="utf-8")).get("models") or {}


def laid_out_for(fixture, models):
    """Whether fixture.json (`fixture`, as read) names, for each model of `models`, the layout it has
    (layout_sha256)."""
    named = fixture.get(make_end_to_end.FIXTURE_LAYOUT) if isinstance(fixture, dict) else None
    return (isinstance(named, dict) and bool(models)
            and all(named.get(n) == make_end_to_end.layout_sha256(m) for n, m in models.items()))


FIXTURE_LAYOUT_OK = laid_out_for(cases, BUNDLE_MODELS)
# ... the check checked: a model's features one fewer, or a level of its categories moved, and a fixture that names
# none, fail it; a layout of a model the manifest lacks is the inventory's (CodeRabbit #321, round 48)
LAYOUTS = {"m": {"features": ["device", "viewport_width"], "categorical": {"device": ["Desktop", "Mobile"]}}}
NAMED = {make_end_to_end.FIXTURE_LAYOUT: {"m": make_end_to_end.layout_sha256(LAYOUTS["m"]), "gone": "0" * 64}}
layout_checked = (laid_out_for(NAMED, LAYOUTS) and not laid_out_for({}, LAYOUTS) and not laid_out_for(NAMED, {})
                  and not laid_out_for(NAMED, {"m": dict(LAYOUTS["m"], features=["device"])})
                  and not laid_out_for(NAMED, {"m": dict(LAYOUTS["m"], categorical={"device": ["Mobile", "Desktop"]})})
                  and not laid_out_for(NAMED, dict(LAYOUTS, other=LAYOUTS["m"])))
FIXTURE_LAYOUT_OK = FIXTURE_LAYOUT_OK and layout_checked
if not FIXTURE_LAYOUT_OK:
    failed.append("fixture.json was laid out for other inputs than models.json's: run tests/make_fixture.py")
print(f"fixture.json's rows laid out for models.json's inputs: {FIXTURE_LAYOUT_OK}")
for variant, scorer in scorers.items():   # score_visit(t) picks by moment_s: each moment must hold its own model
    wrong = {t: m["name"] for t, m in scorer.models.items() if m["name"] != f"{variant}_t{t}"}
    if wrong or set(scorer.models) != {0, 15, 30, 60, 120}:
        failed.append(f"{variant}: moments {sorted(scorer.models)}, models at the wrong moment {wrong}")
def finite_number(x):
    """Whether `x`, as JSON gave it, is a finite number: not a bool, not text, not NaN or infinite, nor an integer no
    float holds (10**400, which json reads as an int: math.isfinite raised OverflowError, and the run stopped before
    the report of its model) (CodeRabbit #321)."""
    if not isinstance(x, (int, float)) or isinstance(x, bool):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:   # noqa: silent — an integer no float holds is no finite reference: the answer, False
        return False


def reference_of(x):
    """Whether `x` is a LightGBM probability: a finite number (finite_number) from 0 to 1, 0 and 1 themselves too. One
    outside, 1.000001 say, came within the tolerance of a model's 1, and the row passed against no probability
    (CodeRabbit #321, round 48)."""
    return finite_number(x) and 0 <= x <= 1


def rows_compared(scorer, t, name, rows):
    """(the failures of one model's fixture rows, the largest |ONNX - LightGBM| of the rest; None when none was
    compared). A row whose reference is no finite number ("0.43" as text) is reported, with its model and its place, and
    not compared: subtracting it stopped the run on a TypeError before every other check, where the JS runner reports
    it (CodeRabbit #321). So is a row whose model output is no probability (gen3_onnx.NotAProbability): the first such
    row stopped the run before the report of its model and of every model after it, where the JS runner reports the
    row and goes on (CodeRabbit #321, round 46). Any other error of a row stops the run, as before, to be read."""
    out = []
    bad = [i for i, r in enumerate(rows) if not reference_of(r.get("p_lightgbm"))]
    if bad:
        out.append(f"{name}: {len(bad)} fixture rows hold no LightGBM probability from 0 to 1 (rows {bad[:5]})")
    diffs, refused = [], []
    for i, r in enumerate(rows):
        if i in bad:
            continue
        try:
            diffs.append(abs(scorer.predict(t, r["features"]) - r["p_lightgbm"]))
        except gen3_onnx.NotAProbability as e:   # noqa: silent — the row is reported below, with the first message
            refused.append((i, str(e)))
    if refused:
        out.append(f"{name}: {len(refused)} rows whose model output is no probability (rows "
                   f"{[i for i, _ in refused][:5]}): {refused[0][1]}")
    not_finite = sum(1 for d in diffs if not math.isfinite(d))
    if not_finite:
        out.append(f"{name}: {not_finite} predictions are not finite")
    return out, (max(diffs) if diffs and not not_finite else None)


for scorer in scorers.values():
    for t, m in scorer.models.items():
        rows = cases.get(m["name"]) or []
        if not rows:
            failed.append(f"{m['name']}: no fixture rows")
            continue
        problems, d = rows_compared(scorer, t, m["name"], rows)
        failed.extend(problems)
        if d is None:
            continue
        worst = max(worst, d)
        print(f"{m['name']:15s} rows {len(rows):3d}  max |ONNX - LightGBM| {d:.1e}")
print(f"worst {worst:.1e}")
if worst >= 1e-5:
    failed.append(f"largest difference {worst:.1e}")
# ... the check checked on two copies of the first live_safe_t15 row with a reference, whatever the number of rows:
# the first copy's reference written as text, or as an integer no float holds, is reported, with its model and its
# place, and the other copy compared as before; no TypeError or OverflowError stops the run (CodeRabbit #321). A copy,
# not the rest of the rows: a fixture of one row left nothing to compare, and the check failed a run whose parity held
# (CodeRabbit #321)
def reference_control(scorer, rows):
    """Whether the check above reports a reference written as text, "0.43", or as an integer no float holds, on two
    copies of the first of `rows` whose reference is a finite number, and compares the other copy. False, not a
    KeyError, for rows none of which has one: the text was the first row's own reference written so, and a first row
    without one stopped the run before its report (CodeRabbit #321)."""
    good = [r for r in rows if reference_of(r.get("p_lightgbm"))][:1]
    ok = bool(good)
    # ... and one outside 0 to 1, a millionth above 1 or below 0 (CodeRabbit #321, round 48)
    for odd_reference in ("0.43", 10**400, 1.000001, -0.000001) if good else ():
        texted = [dict(good[0]) for _ in range(2)]
        texted[0]["p_lightgbm"] = odd_reference
        text_problems, text_worst = rows_compared(scorer, 15, "live_safe_t15", texted)
        ok = (ok and text_problems == ["live_safe_t15: 1 fixture rows hold no LightGBM probability from 0 to 1 "
                                       "(rows [0])"]
              and text_worst is not None and text_worst < 1e-5)
    return ok


# ... and a row whose model output is no probability is reported with its model and its place, and the other rows
# compared, while an error of another kind stops the run as before (CodeRabbit #321, round 46): a stand-in scorer
class _Refuses:
    """A scorer whose prediction for a row of `refused` is no probability, and for one of `fails` another error."""
    def __init__(self, refused=(), fails=()):
        self.refused, self.fails = refused, fails

    def predict(self, t, features):
        if features["row"] in self.refused:
            raise gen3_onnx.NotAProbability("live_safe_t15: the model gave nan for a contact, "
                                            "no probability from 0 to 1")
        if features["row"] in self.fails:
            raise ValueError("an input the model cannot take")
        return 0.25


THREE = [{"features": {"row": i}, "p_lightgbm": 0.25} for i in range(3)]
try:
    rows_compared(_Refuses(fails=(1,)), 15, "live_safe_t15", THREE)
    other_said = ""
except ValueError as e:   # noqa: silent — the error that stops the run is the answer the check compares
    other_said = str(e)
refused_ok = (rows_compared(_Refuses(refused=(0, 2)), 15, "live_safe_t15", THREE)
              == (["live_safe_t15: 2 rows whose model output is no probability (rows [0, 2]): live_safe_t15: the model "
                   "gave nan for a contact, no probability from 0 to 1"], 0.0)
              and rows_compared(_Refuses(), 15, "live_safe_t15", THREE) == ([], 0.0)
              and other_said == "an input the model cannot take"
              and issubclass(gen3_onnx.NotAProbability, ValueError))
# ... the error probability_of gives, for a NaN and for an output of another shape
for out in ([[0.5, float("nan")]], [[0.5, 0.5, 0.0]]):
    try:
        gen3_onnx.probability_of("live_safe_t15", out)
        refused_ok = False
    except gen3_onnx.NotAProbability:   # noqa: silent — the error of its own is the answer
        pass
print(f"a fixture row whose model output is no probability reported with its model, the other rows compared: "
      f"{refused_ok}")
if not refused_ok:
    failed.append("a row whose model output is no probability: not reported, or the rest not compared")

if cases.get("live_safe_t15") and 15 in scorers["live_safe"].models:
    text_ok = [finite_number(x) for x in (0.43, 1, 0, 10**400, True, "0.43", float("nan"), float("inf"), None)] == [
        True, True, True, False, False, False, False, False, False]
    text_ok = text_ok and [reference_of(x) for x in (0, 1, 0.0, 1.0, 0.43, 1.000001, -0.000001, 2, "0.5")] == [
        True, True, True, True, True, False, False, False, False]
    sampled = cases["live_safe_t15"]
    # ... and a first row without a reference leaves the control to the next one with one, and rows none of which has
    # one fail it, reported (CodeRabbit #321)
    unreferenced = {k: v for k, v in sampled[0].items() if k != "p_lightgbm"}
    text_ok = (text_ok and reference_control(scorers["live_safe"], sampled)
               and reference_control(scorers["live_safe"], [unreferenced] + sampled)
               and not reference_control(scorers["live_safe"], [unreferenced, dict(unreferenced, p_lightgbm="0.4")]))
else:
    text_ok = False
print(f"a fixture row whose LightGBM probability is text, an integer no float holds, or out of 0 to 1, reported with "
      f"its model, a good copy of it compared: {text_ok}")
if not text_ok:
    failed.append("a fixture row's LightGBM probability as text: not reported, or the rest not compared")

# The offline models refuse to guess the visitor's history, country and channel type; the site models need none.
STATIC = {"start_unix": 1796585132, "landing_path": "/", "device": "Desktop", "os": "Windows", "browser": "Chrome",
          "viewport_width": 1920, "country": "US", "channel_type": "Direct"}
full, site = scorers["full"], scorers["live_safe"]

# The checks of the encoder and of score_visit at 15 s, run when the bundle holds both 15 s models: a bundle
# without one is reported (models, above) and these are skipped, so the checks after them still run and report;
# site.models[15] stopped the run on a KeyError before its report (CodeRabbit #321)
def checks_at_15():
    # A number the float32 input cannot hold is missing, as in gen3_onnx.js: a width of 1e39 or of infinity, either sign, an
    # int too large for a float; a width it holds is kept, the largest float32 among them (CodeRabbit #321)
    one = site.models[15]
    at = one["features"].index("viewport_width")


    def width_in(w):
        return float(encode({"viewport_width": w}, one)[0, at])


    range_ok = (all(math.isnan(width_in(w)) for w in (1e39, -1e39, math.inf, -math.inf, 10**400, None))
                and width_in(390) == 390 and width_in(3.4028234663852886e38) == 3.4028234663852886e38)
    print(f"a number the float32 input cannot hold is missing, one it holds is kept: {range_ok}")
    if not range_ok:
        failed.append("encode: numbers beyond float32")
    # An empty or blank string is a missing number, as in gen3_onnx.js (where Number() would give 0), and so is one that
    # reads as no number, NaN rather than a ValueError; 0 and "390" are kept. A category that is no string (a list) is an
    # unknown one, NaN rather than a TypeError; "Mobile" keeps its index, an unknown string is NaN (CodeRabbit #321)
    dev = one["features"].index("device")


    def device_in(d):
        return float(encode({"device": d}, one)[0, dev])


    try:
        blank_ok = (all(math.isnan(width_in(w)) for w in ("", " ", "\t", "abc", [390]))
                    and width_in(0) == 0 and width_in("390") == 390 and width_in(" 390 ") == 390 and width_in(True) == 1)
        category_ok = (math.isnan(device_in(["Mobile"])) and math.isnan(device_in(1)) and math.isnan(device_in("Phone"))
                       and device_in("Mobile") == one["categorical"]["device"].index("Mobile"))
    except (TypeError, ValueError) as e:
        blank_ok = category_ok = False
        print(f"encode raised {e!r}")
    print(f"a blank or unreadable number is missing, 0 and '390' are kept: {blank_ok}; "
          f"a category that is no string is unknown: {category_ok}")
    if not (blank_ok and category_ok):
        failed.append("encode: blank numbers or categories that are no strings")
    # One grammar for a number written as a string, the cases test_js.js reads too (number_strings.json): "0x186",
    # "Infinity" and "3_90" among them, which float() and Number() each read in a way of their own (CodeRabbit #321)
    with open(os.path.join(B, "tests", "number_strings.json"), encoding="utf-8") as fh:
        STRINGS = json.load(fh)["cases"]
    grammar_bad = [(text, want, width_in(text)) for text, want in STRINGS
                   if (not math.isnan(width_in(text)) if want is None else width_in(text) != want)]
    grammar_ok = bool(STRINGS) and not grammar_bad
    print(f"one grammar for a number written as a string, {len(STRINGS)} cases: {grammar_ok}"
          + (f" {grammar_bad}" if grammar_bad else ""))
    if not grammar_ok:
        failed.append("encode: the grammar of a number written as a string")


    # The same grammar for the width in a visit's static fields, which score_visit reads through
    # gen3_features.static_features before the encoder: the same cases give the same number there, "3_90" no width (float()
    # read it as 390, where the JavaScript scorer had none) and "0x186" no width either (float() stopped on it), as
    # gen3_tracker.js staticFeatures reads them (test_js_vs_python.js). And score_visit scores "3_90" as no width, "390" as
    # 390 (CodeRabbit #321).
    def static_width(text):
        try:
            return static_features(VisitStatic(start_unix=1796585132, viewport_width=text))["viewport_width"]
        except (TypeError, ValueError) as e:
            return repr(e)


    def same(got, want):
        return isinstance(got, float) and (math.isnan(got) if want is None else got == want)


    def static_in(text):
        """The model's input for the width the static fields read `text` as: its number through the encoder, which
        takes none that float32 cannot hold ("1e39"); an error, as it is."""
        w = static_width(text)
        return width_in(w) if isinstance(w, float) else w


    static_bad = [(text, want, static_in(text)) for text, want in STRINGS if not same(static_in(text), want)]
    # each a score, eligible with a probability, before two are compared: two refusals (p None both) would compare equal
    # (CodeRabbit #321)
    scored = {w: site.score_visit(15, "V:0 q:4.1", dict(STATIC, viewport_width=w)) for w in ("3_90", None, "390", 390)}
    p_of = {w: r["p"] for w, r in scored.items()}
    static_ok = (bool(STRINGS) and not static_bad
                 and all(r["eligible"] is True and isinstance(r["p"], float) and math.isfinite(r["p"]) for r in scored.values())
                 and p_of["3_90"] == p_of[None] and p_of["390"] == p_of[390])
    print(f"the same grammar for the width of the static fields, {len(STRINGS)} cases, and score_visit of '3_90' as of no "
          f"width: {static_ok}" + (f" {static_bad}" if static_bad else ""))
    if not static_ok:
        failed.append("static_features: the grammar of a width written as a string")


    # ... and so does the width a visit keeps from its start event (Visit.static, the export's events), cut to whole
    # pixels: the model's input for each case is the shared one cut, "0x186" and "3_90" no width there either, where float()
    # stopped on the first and read the second as 390; tests/test_js_vs_python.js checks gen3_tracker.js staticOf() the
    # same (CodeRabbit #321)
    def captured_in(text):
        """The model's input for the width a visit keeps when its start event carries `text`: an error, as it is."""
        x = Visit()
        x.add("019c0d2e-0000-7000-8000-000000000000", "$pageview",
              {"$host": "buybusinessclass.com", "$viewport_width": text})
        try:
            vw = x.static().viewport_width
        except (TypeError, ValueError, OverflowError) as e:
            return repr(e)
        return width_in(vw)   # None: missing, NaN


    captured_bad = [(text, want, captured_in(text)) for text, want in STRINGS
                    if not same(captured_in(text), None if want is None else float(math.trunc(want)))]
    captured_ok = (bool(STRINGS) and not captured_bad and same(captured_in("0x186"), None)
                   and same(captured_in("3_90"), None) and same(captured_in(" 390.9 "), 390.0))
    print(f"the same grammar for the width a visit keeps from its start event, {len(STRINGS)} cases: {captured_ok}"
          + (f" {captured_bad}" if captured_bad else ""))
    if not captured_ok:
        failed.append("Visit.static: the grammar of a width written as a string")


    def refused(*args):
        try:
            full.score_visit(*args)
        except ValueError:
            return True
        return False

    def refused_by(scorer, *args):
        try:
            scorer.score_visit(*args)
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
                 # a number the model's float32 input cannot hold is refused as the others are, with a ValueError, not an
                 # OverflowError: an int too large for a float, infinity, or beyond float32; a large one it holds is scored
                 # (CodeRabbit #321)
                 and refused(15, SEQ, STATIC, {"visit_no": 2, "prior_contact": 0, "prev_gap_h": 10**400})
                 and refused(15, SEQ, STATIC, {"visit_no": 2, "prior_contact": 0, "prev_gap_h": float("inf")})
                 and refused(15, SEQ, STATIC, {"visit_no": 2, "prior_contact": 0, "prev_gap_h": 1e39})
                 and refused(15, SEQ, STATIC, {"visit_no": 10**400, "prior_contact": 0, "prev_gap_h": 1})
                 # prior_contact a real number: a complex one equal to 0 or 1 is refused with the same ValueError, where
                 # float() would raise a TypeError (CodeRabbit #321)
                 and refused(15, SEQ, STATIC, {"visit_no": 1, "prior_contact": 0j})
                 and refused(15, SEQ, STATIC, {"visit_no": 2, "prior_contact": 1 + 0j, "prev_gap_h": 1})
                 and full.score_visit(15, SEQ, STATIC,
                                      {"visit_no": 2, "prior_contact": 1.0, "prev_gap_h": 1})["eligible"] is True
                 and full.score_visit(15, SEQ, STATIC, {"visit_no": 2, "prior_contact": 0, "prev_gap_h": 1e6})["eligible"] is True
                 and refused(15, SEQ, without["country"], FIRST) and refused(15, SEQ, without["channel_type"], FIRST)
                 and refused(15, SEQ, dict(STATIC, country=None), FIRST) and refused(15, SEQ, dict(STATIC, country=""), FIRST)
                 and refused(15, SEQ, dict(STATIC, channel_type=None), FIRST)
                 and full.score_visit(15, SEQ, dict(STATIC, country="unknown", channel_type=""), FIRST)["eligible"] is True
                 # the country in two capital letters, as training reads the export's: another spelling of "US" would score
                 # a US visit as another country's, and is refused; another country so written is scored (CodeRabbit #321)
                 and all(refused(15, SEQ, dict(STATIC, country=c), FIRST)
                         for c in (" US ", "us", "Us", "USA", "U.S.", "US\n"))
                 and full.score_visit(15, SEQ, dict(STATIC, country="GB"), FIRST)["eligible"] is True
                 and full.score_visit(15, SEQ, STATIC, FIRST)["eligible"] is True
                 and full.score_visit(15, SEQ, STATIC, {"visit_no": 3, "prior_contact": 1, "prev_gap_h": 26.5})["eligible"] is True
                 and site.score_visit(15, SEQ, {"start_unix": 1796585132})["eligible"] is True
                 # the entry fields read as text, utm_source and landing_path, are text or left out: None, a number or a
                 # list stopped the features with an AttributeError (CodeRabbit #321, round 39); '' and none are missing
                 and all(refused(15, SEQ, dict(STATIC, **{f: v}), FIRST)
                         for f in ("utm_source", "utm_campaign", "landing_path") for v in (None, 5, ["google"]))
                 # ... the campaign too, by the site models as well: a list there was read as "other" and scored
                 # (CodeRabbit #321, round 47). Control: a campaign as text, and '' as missing
                 and refused_by(site, 15, SEQ, {"start_unix": 1796585132, "utm_campaign": ["spring"]})
                 and site.score_visit(15, SEQ, {"start_unix": 1796585132, "utm_campaign": "spring"})["eligible"] is True
                 and full.score_visit(15, SEQ, dict(STATIC, utm_campaign=""), FIRST)["eligible"] is True
                 and full.score_visit(15, SEQ, dict(STATIC, utm_source="", landing_path=""), FIRST)["eligible"] is True
                 and site.score_visit(15, SEQ, {"start_unix": 1796585132, "landing_path": "/"})["eligible"] is True)
    # ... and a moment that is a real number, not a bool: False and 0j equal 0, and took the model of second 0, by
    # model_at, predict and score_visit alike (CodeRabbit #321, round 39). Controls: a moment the bundle has, as an int
    # and as a float, is one (a bundle without some model, made by the checks below, has the others)
    def moment_refused(call):
        try:
            call()
        except ValueError as e:
            return "a moment is a number of seconds" in str(e)
        return False

    inputs_ok = (inputs_ok and all(moment_refused(lambda t=t: full.model_at(t)) for t in (False, True, 0j, 15 + 0j))
                 and moment_refused(lambda: full.predict(False, {}))
                 and moment_refused(lambda: site.score_visit(False, SEQ, {"start_unix": 1796585132}))
                 and full.model_at(min(full.models))["moment_s"] == min(full.models)
                 and full.model_at(float(max(full.models)))["moment_s"] == max(full.models))


    # A history with a key VisitorHistory has not ("source_row") is refused with the ValueError of any refused input, by
    # either kind of model, not met as a TypeError; so is a history that is no dict. A first visit needs no prev_gap_h, and
    # a site model scores with a history it does not read. A variant the bundle has no model of ("ful") is refused when
    # the scorer is made, naming it, not met later as a KeyError of a moment the bundle scores (CodeRabbit #321)
    def site_refused(*args):
        try:
            site.score_visit(*args)
        except ValueError:
            return True
        return False


    def variant_refused(variant):
        try:
            Gen3Onnx(B, variant)
        except ValueError as e:
            return repr(variant) in str(e)
        return False


    # ... also when the unknown keys are of more than one type, both named; not the TypeError of sorting an int with a str
    # (CodeRabbit #321)
    def mixed_refused(scorer):
        try:
            scorer.score_visit(15, SEQ, STATIC, dict(FIRST, **{"source_row": 2}) | {7: 1})
        except ValueError as e:
            return "7" in str(e) and "'source_row'" in str(e)
        except TypeError:
            return False
        return False


    # A static without the visit's start, or with one no date can be made of, is refused with the ValueError of any refused
    # input, by either kind of model, also for a visit that is not eligible; a start of 0 is one (CodeRabbit #321). So is a
    # start whose date in US Eastern time, which the features read the hour and weekday of, falls before year 1: 0001-01-01
    # 00:00 UTC raised OverflowError there (CodeRabbit #321). A start taken is one scored: an eligible result with its
    # probability, never an exception the check counted as no refusal (CodeRabbit #321).
    YEAR_ONE = -62135596800   # 0001-01-01 00:00 UTC


    def start_scored(scorer, start):
        r = scorer.score_visit(15, SEQ, dict(STATIC, start_unix=start), FIRST)
        return r["eligible"] is True and isinstance(r["p"], float) and 0.0 <= r["p"] <= 1.0


    def start_refused(scorer, start, seq=SEQ):
        static = {k: v for k, v in STATIC.items() if k != "start_unix"}
        if start is not None:
            static["start_unix"] = start
        return static_refused(scorer, static, seq)


    def static_refused(scorer, static, seq=SEQ):
        try:
            scorer.score_visit(15, seq, static, FIRST)
        except ValueError:
            return True
        except (TypeError, OverflowError, AttributeError):
            return False
        return False


    # ... and no static at all (None, for a snapshot that is null), or one that is no dict, is refused so too, where reading
    # its start raised AttributeError; a dict with a start of 0 is scored (below) (CodeRabbit #321)
    statics_ok = all(static_refused(m, x) for m in (full, site) for x in (None, [("start_unix", 0)], "x"))
    starts_ok = statics_ok and (all(start_refused(m, s) for m in (full, site)
                                    for s in (None, "1796585132", True, float("nan"), float("inf"), 1e20, 10**400,
                                              YEAR_ONE))
                                and all(start_refused(m, None, "V:0 D:3") for m in (full, site))
                                and all(start_scored(m, s) for m in (full, site) for s in (0, 1796585132.5, YEAR_ONE + 86400)))
    inputs_ok = (inputs_ok and refused(15, SEQ, STATIC, dict(FIRST, source_row=42))
                 and mixed_refused(full) and mixed_refused(site) and starts_ok
                 and refused(15, SEQ, STATIC, {"visit_no": 3, "prior_contact": 1, "prev_gap_h": 26.5, "source_row": 42})
                 and refused(15, SEQ, STATIC, [("visit_no", 1), ("prior_contact", 0)])
                 and site_refused(15, SEQ, STATIC, {"source_row": 42})
                 and site.score_visit(15, SEQ, STATIC, FIRST)["eligible"] is True
                 and full.score_visit(15, SEQ, STATIC, {"visit_no": 1, "prior_contact": 0})["eligible"] is True
                 and variant_refused("ful") and variant_refused("") and not variant_refused("full"))

    # ... and a moment the variant has no model of (20 s), with the ValueError of any refused input, the moments it
    # scores named, in score_visit and predict alike: score_visit(20, ...) raised KeyError(20) (CodeRabbit #321). The
    # moments named are the scorer's own: a bundle without full_t0 failed here too, beside the check of the moments
    # each variant holds, which is the one that reports it (CodeRabbit #321, round 43)
    def moment_refused(call, scorer):
        try:
            call()
        except ValueError as e:
            return "t=20" in str(e) and f"the moments scored are {sorted(scorer.models)}" in str(e)
        except KeyError:   # noqa: silent — a KeyError is the failure this check reports
            return False
        return False

    inputs_ok = (inputs_ok and moment_refused(lambda: site.score_visit(20, "V:0", {"start_unix": 0}), site)
                 and moment_refused(lambda: full.predict(20, {}), full)
                 and site.score_visit(15, "V:0", {"start_unix": 0})["eligible"] is True)
    # ... and "unknown", what a blank country of the export goes to score_visit as (onnx/README.md), gives the features
    # training gave the blank, not US, and scores as it: an offline replay that left the blank rows out, refused, scored
    # another population (CodeRabbit #321, round 44). Control: "US" is US
    as_country = lambda c: static_features(VisitStatic(start_unix=1796585132, country=c))
    inputs_ok = (inputs_ok and as_country("unknown") == as_country("") and as_country("")["is_us"] == 0
                 and as_country("US")["is_us"] == 1
                 and full.score_visit(15, SEQ, dict(STATIC, country="unknown"), FIRST)
                 == full.score_visit(15, SEQ, dict(STATIC, country="GB"), FIRST))
    print(f"offline models refuse a missing or empty history, channel type or country, or one not written as the export "
          f"writes it; site models need none; a history field none has, a variant the bundle has not, a moment it has "
          f"no model of, or a static without a start a date can be made of, refused: {inputs_ok}")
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
    # ... and a code at a time that is no number is refused, by either kind of model, a contact's or another's: "V:0
    # D:nan" passed as no contact by 15 s and was scored (CodeRabbit #321). Controls: a contact at 3 s ends
    # eligibility, one at 17 s is none yet at 15 s
    def refusal_of(seq):
        """The message score_visit refuses `seq` with, by the site model; None when it scores it."""
        try:
            site.score_visit(15, seq, START)
        except ValueError as e:
            return str(e)
        return None

    contact_ok = (contact_ok and all(site_refused(15, seq, START) and refused(15, seq, STATIC, FIRST)
                                     for seq in ("V:0 D:nan", "V:0 q:inf", "V:0 D:-inf", "V:0 q:nan D:17"))
                  # ... by the service's grammar, as the service refuses them (400, bad seq), not only by
                  # parse_sequence() after it, which refuses a time that is no finite number too (round 40)
                  and all("a sequence the scoring service refuses (bad seq)" in (refusal_of(seq) or "")
                          for seq in ("V:0 D:nan", "V:0 q:inf", "V:0 D:-inf"))
                  and site.score_visit(15, "V:0 D:3", START)["eligible"] is False
                  and full.score_visit(15, "V:0 D:3", STATIC, FIRST)["eligible"] is False
                  and site.score_visit(15, "V:0 D:17", START)["eligible"] is True
                  and full.score_visit(15, "V:0 D:17", STATIC, FIRST)["eligible"] is True)
    # ... and codes out of time order are refused, as the service refuses them ("seq times go back"): "V:0 q:8 K:4"
    # was scored (CodeRabbit #321). Controls: codes of one second, and codes in order, are scored
    contact_ok = (contact_ok and all(site_refused(15, seq, START) and refused(15, seq, STATIC, FIRST)
                                     for seq in ("V:0 q:8 K:4", "V:2 s:1", "V:0 s:5 s:5 q:4.9"))
                  and site.score_visit(15, "V:0 s:5 s:5 q:5", START)["eligible"] is True
                  and full.score_visit(15, "V:0 q:4 K:8", STATIC, FIRST)["eligible"] is True)
    # ... and a sequence the scoring service refuses (index.ts: trimmed as JavaScript trims, at most 6,000 characters,
    # each code one to eight ASCII letters or digits, a colon and its second in ASCII digits, at most six of them, one
    # decimal at most) is refused here too, by either kind of model: float() read "V:1_0" as a code at 10 s, "V:١٠"
    # and "V:1e1" too, and they were scored (CodeRabbit #321). Controls: "V:10", and a sequence the service trims,
    # spaces, line breaks and a byte order mark around it, are scored as the sequence itself
    SERVICE_REFUSES = ("V:1_0", "V:\u0661\u0660", "V:1e1", "V:+5", "V:-1", "V:0.25", "V:1234567", "V:.5", "V:5.",
                       "ABCDEFGHI:1", ":1", "V:", "V:0  q:1", "V:0\tq:1", "V: 10", "\x1cV:0", "V\u0130:1",
                       "V:0 " + "q:1 " * 1499 + "q:1")
    as_itself = site.score_visit(15, "V:0 q:4.1", START)
    contact_ok = (contact_ok and all(site_refused(15, seq, START) and refused(15, seq, STATIC, FIRST)
                                     for seq in SERVICE_REFUSES)
                  and len(SERVICE_REFUSES[-1]) == 6003 and site.score_visit(15, "V:10", START)["eligible"] is True
                  and full.score_visit(15, "V:10", STATIC, FIRST)["eligible"] is True
                  and all(site.score_visit(15, f"{pad}V:0 q:4.1{end}", START) == as_itself
                          for pad, end in (("  ", "\n"), ("\ufeff", "\u3000"), ("\u2028", "\t"))))

    # ... and one past 6,000 characters is refused before it is split into codes: an input of megabytes was made into
    # millions of codes, each checked, before its length was (CodeRabbit #321). Control: within it, each code is
    # checked
    class CountedToken:
        """The service's grammar of a code, its checks counted."""

        def __init__(self, real):
            self.real, self.seen = real, 0

        def fullmatch(self, tok):
            self.seen += 1
            return self.real.fullmatch(tok)

    real_token, counted = gen3_onnx._SERVICE_TOKEN, []
    for seq in (SERVICE_REFUSES[-1], "V:0 q:4.1"):
        gen3_onnx._SERVICE_TOKEN = CountedToken(real_token)
        try:
            counted.append((site_refused(15, seq, START), gen3_onnx._SERVICE_TOKEN.seen))
        finally:
            gen3_onnx._SERVICE_TOKEN = real_token
    contact_ok = contact_ok and counted == [(True, 0), (False, 2)]
    # ... and a sequence that is no text, with the ValueError of any refused input, by either kind of model: 15 raised
    # AttributeError, and 0 or None was read as no codes (CodeRabbit #321). parse_sequence() refuses it itself, as its
    # other callers read it, whatever score_visit() checks first (round 38: the service's grammar, which refuses it
    # too). Controls: the empty sequence is no codes, scored, and a contact by t still ends eligibility
    def parse_refused(seq):
        try:
            parse_sequence(seq)
        except ValueError:
            return True
        return False

    contact_ok = (contact_ok and all(site_refused(15, seq, START) and refused(15, seq, STATIC, FIRST)
                                     and parse_refused(seq) for seq in (15, 0, None, 1.5, ["V:0"], b"V:0"))
                  and parse_sequence("") == [] and not parse_refused("V:0 q:4.1")
                  # ... and a code with no name, or a time that is no finite number: "15", a code with no colon, was
                  # read as ("", 15.0), and enough of them put "" among build_vocab.py's codes (CodeRabbit #321).
                  # Control: "V:15" is one code
                  and all(parse_refused(seq) for seq in ("15", ":15", "V:0 15", "V:nan", "q:inf", "D:-inf", "V:0 :1"))
                  and parse_sequence("V:15") == [("V", 15.0)]
                  # ... and a code of another form than the service's (letters and digits of ASCII, 1 to 8): "V:bad:0"
                  # was read as the code "V:bad", which build_vocab.py could list (CodeRabbit #321, round 47).
                  # Controls: codes of 1 and of 8 characters, digits among them
                  and all(parse_refused(seq) for seq in ("V:bad:0", "P-:1", "é:2", "V V:0", "ABCDEFGHI:0", "P :0"))
                  and parse_sequence("I0epnt:0.5 Pk:1 ABCDEFGH:2") == [("I0epnt", 0.5), ("Pk", 1.0), ("ABCDEFGH", 2.0)]
                  and isinstance(site.score_visit(15, "", START)["p"], float)
                  and isinstance(full.score_visit(15, "", STATIC, FIRST)["p"], float)
                  and site.score_visit(15, "V:0 D:3", START)["eligible"] is False)
    # ... and a whole visit of the export, its contacts after t past 6,000 characters: refused whole, as the service
    # refuses it, and scored once cut to what the tracker sends at t (sequence_at), eligible at 15 s, not at 30 s, as
    # the codes by then give it; on c3217d6 nothing cut it (CodeRabbit #321, round 43). Controls: the cut is the codes
    # the tracker keeps by t, up to the first contact, and refuses what the service's grammar refuses
    def seq_refused(seq, t=15):
        try:
            sequence_at(seq, t)
        except ValueError:
            return True
        return False

    whole = "V:0 q:4.1 " + "D:20 " * 1200 + "D:20"
    many = " ".join(["V:0"] + ["q:1"] * 249 + ["D:2", "q:3", "D:4"])
    late = " ".join(["V:0"] + ["q:1"] * 249 + ["D:20"])
    contact_ok = (contact_ok and len(whole) > 6000 and site_refused(15, whole, START)
                  and sequence_at(whole, 15) == "V:0 q:4.1" and sequence_at(whole, 30) == "V:0 q:4.1 D:20"
                  and sequence_at(" " + whole + "\n", 19.9) == "V:0 q:4.1"
                  and site.score_visit(15, sequence_at(whole, 15), START) == as_itself
                  # ... at 30 s where the bundle has that model: one without it is reported (models, above), and the
                  # call stopped the run before that report (CodeRabbit #321, round 48)
                  and (30 not in site.models
                       or site.score_visit(30, sequence_at(whole, 30), START)["eligible"] is False)
                  and full.score_visit(15, sequence_at(whole, 15), STATIC, FIRST)
                  == full.score_visit(15, "V:0 q:4.1", STATIC, FIRST)
                  and sequence_at(many, 15) == " ".join(["V:0"] + ["q:1"] * 199 + ["D:2"])
                  and sequence_at(many, 1.5) == " ".join(["V:0"] + ["q:1"] * 199)
                  and site.score_visit(15, sequence_at(late, 15), START) == site.score_visit(15, late, START)
                  and site.score_visit(15, late, START)["eligible"] is True
                  and sequence_at("", 15) == "" and sequence_at("V:15 q:15.1", 15) == "V:15"
                  and all(seq_refused(seq) for seq in (15, None, b"V:0", "V:0 D:nan", "V:0 q:20 K:4", "V:0  q:1",
                                                       "V:0 15", "V:0 q:1.25"))
                  and all(seq_refused("V:0", t) for t in ("15", None, True, float("nan"), float("inf"))))
    # ... and a whole number past what a float holds, or a fraction, is a finite t: cut by it as by any, where on
    # 53719ef math.isfinite stopped on 10**400 with an OverflowError (CodeRabbit #321, round 44). Controls: 15 as
    # before, and -10**400 keeps no code
    from fractions import Fraction
    huge_ok = (sequence_at("V:0 q:4.1 D:20", 10 ** 400) == "V:0 q:4.1 D:20"
               and sequence_at("V:0 q:4.1", -10 ** 400) == ""
               and sequence_at("V:0 q:4.1 D:20", Fraction(41, 10)) == "V:0 q:4.1"
               and sequence_at("V:0 q:4.1 D:20", Fraction(10 ** 400, 3)) == "V:0 q:4.1 D:20"
               and sequence_at("V:0 q:4.1 D:20", 15) == "V:0 q:4.1")
    contact_ok = contact_ok and huge_ok
    # ... and the module's example runs as written, a row of the export given: on 53719ef it called sequence_at, which
    # it did not import, a NameError (CodeRabbit #321, round 44). Its sequence and its entry fields come from the one
    # row. Each call the example makes is recorded, with its answer: its first scores as it says, and its second scores
    # the row's visit cut at 15 s, "V:0 q:4.1", with every entry field the site models read, converted as training
    # converts them, a blank one kept blank; on d184f62 its row's os, browser, width, campaign and msclkid were left
    # out, and the check called score_visit itself, not the example (CodeRabbit #321, round 45)
    import textwrap
    example = textwrap.dedent(gen3_onnx.__doc__.split("\n\n", 1)[1].split("\n\nscore_visit takes", 1)[0])
    export_row = {"sequence_from_start": whole, "start_unix": "1796585132", "site": "main", "device": "Desktop",
                  "os": "Windows", "browser": "Chrome", "viewport_width": "1920.0", "landing_path": "/",
                  "utm_source": "google", "utm_campaign": "", "has_gclid": "1", "has_msclkid": "0",
                  "t_exit_s": "30.0", "t_first_contact_s": "20.0"}
    calls = []

    class Recording(gen3_onnx.Gen3Onnx):
        """The scorer the example makes, each score_visit call recorded with its answer."""
        def score_visit(self, *args, **kwargs):
            got = super().score_visit(*args, **kwargs)
            calls.append((args, kwargs, got))
            return got

    ran = {"row": export_row, "Recording": Recording}
    row_static = {"start_unix": 1796585132, "viewport_width": 1920.0, "has_gclid": 1, "has_msclkid": 0, "site": "main",
                  "device": "Desktop", "os": "Windows", "browser": "Chrome", "landing_path": "/",
                  "utm_source": "google", "utm_campaign": ""}
    try:
        exec(example.replace("from gen3.onnx.gen3_onnx import", "from gen3_onnx import")
             .replace("from gen3.gen3_features import", "from gen3_features import")
             .replace('Gen3Onnx("gen3/onnx")', f"Recording({B!r})"), ran)
        first, second = calls if len(calls) == 2 else (None, None)
        example_ok = (example.count("from gen3.onnx.gen3_onnx import Gen3Onnx, sequence_at") == 1
                      and first is not None and first[0][:2] == (15, "V:0 q:4.1 K:4.1") and first[1] == {}
                      and first[2]["model"] == "live_safe_t15" and first[2]["eligible"] is True
                      # a probability, whatever the bundle: the score the example's comment shows is the shipped
                      # models', and a sound retrain that changed it failed here until the comment was edited by hand
                      # (CodeRabbit #321, round 46)
                      and isinstance(first[2]["p"], float) and 0.0 <= first[2]["p"] <= 1.0
                      and second[0] == (15, "V:0 q:4.1", row_static) and second[1] == {}
                      and second[2] == site.score_visit(15, "V:0 q:4.1", row_static) and second[2]["eligible"] is True
                      and ran["static"] == row_static
                      and set(row_static) == set(VisitStatic.__dataclass_fields__) - {"country", "channel_type"})
        # ... and scores a row of the export only while it is one at t now (in_training_frame): a contact by 15 s
        # that the export's t_first_contact_s holds and its capped sequence lost, or a visit that sent no event after
        # 15 s, was scored all the same (CodeRabbit #321, round 51). Control: the row above scores
        for kept_row in (dict(export_row, t_first_contact_s="10.0"), dict(export_row, t_exit_s="15.0")):
            calls.clear()
            exec(example.replace("from gen3.onnx.gen3_onnx import", "from gen3_onnx import")
                 .replace("from gen3.gen3_features import", "from gen3_features import")
                 .replace('Gen3Onnx("gen3/onnx")', f"Recording({B!r})"), dict(ran, row=kept_row))
            example_ok = example_ok and len(calls) == 1 and calls[0][0][:2] == (15, "V:0 q:4.1 K:4.1")
    except Exception as e:   # noqa: silent — the example's error is printed here, and the check fails on it
        print(f"the module's example stopped: {type(e).__name__}: {e}")
        example_ok = False
    contact_ok = contact_ok and example_ok
    print(f"a visit with a contact by t is not scored, one without is, and a code at a time that is no number, "
          f"codes out of time order, a sequence the service refuses, or one that is no text, are refused, a whole "
          f"visit of the export scored once cut to the codes by t: {contact_ok}")
    if not contact_ok:
        failed.append("score_visit after a contact")


if 15 in site.models and 15 in full.models:
    checks_at_15()
else:
    failed.append("a 15 s model is missing: the encoder and score_visit checks at 15 s were skipped")

# A model's output is a probability only from one row of two classes of floats, its second class's a number from 0 to
# 1: NaN there, one outside [0, 1], a [2, 1] output of the same two values, a flat one, three classes, strings or whole
# numbers are a ValueError, where predict() returned NaN and score_visit gave it as an eligible visit's score, as
# gen3_onnx.js probabilityOf refuses them (CodeRabbit #321, round 45). Controls: 0, 1 and a float between are read as
# they are, and score_visit reads the session's output through it
from gen3_onnx import probability_of  # noqa: E402
import numpy as np  # noqa: E402


def refused_output(out):
    try:
        probability_of("live_safe_t15", out)
    except ValueError:
        return True
    return False


def not_a_probability(out):
    """Whether probability_of refuses `out` with NotAProbability, the error of its own."""
    try:
        probability_of("live_safe_t15", out)
    except gen3_onnx.NotAProbability:
        return True
    return False


class Gives:
    """A session whose run gives `out` as its probabilities."""
    def __init__(self, out):
        self.out = out

    def run(self, names, feeds):
        return [self.out]


def scored_with(out):
    """site.score_visit(15, ...) with a session that gives `out`: its answer, or "refused" for a ValueError."""
    m15 = site.models[15]
    real = m15["_session"]
    m15["_session"] = Gives(out)
    try:
        return site.score_visit(15, "V:0 q:4.1", {"start_unix": 1796585132})
    except ValueError:
        return "refused"
    finally:
        m15["_session"] = real


f32 = np.array([[0.75, 0.25]], dtype=np.float32)
outputs_ok = (probability_of("m", f32) == 0.25 and probability_of("m", np.array([[1, 0]], dtype=np.float32)) == 0
              and probability_of("m", np.array([[0, 1]], dtype=np.float64)) == 1
              and all(refused_output(np.array(o, dtype=d)) for o, d in (
                  ([[0.5, float("nan")]], np.float32), ([[-0.5, 1.5]], np.float32), ([[1.5, -0.5]], np.float32),
                  ([[0.2], [0.8]], np.float32), ([0.2, 0.8], np.float32), ([[0.2, 0.3, 0.5]], np.float32),
                  ([["1", ""]], str), ([[0, 1]], np.int64)))
              # ... and an output that is no array, rows of two lengths, is NotAProbability too: np.asarray() raised a
              # ValueError of its own, taken for a refused input (CodeRabbit #321, round 47)
              and all(not_a_probability(o) for o in ([[0.5], [0.5, 0.5]], [[0.5, [0.5]]]))
              and not not_a_probability([[0.25, 0.75]])
              and (15 not in site.models
                   or (scored_with(np.array([[0.5, float("nan")]], dtype=np.float32)) == "refused"
                       and scored_with(np.array([[0.2], [0.8]], dtype=np.float32)) == "refused"
                       and scored_with(np.array([[0.4, 0.6]], dtype=np.float32))
                       == {"model": "live_safe_t15", "eligible": True, "p": float(np.float32(0.6))})))
# ... and the value is checked as NumPy holds it, before it becomes a float: a long double of 1 + its epsilon rounded to
# 1.0 and was returned as a score (CodeRabbit #321, round 49). Controls: a long double of 1 and of 0.5 are read. Where
# a long double is a double (no wider type), the case needs none of it, and it is the plain 1 + epsilon refused above
_wide = np.finfo(np.longdouble).eps < np.finfo(np.float64).eps
outputs_ok = (outputs_ok
              and (not _wide or not_a_probability(np.array([[0, 1 + np.finfo(np.longdouble).eps]],
                                                           dtype=np.longdouble)))
              and probability_of("m", np.array([[0, 1]], dtype=np.longdouble)) == 1
              and probability_of("m", np.array([[0.5, 0.5]], dtype=np.longdouble)) == 0.5)
print(f"a model's output with no probability from 0 to 1, of one row of two classes, is an error, not a score: "
      f"{outputs_ok}")
if not outputs_ok:
    failed.append("probability_of: an output with no probability")

# score_visit from end to end (features built from the sequence, the entry fields and the history) against the
# probability LightGBM gave for the same visit: tests/end_to_end.json, written by tests/make_end_to_end.py from the text
# models in gen3/models/lightgbm.tar.gz with the features of gen3_features.features_at, without ONNX or gen3_onnx.encode.
# Each case names the sha256 of the model that gave it, which must be the one the archive holds: after a retrain an old
# file is refused here, not compared with the old run's probabilities (CodeRabbit #321). Both kinds of model at 15 s,
# and a moment other than 15 s with a code between the two, which a score_visit that read the codes at 15 s whatever
# its moment would miss (CodeRabbit #321)
def end_to_end_read(path):
    """(end_to_end.json as read, None), or (a stand-in with no case, why not) for a bundle without it: reported with the
    step that makes the pair, and the end-to-end checks failed, not stopped on; the open's FileNotFoundError ended the
    runner before every check after it (CodeRabbit #321)."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh), None
    except FileNotFoundError:
        return {"cases": [], "visit": {"start_unix": 1796585132}}, (
            "no end_to_end.json beside fixture.json: make both from the training run the bundle was converted from "
            "(python -I tests/make_fixture.py <run dir>, onnx/README.md)")


E2E, E2E_MISSING = end_to_end_read(os.path.join(B, "tests", "end_to_end.json"))
if E2E_MISSING:
    failed.append(E2E_MISSING)


def probes_ok(cases):
    """Both kinds of model at 15 s, and the site model at 30 s with a code after 15 s and by 30 s among the codes it
    scores (kept_tokens, as score_visit keeps them: past the 200th code, contacts only): a score_visit that read the
    codes at min(t, 15) would pass a probe at 0 s, one at 30 s whose codes all come by 15 s, or one whose only later
    code is one it leaves out (CodeRabbit #321)."""
    moments = [(c["variant"], c["t"]) for c in cases]
    later = any(c["variant"] == "live_safe" and c["t"] == 30
                and any(15 < x <= 30 for _, x in kept_tokens(parse_sequence(c["sequence"]))) for c in cases)
    return ("full", 15) in moments and ("live_safe", 15) in moments and later


# the controls are made up, so that a file without one of the probes is reported, not stopped on (CodeRabbit #321)
AT15 = [{"variant": "full", "t": 15, "sequence": "V:0 q:4.1"},
        {"variant": "live_safe", "t": 15, "sequence": "V:0 q:4.1"}]
LATE30 = {"variant": "live_safe", "t": 30, "sequence": "V:0 q:4.1 Fd:22.5"}
ZERO = {"variant": "live_safe", "t": 0, "sequence": "V:0"}
EARLY30 = dict(LATE30, sequence="V:0 q:4.1 K:15")
CUT30 = dict(LATE30, sequence=" ".join(["V:0"] + ["q:4.1"] * 199 + ["Fd:22.5"]))   # the later code is the 201st
end_to_end = (probes_ok(E2E["cases"]) and probes_ok(AT15 + [LATE30]) and not probes_ok(AT15 + [ZERO])
              and not probes_ok(AT15 + [EARLY30]) and not probes_ok(AT15 + [CUT30])
              and not probes_ok(AT15[1:] + [LATE30]) and not probes_ok(AT15[:1] + [LATE30]))
if not end_to_end:
    print(f"end_to_end.json holds {[(c['variant'], c['t']) for c in E2E['cases']]}: both kinds of model at 15 s, and "
          "the site model at 30 s with a code after 15 s and by 30 s, are needed")


def pair_problem(e2e, fixture_bytes):
    """Why end_to_end.json (`e2e`) is not the one published with the fixture.json whose bytes are `fixture_bytes`, or
    None: it names that file by its sha256 (fixture_sha256). A second move of make_fixture.py that failed left
    fixture.json new beside the old end_to_end.json, whose cases still matched the archive, and the pair passed
    (CodeRabbit #321). The bytes are those the rows were read from (FIXTURE_BYTES): a second read of the file checked
    the digest of a fixture.json published between the two against the rows of the one before (CodeRabbit #321). None
    for no fixture.json."""
    if fixture_bytes is None:
        return "no fixture.json beside end_to_end.json"
    if e2e.get("fixture_sha256") != hashlib.sha256(fixture_bytes).hexdigest():
        return ("end_to_end.json was published beside another fixture.json than the one here: a move of "
                "tests/make_fixture.py that failed, or a run of it that published both while this one read them "
                "(CodeRabbit #321); run this one again once no make_fixture.py runs, and tests/make_fixture.py again if "
                "it still differs")
    return None


pair = E2E_MISSING or pair_problem(E2E, FIXTURE_BYTES)
no_fixture = pair_problem({"fixture_sha256": "0" * 64}, None)
pair_same = pair_problem({"fixture_sha256": hashlib.sha256(b"{}").hexdigest()}, b"{}")
pair_other = pair_problem({"fixture_sha256": hashlib.sha256(b"[]").hexdigest()}, b"{}")
pair_unnamed = pair_problem({}, b"{}")
pair_ok = (pair is None and no_fixture == "no fixture.json beside end_to_end.json" and pair_same is None
           and "published beside another fixture.json" in (pair_other or "")
           and "published beside another fixture.json" in (pair_unnamed or ""))
print(f"end_to_end.json the one published with fixture.json, a mixed pair refused: {pair_ok}"
      + ("" if pair is None else f" ({pair})"))
if not pair_ok:
    end_to_end = False


def case_ok(c):
    """(ok, line) for one case of end_to_end.json: scored by its model as LightGBM scored it. A case score_visit does
    not score (a contact by t in its sequence) is reported with what score_visit gave, never formatted as a number,
    which would stop the run on a TypeError before the failure is counted (CodeRabbit #321)."""
    name = f"{c['variant']}_t{c['t']}"
    if c["t"] not in scorers[c["variant"]].models:   # a bundle without that model (models, above) (CodeRabbit #321)
        return False, f"score_visit {name}: the bundle has no such model: False"
    # a reference that is no finite number, text say, is a failed case, reported, not subtracted or formatted: either
    # stopped the run on a TypeError or a ValueError (rows_compared) (CodeRabbit #321); and so is one outside 0 to 1,
    # which came within the tolerance of a model's 1 (reference_of) (CodeRabbit #321, round 48)
    if not reference_of(c.get("p_lightgbm")):
        return False, f"score_visit {name}: end_to_end.json holds no LightGBM probability from 0 to 1: False"
    # an output of the model that is no probability (NotAProbability) is a failed case, reported with its model: raised,
    # it stopped the run before the other cases and the publication checks (CodeRabbit #321, round 47). Any other error
    # still stops it
    try:
        r = scorers[c["variant"]].score_visit(c["t"], c["sequence"], E2E["visit"], c["history"])
    except gen3_onnx.NotAProbability as e:
        return False, f"score_visit {name}: the model's output is no probability ({e}): False"
    # a probability to compare: a finite number; an eligible result without one is a failed case, reported, not a
    # TypeError that stops the run (CodeRabbit #321), nor an OverflowError for 10**400, and True is none (finite_number)
    # (CodeRabbit #321); and one outside 0 to 1, within the tolerance of a reference of 1, is none either (CodeRabbit
    # #321, round 48)
    scored = r["eligible"] is True and reference_of(r.get("p"))
    ok = r["model"] == name and scored and abs(r["p"] - c["p_lightgbm"]) < 1e-6
    p = f"{r['p']:.7f}" if scored else f"none ({r})"
    return ok, f"score_visit {name}: p {p}, LightGBM {c['p_lightgbm']:.7f}: {ok}"


for c in E2E["cases"]:
    name = f"{c['variant']}_t{c['t']}"
    if SHIPPED_TEXTS is not None and c["lightgbm_sha256"] != shipped.get(name):
        print(f"end_to_end.json {name}: written from another LightGBM model than lightgbm.tar.gz holds; run "
              "tests/make_end_to_end.py")
        end_to_end = False
        continue
    ok, line = case_ok(c)
    print(line)
    end_to_end = end_to_end and ok
# a case with a contact by t (D in place of Fd) is reported as a failure, not stopped on (CodeRabbit #321). The case is
# made here, from LATE30, so the check runs whatever end_to_end.json holds: a file without its 30-second probe fails
# probes_ok above and is counted, rather than stopping the run on a StopIteration (CodeRabbit #321)
late = dict(LATE30, history=None, p_lightgbm=0.5)
real_scorer = scorers["live_safe"]
# The controls below read case_ok, not a model: a bundle without live_safe_t30, which the inventory reports (models,
# above), runs them on stand-in scorers that hold a 30 s model; with the bundle's they reported that model missing, and
# failed (CodeRabbit #321, round 48)
STAND_IN_MODELS = (real_scorer.models if 30 in real_scorer.models
                   else {**real_scorer.models, 30: {"name": "live_safe_t30"}})


class SeesTheContact:
    """A scorer that finds the contact by t, as score_visit does, for a bundle without live_safe_t30."""
    def __init__(self, models):
        self.models = models

    def score_visit(self, t, *args):
        return {"model": f"live_safe_t{t}", "eligible": False, "p": None}


if 30 not in real_scorer.models:
    scorers["live_safe"] = SeesTheContact(STAND_IN_MODELS)
try:
    contact_case = case_ok(dict(late, sequence=late["sequence"].replace("Fd:", "D:", 1)))
finally:
    scorers["live_safe"] = real_scorer
reported_ok = contact_case[0] is False and "p none (" in contact_case[1] and "Fd:" in late["sequence"]


# ... as is one whose result is eligible with no probability, from a score_visit that fails so: before, the subtraction
# stopped the run on a TypeError (CodeRabbit #321)
class NoProbability:
    def __init__(self, models, p=None):
        self.models = models
        self.p = p

    def score_visit(self, t, *args):
        return {"model": f"live_safe_t{t}", "eligible": True, "p": self.p}


no_p_cases = []
# ... and one whose probability is an integer no float holds, or a bool: the first stopped the run on an OverflowError,
# the second passed as a number (CodeRabbit #321, round 39); and one a ten-millionth above 1, within the tolerance of a
# reference of 1 (CodeRabbit #321, round 48)
for odd_p in (None, 10**400, True, 1.0000001):
    scorers["live_safe"] = NoProbability(STAND_IN_MODELS, odd_p)
    try:
        no_p_cases.append(case_ok(dict(late, p_lightgbm=1.0)))
    finally:
        scorers["live_safe"] = real_scorer
reported_ok = (reported_ok and late["variant"] == "live_safe"
               and all(case[0] is False and "p none ({" in case[1] for case in no_p_cases))


# ... and so is one whose model gives an output that is no probability (NotAProbability): it stopped the run, the cases
# after it never scored (CodeRabbit #321, round 47). Control: another error of score_visit still stops it
class GivesNoProbability:
    def __init__(self, models, error):
        self.models, self.error = models, error

    def score_visit(self, t, *args):
        raise self.error


scorers["live_safe"] = GivesNoProbability(STAND_IN_MODELS, gen3_onnx.NotAProbability("live_safe_t30: nan"))
try:
    not_p_case = case_ok(dict(late, p_lightgbm=0.5))
finally:
    scorers["live_safe"] = real_scorer
scorers["live_safe"] = GivesNoProbability(STAND_IN_MODELS, ValueError("an input the model cannot take"))
try:
    case_ok(dict(late, p_lightgbm=0.5))
    other_stops = False
except ValueError:   # noqa: silent — the error that stops the run is the answer the control wants
    other_stops = True
finally:
    scorers["live_safe"] = real_scorer
reported_ok = (reported_ok and not_p_case[0] is False and "is no probability (live_safe_t30: nan)" in not_p_case[1]
               and "live_safe_t30" in not_p_case[1] and other_stops)
# ... and so is one whose LightGBM probability is text, "0.5": formatting it stopped the run on a ValueError
# (CodeRabbit #321)
# ... and so is one a hundred-millionth above 1, which came within the tolerance of a model's 1, and one below 0
# (CodeRabbit #321, round 48)
scorers["live_safe"] = NoProbability(STAND_IN_MODELS, 1.0)
try:
    text_cases = [case_ok(dict(late, p_lightgbm=ref)) for ref in ("0.5", 1.00000001, -0.00000001)]
    one_case = case_ok(dict(late, p_lightgbm=1.0))   # control: a reference of 1, the model's 1
finally:
    scorers["live_safe"] = real_scorer
reported_ok = (reported_ok and all(case[0] is False and "holds no LightGBM probability from 0 to 1" in case[1]
                                   for case in text_cases) and one_case[0] is True)
end_to_end = end_to_end and reported_ok
print(f"a case with a contact by t, eligible with no probability, or with its LightGBM probability as text, is "
      f"reported, not stopped on: {reported_ok}")
if not end_to_end:
    failed.append("score_visit against LightGBM")
# ... said apart too: a bundle without live_safe_t30 fails the cases above, and these controls, run on stand-ins with a
# 30 s model, must still hold there (CodeRabbit #321, round 48)
if not reported_ok:
    failed.append("the cases' reports: a contact by t, a result with no probability, or a reference out of 0 to 1")

# tests/make_fixture.py keeps of a model's test rows those with no value that looks like personal data, the model
# listing the value or not, also encoded more than once; writes an unlisted value as missing and a listed plain one as
# it is; and stops before writing when a model is left with no row, while a sample under 300 rows is fine
# (CodeRabbit #321)
sys.path.insert(0, os.path.join(B, "tests"))
from make_fixture import (absent_features, fixture_rows, layout_mismatch, read_cases, require_rows,  # noqa: E402
                          twice_named, vocab_mismatch)

LISTED = {"src": {"google", "traveler%2540example.org", "jane.doe%40mail.com"}}
RECS = [{"src": "traveler%2540example.org", "n_V": 1}, {"src": "jane.doe%40mail.com", "n_V": 2},
        {"src": "google", "n_V": 3}, {"src": "unlisted-x", "n_V": 4}, {"src": float("nan"), "n_V": 5}]
FEATS = ["src", "n_V"]
kept, n_out = fixture_rows(RECS, [0.1, 0.2, 0.3, 0.4, 0.5], LISTED, FEATS)
# ... and a row keeps the model's features alone, the frame's other values left out, also history and the channel
# type a live_safe model does not read; a value that looks like personal data among those left out still leaves the
# row out (CodeRabbit #321)
WIDE = [{"src": "google", "channel_type": "Paid Search", "visit_no": 3, "n_V": 1},
        {"src": "google", "utm_note": "john%40mail.com", "n_V": 2}]
narrow = fixture_rows(WIDE, [0.1, 0.2], LISTED, FEATS)


def stops(cases):
    try:
        require_rows(cases)
    except SystemExit as e:
        return str(e)
    return None


fixture_ok = (n_out == 2 and [r["features"]["src"] for r in kept] == ["google", None, None]
              and [r["p_lightgbm"] for r in kept] == [0.3, 0.4, 0.5]
              and fixture_rows(RECS, [0.1, 0.2, 0.3, 0.4, 0.5], LISTED, FEATS, limit=1)[0] == kept[:1]
              and fixture_rows(RECS[:2], [0.1, 0.2], LISTED, FEATS) == ([], 2)
              and narrow == ([{"features": {"src": "google", "n_V": 1}, "p_lightgbm": 0.1}], 1)
              # ... and the shipped fixture holds each model's features alone, those of a live_safe model too
              and all(set(r["features"]) == set(model["features"]) for name, model in
                      json.load(open(os.path.join(B, "models.json")))["models"].items() for r in cases.get(name, []))
              and "live_safe_t0" in (stops({"live_safe_t0": [], "full_t0": kept[:1]}) or "")
              and "full_t0" not in (stops({"live_safe_t0": [], "full_t0": kept[:1]}) or "full_t0")
              and stops({"full_t0": kept[:1], "live_safe_t0": kept}) is None
              # a value that looks like personal data and that the model does not list is counted too: the row is left
              # out, not written with the value made missing; an unlisted plain value is still made missing
              # (CodeRabbit #321)
              and fixture_rows([{"src": "john%40mail.com", "n_V": 1}, {"src": "unlisted-y", "n_V": 2}], [0.1, 0.2],
                               {"src": {"google"}}, FEATS)
              == ([{"features": {"src": None, "n_V": 2}, "p_lightgbm": 0.2}], 1))
print(f"make_fixture.py leaves out rows with values that look like personal data, listed or not, and a model with no "
      f"row stops it: {fixture_ok}")
if not fixture_ok:
    failed.append("make_fixture.py rows")

# ... and stops before it reads a pickle when models.json's vocabulary lists differ from the run's (lgb_models.json):
# campaign_top without a value training listed pinned the same models, and the fixture's inputs came from the
# training lists while end_to_end.json's came from the bundle's; a difference in the vocabulary's other fields, its
# source or dates, builds no feature and passes (CodeRabbit #321)
RUN_VOCAB = {"source": "export.csv.gz", "dyn_codes": ["V", "s"], "landing_top": ["/"], "campaign_top": ["cfmob", "x"]}
with tempfile.TemporaryDirectory() as run_dir:
    with open(os.path.join(run_dir, "lgb_models.json"), "w", encoding="utf-8") as fh:
        json.dump({"run": "r", "vocab": RUN_VOCAB, "models": {}}, fh)
    lists_meta = {"vocab": dict(RUN_VOCAB, campaign_top=["x"]), "models": {"a": {"lightgbm_sha256": "0" * 64}}}
    try:
        read_cases(run_dir, lists_meta)
        lists_stop = ""
    except SystemExit as e:   # noqa: silent — the refusal's message is what the check reads
        lists_stop = str(e)
vocab_ok = (vocab_mismatch({"vocab": RUN_VOCAB}, {"vocab": dict(RUN_VOCAB, source="other.csv.gz")}) == []
            and vocab_mismatch({"vocab": RUN_VOCAB}, {"vocab": dict(RUN_VOCAB, campaign_top=["x"])}) == ["campaign_top"]
            and vocab_mismatch({"vocab": RUN_VOCAB}, {"vocab": {}}) == ["dyn_codes", "landing_top", "campaign_top"]
            and "differs from the run's (lgb_models.json) in ['campaign_top']" in lists_stop
            and "nothing written" in lists_stop)
print(f"make_fixture.py stops on a bundle whose vocabulary lists are not the run's: {vocab_ok}")
if not vocab_ok:
    failed.append("make_fixture.py vocabulary")

# ... and on a bundle whose models lay out their inputs otherwise than the run fitted them, before it reads a pickle:
# a feature left out (viewport_width) or put in another place, a level of a categorical feature left out or in another
# order, or a model the run has not; the lightgbm_sha256 pins the same model whatever the manifest says (CodeRabbit
# #321, round 39). Control: the run's own layout passes, whatever order the categorical features are named in
RUN_MODEL = {"features": ["device", "n_V", "viewport_width"], "categorical": ["device"],
             "categories": {"device": ["Desktop", "Mobile", "Tablet"]}}
ONNX_MODEL = {"features": ["device", "n_V", "viewport_width"],
              "categorical": {"device": ["Desktop", "Mobile", "Tablet"]}, "lightgbm_sha256": "0" * 64}
laid_run = {"run": "r", "vocab": RUN_VOCAB, "models": {"a": RUN_MODEL}}
laid = lambda **m: {"vocab": RUN_VOCAB, "models": {"a": dict(ONNX_MODEL, **m)}}   # noqa: E731
with tempfile.TemporaryDirectory() as run_dir:
    with open(os.path.join(run_dir, "lgb_models.json"), "w", encoding="utf-8") as fh:
        json.dump(laid_run, fh)
    try:
        read_cases(run_dir, laid(features=["device", "n_V"]))
        layout_stop = ""
    except SystemExit as e:   # noqa: silent — the refusal's message is what the check reads
        layout_stop = str(e)
layout_ok = (layout_mismatch(laid_run, laid()) == []
             and layout_mismatch(laid_run, laid(features=["device", "n_V"])) == ["a"]
             and layout_mismatch(laid_run, laid(features=["n_V", "device", "viewport_width"])) == ["a"]
             and layout_mismatch(laid_run, laid(categorical={"device": ["Desktop", "Tablet"]})) == ["a"]
             and layout_mismatch(laid_run, laid(categorical={"device": ["Mobile", "Desktop", "Tablet"]})) == ["a"]
             and layout_mismatch({"models": {}}, laid()) == ["a"]
             and "lays out the inputs of ['a'] otherwise than the run (lgb_models.json)" in layout_stop
             and "nothing written" in layout_stop)
print(f"make_fixture.py stops on a bundle whose models lay out their inputs otherwise than the run: {layout_ok}")
if not layout_ok:
    failed.append("make_fixture.py layout")


# ... and on a test pickle that has no column for a feature of the model, the manifests the run's: the fixture held
# the feature missing beside the probability LightGBM gave with it (CodeRabbit #321, round 42). Control: the column
# there with a missing value loads, the value written missing. The pickles are made-up frames read through a stand-in
# for pandas, which the CI job for this file does not install
class MadeUpColumn(list):
    def to_numpy(self):
        return list(self)


class MadeUpRow(dict):
    def to_dict(self):
        return dict(self)


class MadeUpFrame:
    def __init__(self, cols, twice=()):
        self.cols = cols
        self.columns = list(cols) + list(twice)   # a pickle that names a column twice, as a pandas frame can
        self.iloc = type("Rows", (), {"__getitem__": lambda _, i: MadeUpRow({k: v[i] for k, v in cols.items()})})()

    def __contains__(self, k):
        return k in self.cols

    def __getitem__(self, k):
        return MadeUpColumn(self.cols[k])

    def get(self, k, default=None):
        return MadeUpColumn(self.cols[k]) if k in self.cols else default

    def drop(self, columns):   # as pandas: a column that is not there is a KeyError
        if any(c not in self.cols for c in columns):
            raise KeyError(f"{[c for c in columns if c not in self.cols]} not found in axis")
        return MadeUpFrame({k: v for k, v in self.cols.items() if k not in columns})

    def __len__(self):
        return len(next(iter(self.cols.values())))


def read_made_up(cols, twice=(), without=()):
    """read_cases() of the run laid_run with one model, `a`, its test pickle the frame of `cols`, the columns of
    `twice` named twice, those of the run's in `without` left out: its cases, or the message it stops with."""
    frame = {k: v for k, v in dict(cols, _p_lightgbm=[0.25], _run=["r"], _model_sha256=["0" * 64]).items()
             if k not in without}
    stand_in = type(sys)("pandas")
    stand_in.read_pickle = lambda path: MadeUpFrame(frame, twice) if os.path.basename(path) == "_test_a.pkl" else None
    had = sys.modules.get("pandas")
    sys.modules["pandas"] = stand_in
    try:
        with tempfile.TemporaryDirectory() as run_dir:
            with open(os.path.join(run_dir, "lgb_models.json"), "w", encoding="utf-8") as fh:
                json.dump(laid_run, fh)
            return read_cases(run_dir, laid())[0]
    except SystemExit as e:   # noqa: silent — the refusal's message is what the check reads
        return str(e)
    finally:
        if had is None:
            sys.modules.pop("pandas", None)
        else:
            sys.modules["pandas"] = had


no_width = read_made_up({"device": ["Desktop"], "n_V": [1]})
nan_width = read_made_up({"device": ["Desktop"], "n_V": [1], "viewport_width": [float("nan")]})
columns_ok = (absent_features(["device", "n_V", "_run"], RUN_MODEL["features"]) == ["viewport_width"]
              and absent_features(["viewport_width", "n_V", "device"], RUN_MODEL["features"]) == []
              and isinstance(no_width, str)
              and "_test_a.pkl has no column for ['viewport_width'], features of the model" in no_width
              and "nothing written" in no_width
              and nan_width == {"a": [{"features": {"device": "Desktop", "n_V": 1, "viewport_width": None},
                                       "p_lightgbm": 0.25}]})
# ... and on one that names a feature of the model, or a column of the run's, twice: a row read as a dict kept one of
# the two values beside the probability LightGBM gave with the row's own; on c3217d6 it loaded (CodeRabbit #321, round
# 43). Control: each named once, a missing value too, loads (above)
width_twice = read_made_up({"device": ["Desktop"], "n_V": [1], "viewport_width": [640]}, twice=("viewport_width",))
run_twice = read_made_up({"device": ["Desktop"], "n_V": [1], "viewport_width": [640]}, twice=("_p_lightgbm",))
columns_ok = (columns_ok and twice_named(["device", "n_V", "viewport_width", "_run"], RUN_MODEL["features"]) == []
              and twice_named(["n_V", "viewport_width", "n_V", "_run", "_run"], RUN_MODEL["features"])
              == ["n_V", "_run"]
              and isinstance(width_twice, str) and "_test_a.pkl names ['viewport_width'] more than once" in width_twice
              and isinstance(run_twice, str) and "_test_a.pkl names ['_p_lightgbm'] more than once" in run_twice
              and "nothing written" in width_twice
              and read_made_up({"device": ["Desktop"], "n_V": [1], "viewport_width": [640]})
              == {"a": [{"features": {"device": "Desktop", "n_V": 1, "viewport_width": 640}, "p_lightgbm": 0.25}]})
# ... and on one without _p_lightgbm, the probability LightGBM gave each row: named, where drop() stopped on a KeyError
# that named no pickle (CodeRabbit #321, round 44). Control: with it, as above, it loads
no_p = read_made_up({"device": ["Desktop"], "n_V": [1], "viewport_width": [640]}, without=("_p_lightgbm",))
columns_ok = (columns_ok and isinstance(no_p, str) and "_test_a.pkl has no _p_lightgbm column" in no_p
              and "nothing written" in no_p)
print(f"make_fixture.py stops on a test pickle with no column for a feature of the model, or one named twice, or "
      f"without the probabilities LightGBM gave, and loads one whose column holds a missing value: {columns_ok}")
if not columns_ok:
    failed.append("make_fixture.py columns")

# tests/make_end_to_end.py run alone moves its staged file over end_to_end.json in one step; when the move fails (the
# target a folder, here), the staged file is removed before the error goes on, and when it works, the target holds the
# content and nothing is left beside it (CodeRabbit #321). Its TARGET points into a folder of this test's own. It moves
# it under the lock make_fixture.py takes, with the bundle still the one it read (make_end_to_end.publishing): here a
# made-up bundle of this test's own, so the checks of the moves read nothing of the shipped one.
MADE_UP_META = {"vocab": {"source": "export-a.csv", "dyn_codes": ["V", "s"], "landing_top": ["/"],
                          "campaign_top": ["x"]},
                "models": {"a": {"lightgbm_sha256": hashlib.sha256(b"A").hexdigest()}}}
STALE = {"models": {"a": {"lightgbm_sha256": "0" * 64}}}   # read before the bundle changed


def made_up_archive(path, text):
    with tarfile.open(path, "w:gz") as out:
        member = tarfile.TarInfo("a.txt")
        member.size = len(text)
        out.addfile(member, io.BytesIO(text))


@contextlib.contextmanager
def made_up_bundle():
    """make_end_to_end's bundle (B, G) pointed at a made-up one: MADE_UP_META as models.json, beside an archive that
    holds the one model it pins."""
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "models"))
        with open(os.path.join(tmp, "models.json"), "w", encoding="utf-8") as fh:
            json.dump(MADE_UP_META, fh)
        made_up_archive(os.path.join(tmp, "models", "lightgbm.tar.gz"), b"A")
        was = make_end_to_end.B, make_end_to_end.G
        make_end_to_end.B = make_end_to_end.G = tmp
        try:
            yield tmp
        finally:
            make_end_to_end.B, make_end_to_end.G = was


# the fixture.json beside the target in the moves' tests, which end_to_end.json names (fixture_sha256): one that names
# the made-up bundle's model as the one its rows were scored with (make_end_to_end.stale_pins) (CodeRabbit #321)
PINNED_FIXTURE = json.dumps({"a": [],
                             make_end_to_end.FIXTURE_PINS: {"a": MADE_UP_META["models"]["a"]["lightgbm_sha256"]},
                             make_end_to_end.FIXTURE_VOCAB: make_end_to_end.vocab_sha256(MADE_UP_META["vocab"]),
                             make_end_to_end.FIXTURE_LAYOUT: {"a": make_end_to_end.layout_sha256(
                                 MADE_UP_META["models"]["a"])}})
PAIRED = hashlib.sha256(PINNED_FIXTURE.encode()).hexdigest()


def published(make_target_a_folder, meta=MADE_UP_META, locked=False, fixture=True, fixture_text=PINNED_FIXTURE):
    """(whether publish() raised an OSError, what is left beside the target, whether the target holds the content and
    names the fixture.json beside it, the SystemExit it stopped with or ""), the bundle read as `meta`; with `fixture`
    false, no fixture.json beside the target; with it, one of `fixture_text`."""
    with tempfile.TemporaryDirectory() as d, made_up_bundle():
        target = os.path.join(d, "end_to_end.json")
        if fixture:
            with open(os.path.join(d, "fixture.json"), "w", encoding="utf-8") as fh:
                fh.write(fixture_text)
        if make_target_a_folder:
            os.mkdir(target)
        if locked:   # another run's lock
            open(os.path.join(d, make_end_to_end.LOCK_NAME), "w").close()
        was, make_end_to_end.TARGET = make_end_to_end.TARGET, target
        stopped = ""
        try:
            make_end_to_end.publish({"cases": []}, meta)
            raised = False
        except OSError:
            raised = True
        except SystemExit as e:
            raised, stopped = False, str(e)
        finally:
            make_end_to_end.TARGET = was
        left = sorted(n for n in os.listdir(d) if n not in ("end_to_end.json", "fixture.json"))
        held = ((not make_target_a_folder) and os.path.isfile(target)
                and json.load(open(target)) == {"cases": [], "fixture_sha256": PAIRED})
        return raised, left, held, stopped


def interrupted_after_move():
    """A Ctrl-C once the move is made: (the error that goes on, what is left beside the target, whether the target holds
    the new content). The Ctrl-C goes on, not the FileNotFoundError of removing a staged file the move took (CodeRabbit
    #321)."""
    with tempfile.TemporaryDirectory() as d, made_up_bundle():
        target = os.path.join(d, "end_to_end.json")
        with open(os.path.join(d, "fixture.json"), "w", encoding="utf-8") as fh:
            fh.write(PINNED_FIXTURE)
        real_replace = os.replace

        def replace_then_ctrl_c(src, dst):
            real_replace(src, dst)
            raise KeyboardInterrupt

        was, make_end_to_end.TARGET = make_end_to_end.TARGET, target
        os.replace = replace_then_ctrl_c
        try:
            make_end_to_end.publish({"cases": []}, MADE_UP_META)
            raised = None
        except BaseException as e:   # noqa: silent — the test reads which error went on
            raised = type(e).__name__
        finally:
            os.replace = real_replace
            make_end_to_end.TARGET = was
        left = sorted(n for n in os.listdir(d) if n not in ("end_to_end.json", "fixture.json"))
        return raised, left, os.path.isfile(target) and json.load(open(target)) == {"cases": [], "fixture_sha256": PAIRED}


def interrupted_at_unlock():
    """A Ctrl-C as the lock is removed, the content moved: (the error that goes on, what is left beside the target,
    whether the target holds the content, paired with the fixture.json beside it). The lock goes all the same, and the
    Ctrl-C goes on once it is gone; before, it stopped the removal, and the lock stopped every later run (CodeRabbit
    #321). The Ctrl-C is raised with signal.raise_signal, which runs the SIGINT handler on every system:
    os.kill(os.getpid(), SIGINT) ended the runner on Windows, before its report (CodeRabbit #321). A fixture.json is
    there, so the run moves its content before the lock goes: with none, it stopped before it staged anything, and the
    case passed without a move (CodeRabbit #321)."""
    with tempfile.TemporaryDirectory() as d, made_up_bundle():
        target = os.path.join(d, "end_to_end.json")
        with open(os.path.join(d, "fixture.json"), "w", encoding="utf-8") as fh:
            fh.write(PINNED_FIXTURE)
        real_unlink = os.unlink

        def ctrl_c_then_unlink(path, *args, **kwargs):
            if os.path.basename(path) == make_end_to_end.LOCK_NAME:
                signal.raise_signal(signal.SIGINT)
            return real_unlink(path, *args, **kwargs)

        was, make_end_to_end.TARGET = make_end_to_end.TARGET, target
        os.unlink = ctrl_c_then_unlink
        try:
            make_end_to_end.publish({"cases": []}, MADE_UP_META)
            raised = None
        except BaseException as e:   # noqa: silent — the test reads which error went on
            raised = type(e).__name__
        finally:
            os.unlink = real_unlink
            make_end_to_end.TARGET = was
        moved = os.path.isfile(target) and json.load(open(target)) == {"cases": [], "fixture_sha256": PAIRED}
        return raised, sorted(n for n in os.listdir(d) if n not in ("end_to_end.json", "fixture.json")), moved


def interrupted_in_section():
    """A Ctrl-C under the lock, as the content is moved: (the error that goes on, what is left beside the target, whether
    the target holds the content). The Ctrl-C is held from before the lock is made until it is removed, the move done,
    and goes on once the lock is gone: held only at the lock's creation and at its removal, one between the moves and
    the removal's own hold left the lock, and every later run stopped at it (CodeRabbit #321)."""
    with tempfile.TemporaryDirectory() as d, made_up_bundle():
        target = os.path.join(d, "end_to_end.json")
        with open(os.path.join(d, "fixture.json"), "w", encoding="utf-8") as fh:
            fh.write(PINNED_FIXTURE)
        real_replace = os.replace

        def ctrl_c_then_replace(src, dst):
            signal.raise_signal(signal.SIGINT)
            return real_replace(src, dst)

        was, make_end_to_end.TARGET = make_end_to_end.TARGET, target
        os.replace = ctrl_c_then_replace
        try:
            make_end_to_end.publish({"cases": []}, MADE_UP_META)
            raised = None
        except BaseException as e:   # noqa: silent — the test reads which error went on
            raised = type(e).__name__
        finally:
            os.replace = real_replace
            make_end_to_end.TARGET = was
        moved = os.path.isfile(target) and json.load(open(target)) == {"cases": [], "fixture_sha256": PAIRED}
        return raised, sorted(n for n in os.listdir(d) if n not in ("end_to_end.json", "fixture.json")), moved


def staged_cleanup_interrupted(how):
    """staged() whose cleanup a Ctrl-C comes into, as the staged file is removed: (the error that goes on, what is left in
    the folder, whether the target holds the content). The file goes all the same, and the move's own error goes on
    when the move failed (`how` "fails": the target a folder), the Ctrl-C once the cleanup is done when it worked
    ("moves") or when the block made no move ("stays"); before, the Ctrl-C skipped the removal (CodeRabbit #321)."""
    with tempfile.TemporaryDirectory() as d:
        target = os.path.join(d, "end_to_end.json")
        if how == "fails":
            os.mkdir(target)
        real_unlink = os.unlink

        def ctrl_c_then_unlink(path, *args, **kwargs):
            if os.path.basename(str(path)).startswith(".end_to_end."):
                signal.raise_signal(signal.SIGINT)
            return real_unlink(path, *args, **kwargs)

        os.unlink = ctrl_c_then_unlink
        try:
            with make_end_to_end.staged({"cases": []}, target) as tmp:
                if how != "stays":
                    os.replace(tmp, target)
            raised = None
        except BaseException as e:   # noqa: silent — the test reads which error went on
            raised = type(e).__name__
        finally:
            os.unlink = real_unlink
        moved = os.path.isfile(target) and json.load(open(target)) == {"cases": []}
        return raised, sorted(n for n in os.listdir(d) if n != "end_to_end.json"), moved


def staged_made_interrupted(outer):
    """A Ctrl-C as staged() makes its file (mkstemp), the block moving it over the target, with or without a hold of
    the caller's around it (`outer`, as publishing() holds a publication whole): (the error that goes on, what is left
    beside the target, whether the target holds the content). Inside a hold, the move is made and the Ctrl-C goes on
    once the hold is done; on 9798d57 staged()'s own hold raised it at its end, and no move was made (CodeRabbit #321,
    round 41). Alone, staged() raises it once its file is recorded, removed, and no move is made, as before."""
    with tempfile.TemporaryDirectory() as d:
        target = os.path.join(d, "end_to_end.json")
        real_mkstemp = make_end_to_end.tempfile.mkstemp

        def ctrl_c_in_mkstemp(*args, **kwargs):
            signal.raise_signal(signal.SIGINT)
            return real_mkstemp(*args, **kwargs)

        make_end_to_end.tempfile.mkstemp = ctrl_c_in_mkstemp
        try:
            with make_end_to_end.run_output.sigint_held() if outer else contextlib.nullcontext():
                with make_end_to_end.staged({"cases": []}, target) as tmp:
                    os.replace(tmp, target)
            raised = None
        except BaseException as e:   # noqa: silent — the test reads which error went on
            raised = type(e).__name__
        finally:
            make_end_to_end.tempfile.mkstemp = real_mkstemp
        moved = os.path.isfile(target) and json.load(open(target)) == {"cases": []}
        return raised, sorted(n for n in os.listdir(d) if n != "end_to_end.json"), moved


def publish_made_interrupted():
    """A Ctrl-C as publish() stages its content (mkstemp), under the lock: (the error that goes on, what is left beside
    the target, whether the target holds the content). The content is moved and the lock removed, and the Ctrl-C goes
    on then (CodeRabbit #321, round 41)."""
    with tempfile.TemporaryDirectory() as d, made_up_bundle():
        target = os.path.join(d, "end_to_end.json")
        with open(os.path.join(d, "fixture.json"), "w", encoding="utf-8") as fh:
            fh.write(PINNED_FIXTURE)
        real_mkstemp = make_end_to_end.tempfile.mkstemp

        def ctrl_c_in_mkstemp(*args, **kwargs):
            signal.raise_signal(signal.SIGINT)
            return real_mkstemp(*args, **kwargs)

        was, make_end_to_end.TARGET = make_end_to_end.TARGET, target
        make_end_to_end.tempfile.mkstemp = ctrl_c_in_mkstemp
        try:
            make_end_to_end.publish({"cases": []}, MADE_UP_META)
            raised = None
        except BaseException as e:   # noqa: silent — the test reads which error went on
            raised = type(e).__name__
        finally:
            make_end_to_end.tempfile.mkstemp = real_mkstemp
            make_end_to_end.TARGET = was
        left = sorted(n for n in os.listdir(d) if n not in ("end_to_end.json", "fixture.json"))
        held = os.path.isfile(target) and json.load(open(target)) == {"cases": [], "fixture_sha256": PAIRED}
        return raised, left, held


def staged_handoff_interrupted():
    """staged() given a Ctrl-C as its block ends, before its cleanup holds one: (the error that goes on, what is left in
    the folder, the holds asked for, each with whether it raises). The staged file goes all the same, and the Ctrl-C
    goes on; on 6db7112 it was raised outside the cleanup's try, and the file stayed (CodeRabbit #321)."""
    real_held, calls = make_end_to_end.run_output.sigint_held, []

    def held(reraise=True):
        calls.append(reraise)
        if len(calls) == 2:   # the cleanup's own hold, once the block is done: the Ctrl-C comes first
            raise KeyboardInterrupt
        return real_held(reraise)

    with tempfile.TemporaryDirectory() as d:
        make_end_to_end.run_output.sigint_held = held
        try:
            with make_end_to_end.staged({"cases": []}, os.path.join(d, "end_to_end.json")):
                pass
            raised = None
        except BaseException as e:   # noqa: silent — the test reads which error went on
            raised = type(e).__name__
        finally:
            make_end_to_end.run_output.sigint_held = real_held
        return raised, sorted(os.listdir(d)), calls


# ... and a run that read another models.json than the bundle's now stops under the lock, writing nothing and leaving
# no lock; one that finds another run's lock stops, the lock left as it was (CodeRabbit #321)
stale_run = published(False, meta=STALE)
locked_run = published(False, locked=True)
# ... and one with no fixture.json beside the target stops under the lock, nothing written and the lock gone: an
# end_to_end.json that names none (fixture_sha256 null) was written and refused by every run after it (CodeRabbit #321)
unpaired_run = published(False, fixture=False)
# ... and one beside a fixture.json whose rows were scored with another model than models.json pins, or that names no
# models, stops under the lock, nothing written and the lock gone: after a retrain that changed only live_safe_t120,
# end_to_end.json was published beside the old fixture (CodeRabbit #321). The key it reads is make_fixture.py's
old_rows_run = published(False, fixture_text=json.dumps({"a": [], make_end_to_end.FIXTURE_PINS: {"a": "0" * 64}}))
no_pins_run = published(False, fixture_text="{}")
# ... and one beside a fixture.json whose rows' features were built with other lists of the vocabulary than
# models.json's, or that names none, its pins the bundle's: a models.json whose campaign_top lost a value passed with
# the old rows (CodeRabbit #321)
PINNED = json.loads(PINNED_FIXTURE)
other_lists_run = published(False, fixture_text=json.dumps(dict(PINNED, **{
    make_end_to_end.FIXTURE_VOCAB: make_end_to_end.vocab_sha256(dict(MADE_UP_META["vocab"], campaign_top=[]))})))
no_vocab_run = published(False, fixture_text=json.dumps(
    {k: v for k, v in PINNED.items() if k != make_end_to_end.FIXTURE_VOCAB}))
# ... and one beside a fixture.json laid out for other inputs than models.json's, or that names none, its pins and
# lists the bundle's: a manifest that lost a feature published end_to_end.json and said it was done (CodeRabbit #321,
# round 48)
other_layout_run = published(False, fixture_text=json.dumps(dict(PINNED, **{
    make_end_to_end.FIXTURE_LAYOUT: {"a": make_end_to_end.layout_sha256({"features": ["viewport_width"]})}})))
no_layout_run = published(False, fixture_text=json.dumps(
    {k: v for k, v in PINNED.items() if k != make_end_to_end.FIXTURE_LAYOUT}))
# ... a layout read from the features and the levels alone, each in order: one feature gone, two the other way round,
# a level gone or moved, is another; another tree count or test figure is the same; none is the same as empty keys
LAID = {"features": ["viewport_width", "device"], "categorical": {"device": ["Desktop", "Mobile"]}, "trees": 119}
layout_ok = (make_end_to_end.layout_sha256(LAID) == make_end_to_end.layout_sha256(dict(LAID, trees=7, test_9_10_dec={}))
             and len({make_end_to_end.layout_sha256(x) for x in (
                 LAID, dict(LAID, features=["device"]), dict(LAID, features=["device", "viewport_width"]),
                 dict(LAID, categorical={"device": ["Desktop"]}),
                 dict(LAID, categorical={"device": ["Mobile", "Desktop"]}))}) == 5
             and make_end_to_end.layout_sha256(None) == make_end_to_end.layout_sha256({}))


def vocab_stale(fixture_text, vocab):
    """stale_vocab() of a fixture.json of `fixture_text` against a models.json with `vocab`."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "fixture.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(fixture_text)
        return make_end_to_end.stale_vocab(path, dict(MADE_UP_META, vocab=vocab))


# ... the lists alone: another source, export path or window of the same lists is the same vocabulary; another list, a
# value gone from one, or one in another order, is not; a fixture that cannot be read is stale (CodeRabbit #321)
vocab_ok = (not vocab_stale(PINNED_FIXTURE, MADE_UP_META["vocab"])
            and not vocab_stale(PINNED_FIXTURE, dict(MADE_UP_META["vocab"], source="export-b.csv",
                                                     window_start_utc="2026-12-01T00:00:00Z"))
            and vocab_stale(PINNED_FIXTURE, dict(MADE_UP_META["vocab"], campaign_top=[]))
            and vocab_stale(PINNED_FIXTURE, dict(MADE_UP_META["vocab"], dyn_codes=["s", "V"]))
            and vocab_stale(PINNED_FIXTURE, {k: v for k, v in MADE_UP_META["vocab"].items() if k != "landing_top"})
            and vocab_stale("not json", MADE_UP_META["vocab"]) and vocab_stale("[]", MADE_UP_META["vocab"])
            and make_fixture.VOCAB_LISTS == make_end_to_end.VOCAB_LISTS == ("dyn_codes", "landing_top", "campaign_top"))
extra_pin_run = published(False, fixture_text=json.dumps(
    {"a": [], make_end_to_end.FIXTURE_PINS: dict(json.loads(PINNED_FIXTURE)[make_end_to_end.FIXTURE_PINS], b=None)}))



def published_while_rewritten():
    """publish() with its fixture.json replaced by one of other pins right after its first read, as another hand could
    between reads: (the SystemExit it stopped with or "", whether the target names the fixture as first read, how many
    times fixture.json was opened). Read once, the sha256 and the three checks are of the same bytes; read again for
    each check, the sha256 named the fixture first read while the checks read another (CodeRabbit #321, round 49)."""
    real_open = open
    opened = []

    def open_then_rewrite(path, *args, **kwargs):
        if os.path.basename(str(path)) != "fixture.json":
            return real_open(path, *args, **kwargs)
        opened.append(path)
        with real_open(path, "rb") as fh:   # read and closed first: Windows replaces no file another handle holds open,
            data = fh.read()                # and the test stopped there (CodeRabbit #321, round 50)
        if len(opened) == 1:   # put in its place, a file of its own: the stream given back reads the first
            with real_open(f"{path}.other", "w", encoding="utf-8") as other:
                other.write(json.dumps({"a": [], make_end_to_end.FIXTURE_PINS: {"a": "0" * 64}}))
            os.replace(f"{path}.other", path)
        mode = args[0] if args else kwargs.get("mode", "r")
        return io.BytesIO(data) if "b" in mode else io.StringIO(data.decode(kwargs.get("encoding") or "utf-8"))

    with tempfile.TemporaryDirectory() as d, made_up_bundle():
        target = os.path.join(d, "end_to_end.json")
        with real_open(os.path.join(d, "fixture.json"), "w", encoding="utf-8") as fh:
            fh.write(PINNED_FIXTURE)
        was, make_end_to_end.TARGET = make_end_to_end.TARGET, target
        make_end_to_end.open = open_then_rewrite   # the module's own name for open: builtins' is left as it is
        stopped = ""
        try:
            make_end_to_end.publish({"cases": []}, MADE_UP_META)
        except SystemExit as e:
            stopped = str(e)
        finally:
            make_end_to_end.TARGET = was
            del make_end_to_end.open
        named = (os.path.isfile(target)
                 and json.load(real_open(target)) == {"cases": [], "fixture_sha256": PAIRED})
        return stopped, named, len(opened)


rewritten_run = published_while_rewritten()
publish_ok = (published(True)[:3] == (True, [], False) and published(False) == (False, [], True, "")
              and rewritten_run == ("", True, 1)
              and make_end_to_end.FIXTURE_PINS == make_fixture.PINS
              and all(run[:3] == (False, [], False) and "run tests/make_fixture.py" in run[3]
                      and "nothing written" in run[3] for run in (old_rows_run, no_pins_run, extra_pin_run))
              and "other LightGBM models than models.json pins for ['a']" in old_rows_run[3]
              and "for ['a']" in no_pins_run[3] and "for ['b']" in extra_pin_run[3]
              and all(run[:3] == (False, [], False) and "nothing written" in run[3]
                      and "built with other lists than models.json's vocabulary" in run[3]
                      for run in (other_lists_run, no_vocab_run)) and vocab_ok
              and all(run[:3] == (False, [], False) and "nothing written" in run[3]
                      and "laid out for other inputs than models.json's for ['a']" in run[3]
                      for run in (other_layout_run, no_layout_run)) and layout_ok
              and interrupted_after_move() == ("KeyboardInterrupt", [], True)
              and interrupted_at_unlock() == ("KeyboardInterrupt", [], True)
              and interrupted_in_section() == ("KeyboardInterrupt", [], True)
              and staged_cleanup_interrupted("fails")[:2] in (("IsADirectoryError", []), ("PermissionError", []))
              and staged_cleanup_interrupted("moves") == ("KeyboardInterrupt", [], True)
              and staged_cleanup_interrupted("stays") == ("KeyboardInterrupt", [], False)
              and staged_handoff_interrupted() == ("KeyboardInterrupt", [], [True, True, False])
              and staged_made_interrupted(True) == ("KeyboardInterrupt", [], True)
              and staged_made_interrupted(False) == ("KeyboardInterrupt", [], False)
              and publish_made_interrupted() == ("KeyboardInterrupt", [], True)
              and make_end_to_end.run_output._holds == []
              and stale_run[:3] == (False, [], False) and "models.json changed since this run read" in stale_run[3]
              and "nothing written" in stale_run[3]
              and locked_run[:3] == (False, [make_end_to_end.LOCK_NAME], False)
              and unpaired_run[:3] == (False, [], False) and "fixture.json is not there" in unpaired_run[3]
              and "run tests/make_fixture.py" in unpaired_run[3] and "nothing written" in unpaired_run[3]
              and "another make_fixture.py or make_end_to_end.py run" in locked_run[3])
# ... what the check finds changed: nothing, as read; models.json, read before it changed; the archive, replaced since
# the run read it, its model no longer the one models.json pins (CodeRabbit #321)
with made_up_bundle() as bundle:
    as_read = make_end_to_end.bundle_changed(MADE_UP_META)
    meta_changed = make_end_to_end.bundle_changed(STALE)
    made_up_archive(os.path.join(bundle, "models", "lightgbm.tar.gz"), b"B")
    archive_changed = make_end_to_end.bundle_changed(MADE_UP_META)
publish_ok = (publish_ok and as_read is None and meta_changed == "models.json changed"
              and archive_changed == "lightgbm.tar.gz no longer holds the models models.json pins (['a'])")


def lock_close_fails():
    """publish() whose close of the lock's descriptor fails, as an I/O error would: (the error number that goes on,
    what is left beside fixture.json). The lock is this run's from its open, so it goes with the run, nothing published;
    before, the run left it, and every later run stopped at it (CodeRabbit #321)."""
    with tempfile.TemporaryDirectory() as d, made_up_bundle():
        with open(os.path.join(d, "fixture.json"), "w", encoding="utf-8") as fh:
            fh.write(PINNED_FIXTURE)
        real_open, real_close = os.open, os.close
        lock_fds = []

        def recording_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if os.path.basename(path) == make_end_to_end.LOCK_NAME:
                lock_fds.append(fd)
            return fd

        def failing_close(fd):
            real_close(fd)
            if fd in lock_fds:
                raise OSError(5, "Input/output error")

        was, make_end_to_end.TARGET = make_end_to_end.TARGET, os.path.join(d, "end_to_end.json")
        os.open, os.close = recording_open, failing_close
        try:
            make_end_to_end.publish({"cases": []}, MADE_UP_META)
            raised = None
        except OSError as e:
            raised = e.errno
        finally:
            os.open, os.close = real_open, real_close
            make_end_to_end.TARGET = was
        return raised, len(lock_fds), sorted(n for n in os.listdir(d) if n != "fixture.json")


def trailer_read(cut):
    """What archive_texts reads of a made-up archive whose last `cut` bytes are gone, or the ReadError it refuses it
    with."""
    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "lightgbm.tar.gz")
        made_up_archive(archive, b"A" * 5000)
        with open(archive, "rb") as fh:
            data = fh.read()
        with open(archive, "wb") as fh:
            fh.write(data[:len(data) - cut])
        try:
            return make_end_to_end.archive_texts(archive)
        except tarfile.ReadError as e:
            return str(e)


def staged_close_fails():
    """staged() whose fdopen fails, and whose close of the raw descriptor then fails too, as an I/O error would: (the
    error number that goes on, what is left in the folder). The staged file goes all the same, and the close's error
    goes on after its removal; before, it skipped the removal (CodeRabbit #321)."""
    with tempfile.TemporaryDirectory() as d:
        real_fdopen, real_close = os.fdopen, os.close
        raw = []

        def failing_fdopen(fd, *args, **kwargs):
            raw.append(fd)
            raise OSError(24, "Too many open files")

        def failing_close(fd):
            real_close(fd)
            if fd in raw:
                raise OSError(5, "Input/output error")

        os.fdopen, os.close = failing_fdopen, failing_close
        try:
            with make_end_to_end.staged({"cases": []}, os.path.join(d, "end_to_end.json")):
                pass
            raised = None
        except OSError as e:
            raised = e.errno
        finally:
            os.fdopen, os.close = real_fdopen, real_close
        return raised, sorted(os.listdir(d))


def tar_member(name, data):
    """A tar member as tarfile writes it: its header block, then `data` padded to whole blocks."""
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info.tobuf(format=tarfile.DEFAULT_FORMAT) + data + tarfile.NUL * ((-len(data)) % tarfile.BLOCKSIZE)


def end_read(after):
    """What archive_texts reads of a made-up archive of one model followed by `after`, the gzip stream whole; or the
    ReadError it refuses it with."""
    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "lightgbm.tar.gz")
        with gzip.open(archive, "wb") as fh:
            fh.write(tar_member("a.txt", b"A" * 5000) + after)
        try:
            return make_end_to_end.archive_texts(archive)
        except tarfile.ReadError as e:
            return str(e)


def header_read(bad):
    """What archive_texts reads of a made-up archive whose model is followed, when `bad`, by a block that is no tar
    header (its checksum wrong) and a second copy of the model, the gzip stream whole; or the ReadError it refuses it
    with."""
    after = b"x" * tarfile.BLOCKSIZE + tar_member("a.txt", b"B" * 10) if bad else b""
    return end_read(after + tarfile.NUL * (2 * tarfile.BLOCKSIZE))


# ... and an archive whose gzip trailer alone is gone (its CRC and length, the last eight bytes), every model and the
# tar's end blocks whole, is refused: the read goes on to the stream's end; before, tarfile stopped at the end blocks,
# the models' hashes passed, and fixtures were published from it. The whole archive reads (CodeRabbit #321). So is one
# whose members end at a block that is no tar header, a second copy of the model after it: tarfile ended its list there
# without a word, and the copy was never seen; the same archive without them reads (CodeRabbit #321)
publish_ok = (publish_ok and lock_close_fails() == (5, 1, [])
              and trailer_read(0) == {"a": b"A" * 5000} and "cut short or broken" in str(trailer_read(8))
              and "no tar header" in str(header_read(True)) and header_read(False) == {"a": b"A" * 5000}
              # ... and one whose members end at one block of zeros, a second copy of the model after it, or at the
              # tar's two, data after them: tarfile ends its list at the first zero block, and what came after it went
              # unread. The end's two blocks, then zeros alone to the end of the tar's record, read (CodeRabbit #321)
              and "not at the two of the tar's end" in str(end_read(tarfile.NUL * tarfile.BLOCKSIZE + tar_member(
                  "a.txt", b"B" * 10) + tarfile.NUL * (2 * tarfile.BLOCKSIZE)))
              and "not at the two of the tar's end" in str(end_read(tarfile.NUL * tarfile.BLOCKSIZE))
              and all("data after the tar's end" in str(end_read(tarfile.NUL * (2 * tarfile.BLOCKSIZE + gap) + b"x"))
                      for gap in (0, 1 << 16))
              and end_read(tarfile.NUL * (20 * tarfile.BLOCKSIZE)) == {"a": b"A" * 5000}
              and end_read(tarfile.NUL * (2 * tarfile.BLOCKSIZE + (1 << 17))) == {"a": b"A" * 5000}
              # ... and a staged file whose descriptor fails to close is removed all the same (CodeRabbit #321)
              and staged_close_fails() == (5, []))
print(f"make_end_to_end.py leaves no staged file when its move fails, and moves it when it works, a Ctrl-C after the "
      f"move going on as itself; it moves it under make_fixture.py's lock, a bundle changed since it read it stopping "
      f"it, as does a missing fixture.json; its lock is its own from the open, and an archive without its gzip "
      f"trailer is refused: {publish_ok}")
if not publish_ok:
    failed.append("make_end_to_end.py publish")
# Every text model in lightgbm.tar.gz must be the one models.json pins, not only those the cases name: one model
# changed, missing from the archive, or not in models.json is reported, so make_fixture.py stops before it stages
# anything; the shipped archive and manifest agree (CodeRabbit #321)
PINS = {"models": {"a": {"lightgbm_sha256": hashlib.sha256(b"A").hexdigest()},
                   "b": {"lightgbm_sha256": hashlib.sha256(b"B").hexdigest()}}}
TEXTS = SHIPPED_TEXTS   # the first read's (above); None when it failed, and the checks of the shipped texts are skipped
pins_ok = (make_end_to_end.pin_mismatches(PINS, {"a": b"A", "b": b"B"}) == []
           and make_end_to_end.pin_mismatches(PINS, {"a": b"A", "b": b"B2"}) == ["b"]
           and make_end_to_end.pin_mismatches(PINS, {"a": b"A"}) == ["b"]
           and make_end_to_end.pin_mismatches(PINS, {"a": b"A", "b": b"B", "c": b"C"}) == ["c"]
           # a model models.json names with no pin, or an empty one, is one too, also when the archive lacks it
           # as well: the two agree on nothing there (CodeRabbit #321)
           and make_end_to_end.pin_mismatches({"models": {"a": PINS["models"]["a"], "b": {}}}, {"a": b"A"}) == ["b"]
           and make_end_to_end.pin_mismatches({"models": {"a": PINS["models"]["a"], "b": {"lightgbm_sha256": ""}}},
                                              {"a": b"A"}) == ["b"]
           and make_end_to_end.pin_mismatches({"models": {"a": PINS["models"]["a"], "b": {"lightgbm_sha256": None}}},
                                              {"a": b"A", "b": b"B"}) == ["b"]
           and (TEXTS is None
                or make_end_to_end.pin_mismatches(json.load(open(os.path.join(B, "models.json"))), TEXTS) == []))


# The controls below run on an archive and a models.json of their own, whole, every model of the bundle pinned: on the
# shipped ones, a model missing from the archive, which the check of the bundle above reports, failed each control
# again, and the pin altered below was taken for the one mismatch where it was one of two (CodeRabbit #321, round 46)
SYNTH_TEXTS = {name: f"the text model {name}\n".encode() for name in sorted(EXPECTED)}
SYNTH_META = {"models": {n: {"lightgbm_sha256": hashlib.sha256(t).hexdigest()} for n, t in SYNTH_TEXTS.items()}}


def built_from(members, meta=None, build=True):
    """(what archive_texts says of an archive of `members`, (name, bytes) pairs, or (name, bytes, tar type) for a member
    that is no regular file, and what build(meta) stops with on it, beside SYNTH_META as its models.json): "" for
    nothing. `build` False: the read alone, for an archive build() would take past its checks, to lightgbm."""
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "models"))
        with open(os.path.join(tmp, "models.json"), "w", encoding="utf-8") as fh:
            json.dump(SYNTH_META, fh)
        archive = os.path.join(tmp, "models", "lightgbm.tar.gz")
        with tarfile.open(archive, "w:gz") as out:
            for name, data, *kind in members:
                member = tarfile.TarInfo(name + ".txt")
                if kind:   # a link or a folder under a model's name: no data of its own
                    member.type, member.linkname = kind[0], "elsewhere.txt" if kind[0] == tarfile.SYMTYPE else ""
                    out.addfile(member)
                    continue
                member.size = len(data)
                out.addfile(member, io.BytesIO(data))
        try:
            make_end_to_end.archive_texts(archive)
            read = ""
        except ValueError as e:
            read = str(e)
        if not build:
            return read, None
        was = make_end_to_end.B, make_end_to_end.G
        make_end_to_end.B = make_end_to_end.G = tmp
        try:
            make_end_to_end.build(meta)
            stopped = ""
        except SystemExit as e:
            stopped = str(e)
        except ImportError as e:   # past the check: lightgbm needed
            stopped = f"no stop before lightgbm ({e})"
        except TypeError as e:   # a build() that takes no models.json of its caller
            stopped = repr(e)
        finally:
            make_end_to_end.B, make_end_to_end.G = was
    return read, stopped


# ... the made-up pair agrees, and each control below changes one thing of it alone
pins_ok = pins_ok and make_end_to_end.pin_mismatches(SYNTH_META, SYNTH_TEXTS) == []
# ... and build() stops on such an archive before it needs lightgbm, so before make_fixture.py stages anything: here an
# archive whose live_safe_t120 is another text (CodeRabbit #321)
stopped = built_from([(n, t + (b"\n" if n == "live_safe_t120" else b"")) for n, t in SYNTH_TEXTS.items()])[1]
pins_ok = pins_ok and "['live_safe_t120']" in stopped and "nothing written" in stopped
# ... and an archive that holds a model's name twice, an old text before the pinned one, is refused by the one reader
# both use, whatever the second copy holds: a dict kept the last, and the archive passed; the archive with each name
# once reads whole (CodeRabbit #321)
read_twice, built_twice = built_from([("live_safe_t120", b"an old model\n")] + list(SYNTH_TEXTS.items()))
pins_ok = (pins_ok and "live_safe_t120.txt twice" in read_twice and "live_safe_t120.txt twice" in built_twice
           and "nothing written" in built_twice and built_from(list(SYNTH_TEXTS.items()), build=False)[0] == "")
# ... and so is one that holds, beside the pinned model, a link or a folder under its name: the read skipped it, and
# the regular member passed the pin (CodeRabbit #321)
odd = [built_from(list(SYNTH_TEXTS.items()) + [("live_safe_t120", b"", kind)]) for kind in (tarfile.SYMTYPE,
                                                                                            tarfile.DIRTYPE)]
pins_ok = pins_ok and all("live_safe_t120.txt is no regular file" in read and "live_safe_t120.txt is no regular "
                          "file" in built and "nothing written" in built for read, built in odd)
# ... and build(meta) checks the archive against the models.json its caller read, not against a second read of the
# file: make_fixture.py passes the one it checked the pickles against, so a bundle replaced between two reads stops
# it. Here the file beside the archive agrees, the meta given pins another text for full_t0 (CodeRabbit #321)
META = json.load(open(os.path.join(B, "models.json")))
OTHER = {**SYNTH_META, "models": {**SYNTH_META["models"], "full_t0": {"lightgbm_sha256": "0" * 64}}}
given = built_from(list(SYNTH_TEXTS.items()), OTHER)[1]
# ... and make_fixture.main() gives build() the very models.json it checked the pickles against: run with its reading
# of the pickles and build() stood in for, the two get one object, models.json's content, and nothing is written past
# build(), whatever the call's spelling (CodeRabbit #321)
import make_fixture  # noqa: E402

seen = {}


def read_stand_in(src, meta):
    seen["read"] = meta
    return {"live_safe_t0": kept}, {}


def build_stand_in(meta=None):
    seen["build"] = meta
    raise SystemExit("build reached")


was = make_fixture.read_cases, make_end_to_end.build
make_fixture.read_cases, make_end_to_end.build = read_stand_in, build_stand_in
try:
    make_fixture.main("unused")
    reached = ""
except SystemExit as e:
    reached = str(e)
finally:
    make_fixture.read_cases, make_end_to_end.build = was
pins_ok = (pins_ok and "['full_t0']" in given and "nothing written" in given
           and reached == "build reached"
           and seen.get("build") is seen.get("read") and seen.get("read") == META)
print(f"make_end_to_end.py checks every model of lightgbm.tar.gz against models.json, and build() stops on one: "
      f"{pins_ok}")
if not pins_ok:
    failed.append("make_end_to_end.py pin_mismatches")
# ... and lays out each model's inputs as the LightGBM model it pins was fitted with, whatever the two manifests say of
# each other: both without viewport_width, the pins held, and make_fixture.py published fixtures for an input a column
# short of the model's (CodeRabbit #321, round 51). On the shipped archive and models.json: a feature left out or moved,
# a level moved, or the categorical features named in another order, is caught; build() stops on it before it needs
# lightgbm, so before make_fixture.py stages either file. Controls: the shipped layout passes, as does a model the
# archive lacks (the pins' to report), and a model with no categorical feature whose levels are null
def relaid(name, **fields):
    """models.json as shipped (META), `name`'s model with `fields` in place of its own."""
    meta = json.loads(json.dumps(META))
    meta["models"][name].update(fields)
    return meta


# (a model of the shipped bundle with viewport_width, the archive read whole: a copy of a bundle this runner cannot
# read whole, which its own checks report, skips these)
ONE = next((n for n in sorted(META["models"]) if SHIPPED_TEXTS is not None and n in SHIPPED_TEXTS
            and "viewport_width" in META["models"][n].get("features", []) and META["models"][n].get("categorical")),
           None)


def shipped_relaid_ok(name):
    """Whether the shipped layout of `name` passes, and each change of it above is caught."""
    m = META["models"][name]
    cats = m["categorical"]
    first = next(iter(cats))
    wrong = lambda **fields: make_end_to_end.booster_mismatches(relaid(name, **fields), SHIPPED_TEXTS)  # noqa: E731
    return (make_end_to_end.booster_mismatches(META, SHIPPED_TEXTS) == []
            and wrong(features=[f for f in m["features"] if f != "viewport_width"]) == [name]
            and wrong(features=m["features"][::-1]) == [name]
            and wrong(categorical=dict(cats, **{first: cats[first][::-1]})) == [name]
            # ... and the categorical features named in another order, their levels in the model's: each name beside
            # another feature's levels (CodeRabbit #321, round 51)
            and (len(cats) < 2 or wrong(categorical=dict(zip(reversed(list(cats)), cats.values()))) == [name])
            # ... while the same names and levels in another order, sorted by name as a formatter sorts an object's
            # keys, are the same layout, and pass; and one feature's levels moved to another feature's name, the names
            # in their order, is caught, campaign_top's levels under viewport_width (CodeRabbit #321, round 52)
            and (len(cats) < 2 or wrong(categorical=dict(reversed(list(cats.items())))) == [])
            and wrong(categorical=dict(sorted(cats.items()))) == []
            and wrong(categorical={("viewport_width" if f == list(cats)[-1] else f): v for f, v in cats.items()})
            == [name]
            and wrong(categorical=dict(list(cats.items())[:-1])) == [name]
            and make_end_to_end.booster_mismatches(META, {n: t for n, t in SHIPPED_TEXTS.items() if n != name}) == [])


booster_ok = ((ONE is None or shipped_relaid_ok(ONE))
              and make_end_to_end.booster_layout(b"tree\nversion=v4\n") == (None, None, None)
              and make_end_to_end.booster_mismatches(
                  {"models": {"a": {"features": ["n_V"], "categorical": {}}}},
                  {"a": b"tree\nfeature_names=n_V\n\npandas_categorical:null\n"}) == [])
LAID_TEXTS = {name: ("tree\nfeature_names=device n_V\n\n[categorical_feature: 0]\nend of parameters\n\n"
                     'pandas_categorical:[["Desktop", "Mobile"]]\n').encode() for name in sorted(EXPECTED)}
LAID_META = {"models": {n: {"lightgbm_sha256": hashlib.sha256(t).hexdigest(), "features": ["device", "n_V"],
                            "categorical": {"device": ["Desktop", "Mobile"]}} for n, t in LAID_TEXTS.items()}}
SHORT_META = json.loads(json.dumps(LAID_META))
SHORT_META["models"]["live_safe_t15"]["features"] = ["device"]
short_stop = built_from(list(LAID_TEXTS.items()), SHORT_META)[1]
booster_ok = (booster_ok and make_end_to_end.booster_mismatches(LAID_META, LAID_TEXTS) == []
              and "lays out the inputs of ['live_safe_t15'] otherwise than the LightGBM models" in short_stop
              and "nothing written" in short_stop)
print(f"make_end_to_end.py stops on a models.json that lays out a model's inputs otherwise than the LightGBM model it "
      f"pins, before it needs lightgbm: {booster_ok}")
if not booster_ok:
    failed.append("make_end_to_end.py layout of the pinned models")
# make_fixture.py stops before it writes a row that holds a number that is not finite, an infinite width say, in its
# features or its probability: JSON has no Infinity, and null would change the input; finite rows pass, and the file
# is written with allow_nan=False, as end_to_end.json is (CodeRabbit #321)
from make_fixture import require_finite  # noqa: E402


def finite_stop(cases):
    try:
        require_finite(cases)
    except SystemExit as e:
        return str(e)
    return None


INF_ROWS = fixture_rows([{"viewport_width": float("inf"), "n_V": 1}], [0.5], {}, ["viewport_width", "n_V"])[0]
INF_P = fixture_rows([{"viewport_width": 390.0, "n_V": 1}], [float("inf")], {}, ["viewport_width", "n_V"])[0]


def ROW_P(p):
    """A test row of one made-up visit whose LightGBM probability is `p`."""
    return fixture_rows([{"viewport_width": 390.0, "n_V": 1}], [p], {}, ["viewport_width", "n_V"])[0]


def staged_into(folder, cases, end_to_end, meta=MADE_UP_META):
    """make_fixture.publish() into `folder`, end_to_end.json's TARGET there too, with the made-up bundle read as `meta`:
    the error it stops with, or "", and what it leaves there."""
    was, make_end_to_end.TARGET = make_end_to_end.TARGET, os.path.join(folder, "end_to_end.json")
    try:
        with made_up_bundle():
            make_fixture.publish(os.path.join(folder, "fixture.json"), cases, end_to_end, make_end_to_end, meta)
        error = ""
    except (ValueError, SystemExit) as e:
        error = f"{type(e).__name__}: {e}"
    finally:
        make_end_to_end.TARGET = was
    return error, sorted(os.listdir(folder))


# ... and the staging itself writes no number that is not finite, in either file, whatever the checks before it
# passed: it stops, nothing left beside the two files, and the lock gone (CodeRabbit #321). One run publishes at a
# time: with another run's lock there it stops before it writes, the lock left as it was; with none, it writes both
# and removes its own (CodeRabbit #321)
with tempfile.TemporaryDirectory() as d:
    inf_cases = staged_into(d, {"full_t0": INF_ROWS}, {"cases": []})
    inf_e2e = staged_into(d, {"live_safe_t0": kept}, {"cases": [{"p_lightgbm": float("inf")}]})
    with open(os.path.join(d, ".make_fixture.lock"), "w"):
        pass
    locked_out = staged_into(d, {"live_safe_t0": kept}, {"cases": []})
    os.unlink(os.path.join(d, ".make_fixture.lock"))
    # a run that read an older bundle (another models.json than the bundle's now) stops under the lock: nothing
    # written, the lock gone (CodeRabbit #321)
    stale_pair = staged_into(d, {"live_safe_t0": kept}, {"cases": []}, meta=STALE)
    written = staged_into(d, {"live_safe_t0": kept}, {"cases": []})
    # ... the pair it writes: end_to_end.json names the fixture.json moved in with it (CodeRabbit #321)
    written_pair = (json.load(open(os.path.join(d, "end_to_end.json")))["fixture_sha256"]
                    == make_end_to_end.file_sha256(os.path.join(d, "fixture.json")) is not None)
    # ... and fixture.json names the LightGBM model each model's rows were scored with, the bundle's pin of it
    # (make_fixture.PINS) (CodeRabbit #321)
    named_pins = staged_into(d, {"a": kept}, {"cases": []})
    written_pins = (named_pins == ("", ["end_to_end.json", "fixture.json"])
                    and json.load(open(os.path.join(d, "fixture.json"))).get(make_fixture.PINS)
                    == {"a": MADE_UP_META["models"]["a"]["lightgbm_sha256"]}
                    # ... and the vocabulary its rows' features were built with, models.json's lists, which a
                    # standalone make_end_to_end.py checks (CodeRabbit #321)
                    and json.load(open(os.path.join(d, "fixture.json"))).get(make_end_to_end.FIXTURE_VOCAB)
                    == make_end_to_end.vocab_sha256(MADE_UP_META["vocab"])
                    # ... and the inputs each model's rows were laid out for (CodeRabbit #321, round 48)
                    and json.load(open(os.path.join(d, "fixture.json"))).get(make_end_to_end.FIXTURE_LAYOUT)
                    == {"a": make_end_to_end.layout_sha256(MADE_UP_META["models"]["a"])})
finite_ok = (INF_ROWS[0]["features"]["viewport_width"] == float("inf")
             and "full_t0" in (finite_stop({"live_safe_t0": kept, "full_t0": INF_ROWS}) or "")
             and "live_safe_t0" not in (finite_stop({"live_safe_t0": kept, "full_t0": INF_ROWS}) or "live_safe_t0")
             and "full_t0" in (finite_stop({"full_t0": INF_P}) or "")
             and finite_stop({"live_safe_t0": kept, "full_t0": kept[:1]}) is None
             # ... and a probability outside [0, 1] stops it too, 0 and 1 kept (CodeRabbit #321, round 47)
             and all("outside 0 to 1" in (finite_stop({"full_t0": ROW_P(p)}) or "") for p in (1.5, -0.5, 1.0000001))
             and all(finite_stop({"full_t0": ROW_P(p)}) is None for p in (0.0, 1.0, 0.5))
             and inf_cases[0].startswith("ValueError") and inf_cases[1] == []
             and inf_e2e[0].startswith("ValueError") and inf_e2e[1] == []
             and "another make_fixture.py or make_end_to_end.py run" in locked_out[0]
             and locked_out[1] == [".make_fixture.lock"]
             and "models.json changed since this run read" in stale_pair[0] and stale_pair[1] == []
             and written == ("", ["end_to_end.json", "fixture.json"]) and written_pair and written_pins)
print(f"make_fixture.py stops on a row with a number that is not finite, and writes no Infinity, and names the "
      f"models its rows were scored with: {finite_ok}")
if not finite_ok:
    failed.append("make_fixture.py numbers that are not finite")

# A Ctrl-C at any line of the staging and the moves, the handoff of a staged file's path from the staging to the move
# among them: no staged file is left, nor the lock, by make_end_to_end.py alone or under make_fixture.py. Before, one
# that came once end_to_end.json was staged and before its path was kept left .end_to_end.*.json (CodeRabbit #321)
STAGING = {("make_end_to_end.py", "staged"), ("make_end_to_end.py", "publish"), ("make_fixture.py", "publish")}


def open_descriptors():
    """How many descriptors this process holds, where the system lists them (/proc/self/fd); None elsewhere."""
    gc.collect()   # a file object an unwound frame held is closed with it
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:   # noqa: silent — no list here: the sweep checks the files it leaves alone
        return None


def interrupted_everywhere(run):
    """`run(folder)` once per line it runs in STAGING, a KeyboardInterrupt raised at that line, each time in a folder of
    its own: (the staged files and locks the runs left, and the descriptors, where the system lists them, the number of
    runs, the lines the last run met). The last run meets no such line left and ends as it would, every line before
    it met once by a Ctrl-C: a run that went on past the sweep's Ctrl-C as if none came, catching it and returning, is
    counted with what was left, and the sweep goes on; on 79e910e it ended the sweep there, the lines after it never
    met, and the check passed (CodeRabbit #321). A descriptor left open shows in no folder: the
    raw one mkstemp gives, before the file object takes it, was (CodeRabbit #321). A KeyboardInterrupt the sweep did not
    raise, an operator's Ctrl-C or the run's own, stops the sweep, raised on: it was counted as the sweep's, and a run
    that kept raising one kept the sweep going (CodeRabbit #321). The lines swept are those a run with no Ctrl-C meets:
    Python turns a trace function off once it raises, so a line of the cleanup met only after a Ctrl-C gets none of its
    own here; those are the directed tests' (CodeRabbit #321, round 45)."""
    left, k = [], 0
    while True:
        k += 1
        lines = [0]
        raised = [False]   # whether at_line raised this run's KeyboardInterrupt

        def at_line(frame, event, arg):
            if event == "line":
                lines[0] += 1
                if lines[0] == k:
                    raised[0] = True
                    raise KeyboardInterrupt
            return at_line

        def tracer(frame, event, arg):
            code = frame.f_code
            return at_line if (os.path.basename(code.co_filename), code.co_name) in STAGING else None

        before = open_descriptors()
        with tempfile.TemporaryDirectory() as d:
            sys.settrace(tracer)
            try:
                run(d)
                stopped = False
            except KeyboardInterrupt:
                if not raised[0]:   # not the sweep's: it stops the sweep (the docstring)
                    raise
                stopped = True
            finally:
                sys.settrace(None)
            left += [n for n in os.listdir(d) if n.startswith((".end_to_end.", ".fixture.", make_end_to_end.LOCK_NAME))]
        after = open_descriptors()
        if before is not None and after != before:
            left.append(f"{after - before} descriptor(s) left open by a stop at line {k}")
        if not stopped:
            if raised[0]:
                left.append(f"the Ctrl-C at line {k} was caught, and the run went on as if none came")
                continue
            return left, k, lines[0]


def end_to_end_alone(folder):
    with open(os.path.join(folder, "fixture.json"), "w", encoding="utf-8") as fh:   # the one it is published beside
        fh.write(PINNED_FIXTURE)
    was, make_end_to_end.TARGET = make_end_to_end.TARGET, os.path.join(folder, "end_to_end.json")
    try:
        with made_up_bundle():
            make_end_to_end.publish({"cases": []}, MADE_UP_META)
    finally:
        make_end_to_end.TARGET = was


alone_left, alone_runs, alone_lines = interrupted_everywhere(end_to_end_alone)
pair_left, pair_runs, pair_lines = interrupted_everywhere(
    lambda folder: staged_into(folder, {"live_safe_t0": kept}, {"cases": []}))


# ... and a Ctrl-C a run catches, going on as if none came, is counted with what was left, and the sweep goes on to the
# last line: here a step whose second line's Ctrl-C is caught (CodeRabbit #321, round 39). The sweep met every line of
# each run above once, the last run meeting none left
def swallowing_step():
    done = 1
    try:
        done += 1
    except KeyboardInterrupt:
        return done
    return done


STAGING.add((os.path.basename(__file__), "swallowing_step"))
try:
    swallow_left, swallow_runs, swallow_lines = interrupted_everywhere(lambda folder: swallowing_step())
finally:
    STAGING.discard((os.path.basename(__file__), "swallowing_step"))
swallow_ok = (len(swallow_left) == 1 and "was caught, and the run went on as if none came" in swallow_left[0]
              and swallow_lines == swallow_runs - 1 >= 3)

# ... and a KeyboardInterrupt the sweep did not raise stops it, raised on: a run that raises one of its own, here its
# first three times, then ends, is run once (CodeRabbit #321)
own_calls = [0]


def own_interrupt(folder):
    own_calls[0] += 1
    if own_calls[0] <= 3:
        raise KeyboardInterrupt


try:
    interrupted_everywhere(own_interrupt)
    own_stopped = False
except KeyboardInterrupt:
    own_stopped = True
handoff_ok = (alone_left == [] and pair_left == [] and alone_runs > 10 and pair_runs > alone_runs
              and alone_lines == alone_runs - 1 and pair_lines == pair_runs - 1 and swallow_ok
              and own_stopped and own_calls[0] == 1)
print(f"a Ctrl-C at any of the {alone_runs - 1} lines make_end_to_end.py's staging and move meet with none, and of "
      f"the {pair_runs - 1} of make_fixture.py's, leaves no staged file nor the lock, nor a descriptor open (the lines "
      f"of their cleanup after one: the directed tests), and one the sweep did not raise stops it ({own_stopped}): "
      f"{handoff_ok}")
if not handoff_ok:
    failed.append(f"a Ctrl-C during the staging leaves {sorted(set(alone_left + pair_left))}, or one of the run's own "
                  f"did not stop the sweep ({own_calls[0]} runs)")


def held_out_problem(lgb_manifest, vocab):
    """What the LightGBM manifest says wrongly of its vocabulary's test period, by the vocabulary's own record (until_utc,
    build_vocab.py --until; none, counted on the whole export): whether the lists were counted with the test period's
    visits, and, while they were, a note that the test metrics were not fully held out (CodeRabbit #321)."""
    test_start = datetime.fromisoformat(lgb_manifest["periods_utc"]["test"][0]).replace(tzinfo=timezone.utc)
    with_test = "until_utc" not in vocab or datetime.fromisoformat(vocab["until_utc"]) > test_start
    if lgb_manifest["vocab"].get("test_period_included") is not with_test:
        return f"vocab.test_period_included is not {with_test}"
    if with_test and "not fully held out" not in lgb_manifest.get("test_metrics_note", ""):
        return "the test metrics are not qualified"
    return None


LGB_MANIFEST = json.load(open(os.path.join(G, "models", "models.json"), encoding="utf-8"))
FROZEN = json.load(open(os.path.join(G, "frozen_vocab.json"), encoding="utf-8"))
# The shipped manifest and vocabulary are checked by the rule alone, whichever way a retrain counted the lists: the
# vocabulary of today's bundle, counted on the whole export (no until_utc), needs the flag true and the note, and one
# counted --until the first test day would need the flag false (CodeRabbit #321)
held_out = held_out_problem(LGB_MANIFEST, FROZEN)
# Controls, on a made-up manifest with fixed dates, so a retrain that moves the test period leaves them as they are: a
# vocabulary counted --until the first test day needs the flag false and no note; one counted after it, true and the
# note; a manifest without the note, or with the flag off, against the whole export, is caught (CodeRabbit #321)
MADE_UP = {"periods_utc": {"test": ["2026-12-09", "2026-12-10 07:00"]}, "vocab": {"test_period_included": True},
           "test_metrics_note": "the vocabulary was counted with the test period: not fully held out"}
fit_only = dict(MADE_UP, vocab={"test_period_included": False})
whole = {"dyn_codes": [], "landing_top": [], "campaign_top": []}
held_out_ok = (held_out is None
               and held_out_problem(MADE_UP, whole) is None
               and held_out_problem(fit_only, dict(whole, until_utc="2026-12-09T00:00:00+00:00")) is None
               and held_out_problem(MADE_UP, dict(whole, until_utc="2026-12-10T00:00:00+00:00")) is None
               and held_out_problem(MADE_UP, dict(whole, until_utc="2026-12-09T00:00:00+00:00")) is not None
               and held_out_problem(fit_only, whole) is not None
               and held_out_problem({k: v for k, v in MADE_UP.items() if k != "test_metrics_note"}, whole) is not None)
# ... and states the final fit's period, fit and stop together, as train_final.py fits the saved models on them: fit
# alone is early stopping's training part, three days short (CodeRabbit #321, round 44)
PERIODS = LGB_MANIFEST["periods_utc"]
TRAIN_FINAL_TEXT = open(os.path.join(G, "train_final.py"), encoding="utf-8").read()


def final_rows(text, parts):
    """Which rows of made-up `parts` ("fit", "stop", "test") train_final.py's `text` fits its saved models on, by its
    own selection: its assignments of fit, stop and te, and of final, run on them; None when it has no such two. The
    rows chosen are checked, not how the line is spelled: "final = stop | fit" chooses the same rows, and failed the
    check of the text (CodeRabbit #321, round 51)."""
    import numpy as np
    chosen = [node for node in ast.walk(ast.parse(text)) if isinstance(node, ast.Assign) and len(node.targets) == 1
              and ast.unparse(node.targets[0]) in ("fit, stop, te", "(fit, stop, te)", "final")]
    if sorted(ast.unparse(node.targets[0]).strip("()") for node in chosen) != ["final", "fit, stop, te"]:
        return None
    scope = {"prt": np.array(parts)}
    exec(compile(ast.Module(body=sorted(chosen, key=lambda node: node.lineno), type_ignores=[]), "train_final.py",
                 "exec"), scope)
    return [bool(x) for x in scope["final"]]


def written_periods(text, periods):
    """The periods train_final.py's `text` writes to its manifest, the value of its "periods_utc" key run on made-up
    `periods` (P); None unless the text has one such value, or it reads a name other than P. The period is checked, not
    how the line is spelled: a formatter that split "dict(P, final_fit=...)" over lines failed the check of the text
    (CodeRabbit #321, round 52)."""
    values = [v for node in ast.walk(ast.parse(text)) if isinstance(node, ast.Dict)
              for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant) and k.value == "periods_utc"]
    if len(values) != 1:
        return None
    try:
        return eval(compile(ast.Expression(values[0]), "train_final.py", "eval"),   # the repository's own file
                    {"__builtins__": {}, "dict": dict, "P": periods})
    except NameError:   # noqa: silent — a name other than P: no period this check can read, None
        return None


MADE_UP_PERIODS = {"fit": ["f0", "f1"], "stop": ["s0", "s1"], "test": ["t0", "t1"]}
WANT_PERIODS = dict(MADE_UP_PERIODS, final_fit=("f0", "s1"))
PARTS = ["fit", "stop", "test", "fit", "stop"]
held_out_ok = (held_out_ok and PERIODS.get("final_fit") == [PERIODS["fit"][0], PERIODS["stop"][1]]
               and written_periods(TRAIN_FINAL_TEXT, MADE_UP_PERIODS) == WANT_PERIODS
               and final_rows(TRAIN_FINAL_TEXT, PARTS) == [True, True, False, True, True])
# Controls, on a made-up manifest: the same period over lines passes, and fit alone, or another name, fails
MADE_UP_MANIFEST = 'manifest = {{"x": 1, "periods_utc": {}}}\n'
held_out_ok = (held_out_ok
               and written_periods(MADE_UP_MANIFEST.format('dict(\n    P,\n    final_fit=(P["fit"][0], '
                                                           'P["stop"][1]),\n)'), MADE_UP_PERIODS) == WANT_PERIODS
               and written_periods(MADE_UP_MANIFEST.format('dict(P, final_fit=(P["fit"][0], P["fit"][1]))'),
                                   MADE_UP_PERIODS) != WANT_PERIODS
               and written_periods(MADE_UP_MANIFEST.format('dict(Q, final_fit=(Q["fit"][0], Q["stop"][1]))'),
                                   MADE_UP_PERIODS) is None)
# Controls, on a made-up loop: the same rows spelled the other way round pass, and fit alone, the test days among them,
# or no final, fail
MADE_UP_LOOP = 'for t in (0,):\n    fit, stop, te = prt == "fit", prt == "stop", prt == "test"\n    {}\n'
held_out_ok = (held_out_ok
               and final_rows(MADE_UP_LOOP.format("final = stop | fit"), PARTS) == [True, True, False, True, True]
               and final_rows(MADE_UP_LOOP.format("final = fit"), PARTS) == [True, False, False, True, False]
               and final_rows(MADE_UP_LOOP.format("final = fit | stop | te"), PARTS) == [True] * 5
               and final_rows(MADE_UP_LOOP.format("whole = fit | stop"), PARTS) is None)
print(f"models/models.json says whether its vocabulary was counted with the test period, and qualifies the test "
      f"metrics while it was, and states the final fit's period: {held_out_ok}"
      f"{'' if held_out is None else f' ({held_out})'}")
if not held_out_ok:
    failed.append("models/models.json vocabulary and test period")
# This runner, on copies of the bundle it cannot read whole, runs on to its report, never stopped on a traceback
# (CodeRabbit #321). Not in a copy's own run (GEN3_ONNX_RUNNER_COPY).
# - An archive that holds live_safe_t120 twice: reported once, as its one read refused it, and the checks that need
#   the archive's texts skipped. Only when the shipped archive was read and holds live_safe_t120: a copy of one that
#   could not be read would hold that name once, and fail for another reason (reported above) (CodeRabbit #321).
# - An archive that is no tar archive, or none at all: reported once so too; before, only a name held twice was caught,
#   and these stopped the run before its report (CodeRabbit #321). So is one whose gzip stream ends after its two first
#   bytes (archive_texts: an EOFError) (CodeRabbit #321), and none at all in the checkout itself, this runner run as
#   it is, its own checks of copies included (CodeRabbit #321).
# - A bundle without live_safe_t15: the model reported missing, the checks at 15 s skipped and said so, and the end to
#   end cases of that model reported; before, site.models[15] stopped the run on a KeyError (CodeRabbit #321).
# - A bundle without full_t0: the model reported missing, and the check of a pin altered in full_t0 skipped; before,
#   its lookup stopped the run on a KeyError before its report (CodeRabbit #321).
# - An archive that could not be read says its pins' comparison was skipped, not that they match (CodeRabbit #321).
# What a copy of this runner reads, at its path in gen3/ (copy_run): the modules it and its imports load, the
# vocabulary, the archive and both manifests, the ONNX models and the fixtures, and train_final.py, whose final fit the
# manifest's check reads (CodeRabbit #321, round 44). Nothing else of gen3/ is copied: a retrain's output kept there,
# or anything else, is no copy's to hold, and copying it could fill the disk before the runner reports (CodeRabbit
# #321). A file the checkout lacks is not copied, as the copy of the whole folder did not.
RUNNER_FILES = ("gen3_features.py", "frozen_vocab.json", "run_output.py", "train_final.py",
                os.path.join("models", "lightgbm.tar.gz"),
                os.path.join("models", "models.json"), os.path.join("onnx", "gen3_onnx.py"),
                os.path.join("onnx", "models.json"))
RUNNER_TESTS = ("test_python.py", "make_end_to_end.py", "make_fixture.py", "fixture.json", "end_to_end.json",
                "number_strings.json")


def runner_models(source):
    """The ONNX models the manifest of `source` (gen3/, its onnx/models.json) names, each at its path from `source`,
    sorted: the files of onnx/site and onnx/offline this runner loads, and no other one there, a backup model kept
    beside them say, which a copy of the whole folders took into every child's checkout, where it could fill the disk
    before the runner reported (CodeRabbit #321). A path that leaves onnx/ is none of them."""
    with open(os.path.join(source, "onnx", "models.json"), encoding="utf-8") as fh:
        files = [m.get("file") for m in json.load(fh)["models"].values()]
    rels = {os.path.normpath(os.path.join("onnx", f)) for f in files if isinstance(f, str)}
    return sorted(r for r in rels if not os.path.isabs(r) and r.split(os.sep)[0] == "onnx")


def runner_copy(copy, source=G):
    """The files this runner reads, copied from `source` (gen3/, G) into `copy`, each at its own path: of the models'
    folders, the models the manifest names alone (runner_models)."""
    tests = tuple(os.path.join("onnx", "tests", n) for n in RUNNER_TESTS)
    for rel in RUNNER_FILES + tests + tuple(runner_models(source)):
        if os.path.exists(os.path.join(source, rel)):
            os.makedirs(os.path.dirname(os.path.join(copy, rel)), exist_ok=True)
            shutil.copy2(os.path.join(source, rel), os.path.join(copy, rel))


# How long a copy's run may take: the slowest, with this runner's own checks of copies, takes a few minutes
COPY_RUN_S = 1200


def copy_group(inside_copy=None):
    """How copy_run starts a copy's run on POSIX: from this runner, in a session of its own, so that its deadline stops
    the run and every process the run started (stop_session); from a runner that is itself a copy (`inside_copy`, read
    from GEN3_ONNX_RUNNER_COPY when None), in a process group of its own inside that copy's session, so that its own
    deadline stops its run alone (killpg) while the outer deadline still stops them all. A session of its own there
    escaped the outer deadline, which stopped the outer copy's group alone, and its run went on in a copy being removed
    (CodeRabbit #321, round 48)."""
    inside = os.environ.get("GEN3_ONNX_RUNNER_COPY") is not None if inside_copy is None else inside_copy
    return {"process_group": 0} if inside else {"start_new_session": True}


# How long the listings of one stop may take in all (stop_session)
STOP_SCAN_S = 60


def stop_session(sid, within=STOP_SCAN_S):
    """Every process of the session `sid` killed (SIGKILL): the copy's run, the first of its session, and every process
    it started, those in process groups of their own among them (copy_group). Listed again until none is left, so one
    started as the others were killed is killed too; ps lists them, os.getsid() tells their session (CodeRabbit #321,
    round 48). The run's group gone already, its runner ended and reaped, is no session gone: the scan goes on, and a
    process it left in a group of its own, holding the run's output open, is killed; the ProcessLookupError stopped
    the scan before it, the process left running (CodeRabbit #321, round 49). It returns True only after a whole scan
    in which every process listed was read and none was of the session: a process listed and gone before its session
    was read could have started one after the listing, of the session, which the next scan finds; a scan that missed it
    so returned, the child still running and holding the run's output open (CodeRabbit #321, round 50). A listing ps
    failed to make is no scan: its empty output read as one returned at once, a process of the session left running
    (CodeRabbit #321, round 51). A zombie is as good as gone, its files closed: the run itself is one until copy_run
    reaps it, after the stop, and was killed again at every scan; and so is the ps that made the listing, gone before
    its session was read, which made every scan again: no stop of a real run returned True (CodeRabbit #321, round 51).
    False when 50 scans did not get there, or when their listings took longer than `within` seconds in all: a ps that
    started and never ended held the stop, and copy_run with it, its report and the copy's removal never reached; it
    is killed and reaped, and the stop said unseen (CodeRabbit #321, round 52)."""
    until = time.monotonic() + within
    try:
        os.killpg(sid, signal.SIGKILL)   # the run's own group first: the copy's runner starts no more
    except ProcessLookupError:   # noqa: silent — that group is gone, not the session: its scan below goes on
        pass
    for _ in range(50):
        lister = subprocess.Popen(["ps", "-A", "-o", "pid=,stat="], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True)
        try:
            listing = lister.communicate(timeout=max(0.0, until - time.monotonic()))[0]
        except subprocess.TimeoutExpired:   # noqa: silent — the stop not seen whole: False, which copy_run says
            lister.kill()
            lister.communicate()
            return False
        if lister.returncode != 0:   # no listing, nothing known of the session: listed again
            continue
        listed = [line.split() for line in listing.splitlines()]
        left, unread = [], False
        for pid in (int(x[0]) for x in listed if x and x[0].isdigit() and not (len(x) > 1 and x[1].startswith("Z"))):
            try:
                if pid not in (os.getpid(), lister.pid) and os.getsid(pid) == sid:
                    os.kill(pid, signal.SIGKILL)
                    left.append(pid)
            except ProcessLookupError:   # noqa: silent — gone meanwhile: the scan is made again (above)
                unread = True
            except PermissionError:   # noqa: silent — another user's process, of no session of this run's
                continue
        if not left and not unread:
            return True
    return False


def copy_run(prepare, parent=False, timeout=COPY_RUN_S):
    """(exit code, FAILED lines, stderr) of this runner on a copy of the bundle that `prepare(copy)` changed; with
    `parent`, run as this one is, with its own checks of copies (below), save this one, which it would run again. The
    line that gives the pins' comparison is kept in PINS_LINES, by `prepare`. A run still going after `timeout` seconds
    is stopped, its copy removed, and its exit code None, with a FAILED line that says so: one stalled in ONNX Runtime
    held this one with it, its report and the copy's removal never reached (CodeRabbit #321, round 44). On POSIX the run
    is stopped with every process it started (copy_group): run() stopped the first alone, and a runner it had started
    went on in a copy being removed (CodeRabbit #321, round 47); and so are the runs of a copy run as this one is
    (`parent`), which runs copies of its own (CodeRabbit #321, round 48)."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "gen3")
        runner_copy(copy)
        prepare(copy)
        env = dict(os.environ, GEN3_ONNX_RUNNER_COPY="parent" if parent else "1")
        posix = os.name == "posix"
        group = copy_group() if posix else {}
        run = subprocess.Popen([sys.executable, "-I", os.path.join(copy, "onnx", "tests", "test_python.py")],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, **group)

        def stop():
            """The run stopped with what it started, while its first process holds the ids (copy_group): whether it
            is known stopped, every process of its session seen gone (stop_session) (CodeRabbit #321, round 51)."""
            if posix and group.get("start_new_session"):
                return stop_session(run.pid)
            if posix:
                try:
                    os.killpg(run.pid, signal.SIGKILL)
                except ProcessLookupError:   # noqa: silent — its group gone already: nothing of it left to stop
                    pass
            else:
                run.kill()
            return True

        try:
            out, err = run.communicate(timeout=timeout)
            code = run.returncode
        except subprocess.TimeoutExpired:
            stopped = stop()
            # ... its output read for a while only: a process the stop missed, holding the pipes, kept this runner
            # waiting with no end (CodeRabbit #321, round 50)
            try:
                out, err = run.communicate(timeout=30)
            except subprocess.TimeoutExpired as e:
                run.kill()
                out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
                err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
                out += "\nFAILED: this runner on a copy left a process holding its output once stopped\n"
            # ... and a stop that could not see every process of the run gone says so, never a clean stop (CodeRabbit
            # #321, round 51)
            if not stopped:
                out += "\nFAILED: this runner on a copy was stopped, but not every process it started was seen gone\n"
            code = None
            out += f"\nFAILED: this runner on a copy did not end in {timeout} s, and was stopped\n"
        except BaseException:
            # ... and a Ctrl-C (or any other error) while it runs stops it so too, and reaps it, before its copy is
            # removed and the error goes on: the copy's folder was removed with its run still going in it
            # (CodeRabbit #321, round 50)
            stop()
            run.wait()
            raise
    PINS_LINES[prepare.__name__] = [line for line in out.splitlines()
                                    if line.startswith("lightgbm_sha256 of both manifests is that of lightgbm.tar.gz:")]
    return code, [line for line in out.splitlines() if line.startswith("FAILED:")], err


PINS_LINES = {}


# The copies' manifests without a model, written whether or not the checkout's has it: a checkout already without it
# reaches the parent's FAILED report, where del stopped the parent on a KeyError (CodeRabbit #321)
def no_full_t0(copy):
    path = os.path.join(copy, "onnx", "models.json")
    manifest = json.load(open(path, encoding="utf-8"))
    manifest["models"].pop("full_t0", None)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)


def no_fixture(copy):
    os.remove(os.path.join(copy, "onnx", "tests", "fixture.json"))


def no_end_to_end(copy):   # the file gone, whether the copy has it or not, as no_archive (CodeRabbit #321)
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(copy, "onnx", "tests", "end_to_end.json"))


def twice(copy):
    with tarfile.open(os.path.join(copy, "models", "lightgbm.tar.gz"), "w:gz") as out:
        for name, data in [("live_safe_t120", b"an old model\n")] + list((SHIPPED_TEXTS or {}).items()):
            member = tarfile.TarInfo(name + ".txt")
            member.size = len(data)
            out.addfile(member, io.BytesIO(data))


def archive_without_full_t0(copy):   # the shipped archive, read whole, but for full_t0's model
    with tarfile.open(os.path.join(copy, "models", "lightgbm.tar.gz"), "w:gz") as out:
        for name, data in (SHIPPED_TEXTS or {}).items():
            if name != "full_t0":
                member = tarfile.TarInfo(name + ".txt")
                member.size = len(data)
                out.addfile(member, io.BytesIO(data))


def no_tar(copy):
    with open(os.path.join(copy, "models", "lightgbm.tar.gz"), "wb") as fh:
        fh.write(b"no tar archive\n")


def no_archive(copy):   # the archive gone, whether the checkout has it or not (CodeRabbit #321)
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(copy, "models", "lightgbm.tar.gz"))


def truncated(copy):   # a gzip stream cut after its two first bytes, which stopped the run on an EOFError (CodeRabbit #321)
    with open(os.path.join(copy, "models", "lightgbm.tar.gz"), "wb") as fh:
        fh.write(b"\x1f\x8b")


def no_t15(copy):
    path = os.path.join(copy, "onnx", "models.json")
    manifest = json.load(open(path, encoding="utf-8"))
    manifest["models"].pop("live_safe_t15", None)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)


def no_t30(copy):
    path = os.path.join(copy, "onnx", "models.json")
    manifest = json.load(open(path, encoding="utf-8"))
    manifest["models"].pop("live_safe_t30", None)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)


def duplicable(texts):
    """Whether a copy of the archive can hold live_safe_t120 twice: the shipped archive read, and holding it."""
    return texts is not None and "live_safe_t120" in texts


# ... each made whether or not the checkout's manifest has the model: on one already without it, it leaves it so
# (CodeRabbit #321)
with tempfile.TemporaryDirectory() as bare:
    os.makedirs(os.path.join(bare, "onnx"))
    bare_manifest = os.path.join(bare, "onnx", "models.json")
    with open(bare_manifest, "w", encoding="utf-8") as fh:
        json.dump({"models": {"live_safe_t30": {}}}, fh)
    try:
        no_full_t0(bare)
        no_t15(bare)
        idempotent_ok = json.load(open(bare_manifest, encoding="utf-8")) == {"models": {"live_safe_t30": {}}}
    except KeyError:   # noqa: silent — a KeyError is the failure this check reports
        idempotent_ok = False
print(f"the copies' manifests made without a model whether or not the checkout's has it: {idempotent_ok}")
if not idempotent_ok:
    failed.append("a copy of a checkout already without a model")


# ... and the copy holds those files alone: none of gen3/'s others, such as results.csv or a retrain's output, which
# the run below would show by failing were one it needs left out (CodeRabbit #321)
with tempfile.TemporaryDirectory() as tmp:
    runner_copy(os.path.join(tmp, "gen3"))
    copied = sorted(os.path.relpath(os.path.join(r, f), os.path.join(tmp, "gen3"))
                    for r, _, files in os.walk(os.path.join(tmp, "gen3")) for f in files)
copied_ok = (os.path.join("onnx", "tests", "test_python.py") in copied and "results.csv" not in copied
             and all(c in RUNNER_FILES or c in runner_models(G)
                     or c in tuple(os.path.join("onnx", "tests", n) for n in RUNNER_TESTS) for c in copied)
             and not any(c.endswith(".pyc") for c in copied))
# ... and of the models' folders, the models the manifest names alone, every one of them: a file beside them, a backup
# model say, is not copied; the check above took any file of those folders (CodeRabbit #321). A manifest's path out
# of onnx/ names no model to copy
with tempfile.TemporaryDirectory() as tmp:
    src, dst = os.path.join(tmp, "src"), os.path.join(tmp, "dst")
    runner_copy(src)
    with open(os.path.join(src, "onnx", "site", "backup.onnx"), "wb") as fh:
        fh.write(b"a backup")
    runner_copy(dst, src)
    shipped_models = runner_models(G)
    escaped = os.path.join(tmp, "escaped")
    os.makedirs(os.path.join(escaped, "onnx"))
    with open(os.path.join(escaped, "onnx", "models.json"), "w", encoding="utf-8") as fh:
        json.dump({"models": {"a": {"file": "../../secret.onnx"}, "b": {"file": "/etc/hosts"},
                              "c": {"file": "site/c.onnx"}}}, fh)
    # ... every model the manifest names, and none it does not, of however many it names: a copy's own run on a
    # manifest without full_t0, whose missing model the check of the models reports, said its copy was wrong too,
    # nine models where ten were expected (CodeRabbit #321, round 44)
    dst_models = sorted(os.path.relpath(os.path.join(r, f), dst) for r, _, files in os.walk(os.path.join(dst, "onnx"))
                        for f in files if f.endswith(".onnx"))
    copied_ok = (copied_ok and not os.path.exists(os.path.join(dst, "onnx", "site", "backup.onnx"))
                 and len(shipped_models) > 0 and dst_models == sorted(shipped_models)
                 and runner_models(escaped) == [os.path.join("onnx", "site", "c.onnx")])
print(f"a copy of this runner holds the files it reads alone: {copied_ok}")
if not copied_ok:
    failed.append(f"a copy of this runner holds {[c for c in copied if 'tests' not in c][:5]}")


def archive_reported(result):
    code, reported, err = result
    return code == 1 and "Traceback" not in err and len(reported) == 1 and reported[0].startswith("FAILED: lightgbm.tar.gz: ")


if os.environ.get("GEN3_ONNX_RUNNER_COPY") != "1":
    # A copy's run that does not end is stopped at its deadline and reported, its copy removed; one that ends is read
    # as before (CodeRabbit #321, round 44)
    made = []

    def stalls(copy):
        made.append(copy)
        with open(os.path.join(copy, "onnx", "tests", "test_python.py"), "w", encoding="utf-8") as fh:
            fh.write("import time\nprint('started', flush=True)\ntime.sleep(60)\n")

    def ends(copy):
        made.append(copy)
        with open(os.path.join(copy, "onnx", "tests", "test_python.py"), "w", encoding="utf-8") as fh:
            fh.write("import sys\nprint('FAILED: made up')\nsys.exit(1)\n")

    # ... and one that started a runner of its own, which goes on: it is stopped with it, its group's, before the copy
    # is removed; run() stopped the first process alone (CodeRabbit #321, round 47)
    nested_at = tempfile.mkdtemp()
    nested_pid = os.path.join(nested_at, "pid")

    def nests(copy):
        made.append(copy)
        with open(os.path.join(copy, "onnx", "tests", "test_python.py"), "w", encoding="utf-8") as fh:
            fh.write("import subprocess, sys, time\n"
                     "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                     f"open({nested_pid!r}, 'w').write(str(child.pid))\n"
                     "print('started', flush=True)\ntime.sleep(60)\n")

    # ... and one whose child is in a process group of its own, in the run's session, as a copy run as this one is
    # (parent) starts its own copies (copy_group): stopped with it too, where the deadline stopped the run's group alone
    # (CodeRabbit #321, round 48). From this runner alone: a copy's deadline stops its own copies' groups
    apart_pid = os.path.join(nested_at, "apart")

    def nests_apart(copy):
        made.append(copy)
        with open(os.path.join(copy, "onnx", "tests", "test_python.py"), "w", encoding="utf-8") as fh:
            fh.write("import subprocess, sys, time\n"
                     "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
                     f"**{copy_group(inside_copy=True)!r})\n"
                     f"open({apart_pid!r}, 'w').write(str(child.pid))\n"
                     "print('started', flush=True)\ntime.sleep(60)\n")

    def gone(pid, wait=5.0):
        """Whether process `pid` is gone, a zombie as good as gone, within `wait` seconds (ps). A query ps failed says
        nothing: ps finds no such pid with exit 1 and nothing said, while an empty answer of a query that failed was
        taken for a process gone (CodeRabbit #321, round 51)."""
        until = time.monotonic() + wait
        while True:
            asked = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
            st = asked.stdout.strip()
            answered = asked.returncode == 0 or (asked.returncode == 1 and not st and not asked.stderr.strip())
            if answered and st[:1] in ("", "Z"):
                return True
            if time.monotonic() >= until:
                return False
            time.sleep(0.05)

    def nested_stopped(result, pid_path):
        """Whether the nested run (`result`, copy_run's) was stopped at its deadline with the child it started, whose
        pid it wrote to `pid_path`. False, said, when no pid was written by then: the open raised, and the report of
        the deadline and the removal of nested_at were never reached (CodeRabbit #321, round 48). A child still there
        is killed, so the test leaves nothing running."""
        try:
            with open(pid_path, encoding="utf-8") as fh:
                child = int(fh.read())
        except (OSError, ValueError) as e:   # noqa: silent — no pid, no child seen: said here, a failure of the check
            print(f"the nested run wrote no pid of its child by its deadline ({e})")
            return False
        child_gone = gone(child)
        if not child_gone:
            with contextlib.suppress(ProcessLookupError):   # gone after all, where ps could not say so
                os.kill(child, signal.SIGKILL)
        return result[0] is None and child_gone

    began = time.monotonic()
    stalled, ended = copy_run(stalls, timeout=2), copy_run(ends, timeout=60)
    try:
        nested = copy_run(nests, timeout=3) if os.name == "posix" else None
        nested_gone = nested is None or nested_stopped(nested, nested_pid)
        top = os.name == "posix" and os.environ.get("GEN3_ONNX_RUNNER_COPY") is None
        apart = copy_run(nests_apart, timeout=3) if top else None
        nested_gone = nested_gone and (apart is None or nested_stopped(apart, apart_pid))
        # ... and a session whose first process ended and was reaped, its group with it, a process it started in a
        # group of its own still running: stop_session finds it and kills it, where os.killpg's ProcessLookupError for
        # the group gone stopped it first (CodeRabbit #321, round 49)
        if top:
            launcher = subprocess.Popen(
                [sys.executable, "-c", "import subprocess, sys\n"
                 "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], process_group=0)\n"
                 "print(child.pid, flush=True)\n"],
                stdout=subprocess.PIPE, text=True, start_new_session=True)
            left_child = int(launcher.stdout.readline())
            launcher.wait()   # reaped: its group, of it alone, is gone
            launcher.stdout.close()
            try:
                stop_session(launcher.pid)
                nested_gone = nested_gone and gone(left_child)
            except ProcessLookupError as e:   # noqa: silent — the scan never ran: a failure of the check, said
                print(f"stop_session stopped on the run's group gone ({e})")
                nested_gone = False
            finally:
                if not gone(left_child, wait=0):
                    with contextlib.suppress(ProcessLookupError):   # gone after all, where ps could not say so
                        os.kill(left_child, signal.SIGKILL)
        # ... and a scan that met a process gone before its session was read is made again: that process could have
        # started one of the session after the listing, which the next scan finds and kills; the scan that found none
        # returned, the child left running (CodeRabbit #321, round 50). The listings, the sessions and the kills are
        # made up. Control: a clean scan returns at once. And a listing ps failed to make is no clean scan: listed
        # again, the process of the session found and killed; its empty output returned at once, the process left
        # running; listings that keep failing return False, a stop not seen whole (CodeRabbit #321, round 51)
        def scans_of(listings, sessions):
            """stop_session(4242) over made-up listings, one a scan (None for one ps failed to make), of pids running
            or of "<pid> Z" for a zombie, and sessions (pid: its session, None for a pid gone): (what it returned, the
            pids it killed, how many scans it made)."""
            real, killed, made_scans = (subprocess.Popen, os.getsid, os.kill, os.killpg), [], []

            class ps:
                pid = 9999   # its own pid, listed: gone once it has listed, never of the session read

                def __init__(self, *_a, **_k):
                    made_scans.append(1)
                    at = len(made_scans) - 1
                    self.listed = listings[at] if at < len(listings) else []
                    self.returncode = 1 if self.listed is None else 0

                def communicate(self, timeout=None):
                    if self.listed == "stalls":   # a ps that never ends: its wait ends, then it is killed and reaped
                        made_scans.append(("waited", timeout))
                        if timeout is not None:
                            self.listed = "killed"
                            raise subprocess.TimeoutExpired("ps", timeout)
                    if self.listed == "killed":
                        return "", ""
                    if self.listed is None:
                        return "", "ps: cannot list the processes"
                    return "".join(f" {p if isinstance(p, str) else f'{p} S'}\n" for p in self.listed + [9999]), ""

                def kill(self):
                    made_scans.append(("killed",))

            def getsid(pid):
                if sessions.get(pid) is None:
                    raise ProcessLookupError(pid)
                return sessions[pid]

            def killpg(*_a):
                raise ProcessLookupError()

            subprocess.Popen, os.getsid, os.kill, os.killpg = ps, getsid, lambda pid, sig: killed.append(pid), killpg
            try:
                returned = stop_session(4242)
            finally:
                subprocess.Popen, os.getsid, os.kill, os.killpg = real
            return returned, killed, sum(step == 1 for step in made_scans), [s for s in made_scans if s != 1]

        # ... POSIX's alone, where os.getsid and os.killpg are: on Windows the run's own kill stops it (below)
        scans_ok = os.name != "posix" or (
            scans_of([[9001], [9002], []], {9001: None, 9002: 4242})[:3] == (True, [9002], 3)
            and scans_of([[9003]], {9003: 1}) == (True, [], 1, [])
            and scans_of([None, [9004], []], {9004: 4242})[:3] == (True, [9004], 3)
            and scans_of([None] * 60, {})[:3] == (False, [], 50)
            # ... and a zombie of the session, the run before copy_run reaps it, is gone: killed again at every scan,
            # it made every stop False (CodeRabbit #321, round 51). Control: the same pid running is killed
            and scans_of([["9006 Z"]], {9006: 4242})[:3] == (True, [], 1)
            and scans_of([["9006 Ss"], ["9006 Z"]], {9006: 4242})[:3] == (True, [9006], 2))
        # ... and a ps that starts and never ends is waited for only as long as the stop's listings may take
        # (STOP_SCAN_S): then killed, reaped, and the stop said unseen, False; it held the stop with no end, copy_run's
        # report and the copy's removal never reached (CodeRabbit #321, round 52). Control: listings that end are read
        ps_stalled = scans_of(["stalls"], {}) if os.name == "posix" else None
        scans_ok = scans_ok and (os.name != "posix" or (
            ps_stalled[:3] == (False, [], 1) and [s[0] for s in ps_stalled[3]] == ["waited", "killed"]
            and 0 < ps_stalled[3][0][1] <= STOP_SCAN_S))

        # ... and so is a query of one pid: ps failed, it says nothing either way, and the pid is asked again; exit 1
        # with nothing said is no such pid, gone (CodeRabbit #321, round 51). The answers are made up
        def gone_of(answers, wait=0.3):
            """gone(4245, wait) over made-up answers of ps, one a query, (exit code, what it said, its stderr), the
            last one repeated: (what it returned, how many queries it made)."""
            real, asked = subprocess.run, []

            def ps(*_a, **_k):
                asked.append(1)
                code, said, err = answers[min(len(asked), len(answers)) - 1]
                return subprocess.CompletedProcess([], code, said, err)

            subprocess.run = ps
            try:
                return gone(4245, wait=wait), len(asked)
            finally:
                subprocess.run = real

        failed_ps = (1, "", "ps: cannot read the processes")
        gone_ok = (gone_of([failed_ps, (1, "", "")]) == (True, 2) and gone_of([(1, "", "")]) == (True, 1)
                   and gone_of([(0, "Z\n", "")]) == (True, 1) and gone_of([failed_ps])[0] is False
                   and gone_of([(0, "S\n", "")])[0] is False and gone_of([(2, "", "")])[0] is False)
        # ... and a Ctrl-C while a copy runs stops it so, and reaps it, while its folder is there, and goes on; it went
        # on at once, the copy's folder removed with its run still going in it (CodeRabbit #321, round 50). The run is
        # made up
        def interrupted_copy():
            """copy_run of a run whose wait a Ctrl-C cuts: (what the run was asked, in order, the copy's folder there or
            not at its wait, and whether the KeyboardInterrupt went on)."""
            asked, real_popen, real_stop = [], subprocess.Popen, globals()["stop_session"]

            class Run:
                pid = 4243

                def __init__(self, cmd, **_k):
                    self.copy = os.path.dirname(os.path.dirname(os.path.dirname(cmd[-1])))

                def communicate(self, timeout=None):
                    raise KeyboardInterrupt

                def wait(self, timeout=None):
                    asked.append(("wait", os.path.isdir(self.copy)))
                    return -9

                def kill(self):
                    asked.append(("kill", True))

            subprocess.Popen, globals()["stop_session"] = Run, lambda sid: asked.append(("stop", sid))
            try:
                copy_run(lambda copy: None, timeout=5)
                went_on = False
            except KeyboardInterrupt:
                went_on = True
            finally:
                subprocess.Popen, globals()["stop_session"] = real_popen, real_stop
            return asked, went_on

        # ... run where its stop touches no real process: a session of its own (stop_session, made up above too) or
        # Windows (the run's own kill); a copy inside a copy stops a group by its pid, which here is made up
        if os.name != "posix" or copy_group() == {"start_new_session": True}:
            stop_asked = [("stop", 4243)] if os.name == "posix" else [("kill", True)]
            interrupt_ok = interrupted_copy() == (stop_asked + [("wait", True)], True)
        else:
            interrupt_ok = True

        # ... and a run past its deadline whose stop could not see every process of its session gone says so: its
        # stop's answer was not read, and the stop counted as whole (CodeRabbit #321, round 51). The run and the stop
        # are made up. Control: a stop seen whole says the deadline alone
        def deadline_lines(stopped):
            """The FAILED lines of copy_run of a run past its deadline, its stop (stop_session) answering `stopped`."""
            real_popen, real_stop = subprocess.Popen, globals()["stop_session"]

            class Run:
                pid, returncode = 4244, None

                def __init__(self, *_a, **_k):
                    self.asked = 0

                def communicate(self, timeout=None):
                    self.asked += 1
                    if self.asked == 1:
                        raise subprocess.TimeoutExpired("run", timeout)
                    return "", ""

                def kill(self):
                    pass

            subprocess.Popen, globals()["stop_session"] = Run, lambda sid: stopped
            try:
                return copy_run(lambda copy: None, timeout=5)[1]
            finally:
                subprocess.Popen, globals()["stop_session"] = real_popen, real_stop

        deadline = "FAILED: this runner on a copy did not end in 5 s, and was stopped"
        unseen = "FAILED: this runner on a copy was stopped, but not every process it started was seen gone"
        unseen_ok = (os.name != "posix" or copy_group() != {"start_new_session": True}
                     or (deadline_lines(True) == [deadline] and deadline_lines(False) == [unseen, deadline]))
        # ... the check checked (POSIX, where ps reads a pid): no pid written is no stop; a child gone, of a run
        # stopped at its deadline, is one, and of a run that ended on its own is not
        nested_checked = True
        if os.name == "posix":
            ended_child = subprocess.Popen([sys.executable, "-c", "pass"])
            ended_child.wait()
            with open(os.path.join(nested_at, "ended"), "w", encoding="utf-8") as fh:
                fh.write(str(ended_child.pid))
            nested_checked = (not nested_stopped((None, [], ""), os.path.join(nested_at, "never"))
                              and nested_stopped((None, [], ""), os.path.join(nested_at, "ended"))
                              and not nested_stopped((1, [], ""), os.path.join(nested_at, "ended")))
    finally:
        shutil.rmtree(nested_at, ignore_errors=True)
    deadline_ok = (stalled[0] is None and stalled[1] == ["FAILED: this runner on a copy did not end in 2 s, and was "
                                                          "stopped"]
                   and ended == (1, ["FAILED: made up"], "") and time.monotonic() - began < 40 and nested_gone
                   and nested_checked
                   and scans_ok and interrupt_ok and gone_ok and unseen_ok
                   and len(made) == 2 + (nested is not None) + (apart is not None)
                   and not any(os.path.exists(c) for c in made)
                   and copy_group(inside_copy=False) == {"start_new_session": True}
                   and copy_group(inside_copy=True) == {"process_group": 0})
    print(f"a copy's run that does not end stopped at its deadline and reported, its copy removed: {deadline_ok}")
    if not deadline_ok:
        failed.append("a copy's run past its deadline")
    runs = {"no fixture": copy_run(no_fixture),
            "no end to end": copy_run(no_end_to_end),
            "twice": copy_run(twice) if duplicable(SHIPPED_TEXTS) else None,
            "no tar": copy_run(no_tar),
            "none": copy_run(no_archive),
            "cut short": copy_run(truncated),
            "no t15": copy_run(no_t15),
            "no t30": copy_run(no_t30),
            "no full_t0": copy_run(no_full_t0),
            "archive without full_t0": copy_run(archive_without_full_t0) if SHIPPED_TEXTS else None}
    # ... and the runner itself, its own checks of copies included, on a checkout without the archive: the archive
    # reported once, and the check of a copy without it run all the same; before, its removal of a file already
    # absent stopped the run on a FileNotFoundError before its report (CodeRabbit #321)
    absent = copy_run(no_archive, parent=True) if os.environ.get("GEN3_ONNX_RUNNER_COPY") != "parent" else None
    code15, reported15, err15 = runs["no t15"]
    code0, reported0, err0 = runs["no full_t0"]
    runner_ok = (duplicable({"live_safe_t120": b""}) and not duplicable(None) and not duplicable({"full_t0": b""})
                 # ... and a bundle without fixture.json, reported as that with the step that makes it, no traceback
                 # (CodeRabbit #321, round 39)
                 and runs["no fixture"][0] == 1 and "Traceback" not in runs["no fixture"][2]
                 and runs["no fixture"][1] == ["FAILED: no fixture.json beside end_to_end.json: make both from the "
                                               "training run the bundle was converted from (python -I "
                                               "tests/make_fixture.py <run dir>, onnx/README.md)"]
                 # ... and one with fixture.json but no end_to_end.json: reported so, with the same step, and the
                 # end-to-end checks failed while the others run (CodeRabbit #321)
                 and runs["no end to end"][0] == 1 and "Traceback" not in runs["no end to end"][2]
                 and runs["no end to end"][1] == ["FAILED: no end_to_end.json beside fixture.json: make both from the "
                                                  "training run the bundle was converted from (python -I "
                                                  "tests/make_fixture.py <run dir>, onnx/README.md)",
                                                  "FAILED: score_visit against LightGBM"]
                 and code0 == 1 and "Traceback" not in err0
                 and "FAILED: models: missing ['full_t0'], unexpected []" in reported0
                 # ... and not as a copy of this runner without a model: it copied every model its manifest names
                 # (CodeRabbit #321, round 44)
                 and not any(f.startswith("FAILED: a copy of this runner holds") for f in reported0 + reported15)
                 # ... and not as a moment the scorer refuses with the moments it does not hold: the moments named
                 # are the scorer's own (CodeRabbit #321, round 43)
                 and "FAILED: score_visit inputs" not in reported0
                 # the pins' comparison: skipped and said so on an archive that could not be read, made on the
                 # shipped one, where a manifest without live_safe_t15 does not match it (CodeRabbit #321)
                 and PINS_LINES.get("no_archive") == ["lightgbm_sha256 of both manifests is that of lightgbm.tar.gz: "
                                                      "skipped: lightgbm.tar.gz could not be read"]
                 and PINS_LINES.get("no_tar") == PINS_LINES.get("no_archive")
                 and (SHIPPED_TEXTS is None or PINS_LINES.get("no_t15") == [
                     "lightgbm_sha256 of both manifests is that of lightgbm.tar.gz: False"])
                 and (runs["twice"] is None or (archive_reported(runs["twice"])
                                            and "live_safe_t120.txt twice" in runs["twice"][1][0]))
                 and archive_reported(runs["no tar"]) and archive_reported(runs["none"])
                 and archive_reported(runs["cut short"]) and "cut short or broken" in runs["cut short"][1][0]
                 and (absent is None or (absent[0] == 1 and "Traceback" not in absent[2]
                                         and sum(f.startswith("FAILED: lightgbm.tar.gz: ") for f in absent[1]) == 1
                                         # ... its own copies stopped at their deadlines with what they started, in
                                         # process groups of their own inside its session: the real nesting of a
                                         # copy run as this one is (copy_group) (CodeRabbit #321, round 48)
                                         and not any("a copy's run past its deadline" in f for f in absent[1])))
                 # ... and a bundle without live_safe_t30, both 15 s models there: reported, the checks at 15 s run
                 # to their end, where a call of that model stopped the run (CodeRabbit #321, round 48)
                 and runs["no t30"][0] == 1 and "Traceback" not in runs["no t30"][2]
                 and "FAILED: models: missing ['live_safe_t30'], unexpected []" in runs["no t30"][1]
                 and not any("15 s model is missing" in f for f in runs["no t30"][1])
                 and not any("the cases' reports" in f for f in runs["no t30"][1])
                 and code15 == 1 and "Traceback" not in err15
                 and "FAILED: models: missing ['live_safe_t15'], unexpected []" in reported15
                 and "FAILED: a 15 s model is missing: the encoder and score_visit checks at 15 s were skipped" in reported15
                 and "FAILED: score_visit against LightGBM" in reported15
                 # ... and an archive read whole without full_t0's model: its pins' mismatch reported, and the check
                 # of the pins passing its own cases, which are made up (TEN), where they took the archive's pins as
                 # right and said the check failed them (CodeRabbit #321, round 45)
                 and (runs["archive without full_t0"] is None
                      or (any(f.startswith("FAILED: fixture.json's rows of ['full_t0'] were scored")
                              for f in runs["archive without full_t0"][1])
                          and "FAILED: fixture.json's pins: the check of them failed its own cases"
                          not in runs["archive without full_t0"][1])))
    print(f"this runner on an archive that holds a name twice{'' if runs['twice'] else ' (skipped: the shipped archive was not read whole)'}, "
          f"that is no tar archive, whose gzip stream is cut short, or that is not there (also on a checkout without "
          f"it, with this runner's own checks of copies), the archive reported once and its pins' comparison said "
          f"skipped, and on a bundle without live_safe_t15, the checks at 15 s skipped, or without full_t0, the rest "
          f"run: {runner_ok}"
          + ("" if runner_ok else f" ({ {k: (r[0], r[1], r[2].strip()[-200:]) if r else None for k, r in runs.items()} })"))
    if not runner_ok:
        failed.append("this runner on a bundle it cannot read whole")
for f in failed:
    print("FAILED:", f)
sys.exit(1 if failed else 0)
