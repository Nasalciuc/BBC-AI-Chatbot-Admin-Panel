"""One reply's trace: where its time went, how many model calls it made, and what the knowledge search saw.

Until 26 Dec 2026 a reply's time was known as one number (pipeline_runs.latency_ms, median 5.4 s) and as [PERF] lines
in a log kept 30 days; the model's own calls could not be tied to the chat they answered; and the KB search kept
nothing but how many entries passed its threshold, which is how a search that Qdrant refused every time went unseen
from 29 May to 16 Nov. The trace keeps those three things for each turn, and the pipeline stores it once, on the
turn's pipeline_runs row (`steps`, migration 063).

It lives in a context variable, so the pipeline's steps, the AI ledger and the KB search each add their part without
an object being handed through the pipeline: a task or a thread started during the turn carries the same trace.
Nothing a client wrote goes in: step names, milliseconds, and for each KB candidate its id, its score, its title and
where it came from. The title and the source are there because the index holds more than the database's entries
(FAQ answers and pages of the site that scripts wrote straight into it, 26 Dec 2026): an id alone does not say what
the model was handed, and those have no row to look the id up in.

Which turns keep one. Only a turn that reaches the pipeline's end writes a pipeline_runs row, as before the trace
existed, so only those keep a trace there. A turn that answers and leaves early (a "no" to the summary, a callback
reply, a goodbye) writes none. Neither does a turn that times out or crashes: its trace is logged instead, with the
steps it finished (app.pipeline.orchestrator._log_unfinished_trace). The times read from the rows are therefore
those of turns that finished: the slowest of all, the ones cut at the timeout, are in the log, not in the table.

Every function here is a no-op outside a turn (a job, a test that calls one step), and none raises: a trace is a
measurement, never a reason for a reply to fail.
"""
from __future__ import annotations

import contextvars
import math
import re
import threading
import time
from typing import Any, Iterable, Optional

# The pipeline's own steps, in the order they run ([PERF] lines of app.pipeline.orchestrator).
STEPS = ("setup", "intent", "extraction", "crm", "kb_search", "generate", "validate", "deliver")
# ok: the search ran (its candidates are kept, also those under the threshold) | failed: it raised or Qdrant refused
# it | off: Qdrant is not configured or not enabled | not_worth: a button tap or a bare "ok thanks" is not searched |
# skipped_intent: a greeting, a goodbye or "a person, please" is not searched.
KB_STATES = ("ok", "failed", "off", "not_worth", "skipped_intent")
TOP_MAX = 5            # candidates kept per search
_STEPS_MAX = 16        # distinct step names kept (a bound, not a list: a new step needs no change here)
_STEP_NAME_MAX = 24
_TITLE_MAX = 80        # a candidate's title, cut
_SOURCE_MAX = 24       # a candidate's source ("website_crawl", "jivo_faq"; the database's entries have none)

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


class TurnTrace:
    """What one turn measured. Written from the event loop and from worker threads, hence the lock."""

    def __init__(self, conversation_id: Optional[str] = None) -> None:
        self._lock = threading.Lock()
        self._conversation_id = _uuid_or_none(conversation_id)
        self._ms: dict[str, int] = {}
        self._model_calls = 0
        self._model_ms = 0
        self._kb: Optional[dict[str, Any]] = None

    def set_conversation(self, conversation_id: Optional[str]) -> None:
        value = _uuid_or_none(conversation_id)
        if value:
            with self._lock:
                self._conversation_id = value

    @property
    def conversation_id(self) -> Optional[str]:
        with self._lock:
            return self._conversation_id

    def add_step(self, step: str, ms: float) -> None:
        name = str(step)[:_STEP_NAME_MAX]
        took = max(0, int(round(ms)))
        with self._lock:
            if name not in self._ms and len(self._ms) >= _STEPS_MAX:
                return
            self._ms[name] = self._ms.get(name, 0) + took

    def add_model_call(self, latency_ms: Optional[float]) -> None:
        took = int(latency_ms) if isinstance(latency_ms, (int, float)) and latency_ms > 0 else 0
        with self._lock:
            self._model_calls += 1
            self._model_ms += took

    def set_kb_state(self, state: str, took_ms: Optional[float] = None) -> None:
        if state not in KB_STATES:
            return
        kb: dict[str, Any] = {"state": state}
        if took_ms is not None:
            kb["ms"] = max(0, int(round(took_ms)))
        with self._lock:
            self._kb = kb

    def set_kb_search(self, threshold: float, candidates: Iterable[Any], took_ms: Optional[float] = None) -> None:
        """`candidates`: best first, each an (id, score) pair or a dict with id and score and, when the index gave
        them, title and source."""
        top = []
        for candidate in candidates:
            try:
                if isinstance(candidate, dict):
                    entry_id, score = candidate.get("id"), candidate.get("score")
                    title, source = candidate.get("title"), candidate.get("source")
                else:
                    entry_id, score = candidate[0], candidate[1]
                    title = source = None
                # The score as the search gave it, not rounded: 0.59999 is under a threshold of 0.6 and rounds to
                # 0.6. Whoever reads the trace must reach the decision the search reached (CodeRabbit #343).
                row = {"id": str(entry_id)[:64], "score": float(score)}
            except (TypeError, ValueError, IndexError, KeyError):  # noqa: silent — an unreadable candidate is left out
                continue
            if not math.isfinite(row["score"]):
                # NaN is no JSON: one such score would cost the turn its whole run row.
                continue
            if title:
                row["title"] = str(title)[:_TITLE_MAX]
            if source:
                row["source"] = str(source)[:_SOURCE_MAX]
            top.append(row)
            if len(top) >= TOP_MAX:
                break
        kb: dict[str, Any] = {"state": "ok", "threshold": float(threshold), "top": top,
                              "used": sum(1 for c in top if c["score"] >= float(threshold))}
        if took_ms is not None:
            kb["ms"] = max(0, int(round(took_ms)))
        with self._lock:
            self._kb = kb

    def as_row(self) -> dict[str, Any]:
        """What the turn's pipeline_runs row keeps (JSON: plain dicts, lists, numbers and short strings)."""
        with self._lock:
            row: dict[str, Any] = {"ms": dict(self._ms), "model": {"calls": self._model_calls, "ms": self._model_ms}}
            if self._kb is not None:
                row["kb"] = {**self._kb, "top": [dict(c) for c in self._kb["top"]]} if "top" in self._kb \
                    else dict(self._kb)
            return row


_current: contextvars.ContextVar[Optional[TurnTrace]] = contextvars.ContextVar("turn_trace", default=None)


def _uuid_or_none(value: Any) -> Optional[str]:
    """A conversation id as ai_calls.conversation_id (uuid) can hold it: "unknown" or a test's label is None."""
    return value if isinstance(value, str) and _UUID.fullmatch(value) else None


def begin(conversation_id: Optional[str] = None) -> contextvars.Token:
    """Start the turn's trace. Returns the token `end` takes: the caller's `finally` puts back what was there."""
    return _current.set(TurnTrace(conversation_id))


def end(token: contextvars.Token) -> None:
    try:
        _current.reset(token)
    except (ValueError, RuntimeError):  # noqa: silent — another context's token, or one used twice: just clear ours
        _current.set(None)


def current() -> Optional[TurnTrace]:
    return _current.get()


def set_conversation(conversation_id: Optional[str]) -> None:
    """The chat's id, once the turn knows it (a first message has none until the chat is created)."""
    trace = _current.get()
    if trace is not None:
        trace.set_conversation(conversation_id)


def conversation_id() -> Optional[str]:
    trace = _current.get()
    return trace.conversation_id if trace is not None else None


def mark(step: str, since: float) -> None:
    """The step that began at `since` (time.perf_counter()) ends now."""
    trace = _current.get()
    if trace is not None:
        trace.add_step(step, (time.perf_counter() - since) * 1000)


def model_call(latency_ms: Optional[float]) -> None:
    trace = _current.get()
    if trace is not None:
        trace.add_model_call(latency_ms)


def kb_state(state: str, took_ms: Optional[float] = None) -> None:
    """Why the turn has no search result to show (KB_STATES), and how long a search that failed took."""
    trace = _current.get()
    if trace is not None:
        trace.set_kb_state(state, took_ms)


def kb_searched(threshold: float, candidates: Iterable[Any], took_ms: Optional[float] = None) -> None:
    """The search ran: its best candidates with their scores (and titles and sources, when given), those under the
    threshold too, and how long the search itself took (the pipeline's "kb_search" step is only the wait left
    after the steps it ran beside)."""
    trace = _current.get()
    if trace is not None:
        trace.set_kb_search(threshold, candidates, took_ms)


def snapshot() -> Optional[dict[str, Any]]:
    """The trace as the pipeline_runs row keeps it, or None outside a turn."""
    trace = _current.get()
    return trace.as_row() if trace is not None else None
