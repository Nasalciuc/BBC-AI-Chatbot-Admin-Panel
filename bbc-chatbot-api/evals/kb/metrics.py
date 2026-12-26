"""What a ranking means for a question, under one setting of the search, and what the KB holds against what is asked.

A setting is the three things production's search fixes in code: whether only the chat's tunnel is searched (it is),
the lowest similarity an entry needs (app.db.qdrant.SCORE_THRESHOLD), and how many entries can reach a reply (3).

For a question an entry answers, the search either found one, or says why not:
    not_searched      the message is a button tap or an "ok thanks" (app.db.qdrant.worth_searching): never searched
    unreachable       every entry that answers it sits in another tunnel than the chat's: the filter hides it
    below_threshold   an entry that answers it is among the best `limit`, under the threshold
    outranked         an entry that answers it is searched, and `limit` others are closer
For a question no entry answers, the search is clean when nothing reaches the reply (or only entries on the same
subject), and a false hit when an unrelated entry does.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

from app.ai import output_guard
from app.db import qdrant

from evals.kb.dataset import REAL_SOURCES, SOURCES, Entry, Question, Snapshot

ANSWERABLE = ("found", "not_searched", "unreachable", "below_threshold", "outranked")
UNANSWERABLE = ("clean", "false_hit")
COUNTS = ("questions", "answerable", *ANSWERABLE, "unanswerable", *UNANSWERABLE,
          "delivered", "delivered_expected", "delivered_allowed", "delivered_wrong")
PRODUCTION_LIMIT = 3            # app.pipeline.orchestrator: qdrant_search_kb(message, tunnel=tunnel, limit=3)
# Production delivered an entry and this engine's best score is this far under the threshold or further: no entry
# known here is anywhere near the message, so the index holds one that is in no file.
FAR_UNDER = 0.10


@dataclass(frozen=True)
class Setting:
    filter_tunnel: bool
    threshold: float
    limit: int = PRODUCTION_LIMIT

    @property
    def label(self) -> str:
        return f"{'tunnel filter' if self.filter_tunnel else 'no filter'}, threshold {self.threshold:.2f}"


def production_setting() -> Setting:
    return Setting(filter_tunnel=True, threshold=qdrant.SCORE_THRESHOLD)


@dataclass
class Outcome:
    question: str
    source: str
    kind: str                                   # answerable | unanswerable
    result: str                                 # one of ANSWERABLE or UNANSWERABLE
    delivered: list[dict] = field(default_factory=list)       # {"title", "score", "role": expected|allowed|wrong}
    best_expected: Optional[dict] = None        # {"title", "score", "rank"}: the best-placed entry that answers it


def judge(q: Question, ranking: list[tuple[str, float]], by_id: dict[str, Entry], setting: Setting,
          searched: bool) -> Outcome:
    pool = [(by_id[i], score) for i, score in ranking
            if i in by_id and (not setting.filter_tunnel or by_id[i].tunnel == q.tunnel)]
    delivered = []
    if searched:
        for entry, score in pool[:setting.limit]:
            if score >= setting.threshold:
                role = "expected" if entry.title in q.expect else "allowed" if entry.title in q.allow else "wrong"
                delivered.append({"title": entry.title, "score": round(score, 4), "role": role})
    if not q.expect:
        result = "false_hit" if any(d["role"] == "wrong" for d in delivered) else "clean"
        return Outcome(q.id, q.source, "unanswerable", result, delivered)
    best = None
    for rank, (entry, score) in enumerate(pool, 1):
        if entry.title in q.expect:
            best = {"title": entry.title, "score": round(score, 4), "rank": rank}
            break
    if any(d["role"] == "expected" for d in delivered):
        result = "found"
    elif not searched:
        result = "not_searched"
    elif best is None:
        result = "unreachable"
    elif best["rank"] <= setting.limit:
        result = "below_threshold"
    else:
        result = "outranked"
    return Outcome(q.id, q.source, "answerable", result, delivered, best)


def tally(outcomes: list[Outcome]) -> dict[str, int]:
    counts = dict.fromkeys(COUNTS, 0)
    for o in outcomes:
        counts["questions"] += 1
        counts[o.kind] += 1
        counts[o.result] += 1
        counts["delivered"] += len(o.delivered)
        for d in o.delivered:
            counts[f"delivered_{d['role']}"] += 1
    return counts


def evaluate(questions: list[Question], rankings: dict[str, list[tuple[str, float]]], snapshot: Snapshot,
             setting: Setting, worth: Callable[[str], bool] = qdrant.worth_searching) -> dict:
    """Every question under one setting: the outcomes, and their counts for each source and for the real ones."""
    by_id = snapshot.by_id()
    outcomes = [judge(q, rankings[q.id], by_id, setting, worth(q.text)) for q in questions]
    by_source = {s: tally([o for o in outcomes if o.source == s]) for s in SOURCES}
    by_source["real"] = tally([o for o in outcomes if o.source in REAL_SOURCES])
    return {"setting": asdict(setting), "by_source": by_source, "outcomes": outcomes}


def sweep(questions: list[Question], rankings: dict[str, list[tuple[str, float]]], snapshot: Snapshot,
          thresholds: list[float], limit: int = PRODUCTION_LIMIT) -> list[dict]:
    """The counts at each threshold, with the tunnel filter and without it."""
    rows = []
    for filter_tunnel in (True, False):
        for threshold in thresholds:
            result = evaluate(questions, rankings, snapshot, Setting(filter_tunnel, threshold, limit))
            rows.append({"filter_tunnel": filter_tunnel, "threshold": threshold, "by_source": result["by_source"]})
    return rows


def may_flip(questions: list[Question], rankings: dict[str, list[tuple[str, float]]], snapshot: Snapshot,
             setting: Setting, margin: float = 0.002,
             worth: Callable[[str], bool] = qdrant.worth_searching) -> dict[str, dict[str, int]]:
    """For each source, how many questions' outcome hangs on a score within `margin` of the threshold: how many
    could go between found and not found, and how many between a false hit and a clean answer.

    Such a score can fall on the other side on another machine (the model's arithmetic differs in the last digits
    from one processor to the next), so a later run may differ from the baseline by that many, in that number,
    without anything having changed. Counted for one kind of question, one search and one number at a time: a
    score on the threshold among the written questions excuses nothing among the chats' (CodeRabbit #343).

    A question hangs on the threshold when an entry that decides its outcome (one that answers it; or, for a
    question nothing answers, one that has no business there) could reach the reply, and none is sure to:
    - one could reach it: its score is no further than the margin under the threshold, and fewer than `limit` of
      the other kind of entry are clear ahead of it (by more than the margin). An entry in fourth place, a hair
      behind the third, counts: the same small change that moves a score across the threshold moves it across a
      neighbour too;
    - one is sure to reach it: clear above the threshold, with fewer than `limit` of the other kind within the
      margin of it or ahead.
    Only entries of the other kind compete for a place. Two entries that decide the outcome alike can change
    places as they will: whichever is delivered, the outcome is the same, so four unrelated entries tied above
    the threshold are a certain false hit and excuse nothing."""
    by_id = snapshot.by_id()
    out = {source: {"found": 0, "false_hit": 0} for source in SOURCES}
    for q in questions:
        if not worth(q.text):
            continue
        pool = [(by_id[i], score) for i, score in rankings[q.id]
                if i in by_id and (not setting.filter_tunnel or by_id[i].tunnel == q.tunnel)]
        if q.expect:
            metric, decides = "found", lambda entry: entry.title in q.expect
        else:
            metric, decides = "false_hit", lambda entry: entry.title not in q.allow
        could = sure = False
        rivals = [score for entry, score in pool if not decides(entry)]
        for score in (score for entry, score in pool if decides(entry)):
            if score >= setting.threshold - margin and sum(1 for s in rivals if s > score + margin) < setting.limit:
                could = True
            if score > setting.threshold + margin and sum(1 for s in rivals if s >= score - margin) < setting.limit:
                sure = True
        if could and not sure:
            out[q.source][metric] += 1
    return out


def noisy_entries(outcomes: list[Outcome]) -> list[dict]:
    """Entries delivered to questions they do not answer, most often first."""
    times = Counter(d["title"] for o in outcomes for d in o.delivered if d["role"] == "wrong")
    return [{"title": title, "times": n} for title, n in sorted(times.items(), key=lambda p: (-p[1], p[0]))]


def agreement(questions: list[Question], outcomes: list[Outcome], rankings: dict[str, list[tuple[str, float]]],
              snapshot: Snapshot, limit: int = PRODUCTION_LIMIT, threshold: Optional[float] = None) -> dict:
    """Does this engine search as production does? For the client's words production's own count is known for
    (Question.prod_delivered), the number of entries the engine delivers at production's setting, beside it.
    `same_count`: exactly as many. `same_side`: both delivered something, or both nothing. `nothing_near`: production
    delivered an entry and no entry known here is anywhere near the message."""
    threshold = qdrant.SCORE_THRESHOLD if threshold is None else threshold
    by_id = snapshot.by_id()
    by_question = {o.question: o for o in outcomes}
    rows = []
    for q in questions:
        if q.prod_delivered is None:
            continue
        pool = [score for i, score in rankings[q.id] if i in by_id and by_id[i].tunnel == q.tunnel]
        rows.append({"question": q.id, "production": q.prod_delivered, "engine": len(by_question[q.id].delivered),
                     "best": [round(score, 3) for score in pool[:limit]]})
    return {
        "known": len(rows),
        "same_count": sum(1 for r in rows if r["production"] == r["engine"]),
        "same_side": sum(1 for r in rows if (r["production"] > 0) == (r["engine"] > 0)),
        "different": [r for r in rows if r["production"] != r["engine"]],
        # Production delivered something, this engine nothing, and nothing known is even near the message.
        "nothing_near": [r["question"] for r in rows
                         if r["production"] > 0 and r["engine"] == 0
                         and (not r["best"] or r["best"][0] < threshold - FAR_UNDER)],
    }


def content_report(snapshot: Snapshot, questions: list[Question]) -> dict:
    """What clients ask against what the KB holds. No search is involved: this part is true whatever the engine."""
    by_title = snapshot.by_title()
    kb = [e for e in snapshot.entries if e.origin == "kb"]
    chat = [q for q in questions if q.source == "chat"]
    answerable = [q for q in chat if q.expect]
    # Where the entries that answer a question are: an entry of the database in the chat's own tunnel; only an
    # entry a script wrote into the index; or only entries of another tunnel, which the search never looks at.
    where = Counter()
    for q in answerable:
        reachable = [by_title[t] for t in q.expect if by_title[t].tunnel == q.tunnel]
        where["another_tunnel" if not reachable
              else "database" if any(e.origin == "kb" for e in reachable) else "index_only"] += 1
    topics = Counter(q.topic for q in chat if not q.expect)
    asked = Counter(t for q in questions if q.source in REAL_SOURCES for t in q.expect)
    edits = sorted(e.updated for e in kb if e.updated)
    newest = edits[-1] if edits else ""
    age = (dt.date.fromisoformat(snapshot.taken_at) - dt.date.fromisoformat(newest)).days if newest else None
    return {
        "snapshot": snapshot.taken_at,
        # The database's entries (what the admin panel shows), and what else is known to be in the index.
        "entries": {"all": len(kb), **{tunnel: n for tunnel, n in sorted(Counter(e.tunnel for e in kb).items())}},
        "index_only": dict(sorted(Counter(e.origin for e in snapshot.entries if e.origin != "kb").items())),
        "chat_tunnels": dict(sorted(Counter(q.tunnel for q in chat).items())),
        "chat_questions": len(chat),
        "chat_with_an_entry": len(answerable),
        "chat_answered_by_the_database": where["database"],
        "chat_answered_only_by_index_only": where["index_only"],
        "chat_with_an_entry_only_in_another_tunnel": where["another_tunnel"],
        "topics_without_an_entry": [{"topic": t, "questions": n}
                                    for t, n in sorted(topics.items(), key=lambda p: (-p[1], p[0]))],
        "entries_real_questions_ask_for": [{"title": t, "questions": n}
                                           for t, n in sorted(asked.items(), key=lambda p: (-p[1], p[0]))],
        "entries_no_real_question_asks_for": sorted(e.title for e in kb if e.title not in asked),
        "newest_edit": newest,
        "days_since_newest_edit": age,
        "test_entries": sorted(e.title for e in kb if e.title.upper().startswith("TEST")),
        # The reply path takes every amount out of an entry before the model reads it (only a consultant says a
        # fare): these are the entries it changes, so the ones a client is answered from with a hole in them.
        "entries_stating_an_amount": sorted(
            e.title for e in kb
            if output_guard.strip_amounts(e.title) != e.title or output_guard.strip_amounts(e.content) != e.content),
    }
