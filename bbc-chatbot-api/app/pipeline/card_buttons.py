"""The buttons after the card, answered without the model (18 Nov 2026, "12 probleme Kayak și chat").

The widget sends each tap as the client's message with `button` beside it (ChatRequest.button):

- ``yes``: the card's yes, on a card that said the whole trip back (proactive.full_trip). Answered at
  once with the trip said back, what happens next and where to write (card_words.confirm, A2/ADR-10a):
  the model came in at 6.4 s with "best email to start?", and 7 of the 25 card chats ended there.
  Only the conversation's first answer: a yes typed later is the model's. On the field side of the
  owner's contact test (22 Nov, app.services.contact_field_test) the words ask for the one contact of
  the field the widget opened with them, and "Get a fare quote" on a card that knew no whole trip is
  answered the same way, contact first (card_words.contact_first).
- ``sms`` / ``email``: the contact the client left on the channel they picked (the owner, 18 Nov:
  the client says where the agent writes; 20 Nov: SMS in place of WhatsApp). It lands where the CRM,
  the panel and the agent read it (the conversation row, through lead_service), with the channel on the
  lead — an SMS is the lead's "text" wish, the one a client who types "text me" already has — and the
  client is told when the agent writes (the Team line's promise). No second contact is asked for (ADR-5,
  ADR-8). A message with no number or no email the server can read is answered here too, never by the model
  (25 Nov: the model told a client "Email's captured" for an email typed with stars, and nothing was kept): the
  same channel is asked again (card_words.contact_unreadable), the client's words saved first, and counted.
- ``whatsapp``: the same, from a widget cached from before SMS (a day at most): that client chose WhatsApp
  in a field that said so, and is answered and noted as WhatsApp.
- ``wait``: "I'll wait here" (only offered while the team is at work, ADR-5b): the conversation joins the
  line for a person, and "about a minute" is promised only while an agent is online (B2, ADR-6e).
- ``keep_dates`` / ``near_dates`` / ``change_trip``: the buttons under the dates question after the contact (30 Nov
  2026, the owner; card_words.dates_question): the choice put on the lead the agent reads, said back once it is kept,
  and the one question after it ("Would a day or two either side work?", "What would you like to change?").

before_you_go (B1, ADR-6d) is the one message for a client with no contact who is leaving, asked for by
the widget (tab hidden, idle, chat closed) and checked here: no contact on the row, said once per
conversation. Since 25 Nov (lever 6 of "Mai multe chaturi și leaduri") also after an agent wrote, when the
client leaves the chat or the page without answering the agent's newest message: on 17-24 Nov 54 clients
wrote nothing after an agent's first message, and the before-you-go reached none of them. A client who
answered the agent is the agent's to ask.

The prompt never sees these turns' replies as its own words to change: they are templates, stored as
such, and the output guard still reads them on the way in (db.add_message).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional

from app.models.chat import ChatRequest, ChatResponse
from app.services.card_words import DATES_KINDS

logger = logging.getLogger(__name__)

BUTTONS: tuple[str, ...] = ("yes", "sms", "whatsapp", "email", "wait", *DATES_KINDS)
# The buttons that leave a number, and the lead's wish each one is (entity_extractor's channel words).
_PHONE_CHANNEL: dict[str, str] = {"sms": "text", "whatsapp": "whatsapp"}
MODEL_USED = "template"

CARD_BUTTONS_HEALTH: dict = {
    "yes": 0, "contact_first": 0, "sms": 0, "whatsapp": 0, "email": 0, "wait": 0, "fell_through": 0, "save_failures": 0,
    "contact_not_saved": 0, "before_you_go": 0, "before_you_go_skipped": 0, "before_you_go_too_long": 0,
    # Lever 6 (25 Nov): said after an agent's unanswered message; said as the chat closed under a question for
    # the contact (the field left empty, lever 5's gap); not said because the newest words could not be read.
    "before_you_go_after_agent": 0, "before_you_go_after_ask": 0, "before_you_go_unread": 0,
    "goodbye_asked": 0, "goodbye_no_contact": 0, "channel_not_noted": 0,
    # A channel's contact the server could not read: asked again, never confirmed (25 Nov).
    "contact_unreadable": 0,
    # The question after the contact (29 Nov, AFTER_CONTACT_NEXT_DETAIL): the answers by the words shown, the
    # new arm's that fell back to the old words (the lead could not be read), and the asks not recorded on the
    # conversation (the funnel misses them: scripts/after_contact_tracking.sql).
    "after_contact_next": 0, "after_contact_same": 0, "after_contact_lead_unread": 0, "after_contact_unrecorded": 0,
    # The buttons under the dates question (30 Nov): each tap; the choices the lead did not take (the client is told
    # the agent reads the answer in the chat, nothing said kept); the taps on a question no longer waiting (the model
    # answers them as typed).
    "keep_dates": 0, "near_dates": 0, "change_trip": 0, "dates_not_kept": 0, "dates_unasked": 0,
    # "Different destination" under "For Amsterdam, what city would you fly from?" (AFTER_CONTACT_CITY_FIRST), and the
    # taps whose new question could not be recorded (both ends asked instead).
    "other_destination": 0, "other_destination_unrecorded": 0,
}

# The A/B of the question after the contact (card_words.next_detail): the share of conversations, by their id,
# whose answer asks for the detail the request lacks; the others get the words as they were. Salted apart from
# every other test (experiments.bucket). 0 turns it off without a deploy.
AFTER_CONTACT_EXPERIMENT = "after_contact_next_detail"
AFTER_CONTACT_PERCENT_FLAG = "AFTER_CONTACT_NEXT_DETAIL_PERCENT"
AFTER_CONTACT_PERCENT_DEFAULT = 50
NEXT_ARM, SAME_ARM = "next", "same"
# Where the conversation keeps what was asked (metadata), for the answer (after_contact.answer_to_ask) and the
# funnel.
ASK_KEY = "after_contact_ask"


def after_contact_arm(cid: Optional[str]) -> str:
    """NEXT_ARM for the share AFTER_CONTACT_NEXT_DETAIL_PERCENT of conversations, SAME_ARM for the others."""
    from app.experiments import in_arm
    from app.flags import flag

    try:
        percent = int(flag(AFTER_CONTACT_PERCENT_FLAG, AFTER_CONTACT_PERCENT_DEFAULT))
    except (TypeError, ValueError) as e:
        logger.warning(f"[card-buttons] {AFTER_CONTACT_PERCENT_FLAG} unreadable ({type(e).__name__}): the words as before")
        percent = 0
    return NEXT_ARM if in_arm(AFTER_CONTACT_EXPERIMENT, cid, percent) else SAME_ARM

_PRICE_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(k)?\b", re.I)

# The email of a channel's message, read the way the widget's field checks it (bbc-widget channel.ts validEmail, the
# same pattern and the same cases in both suites): the one word with an @ in it, taken whole or not at all. EMAIL_RE
# alone finds no email in "j***@gmail.com", which the field let through (25 Nov), and takes "doe@gmail.com" out of
# "john*doe@gmail.com".
_CHANNEL_EMAIL_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._%+-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
CHANNEL_EMAIL_MAX = 120


def channel_email(message: Optional[str]) -> Optional[str]:
    """The email a channel's message carries ("Email: client@example.com · Price seen: 4,200"), lower-cased, or None
    when its one word with an @ is not an email whole (or it has none, or two)."""
    words = [w for w in (message or "").split() if "@" in w]
    if len(words) != 1 or len(words[0]) > CHANNEL_EMAIL_MAX or not _CHANNEL_EMAIL_RE.fullmatch(words[0]):
        return None
    return words[0].lower()


def price_from(raw: Optional[str]) -> Optional[str]:
    """The price the client typed in the optional field, as the lead keeps prices ("$4,200"), or None."""
    if not raw:
        return None
    m = _PRICE_RE.search(str(raw)[:40])
    if not m:
        return None
    from app.pipeline.entity_extractor import _normalize_amount

    return _normalize_amount(m.group(1), m.group(2))


def _trip(meta: dict):
    from app.models.trip_context import TripContext

    raw = meta.get("proactive_trip")
    if not isinstance(raw, dict):
        return None
    try:
        return TripContext(**raw)
    except Exception as e:  # noqa: silent — logged; no trip means the model answers, as before
        logger.warning(f"[card-buttons] stored trip unreadable ({type(e).__name__})")
        return None


def _lang(meta: dict) -> Optional[str]:
    from app.services.proactive_i18n import card_lang

    return card_lang(meta.get("client_lang"))


def _team_online() -> bool:
    try:
        from app.services.closing import is_within_team_hours

        return is_within_team_hours()
    except Exception as e:  # noqa: silent — logged; unknown hours promise the vaguer time
        logger.warning(f"[card-buttons] team hours unknown ({type(e).__name__}): the vaguer promise")
        return False


async def _save(cid: str, role: str, text: str, model_used: Optional[str] = None) -> Optional[dict]:
    from app.services import conversation_service

    row = await conversation_service.add_message(
        cid, role, text, **({"model_used": model_used, "cost": 0.0} if model_used else {}),
    )
    if not isinstance(row, dict):
        CARD_BUTTONS_HEALTH["save_failures"] += 1
        logger.error(f"[{cid}] card button: the {role} message was not saved")
        return None
    return row


def _response(cid: str, row: Optional[dict], text: str, buttons: list[dict], model_used: str) -> ChatResponse:
    content = row.get("content") if isinstance(row, dict) and isinstance(row.get("content"), str) else text
    return ChatResponse(
        conversation_id=cid, message=content, type="template", model_used=model_used, cost=0.0,
        quick_replies=[b["label"] for b in buttons] or None, buttons=buttons or None,
        message_id=(row or {}).get("id"), created_at=(row or {}).get("created_at"),
    )


async def answer(req: ChatRequest, message: str, request_meta: Optional[dict] = None) -> Optional[ChatResponse]:
    """The reply to a tapped button, or None when the model answers this message as before."""
    if req.button not in BUTTONS or not req.conversation_id:
        return None
    from app.db import supabase as db

    cid = req.conversation_id
    conv = await db.get_conversation_simple(cid)
    if not conv:
        return None
    meta = conv.get("metadata") or {}
    meta = meta if isinstance(meta, dict) else {}
    if meta.get("chat_channel") == "whatsapp":
        return None  # no card and no channel choice on WhatsApp: the number is the chat's (whatsapp_channel)
    if req.button == "yes":
        out = await _yes(cid, message, meta)
    elif req.button == "wait":
        out = await _wait(cid, message, meta, req.tunnel)
    elif req.button in DATES_KINDS:
        out = await _dates_choice(cid, req.button, message, meta)
    else:
        out = await _channel(cid, req.button, message, meta, request_meta or {}, req.price_seen)
    if out is None:
        CARD_BUTTONS_HEALTH["fell_through"] += 1
    return out


async def _yes(cid: str, message: str, meta: dict) -> Optional[ChatResponse]:
    """The card's yes, answered at once on a card that said the whole trip back (A2). On the field side of the
    owner's contact test (contact_field_test.field_of: the field the widget opened with it), the words ask for that
    one contact, and "Get a fare quote" on a card that knew no whole trip (CONTACT_FIRST_TRIGGERS) is answered too,
    contact first. Anything else is the model's, as before."""
    from app.db import supabase as db
    from app.services import card_words, contact_field_test, proactive, yes_step_test

    trigger = meta.get("proactive_trigger")
    trip = _trip(meta)
    field = contact_field_test.field_of(meta)
    whole = proactive.full_trip(trip)
    # As the card's answer had it (proactive._with_after_words): never under the note's bandit question.
    first = (
        not whole and field is not None and trigger in proactive.CONTACT_FIRST_TRIGGERS
        and proactive.applied_variant(trigger, trip, meta.get("proactive_variant")) is None
    )
    text = ""
    buttons: list[dict] = []
    if not trigger or not (whole or first):
        return None
    if await db.count_messages(cid, role="user") > 0:
        return None  # only the conversation's first answer: a later yes is the model's
    lang = _lang(meta)
    if whole:
        beat = proactive.applied_variant(trigger, trip, meta.get("proactive_variant")) == proactive.BEAT
        if field and yes_step_test.of(meta) == yes_step_test.TRIP:
            # The yes-step test's TRIP side: the line the widget showed with the field (proactive._with_after_words).
            text = card_words.confirm_trip(proactive.route_words(trip), field)
        else:
            text = card_words.confirm(proactive.trip_line(trip, lang) or "", lang, beat=beat, field=field)
        buttons = card_words.confirm_buttons(lang, _team_online())
    else:
        text = card_words.contact_first(lang, field or "")
        buttons = card_words.contact_first_buttons(lang, _team_online())
    if await _save(cid, "user", message) is None:
        # The tap was not kept (counted in save_failures): nothing is answered over a history without it, and the
        # model's turn saves it and answers instead (CodeRabbit #273).
        return None
    row = await _save(cid, "ai", text, proactive.MODEL_USED)
    CARD_BUTTONS_HEALTH["yes" if whole else "contact_first"] += 1
    return _response(cid, row, text, buttons, proactive.MODEL_USED)


async def _channel(
    cid: str, kind: str, message: str, meta: dict, request_meta: dict, price_seen: Optional[str],
) -> Optional[ChatResponse]:
    from app.services import card_words, lead_service
    from app.services.phone_country import country_hint

    country = country_hint({**meta, **request_meta})
    contact: Optional[str] = None
    if kind in _PHONE_CHANNEL:
        from app.pipeline.callback_intent import find_phone

        contact = find_phone(message, country)
        if not contact:
            return await _unreadable(cid, kind, message, meta)
        entities = {"phone": contact, "_phone_country": country}
    else:
        contact = channel_email(message)
        if not contact:
            return await _unreadable(cid, kind, message, meta)
        entities = {"email": contact}
    # The contact lands on the conversation row (the CRM gate, the abandoned push and the panel read it),
    # before anything is said: "Done — an agent will email you" only once it is kept. A failed write goes
    # to the model's turn instead, which saves the message and tries the contact again (CodeRabbit #270).
    if not await lead_service.update_lead_from_entities(cid, entities):
        CARD_BUTTONS_HEALTH["contact_not_saved"] += 1
        logger.error(f"[{cid}] card button: the {kind} contact was not saved, the model answers")
        return None
    # The client's words with the contact kept: the question after it names this message (_record_ask).
    said = await _save(cid, "user", message)
    price = price_from(price_seen)
    # Not written after a retry: the client is answered all the same (the number is on the conversation), and
    # the count says the lead may still read an older wish.
    if not await _note_channel(cid, kind, contact, price):
        CARD_BUTTONS_HEALTH["channel_not_noted"] += 1
        logger.error(f"[{cid}] card button: the {kind} wish is not on the lead after a retry")
    from app.services.routing import queue_for_person

    await queue_for_person(cid, reason=f"{kind} request")
    if kind in _PHONE_CHANNEL:
        from app.pipeline.orchestrator import _fire_and_forget
        from app.services.tasks_service import withdraw_call_tasks

        _fire_and_forget(withdraw_call_tasks(cid))
    from app.services.closing import agents_online_now, note_agents_online

    await note_agents_online()
    lead, lead_read = await _lead_for_the_question(cid)
    trip = _trip(meta)
    arm = after_contact_arm(cid)
    from app.ab import exposure

    # Both arms alike, by the arm assigned (the NEXT arm whose lead did not read still counts as NEXT): the test is
    # read over every conversation that reached the question (app.ab.exposure).
    exposure.record(AFTER_CONTACT_EXPERIMENT, cid, arm, site=meta.get("site") if isinstance(meta, dict) else None,
                    context=kind)
    ask = card_words.next_detail(trip, lead)
    # A city only the page named, and the city first (AFTER_CONTACT_CITY_FIRST, off): one question a city answers,
    # "For Amsterdam, what city would you fly from?". Both arms record it: the control's record is what the new words
    # would have asked.
    if ask.kind == "confirm" and ask.place and card_words.city_first():
        ask = ask._replace(kind="from_city")
    # The route and the dates known (30 Nov 2026, the owner): keep them, or check nearby dates too, three buttons.
    dates = card_words.trip_dates(trip, lead) if ask.kind == "flex" else None
    lang, team, agent = _lang(meta), _team_online(), agents_online_now()
    buttons: list[dict] = []
    if arm == NEXT_ARM and lead_read:
        shown = NEXT_ARM
        if dates is not None:
            text = card_words.dates_question(kind, lang, dates, team, agent_online=agent)
            buttons = card_words.dates_buttons(lang, dates)
        else:
            text = card_words.channel_done_next(kind, contact, lang, team, ask.kind, ask.place, agent_online=agent)
            if ask.kind == "from_city":
                buttons = card_words.from_city_buttons(lang)
    else:
        if arm == NEXT_ARM:
            # What the request lacks is not known without the lead: the words as before, counted.
            CARD_BUTTONS_HEALTH["after_contact_lead_unread"] += 1
        shown = SAME_ARM
        # A destination known (the page's search or the lead's): the extras; without one, the trip (#3355: the row
        # beside the quote form took an email and asked "Anything they should know?" about a trip nobody said).
        # An unread lead asks for the extras, as before.
        trip_known = _names_a_destination(trip) or not lead_read or _lead_trip(lead) is not None
        text = card_words.channel_done(kind, contact, lang, team, trip_known=trip_known, agent_online=agent)
    row = await _save(cid, "ai", text, MODEL_USED)
    CARD_BUTTONS_HEALTH[kind] += 1
    CARD_BUTTONS_HEALTH[f"after_contact_{shown}"] += 1
    await _record_ask(cid, arm, shown, ask, row, dates, said)
    return _response(cid, row, text, buttons, MODEL_USED)


async def _lead_for_the_question(cid: str) -> tuple[Optional[dict], bool]:
    """(the lead, True) for the question after the contact; (None, False) when it could not be read (logged)."""
    from app.services import lead_service

    try:
        lead = await lead_service.get_or_create_lead(cid)
    except Exception as e:  # noqa: BLE001 — logged; returned as unread, the words as before
        logger.warning(f"[{cid}] card button: lead unread for the next question ({type(e).__name__})")
        return None, False
    return (lead if isinstance(lead, dict) else None), isinstance(lead, dict)


async def _record_ask(cid: str, arm: str, shown: str, ask, row: Optional[dict], dates=None,
                      said: Optional[dict] = None) -> bool:
    """What the answer after the contact asked, on the conversation (metadata.after_contact_ask): the arm and the
    words shown, the kind of question (both arms: the control's is what the new words would have asked, for the
    funnel), what its answer fills, the place it names, the dates it said back (the dates question: the answer to
    "Keep these dates" says them again) and when. The answer is read against it (after_contact.answer_to_ask); the
    funnel reads it too (scripts/after_contact_tracking.sql). `said`: the client's message with the contact the server
    kept (user_message_id; none when it was not saved), the one contact the yes-step measure counts
    (scripts/kayak_yes_step.sql, CodeRabbit #302): a message's words alone never say the server kept it. Not
    recorded: counted and logged, the client is answered all the same."""
    from app.db import supabase as db
    from app.services import card_words

    payload = {
        "arm": arm,
        "shown": shown,
        "next": ask.kind,
        "awaits": list(card_words.NEXT_AWAITS.get(ask.kind, ())),
        "place": ask.place,
        "code": ask.code,
        "dates": ({"depart": dates.depart.isoformat(), "back": dates.back.isoformat() if dates.back else None}
                  if dates is not None else None),
        "at": datetime.now(timezone.utc).isoformat(),
        "message_id": (row or {}).get("id"),
        "user_message_id": (said or {}).get("id"),
    }
    if await db.patch_conversation_presence(cid, {ASK_KEY: payload}):
        return True
    CARD_BUTTONS_HEALTH["after_contact_unrecorded"] += 1
    logger.warning(f"[{cid}] card button: the question after the contact ({ask.kind}, {shown}) not recorded")
    return False


async def _dates_choice(cid: str, kind: str, message: str, meta: dict) -> Optional[ChatResponse]:
    """A tap under the dates question (card_words.dates_question, 30 Nov 2026, the owner): the client's words saved
    first, the choice put on the lead the agent reads, and said back only once it is kept.

    - keep_dates: the dates are fixed (intent_signals.date_flexible False, the card's "Fixed"): "I'll keep May 12 and
      June 1 fixed for the quote.";
    - near_dates: they may move (date_flexible True), and the one limit asked: "Would a day or two either side work?"
      (its answer: after_contact.answer_to_ask);
    - change_trip: "Of course. What would you like to change?", the next message read as that change.
    A choice the lead does not take: the client is told the agent reads the answer in the chat, and it is counted.
    Only while the question waits (after_contact.ask_open): a tap under an older message is the model's, as typed.

    Under "For Amsterdam, what city would you fly from?" (AFTER_CONTACT_CITY_FIRST) the one button, "Different
    destination" (change_trip's kind): "Of course. Where would you like to fly to?", its answer the destination."""
    from app.pipeline import after_contact
    from app.services import card_words, lead_service

    text = ""
    got: list[str] = []
    follow: Optional[str] = None
    ask = after_contact.ask_open(meta)
    other_destination = bool(ask) and ask.get("next") == "from_city" and kind == "change_trip"
    if (not ask or ask.get("followup") or ask.get("shown") != NEXT_ARM
            or (ask.get("next") != "flex" and not other_destination)):
        CARD_BUTTONS_HEALTH["dates_unasked"] += 1
        return None
    tapped = await _save(cid, "user", message)
    if tapped is None:
        # Not kept (counted in save_failures): the model's turn saves the tap and answers it (CodeRabbit #273).
        return None
    lang = _lang(meta)
    if other_destination:
        # The question waiting changes before it is asked: with "For Amsterdam, what city would you fly from?" still
        # recorded, a city written after "Where would you like to fly to?" would be read as the origin, and the page's
        # city as the destination (CodeRabbit #302). Not recorded: both ends asked instead, which the question still
        # waiting reads in their order ("Boston to Rome"); counted in /health.
        recorded = await after_contact.record_tap(cid, "other_destination", [], "destination", None, tapped.get("id"))
        if recorded:
            text = card_words.where_to(lang)
        else:
            CARD_BUTTONS_HEALTH["other_destination_unrecorded"] += 1
            text = card_words.where_from_and_to(lang)
        row = await _save(cid, "ai", text, MODEL_USED)
        CARD_BUTTONS_HEALTH["other_destination"] += 1
        return _response(cid, row, text, [], MODEL_USED)
    if kind == "change_trip":
        text, follow = card_words.trip_change(lang), "change"
    elif await lead_service.update_lead_from_entities(cid, {"date_flexible": kind == "near_dates"}):
        got = ["date_flexible"]
        if kind == "near_dates":
            text, follow = card_words.dates_near(lang), "flex_range"
        else:
            text = card_words.dates_kept(lang, card_words.asked_dates(ask.get("dates")))
    else:
        CARD_BUTTONS_HEALTH["dates_not_kept"] += 1
        logger.error(f"[{cid}] card button: the dates choice ({kind}) is not on the lead")
        text = card_words.dates_not_kept(lang)
    row = await _save(cid, "ai", text, MODEL_USED)
    CARD_BUTTONS_HEALTH[kind] += 1
    await after_contact.record_tap(cid, kind, got, follow, (row or {}).get("id"), tapped.get("id"))
    return _response(cid, row, text, [], MODEL_USED)


async def _unreadable(cid: str, kind: str, message: str, meta: dict) -> Optional[ChatResponse]:
    """A channel's contact the server cannot read: the same channel asked again, never confirmed. The client's words
    are kept first; when they could not be, the model's turn saves them and answers instead (as _yes does)."""
    from app.services import card_words

    CARD_BUTTONS_HEALTH["contact_unreadable"] += 1
    # The kind only: what was typed may be a contact.
    logger.warning(f"[{cid}] card button: the {kind} contact could not be read, asked again")
    if await _save(cid, "user", message) is None:
        return None
    text, buttons = card_words.contact_unreadable(kind, _lang(meta))
    row = await _save(cid, "ai", text, MODEL_USED)
    return _response(cid, row, text, buttons, MODEL_USED)


_NOTE_TRIES = 2


async def _note_channel(cid: str, kind: str, contact: str, price: Optional[str]) -> bool:
    """The channel on the lead, where the panel and the CRM note read how to reach the client: the wish
    (intent_signals.contact_channel: "text" for SMS), the price the client saw when they said one, and for
    a number the line the consultant reads first ("CLIENT ASKED FOR TEXTS, NOT CALLS"). True once written.

    Under the lead writer's lock (lead_service._lead_lock): the read, the merge and the write never interleave
    with a model turn's, so neither writes an older intent_signals or notes over the other's (CodeRabbit
    #270). A write that did not land is tried once more under the same hold, on the lead read again: no other
    choice is written between the two tries (CodeRabbit #272)."""
    from app.services import lead_service

    async with lead_service._lead_lock(cid):
        for _ in range(_NOTE_TRIES):
            if await _write_channel(cid, kind, contact, price):
                return True
    return False


async def _write_channel(cid: str, kind: str, contact: str, price: Optional[str]) -> bool:
    """One try of _note_channel's write, its caller holding the lock. Writing it again writes the same
    (merge_contact_channel, notes_with_callback)."""
    from app.db import supabase as db
    from app.pipeline.callback_intent import callback_note, notes_with_callback
    from app.pipeline.entity_extractor import merge_contact_channel
    from app.services import lead_service

    try:
        lead = await lead_service.get_or_create_lead(cid)
        if not isinstance(lead, dict) or not lead.get("id"):
            logger.warning(f"[{cid}] card button: no lead to note the {kind} channel on")
            return False
        raw = lead.get("intent_signals")
        signals = dict(raw) if isinstance(raw, dict) else ({} if not raw else {"legacy": raw})
        wish = _PHONE_CHANNEL.get(kind, kind)
        signals["contact_channel"] = merge_contact_channel(signals.get("contact_channel"), wish)
        if kind in _PHONE_CHANNEL:
            # A text is not a call: the panel stops saying "Asks: a call back".
            signals["callback_requested"] = False
        if price:
            signals["price_seen"] = price
        update: dict = {"intent_signals": signals}
        if kind in _PHONE_CHANNEL:
            update["notes"] = notes_with_callback(lead.get("notes"), callback_note(contact, channel=wish))
        if not await db.update_lead(lead["id"], update):
            logger.warning(f"[{cid}] card button: channel not noted on the lead (no row written)")
            return False
        return True
    except Exception as e:  # noqa: silent — logged and returned False; the caller tries once more
        logger.warning(f"[{cid}] card button: channel not noted on the lead ({type(e).__name__})")
        return False


async def _wait(cid: str, message: str, meta: dict, tunnel: str) -> ChatResponse:
    from app.db import supabase as db
    from app.services import card_words
    from app.services.routing import queue_for_person
    from config.settings import settings

    await _save(cid, "user", message)
    try:
        online = bool(await db.get_available_agents(tunnel=tunnel, timeout_seconds=settings.agent_timeout_seconds))
    except Exception as e:  # noqa: silent — logged; nobody known online means no minute promised
        logger.warning(f"[{cid}] card button: agents online unknown ({type(e).__name__})")
        online = False
    await queue_for_person(cid, reason="waits in the chat")
    text, buttons = card_words.wait_answer(_lang(meta), online)
    row = await _save(cid, "ai", text, MODEL_USED)
    CARD_BUTTONS_HEALTH["wait"] += 1
    return _response(cid, row, text, buttons, MODEL_USED)


# --- B1: before the client leaves ------------------------------------------

BEFORE_YOU_GO_KEY = "before_you_go_at"


_CLAIM_TRIES = 3
# The metadata read goes back in the URL as the UPDATE's condition, twice (@> and <@: the same object).
# 1.9k at most over 30 days (Nov 2026). Longer than this, the claim is not made — the message is not
# sent — rather than written under a weaker condition that could bring back a key another request removed
# (CodeRabbit #270, round 2); the URL stays well under a proxy's 8 KB.
_CLAIM_EQUAL_MAX = 2500


async def _claim(cid: str, key: str) -> bool:
    """Set metadata[key] once: True for the one caller that set it.

    The UPDATE's WHERE asks for the key's absence (one winner, as proactive._claim_opening) and for the
    metadata exactly as it was just read (@> and <@ together: the same object). A presence ping, or a flag
    another request set in between, makes it miss: the claim reads again instead of writing an older
    snapshot over them (CodeRabbit #270). The client is leaving while this runs, which is when the widget
    also says so (presence)."""
    from app.db import supabase as db

    try:
        client = db.get_client()
        for _ in range(_CLAIM_TRIES):
            res = await db._run_sync(
                lambda: client.table("conversations").select("metadata").eq("id", cid).single().execute()
            )
            raw = (res.data or {}).get("metadata")
            if raw is not None and not isinstance(raw, dict):
                return False
            existing = raw or {}
            if existing.get(key):
                return False
            payload = {**existing, key: datetime.now(timezone.utc).isoformat()}
            query = (
                client.table("conversations").update({"metadata": payload}).eq("id", cid)
                .is_(f"metadata->>{key}", "null")
            )
            if raw is None:
                query = query.is_("metadata", "null")
            else:
                seen = json.dumps(existing, separators=(",", ":"), ensure_ascii=False)
                if len(seen) > _CLAIM_EQUAL_MAX:
                    CARD_BUTTONS_HEALTH["before_you_go_too_long"] += 1
                    logger.warning(f"[{cid}] before-you-go claim: metadata too long to compare, not sent")
                    return False
                query = query.contains("metadata", seen).contained_by("metadata", seen)
            res = await db._run_sync(lambda: query.execute(), idempotent=False)
            if res.data:
                return True
        logger.warning(f"[{cid}] before-you-go claim: the metadata kept changing, not sent")
        return False
    except Exception as e:  # noqa: silent — logged; unclaimed means not sent (never twice)
        logger.warning(f"[{cid}] before-you-go claim failed ({type(e).__name__}): not sent")
        return False


def _names_a_destination(trip) -> bool:
    """The page's trip names a place to fly to: a code, or a name that is no country or region. "Europe" (the ads
    landing page) is none: 11 chats on 16-30 Nov were asked what their agent should know after the channel's tap,
    with no city and no time anywhere (#301; card_words.next_detail asks where in it)."""
    if not trip:
        return False
    if getattr(trip, "destination_code", None):
        return True
    name = getattr(trip, "destination_name", None)
    if not name:
        return False
    from app.services.card_words import _known_areas

    return str(name) not in _known_areas()


def _lead_trip(lead: Optional[dict]):
    """The trip the lead holds, for the line the message says back; None without a destination. A
    destination alone is enough: "London, not Paris" said before any origin names London (CodeRabbit #270)."""
    from app.models.trip_context import TripContext

    if not isinstance(lead, dict) or not lead.get("destination_code"):
        return None
    adults, children, infants = _lead_travellers(lead)
    try:
        return TripContext(
            origin_code=lead.get("origin_code"), destination_code=lead.get("destination_code"),
            depart_date=lead.get("departure_date"), return_date=lead.get("return_date"),
            adults=adults, children=children, infants=infants,
        )
    except Exception:  # noqa: silent — a lead the trip model refuses gives the message without a line
        return None


def _lead_travellers(lead: dict) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """(adults, children, infants) as the line says them. The lead's `passengers` is everyone; its children and
    infants are counted apart. #4126 (2 Dec 2026): "3 adults, 1 child" searched and said in the opening, "4 adults"
    said back as the client left. Counts that do not add up (no adult left for them, or a count that is no number)
    are said as the one total, as before: one count that cannot be read makes the other no better (CodeRabbit #312)."""
    total = lead.get("passengers")
    if not isinstance(total, int) or isinstance(total, bool):
        return total, None, None
    counts = (lead.get("children_count"), lead.get("infant_count"))
    # A count the lead does not hold (None) is none of them; anything else must be a whole number of people.
    if any(v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0) for v in counts):
        return total, None, None
    children, infants = counts[0] or 0, counts[1] or 0
    grown = total - children - infants
    if not (children or infants) or grown < 1 or grown < infants:
        return total, None, None
    return grown, children or None, infants or None


# Alex's question for an email, an SMS, a WhatsApp or a number.
_CONTACT_ASK_RE = re.compile(r"\b(?:e-?mail|sms|whatsapp|phone|number|correo|courriel|n[uú]mero|t[eé]l[eé]phone)\b", re.I)
_QUESTION_RE = re.compile(r"[^.!?\n]*\?")
# How long Alex's own ask stands before the before-you-go may say it again.
JUST_ASKED_S = 120


def _just_asked_contact(recent: list) -> bool:
    """The newest message is Alex's or the agent's question for the contact, asked under two minutes ago: the
    client is still reading it, or typing. 19 Nov (#3359): 30 s after "what's the best email for them to reach
    you?", with the client still in the chat, the before-you-go asked the same thing again."""
    last = (recent or [None])[-1]
    if not isinstance(last, dict) or last.get("role") not in ("ai", "agent"):
        return False
    if not any(_CONTACT_ASK_RE.search(q) for q in _QUESTION_RE.findall(last.get("content") or "")):
        return False
    try:
        said = datetime.fromisoformat(str(last.get("created_at")).replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - said).total_seconds()
    except (TypeError, ValueError):  # noqa: silent — an unreadable or zoneless time lets the before-you-go go on, as it did before this check
        return False
    return age < JUST_ASKED_S


# How the client leaves, as the widget says it (bbc-widget ChatWindow.tsx): the tab went out of view, the chat was
# closed, the page went quiet with the chat open. A widget from before 25 Nov says nothing (None).
LEAVING: tuple[str, ...] = ("hidden", "closed", "idle")
# After an agent wrote, only these: a quiet page is a client waiting for the agent as often as one who left ("one
# moment, I'm checking the fares").
LEAVING_AN_AGENT: tuple[str, ...] = ("hidden", "closed")
# app_settings.flags: false brings back the rule from before 25 Nov (never after an agent) within 30 s, no deploy.
AFTER_AGENT_FLAG = "BEFORE_YOU_GO_AFTER_AGENT"


async def _answered_agent(cid: str) -> Optional[bool]:
    """Whose word is the newest between the client and the agents: True when the client wrote after the agent's
    newest message, False when that message is the last word, unanswered. None when it could not be read (counted
    in before_you_go_unread): a client talking to an agent is never interrupted on a guess."""
    from app.db import supabase as db

    try:
        client = db.get_client()
        res = await db._run_sync(
            lambda: client.table("messages").select("role").eq("conversation_id", cid)
            .in_("role", ["user", "agent"]).order("created_at", desc=True).limit(1).execute()
        )
    except Exception as e:
        CARD_BUTTONS_HEALTH["before_you_go_unread"] += 1
        logger.warning(f"[{cid}] before-you-go: the newest words unread ({type(e).__name__}), not said")
        return None
    rows = res.data or []
    if not rows or not isinstance(rows[0], dict):
        # An agent wrote (counted just before): no row back is a read that failed, not an empty chat.
        CARD_BUTTONS_HEALTH["before_you_go_unread"] += 1
        logger.warning(f"[{cid}] before-you-go: no client or agent message read back, not said")
        return None
    return rows[0].get("role") == "user"


async def _show_the_agent(cid: str, row: dict) -> None:
    """The agent with the chat open sees the message as it is said. add_message pushes no AI row (a streamed reply
    comes as stream_end), and the panel reads only the stream while it is open: without this, the agent would see
    the client's answer to a question they never saw asked. The widget keeps the first copy of an id."""
    try:
        from app.realtime.manager import manager

        await manager.push(cid, row)
    except Exception as e:  # noqa: silent — logged; the message is saved and the panel reads it when it loads again
        logger.warning(f"[{cid}] before-you-go: not pushed to the panel ({type(e).__name__})")


async def before_you_go(cid: str, why: Optional[str] = None) -> dict:
    """B1: {"show": False, "why"} or {"show": True, "message", "buttons", "id", "created_at"}.

    `why` (LEAVING) is how the client left. After an agent wrote (lever 6, 25 Nov), the message goes out only as the
    client leaves the chat or the page (LEAVING_AN_AGENT) with the agent's newest message unanswered, in words that
    say "your agent"; the agent with the chat open sees it. BEFORE_YOU_GO_AFTER_AGENT=false: never after an agent,
    as before.

    Under a question for the contact asked less than two minutes ago (Alex's or the agent's) it waits, but not when
    the client closes the chat: the email field left empty and the chat closed (15 times in the owner's contact
    test, lever 5) is a client leaving, not one still typing."""
    from app.db import supabase as db
    from app.flags import flag
    from app.pipeline import answer_first
    from app.pipeline.entity_extractor import current_contact_channel
    from app.services import card_words, lead_service, proactive

    def skip(reason: str) -> dict:
        CARD_BUTTONS_HEALTH["before_you_go_skipped"] += 1
        return {"show": False, "why": reason}

    why = why if why in LEAVING else None
    after_agent = False
    answered: Optional[bool] = None
    asked = False
    recent: list = []
    lead: Optional[dict] = None
    conv = await db.get_conversation_simple(cid)
    if not conv:
        return skip("no_conversation")
    if (conv.get("visitor_email") or "").strip() or (conv.get("visitor_phone") or "").strip():
        return skip("has_contact")
    if conv.get("status") in ("closed", "completed"):
        return skip("closed")
    if conv.get("tunnel") == "support":
        # A booking the client already has: "an agent can send you the fares" is a sales line, and Ticketing / CS
        # takes the request down itself (support_desk). Chat #4422, about a booking it already had, got it.
        return skip("support")
    if await db.count_messages(cid, role="agent") > 0:
        if why not in LEAVING_AN_AGENT or not flag(AFTER_AGENT_FLAG, True):
            return skip("agent_wrote")
        answered = await _answered_agent(cid)
        if answered is None:
            return skip("unread")
        if answered:
            return skip("answered_agent")
        after_agent = True
    if await db.count_messages(cid, role="user") == 0:
        return skip("never_wrote")
    recent = await db.get_recent_messages(cid, limit=10)
    asked = _just_asked_contact(recent)
    if asked and why != "closed":
        return skip("just_asked")
    try:
        _got = await lead_service.get_or_create_lead(cid)
        lead = _got if isinstance(_got, dict) else None
    except Exception as e:  # noqa: BLE001 — logged; the chat's own words still decide, and the page's trip is said
        logger.warning(f"[{cid}] before-you-go: lead unread ({type(e).__name__})")
    # A client who turned a channel down is not asked for one as they leave, until they ask for the fares (#301,
    # answer_first: on 30 Nov "no email" was said while the client compared airlines). The goodbye does the same.
    if answer_first.refusal_stands(recent, current_contact_channel(lead)):
        return skip("refused_channel")
    meta = conv.get("metadata") or {}
    meta = meta if isinstance(meta, dict) else {}
    if meta.get(BEFORE_YOU_GO_KEY) or not await _claim(cid, BEFORE_YOU_GO_KEY):
        return skip("already_said")
    lang = _lang(meta)
    # The trip as it is now: the lead's, where a client who changed it said so ("London, not Paris");
    # the page's search only while the lead has none (CodeRabbit #270).
    trip = _lead_trip(lead)
    if trip is None or not proactive.trip_line(trip, lang):
        trip = _trip(meta)
    text, buttons = card_words.before_you_go(proactive.trip_line(trip, lang), lang, agent=after_agent)
    row = await _save(cid, "ai", text, MODEL_USED)
    if row is None:
        return skip("not_saved")
    CARD_BUTTONS_HEALTH["before_you_go"] += 1
    if asked:
        CARD_BUTTONS_HEALTH["before_you_go_after_ask"] += 1
    if after_agent:
        CARD_BUTTONS_HEALTH["before_you_go_after_agent"] += 1
        await _show_the_agent(cid, row)
    return {
        "show": True, "message": row.get("content") or text, "buttons": buttons,
        "id": row.get("id"), "created_at": row.get("created_at"),
    }


async def goodbye_without_contact(
    cid: str, meta: dict, visitor, lead: Optional[dict], wishes: Optional[str] = None,
    before_save: Optional[Callable[[], Awaitable[Optional[ChatResponse]]]] = None,
    history: Optional[list] = None,
) -> Optional[ChatResponse]:
    """A goodbye ("thank you", "bye") from a sales client who left no way to reach them, or None when a
    contact is on file (the usual goodbye is true then).

    A quote-card chat on 19 Nov: the client gave the whole trip, was asked for the email once, thanked twice,
    and was told "Your search is in expert hands. We'll be in touch soon" — with no email and no number, by
    nobody. Here the first goodbye gets the before-you-go ask with its SMS and Email buttons, said once
    per chat whichever of the two says it first (BEFORE_YOU_GO_KEY: a claim that fails counts as said, as for
    the before-you-go); a later one, or one from a client who turned a channel down, an honest goodbye that
    promises nothing and asks nothing again (CodeRabbit #270).

    `before_save` (the turn's agent guard) is awaited just before the message is saved: a reply it returns
    (an agent took the chat while the turn ran) is returned instead, and the goodbye is not said.

    `history` (the chat's newest messages) counts a refusal said in words the lead keeps no wish for ("I'd rather
    not give my email", a "no" to the question for it) until the client asks for the fares (answer_first, #301)."""
    from app.pipeline import answer_first
    from app.pipeline.entity_extractor import refused_contact_fields
    from app.services import card_words, proactive

    if (getattr(visitor, "email", None) or "").strip() or (getattr(visitor, "phone", None) or "").strip():
        return None
    if (meta or {}).get("chat_channel") == "whatsapp":
        return None  # the WhatsApp number reaches the client: no SMS/e-mail choice there
    if (meta or {}).get("phone_to_check"):
        return None  # a number the agent checks is a way to reach them
    meta = meta if isinstance(meta, dict) else {}
    lang = _lang(meta)
    refused = bool(refused_contact_fields(wishes)) or answer_first.refusal_stands(history or [], wishes)
    if refused or meta.get(BEFORE_YOU_GO_KEY) or not await _claim(cid, BEFORE_YOU_GO_KEY):
        text, buttons, kind = card_words.goodbye_without_contact(lang), [], "goodbye_no_contact"
    else:
        trip = _lead_trip(lead)
        if trip is None or not proactive.trip_line(trip, lang):
            trip = _trip(meta)
        text, buttons = card_words.before_you_go(proactive.trip_line(trip, lang), lang)
        kind = "goodbye_asked"
    if before_save is not None:
        held = await before_save()
        if held is not None:
            return held
    CARD_BUTTONS_HEALTH[kind] += 1
    row = await _save(cid, "ai", text, MODEL_USED)
    return _response(cid, row, text, buttons, MODEL_USED)
