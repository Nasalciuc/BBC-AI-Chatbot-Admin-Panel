"""What a client's message says about the trip that no column of the lead holds: the cruise the flights are
for, and a way back from another city.

The cruise chat (29 Nov 2026): "Our cruise leaves on the 10th of March, so we need to arrive the day before"
reads, word for word, as a flight on the 10th, the day the ship sails. A date said of the ship is the day the
flight must land before (or leave after), never a flight's own date: the flight's dates are the ones the message
says apart from the ship. "Actually, the return is from Rome": the place is the way back's, never the trip's
origin or destination, and its airport is the agent's to confirm.

Both reach the agent as lines in the lead's notes (lead_service, `_note_lines`). The reading is the same in a
chat with Alex (orchestrator), after the closing (after_contact) and in a chat an agent holds (operator_card).
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from app.pipeline.entity_extractor import (
    AIRPORTS,
    CITY_TO_CODE,
    ONE_WAY_RE,
    ROUND_TRIP_RE,
    _extract_dates,
)

# The ship, said the ways clients say it: "our cruise leaves", "the ship docks", "we sail on", "embarkation".
_SHIP_RE = re.compile(
    r"\b(?:cruises?|ship|sail|sails|sailing|embark(?:s|ation|ing)?|disembark(?:s|ation|ing)?)\b", re.I
)
# The ship's end rather than its start: "the cruise ends", "the ship docks back", "we disembark".
_SHIP_ENDS_RE = re.compile(
    r"\b(?:ends?|ending|finish(?:es|ing)?|over|docks?|docking|disembark(?:s|ation|ing)?"
    r"|(?:gets?|comes?|arrives?|is)\s+back|back\s+(?:in|to|at)\s+(?:the\s+)?port|returns?\s+(?:to|on|in))\b",
    re.I,
)
# Where the words about the ship stop and the flights' begin: "the cruise leaves March 10 and we fly back…", or
# the travellers' own leaving or arriving: "the cruise sails June 10 and we depart June 8" (CodeRabbit #298). The
# ship's own departure ("the cruise departs June 10") stays the ship's: its subject is the ship.
_FLIGHT_WORD_RE = re.compile(
    r"\b(?:fly|flying|flights?|return|returning|(?:come|coming|head|heading|go|going|get|getting)\s+(?:back|home)"
    r"|(?:we|i|we're|we'll|i'm|i'll)\s+(?:(?:will|would|need\s+to|want\s+to|have\s+to|plan\s+to|are|am|be)\s+)?"
    r"(?:depart|departing|leave|leaving|arrive|arriving|land|landing))\b",
    re.I,
)
# The flight home said apart from the ship ("we fly back June 21"), and the words of a flight out, which make a
# lone date of the rest the departure as the extractor reads it.
_HOME_WORD_RE = re.compile(
    r"\b(?:(?:fly|flying|head|heading|come|coming|go|going|get|getting)\s+(?:back|home)|return|returning)\b", re.I
)
_OUT_WORD_RE = re.compile(
    r"\b(?:fly(?:ing)?\s+(?:out|in|there)|depart(?:s|ing|ure)?|leave|leaving|outbound|arrive|arriving|land|landing)\b",
    re.I,
)
_SENTENCE_RE = re.compile(r"[^.;!?\n]+")
# Where a clause of the same sentence ends: "We fly to Miami and on June 10 our cruise leaves".
_CLAUSE_BREAK_RE = re.compile(r",|\b(?:and|but|then|so|while)\b", re.I)
# "we need to be there the day before", "arrive two days early", "the night before".
_BEFORE_RE = re.compile(
    r"\b(?:(?P<n>\d|one|two|three|a|the)\s+(?:day|night)s?\s+(?:before|early|earlier|prior|ahead)"
    r"|(?:the\s+)?(?:day|night)\s+before)\b",
    re.I,
)
_COUNT = {"a": 1, "the": 1, "one": 1, "two": 2, "three": 3}

# The way back named apart from the trip: "Actually, the return is from Rome", "we fly back from Lisbon to
# Boston". The place is the client's word up to a stop: the end, a mark, or a word that ends it ("on March 20").
# Not "coming back from Paris" or "heading home from a conference": said of where the client is, not of a flight.
_WAY_BACK_RE = re.compile(
    r"\b(?:(?:the|our|my)\s+)?(?:return(?:ing)?(?:\s+(?:flight|leg|trip))?"
    r"|(?:fly|flying)\s+(?:back|home)|way\s+(?:back|home))\b"
    r"(?:\s+(?:is|will\s+be|would\s+be|has\s+to\s+be|should\s+be|needs\s+to\s+be|must\s+be|then|instead|now"
    r"|actually|flight))*"
    r"\s+from\s+(?P<frm>[^\W\d_][\w'-]*(?:\s+[^\W\d_][\w'-]*){0,2}?)"
    r"(?:\s+to\s+(?P<to>[^\W\d_][\w'-]*(?:\s+[^\W\d_][\w'-]*){0,2}?))?"
    r"(?=\s*(?:$|[.,;!?)]|\s(?:on|in|at|around|instead|please|then|and|but|so|because|since|as|is|are|was|will"
    r"|would|should|has|have|needs?|must|can|could)\b))",
    re.I,
)


def _day(iso: str) -> str:
    """'2027-03-10' as the agents read it: '10 Mar 2027'."""
    d = date.fromisoformat(iso)
    return f"{d.day} {d.strftime('%b %Y')}"


def _short(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {d.strftime('%b')}"


def _place(words: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(the place as the client wrote it, its code): a known city or airport, else a name the client
    capitalised ("Civitavecchia") with no code, else (None, None): "back from work" names no place."""
    raw = (words or "").strip(" .,'-")
    if not raw:
        return None, None
    low = raw.lower()
    if low in CITY_TO_CODE:
        return raw.title(), CITY_TO_CODE[low]
    if raw.upper() in AIRPORTS and len(raw) == 3 and raw.isupper():
        return raw.upper(), raw.upper()
    if raw[0].isupper() and all(w[0].isupper() for w in raw.split()):
        return raw, None
    return None, None


def _port(span: str) -> Optional[str]:
    """The city a ship span names ("the cruise leaves Barcelona"), as the client wrote it."""
    for name in sorted((n for n in CITY_TO_CODE if len(n) >= 4), key=len, reverse=True):
        m = re.search(r"\b" + re.escape(name) + r"\b", span, re.I)
        if m:
            return m.group(0).title()
    return None


@dataclass(frozen=True)
class TripSaid:
    """The reading of one message. Empty (falsy) when it speaks of no cruise and no way back."""

    # The flight dates of a message that gives a date of the ship, read from its words that are not about the
    # ship: they replace the message's dates. None when the message gives no date of a ship (its dates stand).
    flight_dates: Optional[tuple[Optional[str], Optional[str]]] = None
    # The ship's days (sailing, end) and the day the client must land by: never a flight's date.
    ship_dates: frozenset = frozenset()
    # The codes the way back names ("from Rome": FCO), never the trip's origin, nor its destination once the
    # trip has one (the lead's, or the page's it opened on): "from Rome" is then the way back of a trip to it.
    not_origin: frozenset = frozenset()
    not_destination: frozenset = frozenset()
    # The way back's place as the client wrote it, and its code when it is a known one.
    way_back_from: Optional[str] = None
    way_back_code: Optional[str] = None
    way_back_to: Optional[str] = None
    # The date said with the way back ("the return is from Rome on March 20"): the return's.
    way_back_date: Optional[str] = None
    sails: Optional[str] = None
    ends: Optional[str] = None
    land_by: Optional[str] = None
    port: Optional[str] = None

    def __bool__(self) -> bool:
        return bool(self.flight_dates is not None or self.way_back_from or self.way_back_date
                    or self.not_origin or self.not_destination)

    def blocks(self, key: str, value) -> bool:
        """True when `value`, read for `key` from this message by the extractor or by the AI's tool, is the
        ship's or the way back's, never the trip's own."""
        if not isinstance(value, str) or not value.strip():
            return False
        if key == "origin":
            return value.strip().upper() in self.not_origin
        if key == "destination":
            return value.strip().upper() in self.not_destination
        if key in ("departure_date", "return_date"):
            day = value.strip()[:10]
            # The flight's own date, said apart from the ship, stands even on a ship's day or the day to land by:
            # "Our cruise leaves June 10. We depart June 9 and arrive the day before" leaves on the 9th
            # (CodeRabbit #301). Only that field: the 9th is still no return.
            said = self.flight_dates[0 if key == "departure_date" else 1] if self.flight_dates else None
            if day in self.ship_dates and day != said:
                return True
            return key == "departure_date" and day == self.way_back_date
        return False

    def on(self, extracted):
        """The extractor's reading of the same message (entity_extractor.ExtractedEntities) with the ship's
        dates and the way back's place taken off: the dates said apart from the ship stand in for the message's,
        the way back's date is the return. A round trip the extractor only inferred from a ship's date goes
        with it; one the client said ("round trip") stays."""
        if not self:
            return extracted
        dep, ret = extracted.departure_date, extracted.return_date
        if self.flight_dates is not None:
            dep, ret = self.flight_dates
        if self.way_back_date:
            ret = self.way_back_date
            if dep == self.way_back_date:
                dep = None
        dep = None if self.blocks("departure_date", dep) else dep
        ret = None if self.blocks("return_date", ret) else ret
        trip_type = extracted.trip_type
        if trip_type == "round_trip" and not ret and extracted.return_date and not ROUND_TRIP_RE.search(self._text):
            trip_type = None
        return dataclasses.replace(
            extracted,
            departure_date=dep,
            return_date=ret,
            trip_type=trip_type,
            origin_code=None if self.blocks("origin", extracted.origin_code) else extracted.origin_code,
            destination_code=(
                None if self.blocks("destination", extracted.destination_code) else extracted.destination_code
            ),
        )

    @property
    def notes(self) -> list[str]:
        """The lines the agent reads on the lead (lead_service, `_note_lines`)."""
        lines: list[str] = []
        if self.sails:
            where = f", from {self.port}" if self.port else ""
            until = f"land by {_short(self.land_by)}" if self.land_by else "the flight lands before it"
            lines.append(f"Cruise sails {_day(self.sails)}{where}: {until}")
        if self.ends:
            lines.append(f"Cruise ends {_day(self.ends)}: the flight home leaves after it")
        if self.way_back_from:
            to = f" to {self.way_back_to}" if self.way_back_to else ""
            which = "airports" if self.way_back_to else "airport"
            lines.append(f"Return from {self.way_back_from}{to} ({which} not confirmed)")
        return lines

    # The message, for the explicit round trip `on` keeps.
    _text: str = dataclasses.field(default="", repr=False, compare=False)


def _ship(text: str) -> Optional[dict]:
    """The ship's days a message gives, and the words that are not about the ship: {"sails", "ends",
    "land_by", "port", "rest"}; None when it gives no date of a ship."""
    spans: list[tuple[int, int]] = []
    sails = ends = port = None
    for sentence in _SENTENCE_RE.finditer(text):
        s, base = sentence.group(0), sentence.start()
        for ship in _SHIP_RE.finditer(s):
            stop = _FLIGHT_WORD_RE.search(s, ship.end())
            end = stop.start() if stop else len(s)
            start = ship.start()
            dep, ret = _extract_dates(s[start:end])
            if not (dep or ret):
                # "On March 10 our cruise leaves": the date before the ship. Not one a flight word governs in the
                # same clause: "We fly out June 8 for our cruise" flies on the 8th, and the ship's day is said
                # apart ("The ship sails June 10", CodeRabbit #301). After a flight word, only a date past a
                # clause break is the ship's: "We fly to Miami and on June 10 our cruise leaves". The break
                # nearest the ship that still has a date after it: a comma right after the date is no clause of
                # its own ("… and on June 10, our cruise leaves", #301 again).
                before = [m.end() for m in _FLIGHT_WORD_RE.finditer(s, 0, start)]
                if before:
                    found = None
                    for b in reversed([m.end() for m in _CLAUSE_BREAK_RE.finditer(s, before[-1], start)]):
                        dates = _extract_dates(s[b:end])
                        if any(dates):
                            found = (b, dates)
                            break
                    if found is None:
                        continue
                    start, (dep, ret) = found
                else:
                    start = 0
                    dep, ret = _extract_dates(s[start:end])
                    if not (dep or ret):
                        continue
            span = s[start:end]
            days = [d for d in (dep, ret) if d]
            if len(days) == 2:
                sails, ends = sails or days[0], ends or days[1]
            elif _SHIP_ENDS_RE.search(span):
                ends = ends or days[0]
            else:
                sails = sails or days[0]
            port = port or _port(span)
            spans.append((base + start, base + end))
    if not spans:
        return None
    rest, last = [], 0
    for a, b in sorted(spans):
        if a >= last:
            rest.append(text[last:a])
        last = max(last, b)
    rest.append(text[last:])
    land_by = None
    before = _BEFORE_RE.search(text)
    if sails and before:
        n = before.group("n")
        days_before = int(n) if n and n.isdigit() else _COUNT.get((n or "the").lower(), 1)
        land_by = (date.fromisoformat(sails) - timedelta(days=days_before)).isoformat()
    return {"sails": sails, "ends": ends, "land_by": land_by, "port": port, "rest": " | ".join(rest)}


def _flight_dates(rest: str) -> tuple[Optional[str], Optional[str]]:
    """The flight dates in the words that are not about the ship. One date said as the flight home ("we fly back
    June 21") is the return, not a departure: the extractor reads a lone date as the departure."""
    dep, ret = _extract_dates(rest)
    if dep and not ret and _HOME_WORD_RE.search(rest) and not _OUT_WORD_RE.search(rest):
        return None, dep
    return dep, ret


def mentions_way_back(text: Optional[str]) -> bool:
    """The message names a way back from a place: only then does its reading need the lead (read)."""
    return bool(text and _WAY_BACK_RE.search(text.replace("’", "'")))


def read(text: Optional[str], lead: Optional[dict] = None,
         route: tuple[Optional[str], Optional[str]] = (None, None)) -> TripSaid:
    """What `text` says of a ship and of a way back (see the module's docstring).

    The way back counts only on a trip that has its start (`lead`'s origin): before it, "returning from
    Barcelona to New York" is the trip itself, and its places are the trip's. A way back from the trip's own
    destination is the round trip the lead already says: its date is still the return's, its place no note and
    never the trip's origin.

    `route`: the (origin, destination) the same message gives the trip ("flying out of Louisville on June 2nd to
    Paris ... and return from Nice"): they stand where the lead has none, so a whole itinerary said in one message
    keeps its way back as a note (29 Nov 2026: two such itineraries, one told to an agent, kept no line of it)."""
    text = (text or "").replace("’", "'")
    ship = _ship(text)
    fields: dict = {"_text": text}
    if ship:
        fields.update(
            sails=ship["sails"], ends=ship["ends"], land_by=ship["land_by"], port=ship["port"],
            ship_dates=frozenset(d for d in (ship["sails"], ship["ends"], ship["land_by"]) if d),
            flight_dates=_flight_dates(ship["rest"]),
        )
    lead = lead if isinstance(lead, dict) else {}
    said_from, said_to = route if isinstance(route, tuple) and len(route) == 2 else (None, None)
    if not lead.get("origin_code") and said_from:
        lead = {**lead, "origin_code": said_from}
    if not lead.get("destination_code") and said_to:
        lead = {**lead, "destination_code": said_to}
    start = str(lead.get("origin_code") or "").upper()
    m = _WAY_BACK_RE.search(text) if start else None
    if m:
        frm, frm_code = _place(m.group("frm"))
        if frm and frm_code != start:
            to, to_code = _place(m.group("to")) if m.group("to") else (None, None)
            sentence = _SENTENCE_RE.match(text, m.start())
            after = sentence.group(0)[m.end() - m.start():] if sentence else ""
            dep, ret = _extract_dates(after)
            fields["way_back_date"] = ret or dep
            going = _going_to(lead)
            if frm_code and frm_code == going and to_code in (None, start):
                # The round trip the lead already says: no note, but its place is never the trip's origin ("the
                # return is from BCN" on IND→BCN read as BCN→BCN, CodeRabbit #298).
                fields["not_origin"] = frozenset({frm_code})
            else:
                fields.update(
                    way_back_from=frm, way_back_code=frm_code, way_back_to=to,
                    not_origin=frozenset(c for c in (frm_code,) if c),
                    not_destination=frozenset(
                        c for c in (frm_code if going else None, to_code) if c and c != going),
                )
    return TripSaid(**fields)


def _going_to(lead: dict) -> str:
    """Where the trip goes: the lead's destination, else the place of the page the chat opened on (kept on the
    lead's trip_notes.page_trip until the client says it, page_place)."""
    held = str(lead.get("destination_code") or "").upper()
    if held:
        return held
    notes = lead.get("trip_notes")
    page = notes.get("page_trip") if isinstance(notes, dict) else None
    return str((page or {}).get("destination_code") or "").upper() if isinstance(page, dict) else ""
