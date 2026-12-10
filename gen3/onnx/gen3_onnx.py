"""Score gen-3 visits with the ONNX models (needs numpy and onnxruntime; features come from gen3_features.py).

    from gen3_onnx import Gen3Onnx
    scorer = Gen3Onnx("gen3/onnx")                              # the five site models (live_safe)
    scorer.score_visit(15, "V:0 q:4.1 K:4.1", static)            # static: gen3_tracker.js visitStatic()
    # -> {"model": "live_safe_t15", "eligible": True, "p": 0.31}

score_visit builds the features exactly as training did (gen3_features.features_at). predict() takes a feature dict
you built yourself, e.g. the tracker's featuresAt(t).
"""
import json
import math
import os
import sys

import numpy as np
import onnxruntime as ort

# gen3_features.py is one folder up (gen3/): the one reference the training, the site and this scorer share.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gen3_features import VisitorHistory, VisitStatic, eligible_at, features_at, parse_sequence  # noqa: E402

MOMENTS = (0, 15, 30, 60, 120)


def encode(features: dict, model: dict) -> np.ndarray:
    """One feature dict -> the model's 1 x n float32 input. Unknown or missing categories and missing numbers are NaN."""
    index = model.get("_index") or {f: {c: i for i, c in enumerate(cats)} for f, cats in model["categorical"].items()}
    row = np.empty((1, len(model["features"])), dtype=np.float32)
    for j, f in enumerate(model["features"]):
        v = features.get(f)
        if f in index:
            row[0, j] = index[f].get(v, np.nan)
        else:
            row[0, j] = np.nan if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)
    return row


class Gen3Onnx:
    def __init__(self, bundle_dir: str, variant: str = "live_safe"):
        meta = json.load(open(os.path.join(bundle_dir, "models.json"), encoding="utf-8"))
        self.vocab = meta["vocab"]
        self.models = {}
        for name, m in meta["models"].items():
            if not name.startswith(variant + "_t"):
                continue
            m = dict(m, name=name)
            m["_index"] = {f: {c: i for i, c in enumerate(cats)} for f, cats in m["categorical"].items()}
            m["_session"] = ort.InferenceSession(os.path.join(bundle_dir, m["file"]), providers=["CPUExecutionProvider"])
            self.models[m["moment_s"]] = m

    def predict(self, t: int, features: dict) -> float:
        m = self.models[t]
        return float(m["_session"].run(["probabilities"], {"features": encode(features, m)})[0][0, 1])

    def score_visit(self, t: int, sequence: str, static: dict, history: dict | None = None) -> dict:
        m = self.models[t]
        tokens = parse_sequence(sequence)
        if not eligible_at(tokens, t):
            return {"model": m["name"], "eligible": False, "p": None}
        s = VisitStatic(**{k: v for k, v in static.items() if k in VisitStatic.__dataclass_fields__})
        f = features_at(tokens, t, s, VisitorHistory(**(history or {})), self.vocab)
        return {"model": m["name"], "eligible": True, "p": self.predict(t, f)}
