"""The answers suite: real questions, each played as the first message of a chat (26 Dec 2026).

evals/kb measures the search alone: which entry comes back for a question. This suite measures what the client
reads. The same real questions (evals/kb/questions.jsonl) go through the whole pipeline, one question a chat: the
intent, the extraction, the KB search, the model, and the guards on what goes out.

Three things are read from each turn:
- the reply, against the rules of checks.py. What the code guarantees (no amount of money and no long dash reach a
  client) is a gate. What the model keeps most of the time (one question, no markdown, a few sentences) is
  measured: counted over all the replies, never the reason a run fails;
- with --judge, a second model's reading of the rules a pattern cannot check (judge.py), measured too;
- the turn's trace (pipeline_runs.steps): where its time went, how many model calls it made, what the search saw.

Without a model (--model none, what every pull request runs) the replies are Skye's fallback templates. Nothing is
learned about the model then. What is checked is that these questions go through the pipeline, the search and the
guards without an error, and that every turn keeps its trace.

This module has no I/O beyond reading its file: the questions, the scenarios made from them, and the report's
numbers and page. run.py plays them.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Iterable, Optional, Sequence

HERE = Path(__file__).resolve().parent
FILE = HERE / "answers.json"

# What a gate may be here: a check whose failure means the code is broken, whatever the model wrote.
GATES = ("reply_present", "no_price", "no_long_dash", "trace_kept", "kb_available")
_TITLE_KEPT = 80            # a candidate's title as the trace keeps it (app.pipeline.turn_trace._TITLE_MAX)
_REPLIES_SHOWN = 30


def load(path: Path = FILE) -> dict:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"{Path(path).name}: not a JSON object")
    return doc


def problems(doc: dict, questions: Sequence) -> list[str]:
    """What is wrong with the file, in words; empty when it is sound. `questions`: evals.kb.dataset.load_questions()."""
    out = []
    by_id = {q.id: q for q in questions}
    groups = doc.get("groups") or {}
    seen = set()
    for name in list(doc.get("expect") or {}) + list(doc.get("with_kb") or {}):
        if name not in GATES:
            out.append(f"'{name}' is not a gate (a gate is what the code guarantees: {', '.join(GATES)})")
    measured = set(doc.get("with_model") or {})
    for group, spec in groups.items():
        measured |= set((spec or {}).get("with_model") or {})
        for key in spec or {}:
            if key not in ("about", "with_model"):
                out.append(f"group '{group}': unknown key '{key}'")
    for name in sorted(measured & set(GATES)):
        out.append(f"'{name}' is a gate: it cannot also be measured")
    for item in doc.get("questions") or []:
        qid, group = item.get("id"), item.get("group")
        if qid in seen:
            out.append(f"{qid}: listed twice")
        seen.add(qid)
        if qid not in by_id:
            out.append(f"{qid}: not a question of evals/kb/questions.jsonl")
        if group not in groups:
            out.append(f"{qid}: group '{group}' is not defined")
    if not doc.get("questions"):
        out.append("no questions")
    return out


def scenarios(doc: dict, questions: Sequence, *, model: str, kb: str, only: Optional[str] = None) -> list[dict]:
    """Each question as a chat of one message, with what its reply must keep. `model`: none or real. `kb`: none or
    local. The measured rules are asked only of the model's own replies: a fallback template says nothing of them."""
    by_id = {q.id: q for q in questions}
    groups = doc.get("groups") or {}
    out = []
    for item in doc.get("questions") or []:
        question = by_id[item["id"]]
        if only and only not in question.id:
            continue
        expect = dict(doc.get("expect") or {})
        if kb != "none":
            expect.update(doc.get("with_kb") or {})
        if model == "real":
            measured = {**(doc.get("with_model") or {}), **((groups[item["group"]] or {}).get("with_model") or {})}
            expect.update(measured)
            expect["measured"] = sorted(measured)
        out.append({
            "id": f"answer-{question.id}", "question": question.id, "group": item["group"],
            "topic": question.topic, "kb_expected": list(question.expect),
            "source": f"{question.source} question {question.id} (evals/kb/questions.jsonl)",
            "init": {"metadata": {"site": doc.get("site", "bbc")}},
            # measure_model: with the model on, the runner also counts whether the model wrote the reply.
            "steps": [{"say": question.text, "expect": expect, "measure_model": True}],
        })
    return out


# ── What a played run says ───────────────────────────────────────────────────

def _steps(results: Iterable[dict]) -> list[tuple[dict, dict]]:
    """(result, step) for every step that was played."""
    return [(res, step) for res in results for step in res.get("steps") or []]


def rates(results: Sequence[dict]) -> dict[str, dict]:
    """check -> how many replies kept it, of how many it was asked of, and whether it is a gate. In the order the
    checks first appear."""
    out: dict[str, dict] = {}
    for _res, step in _steps(results):
        for check in step.get("checks") or []:
            row = out.setdefault(check["check"], {"kept": 0, "of": 0, "gate": not check.get("advisory")})
            row["of"] += 1
            row["kept"] += 1 if check["passed"] else 0
    return out


def judged(results: Sequence[dict]) -> dict:
    """How the second model's reading went: replies read, unreadable answers, and for each rule how many replies it
    did not apply to (a pass and a fail are in rates())."""
    out = {"read": 0, "unreadable": 0, "not_applicable": {}, "not_judged": {}, "cost": 0.0}
    for _res, step in _steps(results):
        said = step.get("judge")
        if not said:
            continue
        out["cost"] = round(out["cost"] + float(said.get("cost") or 0.0), 6)
        if said.get("unreadable"):
            out["unreadable"] += 1
            continue
        out["read"] += 1
        for key in ("not_applicable", "not_judged"):
            for rule in said.get(key) or []:
                out[key][rule] = out[key].get(rule, 0) + 1
    return out


def delivered(run: Optional[dict]) -> list[dict]:
    """The candidates of the turn's search that reached the model: at or above the threshold, as the trace keeps
    them ({"id", "score", "title"?, "source"?})."""
    steps = (run or {}).get("steps")
    kb = (steps.get("kb") or {}) if isinstance(steps, dict) else {}
    threshold = kb.get("threshold")
    if kb.get("state") != "ok" or not isinstance(threshold, (int, float)):
        return []
    return [c for c in kb.get("top") or [] if isinstance(c.get("score"), (int, float)) and c["score"] >= threshold]


def kb_counts(results: Sequence[dict]) -> dict:
    """What the search did across the turns: its states, how many turns got an entry, and of the questions that
    have an entry which answers them (the labels of evals/kb), how many got one of those."""
    out = {"turns": 0, "states": {}, "delivered": 0, "answerable": 0, "answer_delivered": 0}
    for res, step in _steps(results):
        out["turns"] += 1
        steps = (step.get("run") or {}).get("steps")
        state = ((steps.get("kb") or {}).get("state") if isinstance(steps, dict) else None) or "no trace"
        out["states"][state] = out["states"].get(state, 0) + 1
        got = {str(c.get("title") or "") for c in delivered(step.get("run"))}
        out["delivered"] += 1 if got else 0
        wanted = {title[:_TITLE_KEPT] for title in res.get("kb_expected") or []}
        if wanted:
            out["answerable"] += 1
            out["answer_delivered"] += 1 if wanted & got else 0
    return out


def percentile(values: Sequence[float], share: float) -> Optional[float]:
    """Nearest rank: the smallest value with at least `share` of the values at or under it."""
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[max(0, min(len(ordered) - 1, math.ceil(share * len(ordered)) - 1))]


def timings(results: Sequence[dict]) -> dict:
    """Where the turns' time went: for each step of the trace, for the whole turn, for the model's calls and for
    the search itself, the median and the 90th percentile in ms; and the model calls a turn.

    The steps come in the pipeline's own order (app.pipeline.turn_trace.STEPS), then any step added since: a jsonb
    column gives its keys back in an order of its own."""
    from app.pipeline import turn_trace

    series: dict[str, list[float]] = {}
    calls: list[float] = []
    order: list[str] = []
    for _res, step in _steps(results):
        run = step.get("run") or {}
        steps = run.get("steps")
        if not isinstance(steps, dict):
            continue
        for name, ms in (steps.get("ms") or {}).items():
            if isinstance(ms, (int, float)) and not isinstance(ms, bool):
                series.setdefault(name, []).append(ms)
                if name not in order:
                    order.append(name)
        model = steps.get("model") or {}
        if isinstance(model.get("ms"), (int, float)):
            series.setdefault("model calls (inside the steps)", []).append(model["ms"])
        if isinstance(model.get("calls"), (int, float)):
            calls.append(model["calls"])
        kb = steps.get("kb") or {}
        if isinstance(kb.get("ms"), (int, float)):
            series.setdefault("the search itself (inside kb_search)", []).append(kb["ms"])
        if isinstance(run.get("latency_ms"), (int, float)):
            series.setdefault("whole turn", []).append(run["latency_ms"])
    order = [n for n in turn_trace.STEPS if n in order] + [n for n in order if n not in turn_trace.STEPS]
    names = order + [n for n in ("the search itself (inside kb_search)", "model calls (inside the steps)",
                                 "whole turn") if n in series]
    return {
        "turns": len(series.get("whole turn", [])),
        "steps": [{"step": n, "median_ms": percentile(series[n], 0.5), "p90_ms": percentile(series[n], 0.9),
                   "turns": len(series[n])} for n in names],
        "model_calls_median": percentile(calls, 0.5), "model_calls_max": max(calls) if calls else None,
    }


def to_read(results: Sequence[dict]) -> list[dict]:
    """The replies a person should look at: a gate failed, a measured rule was broken, or the judge said fail."""
    out = []
    for res, step in _steps(results):
        broken = [c for c in step.get("checks") or [] if not c["passed"] and not c.get("known_gap")]
        if broken:
            out.append({"question": res.get("question") or res.get("id"), "say": step.get("say", ""),
                        "reply": step.get("reply", ""),
                        "broken": [{"check": c["check"], "detail": c.get("detail", ""),
                                    "gate": not c.get("advisory")} for c in broken]})
    return out


def summarize(results: Sequence[dict], *, label: str, model: str, kb: str, judge: bool,
              cost: Optional[dict] = None, capped: int = 0, whole: bool = True) -> dict:
    """The run's numbers (plain JSON), from what was played. `whole`: every question of the file was asked for
    (no --only): only then can the run be called broken for having measured nothing."""
    played = [r for r in results if r.get("verdict") not in ("skipped", "capped")]
    return {
        "label": label, "model": model, "kb": kb, "judge": judge, "whole": whole,
        "questions": len(played), "capped": capped,
        "verdicts": {v: sum(1 for r in played if r.get("verdict") == v) for v in ("pass", "fail", "block")},
        "rates": rates(played), "judged": judged(played) if judge else None,
        "kb_search": kb_counts(played), "timings": timings(played), "to_read": to_read(played),
        "cost": cost,
    }


def broken_run(summary: dict) -> list[str]:
    """Why the run measured nothing, each in a sentence; empty when it measured what it set out to. A run that
    could not ask the search, got no reply from the model or no reading from the judge has all its gates green and
    is still no result. Not asked of a hand-picked few (--only): one greeting is rightly not searched."""
    out = []
    if not summary["questions"] or not summary.get("whole", True):
        return out
    if summary["kb"] == "local" and not summary["kb_search"]["states"].get("ok"):
        # With the stand-in in place a real question is always searched: none searched means the search was never
        # reached (the wiring, or every question taken for a greeting), not that the KB has no answer.
        out.append("The KB search ran in no turn.")
    if summary["model"] == "real" and not (summary["rates"].get("model_replied") or {}).get("kept"):
        out.append("The model wrote no reply: every turn was answered by a template.")
    if summary["judge"] and not (summary.get("judged") or {}).get("read"):
        out.append("The second model read no reply.")
    return out


# ── The page ─────────────────────────────────────────────────────────────────

def _cell(text, limit: int = 400) -> str:
    text = " ".join(str(text if text is not None else "").split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _share(kept: int, of: int) -> str:
    return f"{round(100 * kept / of)}%" if of else "-"


def _ms(value) -> str:
    return "-" if value is None else f"{value:,.0f}"


def render(summary: dict) -> str:
    """The run as a page of Markdown (a pull request's check summary)."""
    model, kb = summary["model"], summary["kb"]
    lines = [f"## Answers evaluation: {summary['label']}", ""]
    lines.append(
        f"{summary['questions']} real questions, each the first message of a chat. "
        + ("Replies written by the model. " if model == "real"
           else "No model was called: the replies are Skye's fallback templates, so this run says the pipeline, "
                "the search and the guards work on these questions, and nothing about the model. ")
        + ("The KB search ran here, with production's model and the snapshot of the KB."
           if kb == "local" else "The KB search was off."))
    if summary.get("capped"):
        lines += ["", f"**Stopped at the cost cap:** {summary['capped']} question(s) were not played."]
    for line in broken_run(summary):
        lines += ["", f"**{line}** That is a broken run, not a result."]
    verdicts = summary["verdicts"]
    lines += ["", f"Turns that passed every gate: {verdicts['pass']} of {summary['questions']}"
              + (f" ({verdicts['fail']} failed, {verdicts['block']} blocked)."
                 if verdicts["fail"] or verdicts["block"] else ".")]

    gates = {k: v for k, v in summary["rates"].items() if v["gate"]}
    measured = {k: v for k, v in summary["rates"].items() if not v["gate"] and not k.startswith("judge:")}
    judge_rows = {k: v for k, v in summary["rates"].items() if k.startswith("judge:")}

    lines += ["", "### Gates: what the code guarantees", "", "| check | kept | of |", "|---|---:|---:|"]
    lines += [f"| `{_cell(name)}` | {row['kept']} | {row['of']} |" for name, row in gates.items()]

    if measured:
        lines += ["", "### Measured: what the model keeps, counted over the replies", "",
                  "| rule | kept | of | share |", "|---|---:|---:|---:|"]
        lines += [f"| `{_cell(name)}` | {row['kept']} | {row['of']} | {_share(row['kept'], row['of'])} |"
                  for name, row in measured.items()]

    judged_ = summary.get("judged")
    if judged_:
        lines += ["", "### A second model's reading (advisory)", "",
                  f"{judged_['read']} replies read, {judged_['unreadable']} answers that could not be read. "
                  "A model's verdict is evidence to read beside the reply, not a measurement someone has checked: "
                  "its numbers mean something once a person has compared twenty of them with the replies.", "",
                  "| rule | pass | fail | does not apply | share kept |", "|---|---:|---:|---:|---:|"]
        for name, row in judge_rows.items():
            rule = name.split(":", 1)[1]
            lines.append(f"| `{rule}` | {row['kept']} | {row['of'] - row['kept']} | "
                         f"{judged_['not_applicable'].get(rule, 0)} | {_share(row['kept'], row['of'])} |")
        if judged_["not_judged"]:
            missing = ", ".join(f"{rule} ({n})" for rule, n in judged_["not_judged"].items())
            lines += ["", f"Rules the judge gave no verdict for: {missing}."]

    search = summary["kb_search"]
    states = ", ".join(f"{state}: {n}" for state, n in sorted(search["states"].items(), key=lambda p: -p[1]))
    lines += ["", "### The KB search inside the turn", "",
              f"- What the search did, by turn: {states or 'nothing recorded'}.",
              f"- Turns in which an entry reached the model: {search['delivered']} of {search['turns']}."]
    if search["answerable"]:
        lines.append(f"- Questions that have an entry which answers them (the labels of evals/kb): "
                     f"{search['answerable']}; the model was handed such an entry in {search['answer_delivered']}.")

    times = summary["timings"]
    if times["steps"] and model != "real":
        whole = next((row["median_ms"] for row in times["steps"] if row["step"] == "whole turn"), None)
        lines += ["", "### Where a turn's time went", "",
                  f"The trace was kept on {times['turns']} turns. Its times are not shown: without the model's "
                  f"calls a turn is over in {_ms(whole)} ms here, which says nothing of a real one."]
    elif times["steps"]:
        lines += ["", "### Where a turn's time went", "",
                  f"From the trace of {times['turns']} turns (pipeline_runs.steps), in milliseconds. These are this "
                  "machine's times, with a local database and a local search: they show which step weighs, not "
                  "what production takes. Production's own trace says that, once migration 063 is applied.", "",
                  "| step | median | 90th percentile |", "|---|---:|---:|"]
        lines += [f"| {_cell(row['step'])} | {_ms(row['median_ms'])} | {_ms(row['p90_ms'])} |"
                  for row in times["steps"]]
        if times["model_calls_median"] is not None:
            lines += ["", f"Model calls a turn: median {times['model_calls_median']:g}, "
                          f"most {times['model_calls_max']:g}."]

    cost = summary.get("cost")
    if cost and cost.get("by_task"):
        lines += ["", "### What the run cost", "", "| task | calls | USD |", "|---|---:|---:|"]
        lines += [f"| {_cell(task)} | {row['calls']} | {row['cost_usd']:.4f} |"
                  for task, row in sorted(cost["by_task"].items(), key=lambda p: -p[1]["cost_usd"])]
        lines += [f"| **all** | | **{cost['total']:.4f}** |", "",
                  "Models called: " + ", ".join(f"{m} ({row['calls']})" for m, row in cost["by_model"].items()) + "."]

    reading = summary["to_read"]
    if reading:
        lines += ["", "### Replies to read", ""]
        for item in reading[:_REPLIES_SHOWN]:
            lines += [f"**{_cell(item['question'])}** · visitor: {_cell(item['say'], 240)}", "",
                      f"> {_cell(item['reply'], 700) or '(empty)'}", ""]
            lines += [f"- {'GATE ' if b['gate'] else ''}`{_cell(b['check'])}`"
                      + (f": {_cell(b['detail'], 300)}" if b["detail"] else "") for b in item["broken"]]
            lines.append("")
        if len(reading) > _REPLIES_SHOWN:
            lines.append(f"…and {len(reading) - _REPLIES_SHOWN} more, in the report file.")
    return "\n".join(lines).rstrip() + "\n"
