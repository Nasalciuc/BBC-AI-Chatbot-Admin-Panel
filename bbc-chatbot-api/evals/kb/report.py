"""The evaluation's result as a page a person reads (Markdown), and as a few numbers a later run is held to."""

from __future__ import annotations

from typing import Optional

from evals.kb.dataset import Question

STRATA = (("chat", "from chats (random sample)"), ("prod_hit", "production answered with an entry"),
          ("written", "written, two an entry"))


def _pct(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)}%" if whole else "n/a"


def _of(part: int, whole: int) -> str:
    return f"{part} of {whole} ({_pct(part, whole)})" if whole else "0 of 0"


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _counts_table(by_source: dict) -> list[str]:
    lines = ["| questions | an entry answers | found | hidden by the filter | under the threshold | outranked | "
             "not searched | no entry answers | false hit |",
             "|---|---|---|---|---|---|---|---|---|"]
    for key, name in STRATA:
        c = by_source[key]
        lines.append(f"| {name} ({c['questions']}) | {c['answerable']} | {_of(c['found'], c['answerable'])} | "
                     f"{c['unreachable']} | {c['below_threshold']} | {c['outranked']} | {c['not_searched']} | "
                     f"{c['unanswerable']} | {_of(c['false_hit'], c['unanswerable'])} |")
    return lines


def _content_lines(content: dict, duplicates: Optional[list[dict]]) -> list[str]:
    n = content["chat_questions"]
    with_entry = content["chat_with_an_entry"]
    entries = content["entries"]
    tunnels = ", ".join(f"{count} {name}" for name, count in entries.items() if name != "all")
    seeded = content.get("index_only") or {}
    lines = [
        "### What clients ask and what the KB holds",
        "",
        "No search is involved in this part: it is true whatever the engine and the threshold.",
        "",
        f"- The KB in the database, which is what the admin panel shows: {entries['all']} entries ({tunnels}), as "
        f"production had them on {content['snapshot']}.",
    ]
    if seeded.get("seed_faq"):
        lines.append(f"- In the search index and in no table: {seeded['seed_faq']} FAQ answers that "
                     "`scripts/seed_faq.py` wrote straight into the index (4 May 2026). Nobody can see or edit "
                     "them in the admin panel, and the search delivers them like any entry.")
    lines += [
        f"- Of {n} questions from chats, {with_entry} ({_pct(with_entry, n)}) have an entry that answers them: "
        f"{content['chat_answered_by_the_database']} from the database's entries, "
        f"{content['chat_answered_only_by_index_only']} only from the script's FAQ, and "
        f"{content['chat_with_an_entry_only_in_another_tunnel']} only from entries of another tunnel than the "
        "chat's, where the search does not look.",
        "- The chats in the sample ran in: "
        + ", ".join(f"`{tunnel}` ({count})" for tunnel, count in content["chat_tunnels"].items()) + ".",
    ]
    topics = [t for t in content["topics_without_an_entry"] if t["topic"] != "fragment"]
    fragments = sum(t["questions"] for t in content["topics_without_an_entry"] if t["topic"] == "fragment")
    if topics:
        lines.append("- What clients ask that no entry answers: "
                     + ", ".join(f"`{t['topic']}` {t['questions']}" for t in topics) + ".")
    if fragments:
        lines.append(f"- {fragments} more are fragments: they mean something only after the message before them.")
    never = content["entries_no_real_question_asks_for"]
    lines.append(f"- {len(never)} of the database's {entries['all']} entries are asked for by no real question in "
                 "the sample.")
    if content["newest_edit"]:
        lines.append(f"- The newest edit of any entry in the database is {content['newest_edit']}, "
                     f"{content['days_since_newest_edit']} days before the snapshot.")
    if content["test_entries"]:
        lines.append("- Test entries that clients can be answered from: "
                     + ", ".join(f"`{_cell(t)}`" for t in content["test_entries"]) + ".")
    amounts = content["entries_stating_an_amount"]
    if amounts:
        lines.append(f"- {len(amounts)} entries state an amount of money. The reply path takes amounts out of an "
                     "entry before the model reads it (`app.ai.output_guard.strip_amounts`), so the model reads "
                     "these with a note in place of the figure: "
                     + ", ".join(f"`{_cell(t)}`" for t in amounts) + ".")
    if duplicates:
        lines.append("- Entries that say nearly the same thing: "
                     + "; ".join(f"`{_cell(d['a'])}` and `{_cell(d['b'])}` ({d['similarity']:.2f})"
                                 for d in duplicates) + ".")
    return lines


def _sweep_lines(sweep: list[dict], production_threshold: float) -> list[str]:
    lines = ["### Thresholds", "",
             "`found`: questions an entry answers, and the search delivered one. `false hit`: questions no entry "
             "answers, and the search delivered an unrelated one. The row in bold is what production runs.", "",
             "| threshold | searched | chat: found | chat: false hit | answered by production: found | "
             "answered by production: false hit | written: found |",
             "|---|---|---|---|---|---|---|"]
    for row in sweep:
        chat, prod, written = (row["by_source"][k] for k in ("chat", "prod_hit", "written"))
        cells = [f"{row['threshold']:.2f}", "chat's tunnel" if row["filter_tunnel"] else "every entry",
                 _of(chat["found"], chat["answerable"]), _of(chat["false_hit"], chat["unanswerable"]),
                 _of(prod["found"], prod["answerable"]), _of(prod["false_hit"], prod["unanswerable"]),
                 _of(written["found"], written["answerable"])]
        if row["filter_tunnel"] and abs(row["threshold"] - production_threshold) < 1e-9:
            cells = [f"**{c}**" for c in cells]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _miss_lines(outcomes: list[dict], unfiltered: list[dict], questions: dict[str, Question]) -> list[str]:
    """The real questions production's search fails, each with the entry that answers it. For an entry the tunnel
    filter hides, the score and the place are the ones it has when every entry is searched."""
    missed = [o for o in outcomes if o["kind"] == "answerable" and o["result"] != "found" and o["source"] != "written"]
    if not missed:
        return []
    open_search = {o["question"]: o for o in unfiltered}
    why = {"unreachable": "hidden by the tunnel filter", "below_threshold": "under the threshold",
           "outranked": "outranked", "not_searched": "not searched"}
    lines = ["### Real questions an entry answers, and production's search does not deliver it", "",
             "| question | why | the entry that answers it | its score | its place |", "|---|---|---|---|---|"]
    for o in missed:
        best = o.get("best_expected") or (open_search.get(o["question"]) or {}).get("best_expected") or {}
        q = questions[o["question"]]
        title = best.get("title") or ", ".join(q.expect)
        score = f"{best['score']:.2f}" if best else ""
        place = best.get("rank", "")
        if best and o["result"] == "unreachable":
            place = f"{place} (every entry searched)"
        lines.append(f"| {_cell(q.text)[:110]} | {why[o['result']]} | {_cell(title)} | {score} | {place} |")
    return lines


def _agreement_lines(agreement: dict, questions: dict[str, Question]) -> list[str]:
    known = agreement["known"]
    if not known:
        return []
    lines = ["### Does this engine search as production does", "",
             f"For {known} of the real messages production's own count is known: how many entries its search "
             "delivered when a client wrote exactly these words (`prod_delivered`). At production's setting this "
             f"engine delivers exactly as many for {_of(agreement['same_count'], known)}, and agrees on whether "
             f"anything is delivered at all for {_of(agreement['same_side'], known)}."]
    near = agreement.get("nothing_near") or []
    if near:
        # Inferred, not seen: a count from the past is set against today's scores, and the entry production
        # delivered is not known (CodeRabbit #343). Said as the likeliest explanation, with what would settle it.
        lines += ["", f"For {len(near)} of the others production delivered an entry although nothing known here is "
                      "anywhere near the message (this engine's best score is far under the threshold). The "
                      "likeliest explanation is that the index holds entries that are in neither the database nor "
                      "the FAQ script: the one script that writes other content into this index is "
                      "`scripts/auto_learn.py` (the site's pages, in chunks), and their words are in no file. It "
                      "is not the only one possible: an entry whose words were different on the day production "
                      "answered would look the same from here. `run.py --engine qdrant --dump-index` reads the "
                      "index itself and settles it."]
    if agreement["different"]:
        lines += ["", "| message | production delivered | this engine delivers | its three best scores |",
                  "|---|---|---|---|"]
        for row in agreement["different"]:
            best = ", ".join(f"{score:.2f}" for score in row["best"])
            lines.append(f"| {_cell(questions[row['question']].text)[:90]} | {row['production']} | {row['engine']} | "
                         f"{best} |")
    return lines


def render(report: dict, questions: list[Question]) -> str:
    by_id = {q.id: q for q in questions}
    counts = {key: sum(1 for q in questions if q.source == key) for key, _ in STRATA}
    lines = ["## KB search evaluation", "",
             f"Questions: {counts['chat']} from chats, {counts['prod_hit']} that production answered with an entry, "
             f"{counts['written']} written. Engine: {report.get('engine') or 'none (content only)'}.", ""]
    lines += _content_lines(report["content"], report.get("duplicates"))
    if report.get("production"):
        setting = report["production"]["setting"]
        lines += ["", f"### The search as production runs it (the chat's tunnel only, threshold "
                      f"{setting['threshold']:.2f}, top {setting['limit']})", ""]
        unknown = (report.get("index") or {}).get("not_in_snapshot") or 0
        if unknown:
            # The live index: its scores are production's, but the best three are picked here among the entries
            # the snapshot knows. A point no file knows can take one of those places in production.
            lines += [f"Over the entries known here only. The index holds {unknown} more point(s) that are in no "
                      "file: in production they are searched too and can take a place among the three, so an "
                      "entry counted as found below may not have reached the reply. Read these rows as what the "
                      "known entries score, not as what production delivered.", ""]
        lines += _counts_table(report["production"]["by_source"])
        lines += ["", "### The same search over every entry (no tunnel filter)", ""]
        lines += _counts_table(report["no_filter"]["by_source"])
        lines += [""] + _sweep_lines(report["sweep"], setting["threshold"])
        if report.get("noisy"):
            lines += ["", "### Entries delivered to questions they do not answer (production's setting)", "",
                      "| entry | times |", "|---|---|"]
            lines += [f"| {_cell(n['title'])} | {n['times']} |" for n in report["noisy"]]
        misses = _miss_lines(report["production"]["outcomes"], report["no_filter"]["outcomes"], by_id)
        if misses:
            lines += [""] + misses
        agreed = _agreement_lines(report.get("agreement") or {"known": 0}, by_id)
        if agreed:
            lines += [""] + agreed
    if report.get("index"):
        index = report["index"]
        lines += ["", "### The live index against the snapshot", "",
                  f"- {index['points']} points in the collection, {index['entries']} entries in the snapshot.",
                  "- In the snapshot and not in the index: " + (", ".join(index["not_indexed"]) or "none") + ".",
                  f"- In the index and not in the snapshot: {index['not_in_snapshot']}.",
                  "- Indexed with other words than the snapshot's: " + (", ".join(index["differ"]) or "none") + "."]
    if report.get("baseline"):
        lines += ["", "### Against the baseline", ""]
        lines += [f"- {line}" for line in report["baseline"]["lines"]] or ["- no difference"]
    return "\n".join(lines) + "\n"


# ── The baseline: the few numbers a later run is held to ─────────────────────────

def baseline_of(report: dict) -> dict:
    """What a run keeps for the next one: how many it found and how many false hits it made, per kind of question,
    as production searches and without the tunnel filter."""
    setting = report["production"]["setting"]
    strata = {}
    for key, _ in STRATA:
        strata[key] = {variant: {k: report[variant]["by_source"][key][k] for k in ("found", "false_hit")}
                       for variant in ("production", "no_filter")}
    return {"engine": report.get("engine"), "threshold": setting["threshold"], "limit": setting["limit"],
            "strata": strata}


def baseline_problems(baseline) -> list[str]:
    """What a baseline file lacks to hold a run to anything; empty when it has every number. A baseline with a
    number missing would let that number get worse unremarked: it is refused, not read as "no difference"."""
    if not isinstance(baseline, dict) or not isinstance(baseline.get("strata"), dict):
        return ["no 'strata' object"]
    def inside(holder, name) -> dict:
        value = holder.get(name)
        return value if isinstance(value, dict) else {}

    out = []
    for key, _name in STRATA:
        for variant in ("production", "no_filter"):
            numbers = inside(inside(baseline["strata"], key), variant)
            for metric in ("found", "false_hit"):
                value = numbers.get(metric)
                if not isinstance(value, int) or isinstance(value, bool):
                    out.append(f"strata.{key}.{variant}.{metric} is not a whole number")
    return out


def compare(baseline: dict, current: dict, slack: Optional[dict] = None) -> tuple[list[str], list[str]]:
    """(what changed, in words; which of those are worse). Worse: fewer found, or more false hits, by more than
    the slack of that very number. `slack`: {search: {kind of question: {"found", "false_hit"}}}, how many
    questions' outcome hangs on a score at the threshold (metrics.may_flip), which another machine can put on its
    other side. A number with no slack is held to the baseline exactly."""
    lines, worse = [], []
    if baseline.get("engine") != current.get("engine"):
        lines.append(f"the baseline was made with {baseline.get('engine')}, this run with {current.get('engine')}")
    if baseline.get("threshold") != current.get("threshold") or baseline.get("limit") != current.get("limit"):
        lines.append(f"production's setting changed: threshold {baseline.get('threshold')} -> "
                     f"{current.get('threshold')}, top {baseline.get('limit')} -> {current.get('limit')}")
    for key, name in STRATA:
        for variant, said in (("production", "as production searches"), ("no_filter", "without the tunnel filter")):
            before = (baseline.get("strata", {}).get(key) or {}).get(variant) or {}
            now = current["strata"][key][variant]
            for metric, said_metric, bad in (("found", "found", -1), ("false_hit", "false hits", 1)):
                if metric not in before or before[metric] == now[metric]:
                    continue
                line = f"{name}, {said}: {said_metric} {before[metric]} -> {now[metric]}"
                allowed = int((((slack or {}).get(variant) or {}).get(key) or {}).get(metric, 0))
                by = (now[metric] - before[metric]) * bad
                if by > allowed:
                    worse.append(line)
                elif by > 0:
                    line += (f" (not counted as worse: {allowed} question(s) of this kind hang on a score within "
                             "0.002 of the threshold)")
                lines.append(line)
    return lines, worse
