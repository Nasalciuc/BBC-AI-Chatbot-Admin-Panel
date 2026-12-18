"""The place a page is about is not the client's trip until the client says it.

#3823 (27 Nov 2026): the quote card opened on a destination page. The page's city went onto the lead as the
destination, the prompt called it the client's own search ("treat it as known"), and the bot told the client
their trip was to that city; they wanted another one.

A page names a place two ways: the trip the proactive card read from it when it is the page's own (a route
page, its title: TripContext.from_the_page; a search the visitor ran, on Kayak or the site, is theirs), and the
city its address is about (the landing hint the prompt reads, entity_extractor.destination_from_path). The seed
no longer writes the first (proactive._entities_from_trip). The AI's tool reads the whole conversation, the
prompt's page lines with it, and fills either as the client's: its origin or destination is merged only once
the client has written that place (its name or its code) or said yes to a question that named it.
"""

from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# The start of a client's yes. Not "ok": it acknowledges more often than it agrees ("ok, from Chicago"). "Right"
# only alone ("Right.", "right, from Chicago"), never "right now…".
_YES_RE = re.compile(
    r"^\W*(?:yes|yeah|yea|yep|yup|ya|sure|correct|right(?=\s*(?:[.!,]|$))|exactly|indeed|absolutely|definitely"
    r"|of\s+course|that'?s\s+(?:right|correct|it)|sounds\s+(?:right|good)|da|s[ií]|sim|oui)\b",
    re.I,
)


def _path(url) -> Optional[str]:
    """The address's path: a query string's words (an ad's search, a click id) name no page."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        return urlsplit(url.strip()).path or None
    except ValueError:  # noqa: silent — an address urlsplit cannot read names no place; nothing is held back
        return None


def page_places(meta: Optional[dict]) -> dict[str, set[str]]:
    """The places the page names, as {IATA code: the words that name it, lower case}: the route page's trip
    (TripContext.from_the_page) and the city of the page's address, without the codes of a search the
    visitor ran. {} when the page names none."""
    from app.models.trip_context import TripContext
    from app.pipeline.entity_extractor import AIRPORTS, CITY_TO_CODE, destination_from_path

    meta = meta if isinstance(meta, dict) else {}
    places: dict[str, set[str]] = {}
    searched: set[str] = set()

    def _add(code: Optional[str], name: Optional[str]) -> None:
        name = (name or "").strip().lower()
        for c in {code, CITY_TO_CODE.get(name)} - {None}:
            places.setdefault(c, set()).update(
                {n for n, mapped in CITY_TO_CODE.items() if mapped == c and len(n) >= 4})
            if name:
                places[c].add(name)

    raw = meta.get("proactive_trip")
    if isinstance(raw, dict):
        try:
            trip = TripContext(**raw)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"page_place: stored trip unreadable ({type(e).__name__}) — its places not held back")
            trip = None
        if trip is not None and trip.from_the_page:
            _add(trip.origin_code, trip.origin_name)
            _add(trip.destination_code, trip.destination_name)
        elif trip is not None:
            searched = {c for c in (trip.origin_code, trip.destination_code) if c}

    city = destination_from_path(_path(meta.get("page_url") or meta.get("landing_page")))
    if city:
        _add(city if city in AIRPORTS else None, None if city in AIRPORTS else city)
    for code in searched:
        places.pop(code, None)
    return places


# A word that puts a place after it: "from lax", "de lax", "din lax", "to nce". A code in small letters names
# the place only so, or alone; in a sentence it is a word ("I'm lax about dates").
_PLACE_WORD = r"(?:from|to|via|de|du|des|depuis|pour|vers|desde|hasta|para|din|spre|la|da|a|nach|von|ab)"


def _names(text: Optional[str], code: str, words: set[str]) -> bool:
    """`text` names the place: its code in capitals anywhere, its code in any case alone or after a place
    word ("Lax", "from lax": #4716, 16 Dec 2026), or one of its words."""
    if not text:
        return False
    if re.search(r"(?<![A-Za-z])" + re.escape(code) + r"(?![A-Za-z])", text):
        return True
    c = re.escape(code)
    if re.match(r"^\W*" + c + r"\W*$", text, re.I) or re.search(r"\b" + _PLACE_WORD + r"\s+" + c + r"\b", text, re.I):
        return True
    return any(re.search(r"\b" + re.escape(w) + r"\b", text, re.I) for w in words)


# A dash between words: an em or en dash, or a hyphen with a space on each side.
_DASH_RE = re.compile(r"[—–]|\s-\s")


def _questions(text: Optional[str]) -> list[str]:
    """The questions of one of our messages: a yes answers a question, never a statement beside it
    ("Barcelona fares are available. Shall I send you a quote?", or with a semicolon, a colon or a dash, asks
    nothing about Barcelona: CodeRabbit #291). A pair of dashes sets words apart inside the question and stays
    in it ("Is Barcelona — the city in Spain — where you'd like to go?"); the dash left without its pair is the
    first one, and ends the statement before the question ("Quick check — is Barcelona — the city in Spain —
    where you'd like to go?")."""
    out: list[str] = []
    for q in re.findall(r"[^.!?;:\n]*\?", text or ""):
        if len(_DASH_RE.findall(q)) % 2:
            q = _DASH_RE.split(q, maxsplit=1)[1]
        out.append(q)
    return out


def _client_words(history: Optional[list], message: str, answers=None) -> tuple[list[str], list[str]]:
    """(the client's messages, the questions of ours the client answered yes to), over the history and this
    message. A yes answers our message just before it: "yes" to "Is Barcelona where you'd like to go?" still
    counts on the turn after, when the client answers where they fly from (CodeRabbit #291)."""
    from app.pipeline.contact_capture import last_question

    said: list[str] = []
    agreed: list[str] = []
    ours = ""
    for m in history or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content") or ""
        if m.get("role") in ("ai", "agent"):
            ours = content
        elif m.get("role") == "user":
            said.append(content)
            if ours:
                agreed.extend(_agreed_to(ours, content, answers))
    # This message: the history holds it when it was saved first; read again either way.
    said.append(message or "")
    agreed.extend(_agreed_to(last_question(history), message or "", answers))
    return said, agreed


# A question that goes on from a yes to the one before it: "Si oui, de quelle ville partez-vous ?", "If so,
# where from?". The client who answers it without a no has said yes to the one before (#4716, 16 Dec 2026:
# "Souhaitez-vous partir pour Nice ? Si oui, de quelle ville partez-vous ?" — "Lax").
_IF_SO_RE = re.compile(
    r"^\W*(?:if\s+(?:so|yes)|si\s+(?:oui|c'est\s+le\s+cas|es\s+as[ií]|s[ií])|dac[aă]\s+da|se\s+s[ií]|wenn\s+ja)\b",
    re.I,
)
# The start of a client's no, or of another place in its stead: then the question before is not agreed to.
_NO_RE = re.compile(
    r"^\W*(?:no|nope|nah|not|non|nu|nein|never|neither|actually|rather|instead|other|another|elsewhere|autre"
    r"|ailleurs|pas|plut[oô]t|otro|otra|alt[aă]|altul)\b",
    re.I,
)


# "This trip", "these dates", "ce voyage", "este viaje": a question about the trip named before it.
_THIS_TRIP_RE = re.compile(
    r"\b(?:th(?:is|at|ese|ose)\s+(?:trip|route|flights?|dates|search|itinerary)|ce\s+(?:voyage|vol|trajet)"
    r"|ces\s+dates|cet\s+itin[ée]raire|est[ea]s?\s+(?:viajes?|vuelos?|ruta|fechas)"
    r"|aceast[aă]\s+(?:c[aă]l[aă]torie|rut[aă])|aceste\s+date)\b",
    re.I,
)


def _agreed_to(ours: Optional[str], reply: str, answers=None) -> list[str]:
    """The questions of `ours` the client's `reply` says yes to: all of them for a yes; for an answer to a
    question that goes on from a yes ("If so, where from?"), the ones before it, when the answer names a place
    the tool read from it (`answers`) and does not start with a no ("I'm lax about dates" answers nothing).
    [] otherwise."""
    if not ours:
        return []
    questions = _questions(ours)
    if _YES_RE.match(reply or ""):
        # A question that points back at the trip just stated ("I see you're looking at Toronto → Glasgow, Jul 11 –
        # Jul 28. Want an agent to check private fares for exactly this trip?"): the yes is to that trip too. The
        # card's "Yes, email me the fares" kept the page's places off the lead (#327, 16 Dec 2026).
        if any(_THIS_TRIP_RE.search(q) for q in questions):
            return [ours]
        return questions
    if not (reply or "").strip() or _NO_RE.match(reply) or answers is None or not answers(reply):
        return []
    for i, q in enumerate(questions):
        if i and _IF_SO_RE.match(q):
            return questions[:i]
    return []


def held_back(tool_entities: Optional[dict], meta: Optional[dict], history: Optional[list], message: str,
              lead: Optional[dict]) -> set[str]:
    """The keys of the tool's reading ("origin", "destination") that are a place the page names and the
    client has not said: not in their messages (history and this one), and no yes to a question of ours that
    named it. A place the lead already holds is not held back: nothing changes."""
    places = page_places(meta)
    if not places or not isinstance(tool_entities, dict):
        return set()
    from app.pipeline.entity_extractor import CITY_TO_CODE

    read = {c.strip().upper() for c in (tool_entities.get("origin"), tool_entities.get("destination"))
            if isinstance(c, str) and c.strip()}

    def _answers(reply: str) -> bool:
        """The reply names a place the tool read: its code, or a name of it (CITY_TO_CODE, four letters up)."""
        return any(_names(reply, c, places.get(c) or {n for n, m in CITY_TO_CODE.items() if m == c and len(n) >= 4})
                   for c in read)

    said, agreed = _client_words(history, message, _answers)
    lead = lead if isinstance(lead, dict) else {}
    held: set[str] = set()
    for key, column in (("origin", "origin_code"), ("destination", "destination_code")):
        code = tool_entities.get(key)
        code = code.strip().upper() if isinstance(code, str) else None
        if not code or code not in places or str(lead.get(column) or "").upper() == code:
            continue
        words = places[code]
        if any(_names(text, code, words) for text in said + agreed):
            continue
        held.add(key)
    return held
