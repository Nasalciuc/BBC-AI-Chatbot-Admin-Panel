"""Write tests/end_to_end.json: the probability LightGBM gives one made-up visit, at 15 s with both kinds of model and at
30 s with a code between the two moments, for the end-to-end check of test_python.py (score_visit from the sequence,
the entry fields and the history to a score: a score_visit that read the codes at 15 s whatever its moment would differ
at 30 s) (CodeRabbit #321).
Usage: python -I tests/make_end_to_end.py   (tests/make_fixture.py builds it with tests/fixture.json and writes both)

The visit's features come from gen3_features.features_at with the vocabulary in models.json, and its probability from
the LightGBM text models in gen3/models/lightgbm.tar.gz, the ones the bundle was converted from, with the categories each
model saved; neither ONNX nor gen3_onnx is used. Run it once the vocabulary in models.json is final (gen3/README.md,
Retrain). Each case keeps the sha256 of the text model that gave its probability, and test_python.py refuses a case
whose model is not the one lightgbm.tar.gz holds: a case is found stale when the model it names changed, instead of
being compared with the old run's probabilities (CodeRabbit #321). A retrain that changes only models no case names
(live_safe_t120, say) leaves every case's model as it was, and an old file passes that check: run this again after
every retrain all the same (CodeRabbit #321). Needs lightgbm and pandas, as training does."""
import hashlib
import json
import os
import sys
import tarfile
import tempfile

B = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
G = os.path.dirname(B)
sys.path.insert(0, G)
from gen3_features import VisitorHistory, VisitStatic, features_at, parse_sequence  # noqa: E402

SEQUENCE = "V:0 q:4.1 K:4.1 Fe:9.8"
VISIT = {"start_unix": 1796585132, "landing_path": "/", "device": "Desktop", "os": "Windows", "browser": "Chrome",
         "viewport_width": 1920, "country": "US", "channel_type": "Paid Search", "utm_source": "google", "has_gclid": 1}
# (variant, moment, sequence, history)
CASES = (("full", 15, SEQUENCE, {"visit_no": 3, "prior_contact": 1, "prev_gap_h": 26.5}),
         ("live_safe", 15, SEQUENCE, None),
         ("live_safe", 30, SEQUENCE + " Fd:22.5", None))
TARGET = os.path.join(B, "tests", "end_to_end.json")


def pin_mismatches(meta, texts):
    """The models whose LightGBM text model in the archive (`texts`, name -> bytes) is not the one models.json pins
    (lightgbm_sha256), or that one of the two lacks: every model, not only those the cases name, so that a run of
    make_fixture.py stops before it stages anything (CodeRabbit #321). A model models.json names with no pin is one of
    them, also when the archive lacks it too: the two would agree on nothing (CodeRabbit #321)."""
    pins = {n: m.get("lightgbm_sha256") for n, m in meta["models"].items()}
    got = {n: hashlib.sha256(t).hexdigest() for n, t in texts.items()}
    return sorted(n for n in set(pins) | set(got) if not pins.get(n) or pins.get(n) != got.get(n))


def archive_texts(path):
    """The LightGBM text models of an archive (gen3/models/lightgbm.tar.gz), name -> bytes. ValueError for an archive
    that holds a name twice: a dict would keep the last of the two, so an old model before the pinned copy passed every
    check while the archive shipped both. test_python.py reads the archive with this one too (CodeRabbit #321)."""
    texts = {}
    with tarfile.open(path, "r:gz") as tf:
        for m in tf.getmembers():
            if m.isfile() and m.name.endswith(".txt"):
                name = m.name[:-len(".txt")]
                if name in texts:
                    raise ValueError(f"{os.path.basename(path)} holds {m.name} twice: one model per name")
                texts[name] = tf.extractfile(m).read()
    return texts


def build(meta=None):
    """The file's content, every check done; nothing is written. Exits on an archive the bundle was not converted from,
    in any of its models (pin_mismatches), before lightgbm is needed. `meta`: models.json as the caller read it, so that
    make_fixture.py checks both files against one read of it (CodeRabbit #321); read here when not given.
    lightgbm and pandas are imported here, after that check, so that test_python.py can check publish() and the check
    where only the ONNX runtime is installed (CI)."""
    if meta is None:
        with open(os.path.join(B, "models.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    try:
        texts = archive_texts(os.path.join(G, "models", "lightgbm.tar.gz"))
    except ValueError as e:   # a name twice (archive_texts)
        sys.exit(f"{e}; nothing written")
    wrong = pin_mismatches(meta, texts)
    if wrong:
        sys.exit(f"lightgbm.tar.gz does not hold the models models.json pins (lightgbm_sha256): {wrong}; "
                 "nothing written")
    import lightgbm as lgb
    import pandas as pd

    static = VisitStatic(**{k: v for k, v in VISIT.items() if k in VisitStatic.__dataclass_fields__})
    cases = []
    for variant, t, sequence, history in CASES:
        name = f"{variant}_t{t}"
        if name not in texts:
            sys.exit(f"lightgbm.tar.gz holds no {name}.txt")
        sha = hashlib.sha256(texts[name]).hexdigest()
        if sha != meta["models"][name].get("lightgbm_sha256"):
            sys.exit(f"{name}: lightgbm.tar.gz holds another model than the one models.json was converted from "
                     f"(sha256 {sha} in the archive, {meta['models'][name].get('lightgbm_sha256')} in models.json)")
        booster = lgb.Booster(model_str=texts[name].decode("utf-8"))
        f = features_at(parse_sequence(sequence), t, static, VisitorHistory(**(history or {})), meta["vocab"])
        cols = booster.feature_name()
        categorical = set(meta["models"][name]["categorical"])
        X = pd.DataFrame([{c: f.get(c) for c in cols}], columns=cols)
        for c in cols:   # LightGBM maps each categorical column onto the categories the model saved
            X[c] = X[c].astype("category") if c in categorical else pd.to_numeric(X[c], errors="coerce").astype(float)
        cases.append({"model": name, "variant": variant, "t": t, "sequence": sequence, "history": history,
                      "p_lightgbm": float(booster.predict(X)[0]), "lightgbm_sha256": sha})
    return {"visit": VISIT, "cases": cases}


def staged(content):
    """content written beside TARGET, to be moved over it (os.replace) once every output is ready: the path."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(TARGET), prefix=".end_to_end.", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(content, fh, indent=1, allow_nan=False)   # JSON has no Infinity or NaN
            fh.write("\n")
    except BaseException:
        os.unlink(tmp)
        raise
    return tmp


def publish(content):
    """content moved over TARGET in one step (os.replace); if the move fails (TARGET a folder, say), the staged file is
    removed before the error goes on, so no .end_to_end.*.json is left beside it (CodeRabbit #321). A Ctrl-C that
    comes once the move is made finds no staged file to remove: the error that goes on is the Ctrl-C, not the
    FileNotFoundError of that removal, and TARGET holds the new content (CodeRabbit #321)."""
    tmp = staged(content)
    try:
        os.replace(tmp, TARGET)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:   # noqa: silent — the move was made: the error re-raised below is the one to report
            pass
        raise


if __name__ == "__main__":
    out = build()
    publish(out)
    print({c["model"]: c["p_lightgbm"] for c in out["cases"]})
