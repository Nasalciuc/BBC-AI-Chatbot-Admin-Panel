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
    r"|bye|bye\s+bye|goodbye|good\s+bye|see\s+you|take\s+care"
    r"|have\s+a\s+(?:good|nice|great|lovely)\s+(?:day|one|evening|night|weekend)|you\s+too|same\s+to\s+you"
    r"|gracias|muchas\s+gracias|merci|merci\s+beaucoup|obrigad[oa]|muito\s+obrigad[oa]|perfecto|vale|genial"
    r"|parfait|d'accord|danke"
)
_FILLER = (
    r"so\s+much|very\s+much|a\s+lot|a\s+bunch|again|so|very|really|guys|dear|then|and|for\s+everything"
    r"|for\s+that|for\s+(?:your|the|all\s+the|all\s+your)\s+(?:help|time|info|information|assistance)"
    r"|for\s+helping(?:\s+(?:me|us))?"
)
_ACK_RE = re.compile(rf"^(?:(?:{_ACK_WORD}|{_FILLER})\s*)+$", re.I)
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


def _city(code: Optional[str]) -> Optional[str]:
    """ "ORD" as the client would say it ("Chicago"), else the code."""
    from app.pipeline.entity_extractor import CITY_TO_CODE

    if not code:
        return None
    names = [n for n, c in CITY_TO_CODE.items() if c == code and len(n) >= 4]
    return names[0].title() if names else code


def _short(iso: Optional[str]) -> Optional[str]:
    from datetime import date

    try:
        d = date.fromisoformat(str(iso)[:10])
    except (TypeError, ValueError):  # noqa: silent — a date that does not read is left out of the reply, never shown
        return None
    return f"{d.day} {d.strftime('%b')}"


def _joined(labels: list[str]) -> str:
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


def noted(saved: Saved) -> str:
    """The reply for what was saved: "Noted: lie-flat seat and overnight flight. Your consultant will see it with
    your request." Nothing promised beyond the lead the agent reads."""
    tail = "Your consultant will confirm the airport." if saved.airport else (
        "Your consultant will see it with your request.")
    return f"Noted: {_joined(saved.labels)}. {tail}"


async def save_details(conversation_id: str, message: str) -> Saved:
    """Read a message the client wrote after giving their contact, and put on the lead what it says.

    Wishes (needs such as a lie-flat seat or an overnight flight, non-stop or a limit on stops, an airline, dates
    that are a window, how long the stay is) always go. Travellers,
    cabin, dates and route go only when the client says they change them ("Actually, make it 3 of us"), and a
    date change only when it reads one way (corrections.classify_correction asks nothing). "Make it one way" said
    of the trip makes it one: its return goes. A cruise's day, a way back from another city and a leg the client
    adds ("Also, add a flight from Paris to Rome") are notes (trip_constraints, corrections.detect_extra_leg): the
    trip keeps its route. A message with none of these writes nothing, and reads no lead."""
    from app.pipeline import trip_constraints
    from app.pipeline.entity_extractor import CABIN_RE, extract_entities
    from app.services import lead_service

    text = (message or "").strip()
    extracted = extract_entities(text)
    change = bool(_CHANGE_RE.search(text))
    said = trip_constraints.read(text)
    lead: Optional[dict] = None
    lead_unread = False
    if change or said or trip_constraints.mentions_way_back(text):
        lead = await lead_service.get_or_create_lead(conversation_id)
        if not isinstance(lead, dict):
            # ensure_lead logged and counted it. The wishes and a cruise's notes still go (the writer reads the
            # lead itself); a change, which is read against the lead, does not.
            lead, lead_unread = None, True
        said = trip_constraints.read(text, lead)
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
    return Saved(labels=labels, airport=bool(said and said.way_back_from))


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
