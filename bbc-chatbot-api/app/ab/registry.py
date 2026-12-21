"""Every experiment app.experiments splits, declared once, before it is read (3 Dec 2026).

A test is planned before it starts: the unit it splits (a visitor, or a conversation), its arms (control first), the
shares its switch promises now, the one metric that decides it, the base rate of that metric and the smallest gain
worth finding. The two give the size each arm needs (stats.sample_size_per_arm): the test's horizon, fixed before the
first look. A test with no measured base rate is UNPLANNED: its counts are shown, never a verdict, until someone
fills the plan in here.

Rollouts (a share of traffic on new code, read on errors and cost) and holdouts are declared too, so the discipline
test (tests/test_ab_registry.py) can require that every in_arm()/bucket() key in the app is here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

from app.ab import stats

logger = logging.getLogger(__name__)

VISITOR = "visitor"
CONVERSATION = "conversation"

TEST = "test"
ROLLOUT = "rollout"
HOLDOUT = "holdout"
LAYER = "layer"  # splits the visitors between two tests so that no visitor is in both; never read as a test

# The metrics the report can count (db: ab_report). Each is read per unit, inside OUTCOME_DAYS of its first exposure.
CONTACT = "contact"                          # a chat of the unit holds an e-mail or a phone
DETAIL_BEFORE_AGENT = "detail_before_agent"  # after the contact, the client left a new detail before an agent wrote
IN_CRM = "in_crm"                            # the unit's lead reached the CRM
METRICS = (CONTACT, DETAIL_BEFORE_AGENT, IN_CRM)
OUTCOME_DAYS = 7


def _percent(flag_name: str, default: int) -> Optional[int]:
    """The switch's share, 0..100; None when it does not read (logged): the test is then shown as not running. A value
    set but not a number is unreadable, not the default (flag() would read it as the default, 0: "off")."""
    from app.flags import configured, flag

    try:
        raw = configured(flag_name)
        if raw is not None and not isinstance(raw, bool):
            int(str(raw).strip())
        return max(0, min(100, int(flag(flag_name, default) or 0)))
    except (TypeError, ValueError) as e:
        logger.warning(f"[ab] {flag_name} unreadable ({type(e).__name__}): shown as not running")
        return None


_YES_NO = ("1", "true", "yes", "on", "0", "false", "no", "off", "")


def _yes_no(flag_name: str) -> bool:
    """A yes/no switch. ValueError when it is set to something that is neither (flag() would read it as the default,
    False: "off"), so the caller can call it unreadable."""
    from app.flags import configured, flag

    raw = configured(flag_name)
    if raw is not None and not isinstance(raw, bool) and str(raw).strip().lower() not in _YES_NO:
        raise ValueError(f"{flag_name} is not a yes or a no")
    return bool(flag(flag_name, False))


def _two_arms(flag_name: str, default: int) -> Callable[[], Optional[tuple[float, ...]]]:
    """Control is everyone outside the first `percent` buckets (experiments.in_arm), treatment everyone inside."""
    def shares() -> Optional[tuple[float, ...]]:
        p = _percent(flag_name, default)
        if p is None:
            return None
        return (100 - p, p)
    return shares


def _when(flag_name: str, on: tuple[float, ...]) -> Callable[[], Optional[tuple[float, ...]]]:
    """A fixed split that runs while a boolean switch is on."""
    def shares() -> Optional[tuple[float, ...]]:
        try:
            return on if _yes_no(flag_name) else (100.0,) + (0.0,) * (len(on) - 1)
        except Exception as e:
            logger.warning(f"[ab] {flag_name} unreadable ({type(e).__name__}): shown as not running")
            return None
    return shares


UNREADABLE = "\x00unreadable"  # a period() that cannot tell which period holds now: split_label() is then None


def _kayak_period() -> Optional[str]:
    """"layered" while both Kayak wording tests run (the layer splits their visitors): a visitor met before that, under
    one test alone, could be routed to the other test's words once the layer starts, so each test reads the layered
    period apart (a new split label); None when the layer does not split. UNREADABLE when a switch does not read: that
    is not "no layer", and must not end the layered period (no exposure, no period mark, until it reads again)."""
    shares = _kayak_layer()
    if shares is None:
        return UNREADABLE
    return "layered" if shares[1] > 0 else None


def _kayak_layer() -> Optional[tuple[float, ...]]:
    """50/50 while both Kayak wording tests run; everyone in the beat side otherwise (the layer does not split)."""
    p = _percent("KAYAK_TRIP_ASK_PERCENT", 0)
    if p is None:
        return None
    try:
        beat = _yes_no("KAYAK_CARD_BEAT")
    except Exception as e:
        logger.warning(f"[ab] KAYAK_CARD_BEAT unreadable ({type(e).__name__}): shown as not running")
        return None
    return (50.0, 50.0) if beat and p > 0 else (100.0, 0.0)


def _decider_split() -> Optional[tuple[float, ...]]:
    """The rules against Claude (app.services.proactive_decider.arm_for): split only while the decider is "on"; off or
    in the shadow the rules decide for everyone and nothing is read."""
    p = _percent("PROACTIVE_DECIDER_PERCENT", 100)
    if p is None:
        return None
    from app.services import proactive_decider
    return (100 - p, p) if proactive_decider.mode() == "on" else (100.0, 0.0)


@dataclass(frozen=True)
class Experiment:
    key: str                         # the salt app.experiments hashes with: the same string the code passes
    unit: str                        # VISITOR or CONVERSATION: what is split, and what is counted
    arms: tuple[str, ...]            # control first, as the code names them
    kind: str
    shares: Callable[[], Optional[tuple[float, ...]]] = field(compare=False)
    question: str = ""
    metric: Optional[str] = None
    base_rate: Optional[float] = None    # the metric's rate in the control arm, measured before the test
    min_effect: Optional[float] = None   # the smallest absolute gain worth finding
    plan_source: str = ""                # where base_rate and min_effect come from
    # A period marker added to the split label (None: no marker). When something outside the shares changes what a
    # unit reads, the units met after the change are a new period, read apart from the earlier ones.
    period: Optional[Callable[[], Optional[str]]] = field(default=None, compare=False)
    # Tests whose units must never be in this one too (a layer keeps them apart): a unit exposed to any of them is a
    # unit that may have read their words, and is left out of this test's counts whatever period it was met in.
    exclusive_with: tuple[str, ...] = ()

    @property
    def control(self) -> str:
        return self.arms[0]

    @property
    def planned(self) -> bool:
        return self.kind == TEST and self.metric is not None and self.base_rate is not None \
            and self.min_effect is not None

    def needed_per_arm(self) -> Optional[int]:
        if not self.planned:
            return None
        return stats.sample_size_per_arm(self.base_rate, self.min_effect)

    def current_shares(self) -> Optional[tuple[float, ...]]:
        try:
            return self.shares()
        except Exception as e:
            logger.warning(f"[ab] {self.key}: shares unreadable ({type(e).__name__})")
            return None

    def running(self) -> bool:
        s = self.current_shares()
        return s is not None and sum(1 for x in s if x > 0) >= 2

    def split_label(self) -> Optional[str]:
        """The split as stored with each exposure ("50/50", "34/33/33"): a report reads only the units exposed under
        the split that holds now, never two periods mixed."""
        s = self.current_shares()
        if s is None:
            return None
        label = "/".join(f"{x:g}" for x in s)
        mark = self.period() if self.period else None
        if mark == UNREADABLE:
            return None
        return f"{label}+{mark}" if mark else label


EXPERIMENTS: tuple[Experiment, ...] = (
    # ── tests ─────────────────────────────────────────────────────────────
    Experiment(
        "ads_recovery", VISITOR, ("off", "on"), TEST, _two_arms("ADS_RECOVERY_PERCENT", 0),
        question="Bing desktop, Ads panel untouched, quote form refused for the contact alone: does the row beside "
                 "the form bring more requests with a valid contact?",
        metric=CONTACT, base_rate=0.146, min_effect=0.10,
        plan_source="#307: 13 of 89 eligible sessions reached a request, 26 Nov - 2 Dec (PostHog). +10 points: "
                    "247 a side, about 5 weeks at ~100 eligible a week; +5 points would need about 18.",
    ),
    Experiment(
        "row_same_page", VISITOR, ("off", "on"), TEST, _two_arms("ROW_SAME_PAGE_PERCENT", 0),
        question="A phone visit whose card showed, then the quote form refused for the contact alone on that same "
                 "page: does the row beside the form bring more requests with a valid contact?",
        metric=CONTACT,
        plan_source="Owner's plan of 21 Dec 2026, S1. About 110 such phone visits a week on 14-20 Dec (PostHog). No "
                    "base rate measured for them yet: counts are shown, never a verdict, until one is filled in here.",
    ),
    Experiment(
        "after_contact_next_detail", CONVERSATION, ("same", "next"), TEST,
        _two_arms("AFTER_CONTACT_NEXT_DETAIL_PERCENT", 50),
        question="Right after the contact, asking the first missing detail: do more clients leave a new detail "
                 "before an agent writes?",
        metric=DETAIL_BEFORE_AGENT, base_rate=0.36, min_effect=0.15,
        plan_source="#308: 13 of 36 in the control arm, BBC, 29 Nov - 2 Dec.",
    ),
    Experiment(
        "agent_first", VISITOR, ("alex", "agent"), TEST, _two_arms("AGENT_FIRST_TEST_PERCENT", 50),
        question="The agent's hello before Alex's card: more contacts?", metric=CONTACT,
    ),
    Experiment(
        "contact_field", VISITOR, ("choice", "field"), TEST, _two_arms("CONTACT_FIELD_TEST_PERCENT", 100),
        question="The card's yes opens the e-mail field at once instead of asking text or e-mail: more contacts?",
        metric=CONTACT,
    ),
    Experiment(
        "kayak_yes_step", VISITOR, ("now", "trip"), TEST, _two_arms("KAYAK_YES_STEP_PERCENT", 50),
        question="Kayak card: the field's button says the route's request: more contacts?", metric=CONTACT,
    ),
    Experiment(
        "kayak_trip_ask", VISITOR, ("none", "trip_ask"), TEST, _two_arms("KAYAK_TRIP_ASK_PERCENT", 0),
        question="Kayak card asks to check the exact trip: more contacts?", metric=CONTACT, period=_kayak_period,
        exclusive_with=("kayak_card_beat",),
    ),
    Experiment(
        "kayak_card_beat", VISITOR, ("none", "beat"), TEST, _when("KAYAK_CARD_BEAT", (50.0, 50.0)),
        question="Kayak card with the BEAT sentence: more contacts?", metric=CONTACT, period=_kayak_period,
        exclusive_with=("kayak_trip_ask",),
    ),
    Experiment(
        "form_left", VISITOR, ("off", "a", "b"), TEST, _when("FORM_LEFT_TEST", (34.0, 33.0, 33.0)),
        question="Test 1: the window offered when the quote form is left, words A or B against none.",
        metric=CONTACT,
    ),
    Experiment(
        "proactive_chat", VISITOR, ("control", "proactive"), TEST, _two_arms("PROACTIVE_PERCENT", 100),
        question="Proactive cards at all: more contacts than none?", metric=CONTACT,
    ),
    Experiment(
        "proactive_decider", VISITOR, ("rules", "claude"), TEST, _decider_split,
        question="gen 3 plus Claude deciding when the chat opens by itself, against today's rules: more contacts?",
        metric=CONTACT, base_rate=0.030, min_effect=0.009,
        plan_source="#333: 375 of 12,538 visitors with a proactive moment left a contact in the chat, 5-18 Dec "
                    "(PostHog, both sites). +0.9 points (+30%): 6,455 a side, about two weeks at ~900 such visitors "
                    "a day split 50/50; +20% would need about four.",
    ),
    Experiment(
        "greeting_template", CONVERSATION, ("ai", "template"), TEST, _two_arms("GREETING_TEMPLATE_PERCENT", 0),
        question="The one-line template greeting instead of the AI's: more contacts?", metric=CONTACT,
    ),
    # ── rollouts and holdouts: split by the same hash, never read as tests ───────────────────────────────
    Experiment("pipeline_graph", CONVERSATION, ("legacy", "graph"), ROLLOUT, _two_arms("PIPELINE_GRAPH_PERCENT", 0)),
    Experiment("model_family_55", CONVERSATION, ("current", "family_55"), ROLLOUT,
               _two_arms("MODEL_FAMILY_55_PERCENT", 0)),
    Experiment("learning_control", CONVERSATION, ("learning", "holdout"), HOLDOUT,
               _two_arms("CONTROL_GROUP_PERCENT", 10)),
    # The two Kayak wording tests share the card: while both run, half the visitors are in the beat test only and
    # half in the trip-ask test only (app/services/proactive.kayak_variant), so neither control sees the other's words.
    Experiment("kayak_beat_vs_trip_ask", VISITOR, ("beat", "trip_ask"), LAYER, _kayak_layer),
)

BY_KEY: dict[str, Experiment] = {e.key: e for e in EXPERIMENTS}


def get(key: str) -> Optional[Experiment]:
    return BY_KEY.get(key)
