"""Final gen-3 models with a steadier choice of the number of trees.

Step 1: train 25 Nov 01:00 - 5 Dec, early stopping on 6-8 Dec (three days instead of one: at 60 s and 120 s one day held
only 260-530 visits and stopped as early as 6 trees). Step 2: refit on 25 Nov 01:00 - 8 Dec with 1.1 x the best number of
trees (at least 20, with Python's round). Test: 9 Dec 00:00 - 10 Dec 07:00 UTC (visits younger than 2 h at export time
left out). Same features, settings and population as train.py; a row at t ends at the visit's first contact
(in_training_frame).
Vocabularies (build_vocab.py --until): <frozen_vocab.json>, the one the final models ship with, counted on the visits
that start before the first test day; <vocab for the trees>, optional, counted on those that start before the first
early-stopping day, for step 1 alone, so that no visit that starts on the early-stopping or test days shapes the lists
the number of trees is chosen with (--until goes by the visit's start: a visit that starts before the cutoff counts
whole, its codes after the cutoff too) (CodeRabbit #321). Without it, step 1
uses <frozen_vocab.json>, as the models of 10 Dec did (their vocabulary counted every day of the export). Before
anything is written, each must have a valid until_utc no later than its day, 9 Dec and 6 Dec 00:00 UTC; a missing,
null or unreadable one is refused like a later one (so the frozen_vocab.json of 10 Dec, which has none, is refused);
and its dyn_codes, landing_top and campaign_top must be lists of strings.
The categories of each categorical feature are those of the rows a model is fitted on (with_levels): step 1 takes
them from its fit days, step 2 from its refit days, and a value seen only on other days is missing, as a value the model
never saw is when it is scored (gen3_onnx.encode). The models of 10 Dec took them from every row, the test days
included; LightGBM sends an unseen category and a missing value down the same branch, so their scores are the same, but
their published category lists also hold values only the test days had.
Before anything is written, every split of every moment must hold visits with and without a contact (fit and stop to
fit and stop on, test for the AUC and its interval), and every frame is built, both vocabularies', so a column the
export lacks or a value that does not convert stops the run too; otherwise it stops and writes nothing (CodeRabbit
#321). The export must carry the bot_rule column bot_rules.py adds, which is not in this repository (gen3/README.md,
Going live): one without it, or with no visit flagged, is refused first (CodeRabbit #321).
<out dir> must be new, not made yet (an empty folder is refused too, whose group and access list the run would not
keep), its name not ending in ".partial", the stages' names, nor that of a folder it is in (run_output.py), as
train.py's: the run writes every file into <out dir>.partial and becomes <out dir> in one rename
once all are written and closed. A run that fails or is stopped (Ctrl-C) removes its folder and publishes nothing, so
the same <out dir> can be given again once that folder is gone; a removal that fails is reported on stderr with the
folder's path, and the next run given that <out dir> stops at the folder left: confirm that no run is writing into it
(the run that reported it has stopped) before removing it (CodeRabbit #321). One failure comes after the rename: the
run is at <out dir>, but which folder is there could not be read back, twice (run_output.Unconfirmed, its message
naming <out dir>). The run then stops with that error, its folder left at <out dir>, its owner's alone, and the same
<out dir> is refused as taken: look at what is there (lgb_models.json names the run) before using it, or give a new
<out dir> (CodeRabbit #321, round 49). No run writes into one that holds a run: a
run's manifest and models are
always of that run, and no rerun can leave the earlier one without its manifest, as moving the files in one by one
could (CodeRabbit #321). Of two runs given the same <out dir> at once, the first to make <out dir>.partial writes, and
the other stops before it writes anything, as does one that makes it after the first published.
lgb_models.json names the vocabulary step 1 used (vocab_for_trees, a file name) and holds the sha256 of its content
(vocab_for_trees_sha256, of the list as read, keys sorted, beside vocab_sha256 for the final one, which it holds too):
two files of the same name can hold different lists, which can choose a different number of trees (CodeRabbit #321).
Per model, _test_<name>.pkl holds the test rows' features and the LightGBM probability together, written once after the
fit, with the run's id (_run) and the sha256 of the model's text file (_model_sha256), which lgb_models.json, written
last, also holds (run, lightgbm_sha256):
onnx/tests/make_fixture.py stops on files of two different runs, of an interrupted one, or of another model than the
one onnx/models.json was converted from.
Usage: python -I train_final.py <export .csv.gz> <gen3-live-features dir> <out dir> <frozen_vocab.json> [<vocab for the trees>]
"""
import csv
import gzip
import hashlib
import json
import os
import sys
import uuid
import zlib

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

SRC, PKG, VOC = sys.argv[1], sys.argv[2], sys.argv[4]
VOC_TREES = sys.argv[5] if len(sys.argv) > 5 else None   # VOC, VOC_TREES: file paths; VOCAB, VOCAB_TREES: their lists
sys.path.insert(0, PKG)
import run_output  # noqa: E402
from gen3_features import (CONTACT_FLAGS, TRAIN_COLUMNS, VisitorHistory, VisitStatic, export_problem,  # noqa: E402
                           export_width, features_at, in_training_frame, odd_countries, odd_labels, parse_sequence,
                           visitor_histories, vocab_problems)

# <out dir> resolved once, links and ".." followed as the system follows them, and checked before anything is computed:
# a new folder, not made yet, outside any stage (run_output.py) (CodeRabbit #321)
try:
    OUT = run_output.destination(sys.argv[3])
except run_output.NoParent as e:   # a file named in the path, before training (CodeRabbit #321)
    sys.exit(f"{e}: give an <out dir> whose folder can be made")
if run_output.taken(OUT):
    sys.exit(f"{OUT} is there already: give each run a new directory, one not made yet (an empty one is "
             f"refused too: the run would not keep its group and access list)")
if run_output.reserved(OUT):
    sys.exit(f"{OUT}: a name that ends in {run_output.SUFFIX} is a run's stage, not its output, nor is a folder in one: "
             f"give the run another")
ts = lambda s: pd.Timestamp(s, tz="UTC").timestamp()
# The splits are by the visit's start (part), not by the time of its outcome: a visit's label (label) is its whole
# visit's, a contact at any time after its start, so one that starts late on 5 Dec can take its label from a contact on
# 6 Dec, and one that starts late on 8 Dec from 9 Dec. The early-stopping score and the test AUC can then be a little
# optimistic, from the few visits that cross a boundary; the models in models.json were trained so. A holdout of only
# its own period's outcomes would need the labels cut at each boundary, in the export or in label() (CodeRabbit #321).
P = {"fit": ("2026-11-25 01:00", "2026-12-06"), "stop": ("2026-12-06", "2026-12-09"), "test": ("2026-12-09", "2026-12-10 07:00")}
BOUNDS = {name: (ts(a), ts(z)) for name, (a, z) in P.items()}   # read once, not at every comparison (CodeRabbit #321)


def counted_before(path, day):
    """The vocabulary at `path`, refused unless its until_utc is a valid time no later than `day` (UTC): a missing,
    null or unreadable cutoff is refused like a later one (CodeRabbit #321). Its lists must be there, as lists of
    strings (gen3_features.vocab_problems): a run stopped by them on its first frame would have removed the earlier
    run's lgb_models.json (CodeRabbit #321)."""
    vocab = json.load(open(path, encoding="utf-8"))
    if vocab_problems(vocab):
        sys.exit(f"{path} is no vocabulary the features can read ({'; '.join(vocab_problems(vocab))}): build it with "
                 f"build_vocab.py; nothing was written")
    until = vocab.get("until_utc") if isinstance(vocab, dict) else None
    cutoff = pd.to_datetime(until, utc=True, errors="coerce") if isinstance(until, str) else pd.NaT
    if pd.isna(cutoff) or cutoff > pd.Timestamp(day, tz="UTC"):
        sys.exit(f"{path} was counted up to {until if until is not None else 'the end of its export'}: build it with "
                 f"build_vocab.py --until {day} or earlier; nothing was written")
    return vocab


VOCAB = counted_before(VOC, P["test"][0])   # the final fit's: no test day
VOCAB_TREES = counted_before(VOC_TREES, P["stop"][0]) if VOC_TREES else VOCAB   # step 1's: no early-stopping day


def digest(vocab):
    """The sha256 of a vocabulary's content, whatever its file's name or layout."""
    return hashlib.sha256(json.dumps(vocab, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
MOMENTS = (0, 15, 30, 60, 120)
CATEGORICAL = ["src", "device", "os", "browser", "site", "landing", "landing_top", "campaign_top", "channel_type"]
LABELS = CONTACT_FLAGS   # each 0 or 1 (odd_labels, below)
DROP = {"live_safe": ["channel_type", "is_us", "visit_no", "prior_contact", "prev_gap_h", "n_Cf", "n_Co"], "full": []}
PARAMS = dict(learning_rate=0.03, num_leaves=31, min_child_samples=40, subsample=0.8, subsample_freq=1, colsample_bytree=0.8,
              reg_lambda=1.0, random_state=0, n_jobs=2, verbose=-1)
rng = np.random.default_rng(11)
RUN = uuid.uuid4().hex   # in every _test_<name>.pkl and in lgb_models.json, written last

csv.field_size_limit(10**8)
# strict: a file cut inside a quoted cell is refused, never read with that cell's text so far as its whole value, a
# sequence "V:0" for one cut short (CodeRabbit #321)
try:
    with gzip.open(SRC, "rt", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, strict=True)
        rows = list(reader)
# ... nor a gzip stream cut short or damaged, which fails in the decompression before the CSV reader sees it (EOFError,
# gzip.BadGzipFile, zlib.error), nor text that is no UTF-8: each said as an export that cannot be read, not a traceback
# (CodeRabbit #321, round 44)
except (csv.Error, EOFError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError) as e:
    sys.exit(f"{SRC}: no whole CSV file ({e}); nothing was written")
# the export's columns and cells, each named once and each row whole, and the bot filter: a column bot_rules.py wrote,
# not one missing or blank on every row (gen3_features.export_problem) (CodeRabbit #321)
problem = export_problem(reader.fieldnames, rows, TRAIN_COLUMNS)
if problem:
    sys.exit(f"{SRC}: {problem}; nothing was written")
rows = sorted((r for r in rows if r["bot_rule"] == ""), key=lambda r: int(r["start_unix"]))
# each visit's history from the visits before it, those of its own second none before another (gen3_features)
# (CodeRabbit #321)
hist = {k: VisitorHistory(**h) for k, h in visitor_histories(rows).items()}
# the splits' window from the bounds read once (BOUNDS), the ones part() reads (CodeRabbit #321)
WINDOW_START, WINDOW_END = BOUNDS["fit"][0], BOUNDS["test"][1]
win = [r for r in rows if WINDOW_START <= int(r["start_unix"]) < WINDOW_END]
# the IP country as the export writes it, two capital letters or blank (country_written): is_us reads it as it is, so
# any other spelling stops the run before anything is written, as the scorer refuses it (CodeRabbit #321)
odd = odd_countries(win)
if odd:
    sys.exit(f"{SRC}: country {odd[:5]} is not two capital letters or blank, as the export writes it")
# each contact flag 0 or 1, as the export writes it, checked before the lock is taken and the previous run's
# lgb_models.json removed: a flag of 2 would pass the check for both labels below and stop the run in the AUC, with
# that manifest gone (odd_labels) (CodeRabbit #321)
odd = odd_labels(win)
if odd:
    sys.exit(f"{SRC}: contact flags {odd[:5]} are not 0 or 1, as the export writes them; nothing was written")
TOKS = {r["visit_key"]: parse_sequence(r["sequence_from_start"]) for r in win}


def part(st):
    return next((name for name, (a, z) in BOUNDS.items() if a <= st < z), None)


# each visit's split, once: the checks before anything is written and the frames take the same (CodeRabbit #321)
PART = {r["visit_key"]: part(int(r["start_unix"])) for r in win}


def label(r):
    return int(max(int(r[c]) for c in LABELS))


def rows_at(t):
    """The visits of the population at second t, in start order."""
    return [r for r in win if in_training_frame(TOKS[r["visit_key"]], t, float(r["t_exit_s"]), r["t_first_contact_s"])]


def with_levels(X, rows):
    """X with each categorical column made categorical over the values of `rows` (the rows a model is fitted on); any
    other value is missing."""
    X = X.copy()
    for c in CATEGORICAL:
        if c in X.columns:
            levels = sorted(X.loc[rows, c].dropna().unique())
            X[c] = pd.Categorical(X[c].where(X[c].isin(levels)), categories=levels)
    return X


def frame_at(t, vocab):
    recs, ys, parts, keys = [], [], [], []
    for r in rows_at(t):
        s = VisitStatic(start_unix=int(r["start_unix"]), utm_source=r["utm_source"], utm_campaign=r["utm_campaign"],
                        landing_path=r["landing_path"], site=r["site"], device=r["device"], os=r["os"], browser=r["browser"],
                        viewport_width=export_width(r["viewport_width"]), country=r["country"],   # \N, NULL: none
                        channel_type=r["channel_type"], has_gclid=int(r["has_gclid"]), has_msclkid=int(r["has_msclkid"]))
        recs.append(features_at(TOKS[r["visit_key"]], t, s, hist[r["visit_key"]], vocab))
        ys.append(label(r))
        parts.append(PART[r["visit_key"]])
        keys.append(r["visit_key"])
    return pd.DataFrame(recs), np.array(ys), np.array(parts), np.array(keys)


# A split without both labels cannot be fitted, stopped on or scored (roc_auc_score): checked on every moment before
# anything is written, so a run that cannot finish leaves no model behind (CodeRabbit #321).
short = []
for t in MOMENTS:
    sel = rows_at(t)
    for name in P:
        ys = [label(r) for r in sel if PART[r["visit_key"]] == name]
        if sum(ys) in (0, len(ys)):
            short.append(f"t={t}s {name}: {len(ys)} visits, {sum(ys)} with a contact")
if short:
    sys.exit("each split needs visits with and without a contact; nothing was written: " + "; ".join(short))
# Every frame, both vocabularies' where they differ, built before anything is written or removed: a value that does not
# convert (a has_gclid of "x", say) stops the run here, an earlier run's lgb_models.json still beside its models, where
# make_fixture.py reads it (CodeRabbit #321); a column the export lacks stops it before, at export_problem().
try:
    FRAMES = {t: (frame_at(t, VOCAB), None if VOCAB_TREES is VOCAB else frame_at(t, VOCAB_TREES)[0]) for t in MOMENTS}
except (KeyError, TypeError, ValueError) as e:
    raise SystemExit(f"{SRC} cannot be read into the features ({e!r}); nothing was written") from e
# the periods, and the final fit's own: fit is early stopping's training part, and the models saved are fit on fit and
# stop together (final = fit | stop below); read as the final fit's, fit's end date was three days early (CodeRabbit
# #321, round 44)
meta = {"run": RUN, "trained_on": os.path.basename(SRC), "periods_utc": dict(P, final_fit=(P["fit"][0], P["stop"][1])),
        "vocab": VOCAB, "vocab_sha256": digest(VOCAB),
        "vocab_for_trees": os.path.basename(VOC_TREES if VOC_TREES else VOC),   # a file name: its content's sha256 too
        "vocab_for_trees_sha256": digest(VOCAB_TREES), "models": {}}
# Claimed in one step, after the checks, as train.py claims its <out dir> (run_output.py): the run writes into <out
# dir>.partial, inside the scope that removes it, and becomes <out dir> in one rename once every file of it is written
# and closed (CodeRabbit #321). A stage another run made is never this run's to remove, and a run that published <out
# dir> after the check above stops this one before it trains.
try:
    try:
        STAGE = run_output.claim(OUT)
    except run_output.NoParent as e:   # no stage is there: a file in the path, or a folder that cannot be made
        sys.exit(f"{e}: give an <out dir> whose folder can be made")
    except FileExistsError:
        sys.exit(f"{run_output.stage_of(OUT)} is there: another run is writing for {OUT}, or one stopped without "
                 f"removing it: give each run its own <out dir>, or remove it")
    except run_output.OutTaken:
        sys.exit(f"{OUT} is there already: give each run a new directory, one not made yet (an empty one is "
                 f"refused too: the run would not keep its group and access list)")
    except run_output.NotNew as e:   # no rename here that refuses a folder there: no stage made (CodeRabbit #321)
        sys.exit(f"{e}: train where there is one (Linux, macOS, Windows); nothing was written")
    except run_output.NotPrivate as e:   # no private stage here (a Windows Python, macOS access lists): none kept
        sys.exit(f"{e}; nothing was written")   # what to do instead is in the message (CodeRabbit #321)
    except run_output.Unverified as e:   # made, but not known as this run's: left there, said by the cleanup below
        sys.exit(str(e))   # what to do is in the message (CodeRabbit #321, round 44)
    for t in MOMENTS:
        (X, y, prt, keys), X_trees = FRAMES[t]
        Xt = X if X_trees is None else X_trees   # the same rows, in the same order
        fit, stop, te = prt == "fit", prt == "stop", prt == "test"
        final = fit | stop
        Xa, Xb = with_levels(Xt, fit), with_levels(X, final)   # step 1 and step 2 each with the categories it fits on
        for variant, drop in DROP.items():
            cols = [c for c in X.columns if c not in drop]
            cols_t = [c for c in Xt.columns if c not in drop]   # the two vocabularies may count different codes
            # Early stopping watches both metrics LightGBM computes on the stopping days: eval_metric's AUC and the
            # objective's own, binary log loss, which the sklearn API evaluates as well. Without first_metric_only it stops
            # at the first of the two that has not improved for 150 rounds and keeps that metric's best iteration, which
            # sets the refit's size below. That is the policy the models in models.json were trained with, kept as it is:
            # AUC alone would change their tree counts. LightGBM is not pinned here; its 4.x sklearn API works this way
            # (lightgbm.early_stopping, LGBMModel.fit's eval_metric) (CodeRabbit #321).
            a = lgb.LGBMClassifier(n_estimators=3000, **PARAMS)
            a.fit(Xa.loc[fit, cols_t], y[fit], eval_set=[(Xa.loc[stop, cols_t], y[stop])], eval_metric="auc",
                  callbacks=[lgb.early_stopping(150, verbose=False)])
            n = max(20, int(round(1.1 * a.best_iteration_)))
            b = lgb.LGBMClassifier(n_estimators=n, **PARAMS).fit(Xb.loc[final, cols], y[final])
            p = b.predict_proba(Xb.loc[te, cols])[:, 1]
            yy = y[te]
            boot = [roc_auc_score(yy[s], p[s]) for s in (rng.choice(len(yy), len(yy)) for _ in range(1000)) if yy[s].min() != yy[s].max()]
            top = np.argsort(-p)[:max(1, int(0.1 * len(p)))]
            test = {"visits": int(te.sum()), "contacts": int(yy.sum()), "auc": round(roc_auc_score(yy, p), 4),
                    "auc_ci95": [round(float(np.percentile(boot, 2.5)), 4), round(float(np.percentile(boot, 97.5)), 4)],
                    "ap": round(average_precision_score(yy, p), 4), "top10_contact_rate": round(float(yy[top].mean()), 4),
                    "base_rate": round(float(yy.mean()), 4), "mean_score": round(float(p.mean()), 4)}
            name = f"{variant}_t{t}"
            path = os.path.join(STAGE, name + ".txt")
            run_output.makefile(path)   # its owner's to append the category lists to, whatever the umask
            b.booster_.save_model(path)
            with open(path, "rb") as fh:
                sha = hashlib.sha256(fh.read()).hexdigest()   # the converter copies it into onnx/models.json
            booster = lgb.Booster(model_file=path)
            cats = [c for c in cols if c in CATEGORICAL]   # pandas_categorical follows the fitted frame's column order
            meta["models"][name] = {
                "moment_s": t, "variant": variant, "features": cols, "categorical": cats,
                # the trees the saved file holds (LightGBM can stop before n when no split is left) and the n asked for
                "categories": dict(zip(cats, booster.pandas_categorical)), "trees": booster.num_trees(), "trees_requested": n,
                "best_iteration_on_6_8_dec": a.best_iteration_,
                "train_visits": int(final.sum()), "lightgbm_sha256": sha, "test": test}
            # the test rows' features as the scorer gets them (raw values), with the probability, in one file; each
            # file of the run made its owner's to read and write first, whatever the umask: under 0400 the run was
            # published with its files unreadable to their owner, and make_fixture.py could open none of them
            # (run_output.makefile) (CodeRabbit #321, round 45)
            pkl = os.path.join(STAGE, f"_test_{name}.pkl")
            run_output.makefile(pkl)
            X.loc[te].reset_index(drop=True).assign(_p_lightgbm=p, _run=RUN, _model_sha256=sha).to_pickle(pkl)
            csv = os.path.join(STAGE, f"_test_{name}.csv")
            run_output.makefile(csv)
            pd.DataFrame({"visit_key": keys[te], "y": yy, "p": p}).to_csv(csv, index=False)
        print(f"t={t}s done", flush=True)
    manifest = os.path.join(STAGE, "lgb_models.json")
    run_output.makefile(manifest)
    with open(manifest, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    # The summary comes before the publication: a Ctrl-C, or a stdout that is gone, while it is printed stops a run
    # not published yet, which can be run again; printed after it, either ended a published run as a failed one, and
    # the rerun found <out dir> taken (CodeRabbit #321)
    for name, m in meta["models"].items():
        print(f"{name:15s} trees {m['trees']:4d} of {m['trees_requested']:4d} (stop {m['best_iteration_on_6_8_dec']:4d}) | AUC {m['test']['auc']:.3f} {m['test']['auc_ci95']} | top10 {m['test']['top10_contact_rate']:.2f} base {m['test']['base_rate']:.3f} mean {m['test']['mean_score']:.3f}",
              flush=True)
    run_output.publish(STAGE, OUT)   # every file written and closed: the run, whole, as <out dir>
except BaseException:
    run_output.release_claimed()   # this run's own stage, if it made one (claim)
    raise
