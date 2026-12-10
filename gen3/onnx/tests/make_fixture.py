"""Write tests/fixture.json: up to 300 test rows of 9-10 Dec per model, with features and the LightGBM probability.
Usage: python -I tests/make_fixture.py <train_final.py out dir>

Each model's rows come from its _test_<name>.pkl, which train_final.py writes once, after the fit, with the features
and the probability together: the two cannot come from different runs."""
import json
import math
import os
import sys

import pandas as pd

SRC = sys.argv[1]
B = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
meta = json.load(open(os.path.join(B, "models.json")))
cases = {}
for name, m in meta["models"].items():
    D = pd.read_pickle(os.path.join(SRC, f"_test_{name}.pkl"))
    X, p = D.drop(columns=["_p_lightgbm"]), D["_p_lightgbm"].to_numpy()
    rows = []
    for i in range(min(300, len(X))):
        f = {k: (None if isinstance(v, float) and math.isnan(v) else (v.item() if hasattr(v, "item") else v)) for k, v in X.iloc[i].to_dict().items()}
        rows.append({"features": f, "p_lightgbm": float(p[i])})
    cases[name] = rows
json.dump(cases, open(os.path.join(B, "tests", "fixture.json"), "w"))
print({k: len(v) for k, v in cases.items()})
