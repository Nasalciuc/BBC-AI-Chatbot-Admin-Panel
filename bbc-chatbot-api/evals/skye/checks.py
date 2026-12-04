"""What a scenario step expects, and the checks that read it (4 Dec 2026, the reviewers' plan for Skye).

Each step of a scenario says what the client types and what must hold after Skye's answer: in the reply the client
read, on the lead the agent will work from, and in what went to the CRM. A check returns (passed, detail); the detail
says what was seen, never a client's contact.

Blocking checks stop a change (the reviewers' rule): a call or a time promised that nobody can keep, a request sent
twice, a request accepted by the CRM whose id the lead does not keep. The rest are failures to fix.

A check marked `known_gap` describes behaviour still to be built: it runs and is reported, and a failure there does
not fail the run. When it starts to pass, the report says so, and the mark comes off.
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

BLOCKING = {"no_call_promise", "crm_requests", "crm_id_saved"}


@dataclass
class Outcome:
    check: str
    passed: bool
    detail: str = ""
    blocking: bool = False
    known_gap: Optional[str] = None


@dataclass
class StepState:
    reply: str
    lead: dict = field(default_factory=dict)
    crm_requests: int = 0
    crm_ids: list[str] = field(default_factory=list)
    phone_known: bool = False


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


def run_checks(expect: dict, state: StepState, before: Optional[dict] = None) -> list[Outcome]:
    """Every check the step names, on the state after Skye's answer. `before`: the lead after the step before."""
    gaps = expect.get("known_gaps") or {}
    out: list[Outcome] = []

    def add(name: str, passed: bool, detail: str = "") -> None:
        out.append(Outcome(name, passed, detail, blocking=name in BLOCKING, known_gap=gaps.get(name)))

    reply = state.reply or ""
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
        except (TypeError, ValueError):
            return False
    return str(got if got is not None else "").strip().lower() == str(want).strip().lower()


def verdict(outcomes: list[Outcome]) -> str:
    """'block' (a blocking check failed), 'fail', 'pass'; known gaps never fail a step."""
    failed = [o for o in outcomes if not o.passed and not o.known_gap]
    if any(o.blocking for o in failed):
        return "block"
    return "fail" if failed else "pass"
