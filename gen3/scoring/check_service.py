"""The scoring service as Railway runs it, against the Python reference (gen3/onnx/gen3_onnx.py).

Usage: python -I gen3/scoring/check_service.py <service url>      (the service started from gen3/scoring, e.g. on :3999)

Give it an instance no other client calls while it runs, as check_local.sh starts one: steps 3, 4 and 6 count exact
differences of /health's counters, and one score another client asks for meanwhile (41 scores where 40 were sent)
fails a healthy service (CodeRabbit #321). Never the production service, which the site calls.

1. The service's copies are the repository's: gen3_tracker.js and gen3_onnx.js byte for byte, and each model file its
   models/models.json names, the one index.ts loads, byte for byte the file gen3/onnx/models.json names for the same
   model; its models.json says what gen3/onnx/models.json says of them (version, vocabulary, features, categories),
   each value of the same JSON type: false where the other says 0 is a difference (CodeRabbit #321).
   The service folder stays whole so that Railway can build it alone; this keeps its copies from drifting.
2. /health names the five site models, in a list, and the same version.
3. Every parity visit (gen3/parity, 31 visits of 4-7 Dec) at 0, 15, 30, 60 and 120 s gets from the service the
   eligibility and the score the Python reference gives, to float32 precision, and p null when it is not eligible;
   every answer names the models' version, eligible or not. A score that is no number from 0 to 1 (NaN among them,
   which no difference catches) is a failure, on either side. /health counts these requests as they were answered:
   the eligible ones as scores, the others as not eligible, none as a bad request or an error (CodeRabbit #321), its
   four counts all there, an errors count of 0 too: one left out is no 0 (CodeRabbit #321).
4. A t, seq or static of the wrong type (a click-id flag other than 0, 1 or a Boolean among them), or a seq whose
   times go back, gets 400 and a body over 20,000 bytes 413, chunked or not, each counted on /health as a bad request
   and as nothing else, all four counts read around each request alone (CodeRabbit #321); so does a
   start_unix the Python reference cannot read, before year 1 in New York or from 10000 in UTC (CodeRabbit #321), or one
   that is no whole number of seconds, negative or not (CodeRabbit #321). The
   same requests with the right types, a static with only start_unix among them, and the first and last second the
   reference reads, are scored, each counted once: 200 with eligible true and a probability from 0 to 1, from the
   model of the moment asked for and of the models' version, not just 200 (CodeRabbit #321); a start_unix of
   whole seconds before 1970, at the edge of an hour, gets the reference's score. The limit is
   20,000 bytes exactly: a right request of that size is scored, chunked or not, and one of 20,001 gets 413, counted
   (CodeRabbit #321), also when it is chunked and never ends: the 413 comes as its 20,001st byte is read, within 5 s
   (CodeRabbit #321, round 49). Past 80,000 bytes
   Bun answers 413 itself: not counted for a Content-Length over it, counted for a chunked body. A width the models'
   float32 input cannot hold (1e39) is scored as a missing width, as the Python reference scores it.
5. Past the 200th code only contact codes count, as the tracker keeps a sequence: a 201st code changes no score, a
   contact after the 200th still ends eligibility, in the service and in the Python reference alike.
6. 40 eligible requests sent at once, 40 different ones over the five models, are all scored, each with the score the
   same request gets alone, and /health counts 40 more scores and no error.
"""
import base64
import io
import json
import math
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import http.client
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict

SCORING = os.path.dirname(os.path.abspath(__file__))
GEN3 = os.path.dirname(SCORING)
sys.path.insert(0, GEN3)
sys.path.insert(0, os.path.join(GEN3, "tests"))
sys.path.insert(0, os.path.join(GEN3, "onnx"))
from gen3_features import Visit, tokens_to_string  # noqa: E402
from gen3_onnx import Gen3Onnx, encode  # noqa: E402
from parity_data import load_v2_visits  # noqa: E402

MOMENTS = (0, 15, 30, 60, 120)
URL = sys.argv[1].rstrip("/")
failed = []


# the files of the comparisons below that could not be read: said as failures, and the check stops before it asks the
# service anything, as it does without the manifest's version (PREREQUISITES)
unread = []


def same_bytes(a, b):
    """Whether the file at `b` holds the bytes of the one at `a`: one that differs is said as a failure, and so is a
    file of the two that cannot be read, recorded in `unread`. A copied model that was not there stopped the check on
    a FileNotFoundError before any failure was said (CodeRabbit #321, round 49)."""
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            same = fa.read() == fb.read()
    except OSError as e:   # noqa: silent — said as a failure, and the check stops before its requests (unread)
        path = e.filename if isinstance(e.filename, str) else b
        unread.append(path)
        failed.append(f"{os.path.relpath(path, GEN3)} could not be read ({e.strerror or e}): it is not compared")
        return
    if not same:
        failed.append(f"{os.path.relpath(b, GEN3)} is not {os.path.relpath(a, GEN3)}")


same_bytes(os.path.join(GEN3, "gen3_tracker.js"), os.path.join(SCORING, "gen3_tracker.js"))
same_bytes(os.path.join(GEN3, "onnx", "gen3_onnx.js"), os.path.join(SCORING, "gen3_onnx.js"))
repo = json.load(open(os.path.join(GEN3, "onnx", "models.json"), encoding="utf-8"))
service = json.load(open(os.path.join(SCORING, "models", "models.json"), encoding="utf-8"))
SITE_MODELS = sorted(f"live_safe_t{t}" for t in MOMENTS)


def json_type(value):
    """A value's JSON type, as json.load reads it: null, boolean, number, string, array or object. A Boolean is no
    number here, though Python's bool is an int: false is 0 to Python's ==, and true is 1."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return {str: "string", list: "array", dict: "object"}.get(type(value), type(value).__name__)


def model_map(manifest):
    """A manifest's models, its object of name to model, each model an object, and None; or {} and why it has none to
    read: no object itself, no models, models that are no object, or a model that is none. Both manifests' models are
    read through this alone, so a manifest without them is said, where service["models"] raised KeyError before any
    failure was (CodeRabbit #321, round 46)."""
    if not isinstance(manifest, dict):
        return {}, f"it is {json_type(manifest)}, not an object"
    if "models" not in manifest:
        return {}, "it has no models"
    models = manifest["models"]
    if not isinstance(models, dict):
        return {}, f"its models are {json_type(models)}, not an object of models"
    odd = sorted(name for name, m in models.items() if not isinstance(m, dict))
    return ({}, f"its models {odd} are no objects") if odd else (models, None)


SERVICE_MODELS = model_map(service)[0]
REPO_MODELS, repo_models_problem = model_map(repo)
if repo_models_problem is not None:
    failed.append(f"gen3/onnx/models.json: {repo_models_problem}")


def prerequisite_problems(manifest, models):
    """What the checks read of the repository's manifest that it lacks: its version, as text, which every answer of the
    service is checked against, and each model's file, as text, whose bytes are compared. A model with no file stopped
    the check on a KeyError, and a manifest with no version on one in health_problems(), before the failures were said
    (CodeRabbit #321, round 47). Said, and the check stops before it asks the service anything."""
    version = manifest.get("version") if isinstance(manifest, dict) else None
    out = [] if isinstance(version, str) and version else [
        f"gen3/onnx/models.json: its version is {version!r}, not text, which the service's answers are checked against"]
    return out + [f"gen3/onnx/models.json: {name}'s file is {m.get('file')!r}, not the path of its model as text"
                  for name, m in sorted(models.items()) if not isinstance(m.get("file"), str) or not m.get("file")]


PREREQUISITES = prerequisite_problems(repo, REPO_MODELS)
failed += PREREQUISITES
# ... and the reference models the service's answers are checked against, the five site models: a manifest with an
# object of no models, or without one of them, went on to /health and to the scores with no model to check them by
# (CodeRabbit #321, round 49). The bundle's five offline models beside them are its own, and stay
REFERENCES_MISSING = [n for n in sorted(f"live_safe_t{t}" for t in MOMENTS) if n not in REPO_MODELS]
if REFERENCES_MISSING and repo_models_problem is None:   # a manifest with no object of models is said above
    failed.append(f"gen3/onnx/models.json: it has no {REFERENCES_MISSING}, the models the service's answers are "
                  "checked against")
# ... the check checked: no version, a version that is no text, and a model with no file, or one that is no text, are
# said; a manifest with both passes
if (prerequisite_problems({"version": "v1"}, {"live_safe_t0": {"file": "site/live_safe_t0.onnx"}}) != []
        or any(len(prerequisite_problems(*case)) != 1 for case in (
            ({}, {}), ({"version": 3}, {}), ([], {}), ({"version": "v1"}, {"live_safe_t0": {}}),
            ({"version": "v1"}, {"live_safe_t0": {"file": ["x"]}})))):
    failed.append("models.json: the check of the manifest's version and files misses one without them")
# ... the check checked: no object, no models, models of another type and a model that is none are said, the five
# models pass (CodeRabbit #321, round 46)
if (model_map({"models": {"live_safe_t0": {}}}) != ({"live_safe_t0": {}}, None)
        or any(model_map(m)[1] is None or model_map(m)[0] != {}
               for m in ([], {}, {"models": None}, {"models": ["live_safe_t0"]}, {"models": {"live_safe_t0": None}}))):
    failed.append("models.json: the check of a manifest's models misses a manifest without an object of them")


def site_models_problem(manifest):
    """What keeps a manifest's models from being the five site models, one per moment, the ones index.ts picks: None
    when they are. Checked on this folder's models.json itself, since a service elsewhere answers /health for its own
    bundle, which a bundle here without live_safe_t120 would else pass beside (CodeRabbit #321)."""
    models, problem = model_map(manifest)
    if problem is not None:
        return problem
    names = sorted(models)
    return None if names == SITE_MODELS else f"its models are {names}, not {SITE_MODELS}"


site_problem = site_models_problem(service)
if site_problem is not None:
    failed.append(f"models.json: {site_problem}")
# ... the check checked: a manifest without live_safe_t120, or with a sixth model, is caught; the five pass (CodeRabbit
# #321)
_five = {n: {} for n in SITE_MODELS}
if (site_models_problem({"models": _five}) is not None
        or site_models_problem({"models": {n: m for n, m in _five.items() if n != "live_safe_t120"}}) is None
        or site_models_problem({"models": dict(_five, full_t15={})}) is None
        or any(site_models_problem(m) is None for m in ({}, {"models": list(_five)}, {"models": dict(_five, x=None)}))):
    failed.append("models.json: the check of the five site models misses a manifest without one")
# each model file as index.ts loads it, by the name the service's models.json gives it, and at the one path the image
# holds it at, models/<name>.onnx (Dockerfile: COPY models ./models): a manifest that gave ../onnx/site/x.onnx passed
# the byte check, the checkout's file compared with itself, while the image, which holds no onnx/, fails at start on
# index.ts's top-level load (CodeRabbit #321)
def model_path_problem(name, m):
    """Why the service's models.json gives model `name` a path the image does not hold it at, or None."""
    want = f"models/{name}.onnx"
    if m.get("file") == want:
        return None
    return f"{name}'s file is {m.get('file')!r}, not {want!r}, the one path the image holds it at"


for name, m in SERVICE_MODELS.items():
    path_problem = model_path_problem(name, m)
    if path_problem is not None:
        failed.append(f"models.json: {path_problem}")
    elif name in REPO_MODELS:
        if isinstance(REPO_MODELS[name].get("file"), str) and REPO_MODELS[name]["file"]:   # else said above
            same_bytes(os.path.join(GEN3, "onnx", REPO_MODELS[name]["file"]), os.path.join(SCORING, m["file"]))
    else:
        failed.append(f"models.json: {name} is not in gen3/onnx/models.json")
# ... the check checked: a path into the checkout, an absolute one and one in a subfolder are refused, the image's
# own passes (CodeRabbit #321)
if (model_path_problem("live_safe_t15", {"file": "models/live_safe_t15.onnx"}) is not None
        or any(model_path_problem("live_safe_t15", {"file": f}) is None
               for f in ("../onnx/site/live_safe_t15.onnx", "/srv/models/live_safe_t15.onnx",
                         "models/site/live_safe_t15.onnx", "models/live_safe_t30.onnx"))):
    failed.append("models.json: the check of the models' paths misses a path the image does not hold a model at")


# The fields the update procedure gives this folder's models.json from the bundle's (README, Run): each is required on
# both sides, so a manifest that drops one (the population note, a model's test results) fails the check, as one that
# changes it does (CodeRabbit #321)
SHARED = ("version", "vocab", "trained_on", "periods_utc", "timing", "label", "population")
SHARED_MODEL = ("moment_s", "features", "categorical", "trees", "test_9_10_dec")


def same_json(a, b):
    """Whether two values read from JSON are the same: of one JSON type (json_type) and equal, nested values too. A
    manifest that gives a model's moment_s as false where the other gives 0 differs: Python's == took them for equal
    (CodeRabbit #321). 0 and 0.0 are one number, as JSON has one kind of number."""
    if json_type(a) != json_type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same_json(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same_json(x, y) for x, y in zip(a, b))
    return a == b


def manifest_differences(repo, service):
    """The fields of the service's models.json that are not those of gen3/onnx/models.json: every field it holds
    (version, vocab, the population note, the periods, ...), and every field of each of its models but the path of the
    model's file, which is the service folder's own; the shared fields (SHARED, SHARED_MODEL) also when one side lacks
    them, or both do (CodeRabbit #321). The bundle's own fields, and its offline models, which the service has not,
    are not compared. Values are compared with their JSON types (same_json). A manifest that is no object is read as
    one without fields, and one without an object of models (model_map) as one without models: said where it is read,
    not raised here (CodeRabbit #321, round 46)."""
    def differs(mine, theirs, key):
        return key not in mine or key not in theirs or not same_json(mine[key], theirs[key])

    repo, service = (m if isinstance(m, dict) else {} for m in (repo, service))
    out = [key for key in sorted((set(service) | set(SHARED)) - {"models"}) if differs(service, repo, key)]
    theirs_all = model_map(repo)[0]
    for name, m in model_map(service)[0].items():
        theirs = theirs_all.get(name, {})
        out += [f"{name}.{key}" for key in sorted((set(m) | set(SHARED_MODEL)) - {"file"}) if differs(m, theirs, key)]
    return out


failed += [f"models.json: {key} differs, or one side lacks it" for key in manifest_differences(repo, service)]


def comparison_problems():
    """The comparison of the two manifests (manifest_differences) checked, on a made-up pair of its own: a real
    difference between the two, reported above, does not read as one the comparison missed, and a manifest under test
    with no models, or without a field, stops nothing before that report; the service's first model, read for the
    check, raised IndexError on "models": {} before the missing models were said (CodeRabbit #321, round 43). [] when
    the comparison finds what it should."""
    model = dict.fromkeys(SHARED_MODEL, 0)
    made = dict(dict.fromkeys(SHARED, "made up"), models={"live_safe_t0": model,
                                                          "live_safe_t15": dict(model, moment_s=15)})
    problems = []
    # ... which finds a note changed on one side alone, and a model field (CodeRabbit #321)
    if (manifest_differences(made, dict(made, population="another note")) != ["population"]
            or manifest_differences(made, dict(made)) != []
            or sorted(manifest_differences(made, dict(made, models={n: dict(m, trees=-1)
                                                                   for n, m in made["models"].items()})))
            != sorted(f"{n}.trees" for n in made["models"])):
        problems.append("models.json: the comparison of the two manifests misses a changed field")
    # ... and a shared field one side lacks, or both: the population note gone from one manifest, from the other, or
    # from both, and the test results gone from each model; a field of the bundle's own, which the service has not
    # (made), is no difference (CodeRabbit #321)
    without = {k: v for k, v in made.items() if k != "population"}
    untested = dict(made, models={n: {k: v for k, v in m.items() if k != "test_9_10_dec"}
                                  for n, m in made["models"].items()})
    if (manifest_differences(made, without) != ["population"]
            or manifest_differences(without, made) != ["population"]
            or manifest_differences(without, without) != ["population"]
            or sorted(manifest_differences(made, untested)) != sorted(f"{n}.test_9_10_dec" for n in made["models"])
            or manifest_differences(dict(made, made="elsewhere"), made) != []):
        problems.append("models.json: the comparison of the two manifests misses a shared field one side lacks")
    # ... and a value Python's == takes for one of another JSON type: a model's moment_s of false for 0, either way,
    # and a nested true for 1 or false for 0; 0 and 0.0, one JSON number, still agree (CodeRabbit #321)
    zero, false, real = ({**made, "models": dict(made["models"], live_safe_t0=dict(model, moment_s=v))}
                         for v in (0, False, 0.0))
    nested = dict(made, timing={"at": [1, {"n": 0}]})
    if (manifest_differences(zero, false) != ["live_safe_t0.moment_s"]
            or manifest_differences(false, zero) != ["live_safe_t0.moment_s"]
            or manifest_differences(zero, real) != []
            or manifest_differences(nested, dict(made, timing={"at": [True, {"n": 0}]})) != ["timing"]
            or manifest_differences(nested, dict(made, timing={"at": [1, {"n": False}]})) != ["timing"]
            or manifest_differences(nested, dict(made, timing={"at": [1.0, {"n": 0.0}]})) != []):
        problems.append("models.json: the comparison of the two manifests takes a Boolean for the number Python "
                        "equals it to")
    return problems


failed += comparison_problems()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect not followed: urllib raises it as the HTTPError of its own status (call)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def call(path, body=None):
    """The JSON answer to GET `path`, or to a POST of `body`, from the service's own answer: a redirect is not followed,
    and an answer that is no 2xx raises (urllib.error.HTTPError) before its body is read. A /health that sent the check
    to another page passed with that page's answer (CodeRabbit #321)."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(URL + path, data=data, headers={"content-type": "application/json"})
    with OPENER.open(req, timeout=30) as r:
        if not 200 <= r.status < 300:
            raise urllib.error.HTTPError(r.url, r.status, f"{path} answered {r.status}", r.headers, None)
        return json.load(r)


def body_bytes(body):
    """A JSON body as a browser sends it: in UTF-8, a letter beyond ASCII as its UTF-8 bytes, not as a \\u escape
    json.dumps writes by default, so that the service's decoder reads the bytes (CodeRabbit #321)."""
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def answer_of(r):
    """The answer of a response `r` to POST /score: its JSON for a 200, None for any other status, its body not read. A
    204's empty body read as JSON stopped the run on a JSONDecodeError, before the status checks said what came
    (CodeRabbit #321, round 48). A 200 is read as before, and one whose body is no JSON still stops the run."""
    return json.load(r) if r.status == 200 else None


def answered(body):
    """POST /score with a JSON body (body_bytes): the status and the answer (None for any status but 200, answer_of).
    Its own status, as status() and replied() give theirs: a redirect is not followed (OPENER), and a 303 to a page that
    scores passed as a 200 (CodeRabbit #321, round 43)."""
    req = urllib.request.Request(URL + "/score", data=body_bytes(body), headers={"content-type": "application/json"})
    try:
        with OPENER.open(req, timeout=30) as r:   # a redirect is not followed (call): its own status is the answer
            return r.status, answer_of(r)
    except urllib.error.HTTPError as e:
        return e.code, None


def is_probability(p):
    """A number from 0 to 1, no bool: NaN fails every comparison, so a NaN score would pass a check of its difference
    from another (CodeRabbit #321). Compared as it is: math.isfinite turned a whole number of 401 digits into a float,
    and stopped the check on an OverflowError; the range check refuses it, NaN and the infinities alike (CodeRabbit
    #321, round 45)."""
    return isinstance(p, (int, float)) and not isinstance(p, bool) and 0 <= p <= 1


def py_scored(want):
    """Whether the Python reference's answer is an eligible score whose p is a probability (is_probability): checked
    before its p is compared with the service's, where a p of None stopped the comparison on a TypeError, and one a
    hair below 0 passed beside the service's 0 (CodeRabbit #321, round 45)."""
    return isinstance(want, dict) and want.get("eligible") is True and is_probability(want.get("p"))


# the rule itself, both ways
if not (all(is_probability(p) for p in (0, 0.43, 1))
        and not any(is_probability(p) for p in (math.nan, math.inf, -0.1, 1.1, True, None, "0.4", 10 ** 400,
                                                -10 ** 400))):
    failed.append("is_probability")


def is_score(code, answer, t=15):
    """200 with eligible true and a probability from 0 to 1, from the model of moment `t`, the one the request asked
    for, of the models' version: a score, not just an accepted request. An answer of {"eligible": true, "p": 0.43}
    alone passed, for a request the parity loop never sends, the minimal static say (CodeRabbit #321)."""
    if code != 200 or not isinstance(answer, dict):
        return False
    return (answer.get("eligible") is True and is_probability(answer.get("p"))
            and answer.get("model") == f"live_safe_t{t}" and answer.get("version") == repo["version"])


def is_not_eligible(code, answer, t=15):
    """200 with eligible false and p null (not a missing p), from the model of moment `t` and of the models' version:
    the answer the API promises a visit not eligible, which the parity loop checks too. The refusal of a contact past
    the 200th code was checked for its status, eligibility and p alone, so an answer without its model or version
    passed (CodeRabbit #321, round 42)."""
    if code != 200 or not isinstance(answer, dict):
        return False
    return (answer.get("eligible") is False and "p" in answer and answer["p"] is None
            and answer.get("model") == f"live_safe_t{t}" and answer.get("version") == repo["version"])


CLOSED = "closed"   # the server closed the connection while the body was still being sent


def status(data):
    """POST /score with raw bytes, or with an iterable of bytes (sent chunked, without Content-Length): the status, or
    CLOSED. Past 80,000 bytes Bun answers 413 and closes the connection without reading the rest, so a client still
    sending gets a broken pipe or a reset instead of the 413, as timing decides (it failed CI once). Past 20,000
    bytes the service stops reading a chunked body itself (index.ts bodyWithin), with the same race for the rest of
    it (round 49). Any other error is raised."""
    req = urllib.request.Request(URL + "/score", data=data, headers={"content-type": "application/json"})
    try:
        with OPENER.open(req, timeout=30) as r:   # a redirect is not followed (call): its own status is the answer
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (BrokenPipeError, ConnectionResetError):   # while reading the answer
        return CLOSED
    except urllib.error.URLError as e:   # while sending the body
        if isinstance(e.reason, (BrokenPipeError, ConnectionResetError)):
            return CLOSED
        raise


def replied(data):
    """POST /score with raw bytes, or with an iterable of bytes (sent chunked, without Content-Length): the status and
    the answer (None for any status but 200, answer_of), or CLOSED and None for a connection closed while the body was
    sent or the answer read, as status() reads it."""
    req = urllib.request.Request(URL + "/score", data=data, headers={"content-type": "application/json"})
    try:
        with OPENER.open(req, timeout=30) as r:   # a redirect is not followed (call): its own status is the answer
            return r.status, answer_of(r)
    except urllib.error.HTTPError as e:   # noqa: silent — an error status is the answer, returned
        return e.code, None
    except (BrokenPipeError, ConnectionResetError):   # while reading the answer
        return CLOSED, None
    except urllib.error.URLError as e:   # while sending the body
        if isinstance(e.reason, (BrokenPipeError, ConnectionResetError)):
            return CLOSED, None
        raise


# the four counts /health gives (the README), each a whole number
COUNTS = ("scored", "not_eligible", "bad_request", "errors")


def counted(counts):
    """Whether /health's counts hold all four (COUNTS), each a whole number of 0 or more: one left out is no count of
    0, and a negative one is no count either, though its moves came out right (CodeRabbit #321, round 45)."""
    return isinstance(counts, dict) and all(type(counts.get(k)) is int and counts.get(k) >= 0 for k in COUNTS)


def health_wrong(health):
    """Whether /health's answer is not the one the README promises: ok true, the five site models in a list, this
    version, the four counts. A false ok, a missing one or one that is no boolean is wrong (CodeRabbit #321), and so
    are models given as an object keyed by their names, which sorted() would read as the list of its keys (CodeRabbit
    #321). A list with an item that is no name, None say, is wrong, where sorted() stopped the check on a TypeError
    before it said anything, and so is an answer without the counts the checks below read (CodeRabbit #321, round
    44)."""
    models = health.get("models") if isinstance(health, dict) else None
    return (not isinstance(health, dict) or health.get("ok") is not True
            or not isinstance(models, list) or not all(isinstance(m, str) for m in models)
            or sorted(models) != sorted(f"live_safe_t{t}" for t in MOMENTS)
            or health.get("version") != repo["version"] or not counted(health.get("counts")))


# the answers of /health that gave no counts, the first said as a failure (counts_now)
NO_COUNTS = []


def counts_now():
    """/health's counts, read now: those of its answer, or None for one without them, said as a failure once however
    often read. Indexed by "counts", such an answer stopped the check on a KeyError before it said anything (CodeRabbit
    #321, round 44); None is no count (counted), so each check that reads it fails with it."""
    health = call("/health")
    counts = health.get("counts") if isinstance(health, dict) else None
    if not counted(counts) and not NO_COUNTS:
        NO_COUNTS.append(health)
        failed.append(f"/health gave no counts of {', '.join(COUNTS)}: {health}")
    return counts if counted(counts) else None


def health_problems(health):
    """The failures of /health's answer (health_wrong), and of the check itself, on answers of its own made from the one
    the README promises (fixed, not the service's): that one must pass, and one with ok false, with no ok or an ok that
    is no boolean, with its models in no list or one that is no name, without its counts or with one below 0, must be
    wrong. The service's answer, of any shape, is only judged: made from it, a models list with an object in it, an
    answer of null or models of 5 stopped the check on a TypeError before its summary (CodeRabbit #321, rounds 44 and
    45)."""
    problems = [f"/health: {health}"] if health_wrong(health) else []
    good = {"ok": True, "models": [f"live_safe_t{t}" for t in MOMENTS], "version": repo["version"],
            "counts": dict.fromkeys(COUNTS, 0)}
    made = (dict(good, ok=False), {k: v for k, v in good.items() if k != "ok"}, dict(good, ok="true"), dict(good, ok=1),
            dict(good, models={n: {} for n in good["models"]}), dict(good, models=[*good["models"], None]),
            dict(good, models=[*good["models"][:-1], {}]), {k: v for k, v in good.items() if k != "counts"},
            dict(good, counts=dict(good["counts"], errors=-1)))
    if health_wrong(good) or not all(health_wrong(h) for h in made):
        problems.append("/health: an answer without ok true, with its models in no list or one that is no name, or "
                        "without its counts, passes the check")
    return problems


# nothing the service answers can be checked without them: said, and no request made; nor without the reference
# models, nor with a copy whose bytes could not be read (CodeRabbit #321, round 49)
if PREREQUISITES or repo_models_problem is not None or REFERENCES_MISSING or unread:
    for f in failed:
        print("FAILED:", f)
    sys.exit(1)
try:
    health = call("/health")
except urllib.error.HTTPError as e:
    sys.exit(f"/health answered {e.code}, not 2xx: neither its answer nor the scores were checked")
failed += health_problems(health)

def status_wrong(code, got):
    """Whether the answer to a parity request is none the API promises: every one is 200, eligible or not, with a JSON
    object; another 2xx with the right body is a failure too (CodeRabbit #321)."""
    return code != 200 or not isinstance(got, dict)


def answer_differs(got, want):
    """Whether the service's answer names another model than Python's, or another eligibility: a Boolean, as Python's
    is. 0, 1, "false" or none are wrong, though Python takes 0 == False (CodeRabbit #321)."""
    return (got.get("model") != want["model"] or not isinstance(got.get("eligible"), bool)
            or got["eligible"] != want["eligible"])



def counts_wrong(before, after, eligible, not_eligible):
    """Whether /health's counts moved by other than the parity requests' answers between `before` and `after`: scored
    by the eligible ones, not_eligible by the others, no bad request and no error. The instance serves this check alone
    (the docstring); on 27b6a7f an instance that counted no visit not eligible passed, its answers right (CodeRabbit
    #321). Counts that leave one of the four out, before or after, are wrong: read as 0 on both sides, an instance that
    gave no errors count passed whatever it met (CodeRabbit #321)."""
    if not (counted(before) and counted(after)):
        return True
    moved = {k: after[k] - before[k] for k in COUNTS}
    return moved != {"scored": eligible, "not_eligible": not_eligible, "bad_request": 0, "errors": 0}


def counts_check_problems():
    """counts_wrong checked on counts of its own, whole numbers: right ones pass, and counts that missed the visits not
    eligible, an error, or that leave the errors out, or give one that is no number, do not. Built from /health's own,
    an errors count of "0" raised TypeError ("0" + 1) before that answer's failure was said (CodeRabbit #321, round 43).
    [] when the check is right."""
    before = dict.fromkeys(COUNTS, 5)
    after = dict(before, scored=8, not_eligible=7)   # 3 answers eligible, 2 not
    unerring = [{k: v for k, v in c.items() if k != "errors"} for c in (before, after)]
    if (counts_wrong(before, after, 3, 2)
            or not counts_wrong(before, dict(after, not_eligible=5), 3, 2)
            or not counts_wrong(before, dict(after, errors=6), 3, 2)
            or not counts_wrong(*unerring, 3, 2)
            or not counts_wrong(before, unerring[1], 3, 2)
            or any(not counts_wrong(dict(before, errors=x), dict(after, errors=x), 3, 2) for x in (False, "5", 5.0))):
        return ["/health counts that missed the visits not eligible, an error, or that leave the errors out, pass the "
                "check"]
    return []


def moved_by(before, after):
    """How far each of the four counts moved from `before` to `after`; each None when either side is not counted (a
    count left out is no 0)."""
    if not (counted(before) and counted(after)):
        return dict.fromkeys(COUNTS)
    return {k: after[k] - before[k] for k in COUNTS}


def only_moved(**moved):
    """The four counts' moves when only those named moved, by the numbers given: each other by 0."""
    return dict(dict.fromkeys(COUNTS, 0), **moved)


scorer = Gen3Onnx(os.path.join(GEN3, "onnx"))
scored = not_eligible = worst = 0
said = {True: 0, False: 0}   # the service's answers by their eligibility, which /health counts
seen = {}   # the first answer of each eligibility, and Python's, for the check of the check below
counted_before = counts_now()
visits = load_v2_visits(os.path.join(GEN3, "parity"))
for v in visits:
    visit = Visit()
    for e in v["events"]:
        visit.add(e["uuid"], e["event"], e["props"], e["chain"])
    if visit.static() is None:   # no event on a businessclass host: nothing to score (the export starts every visit)
        failed.append(f"{v['visit_key']}: no start in the parity sample")
        continue
    seq, static = tokens_to_string(visit.tokens()), asdict(visit.static())
    for t in MOMENTS:
        want = scorer.score_visit(t, seq, static)
        code, got = answered({"t": t, "seq": seq, "static": static})
        if status_wrong(code, got):
            failed.append(f"{v['visit_key']} at {t} s: status {code}, not 200")
            continue
        if isinstance(got.get("eligible"), bool):
            said[got["eligible"]] += 1
        if got.get("version") != repo["version"]:   # every answer names the models it used, eligible or not
            failed.append(f"{v['visit_key']} at {t} s: version {got.get('version')!r}, not {repo['version']!r}")
        seen.setdefault(want["eligible"], (got, want))
        if answer_differs(got, want):
            failed.append(f"{v['visit_key']} at {t} s: service {got}, Python {want}")
        elif not want["eligible"]:
            not_eligible += 1
            if "p" not in got or got["p"] is not None:   # the API promises p: null, not a missing p
                failed.append(f"{v['visit_key']} at {t} s: not eligible, yet the answer is {got}")
        elif not (is_probability(got.get("p")) and is_probability(want.get("p"))):
            failed.append(f"{v['visit_key']} at {t} s: a score that is no probability: service {got}, Python {want}")
        else:
            scored += 1
            worst = max(worst, abs(got["p"] - want["p"]))
if worst > 1e-6:
    failed.append(f"largest score difference {worst:.1e}")
# /health counts the parity requests as the service answered them, a visit not eligible among them: the counts are the
# service's record of what nobody sees (CodeRabbit #321); and the check checked, on counts of its own that did not move
# for the visits not eligible, or moved for an error (counts_check_problems)
counted_after = counts_now()
if counts_wrong(counted_before, counted_after, said[True], said[False]):
    failed.append(f"/health counted {counted_before} then {counted_after} for {said[True]} answers eligible and "
                  f"{said[False]} not")
failed += counts_check_problems()
# ... which an answer with its eligibility as 0, 1, "false" or none is, of either kind: the check checked on the
# service's own answers, which it passes (CodeRabbit #321)
if sorted(seen) != [False, True]:
    failed.append(f"the parity visits gave answers of one eligibility only: {sorted(seen)}")
for got, want in seen.values():
    other = {k: v for k, v in got.items() if k != "eligible"}
    if answer_differs(got, want) or not all(answer_differs(dict(other, eligible=x), want)
                                            for x in (int(want["eligible"]), str(want["eligible"]).lower(), None)):
        failed.append(f"an answer whose eligibility is no Boolean passes the check: {got}")
    if answer_differs(other, want) is False:
        failed.append(f"an answer without eligible passes the check: {other}")
# ... and an answer of the service's with another status is wrong, of either kind, though its body is right: the check
# checked on the service's own answers, which it passes (CodeRabbit #321)
for got, _ in seen.values():
    if status_wrong(200, got) or not all(status_wrong(code, got) for code in (201, 204, 500)):
        failed.append(f"an answer with a status other than 200 passes the check: {got}")
if scored == 0:
    failed.append(f"no score from {len(visits)} parity visits")
print(f"copies and models.json checked; {scored} scores and {not_eligible} not eligible, from {len(visits)} parity visits, "
      f"largest difference {worst:.1e}")

# Wrong types and big bodies are the caller's error, counted; the same requests with the right types are scored.
ST = {"start_unix": 1796585132, "utm_source": "google", "viewport_width": 390}
GOOD = {"t": 15, "seq": "V:0 q:4.1", "static": ST}
BAD = [dict(GOOD, t=None), dict(GOOD, t="15"), {k: v for k, v in GOOD.items() if k != "t"}, dict(GOOD, seq=5),
       {k: v for k, v in GOOD.items() if k != "seq"}, dict(GOOD, static=dict(ST, utm_source=5)),
       dict(GOOD, static=dict(ST, landing_path=["/"])), dict(GOOD, static=dict(ST, start_unix=1e20)),
       # a time the Python reference cannot read, which a JS Date can: before year 1 in New York, from 10000 in UTC
       # (index.ts START_UNIX_MIN, START_UNIX_END) (CodeRabbit #321)
       dict(GOOD, static=dict(ST, start_unix=-62135579039)), dict(GOOD, static=dict(ST, start_unix=-62135579038.5)),
       dict(GOOD, static=dict(ST, start_unix=253402300800)), dict(GOOD, static=dict(ST, start_unix=253402387200)),
       dict(GOOD, static=dict(ST, viewport_width="wide")), dict(GOOD, static=[1]), dict(GOOD, seq="V:15 K:0"),
       dict(GOOD, static=dict(ST, has_gclid=-1)), dict(GOOD, static=dict(ST, has_msclkid=2)),
       dict(GOOD, static=dict(ST, has_gclid=0.5)),
       # a start_unix that is no whole number of seconds: the hour of -0.0005 was 19 here and 18 in the Python
       # reference, of -3600.0005 18 and 17 (index.ts badStatic) (CodeRabbit #321)
       dict(GOOD, static=dict(ST, start_unix=-0.0005)), dict(GOOD, static=dict(ST, start_unix=-3600.0005)),
       dict(GOOD, static=dict(ST, start_unix=1796585132.5))]
# The four counts are read around each request below, not bad_request alone: a refusal also counted as an error, or as
# a score, passed when only bad_request was read (CodeRabbit #321); and not around a batch: two refusals, one counted
# twice and one not, moved a batch's counts as two refusals counted once each (CodeRabbit #321)
def one_counted(send):
    """(what send() gave, how the four counts moved around it alone): /health read before and after the one request."""
    first = counts_now()
    got = send()
    return got, moved_by(first, counts_now())


def chunked(body):
    """`body` sent in pieces of 4,096 bytes, without Content-Length."""
    return iter([body[i:i + 4096] for i in range(0, len(body), 4096)])


refusals = [one_counted(lambda b=b: status(json.dumps(b).encode())) for b in BAD]
wrong = [b for b, (code, _) in zip(BAD, refusals) if code != 400]
big = json.dumps(dict(GOOD, pad="x" * 25_000)).encode()
big_runs = [one_counted(lambda: status(big)), one_counted(lambda: status(chunked(big)))]
too_big = [code for code, _ in big_runs]
# A body that is no UTF-8 is refused and counted, not read with U+FFFD for its bytes (CodeRabbit #321); one in UTF-8
# with letters beyond ASCII is scored (below).
not_utf8, not_utf8_moved = one_counted(lambda: status(json.dumps(dict(GOOD, static=dict(ST, device="Mobile"))).encode()
                                                      .replace(b"Mobile", b"Mob\xffle")))
refusals = refusals + big_runs + [(not_utf8, not_utf8_moved)]
miscounted = [moved for _, moved in refusals if moved != only_moved(bad_request=1)]
# Past 80,000 bytes (maxRequestBodySize) Bun answers 413 itself: a Content-Length over it never reaches the service and
# is not counted; a chunked body is cut while the service reads it, and is counted. The README says both. Either way the
# 413 or a connection closed mid-body (CLOSED) is a refusal; the counts tell who refused.
huge = json.dumps(dict(GOOD, pad="x" * 85_000)).encode()
(huge_plain, plain_moved), (huge_chunked, chunked_moved) = (one_counted(lambda: status(huge)),
                                                            one_counted(lambda: status(chunked(huge))))
past_moved = [plain_moved, chunked_moved]
past_limit = [huge_plain, past_moved[0]["bad_request"], huge_chunked, past_moved[1]["bad_request"]]


def stalled_connection(wait):
    """The connection stalled_status() sends on, with the path it asks for and the headers the proxy needs: to the
    service, or through the proxy urllib takes for URL, by its rules (urllib.request.getproxies, proxy_bypass), as
    OPENER sends every other check: an HTTP service's whole URL asked of the proxy, an HTTPS service reached through
    the tunnel the proxy opens (CONNECT), a user and password in the proxy's URL sent to it as urllib sends them.
    Sent straight to the service, one reached through HTTPS_PROXY alone failed this check while the others passed
    (CodeRabbit #321, round 51). The proxy's rules are read for the service's host and port, as urllib reads them
    (Request.host): a NO_PROXY entry of host:port, which takes the other checks straight to the service, was read for
    the host alone, and this check went through the proxy (CodeRabbit #321, round 52)."""
    parts = urllib.parse.urlsplit(URL)
    path = parts.path.rstrip("/") + "/score"
    host = parts.netloc.rpartition("@")[2]   # host[:port], as urllib.request.Request.host gives it
    proxy = None if urllib.request.proxy_bypass(host) else urllib.request.getproxies().get(parts.scheme)
    if not proxy:
        kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        return kind(parts.hostname, parts.port, timeout=wait), path, {}
    via = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
    login = {}
    if via.username is not None:
        user_password = f"{urllib.parse.unquote(via.username)}:{urllib.parse.unquote(via.password or '')}"
        login = {"Proxy-Authorization": "Basic " + base64.b64encode(user_password.encode()).decode("ascii")}
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(via.hostname, via.port or 80, timeout=wait)
        conn.set_tunnel(parts.hostname, parts.port or 443, headers=login)
        return conn, path, {}
    whole = urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    return http.client.HTTPConnection(via.hostname, via.port or 80, timeout=wait), whole, login


class _Until:
    """A connection's socket whose every send and receive is given only the time left before `until`, by the monotonic
    clock, TimeoutError once none is left (stalled_status): the socket's timeout bounds each read alone, and an
    answer whose headers came in pieces closer than it kept the check waiting past the wait (CodeRabbit #321, round
    52). The rest is the socket's."""

    def __init__(self, sock, until):
        self._sock, self._until = sock, until

    def _left(self):
        left = self._until - time.monotonic()
        if left <= 0:
            raise TimeoutError("the wait is over")
        self._sock.settimeout(left)

    def sendall(self, data, *args):
        self._left()
        return self._sock.sendall(data, *args)

    def send(self, data, *args):
        self._left()
        return self._sock.send(data, *args)

    def recv_into(self, buffer, *args):
        self._left()
        return self._sock.recv_into(buffer, *args)

    def recv(self, size, *args):
        self._left()
        return self._sock.recv(size, *args)

    def makefile(self, mode="rb", *args, **kwargs):
        """The answer's reader, http.client's, read through this wrapper. It holds the socket open, counted as
        socket.makefile() counts its readers: uncounted, the connection's close() once the headers said "close"
        closed the socket under the reader, and a body read after it failed (EBADF)."""
        self._sock._io_refs += 1   # given back by the reader's close() (SocketIO.close, _decref_socketios)
        return io.BufferedReader(socket.SocketIO(self, "rb"))

    def __getattr__(self, name):
        return getattr(self._sock, name)


# A chunked body past 20,000 bytes that then stops, never ended, gets 413 as its 20,001st byte is read, counted once:
# read whole first, the service waited for the rest, taking up to 80,000 bytes, and answered nothing until Bun's own
# idle timeout closed the connection (CodeRabbit #321, round 49)
def stalled_status(size, wait=5):
    """POST /score with a chunked body of `size` bytes that never ends: the status answered within `wait` seconds,
    CLOSED for a connection closed instead, or None for no answer by then. Sent to the path the other checks send to,
    URL + "/score": a service behind a path ("https://example.test/gen3") got it at "/score", and a sound one failed
    (CodeRabbit #321, round 50); through the proxy the other checks take (stalled_connection) (CodeRabbit #321, round
    51). The wait bounds the whole request, by the monotonic clock: the socket's timeout bounds each read alone, and an
    answer whose headers came in pieces less than `wait` apart, its status past the wait, passed (CodeRabbit #321,
    round 51). It ends the request too, each send and read given only what is left of it (_Until), the connection's
    own setup, the proxy's tunnel and TLS among it, each step within the socket's timeout and the time looked at once
    it is made: the late answer was refused only once all of it had come (CodeRabbit #321, round 52)."""
    until = time.monotonic() + wait
    conn, path, login = stalled_connection(wait)
    try:
        conn.connect()
        conn.sock = _Until(conn.sock, until)
        conn.putrequest("POST", path, skip_accept_encoding=True)
        for name, value in login.items():
            conn.putheader(name, value)
        conn.putheader("content-type", "application/json")
        conn.putheader("transfer-encoding", "chunked")
        conn.endheaders()
        data = b"{" + b" " * (size - 1)
        for i in range(0, size, 4096):
            piece = data[i:i + 4096]
            conn.send(b"%x\r\n%s\r\n" % (len(piece), piece))   # no last chunk: the body never ends
        status = conn.getresponse().status
        return status if time.monotonic() <= until else None
    except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected):
        return CLOSED
    except TimeoutError:   # noqa: silent — no answer within the wait is the answer, None
        return None
    finally:
        conn.close()


stalled, stalled_moved = one_counted(lambda: stalled_status(20_001))


def stalled_failure(status, moved):
    """What the check says of the stalled body's answer (stalled_status) and how the counts moved, None when sound: 413,
    counted as one bad request. A connection closed is no 413 here: the client has sent its last piece and waits for
    the answer, so a service that counted the body and closed without answering passed, where the bodies a client
    is still sending may meet a close (status) (CodeRabbit #321, round 50)."""
    if status == 413 and moved == only_moved(bad_request=1):
        return None
    return (f"a chunked body of 20,001 bytes that never ended got {status} within 5 s, counted {moved}; expected 413 "
            "as its 20,001st byte was read, counted as one bad request")
# ... and the four counts read around each right request too: each one scored counts once in `scored`, and no other
# count moves; a score of the minimal static ({"start_unix": ...}) not counted passed, the next baseline taken after it
# (CodeRabbit #321). Each is a score of the model of the moment it asks for, of the models' version (is_score): an
# answer of the minimal static without them passed, the parity loop sending every field (CodeRabbit #321)
RIGHT = [GOOD, dict(GOOD, t=0), dict(GOOD, seq=""), dict(GOOD, static={"start_unix": 1796585132}),
         dict(GOOD, static=dict(ST, has_gclid=1, has_msclkid=False)), dict(GOOD, static=dict(ST, device="Móbile")),
         # the first and the last second the Python reference reads (CodeRabbit #321)
         dict(GOOD, static=dict(ST, start_unix=-62135579038)), dict(GOOD, static=dict(ST, start_unix=253402300799))]
right_runs = [one_counted(lambda g=g: answered(g)) for g in RIGHT]
right = [answer for answer, _ in right_runs]
right_moved = [moved for _, moved in right_runs]
not_scored = [(g["t"], code, answer) for g, (code, answer) in zip(RIGHT, right) if not is_score(code, answer, g["t"])]
# The limit itself, 20,000 bytes: a right request of exactly that size is scored, sent with its Content-Length and
# chunked, and one of 20,001 bytes gets 413 both ways, each counted alone (one_counted). The padded bodies above are
# over any limit near it: a service that took 24,000 bytes refused them as well (CodeRabbit #321). Each size is sent in
# ASCII and in UTF-8 whose letters take two bytes each, 20,001 bytes in some 10,000 characters: a service that counted
# characters, not bytes, took that one, where an ASCII body has as many of each (CodeRabbit #321)
PAD = len(json.dumps(dict(GOOD, pad="")).encode())
PAD_UTF8 = len(json.dumps(dict(GOOD, pad=""), ensure_ascii=False).encode())
edge_bodies = {(n, "ASCII"): json.dumps(dict(GOOD, pad="x" * (n - PAD))).encode() for n in (20_000, 20_001)}
def two_byte_pad(n):   # the pad that makes the request n bytes in UTF-8, its letters two bytes each, one x for an odd n
    return "\u00e9" * ((n - PAD_UTF8) // 2) + "x" * ((n - PAD_UTF8) % 2)


edge_bodies.update({(n, "UTF-8"): json.dumps(dict(GOOD, pad=two_byte_pad(n)), ensure_ascii=False).encode()
                    for n in (20_000, 20_001)})
edge_runs = {(n, text, how): one_counted(lambda b=b, how=how: replied(b if how == "with its length" else chunked(b)))
             for (n, text), b in edge_bodies.items() for how in ("with its length", "chunked")}
edge = {k: answer for k, (answer, _) in edge_runs.items()}
edge_moved = {k: moved for k, (_, moved) in edge_runs.items()}
if wrong:
    failed.append(f"not refused with 400: {wrong}")
# The chunked one may meet a closed connection instead: the service answers 413 at its 20,001st byte, and the client
# still sends the rest (status). It is counted as one bad request either way (miscounted): a run on a busy machine got
# [413, 'closed'] for a sound service (round 49)
if too_big[0] != 413 or too_big[1] not in (413, CLOSED):
    failed.append(f"a body over 20,000 bytes got {too_big}, not 413 (plain; chunked: or the connection closed)")
if b"M\xc3\xb3bile" not in body_bytes(dict(GOOD, static=dict(ST, device="M\u00f3bile"))):
    failed.append("the body with letters beyond ASCII is not sent in UTF-8")
if not_utf8 != 400:
    failed.append(f"a body that is no UTF-8 got {not_utf8}, not 400")
if len(refusals) != len(BAD) + 3 or miscounted:
    failed.append(f"of the {len(BAD) + 3} refusals, {len(miscounted)} moved the counts by other than one bad request "
                  f"and no other count: {miscounted[:3]}")
if not (past_limit[0] in (413, CLOSED) and past_limit[2] in (413, CLOSED)
        and past_moved == [only_moved(), only_moved(bad_request=1)]):
    failed.append(f"bodies over 80,000 bytes: plain {past_limit[0]} moved the counts by {past_moved[0]}, chunked "
                  f"{past_limit[2]} by {past_moved[1]}; expected 413 (or the connection closed) not counted, then "
                  "counted as one bad request, and no other count moved")
if stalled_failure(stalled, stalled_moved) is not None:
    failed.append(stalled_failure(stalled, stalled_moved))
if not_scored:
    failed.append(f"right requests not scored: {not_scored} (each must be 200 with eligible true and p from 0 to 1, "
                  "of the model of its moment and the models' version)")
if right_moved != [only_moved(scored=1)] * len(RIGHT):
    failed.append(f"the {len(RIGHT)} right requests moved the counts by {right_moved}; expected each scored once "
                  "and no other count")
if (any(len(b) != n for (n, _), b in edge_bodies.items())
        or not all(len(edge_bodies[(n, "UTF-8")].decode()) <= 15_000 for n in (20_000, 20_001))
        or not all(is_score(*edge[(20_000, text, how)])
                   and edge[(20_001, text, how)] in ((413, None), (CLOSED if how == "chunked" else 413, None))
                   for text in ("ASCII", "UTF-8") for how in ("with its length", "chunked"))
        or any(edge_moved[(n, text, how)] != (only_moved(scored=1) if n == 20_000 else only_moved(bad_request=1))
               for n, text, how in edge_moved)):
    failed.append(f"at the limit: {edge} counted {edge_moved}; expected 20,000 bytes scored and 20,001 bytes 413 "
                  "(chunked: or the connection closed), "
                  "in ASCII and in UTF-8 of two bytes a letter, with their length and chunked, each counted alone as "
                  "one score or one bad request, and no other count")
# ... the check checked: an error counted beside the refusals, a count left out, and a score at the limit counted as a
# visit not eligible are each a wrong move (CodeRabbit #321)
_c = dict.fromkeys(COUNTS, 0)
if (moved_by(_c, dict(_c, bad_request=3, errors=1)) == only_moved(bad_request=3)
        or moved_by(_c, {k: v for k, v in dict(_c, bad_request=3).items() if k != "errors"}) == only_moved(bad_request=3)
        or moved_by(_c, dict(_c, scored=1, not_eligible=1, bad_request=2)) == only_moved(scored=2, bad_request=2)
        or moved_by(_c, dict(_c, bad_request=3)) != only_moved(bad_request=3)):
    failed.append("the counts' moves: the comparison misses a count that moved, or one left out")
# ... and a score is one of the model of the moment asked for and of the models' version: an answer without either,
# or with another moment's model or another version, is none (CodeRabbit #321)
_s = {"model": "live_safe_t15", "eligible": True, "p": 0.43, "version": repo["version"]}
if (not is_score(200, _s) or not is_score(200, dict(_s, model="live_safe_t0"), 0)
        or any(is_score(200, x) for x in ({k: v for k, v in _s.items() if k != "model"},
                                          {k: v for k, v in _s.items() if k != "version"},
                                          dict(_s, model="live_safe_t30"), dict(_s, version=repo["version"] + "x"),
                                          dict(_s, model="full_t15")))
        or is_score(200, _s, 30)):
    failed.append("is_score: an answer without its model or version, or of another moment or version, passes")
# ... and so is an answer for a visit not eligible, with p null, not left out (CodeRabbit #321, round 42)
_n = {"model": "live_safe_t0", "eligible": False, "p": None, "version": repo["version"]}
if (not is_not_eligible(200, _n, 0) or not is_not_eligible(200, dict(_n, model="live_safe_t15"))
        or any(is_not_eligible(200, x, 0) for x in ({k: v for k, v in _n.items() if k != "model"},
                                                     {k: v for k, v in _n.items() if k != "version"},
                                                     {k: v for k, v in _n.items() if k != "p"},
                                                     dict(_n, p=0.43), dict(_n, eligible=True), dict(_n, eligible=0),
                                                     dict(_n, model="live_safe_t15"), dict(_n, model="full_t0"),
                                                     dict(_n, version=repo["version"] + "x")))
        or is_not_eligible(201, _n, 0)):
    failed.append("is_not_eligible: an answer without its model, version or p null, or of another moment, passes")
print(f"wrong types refused: {len(BAD) - len(wrong)} of {len(BAD)}; big bodies {too_big}; a body that is no UTF-8 "
      f"{not_utf8}; refusals counted as other than one bad request each: {len(miscounted)}; past 80,000 bytes [plain, "
      f"counted, chunked, counted] {past_limit}; right ones scored {len(RIGHT) - len(not_scored)} of {len(RIGHT)}, "
      f"each counted once: {right_moved == [only_moved(scored=1)] * len(RIGHT)}; at the limit, in ASCII and in "
      f"UTF-8, 20,000 bytes scored {[is_score(*a) for (n, _, _), a in edge.items() if n == 20_000]} and 20,001 bytes "
      f"{[a[0] for (n, _, _), a in edge.items() if n == 20_001]}, counted {edge_moved}; a chunked body of 20,001 bytes "
      f"that never ended {stalled}, counted {stalled_moved}")

# A width the float32 input cannot hold is no width: scored as a missing one, as the Python reference scores it
# (gen3_onnx.js toModelInput, gen3_onnx.py encode) (CodeRabbit #321). The three scores are compared with the
# reference's, and 1e39's with none's, not 390's with them: a model none of whose splits for this request reads the
# width scores all three alike. The width is checked where it enters the model instead: 1e39 and none give NaN, 390
# gives 390, in gen3_onnx.py here, and in gen3_onnx.js, the same bytes as the service's copy (checked above), in
# onnx/tests/test_js.js (CodeRabbit #321).
wide = [answered(dict(GOOD, static=dict(ST, viewport_width=w))) for w in (1e39, None, 390)]
wide_py = [scorer.score_visit(15, GOOD["seq"], dict(ST, viewport_width=w)) for w in (1e39, None, 390)]
model15 = scorer.models[15]
at = model15["features"].index("viewport_width") if "viewport_width" in model15["features"] else None
wide_in = [] if at is None else [float(encode({"viewport_width": w}, model15)[0, at]) for w in (1e39, None, 390)]


def wide_holds(wide, wide_py, wide_in, at):
    """Whether the service's answers for a width of 1e39, none and 390 (`wide`) are scores, the first two alike, each
    the Python reference's (`wide_py`), which are scores whose p is a probability (py_scored) before they are compared,
    and the model's inputs (`wide_in`, the width's at `at`) NaN, NaN and 390. The three comparisons below are functions
    so that test_health_probe.py runs them on answers of its own: the text "all(map(py_scored, ...))" found in this
    file passed a comparison that no longer called it (CodeRabbit #321, round 46)."""
    return (all(is_score(*a) for a in wide) and wide[0][1]["p"] == wide[1][1]["p"] and all(map(py_scored, wide_py))
            and all(abs(a[1]["p"] - b["p"]) < 1e-6 for a, b in zip(wide, wide_py))
            and (at is None or (math.isnan(wide_in[0]) and math.isnan(wide_in[1]) and wide_in[2] == 390)))


wide_ok = wide_holds(wide, wide_py, wide_in, at)
if not wide_ok:
    failed.append(f"a width of 1e39, none and 390: service {wide}, Python {wide_py}, model input {wide_in}")
print(f"a width the float32 input cannot hold is scored as none, here and in Python, and enters the model as none: "
      f"{wide_ok}")

# A start_unix before 1970, in whole seconds, at the edge of an hour in New York (-3601 and -1 the last second of one,
# -3600 and 0 the first of the next), gets the Python reference's score, as a start after 1970 does: the time the
# service reads the hour of is the reference's (CodeRabbit #321)
EDGES = (-3601, -3600, -1, 0)
early = [answered(dict(GOOD, static=dict(ST, start_unix=s))) for s in EDGES]
early_py = [scorer.score_visit(15, GOOD["seq"], dict(ST, start_unix=s)) for s in EDGES]


def early_holds(early, early_py):
    """Whether the service's answers for the starts before 1970 (`early`) are scores, each the Python reference's
    (`early_py`), those scores whose p is a probability (py_scored) before they are compared (wide_holds)."""
    return (all(is_score(*a) for a in early) and all(map(py_scored, early_py))
            and all(abs(a[1]["p"] - b["p"]) < 1e-6 for a, b in zip(early, early_py)))


early_ok = early_holds(early, early_py)
if not early_ok:
    failed.append(f"a start_unix before 1970 at an hour's edge {EDGES}: service {early}, Python {early_py}")
print(f"a start_unix before 1970 at an hour's edge, scored as the Python reference scores it: {early_ok}")

# Past the 200th code only the contact codes count (gen3_features.kept_tokens): the models were trained on the first 200
# and the tracker sends no more, so a sequence from elsewhere is read the same way (CodeRabbit #321).
V200 = " ".join(["V:0"] * 200)
cut = [answered({"t": 0, "seq": V200 + " q:0", "static": ST}), answered({"t": 0, "seq": V200, "static": ST}),
       answered({"t": 0, "seq": V200 + " D:0", "static": ST})]
cut_py = [scorer.score_visit(0, V200 + " q:0", ST), scorer.score_visit(0, V200, ST), scorer.score_visit(0, V200 + " D:0", ST)]


def cut_holds(cut, cut_py):
    """Whether past the 200th code the service (`cut`) and the Python reference (`cut_py`) score a 201st code as none,
    and refuse a contact: the reference's two scores read as scores whose p is a probability (py_scored) before they
    are compared (wide_holds)."""
    return (is_score(*cut[0], 0) and is_score(*cut[1], 0) and cut[0][1]["p"] == cut[1][1]["p"]
            and is_not_eligible(*cut[2], 0) and py_scored(cut_py[0]) and py_scored(cut_py[1])
            and cut_py[0]["p"] == cut_py[1]["p"] and cut_py[2]["eligible"] is False
            and abs(cut[0][1]["p"] - cut_py[0]["p"]) < 1e-6)


cut_ok = cut_holds(cut, cut_py)
if not cut_ok:
    failed.append(f"past the 200th code: service {cut}, Python {cut_py}")
print(f"past the 200th code a code changes nothing and a contact ends eligibility, here and in Python: {cut_ok}")

# Requests at once (CodeRabbit #321): Bun serves them concurrently. With onnxruntime-web 1.31.1 no inference starts
# while another runs (measured on Bun 1.4.4: scoring/README.md), but whatever a version of either does, each request
# must get the score it gets alone. 40 different requests (eight sequences at each moment), each one's score alone
# first, then all of them released together by a barrier, so that a response mixed up with another request's, whose
# answer alone differs, cannot pass.
SEQS = ["V:0", "V:0 q:4.1", "V:0 q:4.1 K:4.1", "V:0 K:2", "V:0 q:1 q:2", "V:0 Fo:3", "V:0 Fd:5 q:6", "V:0 L:1"]
BODIES = [dict(GOOD, t=t, seq=q) for t in MOMENTS for q in SEQS]
alone = {(b["t"], b["seq"]): answered(b) for b in BODIES}
BURST = len(BODIES)
gate = threading.Barrier(BURST)


def together(body):
    gate.wait(timeout=60)
    return (body["t"], body["seq"]), answered(body)


before_burst = counts_now()
with ThreadPoolExecutor(max_workers=BURST) as pool:
    burst = list(pool.map(together, BODIES))
after_burst = counts_now()
burst_wrong = [(k, code, answer) for k, (code, answer) in burst
               if not is_score(code, answer, k[0]) or not is_score(*alone[k], k[0]) or answer != alone[k][1]]
# ... and /health moved by the 40 scores alone, every other count still: requests answered right but also counted as
# bad requests passed when only the scores and the errors were read (counts_wrong) (CodeRabbit #321)
burst_moved = moved_by(before_burst, after_burst)
if burst_wrong or counts_wrong(before_burst, after_burst, BURST, 0):
    failed.append(f"{BURST} requests at once: {len(burst_wrong)} not scored as alone ({burst_wrong[:3]}), the counts "
                  f"moved by {burst_moved}")
# How many of the requests a mix-up would show in: those whose answer alone no other request has. The model's name
# tells the moments apart whatever the scores; within a moment only the score does, so a model set that gives fewer
# different scores leaves more mix-ups unseen. That is reported, not failed: a model set is accepted on its scores and
# its counts, whatever their spread (CodeRabbit #321).
answers = [json.dumps(alone[k][1], sort_keys=True) for k in alone]
unique = sum(1 for a in answers if answers.count(a) == 1)
print(f"{BURST} different requests at once ({len(set(answers))} different answers alone, {unique} of them no other "
      f"request has, where a mix-up shows): {BURST - len(burst_wrong)} scored as alone; counted "
      f"{burst_moved['scored']} scores, {burst_moved['not_eligible']} not eligible, {burst_moved['bad_request']} bad "
      f"requests, {burst_moved['errors']} errors")
for f in failed:
    print("FAILED:", f)
sys.exit(1 if failed else 0)
