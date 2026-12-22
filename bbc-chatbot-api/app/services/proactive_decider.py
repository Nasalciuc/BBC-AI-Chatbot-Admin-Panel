"""gen 3 plus Claude decide when the chat opens by itself (owner, 19 Dec 2026: "Gen3 plus modelul claude care spune
anume când chatul să înceapă discuția"; then "Fă mai avansată logica că e prea slabă").

The widget asks at each of its moments (kayak, ads, social, reader, quote) and at each new gen 3 score of the visit
from 15 s on (the "gen3" moment). Claude reads the visit as a whole and answers one of three words:

- now: the card comes now (the moment's own words; at a gen3 moment, the card that fits the visit);
- wait: nothing now, the next moment or the next score asks again;
- never: nothing more this visit (the quote form's moment may still ask: a press of the form is news).

What Claude reads (Visit.as_prompt), fixed words and numbers only:
- the moment and the visit as the widget saw it: the source, the device, the page type, the route as two airport codes,
  the seconds in view, the scroll, the idle time, the last prompt on screen, the quote form;
- gen 3's scores of the visit (the chance of a contact without the chat, at 0, 15, 30, 60 and 120 s);
- the visit's own events, in order (app.services.visit_stream: the codes of gen 3's tracker, said in words);
- what a card is worth here and whether a later one is worth more (app.services.proactive_value: measured per source
  and visit age, learnt from every card since);
- what was decided at the visit's earlier moments, and why (app.services.proactive_plan).

Two models: the gen3 moments, where no card waits on the answer, are decided by the deeper model
(PROACTIVE_DECIDER_MODEL, Sonnet 5.5 by default, within PROACTIVE_DECIDER_DEEP_TIMEOUT_MS); the card moments, where the
card waits, by the fast one (PROACTIVE_DECIDER_FAST_MODEL, Haiku 5.5, within PROACTIVE_DECIDER_TIMEOUT_MS). Claude also
says whether the call was close: a close call between now and wait is tried both ways (proactive_value.draw_now,
Thompson sampling on the cells' measured chances) while PROACTIVE_DECIDER_EXPLORE is on, so the system learns which
moment is better instead of guessing the same way every time. A visit that already left a contact gets no card and no
call (by "guard"); a visit Claude said never to stays so for its other moments (by "plan").

PROACTIVE_DECIDER (flag): "off" (the default: today's rules; a gen3 moment is answered "no", and the widget stops
asking it), "shadow" (the rules answer exactly as while off, a gen3 moment shows nothing, and Claude is asked
afterwards, in the background: its word is logged beside what the rules did and counted in /health, and nothing the
visitor gets waits for it or changes with it) or "on" (Claude's word decides). Nobody waits on a shadow ask, so it is
given longer than its moment would get in "on" (PROACTIVE_DECIDER_SHADOW_WAIT_MS): its answer says how long the model
really takes, and whether it would have come in time in "on" (fit or late, counted per model). A late word is logged
and counted, and the visit's plan keeps what "on" would have kept: the rules' step. While "off" nothing of the decider
runs: no cell counted, no plan kept, no line in the chat's prompt. No answer within the timeout, an error, an answer
that is none of the three words, or the day's cap reached: the rules decide, as today, and /health counts it (rule 2:
a decision nobody made is counted). A call our wait cut off is recorded in the ledger at most what it can cost, so the
decider's own dollar cap counts it. Only a moment whose card could come is decided (switched on, not an ads search
that names no place, not the early Kayak side after it closed, from a widget that says the visit): any other is the
rules', neither held for an agent nor exposed to the test. The step decided is kept in the visit's plan in the
background: no answer waits for that write.

Nothing the visitor typed and nothing the address carries goes in, so nothing on the page can steer the answer; and
the answer is one of three words, a reason of a fixed list and sure/close, so nothing the model writes reaches the
visitor.

Test 1 (form_left), the row asked after a card and the recovery row are tests of their own: their arms decide them.

Measured against the rules (owner, 19 Dec 2026): while "on", PROACTIVE_DECIDER_PERCENT (100 by default) is the share of
visitors Claude decides for; the others keep today's rules, with no gen3 moment and no call (arm_for). Below 100 it is
a test (app.ab.registry "proactive_decider", rules against claude, on contacts): both sides are recorded at their first
weighed moment (exposed), so the gain is read over the same crowd whatever the traffic does. Shadow asks for everyone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Optional

from app.flags import flag
from app.services import proactive_value, visit_stream

logger = logging.getLogger(__name__)

MODES = ("off", "shadow", "on")
ACTIONS = ("now", "wait", "never")
CONFIDENCE = ("sure", "close")
# The moments the decider is asked about. Not "note" (the visitor tapped it: no decision to make), not "form_left"
# and not the rows of the running tests (their arms decide them).
DECIDED_TRIGGERS = ("kayak", "ads", "social", "reader", "quote", "exit", "gen3")
GEN3 = "gen3"
QUOTE = "quote"
# The cards a gen3 moment may show: the one that fits the visit, as the widget names it.
GEN3_CARDS = ("kayak", "ads", "reader")
GEN3_MOMENTS = (0, 15, 30, 60, 120)
# The answers' arms, apart from the cards' own.
GEN3_OFF = "gen3_off"            # the decider is off: the widget stops asking gen3 moments this visit
DECIDER_WAIT = "decider_wait"    # nothing now; the moment goes back, the next score asks again
DECIDER_NEVER = "decider_never"  # nothing more this visit
DECIDER_SHADOW = "decider_shadow"  # shadow mode at a gen3 moment: asked and logged, never shown
# Who decided: Claude; the bandit on a close call Claude flagged; the visit's plan (Claude's never earlier); the guard
# (a contact already left); the rules (no word from Claude).
DECIDED_BY = ("claude", "bandit", "plan", "guard", "rules")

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
    "leaving_soon",      # signs the visit is ending: if the card is worth it at all, now
    "better_later",      # a later moment is worth more and the visitor shows no sign of leaving
    "high_intent",       # choosing a trip (prices, routes, the form's trip fields) without asking yet
    "already_contacted",  # the visit already left a contact (the guard)
    "other",
)

SOURCES = ("kayak", "google_ads", "bing_ads", "ads", "social", "direct", "other")
PAGE_TYPES = (
    "home", "route", "destination", "origin", "airline", "deals", "search",
    "flight", "quote", "thank_you", "blog", "about", "legal", "other",
)

MODEL_TASK = "proactive_decide"
DEFAULT_TIMEOUT_MS = 1500
DEFAULT_DEEP_TIMEOUT_MS = 6000
# The most a gen3 moment's wait may be set to: the widget gives the whole answer GEN3_OFFER_TIMEOUT_MS (9 s, bbc-widget
# gen3.ts), and the plan's read, the agent-first test's and the visitor's connection come on top of the model's wait.
MAX_DEEP_TIMEOUT_MS = 6500
# A gen3 moment's whole answer, on the server: the widget waits GEN3_OFFER_TIMEOUT_MS (9 s) and the visitor's connection
# takes the rest. The model gets what is left of it after the plan's read, less GEN3_AFTER_S for the agent-first hold.
GEN3_ANSWER_S = 8.0
GEN3_AFTER_S = 1.0
# A card's moment while "on": the widget waits OFFER_TIMEOUT_MS (3.5 s) for the whole answer; the server keeps its part
# within CARD_ANSWER_S (the agent-first hold, the plan's read and the fast model), the rest is the visitor's connection.
CARD_ANSWER_S = 2.0
# A shadow ask's own wait (owner, 20 Dec 2026: the fast model answered none of the first card moments within 1.5 s, and
# a wait of "on" tells only that it did not fit, not how long it takes). Never less than the moment's wait in "on".
DEFAULT_SHADOW_WAIT_MS = 10000
MAX_SHADOW_WAIT_MS = 20000
MAX_TOKENS = 512
DEFAULT_DAILY_MAX = 8000
DEFAULT_DAILY_USD = 15.0
DEFAULT_IP_DAILY_MAX = 60
# The models by their flag's word; the deep one decides the gen3 moments, the fast one the card moments.
MODEL_WORDS = ("haiku", "sonnet", "opus")
DEFAULT_DEEP_MODEL = "sonnet"
DEFAULT_FAST_MODEL = "haiku"

# /health ("proactive" → "decider"): what was asked and what came back, and every decision the rules made instead.
DECIDER_HEALTH: dict = {
    "asked": 0,
    "now": 0, "wait": 0, "never": 0,
    # The rules decided instead (rule 2), each apart: no answer in time, an error, an answer that is not one of the
    # three words, the day's cap reached.
    "timeout": 0, "error": 0, "bad_output": 0, "capped": 0,
    # gen3 moments asked while the decider is off (answered GEN3_OFF), and shadow answers given.
    "gen3_off": 0, "shadow": 0,
    # The decisions kept in their table (app.services.proactive_decisions): rows written, rows not written, rows met
    # while the table does not exist yet (migration 061), rows dropped because too many were waiting.
    "logged": 0, "log_failed": 0, "log_no_table": 0, "log_dropped": 0,
    # Decided without a call: a contact already left (guard), a never earlier in the visit (plan).
    "guard": 0, "plan_never": 0,
    # Which model was asked; the close calls tried by the bandit, and those where its draw went the other way.
    "deep": 0, "fast": 0, "explored": 0, "flipped": 0,
    # Moments of the test's rules side while "on" (PROACTIVE_DECIDER_PERCENT below 100): decided as today, no call.
    "rules_side": 0,
    # One address past its own day's share of calls (the rules decided); shadow asks not started (too many at once).
    "ip_capped": 0, "shadow_skipped": 0,
    # Work apart from the model's call that failed (each logged): a shadow ask, a shown card's count and keeping, a
    # decided step's keeping, and the route's own decision step (the moment then went on as if no word had come).
    "shadow_failed": 0, "card_not_kept": 0, "step_not_kept": 0, "route_failed": 0,
    # The agent-first hold past its share of a gen3 answer's time (the card came as usual, counted).
    "gen3_hold_slow": 0,
    # In the shadow, Claude's word beside what the rules did at the same moment: `showed` (the rules showed a card) or
    # `held` (they showed none, a gen3 moment included), then now, wait, never, or none (no word: failed or capped).
    **{f"shadow_{did}_{said}": 0 for did in ("showed", "held") for said in ("now", "wait", "never", "none")},
    # The shadow's asks by whether the answer would have come within the moment's wait in "on" (fit), or not (late:
    # answered after it, or not even within the shadow's own wait), per model (fast: the card moments, deep: gen3).
    **{f"shadow_{came}_{kind}": 0 for came in ("fit", "late") for kind in ("fast", "deep")},
    # Shadow asks started while an earlier one of the same visit was still out: their prompt may lack its step.
    "shadow_overlap": 0,
}

_day_count: dict = {"day": None, "n": 0, "warned": None}


def mode() -> str:
    """off | shadow | on (PROACTIVE_DECIDER); anything else is off."""
    raw = str(flag("PROACTIVE_DECIDER", "off") or "off").strip().lower()
    return raw if raw in MODES else "off"


EXPERIMENT = "proactive_decider"
RULES_SIDE = "rules"
CLAUDE_SIDE = "claude"
DEFAULT_PERCENT = 100


def arm_for(visitor_id: Optional[str]) -> str:
    """"claude" or "rules", stable per visitor (sha256 bucket, salted apart from every other test): whose word decides
    this visitor's moments while the decider is "on". No visitor id: the rules, nothing to keep stable. A share that
    does not read keeps the default (flag() logs it), and the registry shows the test as not running."""
    from app.experiments import in_arm
    if not visitor_id:
        return RULES_SIDE
    percent = int(flag("PROACTIVE_DECIDER_PERCENT", DEFAULT_PERCENT) or 0)
    return CLAUDE_SIDE if in_arm(EXPERIMENT, visitor_id, percent) else RULES_SIDE


def on_claudes_side(visitor_id: Optional[str]) -> bool:
    """Claude's word decides this visitor's moments now: the decider is "on", the visitor sees cards, and is on
    Claude's side of the test against the rules."""
    from app.services import proactive
    return (
        mode() == "on" and proactive.enabled() and proactive.arm_for(visitor_id) == "proactive"
        and arm_for(visitor_id) == CLAUDE_SIDE
    )


def chat_words(meta: dict, visitor_id: Optional[str]) -> dict:
    """What the widget sent for the chat's prompt (gen 3's band, why the chat opened) is kept only for a visitor whose
    moments Claude decides. Off, in the shadow and on the rules' side neither reaches the chat's metadata: the chat
    there is today's, so the two sides of the test differ by the decider alone. Changes `meta` and returns it."""
    if isinstance(meta, dict) and ("gen3_band" in meta or "opened_why" in meta) and not on_claudes_side(visitor_id):
        meta.pop("gen3_band", None)
        meta.pop("opened_why", None)
    return meta


def exposed(visitor_id: Optional[str], side: str, site: Optional[str], trigger: Optional[str]) -> None:
    """The visitor met its side of the test now (app.ab.exposure): both sides alike, at a weighed moment, before either
    is decided. Nothing is recorded while the test does not run (a share of 0 or 100, or the decider not "on")."""
    from app.ab import exposure
    exposure.record(EXPERIMENT, visitor_id, side, site=site, context=trigger)


def _ms_flag(switch: str, default: int, lo: int, hi: int) -> float:
    try:
        ms = int(flag(switch, default))
    except (TypeError, ValueError) as e:
        ms = default
        logger.warning(f"[decider] {switch} is no number ({e}): {ms} ms")
    return max(lo, min(ms, hi)) / 1000


def _timeout_s() -> float:
    """The card moments' wait for the fast model (the card waits on it)."""
    return _ms_flag("PROACTIVE_DECIDER_TIMEOUT_MS", DEFAULT_TIMEOUT_MS, 200, 2000)


def _deep_timeout_s() -> float:
    """The gen3 moments' wait for the deep model (no card waits on it; the widget waits longer for these)."""
    return _ms_flag("PROACTIVE_DECIDER_DEEP_TIMEOUT_MS", DEFAULT_DEEP_TIMEOUT_MS, 1000, MAX_DEEP_TIMEOUT_MS)


def _wait_s(deep: bool, within_s: Optional[float]) -> float:
    """The model's wait: its flag's, within what is left of the answer's own time when there is such a limit (0.5 s
    at least, and never past the flag's: CodeRabbit)."""
    wait = _deep_timeout_s() if deep else _timeout_s()
    if within_s is None or within_s != within_s:
        return wait
    return min(wait, max(0.5, within_s))


def _shadow_wait_s(deep: bool) -> float:
    """A shadow ask's wait: PROACTIVE_DECIDER_SHADOW_WAIT_MS, and never less than the moment's own wait in "on" (its
    flag's), so the shadow sees the model's answer past what "on" allows."""
    own = _ms_flag("PROACTIVE_DECIDER_SHADOW_WAIT_MS", DEFAULT_SHADOW_WAIT_MS, 1000, MAX_SHADOW_WAIT_MS)
    return max(own, _wait_s(deep, None))


def _model_word(deep: bool) -> str:
    switch, default = ("PROACTIVE_DECIDER_MODEL", DEFAULT_DEEP_MODEL) if deep else (
        "PROACTIVE_DECIDER_FAST_MODEL", DEFAULT_FAST_MODEL)
    word = str(flag(switch, default) or default).strip().lower()
    if word not in MODEL_WORDS:
        logger.warning(f"[decider] {switch} is no model of {MODEL_WORDS}: {default}")
        return default
    return word


def _model_id(word: str) -> str:
    from config.settings import settings

    return {
        "haiku": settings.claude_haiku_55_model,
        "sonnet": settings.claude_sonnet_55_model,
        "opus": settings.claude_opus_55_model,
    }[word]


def explore_on() -> bool:
    """Close calls tried both ways (PROACTIVE_DECIDER_EXPLORE: on by default; "off" follows Claude's word always)."""
    return str(flag("PROACTIVE_DECIDER_EXPLORE", "on")).strip().lower() not in ("off", "false", "0", "no")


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
    # ... and at most PROACTIVE_DECIDER_DAILY_USD of its own: this task's spend is kept outside the chat's daily budget
    # (app.ai.ledger.OUTSIDE_CHAT_BUDGET), so a flood here can never downshift or template the chat's replies.
    from app.ai import ledger
    try:
        usd = float(flag("PROACTIVE_DECIDER_DAILY_USD", DEFAULT_DAILY_USD))
    except (TypeError, ValueError) as e:
        usd = DEFAULT_DAILY_USD
        logger.warning(f"[decider] PROACTIVE_DECIDER_DAILY_USD is no number ({e}): {usd}")
    if ledger.task_cost_today(MODEL_TASK) >= usd:
        return False
    _day_count["n"] += 1
    return True


_ip_count: dict = {"day": None, "n": {}}
_IP_COUNT_MAX = 50_000


def _ip_under_cap(ip_key: Optional[str]) -> bool:
    """At most PROACTIVE_DECIDER_IP_DAILY_MAX model calls a UTC day for one address (given hashed): the route's own
    limit lets one address ask hundreds of times a day, and a few dozen addresses would spend the day's cap for
    everyone. Over it the rules decide for that address, counted. No address, or more addresses than the table
    holds: not counted here (the day's caps still hold)."""
    if not ip_key:
        return True
    today = datetime.now(timezone.utc).date()
    if _ip_count["day"] != today:
        _ip_count["day"], _ip_count["n"] = today, {}
    try:
        cap = int(flag("PROACTIVE_DECIDER_IP_DAILY_MAX", DEFAULT_IP_DAILY_MAX))
    except (TypeError, ValueError) as e:
        cap = DEFAULT_IP_DAILY_MAX
        logger.warning(f"[decider] PROACTIVE_DECIDER_IP_DAILY_MAX is no number ({e}): {cap}")
    seen = _ip_count["n"].get(ip_key)
    if seen is None and len(_ip_count["n"]) >= _IP_COUNT_MAX:
        return True
    if (seen or 0) >= cap:
        return False
    _ip_count["n"][ip_key] = (seen or 0) + 1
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
    age_s: Optional[int] = None  # the visit's age by gen 3's tracker (its first event), when the page has it
    stream: tuple = ()  # ((code, second), ...): visit_stream.clean
    value: Optional[proactive_value.Value] = None
    earlier: tuple = ()  # the visit's earlier steps (proactive_plan)

    def as_prompt(self) -> dict:
        out: dict[str, Any] = {"moment": self.trigger, "source": self.source, "device": self.device}
        if self.card:
            out["card"] = self.card
        if self.page_type:
            out["page"] = self.page_type
        if self.route:
            out["route"] = self.route
        out["dates_known"] = self.has_dates
        if self.age_s is not None:
            out["visit_age_s"] = self.age_s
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
        # A later gen3 moment asks only when the visit is scored (the visitor's consent) and its last score is to come.
        out["gen3_moments_coming"] = bool(self.scores) and self.scores[-1][0] < GEN3_MOMENTS[-1]
        if self.stream:
            out["events_summary"] = visit_stream.summary(self.stream)
            out["events"] = visit_stream.lines(self.stream)
        if self.value is not None:
            out["value"] = self.value.as_prompt()
        if self.earlier:
            out["earlier"] = [
                {k: v for k, v in (("moment", s.get("moment")), ("at_visit_age_s", s.get("age_s")),
                                   ("said", s.get("action")), ("why", s.get("reason")), ("by", s.get("by")))
                 if v is not None}
                for s in self.earlier
            ]
        return out

    def latest_score(self) -> Optional[float]:
        return self.scores[-1][1] if self.scores else None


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
    """The widget's `visit` (triggers.ts decisionProps, plus the source, the form and the visit's age) kept to known
    words and clamped numbers. Anything else is dropped, never a 422."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key, hi in (("visible_s", 3600), ("idle_s", 3600), ("since_prompt_s", 3600), ("since_press_s", 3600),
                    ("age_s", 7200)):
        v = _int(raw.get(key), hi)
        if v is not None:
            out[key] = v
    s = raw.get("scrolled")
    if not isinstance(s, bool) and isinstance(s, (int, float)) and s == s and s >= 0:
        # The least first: an integer of hundreds of digits is no float (OverflowError, a 500).
        out["scrolled"] = round(float(min(s, 100)), 1)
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


def value_cell(trigger: str, visit: Optional[dict]) -> Optional[str]:
    """The value cell of a moment (proactive_value.cell): its source group, or the quote form's, and the visit's age
    (gen 3's when the page gave it, else the seconds in view). None for a widget that sent no visit."""
    if not visit:
        return None
    age = visit.get("age_s", visit.get("visible_s"))
    return proactive_value.cell(visit.get("source"), age, quote=trigger == QUOTE)


def visit_from(trigger: str, card: Optional[str], visit: Optional[dict], gen3: Optional[dict], trip: Any,
               device: Optional[str], refused: Optional[list], stream: Any = None,
               plan: Optional[dict] = None) -> Visit:
    """The model's view of the visit, from the offer request (already validated by its model), the visit's codes and
    its plan so far."""
    v = visit or {}
    route = None
    has_dates = False
    if trip is not None:
        o, d = getattr(trip, "origin_code", None), getattr(trip, "destination_code", None)
        if o or d:
            route = f"{o or '?'}-{d or '?'}"
        has_dates = getattr(trip, "depart_date", None) is not None
    scores = clean_scores((gen3 or {}).get("scores"))
    here = value_cell(trigger, v) if v else None
    own = scores[-1][1] if scores else None
    value = proactive_value.estimate(here, own, v.get("source")) if here else None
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
        scores=scores,
        age_s=v.get("age_s"),
        stream=stream if isinstance(stream, tuple) else visit_stream.clean(stream),
        value=value,
        earlier=tuple((plan or {}).get("steps", ())),
    )


@dataclass(frozen=True)
class Decision:
    """The decider's word. `by` "claude" when the model answered; "bandit" when Claude called it close and the draw
    decided; "plan" or "guard" when no call was needed; "rules" when the model did not answer, and `fail` says why
    (timeout | error | bad_output | capped): "no decision" and "crashed" are never the same answer (rule 7)."""
    action: Optional[str]
    reason: Optional[str]
    by: str
    ms: int
    fail: Optional[str] = None
    model: Optional[str] = None       # haiku | sonnet | opus, when one was asked
    confidence: Optional[str] = None  # sure | close, Claude's own
    claude_action: Optional[str] = None  # Claude's word when the bandit decided
    cell: Optional[str] = None
    value_now: Optional[float] = None
    value_wait: Optional[float] = None
    stream_n: int = 0
    # A shadow ask's: the moment's wait in "on" (ms), and whether the model's answer came after it (or not at all).
    budget_ms: Optional[int] = None
    late: bool = False

    def as_in_on(self) -> "Decision":
        """The decision "on" would have had: a late word is the rules' (no answer in time)."""
        if not self.late:
            return self
        return replace(self, action=None, reason=None, by="rules", fail="timeout", confidence=None,
                       claude_action=None)

    def as_answer(self, mode_now: str) -> dict:
        out: dict[str, Any] = {"mode": mode_now, "by": self.by, "ms": self.ms}
        for key in ("action", "reason", "fail", "model", "confidence", "claude_action", "cell"):
            val = getattr(self, key)
            if val:
                out[key] = val
        if self.value_now is not None:
            out["value_now"] = round(self.value_now, 4)
        if self.value_wait is not None:
            out["value_wait"] = round(self.value_wait, 4)
        if self.stream_n:
            out["stream_n"] = self.stream_n
        return out

    def as_step(self, trigger: str, visit: Visit) -> dict:
        """What the visit's plan keeps of this decision (proactive_plan.note_step)."""
        step: dict[str, Any] = {"moment": trigger, "by": self.by, "at": int(time.time())}
        if visit.age_s is not None or visit.visible_s:
            step["age_s"] = visit.age_s if visit.age_s is not None else visit.visible_s
        if visit.scores:
            step["t"] = visit.scores[-1][0]
        if self.action:
            step["action"] = self.action
        if self.reason:
            step["reason"] = self.reason
        return step


SYSTEM = """You decide when the chat on buybusinessclass.com opens by itself, for one visit at one moment.

The site sells business and first class flights through human agents. The chat's card invites a visitor to talk \
("Want an agent to check private fares for this trip?"); a visitor who answers leaves an email or a phone so an agent \
can send fares. A visit gets ONE card: shown now, it is the visit's only one, and a visitor who closes it gets none \
for 24 hours. Waiting can bring a better moment, or lose the visitor: of the visits still here at one moment, a \
quarter or more are gone by the next.

Answer with the decide tool:
- action: now (the card now); wait (nothing now: you are asked again at the visit's next moment or next gen 3 \
score); never (nothing more this visit; only a press of the quote form may still ask).
- reason: the one that weighed most.
- confidence: sure; or close when now and wait are worth about the same. A close call is tried both ways by the \
system, so it learns which moment is better: say close honestly, never to avoid deciding.

The visit comes as JSON:
- moment: why you are asked now. kayak or ads: a paid visitor 2.5 s in view. social: a Meta ad's visitor at the \
reading moment. reader: 25 s in view and half a screen scrolled (12 s on some pages). quote: pressed the quote form \
and stopped working in it. exit: the pointer left the page. gen3: a new gen 3 score arrived ("card" is the card that \
would show).
- the visit as the page saw it: source, device, page type, route (airport codes), whether dates are known, its age \
(visit_age_s), seconds in view, screens scrolled, idle seconds, a returning visitor, the last prompt on screen, the \
quote form (pressed, the fields it refused, seconds since the press).
- gen3: the contact model's scores at 0, 15, 30, 60 and 120 s of the visit: the chance the visit leaves a contact \
WITHOUT the chat. From 15 s it separates well; at 0 s it is weak. gen3_moments_coming false: no gen 3 moment will ask \
again (the visit is not scored, or its last score came), so after a wait only the reading moment or the quote form \
may still ask: weigh a wait as a likely never.
- events: what the visitor did, in order, with the second of the visit: pages, clicks, the quote form's fields, prices \
seen, the chat's cards. The newest come last. A line in capitals is a contact already left. events_summary counts them.
- value: what a card was worth in visits like this one (the same source group and visit age), per 100 visits, \
measured on this site and updated from every card since: chat contacts per 100 cards now; how many of 100 are still \
here at the next age; chat contacts per 100 cards then; the gain if the card comes now and the gain if you wait \
(both net of the contacts gen 3 expects without the chat). They are averages: the events and the scores tell you how \
this visit differs from them.
- earlier: what was decided at this visit's earlier moments and why. Keep one line of thought; change it when the \
visit gives you a reason (a new score, the quote form, signs of leaving).

What we measured on this site (November and December 2026):
- A Kayak card under 10 s of the visit brought a chat contact 2.5% of the time, at 10-20 s 4.2%, at 20-40 s 4.3%; 79% \
of the Kayak visits here at 7 s are still here at 15 s. Kayak visits are paid, about $30 each.
- An ads card (Google, Bing) under 10 s brought 1.2%, at 10-20 s 0.3%, at 40-90 s 4.6%: ad visitors rarely answer a \
card in their first seconds; one who has stayed and read does.
- A card at the quote form (pressed, then stopped) brought 8% at 20-40 s of the visit, 14% at 40-90 s, 17% later.
- Visits scored 0.40 or more mostly leave a contact on their own (about 6 in 10), usually through the quote form, and \
an interruption risks it: prefer never for them, and never while they are working in the quote form.
- At 30 s, visits scored 0.20 or more left a contact 41% of the time, the others 7%. A score rising between moments \
(0.08 at 15 s, then 0.22 at 30 s) is growing interest. A score under 0.05 at 30 s or later with little in the events: \
never.
- Right after the quote form refused a send, a card came with fewer contacts (33% against 38% without it): after a \
refused press wait at least 30 seconds; then the card helps those scored under 0.40.
- A prompt of the site or of the chat on screen in the last 20 seconds: wait.

How to weigh it:
- Signs of leaving (a long idle, a page left with no page after it, a falling score, nothing in the events for a \
while): if the card is worth showing at all, now beats later (leaving_soon).
- Signs of choosing a trip without asking (prices seen, several route pages, the route or the dates in the quote form, \
no contact field touched): the card helps (high_intent), unless gen 3 says they will ask on their own.
- The email, phone or name field touched, then nothing: they hesitate at the contact step, and the chat is the \
easier way (stalled_form), once no prompt is on screen.
- A card of the chat closed earlier in the visit: never.
- The gain if you wait clearly above the gain now, with no sign of leaving: wait (better_later). Clearly below: \
now. In between: decide, and say close.
- Prefer wait over never: a later moment can still open the chat. Never is for visits that will not answer, or that do \
not need the chat."""

TOOL = {
    "name": "decide",
    "description": "Whether the chat's card opens now, waits, or never opens this visit; why; and whether it was a "
                   "close call between now and wait.",
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "reason": {"type": "string", "enum": list(REASONS)},
            "confidence": {"type": "string", "enum": list(CONFIDENCE)},
        },
        "required": ["action", "reason", "confidence"],
        "additionalProperties": False,
    },
}


def parse(tool_input: Optional[dict], text: str) -> Optional[tuple[str, str, str]]:
    """(action, reason, confidence) from the tool's input, or from a JSON object in the text when the model wrote one
    instead. None when neither names one of the three words; an unknown reason becomes "other", an unknown or missing
    confidence "sure" (the word stands, and is not tried the other way)."""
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
    confidence = data.get("confidence")
    return action, reason if reason in REASONS else "other", confidence if confidence in CONFIDENCE else "sure"


def _with_value(visit: Visit, **kw: Any) -> dict:
    """The value cell's numbers and the events counted, for every Decision of this visit."""
    if visit.value is not None:
        kw.update(cell=visit.value.cell, value_now=visit.value.value_now, value_wait=visit.value.value_wait)
    kw["stream_n"] = len(visit.stream)
    return kw


async def decide(visit: Visit, deep: bool = False, ip_key: Optional[str] = None,
                 within_s: Optional[float] = None, shadow: bool = False) -> Decision:
    """Ask Claude (the deep model for a gen3 moment, the fast one otherwise). Always answers: a Decision by "claude",
    "bandit", "plan" or "guard", or by "rules" with the reason the model failed. `within_s`: what is left of the
    answer's own time (a gen3 moment's: the widget waits for it), which the model's wait never passes (0.5 s at
    least). `shadow`: nobody waits on the answer, so the model gets the shadow's longer wait, and the Decision says
    the moment's wait in "on" (budget_ms) and whether the answer came after it (late)."""
    from app.ai import llm

    started = time.monotonic()
    fail: Optional[str] = None
    result = None
    budget_s = _wait_s(deep, within_s)  # the moment's wait in "on"
    wait_s = _shadow_wait_s(deep) if shadow else budget_s
    late = False
    call_s = 0.0  # the model's own time, from the ask to its answer (or the wait's end), unrounded

    def took() -> int:
        return int((time.monotonic() - started) * 1000)

    # No call needed: the visit already left a contact (no card can help), or Claude said never earlier in the visit
    # (a press of the quote form is news: that moment is asked again).
    if visit_stream.contact_made(visit.stream):
        DECIDER_HEALTH["guard"] += 1
        return Decision("never", "already_contacted", "guard", took(), **_with_value(visit))
    never = next((s for s in reversed(visit.earlier) if s.get("action") == "never"), None)
    if never is not None and visit.trigger != QUOTE:
        DECIDER_HEALTH["plan_never"] += 1
        reason = never.get("reason") if never.get("reason") in REASONS else "other"
        return Decision("never", reason, "plan", took(), **_with_value(visit))

    DECIDER_HEALTH["asked"] += 1
    if not _ip_under_cap(ip_key):
        DECIDER_HEALTH["ip_capped"] += 1
        return Decision(None, None, "rules", took(), "capped", **_with_value(visit))
    if not _under_cap():
        DECIDER_HEALTH["capped"] += 1
        if _day_count["warned"] != _day_count["day"]:  # said once a day: every moment past it would say it again
            _day_count["warned"] = _day_count["day"]
            logger.warning("[decider] the day's cap is reached: the rules decide until the day ends")
        return Decision(None, None, "rules", took(), "capped", **_with_value(visit))
    word = _model_word(deep)
    DECIDER_HEALTH["deep" if deep else "fast"] += 1
    content = json.dumps(visit.as_prompt(), separators=(",", ":"))
    asked_at = time.monotonic()
    try:
        result = await asyncio.wait_for(
            llm.call(
                MODEL_TASK,
                model=_model_id(word),
                system=SYSTEM,
                messages=[{"role": "user", "content": content}],
                tools=[TOOL],
                effort="low",
                max_tokens=MAX_TOKENS,
                cache_ttl="1h",
            ),
            timeout=wait_s,
        )
    except asyncio.TimeoutError as e:
        fail = "timeout"
        late = shadow  # not even within the shadow's own wait, so past the moment's in "on"
        DECIDER_HEALTH["timeout"] += 1
        _record_cut_off(_model_id(word), content, took())
        logger.warning(f"[decider] no answer from {word} in {took()} ms ({type(e).__name__}): the rules decide")
    except Exception as e:
        fail = "error"
        DECIDER_HEALTH["error"] += 1
        logger.warning(f"[decider] the model ({word}) failed ({type(e).__name__}): the rules decide")
    call_s = time.monotonic() - asked_at
    timing: dict[str, Any] = {"budget_ms": int(budget_s * 1000)} if shadow else {}
    if fail:
        return Decision(None, None, "rules", took(), fail, model=word, late=late, **timing, **_with_value(visit))
    parsed = parse(getattr(result, "tool_input", None), getattr(result, "text", "") or "")
    if parsed is None:
        DECIDER_HEALTH["bad_output"] += 1
        logger.warning("[decider] the answer named none of now, wait, never: the rules decide")
        return Decision(None, None, "rules", took(), "bad_output", model=word, **timing, **_with_value(visit))
    # In the shadow, an answer after the moment's wait in "on" would have been no answer there.
    late = shadow and call_s > budget_s  # unrounded: 1500.7 ms is past a 1500 ms wait (CodeRabbit)
    action, reason, confidence = parsed
    by, claude_action = "claude", None
    if confidence == "close" and action in ("now", "wait") and visit.value is not None and explore_on():
        # A close call is tried both ways (proactive_value.draw_now): the system learns which moment is better.
        DECIDER_HEALTH["explored"] += 1
        drawn = "now" if proactive_value.draw_now(visit.value) else "wait"
        if drawn != action:
            DECIDER_HEALTH["flipped"] += 1
        by, claude_action, action = "bandit", action, drawn
    DECIDER_HEALTH[action] += 1
    return Decision(action, reason, by, took(), model=word, confidence=confidence, claude_action=claude_action,
                    late=late, **timing, **_with_value(visit))


def _record_cut_off(model: str, content: str, ms: int) -> None:
    """A call our own wait cut off leaves no row of its own (app.ai.llm.call is cancelled before it records), and
    Anthropic may bill it all the same. It is recorded here at most what it can cost (the whole prompt at the one-hour
    cache-write rate, the dearest way its input bills, and MAX_TOKENS of output), as a "timeout": the task's day total,
    and so the PROACTIVE_DECIDER_DAILY_USD cap, counts it."""
    from app.ai import ledger
    from app.ai.prices import rates_for

    tokens = (len(SYSTEM) + len(json.dumps(TOOL)) + len(content)) // 3 + 1
    rates, _ = rates_for(model, tokens)
    cost = tokens * rates["cache_write_1h"] + MAX_TOKENS * rates["output"]
    ledger.record_ai_call(task=MODEL_TASK, model=model, cost=cost, latency_ms=ms, status="timeout")


# --- in the background: the shadow's word, the step kept, and the card shown -----------------------------------------

# Work no answer waits for. Kept until done (a task nobody holds may be collected mid-run). The shadow asks are bounded:
# past _SHADOW_MAX of them at once another is not started (counted), so a flood of moments cannot pile up model calls.
_BACKGROUND: set = set()
_SHADOW: set = set()
_SHADOW_MAX = 20
# {visitor: shadow asks of the visit out now} (at most _SHADOW_MAX entries: one per ask running).
_SHADOW_ASKING: dict = {}


def _in_background(coro, group: Optional[set] = None) -> bool:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError as e:  # noqa: silent — no loop to run it on (a script, a test): closed, said by the False
        coro.close()
        logger.debug(f"[decider] no loop for background work ({e})")
        return False
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    if group is not None:
        group.add(task)
        task.add_done_callback(group.discard)
    return True


def shadow_soon(visitor_id: Optional[str], trigger: str, visit_with: Any, *, deep: bool, shown: bool,
                ip_key: Optional[str] = None, left_s: Optional[float] = None,
                session_id: Any = None, site: Optional[str] = None) -> bool:
    """Shadow mode: the moment's answer has gone (the rules', or "nothing" at a gen3 moment); Claude is asked now, in
    the background, and its word is logged beside what the rules did. Nothing the visitor gets depends on it or waits
    for it. `visit_with`: the visit from its plan (the route's own builder). `left_s`: what "on" would have left of
    the answer's own time at this point, before the plan's read (the route's _card_left or _gen3_left): the shadow's
    word is measured against the wait "on" would have given the model (CodeRabbit). False when not started.

    The shadow waits longer than "on", so a visit's next moment may start before this one's step is kept: its prompt
    then lacks the step (and a never in it) that "on" would have kept by then. Such an ask is counted (shadow_overlap)
    and logged (overlap=yes), not serialized: one visit's asks waiting on each other would hold the shadow's slots
    for the full wait (CodeRabbit)."""
    from app.services import proactive_decisions, proactive_plan

    if len(_SHADOW) >= _SHADOW_MAX:
        DECIDER_HEALTH["shadow_skipped"] += 1
        return False

    async def run() -> None:
        overlap = bool(visitor_id) and _SHADOW_ASKING.get(visitor_id, 0) > 0
        if visitor_id:
            _SHADOW_ASKING[visitor_id] = _SHADOW_ASKING.get(visitor_id, 0) + 1
        if overlap:
            DECIDER_HEALTH["shadow_overlap"] += 1
        try:
            proactive_value.refresh_soon()
            read_at = time.monotonic()
            visit = visit_with(await proactive_plan.read(visitor_id))
            within = None if left_s is None else left_s - (time.monotonic() - read_at)
            word = await decide(visit, deep=deep, ip_key=ip_key, within_s=within, shadow=True)
            # The plan keeps what "on" would have kept: a late word is no word there, and the visit's next moments
            # would not have read it.
            await proactive_plan.note_step(visitor_id, word.as_in_on().as_step(trigger, visit))
            # The word as Claude said it, beside what the rules did, in its table (proactive_decisions; off at merge):
            # a late word is kept with `late`, so the row says both.
            proactive_decisions.log_soon(proactive_decisions.row_of(
                visitor_id, session_id, site, "shadow", trigger, visit, word, rules_showed=shown))
            DECIDER_HEALTH[f"shadow_{'showed' if shown else 'held'}_{word.action or 'none'}"] += 1
            # Would it have come in time in "on": an answer within the moment's wait (fit), or after it or never
            # (late). Other failures (an error, a bad answer, a cap) and the words without a call say nothing of it.
            fit = "-"
            if word.budget_ms is not None and (word.late or word.by in ("claude", "bandit")):
                fit = "no" if word.late else "yes"
                DECIDER_HEALTH[f"shadow_{'late' if word.late else 'fit'}_{'deep' if deep else 'fast'}"] += 1
            logger.info(
                f"[decider] shadow moment={trigger} cell={word.cell or '-'} rules_showed={'yes' if shown else 'no'} "
                f"said={word.action or '-'} why={word.reason or '-'} by={word.by} fail={word.fail or '-'} "
                f"model={word.model or '-'} ms={word.ms} fit={fit} budget_ms={word.budget_ms or '-'}"
                f"{' overlap=yes' if overlap else ''}"
            )
        except Exception as e:
            DECIDER_HEALTH["shadow_failed"] += 1
            logger.warning(f"[decider] the shadow ask failed ({type(e).__name__}: {e})")
        finally:
            if visitor_id:
                left = _SHADOW_ASKING.get(visitor_id, 1) - 1
                if left > 0:
                    _SHADOW_ASKING[visitor_id] = left
                else:
                    _SHADOW_ASKING.pop(visitor_id, None)

    if not _in_background(run(), _SHADOW):
        DECIDER_HEALTH["shadow_skipped"] += 1
        return False
    DECIDER_HEALTH["shadow"] += 1
    return True


def step_soon(visitor_id: Optional[str], step: dict) -> None:
    """A decided moment kept in the visit's plan, in the background: the answer never waits for Redis. The plan keeps
    steps and the card apart (proactive_plan), so a step and a card written at once never undo each other."""
    from app.services import proactive_plan

    async def run() -> None:
        try:
            await proactive_plan.note_step(visitor_id, step)
        except Exception as e:
            DECIDER_HEALTH["step_not_kept"] += 1
            logger.warning(f"[decider] a decided step was not kept ({type(e).__name__}: {e})")

    _in_background(run())


def card_shown_soon(cell: str, visitor_id: Optional[str], ip: Optional[str], card: dict) -> None:
    """A card of a weighed moment was shown: counted in its value cell and kept in the visit's plan under its id (the
    chat that names it is tagged with the cell only when the card was counted there), in the background: the card's
    answer never waits for Redis."""
    from app.services import proactive_plan

    # Before the answer leaves: a chat that names this card waits for its count and write (proactive_plan.card_tag).
    proactive_plan.card_pending(visitor_id, card.get("id"))

    async def run() -> None:
        try:
            counted = await proactive_value.count_shown(cell, visitor_id, ip)
            await proactive_plan.note_card(visitor_id, {**card, "counted": counted is True})
        except Exception as e:
            DECIDER_HEALTH["card_not_kept"] += 1
            logger.warning(f"[decider] a shown card was not kept ({type(e).__name__}: {e})")
        finally:
            proactive_plan.card_settled(visitor_id, card.get("id"))

    if not _in_background(run()):
        proactive_plan.card_settled(visitor_id, card.get("id"))


async def drain_for_tests() -> None:
    """Wait for the background work started so far (tests)."""
    while _BACKGROUND:
        await asyncio.gather(*list(_BACKGROUND), return_exceptions=True)


def _reset_for_tests() -> None:
    _BACKGROUND.clear()
    _SHADOW.clear()
    _SHADOW_ASKING.clear()
    _day_count.update({"day": None, "n": 0, "warned": None})
    _ip_count.update({"day": None, "n": {}})


# --- what the chat's prompt is told ---------------------------------------------------------------------------------

# The reason that opened the chat, in the words the prompt says (only the reasons a card can open with).
WHY_WORDS = {
    "warming_up": "they had been reading for a while and their interest was growing",
    "paid_fast": "they came from a paid search with a trip in mind and could leave in seconds",
    "stalled_form": "they started the quote form and stopped",
    "leaving_soon": "they looked about to leave the site",
    "high_intent": "they were choosing a trip (looking at fares and routes) without asking yet",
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
