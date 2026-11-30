"""What a client writes once their contact is on the chat.

The cruise chat (29 Nov 2026) gave its email, and then three more messages: a wish ("overnight, with lay down
seats for bed"), a change ("the return is from Rome") and a smile. None of the three reached the lead the agent
reads, and the smile got a second goodbye. Each kind is answered its own way:

- a thanks, an "ok", a smile (is_social_ack): kept with the chat, never answered. The caller decides when it is
  one: after the closing, or when our last message asked nothing (app.api.chat);
- a wish: onto the lead, and the reply names what was saved, only once it is (save_details, noted);
- a change: the field it names, when the client says it in so many words ("Actually, make it 3 of us"); a way
  back from another city or a cruise's day is a note for the agent, never the trip's route or dates
  (trip_constraints).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional

from app.pipeline import date_ranges

logger = logging.getLogger(__name__)

# Pictures and faces: "🙂", "👍🏼", ":)", ":-D", "<3", "^^".
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF←-⇿⌀-➿⬀-⯿️‍]+")
_EMOTICON_RE = re.compile(r"(?<!\w)(?:[:;=8][-o*'^]?[)\](\[dDpP3*]+|<3+|\^[_-]*\^|\(:|xD+)(?!\w)")
# What an "ok" or a thanks is made of. "yes" and "sure" too: the caller asks only when we asked nothing.
_ACK_WORD = (
    r"thank\s*(?:you|u|ya|yu)|thanks|thanx|thnx|thx|ty|tysm|tyvm|cheers|much\s+appreciated"
    r"|appreciate\s+(?:it|that|you)|many\s+thanks|ok(?:ay|ey)?|k|kk|alright|all\s+right|all\s+good"
    r"|sounds\s+(?:good|great|perfect|lovely)|got\s+it|noted|understood|will\s+do|perfect|great|awesome|cool"
    r"|nice|lovely|wonderful|excellent|fantastic|super|brilliant|amazing|good|fine|sure|yes|yep|yeah|yup"
    r"|bye|goodbye|see\s+you|take\s+care"
    r"|have\s+a\s+(?:good|nice|great|lovely)\s+(?:day|one|evening|night|weekend)|you\s+too|same\s+to\s+you"
    r"|gracias|muchas\s+gracias|merci|merci\s+beaucoup|obrigad[oa]|muito\s+obrigad[oa]|perfecto|vale|genial"
    r"|parfait|d'accord|danke"
)
_FILLER = (
    r"so\s+much|very\s+much|a\s+lot|a\s+bunch|again|so|very|really|guys|dear|then|and|for\s+everything"
    r"|for\s+that|for\s+(?:your|the|all\s+the|all\s+your)\s+(?:help|time|info|information|assistance)"
    r"|for\s+helping(?:\s+(?:me|us))?"
)
# Each piece ends where its word ends (CodeRabbit #301): without that, "kkkk…kx" splits into "k" and "kk" in more
# ways than the matcher can try before it fails, and a short message holds the worker for seconds. "bye bye" and
# "good bye" are two pieces each, never one: a piece that two others spell out again is a second way to try.
_ACK_RE = re.compile(rf"^(?:\b(?:{_ACK_WORD}|{_FILLER})\b\s*)+$", re.I)
_ACK_WORD_RE = re.compile(rf"\b(?:{_ACK_WORD})\b", re.I)


def is_social_ack(text: Optional[str]) -> bool:
    """A thanks, an "ok", a goodbye or a smile, and nothing else: "Thanks so much!", "ok 👍", ":)", "Perfect,
    thank you". Not a question ("ok?"), not a number, not a wish beside the thanks ("thanks, and an aisle seat")."""
    raw = (text or "").strip()
    if not raw or len(raw) > 80 or "?" in raw or re.search(r"\d", _EMOTICON_RE.sub(" ", raw)):
        return False
    faces = _EMOJI_RE.search(raw) or _EMOTICON_RE.search(raw)
    words = _EMOTICON_RE.sub(" ", _EMOJI_RE.sub(" ", raw)).replace("’", "'").lower()
    words = re.sub(r"[.,!~\-–—…]+", " ", words)
    words = re.sub(r"\s+", " ", words).strip()
    if not words:
        return bool(faces)
    return bool(_ACK_RE.match(words) and _ACK_WORD_RE.search(words))


def asks_something(text: Optional[str]) -> bool:
    """Our message asks the client something: a question mark in it. "Let me know if there's anything else" asks
    for nothing to answer: a thanks to it is no answer to wait for."""
    return "?" in (text or "")


# The client changes what they asked, in so many words: "actually", "instead", "change", "make it", "sorry".
_CHANGE_RE = re.compile(
    r"\b(?:actually|instead|rather|change|changed|correction|update|wrong|mistake|sorry|make\s+it|now"
    r"|not\s+\w+\s+but)\b",
    re.I,
)


@dataclass
class Saved:
    """What save_details did with one message.

    `labels`: what the reply may say was saved, only when the write landed. `failed`: the lead could not be read
    or written for what the message carried (counted in /health by lead_service, and by the caller). `airport`:
    a way back whose airport the consultant confirms."""

    labels: list[str] = field(default_factory=list)
    failed: bool = False
    airport: bool = False
    # A cabin to price to compare, or cabins by traveller or by leg, among what was saved: the consultant confirms
    # what the offer can include (the owner, 30 Nov 2026), never a promise that it will.
    cabins: bool = False


def _city(code: Optional[str]) -> Optional[str]:
    """ "ORD" as the client would say it ("Chicago"), else the code."""
    from app.pipeline.entity_extractor import CITY_TO_CODE

    if not code:
        return None
    names = [n for n, c in CITY_TO_CODE.items() if c == code and len(n) >= 4]
    return names[0].title() if names else code


def _day_of(iso) -> Optional["date"]:
    from datetime import date

    if not iso:
        return None
    try:
        return date.fromisoformat(str(iso)[:10])
    except (TypeError, ValueError):  # noqa: silent — a date that does not read is left out of the reply, never shown
        return None


def _short(iso: Optional[str]) -> Optional[str]:
    d = _day_of(iso)
    return f"{d.day} {d.strftime('%b')}" if d else None


def _joined(labels: list[str]) -> str:
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


def noted(saved: Saved) -> str:
    """The reply for what was saved: "Noted: lie-flat seat and overnight flight. Your consultant will see it with
    your request." Nothing promised beyond the lead the agent reads."""
    tail = "Your consultant will confirm the airport." if saved.airport else (
        "Your consultant will confirm what the offer can include." if saved.cabins else
        "Your consultant will see it with your request.")
    return f"Noted: {_joined(saved.labels)}. {tail}"


async def save_details(conversation_id: str, message: str) -> Saved:
    """Read a message the client wrote after giving their contact, and put on the lead what it says.

    Wishes (needs such as a lie-flat seat or an overnight flight, non-stop or a limit on stops, an airline, dates
    that are a window, flexible or fixed in so many words, how long the stay is, a rough time, an area with no city, a
    destination left open) always go. Travellers, cabin, dates and route go when the client says they change
    them ("Actually, make it 3 of us"), and a date change only when it reads one way
    (corrections.classify_correction asks nothing). A side
    of the trip the lead has none of goes without that word ("SEA to FLL", "From Chicago", the answer to the question
    after the contact: trip_fills, 29 Nov 2026), unless the message's route disagrees with the side the lead holds
    (that is a change, or another trip). A date said without the word stays a question ("Can you also check June
    2?"). "Make it one way" said of the trip makes it one: its return goes. A cruise's day, a way back from another city and a leg the client adds ("Also, add a flight from
    Paris to Rome") are notes (trip_constraints, corrections.detect_extra_leg): the trip keeps its route. A message
    with none of these writes nothing, and reads no lead."""
    from app.pipeline import trip_constraints
    from app.pipeline.entity_extractor import CABIN_RE, extract_entities
    from app.services import lead_service

    text = (message or "").strip()
    extracted = extract_entities(text)
    change = bool(_CHANGE_RE.search(text))
    said = trip_constraints.read(text)
    lead: Optional[dict] = None
    lead_unread = False
    # A place said with no word of change fills the side the lead has none of (29 Nov 2026: "SEA to FLL", "From
    # Chicago"), so the lead is read for it too.
    fills_maybe = may_answer(text) or bool(extracted.origin_code or extracted.destination_code)
    fills: dict = {}
    ask: Optional[dict] = None
    if change or said or trip_constraints.mentions_way_back(text) or fills_maybe:
        lead = await lead_service.get_or_create_lead(conversation_id)
        if not isinstance(lead, dict):
            # ensure_lead logged and counted it. The wishes and a cruise's notes still go (the writer reads the
            # lead itself); a change, which is read against the lead, does not.
            lead, lead_unread = None, True
        # The question waiting is read for an answer it may hold, and for a cabin changed: the answer to "What would
        # you like to change?" ("Make it First class", answered).
        if lead is not None and (may_answer(text) or (change and extracted.cabin_class)):
            ask = await open_ask(conversation_id)
        if lead is not None and fills_maybe:
            fills = trip_fills(text, extracted, lead, ask)
        said = trip_constraints.read(
            text, lead, route=(extracted.origin_code or fills.get("origin"),
                               extracted.destination_code or fills.get("destination")),
        )
    reading = said.on(extracted) if said else extracted

    entities: dict = {}
    labels: list[str] = []
    if reading.needs:
        entities["must_haves"] = reading.needs
        labels.extend(reading.needs.split("; "))
    if reading.nonstop_only:
        entities["nonstop_only"] = True
        labels.append("non-stop flights only")
    elif reading.max_stops:
        entities["max_stops"] = reading.max_stops
        labels.append(f"at most {reading.max_stops} stop{'s' if reading.max_stops == 2 else ''}")
    if reading.dates_window:
        entities["dates_window"] = True
        entities["date_flexible"] = True
        labels.append("any dates in that window")
    if reading.stay_length:
        entities["stay_length"] = reading.stay_length
        labels.append(f"a stay of {reading.stay_length}")
    if reading.airline_preference:
        entities["airline_preference"] = reading.airline_preference
        labels.append(f"{reading.airline_preference} preferred")
    if reading.airline_avoid:
        entities["airline_avoid"] = reading.airline_avoid
        labels.append(f"not {reading.airline_avoid}")
    if reading.date_flexible is True and not reading.dates_window:
        entities["date_flexible"] = True
        labels.append("flexible dates")
    elif reading.date_flexible is False:
        # Dates said fixed with no question asked ("My dates are etched in stone", 30 Nov 2026): the card shows
        # Fixed, and the limit on how far they moved goes with it (lead_service), as for "Keep these dates".
        entities["date_flexible"] = False
        labels.append("fixed dates")
    # The answer to the dates question after the contact (dates_move): what it says of the dates wins.
    if "date_flexible" in fills:
        entities["date_flexible"] = fills["date_flexible"]
        label = "flexible dates" if fills["date_flexible"] else "fixed dates"
        labels[:] = [x for x in labels if x not in ("flexible dates", "fixed dates")] + [label]
    # How far the dates move: the answer's reading, else the message's own (ranges said with no question asked, #3969):
    # the note, and each leg's range when both legs have one (said back with the days to check, below).
    flex_note = fills["dates_flex"] if "dates_flex" in fills else reading.dates_flex
    legs = fills["dates_legs"] if "dates_legs" in fills else (None if "dates_flex" in fills else reading.dates_legs)
    if flex_note:
        entities["dates_flex"] = flex_note
    if legs:
        entities["dates_legs"] = legs
    elif flex_note:
        labels.append(flex_note)
    if fills.get(CLEAR_DATES_FLEX):
        entities[CLEAR_DATES_FLEX] = True
    travel_when = reading.travel_when or fills.get("travel_when")
    if travel_when:
        entities["travel_when"] = travel_when
        labels.append(f"travel in {travel_when}")
    if reading.destination_area:
        entities["destination_area"] = reading.destination_area
        labels.append(f"somewhere in {reading.destination_area}")
    if reading.destination_open:
        entities["destination_open"] = True
        labels.append("open to destination ideas")
    # A price to compare ("Can you also quote economy?") and cabins by traveller or by leg ("1 business and 2
    # economy") are wishes too: the agent reads them, in the client's words for the second, and the lead keeps its
    # cabin, which changes only when the client says it does (entity_extractor.read_cabins).
    if reading.cabin_compare:
        from app.pipeline.entity_extractor import CABIN_NAMES

        entities["cabin_compare"] = reading.cabin_compare
        owned = str((lead or {}).get("cabin_class") or "business")
        named = [CABIN_NAMES.get(k, k) for k in dict.fromkeys(reading.cabin_compare) if k != owned]
        if named:
            labels.append(f"{_joined(named)} {'price' if len(named) == 1 else 'prices'} to compare")
    if reading.cabin_mix:
        entities["cabin_mix"] = reading.cabin_mix
        labels.append(reading.cabin_mix)

    notes: list[str] = list(said.notes) if said else []
    if change and lead is not None:
        from app.pipeline.corrections import classify_correction, detect_extra_leg

        # The leg is read on its own: classify_correction asks first when the leg's date falls after the trip's
        # return, and would say no leg at all.
        leg = detect_extra_leg(reading, lead, text)
        if reading.passengers:
            entities["passengers"] = reading.passengers
            entities["_children_count"] = reading.children_count
            entities["_infant_count"] = reading.infant_count
            labels.append(f"{reading.passengers} {'traveller' if reading.passengers == 1 else 'travellers'}")
        if reading.cabin_class and CABIN_RE.search(text):
            entities["cabin_class"] = reading.cabin_class
            labels.append(f"{reading.cabin_class.replace('_', ' ').title()} class")
        if leg:
            # "Also, sorry, add a flight from Paris to Rome": a leg added to the trip, never its new route
            # (corrections.detect_extra_leg). The trip keeps its own; the leg reaches the agent as a note
            # (CodeRabbit #298).
            when = f", {_short(leg.get('date'))}" if _short(leg.get("date")) else ""
            notes.append(f"Added leg: {_city(leg['from'])} → {_city(leg['to'])}{when} (client-stated)")
            labels.append(f"an added flight {_city(leg['from'])} to {_city(leg['to'])}")
        else:
            for key, column, word in (("origin", "origin_code", "from"), ("destination", "destination_code", "to")):
                code = getattr(reading, column)
                if code and code != str(lead.get(column) or "").upper():
                    entities[key] = code
                    labels.append(f"{word} {_city(code)}")
        if classify_correction(reading, lead, text).clear_return and str(lead.get("trip_type") or "") != "one_way":
            # "Actually, make it one way", said of the trip (never "a single traveller"): the trip's type, and its
            # return goes with it (CodeRabbit #298).
            entities["trip_type"] = "one_way"
            entities["_clear_return_date"] = True
            labels.append("one way")
        dates = _changed_dates(text, lead, said)
        entities.update(dates)
        for key, word in (("departure_date", "out"), ("return_date", "back")):
            if dates.get(key) and _short(dates[key]):
                labels.append(f"{word} {_short(dates[key])}")

    if not change and lead is not None:
        # No word of change: a side of the trip goes where the lead has none, unless the message's route disagrees
        # with the side the lead holds ("SEA to FLL" on a lead from IND: a change, or another trip; the agent's).
        held = {"origin_code": lead.get("origin_code"), "destination_code": lead.get("destination_code")}
        disagrees = any(getattr(reading, column) and held[column] and getattr(reading, column) != held[column]
                        for column in held)
        for key, column, word in (("origin", "origin_code", "from"), ("destination", "destination_code", "to")):
            code = getattr(reading, column) or fills.get(key)
            if code and not held[column] and not disagrees and not (said and said.blocks(key, code)):
                entities[key] = code
                labels.append(f"{word} {_city(code)}")

    if legs:
        # Each leg's days to check, first: "Noted: February 16–18 for the outbound, March 31–April 3 for the return
        # and Qatar Airways or Singapore Airlines preferred." The dates are the lead's, or this message's change.
        depart = _day_of(entities.get("departure_date") or (lead or {}).get("departure_date"))
        back = _day_of(entities.get("return_date") or (lead or {}).get("return_date"))
        labels[:] = date_ranges.said_to_client(legs, depart, back) + [x for x in labels if x != "flexible dates"]
    if notes:
        entities["_note_lines"] = notes
    if said and said.notes:
        if said.sails:
            labels.append(
                f"the flight lands by {_short(said.land_by)}" if said.land_by
                else f"the flight lands before your cruise sails on {_short(said.sails)}")
        if said.ends:
            labels.append(f"the flight home leaves after your cruise ends on {_short(said.ends)}")
        if said.way_back_from:
            labels.append(f"return from {said.way_back_from}")

    if not entities:
        return Saved(failed=lead_unread)
    written = await lead_service.update_lead_from_entities(conversation_id, entities)
    if not written:
        return Saved(failed=True)
    logger.info(f"[{conversation_id}] after the contact: {', '.join(sorted(k for k in entities if not k.startswith('_')))}"
                f"{' + notes' if notes else ''} saved")
    got = answered(entities, ask, lead, text)
    if ask and got:
        await record_answer(conversation_id, got, "post_sale", ask)
    return Saved(labels=labels, airport=bool(said and said.way_back_from),
                 cabins=bool(entities.get("cabin_compare") or entities.get("cabin_mix")))


# --- The trip's sides said on their own, and the answer to the question after the contact (29 Nov 2026) ----------
#
# The after-contact audit: "SEA to FLL" told to an agent left the route empty (20 Nov, before the extraction ran in a
# chat an agent holds); "flying out of Louisville Kentucky on June 2nd to Paris" kept the dates and no route (24 Nov);
# the answers to the question after the contact ("Chicago", "No, Dublin") were read by nothing but the AI. Every path
# that reads a client's words (a chat with Skye, one an agent holds, one after the closing) fills from here the side
# of the trip the lead has none of; a side the lead holds changes only as before.

# The conversation's metadata: what the question after the contact asked (card_buttons.ASK_KEY), and its answer once
# one filled something: {"at", "got", "path"} (the funnel, scripts/after_contact_tracking.sql).
ASK_KEY = "after_contact_ask"
ANSWER_KEY = "after_contact_answer"
# A tap under the dates question (card_buttons._dates_choice, 30 Nov 2026): {"kind", "at", "saved"}; the funnel counts
# taps apart from words written. The one question a tap opens after it ("Would a day or two either side work?", "What
# would you like to change?"): {"next", "shown", "at", "message_id"}, read like the first (ask_open), and its answer.
TAP_KEY = "after_contact_tap"
FOLLOWUP_KEY = "after_contact_followup"
FOLLOWUP_ANSWER_KEY = "after_contact_followup_answer"
# The words the client saw (ask["shown"]): the new question, or the words as before (card_buttons.NEXT_ARM, SAME_ARM).
SHOWN_NEXT = "next"
# How long the question waits for its answer: 19 of the 21 answers of the audit came within two minutes.
ASK_OPEN_S = 30 * 60
# The answers that filled something, by path ("tap": a button under the dates question); the ones whose answer could
# not be recorded (shown in /health).
ANSWER_HEALTH: dict = {"ai": 0, "agent": 0, "post_sale": 0, "tap": 0, "unrecorded": 0, "ask_unread": 0}

_YES_RE = re.compile(r"^\W*(?:yes|yeah|yep|yup|correct|right|exactly|indeed|sure|that'?s\s+(?:right|correct)|s[ií]|oui)\b",
                     re.I)
_NO_RE = re.compile(r"^\W*(?:no|nope|nah|not\s+really|actually\s+no|non)\b", re.I)
# "May" or "March" alone, the answer to "What month or dates should we check?": the month (alone it is no month
# elsewhere: entity_extractor.travel_period).
_LONE_MONTH_RE = re.compile(r"^\W*(?:in\s+|maybe\s+|probably\s+|around\s+|early\s+|late\s+|mid\s+)?(may|march)\W*$", re.I)

# The answer to the dates question after the contact (card_words.dates_question, 30 Nov 2026) written instead of
# tapped, and to the one question after "Check nearby dates" ("Would a day or two either side work?"): the dates kept,
# the dates moving, one leg only, how far. English, with the Spanish and French of the buttons' own words. A button's
# label written ("Keep this date", one way) says what the tap says (CodeRabbit #301). "Keep this" holds the dates when
# the words after it say so, or nothing does ("Keep this date", "keep it, thanks"): "Keep this airline" says nothing
# of them (CodeRabbit #301). "Etched in stone" (#3972) keeps them too.
_KEEP_DATES_RE = re.compile(
    r"^\W*keep\W*$"
    r"|\b(?:keep|stick\s+(?:to|with)|go\s+with|stay\s+with|lock\s+in)\s+(?:(?:them|those|these|it|that|this)\b"
    r"(?=\s*(?:$|[^\w\s]|(?:the\s+)?same\b|(?:(?:the|those|these)\s+)?(?:dates?|days?|ones?|options?|flights?|trip"
    r"|itinerary|schedule|timing|plan)\b|(?:please|pls|plz|thanks?|thx|thank\s+you|then|too|and|but|so|ok(?:ay)?"
    r"|exactly|fixed|exact|unchanged|as\s+(?:is|it\s+is|they\s+are)|for\s+now)\b))"
    r"|my\s+dates?\b|our\s+dates?\b|the\s+(?:same\s+)?dates?\b)"
    r"|(?<!not\s)(?<!n't\s)\b(?:fixed|exact|firm)\b|\b(?:set|etched|carved|written)\s+in\s+stone\b"
    r"|\b(?:those|these|the\s+same|my|our)\s+(?:dates?|days?)\s+(?:are\s+)?(?:fine|good|ok(?:ay)?|work|please|only)\b"
    r"|\bno\s+(?:flexibility|change)\b|\bcan'?t\s+(?:move|change)\b|\bas\s+(?:is|they\s+are)\b"
    r"|\b(?:don'?t|do\s+not)\s+(?:change|move)\s+(?:them|the\s+dates?|my\s+dates?|our\s+dates?)\b"
    r"|\bmantener\b|\bmantengan?\b|\bfij[ao]s\b|\bgarder\b|\bgardez\b|\bgardons\b",
    re.I,
)
# Nearby dates named: asked for, or turned down (_near_said reads which).
_NEAR_DATES_RE = re.compile(
    r"\bnear(?:by)?\b|\baround\s+(?:them|those|these|then|that\s+time)\b|\b(?:either|each|both)\s+(?:side|way)s?\b"
    r"|\bflexib\w*|\bflex\b|\bplus\s+or\s+minus\b|\+\s*/\s*-|±"
    r"|\b(?:other|different|close)\s+(?:dates|days)\b"
    r"|\b(?:a\s+)?(?:day|couple\s+of\s+days|few\s+days)\s+(?:earlier|later|before|after)\b"
    r"|\b(?:not|aren'?t|isn'?t)\s+fixed\b"
    r"|\bcercan[ao]s\b|\bproches\b|\bun\s+d[ií]a\s+o\s+dos\b|\bun\s+jour\s+ou\s+deux\b",
    re.I,
)
# Nearby dates turned down, by the words just before them in the same clause: "No need to check nearby dates",
# "don't check nearby dates", "I don't want to look at other dates", "not nearby", "no nearby dates", "not very
# flexible" (CodeRabbit #301: each was read as "check nearby dates"). The "No" that answers the question is a clause of
# its own ("No, check nearby dates") and turns nothing down.
_NEAR_TURNED_DOWN_BEFORE_RE = re.compile(
    r"(?:\bno|\bnot|n't|\bnever|\bwithout)\s+(?:(?:really|even|actually|very|that|too|so)\s+)?"
    r"(?:(?:need|point|reason)\s+(?:(?:to|for|in)\s+)?)?"
    r"(?:(?:check|look|search|consider|bother|want|need|go|do|interested)(?:s|ing|ed)?\s+"
    r"(?:(?:at|for|into|with|in|to)\s+)?){0,2}"
    r"(?:(?:the|any|some)\s+)?$",
    re.I,
)
# ... or by the words after them: "nearby dates aren't needed", "flexible is not possible".
_NEAR_TURNED_DOWN_AFTER_RE = re.compile(
    r"\s*(?:(?:dates?|days?|ones?)\s+)?(?:(?:(?:are|is|would\s+be|will\s+be)\s+(?:not|never)|aren'?t|isn'?t|won'?t\s+be"
    r"|wouldn'?t\s+be)\s+(?:(?:really|even)\s+)?(?:needed|necessary|required|an?\s+option|possible|ok(?:ay)?|wanted)\b)",
    re.I,
)
_CLAUSE_END_RE = re.compile(r"[,;.!?\n]")
_RETURN_ONLY_RE = re.compile(
    r"\b(?:only|just)\s+(?:the\s+)?(?:return|way\s+back|flight\s+back|inbound|coming\s+back)\b"
    r"|\b(?:return|way\s+back|inbound)\s+only\b"
    r"|\b(?:departure|outbound|way\s+out)\s+(?:date\s+)?(?:is\s+|stays\s+)?fixed\b"
    r"|\b(?:return|way\s+back)\s+(?:date\s+)?(?:is\s+|can\s+be\s+)?flexible\b"
    r"|\b(?:nearby|near|other|different|flexib\w*)\s+(?:(?:dates?|days?)\s+)?(?:for|on|with)\s+(?:the\s+)?"
    r"(?:return|way\s+back|flight\s+back|inbound)\b"
    r"|\bsolo\s+(?:la\s+vuelta|el\s+regreso)\b|\b(?:seulement|que)\s+le\s+retour\b",
    re.I,
)
_DEPARTURE_ONLY_RE = re.compile(
    r"\b(?:only|just)\s+(?:the\s+)?(?:departure|way\s+out|flight\s+out|outbound|going\s+out)\b"
    r"|\b(?:departure|outbound)\s+only\b"
    r"|\b(?:return|way\s+back)\s+(?:date\s+)?(?:is\s+|stays\s+)?fixed\b"
    r"|\b(?:departure|outbound|way\s+out)\s+(?:date\s+)?(?:is\s+|can\s+be\s+)?flexible\b"
    r"|\b(?:nearby|near|other|different|flexib\w*)\s+(?:(?:dates?|days?)\s+)?(?:for|on|with)\s+(?:the\s+)?"
    r"(?:departure|outbound|way\s+out|flight\s+out)\b"
    r"|\bsolo\s+(?:la\s+ida|la\s+salida)\b|\b(?:seulement|que)\s+l'aller\b",
    re.I,
)
# One leg kept: "Keep the outbound, check nearby dates for the return" (CodeRabbit #301), the way out fixed and the
# way back moving; "keep the return", the other way. Not one the client says not to keep: "Do not keep the outbound;
# check nearby dates for both legs" lets both move (CodeRabbit #301), and so does "I don't want to hold the return".
_KEEP_OUT_RE = re.compile(r"\b(?:keep|hold)\s+(?:the\s+)?(?:outbound|departure|way\s+out|flight\s+out)\b", re.I)
_KEEP_BACK_RE = re.compile(r"\b(?:keep|hold)\s+(?:the\s+)?(?:return|way\s+back|flight\s+back|inbound)\b", re.I)
_NOT_KEPT_RE = re.compile(r"(?:\bnot|n't|\bnever|\bno\s+(?:need|reason)\s+to)\s+(?:\w+\s+){0,3}$", re.I)
# A yes to "Would a day or two either side work?": at the start, or said of it ("either side is fine").
_AGREE_RE = re.compile(
    r"^\W*(?:yes|yeah|yep|yup|sure|ok(?:ay)?|fine|perfect|great|good|that\s+works|works|sounds\s+good|that'?s\s+fine"
    r"|s[ií]|claro|vale|oui|d'accord|parfait)\b",
    re.I,
)
_AGREE_SAID_RE = re.compile(
    r"\b(?:that|this|it)\s+(?:works|would\s+work|will\s+work|should\s+work)\b"
    r"|\b(?:is|are|'s|would\s+be|sounds)\s+(?:fine|good|ok(?:ay)?|great|perfect)\b",
    re.I,
)
# The limit "Would a day or two either side work?" offers, as the note reads it.
_OFFERED_RANGE = "a day or two either side"
# Set by a limit turned down: the lead keeps no older one (lead_service, the merge of intent_signals.dates_flex).
CLEAR_DATES_FLEX = "_clear_dates_flex"
# What an answer to the dates question puts on the lead, on every path that reads one (the orchestrator, the agent's
# chat, after the closing): what it says wins over the extractor's reading of the same words. dates_legs: each leg's
# range, when the answer gives both legs one (date_ranges, #3969).
DATES_KEYS: tuple[str, ...] = ("date_flexible", "dates_flex", "dates_legs", CLEAR_DATES_FLEX)
# Words that may say how far the dates move ("3 days", "+/- 1 day", "a day either side"): the question is read for them.
_RANGE_HINT_RE = re.compile(
    r"\b(?:a\s+day\s+or\s+two|a\s+couple\s+(?:of\s+)?days|a\s+few\s+days|an?\s+week|an?\s+day\s+(?:either|each|both"
    r"|before|after|earlier|later)|(?:\d{1,2}|one|two|three|four|five|six|seven)\s+(?:days?|weeks?))\b"
    r"|±|\+\s*/?\s*-|(?:\+|(?<![\w/-])[-−–])\s*\d{1,2}(?![\d%]|[.:/,]\d)\s*(?:days?\b|/|,|or\b|$)",
    re.I,
)
_DATES_ANSWER_RES = (_KEEP_DATES_RE, _NEAR_DATES_RE, _RETURN_ONLY_RE, _DEPARTURE_ONLY_RE, _KEEP_OUT_RE, _KEEP_BACK_RE,
                     _RANGE_HINT_RE, _AGREE_RE, _NO_RE)


def _clause_before(text: str, at: int) -> str:
    """The words of `text` before `at`, back to the clause's start (a comma, a full stop)."""
    head = text[:at]
    ends = [m.end() for m in _CLAUSE_END_RE.finditer(head)]
    return head[ends[-1]:] if ends else head


def _blanked(text: str, places) -> str:
    for start, end in places:
        text = text[:start] + " " * (end - start) + text[end:]
    return text


def _leg_kept(pattern: re.Pattern, text: str) -> bool:
    """`text` keeps the leg `pattern` names, and does not say not to (_NOT_KEPT_RE, in the words before it in its
    clause)."""
    return any(not _NOT_KEPT_RE.search(_clause_before(text, m.start())) for m in pattern.finditer(text))


def _near_said(text: str) -> tuple[bool, bool]:
    """(nearby dates asked for, nearby dates turned down) by `text`."""
    asked = turned_down = False
    for m in _NEAR_DATES_RE.finditer(text):
        if (_NEAR_TURNED_DOWN_BEFORE_RE.search(_clause_before(text, m.start()))
                or _NEAR_TURNED_DOWN_AFTER_RE.match(text, m.end())):
            turned_down = True
        else:
            asked = True
    return asked, turned_down


def _flex_note(leg: Optional[str], span: Optional[str]) -> Optional[str]:
    """The note on the lead (intent_signals.dates_flex): the leg that moves and how far."""
    if leg == "return":
        return f"departure fixed, return {span or 'can move'}"
    if leg == "departure":
        return f"return fixed, departure {span or 'can move'}"
    return span


def _dates_note(reading: "date_ranges.Reading", leg: Optional[str], offered: bool) -> Optional[str]:
    """The note for the agent (intent_signals.dates_flex) from the ranges read and the one leg said to move alone
    ("only the return"): each leg's range ("outbound 1 day either side; return 1 day before or 2 days after"), the
    client's words when their legs could not be told apart, one range on the leg said, or the limit offered."""
    if reading.said or reading.legs():
        return reading.note()
    if len(reading.moves) == 1:
        move = reading.moves[0]
        return _flex_note(leg, move.words) if leg else reading.note()
    return _flex_note(leg, _OFFERED_RANGE if offered else None)


def dates_move(text: Optional[str], kind: str) -> dict:
    """What a written answer to the dates question says of the dates (`kind` "flex": keep them, or check nearby ones
    too; "flex_range": "Would a day or two either side work?"): {"date_flexible": bool, "dates_flex": the note,
    "dates_legs": each leg's range}, or {} when it says neither ("yes" or "no" to a choice of two, another subject).

    Nearby dates turned down are dates kept ("No need to check nearby dates"); "No, check nearby dates" asks for them.
    One leg only ("only the return") keeps the other fixed, with no limit unless one is said: a yes to the second
    question takes the limit it offered, a no turns it down and the dates still move, with no limit kept from before
    (CLEAR_DATES_FLEX). "No, not a day or two either side" saves no "a day or two" (CodeRabbit #301). A range for each
    leg in one answer goes to each leg (date_ranges, #3969). What it says of something else ("Keep this airline",
    "I'm not flexible on budget") says nothing of the dates (date_ranges.dates_words)."""
    t = date_ranges.dates_words(text).strip()
    if not t:
        return {}
    reading = date_ranges.read(t, bare=True)
    rest = _blanked(t, reading.refused)
    back_moves = bool(_RETURN_ONLY_RE.search(rest)) or _leg_kept(_KEEP_OUT_RE, rest)
    out_moves = bool(_DEPARTURE_ONLY_RE.search(rest)) or _leg_kept(_KEEP_BACK_RE, rest)
    # Both said fixed, or both said to move: no one leg.
    leg = "return" if back_moves and not out_moves else ("departure" if out_moves and not back_moves else None)
    near, turned_down = _near_said(rest)
    turns_down_limit = kind == "flex_range" and bool(reading.refused or _NO_RE.match(rest))
    offered = bool(kind == "flex_range" and not reading and not turns_down_limit
                   and (_AGREE_RE.match(rest) or _AGREE_SAID_RE.search(rest)))
    if leg or reading or near or offered:
        out: dict = {"date_flexible": True}
        note = _dates_note(reading, leg, offered)
        if note:
            out["dates_flex"] = note
        elif turns_down_limit:
            out[CLEAR_DATES_FLEX] = True
        if reading.leg_parts():
            out["dates_legs"] = reading.leg_parts()
        return out
    if _KEEP_DATES_RE.search(rest) or turned_down:
        return {"date_flexible": False}
    if turns_down_limit:
        return {"date_flexible": True, CLEAR_DATES_FLEX: True}
    return {}


def may_answer(text: Optional[str]) -> bool:
    """The message could answer the question after the contact with a place or a month alone ("Chicago", "May"), or
    say how the dates move ("keep them", "only the return", "3 days"): only then is the question read (the
    conversation's metadata), in a chat an agent holds and after the closing. A cabin read from it (the change "Change
    trip" asks for) reads it too: the callers ask the extractor's reading."""
    from app.pipeline.entity_extractor import places_named

    t = date_ranges.dates_words(text)
    return bool(places_named(text) or _LONE_MONTH_RE.match(t) or any(r.search(t) for r in _DATES_ANSWER_RES))


async def open_ask(conversation_id: str) -> Optional[dict]:
    """The question after the contact while it waits for its answer (ask_open), read from the conversation, as the
    client's answer reads it (as_answered: the city question turned down since reads as the route's). None when there
    is none; also when the conversation could not be read, which is logged and counted (ask_unread): the message is
    still read as any other."""
    from app.db import supabase as db

    try:
        conv = await db.get_conversation_simple(conversation_id)
    except Exception as e:  # noqa: BLE001 — logged and counted; the answer is read without the question
        ANSWER_HEALTH["ask_unread"] += 1
        logger.warning(f"[{conversation_id}] after the contact: the question could not be read ({type(e).__name__})")
        return None
    return await read_ask(conversation_id, ask_open((conv or {}).get("metadata")))


async def read_ask(conversation_id: str, ask: Optional[dict]) -> Optional[dict]:
    """The question waiting, as the client's next words answer it (as_answered), read against every message since it
    was asked: "Different destination" said thirty messages ago still turns the city question down while it waits
    (CodeRabbit #302; the last ten messages alone lost it). A read that fails is logged and counted (ask_unread) and
    reads as the route's, never a city taken as the origin. Any other question, or none, as it is, with no read."""
    from app.db import supabase as db

    if not ask or ask.get("next") != "from_city" or ask.get("followup"):
        return ask
    try:
        since = await db.get_messages_after(conversation_id, str(ask.get("at")), raise_errors=True)
    except Exception as e:  # noqa: BLE001 — logged and counted; read as the route's, never a city taken as the origin
        ANSWER_HEALTH["ask_unread"] += 1
        logger.warning(f"[{conversation_id}] after the contact: the messages after the city question could not be read "
                       f"({type(e).__name__}), read as the route's")
        return as_answered(ask, None, unread=True)
    return as_answered(ask, since)


# The city question turned down (as_answered): the route's sides still missing are read, never the page's city. Two
# places in their order; one place is the side the trip still lacks when it lacks only one, and nothing otherwise.
ROUTE_REST = "route_rest"


def as_answered(ask: Optional[dict], history: Optional[list], unread: bool = False) -> Optional[dict]:
    """The question waiting, as the client's next words answer it. "For Amsterdam, what city would you fly from?"
    (from_city) turned down since it was asked reads as the route's: the client tapped or wrote "Different
    destination" (saved before anything else is), or our question for both ends followed it. The follow-up the tap
    records ("Where would you like to fly to?") comes first when it was recorded (ask_open); when it was not, a city
    said alone must not be read as the origin and Amsterdam as the destination (CodeRabbit #302). `unread`: the
    messages could not be read (the caller logged and counted it), so the tap cannot be ruled out: the route's too.
    Any other question, or none, as it is."""
    from app.services.card_words import BOTH_ENDS_ASKED, OTHER_DESTINATION_WORDS

    if not ask or ask.get("next") != "from_city" or ask.get("followup"):
        return ask
    if unread:
        return {**ask, "next": ROUTE_REST}
    asked_at = _instant(ask.get("at"))
    for m in history or []:
        if not isinstance(m, dict):
            continue
        said_at = _instant(m.get("created_at"))
        if asked_at and said_at and said_at <= asked_at:
            continue
        words = str(m.get("content") or "").strip()
        if (m.get("role") == "user" and words.lower() in OTHER_DESTINATION_WORDS) or (
                m.get("role") in ("ai", "agent") and words in BOTH_ENDS_ASKED):
            return {**ask, "next": ROUTE_REST}
    return ask


def _instant(value) -> Optional["datetime"]:
    """A stored time, or None when there is none or it does not read."""
    from datetime import datetime

    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):  # noqa: silent — a time that does not read keeps the message in, never out
        return None


def ask_open(meta: Optional[dict], now: Optional["datetime"] = None) -> Optional[dict]:
    """The question after the contact, while it waits for its answer: asked under ASK_OPEN_S ago, and no answer
    recorded yet; None otherwise. The one question a tap opened after it (FOLLOWUP_KEY) comes first while it waits,
    marked {"followup": True}: its answer is recorded apart (record_answer)."""
    from datetime import datetime, timezone

    meta = meta if isinstance(meta, dict) else {}
    now = now or datetime.now(timezone.utc)
    follow = _waiting(meta.get(FOLLOWUP_KEY), meta.get(FOLLOWUP_ANSWER_KEY), now)
    if follow is not None:
        return {**follow, "followup": True}
    return _waiting(meta.get(ASK_KEY), meta.get(ANSWER_KEY), now)


def _waiting(ask, answer, now: "datetime") -> Optional[dict]:
    """`ask` while it waits: asked under ASK_OPEN_S before `now`, with no `answer` recorded."""
    from datetime import datetime

    if not isinstance(ask, dict) or not ask.get("at") or answer:
        return None
    try:
        at = datetime.fromisoformat(str(ask["at"]).replace("Z", "+00:00"))
    except (TypeError, ValueError) as e:
        logger.warning(f"after the contact: the question's time is unreadable ({type(e).__name__}: {e})")
        return None
    return ask if 0 <= (now - at).total_seconds() < ASK_OPEN_S else None


def trip_fills(text: Optional[str], extracted, lead: Optional[dict], ask: Optional[dict] = None) -> dict:
    """The trip's sides this message fills where the lead has none ({"origin": "ORD"}), and, while the question after
    the contact waits (`ask`, ask_open), what its answer fills. What the extractor read (`extracted`) is the
    caller's as before: these are only the sides it left empty, said on their own ("From Chicago", entity_extractor
    .sides_said) or as the answer ("Chicago" to "What city will you be flying from?")."""
    from app.pipeline.entity_extractor import sides_said

    lead = lead if isinstance(lead, dict) else {}
    origin, destination = getattr(extracted, "origin_code", None), getattr(extracted, "destination_code", None)
    out: dict = {}
    said_from, said_to = sides_said(text)
    if not origin and said_from and not lead.get("origin_code") and said_from != (destination or lead.get("destination_code")):
        out["origin"] = said_from
    if not destination and said_to and not lead.get("destination_code") and said_to != (origin or lead.get("origin_code")):
        out["destination"] = said_to
    # Only a question the client saw is answered by a place said alone: the control's record says what the new
    # words would have asked, for the funnel, and "Rome" after "Anything they should know?" goes where nothing
    # asked (CodeRabbit #301). So does the new arm's when the lead could not be read and the old words were shown.
    if ask and ask.get("shown") == SHOWN_NEXT:
        known = {"origin_code": origin or out.get("origin") or lead.get("origin_code"),
                 "destination_code": destination or out.get("destination") or lead.get("destination_code")}
        for key, value in answer_to_ask(text, ask, known).items():
            out.setdefault(key, value)
    return out


def answer_to_ask(text: Optional[str], ask: dict, known: Optional[dict] = None) -> dict:
    """What a client's answer to the question after the contact (card_words.next_detail, its kind in ask["next"])
    fills, read against what is already `known` (the trip's origin_code and destination_code, from the lead or
    this message): a place said with no word of its own goes where the question asked.

    - "origin": "Chicago" is where they fly from;
    - "confirm" (a city only the page named, its code in ask["code"]): "Yes", "Yes, from Chicago", and a North
      American city alone ("Chicago") make the page's city the trip's, and the place said the origin; "No, Dublin",
      "Dublin, not Barcelona" make the place said the destination; a city elsewhere, alone ("Athens" to a page about
      Amsterdam), may be either, and is left;
    - "from_city" ("For Amsterdam, what city would you fly from?", AFTER_CONTACT_CITY_FIRST): a city alone, wherever
      it lies, is where they fly from and the page's city the trip's; "No, Honolulu" makes Honolulu the destination;
    - "region" (an area, ask["place"]): a city in it is where they go, one known to lie elsewhere where they fly
      from ("Chicago, Rome"); a city not known either way is left;
    - "route": two places, in their order; "destination": the one place;
    - "dates": "May" alone is the month (travel_when);
    - "flex" (keep the dates, or check nearby ones too) and "flex_range" ("Would a day or two either side work?"):
      how the dates move (dates_move);
    - "change" (after "Change trip"): nothing here, the trip's own reading takes the change.
    A side already known is never filled again."""
    from app.pipeline.areas import NORTH_AMERICA, in_area
    from app.pipeline.entity_extractor import places_named, turned_down

    kind = str((ask or {}).get("next") or "")
    known = known if isinstance(known, dict) else {}
    have_from, have_to = known.get("origin_code"), known.get("destination_code")
    named = places_named(text)
    down = turned_down(text)
    free = [code for code, role in named if role is None]
    out: dict = {}
    if kind == "origin":
        if not have_from and len(free) == 1 and free[0] != have_to:
            out["origin"] = free[0]
    elif kind in ("confirm", "confirm_only"):
        page = str((ask or {}).get("code") or "").upper() or None
        others = [c for c in free if c != page]
        if (page and page in down) or _NO_RE.search(text or ""):
            # Not the page's city: the one place said instead is where they go.
            if not have_to and len(others) == 1:
                out["destination"] = others[0]
        elif page and not have_to:
            said_yes = bool(_YES_RE.search(text or ""))
            # A city alone, with no yes: where they fly from when it lies in North America ("Chicago"); one
            # elsewhere may as well be the page's city corrected ("Athens" to a page about Amsterdam, in the audit),
            # so it is left to the AI's reading and the agent's.
            lone_from = (len(others) == 1 and not have_from and kind == "confirm"
                         and (said_yes or others[0] in NORTH_AMERICA))
            # Never the side the trip already starts from: "Yes" to the page's city that is the client's origin
            # makes no trip to it (CodeRabbit #301), as every other branch here refuses.
            if (said_yes or lone_from or (have_from and not others)) and page != have_from:
                out["destination"] = page
            elif kind == "confirm_only" and len(others) == 1 and others[0] != have_from:
                # "Are you looking to fly to Paris?" asked of a client whose origin is known: "Rome" is the city
                # instead.
                out["destination"] = others[0]
            if lone_from:
                out["origin"] = others[0]
    elif kind == "from_city":
        # "For Amsterdam, what city would you fly from?" (AFTER_CONTACT_CITY_FIRST): the question gives the page's
        # city as the destination and asks only where from. A city said alone is where they fly from, wherever it lies
        # ("Boston", "Athens"), and the page's city the trip's; "From Boston" (the origin read by its word) or "Yes"
        # make the page's city the trip's too; "No, Honolulu" or "Honolulu, not Amsterdam" make the place said the
        # destination, the origin still to ask (Codex on #3977, 30 Nov 2026).
        page = str((ask or {}).get("code") or "").upper() or None
        others = [c for c in free if c != page]
        if (page and page in down) or _NO_RE.search(text or ""):
            if not have_to and len(others) == 1 and others[0] != have_from:
                out["destination"] = others[0]
        elif len(others) == 1 and not have_from:
            # The city the question asked for: where they fly from, and the page's city the trip's.
            if others[0] != have_to:
                out["origin"] = others[0]
                if page and not have_to:
                    out["destination"] = page
        elif page and not have_to and page != have_from and (
                (have_from and not others) or _YES_RE.search(text or "")):
            out["destination"] = page
    elif kind in ("region", "region_city"):
        area = (ask or {}).get("place")
        for code in free:
            inside = in_area(code, area)
            if inside is True and not have_to and "destination" not in out:
                out["destination"] = code
            elif inside is False and kind == "region" and not have_from and "origin" not in out:
                out["origin"] = code
    elif kind == "route":
        if not have_from and not have_to and len(free) == 2:
            out["origin"], out["destination"] = free
    elif kind == ROUTE_REST:
        # After "Different destination" (as_answered): the page's city is out, and so is reading a city alone as the
        # origin while neither side is known. "Boston to Rome" in its order; "Rome" to a trip that starts in Boston is
        # its destination, "Boston" to a trip to Rome its origin.
        if not have_from and not have_to and len(free) == 2:
            out["origin"], out["destination"] = free
        elif len(free) == 1 and bool(have_from) != bool(have_to) and free[0] not in (have_from, have_to):
            out["destination" if have_from else "origin"] = free[0]
    elif kind == "destination":
        if not have_to and len(free) == 1 and free[0] != have_from:
            out["destination"] = free[0]
    elif kind == "dates":
        month = _LONE_MONTH_RE.match(text or "")
        if month:
            out["travel_when"] = month.group(1).title()
    elif kind in ("flex", "flex_range"):
        out.update(dates_move(text, kind))
    return out


async def record_answer(conversation_id: str, got: list[str], path: str, ask: Optional[dict] = None) -> bool:
    """The question after the contact got its answer: what it filled (`got`, the lead's fields and signals), on
    which path ("ai": a chat with Skye, "agent": one an agent holds, "post_sale": after the closing). The question
    waits no more (ask_open). The answer to a question a tap opened (`ask` from ask_open, {"followup": True}) is
    recorded apart, beside the first answer. Not recorded: counted and logged."""
    from datetime import datetime, timezone

    from app.db import supabase as db

    key = FOLLOWUP_ANSWER_KEY if isinstance(ask, dict) and ask.get("followup") else ANSWER_KEY
    payload = {"at": datetime.now(timezone.utc).isoformat(), "got": sorted(set(got)), "path": path}
    if await db.patch_conversation_presence(conversation_id, {key: payload}):
        if path in ANSWER_HEALTH:
            ANSWER_HEALTH[path] += 1
        return True
    ANSWER_HEALTH["unrecorded"] += 1
    logger.warning(f"[{conversation_id}] after the contact: the answer ({', '.join(sorted(set(got)))}) not recorded")
    return False


# What a question a tap opens waits for (FOLLOWUP_KEY): the limit on nearby dates, or the change.
FOLLOWUP_AWAITS: dict[str, tuple[str, ...]] = {
    "flex_range": ("dates_flex",),
    # "Different destination" under "For Amsterdam, what city would you fly from?" (AFTER_CONTACT_CITY_FIRST).
    "destination": ("destination",),
    "change": ("origin", "destination", "departure_date", "return_date", "passengers", "cabin_class"),
}


async def record_tap(conversation_id: str, kind: str, got: list[str], follow: Optional[str],
                     message_id: Optional[str], tap_message_id: Optional[str] = None) -> bool:
    """A tap under the dates question (card_buttons._dates_choice), on the conversation in one write: the tap
    (TAP_KEY, with the id of the client's message it saved: the funnel counts taps apart from words written), the
    answer when it put something on the lead (as any answer, path "tap"), and the one question it opens after it
    (FOLLOWUP_KEY, `follow`: "flex_range" or "change"; `message_id`: our answer that asks it). Not recorded: counted
    and logged; the client was answered all the same."""
    from datetime import datetime, timezone

    from app.db import supabase as db

    now = datetime.now(timezone.utc).isoformat()
    patch: dict = {TAP_KEY: {"kind": kind, "at": now, "saved": bool(got), "user_message_id": tap_message_id}}
    if got:
        patch[ANSWER_KEY] = {"at": now, "got": sorted(set(got)), "path": "tap"}
    if follow:
        patch[FOLLOWUP_KEY] = {"next": follow, "shown": SHOWN_NEXT, "awaits": list(FOLLOWUP_AWAITS.get(follow, ())),
                               "at": now, "message_id": message_id}
    if await db.patch_conversation_presence(conversation_id, patch):
        if got:
            ANSWER_HEALTH["tap"] += 1
        return True
    ANSWER_HEALTH["unrecorded"] += 1
    logger.warning(f"[{conversation_id}] after the contact: the tap ({kind}) not recorded")
    return False


# The lead's fields and signals an answer can fill, as the funnel names them.
ANSWER_FIELDS: tuple[str, ...] = (
    "origin", "destination", "departure_date", "return_date", "passengers", "travel_when", "destination_area",
    "destination_open", "date_flexible", "dates_window", "stay_length", "dates_flex",
)


def answered(entities: dict, ask: Optional[dict] = None, prior: Optional[dict] = None,
             text: Optional[str] = None) -> list[str]:
    """The trip's fields and signals among `entities` that an answer to the question after the contact gave. Dates
    said fixed (date_flexible False) are an answer: "Keep these dates" written (30 Nov 2026). A cabin is one only to
    the question "Change trip" opens, when it changes the lead's (_cabin_changed): `ask` the question waiting
    (ask_open), `prior` the lead before this message's write, `text` the message."""
    got = [k for k in ANSWER_FIELDS
           if entities.get(k) not in (None, "", False) or (k == "date_flexible" and entities.get(k) is False)]
    if _cabin_changed(entities, ask, prior, text):
        got.append("cabin_class")
    return got


def _cabin_changed(entities: dict, ask: Optional[dict], prior: Optional[dict], text: Optional[str]) -> bool:
    """The cabin answers "What would you like to change?" (the question "Change trip" opens): Business on the lead,
    then "Make it First class" reached the card and the funnel counted nothing (CodeRabbit #301). Not a question about
    a cabin ("What does First include?", "Is First much more?"), not the lead's own cabin said again, not one read
    where the lead could not be (`prior` None), and under no other question: answered() counts every question's
    answer, and a cabin is what this one asked for."""
    from app.pipeline.entity_extractor import asks_what_a_cabin_is

    cabin = entities.get("cabin_class")
    if not cabin or not isinstance(ask, dict) or ask.get("next") != "change" or not isinstance(prior, dict):
        return False
    if str(prior.get("cabin_class") or "").lower() == str(cabin).lower():
        return False
    return not (text and ("?" in text or asks_what_a_cabin_is(text)))


def _changed_dates(text: str, lead: dict, said) -> dict:
    """The dates the client changes, read against the lead's own (a day alone, "the 22nd", is in the month of
    the trip), as update_lead_from_entities takes them; {} when the change reads two ways (an impossible pair, a
    choice of days): the message is kept for the consultant, nothing is guessed."""
    from app.pipeline.corrections import classify_correction
    from app.pipeline.entity_extractor import extract_entities

    probe = extract_entities(text, context={"departure_date": lead.get("departure_date")})
    if said:
        probe = said.on(probe)
    if not (probe.departure_date or probe.return_date):
        return {}
    outcome = classify_correction(probe, lead, text)
    if outcome.ask or outcome.extra_leg or outcome.multi_city:
        return {}
    out: dict = {}
    if probe.departure_date:
        out["departure_date"] = probe.departure_date
        out["_departure_said"] = True
    if probe.return_date and not outcome.drop_return:
        out["return_date"] = probe.return_date
    return out
