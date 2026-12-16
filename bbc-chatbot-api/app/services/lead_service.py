"""Lead service — creation and updates. Score calculated EXCLUSIVELY in Python."""
import asyncio
import itertools
import logging
import re
import weakref
from datetime import date
from typing import Callable, NamedTuple, Optional

from app.pipeline.callback_intent import notes_without_call
from app.pipeline.note_rows import rows_text as _rows_text
from app.pipeline.entity_extractor import (
    CABIN_NAMES, CONTACT_CHANNEL_RES, DREAM_OUTCOMES, merge_contact_channel, merge_must_haves, settle_airlines,
    turns_down_calls,
)
from app.services.conversation_lock import ConversationLock, conversation_lock, local_locks

logger = logging.getLogger(__name__)


def _validate_future_date(iso_str: Optional[str]) -> Optional[str]:
    """Final gate for BOTH extraction paths (regex + Claude tool): a lead date
    must be today or later. Past dates are corrected forward to the next
    occurrence; stale/unsalvageable dates return None. Never raises — a dropped
    date must NOT block lead creation (route/pax/contact still form; AI re-asks).
    """
    if not iso_str:
        return None
    try:
        d = date.fromisoformat(iso_str)
    except (ValueError, TypeError):
        return None
    if d >= date.today():
        return iso_str
    # Past date — correct to the next occurrence of (month, day).
    from app.pipeline.entity_extractor import _resolve_year
    try:
        corrected = date(_resolve_year(d.month, d.day), d.month, d.day)
        return corrected.isoformat() if corrected >= date.today() else None
    except (ValueError, OverflowError):
        return None


def _calculate_score(lead: dict, conv: Optional[dict] = None) -> int:
    """
    Calculate lead score 0-100.
    Mirrors the formula in app_settings (score_weight_*).
    EXCLUSIVELY calculated in Python — NOT in a SQL trigger.
    """
    score = 0
    has_name  = bool(lead.get("visitor_name")  or (conv and conv.get("visitor_name")))
    has_email = bool(lead.get("visitor_email") or (conv and conv.get("visitor_email")))
    has_phone = bool(lead.get("visitor_phone") or (conv and conv.get("visitor_phone")))
    has_route = bool(lead.get("origin_code") and lead.get("destination_code"))
    has_dates = bool(lead.get("departure_date"))
    has_pax   = bool(lead.get("passengers"))
    if has_name:   score += 20
    if has_phone:  score += 15
    if has_email:  score += 10
    if has_route:  score += 15
    if has_dates:  score += 10
    if has_pax:    score += 10
    return min(score, 100)


# Money-path observability: lead writes must never fail silently. Surfaced
# in /health as lead_writes so ops sees breakage without log diving.
# departure_kept: a departure read from a message that was the lead's return (_departure_is_the_return).
# page_place_held: turns whose AI reading gave the page's place as the route before the client said it
# (app.pipeline.page_place).
LEAD_WRITE_HEALTH: dict = {"errors_since_boot": 0, "last_error_at": None, "departure_kept": 0, "page_place_held": 0,
                           # A message the travellers-by-leg reading could not take (orchestrator, leg_groups): read as
                           # one count for the trip, as before.
                           "leg_read_errors": 0,
                           # A change to the legs that did not reach the lead: the client is told, not shown the
                           # summary to confirm (orchestrator Step 7.5).
                           "legs_not_saved": 0,
                           # A change to the legs whose lead could not be read back: neither told as saved nor as
                           # lost, since a resent "one more adult" that had saved would count twice (CodeRabbit #305).
                           "legs_unverified": 0,
                           # A time preference not written on the lead's notes: the lead was not read under its lock,
                           # or the write failed (note_time_preference, CodeRabbit #305).
                           "time_preference_skipped": 0,
                           # Turns whose AI reading gave a trip type on a message that did not speak of one, over the
                           # type the lead held from the client or from their search (orchestrator Step 6.1, #4113).
                           "trip_type_kept": 0}


def _departure_is_the_return(dep: str, entities: dict, lead: dict) -> bool:
    """A departure read from the client's message that is the return the lead already holds, after its
    departure: the message named the return again, and writing it would make the trip leave on the day it
    comes back. #3830 (27 Nov 2026): "7-22 August" was read as the 22nd alone and the lead ended 22 → 22 Aug.

    Only for a message whose reader says whether it spoke of leaving (`_departure_said`, a bool, set by
    the orchestrator and the operator card): "we'd rather leave on the 22nd" moves the departure. So do a
    new return in the same message (not the one the lead holds, read again with it: CodeRabbit #291), a
    cleared return and a one-way."""
    if entities.get("_departure_said") is not False:
        return False
    held_dep = str(lead.get("departure_date") or "")[:10]
    held_ret = str(lead.get("return_date") or "")[:10]
    # The return as it would be written: a past year is moved to the next one first (CodeRabbit #291).
    new_ret = str(_validate_future_date(entities.get("return_date")) or "")[:10]
    if (new_ret and new_ret != held_ret) or entities.get("_clear_return_date"):
        return False
    if "one_way" in (entities.get("trip_type"), lead.get("trip_type")):
        return False
    return bool(held_dep and held_ret and held_dep < held_ret and dep == held_ret)


# A schema name the database puts in its own sentence: 'new row for relation "leads" violates check
# constraint "leads_cabin_class_check"'. Only an identifier after one of these words is read, so a value
# never is: the row itself travels in the error's details ("Failing row contains (…)"), never read here.
_SCHEMA_NAME_RE = re.compile(r'\b(?:constraint|column|relation) "([a-z_][a-z0-9_]{0,62})"')


def _schema_names(exc: Exception) -> list[str]:
    """The tables, columns and constraints the database named in its message for this error."""
    message = getattr(exc, "message", None)  # PostgREST's APIError: the database's sentence, apart from the row
    return sorted(set(_SCHEMA_NAME_RE.findall(message))) if isinstance(message, str) else []


def _lead_write_failure(conversation_id: str, context: str, exc: Exception, fields=()) -> str:
    """Count a failed lead write in /health and return the line that tells the team about it.

    The line says what the team needs to find the failure, never what the client wrote: the operation, the
    error's type, the database's code, the tables, columns or constraints the database named, and the
    fields the write carried. The error's own text and its traceback stay out: for a refused row the
    database puts the row in them, and Nov 2026 a refused premium_economy write printed a client's phone in
    the logs that way (rule 7, bbc-chatbot-api/CLAUDE.md)."""
    from datetime import datetime, timezone

    from app.db.supabase import _error_code, _loggable_code

    LEAD_WRITE_HEALTH["errors_since_boot"] += 1
    LEAD_WRITE_HEALTH["last_error_at"] = datetime.now(timezone.utc).isoformat()
    parts = [type(exc).__name__]
    code = _loggable_code(_error_code(exc))
    if code:
        parts.append(f"code={code}")
    named = _schema_names(exc)
    if named:
        parts.append(f"named={','.join(named)}")
    if fields:
        parts.append(f"fields={','.join(sorted(fields))}")
    return f"[{conversation_id}] LEAD WRITE FAILED ({context}): {' '.join(parts)}"


def _record_lead_write_error(conversation_id: str, context: str, exc: Exception, fields=()) -> None:
    logger.error(_lead_write_failure(conversation_id, context, exc, fields))


async def ensure_lead(conversation_id: str, visitor=None) -> Optional[dict]:
    """SELECT the lead for this conversation; INSERT it if missing.

    Does what the name says — every completed form becomes a visible lead row
    immediately (contact lives on the TOP-LEVEL conversation columns, written
    at conversation creation; the lead row carries the travel fields).
    intent_signals starts as {} — the DB default is a legacy [] and every
    merge downstream expects a dict.
    """
    try:
        from app.db.supabase import get_client, _run_sync
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("leads")
            .select("*")
            .eq("conversation_id", conversation_id)
            .limit(1)
            .execute()
        )
        if res.data:
            return res.data[0]  # type: ignore[index]
        # Leads are a SALES concept — never create rows for support chats.
        conv_res = await _run_sync(
            lambda: db_client.table("conversations")
            .select("tunnel")
            .eq("id", conversation_id)
            .limit(1)
            .execute()
        )
        if conv_res.data and conv_res.data[0].get("tunnel") == "support":
            return None
        try:
            ins = await _run_sync(
                lambda: db_client.table("leads")
                .insert({"conversation_id": conversation_id, "intent_signals": {}})
                .execute(),
                idempotent=False,
            )
            if ins.data:
                logger.info(f"[{conversation_id}] ensure_lead: created lead row")
                return ins.data[0]  # type: ignore[index]
        except Exception:
            # Conflict (unique conversation_id, concurrent create) → re-SELECT.
            res2 = await _run_sync(
                lambda: db_client.table("leads")
                .select("*")
                .eq("conversation_id", conversation_id)
                .limit(1)
                .execute()
            )
            if res2.data:
                return res2.data[0]  # type: ignore[index]
            raise
        return None
    except Exception as e:
        logger.error(_lead_write_failure(conversation_id, "ensure_lead", e))
        return None


async def get_or_create_lead(conversation_id: str) -> Optional[dict]:
    """Thin wrapper over ensure_lead — every call site gains real creation."""
    return await ensure_lead(conversation_id)


# ── Sales-methodology signals ─────────────────────────────────────
# Read the client once, keep what they volunteer, hand it to the consultant.
SIGNAL_KEYS = (
    "occasion",
    "persona",
    "persona_source",
    "persona_confidence",
    "dream_outcome",
    "date_flexible",
    # How the dates move, said after the dates question (30 Nov 2026): "a day or two either side", "departure fixed,
    # return can move".
    "dates_flex",
    # Each leg's range, when both legs have one (date_ranges, #3969): [{"leg", "words", "before", "after"}]. The
    # notes carry a line each for the agent, with the days to check around the leg's date (_with_leg_lines).
    "dates_legs",
    # The dates are a window the trip can fall in (#3932), and how long the client stays inside it.
    "dates_window",
    "stay_length",
    "must_haves",
    "booking_for",
    "airline_preference",
    "airline_avoid",
    "nonstop_only",
    # The most stops the client takes (1 or 2), said as a limit: "max 1 stop" (#3932).
    "max_stops",
    # A rough time with no date ("June 2027"), an area with no city ("Japan"), a destination left open ("anywhere
    # warm"): what the agent searches with until the dates and the city come (29 Nov 2026, "Japan in 2027").
    "travel_when",
    "destination_area",
    "destination_open",
    "budget_hint",
    "price_seen",
    "best_call_time",
    "contact_channel",
    # A call wanted before any other way ("preferred is call", "call first": entity_extractor.call_first_of, #4002).
    "call_first",
    "returning_client",
    # A cabin the client would also take, by its name ("Premium Economy"): "business if the price is good,
    # otherwise premium economy" asks for business (cabin_class) and keeps this beside it for the agent.
    "cabin_alternative",
    # Cabins to price beside the lead's own, to compare, by name ("Economy"): "Can you also quote economy for the same
    # trip?" (#3603) keeps the lead's cabin. And cabins by traveller or by leg in the client's words ("1 business
    # and 2 economy"): the lead's cabin is the highest of them. Read by entity_extractor.read_cabins.
    "cabin_compare",
    "cabin_mix",
    # CONTACT_ONE_CHANNEL: the optional first name was asked and the client gave none (orchestrator, Step 4). It is
    # not asked again (prompts.first_name_offered). No line for the agent: it says nothing of the trip.
    "first_name_asked",
)

_SIGNAL_LABELS: tuple[tuple[str, str], ...] = (
    ("occasion", "Occasion={}"),
    ("persona", "Type={}"),
    ("booking_for", "Booking for={}"),
    ("must_haves", "Must-have={}"),
    ("airline_preference", "Prefers={}"),
    ("airline_avoid", "Avoid={}"),
    ("budget_hint", "Budget~{}"),
    ("price_seen", "Seen: ~{}"),
    ("best_call_time", "Call {}"),
    ("contact_channel", "Reach by: {}"),
    ("cabin_alternative", "Also OK: {}"),
    ("cabin_compare", "Compare with: {}"),
    ("cabin_mix", "Cabins: {}"),
)

_CONTACT_IN_TEXT_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?:\+?\d[\d\-.\s()]{7,}\d)"
)


def _mask_contact_details(text: str) -> str:
    """Strip contact data a client typed into a free-text answer."""
    return _CONTACT_IN_TEXT_RE.sub("[contact]", text)


def _holds_a_window(lead: dict) -> bool:
    """The lead's dates are a window the trip can fall in: dates_flexibility "window", or intent_signals.dates_window
    (#3932), the two marks the card reads."""
    signals = lead.get("intent_signals")
    return lead.get("dates_flexibility") == "window" or (isinstance(signals, dict) and signals.get("dates_window") is True)


def compare_names(compare, cabin: Optional[str] = None) -> Optional[str]:
    """The cabins to price to compare, by name for the agent ("Economy, Premium Economy"), without `cabin`, the
    lead's own: "How much would economy cost compared to business?" on a Business lead compares Economy. None when
    no other cabin is left. A name already made (a str) is kept as it is."""
    if isinstance(compare, str):
        return compare.strip() or None
    if not isinstance(compare, (list, tuple)):
        return None
    names = [CABIN_NAMES.get(k, str(k)) for k in dict.fromkeys(compare) if k and k != cabin]
    return ", ".join(names) or None


def signals_from_entities(entities: dict, cabin: Optional[str] = None) -> dict:
    """The methodology signals this turn carries — empty dict when none. `cabin`: the lead's cabin once this turn is
    written, left out of the cabins to compare (compare_names). A text is cut at 200 characters, but for the airline
    lists: those hold whole names the reader wrote, at most 60 in all (_AIRLINE_NAMES_READ), and a name cut short
    ("Emirat") would not settle the older word on its airline (settle_airlines) (CodeRabbit #321)."""
    signals: dict = {}
    for key in SIGNAL_KEYS:
        value = entities.get(key)
        if key == "cabin_compare":
            value = compare_names(value, cabin)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, str):
            value = value.strip() if key in ("airline_preference", "airline_avoid") else value.strip()[:200]
            if key in ("must_haves", "cabin_mix"):
                value = _mask_contact_details(value)
        signals[key] = value

    persona = signals.get("persona")
    if persona and "dream_outcome" not in signals:
        outcome = DREAM_OUTCOMES.get(persona)
        if outcome:
            signals["dream_outcome"] = outcome
    return signals


# A break between lines, as str.splitlines() reads one, with the white space around it: a value that holds one,
# "Delta\nor Emirates", wrote our line over two rows of the notes, which no row of ours matched once the value
# changed, and the old "Prefers=Delta" stayed beside the new "Avoid=Delta" (CodeRabbit #321)
_LINE_BREAK_RE = re.compile(r"\s*[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]\s*")


def build_chat_context_line(signals: dict | None, fold: bool = True) -> Optional[str]:
    """One human-readable line of what the chat learned, for notes and CRM: one line whatever its values hold, each
    break in them a space (_LINE_BREAK_RE). `fold` false gives it as written before that, a value's break kept, for
    the notes that still hold such a block (_ours_among) (CodeRabbit #321)."""
    if not signals:
        return None

    parts: list[str] = []
    # A call wanted first is said in its order: "Reach by: call first, then WhatsApp" (#4002).
    from app.pipeline.callback_intent import contact_order

    order = contact_order(signals)
    for key, template in _SIGNAL_LABELS:
        value = signals.get(key)
        if key == "contact_channel" and order:
            parts.append(f"Reach by: {order}")
        elif key in ("airline_preference", "airline_avoid") and not isinstance(value, str):
            # A value that is no text names no airline (entity_extractor.settle_airlines): a list stored through the
            # lead's API stays stored as it came, but is never shown as a wish or a refusal, so the notes never say
            # "Prefers=['Delta'] | Avoid=Delta" (CodeRabbit #321).
            continue
        elif value:
            parts.append(template.format(value))

    flexible = signals.get("date_flexible")
    if signals.get("dates_window") is True:
        # The lead's dates are the window's two ends, not the departure and the return (#3932).
        parts.append("Dates=window (any trip between the two dates)")
    elif flexible is True:
        how = signals.get("dates_flex")
        parts.append(f"Dates=flexible ({how})" if isinstance(how, str) and how.strip() else "Dates=flexible")
    elif flexible is False:
        parts.append("Dates=fixed")
    if signals.get("stay_length"):
        parts.append(f"Stay={signals['stay_length']}")
    if signals.get("travel_when"):
        parts.append(f"When={signals['travel_when']}")
    if signals.get("destination_area"):
        parts.append(f"Area={signals['destination_area']}")
    if signals.get("destination_open") is True:
        parts.append("Destination=open to ideas")

    if signals.get("nonstop_only"):
        parts.append("Non-stop only")
    elif signals.get("max_stops") in (1, 2):
        parts.append(f"Max {signals['max_stops']} stop{'s' if signals['max_stops'] == 2 else ''}")
    if signals.get("returning_client"):
        parts.append("Returning client — prior agent on file")

    if not parts:
        return None
    line = "Chat: " + " | ".join(parts)
    return _LINE_BREAK_RE.sub(" ", line) if fold else line


def _as_day(value) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:  # noqa: silent — a date that does not read leaves the leg's line without the days to check
        return None


def _with_leg_lines(notes: Optional[str], signals, depart, back) -> Optional[str]:
    """The notes with one line per leg's range (date_ranges.leg_lines: "Outbound: 17 Feb, 1 day either side; check
    16–18 Feb (client-stated)") from intent_signals.dates_legs and the leg's date, before the first "Chat:" row; the
    lines of a range no longer held taken away. None when nothing changes. A person's lines are never touched, and
    every other row stays where it is, blank rows too: a legacy block of ours over several rows ("Chat: Prefers=Delta"
    / "" / "or Emirates") lost its blank row and had its "Chat:" row moved after its other rows, and the next airline
    update, no longer able to tell it for ours, left "Prefers=Delta" beside "Avoid=Delta" (CodeRabbit #321, round 45).
    """
    from app.pipeline import date_ranges

    parts = signals.get("dates_legs") if isinstance(signals, dict) else None
    want = date_ranges.leg_lines(parts, _as_day(depart), _as_day(back))
    rows = (notes or "").splitlines()
    have = [ln.strip() for ln in rows if date_ranges.is_leg_line(ln)]
    if want == have:
        return None
    kept = [ln for ln in rows if not date_ranges.is_leg_line(ln)]
    at = next((i for i, ln in enumerate(kept) if ln.strip().startswith("Chat: ")), len(kept))
    return _rows_text([*kept[:at], *want, *kept[at:]])


def _line_written_before(signals: dict | None, fold: bool = True) -> Optional[str]:
    """The "Chat:" line this service wrote for `signals` before an airline value that is no text was left out of it
    (build_chat_context_line): a list stored through the lead's API was shown as written, "Chat: Prefers=['Delta']".
    Notes written then still hold it, and it goes as the line the stored signals give does (CodeRabbit #321). `fold`
    as build_chat_context_line takes it."""
    if not signals:
        return None
    return build_chat_context_line({
        key: (str(value) if key in ("airline_preference", "airline_avoid") and value and not isinstance(value, str)
              else value)
        for key, value in signals.items()}, fold)


# The stored signals that other writers change without writing our "Chat:" line again: the way to reach the client
# (contact_channel, and call_first, its order) and the price seen; the parts they give are _PARTS_SET_ELSEWHERE.
_KEYS_SET_ELSEWHERE = ("contact_channel", "call_first", "price_seen")


class _Written(tuple):
    """The lines this service wrote for the stored signals (_lines_written), with `cores`: each as the signals give it
    without those other writers change (_KEYS_SET_ELSEWHERE), its rows cut of their spaces (_cut), what _ours compares
    a row's own core with (_cores), `slots`: for each core, where each way the line was written puts those parts
    (_slots), and `first`: the line this service last wrote, as it wrote it (_CHAT_LINE_WRITTEN), None when the signals
    do not hold it."""

    cores: frozenset = frozenset()
    slots: Optional[dict] = None
    first: Optional[str] = None


# A value no signal holds, given to the signals other writers change, so that the line built shows where it puts their
# parts (_slots): no break, no " | ", nothing the line's folding changes
_SLOT = "\x00slot\x00"


def _slots(build: Callable, own: dict) -> dict:
    """Where `build`, a way this service wrote its line (_lines_written), puts each part other writers change
    (_PARTS_SET_ELSEWHERE) in the line of `own`, the signals without them: {label: its index among the line's parts,
    split on " | ", with every one of them there}. A value's own words that read as such a part are no place of one:
    the must-have "window seat | Reach by: office" stays a must-have (CodeRabbit #321, round 51)."""
    line = build({**own, "price_seen": _SLOT, "contact_channel": _SLOT})
    parts = (line or "").removeprefix("Chat: ").split(" | ")
    return {label: parts.index(label + _SLOT) for label in _PARTS_SET_ELSEWHERE if label + _SLOT in parts}


def _placed(dropped: dict, slots: dict) -> bool:
    """Whether each part left out of a line (`dropped`, {label: its index among the line's parts}) stood where this
    service writes it (`slots`, _slots): its place with every such part there, less those the line does not hold. A
    staff "Chat: Reach by: email | Prefers=Delta" reads as our "Chat: Prefers=Delta" once "Reach by: email" is left
    out, but this service writes the way to reach the client after the airline, and the row went as ours on the next
    airline (CodeRabbit #321, round 51)."""
    for label, at in dropped.items():
        if label not in slots:
            return False
        before = sum(1 for other, place in slots.items() if other not in dropped and place < slots[label])
        if at != slots[label] - before:
            return False
    return True


def _lines_written(signals: dict | None) -> tuple[str, ...]:
    """The "Chat:" lines this service wrote for the stored `signals`, word for word: the line they give
    (build_chat_context_line), and the one written for them before a value that is no text was left out of it
    (_line_written_before), each also as written before a value's break was folded into a space, over several rows
    (CodeRabbit #321). Only these are this service's to replace or remove (_ours_among): a person's own line that
    starts "Chat: ", "Chat: Client wants a call after 5", stays (CodeRabbit #321). Their cores, the same lines built
    without the signals other writers change, go with them (_Written): read off the lines' text, a part a value held
    ("Must-have=window seat | Reach by: email") was taken for one of those and cut away (CodeRabbit #321, round 49)."""
    written = _Written(x for x in dict.fromkeys((build_chat_context_line(signals), _line_written_before(signals),
                                                 build_chat_context_line(signals, fold=False),
                                                 _line_written_before(signals, fold=False))) if x)
    own = {key: value for key, value in (signals or {}).items() if key not in _KEYS_SET_ELSEWHERE}
    # ... each core with the places its way of writing puts the parts other writers change (_slots, _placed)
    written.slots = {}
    for build in (build_chat_context_line, _line_written_before, lambda s: build_chat_context_line(s, fold=False),
                  lambda s: _line_written_before(s, fold=False)):
        core = build(own)
        if core:
            written.slots.setdefault(_cut(core), []).append(_slots(build, own))
    written.cores = frozenset(written.slots)
    first = (signals or {}).get(_CHAT_LINE_WRITTEN)
    written.first = first if isinstance(first, str) and first.strip() else None
    return written


# The parts of our "Chat:" line that other writers change in the stored signals without writing the line again: the
# way to reach the client (the call-back branch and the card buttons store contact_channel, the order call_first) and
# the price seen (a card button stores price_seen). Our line written before such a change differs from the stored
# signals' line in those parts alone (_ours): read word for word, it was a person's, and stayed beside the new line
# with the old way to reach the client in it (CodeRabbit #321).
_PARTS_SET_ELSEWHERE = ("Reach by: ", "Seen: ~")
# ... and those parts as this service writes them (build_chat_context_line): a way to reach the client as the extractor,
# the call-back branch and the buttons store it, its channel words comma-joined ("text", "whatsapp", "no calls, no
# email": CONTACT_CHANNEL_RES), or as contact_order says it ("call first, then WhatsApp or SMS; no email"), and a price
# as the extractor and the cards write it ("$2,500", _normalize_amount). A part written otherwise is a person's ("Reach
# by: use the office line after 6"): a line that holds one is ours only word for word (_ours), so a person's
# instruction alike to our line but for it stays when our line is not there; on 89099c1 it went, taken for our line
# from before a call-back (CodeRabbit #321). Only those words: any one word read as ours took a person's "Reach by:
# office" for our line, and it went (CodeRabbit #321).
_OUR_WAY = "|".join(re.escape(label) for label, _ in CONTACT_CHANNEL_RES)
_OUR_REFUSED_WAY = "|".join(re.escape(label) for label, _ in CONTACT_CHANNEL_RES if label.startswith("no "))
# contact_order's names of the ways after a call (callback_intent._WAY_NAMES)
_OUR_ORDER_WAY = "WhatsApp|SMS|email"
_OUR_REACH_RE = re.compile(
    rf"call first(?:, then (?:{_OUR_ORDER_WAY})(?: or (?:{_OUR_ORDER_WAY}))*)?"
    rf"(?:; (?:{_OUR_REFUSED_WAY})(?:, (?:{_OUR_REFUSED_WAY}))*)?"
    rf"|(?:{_OUR_WAY})(?:, (?:{_OUR_WAY}))*")
_OUR_PRICE_RE = re.compile(r"\$\d[\d,]*(?:\.\d+)?")


def _part_as_ours(part: str) -> bool:
    """Whether a part other writers change (_PARTS_SET_ELSEWHERE) reads as this service writes it (_OUR_REACH_RE,
    _OUR_PRICE_RE); any other part does."""
    if part.startswith("Reach by: "):
        return _OUR_REACH_RE.fullmatch(part.removeprefix("Reach by: ")) is not None
    if part.startswith("Seen: ~"):
        return _OUR_PRICE_RE.fullmatch(part.removeprefix("Seen: ~")) is not None
    return True


def _written_as_ours(line: str) -> bool:
    """Whether each part of the "Chat:" `line` that other writers change (_PARTS_SET_ELSEWHERE) reads as this service
    writes it (_part_as_ours); a line with none of them does."""
    return all(_part_as_ours(part) for part in line.strip().removeprefix("Chat: ").split(" | "))


def _without_parts_set_elsewhere(line: str) -> str:
    """A "Chat:" line without the parts other writers change (_PARTS_SET_ELSEWHERE): "Chat: Prefers=Delta | Reach by:
    text" gives "Chat: Prefers=Delta"."""
    parts = line.strip().removeprefix("Chat: ").split(" | ")
    return "Chat: " + " | ".join(p for p in parts if not p.startswith(_PARTS_SET_ELSEWHERE))


# The parts of each label set elsewhere read in one line (_ways_without_parts_set_elsewhere): a line with more is no
# line this service wrote, which holds one of each at most, and only a value's own words could hold that many
_PARTS_TRIED = 8


def _ways_without_parts_set_elsewhere(line: str):
    """The "Chat:" `line` without the parts other writers change, each way it can be: leaving out no part or one part of
    each label (_PARTS_SET_ELSEWHERE), as this service writes one of each at most; each with the parts it left out,
    {label: index among the line's parts}. A value's own words that read as such a part stay in it: our "Chat:
    Must-have=window seat | Reach by: email | Reach by: text", for a must-have written "window seat | Reach by: email",
    reads as its line built from the signals once "Reach by: text" alone is left out, where leaving out both lost our
    line once the channel changed, and the next line was written beside it (CodeRabbit #321, round 50). None for a line
    with more than _PARTS_TRIED of a label."""
    parts = line.strip().removeprefix("Chat: ").split(" | ")
    choices = []
    for label in _PARTS_SET_ELSEWHERE:
        at = [i for i, p in enumerate(parts) if p.startswith(label)]
        if len(at) > _PARTS_TRIED:
            return
        choices.append([None, *at])
    for drop in itertools.product(*choices):
        yield ("Chat: " + " | ".join(p for i, p in enumerate(parts) if i not in drop),
               {label: at for label, at in zip(_PARTS_SET_ELSEWHERE, drop) if at is not None})


def _ours(line: str, written: tuple[str, ...]) -> bool:
    """Whether a line of the notes is one this service wrote for the stored signals (`written`, _lines_written): word
    for word, or but for the parts other writers change since (_PARTS_SET_ELSEWHERE). A person's own line that starts
    "Chat: " is not, "Chat: Client wants a call after 5" (CodeRabbit #321). Nor is one with nothing left but those
    parts: "Chat: Reach by: use the office line after 6" is a person's, beside our "Chat: Reach by: text", and an
    older line of ours that held only them ("Chat: Reach by: call") stays as well, as nothing in it tells it from a
    person's (CodeRabbit #321). Nor is one whose parts set elsewhere are not written as this service writes them
    (_written_as_ours): "Chat: Prefers=Delta | Reach by: use the office line after 6" is a person's, while our older
    "Chat: Prefers=Delta | Reach by: email" is ours (CodeRabbit #321). A value's own words that read as such a part
    stay in it (_ways_without_parts_set_elsewhere) (CodeRabbit #321, round 50). Only the parts left out are read so
    (_part_as_ours): a value's own "Reach by: office" stays in our line, which went unread once the channel changed
    (CodeRabbit #321, round 51). And each part left out stood where this service writes it (_placed): a staff
    "Chat: Reach by: email | Prefers=Delta" is no line of ours (CodeRabbit #321, round 51). Lines given as text alone
    (no _Written) are read from their text, their parts left out wherever they stand."""
    text = line.strip()
    if text in written:
        return True
    if not text.startswith("Chat: "):
        return False
    parts = text.removeprefix("Chat: ").split(" | ")
    cores = _cores(written)
    slots = getattr(written, "slots", None)
    for core, dropped in _ways_without_parts_set_elsewhere(text):
        if core == "Chat: " or _cut(core) not in cores or not all(_part_as_ours(parts[at]) for at in dropped.values()):
            continue
        if slots is None or any(_placed(dropped, places) for places in slots.get(_cut(core), ())):
            return True
    return False


def _cut(text: str) -> str:
    """`text` with each of its rows cut of its spaces, as the notes' rows are compared (_ours_among)."""
    return "\n".join(row.strip() for row in text.strip().splitlines())


def _cores(written: tuple[str, ...]) -> frozenset:
    """The lines of `written` without the parts other writers change (_PARTS_SET_ELSEWHERE), cut (_cut): built from the
    stored signals without those signals (_Written, _lines_written), so a part that a value holds, "Must-have=window
    seat | Reach by: email", stays in it, and a person's "Chat: Must-have=window seat | Reach by: text" is not taken
    for that line of ours, the way to reach the client the only change; it went with our line on the client's next
    airline (CodeRabbit #321, round 49). Lines given as text alone are read from their text."""
    cores = getattr(written, "cores", None)
    if cores is not None:
        return cores
    return frozenset(_cut(_without_parts_set_elsewhere(w)) for w in written)


def _ours_among(lines: list[str], written: tuple[str, ...]) -> set[int]:
    """Which of the notes' `lines` this service wrote for the stored signals (`written`, _lines_written), by their
    index: a line that is one of them word for word, the last of its copies: copies word for word cannot be told apart,
    and a person's copy of our line kept beside ours went with it; one goes, and the others stay (CodeRabbit #321,
    round 45). Where none is word for word, the one line that is but for the parts other
    writers change (_ours), if there is only one. A person's line that matches ours but for those parts, "Chat:
    Prefers=Delta | Reach by: use the office line after 6" beside our "Chat: Prefers=Delta | Reach by: text", is never
    ours then: our line is there word for word, and only it goes. Two such lines and none word for word cannot be told
    apart, and both stay, ours with them, beside the new line. On df267a5 both went (CodeRabbit #321). A person's line
    whose way to reach the client is written in words of their own is not such a line (_written_as_ours), alone or
    beside ours (CodeRabbit #321). A line of `written` over several rows, as one was written before a value's break
    was folded into a space (build_chat_context_line), is ours where its rows stand together, word for word, and
    only those rows: a row of it alone matched nothing, and the old block stayed beside the new line (CodeRabbit
    #321). Such rows together are also ours but for the parts other writers change, as one line is, and count as one
    candidate beside the others: "Chat: Prefers=Delta" and "or Emirates | Reach by: email" go once the way stored
    became text, where each row alone matched nothing and both stayed (CodeRabbit #321). One block at most, across
    the ways the line was written: the last word for word of them all, as the last of a line's copies. A stored
    "Delta\nor Emirates" is written both as one line and as the old block of two rows, and with our block and a
    person's copy of the one line in the notes, each was taken for ours, and the person's went with our block
    (CodeRabbit #321, round 46). A copy as this service writes it, its rows' own spaces too, comes before one that
    reads as it only once their spaces are cut: our "Chat: Prefers=Delta" and a person's "  Chat: Prefers=Delta" under
    it read the same stripped, and the person's, the last, went, ours left with the old wish (CodeRabbit #321, round
    49). The line this service last wrote, as the signals hold it (_CHAT_LINE_WRITTEN), comes before them all: our
    "Chat: Prefers=Delta | Reach by: text", with the channel stored since as email by another writer, and a person's
    "Chat: Prefers=Delta | Reach by: email" after it, which the stored signals give word for word, was taken for ours
    and went, ours left with the old wish (CodeRabbit #321, round 50). Where the signals hold that line and it is no
    longer in the notes, as written or but for its rows' spaces, nothing there is ours: a person took it away, and a
    row of theirs that reads as the line the signals give now is theirs; it went on the client's next airline
    (CodeRabbit #321, round 52). Notes written before the signals held it are read as before."""
    first = getattr(written, "first", None)
    if first:   # the line this service last wrote, as it wrote it (_CHAT_LINE_WRITTEN): its last copy, before any other
        raw = first.splitlines()
        at = [i for i in range(len(lines) - len(raw) + 1) if lines[i:i + len(raw)] == raw]
        if not at:   # ... or its last copy but for its rows' spaces
            cut = [row.strip() for row in raw]
            at = [i for i in range(len(lines) - len(cut) + 1) if [ln.strip() for ln in lines[i:i + len(cut)]] == cut]
        return set(range(at[-1], at[-1] + len(raw))) if at else set()
    stripped = [ln.strip() for ln in lines]
    raw_blocks = [w.splitlines() for w in written]
    blocks = [[row.strip() for row in raw] for raw in raw_blocks]
    exact = ([(i, len(raw)) for raw in raw_blocks for i in range(len(lines) - len(raw) + 1)
              if lines[i:i + len(raw)] == raw]
             or [(i, len(block)) for block in blocks for i in range(len(lines) - len(block) + 1)
                 if stripped[i:i + len(block)] == block])
    if exact:   # the last copy alone, of every way it was written
        at, n = max(exact)
        return set(range(at, at + n))
    rows_written = _Written("\n".join(block) for block in blocks)
    rows_written.cores = _cores(written)   # the cores of the lines the rows are of (_cores)
    rows_written.slots = getattr(written, "slots", None)   # ... and the places of their parts set elsewhere (_slots)
    relaxed = {frozenset([i]) for i, ln in enumerate(lines) if _ours(ln, written)}
    for n in {len(block) for block in blocks if len(block) > 1}:
        relaxed.update(frozenset(range(i, i + n)) for i in range(len(lines) - n + 1)
                       if _ours("\n".join(stripped[i:i + n]), rows_written))
    return set(next(iter(relaxed))) if len(relaxed) == 1 else set()


def _without_lines_written(existing: Optional[str], lines: tuple[str, ...]) -> Optional[str]:
    """The notes without `lines` (_lines_written), as _ours_among reads them; None when none of them is there. Any
    other line stays, a person's own "Chat: Client wants a call after 5" among them (CodeRabbit #321)."""
    if not lines:
        return None
    rows = (existing or "").splitlines()
    ours = _ours_among(rows, lines)
    if not ours:   # none of ours there: nothing to take away, notes of blank rows alone left as they are
        return None
    current = _rows_text(rows)
    kept = [ln for i, ln in enumerate(rows) if i not in ours]
    updated = _rows_text(kept)
    return updated if updated != current else None


def _append_note(existing: Optional[str], line: str, previous: tuple[str, ...] = ()) -> Optional[str]:
    """Add the context line to notes, in place of `previous`, the lines this service wrote for the signals stored
    before (_lines_written), as _ours_among reads them. Returns None when nothing changes.

    Notes written by people are never touched, a line of theirs that starts "Chat: " among them: one removed with
    ours dropped "Chat: Client wants a call after 5" once the client's wish changed (CodeRabbit #321). A row of theirs
    that reads as the new line stays where it is, and the line is not added again: removed as a copy of it, a staff
    "Chat: Avoid=Delta" above "Called twice." moved below it (CodeRabbit #321, round 44). Nor is a row of ours that
    already reads as the new line: a change the line does not show (first_name_asked) moved our "Chat: Prefers=Delta"
    below the person's "Called twice." written after it (CodeRabbit #321, round 46).
    """
    rows = (existing or "").splitlines()
    current = _rows_text(rows)   # the notes as the writer writes them back: a change of their rows alone is one
    ours = _ours_among(rows, previous)
    if len(ours) == 1 and rows[min(ours)].strip() == line:
        return None
    kept = [ln for i, ln in enumerate(rows) if i not in ours]
    there = any(ln.strip() == line for ln in kept)
    updated = _rows_text(kept if there else [*kept, line])
    return updated if updated != current else None


# The mark, in the stored signals, that the "Chat:" line those signals give is a person's row of the notes, not one this
# service wrote: the line was there already as their row when it was to be written, and was not written again
# (_append_note). Our lines are the ones a new line replaces (_lines_written), so without the mark a staff "Chat:
# Avoid=Delta" that stood for ours was taken for ours on the next turn and went when the client changed their mind
# (CodeRabbit #321, round 47). Read by nothing else: the line itself never shows it (_SIGNAL_LABELS).
_CHAT_LINE_THEIRS = "chat_line_theirs"
# ... and the "Chat:" line this service last wrote, as it wrote it, or found its own row reading as it (_append_note):
# the row a new line replaces first (_ours_among), whatever the signals other writers changed since give. Gone with the
# line, when nothing is left to say or the line was a person's. Read by nothing else, as the mark above.
_CHAT_LINE_WRITTEN = "chat_line_written"


def _line_is_theirs(existing: Optional[str], line: str, previous: tuple[str, ...]) -> bool:
    """Whether `line`, to be written in the notes in place of `previous` (_append_note), is there already as a row this
    service did not write: then it is not written, and that row stays the person's (_CHAT_LINE_THEIRS). A row of ours
    that reads as the line is ours. The rows are read as _append_note reads them, uncut, so both take the same row for
    ours (_ours_among): cut, a person's "  Chat: ..." first in the notes read as written word for word (CodeRabbit
    #321, round 49)."""
    rows = (existing or "").splitlines()
    ours = _ours_among(rows, previous)
    if len(ours) == 1 and rows[min(ours)].strip() == line:
        return False
    return any(ln.strip() == line for i, ln in enumerate(rows) if i not in ours)


_CONTACT_FIELDS = ("visitor_name", "visitor_email", "visitor_phone")

# One lead write at a time per conversation (CodeRabbit #268, round 2). A client's
# message to an operator starts the contact recorder and the operator card side by
# side, and the pipeline writes the lead too: each reads the stored contacts, writes
# its own and scores from what it read, so the last score written could miss the
# other's contact. A lock per conversation orders every writer, in this process and,
# through Redis, across processes (app.services.conversation_lock); a lock nobody
# holds or waits on goes away.
_LEAD_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = local_locks("lead")


def _lead_lock(conversation_id: str) -> ConversationLock:
    return conversation_lock("lead", conversation_id)


def lead_lock(conversation_id: str) -> ConversationLock:
    """The lock every write of a conversation's lead takes: this module's, and the page's seed (proactive), so a
    read and the write it decides never straddle another writer's."""
    return _lead_lock(conversation_id)


async def mark_leg_question_asked(conversation_id: str, legs: Optional[list] = None) -> bool:
    """The legs' question marked as asked (leg_groups.asked), with the agent's line that says so, read and written
    under the lead's lock: legs another turn saved between Step 7.5's read and this write are never written back over
    (CodeRabbit #305). `legs`: the legs the question named; when the lead's legs to check are no longer those, nothing
    is marked, and the next turn asks about the legs as they are. False when the read or the write failed (counted
    with the lead writes: the next turn may ask again, rather than never); True when written, or when there was
    nothing to mark."""
    from app.db.supabase import _run_sync, get_client
    from app.pipeline import leg_groups

    lock = lead_lock(conversation_id)
    await lock.acquire()
    try:
        client = get_client()
        res = await _run_sync(
            lambda: client.table("leads").select("*").eq("conversation_id", conversation_id).limit(1).execute()
        )
        lead = (res.data or [None])[0]
        if legs is not None and [u["leg"] for u in leg_groups.unclears(lead)] != list(legs):
            logger.info(f"[{conversation_id}] the legs to check changed since the question was put — not marked")
            return True
        tn = leg_groups.asked(lead.get("trip_notes")) if isinstance(lead, dict) else None
        if tn is None:
            return True
        payload: dict = {"trip_notes": tn}
        notes = leg_groups.with_agent_lines(lead.get("notes"), leg_groups.agent_lines({**lead, "trip_notes": tn}))
        if notes is not None:
            payload["notes"] = notes
        lead_id = lead["id"]
        res = await _run_sync(lambda: client.table("leads").update(payload).eq("id", lead_id).execute())
        if not res.data:
            _record_lead_write_error(conversation_id, "leg_question_asked", RuntimeError("the lead was not updated"),
                                     sorted(payload))
            return False
        # The open Trip card reads the lead again: its check row says the question was asked (CodeRabbit #305).
        await _tell_the_panel_lead(conversation_id, payload)
        return True
    except Exception as e:
        logger.error(_lead_write_failure(conversation_id, "leg_question_asked", e, ["notes", "trip_notes"]))
        return False
    finally:
        lock.release()


class PlacesFilled(NamedTuple):
    """What fill_route_from_page left: the lead as it stands after the call (the row read under the lock, with the
    update when one was written), and whether the page's places were written."""

    lead: dict
    written: bool


async def fill_route_from_page(
    conversation_id: str,
    origin: Optional[str],
    destination: Optional[str],
    *,
    notes_for: Callable[[dict, dict], dict],
    contacts: Optional[dict] = None,
) -> Optional[PlacesFilled]:
    """The page's places put on a lead that has none of them, with the record that says they are the page's, in one
    write (proactive.places_taken, 0.1 of the tracking list).

    Read and written under the lead's lock, from the row as it stands now (CodeRabbit #321): a side the client wrote
    after the caller read the lead is never written over, and a lead whose destination is another than the page's is
    the client's trip, so nothing is written. Only the sides still empty are written, and never one that makes the
    route end where it starts ("FRA → FRA"). `notes_for(lead_after, written)` gives the trip_notes that go in the same
    update (`written`: the sides it fills, {"destination_code": "FRA"}):
    the places and the record of where they came from land together or not at all. The score is raised when the
    route is now whole, never lowered (`contacts`: the conversation's visitor_name, visitor_email, visitor_phone).

    Returns PlacesFilled: the lead as the call left it, and whether it wrote. Written, it is the row read under the
    lock with the update, as the database answered it: the caller sends that on, with no second read that could fail
    between the places and their record (CodeRabbit #321: a failed read sent the new route with the old trip_notes,
    and the CRM note took the page's city for the client's). Nothing to write (no trip_notes column, migration 040:
    nowhere to say they are the page's; another destination, the client's; no side to fill), it is the row as read
    under the lock: a side the client wrote after the caller read the lead goes on as theirs, never the caller's older
    copy (CodeRabbit #321). With no lead row, its lead is {}. None when the read or the write failed, logged and counted
    in /health (lead_writes)."""
    from app.db.supabase import _run_sync, get_client

    # Read by the error line below whatever step failed (rule 3, ../CLAUDE.md).
    route: dict = {}
    update: dict = {}
    lock = lead_lock(conversation_id)
    await lock.acquire()
    try:
        client = get_client()
        res = await _run_sync(
            lambda: client.table("leads").select("*").eq("conversation_id", conversation_id).limit(1).execute()
        )
        lead = (res.data or [None])[0]
        if not isinstance(lead, dict):
            return PlacesFilled({}, False)
        if "trip_notes" not in lead:
            return PlacesFilled(lead, False)
        have_origin = (lead.get("origin_code") or "").upper()
        have_destination = (lead.get("destination_code") or "").upper()
        page_destination = (destination or "").upper()
        page_origin = (origin or "").upper()
        if have_destination and have_destination != page_destination:
            return PlacesFilled(lead, False)
        if page_destination and not have_destination and page_destination != have_origin:
            route["destination_code"] = page_destination
        if page_origin and not have_origin and page_origin != (route.get("destination_code") or have_destination):
            route["origin_code"] = page_origin
        if not route:
            return PlacesFilled(lead, False)
        after = {**lead, **route}
        update = {**route, "trip_notes": notes_for(after, route)}
        if after.get("origin_code") and after.get("destination_code"):
            update["route_display"] = f"{after['origin_code']} → {after['destination_code']}"
        score = _calculate_score(after, contacts)
        if score > (lead.get("score") or 0):
            update["score"] = score
            update["tier"] = "gold" if score >= 80 else "silver" if score >= 50 else "bronze"
        lead_id = lead["id"]
        res = await _run_sync(lambda: client.table("leads").update(update).eq("id", lead_id).execute())
        if not res.data:
            _record_lead_write_error(conversation_id, "fill_route_from_page", RuntimeError("the lead was not updated"),
                                     sorted(update))
            return None
        await _tell_the_panel_lead(conversation_id, update)
        stored = res.data[0] if isinstance(res.data[0], dict) else {}
        return PlacesFilled({**lead, **update, **stored}, True)
    except Exception as e:
        logger.error(_lead_write_failure(conversation_id, "fill_route_from_page", e, sorted(update) or sorted(route)))
        return None
    finally:
        lock.release()


async def note_time_preference(conversation_id: str, preference: str) -> bool:
    """The client's time of day ("Time preference: morning") at the end of the lead's notes, read and written under the
    lead's lock: the lines another write put in the notes meanwhile (the legs' lines for the agent) stay, and a copy of
    the lead read earlier in the turn is never written back over them (CodeRabbit #305, rounds 7 to 9). True when
    written, or when the notes say it already; False when the lead could not be read or the write failed, counted in
    /health (time_preference_skipped)."""
    from app.db.supabase import _run_sync, get_client

    line = f"Time preference: {preference}"
    lock = lead_lock(conversation_id)
    await lock.acquire()
    try:
        client = get_client()
        res = await _run_sync(
            lambda: client.table("leads").select("id,notes").eq("conversation_id", conversation_id).limit(1).execute()
        )
        lead = (res.data or [None])[0]
        if not isinstance(lead, dict):
            LEAD_WRITE_HEALTH["time_preference_skipped"] += 1
            logger.warning(f"[{conversation_id}] time preference not written: no lead read")
            return False
        notes = (lead.get("notes") or "").strip()
        if line in notes:
            return True
        payload = {"notes": f"{notes}\n{line}".strip()}
        lead_id = lead["id"]
        res = await _run_sync(lambda: client.table("leads").update(payload).eq("id", lead_id).execute())
        if not res.data:
            LEAD_WRITE_HEALTH["time_preference_skipped"] += 1
            _record_lead_write_error(conversation_id, "time_preference", RuntimeError("the lead was not updated"),
                                     ["notes"])
            return False
        await _tell_the_panel_lead(conversation_id, payload)
        return True
    except Exception as e:
        LEAD_WRITE_HEALTH["time_preference_skipped"] += 1
        logger.error(_lead_write_failure(conversation_id, "time_preference", e, ["notes"]))
        return False
    finally:
        lock.release()


async def _stored_contacts(db_client, conversation_id: str) -> Optional[dict]:
    """The contacts the conversation already holds, for the score, and its tunnel.

    The contacts live on the conversation, not the lead, and a call often
    carries one of them (an email typed to an operator) or none (a route):
    scored from the call alone, the name and phone points the client already
    earned would drop (CodeRabbit #268). The tunnel says whether a lead may
    start here: a support chat never gets one (ensure_lead). None when the
    read fails.
    """
    from app.db.supabase import _run_sync

    try:
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .select(",".join((*_CONTACT_FIELDS, "tunnel")))
            .eq("id", conversation_id)
            .limit(1)
            .execute()
        )
    except Exception as e:
        # By type only: the row holds the client's contacts.
        logger.warning(f"[{conversation_id}] stored contacts not read for the score ({type(e).__name__})")
        return None
    rows = res.data if isinstance(res.data, list) else []
    row = rows[0] if rows and isinstance(rows[0], dict) else {}
    return {**{k: row.get(k) for k in _CONTACT_FIELDS}, "tunnel": row.get("tunnel")}


async def _tell_the_panel(conversation_id: str, conv_payload: dict) -> None:
    """The client's name, e-mail or phone just landed on the chat: the agent's open chat reads it again now.
    The panel read the chat once and refreshed it only when the agent did something, so a name the client
    gave showed as "No name yet" until the agent's next message (the owner, 25 Nov 2026). The event names
    the fields, never their values; nobody listening is no work (manager.push)."""
    fields = sorted(k for k in conv_payload if k in _CONTACT_FIELDS)
    if not fields:
        return
    try:
        from app.realtime.manager import manager

        await manager.push(f"op:{conversation_id}", {"event": "contact", "fields": fields})
    except Exception as e:  # noqa: silent — the contact is saved; the panel reads it at its next refresh
        logger.warning(f"[{conversation_id}] contact saved, the panel not told ({type(e).__name__})")


async def _tell_the_panel_lead(conversation_id: str, lead_payload: dict) -> None:
    """The trip on the lead just changed: the agent's open chat reads it again now, its Trip card with it. A wish
    the client typed to the agent, or after the closing, reached the lead and showed only at the panel's next
    read (the cruise chat, 29 Nov 2026). The event names the columns, never their values."""
    fields = sorted(k for k in lead_payload if k not in ("score", "tier"))
    if not fields:
        return
    try:
        from app.realtime.manager import manager

        await manager.push(f"op:{conversation_id}", {"event": "lead", "fields": fields})
    except Exception as e:  # noqa: silent — the lead is saved; the panel reads it at its next refresh
        logger.warning(f"[{conversation_id}] lead saved, the panel not told ({type(e).__name__})")


def _is_local_number(raw: str) -> bool:
    """A number typed the local way: its trunk 0, no + or 00, 8+ digits."""
    digits = re.sub(r"\D", "", raw or "")
    return (not (raw or "").strip().startswith("+") and digits.startswith("0")
            and not digits.startswith("00") and len(digits) >= 8)


async def update_lead_from_entities(
    conversation_id: str, entities: dict, *, contact_report: Optional[dict] = None
) -> bool:
    """Update lead with entities extracted by AI. Optimized: 3-4 RT instead of 7.

    Writes for one conversation run one after another (_lead_lock): the read,
    the contact and lead writes and the score write never interleave.

    True when what there was to save is saved (or there was nothing); False when a write failed
    (logged and counted here): a caller that promises the client something can say so only on True.

    The contact lives on the conversation's row and the trip on the lead's: two writes, and one can land
    while the other fails, so True or False does not say whether the client's email is on the chat.
    `contact_report`, when given, is filled with that: `saved` lists the conversation's fields this call
    wrote (visitor_email, visitor_phone, visitor_name, phone_to_check), and `failed` is True when a contact
    the call carried was not written. A number too short to dial is neither: there was nothing to write.
    A reply that tells the client their email is saved reads `saved`, never what the message held.

    Leads are a sales concept (ensure_lead): a support chat with no lead row keeps the client's contact on
    the conversation and starts no lead, whichever path wrote it (the pipeline, a message to an operator, the
    agent-offline branch; CodeRabbit #294). The trip it carried has no row to go on, and True says the
    contact is saved. A conversation that could not be read is taken for a sales chat, the default tunnel:
    a failed read never costs a sales chat its lead."""
    contact_asked = any(entities.get(k) for k in ("name", "email", "phone"))
    # The conversation's fields this call means to write for the contact, and the ones that landed. Until the
    # writes are reached (`contact_reached`), a contact the call carried counts as not written.
    contact_expected: set[str] = set()
    contact_saved: list[str] = []
    contact_reached = False
    # Read by the error line below whatever step failed (rule 3, ../CLAUDE.md).
    conv_payload: dict = {}
    lead_payload: dict = {}
    # The lead's row; None for a support chat that has none (no lead starts there).
    lead_id = None
    lead_data: dict = {}
    # A new pair of dates in place of the window the lead held (below): read again where the signals merge.
    window_replaced = False
    lock = _lead_lock(conversation_id)
    await lock.acquire()
    try:
        from app.db.supabase import get_client, _run_sync
        db_client = get_client()

        # RT 1: Select lead. "*" rather than a column list so trip_notes comes
        # back when migration 040 is applied and is simply absent when it is
        # not (naming a missing column would fail the whole read). The stored
        # contacts are read alongside it, for the score, with the tunnel.
        res, stored = await asyncio.gather(
            _run_sync(
                lambda: db_client.table("leads")
                .select("*")
                .eq("conversation_id", conversation_id)
                .limit(1)
                .execute()
            ),
            _stored_contacts(db_client, conversation_id),
        )

        if not res.data:
            has_useful = any(
                entities.get(k)
                for k in [
                    "name", "email", "phone", "origin", "destination",
                    "departure_date", "return_date", "trip_type", "passengers", "cabin_class",
                ]
            )
            if not has_useful:
                return True
            if (stored or {}).get("tunnel") == "support":
                logger.info(f"[{conversation_id}] support chat: the contact goes on the conversation, no lead row")
            else:
                # RT 2: Insert lead
                lead_res = await _run_sync(
                    lambda: db_client.table("leads")
                    .insert({"conversation_id": conversation_id})
                    .execute(),
                    idempotent=False,
                )
                if not lead_res.data:
                    return False
                lead_id = lead_res.data[0]["id"]  # type: ignore[index]
                lead_data = lead_res.data[0]  # type: ignore[index]
                logger.info(f"[{conversation_id}] Lead INSERT success: {lead_id}")
        else:
            lead_id = res.data[0]["id"]  # type: ignore[index]
            lead_data = res.data[0]  # type: ignore[index]

        contact_kept = True
        if entities.get("name"):
            conv_payload["visitor_name"] = entities["name"]
        if entities.get("email"):
            conv_payload["visitor_email"] = entities["email"]
        if entities.get("phone"):
            from app.services.crm import format_phone_international, phone_is_ambiguous
            # A number too short to dial formats to "": it must not wipe the
            # phone the conversation already holds. `_phone_country` (the
            # visit's country, app.services.phone_country) places a number
            # typed the local way (#3296: "04…" from Australia).
            _phone = format_phone_international(entities["phone"], entities.get("_phone_country"))
            if _phone:
                conv_payload["visitor_phone"] = _phone
            elif _is_local_number(entities["phone"]) or phone_is_ambiguous(entities["phone"], entities.get("_phone_country")):
                # A local number with no country to place it, or one its country reads two ways, is kept
                # for the agent to check, never dialled as a guess.
                from app.db.supabase import patch_conversation_presence

                contact_expected.add("phone_to_check")
                if not await patch_conversation_presence(
                    conversation_id, {"phone_to_check": re.sub(r"[^\d ]", "", entities["phone"]).strip()}
                ):
                    # Not kept: the caller must not say it was (card_buttons). The other writes still go.
                    _record_lead_write_error(conversation_id, "phone_to_check", RuntimeError("phone_to_check not saved"))
                    contact_kept = False
                else:
                    contact_saved.append("phone_to_check")
        contact_expected.update(conv_payload)

        if entities.get("origin"):
            lead_payload["origin_code"] = entities["origin"]
        if entities.get("destination"):
            lead_payload["destination_code"] = entities["destination"]
        if entities.get("passengers"):
            lead_payload["passengers"] = entities["passengers"]
        if entities.get("cabin_class"):
            lead_payload["cabin_class"] = entities["cabin_class"]
        if entities.get("departure_date"):
            _dep = _validate_future_date(entities["departure_date"])
            if _dep and _departure_is_the_return(_dep, entities, lead_data):
                LEAD_WRITE_HEALTH["departure_kept"] += 1
                logger.info(f"[{conversation_id}] departure {_dep} not written: it is the lead's return, "
                            f"and the message did not speak of leaving (the departure stays {lead_data.get('departure_date')})")
                _dep = None
            if _dep:
                lead_payload["departure_date"] = _dep
        if entities.get("return_date"):
            _ret = _validate_future_date(entities["return_date"])
            if _ret:
                lead_payload["return_date"] = _ret
        elif entities.get("_clear_return_date"):
            # KAZUO: "actually one way" must UNSET the return date. Without
            # this the summary kept showing a return he had just cancelled —
            # writes could only ever add, never take away.
            lead_payload["return_date"] = None
        if entities.get("trip_type"):
            lead_payload["trip_type"] = entities["trip_type"]
            # The slot policy counts trip type as answered only when the
            # client said it; record that, when the column exists.
            if "trip_notes" in lead_data:
                _tn = lead_data.get("trip_notes")
                _tn = dict(_tn) if isinstance(_tn, dict) else {}
                if _tn.get("trip_type_source") != "client":
                    _tn["trip_type_source"] = "client"
                    lead_payload["trip_notes"] = _tn
        # `is not None`: an explicit 0 (a correction) clears a stale count.
        # The dates are a window (#3932): the panel's Trip card shows it as one, never as a fixed Out and Back.
        # Only where the column is (migration 040), as its CHECK allows.
        if entities.get("dates_window") is True and "dates_flexibility" in lead_data:
            lead_payload["dates_flexibility"] = "window"
        # A new pair of dates that is no window replaces the window the lead held: #3932's "anytime between July 7
        # and Sept 15", then "depart July 5 and return July 12". Both of the window's marks go in the same write,
        # or the card shows the new trip as a window and hides Out and Back (CodeRabbit #301). The window's own
        # ends written again (the AI's tool reading the same message) keep it. The dates are fixed only when the
        # client said so (date_flexible False, as the card reads it), else unknown: NULL, as migration 050 reads it.
        window_replaced = (
            entities.get("dates_window") is not True and _holds_a_window(lead_data)
            and bool(lead_payload.get("departure_date")) and bool(lead_payload.get("return_date"))
            and (lead_payload["departure_date"], lead_payload["return_date"])
            != (str(lead_data.get("departure_date") or "")[:10], str(lead_data.get("return_date") or "")[:10])
        )
        if window_replaced and "dates_flexibility" in lead_data:
            lead_payload["dates_flexibility"] = "exact" if entities.get("date_flexible") is False else None
        if entities.get("_children_count") is not None:
            lead_payload["children_count"] = entities["_children_count"]
        if entities.get("_infant_count") is not None:
            lead_payload["infant_count"] = entities["_infant_count"]
        # The route shown, from the two sides as this turn leaves them: a turn that names one side alone, a destination
        # corrected to Lisbon, left the stored "JFK → LHR" beside the codes JFK and LIS, and the lead list, the offers
        # queue and the generator read the old route (CodeRabbit #321, round 51)
        if entities.get("origin") or entities.get("destination"):
            route_from = lead_payload.get("origin_code") or lead_data.get("origin_code")
            route_to = lead_payload.get("destination_code") or lead_data.get("destination_code")
            if route_from and route_to:
                lead_payload["route_display"] = f"{route_from} → {route_to}"

        # Methodology signals ride the same UPDATE: merged into intent_signals
        # so other keys survive, and written only when something changed. The cabins to compare leave out the
        # lead's own, as this turn leaves it.
        signals = signals_from_entities(
            entities, cabin=lead_payload.get("cabin_class") or lead_data.get("cabin_class") or "business")
        if window_replaced:
            signals["dates_window"] = False
        # A cabin the client names in this message, without cabins by traveller or leg, replaces the split said
        # before: "1 business and 2 economy", then "business for everyone", showed the old split under the Business
        # lead, in the summary, the chat line and the notes (CodeRabbit #302). A message that names no cabin keeps it,
        # and so does a cabin only the model's tool said again (_cabin_from_tool, orchestrator).
        _raw_signals = lead_data.get("intent_signals")
        mix_replaced = (
            bool(entities.get("cabin_class")) and not entities.get("cabin_mix")
            and not entities.get("_cabin_from_tool")
            and isinstance(_raw_signals, dict) and bool(_raw_signals.get("cabin_mix"))
        )
        if signals or mix_replaced:
            raw_existing = lead_data.get("intent_signals")
            # 93% of lead rows carry legacy ARRAY-shaped intent_signals — a
            # list must never raise, and non-empty legacy data is preserved.
            existing_signals = (
                raw_existing if isinstance(raw_existing, dict)
                else ({} if not raw_existing else {"legacy": raw_existing})
            )
            merged_signals = {**existing_signals, **signals}
            if mix_replaced:
                merged_signals.pop("cabin_mix", None)
            # The newest stop limit replaces the older one: "direct only", then "max 1 stop" (CodeRabbit #301). The
            # card and the agent's line read "direct only" first, so a stale one hid the limit said since. Both
            # said in one turn stay, as said.
            if "max_stops" in signals and "nonstop_only" not in signals:
                merged_signals.pop("nonstop_only", None)
            if "nonstop_only" in signals and "max_stops" not in signals:
                merged_signals.pop("max_stops", None)
            # Dates said fixed take the limit on how far they moved with them, and so does a limit turned down ("No"
            # to "Would a day or two either side work?", after_contact.CLEAR_DATES_FLEX): "a day or two either side",
            # then "Keep these dates", then "flexible" showed the old limit again (CodeRabbit #301). The same
            # preference said again, or the same message read twice (the AI's tool), keeps the limit still said.
            if "dates_flex" not in signals and (
                    signals.get("date_flexible") is False or entities.get("_clear_dates_flex")):
                merged_signals.pop("dates_flex", None)
                merged_signals.pop("dates_legs", None)
            elif "dates_flex" in signals and "dates_legs" not in signals:
                # One range for the whole trip, or for one leg, said since: the two legs' ranges go (#3969).
                merged_signals.pop("dates_legs", None)
            # An airline wished for in one message and refused in another: the newer word on it stands
            # (CodeRabbit #321).
            settle_airlines(merged_signals, signals)
            if signals.get("must_haves"):
                # Every need said so far: "aisle seat", then "travel insurance" keeps both.
                merged_signals["must_haves"] = merge_must_haves(
                    existing_signals.get("must_haves"), signals["must_haves"])
            # "Call me", then "text only" or "no calls": the newest wish wins
            # and the call is no longer owed (CodeRabbit #262). A call wanted first in the same message is not
            # turned down by the other way said with it: "preferred is call. but i also like to have whatsapp chat"
            # (#4002) noted the client "ASKED FOR WHATSAPP, NOT CALLS".
            call_turned_down = turns_down_calls(signals.get("contact_channel")) and not signals.get("call_first")
            if call_turned_down:
                merged_signals.pop("call_first", None)
            if signals.get("call_first"):
                # The panel reads it as "Asks: a call back"; the order is the notes' line (callback_intent).
                merged_signals["callback_requested"] = True
                if not signals.get("contact_channel"):
                    # A call wanted first now withdraws an older "no calls": the two never stand together, and with
                    # both the order was read as none (CodeRabbit #305). The other ways said before stay, after it.
                    _ways = [w.strip() for w in str(existing_signals.get("contact_channel") or "").split(",")]
                    _left = ", ".join(w for w in _ways if w and w != "no calls")
                    if _left:
                        merged_signals["contact_channel"] = _left
                    else:
                        merged_signals.pop("contact_channel", None)
            if signals.get("contact_channel"):
                # "text only", then "please don't text me": the withdrawal
                # replaces the wish instead of both standing, and an earlier
                # "no calls" survives a later "no texts".
                merged_signals["contact_channel"] = merge_contact_channel(
                    existing_signals.get("contact_channel"), signals["contact_channel"],
                )
                if call_turned_down and merged_signals.get("callback_requested"):
                    merged_signals["callback_requested"] = False
            if merged_signals != existing_signals or raw_existing != existing_signals:
                lead_payload["intent_signals"] = merged_signals
                base_notes = lead_data.get("notes")
                if call_turned_down:
                    # The panel reads a CLIENT ASKED TO BE CALLED line as
                    # "Asks: a call back": it goes with the wish.
                    without_call = notes_without_call(
                        base_notes, texts="text" in {p.strip() for p in signals["contact_channel"].split(",")},
                    )
                    if without_call is not None:
                        base_notes = without_call
                        lead_payload["notes"] = without_call
                # The lines this service wrote for the stored signals (_ours_among: word for word, or but for the way
                # to reach the client and the price seen, which other writers store) are the ones a new line replaces,
                # or that go when nothing is left to say: a person's own line that starts "Chat: " stays, whatever
                # the client said since (CodeRabbit #321).
                # ... and none of them when the line the stored signals give was a person's row (_CHAT_LINE_THEIRS):
                # it was not written then, and stays theirs (CodeRabbit #321, round 47).
                previous = () if existing_signals.get(_CHAT_LINE_THEIRS) else _lines_written(existing_signals)
                context_line = build_chat_context_line(merged_signals)
                if context_line and _line_is_theirs(base_notes, context_line, previous):
                    merged_signals[_CHAT_LINE_THEIRS] = True
                    merged_signals.pop(_CHAT_LINE_WRITTEN, None)
                else:
                    merged_signals.pop(_CHAT_LINE_THEIRS, None)
                    if context_line:
                        merged_signals[_CHAT_LINE_WRITTEN] = context_line
                    else:
                        merged_signals.pop(_CHAT_LINE_WRITTEN, None)
                if context_line:
                    notes = _append_note(base_notes, context_line, previous)
                else:
                    # Nothing left to say: the split a cabin named since replaced (mix_replaced), or a value that is
                    # no text in the airline's place, which the line never shows (build_chat_context_line): our line
                    # goes, so the notes no longer say "Prefers=Delta" after the client named another airline
                    # (CodeRabbit #321), nor the line written before a list was left out of it, "Chat:
                    # Prefers=['Delta']" (_line_written_before) (CodeRabbit #321).
                    notes = _without_lines_written(base_notes, previous)
                if notes is not None:
                    lead_payload["notes"] = notes

        # Multi-city: the full leg chain leads the notes, BEFORE the persona
        # line — the consultant must see the real itinerary first (conv #1244).
        # The rows after it stay as they are, a blank one last too (_rows_text), and the notes there are read the same
        # way: stripped, a person's "  Called twice." and the blank row after it lost that row for good, the writers
        # after it building on what was left (CodeRabbit #321, round 49).
        if entities.get("itinerary"):
            _itin_line = f"Itinerary: {entities['itinerary']}"
            _current_notes = lead_payload.get("notes", lead_data.get("notes") or "")
            _kept = [
                ln for ln in _current_notes.splitlines()
                if not ln.strip().startswith("Itinerary: ")
            ]
            _new_notes = _rows_text([_itin_line, *_kept])
            if _new_notes != _rows_text((lead_data.get("notes") or "").splitlines()):
                lead_payload["notes"] = _new_notes

        # What the client said of a cruise's days or of a way back from another city (trip_constraints): a line
        # each, once (a resend, the tool's second write), before our "Chat:" line, which stays last. They go right
        # before the first "Chat:" line, and every row from it on stays in its order: a block of ours written over two
        # rows before round 40 ("Chat: Prefers=Delta" / "or Emirates") stays whole, where the "Chat:" rows alone were
        # moved after the new lines, its other row left before them, and the block, no longer whole, was never
        # replaced (CodeRabbit #321, round 43). Its blank rows stay too: a block "Chat: Prefers=Delta" / "" / "or
        # Emirates" lost its blank row here, and no longer read as the one the stored value gives (CodeRabbit #321,
        # round 44).
        _said_lines = [ln.strip() for ln in (entities.get("_note_lines") or []) if isinstance(ln, str) and ln.strip()]
        if _said_lines:
            _current_notes = lead_payload.get("notes", lead_data.get("notes") or "")
            _lines = _current_notes.splitlines()
            _new = [ln for ln in dict.fromkeys(_said_lines) if ln not in {x.strip() for x in _lines if x.strip()}]
            if _new:
                _first_chat = next((i for i, ln in enumerate(_lines) if ln.strip().startswith("Chat: ")), len(_lines))
                lead_payload["notes"] = _rows_text([*_lines[:_first_chat], *_new, *_lines[_first_chat:]])

        # Each leg's range of dates (intent_signals.dates_legs, #3969): a line each, with the days to check around the
        # leg's date as the lead holds it after this write. Written again when the range or the date changes, gone
        # with the range.
        _legs_notes = _with_leg_lines(
            lead_payload.get("notes", lead_data.get("notes") or ""),
            lead_payload.get("intent_signals", lead_data.get("intent_signals")),
            lead_payload["departure_date"] if "departure_date" in lead_payload else lead_data.get("departure_date"),
            lead_payload["return_date"] if "return_date" in lead_payload else lead_data.get("return_date"),
        )
        if _legs_notes is not None:
            lead_payload["notes"] = _legs_notes

        # The client's order of the ways to reach them, when a call comes first (#4002): a line the agent reads on the
        # card, written again when the order changes and gone with it.
        from app.pipeline.callback_intent import notes_with_contact_order

        _order_notes = notes_with_contact_order(
            lead_payload.get("notes", lead_data.get("notes") or ""),
            lead_payload.get("intent_signals", lead_data.get("intent_signals")))
        if _order_notes is not None:
            lead_payload["notes"] = _order_notes

        # Who flies out and who flies back (leg_groups, #4002): what this message said of each leg's travellers
        # (`_leg_groups`, read by the orchestrator), kept with each leg's route and date as the lead holds them after
        # this write, and the lines the agent reads. A one-way trip has no way back, and its legs go. Only where the
        # column is (migration 040).
        if "trip_notes" in lead_data:
            from app.pipeline import leg_groups

            # This turn's legs (`_leg_outcome`, merged from the lead the turn read before this lock) on the lead as it
            # is now: a leg another turn changed meanwhile stays as that turn left it, and the trip's count is the
            # larger group of the two (CodeRabbit #305). Groups alone (`_leg_groups`) are written as they are.
            _legs_now = leg_groups.onto(lead_data, entities.get("_leg_outcome"))
            _groups_now = _legs_now.groups if _legs_now is not None else entities.get("_leg_groups")
            if _legs_now is not None and _legs_now.lead_group is not None:
                _g = _legs_now.lead_group
                lead_payload.update(passengers=_g.total, children_count=_g.children, infant_count=_g.infants)
            _after = {**lead_data, **lead_payload}
            _held_before = leg_groups.stored(lead_data)
            _tn_legs = leg_groups.synced(_after.get("trip_notes"), _after, _groups_now)
            if _tn_legs is not None:
                lead_payload["trip_notes"] = _tn_legs
                _after["trip_notes"] = _tn_legs
                # A split trip made one-way: the way out's travellers are the trip's, not the larger group the lead
                # held for both legs (one out, two back, then "make it one-way" kept two, CodeRabbit #305): the way out
                # as this message left it ("Make it one-way. Outbound: 2 adults"), else as the lead held it. A count
                # this message gave the trip stays; one this write took from the legs (`_leg_groups`) is the legs'.
                _legs_count = "_leg_groups" in entities or _legs_now is not None
                if _held_before and not leg_groups.stored(_after) and (
                        "passengers" not in lead_payload or _legs_count) and str(
                        _after.get("trip_type") or "") == "one_way" and not _after.get("return_date"):
                    _out = leg_groups.Group.of((_groups_now or {}).get(leg_groups.OUT)) or (
                        None if "passengers" in lead_payload else _held_before[leg_groups.OUT])
                    if _out is not None:
                        lead_payload.update(passengers=_out.total, children_count=_out.children,
                                            infant_count=_out.infants)
                        _after.update(passengers=_out.total, children_count=_out.children, infant_count=_out.infants)
            _leg_lines = leg_groups.with_agent_lines(
                lead_payload.get("notes", lead_data.get("notes") or ""), leg_groups.agent_lines(_after))
            if _leg_lines is not None:
                lead_payload["notes"] = _leg_lines

        # RT 2-3: Update conv + lead in parallel (when both have data)
        tasks = []
        if lead_id is None:
            # A support chat with no lead: the trip has no row to go on, only the contact is written.
            lead_payload.clear()
        if conv_payload:
            tasks.append(
                _run_sync(
                    lambda: db_client.table("conversations")
                    .update(conv_payload)
                    .eq("id", conversation_id)
                    .execute()
                )
            )
        if lead_payload:
            tasks.append(
                _run_sync(
                    lambda: db_client.table("leads")
                    .update(lead_payload)
                    .eq("id", lead_id)
                    .execute()
                )
            )
        contact_reached = True
        if tasks:
            # Both writes settle before an error goes on: one still in flight would land after the
            # lock is released, under the next writer's score (CodeRabbit #268, round 3).
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            # The chat's contact saved is told to the agent's open chat even when the lead's write failed
            # (CodeRabbit #282, round 3); the conversation's write is the first task when there is one.
            if conv_payload and not isinstance(outcomes[0], BaseException):
                contact_saved.extend(conv_payload)
                await _tell_the_panel(conversation_id, conv_payload)
            # The trip saved is told to the open Trip card even when the conversation's write failed (CodeRabbit
            # #298); the lead's write is the last task when there is one.
            if lead_payload and not isinstance(outcomes[-1], BaseException):
                await _tell_the_panel_lead(conversation_id, lead_payload)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

        # Score from merged local state (no re-select lead + conv): this
        # call's contacts first, then the ones the conversation already holds.
        merged_lead = {**lead_data, **lead_payload}
        merged_conv = {k: conv_payload.get(k) or (stored or {}).get(k) for k in _CONTACT_FIELDS}

        new_score = _calculate_score(merged_lead, merged_conv)
        new_tier = "gold" if new_score >= 80 else "silver" if new_score >= 50 else "bronze"

        # Stored contacts unread: this score is a floor, not the truth. It may
        # raise the stored score, never lower it.
        floor_below_stored = stored is None and new_score < (lead_data.get("score") or 0)
        # No lead row (a support chat), no score to keep.
        if lead_id is not None and new_score != lead_data.get("score") and not floor_below_stored:
            await _run_sync(
                lambda: db_client.table("leads")
                .update({"score": new_score, "tier": new_tier})
                .eq("id", lead_id)
                .execute()
            )
        return contact_kept

    except Exception as e:
        # The chat reply stays alive, but the money path must scream: a /health counter and one line with the
        # operation, the database's code and the fields in flight. Never their values: the payload holds the
        # trip and the notes, and the database's text for a refused row holds the row.
        fields = sorted({*conv_payload, *lead_payload}) or sorted(
            k for k, v in (entities or {}).items() if v and not k.startswith("_")
        )
        logger.error(_lead_write_failure(conversation_id, "update_lead_from_entities", e, fields))
        return False
    finally:
        if contact_report is not None:
            contact_report["saved"] = sorted(contact_saved)
            # A contact the call carried and did not write: its write failed, or an earlier step (the lead's
            # read or insert) stopped the call before the writes.
            contact_report["failed"] = bool(
                contact_asked and (not contact_reached or contact_expected - set(contact_saved))
            )
        lock.release()
