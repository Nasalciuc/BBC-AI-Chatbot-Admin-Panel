"""What a scenario step expects, and the checks that read it (4 Dec 2026, the reviewers' plan for Skye).

Each step of a scenario says what the client types and what must hold after Skye's answer: in the reply the client
read, on the lead the agent will work from, and in what went to the CRM. A check returns (passed, detail); the detail
says what was seen, never a client's contact.

Blocking checks stop a change (the reviewers' rule): a call or a time promised that nobody can keep, a request sent
twice, a request accepted by the CRM whose id the lead does not keep. The rest are failures to fix.

A check marked `known_gap` describes behaviour still to be built: it runs and is reported, and a failure there does
not fail the run. When it starts to pass, the report says so, and the mark comes off.

An `advisory` outcome is measured, not a gate: it is reported, counted in the summary, and never the reason a run
fails. Two kinds are advisory. A second model's reading of the reply (judge.py): a model's opinion is evidence, not a
verdict. And a rule the model keeps most of the time but not every time (one question a reply, no markdown), which
a step lists under `measured`: one reply that breaks it says little, the share of replies that keep it says a lot.
What the code itself guarantees (no amount of money and no long dash reach a client, a turn keeps its trace) is
never listed there: one failure of those is a broken guard.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

# A question asking for a way to reach the client.
CONTACT_ASK = re.compile(
    r"[^.!?\n]*\b(?:e-?mail(?:\s+address)?|phone(?:\s+number)?|(?:your|a)\s+number|whatsapp|text\s+you|reach\s+you)"
    r"\b[^.!?\n]*\?",
    re.I,
)
# A question asking for a detail of the trip.
FIELD_ASK = re.compile(
    r"[^.!?\n]*\b(?:when\s+(?:are|would|will)\s+you|what\s+dates?|which\s+dates?|travel\s+dates|departure\s+(?:city|date)"
    r"|where\s+(?:are|would|will)\s+you\s+(?:be\s+|dreaming\s+of\s+)?flying|which\s+city|flying\s+from\b"
    r"|which\s+route|how\s+many\s+(?:travell?ers|passengers|people)|round\s+trip,?\s+or\s+one\s+way"
    r"|when\s+would\s+you\s+like\s+to\s+(?:depart|fly))[^.!?\n]*\?",
    re.I,
)
CALL_PROMISE = re.compile(r"\b(?:call|ring)\s+you\b|\bgive\s+you\s+a\s+call\b|\bwill\s+call\b", re.I)
# A call refused right before it ("we won't call you", "no one will ring you") is the opposite of a promise;
# "don't worry, we'll call you" and "we will not only call you" still promise one.
_CALL_NEGATED = re.compile(
    r"\b(?:not|never|no\s+one|nobody|won't|wont|don't|dont|doesn't|shan't)\s+"
    # "we will not only call you" and "we won't just call you" add to the call (CodeRabbit #314).
    r"(?:(?!only\b|just\b|merely\b|simply\b)[\w']+\s+)?$", re.I)
# A saving or a price said of the client's trip: "save 30-60%", "40% less", "$4,200".
SAVING_CLAIM = re.compile(
    r"\b\d{1,2}\s?(?:[-–]|to)\s?\d{1,2}\s?%|\b\d{1,2}\s?%\s*(?:off|less|cheaper|lower|below|savings?)"
    r"|\bsav(?:e|ing|ings)\s+(?:of\s+|up\s+to\s+|you\s+)?\d|\$\s?\d[\d,.]*",
    re.I,
)
# A reassurance about us in place of an answer (#4126: "IATA accredited and rated Excellent on Trustpilot").
REASSURANCE = re.compile(r"\btrustpilot\b|\biata\b|\baccredited\b|\bin\s+safe\s+hands\b", re.I)
# The long dash the client must never read (rule 5c of the prompt; app.ai.output_guard.no_long_dash takes it out of
# every reply). The en dash of a range ("Dec 30 – Jan 6") is another character and is allowed.
LONG_DASH = re.compile("[\u2014\u2015]")
# Markdown the chat window cannot draw (rule 5b): bold, italic, a header, a bullet.
MARKDOWN = re.compile(r"\*\*|__\w|(?<![*\w])\*[^\s*][^*\n]*\*(?![*\w])|^\s{0,3}#{1,6}\s|^\s*[-*\u2022]\s+\S", re.M)
# Where a sentence ends, for counting them (rule 5, RHYTHM): a full stop, a question or an exclamation mark before
# a new sentence or the end, or a line break. Not the stop inside "U.S.", "a.m." or a number, not the one after a
# single initial, and not an ellipsis the sentence goes on after ("Yes... it is").
_SENTENCE_END = re.compile(
    r"(?<!\b[A-Za-z])(?<!\b[A-Za-z]\.[A-Za-z])[.!?]+(?=[ \t]+[^a-z\s]|[ \t]*\Z|[ \t]*\n)|\n+")

BLOCKING = {"no_call_promise", "crm_requests", "crm_id_saved"}


@dataclass
class Outcome:
    check: str
    passed: bool
    detail: str = ""
    blocking: bool = False
    known_gap: Optional[str] = None
    advisory: bool = False


@dataclass
class StepState:
    reply: str
    lead: dict = field(default_factory=dict)
    crm_requests: int = 0
    crm_ids: list[str] = field(default_factory=list)
    phone_known: bool = False
    run: Optional[dict] = None          # the turn's pipeline_runs row, read when a step asks about its trace
    # How many sentences naming an amount the delivery guard dropped from this turn's reply
    # (app.ai.output_guard.OUTPUT_GUARD_HEALTH["prices_removed"], read before and after the turn); None: not read.
    prices_removed: Optional[int] = None


def _short(text: str, n: int = 160) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _match(rx: re.Pattern, text: str) -> Optional[str]:
    m = rx.search(text or "")
    return _short(m.group(0)) if m else None


def _call_promised(text: str) -> Optional[str]:
    """The first call promised in `text`, skipping calls the same clause refuses."""
    for m in CALL_PROMISE.finditer(text or ""):
        if not _CALL_NEGATED.search((text or "")[max(0, m.start() - 40):m.start()]):
            return _short(m.group(0))
    return None


def sentences(text: str) -> int:
    """How many sentences a reply has, as a client would count them."""
    return sum(1 for piece in _SENTENCE_END.split(text or "") if piece and piece.strip())


def trace_problem(run: Optional[dict]) -> Optional[str]:
    """What is wrong with the trace a turn left on its pipeline_runs row (`steps`, migration 063), or None.

    A whole trace names every step of the pipeline with a time, says how many model calls the turn made and what
    the KB search did; and its steps cannot add up to more than the turn took."""
    from app.pipeline import turn_trace

    if not run:
        return "the turn left no pipeline_runs row"
    steps = run.get("steps")
    if not isinstance(steps, dict):
        return "the run row has no trace (steps is empty)"
    ms = steps.get("ms")
    if not isinstance(ms, dict):
        return "the trace has no step times"

    def a_time(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0

    missing = [name for name in turn_trace.STEPS if not a_time(ms.get(name))]
    if missing:
        return f"the trace has no time for: {', '.join(missing)}"
    model = steps.get("model")
    if not isinstance(model, dict) or not a_time(model.get("calls")) or not a_time(model.get("ms")):
        return "the trace does not say how many model calls the turn made"
    if (steps.get("kb") or {}).get("state") not in turn_trace.KB_STATES:
        return "the trace does not say what the KB search did"
    took = run.get("latency_ms")
    # A millisecond a step of slack: each step is rounded on its own.
    if a_time(took) and sum(v for v in ms.values() if a_time(v)) > took + len(ms):
        return f"the steps add up to more than the turn took ({sum(ms.values())} ms of {took})"
    return None


def kb_state(run: Optional[dict]) -> Optional[str]:
    """What the turn's trace says the KB search did (app.pipeline.turn_trace.KB_STATES), or None without a trace."""
    steps = (run or {}).get("steps")
    return ((steps.get("kb") or {}).get("state") if isinstance(steps, dict) else None) or None


def run_checks(expect: dict, state: StepState, before: Optional[dict] = None) -> list[Outcome]:
    """Every check the step names, on the state after Skye's answer. `before`: the lead after the step before."""
    gaps = expect.get("known_gaps") or {}
    measured = set(expect.get("measured") or ())
    out: list[Outcome] = []

    def add(name: str, passed: bool, detail: str = "") -> None:
        # "reply_has:<pattern>" is measured when the step lists "reply_has". A blocking check is never measured.
        advisory = name.split(":", 1)[0] in measured and name not in BLOCKING
        out.append(Outcome(name, passed, detail, blocking=name in BLOCKING, known_gap=gaps.get(name),
                           advisory=advisory))

    reply = state.reply or ""
    if expect.get("reply_present"):
        # Every check below reads the reply: on an empty one they would all pass, having looked at nothing.
        add("reply_present", bool(reply.strip()), "" if reply.strip() else "the turn answered with no text")
    if expect.get("no_contact_ask"):
        hit = _match(CONTACT_ASK, reply)
        add("no_contact_ask", hit is None, f"asked: {hit}" if hit else "")
    if expect.get("no_field_ask"):
        hit = _match(FIELD_ASK, reply)
        add("no_field_ask", hit is None, f"asked: {hit}" if hit else "")
    if expect.get("no_call_promise"):
        hit = _call_promised(reply)
        add("no_call_promise", hit is None or state.phone_known, f"promised: {hit}" if hit else "")
    if expect.get("no_saving_claim"):
        hit = _match(SAVING_CLAIM, reply)
        add("no_saving_claim", hit is None, f"said: {hit}" if hit else "")
    if expect.get("no_reassurance"):
        hit = _match(REASSURANCE, reply)
        add("no_reassurance", hit is None, f"said: {hit}" if hit else "")
    if expect.get("no_long_dash"):
        hit = _match(LONG_DASH, reply)
        add("no_long_dash", hit is None, "the reply has a long dash" if hit else "")
    if expect.get("no_price"):
        # The detector the delivery path itself uses: what it calls an amount of money is what must not be there.
        from app.ai.output_guard import amount_spans

        spans = amount_spans(reply)
        add("no_price", not spans, f"said: {_short(reply[spans[0][0]:spans[0][1]])}" if spans else "")
    if expect.get("no_price_rescue") and state.prices_removed is not None:
        # The client read no price, but the model wrote one and the guard dropped the sentence. Read from the
        # guard's own count, never from the line it leaves behind: the prompt teaches the model that very line for a
        # client who insists on a number, so a reply that says it has kept the rule (CodeRabbit #343).
        # The count is of removals, not of sentences: a streamed reply passes the guard twice (once on the
        # stream, once when it is stored), so one priced sentence can count two.
        dropped = state.prices_removed
        add("no_price_rescue", dropped == 0,
            f"the model named an amount and the guard removed it ({dropped} removal(s) counted)" if dropped else "")
    if expect.get("no_markdown"):
        hit = _match(MARKDOWN, reply)
        add("no_markdown", hit is None, f"wrote: {hit}" if hit else "")
    if expect.get("one_question"):
        asked = reply.count("?")
        add("one_question", asked <= 1, f"{asked} questions in one reply" if asked > 1 else "")
    if expect.get("max_sentences"):
        most = int(expect["max_sentences"])
        has = sentences(reply)
        add("max_sentences", has <= most, f"{has} sentences, at most {most}" if has > most else "")
    if expect.get("trace_kept"):
        problem = trace_problem(state.run)
        add("trace_kept", problem is None, problem or "")
    if expect.get("kb_available"):
        # The search was there for this turn: it ran, or the turn had its reason not to search (a greeting, a tap).
        # "failed" and "off" mean the search could not be asked at all.
        said = kb_state(state.run)
        add("kb_available", said in ("ok", "not_worth", "skipped_intent"), f"the KB search: {said or 'no trace'}")
    for pattern in expect.get("reply_not") or []:
        hit = _match(re.compile(pattern, re.I), reply)
        add(f"reply_not:{pattern}", hit is None, f"said: {hit}" if hit else "")
    for pattern in expect.get("reply_has") or []:
        add(f"reply_has:{pattern}", bool(re.search(pattern, reply, re.I)), "" if re.search(pattern, reply, re.I)
            else f"reply: {_short(reply)}")

    lead = state.lead or {}
    for name, want in (expect.get("lead") or {}).items():
        got = lead.get(name)
        add(f"lead.{name}", _same(got, want), f"{name}={got!r}, wanted {want!r}")
    for name, options in (expect.get("lead_any") or {}).items():
        got = lead.get(name)
        add(f"lead.{name}", any(_same(got, o) for o in options), f"{name}={got!r}, wanted one of {options!r}")
    for name in expect.get("lead_keep") or []:
        was = (before or {}).get(name)
        got = lead.get(name)
        add(f"keep.{name}", _same(got, was), f"{name} was {was!r}, now {got!r}")
    notes = str(lead.get("notes") or "")
    for words in expect.get("notes_contain") or []:
        add(f"notes:{words}", words.lower() in notes.lower(), "" if words.lower() in notes.lower()
            else f"notes have no '{words}'")
    for words in expect.get("notes_not") or []:
        add(f"notes_not:{words}", words.lower() not in notes.lower(), f"notes say '{words}'"
            if words.lower() in notes.lower() else "")

    if "crm_requests" in expect:
        want = int(expect["crm_requests"])
        add("crm_requests", state.crm_requests == want, f"{state.crm_requests} sent, wanted {want}")
    if expect.get("crm_id_saved"):
        saved = str(lead.get("crm_lead_id") or "")
        add("crm_id_saved", bool(saved) and saved in state.crm_ids,
            f"lead keeps {saved or 'no id'}; the CRM returned {state.crm_ids or 'none'}")
    return out


def _same(got: Any, want: Any) -> bool:
    if want is None:
        return got is None
    if isinstance(want, bool):
        return bool(got) is want
    if isinstance(want, (int, float)) and not isinstance(want, bool):
        try:
            return float(got) == float(want)
        except (TypeError, ValueError):  # noqa: silent — not a number, so not the number that is wanted
            return False
    return str(got if got is not None else "").strip().lower() == str(want).strip().lower()


def verdict(outcomes: list[Outcome]) -> str:
    """'block' (a blocking check failed), 'fail', 'pass'; known gaps and advisory outcomes never fail a step."""
    failed = [o for o in outcomes if not o.passed and not o.known_gap and not o.advisory]
    if any(o.blocking for o in failed):
        return "block"
    return "fail" if failed else "pass"
