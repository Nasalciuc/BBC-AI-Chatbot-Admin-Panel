"""How far the client's dates move, in their words (30 Nov 2026): "a day either side", "+/- 1 day", "a day before or
two days after", "+ 2 days or -1 day", for the whole trip or for one leg.

#3969 wrote one range for the outbound and another for the return, and the airlines preferred, in the first message
of the chat: the lead kept none of it, and the agent would have had to ask for the dates again. The dates question's
answer was read one range at a time, the second one put on the whole trip. read() finds every range said and the leg
each belongs to: the leg named in its clause ("Outbound … +/- 1 day", "return …"), or a clause that names only the leg,
just before or after it ("On the way back, a day before or two after"). Ranges whose legs cannot be told apart are
not guessed: the client's own words go to the agent (Reading.said), and no range is put on a leg it was not said of.
A range turned down ("not a day or two either side", "a day won't do") is no range (Reading.refused).

Said with no question asked, a range counts only when it says the dates move in so many words (either side, plus or
minus, before or after, a sign each way): "3 days" is a stay, "two days later" a plan. As the answer to the dates
question (`bare`), an amount alone is the limit ("3 days")."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

DEPARTURE, RETURN = "departure", "return"
# How the agent's card names each leg.
_LEG_WORDS = {DEPARTURE: "outbound", RETURN: "return"}

_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}
_N = r"(?:(?<![\d.,])\d{1,2}|one|two|three|four|five|six|seven)"
# An amount of days, as said. "a day" counts only beside a way (either side, before, after): alone it is no range.
_AMOUNT = (rf"(?:an?\s+day\s+or\s+two|a\s+couple\s+(?:of\s+)?days|a\s+few\s+days|an?\s+week|an?\s+day"
           rf"|{_N}(?:\s*(?:-|–|to|or)\s*{_N})?\s+(?:days?|weeks?))")
_BARE_AMOUNT = (rf"(?:an?\s+day\s+or\s+two|a\s+couple\s+(?:of\s+)?days|a\s+few\s+days|an?\s+week"
                rf"|{_N}(?:\s*(?:-|–|to|or)\s*{_N})?\s+(?:days?|weeks?))")
_BEFORE = r"(?:earlier|before|prior)"
_AFTER = r"(?:later|after)"
_EITHER = (r"(?:(?:on\s+)?(?:either|each|both)\s+(?:side|way)s?|before\s+or\s+after|earlier\s+or\s+later"
           r"|before\s+and\s+after|earlier\s+and\s+later|give\s+or\s+take|plus\s+or\s+minus)")
_JOIN = r"(?:,|/|&|\bor\b|\band\b)"
_DAYS = r"(?:\s*days?\b)?"
_MINUS = r"[-−–]"
# A count of days beside a sign, whole: "+1-555-0100" is a number, "+/- 500" a budget, "±2%" a share.
_SIGNED = r"\d{1,2}(?![\d%]|[.:/,]\d)"

# Each form of a range, from the most to the least said: (pattern, kind).
_FORMS: tuple[tuple[re.Pattern, str], ...] = (
    # "+/- 1 day", "±2 days", "plus or minus a day".
    (re.compile(rf"(?:±|\+\s*/?\s*-|plus\s*(?:/|or)\s*minus)\s*(?P<a>{_AMOUNT}|{_SIGNED}{_DAYS})", re.I), "either"),
    # "+ 2 days or -1 day", "-1/+2 days": a sign each way.
    (re.compile(rf"\+\s*(?P<after>{_SIGNED}){_DAYS}(?:\s*{_JOIN})?\s*{_MINUS}\s*(?P<before>{_SIGNED}){_DAYS}", re.I),
     "signs"),
    (re.compile(rf"(?<![\w/-]){_MINUS}\s*(?P<before>{_SIGNED}){_DAYS}(?:\s*{_JOIN})?\s*\+\s*(?P<after>{_SIGNED})"
                rf"{_DAYS}", re.I), "signs"),
    # "a day before or two days after", "one day earlier or up to two days later".
    (re.compile(rf"\b(?P<a>{_AMOUNT})\s+(?P<d1>{_BEFORE}|{_AFTER})(?:\s*(?P<join>{_JOIN})(?:\s+or\b)?)?\s*"
                rf"(?:up\s+to\s+|maybe\s+|even\s+)?(?P<b>{_AMOUNT}|{_N})\s+(?P<d2>{_BEFORE}|{_AFTER})\b", re.I), "pair"),
    # "a day either side", "2 days before or after".
    (re.compile(rf"\b(?P<a>{_AMOUNT})\s+{_EITHER}\b", re.I), "either"),
    # "+2 days", "-1 day": one sign, one way.
    (re.compile(rf"\+\s*(?P<after>{_SIGNED})\s*days?\b", re.I), "sign"),
    (re.compile(rf"(?<![\w/-]){_MINUS}\s*(?P<before>{_SIGNED})\s*days?\b", re.I), "sign"),
    # "a week later", "up to 2 days earlier".
    (re.compile(rf"\b(?:up\s+to\s+)?(?P<a>{_AMOUNT})\s+(?P<d>{_BEFORE}|{_AFTER})\b", re.I), "side"),
)
# An amount alone ("3 days", "a week"): a range only as the answer to the dates question.
_BARE_RE = re.compile(rf"\b(?P<a>{_BARE_AMOUNT})\b", re.I)

# A range turned down: "not a day or two either side", "No, not a week", "a day or two won't do", "isn't enough". Not
# one said to be no trouble: "a day either side isn't a problem", "won't be an issue", "wouldn't hurt", "isn't too
# much" accept it (CodeRabbit #301: "isn't" alone turned it down).
_REFUSED_BEFORE_RE = re.compile(r"(?:\bnot|n't|\bno|\bnever)\s+(?:(?:even|quite|really|just)\s+)?$", re.I)
_REFUSED_AFTER_RE = re.compile(
    r"\s*(?:(?:won'?t|wouldn'?t|doesn'?t|does\s+not|will\s+not|would\s+not|isn'?t|is\s+not|aren'?t|are\s+not)\b"
    r"(?!\s+(?:be\s+)?(?:(?:a|an|any|really\s+an?|such\s+an?|much\s+of\s+an?|that\s+(?:much\s+)?of\s+an?"
    r"|too\s+much\s+of\s+an?)\s+)?(?:problem|issue|concern|trouble|hassle|big\s+deal)s?\b"
    r"|\s+(?:hurt|bother\s+(?:me|us))\b"
    r"|\s+(?:be\s+)?too\s+(?:much|far|long|bad|big)\b)"
    r"|is\s+too|are\s+too|not\s+enough)\b",
    re.I,
)

# The legs, as clients name them.
_LEG_RES: tuple[tuple[str, re.Pattern], ...] = (
    (DEPARTURE, re.compile(
        r"\b(?:on\s+the\s+way\s+(?:out|there)|(?:the\s+)?way\s+(?:out|there)|out\s*bound|outward|departure|departing"
        r"|depart|leaving|going\s+out|(?:fly|flying|flight)\s+out|first\s+(?:flight|leg)|ida|salida|aller|d[ée]part)\b",
        re.I)),
    (RETURN, re.compile(
        r"\b(?:on\s+the\s+way\s+(?:back|home)|(?:the\s+)?way\s+(?:back|home)|return(?:ing)?|in\s*bound|homeward"
        r"|coming\s+(?:back|home)|come\s+back|(?:fly|flying|flight)\s+(?:back|home)|back|second\s+(?:flight|leg)"
        r"|vuelta|regreso|retour)\b",
        re.I)),
)
# Both legs named together: "outbound and return", "the outbound & the return", "outbound/return", "departure and
# return dates". A range said of them is the whole trip's (CodeRabbit #301: "Outbound and return, a day either side"
# went to the return alone).
_LINK = r"\s*(?:and|&|/|\+|plus|as\s+well\s+as)\s*(?:the\s+)?"
_BOTH_LEGS_RE = re.compile(
    rf"(?:{_LEG_RES[0][1].pattern}){_LINK}(?:{_LEG_RES[1][1].pattern})"
    rf"|(?:{_LEG_RES[1][1].pattern}){_LINK}(?:{_LEG_RES[0][1].pattern})",
    re.I,
)
# Where one clause ends and the next begins: punctuation, and the words that join two of them.
_CLAUSE_BREAK_RE = re.compile(r"[,;.!?\n]+|\b(?:and|but|while|whereas|then)\b", re.I)
_CLAUSE_END_RE = re.compile(r"[,;.!?\n]")
# A clause that names a leg and little else ("On the way back", "for the outbound"): the range beside it is that leg's.
_HEADER_WORDS = 6
# An email or a number in the words kept for the agent (Reading.said).
_CONTACT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|\+?\d[\d\-.\s()]{7,}\d")
_SAID_MAX = 160

# What the client says is flexible or fixed about something other than the dates: "I'm not flexible on budget", "the
# price is fixed", "flexible with airlines", "a fixed price", "flexible on the destination" (CodeRabbit #301: the
# dates were read flexible, or fixed, from each). The subjects are the ones the extractor already held apart from the
# dates (entity_extractor.DATE_NOT_FLEXIBLE_RE). Said with the dates it stays: "not flexible on price or dates", "the
# dates and the price are fixed".
_OTHER = r"(?:prices?|budget|cost|fares?|destination|airlines?|cabin|class|seats?)"
_HOW = r"(?:flexib\w*|fixed|firm|set|strict|rigid)"
_OTHER_SUBJECT_RE = re.compile(
    rf"(?:\b(?:not|never|no|little|some|any|much)\s+|n't\s+)?(?:(?:very|that|really|too|so|quite|pretty|totally"
    rf"|completely|fully|a\s+bit|somewhat)\s+)?\b{_HOW}\s+(?:on|about|with|regarding|as\s+(?:to|for|regards)"
    rf"|when\s+it\s+comes\s+to|in\s+terms\s+of)\s+(?:the\s+|my\s+|our\s+|a\s+|which\s+)?(?:{_OTHER}|where)\b"
    rf"(?!\s*,?\s*(?:or|and|nor|&|/)\s+(?:the\s+|my\s+|our\s+)?(?:dates?|days?|timing|schedule)\b)"
    rf"|\b(?:the\s+|my\s+|our\s+)?{_OTHER}\s+(?:is|are|'s|isn't|aren't|is\s+not|are\s+not|was|were|stays?|remains?)"
    rf"\s+(?:(?:also|quite|very|pretty|really|not|a\s+bit|somewhat|totally|completely|fully|too)\s+)*"
    rf"(?:{_HOW}|exact|open|negotiable|(?:set|etched|carved|written)\s+in\s+stone)\b"
    rf"|\b(?:{_HOW}|exact|open)\s+{_OTHER}\b",
    re.I,
)
# ... and the dates said with it: "the dates and the price are fixed".
_WITH_THE_DATES_RE = re.compile(
    r"\b(?:dates?|days?|timing|schedule)\s*,?\s*(?:and|&|or|/|as\s+well\s+as|plus)\s+(?:(?:the|my|our)\s+)?$", re.I)


@dataclass(frozen=True)
class Move:
    """One range of the dates: its words for the agent, the most days earlier and later (None when vague: "a few
    days"), whether it says in so many words that the dates move (`explicit`), its place, and its leg (None: the
    whole trip)."""

    words: str
    before: Optional[int]
    after: Optional[int]
    explicit: bool
    start: int
    end: int
    leg: Optional[str] = None


@dataclass(frozen=True)
class Reading:
    """What a message says of how far the dates move: its ranges (`moves`), the places of the ones turned down
    (`refused`), and the client's own words when two ranges' legs could not be told apart (`said`)."""

    moves: tuple[Move, ...] = ()
    refused: tuple[tuple[int, int], ...] = ()
    said: Optional[str] = None

    def __bool__(self) -> bool:
        return bool(self.moves or self.said)

    def legs(self) -> dict[str, Move]:
        """Each leg's range, when the message gives both legs one of their own; {} otherwise."""
        by_leg = {m.leg: m for m in self.moves}
        if self.said or len(self.moves) != 2 or set(by_leg) != {DEPARTURE, RETURN}:
            return {}
        return by_leg

    def note(self) -> Optional[str]:
        """The note on the lead (intent_signals.dates_flex): "a day either side", "outbound 1 day either side; return 1
        day before or 2 days after", the client's words when their legs could not be told apart; None without a
        range."""
        if self.said:
            return f'as said: "{self.said}"'
        legs = self.legs()
        if legs:
            return "; ".join(f"{_LEG_WORDS[leg]} {legs[leg].words}" for leg in (DEPARTURE, RETURN))
        if len(self.moves) == 1:
            move = self.moves[0]
            return f"{_LEG_WORDS[move.leg]} {move.words}" if move.leg else move.words
        return None

    def leg_parts(self) -> list[dict]:
        """The ranges of both legs, for the lead's notes (lead_service: one line each, with the dates to check)."""
        legs = self.legs()
        return [{"leg": leg, "words": legs[leg].words, "before": legs[leg].before, "after": legs[leg].after}
                for leg in (DEPARTURE, RETURN) if leg in legs]


def _amount_words(amount: str) -> str:
    return " ".join(amount.lower().split())


def _days(amount: Optional[str]) -> Optional[int]:
    """The most days an amount says: "a day or two" 2, "2-3 days" 3, "a week" 7, "4" 4; None for "a few days"."""
    a = _amount_words(amount or "")
    if not a or a.startswith("a few"):
        return None
    if "couple" in a:
        return 2
    if re.match(r"an?\s+day\s+or\s+two", a):
        return 2
    counts = [int(x) if x.isdigit() else _NUMBERS[x]
              for x in re.findall(r"\d{1,2}|\b(?:an?|one|two|three|four|five|six|seven)\b", a)]
    if not counts:
        return None
    return max(counts) * (7 if "week" in a else 1)


def _with_unit(amount: str, like: str = "") -> str:
    """ "2" said after "a day before or": "2 days"; an amount with its unit stays as said."""
    a = _amount_words(amount)
    if re.search(r"\b(?:days?|weeks?)\b", a):
        return a
    # "A WEEK BEFORE OR TWO AFTER" reads as "a week before or two after" (CodeRabbit #301: two days after).
    unit = "week" if "week" in _amount_words(like) else "day"
    n = _days(f"{a} {unit}s") or 0
    return f"{a} {unit}" if n in (1, 7) else f"{a} {unit}s"


def _count_said(n: str) -> str:
    return f"{n} day" if int(n) == 1 else f"{n} days"


def _found(text: str, bare: bool) -> list[Move]:
    """Every range in `text`, none inside another: the one said first, and of two said at the same place the longer."""
    candidates: list[Move] = []
    for pattern, kind in _FORMS:
        for m in pattern.finditer(text):
            move = _move(m, kind)
            if move is not None:
                candidates.append(move)
    if bare:
        for m in _BARE_RE.finditer(text):
            amount = _amount_words(m.group("a"))
            n = _days(amount)
            candidates.append(Move(f"{amount} either side", n, n, False, m.start(), m.end()))
    candidates.sort(key=lambda mv: (mv.start, -(mv.end - mv.start)))
    taken: list[Move] = []
    for move in candidates:
        if not taken or move.start >= taken[-1].end:
            taken.append(move)
    return taken


def _move(m: re.Match, kind: str) -> Optional[Move]:
    if kind == "either":
        said = m.group("a")
        amount = _with_unit(re.sub(r"(\d)\s*(days?)\b", r"\1 \2", said, flags=re.I))
        n = _days(amount)
        # "+/- 2" names no days: a range only as the answer to the dates question.
        return Move(f"{amount} either side", n, n, not said.strip().isdigit(), m.start(), m.end())
    if kind == "signs":
        before, after = m.group("before"), m.group("after")
        return Move(f"{_count_said(before)} before or {_count_said(after)} after", int(before), int(after),
                    bool(re.search(r"days?\b", m.group(0), re.I)), m.start(), m.end())
    if kind == "pair":
        first_before = re.match(_BEFORE, m.group("d1"), re.I) is not None
        second_before = re.match(_BEFORE, m.group("d2"), re.I) is not None
        if first_before == second_before:
            return None
        a, b = _amount_words(m.group("a")), _with_unit(m.group("b"), like=m.group("a"))
        before, after = (a, b) if first_before else (b, a)
        # "a day before or two after" says the dates may move; "a day before and two days after" is a plan, a
        # range only as the answer to the dates question.
        explicit = (m.group("join") or "").lower() != "and"
        return Move(f"{before} before or {after} after", _days(before), _days(after), explicit, m.start(), m.end())
    if kind == "sign":
        if m.groupdict().get("after"):
            n = m.group("after")
            return Move(f"{_count_said(n)} later", 0, int(n), False, m.start(), m.end())
        n = m.group("before")
        return Move(f"{_count_said(n)} earlier", int(n), 0, False, m.start(), m.end())
    # "side": one way, in words.
    amount = _amount_words(m.group("a"))
    n = _days(amount)
    if re.match(_BEFORE, m.group("d"), re.I):
        return Move(f"{amount} earlier", n, 0, False, m.start(), m.end())
    return Move(f"{amount} later", 0, n, False, m.start(), m.end())


def _clause_before(text: str, at: int) -> str:
    head = text[:at]
    ends = [m.end() for m in _CLAUSE_END_RE.finditer(head)]
    return head[ends[-1]:] if ends else head


def _refused(text: str, move: Move) -> bool:
    return bool(_REFUSED_BEFORE_RE.search(_clause_before(text, move.start))
                or _REFUSED_AFTER_RE.match(text, move.end))


@dataclass
class _Clause:
    start: int
    end: int
    legs: dict[str, int] = field(default_factory=dict)   # the leg named here, and where
    moves: list[int] = field(default_factory=list)       # the ranges said here, by index
    words: int = 0
    both: bool = False                                   # both legs named together here ("outbound and return")


def _clauses(text: str, moves: list[Move]) -> list[_Clause]:
    """`text` cut at its clauses' ends, never inside a range ("+ 2 days or -1 day" is one) nor inside both legs
    named together ("outbound and return"), clauses with no word left out."""
    both = [(b.start(), b.end()) for b in _BOTH_LEGS_RE.finditer(text)]
    whole = [(mv.start, mv.end) for mv in moves] + both
    cuts = [0]
    for m in _CLAUSE_BREAK_RE.finditer(text):
        if not any(start < m.start() < end for start, end in whole):
            cuts.append(m.start())
            cuts.append(m.end())
    cuts.append(len(text))
    clauses: list[_Clause] = []
    for start, end in zip(cuts[::2], cuts[1::2]):
        words = len(re.findall(r"\w+", text[start:end]))
        if words:
            clauses.append(_Clause(start, end, words=words))
    for start, _end in both:
        for clause in clauses:
            if clause.start <= start < clause.end:
                clause.both = True
    for leg, pattern in _LEG_RES:
        for m in pattern.finditer(text):
            if any(mv.start <= m.start() < mv.end for mv in moves):
                continue
            for clause in clauses:
                if clause.start <= m.start() < clause.end:
                    clause.legs.setdefault(leg, m.start())
    for i, move in enumerate(moves):
        for clause in clauses:
            if clause.start <= move.start < clause.end:
                clause.moves.append(i)
    return clauses


def _leg_of(i: int, move: Move, clauses: list[_Clause]) -> Optional[str]:
    """The leg a range is said of: the one its clause names; of two named, the nearer; with none, the leg of a
    clause next to it that names only that leg and holds no range of its own. Said of both legs together ("Outbound
    and return, a day either side"), it is the whole trip's: None."""
    at = next(k for k, c in enumerate(clauses) if i in c.moves)
    here = clauses[at]
    if here.both:
        return None
    if len(here.legs) == 1:
        return next(iter(here.legs))
    if len(here.legs) == 2:
        return min(here.legs, key=lambda leg: abs(here.legs[leg] - move.start))
    for k in (at - 1, at + 1):
        if 0 <= k < len(clauses):
            near = clauses[k]
            if near.moves or near.words > _HEADER_WORDS:
                continue
            if near.both:
                return None
            if len(near.legs) == 1:
                return next(iter(near.legs))
    return None


def _said(text: str, moves: list[Move], clauses: list[_Clause]) -> str:
    """The client's words for the ranges, from the first one's clause to the last one's: no contact, no more than
    _SAID_MAX characters."""
    start = min(c.start for c in clauses if any(mv.start >= c.start and mv.start < c.end for mv in moves))
    end = max(c.end for c in clauses if any(mv.start >= c.start and mv.start < c.end for mv in moves))
    words = " ".join(_CONTACT_RE.sub("[contact]", text[start:end]).split()).strip(" ,;.")
    return words if len(words) <= _SAID_MAX else words[:_SAID_MAX - 1].rstrip() + "…"


def read(text: Optional[str], *, bare: bool = False) -> Reading:
    """The ranges `text` says the dates move by, each with its leg. `bare`: the answer to the dates question, where
    an amount alone is a range and one way said is enough; otherwise one range at least must say in so many words
    that the dates move."""
    t = (text or "").replace("’", "'")
    if not t.strip():
        return Reading()
    found = _found(t, bare)
    refused = [mv for mv in found if _refused(t, mv)]
    moves = [mv for mv in found if mv not in refused]
    refused_places = tuple((mv.start, mv.end) for mv in refused)
    if not moves or (not bare and not any(mv.explicit for mv in moves)):
        return Reading(refused=refused_places)
    clauses = _clauses(t, moves)
    with_legs = [Move(mv.words, mv.before, mv.after, mv.explicit, mv.start, mv.end, _leg_of(i, mv, clauses))
                 for i, mv in enumerate(moves)]
    if len(with_legs) == 1:
        return Reading(moves=tuple(with_legs), refused=refused_places)
    legs = [mv.leg for mv in with_legs]
    if len(with_legs) == 2 and set(legs) == {DEPARTURE, RETURN}:
        return Reading(moves=tuple(with_legs), refused=refused_places)
    # Two ranges or more whose legs cannot be told apart, or two for one leg: the client's words, no leg guessed.
    return Reading(moves=tuple(moves), refused=refused_places, said=_said(t, moves, clauses))


def dates_words(text: Optional[str]) -> str:
    """`text` as what it says of the dates is read in it, the same length: a phone's apostrophe as a keyboard's ("We
    aren’t flexible" was read as flexible, CodeRabbit #301), and what it says is flexible or fixed about something
    else blanked ("I'm not flexible on budget" says nothing of the dates)."""
    t = (text or "").replace("’", "'").replace("‘", "'")
    out = t
    for m in _OTHER_SUBJECT_RE.finditer(t):
        if _WITH_THE_DATES_RE.search(t, max(0, m.start() - 40), m.start()):
            continue
        out = out[:m.start()] + " " * (m.end() - m.start()) + out[m.end():]
    return out


def window(move_before: Optional[int], move_after: Optional[int], day: Optional[date]) -> Optional[tuple[date, date]]:
    """The days to check around `day`: 17 Feb with a day either side, 16 to 18 Feb. None when a side is vague."""
    if day is None or move_before is None or move_after is None:
        return None
    return day - timedelta(days=move_before), day + timedelta(days=move_after)


def days_said(first: date, last: date) -> str:
    """ "16–18 Feb", "31 Mar–3 Apr", "30 Dec 2026–2 Jan 2027": as the agent's card says a date."""
    if first.year != last.year:
        return f"{first.day} {first:%b} {first.year}–{last.day} {last:%b} {last.year}"
    if first.month != last.month:
        return f"{first.day} {first:%b}–{last.day} {last:%b}"
    return f"{first.day}–{last.day} {last:%b}"


def days_said_to_client(first: date, last: date) -> str:
    """ "February 16–18", "March 31–April 3": as Skye says it."""
    if first.month != last.month or first.year != last.year:
        return f"{first:%B} {first.day}–{last:%B} {last.day}"
    return f"{first:%B} {first.day}–{last.day}"


# The lines the agent reads for each leg (lead.notes): "Outbound: 17 Feb, 1 day either side; check 16–18 Feb
# (client-stated)". lead_service writes them from intent_signals.dates_legs and the lead's dates as they are now, and
# takes them away with the ranges.
LEG_LINE_HEADS = {DEPARTURE: "Outbound: ", RETURN: "Return: "}
LEG_LINE_TAIL = " (client-stated)"


def _parts(parts) -> list[dict]:
    return [p for p in (parts if isinstance(parts, list) else [])
            if isinstance(p, dict) and p.get("leg") in LEG_LINE_HEADS and p.get("words")]


def _day(part: dict, depart: Optional[date], back: Optional[date]) -> Optional[date]:
    return depart if part["leg"] == DEPARTURE else back


def leg_lines(parts, depart: Optional[date], back: Optional[date]) -> list[str]:
    """One line per leg for the lead's notes, with the days to check when the leg's date is known."""
    lines = []
    for part in _parts(parts):
        day = _day(part, depart, back)
        span = window(part.get("before"), part.get("after"), day)
        if day and span:
            body = f"{day.day} {day:%b}, {part['words']}; check {days_said(*span)}"
        elif day:
            body = f"{day.day} {day:%b}, {part['words']}"
        else:
            body = str(part["words"])
        lines.append(f"{LEG_LINE_HEADS[part['leg']]}{body}{LEG_LINE_TAIL}")
    return lines


def said_to_client(parts, depart: Optional[date], back: Optional[date]) -> list[str]:
    """What Skye says back of each leg's range: "February 16–18 for the outbound", else the range's words."""
    out = []
    for part in _parts(parts):
        span = window(part.get("before"), part.get("after"), _day(part, depart, back))
        what = days_said_to_client(*span) if span else str(part["words"])
        out.append(f"{what} for the {_LEG_WORDS[part['leg']]}")
    return out


def is_leg_line(line: str) -> bool:
    """A line leg_lines wrote (never a line a person wrote: both its head and its tail are ours)."""
    s = line.strip()
    return s.startswith(tuple(LEG_LINE_HEADS.values())) and s.endswith(LEG_LINE_TAIL)
