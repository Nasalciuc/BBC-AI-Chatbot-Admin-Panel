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


def noisy_entries(outcomes: list[Outcome]) -> list[dict]:
    """Entries delivered to questions they do not answer, most often first."""
    times = Counter(d["title"] for o in outcomes for d in o.delivered if d["role"] == "wrong")
    return [{"title": title, "times": n} for title, n in sorted(times.items(), key=lambda p: (-p[1], p[0]))]


def agreement(questions: list[Question], outcomes: list[Outcome], rankings: dict[str, list[tuple[str, float]]],
              snapshot: Snapshot, limit: int = PRODUCTION_LIMIT) -> dict:
    """Does this engine search as production does? For the client's words production's own count is known for
    (Question.prod_delivered), the number of entries the engine delivers at production's setting, beside it.
    `same_count`: exactly as many. `same_side`: both delivered something, or both nothing."""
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
    }


def content_report(snapshot: Snapshot, questions: list[Question]) -> dict:
    """What clients ask against what the KB holds. No search is involved: this part is true whatever the engine."""
    by_title = snapshot.by_title()
    chat = [q for q in questions if q.source == "chat"]
    answerable = [q for q in chat if q.expect]
    hidden = [q for q in answerable if all(by_title[t].tunnel != q.tunnel for t in q.expect)]
    topics = Counter(q.topic for q in chat if not q.expect)
    asked = Counter(t for q in questions if q.source in REAL_SOURCES for t in q.expect)
    edits = sorted(e.updated for e in snapshot.entries if e.updated)
    newest = edits[-1] if edits else ""
    age = (dt.date.fromisoformat(snapshot.taken_at) - dt.date.fromisoformat(newest)).days if newest else None
    return {
        "snapshot": snapshot.taken_at,
        "entries": {"all": len(snapshot.entries),
                    **{tunnel: n for tunnel, n in sorted(Counter(e.tunnel for e in snapshot.entries).items())}},
        "chat_tunnels": dict(sorted(Counter(q.tunnel for q in chat).items())),
        "chat_questions": len(chat),
        "chat_with_an_entry": len(answerable),
        "chat_with_an_entry_only_in_another_tunnel": len(hidden),
        "topics_without_an_entry": [{"topic": t, "questions": n}
                                    for t, n in sorted(topics.items(), key=lambda p: (-p[1], p[0]))],
        "entries_real_questions_ask_for": [{"title": t, "questions": n}
                                           for t, n in sorted(asked.items(), key=lambda p: (-p[1], p[0]))],
        "entries_no_real_question_asks_for": sorted(e.title for e in snapshot.entries if e.title not in asked),
        "newest_edit": newest,
        "days_since_newest_edit": age,
        "test_entries": sorted(e.title for e in snapshot.entries if e.title.upper().startswith("TEST")),
        # The reply path takes every amount out of an entry before the model reads it (only a consultant says a
        # fare): these are the entries it changes, so the ones a client is answered from with a hole in them.
        "entries_stating_an_amount": sorted(
            e.title for e in snapshot.entries
            if output_guard.strip_amounts(e.title) != e.title or output_guard.strip_amounts(e.content) != e.content),
    }
