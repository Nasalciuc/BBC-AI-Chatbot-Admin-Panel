#!/usr/bin/env python3
"""The KB search evaluation (26 Dec 2026): what clients ask, what the knowledge base holds, and what the search puts
between them, at production's setting and at every other threshold.

It reads two files kept beside it (dataset.py says what is in them): the KB as production had it, and questions with
the entries that answer each. It never writes to a database and, with the default engine, never calls one.

Usage (from bbc-chatbot-api/):
  python evals/kb/run.py                       # the production model on this machine (pip install -r
                                               # evals/kb/requirements.txt; the first run downloads the model)
  python evals/kb/run.py --engine none         # what is asked against what the KB holds: no model needed
  QDRANT_URL=... QDRANT_API_KEY=... python evals/kb/run.py --engine qdrant --label live     # production's index
  python evals/kb/run.py --compare out/kb_eval_live.json      # how far the two engines' scores are from each other

Prints the page (Markdown), writes out/kb_eval_<label>.json (gitignored). Exit code: 0; 1 when --baseline is given
and this run is worse than it, and for nothing else; 2 when it could not run (a file breaks a rule, the engine is
not available or fails halfway, an option cannot be honoured, an error nobody foresaw).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import traceback
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
API = HERE.parent.parent
sys.path.insert(0, str(API))

# The search's own constants are imported from the API (app.db.qdrant), whose settings want these three names set.
# Nothing here uses them: no database and no model provider is called.
for _name, _value in (("SUPABASE_URL", "https://eval.invalid"), ("SUPABASE_KEY", "eval-not-a-key"),
                      ("ANTHROPIC_API_KEY", "")):
    os.environ.setdefault(_name, _value)

from evals.kb import dataset, engine, metrics, report  # noqa: E402

OUT = API / "out"
THRESHOLDS = [round(0.30 + 0.05 * i, 2) for i in range(11)]          # 0.30 … 0.80


def _thresholds(text: str, production: float) -> list[float]:
    asked = [float(part) for part in text.split(",") if part.strip()]
    # "nan" is a float, compares false with everything and is no JSON: said here, not found in the report.
    if not all(math.isfinite(value) and 0 <= value <= 1 for value in asked):
        raise ValueError("thresholds are cosine similarities between 0 and 1")
    return sorted({round(value, 4) for value in asked} | {round(production, 4)})


# What a file of the evaluation's own can raise when it is missing, not JSON, of another shape, or lacks a field.
_INPUT_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError)


def _json_file(path: str) -> dict:
    """A JSON file that must hold an object (a baseline, another run's report)."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: not a JSON object")
    return doc


def _score_table(rankings: dict[str, list[tuple[str, float]]]) -> dict[str, dict[str, float]]:
    return {qid: {entry_id: round(score, 5) for entry_id, score in ranking} for qid, ranking in rankings.items()}


def _engines_apart(mine: dict, other: dict) -> dict:
    """How far two runs' similarities are from each other, over the (question, entry) pairs both scored."""
    gaps = [abs(score - other[qid][entry_id])
            for qid, row in mine.items() if qid in other
            for entry_id, score in row.items() if entry_id in other[qid] and score >= 0 and other[qid][entry_id] >= 0]
    if not gaps:
        return {"pairs": 0}
    return {"pairs": len(gaps), "largest": round(max(gaps), 4), "mean": round(sum(gaps) / len(gaps), 4),
            "over_0.02": sum(1 for g in gaps if g > 0.02)}


def build(snapshot: dataset.Snapshot, questions: list[dataset.Question], thresholds: list[float],
          embedder=None, live=None, label: str = "local") -> dict:
    """The whole report as a dict. `embedder` runs the model here, `live` asks production's index; with neither,
    only the part that needs no search."""
    result: dict = {"label": label, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "engine": None, "content": metrics.content_report(snapshot, questions)}
    entries = list(snapshot.entries)
    texts = [q.text for q in questions]
    if live is not None:
        rankings = dict(zip((q.id for q in questions), live.rankings(entries, texts)))
        result["engine"] = live.name
        indexed = live.indexed()
        ids = {e.id for e in entries}
        # The index keeps each entry's words beside its vector (app.db.qdrant._upsert_sync): where they differ from
        # the snapshot's, the entry was edited after the snapshot, or the index was never told.
        differ = [e.title for e in entries if e.id in indexed and any(
            indexed[e.id].get(key) != value
            for key, value in (("title", e.title), ("content", e.content), ("tunnel", e.tunnel)))]
        result["index"] = {"points": len(indexed), "entries": len(entries),
                           "not_indexed": sorted(e.title for e in entries if e.id not in indexed),
                           "not_in_snapshot": len([i for i in indexed if i not in ids]),
                           "differ": sorted(differ)}
    elif embedder is not None:
        vectors = engine.entry_vectors(entries, embedder)
        rankings = dict(zip((q.id for q in questions), engine.local_rankings(entries, texts, embedder, vectors)))
        result["engine"] = embedder.name
        result["duplicates"] = engine.near_duplicates(entries, vectors)
    else:
        return result
    production = metrics.production_setting()
    result["may_flip"] = {}
    for name, setting in (("production", production),
                          ("no_filter", metrics.Setting(False, production.threshold, production.limit))):
        evaluated = metrics.evaluate(questions, rankings, snapshot, setting)
        result["may_flip"][name] = metrics.may_flip(questions, rankings, snapshot, setting)
        if name == "production":
            result["noisy"] = metrics.noisy_entries(evaluated["outcomes"])
            result["agreement"] = metrics.agreement(questions, evaluated["outcomes"], rankings, snapshot,
                                                    production.limit)
        evaluated["outcomes"] = [asdict(o) for o in evaluated["outcomes"]]
        result[name] = evaluated
    result["sweep"] = metrics.sweep(questions, rankings, snapshot, thresholds, production.limit)
    result["scores"] = _score_table(rankings)
    return result


def main(argv=None) -> int:
    """0, 1 or 2 (the module's docstring). 1 says one thing only: this run is worse than the baseline. An error
    nobody foresaw (the model failing halfway through the questions, a bug in here) is a 2, with its traceback:
    left to Python it would end the process with 1, and the workflow would read a crash as a search that got
    worse (CodeRabbit #343)."""
    try:
        return _run(argv)
    except Exception as e:  # noqa: silent — a CLI: the traceback and the reason are printed, the exit code is 2
        traceback.print_exc()
        print(f"The evaluation stopped on an error it did not foresee ({type(e).__name__}: {str(e)[:300]}): "
              "nothing reported.")
        return 2


def _run(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--engine", choices=("local", "qdrant", "none"), default="local")
    ap.add_argument("--label", default="local")
    ap.add_argument("--thresholds", default=",".join(f"{t:.2f}" for t in THRESHOLDS))
    ap.add_argument("--cache", default=os.environ.get("FASTEMBED_CACHE_PATH"), help="where the model file is kept")
    ap.add_argument("--offline", action="store_true", help="never download the model: use the cache or stop")
    ap.add_argument("--summary", default=None, help="append the page to this file (CI: $GITHUB_STEP_SUMMARY)")
    ap.add_argument("--baseline", default=None, help="a baseline file: exit 1 when this run is worse than it")
    ap.add_argument("--write-baseline", default=None, help="write this run's numbers as the new baseline")
    ap.add_argument("--compare", default=None, help="another run's JSON: how far apart the two sets of scores are")
    ap.add_argument("--dump-index", default=None,
                    help="with --engine qdrant: write every point the index holds (id and words) to this file")
    args = ap.parse_args(argv)

    # An option that asks for what this run cannot give is refused before anything runs, not skipped in silence:
    # a comparison that compares nothing and ends with 0 is the mistyped baseline again (CodeRabbit #343).
    unsearched = [name for name, value in (("--baseline", args.baseline), ("--write-baseline", args.write_baseline),
                                           ("--compare", args.compare)) if value]
    if args.engine == "none" and unsearched:
        print(f"{', '.join(unsearched)}: without a search (--engine none) there are no numbers to compare or "
              "write. Nothing run.")
        return 2
    if args.dump_index and args.engine != "qdrant":
        print("--dump-index writes what production's index holds: it needs --engine qdrant. Nothing run.")
        return 2

    baseline = other = None
    writes_it = False
    # Everything known to be in production's index: the database's entries and the FAQ a script seeded beside them.
    try:
        snapshot, questions = dataset.load_corpus(), dataset.load_questions()
        # The two files a run is set against, read before anything is computed: one that is not JSON must not
        # end a finished run with a traceback, whose exit code CI reads as "worse than the baseline".
        # A baseline that is named and not there is an error: a mistyped path would otherwise switch the gate off
        # with exit 0. The one run that may name a file that does not exist yet is the one that writes it.
        writes_it = bool(args.baseline and args.write_baseline
                         and Path(args.write_baseline).resolve() == Path(args.baseline).resolve())
        if args.baseline and not (writes_it and not Path(args.baseline).exists()):
            baseline = _json_file(args.baseline)
        if baseline is not None and report.baseline_problems(baseline):
            raise ValueError(f"{args.baseline} is not a baseline: " + "; ".join(report.baseline_problems(baseline)[:3]))
        other = _json_file(args.compare) if args.compare else None
    except _INPUT_ERRORS as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
        # A file missing, not JSON, of another shape or without a field it must have: the evaluation's own input
        # is wrong. Exit 2, as for a rule broken; 1 is kept for a run worse than the baseline.
        print(f"The evaluation's own files could not be read ({type(e).__name__}: {e}): nothing run.")
        return 2
    wrong = dataset.problems(snapshot, questions)
    if wrong:
        print("The evaluation's own files break a rule (evals/kb/dataset.py): nothing run.")
        for line in wrong:
            print(f"  - {line}")
        return 2
    try:
        thresholds = _thresholds(args.thresholds, metrics.production_setting().threshold)
    except ValueError as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
        print(f"--thresholds: {e}")
        return 2

    embedder = live = None
    try:
        if args.engine == "local":
            embedder = engine.FastEmbedder(cache_dir=args.cache, local_files_only=args.offline)
        elif args.engine == "qdrant":
            live = engine.QdrantEngine()
        result = build(snapshot, questions, thresholds, embedder=embedder, live=live, label=args.label)
        if live is not None and args.dump_index:
            # What the index really holds, the points no file here knows included (the site's pages a script
            # crawled). Company text only: knowledge-base entries, FAQ answers and our own web pages.
            points = [{"id": point_id, **{k: payload.get(k) for k in
                                         ("title", "content", "tunnel", "source", "source_url", "crawled_at")}}
                      for point_id, payload in sorted(live.indexed().items())]
            dump = Path(args.dump_index)
            try:
                dump.parent.mkdir(parents=True, exist_ok=True)       # out/ is not there on a fresh checkout
                dump.write_text(json.dumps(points, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            except OSError as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
                # The index was read; it is the file that could not be written. Said as that, not as an index
                # that could not be reached.
                print(f"The index was read, but {dump} could not be written ({type(e).__name__}: {e}).")
                return 2
            print(f"Index: {len(points)} points written to {dump}")
    except engine.EngineUnavailable as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
        print(f"The engine could not run: {e}")
        return 2
    except Exception as e:  # the live index refused or could not be reached: said, never a half report
        if args.engine != "qdrant":
            raise           # the local model failing halfway, or a bug: main() says it, with the traceback, as a 2
        print(f"The live index could not be read ({type(e).__name__}): nothing reported.")
        return 2

    code = 0
    searched = result.get("production") is not None
    current = None
    lower = False
    try:
        if other is not None and searched:
            result["engines_apart"] = {"other": other.get("engine"),
                                       **_engines_apart(result["scores"], other.get("scores") or {})}
        if searched:
            # The few numbers a later run is held to, kept in the report and printed below: a baseline file is
            # these lines, whoever writes it.
            current = result["numbers"] = report.baseline_of(result)
            if baseline is not None:
                lines, worse = report.compare(baseline, current, slack=result["may_flip"])
                result["baseline"] = {"file": args.baseline, "lines": lines, "worse": worse}
                code = 1 if worse else 0
                # With no tolerance at all: is any number of this run under the baseline's (see the write below).
                lower = bool(report.compare(baseline, current)[1])
    except _INPUT_ERRORS as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
        # An object, but not a baseline's or a report's inside: still this run's input being wrong, exit 2.
        print(f"--baseline or --compare holds something else than a run's numbers ({type(e).__name__}: {e}): "
              "nothing reported.")
        return 2
    if searched and baseline is None and args.baseline:
        result["baseline"] = {"file": args.baseline, "worse": [],
                              "lines": [f"{args.baseline} does not exist yet: nothing to compare with"]}

    page = report.render(result, questions)
    if result.get("engines_apart"):
        apart = result["engines_apart"]
        page += (f"\n### The two engines\n\nAgainst {apart['other']}: " + (
            f"{apart['pairs']} similarities compared, the largest gap {apart['largest']}, the mean {apart['mean']}, "
            f"{apart['over_0.02']} more than 0.02 apart.\n" if apart["pairs"] else "nothing in common to compare.\n"))
    print(page)
    try:
        OUT.mkdir(exist_ok=True)
        path = OUT / f"kb_eval_{re.sub(r'[^A-Za-z0-9._-]', '_', args.label)}.json"
        path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Report: {path}")
        if args.summary:
            with open(args.summary, "a", encoding="utf-8") as f:
                f.write(page)
    except OSError as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
        # The page is printed above; it is the files that could not be kept. Not the 1 of a worse run.
        print(f"The report or the summary could not be written ({type(e).__name__}: {e}).")
        return 2
    # The baseline last, once the run's own record is kept: a run that ends with 2 has replaced nothing.
    if searched and args.write_baseline and writes_it and lower:
        # A number under the very file it would replace: the file stays, or the next run would be held to the
        # lower numbers and pass. That holds for a difference the tolerance excuses too: written back each time,
        # it would let the reference slide down one excused step after another. Accepting lower numbers is a
        # decision, taken by writing the baseline without comparing.
        why = ("this run is worse than it" if code else
               "a number of this run is under its own, within what another machine may differ by, and a "
               "reference is not moved by its own tolerance")
        print(f"{args.write_baseline} is left as it was: {why}. To accept these numbers as the new baseline, "
              "run with --write-baseline alone.")
    elif searched and args.write_baseline:
        try:
            Path(args.write_baseline).write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        except OSError as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
            print(f"The baseline could not be written to {args.write_baseline} ({type(e).__name__}: {e}).")
            return 2
    if searched:
        print("This run's numbers (what --write-baseline writes): " + json.dumps(result["numbers"], sort_keys=True))
    if code:
        print("WORSE THAN THE BASELINE:")
        for line in result["baseline"]["worse"]:
            print(f"  - {line}")
    return code


if __name__ == "__main__":
    sys.exit(main())
