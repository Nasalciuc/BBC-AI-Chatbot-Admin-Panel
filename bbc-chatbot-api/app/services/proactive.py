"""The chat that opens by itself, with the visitor's own search (no form).

Two doors use this module:

- ``POST /chat/proactive/offer`` — the widget saw a visitor hesitate (Kayak
  landing after a few seconds, a Google or Bing ad landing on a destination's
  page after a few seconds, the quote form refused, a long read, a move to
  leave) and asks whether to show the card and what it says. Nothing is
  written: no conversation, no lead, no row. A visitor who never answers
  leaves no trace in the database (Dan's rule: no anonymous chats).
- ``POST /chat/init`` with ``proactive`` — the visitor answered the card. Only
  now is the conversation created; the card's words become the bot's first
  message and the lead starts with the trip from the page, marked as not
  confirmed by the client.

The words are composed here, from validated fields only (``TripContext``),
never taken from the widget: both doors write the same sentence, and nothing
typed into a URL reaches a prompt, a message or the panel as free text.

Switches (``app_settings.flags``, read every 30 s, no deploy):
- ``PROACTIVE_ENABLED`` (on: the owner's decision of 16 Nov) — the whole
  feature; ``false`` in ``app_settings.flags`` turns it off in 30 s;
- ``PROACTIVE_PERCENT`` (100: every visitor, the owner's decision of 16 Nov,
  over an A/B half) — the share of visitors in the proactive arm, bucketed by
  visitor id, so a visitor stays in one arm across visits; a lower value
  brings the control arm back for a comparison;
- ``PROACTIVE_TRIGGERS`` ("kayak,ads,social,quote,reader") — which moments may open it. ``exit`` is off by
  default (owner, 17 Nov: of the 35 panels it opened on 16-17 Nov none got an answer and 21 visitors
  were gone within 10 s — it opened as the tab closed); naming it here brings it back for a widget
  that still asks (the widget no longer picks it). ``ads`` (owner, 18 Nov) is on with the default:
  ``kayak,quote,reader`` here turns it off in 30 s. ``social`` (owner, 25 Nov): a paid visit from a
  Meta ad (Facebook, Instagram), at the reading moment (bbc-widget triggers.ts); on 17-24 Nov 1,297
  such visits to the /lp/ pages had a moment in 12 of them. Left out of the list, it is off in 30 s
  and those visitors keep the reader.

One more door is not a moment and the switches above do not hold it:
``note``, the visitor TAPPED the 10 s note beside the button ("Tell me where
and when, and an agent will check fares"). The owner's decision of 16 Nov: that tap
opens the chat with the same words and no form, for every visitor — from
13 Nov, 0 of the 35 visitors who opened the chat got past the form the note
led to. Its own switch, ``PROACTIVE_NOTE_ENABLED`` (on at merge), sends the
note back to the form in 30 s, without a deploy, if it ever must. When the page named no
destination, the note asks its first question one of two ways, chosen per chat by a bandit that
learns from every chat (app/services/note_bandit.py).
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timezone
from typing import Literal, Optional

from app.models.trip_context import TripContext, _name
from app.services import note_bandit, proactive_i18n

logger = logging.getLogger(__name__)

Trigger = Literal["kayak", "ads", "social", "quote", "reader", "exit", "form_left"]
# Every moment a widget may name; the ones that open the card unless PROACTIVE_TRIGGERS says otherwise.
# "ads": the visit came from a Google or Bing ad and the page names a destination (bbc-widget triggers.ts):
# on 17-18 Nov about 350 such visitors a day stayed at least 8 s and got no moment at all.
# "social": the visit came from a paid Meta ad (Facebook, Instagram), at the reading moment (25 Nov).
# "form_left": the visitor closed the site's quote window without sending it (test 1, below): in TRIGGERS, never in
# DEFAULT_TRIGGERS — FORM_LEFT_TEST alone switches it on, not PROACTIVE_TRIGGERS.
TRIGGERS: tuple[str, ...] = ("kayak", "ads", "social", "quote", "reader", "exit", "form_left")
DEFAULT_TRIGGERS: tuple[str, ...] = ("kayak", "ads", "social", "quote", "reader")
# The tapped note (module docstring): asked for by the visitor, so in no arm.
NOTE = "note"
# The cards whose yes comes with no whole trip known ("Yes, send me fares" on the ads card since 23 Nov, "Get a fare
# quote" on the others): on the field side of the owner's contact test (contact_field_test, 22 Nov) that tap is
# answered at once, contact first, instead of the model asking the trip.
# The note only where its bandit asks nothing (a destination named): its own first question stays the bandit's.
CONTACT_FIRST_TRIGGERS: tuple[str, ...] = ("ads", "social", "reader", NOTE)
# The answer for a moment switched off on its own (PROACTIVE_TRIGGERS) while the feature is on: the widget keeps
# the visit's one moment for the others and does not ask with this one again (bbc-widget triggers.ts,
# TRIGGER_OFF_ARM). "off" stays the answer for the feature switched off: that one ends the visit's moments.
TRIGGER_OFF = "trigger_off"
EXPERIMENT = "proactive_chat"
MODEL_USED = "proactive_template"

# What each card offers under its message. "Not now" never reaches the
# server: the widget closes the card and stays quiet for 24 hours. The first
# button is a yes that asks for nothing personal (ADR 14, 16 Nov debate): the
# bot asks for the email in the chat, after it, with the reason.
# It names what a person will do — send the fares, make a quote — never that
# Alex checks them: only an agent can (owner, 17 Nov). "Check fares" promised
# fares on the spot; of the 13 who tapped it with no trip known on 16-17 Nov,
# 10 left at the first question. "Get a fare quote" is the note's own button.
# Where the yes's answer opens the contact field, the offer names that field in
# the yes ("Yes, email me the fares", card_words.yes_label, 25 Nov).
_REPLIES: dict[str, list[str]] = {
    "kayak": ["Yes, send me fares", "Change details", "Not now"],
    "quote": ["Yes, send me fares", "I have a question", "Not now"],
    # The quote form refused a send for its contact fields (CONTACT below): the yes says how the fares come.
    "quote_contact": ["Email me the fares", "I have a question", "Not now"],
    "reader": ["Get a fare quote", "I have a question", "Not now"],
    # The ad's page or search named a destination: "Want an agent to send you today's business class fares to
    # Paris?" and the Kayak card's yes (owner, 23 Nov). The reader's "Tell me roughly when" and "Get a fare quote"
    # asked for work: in the two days from 20 Nov 18:00 UTC, 8 of 875 ads cards brought a contact, against 38 of
    # 1,425 Kayak cards.
    "ads": ["Yes, send me fares", "I have a question", "Not now"],
    # The Meta ad's card (25 Nov) asks the same one yes as the ads card, with or without a place.
    "social": ["Yes, send me fares", "I have a question", "Not now"],
    # "Before you go: want an agent to check fares…?" — a yes answers it.
    "exit": ["Yes, send me fares", "I have a question", "Not now"],
    # The visitor asked for the chat: no "Not now" to offer them.
    "note": ["Get a fare quote", "I have a question"],
}

# Who speaks (ADR 12; owner, 16 Nov; Skye since 24 Nov, Alex before): the brand's AI Travel Agent. The
# widget's header shows the same name over "Travel Agent · <brand>", with an
# "AI" badge on his photo: that is where the visitor sees it is an AI, so the
# opening says the name and the brand only (bbc-widget/src/config, `persona`;
# keep the name equal on both sides). The brands as the widget's header writes
# them, by the validated `site` (bbc | bct).
PERSONA = "Skye"
_BRANDS: dict[str, str] = {"bbc": "BuyBusinessClass", "bct": "Business Class Tickets"}

# The cabins the leads table accepts (leads_cabin_class_check): premium_economy since migration 058, which runs
# before this code is released (a refused cabin refuses the whole update, the route and the dates with it).
_LEAD_CABINS = ("business", "first", "economy", "premium_economy")

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_CABINS = {"economy": "Economy", "premium_economy": "Premium Economy", "business": "Business", "first": "First"}

# Health of the proactive door, shown next to the other counters.
# open_failures: the opening message was not saved (the chat goes on as a
# plain one); seed_errors: the lead could not start with the page's search.
PROACTIVE_HEALTH: dict = {
    "offers": 0, "shown": 0, "opened": 0, "open_failures": 0, "seed_errors": 0, "last_seed_error_at": None,
    # The C4 count in Redis not read or not written in time (C4_REDIS_TIMEOUT_S): this process's own count was used.
    "c4_redis_failed": 0,
    # Test 1 (form_left, below): the moments asked; the control arm's (counted, not shown); the cards shown by variant
    # (and the row after a card, "row"); a language with no words yet (the card fell back to English); the windows
    # by how the widget saw them close; whether an agent is online could not be read (no minute promised then).
    "form_left_offers": 0, "form_left_off": 0,
    "form_left_shown": {"fl_a": 0, "fl_b_day": 0, "fl_b_day_quiet": 0, "fl_b_night": 0, "row": 0},
    "form_left_words_missing": 0, "form_left_how": {"close_button": 0, "escape": 0, "backdrop": 0},
    "form_left_agents_unknown": 0,
    # The recovery test (ads_recovery, below): the rows asked for in place of an untouched Ads panel; the "off" arm's
    # (counted, not shown); the rows given to the "on" arm.
    "ads_recovery_offers": 0, "ads_recovery_off": 0, "ads_recovery_shown": 0,
    # The row on the card's own page (row_same_page, below): its asks; the "off" arm's counted "no"; the rows shown.
    "row_same_page_offers": 0, "row_same_page_off": 0, "row_same_page_shown": 0,
    # The page's place a client took with the card, put on the lead as it leaves for the CRM (places_taken): written;
    # not written (the lead refused the write, or the page trip could not be marked); the messages after the question
    # could not be read (nothing written then).
    "places_taken": 0, "places_taken_failed": 0, "places_taken_unread": 0,
}


# --- switches -------------------------------------------------------------

def enabled() -> bool:
    """On unless app_settings.flags (or the env) says ``false`` (owner, 16 Nov)."""
    from app.flags import flag
    return bool(flag("PROACTIVE_ENABLED", True))


def note_enabled() -> bool:
    """The tapped note opens the chat (on at merge, the owner's decision);
    off, the widget falls back to the form."""
    from app.flags import flag
    return bool(flag("PROACTIVE_NOTE_ENABLED", True))


def active_triggers() -> set[str]:
    from app.flags import flag
    raw = str(flag("PROACTIVE_TRIGGERS", ",".join(DEFAULT_TRIGGERS)) or "")
    return {t.strip().lower() for t in raw.split(",") if t.strip().lower() in TRIGGERS}


def arm_for(visitor_id: Optional[str]) -> str:
    """"proactive" or "control", stable per visitor (sha256 bucket, like every
    other experiment). No visitor id → control: nothing to keep stable."""
    from app.experiments import in_arm
    from app.flags import flag
    if not visitor_id:
        return "control"
    percent = int(flag("PROACTIVE_PERCENT", 100) or 0)
    return "proactive" if in_arm(EXPERIMENT, visitor_id, percent) else "control"


def visit_arm(visitor_id: Optional[str]) -> Optional[str]:
    """This visitor's side of the proactive chat ("proactive" or "control") while some visitors get no card
    (PROACTIVE_PERCENT below 100), for POST /chat/live: the widget puts it on the whole visit's events, so the visits
    with a lead are counted per side, also the visits that never reach a card's moment (owner, 21 Dec 2026: 5% see no
    card). None while everyone gets cards (nothing to compare), while the proactive chat is off, or with no visitor
    id. The side itself is arm_for's: the cards and this word never disagree."""
    from app.flags import flag
    if not visitor_id or not enabled():
        return None
    try:
        percent = int(flag("PROACTIVE_PERCENT", 100) or 0)
    except (TypeError, ValueError) as e:
        logger.warning(f"[proactive] PROACTIVE_PERCENT is no number ({type(e).__name__}: {e}): no side named")
        return None
    if percent >= 100:
        return None
    return arm_for(visitor_id)


# --- test 1: the quote window left -----------------------------------------
#
# The owner's test 1 ("Testul 1: plan de implementare", 27 Nov 2026): the visitor closes the site's quote window
# without sending it (bbc-widget quoteWindow.ts: ×, Esc or a click outside it), and within seconds a card offers what
# the form asked for, without the form. On Kayak 23-27 Nov about 245 a day left that window, ~90 of them closing it
# with × and staying on the page; nothing caught them (88% had already had the card).
#
# Three arms, stable per visitor and salted apart from every other test (experiments.bucket("form_left", …)):
# 0-33 off (asked and counted, never shown: the control), 34-66 A — the form's ask without the form ("No form needed…
# Text or email, one is enough") — and 67-99 B — the chat now, by the team's hours: in them, with an agent online,
# "about a minute" (the promise the wait button keeps, card_words.wait_answer); in them with nobody online, only that
# an agent helps here; outside them, the fares by text or email when the team is back, no hour promised (weekends and
# the Australians included). Why 33/33/33 and not 50/25/25: the control has ~1% contacts, so a bigger control does
# not hurry on-against-off (6.4 days against 6.0 at the small effect) and makes A against B a third longer.
#
# FORM_LEFT_TEST (app_settings.flags, off at merge) switches it on; off, the moment answers TRIGGER_OFF and
# /chat/live names no arm, so the widget never asks. The proactive chat's own control arm (arm_for) sees no card here
# either, as with every card. The row beside a refused form that the widget asks for after a card or in the pause
# (`after_card`, its form-only round) is the same test's: the off arm gets "no", as today; A and B get the row.
FORM_LEFT = "form_left"
FORM_LEFT_EXPERIMENT = "form_left"
# The test's name on every event and chat (bbc-widget: `experiment`), so the arms are read without guessing.
FORM_LEFT_TEST_ID = "form_left_2026_11"
FORM_LEFT_OFF = "form_left_off"
FL_A = "fl_a"
FL_B_DAY = "fl_b_day"
FL_B_DAY_QUIET = "fl_b_day_quiet"
FL_B_NIGHT = "fl_b_night"
FORM_LEFT_VARIANTS: tuple[str, ...] = (FL_A, FL_B_DAY, FL_B_DAY_QUIET, FL_B_NIGHT)
# The closes the widget names (bbc-widget quoteWindowRead.ts CLOSED_BY_VISITOR): only after one of these.
FORM_LEFT_HOW: tuple[str, ...] = ("close_button", "escape", "backdrop")


def form_left_on() -> bool:
    """Test 1 runs (FORM_LEFT_TEST, off unless app_settings.flags says true)."""
    from app.flags import flag
    return bool(flag("FORM_LEFT_TEST", False))


def form_left_arm(visitor_id: Optional[str]) -> Optional[str]:
    """"off", "a" or "b" for this visitor while test 1 runs; None while it is off or with no visitor id."""
    from app.experiments import bucket

    if not visitor_id or not form_left_on():
        return None
    b = bucket(FORM_LEFT_EXPERIMENT, visitor_id)
    if b is None:
        return None
    if b <= 33:
        return "off"
    return "a" if b <= 66 else "b"


def form_left_variant(arm: str, team_online: bool, agent_online: bool) -> str:
    """The words of arm A, or of arm B by the team's hours and an agent online now."""
    if arm == "a":
        return FL_A
    if not team_online:
        return FL_B_NIGHT
    return FL_B_DAY if agent_online else FL_B_DAY_QUIET


def _no(trigger: str, arm: str, **more) -> dict:
    return {"show": False, "arm": arm, "trigger": trigger, "message": None, "quick_replies": [], **more}


def _form_left_offer(
    visitor_id: Optional[str], trigger: str, trip: Optional[TripContext], site: Optional[str],
    lang: Optional[str], place: Optional[str], team_online: bool, agent_online: bool, how: Optional[str],
) -> dict:
    """Test 1's answer: the form_left moment, or the row a widget asks for after a card or in the pause."""
    from app.services import card_words

    PROACTIVE_HEALTH["form_left_offers"] += 1
    if how in FORM_LEFT_HOW:
        PROACTIVE_HEALTH["form_left_how"][how] += 1
    if not enabled():
        return _no(trigger, "off")
    arm = form_left_arm(visitor_id)
    if arm is None:
        # The test is off (or no visitor id): this moment alone, as a moment switched off.
        return _no(trigger, TRIGGER_OFF, reason="no_visitor_id" if not visitor_id else "test_off")
    if arm_for(visitor_id) != "proactive":
        return _no(trigger, "control", form_left=arm)
    if not (trigger == "quote" and place != "form"):
        # Exposed only where the row could stand (the row asked after a card needs the form beside it): an arm met
        # at a moment that could show neither variant would start its outcome window there (CodeRabbit #314).
        _exposed(FORM_LEFT_EXPERIMENT, visitor_id, arm, site, trigger)
    if arm == "off":
        PROACTIVE_HEALTH["form_left_off"] += 1
        return _no(trigger, FORM_LEFT_OFF, form_left=arm)
    if trigger == "quote":
        # The row beside the refused form, after a card or in the pause: as the quote moment answers it today.
        if place != "form":
            return _no(trigger, FORM_LEFT_OFF, form_left=arm, reason="no_row")
        lang = proactive_i18n.card_lang(lang)
        text, replies = compose("quote", trip, site, ROW, lang)
        PROACTIVE_HEALTH["shown"] += 1
        PROACTIVE_HEALTH["form_left_shown"]["row"] += 1
        out = {"show": True, "arm": f"form_left_{arm}", "trigger": trigger, "message": text, "quick_replies": replies,
               "variant": ROW, "buttons": card_words.row_buttons(lang), "form_left": arm}
        if lang:
            out["lang"] = lang
        return out
    if proactive_i18n.card_lang(lang):
        # English first (the owner approves the English words, then Spanish and French): counted, never silent.
        PROACTIVE_HEALTH["form_left_words_missing"] += 1
    variant = form_left_variant(arm, team_online, agent_online)
    text, replies = compose(FORM_LEFT, trip, site, variant, None)
    PROACTIVE_HEALTH["shown"] += 1
    PROACTIVE_HEALTH["form_left_shown"][variant] += 1
    return {
        "show": True, "arm": f"form_left_{arm}", "trigger": trigger, "message": text, "quick_replies": replies,
        "variant": variant, "buttons": card_words.form_left_buttons(variant), "form_left": arm,
    }


# --- the recovery test: the Ads panel makes room for the row ---------------
#
# The Bing desktop test (the handover plan of 2 Dec 2026, part 2; bbc-widget proactive.ts, `adsRecovery`). On BBC, a
# computer visit from a paid Bing click: the Ads panel opened by itself, the visitor left it untouched, and the site's
# quote form refused only contact fields. In the cohort of 26 Nov - 2 Dec, 140 Bing desktop visits whose form refused
# only contact fields ended with no request; 108 of them never saw the row beside the form, and in 92 of those the Ads
# panel had opened. The widget asks for the row with `recovery="ads_panel"`; the "on" arm gets it (the panel makes
# room), the "off" arm is asked and counted, never shown: its panel stays, as before the test. The moment is written
# the same way on both arms, before anything is decided, so the two are compared on the visits that could have had the
# row and not on the ones that got it.
#
# Stable per visitor and salted apart from every other test (experiments.bucket("ads_recovery", …)): "on" for the first
# ADS_RECOVERY_PERCENT buckets, so a first batch grows into the test without moving anyone off "on".
# ADS_RECOVERY_PERCENT (app_settings.flags, 0 at merge) switches it on. At 0, /chat/live names no arm and the widget
# never asks: the panel stays for everyone, as on master. Nothing here is written to the database.
ADS_RECOVERY = "ads_panel"
ADS_RECOVERY_EXPERIMENT = "ads_recovery"
ADS_RECOVERY_ON = "ads_recovery_on"
ADS_RECOVERY_OFF = "ads_recovery_off"
# No arm to name (the test switched off after a widget kept its arm, the quote moment off, no visitor id): a "no" that
# the registry reads as neither arm.
ADS_RECOVERY_NONE = "ads_recovery_none"


def ads_recovery_percent() -> int:
    """How many of a hundred visitors are on the recovery test's "on" arm (ADS_RECOVERY_PERCENT; 0: it is off)."""
    from app.flags import flag
    return max(0, min(100, int(flag("ADS_RECOVERY_PERCENT", 0) or 0)))


def ads_recovery_arm(visitor_id: Optional[str]) -> Optional[str]:
    """"on" or "off" for this visitor while the recovery test runs; None while it is off or with no visitor id."""
    from app.experiments import in_arm

    percent = ads_recovery_percent()
    if not visitor_id or percent <= 0:
        return None
    return "on" if in_arm(ADS_RECOVERY_EXPERIMENT, visitor_id, percent) else "off"


def _exposed(experiment: str, visitor_id: Optional[str], arm: Optional[str], site: Optional[str],
             trigger: Optional[str]) -> None:
    """The visitor met this arm's variant now (app.ab.exposure): recorded for every arm alike, at the point where the
    arms part, so a test is read over everyone exposed and not only over those who went on to chat."""
    from app.ab import exposure

    exposure.record(experiment, visitor_id, arm, site=site, context=trigger)


def _ads_recovery_offer(
    visitor_id: Optional[str], trigger: str, trip: Optional[TripContext], site: Optional[str],
    lang: Optional[str], place: Optional[str],
) -> dict:
    """The recovery test's answer: the row for the "on" arm, a counted "no" for the "off" arm."""
    from app.services import card_words

    PROACTIVE_HEALTH["ads_recovery_offers"] += 1
    if not enabled():
        return _no(trigger, "off")
    arm = ads_recovery_arm(visitor_id)
    if arm is None:
        return _no(trigger, ADS_RECOVERY_NONE, reason="no_visitor_id" if not visitor_id else "test_off")
    if trigger not in active_triggers():
        # The quote moment is switched off: no row for either arm, and neither is counted as having had its moment.
        return _no(trigger, ADS_RECOVERY_NONE, ads_recovery=arm, reason="trigger_off")
    if arm_for(visitor_id) != "proactive":
        return _no(trigger, "control", ads_recovery=arm)
    if place == "form":
        # Exposed only beside the form: with no form, "on" shows nothing either, so the arms do not part there.
        _exposed(ADS_RECOVERY_EXPERIMENT, visitor_id, arm, site, trigger)
    if arm == "off":
        PROACTIVE_HEALTH["ads_recovery_off"] += 1
        return _no(trigger, ADS_RECOVERY_OFF, ads_recovery=arm)
    if place != "form":
        # No form to stand beside: no row. The arm named stays the visitor's own, never the other one's.
        return _no(trigger, ADS_RECOVERY_ON, ads_recovery=arm, reason="no_row")
    # The row as the quote moment answers it today (offer, below): the same words, buttons and language.
    lang = proactive_i18n.card_lang(lang)
    text, replies = compose("quote", trip, site, ROW, lang)
    PROACTIVE_HEALTH["shown"] += 1
    PROACTIVE_HEALTH["ads_recovery_shown"] += 1
    out = {"show": True, "arm": ADS_RECOVERY_ON, "trigger": trigger, "message": text, "quick_replies": replies,
           "variant": ROW, "buttons": card_words.row_buttons(lang), "ads_recovery": arm}
    if lang:
        out["lang"] = lang
    return out


# --- the row on the card's own page ----------------------------------------
#
# The owner's plan of 21 Dec 2026, S1. A visit has one moment, and the page that showed its card asks no other. A
# phone visitor who got the Kayak or the Ads card and was then refused by the site's quote form for the contact
# alone, on that same page, got no row beside the form: the row's second chance came only with the next page. On
# 14-20 Dec about 110 phone visits a week ended there (PostHog: a card shown or put aside, `quote_form_invalid` for
# the contact fields, no row), while the row, where it came, brought a contact from 21 of the 169 who saw it.
#
# While ROW_SAME_PAGE_PERCENT (app_settings.flags, 0 at merge) is above 0, POST /chat/live names this visitor's arm
# and the widget starts its watch again once a phone card showed (bbc-widget rowSamePage.ts); that watch asks for the
# row alone and says it is the card's own page (`same_page`). Both arms ask, at the same refusal: "on" gets the row
# the quote moment gives today, "off" a counted "no" (the widget gives its chance back, so the next page may still
# bring the row, as before the test). Exposed where the arms part: an ask the row would have answered. At 0,
# /chat/live names no arm and the widget never asks: nothing changes for anyone.
ROW_SAME_PAGE_EXPERIMENT = "row_same_page"
ROW_SAME_PAGE_ON = "row_same_page_on"
ROW_SAME_PAGE_OFF = "row_same_page_off"
# No arm to name (the test switched off after a widget started its watch, or no visitor id): no row on that page.
ROW_SAME_PAGE_NONE = "row_same_page_none"


def row_same_page_percent() -> int:
    """How many of a hundred visitors are on the "on" arm (ROW_SAME_PAGE_PERCENT; 0: the test is off). A value that
    is no number reads as off, and is said."""
    from app.flags import flag
    try:
        return max(0, min(100, int(flag("ROW_SAME_PAGE_PERCENT", 0) or 0)))
    except (TypeError, ValueError) as e:
        logger.warning(f"[proactive] ROW_SAME_PAGE_PERCENT is no number ({type(e).__name__}: {e}): the test is off")
        return 0


def row_same_page_arm(visitor_id: Optional[str]) -> Optional[str]:
    """"on" or "off" for this visitor while the test runs; None while it is off, while the proactive chat is off, or
    with no visitor id."""
    from app.experiments import in_arm

    percent = row_same_page_percent()
    if not visitor_id or percent <= 0 or not enabled():
        return None
    return "on" if in_arm(ROW_SAME_PAGE_EXPERIMENT, visitor_id, percent) else "off"


def _row_same_page_offer(visitor_id: Optional[str], trigger: str, trip: Optional[TripContext],
                         site: Optional[str], **asked) -> dict:
    """The answer to the row asked for on the page that showed the visit's card: the quote moment's own answer for
    the "on" arm, a counted "no" for the "off" arm. An answer that is not the row (the control side, the quote moment
    off, no form to stand beside) is the same for both arms and is given as it is: the arms do not part there."""
    PROACTIVE_HEALTH["row_same_page_offers"] += 1
    arm = row_same_page_arm(visitor_id)
    if arm is None:
        return _no(trigger, ROW_SAME_PAGE_NONE, reason="no_visitor_id" if not visitor_id else "test_off")
    out = offer(visitor_id, trigger, trip, site, **asked)
    if not (out.get("show") and out.get("variant") == ROW):
        return {**out, "row_same_page": arm}
    _exposed(ROW_SAME_PAGE_EXPERIMENT, visitor_id, arm, site, trigger)
    if arm == "off":
        # offer() counted a row shown: this one is not.
        PROACTIVE_HEALTH["shown"] -= 1
        PROACTIVE_HEALTH["row_same_page_off"] += 1
        return _no(trigger, ROW_SAME_PAGE_OFF, row_same_page=arm)
    PROACTIVE_HEALTH["row_same_page_shown"] += 1
    return {**out, "arm": ROW_SAME_PAGE_ON, "row_same_page": arm}


# --- the words ------------------------------------------------------------

def _city(code: Optional[str]) -> Optional[str]:
    """A city for an airport code when we know one, else None."""
    if not code:
        return None
    from app.services.airport_tz import city_and_zone
    found = city_and_zone(code)
    if found:
        return found[0]
    return _code_to_city().get(code)


_code_city_cache: dict[str, str] = {}


def _code_to_city() -> dict[str, str]:
    if not _code_city_cache:
        from app.pipeline.entity_extractor import CITY_TO_CODE
        for city, code in CITY_TO_CODE.items():
            # The first spelling is the full name ("new york" before "nyc").
            if len(city) > 3 and code not in _code_city_cache:
                _code_city_cache[code] = city.title()
    return _code_city_cache


def _place(name: Optional[str], code: Optional[str]) -> Optional[str]:
    return name or _city(code) or code


def _day(d: date, lang: Optional[str] = None) -> str:
    """"May 25"; "25 may" in Spanish, "25 mai" in French."""
    months = proactive_i18n.MONTHS.get(lang or "")
    if months:
        return f"{d.day} {months[d.month - 1]}"
    return f"{_MONTHS[d.month - 1]} {d.day}"


def _dates(trip: TripContext, lang: Optional[str] = None) -> Optional[str]:
    if not trip.depart_date:
        return None
    if trip.return_date:
        return f"{_day(trip.depart_date, lang)} – {_day(trip.return_date, lang)}"
    return _day(trip.depart_date, lang)


def _count(n: int, kind: str, lang: Optional[str]) -> str:
    words = proactive_i18n.PEOPLE.get(lang or "")
    if words:
        one, many = words[kind]
        return f"{n} {one if n == 1 else many}"
    english = {"adult": ("adult", "adults"), "child": ("child", "children"), "infant": ("infant", "infants")}[kind]
    return f"{n} {english[0] if n == 1 else english[1]}"


def _people(trip: TripContext, lang: Optional[str] = None) -> Optional[str]:
    if not trip.adults:
        return None
    parts = [_count(trip.adults, "adult", lang)]
    if trip.children:
        parts.append(_count(trip.children, "child", lang))
    if trip.infants:
        parts.append(_count(trip.infants, "infant", lang))
    return ", ".join(parts)


def _trip_line(trip: Optional[TripContext], lang: Optional[str] = None) -> Optional[str]:
    """"Atlanta → Seoul, May 25 – Jun 28, 4 adults in First" — or None
    when the page told us no route. `lang` ("es", "fr"): the months, the
    travellers and the cabin in that language; the cities stay as named."""
    if not trip:
        return None
    origin = _place(trip.origin_name, trip.origin_code)
    dest = _place(trip.destination_name, trip.destination_code)
    if not dest:
        return None
    line = f"{origin} → {dest}" if origin else dest
    dates = _dates(trip, lang)
    if dates:
        line += f", {dates}"
    if trip.trip_type == "one_way":
        # ADR A4 (20 Nov): said, so a one-way search is never taken for a round trip.
        line += f", {proactive_i18n.ONE_WAY[lang if lang in proactive_i18n.ONE_WAY else 'en']}"
    people = _people(trip, lang)
    cabin = (proactive_i18n.CABINS.get(lang or "") or _CABINS).get(trip.cabin or "")
    if people and cabin:
        line += f", {people} {proactive_i18n.IN_CABIN.get(lang or 'en', 'in')} {cabin}"
    elif people:
        line += f", {people}"
    elif cabin:
        line += f", {cabin}"
    return line


def _route_line(trip: Optional[TripContext]) -> Optional[str]:
    """"New York → Paris", or the destination alone; None without one."""
    if not trip:
        return None
    origin = _place(trip.origin_name, trip.origin_code)
    dest = _place(trip.destination_name, trip.destination_code)
    if not dest:
        return None
    return f"{origin} → {dest}" if origin else dest


def full_trip(trip: Optional[TripContext]) -> bool:
    """The page gave the whole trip — where from, where to and when: the card says it back and asks
    nothing about it, and the yes can be answered at once (A2)."""
    line = _trip_line(trip)
    return bool(line and trip and (trip.origin_code or trip.origin_name) and trip.depart_date)


def trip_line(trip: Optional[TripContext], lang: Optional[str] = None) -> Optional[str]:
    """The trip as the card says it back (for the words after the card: app.services.card_words)."""
    return _trip_line(trip, lang)


def route_words(trip: Optional[TripContext]) -> str:
    """The route as the yes-step test's line names the quote: "Toronto–Budapest"; the destination alone without an
    origin; "" without either (app.services.yes_step_test, card_words.confirm_trip)."""
    if not trip:
        return ""
    origin = _place(trip.origin_name, trip.origin_code)
    dest = _place(trip.destination_name, trip.destination_code)
    if origin and dest:
        return f"{origin}–{dest}"
    return dest or ""


# --- the ad's search (ADR A5, 20 Nov) -------------------------------------------
# What a Google or Bing visitor typed before the click (trip.keyword) names where they want to go and in
# which cabin: "first class flights to rome". Bing, 13-20 Nov: 371 of the 402 visits that landed on the home
# page (no destination on it) had the place after "to"; they got no card until the reader's 25 s. Read here,
# deterministically: only the words after "to" (or "in") are a place, so an airline ("air france business
# class") never becomes one; the search words around it are dropped, a country after a city goes ("naples
# italy" → Naples), at most three words stay, and the result passes the trip's own name rule. Nothing else of
# the keyword is ever said back, and none of it reaches a lead.
_KW_TO = re.compile(r"\bto\s+(.+)$")
_KW_PLACE = re.compile(r"\b(?:to|in)\s+(.+)$")
_KW_END = re.compile(
    r"\b(?:in|from|for|on|with|via|during|next|this|and|or|jan|january|feb|february|mar|march|apr|april|may|"
    r"jun|june|jul|july|aug|august|sep|sept|september|oct|october|nov|november|dec|december)\b|\d")
_KW_NOISE = frozenset({
    "business", "biz", "class", "first", "1st", "flight", "flights", "ticket", "tickets", "airfare", "airfares",
    "fare", "fares", "deal", "deals", "cheap", "cheapest", "cheaper", "discount", "discounted", "best", "low",
    "lowest", "cost", "book", "booking", "buy", "find", "fly", "flying", "plane", "airline", "airlines", "trip",
    "trips", "travel", "international", "seat", "seats", "sale", "a", "the", "of", "offer", "offers", "economy",
    "premium", "round", "one", "way", "return", "private", "luxury", "upgrade", "price", "prices",
    # The visitors' own country is no destination of theirs (the ads run in the US).
    "usa", "us", "america",
})
_KW_COUNTRIES = frozenset({
    "italy", "france", "spain", "germany", "scotland", "england", "uk", "ireland", "portugal", "greece",
    "netherlands", "holland", "switzerland", "austria", "hungary", "croatia", "turkey", "morocco", "japan",
    "china", "india", "thailand", "vietnam", "philippines", "australia", "egypt", "israel", "denmark", "sweden",
    "norway", "finland", "poland", "czech", "belgium", "canada", "mexico", "brazil", "argentina", "colombia",
})
_KW_FIRST = re.compile(r"\b(?:first|1st)\b")
_KW_BUSINESS = re.compile(r"\b(?:business|biz)\b")
_KW_PREMIUM_ECONOMY = re.compile(r"\bpremium\s+economy\b")
_KW_ECONOMY = re.compile(r"\beconomy\b")


def keyword_place(keyword: Optional[str]) -> Optional[str]:
    """The place an ad's search names after "to"/"in", as a name ("Rome", "New York"), or None."""
    if not keyword:
        return None
    # "to" first: in "flights in business class to rome" the place follows "to", not "in" (CodeRabbit #272).
    found = _KW_TO.search(keyword) or _KW_PLACE.search(keyword)
    if not found:
        return None
    seg = _KW_END.split(found.group(1), maxsplit=1)[0]
    words = [w for w in seg.split() if w not in _KW_NOISE]
    while len(words) > 1 and words[-1] in _KW_COUNTRIES:
        words.pop()
    if not words or len(words) > 3:
        return None
    return _name(" ".join(w.capitalize() for w in words))


def keyword_cabin(keyword: Optional[str]) -> Optional[str]:
    """The cabin the ad's search names — "first", "business", "premium_economy" or "economy" — else None. A
    search for economy on a business class page is not answered with business fares (CodeRabbit #272)."""
    if not keyword:
        return None
    if _KW_FIRST.search(keyword):
        return "first"
    if _KW_BUSINESS.search(keyword):
        return "business"
    if _KW_PREMIUM_ECONOMY.search(keyword):
        return "premium_economy"
    return "economy" if _KW_ECONOMY.search(keyword) else None


def with_keyword(trip: Optional[TripContext]) -> Optional[TripContext]:
    """The trip as the ads card speaks of it: the destination the search named when the page named none, and
    the cabin the search named over the page's (a business class page visited for "first class"). A trip
    without a keyword comes back as it was."""
    if trip is None or not trip.keyword:
        return trip
    update: dict = {}
    if not _names_a_destination(trip):
        place = keyword_place(trip.keyword)
        if place:
            update["destination_name"] = place
    cabin = keyword_cabin(trip.keyword)
    if cabin and cabin != trip.cabin:
        update["cabin"] = cabin
    return trip.model_copy(update=update) if update else trip


# The longest title the widget takes (bbc-widget api.ts, TITLE_MAX): two 40-character places, the dates, nine
# travellers, the cabin and "aller simple" come to ~175, so a title never reaches it; the cap only guards the
# promise that a title the server sends is one the widget shows (CodeRabbit #272).
TITLE_MAX = 240


def _title(trip: Optional[TripContext], lang: Optional[str] = None) -> Optional[str]:
    """The phone card's title (ADR A3): "Springfield → Lakeside · Nov 17 – Nov 24 · Business class", with the
    travellers when more than one and "one-way" when it is; "Lakeside · First class" for a destination alone.
    None without a destination, or when it would not fit TITLE_MAX (the card then shows the whole message)."""
    route = _route_line(trip)
    if not route or trip is None:
        return None
    parts = [route]
    dates = _dates(trip, lang)
    if dates:
        parts.append(dates)
    if trip.adults and (trip.adults > 1 or trip.children or trip.infants):
        parts.append(_people(trip, lang) or "")
    cabins = proactive_i18n.TITLE_CABINS.get(lang or "en", proactive_i18n.TITLE_CABINS["en"])
    if trip.cabin in cabins:
        parts.append(cabins[trip.cabin])
    if trip.trip_type == "one_way":
        parts.append(proactive_i18n.ONE_WAY[lang if lang in proactive_i18n.ONE_WAY else "en"])
    title = " · ".join(p for p in parts if p)
    return title if len(title) <= TITLE_MAX else None


def brand_for(site: Optional[str]) -> str:
    """The brand the visitor is on; BBC when the site is unknown or missing."""
    return _BRANDS.get(site or "bbc", _BRANDS["bbc"])


def _names_a_destination(trip: Optional[TripContext]) -> bool:
    return bool(trip and _place(trip.destination_name, trip.destination_code))


# The quote card when the form refused a send for its contact fields (owner, 18 Nov). On 16-17 Nov,
# 138 of the 436 visitors who opened the quote form pressed its button and were refused, almost always
# for the name, the email and the phone (the trip was filled), and 101 of them never sent it. The card
# then offers the chat instead of the rest of the form: an agent emails the fares.
CONTACT = "contact"
# The kinds a widget may name for a refused field: bbc-widget/src/siteSignals.ts FIELD_KINDS, the same list
# (tests/test_site_signals.py holds them equal).
REFUSED_KINDS: tuple[str, ...] = (
    "name", "email", "phone", "origin", "destination", "dates", "passengers", "cabin", "trip_type", "message",
    "consent", "captcha", "other",
)
_CONTACT_KINDS = frozenset({"name", "email", "phone"})


def quote_variant(refused: Optional[list[str]]) -> Optional[str]:
    """CONTACT when the refused send flagged a contact field (name, email or phone), else None."""
    return CONTACT if refused and _CONTACT_KINDS.intersection(refused) else None


# D1 (ADR-4a, 18 Nov): after the quote form refused a send, a row beside the form offers the fares by
# SMS or by email, instead of the chat card ("Looks like the quote form is giving you trouble"
# caught 0 of the 23 it was shown to on 17-18 Nov). The widget asks for it when it can place the row
# beside the form it saw (`place="form"`); the row's sentence is the chat's opening if the client answers.
ROW = "row"
# C5 (ADR-2b, 18 Nov): the Kayak card's second sentence, tested against the first — "Already seen a
# price? An agent checks if they can beat it". The client may say the price; Alex never does.
BEAT = "beat"
BEAT_EXPERIMENT = "kayak_card_beat"
# The two tests on the Kayak card (C4: the moment, in the widget; C5: the words, here) start after
# #269's 72 hours of measuring, so that measure is of one card only (ADR-1a, ADR-1b).
TESTS_START = datetime(2026, 11, 21, 13, 49, tzinfo=timezone.utc)


def tests_started(now: Optional[datetime] = None) -> bool:
    return (now or datetime.now(timezone.utc)) >= TESTS_START


# The exact-trip invitation (Codex's Kayak analysis, 30 Nov 2026; prepared and off, for after the yes-step test): the
# Kayak card asks one question with the trip inside it, "Want an agent to check Business Class fares for Toronto to
# Budapest, Jan 20–Feb 10?", instead of the trip as its title and "Want an agent to check private fares for exactly this
# trip?" under it. The card's buttons, its yes and what follows stay as they are. On BBC phones, 23-29 Nov, 128 of 3,924
# Kayak cards were answered; the "beat" sentence (BEAT, 21-23 Nov) had more messages after it but the same contacts.
# KAYAK_TRIP_ASK_PERCENT (app_settings.flags, 0 by default: off) is the share of the Kayak visitors whose card says the
# whole trip back that get it, in English; bucketed by visitor id, salted apart from every other test. A visitor on it
# is outside the yes-step test (one test at a time on a visitor's card; yes_step_test.offered_side).
TRIP_ASK = "trip_ask"
TRIP_ASK_EXPERIMENT = "kayak_trip_ask"
TRIP_ASK_FLAG = "KAYAK_TRIP_ASK_PERCENT"
# The cabin as the question names its fares ("Business Class fares"): business when the search named none.
_ASK_CABINS = {"business": "Business Class", "first": "First Class", "premium_economy": "Premium Economy",
               "economy": "Economy"}


def trip_ask_variant(visitor_id: Optional[str], trip: Optional[TripContext], lang: Optional[str] = None) -> Optional[str]:
    """TRIP_ASK for the KAYAK_TRIP_ASK_PERCENT share of the Kayak visitors whose card says the whole trip back, in
    English; None otherwise, and while the switch is 0 or does not read (logged)."""
    from app.experiments import in_arm
    from app.flags import flag

    if not visitor_id or lang or not full_trip(trip):
        return None
    try:
        percent = int(flag(TRIP_ASK_FLAG, 0))
    except (TypeError, ValueError) as e:
        logger.warning(f"[proactive] {TRIP_ASK_FLAG} unreadable ({type(e).__name__}): the card's words as they are")
        return None
    if percent <= 0:
        return None
    asks = in_arm(TRIP_ASK_EXPERIMENT, visitor_id, percent)
    _exposed(TRIP_ASK_EXPERIMENT, visitor_id, TRIP_ASK if asks else "none", None, "kayak")
    return TRIP_ASK if asks else None


def trip_ask_words(trip: TripContext) -> str:
    """What the exact-trip question asks to check: "Business Class fares for Toronto to Budapest, Jan 20–Feb 10";
    "…, Jan 20, one-way" for a one-way search."""
    origin = _place(trip.origin_name, trip.origin_code)
    dest = _place(trip.destination_name, trip.destination_code)
    route = f"{origin} to {dest}" if origin else (dest or "")
    when = ""
    if trip.depart_date:
        when = _day(trip.depart_date)
        if trip.return_date and trip.trip_type != "one_way":
            when += f"–{_day(trip.return_date)}"
        elif trip.trip_type == "one_way":
            when += f", {proactive_i18n.ONE_WAY['en']}"
    cabin = _ASK_CABINS.get(trip.cabin or "", _ASK_CABINS["business"])
    return f"{cabin} fares for {route}, {when}" if when else f"{cabin} fares for {route}"


def known_variant(variant: object) -> Optional[str]:
    """A variant any door may carry back (the note's bandit, the quote's CONTACT or ROW, the Kayak card's
    BEAT or TRIP_ASK); anything else None."""
    if variant in (CONTACT, ROW, BEAT, TRIP_ASK) or variant in FORM_LEFT_VARIANTS:
        return variant  # type: ignore[return-value]
    return note_bandit.known(variant)


def note_variant(trip: Optional[TripContext]) -> Optional[str]:
    """How the tapped note asks its first question (note_bandit): only when the page named no
    destination — otherwise the opening says the page's trip back and asks nothing about where."""
    return None if _names_a_destination(trip) else note_bandit.choose()


def beat_variant(visitor_id: Optional[str], trip: Optional[TripContext], now: Optional[datetime] = None) -> Optional[str]:
    """C5: BEAT for half the Kayak visitors (stable per visitor) once the tests started, on a card that says
    the whole trip back; None (the usual words) otherwise.

    Off since 23 Nov: from 21 Nov 13:49 UTC the beat sentence was tapped by 36 of the 668 visitors who saw it and the
    usual words by 35 of 625, and their chats left 20 and 21 contacts; the usual words are the base.
    KAYAK_CARD_BEAT=true (app.flags) runs the test again."""
    from app.experiments import in_arm
    from app.flags import flag

    if not visitor_id or not full_trip(trip) or not tests_started(now):
        return None
    if not flag("KAYAK_CARD_BEAT", False):
        return None
    beat = in_arm(BEAT_EXPERIMENT, visitor_id, 50)
    _exposed(BEAT_EXPERIMENT, visitor_id, BEAT if beat else "none", None, "kayak")
    return BEAT if beat else None


KAYAK_LAYER = "kayak_beat_vs_trip_ask"


def kayak_variant(visitor_id: Optional[str], trip: Optional[TripContext], lang: Optional[str] = None) -> Optional[str]:
    """The Kayak card's wording test for this visitor: one at most. While both the beat test (KAYAK_CARD_BEAT) and the
    exact-trip test (KAYAK_TRIP_ASK_PERCENT) run, a hash of the visitor puts half in the beat test only and half in the
    trip-ask test only: a beat control never reads the trip-ask words, and the trip-ask test is read on every visitor of
    its half (owner's decision, 3 Dec 2026). With one switch on, that test has every visitor, as before."""
    from app.experiments import in_arm
    from app.flags import flag

    beat_on = trip_ask_on = False
    try:
        beat_on = bool(flag("KAYAK_CARD_BEAT", False))
        trip_ask_on = int(flag(TRIP_ASK_FLAG, 0)) > 0
    except (TypeError, ValueError) as e:
        logger.warning(f"[proactive] Kayak test switches unreadable ({type(e).__name__}): one test at most, as read")
    if beat_on and trip_ask_on and visitor_id:
        if in_arm(KAYAK_LAYER, visitor_id, 50):
            return beat_variant(visitor_id, trip)
        return trip_ask_variant(visitor_id, trip, lang)
    return beat_variant(visitor_id, trip) or trip_ask_variant(visitor_id, trip, lang)


def applied_variant(trigger: str, trip: Optional[TripContext], variant: Optional[str]) -> Optional[str]:
    """The variant the words were composed with: CONTACT or ROW on the quote moment; BEAT or TRIP_ASK on a Kayak
    card with the whole trip; on the note, a known one with no destination named; otherwise None (the words are
    the usual ones, and the chat counts for no variant)."""
    if trigger == "quote":
        return variant if variant in (CONTACT, ROW) else None
    if trigger == FORM_LEFT:
        return variant if variant in FORM_LEFT_VARIANTS else None
    if trigger == "kayak":
        return variant if variant in (BEAT, TRIP_ASK) and full_trip(trip) else None  # type: ignore[return-value]
    if trigger != NOTE or _names_a_destination(trip):
        return None
    return note_bandit.known(variant)


def compose(
    trigger: str, trip: Optional[TripContext], site: Optional[str] = None, variant: Optional[str] = None,
    lang: Optional[str] = None,
) -> tuple[str, list[str]]:
    """The card's message and its quick replies. Pure: the same trigger, trip,
    site, variant and language always give the same words, so /offer and /init agree.

    The 16 Nov debate (ADR 11-15): Alex introduces himself as the brand's
    assistant, says what the page already told us and never asks for it again
    (a third of the /flight chats stopped at "Where are you flying from?"),
    names a difficulty only where there was one (the quote form that did not
    send), and promises no time and no price. `variant`: how the tapped note
    asks where to when the page named no destination (note_bandit); CONTACT
    on the quote card when the form refused its contact fields, ROW for the row
    beside the refused form (D1); BEAT, the Kayak card's tested sentence (C5);
    ignored anywhere else. `lang`: "es" or "fr" (proactive_i18n.card_lang), else
    English."""
    lang = proactive_i18n.card_lang(lang)
    if trigger == "ads":
        # The ad's search names the place and the cabin (with_keyword): /offer and /init read it alike.
        trip = with_keyword(trip)
    say = lambda key, **kw: proactive_i18n.sentence(lang, key).format(**kw)  # noqa: E731
    hello = say("hello", persona=PERSONA, brand=brand_for(site))
    fares = proactive_i18n.cabin_fares(lang, trip.cabin if trip else None)
    line = _trip_line(trip, lang)
    dest = _place(trip.destination_name, trip.destination_code) if trip else None
    full = full_trip(trip)
    reply_key = trigger if trigger in _REPLIES else "reader"
    replies = proactive_i18n.replies(lang, reply_key) or list(_REPLIES[reply_key])

    if trigger == FORM_LEFT:
        # Test 1: the arm's words, in English (the widget's "Not now" under the buttons card_words.form_left_buttons
        # gives). A variant that is not one of the test's is arm A's words.
        key = {FL_B_DAY: "form_left_b_day", FL_B_DAY_QUIET: "form_left_b_day_quiet",
               FL_B_NIGHT: "form_left_b_night"}.get(variant or "")
        if key:
            return proactive_i18n.sentence(None, key), ["Not now"]
        route = _route_line(trip)
        a = proactive_i18n.sentence(None, "form_left_a_line").format(line=route) if route else (
            proactive_i18n.sentence(None, "form_left_a"))
        return a, ["Not now"]
    if trigger == "quote" and variant == ROW:
        # The row beside the refused form: short (the route only, the form shows the rest), and its own
        # two buttons (card_words.row_buttons), no chips.
        route = _route_line(trip)
        return (say("row_line", line=route) if route else say("row")), []
    if trigger == "quote" and variant == CONTACT:
        # The trip was filled and the name, email and phone were not: the chat instead of the rest of
        # the form. The trip the page gave is said back, nothing it gave is asked again.
        replies = proactive_i18n.replies(lang, "quote_contact") or list(_REPLIES["quote_contact"])
        text = say("quote_contact_line", hello=hello, line=line) if line else say("quote_contact", hello=hello)
    elif trigger == "quote":
        text = say("quote_line", hello=hello, line=line) if line else say("quote", hello=hello)
    elif trigger == "exit":
        text = say("exit_line", hello=hello, line=line) if line else say("exit", hello=hello)
    elif full:
        # A full search (Kayak, /search): say it back, offer the one next step.
        applied = applied_variant(trigger, trip, variant)
        if applied == TRIP_ASK and not lang and trip:
            # The exact-trip invitation (prepared, off): one question with the trip inside it. English only.
            text = say("full_trip_ask", hello=hello, ask=trip_ask_words(trip))
        else:
            text = say("full_beat" if applied == BEAT else "full", hello=hello, line=line)
    elif dest and trip and trip.depart_date:
        # Where to and when, not where from: said back, nothing it gave asked
        # again. The origin is asked in the chat, after the visitor answers —
        # never "Where are you flying from?" in the opening (ADR 11).
        text = say("dest_date", hello=hello, line=line, cabin_fares=fares)
    elif dest:
        # The ads card asks one yes, as the Kayak card does; the reader and the note still ask when. The Meta ad's
        # card says the place its page names ("Business class to Asia") the same way.
        text = say("ads_dest" if trigger in ("ads", "social") else "dest", hello=hello, dest=dest, cabin_fares=fares)
    elif trigger == "social":
        # A Meta ad's page that names no place: the same one yes, for the fares of a trip the chat asks after.
        text = say("social_open", hello=hello)
    elif applied_variant(trigger, trip, variant) == "places":
        # Where to as buttons (note_bandit): a tap instead of typing; anything else is typed.
        text = say("places", hello=hello)
        replies = proactive_i18n.replies(lang, "places") or list(note_bandit.PLACES_REPLIES)
    else:
        text = say("open", hello=hello)
    return text, replies


def card_face(
    trigger: str, trip: Optional[TripContext], variant: Optional[str] = None, lang: Optional[str] = None,
) -> Optional[dict]:
    """The phone card's own face (ADR A3, 20 Nov): {"headline": the trip, "card_text": only the question of
    the opening} for the Kayak and ads cards that name a destination; None otherwise (the card shows the
    whole message, as before). A visitor who stays 3 s reads one line: the trip, not a sentence with the trip
    inside it. The chat still opens with compose's whole sentence, whose question this is."""
    if trigger not in ("kayak", "ads", "social"):
        return None
    lang = proactive_i18n.card_lang(lang)
    if trigger == "ads":
        trip = with_keyword(trip)
    say = lambda key, **kw: proactive_i18n.sentence(lang, key).format(**kw)  # noqa: E731
    if trip is not None and not lang and applied_variant(trigger, trip, variant) == TRIP_ASK:
        # The exact-trip invitation (prepared, off): the trip is inside the one question, so no title over it.
        return {"card_text": say("ask_full_trip_ask", ask=trip_ask_words(trip))}
    headline = _title(trip, lang)
    if not headline or trip is None:
        return None
    fares = proactive_i18n.cabin_fares(lang, trip.cabin)
    if full_trip(trip):
        ask = say("ask_full_beat" if applied_variant(trigger, trip, variant) == BEAT else "ask_full")
    elif trip.depart_date:
        ask = say("ask_dest_date", cabin_fares=fares)
    elif trigger in ("ads", "social"):
        ask = say("ask_ads_dest", cabin_fares=fares, dest=_place(trip.destination_name, trip.destination_code))
    else:
        ask = say("ask_dest", cabin_fares=fares)
    return {"headline": headline, "card_text": ask}


# --- the doors ------------------------------------------------------------

# C4 (ADR-1b, 18 Nov): the Kayak card at 4 s in view for half the visitors, against the moment of today
# (5 s), from TESTS_START, stopped at C4_CAP cards shown on the early side. The widget picks the side
# (stable per visitor) and asks earlier on its side; while the test runs the answer is the usual one,
# and once it is over (or KAYAK_EARLY_TEST is off) the early side is told C4_HOLD and asks again at the
# usual moment. The cards shown on each side are counted where every process sees them (Redis, when
# REDIS_URL is set; this process's memory otherwise).
C4_ARMS: tuple[str, ...] = ("early", "now")
C4_CAP = 300
C4_HOLD = "c4_hold"
C4_SHOWN: dict[str, int] = {"early": 0, "now": 0}
_C4_KEY = "proactive:c4:shown:{arm}"
# The longest the offer's answer waits on the C4 count (read before the agent-first hold, written after the card):
# past it, this process's own count answers.
C4_REDIS_TIMEOUT_S = 1.0
_c4_redis = None
_c4_redis_failed = False


def _c4_client():
    """An asyncio Redis client when REDIS_URL is set, else None (counted in memory)."""
    global _c4_redis, _c4_redis_failed
    if _c4_redis is not None or _c4_redis_failed:
        return _c4_redis
    try:
        from config.settings import settings

        if settings.redis_url:
            import redis.asyncio as aioredis

            from app.infra.redis_client import SOCKET_TIMEOUT_S

            # Bounded like the shared client: a Redis that stops answering must not hold the offer's answer.
            _c4_redis = aioredis.from_url(settings.redis_url, decode_responses=True,
                                          socket_timeout=SOCKET_TIMEOUT_S, socket_connect_timeout=SOCKET_TIMEOUT_S)
    except Exception as e:  # noqa: silent — logged; the count falls back to this process's memory
        _c4_redis_failed = True
        logger.warning(f"[proactive] C4 counts in memory only: Redis unavailable ({type(e).__name__})")
    return _c4_redis


async def c4_shown(arm: str) -> int:
    """How many cards the C4 side `arm` has shown (Redis when it answers, else this process's count)."""
    client = _c4_client()
    if client is not None:
        try:
            raw = await asyncio.wait_for(client.get(_C4_KEY.format(arm=arm)), C4_REDIS_TIMEOUT_S)
            return max(int(raw or 0), C4_SHOWN.get(arm, 0))
        except Exception as e:  # noqa: silent — logged and counted; this process's count answers instead
            PROACTIVE_HEALTH["c4_redis_failed"] += 1
            logger.warning(f"[proactive] C4 count not read ({type(e).__name__}): this process's count used")
    return C4_SHOWN.get(arm, 0)


async def c4_count(arm: str) -> None:
    """One more card shown on side `arm`."""
    C4_SHOWN[arm] = C4_SHOWN.get(arm, 0) + 1
    client = _c4_client()
    if client is None:
        return
    try:
        await asyncio.wait_for(client.incr(_C4_KEY.format(arm=arm)), C4_REDIS_TIMEOUT_S)
    except Exception as e:  # noqa: silent — logged and counted; the process's own count still went up
        PROACTIVE_HEALTH["c4_redis_failed"] += 1
        logger.warning(f"[proactive] C4 count not written ({type(e).__name__})")


async def c4_running(now: Optional[datetime] = None) -> bool:
    """The early side may still show cards: the test started, its switch is on, its cap not reached."""
    from app.flags import flag

    if not tests_started(now) or not flag("KAYAK_EARLY_TEST", True):
        return False
    return await c4_shown("early") < C4_CAP


def card_could_come(trigger: str, trip: Optional[TripContext], c4: Optional[str] = None, c4_open: bool = True) -> bool:
    """Could this moment's card come now, for either arm: not on an ads search that names no place (no card for either
    arm), not on the early Kayak side after it closed (the card comes at the usual moment instead). Every test read at
    this moment exposes only where this is true (offer, agent_first_test.offer_hold)."""
    held_early = trigger == "kayak" and c4 == "early" and not c4_open
    no_place = trigger == "ads" and not _names_a_destination(with_keyword(trip))
    return not (held_early or no_place)


def offer(
    visitor_id: Optional[str], trigger: str, trip: Optional[TripContext], site: Optional[str] = None,
    refused: Optional[list[str]] = None, lang: Optional[str] = None, device: Optional[str] = None,
    place: Optional[str] = None, c4: Optional[str] = None, c4_open: bool = True, team_online: bool = False,
    opens_field: bool = False, after_card: bool = False, agent_online: bool = False, how: Optional[str] = None,
    send_label: bool = False, recovery: Optional[str] = None, same_page: bool = False,
) -> dict:
    """Should this visitor see the card now, and what does it say.

    Always answers (never raises): {"show", "arm", "trigger", "message",
    "quick_replies"}, and "variant" when the words were one of the variants
    (the widget sends it back with the answer, so /chat/init writes the same
    words). The control arm gets show=False so the widget can count the moment
    without showing anything — the comparison the test rests on. `refused`:
    the kinds of the fields the quote form refused (quote_variant).

    The widget may also say the browser's language (`lang`, ADR-9b), whether it
    is a phone (`device`: the card's own channel, ADR-3a), that it can put a
    row beside the refused quote form (`place="form"`, ADR-4a), and which side
    of the C4 test it is on (`c4`; `c4_open`: the early side still runs).
    On a card that says the whole trip back the answer carries `confirm` (the
    instant answer to its yes, A2: card_words.confirm) and `channel` (the
    card's own channel button, C1/C2); the row carries `buttons`.

    `opens_field`: the widget can open the contact field with the yes's answer, so the visitor takes part in
    the owner's contact test (contact_field_test). The answer then names the side (`contact_test`); on the
    field side `confirm` carries the field it opens (`field`), and "Get a fare quote" on a card that knows no
    whole trip gets a `confirm` of its own, contact first (CONTACT_FIRST_TRIGGERS).

    Test 1 (`form_left`, and the row asked `after_card`): _form_left_offer, by its own arms. `agent_online`: an agent
    is online now (the route reads it only for that moment, in the team's hours); `how`: how the widget saw the
    window close, counted.

    `send_label`: the widget draws the field's button as the server names it, so the visitor takes part in the
    yes-step test (yes_step_test) on the Kayak card: the answer names the side (`yes_step`), and on the TRIP side
    `confirm` carries the test's line and the button's words (`send`).

    `recovery="ads_panel"` on the quote moment: the row asked for in place of an untouched Ads panel (the recovery
    test): _ads_recovery_offer, by its own arms. On any other moment the word says nothing.

    `same_page` on the quote moment's ask for the row beside the form: asked on the page that showed the visit's card
    (the row_same_page test): _row_same_page_offer, by its own arms. Test 1's row and the recovery's have arms of
    their own and are never answered by this one; on any other ask the word says nothing.
    """
    from app.services import card_words, contact_field_test

    if (same_page and trigger == "quote" and place == "form" and not after_card and recovery != ADS_RECOVERY):
        # Its own answer is this function's, asked again without the word (counted there).
        return _row_same_page_offer(
            visitor_id, trigger, trip, site, refused=refused, lang=lang, device=device, place=place, c4=c4,
            c4_open=c4_open, team_online=team_online, opens_field=opens_field, agent_online=agent_online, how=how,
            send_label=send_label,
        )
    PROACTIVE_HEALTH["offers"] += 1
    if recovery == ADS_RECOVERY and trigger == "quote":
        return _ads_recovery_offer(visitor_id, trigger, trip, site, lang, place)
    if trigger == FORM_LEFT or (after_card and trigger == "quote"):
        return _form_left_offer(visitor_id, trigger, trip, site, lang, place, team_online, agent_online, how)
    lang = proactive_i18n.card_lang(lang)
    contact_side = contact_field_test.side(visitor_id) if opens_field else None
    if trigger == NOTE:
        # The visitor tapped the note: the words, whatever the experiment's
        # switches say; its own switch off → "no", and the widget shows the form.
        if not note_enabled():
            return {"show": False, "arm": "off", "trigger": trigger, "message": None, "quick_replies": []}
        # With no destination named, the bandit picks how the first question is asked; the widget
        # sends the variant back with the answer, so /chat/init writes the same words and counts them.
        variant = note_variant(trip)
        text, replies = compose(trigger, trip, site, variant, lang)
        PROACTIVE_HEALTH["shown"] += 1
        out = {"show": True, "arm": NOTE, "trigger": trigger, "message": text, "quick_replies": replies}
        if variant:
            out["variant"] = variant
        return _with_after_words(out, trigger, trip, lang, device, variant, team_online, contact_side,
                                 visitor_id=visitor_id, site=site)
    if not enabled():
        return {"show": False, "arm": "off", "trigger": trigger, "message": None, "quick_replies": []}
    if trigger not in active_triggers():
        # This moment alone is off: switching the ads card off must not take the reader from its visitors too.
        return {"show": False, "arm": TRIGGER_OFF, "trigger": trigger, "message": None, "quick_replies": []}
    arm = arm_for(visitor_id)
    # Exposed only where the card could come now, both arms alike: not on an ads search that names no place (no card
    # for either arm), not on the early Kayak side after it closed (the visitor is exposed at the usual moment). The
    # answers themselves do not change.
    if card_could_come(trigger, trip, c4, c4_open):
        _exposed(EXPERIMENT, visitor_id, arm, site, trigger)
    if arm != "proactive":
        return {"show": False, "arm": arm, "trigger": trigger, "message": None, "quick_replies": []}
    if trigger == "kayak" and c4 == "early" and not c4_open:
        # The early side of C4 is over: this visitor's card comes at the usual moment instead.
        return {"show": False, "arm": C4_HOLD, "trigger": trigger, "message": None, "quick_replies": []}
    if trigger == "ads":
        trip = with_keyword(trip)
        if not _names_a_destination(trip):
            # ADR A5: the widget asked on the ad's search alone and it names no place this card can say: this
            # visit's ads moment is off (the reader may still come), as when the moment is switched off.
            return {"show": False, "arm": TRIGGER_OFF, "trigger": trigger, "message": None, "quick_replies": [],
                    "reason": "no_place"}
    if trigger == "quote":
        variant = ROW if place == "form" else quote_variant(refused)
    elif trigger == "kayak":
        # The BEAT sentence when its test runs; the exact-trip invitation when its switch is on; one test per visitor.
        variant = kayak_variant(visitor_id, trip, lang)
    else:
        variant = None
    text, replies = compose(trigger, trip, site, variant, lang)
    PROACTIVE_HEALTH["shown"] += 1
    out = {"show": True, "arm": arm, "trigger": trigger, "message": text, "quick_replies": replies}
    if variant:
        out["variant"] = variant
    face = card_face(trigger, trip, variant, lang)
    if face:
        out.update(face)
    if variant == ROW:
        out["buttons"] = card_words.row_buttons(lang)
        # Its language too, as every other card says it: the widget writes the opening in it (CodeRabbit #270).
        if lang:
            out["lang"] = lang
        return out
    from app.services import yes_step_test

    # The yes-step test: the Kayak card with the whole trip, whose yes opens the field at once (the base), in a widget
    # that draws the server's button.
    yes_side = yes_step_test.offered_side(
        visitor_id, trigger, full_trip(trip), applied_variant(trigger, trip, variant), lang,
        contact_side == contact_field_test.FIELD, send_label,
    )
    return _with_after_words(out, trigger, trip, lang, device, variant, team_online, contact_side, yes_side,
                             visitor_id=visitor_id, site=site)


def _with_after_words(
    out: dict, trigger: str, trip: Optional[TripContext], lang: Optional[str], device: Optional[str],
    variant: Optional[str], team_online: bool, contact_side: Optional[str] = None, yes_side: Optional[str] = None,
    *, visitor_id: Optional[str] = None, site: Optional[str] = None,
) -> dict:
    """The card's answer with what comes after its yes (A2) and its own channel button (C1), when it says
    the whole trip back. The quote card that offered the chat instead of the form keeps its own way.

    The owner's contact test (contact_field_test) is named on the cards it changes: a yes answered at once, and the
    first button of a card with no whole trip (CONTACT_FIRST_TRIGGERS: the ads card's "Yes, send me fares", the
    others' "Get a fare quote"). On its field side, the base since 23 Nov, the yes opens the email field at once
    (`confirm.field`, card_words.field_channel), and that first button gets an instant answer too, contact first. The
    card's own channel button stays the screen's (card_words.device_channel): on a phone it still offers the fares by
    text."""
    from app.services import card_words, contact_field_test

    if lang:
        out["lang"] = lang
    whole = full_trip(trip) and variant != CONTACT
    # Only where the card's first button asks for nothing more ("Yes, send me fares" on the ads card, "Get a fare
    # quote" on the others): the note's bandit asks its own first question (a region to tap, or where and when typed)
    # and learns from the visitor's second message, so it is left as it is.
    first = not full_trip(trip) and trigger in CONTACT_FIRST_TRIGGERS and applied_variant(trigger, trip, variant) is None
    side = contact_side if (whole or first) else None
    field = card_words.field_channel(device) if side == contact_field_test.FIELD else None
    if side:
        out["contact_test"] = side
        contact_field_test.count(side)
        _exposed(contact_field_test.EXPERIMENT, visitor_id, side, site, trigger)

    def yes_names_field() -> None:
        # Its answer opens the field: the yes says where the fares go ("Yes, email me the fares", 25 Nov). Only the
        # card's "Yes, send me fares"; "Get a fare quote" (the reader's, the note's) stays as it is.
        replies = out.get("quick_replies") or []
        if field and replies and replies[0] == card_words.yes_label(lang, None):
            out["quick_replies"] = [card_words.yes_label(lang, field), *replies[1:]]

    if first and field:
        out["confirm"] = {
            "message": card_words.contact_first(lang, field),
            "buttons": card_words.contact_first_buttons(lang, team_online),
            "field": field,
        }
        yes_names_field()
    if (trigger == "ads" and not full_trip(trip) and _names_a_destination(with_keyword(trip))) or (
        trigger == "social" and not full_trip(trip)
    ):
        # ADR A7 (20 Nov): the ads card names a place but no dates, so no instant answer to its yes (but on the
        # contact test's field side, above); its own channel button still lets the visitor leave one contact in
        # one tap (and stays as the pill). The Meta ad's card has it too, with or without a place (25 Nov): on the
        # Kayak card, 28 of the 31 visitors who tapped it left their contact.
        out["channel"] = card_words.card_channel(card_words.device_channel(device), lang)
        return out
    if not whole:
        return out
    from app.services import yes_step_test

    line = _trip_line(trip, lang) or ""
    # The yes-step test's TRIP side: one line naming the route's quote, and the field's button "Send my request". The
    # chat's yes is answered and stored with the same words (card_buttons._yes reads the side /chat/init wrote).
    on_trip = yes_side == yes_step_test.TRIP and field is not None
    out["confirm"] = {
        "message": card_words.confirm_trip(route_words(trip), field) if on_trip else card_words.confirm(
            line, lang, beat=applied_variant(trigger, trip, variant) == BEAT, field=field,
        ),
        "buttons": card_words.confirm_buttons(lang, team_online),
        **({"field": field} if field else {}),
        **({"send": yes_step_test.SEND_LABEL} if on_trip else {}),
    }
    if yes_side:
        out["yes_step"] = yes_side
    yes_names_field()
    if trigger != NOTE:
        out["channel"] = card_words.card_channel(card_words.device_channel(device), lang)
    return out


def init_metadata(
    trigger: str, trip: Optional[TripContext], variant: Optional[str] = None, lang: Optional[str] = None,
) -> dict:
    """Conversation metadata written at creation: which moment opened the chat,
    the search as the page gave it (for the panel), and the variant of the words
    (note_bandit counts the note's chats by it; CONTACT marks the quote card that
    offered the chat instead of the form). A card shown in Spanish or French
    keeps that language for the chat (`client_lang`: the fixed replies speak it,
    app.pipeline.language). Server keys only."""
    meta: dict = {"proactive_trigger": trigger, "proactive_at": datetime.now(timezone.utc).isoformat()}
    if trip and not trip.is_empty():
        meta["proactive_trip"] = trip.model_dump(mode="json", exclude_none=True)
    if known_variant(variant):
        meta["proactive_variant"] = variant
    if trigger == FORM_LEFT and variant in FORM_LEFT_VARIANTS:
        # Test 1: the test and the arm on the chat (and the lead's CRM line reads it from the visitor id, suid).
        meta["form_left_test"] = FORM_LEFT_TEST_ID
        meta["form_left_arm"] = "a" if variant == FL_A else "b"
    lang = proactive_i18n.card_lang(lang)
    if lang:
        meta["client_lang"] = lang
    return meta


# Conversation metadata key: set once, by the one /chat/init that writes the opening.
OPENING_CLAIM_KEY = "proactive_opening_at"


async def _claim_opening(conversation_id: str) -> Optional[bool]:
    """Win the right to write this conversation's opening, once.

    The message count is check-then-act: two /chat/init for the same visitor
    (a request the browser sent again, two tabs) both read 0 and both wrote an
    opening. The decision moves into one UPDATE whose WHERE requires the flag
    absent — Postgres gives the row to exactly one caller (the pattern of
    handoff._claim_fallback_notice). True: write it. False: another request
    has. None: the claim could not be made (logged) — the opening is written as
    before: a rare duplicate is better than a chat without the words the
    visitor already sees."""
    from app.db import supabase as db

    try:
        client = db.get_client()
        res = await db._run_sync(
            lambda: client.table("conversations").select("metadata").eq("id", conversation_id).single().execute()
        )
        existing = (res.data or {}).get("metadata") or {}
        if not isinstance(existing, dict):
            existing = {}
        if existing.get(OPENING_CLAIM_KEY):
            return False
        payload = {**existing, OPENING_CLAIM_KEY: datetime.now(timezone.utc).isoformat()}
        res = await db._run_sync(
            lambda: client.table("conversations")
            .update({"metadata": payload})
            .eq("id", conversation_id)
            .is_(f"metadata->>{OPENING_CLAIM_KEY}", "null")
            .execute(),
            idempotent=False,
        )
        return bool(res.data)
    except Exception as e:
        logger.warning(
            f"[{conversation_id}] proactive opening claim failed ({type(e).__name__}): written without it"
        )
        return None


async def _stored_opening(conversation_id: str, tries: int = 3) -> Optional[dict]:
    """The opening the request that won the claim stored: {"content",
    "created_at"}, waiting a moment for its write; None when it is not there."""
    from app.db import supabase as db

    for attempt in range(tries):
        try:
            client = db.get_client()
            res = await db._run_sync(
                lambda: client.table("messages")
                .select("content, created_at, model_used")
                .eq("conversation_id", conversation_id)
                .eq("role", "ai")
                .order("created_at")
                .limit(1)
                .execute()
            )
        except Exception as e:
            logger.warning(f"[{conversation_id}] stored proactive opening not read ({type(e).__name__})")
            return None
        row = (res.data or [None])[0]
        if isinstance(row, dict) and row.get("model_used") == MODEL_USED and isinstance(row.get("content"), str):
            created_at = row.get("created_at")
            return {"content": row["content"], "created_at": created_at if isinstance(created_at, str) else None}
        if attempt + 1 < tries:
            await asyncio.sleep(0.25)
    return None


async def open_conversation(
    conversation_id: str, trigger: str, trip: Optional[TripContext], site: Optional[str] = None,
    variant: Optional[str] = None, lang: Optional[str] = None, contact: Optional[dict] = None,
) -> Optional[dict]:
    """The visitor answered the card: write the card's words as the bot's
    first message and start the lead with the trip from the page.

    Idempotent: a conversation that already has messages (the visitor's
    active chat was reused, or a retried /init) is left as it is — no
    opening, no seed and no proactive label on a chat the card did not open.
    Two at once write one opening (_claim_opening); the other hands back the
    stored one. Returns {"content", "created_at"} of the stored opening (after
    the output guard), or None when nothing was written. The widget already
    shows the card's words: it takes the stored text and moves its poll cursor
    past `created_at`, so the opening is not shown twice.

    `contact`: the owner's contact test on this chat (contact_field_test.tag: its side and the field the yes
    opened at once), written with the label, so it too lands only on a chat the card opened."""
    from app.db import supabase as db
    from app.services import conversation_service

    if await db.count_messages(conversation_id) > 0:
        return None
    if await _claim_opening(conversation_id) is False:
        # A concurrent /chat/init for this conversation writes the opening,
        # the label and the seed. Its words and time go back to this widget too.
        logger.info(f"[{conversation_id}] proactive opening written by a concurrent /chat/init")
        return await _stored_opening(conversation_id)
    if trigger == "ads":
        # The trip the ads card spoke of, from here on: the opening, the label and the lead's seed say the
        # same cabin and place ("first class fares" opens a lead whose cabin is first, CodeRabbit #272).
        trip = with_keyword(trip)
    # The variant the widget sent back, kept only where it shaped the words (the note with no destination
    # named, the quote card's CONTACT or ROW, the Kayak card's BEAT).
    variant = applied_variant(trigger, trip, variant)
    lang = proactive_i18n.card_lang(lang)
    text, _ = compose(trigger, trip, site, variant, lang)
    row = await conversation_service.add_message(conversation_id, "ai", text, model_used=MODEL_USED, cost=0.0)
    if not isinstance(row, dict):
        # Not saved (db.add_message logged why): the conversation does not
        # have the opening, so nothing may say it does — no label, no page
        # trip that "was shown in your opening message". A plain chat.
        PROACTIVE_HEALTH["open_failures"] += 1
        logger.error(f"[{conversation_id}] proactive opening not saved: the chat goes on as a plain one")
        return None
    PROACTIVE_HEALTH["opened"] += 1
    # The label for the panel and the prompt (email first). Written here and
    # not at creation: /chat/init may hand back the visitor's open chat, and
    # the first-touch merge would label a chat the card never opened.
    await db._merge_conv_metadata(conversation_id, {**init_metadata(trigger, trip, variant, lang), **(contact or {})})
    if trip and not trip.is_empty():
        await seed_lead(conversation_id, trip)
    content = row.get("content")
    created_at = row.get("created_at")
    return {
        "content": content if isinstance(content, str) else text,
        "created_at": created_at if isinstance(created_at, str) else None,
    }


def _entities_from_trip(trip: TripContext) -> dict:
    """The page's search in the shape update_lead_from_entities takes. Trip
    type is left out on purpose: that writer marks it as said by the client.

    The places a page is about (a route page, TripContext.from_the_page) stay
    off the lead: #3823 (27 Nov 2026) opened on a destination page, the lead
    took the page's city as the destination and the bot told the client so;
    they wanted another one. They reach the lead once the client says them
    (app.pipeline.page_place)."""
    ent: dict = {}
    if trip.origin_code and not trip.from_the_page:
        ent["origin"] = trip.origin_code
    if trip.destination_code and not trip.from_the_page:
        ent["destination"] = trip.destination_code
    if trip.depart_date:
        ent["departure_date"] = trip.depart_date.isoformat()
    if trip.return_date:
        ent["return_date"] = trip.return_date.isoformat()
    if trip.passengers:
        ent["passengers"] = trip.passengers
        ent["_children_count"] = trip.children or 0
        ent["_infant_count"] = trip.infants or 0
    # The cabins leads_cabin_class_check takes (_LEAD_CABINS); Premium Economy among them since migration 058.
    if trip.cabin in _LEAD_CABINS:
        ent["cabin_class"] = trip.cabin
    return ent


async def seed_lead(conversation_id: str, trip: TripContext) -> None:
    """Write the page's search onto the lead and record where it came from.

    `trip_notes.page_trip` says the client has not confirmed it yet: the
    prompt shows it as "from the page" and the summary the client confirms
    before the CRM still carries it, so a wrong link is corrected in chat.
    A failure is counted and logged; the chat goes on without the seed."""
    from app.services import lead_service

    entities = _entities_from_trip(trip)
    # The write of the page's search was refused (below): read after the page's trip is marked.
    refused = False
    try:
        lead = await lead_service.ensure_lead(conversation_id)
        if not isinstance(lead, dict):
            raise RuntimeError("no lead row for the conversation")
        if "trip_notes" not in lead:
            # Migration 040 not applied: nothing could say these came from the
            # page, so the prompt would take them as the client's and the CRM
            # would get them unmarked. The opening still shows the search.
            logger.warning(f"[{conversation_id}] proactive lead seed skipped: no trip_notes column to mark the page's search")
            return
        # False: the lead refused the write (lead_service logged it and counted it in lead_writes), and the page's
        # route and dates are not on it: a cabin the table does not take refuses the whole update (Premium
        # Economy before migration 058). That is a failed seed, counted here as one (CodeRabbit #301). The page's
        # search is still kept on trip_notes, where the prompt and the question after the contact read it; its
        # read-back says what landed.
        refused = bool(entities) and not await lead_service.update_lead_from_entities(conversation_id, entities)
        await _mark_page_trip(conversation_id, trip)
    except Exception as e:
        PROACTIVE_HEALTH["seed_errors"] += 1
        PROACTIVE_HEALTH["last_seed_error_at"] = datetime.now(timezone.utc).isoformat()
        logger.error(f"[{conversation_id}] proactive lead seed failed: {type(e).__name__}")
        return
    if refused:
        PROACTIVE_HEALTH["seed_errors"] += 1
        PROACTIVE_HEALTH["last_seed_error_at"] = datetime.now(timezone.utc).isoformat()
        logger.error(f"[{conversation_id}] proactive lead seed failed: the lead refused the page's search "
                     f"({', '.join(sorted(entities))})")


async def _mark_page_trip(conversation_id: str, trip: TripContext) -> None:
    """The page's trip recorded on the lead (trip_notes.page_trip), with what the lead holds of it now ("landed")."""
    from app.db.supabase import get_client, _run_sync
    from app.services.lead_service import lead_lock

    # Under the lead's lock, as every write of the lead (CodeRabbit #305): a trip type the client said between this
    # read and this write would be put back to the page's, its "client" mark taken off.
    lock = lead_lock(conversation_id)
    await lock.acquire()
    try:
        client = get_client()
        res = await _run_sync(
            lambda: client.table("leads").select("*").eq("conversation_id", conversation_id).limit(1).execute()
        )
        if not res.data:
            return
        lead = res.data[0]
        if "trip_notes" not in lead:
            return  # migration 040 not applied: nowhere to say where it came from
        notes = dict(lead.get("trip_notes") or {}) if isinstance(lead.get("trip_notes"), dict) else {}
        update: dict = {}
        if _seeds_trip_type(trip, notes):
            update["trip_type"] = trip.trip_type
            lead = {**lead, "trip_type": trip.trip_type}
        notes["page_trip"] = {
            # The ad's search stays off the lead (TripContext.keyword): the place and the cabin read from it are
            # kept, the words typed are not (CodeRabbit #272, round 3).
            **trip.model_dump(mode="json", exclude_none=True, exclude={"keyword"}),
            "confirmed": False,
            # What the seed wrote, read back now: later the lead cannot tell a
            # field the seed never wrote from one the client set back to the
            # column's default (cabin_class "business"). The trip type goes in the
            # same write as this record, so it is written when the record is.
            "landed": _landed_now(lead, trip) + (["trip_type"] if "trip_type" in update else []),
        }
        update["trip_notes"] = notes
        lead_id = lead["id"]
        await _run_sync(lambda: client.table("leads").update(update).eq("id", lead_id).execute())
    finally:
        lock.release()


def _seeds_trip_type(trip: TripContext, notes: dict) -> bool:
    """The trip type of a search the visitor ran (Kayak, the site's search) goes on the lead with its route and
    dates. #4006 (1 Dec 2026) searched one way, the opening said so, and the lead and the CRM had a round trip with
    no return: the column's default, as on 41 chats from a one-way search between 16 Nov and 1 Dec (22 of them in
    the CRM). Written here and not through update_lead_from_entities, which marks a trip type as the client's
    (trip_notes.trip_type_source, the slot policy's "answered"). Never over one the client said, and never from a
    page the trip is only about (TripContext.from_the_page): its places stay off the lead too."""
    return bool(trip.trip_type) and not trip.from_the_page and notes.get("trip_type_source") != "client"


def _norm(value) -> Optional[str]:
    """A lead or page value as comparable text: "ATL", "2027-05-25", "4", "first"."""
    if value is None or value == "":
        return None
    return str(value).strip()[:10].lower()


# leads.cabin_class's column default: every new lead has it, said or not.
_CABIN_DEFAULT = "business"

# The lead columns the seed writes from the page (_entities_from_trip), and
# the ones the CRM note is about.
_SEED_FIELDS = ("origin_code", "destination_code", "departure_date", "return_date", "passengers", "cabin_class")
_ROUTE_AND_DATES = ("origin_code", "destination_code", "departure_date", "return_date")


def _pairs(lead: dict, trip: TripContext) -> dict:
    """Each seeded field as (on the lead, from the page), comparable; only the
    fields the page gave. A cabin the lead cannot take (_LEAD_CABINS) is never
    written on it: nothing to compare."""
    page = {
        "origin_code": trip.origin_code,
        "destination_code": trip.destination_code,
        "departure_date": trip.depart_date.isoformat() if trip.depart_date else None,
        "return_date": trip.return_date.isoformat() if trip.return_date else None,
        "passengers": trip.passengers,
        "cabin_class": trip.cabin if trip.cabin in _LEAD_CABINS else None,
    }
    return {f: (_norm(lead.get(f)), _norm(page[f])) for f in _SEED_FIELDS if page[f] is not None}


def _landed_now(lead: dict, trip: TripContext) -> list[str]:
    """The page's fields the lead holds right after the seed: what it wrote.
    A cabin equal to the column's default counts: the lead says the same as
    the page, written or not."""
    return [f for f, (have, page) in _pairs(lead, trip).items() if have == page]


def _recorded_landed(lead: dict) -> Optional[list[str]]:
    """What the seed wrote, as recorded with the page trip; None when not recorded."""
    notes = lead.get("trip_notes")
    page = notes.get("page_trip") if isinstance(notes, dict) else None
    landed = page.get("landed") if isinstance(page, dict) else None
    if not isinstance(landed, list):
        return None
    return [f for f in landed if f in _SEED_FIELDS or f == "trip_type"]


def _unseeded_side(trip: TripContext, side: str) -> bool:
    """The page names this side of the route ("origin", "destination") and the seed never writes it on the
    lead: a city named only in words, or any place of a page the trip is about (_entities_from_trip)."""
    name, code = getattr(trip, f"{side}_name"), getattr(trip, f"{side}_code")
    return bool(name or code) and (trip.from_the_page or not code)


def _page_state(lead: dict, trip: TripContext, fields: tuple = _SEED_FIELDS) -> str:
    """How the lead stands against what the page seeded, over `fields` (all
    the seeded ones for the prompt, route and dates for the CRM note):

    - "changed": the client changed one of them (another route, other dates,
      other travellers or another cabin, or dropped the return) — the lead's
      own fields are the truth now;
    - "held": the lead still holds what the seed wrote of them;
    - "absent": the seed wrote none of them — the page is all the bot knows.

    The seed writes only the page's values, so another value on the lead is
    the client's. Two cases need to know what the seed wrote: a field now
    empty (the client cleared it, or the seed never wrote it), and the cabin
    "business", the column's default on every new lead (the client chose it,
    or nobody did). The seed records what it wrote ("landed"); a page trip
    without the record counts the seed as written when the lead holds any of
    the page's fields, the cabin "business" aside (one update writes them
    all or none)."""
    # A route the page named only in words, or a place the page is about (a
    # route page, TripContext.from_the_page), is never written on the lead by
    # the seed: a code there is one the client gave. Unless it is the page's
    # own code and a seed from before #3823 wrote it: it recorded so, or it
    # was older than the record and the fallback below reads it (CodeRabbit
    # #291).
    every = _pairs(lead, trip)
    recorded = _recorded_landed(lead)
    # The trip type the seed wrote (_seeds_trip_type) and another on the lead now: the client's (a one-way search,
    # then a round trip and its return said in chat). A seed from before it was written recorded none: its lead holds
    # the column's default, which says nothing.
    if (recorded is not None and "trip_type" in recorded and trip.trip_type
            and _norm(lead.get("trip_type")) != _norm(trip.trip_type)):
        return "changed"
    for side in ("origin", "destination"):
        column = f"{side}_code"
        if not (_unseeded_side(trip, side) and lead.get(column)):
            continue
        have, page = every.get(column, (None, None))
        if page is not None and have == page and (recorded is None or column in recorded):
            continue
        return "changed"
    if recorded is None:
        seeded = any(have is not None and not (f == "cabin_class" and have == _CABIN_DEFAULT)
                     for f, (have, _) in every.items())
        wrote = set(every) if seeded else set()
    else:
        wrote = set(recorded)
    pairs = {f: p for f, p in every.items() if f in fields}
    for f, (have, page) in pairs.items():
        if have == page:
            continue
        untouched = have is None or (f == "cabin_class" and have == _CABIN_DEFAULT)
        if not untouched or f in wrote:
            return "changed"
    return "held" if any(have == page and f in wrote for f, (have, page) in pairs.items()) else "absent"


def _unconfirmed_page_trip(lead: Optional[dict]) -> Optional[TripContext]:
    """The page's search kept on the lead, while the client has not confirmed it."""
    if not isinstance(lead, dict):
        return None
    notes = lead.get("trip_notes")
    if not isinstance(notes, dict):
        return None
    page = notes.get("page_trip")
    if not isinstance(page, dict) or page.get("confirmed"):
        return None
    try:
        return TripContext(**{k: v for k, v in page.items() if k not in ("confirmed", "landed", "taken")})
    except Exception as e:
        logger.warning(f"page_trip unreadable ({type(e).__name__}) — no page line")
        return None


def page_trip_line(lead: Optional[dict]) -> Optional[str]:
    """The VISITOR CONTEXT line for a search the page gave us, or None."""
    trip = _unconfirmed_page_trip(lead)
    if trip is None or _page_state(lead, trip) == "changed":
        return None
    line = _trip_line(trip)
    if not line:
        return None
    if trip.from_the_page:
        # #3823 (27 Nov 2026): "treat it as known" made the page's city the client's trip, and the bot told
        # them so; they wanted another one. A page is what they were reading, not what they asked for.
        return (
            f"From the page the chat opened on, not the client's words: {line}. Until the client says it is "
            "their trip (they name it, or say yes when you ask), ask once, naturally, whether it is what they "
            "have in mind, and never state it as their route. If they name another place, theirs wins."
        )
    return (
        f"From the page (the client's own search, already shown in your opening message): {line}. "
        "Treat it as known and do not ask for it again; if the client changes anything, "
        "the client's words win."
    )


def page_trip_note(lead: Optional[dict]) -> Optional[str]:
    """The CRM line for a lead the abandoned-lead job sends while its route
    and dates are still the page's: the client never confirmed them in chat,
    so the consultant checks them first. Only the route and the dates count
    here: a client who changed the travellers or the cabin still never
    confirmed the route and the dates.

    The places the card offered, the client's contact left under it (places_taken), count side by side: each side the
    write put on the lead keeps the line while the lead still holds it, whatever the client said of the other side
    (their own origin "ORD" and the page's "FRA" go as ORD → FRA, FRA not confirmed; CodeRabbit #321). A side the
    client replaced since drops out alone: both taken, JFK replaced by ORD, and FRA still goes as not confirmed."""
    trip = _unconfirmed_page_trip(lead)
    if trip is None:
        return None
    taken = _page_trip_record(lead).get("taken")
    if taken:
        sides = [side for side in _taken_sides(lead, taken) if _norm(lead.get(side)) == _norm(getattr(trip, side))]
        if not sides:
            return None  # nothing taken, or the client has replaced all of it since
        what = {"destination_code": "Destination", "origin_code": "Origin"}.get(sides[0]) if len(sides) == 1 else "Route"
        return (f"{what} from the page the client came from: the card offered its fares and the client left a contact "
                "under it, not confirmed in chat")
    if _page_state(lead, trip, _ROUTE_AND_DATES) != "held":
        return None
    where = "the Kayak link" if trip.source == "kayak" else "the page"
    return f"Route and dates from {where} the client came from, not confirmed in chat"


def _taken_sides(lead: dict, taken: dict) -> list[str]:
    """The sides of the route places_taken wrote, as its record says ("sides"); for a record without them, the sides
    of the page's trip that landed."""
    sides = taken.get("sides")
    if not isinstance(sides, list):
        sides = [f for f in (_recorded_landed(lead) or []) if f in ("origin_code", "destination_code")]
    return sorted(f for f in sides if f in ("origin_code", "destination_code"))


def _page_trip_record(lead: Optional[dict]) -> dict:
    """The page's trip as recorded on the lead (trip_notes.page_trip), {} when there is none."""
    notes = lead.get("trip_notes") if isinstance(lead, dict) else None
    page = notes.get("page_trip") if isinstance(notes, dict) else None
    return page if isinstance(page, dict) else {}


# The questions after the contact that name a place only the page gave (card_words.next_detail): their client left a
# contact under the card that offered that place's fares.
_TAKEN_ASKS = ("confirm", "confirm_only", "from_city")


def _taken_notes(lead_after: dict, trip: TripContext, taken: dict) -> dict:
    """The lead's trip_notes as places_taken writes them: the page's trip, what the lead holds of it once the places are
    on it ("landed": the trip type the seed wrote stays marked), and how the client took them ("taken", with the
    "sides" the write put on the lead)."""
    raw = lead_after.get("trip_notes")
    notes = dict(raw) if isinstance(raw, dict) else {}
    before = notes.get("page_trip") if isinstance(notes.get("page_trip"), dict) else {}
    typed = ["trip_type"] if "trip_type" in (before.get("landed") or []) else []
    notes["page_trip"] = {
        **trip.model_dump(mode="json", exclude_none=True, exclude={"keyword"}),
        "confirmed": False,
        "landed": _landed_now(lead_after, trip) + typed,
        "taken": taken,
    }
    return notes


async def places_taken(conv: Optional[dict], lead: Optional[dict]) -> Optional[dict]:
    """The lead as it leaves for the CRM, with the page's place the client took with the card.

    0.1 of the tracking list (8 Dec 2026): a route page's card offers "the fares for Frankfurt", the client leaves a
    contact in its field and goes. The places a page is about stay off the lead until the client says them (#3823,
    _entities_from_trip), so 39 of the month's 172 such chats reached the CRM as "AAA → AAA", the agent left to guess
    which fares to send. The contact left under the card is the client's yes to the place it named; the question after
    it ("Are you looking to fly to Frankfurt?", card_words.next_detail) asks the rest. When the client wrote nothing
    after that question, the lead takes the page's places for the sides it has none of, recorded as the page's
    (trip_notes.page_trip: "landed", "taken"), and the CRM note says they were not confirmed in chat (page_trip_note).
    A client who answered is read by the answer's own paths (after_contact.answer_to_ask, the AI's tool), never here.

    The places and their record go in one write, under the lead's lock, from the lead as it stands then
    (lead_service.fill_route_from_page, CodeRabbit #321): a side the client wrote meanwhile is never written over, a
    route never ends where it starts, and a lead with no trip_notes column (migration 040) takes nothing, since nothing
    could say the places are the page's.

    Returns the lead to send: the one the write left, its places with their record (never read again: a read that
    failed would send the places without the record, CodeRabbit #321). When the lead as it stands under the lock has
    nothing for the page to fill, that row: what the client wrote since the caller read the lead (their destination,
    say) goes to the CRM, never the older copy, and it is not counted as places taken (CodeRabbit #321). As given
    otherwise. A write that fails, or messages that cannot be read, are counted (places_taken_failed,
    places_taken_unread) and the lead goes as it was."""
    from app.db import supabase as db
    from app.pipeline.after_contact import ASK_KEY
    from app.services import lead_service

    if not isinstance(lead, dict) or not isinstance(conv, dict) or not conv.get("id"):
        return lead
    cid = str(conv["id"])
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    ask = meta.get(ASK_KEY)
    if not isinstance(ask, dict) or ask.get("next") not in _TAKEN_ASKS or not ask.get("code"):
        return lead
    if not ask.get("user_message_id") or not ask.get("at"):
        return lead  # no contact kept under the card, or no time to read an answer from
    raw = meta.get("proactive_trip")
    trip: Optional[TripContext] = None
    if isinstance(raw, dict):
        try:
            trip = TripContext(**raw)
        except Exception as e:  # noqa: silent — logged and counted below; the lead goes as it was
            logger.warning(f"[{cid}] places taken: the stored trip is unreadable ({type(e).__name__})")
    if trip is None or not trip.from_the_page or trip.destination_code != str(ask["code"]).upper():
        if trip is None:
            PROACTIVE_HEALTH["places_taken_failed"] += 1
        return lead
    if "trip_notes" not in lead:
        logger.warning(f"[{cid}] places taken: no trip_notes column to mark the page's places: the lead goes as it was")
        return lead
    if lead.get("destination_code") and lead.get("destination_code") != trip.destination_code:
        return lead  # another destination: the client's, and the page's places are no part of it
    if lead.get("destination_code") and (lead.get("origin_code") or not trip.origin_code):
        return lead  # nothing the page gives that the lead has none of
    try:
        after = await db.get_messages_after(cid, str(ask["at"]), raise_errors=True)
    except Exception as e:  # noqa: silent — logged and counted; no answer read means no place written
        PROACTIVE_HEALTH["places_taken_unread"] += 1
        logger.warning(f"[{cid}] places taken: the messages after the question could not be read "
                       f"({type(e).__name__}): the lead goes as it was")
        return lead
    if any(isinstance(m, dict) and m.get("role") == "user" for m in after or []):
        return lead  # the client answered: their words decide, on their own paths
    taken = {"by": "card", "ask": ask.get("next"), "at": datetime.now(timezone.utc).isoformat()}
    filled = await lead_service.fill_route_from_page(
        cid, trip.origin_code, trip.destination_code,
        notes_for=lambda lead_after, wrote: _taken_notes(lead_after, trip, {**taken, "sides": sorted(wrote)}),
        contacts={k: conv.get(k) for k in ("visitor_name", "visitor_email", "visitor_phone")})
    if filled is None:
        PROACTIVE_HEALTH["places_taken_failed"] += 1
        logger.error(f"[{cid}] places taken: the page's places were not written (see the lead write above): "
                     "the lead goes as it was")
        return lead
    if not filled.written:
        # Nothing to fill in the lead as it stands now: that row goes, with what the client wrote meanwhile; with no
        # row, the lead as it was.
        return filled.lead or lead
    PROACTIVE_HEALTH["places_taken"] += 1
    return filled.lead
