"""Train the gen-3 contact model through gen3_features.features_at, the path live scoring uses.

Usage: python -I train.py <full_visits.csv.gz> <out_dir> <vocab.json>

Takes the server-time or the browser-clock export (same columns). Models for live use must come from the
browser-clock export (sql/full_visits_browser_clock.sql), whose times and entry fields the browser rebuilds exactly.
The vocabulary comes from that export too, counted on the visits that start before the first early-stopping day, so
that no visit that starts on the early-stopping or test days shapes the lists the models are fitted with. --until goes
by the visit's start, as the splits do: a visit that starts before the cutoff counts whole, its codes after the cutoff
too (gen3/onnx/README.md) (CodeRabbit #321):
    python -I build_vocab.py <export> vocab_train.json --until 2026-12-02
A vocabulary without a valid until_utc (missing, null or not a time), or counted later, is refused, as is one whose
dyn_codes, landing_top or campaign_top is missing or no list of strings. The results.csv of 9 Dec used
frozen_vocab.json, which counted every day of the export, the test days included.
<out_dir> must be new, not made yet, so that results.csv, models/features.json and the models are always of one run
(an empty folder is refused too, whose group and access list the run published in its place would not keep), and
its name must not end in ".partial", the stages' names, nor that of a folder it is in. The run writes into
<out_dir>.partial and becomes <out_dir> in one rename once every file of it is written: a run that fails or is stopped
(Ctrl-C) removes its folder and publishes nothing, so the same <out_dir> can be given again once that folder is gone.
A removal that fails is reported on stderr with the folder's path, and the next run given that <out_dir> stops at the
folder left: confirm that no run is writing into it (the run that reported it has stopped) before removing it
(CodeRabbit #321). One failure comes after the rename: the run is at <out_dir>, but which folder is there could not be
read back, twice (run_output.Unconfirmed, its message naming <out_dir>). The run then stops with that error, its
folder left at <out_dir>, its owner's alone, and the same <out_dir> is refused as taken: look at what is there
(results.csv and models/features.json) before using it, or give a new <out_dir> (CodeRabbit #321, round 49). Of two
runs given the same one at once, the first to make <out_dir>.partial writes, and the other stops, as does one that
makes it after the first published (run_output.py).

The export must carry the bot_rule column bot_rules.py adds, which is not in this repository (gen3/README.md, Going
live): an export without it, or with no visit flagged, is refused before anything is written.

Population at second t: visits not flagged as bots, started from 25 Nov 01:00 UTC (all four contact labels
recorded), still sending events after t, no contact by t. Split by time: train 25 Nov 01:00 - 1 Dec,
early stopping on 2-3 Dec, test 4-7 Dec, and 8 Dec alone. Before anything is written, every split of every moment
must hold visits with and without a contact (to fit, to stop on, for the AUC and its intervals); otherwise the run
stops and writes nothing.

Variants drop the features that are hard to compute identically live, to price each one:
    full          every feature of the first baseline
    no_channel    without PostHog's session channel_type
    no_country    without is_us (GeoIP)
    no_history    without the visitor's earlier visits
    no_cfco       without the autocapture change counts (their meaning changed on 26 Nov and 8 Dec)
    live_safe     all four removed
Writes results.csv, and for full and live_safe one LightGBM model per moment plus features.json (with the vocabulary
and the name of its file).
The categories of each categorical feature are those of the training split (with_levels): a value seen only on the
early-stopping or test days is missing, as a value a model never saw is when it is scored (gen3_onnx.encode).
"""
import csv
import gzip
import json
import math
import os
import sys
import zlib

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_output  # noqa: E402
from gen3_features import (CONTACT_FLAGS, TRAIN_COLUMNS, VisitorHistory, VisitStatic, export_problem,  # noqa: E402
                           export_width, features_at, in_training_frame, odd_countries, odd_labels, parse_sequence,
                           visitor_histories, vocab_problems)

SRC, VOC = sys.argv[1], sys.argv[3]
# <out_dir> resolved once, links and ".." followed as the system follows them: the checks, the stage and the rename all
# take this one path (run_output.destination) (CodeRabbit #321)
try:
    OUT = run_output.destination(sys.argv[2])
except run_output.NoParent as e:   # a file named in the path, before training (CodeRabbit #321)
    sys.exit(f"{e}: give an <out_dir> whose folder can be made")
MOMENTS = [0, 15, 30, 60, 120]
WINDOW_START = pd.Timestamp("2026-11-25 01:00", tz="UTC").timestamp()
SPLITS = {"train": ("2026-11-25 01:00", "2026-12-02"), "valid": ("2026-12-02", "2026-12-04"),
          "test": ("2026-12-04", "2026-12-08"), "dec8": ("2026-12-08", "2026-12-09")}
# the end of the last split, exclusive: a visit that starts then or later is in none, so it is no frame's row (win)
WINDOW_END = max(pd.Timestamp(z, tz="UTC").timestamp() for _, z in SPLITS.values())
# One run per directory: a rerun into a used one could stop after replacing a model while results.csv and
# features.json still describe the earlier run (CodeRabbit #321), and a run put in place of an empty one did not keep
# its group or access list (CodeRabbit #321). Checked before anything is computed.
if run_output.taken(OUT):
    sys.exit(f"{OUT} is there already: give each run a new directory, one not made yet (an empty one is "
             f"refused too: the run would not keep its group and access list)")
if run_output.reserved(OUT):
    sys.exit(f"{OUT}: a name that ends in {run_output.SUFFIX} is a run's stage, not its output, nor is a folder in one: "
             f"give the run another")
VOCAB = json.load(open(VOC, encoding="utf-8"))
# the lists must not know the early-stopping or test days: until_utc must be a time no later than the first
# early-stopping day; a missing, null or unreadable one is refused like a later one (CodeRabbit #321)
_until = VOCAB.get("until_utc") if isinstance(VOCAB, dict) else None
_cutoff = pd.to_datetime(_until, utc=True, errors="coerce") if isinstance(_until, str) else pd.NaT
if pd.isna(_cutoff) or _cutoff > pd.Timestamp(SPLITS["valid"][0], tz="UTC"):
    sys.exit(f"{VOC} was counted up to {_until if _until is not None else 'the end of its export'}: build it with "
             f"build_vocab.py --until {SPLITS['valid'][0]} or earlier")
# ... and its lists must be there, as lists of strings, before the run takes <out_dir>: a run stopped by them on its
# first frame would leave the folder taken, and the run with a mended file would be refused (CodeRabbit #321)
if vocab_problems(VOCAB):
    sys.exit(f"{VOC} is no vocabulary the features can read ({'; '.join(vocab_problems(VOCAB))}): build it with "
             f"build_vocab.py")
CATEGORICAL = ["src", "device", "os", "browser", "site", "landing", "landing_top", "campaign_top", "channel_type"]
DROP = {
    "full": [],
    "no_channel": ["channel_type"],
    "no_country": ["is_us"],
    "no_history": ["visit_no", "prior_contact", "prev_gap_h"],
    "no_cfco": ["n_Cf", "n_Co"],
    "live_safe": ["channel_type", "is_us", "visit_no", "prior_contact", "prev_gap_h", "n_Cf", "n_Co"],
}
SAVE = {"full", "live_safe"}
rng = np.random.default_rng(7)

# ---------------------------------------------------------------- load and build visitor history (offline)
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
rows = [r for r in rows if r["bot_rule"] == ""]
rows.sort(key=lambda r: int(r["start_unix"]))
# each visit's history from the visits before it, those of its own second none before another (gen3_features)
# (CodeRabbit #321)
hist = {k: VisitorHistory(**h) for k, h in visitor_histories(rows).items()}

# the visits of the splits, from the first one's start up to the last one's end: a later visit belongs to no split, and
# was counted with the frames although no model fits or scores it (CodeRabbit #321); every row before, for the
# visitor history above
win = [r for r in rows if WINDOW_START <= int(r["start_unix"]) < WINDOW_END]
# the IP country as the export writes it, two capital letters or blank (country_written): is_us reads it as it is, so
# any other spelling stops the run, as the scorer refuses it (CodeRabbit #321)
odd = odd_countries(win)
if odd:
    sys.exit(f"{SRC}: country {odd[:5]} is not two capital letters or blank, as the export writes it")
# each contact flag 0 or 1, as the export writes it, checked before <out_dir> is taken (odd_labels) (CodeRabbit #321)
odd = odd_labels(win)
if odd:
    sys.exit(f"{SRC}: contact flags {odd[:5]} are not 0 or 1, as the export writes them; nothing was written")


def static_of(r):
    return VisitStatic(start_unix=int(r["start_unix"]), utm_source=r["utm_source"], utm_campaign=r["utm_campaign"],
                       landing_path=r["landing_path"], site=r["site"], device=r["device"], os=r["os"],
                       browser=r["browser"], viewport_width=export_width(r["viewport_width"]),   # \N, NULL: none
                       country=r["country"], channel_type=r["channel_type"], has_gclid=int(r["has_gclid"]),
                       has_msclkid=int(r["has_msclkid"]))


statics = {r["visit_key"]: static_of(r) for r in win}
tokens = {r["visit_key"]: parse_sequence(r["sequence_from_start"]) for r in win}
y_any = {r["visit_key"]: max(int(r[c]) for c in CONTACT_FLAGS) for r in win}   # each 0 or 1 (odd_labels, above)
t_exit = {r["visit_key"]: float(r["t_exit_s"]) for r in win}
t_contact = {r["visit_key"]: r["t_first_contact_s"] for r in win}   # all events: the sequence keeps only 200 codes


# each split's bounds, read once: from its first second, up to the next split's (a visit that starts at midnight is in
# the split that starts then), and each visit's split, found once for every moment (CodeRabbit #321)
BOUNDS = [(k, pd.Timestamp(a, tz="UTC").timestamp(), pd.Timestamp(z, tz="UTC").timestamp())
          for k, (a, z) in SPLITS.items()]


def split_of(start_unix):
    for k, a, z in BOUNDS:
        if a <= start_unix < z:
            return k
    return None


part_of = {k: split_of(s.start_unix) for k, s in statics.items()}


def keys_at(t):
    """The visits of the population at second t, in start order."""
    return [r["visit_key"] for r in win if in_training_frame(tokens[r["visit_key"]], t, t_exit[r["visit_key"]],
                                                              t_contact[r["visit_key"]])]


def with_levels(X, rows):
    """X with each categorical column made categorical over the values of `rows` (the training split); any other value
    is missing."""
    X = X.copy()
    for c in CATEGORICAL:
        if c in X.columns:
            levels = sorted(X.loc[rows, c].dropna().unique())
            X[c] = pd.Categorical(X[c].where(X[c].isin(levels)), categories=levels)
    return X


def frame_at(t):
    recs, ys, parts = [], [], []
    for k in keys_at(t):
        recs.append(features_at(tokens[k], t, statics[k], hist[k], VOCAB))
        ys.append(y_any[k])
        parts.append(part_of[k])
    X = pd.DataFrame(recs)
    parts = np.array(parts)
    return with_levels(X, parts == "train"), np.array(ys), parts


def boot_diff(y, a, b, n=500):
    d, idx = [], np.arange(len(y))
    for _ in range(n):
        s = rng.choice(idx, len(idx))
        if y[s].min() != y[s].max():
            d.append(roc_auc_score(y[s], b[s]) - roc_auc_score(y[s], a[s]))
    return np.percentile(d, [2.5, 97.5])


# A split without both labels cannot be fitted, stopped on or scored (roc_auc_score, the bootstrap): checked on every
# moment before anything is written (CodeRabbit #321).
short = []
for t in MOMENTS:
    counts = {name: [0, 0] for name in SPLITS}   # visits, and those with a contact, in one pass over the moment's
    for k in keys_at(t):
        if part_of[k] in counts:
            counts[part_of[k]][0] += 1
            counts[part_of[k]][1] += y_any[k]
    short += [f"t={t}s {name}: {n} visits, {c} with a contact" for name, (n, c) in counts.items() if c in (0, n)]
if short:
    sys.exit("each split needs visits with and without a contact; nothing was written: " + "; ".join(short))
# Claimed in one step, after the checks (CodeRabbit #321): two runs given the same new directory both pass the
# check above, and only the one that makes <out_dir>.partial goes on, the other stopping before it writes anything.
# The run writes there, and becomes <out_dir> in one rename once every file of it is written and closed; a run that
# fails on the way (no space left for features.json, say), or is stopped, removes it, so the same <out_dir> can be
# given again (run_output.py) (CodeRabbit #321). The claim is inside the scope that removes the stage: claim() records
# the stage as this run's before a Ctrl-C can stop the run, and a stage another run made is never this run's to remove
# (CodeRabbit #321). <out_dir> is looked at again once the stage is this run's: a run that published there after the
# check above stops this one before it trains (CodeRabbit #321).
try:
    try:
        STAGE = run_output.claim(OUT)
    except run_output.NoParent as e:   # no stage is there: a file in the path, or a folder that cannot be made
        sys.exit(f"{e}: give an <out_dir> whose folder can be made")
    except FileExistsError:
        sys.exit(f"{run_output.stage_of(OUT)} is there: another run is writing for {OUT}, or one stopped without "
                 f"removing it: give each run its own <out_dir>, or remove it")
    except run_output.OutTaken:
        sys.exit(f"{OUT} is there already: give each run a new directory, one not made yet (an empty one is "
                 f"refused too: the run would not keep its group and access list)")
    except run_output.NotNew as e:   # no rename here that refuses a folder there: no stage made (CodeRabbit #321)
        sys.exit(f"{e}: train where there is one (Linux, macOS, Windows); nothing was written")
    except run_output.NotPrivate as e:   # no private stage here (a Windows Python, macOS access lists): none kept
        sys.exit(f"{e}; nothing was written")   # what to do instead is in the message (CodeRabbit #321)
    except run_output.Unverified as e:   # made, but not known as this run's: left there, said by the cleanup below
        sys.exit(str(e))   # what to do is in the message (CodeRabbit #321, round 44)
    run_output.makedir(os.path.join(STAGE, "models"))   # its owner's to write in, whatever the umask
    results, saved = [], {}
    for t in MOMENTS:
        X_all, y, part = frame_at(t)
        preds = {}
        for name, drop in DROP.items():
            cols = [c for c in X_all.columns if c not in drop]
            X = X_all[cols]
            tr, va = part == "train", part == "valid"
            clf = lgb.LGBMClassifier(n_estimators=2000, learning_rate=0.03, num_leaves=31, min_child_samples=40,
                                     subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0,
                                     random_state=0, n_jobs=2, verbose=-1)
            # Early stopping watches both metrics LightGBM computes on the validation days, eval_metric's AUC and the
            # objective's binary log loss, and stops at the first of the two that has not improved for 100 rounds,
            # keeping that metric's best iteration (first_metric_only off), as train_final.py does (CodeRabbit #321).
            clf.fit(X[tr], y[tr], eval_set=[(X[va], y[va])], eval_metric="auc",
                    callbacks=[lgb.early_stopping(100, verbose=False)])
            preds[name] = {k: clf.predict_proba(X[part == k])[:, 1] for k in ("test", "dec8")}
            for k in ("test", "dec8"):
                yy, p = y[part == k], preds[name][k]
                top = np.argsort(-p)[:max(1, int(0.1 * len(p)))]
                lo = hi = math.nan
                if name != "full" and k == "test":
                    lo, hi = boot_diff(yy, preds["full"][k], p)
                results.append({"t": t, "variant": name, "split": k, "visits": int(len(yy)), "base_rate": round(100 * yy.mean(), 1),
                                "auc": round(roc_auc_score(yy, p), 4), "ap": round(average_precision_score(yy, p), 4),
                                "top10_rate": round(100 * yy[top].mean(), 1), "trees": clf.best_iteration_,
                                "diff_vs_full_lo": round(lo, 4), "diff_vs_full_hi": round(hi, 4)})
            if name in SAVE:
                path = os.path.join(STAGE, "models", f"{name}_t{t}.txt")
                run_output.makefile(path)   # its owner's to append the category lists to, whatever the umask
                clf.booster_.save_model(path, num_iteration=clf.best_iteration_)
                # in the order of the fitted columns, the order of the model's category lists
                saved[f"{name}_t{t}"] = {"file": os.path.basename(path), "features": cols, "categorical": [c for c in cols if c in CATEGORICAL],
                                         "trees": clf.best_iteration_}
        print(f"t={t}s: {len(y)} visits", flush=True)

    res = pd.DataFrame(results)
    # each report made its owner's to read and write first, whatever the umask: under 0400 the run was published with
    # them unreadable to their owner (run_output.makefile) (CodeRabbit #321, round 45)
    report = os.path.join(STAGE, "results.csv")
    run_output.makefile(report)
    res.to_csv(report, index=False)
    features = os.path.join(STAGE, "models", "features.json")
    run_output.makefile(features)
    with open(features, "w", encoding="utf-8") as fh:
        json.dump({"vocab_file": os.path.basename(VOC), "vocab": VOCAB, "models": saved}, fh, indent=1)
    # The summary comes before the publication: a Ctrl-C, or a stdout that is gone, while it is printed stops a run
    # not published yet, which can be run again; printed after it, either ended a published run as a failed one, and
    # the rerun found <out_dir> taken (CodeRabbit #321)
    pd.set_option("display.width", 200)
    piv = res[res.split == "test"].pivot(index="t", columns="variant", values="auc")[list(DROP)]
    print("\nTest AUC, 4-7 Dec:\n", piv.to_string())
    print("\n8 Dec AUC:\n", res[res.split == "dec8"].pivot(index="t", columns="variant", values="auc")[list(DROP)]
          .to_string())
    ci = res[(res.split == "test") & (res.variant != "full")][["t", "variant", "diff_vs_full_lo", "diff_vs_full_hi"]]
    print("\nAUC change vs full on 4-7 Dec, 95% paired bootstrap:\n", ci.to_string(index=False), flush=True)
    run_output.publish(STAGE, OUT)   # every file written and closed: the run, whole, as <out_dir>
except BaseException:
    run_output.release_claimed()   # this run's own stage, if it made one (claim)
    raise
