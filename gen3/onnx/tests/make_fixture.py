"""Write tests/fixture.json: up to 300 test rows of 9-10 Dec per model, with features and the LightGBM probability, and
tests/end_to_end.json (tests/make_end_to_end.py). Both are checked and staged before either is replaced: a rejected run
leaves both as they were (CodeRabbit #321). Run it once the vocabulary in models.json is final.
Usage: python -I tests/make_fixture.py <train_final.py out dir>
Give it only the output of a training run you trust: pandas loads each _test_<name>.pkl, and a pickle can run code as
it loads, before any of the checks below reads it. Those checks find a mixed or unfinished run, not an unsafe file
(CodeRabbit #321).

Each model's rows come from its _test_<name>.pkl, which train_final.py writes once, after the fit, with the features
and the probability together: the two cannot come from different runs. The files must also come from one finished run
(every _run is that of lgb_models.json, which train_final.py writes last), and from the very models this bundle was
converted from: each file's _model_sha256, the sha256 of the LightGBM text model that gave its probabilities, must be
the lightgbm_sha256 models.json holds for that model. Otherwise nothing is written. The vocabulary's lists in
models.json (dyn_codes, landing_top, campaign_top) must be those of the run (lgb_models.json): with others, the fixture
and end_to_end.json would be built from different lists, and the run stops before it reads a pickle (CodeRabbit #321).

A row keeps the features its model reads (models.json, features), no other value of the test row (CodeRabbit #321).
What a row keeps of the values a link carried (utm_source, campaign, landing path):
- a categorical value the model does not list is written as missing (null): the model reads it as missing, as LightGBM
  did when it gave the probability, so nothing changes for the comparison;
- a value the model lists is written as it is ("google" as src, a path of landing_top), when the row passes the check
  below;
- a row with a value that looks like personal data (an email address or a phone number, also percent-encoded once or
  more: gen3_features.looks_personal) is left out, even when the model lists the value, which only models trained
  before that rule can do (features_at now makes such a source missing and such a path or campaign "other"). A model
  left with no row stops the run: both runners refuse a model without rows (CodeRabbit #321).
A number that is not finite (an infinite width, say) stops the run too, before anything is written: JSON has no
Infinity, so test_js.js could not read the file, and null would be a missing number, not the one LightGBM gave its
probability for. Training reads such a width in an export as missing (gen3_features.export_width), so only a run from
before that rule holds one (CodeRabbit #321).

The two files are moved into place one after the other, each in one step (os.replace). Should the second move fail, or
the run stop between the two, fixture.json is new and end_to_end.json old: end_to_end.json names the fixture.json it was
published with (fixture_sha256, the sha256 of the staged file), and test_python.py refuses such a pair, so run this
again (CodeRabbit #321). One run moves them at a time: it holds tests/.make_fixture.lock from before it stages the
two until both are moved, so two runs that read different bundles cannot leave a file of each; a run started
meanwhile stops before it writes anything, and one killed outright leaves the lock, which the refusal names
(CodeRabbit #321). Under the lock it checks that models.json and the archive are still those it read before it moves
either file: a run that read an older bundle stops without writing, never replacing a newer run's pair; and
tests/make_end_to_end.py, run alone, takes the same lock and makes the same check (make_end_to_end.publishing)
(CodeRabbit #321). tests/test_python.py refuses a pair whose two files were not published together, whatever models
changed: end_to_end.json names its fixture.json by its sha256 (fixture_sha256) (CodeRabbit #321). It refuses a pair
from an older bundle too, on any model that changed since: it scores every row of fixture.json, of every model, with
the ONNX models and compares each with the LightGBM probability the row holds, and each of end_to_end.json's three
cases names the sha256 of the LightGBM model it was written from, which must be the archive's. tests/test_js.js reads
fixture.json alone, so it can pass on any such pair (CodeRabbit #321).

Every LightGBM text model in gen3/models/lightgbm.tar.gz must be the one models.json pins (lightgbm_sha256), checked
before anything is staged: a run with any other model in the archive writes nothing (CodeRabbit #321).

fixture.json names, beside the rows, the LightGBM model each model's rows were scored with (PINS: for each model, the
lightgbm_sha256 its _test_<name>.pkl was checked against), and tests/test_python.py refuses a fixture whose ten are not
the archive's, however close the ONNX models of a changed bundle score its rows: a model changed since whose
probabilities on the sampled rows stayed within 1e-5 passed with rows of the model before it (CodeRabbit #321). It
names the vocabulary its rows' features were built with too, by the sha256 of the lists that build them
(make_end_to_end.vocab_sha256): tests/test_python.py refuses a fixture of other lists than models.json's, and so does
make_end_to_end.py run alone before it publishes (CodeRabbit #321). And the inputs each model's rows were laid out
for, its features and the levels of each categorical one, in order (make_end_to_end.layout_sha256), which both refuse
when they are not models.json's (CodeRabbit #321, round 48)."""
import json
import math
import os
import sys

B = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# fixture.json's key for the LightGBM models its rows were scored with (the docstring); no model is named so
PINS = "lightgbm_sha256"
sys.path.insert(0, os.path.dirname(B))   # gen3/
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tests/, for make_end_to_end
import make_end_to_end  # noqa: E402
from gen3_features import looks_personal  # noqa: E402


def fixture_rows(records, p, listed, features, limit=300):
    """The rows a model's fixture holds, from its test rows in order (`records`, each its features; `p`, LightGBM's
    probabilities), up to `limit`, and how many were left out for a value that looks like personal data. `listed`: the
    categories the model lists, per feature. The values are looked at before an unlisted one becomes missing: a row with
    one that looks like personal data is left out and counted, listed or not, as the docstring says (CodeRabbit #321).
    A row keeps the model's `features` alone (models.json): a test row holds the whole frame of features, and a
    live_safe model's rows held the channel type and the visitor's history it does not read; the values the model
    reads, and so its probability, are the same. The check for personal data reads the whole test row first
    (CodeRabbit #321)."""
    wanted = set(features)
    rows, left_out = [], 0
    for i, rec in enumerate(records):
        if len(rows) == limit:
            break
        f = {k: (None if isinstance(v, float) and math.isnan(v) else (v.item() if hasattr(v, "item") else v))
             for k, v in rec.items()}
        if any(isinstance(v, str) and looks_personal(v) for v in f.values()):
            left_out += 1
            continue
        f = {k: (None if k in listed and v is not None and v not in listed[k] else v) for k, v in f.items()
             if k in wanted}
        rows.append({"features": f, "p_lightgbm": float(p[i])})
    return rows, left_out


def require_rows(cases):
    """Stop before anything is written when a model has no row: every test row of it held a value that looks like
    personal data. A sample smaller than 300 rows is fine (CodeRabbit #321)."""
    empty = [name for name, rows in cases.items() if not rows]
    if empty:
        sys.exit(f"no test row of {empty} is free of values that look like personal data: nothing written")


def require_finite(cases):
    """Stop before anything is written when a row holds a number that is not finite, in its features or its
    probability: JSON cannot write it, and null in its place would change the input the probability was given for
    (the docstring) (CodeRabbit #321)."""
    bad = sorted({name for name, rows in cases.items() for r in rows
                  if any(isinstance(v, float) and not math.isfinite(v)
                         for v in [*r["features"].values(), r["p_lightgbm"]])})
    if bad:
        sys.exit(f"a test row of {bad} holds a number that is not finite, which JSON cannot write and null would "
                 "change: nothing written")
    # ... and a LightGBM probability outside [0, 1], 1.5 say, which no model gives: such a row, kept with its run's id
    # and its model's hash, passed every check, and the fixtures no score can match were published (CodeRabbit #321,
    # round 47). 0 and 1 are probabilities; every row's is a float (fixture_rows), finite by here
    out_of_range = sorted({name for name, rows in cases.items() for r in rows if not 0 <= r["p_lightgbm"] <= 1})
    if out_of_range:
        sys.exit(f"a test row of {out_of_range} holds a LightGBM probability outside 0 to 1, which no model gives: "
                 "nothing written")


# The lists of a vocabulary the features are built from (gen3_features.features_at), make_end_to_end's: the rest of it,
# its source and dates, builds none
VOCAB_LISTS = make_end_to_end.VOCAB_LISTS


def vocab_mismatch(run, meta) -> list:
    """The lists of the run's vocabulary (lgb_models.json) that models.json's differs in: a manifest whose campaign_top
    lacked a value training listed pinned the same models, and passed every check of them, while the fixture's rows
    held the inputs of the training lists and end_to_end.json's those of the bundle's, which live scoring uses
    (CodeRabbit #321). [] when the lists are the same."""
    return [k for k in VOCAB_LISTS if (run.get("vocab") or {}).get(k) != (meta.get("vocab") or {}).get(k)]


def layout_mismatch(run, meta) -> list:
    """The models of models.json whose inputs are not laid out as the run's (lgb_models.json): their features, in
    order, or the levels of each categorical feature, in order, another than those the model was fitted with. A correct
    lightgbm_sha256 does not prove them: a conversion that left out viewport_width, or a level of device, kept the hash,
    and the fixture was written with the shorter layout, a level made missing, beside the probability LightGBM gave
    with it, for every model, those with no end-to-end case too (CodeRabbit #321). [] when every model's is the
    run's. That the two manifests agree proves no layout of the pinned models either: make_end_to_end.build(), which
    main() runs before either file is staged, checks it against each one's own (booster_mismatches) (CodeRabbit #321,
    round 51)."""
    models = run.get("models") or {}
    return sorted(name for name, m in meta["models"].items()
                  if name not in models or models[name].get("features") != m.get("features")
                  or models[name].get("categories") != m.get("categorical"))


def absent_features(columns, features) -> list:
    """The model's `features` (models.json), in its order, that a test pickle has no column for (`columns`). The layout
    checks read the manifests alone: a _test_<name>.pkl that lost viewport_width kept its run and model columns, and the
    fixture was written with the width missing beside the probability LightGBM gave with it, which reads as a defect
    of the conversion (CodeRabbit #321, round 42). A column that is there with missing values is fine. [] when every
    feature has one."""
    have = set(columns)
    return [f for f in features if f not in have]


# the columns read_cases() reads beside the model's features
RUN_COLUMNS = ("_p_lightgbm", "_run", "_model_sha256")


def twice_named(columns, features) -> list:
    """The model's `features` (models.json), in its order, then the run's columns (RUN_COLUMNS), that a test pickle
    names more than once (`columns`): a row read as a dict keeps one value of each, and the fixture held it beside the
    probability LightGBM gave with the row's own (CodeRabbit #321, round 43). [] when each is named once at most."""
    named = list(columns)
    return [f for f in (*features, *RUN_COLUMNS) if named.count(f) > 1]


def read_cases(src, meta):
    """The rows of every model of `meta` (models.json, as main() read it) from the run at `src`, each _test_<name>.pkl
    checked against `meta` and lgb_models.json (the docstring), and how many each left out. The vocabulary's lists are
    checked first, before any pickle is read (vocab_mismatch), and before pandas is imported: the refusals before the
    pickles need no pandas, which the CI job that runs the ONNX tests does not install (CodeRabbit #321)."""
    if not os.path.exists(os.path.join(src, "lgb_models.json")):
        sys.exit(f"{src} holds no lgb_models.json: its run did not finish")
    run = json.load(open(os.path.join(src, "lgb_models.json")))
    unpinned = [n for n, m in meta["models"].items() if not m.get("lightgbm_sha256")]
    if unpinned:
        sys.exit(f"models.json names no lightgbm_sha256 for {unpinned}: the conversion copies it from lgb_models.json")
    differ = vocab_mismatch(run, meta)
    if differ:
        sys.exit(f"models.json's vocabulary differs from the run's (lgb_models.json) in {differ}: the fixture and "
                 "end_to_end.json would be built from different lists; nothing written")
    laid_out = layout_mismatch(run, meta)
    if laid_out:
        sys.exit(f"models.json lays out the inputs of {laid_out} otherwise than the run (lgb_models.json): their "
                 "features or the levels of their categorical features, in order; convert the bundle again from the "
                 "run; nothing written")
    import pandas as pd

    cases, left_out = {}, {}
    for name, m in meta["models"].items():
        D = pd.read_pickle(os.path.join(src, f"_test_{name}.pkl"))
        twice = twice_named(D.columns, m["features"])
        if twice:   # first: D["_run"] of a column named twice is a frame, not the run's values
            sys.exit(f"_test_{name}.pkl names {twice} more than once: a row would keep one of their values beside the "
                     "probability LightGBM gave with the row's own; nothing written")
        if "_run" not in D or set(D["_run"]) != {run["run"]}:
            sys.exit(f"_test_{name}.pkl is from another run than lgb_models.json: an interrupted or mixed run")
        if "_model_sha256" not in D or set(D["_model_sha256"]) != {m["lightgbm_sha256"]}:
            sys.exit(f"_test_{name}.pkl comes from another model than the one models.json was converted from: "
                     f"sha256 {sorted(set(D.get('_model_sha256', [])))} in the file, {m['lightgbm_sha256']} in models.json")
        absent = absent_features(D.columns, m["features"])
        if absent:
            sys.exit(f"_test_{name}.pkl has no column for {absent}, features of the model: the fixture would hold them "
                     "missing beside the probability LightGBM gave with them; nothing written")
        # ... and the probabilities LightGBM gave: without them drop() stopped on a KeyError that named none of the ten
        # pickles (CodeRabbit #321, round 44)
        if "_p_lightgbm" not in D:
            sys.exit(f"_test_{name}.pkl has no _p_lightgbm column, the probability LightGBM gave each row: made by "
                     "another train_final.py, or cut short; make the run again; nothing written")
        X, p = D.drop(columns=list(RUN_COLUMNS)), D["_p_lightgbm"].to_numpy()
        listed = {k: set(v) for k, v in m.get("categorical", {}).items()}
        cases[name], n = fixture_rows((X.iloc[i].to_dict() for i in range(len(X))), p, listed, m["features"])
        if n:
            left_out[name] = n
    return cases, left_out


def main(src):
    meta = json.load(open(os.path.join(B, "models.json")))
    cases, left_out = read_cases(src, meta)
    require_rows(cases)
    require_finite(cases)
    # its checks too, before anything is replaced, against the pins read above: both files are checked against one read
    # of models.json, so a bundle replaced between two reads cannot pair this fixture with another one's cases
    # (CodeRabbit #321)
    end_to_end = make_end_to_end.build(meta)
    # both written beside their files first, then moved over them one after the other: a failed write leaves both as
    # they were, a failed second move fixture.json new beside the old end_to_end.json (the docstring). One run at a
    # time, by the lock (the docstring): taken in one step, a Ctrl-C held from before it is made until it is removed
    # (run_output.sigint_held), so the moves under it go on to their end and the lock never stays behind (CodeRabbit
    # #321), and the bundle checked under it to be the one `meta` was read from (make_end_to_end.publishing)
    # (CodeRabbit #321)
    TARGET = os.path.join(B, "tests", "fixture.json")
    publish(TARGET, cases, end_to_end, make_end_to_end, meta)
    print({k: len(v) for k, v in cases.items()}, "rows left out for a value that looks like personal data:", left_out)
    print("end_to_end.json:", {c["model"]: c["p_lightgbm"] for c in end_to_end["cases"]})


def publish(target, cases, end_to_end, make_end_to_end, meta):
    """fixture.json (`cases`, at `target`) and end_to_end.json (`end_to_end`, at make_end_to_end.TARGET), staged and
    moved into place under the lock, the bundle still the one `meta` (models.json as main() read it) was read from (the
    docstring; make_end_to_end.publishing): SystemExit, nothing written, when another run holds the lock or the bundle
    changed."""
    # each file staged by make_end_to_end.staged, which removes it when the moves are done or stopped, whatever stops
    # them: before, a Ctrl-C after end_to_end.json was staged and before its path was kept here left the file
    # (CodeRabbit #321); never Infinity or NaN, which JSON has not (require_finite)
    # end_to_end.json names the fixture.json it is published with, by the sha256 of the staged file (the docstring)
    # (CodeRabbit #321)
    # fixture.json names the LightGBM model each model's rows were scored with: the one read_cases() checked each
    # model's file against (the docstring) (CodeRabbit #321); and the vocabulary its rows' features were built with,
    # models.json's lists, which read_cases() checked the run's against (make_end_to_end.vocab_sha256): a standalone
    # make_end_to_end.py refuses a fixture of other lists (stale_vocab) (CodeRabbit #321)
    # ... and the inputs each model's rows were laid out for, models.json's, which read_cases() checked the run's
    # against (layout_mismatch): a standalone make_end_to_end.py refuses a fixture of another layout (stale_layouts)
    # (CodeRabbit #321, round 48)
    laid = {name: make_end_to_end.layout_sha256(meta["models"].get(name)) for name in cases}
    pinned = dict(cases, **{PINS: {name: meta["models"].get(name, {}).get("lightgbm_sha256") for name in cases},
                            make_end_to_end.FIXTURE_VOCAB: make_end_to_end.vocab_sha256(meta.get("vocab")),
                            make_end_to_end.FIXTURE_LAYOUT: laid})
    with make_end_to_end.publishing(os.path.dirname(target), meta), \
            make_end_to_end.staged(pinned, target=target, prefix=".fixture.", indent=None, newline=False) as tmp:
        paired = dict(end_to_end, fixture_sha256=make_end_to_end.file_sha256(tmp))
        with make_end_to_end.staged(paired) as tmp_e2e:
            os.replace(tmp, target)
            os.replace(tmp_e2e, make_end_to_end.TARGET)


if __name__ == "__main__":
    main(sys.argv[1])
