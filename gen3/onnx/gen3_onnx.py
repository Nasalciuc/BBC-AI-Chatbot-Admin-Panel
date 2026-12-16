"""Score gen-3 visits with the ONNX models (needs numpy and onnxruntime; features come from gen3_features.py).

    from gen3.onnx.gen3_onnx import Gen3Onnx, sequence_at       # from the repository root
    scorer = Gen3Onnx("gen3/onnx")                              # the five site models (live_safe)
    static = {"start_unix": 1796585132, "site": "main", "device": "Desktop", "landing_path": "/",
              "utm_source": "google", "has_gclid": 1}           # the entry fields: the site sends scoringStatic()
    scorer.score_visit(15, "V:0 q:4.1 K:4.1", static)
    # -> {"model": "live_safe_t15", "eligible": True, "p": 0.1327...}   (the shipped models' score; a retrain's differs)

    # a whole visit of the export: its sequence and every entry field the site models read, from the same row of its
    # CSV, converted as training converts them (train.py static_of): a blank text stays blank, an unknown value
    from gen3.gen3_features import export_width, in_training_frame, parse_sequence
    static = {"start_unix": int(row["start_unix"]), "viewport_width": export_width(row["viewport_width"]),
              "has_gclid": int(row["has_gclid"]), "has_msclkid": int(row["has_msclkid"]),
              **{f: row[f] for f in ("site", "device", "os", "browser", "landing_path", "utm_source", "utm_campaign")}}
    # ... scored only while it is a row at t now: an event after t, and no contact by t in its sequence or in the
    # export's t_first_contact_s, which a sequence cut at 200 codes can lack (README.md, Historical scoring)
    if in_training_frame(parse_sequence(row["sequence_from_start"]), 15, float(row["t_exit_s"]),
                         row["t_first_contact_s"]):
        scorer.score_visit(15, sequence_at(row["sequence_from_start"], 15), static)

score_visit takes what the scoring service takes, the codes the tracker sends at t, at most 6,000 characters; a whole
visit's sequence from the export, which a visit of hundreds of contacts takes past that, is cut to them first
(sequence_at).

score_visit builds the features exactly as training did (gen3_features.features_at). predict() takes a feature dict
you built yourself, e.g. the tracker's featuresAt(t).

The offline models (Gen3Onnx("gen3/onnx", "full")) also read the visitor's earlier visits and two fields the browser
does not have, so score_visit refuses to guess them:
    history  {"visit_no": n, "prior_contact": 0 or 1, "prev_gap_h": hours since the previous visit started}, where
             {"visit_no": 1, "prior_contact": 0} is a first visit (prev_gap_h None); prev_gap_h is needed from visit 2,
             never negative, and a first visit has no earlier visit, so it has no prev_gap_h and no prior contact
    static   "country" (the IP country in two capital letters, as PostHog writes it, e.g. "US"; "unknown" when the IP
             gave none, never blank or written otherwise) and "channel_type"
             (PostHog's session channel type, as text)
"""
import json
import math
import numbers
import os
import re
import sys
from collections.abc import Mapping
from datetime import datetime, timezone

import numpy as np
import onnxruntime as ort

# gen3_features.py is one folder up (gen3/): the one reference the training, the site and this scorer share.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gen3_features import (DECIMAL_RE, MAX_TOKENS, OUTCOME_CODES, US_EASTERN, VisitorHistory,  # noqa: E402
                           VisitStatic, country_written, eligible_at, features_at, kept_tokens, parse_sequence)

MOMENTS = (0, 15, 30, 60, 120)


class NotAProbability(ValueError):
    """A model's output that is no probability of a contact (probability_of): a ValueError of its own, so that a reader
    tells it from another one, an input the model cannot take, say (tests/test_python.py) (CodeRabbit #321, round
    46)."""


def probability_of(name: str, out) -> float:
    """The probability of a contact the model `name` gave, its `probabilities` output `out`: one row of two classes,
    shape [1, 2], of floats, the second class's a number from 0 to 1; NotAProbability, a ValueError, otherwise. A NaN
    there was returned, and score_visit gave it as an eligible visit's score, as gen3_onnx.js probabilityOf refuses it
    (CodeRabbit #321, round 45). An output that is no array at all, rows of two lengths say, is one too: np.asarray()
    raised its own ValueError, which a caller that tells NotAProbability from a refused input took for the latter
    (CodeRabbit #321, round 47)."""
    try:
        a = np.asarray(out)
    except (ValueError, TypeError) as e:
        raise NotAProbability(f"{name}: the model gave probabilities that are no array ({e})") from e
    if a.shape != (1, 2) or not np.issubdtype(a.dtype, np.floating):
        raise NotAProbability(f"{name}: the model gave probabilities of shape {list(a.shape)} ({a.dtype}), not one "
                              "row of two classes")
    # NumPy's own value is checked, at its own precision, before it becomes a Python float: a long double of 1 + its
    # epsilon rounds to 1.0 as a float, and passed as a score (CodeRabbit #321, round 49)
    p = a[0, 1]
    if not 0 <= p <= 1:
        raise NotAProbability(f"{name}: the model gave {p} for a contact, no probability from 0 to 1")
    return float(p)


def encode(features: dict, model: dict) -> np.ndarray:
    """One feature dict -> the model's 1 x n float32 input. Unknown or missing categories and missing numbers are NaN,
    and so is a number the float32 input cannot hold (_number). A category is a string, as the manifest lists them:
    any other value (a list, a number) is an unknown one, NaN, as gen3_onnx.js toModelInput finds it in no list,
    rather than a TypeError from the lookup (CodeRabbit #321)."""
    index = model.get("_index") or {f: {c: i for i, c in enumerate(cats)} for f, cats in model["categorical"].items()}
    row = np.empty((1, len(model["features"])), dtype=np.float32)
    for j, f in enumerate(model["features"]):
        v = features.get(f)
        if f in index:
            row[0, j] = index[f].get(v, np.nan) if isinstance(v, str) else np.nan
        else:
            row[0, j] = _number(v)
    return row


def _number(v) -> float:
    """A number as the model's float32 input reads it: NaN when missing, or when float32 cannot hold it (beyond
    _FLOAT32_MAX, an infinity among them, or an int too large for a float), as gen3_onnx.js toModelInput: a width of
    1e39 is no width, not a width larger than any (CodeRabbit #321). A number is a number (a bool as 0 or 1), or a
    string written as one (_DECIMAL_RE, the grammar gen3_onnx.js reads); anything else is missing, as in gen3_onnx.js:
    an empty or blank string, a string of no decimal number (NaN rather than a ValueError), a list, None (CodeRabbit
    #321)."""
    if isinstance(v, str):
        if not _DECIMAL_RE.fullmatch(v):
            return math.nan
        x = float(v)   # a decimal number in ASCII digits: float() reads it, an infinity at most
    elif isinstance(v, numbers.Real):
        try:
            x = float(v)
        except OverflowError:
            return math.nan
    else:
        return math.nan
    return x if abs(x) <= _FLOAT32_MAX else math.nan


# the largest finite float32, the type of the model's input: a number beyond it would reach the model as infinity
_FLOAT32_MAX = float(np.finfo(np.float32).max)
# The one grammar a string is read as a number by, here, in the static fields (gen3_features.DECIMAL_RE, where it is
# defined) and in gen3_onnx.js (DECIMAL): a decimal number in ASCII digits, with ASCII spaces, tabs and line ends around
# it ("390", " 390 ", "-0.5", "1e3"). float() alone also reads "3_90", "inf" and other scripts' digits, Number() in
# JavaScript "0x186" and "Infinity": the two would give the model different inputs for one feature dict
# (onnx/tests/number_strings.json, both runners) (CodeRabbit #321).
_DECIMAL_RE = DECIMAL_RE


def _held(x) -> bool:
    """A number the model's float32 input holds as a finite value: no bool, no NaN or infinity, and no number beyond
    float32's range, an int too large for a float (10**400) among them. Compared as it is, not converted first: float()
    and math.isfinite raise OverflowError on such an int, where the caller expects the ValueError of a refused input
    (CodeRabbit #321)."""
    return isinstance(x, numbers.Real) and not isinstance(x, bool) and abs(x) <= _FLOAT32_MAX


def _a_time(x) -> bool:
    """Seconds since the epoch a date can be made of, as features_at reads the visit's start: the UTC date, then that
    date in US Eastern time (gen3_features.static_features, datetime.fromtimestamp and astimezone): a real number, 0
    among them, and no bool, string, NaN, infinity or time past the dates Python holds, nor one whose US Eastern date
    falls before year 1 (0001-01-01 00:00 UTC is 31 Dec of year 0 in New York), which raised OverflowError where a
    refused input gives ValueError (CodeRabbit #321)."""
    if not isinstance(x, numbers.Real) or isinstance(x, bool):
        return False
    try:
        datetime.fromtimestamp(x, tz=timezone.utc).astimezone(US_EASTERN)
    except (OverflowError, OSError, TypeError, ValueError):  # noqa: silent — no date of it: that is the answer
        return False
    return True


# The service's grammar of a sequence (scoring/index.ts, TOKEN and score()): trimmed as JavaScript's trim() trims, at
# most 6,000 characters, codes split at each space, each one to eight ASCII letters or digits, a colon and its second
# in ASCII digits, at most six of them, with one decimal at most (CodeRabbit #321)
_SERVICE_TOKEN = re.compile(r"[A-Za-z0-9]{1,8}:[0-9]{1,6}(?:\.[0-9])?")
_JS_TRIMMED = ("\t\n\x0b\x0c\r \xa0\u1680" + "".join(map(chr, range(0x2000, 0x200B)))
               + "\u2028\u2029\u202f\u205f\u3000\ufeff")
_SERVICE_MAX = 6000


def _as_the_service_reads(model: dict, sequence) -> str:
    """The sequence as the scoring service reads it, trimmed, or ValueError for one it refuses (400, bad seq), and for
    one that is no text, as parse_sequence refuses it: the service and this scorer take the same inputs. float() read
    "V:1_0" as a code at 10 s, "V:١٠" and "V: 10" too, which the service refuses, and a time that is no number,
    "D:nan" or "q:inf", is refused so as well (CodeRabbit #321)."""
    if not isinstance(sequence, str):
        raise ValueError(f"{model['name']}: a sequence is text, codes and their seconds, not "
                         f"{type(sequence).__name__} {sequence!r}")
    seq = sequence.strip(_JS_TRIMMED)
    if len(seq) > _SERVICE_MAX:   # before it is split: an input of megabytes was made into millions of codes first
        raise ValueError(f"{model['name']}: a sequence the scoring service refuses (bad seq): {len(seq)} characters, "
                         f"past {_SERVICE_MAX}")
    bad = [tok for tok in (seq.split(" ") if seq else []) if not _SERVICE_TOKEN.fullmatch(tok)]
    if bad:
        raise ValueError(f"{model['name']}: a sequence the scoring service refuses (bad seq): "
                         f"{' '.join(repr(x) for x in bad[:3])} is no code and its second")
    return seq


def sequence_at(sequence, t) -> str:
    """A whole visit's sequence, as the browser-clock export writes it (sequence_from_start: its first 200 codes, then
    the contact codes after them, at any time), cut to what the tracker sends the scoring service at second t
    (snapshotAt): the codes it keeps (kept_tokens) by t, up to the first contact among them, after which the visit is
    not eligible at t whatever follows. score_visit() takes what the service takes, at most 6,000 characters, and an
    export row of hundreds of contacts was refused whole, at a moment before them too (CodeRabbit #321, round 43); cut,
    it holds at most 201 codes. The score is the same for a sequence the service takes, cut or not. ValueError for one
    that is no text, a code the service's grammar refuses, codes out of time order, or a t that is no finite number."""
    if not isinstance(sequence, str):
        raise ValueError(f"a sequence is text, codes and their seconds, not {type(sequence).__name__} {sequence!r}")
    # a whole number, and a fraction, is finite, however large: compared as it is, where math.isfinite turned 10**400
    # into a float, and stopped on an OverflowError (CodeRabbit #321, round 44)
    if (isinstance(t, bool) or not isinstance(t, numbers.Real)
            or (not isinstance(t, numbers.Rational) and not math.isfinite(t))):
        raise ValueError(f"t is a number of seconds, not {t!r}")
    seq = sequence.strip(_JS_TRIMMED)
    codes = seq.split(" ") if seq else []
    bad = [tok for tok in codes if not _SERVICE_TOKEN.fullmatch(tok)]
    if bad:
        raise ValueError(f"not a sequence the scoring service reads: {' '.join(repr(x) for x in bad[:3])} is no code "
                         "and its second")
    named = [(tok[:tok.index(":")], float(tok[tok.index(":") + 1:])) for tok in codes]
    back = [i for i in range(1, len(named)) if named[i][1] < named[i - 1][1]]
    if back:
        raise ValueError(f"the codes' times go back at {codes[back[0]]}; a sequence is in time order")
    cut = []
    for i, (code, at) in enumerate(named):
        if at > t:   # in time order: none after it is by t
            break
        if i >= MAX_TOKENS and code not in OUTCOME_CODES:   # past the 200th code, the contacts only (kept_tokens)
            continue
        cut.append(codes[i])
        if code in OUTCOME_CODES:   # a contact by t: not eligible at t, whatever comes after it
            break
    return " ".join(cut)


def _check_inputs(model: dict, static: dict, history: dict | None) -> None:
    """A model that reads the visitor's history, or the country or channel type, gets them from the caller: the defaults
    (a first visit, no country) would score a returning visitor as a new one without saying so."""
    feats = model["features"]
    # the visit's entry fields are a dict, as the history is: no static (None, for a snapshot that is null) is refused
    # with the ValueError of any refused input, not the AttributeError of reading it (CodeRabbit #321)
    if not isinstance(static, Mapping):
        raise ValueError(f"{model['name']}: the visit's entry fields are a dict with its start, e.g. "
                         "{'start_unix': 1796585132, 'landing_path': '/'}")
    # the visit's start, which every model's hour and weekday are read from: a static without one, or with one no date
    # can be made of ("1796585132" as text, NaN), is refused with the ValueError of any refused input, not the TypeError
    # VisitStatic(**static) or the date would raise later; a start of 0 is one (CodeRabbit #321)
    if not _a_time(static.get("start_unix")):
        raise ValueError(f"{model['name']} needs static['start_unix']: the visit's start in seconds since the epoch, "
                         "a number (e.g. 1796585132)")
    # the history is a dict of VisitorHistory's fields, for any model: a key it has not ("source_row") is refused with
    # the ValueError of any refused input, not the TypeError VisitorHistory(**history) would raise later; a first
    # visit needs no prev_gap_h (CodeRabbit #321)
    if history is not None and not isinstance(history, Mapping):
        raise ValueError(f"{model['name']}: the visitor's history is a dict, e.g. {{'visit_no': 1, 'prior_contact': 0}}")
    # sorted by their repr: keys of more than one type ({7: 1, "source_row": 2}) are named too, not met with the
    # TypeError of comparing an int with a str (CodeRabbit #321)
    unknown = sorted(set(history or {}) - set(VisitorHistory.__dataclass_fields__), key=repr)
    if unknown:
        raise ValueError(f"{model['name']}: the visitor's history has no field {unknown}: only "
                         f"{sorted(VisitorHistory.__dataclass_fields__)}")
    if any(f in feats for f in ("visit_no", "prior_contact", "prev_gap_h")):
        h = history or {}
        visit_no, prior, gap = h.get("visit_no"), h.get("prior_contact"), h.get("prev_gap_h")
        # a value, not only a key: None would reach the model as a missing feature. prior_contact a real number before
        # it is compared: a complex 1+0j equals 1, and float() would then raise a TypeError (CodeRabbit #321)
        if (not isinstance(visit_no, numbers.Integral) or not _held(visit_no) or visit_no < 1
                or not isinstance(prior, numbers.Real) or prior not in (0, 1)):
            raise ValueError(f"{model['name']} needs the visitor's history: visit_no (1, 2, ...) and prior_contact "
                             "(0 or 1), e.g. {'visit_no': 1, 'prior_contact': 0} for a first visit")
        if visit_no > 1 and (not _held(gap) or gap < 0):
            raise ValueError(f"{model['name']} needs prev_gap_h, in hours, not negative and no larger than the model's "
                             "float32 input holds, for a returning visitor (visit_no > 1)")
        # training counts both over the earlier visits, so a first visit has no gap and no prior contact (CodeRabbit #321)
        if visit_no == 1 and (prior == 1 or gap is not None):
            raise ValueError(f"{model['name']}: a first visit (visit_no 1) has no earlier visit, so prior_contact is 0 "
                             "and prev_gap_h is None")
    # is_us is 0 for any country but "US", so a blank country would pass for a known non-US one: it is refused, and a
    # visit whose IP gave no country is passed as "unknown" (training read its blank the same way, as not US). Any other
    # country is in two capital letters, as training reads the export's (country_written): " US " or "us" would score a
    # US visit as another country's (CodeRabbit #321)
    country = static.get("country")
    if "is_us" in feats and not (country_written(country) or country == "unknown"):
        raise ValueError(f"{model['name']} needs static['country']: the IP country in two capital letters, as PostHog "
                         "writes it ('US'), or 'unknown' when there is none")
    if "channel_type" in feats and not isinstance(static.get("channel_type"), str):
        raise ValueError(f"{model['name']} needs static['channel_type'] as text ('' reads as missing, as for a type "
                         "training never saw)")
    # the entry fields every model reads as text: one of another type (None, a number, a list) stopped the features
    # with an AttributeError, not the ValueError of a refused input; left out, each reads as missing (CodeRabbit #321).
    # The campaign too: a list there was read as a campaign no list holds, "other", and the visit scored (CodeRabbit
    # #321, round 47)
    for f in ("utm_source", "utm_campaign", "landing_path"):
        if f in static and not isinstance(static[f], str):
            raise ValueError(f"{model['name']} needs static[{f!r}] as text, or left out: '' reads as missing")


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
        # a variant the bundle has no model of ("ful") is refused here, not met later as a KeyError of a moment the
        # bundle does score (CodeRabbit #321)
        if not self.models:
            known = sorted({name.rsplit("_t", 1)[0] for name in meta["models"]})
            raise ValueError(f"no model of the variant {variant!r} in {bundle_dir}/models.json: one of {known}")

    def model_at(self, t) -> dict:
        """The model of moment `t` (seconds): ValueError, with the moments the variant has, for one it has no model of,
        the ValueError of any refused input: score_visit(20, ...) raised KeyError(20), which a caller that catches
        ValueError for a refused input did not catch (CodeRabbit #321). A moment is a real number and not a bool:
        False and 0j are equal to 0, and took the model of second 0 (CodeRabbit #321)."""
        if isinstance(t, bool) or not isinstance(t, numbers.Real):
            raise ValueError(f"no model at t={t!r}: a moment is a number of seconds, one of {sorted(self.models)}")
        try:
            return self.models[t]
        except (KeyError, TypeError):   # no such moment, or no moment at all (a list): a refused input either way
            raise ValueError(f"no model at t={t!r}: the moments scored are {sorted(self.models)}") from None

    def predict(self, t: int, features: dict) -> float:
        m = self.model_at(t)
        return probability_of(m["name"], m["_session"].run(["probabilities"], {"features": encode(features, m)})[0])

    def score_visit(self, t: int, sequence: str, static: dict, history: dict | None = None) -> dict:
        m = self.model_at(t)
        _check_inputs(m, static, history)
        # read by the service's grammar first: a code at a time that is no number, "D:nan" or "q:inf", is refused as
        # the other inputs are (NaN is no later than any moment, so "V:0 D:nan" passed eligible_at, its contact read as
        # none by t, and was scored), and so is one float() reads and the service refuses, "V:1_0" (CodeRabbit #321)
        parsed = parse_sequence(_as_the_service_reads(m, sequence))
        # ... and codes out of time order, as the service refuses them ("seq times go back", index.ts): the tracker
        # writes codes in time order, and "V:0 q:8 K:4" was scored here (CodeRabbit #321)
        back = [i for i in range(1, len(parsed)) if parsed[i][1] < parsed[i - 1][1]]
        if back:
            raise ValueError(f"{m['name']}: the codes' times go back at {parsed[back[0]][0]}:{parsed[back[0]][1]:g}; "
                             "a sequence is in time order")
        tokens = kept_tokens(parsed)   # as the tracker keeps a sequence: past the 200th code, contacts only
        if not eligible_at(tokens, t):
            return {"model": m["name"], "eligible": False, "p": None}
        s = VisitStatic(**{k: v for k, v in static.items() if k in VisitStatic.__dataclass_fields__})
        f = features_at(tokens, t, s, VisitorHistory(**(history or {})), self.vocab)
        return {"model": m["name"], "eligible": True, "p": self.predict(t, f)}
