"""The Kayak card's yes as the last step of the request: an A/B of the words above the email field (30 Nov 2026).

Codex's Kayak analysis (30 Nov), the owner: "ia mai fă și asta". BBC on phones, 23-29 Nov (PostHog): the Kayak card was
shown in 3,924 visits and answered in 128. After the yes the email field opened by itself in 101 of them, and a contact
went out from it in 65. Most of the other 36 closed the chat 5 to 30 seconds after the field opened; a few went to the
site's own quote form, and one was refused twice on what they typed. Above the field the chat said the trip back again,
why the fares are private, and only then "What's your email address?" (card_words.confirm).

The test, on the Kayak card that says the whole trip back, with the field opened at once (contact_field_test, the
base), in English:

- TRIP: one line that ties the address to the trip the visitor chose, "Where should we email your Toronto–Budapest
  quote?" (card_words.confirm_trip), and the field's button says "Send my request" (the offer's `confirm.send`);
- NOW: the words and the button as they are.

The card, its yes, the field and what follows the contact are the same on both sides. A visitor keeps their side
across visits (bucketed by visitor id, salted apart from every other test: app.experiments). KAYAK_YES_STEP_PERCENT
(app_settings.flags, 50 by default) is the TRIP share; 0 stops the test (no side named, the words as they are) and 100
makes TRIP the words for everyone, without a deploy. Only a widget that draws the field's button as the server names it
(the offer's `send_label`) takes part: a widget cached from before is on neither side.

The side is named on the card's answer (`yes_step`, both sides, so PostHog reads them apart from the card on), sent back
at /chat/init and written on the chat's metadata only when it is this visitor id's side now, as the contact test does:
the yes is answered (card_buttons._yes) and stored with the same words the widget showed. scripts/kayak_yes_step.sql
reads the chats per side in the database; scripts/kayak_yes_step_posthog.sql reads the cards, the field (the widget's
chat_channel_typed, _refused, _left, _given) and the site's own quote form per side in PostHog, each visit once.
"""

from __future__ import annotations

import logging
from typing import Optional

from app.flags import flag

logger = logging.getLogger(__name__)

EXPERIMENT = "kayak_yes_step"
PERCENT_FLAG = "KAYAK_YES_STEP_PERCENT"
PERCENT_DEFAULT = 50
TRIP, NOW = "trip", "now"
SIDES: tuple[str, ...] = (TRIP, NOW)
# The chat's metadata, server-made: the widget's own metadata never carries it (allowed_widget_metadata).
KEY = "yes_step"
# The field's button on the TRIP side: the request is sent with the address (Codex's words, English).
SEND_LABEL = "Send my request"

YES_STEP_HEALTH: dict[str, int] = {
    "trip": 0,            # Kayak cards answered on the TRIP side
    "now": 0,             # ... on the NOW side
    "words_missing": 0,   # a card in the test's place in Spanish or French: no words yet, on neither side
    "not_tagged": 0,      # /chat/init named a side that is not this visitor id's now (the switch moved): words as before
}


def percent() -> int:
    """The TRIP share, 0-100; 0 when the switch does not read (logged): the words as they are."""
    try:
        return max(0, min(100, int(flag(PERCENT_FLAG, PERCENT_DEFAULT))))
    except (TypeError, ValueError) as e:
        logger.warning(f"[yes-step] {PERCENT_FLAG} unreadable ({type(e).__name__}): the test does not run")
        return 0


def side(visitor_id: Optional[str]) -> Optional[str]:
    """TRIP or NOW while the test runs, stable per visitor id; None when it does not run or there is no id."""
    from app.experiments import in_arm

    p = percent()
    if p <= 0 or not visitor_id:
        return None
    return TRIP if in_arm(EXPERIMENT, visitor_id, p) else NOW


def offered_side(
    visitor_id: Optional[str], trigger: str, whole: bool, variant: Optional[str], lang: Optional[str],
    field_at_once: bool, send_label: bool,
) -> Optional[str]:
    """The side of a card's answer: the Kayak card that says the whole trip back, with its usual words (no tested
    sentence of the card's own, such as BEAT), whose yes opens the field at once, in a widget that draws the server's
    button. In Spanish or French no side (no words yet), counted. Anything else None: nothing changes."""
    if trigger != "kayak" or not whole or variant or not field_at_once or not send_label:
        return None
    s = side(visitor_id)
    if s is None:
        return None
    if lang:
        YES_STEP_HEALTH["words_missing"] += 1
        return None
    YES_STEP_HEALTH[s] += 1
    from app.ab import exposure

    # Both sides alike, where they part: the test is read over every visitor offered the step (app.ab.exposure).
    exposure.record(EXPERIMENT, visitor_id, s, context=trigger)
    return s


def tag(meta: dict, visitor_id: Optional[str], said: Optional[str]) -> None:
    """At /chat/init of a chat the Kayak card opened: the side the widget was told (`said`), written only when it is
    this visitor id's side now. None said: nothing (a card out of the test, or a widget from before)."""
    if said not in SIDES:
        return
    s = side(visitor_id)
    if s != said:
        YES_STEP_HEALTH["not_tagged"] += 1
        logger.info(f"[yes-step] side {said} named at init is not the visitor's now ({s}): the words as before")
        return
    meta[KEY] = s


def of(meta: Optional[dict]) -> Optional[str]:
    """The chat's side (TRIP | NOW), or None: out of the test."""
    m = meta if isinstance(meta, dict) else {}
    s = m.get(KEY)
    return s if s in SIDES else None


def health() -> dict:
    return {"percent": percent(), **YES_STEP_HEALTH}
