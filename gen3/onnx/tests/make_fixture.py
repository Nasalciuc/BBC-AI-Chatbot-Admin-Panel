"""Write tests/fixture.json: up to 300 test rows of 9-10 Dec per model, with features and the LightGBM probability;
then tests/end_to_end.json (tests/make_end_to_end.py). Run it once the vocabulary in models.json is final.
Usage: python -I tests/make_fixture.py <train_final.py out dir>

Each model's rows come from its _test_<name>.pkl, which train_final.py writes once, after the fit, with the features
and the probability together: the two cannot come from different runs. The files must also come from one finished run
(every _run is that of lgb_models.json, which train_final.py writes last), and from the very models this bundle was
converted from: each file's _model_sha256, the sha256 of the LightGBM text model that gave its probabilities, must be
the lightgbm_sha256 models.json holds for that model. Otherwise nothing is written.
A categorical value the model does not list is written as missing (null): the model reads it as missing, as LightGBM
did when it gave the probability, so nothing changes for the comparison, and no raw value a link carried (a utm_source,
a landing path) reaches the committed file."""
import json
import math
import os
import sys
import tempfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import make_end_to_end  # noqa: E402

SRC = sys.argv[1]
B = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
meta = json.load(open(os.path.join(B, "models.json")))
if not os.path.exists(os.path.join(SRC, "lgb_models.json")):
    sys.exit(f"{SRC} holds no lgb_models.json: its run did not finish")
run = json.load(open(os.path.join(SRC, "lgb_models.json")))
unpinned = [n for n, m in meta["models"].items() if not m.get("lightgbm_sha256")]
if unpinned:
    sys.exit(f"models.json names no lightgbm_sha256 for {unpinned}: the conversion copies it from lgb_models.json")
cases = {}
for name, m in meta["models"].items():
    D = pd.read_pickle(os.path.join(SRC, f"_test_{name}.pkl"))
    if "_run" not in D or set(D["_run"]) != {run["run"]}:
        sys.exit(f"_test_{name}.pkl is from another run than lgb_models.json: an interrupted or mixed run")
    if "_model_sha256" not in D or set(D["_model_sha256"]) != {m["lightgbm_sha256"]}:
        sys.exit(f"_test_{name}.pkl comes from another model than the one models.json was converted from: "
                 f"sha256 {sorted(set(D.get('_model_sha256', [])))} in the file, {m['lightgbm_sha256']} in models.json")
    X, p = D.drop(columns=["_p_lightgbm", "_run", "_model_sha256"]), D["_p_lightgbm"].to_numpy()
    listed = {k: set(v) for k, v in m.get("categorical", {}).items()}
    rows = []
    for i in range(min(300, len(X))):
        f = {k: (None if isinstance(v, float) and math.isnan(v) else (v.item() if hasattr(v, "item") else v)) for k, v in X.iloc[i].to_dict().items()}
        f = {k: (None if k in listed and v is not None and v not in listed[k] else v) for k, v in f.items()}
        rows.append({"features": f, "p_lightgbm": float(p[i])})
    cases[name] = rows
# written beside it and moved over it only once complete: a failed or interrupted write leaves the old fixture whole
TARGET = os.path.join(B, "tests", "fixture.json")
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(TARGET), prefix=".fixture.", suffix=".json")
try:
    with os.fdopen(fd, "w") as fh:
        json.dump(cases, fh)
    os.replace(tmp, TARGET)
except BaseException:
    os.unlink(tmp)
    raise
print({k: len(v) for k, v in cases.items()})
print("end_to_end.json:", make_end_to_end.write())
