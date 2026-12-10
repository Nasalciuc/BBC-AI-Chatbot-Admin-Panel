"""Score gen-3 visits with the ONNX models (needs numpy and onnxruntime; features come from gen3_features.py).

    from gen3.onnx.gen3_onnx import Gen3Onnx                    # from the repository root
    scorer = Gen3Onnx("gen3/onnx")                              # the five site models (live_safe)
    scorer.score_visit(15, "V:0 q:4.1 K:4.1", static)            # static: gen3_tracker.js visitStatic()
    # -> {"model": "live_safe_t15", "eligible": True, "p": 0.31}

score_visit builds the features exactly as training did (gen3_features.features_at). predict() takes a feature dict
you built yourself, e.g. the tracker's featuresAt(t).

The offline models (Gen3Onnx("gen3/onnx", "full")) also read the visitor's earlier visits and two fields the browser
does not have, so score_visit refuses to guess them:
    history  {"visit_no": n, "prior_contact": 0 or 1, "prev_gap_h": hours since the previous visit started}, where
             {"visit_no": 1, "prior_contact": 0} is a first visit (prev_gap_h None); prev_gap_h is needed from visit 2
    static   "country" (the IP country, e.g. "US") and "channel_type" (PostHog's session channel type)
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


def _check_inputs(model: dict, static: dict, history: dict | None) -> None:
    """A model that reads the visitor's history, or the country or channel type, gets them from the caller: the defaults
    (a first visit, no country) would score a returning visitor as a new one without saying so."""
    feats = model["features"]
    if any(f in feats for f in ("visit_no", "prior_contact", "prev_gap_h")):
        if not history or "visit_no" not in history or "prior_contact" not in history:
            raise ValueError(f"{model['name']} needs the visitor's history: visit_no and prior_contact, "
                             "e.g. {'visit_no': 1, 'prior_contact': 0} for a first visit")
        if history["visit_no"] > 1 and history.get("prev_gap_h") is None:
            raise ValueError(f"{model['name']} needs prev_gap_h for a returning visitor (visit_no > 1)")
    for field, feature in (("country", "is_us"), ("channel_type", "channel_type")):
        if feature in feats and field not in static:
            raise ValueError(f"{model['name']} needs static['{field}']")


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
        _check_inputs(m, static, history)
        tokens = parse_sequence(sequence)
        if not eligible_at(tokens, t):
            return {"model": m["name"], "eligible": False, "p": None}
        s = VisitStatic(**{k: v for k, v in static.items() if k in VisitStatic.__dataclass_fields__})
        f = features_at(tokens, t, s, VisitorHistory(**(history or {})), self.vocab)
        return {"model": m["name"], "eligible": True, "p": self.predict(t, f)}
