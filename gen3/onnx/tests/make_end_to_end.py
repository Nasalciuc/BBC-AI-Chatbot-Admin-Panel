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
every retrain all the same (CodeRabbit #321). Needs lightgbm and pandas, as training does.

It moves end_to_end.json under the lock tests/make_fixture.py takes to move both files (tests/.make_fixture.lock), and
under it checks that models.json and the archive are still those it read: a run that read an older bundle stops
without writing, so it never puts its end_to_end.json beside a newer run's fixture.json (publishing) (CodeRabbit #321).
end_to_end.json names the fixture.json it was published beside, by its sha256 (fixture_sha256): the one in tests/ when
it is run alone, the one it is moved in with when make_fixture.py runs it. test_python.py refuses a pair whose
fixture.json is another, as a second move that failed leaves it (fixture.json new, end_to_end.json old) (CodeRabbit
#321)."""
import contextlib
import gzip
import hashlib
import json
import os
import sys
import tarfile
import tempfile
import zlib

B = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
G = os.path.dirname(B)
sys.path.insert(0, G)
import run_output  # noqa: E402
from gen3_features import VisitorHistory, VisitStatic, features_at, parse_sequence  # noqa: E402

SEQUENCE = "V:0 q:4.1 K:4.1 Fe:9.8"
VISIT = {"start_unix": 1796585132, "landing_path": "/", "device": "Desktop", "os": "Windows", "browser": "Chrome",
         "viewport_width": 1920, "country": "US", "channel_type": "Paid Search", "utm_source": "google", "has_gclid": 1}
# (variant, moment, sequence, history)
CASES = (("full", 15, SEQUENCE, {"visit_no": 3, "prior_contact": 1, "prev_gap_h": 26.5}),
         ("live_safe", 15, SEQUENCE, None),
         ("live_safe", 30, SEQUENCE + " Fd:22.5", None))
TARGET = os.path.join(B, "tests", "end_to_end.json")


def file_sha256(path):
    """The sha256 of the file at `path`, as hex; None when there is none."""
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except FileNotFoundError:   # noqa: silent — None is the answer for no file, which test_python.py then refuses
        return None
# the lock both scripts take to move the fixtures, in the folder they are moved into (publishing)
LOCK_NAME = ".make_fixture.lock"
# the key fixture.json names its rows' LightGBM models under (make_fixture.PINS): read by publish() (stale_pins)
FIXTURE_PINS = "lightgbm_sha256"
# ... and the vocabulary its rows' features were built with, by the sha256 of its lists that build them (vocab_sha256):
# read by publish() too (stale_vocab) (CodeRabbit #321)
FIXTURE_VOCAB = "vocab_sha256"
# The lists of a vocabulary the features are built from (gen3_features.features_at): the rest of it, its source and
# dates, builds none
VOCAB_LISTS = ("dyn_codes", "landing_top", "campaign_top")
# ... and the inputs its rows were laid out for, model by model (layout_sha256): read by publish() too (stale_layouts)
# (CodeRabbit #321, round 48)
FIXTURE_LAYOUT = "layout_sha256"


# The fixture as read by none yet: each check below then reads fixture.json itself (_named)
_UNREAD = object()


def _named(fixture_path, key, fixture=_UNREAD):
    """What fixture.json names under `key`: read from `fixture`, the fixture as publish() read it once, or from the file
    at `fixture_path`; None when it cannot be read, is no object, or names nothing there."""
    if fixture is _UNREAD:
        try:
            with open(fixture_path, encoding="utf-8") as fh:
                fixture = json.load(fh)
        except (OSError, ValueError):   # noqa: silent — nothing read: the check finds it stale, and publish() stops
            return None
    return fixture.get(key) if isinstance(fixture, dict) else None


def vocab_sha256(vocab) -> str:
    """The sha256 of the lists of `vocab` the features are built from (VOCAB_LISTS), each under its name, as JSON in one
    spelling (a list it lacks null): two vocabularies alike in those lists give the same, whatever else they hold, the
    export's path say (CodeRabbit #321)."""
    lists = {k: (vocab if isinstance(vocab, dict) else {}).get(k) for k in VOCAB_LISTS}
    return hashlib.sha256(json.dumps(lists, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def stale_vocab(fixture_path, meta, fixture=_UNREAD) -> bool:
    """Whether fixture.json (at `fixture_path`) names another vocabulary than models.json's (`meta`) as the one its
    rows' features were built with (FIXTURE_VOCAB): rows of other lists hold other inputs than live scoring computes,
    however their models' pins match, and end_to_end.json's cases, built from models.json's lists, were published
    beside them. A fixture that names none, or cannot be read, is (CodeRabbit #321). `fixture`, when given, is the
    fixture as publish() read it, the file not read again (_named)."""
    return _named(fixture_path, FIXTURE_VOCAB, fixture) != vocab_sha256(meta.get("vocab"))


def layout_sha256(model) -> str:
    """The sha256 of a model's inputs as models.json (`model`, one of its models) lays them out: its features, in
    order, and the levels of each categorical one, in order, as JSON in one spelling; the rest of it, its trees and
    test figures, lays out none. make_fixture.py checks the layout against the run's (layout_mismatch) and names it in
    fixture.json, model by model (FIXTURE_LAYOUT) (CodeRabbit #321, round 48)."""
    m = model if isinstance(model, dict) else {}
    laid = {"features": m.get("features"), "categorical": m.get("categorical")}
    return hashlib.sha256(json.dumps(laid, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def stale_layouts(fixture_path, meta, fixture=_UNREAD):
    """The models of models.json (`meta`) and of fixture.json (at `fixture_path`) whose inputs the fixture's rows were
    not laid out for (FIXTURE_LAYOUT), sorted: a name either has and the other has not, or a layout that differs. A
    manifest that lost viewport_width from live_safe_t15's features, its pin and vocabulary the same, passed: build()
    reads the booster's own columns, and the command published end_to_end.json and said it was done, while the Python
    adapter built 57 inputs for a model of 58 (CodeRabbit #321, round 48). A fixture that names no layouts, or cannot
    be read, gives every model of `meta`. `fixture` as stale_vocab takes it."""
    named = _named(fixture_path, FIXTURE_LAYOUT, fixture)
    laid = {n: layout_sha256(m) for n, m in meta["models"].items()}
    if not isinstance(named, dict):
        return sorted(laid)
    return sorted(n for n in set(named) | set(laid) if n not in named or n not in laid or named[n] != laid[n])


def stale_pins(fixture_path, meta, fixture=_UNREAD):
    """The models of models.json (`meta`) and of fixture.json (at `fixture_path`) whose LightGBM model the fixture's
    rows were not scored with (FIXTURE_PINS), sorted: a name either has and the other has not, or a pin that differs.
    A fixture that names no pins, or cannot be read, gives every model of `meta` (CodeRabbit #321). `fixture` as
    stale_vocab takes it."""
    named = _named(fixture_path, FIXTURE_PINS, fixture)
    pinned = {n: m.get("lightgbm_sha256") for n, m in meta["models"].items()}
    if not isinstance(named, dict):
        return sorted(pinned)
    return sorted(n for n in set(named) | set(pinned) if n not in named or n not in pinned or named[n] != pinned[n])


def pin_mismatches(meta, texts):
    """The models whose LightGBM text model in the archive (`texts`, name -> bytes) is not the one models.json pins
    (lightgbm_sha256), or that one of the two lacks: every model, not only those the cases name, so that a run of
    make_fixture.py stops before it stages anything (CodeRabbit #321). A model models.json names with no pin is one of
    them, also when the archive lacks it too: the two would agree on nothing (CodeRabbit #321)."""
    pins = {n: m.get("lightgbm_sha256") for n, m in meta["models"].items()}
    got = {n: hashlib.sha256(t).hexdigest() for n, t in texts.items()}
    return sorted(n for n in set(pins) | set(got) if not pins.get(n) or pins.get(n) != got.get(n))


def booster_layout(text):
    """The inputs a LightGBM text model (`text`, bytes) was fitted with, as its header, its parameters and its end give
    them: (its feature names, in order, from feature_names=, the levels of its categorical features, in order, from
    pandas_categorical:, and the names of those features, in that order, from the indices of [categorical_feature: ]),
    each None when the model does not say it. pandas gives the levels in the order of the categorical columns, the
    order of those indices: the k-th list of levels is the feature at the k-th index."""
    lines = text.decode("utf-8", errors="replace").splitlines()
    names = next((line[len("feature_names="):].split(" ") for line in lines if line.startswith("feature_names=")), None)
    levels = next((line[len("pandas_categorical:"):] for line in reversed(lines)
                   if line.startswith("pandas_categorical:")), None)
    at = next((line[len("[categorical_feature:"):].rstrip("]").strip() for line in lines
               if line.startswith("[categorical_feature:")), None)
    cats = None
    if names is not None and at is not None:
        try:
            cats = [names[i] for i in sorted(int(x) for x in at.split(",") if x.strip())]
        except (ValueError, IndexError):   # noqa: silent — indices that name no feature say none: not the manifest's
            cats = None
    try:
        return names, (json.loads(levels) if levels is not None else None), cats
    except ValueError:   # noqa: silent — levels that are no JSON say none: the model's layout is not the manifest's
        return names, None, cats


def booster_mismatches(meta, texts):
    """The models of models.json (`meta`) whose inputs it lays out otherwise than the LightGBM model the archive holds
    for them (`texts`, name -> bytes, booster_layout): their features, in order, the categorical among them, in order,
    or those features' levels. The manifests can agree with each other on a layout the pinned model was not fitted
    with: both without viewport_width, make_fixture.py published fixtures for a 57-column input of a model that takes
    58, whose sha256 they still pinned (CodeRabbit #321, round 51). Each feature's levels are read as the model's for
    that feature, by its name (booster_layout's third part), in whatever order models.json names them: compared in the
    order it named them, a categorical object sorted by its keys, the layout unchanged, stopped both generators, and
    one level list moved to another feature's name, the names in the same order, passed (CodeRabbit #321, round 52).
    The order of each list of levels stays the model's. A model the archive lacks is the pins' to report
    (pin_mismatches)."""
    wrong = []
    for name, m in meta["models"].items():
        if name not in texts:
            continue
        names, levels, cats = booster_layout(texts[name])
        listed = m.get("categorical") or {}
        levels, cats = levels or [], cats or []   # (a model with no categorical feature may say its levels are null)
        if (names is None or names != m.get("features") or len(cats) != len(levels) or set(cats) != set(listed)
                or any(listed[f] != kept for f, kept in zip(cats, levels))):
            wrong.append(name)
    return sorted(wrong)


def archive_texts(path):
    """The LightGBM text models of an archive (gen3/models/lightgbm.tar.gz), name -> bytes. ValueError for an archive
    that holds a name twice: a dict would keep the last of the two, so an old model before the pinned copy passed every
    check while the archive shipped both. test_python.py reads the archive with this one too (CodeRabbit #321). So for
    a member under a model's name (.txt) that is no regular file, a link or a folder: the read skipped it, and the
    regular member of that name passed the pin, while the archive held the other too (CodeRabbit #321). The gzip
    stream is read to its end, where its trailer (its CRC and length) is checked: tarfile stops at the tar's end blocks,
    and an archive that lost its last eight bytes, every model and those blocks whole, passed (CodeRabbit #321). The
    members must end at the tar's end, a block of zeros: tarfile ends its list without a word at a header that is no
    header (its checksum wrong), and a model written after it, a second copy of a pinned one, was never read, while the
    gzip trailer passed (CodeRabbit #321). That end is two blocks of zeros, and only zeros follow it to the stream's
    end, the padding of the tar's last record: tarfile ends its list at the first zero block too, and a copy of a model
    after it, or any data after the end, went unread while the stream was read to its trailer (CodeRabbit #321)."""
    texts = {}
    try:
        with tarfile.open(path, "r:gz") as tf:
            for m in tf.getmembers():
                if m.name.endswith(".txt"):
                    if not m.isfile():
                        raise ValueError(f"{os.path.basename(path)}: {m.name} is no regular file: a model is one")
                    name = m.name[:-len(".txt")]
                    if name in texts:
                        raise ValueError(f"{os.path.basename(path)} holds {m.name} twice: one model per name")
                    texts[name] = tf.extractfile(m).read()
            tf.fileobj.seek(tf.offset)   # where the list of members ended
            if tf.fileobj.read(tarfile.BLOCKSIZE) != tarfile.NUL * tarfile.BLOCKSIZE:
                raise tarfile.ReadError(f"{os.path.basename(path)}: its members end at a block that is no tar header, "
                                        "not at the tar's end: what follows it is not read")
            if tf.fileobj.read(tarfile.BLOCKSIZE) != tarfile.NUL * tarfile.BLOCKSIZE:
                raise tarfile.ReadError(f"{os.path.basename(path)}: its members end at one block of zeros, not at the "
                                        "two of the tar's end: what follows it is not read")
            while True:   # the rest of the stream, to its trailer: zeros alone, the padding of the tar's last record
                chunk = tf.fileobj.read(1 << 16)
                if not chunk:
                    break
                if chunk.strip(tarfile.NUL):
                    raise tarfile.ReadError(f"{os.path.basename(path)}: data after the tar's end, which no reader of "
                                            "the archive reads")
    except (EOFError, zlib.error, gzip.BadGzipFile) as e:   # a gzip stream cut short, or broken: no archive to read
        raise tarfile.ReadError(f"{os.path.basename(path)}: its gzip stream is cut short or broken ({e})") from e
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
    except (ValueError, OSError, tarfile.TarError) as e:   # a name twice, a stream cut short, none (archive_texts)
        sys.exit(f"{e}; nothing written")
    wrong = pin_mismatches(meta, texts)
    if wrong:
        sys.exit(f"lightgbm.tar.gz does not hold the models models.json pins (lightgbm_sha256): {wrong}; "
                 "nothing written")
    # ... and lays out each model's inputs as the model it pins was fitted with: make_fixture.py calls this before it
    # stages either file (booster_mismatches) (CodeRabbit #321, round 51)
    unlike = booster_mismatches(meta, texts)
    if unlike:
        sys.exit(f"models.json lays out the inputs of {unlike} otherwise than the LightGBM models lightgbm.tar.gz "
                 "holds for them (their feature_names and pandas_categorical): convert the bundle again from the run; "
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


def bundle_changed(meta):
    """What of the bundle is no longer what a run read as `meta`: models.json, or the archive's models it pins
    (pin_mismatches); None when both are as read (CodeRabbit #321)."""
    try:
        with open(os.path.join(B, "models.json"), encoding="utf-8") as fh:
            now = json.load(fh)
    except (OSError, ValueError) as e:   # noqa: silent — returned as the reason the run stops (publishing)
        return f"models.json cannot be read ({e})"
    if now != meta:
        return "models.json changed"
    try:
        wrong = pin_mismatches(meta, archive_texts(os.path.join(G, "models", "lightgbm.tar.gz")))
    except (OSError, ValueError, tarfile.TarError) as e:   # noqa: silent — returned as the reason the run stops
        return f"lightgbm.tar.gz cannot be read ({e})"
    return f"lightgbm.tar.gz no longer holds the models models.json pins ({wrong})" if wrong else None


@contextlib.contextmanager
def publishing(folder, meta):
    """Held while a run moves fixtures into `folder` (tests/): the lock there (LOCK_NAME), the one make_fixture.py
    takes to move both files and this script to move end_to_end.json alone, taken in one step, another run's lock a
    SystemExit with nothing written; then, under it, the bundle checked to be the one the run read (`meta`:
    bundle_changed), so that a run that read an older bundle stops without writing rather than put its files over a
    newer run's (CodeRabbit #321). The lock is removed once the run is done, this run's alone (never another run's).
    A Ctrl-C from before the lock is made to after it is removed is held (run_output.sigint_held), and raised once it
    is gone, unless the run stops on an error of its own: the work under the lock (the bundle's check, the staging and
    the moves, a second or so) goes on to its end. Held only from the lock's creation to its record as this run's
    (CodeRabbit #321) and as it was removed, one that came after the moves, before the removal's own hold began, left
    the lock, and every later run stopped at it until it was removed by hand (CodeRabbit #321)."""
    lock = os.path.join(folder, LOCK_NAME)
    with run_output.sigint_held():
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            sys.exit(f"{lock} is there: another make_fixture.py or make_end_to_end.py run is writing the fixtures "
                     "(remove it if none is); nothing written")
        # this run's from the open on: a close that fails then still leaves its removal to this run, where the next run
        # stopped at it (CodeRabbit #321)
        try:
            os.close(fd)
            changed = bundle_changed(meta)
            if changed:
                sys.exit(f"{changed} since this run read the bundle: nothing written; run it again")
            yield
        finally:
            os.unlink(lock)


@contextlib.contextmanager
def staged(content, target=None, prefix=".end_to_end.", indent=1, newline=True):
    """`content` as JSON in a file of its own beside `target` (TARGET when None), its path given to the block, which
    moves it over `target` (os.replace) once every output is ready. The file is this helper's to remove until the block
    ends, and is removed then if it is still there: an error, a failed move or a Ctrl-C anywhere from its creation on
    leaves none behind, and one that comes while it is made is held until its name is kept here
    (run_output.sigint_held). Before, its path was handed back once it was written, and a Ctrl-C that came before the
    caller kept the path left the file there (CodeRabbit #321). Its descriptor is closed too, whoever holds it: the raw
    one mkstemp gives, until the file object takes it, then the file object; one stopped between the two left the
    descriptor open, which no look at the folder sees (CodeRabbit #321). A close that fails still leaves the file's
    removal to run, and its error goes on after it: it skipped the removal before (CodeRabbit #321). A Ctrl-C while
    they are cleaned up is held until both are done, and raised then, unless the block's own error goes on: one during
    the cleanup after a failed move skipped the removal, and the staged file stayed (CodeRabbit #321). One that comes
    as the block ends, before the cleanup holds it, is the block's error too, and the cleanup runs: it was raised
    outside the try, and the staged file stayed, where a caller made no hold of its own (CodeRabbit #321)."""
    target = TARGET if target is None else target
    tmp = fd = fh = None

    def clean_up():
        try:
            if fh is not None:
                fh.close()   # closed already, but for a stop before its block
            elif fd is not None:
                os.close(fd)
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except FileNotFoundError:   # noqa: silent — moved over its target (os.replace), as it was to be
                    pass

    try:
        with run_output.sigint_held():
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=prefix, suffix=".json")
            fh = os.fdopen(fd, "w", encoding="utf-8")
            fd = None   # the file object's now
        with fh:
            json.dump(content, fh, indent=indent, allow_nan=False)   # JSON has no Infinity or NaN
            if newline:
                fh.write("\n")
        yield tmp
        with run_output.sigint_held():   # a Ctrl-C meanwhile goes on once both are cleaned up
            clean_up()
    except BaseException:   # ... the cleanup tried again then, which finds a file removed or moved already
        with run_output.sigint_held(reraise=False):   # the error that stopped the block goes on, not a Ctrl-C after it
            clean_up()
        raise


def publish(content, meta):
    """content moved over TARGET in one step (os.replace), under the lock, the bundle still the one `meta` (models.json
    as the run read it) was read from (publishing) (CodeRabbit #321); if the move fails (TARGET a folder, say), the
    staged file is removed before the error goes on, so no .end_to_end.*.json is left beside it (CodeRabbit #321). A
    Ctrl-C that comes once the move is made finds no staged file to remove: the error that goes on is the Ctrl-C, not
    the FileNotFoundError of that removal, and TARGET holds the new content (CodeRabbit #321). It names the
    fixture.json beside TARGET as it is under the lock (fixture_sha256, the docstring). With no fixture.json there, it
    stops, nothing written: an end_to_end.json that names none would be refused by test_python.py, whatever fixture
    came after it; make_fixture.py writes the two (CodeRabbit #321). So does one whose rows were scored with other
    LightGBM models than models.json pins (stale_pins): after a retrain that changed only live_safe_t120,
    end_to_end.json was published beside the old fixture.json, and the command said it was done; make_fixture.py
    writes the two (CodeRabbit #321). So does one whose rows' features were built with other lists of the vocabulary
    than models.json's (stale_vocab), the export's path and the rest of it aside: a models.json whose campaign_top lost
    a value, its pins the same, passed (CodeRabbit #321). So does one whose rows were laid out for other inputs than
    models.json's (stale_layouts): their features or the levels of a categorical one, in order (CodeRabbit #321, round
    48). A fixture that matches all three serves as it is, its rows not sampled again. It is read once, under the lock:
    its sha256 and the three checks are of the same bytes; read again for each check, the sha256 named a file the
    checks never read (CodeRabbit #321, round 49)."""
    with publishing(os.path.dirname(TARGET), meta):
        fixture_path = os.path.join(os.path.dirname(TARGET), "fixture.json")
        try:
            with open(fixture_path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:   # noqa: silent — said below: no fixture, nothing written
            raw = None
        if raw is None:
            sys.exit(f"{fixture_path} is not there: end_to_end.json would "
                     "name no fixture; run tests/make_fixture.py, which writes both; nothing written")
        fixture = hashlib.sha256(raw).hexdigest()
        try:
            read = json.loads(raw.decode("utf-8"))
        except ValueError:   # noqa: silent — no JSON: each check below finds it stale, and publish() stops
            read = None
        stale = stale_pins(fixture_path, meta, read)
        if stale:
            sys.exit(f"{fixture_path} was scored with other LightGBM models than models.json pins for {stale}: run "
                     "tests/make_fixture.py, which writes both; nothing written")
        if stale_vocab(fixture_path, meta, read):
            sys.exit(f"{fixture_path} was built with other lists than models.json's vocabulary "
                     f"({', '.join(VOCAB_LISTS)}): run tests/make_fixture.py, which writes both; nothing written")
        laid_out = stale_layouts(fixture_path, meta, read)
        if laid_out:
            sys.exit(f"{fixture_path} was laid out for other inputs than models.json's for {laid_out} (their features, "
                     "or the levels of a categorical one, in order): run tests/make_fixture.py, which writes both; "
                     "nothing written")
        paired = dict(content, fixture_sha256=fixture)
        with staged(paired) as tmp:
            os.replace(tmp, TARGET)


if __name__ == "__main__":
    with open(os.path.join(B, "models.json"), encoding="utf-8") as fh:
        META = json.load(fh)
    out = build(META)
    publish(out, META)
    print({c["model"]: c["p_lightgbm"] for c in out["cases"]})
