"""gen 3 plus Claude decide when the chat opens by itself (owner, 19 Dec 2026: "Gen3 plus modelul claude care spune
anume când chatul să înceapă discuția").

The widget asks at each of its moments (kayak, ads, social, reader, quote) and at each new gen 3 score of the visit
from 15 s on (the "gen3" moment), with what it knows of the visit: where it came from, the page, the seconds in view,
the scroll, the idle time, the last prompt on screen, the quote form, and the visit's gen 3 scores (the contact
model's chance that this visit leaves a contact by itself, at 0, 15, 30, 60 and 120 s). Claude Haiku 5.5 answers one
of three words:

- now: the card comes now (the moment's own words; at a gen3 moment, the card that fits the visit);
- wait: nothing now, the next moment or the next score asks again;
- never: nothing more this visit.

PROACTIVE_DECIDER (flag): "off" (the default: today's rules; a gen3 moment is answered "no", and the widget stops
asking it), "shadow" (Claude is asked and its word goes back with the answer for the decision log, the rules still
decide, a gen3 moment shows nothing) or "on" (Claude's word decides). No answer within PROACTIVE_DECIDER_TIMEOUT_MS,
an error, an answer that is none of the three words, or the day's cap reached: the rules decide, as today, and
/health counts it (rule 2: a decision nobody made is counted).

Only fixed words and numbers reach the model: the moment, the source, the device and the page type are words of fixed
lists, the route is two airport codes, the seconds and the scores are numbers. Nothing the visitor typed and nothing
the address carries goes in, so nothing on the page can steer the answer; and the answer is one of three words and a
reason of a fixed list, so nothing the model writes reaches the visitor.

Test 1 (form_left), the row asked after a card and the recovery row are tests of their own: their arms decide them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from app.flags import flag

logger = logging.getLogger(__name__)

MODES = ("off", "shadow", "on")
ACTIONS = ("now", "wait", "never")
# The moments the decider is asked about. Not "note" (the visitor tapped it: no decision to make), not "form_left"
# and not the rows of the running tests (their arms decide them).
DECIDED_TRIGGERS = ("kayak", "ads", "social", "reader", "quote", "exit", "gen3")
GEN3 = "gen3"
# The cards a gen3 moment may show: the one that fits the visit, as the widget names it.
GEN3_CARDS = ("kayak", "ads", "reader")
GEN3_MOMENTS = (0, 15, 30, 60, 120)
# The answers' arms, apart from the cards' own.
GEN3_OFF = "gen3_off"            # the decider is off: the widget stops asking gen3 moments this visit
DECIDER_WAIT = "decider_wait"    # nothing now; the moment goes back, the next score asks again
DECIDER_NEVER = "decider_never"  # nothing more this visit
DECIDER_SHADOW = "decider_shadow"  # shadow mode at a gen3 moment: asked and logged, never shown

# Why, in a fixed list: the decision log reads it, and the chat's prompt says the one that opened it in words.
REASONS = (
    "buyer_on_own",      # likely to leave a contact by itself: an interruption risks it
    "in_form",           # working in the quote form
    "after_refusal",     # the quote form just refused a send
    "warming_up",        # reading, and the score is rising or in the middle
    "paid_fast",         # a paid visitor (Kayak, an ad) who may leave in seconds
    "stalled_form",      # pressed the quote form and stopped
    "low_interest",      # a very low score and little reading
    "too_early",         # not enough of the visit yet
    "recent_prompt",     # a prompt was on screen a moment ago
    "other",
)

SOURCES = ("kayak", "google_ads", "bing_ads", "ads", "social", "direct", "other")
PAGE_TYPES = (
    "home", "route", "destination", "origin", "airline", "deals", "search",
    "flight", "quote", "thank_you", "blog", "about", "legal", "other",
)

MODEL_TASK = "proactive_decide"
DEFAULT_TIMEOUT_MS = 1500
DEFAULT_DAILY_MAX = 20000

# /health ("proactive" → "decider"): what was asked and what came back, and every decision the rules made instead.
DECIDER_HEALTH: dict = {
    "asked": 0,
    "now": 0, "wait": 0, "never": 0,
    # The rules decided instead (rule 2), each apart: no answer in time, an error, an answer that is not one of the
    # three words, the day's cap reached.
    "timeout": 0, "error": 0, "bad_output": 0, "capped": 0,
    # gen3 moments asked while the decider is off (answered GEN3_OFF), and shadow answers given.
    "gen3_off": 0, "shadow": 0,
}

_day_count: dict = {"day": None, "n": 0}


def mode() -> str:
    """off | shadow | on (PROACTIVE_DECIDER); anything else is off."""
    raw = str(flag("PROACTIVE_DECIDER", "off") or "off").strip().lower()
    return raw if raw in MODES else "off"


def _timeout_s() -> float:
    try:
        ms = int(flag("PROACTIVE_DECIDER_TIMEOUT_MS", DEFAULT_TIMEOUT_MS))
    except (TypeError, ValueError) as e:
        ms = DEFAULT_TIMEOUT_MS
        logger.warning(f"[decider] PROACTIVE_DECIDER_TIMEOUT_MS is no number ({e}): {ms} ms")
    return max(200, min(ms, 3000)) / 1000


def _under_cap() -> bool:
    """At most PROACTIVE_DECIDER_DAILY_MAX model calls a UTC day in this process: the offer route is public, and a
    flood of moments must not become a bill. Over it the rules decide, counted."""
    today = datetime.now(timezone.utc).date()
    if _day_count["day"] != today:
        _day_count["day"], _day_count["n"] = today, 0
    try:
        cap = int(flag("PROACTIVE_DECIDER_DAILY_MAX", DEFAULT_DAILY_MAX))
    except (TypeError, ValueError) as e:
        cap = DEFAULT_DAILY_MAX
        logger.warning(f"[decider] PROACTIVE_DECIDER_DAILY_MAX is no number ({e}): {cap}")
    if _day_count["n"] >= cap:
        return False
    _day_count["n"] += 1
    return True


@dataclass(frozen=True)
class Visit:
    """What the model reads: fixed words and numbers only (see the module's docstring)."""
    trigger: str
    card: Optional[str] = None
    source: str = "other"
    device: str = "unknown"
    page_type: Optional[str] = None
    route: Optional[str] = None
    has_dates: bool = False
    visible_s: int = 0
    scrolled: float = 0.0
    idle_s: int = 0
    returning: bool = False
    since_prompt_s: Optional[int] = None
    prompt_by: Optional[str] = None
    pressed: bool = False
    refused: tuple = ()
    since_press_s: Optional[int] = None
    scores: tuple = ()  # ((t, p), ...) in the order of GEN3_MOMENTS

    def as_prompt(self) -> dict:
        out: dict[str, Any] = {"moment": self.trigger, "source": self.source, "device": self.device}
        if self.card:
            out["card"] = self.card
        if self.page_type:
            out["page"] = self.page_type
        if self.route:
            out["route"] = self.route
        out["dates_known"] = self.has_dates
        out["in_view_s"] = self.visible_s
        out["scrolled_screens"] = self.scrolled
        out["idle_s"] = self.idle_s
        out["returning"] = self.returning
        if self.since_prompt_s is not None:
            out["last_prompt"] = {"by": self.prompt_by or "site", "seconds_ago": self.since_prompt_s}
        form: dict[str, Any] = {"pressed": self.pressed}
        if self.refused:
            form["refused_fields"] = list(self.refused)
        if self.since_press_s is not None:
            form["seconds_since_press"] = self.since_press_s
        out["quote_form"] = form
        out["gen3"] = {str(t): p for t, p in self.scores}
        return out


def _int(v: Any, hi: int) -> Optional[int]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if v != v or v < 0:  # NaN or negative
        return None
    return int(min(v, hi))


def clean_scores(raw: Any) -> tuple:
    """The widget's gen 3 scores ({"15": 0.21, ...}) kept to the five moments and to numbers in [0, 1]."""
    if not isinstance(raw, dict):
        return ()
    out = []
    for t in GEN3_MOMENTS:
        p = raw.get(str(t), raw.get(t))
        if isinstance(p, bool) or not isinstance(p, (int, float)) or p != p or p < 0 or p > 1:
            continue
        out.append((t, round(float(p), 4)))
    return tuple(out)


def clean_visit(raw: Any) -> dict:
    """The widget's `visit` (triggers.ts decisionProps, plus the source and the form) kept to known words and
    clamped numbers. Anything else is dropped, never a 422."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key, hi in (("visible_s", 3600), ("idle_s", 3600), ("since_prompt_s", 3600), ("since_press_s", 3600)):
        v = _int(raw.get(key), hi)
        if v is not None:
            out[key] = v
    s = raw.get("scrolled")
    if not isinstance(s, bool) and isinstance(s, (int, float)) and s == s and s >= 0:
        out["scrolled"] = round(min(float(s), 100.0), 1)
    for key in ("returning", "pressed"):
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    if raw.get("page_type") in PAGE_TYPES:
        out["page_type"] = raw["page_type"]
    if raw.get("prompt_by") in ("site", "chat"):
        out["prompt_by"] = raw["prompt_by"]
    if raw.get("source") in SOURCES:
        out["source"] = raw["source"]
    return out


def visit_from(trigger: str, card: Optional[str], visit: Optional[dict], gen3: Optional[dict], trip: Any,
               device: Optional[str], refused: Optional[list]) -> Visit:
    """The model's view of the visit, from the offer request (already validated by its model)."""
    v = visit or {}
    route = None
    has_dates = False
    if trip is not None:
        o, d = getattr(trip, "origin_code", None), getattr(trip, "destination_code", None)
        if o or d:
            route = f"{o or '?'}-{d or '?'}"
        has_dates = getattr(trip, "depart_date", None) is not None
    return Visit(
        trigger=trigger,
        card=card if trigger == GEN3 and card in GEN3_CARDS else None,
        source=v.get("source", "other"),
        device=device if device in ("phone", "computer") else "unknown",
        page_type=v.get("page_type"),
        route=route,
        has_dates=has_dates,
        visible_s=v.get("visible_s", 0),
        scrolled=v.get("scrolled", 0.0),
        idle_s=v.get("idle_s", 0),
        returning=bool(v.get("returning", False)),
        since_prompt_s=v.get("since_prompt_s"),
        prompt_by=v.get("prompt_by"),
        pressed=bool(v.get("pressed", False)),
        refused=tuple(refused or ()),
        since_press_s=v.get("since_press_s"),
        scores=clean_scores((gen3 or {}).get("scores")),
    )


@dataclass(frozen=True)
class Decision:
    """The decider's word. `by` "claude" when the model answered; "rules" when it did not, and `fail` says why
    (timeout | error | bad_output | capped): "no decision" and "crashed" are never the same answer (rule 7)."""
    action: Optional[str]
    reason: Optional[str]
    by: str
    ms: int
    fail: Optional[str] = None

    def as_answer(self, mode_now: str) -> dict:
        out: dict[str, Any] = {"mode": mode_now, "by": self.by, "ms": self.ms}
        if self.action:
            out["action"] = self.action
        if self.reason:
            out["reason"] = self.reason
        if self.fail:
            out["fail"] = self.fail
        return out


SYSTEM = """You decide when the chat on buybusinessclass.com opens by itself.

The site sells business and first class flights through human agents. The chat's card ("Want an agent to check \
private fares for this trip?") invites a visitor to talk; a visitor who answers leaves an email or a phone so an \
agent can send fares. Every interruption costs attention: a card at the wrong moment gets closed, or pulls a visitor \
away from the quote form they were about to send.

You see one visit at one moment. Answer with the decide tool: now (show the card now), wait (nothing now; you will \
be asked again at the next moment or the next gen 3 score), or never (nothing more this visit).

gen 3 is a model of the visit's behaviour. Its score is the chance that the visit leaves a contact by itself, \
scored at 0, 15, 30, 60 and 120 seconds of the visit. What we measured on this site in December 2026:
- At 0 s the score is weak. From 15 s it separates well: at 30 s, visits scored 0.20 or more left a contact 41% of \
the time, the others 7%.
- Visits scored 0.40 or more mostly leave a contact on their own (about 70%), usually through the quote form, and an \
interruption risks it: prefer never for them, and never while they work in the quote form.
- A card right after the quote form refused a send for empty contact fields came with fewer contacts (33% against \
38% without it, over 7 days): after a refused press, wait at least 30 seconds, and then only with a score under \
0.40.
- Visitors from Kayak and from Google or Bing ads are paid for (about $30 a Kayak visit). They answer the card at \
2.5 s about 4% (Kayak) and 2.5% (ads) of the time, and many leave within seconds: for them a card now is usually \
right, unless the score is 0.40 or more or they are in the quote form.
- Visits scored 0.20 to 0.40 that are reading (in view, scrolling) and have not seen a card are the ones the chat \
helps most: now.
- A score that rises between moments (for example 0.08 at 15 s, then 0.22 at 30 s) is growing interest: now. A \
score under 0.05 at 30 s or later with little scrolling: never.
- A prompt of the site or of the chat on screen in the last 20 seconds: wait.
- A returning visitor is worth a little more patience: lean to now when the score rises.
When the facts point both ways, prefer wait over now (a later moment can still open the chat), and now over never \
for a paid visitor.

The visit comes as JSON. "moment" is why you are asked now: kayak or ads (a paid visitor 2.5 s into the page), \
social, reader (25 s in view, half a screen scrolled), quote (pressed the quote form and stopped working in it), \
exit, or gen3 (a new gen 3 score arrived; "card" is the card that would show). Answer only with the decide tool."""

TOOL = {
    "name": "decide",
    "description": "Whether the chat's card opens now, waits, or never opens this visit, and why.",
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "reason": {"type": "string", "enum": list(REASONS)},
        },
        "required": ["action", "reason"],
        "additionalProperties": False,
    },
}


def parse(tool_input: Optional[dict], text: str) -> Optional[tuple[str, str]]:
    """(action, reason) from the tool's input, or from a JSON object in the text when the model wrote one instead.
    None when neither names one of the three words; an unknown reason becomes "other"."""
    data: Optional[dict] = tool_input if isinstance(tool_input, dict) else None
    if data is None and text:
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            try:
                loaded = json.loads(text[start:end + 1])
                data = loaded if isinstance(loaded, dict) else None
            except ValueError:  # noqa: silent — text that is no JSON is no answer; the caller counts bad_output
                data = None
    if not data:
        return None
    action = data.get("action")
    if action not in ACTIONS:
        return None
    reason = data.get("reason")
    return action, reason if reason in REASONS else "other"


async def decide(visit: Visit) -> Decision:
    """Ask Claude Haiku 5.5. Always answers: a Decision by "claude", or by "rules" with the reason it failed."""
    from app.ai import llm
    from config.settings import settings

    started = time.monotonic()
    fail: Optional[str] = None
    result = None

    def took() -> int:
        return int((time.monotonic() - started) * 1000)

    DECIDER_HEALTH["asked"] += 1
    if not _under_cap():
        DECIDER_HEALTH["capped"] += 1
        logger.warning("[decider] the day's cap is reached: the rules decide")
        return Decision(None, None, "rules", took(), "capped")
    try:
        result = await asyncio.wait_for(
            llm.call(
                MODEL_TASK,
                model=settings.claude_haiku_55_model,
                system=SYSTEM,
                messages=[{"role": "user", "content": json.dumps(visit.as_prompt(), separators=(",", ":"))}],
                tools=[TOOL],
                effort="low",
                max_tokens=256,
                cache_ttl="1h",
            ),
            timeout=_timeout_s(),
        )
    except asyncio.TimeoutError as e:
        fail = "timeout"
        DECIDER_HEALTH["timeout"] += 1
        logger.warning(f"[decider] no answer in {took()} ms ({type(e).__name__}): the rules decide")
    except Exception as e:
        fail = "error"
        DECIDER_HEALTH["error"] += 1
        logger.warning(f"[decider] the model failed ({type(e).__name__}): the rules decide")
    if fail:
        return Decision(None, None, "rules", took(), fail)
    parsed = parse(getattr(result, "tool_input", None), getattr(result, "text", "") or "")
    if parsed is None:
        DECIDER_HEALTH["bad_output"] += 1
        logger.warning("[decider] the answer named none of now, wait, never: the rules decide")
        return Decision(None, None, "rules", took(), "bad_output")
    action, reason = parsed
    DECIDER_HEALTH[action] += 1
    return Decision(action, reason, "claude", took())


# --- what the chat's prompt is told ---------------------------------------------------------------------------------

# The reason that opened the chat, in the words the prompt says (only the reasons a card can open with).
WHY_WORDS = {
    "warming_up": "they had been reading for a while and their interest was growing",
    "paid_fast": "they came from a paid search with a trip in mind and could leave in seconds",
    "stalled_form": "they started the quote form and stopped",
    "other": "the chat judged the moment right",
}


def gen3_band(p: Optional[float]) -> Optional[str]:
    """low | medium | high from the visit's latest gen 3 score: under 0.10, under 0.40, the rest."""
    if p is None or isinstance(p, bool) or not isinstance(p, (int, float)) or p != p or p < 0 or p > 1:
        return None
    return "low" if p < 0.10 else ("medium" if p < 0.40 else "high")


BAND_WORDS = {
    "low": "low: they were mostly browsing; keep it light and easy to answer",
    "medium": "medium: they were weighing it; one clear next step helps",
    "high": "high: they were close to sending a request; go straight to what the agent needs",
}
