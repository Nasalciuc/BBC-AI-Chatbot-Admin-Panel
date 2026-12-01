"""Who flies out and who flies back, when they are not the same people (#4002, 1 Dec 2026).

KJ asked for Sydney → Bengaluru on 18 Dec for two adults and a child, then the return on 15 Jan "for on1 adult and
1 child". The lead held one count for the whole trip, and each message that gave a leg its travellers replaced it:
2, then 3, then 4 (two legs' counts added up). "Return from Bangalore to Sydney, just 1 adult and 1 kid" turned the
route around, "one more ticket for1 more adult for onward" changed nothing, and the summary she was asked to confirm
never showed the split Skye had told her was on the request. The agent got one count.

A count the message ties to a leg is read here, and only that (a count said of the trip stays the extractor's):
- the leg's word just before it ("onward 3 passengers", "retunr 2 passengers", typed as clients type them) or just
  after it ("2 adult and 1 kid for onward", "one more adult on the outbound"), or a leg word with "but", "only" or
  "just" between it and the count in the same sentence ("return ticket for 15th jan but for only 1 adult");
- the way back named by its cities ("BLR - syd - 15-01-2027 - 1 adult 1 kid");
- both legs given their travellers in one message, each after its own date or word ("2026-12-18 - 3 passengers,
  2027-01-15 - 1 adult and 1 kid");
- once the legs differ, a count after anything that names one of them ("SYD -> BLR - 3 adults"), and a count that
  names no leg is the way out's;
- "both ways", "each way": the same travellers on both legs, which ends a split.

What each leg holds is kept in trip_notes.leg_groups with its route and date (lead_service), and the lead's own count
is the larger group. Skye's summary, the agent's card (the lead's notes) and the CRM (the classic chat_context and
the leads API's note) show the same two rows, and the agent reads what to price: a round trip for the travellers who
fly both ways and a separate one-way for the rest.

A count that reads two ways is never guessed: "3 adults" for a leg that held 3 adults and a child, two counts for
one leg in one message that do not fit, "one more adult" with no count to add it to. The group stays as it was and
Skye asks once, before the summary (orchestrator Step 7.5), how many adults and children fly that leg; an answer that
names no leg goes to it.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from app.pipeline.entity_extractor import _MONTH_PAT, _extract_dates, _named_at

OUT, BACK = "out", "back"
_LEGS = (OUT, BACK)
_MAX = 9  # the CRM's limit on a booking's travellers

_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
          "another": 1, "a": 1, "an": 1}
_WORD_NUM = "one|two|three|four|five|six|seven|eight|nine"


# ── the travellers of one leg ──────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Group:
    """A leg's travellers. Those said without an age are adults, as the CRM counts them (crm.build_crm_payload)."""

    adults: int
    children: int = 0
    infants: int = 0

    @property
    def total(self) -> int:
        return self.adults + self.children + self.infants

    @property
    def minors(self) -> int:
        return self.children + self.infants

    def as_dict(self) -> dict:
        return {"adults": self.adults, "children": self.children, "infants": self.infants}

    @classmethod
    def of(cls, raw) -> Optional["Group"]:
        """The group a stored leg holds; None for anything that is not one."""
        if not isinstance(raw, dict):
            return None
        try:
            adults, children, infants = (int(raw.get(k) or 0) for k in ("adults", "children", "infants"))
        except (TypeError, ValueError):  # noqa: silent — a stored leg that does not read is no group; the lead's own count stands
            return None
        if adults < 1 or children < 0 or infants < 0 or adults + children + infants > _MAX:
            return None
        return cls(adults, children, infants)


def own_group(lead: Optional[dict]) -> Optional[Group]:
    """The lead's own count as a group: the travellers who are not children or infants are adults."""
    lead = lead or {}
    try:
        total = int(lead.get("passengers") or 0)
        children = max(0, int(lead.get("children_count") or 0))
        infants = max(0, int(lead.get("infant_count") or 0))
    except (TypeError, ValueError):  # noqa: silent — a count that does not read is no count; the leg reading then does nothing
        return None
    if total < 1:
        return None
    return Group(max(1, total - children - infants), min(children, max(0, total - 1)),
                 min(infants, max(0, total - 1 - children)))


_UNIT_WORDS = {
    "en": (("adult", "adults"), ("child", "children"), ("infant", "infants")),
    "es": (("adulto", "adultos"), ("niño", "niños"), ("bebé", "bebés")),
    "fr": (("adulte", "adultes"), ("enfant", "enfants"), ("bébé", "bébés")),
    "pt": (("adulto", "adultos"), ("criança", "crianças"), ("bebê", "bebês")),
}


def group_words(g: Group, lang: Optional[str] = None) -> str:
    """"2 adults, 1 child" in the client's language (en, es, fr, pt)."""
    words = _UNIT_WORDS.get(lang or "en", _UNIT_WORDS["en"])
    parts = []
    for n, (one, many) in zip((g.adults, g.children, g.infants), words):
        if n:
            parts.append(f"{n} {one if n == 1 else many}")
    return ", ".join(parts)


# ── reading one message ────────────────────────────────────────────────────────────────────────────────────────

_UNITS = (
    ("adults", r"adults?"),
    ("children", r"kids?|child(?:ren)?|childs"),
    ("infants", r"infants?|bab(?:y|ies)"),
    ("total", r"pass[ae]ngers?|people|persons?|travell?ers?|pax|tickets?|seats?"),
)
# A count with its unit. No word boundary before a digit: "on1 adult", "for1 more adult", "1adult" are how KJ typed
# them. "One more", "an extra", "another" add to the leg's group.
_COUNT_RE = re.compile(
    rf"(?:(?<![\d./:])(?P<d>[1-9])(?![\d./:])|\b(?P<w>{_WORD_NUM}|another|an?(?=\s+(?:extra|additional|further)\b)))"
    r"\s*(?:(?P<more>more|extra|additional|further)\s+)?"
    + "(?:" + "|".join(f"(?P<{name}>{rx})" for name, rx in _UNITS) + r")\b",
    re.I,
)
# "1 adult and i kid", "1adult i kid": an "i" between two counts is a 1.
_I_FOR_ONE_RE = re.compile(
    r"(\b(?:\d\s*)?(?:adults?|kids?|child(?:ren)?|infants?|bab(?:y|ies))\b[\s,&+-]*(?:(?:and|with)\s+)?)"
    r"i(\s+(?:kids?|child(?:ren)?|infants?|bab(?:y|ies)|adults?)\b)",
    re.I,
)
# A count right after a leg's word, with no unit: "retun its just two", "onward: 3". Never a day, a time or a length.
_BARE_AFTER_RE = re.compile(
    r"[\s:=,\-–—]*(?:(?:it'?s|its|it\s+is|is|are|will\s+be|would\s+be|just|only|for|with|now|then|be)\s+)*"
    rf"(?P<n>(?<![\d.])[1-9](?![\d.:/])|\b(?:{_WORD_NUM})\b)"
    rf"(?!\s*(?:st|nd|rd|th)\b|\s*[./:-]\s*\d|\s*(?:am|pm|days?|weeks?|nights?|months?|years?|hours?|hrs?|mins?"
    rf"|minutes?|stops?|bags?|{_MONTH_PAT})\b)",
    re.I,
)
# A count right before a leg's word, with no unit: "3 going out and 2 coming back".
_BARE_BEFORE_RE = re.compile(rf"(?:^|[\s,;(])(?P<n>[1-9]|{_WORD_NUM})\s+(?:(?:for|on|in)\s+)?(?:the\s+)?$", re.I)
_NOT_A_COUNT_BEFORE_RE = re.compile(rf"\b(?:{_MONTH_PAT}|the|on|of|at|by|until|till)\s*$", re.I)

# The words of a leg, as phrases (the single words are matched loosely below: _leg_of_word).
_PHRASES = (
    (BACK, r"(?:the\s+)?way\s+(?:back|home)|coming\s+back|come\s+back|going\s+back|go\s+back|fly(?:ing)?\s+back"
           r"|fly(?:ing)?\s+home|flight\s+(?:back|home)|back\s+(?:flight|leg)|second\s+leg|in\s+bound"),
    (OUT, r"(?:the\s+)?way\s+(?:out|there)|going\s+(?:out|there)|fly(?:ing)?\s+out|flight\s+out|out\s+flight"
          r"|first\s+leg|out\s+bound"),
    ("both", r"both\s+ways|each\s+way|both\s+legs|both\s+directions|both\s+flights|there\s+and\s+back"),
)
_PHRASE_RE = re.compile("|".join(f"(?P<{leg}>\\b(?:{rx})\\b)" for leg, rx in _PHRASES), re.I)
_TOKEN_RE = re.compile(r"[A-Za-z]+")
# "return trip", "return tickets": in British English the whole trip, there and back. A leg only when the sentence
# sets the return apart ("but", "only", "just") or the message names the way out too.
_UK_RETURN_RE = re.compile(r"\s+(?:trips?|tickets?|flights?|journeys?|fares?)\b", re.I)
_CONTRAST_RE = re.compile(r"\b(?:but|only|just|less|fewer|except|minus|without)\b", re.I)
_SENTENCE_END_RE = re.compile(r"[.;!?\n]")
_DATE_SPAN_RE = re.compile(
    r"\b20\d\d-\d{1,2}-\d{1,2}\b"
    r"|\b\d{1,2}[./-]\d{1,2}[./-](?:20)?\d\d\b"
    rf"|\b(?:{_MONTH_PAT})\.?\s*\d{{1,2}}(?!\d)(?:st|nd|rd|th)?(?:\s*,?\s*20\d\d)?"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{_MONTH_PAT})\b(?:\s*,?\s*20\d\d)?",
    re.I,
)
# Between two marks of one leg ("return from Bangalore to Sydney", "BLR - syd - 15-01-2027", "return ticked for 15th
# jan"): they name the same leg.
_JOIN_MARKS_RE = re.compile(
    r"[\s,:\-–—()]*(?:(?:from|to|on|for|the|of|is|its|it'?s|ticket|tickets|ticked|flight|flights|leg|trip|date|dated)"
    r"\b[\s,:\-–—()]*){0,4}",
    re.I,
)
# Between a leg's mark and the count it labels: "onward 3", "return: just 1 adult", "retun its just two".
_LABEL_GAP_RE = re.compile(
    r"[\s:=,\-–—()]*(?:(?:it'?s|its|it|is|are|was|will|would|be|just|only|but|for|on|with|of|the|now|then|has|have"
    r"|should|must|please|pls|ticket|tickets|ticked|flight|flights|leg|trip)\b[\s:=,\-–—()]*){0,6}",
    re.I,
)
# Between counts of one list: "2 adult and 1 kid", "2 adults - 1adult 1 kid", "3 passengers, 2 adult - 1 kid".
_LIST_GAP_RE = re.compile(r"[\s,&+/\-–—]*(?:(?:and|plus|with)\b[\s,&+/\-–—]*)?", re.I)
# Before a leg's word that claims the counts just before it: "… 1 kid for onward", "3 passengers onward its …".
_CLAIM_GAP_RE = re.compile(r"\s*(?:(?:for|on|in|of)\s+(?:the\s+)?)?", re.I)
_ENDS_PHRASE_RE = re.compile(rf"\s*(?:$|[.,;!?\n)]|and\b|but\b|its\b|it'?s\b|is\b|are\b|\d|(?:{_WORD_NUM})\b)", re.I)


def _close(word: str, target: str) -> bool:
    """`word` is `target` typed with one slip (a letter left out, added, changed, or two swapped)."""
    if word == target:
        return True
    a, b = word, target
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                  and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    i = next((k for k in range(len(short)) if short[k] != long_[k]), len(short))
    return short[i:] == long_[i + 1:]


def _leg_of_word(word: str) -> Optional[str]:
    w = word.lower()
    if len(w) < 5:
        return None
    if w.startswith("return") or w == "inbound" or _close(w, "return"):
        return BACK
    if w in ("onwards", "outward", "departure") or _close(w, "onward") or _close(w, "outbound"):
        return OUT
    return None


@dataclass
class _Mark:
    """Where the message names a leg: its word, its route, or its date."""

    start: int
    end: int
    leg: str
    kind: str                 # "word", "route", "date"
    reversed: bool = False    # the way back named by its cities: never the trip's route
    date: Optional[str] = None
    uk: bool = False          # "return trip", "return tickets": maybe the whole trip
    ends_with_date: bool = False
    word_end: Optional[int] = None   # where its first leg word ends, once marks side by side are joined

    @property
    def labels(self) -> bool:
        """Its count right after it is the leg's: a leg's word, or the way back's cities (with the leg's date after
        them). A word followed by a date is not: "return on 12 May, 2 adults" is the trip's two adults."""
        return self.reversed or (self.kind == "word" and not self.ends_with_date)


@dataclass
class _Count:
    start: int
    end: int
    unit: str          # adults, children, infants, total
    n: int
    more: bool         # added to the leg's group: "one more adult"


@dataclass
class Said:
    """What one message says of one leg's travellers."""

    adults: Optional[int] = None
    children: Optional[int] = None
    infants: Optional[int] = None
    total: Optional[int] = None
    more: dict = field(default_factory=dict)     # unit → how many added
    two_ways: bool = False                       # counts for the leg that do not fit together
    words: str = ""                              # what was said, for the agent: "3 adults"

    @property
    def absolute(self) -> bool:
        return any(v is not None for v in (self.adults, self.children, self.infants, self.total))


@dataclass
class Reading:
    """What one message says of the legs' travellers, their dates and the way back's route."""

    said: dict                   # OUT / BACK → Said
    dates: dict                  # OUT / BACK → the leg's date this message gives (ISO)
    reversed_route: bool         # the message names the way back by its cities ("BLR - syd")
    answer: bool = False         # counts naming no leg, for the leg whose question was asked


def _plain(text: str) -> str:
    t = (text or "").replace("’", "'").replace("‘", "'")
    for arrow in ("- >", "->", "→", "=>", "–>", "—>"):
        t = t.replace(arrow, " to ")
    return _I_FOR_ONE_RE.sub(r"\g<1>1\g<2>", t)


def _iso(value) -> Optional[str]:
    raw = str(value or "")[:10]
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:  # noqa: silent — a stored date that does not read is no leg date; the mark is just not made
        return None


def _code_spans(text: str, codes: set) -> list[tuple[int, int, str]]:
    """The places the message names, in order: a city or an airport code (entity_extractor._named_at), and the
    lead's own codes typed in small letters ("BLR - syd")."""
    out: list[tuple[int, int, str]] = []
    tokens = list(_TOKEN_RE.finditer(text))
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        code, width = _named_at(text, tok.start())
        if not code and len(tok.group(0)) == 3 and tok.group(0).upper() in codes:
            code, width = tok.group(0).upper(), 1
        if code:
            last = tokens[min(i + max(width, 1), len(tokens)) - 1]
            out.append((tok.start(), last.end(), code))
            i += max(width, 1)
        else:
            i += 1
    return out


def _marks(text: str, lead: dict) -> list[_Mark]:
    origin = str(lead.get("origin_code") or "").upper()
    dest = str(lead.get("destination_code") or "").upper()
    out_day, back_day = _iso(lead.get("departure_date")), _iso(lead.get("return_date"))
    marks: list[_Mark] = []
    taken: list[tuple[int, int]] = []
    for m in _PHRASE_RE.finditer(text):
        leg = next(k for k in (BACK, OUT, "both") if m.group(k))
        marks.append(_Mark(m.start(), m.end(), leg, "word"))
        taken.append((m.start(), m.end()))
    for tok in _TOKEN_RE.finditer(text):
        if any(s <= tok.start() < e for s, e in taken):
            continue
        leg = _leg_of_word(tok.group(0))
        if leg:
            uk = leg == BACK and bool(_UK_RETURN_RE.match(text, tok.end()))
            marks.append(_Mark(tok.start(), tok.end(), leg, "word", uk=uk))
    if origin and dest and origin != dest:
        spans = _code_spans(text, {origin, dest})
        for a, b in zip(spans, spans[1:]):
            gap = text[a[1]:b[0]]
            if not re.fullmatch(r"\s*(?:to|-|–|—|/|>|till|until)?\s*", gap, re.I):
                continue
            if (a[2], b[2]) == (origin, dest):
                marks.append(_Mark(a[0], b[1], OUT, "route"))
            elif (a[2], b[2]) == (dest, origin):
                marks.append(_Mark(a[0], b[1], BACK, "route", reversed=True))
    for m in _DATE_SPAN_RE.finditer(text):
        day = _extract_dates(m.group(0))[0]
        if not day:
            continue
        leg = OUT if day == out_day else BACK if day == back_day else "?"
        marks.append(_Mark(m.start(), m.end(), leg, "date", date=day))
    marks.sort(key=lambda k: k.start)
    # A date that is neither of the lead's is its leg's when a leg's word or the way back's cities name it in the
    # same sentence ("return ticked for 15th jan"); two such dates are the way out and the way back, in that order.
    unknown = [k for k in marks if k.leg == "?"]
    for k in unknown:
        before = [p for p in marks if p.end <= k.start and p.kind != "date" and p.leg in _LEGS
                  and not _SENTENCE_END_RE.search(text, p.end, k.start)]
        if before:
            k.leg = before[-1].leg
    still = [k for k in marks if k.leg == "?"]
    if len(still) == 2 and still[0].date < still[1].date:
        still[0].leg, still[1].leg = OUT, BACK
    marks = [k for k in marks if k.leg != "?"]
    # The marks of one leg side by side are one: "return from bangalore to sydney", "BLR - syd - 15-01-2027".
    joined: list[_Mark] = []
    for k in marks:
        prev = joined[-1] if joined else None
        if prev and prev.leg == k.leg and _JOIN_MARKS_RE.fullmatch(text, prev.end, k.start):
            joined[-1] = _Mark(
                prev.start, k.end, k.leg, "word" if "word" in (prev.kind, k.kind) else prev.kind,
                reversed=prev.reversed or k.reversed, date=prev.date or k.date, uk=prev.uk or k.uk,
                ends_with_date=k.kind == "date",
                word_end=prev.word_end if prev.word_end is not None else (k.end if k.kind == "word" else None),
            )
        else:
            k.ends_with_date = k.kind == "date"
            k.word_end = k.end if k.kind == "word" else None
            joined.append(k)
    return joined


def _counts(text: str, marks: list[_Mark]) -> list[_Count]:
    out: list[_Count] = []
    for m in _COUNT_RE.finditer(text):
        raw = (m.group("d") or m.group("w") or "").lower()
        n = int(raw) if raw.isdigit() else _WORDS.get(raw, 0)
        unit = next(name for name, _ in _UNITS if m.group(name))
        more = bool(m.group("more")) or raw == "another"
        if n:
            out.append(_Count(m.start(), m.end(), unit, n, more))
    for k in marks:
        if k.kind != "word" or k.leg not in (*_LEGS, "both"):
            continue
        after = _BARE_AFTER_RE.match(text, k.end)
        if after and not _COUNT_RE.match(text, after.start("n")) and not any(
                c.start <= after.start("n") < c.end for c in out):
            raw = after.group("n").lower()
            n = int(raw) if raw.isdigit() else _WORDS[raw]
            out.append(_Count(after.start("n"), after.end("n"), "total", n, False))
        before = _BARE_BEFORE_RE.search(text[max(0, k.start - 24):k.start])
        if before:
            at = max(0, k.start - 24) + before.start("n")
            if not _NOT_A_COUNT_BEFORE_RE.search(text[:at]) and not any(c.start <= at < c.end for c in out):
                raw = before.group("n").lower()
                n = int(raw) if raw.isdigit() else _WORDS[raw]
                out.append(_Count(at, at + len(raw), "total", n, False))
    out.sort(key=lambda c: c.start)
    return out


def _lists(text: str, counts: list[_Count]) -> list[list[_Count]]:
    lists: list[list[_Count]] = []
    for c in counts:
        if lists and _LIST_GAP_RE.fullmatch(text, lists[-1][-1].end, c.start):
            lists[-1].append(c)
        else:
            lists.append([c])
    return lists


_UNIT_NAMES = {"adults": ("adult", "adults"), "children": ("child", "children"), "infants": ("infant", "infants"),
               "total": ("traveller", "travellers")}


def _said(counts: list[_Count]) -> Said:
    s = Said()
    values: dict = {"adults": [], "children": [], "infants": [], "total": []}
    for c in counts:
        if c.more:
            s.more[c.unit] = s.more.get(c.unit, 0) + c.n
        else:
            values[c.unit].append(c.n)
    # "one more ticket for1 more adult": the ticket is the adult's.
    if s.more.get("total") and any(s.more.get(u) for u in ("adults", "children", "infants")):
        s.more.pop("total")
    for unit in values:
        values[unit] = list(dict.fromkeys(values[unit]))
    # The same unit said twice, the larger the others added up: "2 adults - 1adult i kid" is two travellers, one
    # adult and one child.
    minors = sum(values[u][0] for u in ("children", "infants") if len(values[u]) == 1)
    if len(values["adults"]) == 2 and minors and not values["total"]:
        hi, lo = max(values["adults"]), min(values["adults"])
        if hi == lo + minors:
            values["adults"], values["total"] = [lo], [hi]
    if any(len(v) > 1 for v in values.values()):
        s.two_ways = True
    s.adults, s.children, s.infants, s.total = (v[0] if v else None for v in
                                                (values["adults"], values["children"], values["infants"],
                                                 values["total"]))
    if s.total is not None and s.adults is not None:
        parts = s.adults + (s.children or 0) + (s.infants or 0)
        if (s.children is not None or s.infants is not None) and parts != s.total:
            s.two_ways = True
        elif s.total < s.adults:
            s.two_ways = True
    if s.total is not None and s.adults is None and (s.children or 0) + (s.infants or 0) >= s.total:
        s.two_ways = True
    s.words = ", ".join(
        f"{c.n} {'more ' if c.more else ''}{_UNIT_NAMES[c.unit][c.n != 1]}" for c in counts)
    return s


def read(message: Optional[str], lead: Optional[dict], *, pending: Optional[str] = None) -> Optional[Reading]:
    """What `message` says of each leg's travellers, read against the lead; None when it ties no count to a leg.

    `pending`: the leg whose travellers Skye asked for (trip_notes.leg_groups.unclear, asked): counts in a message that
    names no leg answer it."""
    if not isinstance(lead, dict) or not message:
        return None
    text = _plain(message)
    if not re.search(r"\d|" + _WORD_NUM + r"|another|extra", text, re.I):
        return None
    marks = _marks(text, lead)
    # "Return tickets for 2 adults" is the whole trip in British English, unless the message sets the way back apart.
    if not any(k.leg == OUT for k in marks) and not _CONTRAST_RE.search(text):
        marks = [k for k in marks if not k.uk]
    counts = _counts(text, marks)
    if not counts:
        return None
    lists = _lists(text, counts)
    split_held = len(stored(lead)) == 2
    bound: list[tuple[str, list[_Count], str]] = []   # (leg, counts, how)
    loose: list[list[_Count]] = []
    for lst in lists:
        start, end = lst[0].start, lst[-1].end
        after = next((k for k in marks if k.start >= end), None)
        before = [k for k in marks if k.end <= start]
        prev = before[-1] if before else None
        # "… 1 kid for onward", "3 passengers onward its …": with "for", "on" or "in" before the leg's word, or with
        # the word ending its phrase. "2 adults return on 12 May" is the trip's two adults and their way back's day.
        if after and after.kind == "word" and after.word_end is not None and _CLAIM_GAP_RE.fullmatch(
                text, end, after.start) and (
                text[end:after.start].strip() or _ENDS_PHRASE_RE.match(text, after.word_end)):
            bound.append((after.leg, lst, "claims"))
        elif prev and prev.labels and _LABEL_GAP_RE.fullmatch(text, prev.end, start):
            how = "contrast" if _CONTRAST_RE.search(text, prev.end, start) else "labels"
            bound.append((prev.leg, lst, how))
        elif prev and (prev.kind == "word" or prev.reversed) and prev.leg in _LEGS and _CONTRAST_RE.search(
                text, prev.end, start) and not _SENTENCE_END_RE.search(text, prev.end, start):
            # "return ticked for 15th jan but for on1 adult and 1 child": the "but" sets the leg's travellers apart.
            bound.append((prev.leg, lst, "contrast"))
        else:
            loose.append(lst)
    legs_named = {k.leg for k in marks}
    # Both legs given their travellers in one message, each after its own mark.
    if loose and {OUT, BACK} <= legs_named:
        by_leg = {}
        for lst in loose:
            prev = [k for k in marks if k.end <= lst[0].start]
            if prev:
                by_leg.setdefault(prev[-1].leg, []).append(lst)
        if OUT in by_leg and BACK in by_leg:
            for leg in (OUT, BACK):
                bound.extend((leg, lst, "both_legs") for lst in by_leg[leg])
            loose = [lst for lst in loose if not any(lst is b for _, b, _ in bound)]
    # A message that names both legs and labels a count of only one of them, with nothing setting it apart: "depart
    # 5 May, return 12 May, 2 adults" is the trip's two adults.
    if {OUT, BACK} <= legs_named and bound and {leg for leg, _, _ in bound} != {OUT, BACK}:
        bound = [b for b in bound if b[2] in ("claims", "contrast", "both_legs") or b[0] == "both"]
    answer = False
    if loose and not bound:
        if pending in _LEGS and not marks:
            # The answer to the question asked about a leg (Step 7.5) names no leg.
            bound.extend((pending, lst, "answer") for lst in loose)
            answer = True
        elif split_held:
            # The legs differ already: a count after a leg's route or date is that leg's, and one with no leg is the
            # way out's.
            for lst in loose:
                prev = [k for k in marks if k.end <= lst[0].start and not _SENTENCE_END_RE.search(
                    text, k.end, lst[0].start)]
                bound.append((prev[-1].leg if prev else OUT, lst, "held"))
    if not bound:
        return None
    said: dict = {}
    for leg, lst, _ in bound:
        for one in ((OUT, BACK) if leg == "both" else (leg,)):
            said.setdefault(one, []).extend(lst)
    dates: dict = {}
    for k in marks:
        if k.date and k.leg in _LEGS and k.leg not in dates:
            dates[k.leg] = k.date
    return Reading(
        said={leg: _said(sorted(cs, key=lambda c: c.start)) for leg, cs in said.items()},
        dates=dates,
        reversed_route=any(k.reversed for k in marks),
        answer=answer,
    )


def on(extracted, reading: Optional[Reading]):
    """`extracted` (entity_extractor.ExtractedEntities) without what the message said of one leg only: its counts are
    the leg's, never the trip's; the way back named by its cities is no new route; a leg's date is that leg's (KJ's
    "BLR - syd - 15-01-2027 - …" was read as a departure on the day she flies back)."""
    if reading is None:
        return extracted
    changes: dict = {"passengers": None, "children_count": None, "infant_count": None}
    if reading.reversed_route:
        changes.update(origin_code=None, destination_code=None)
    out_day, back_day = reading.dates.get(OUT), reading.dates.get(BACK)
    if out_day:
        changes["departure_date"] = out_day
    elif back_day and extracted.departure_date == back_day:
        changes["departure_date"] = None
    if back_day:
        changes["return_date"] = back_day
    return dataclasses.replace(extracted, **changes)


# ── what the lead keeps ────────────────────────────────────────────────────────────────────────────────────────

def _notes_of(lead: Optional[dict]) -> dict:
    tn = lead.get("trip_notes") if isinstance(lead, dict) else None
    raw = tn.get("leg_groups") if isinstance(tn, dict) else None
    return raw if isinstance(raw, dict) else {}


def stored(lead: Optional[dict]) -> dict:
    """{OUT: Group, BACK: Group} the lead keeps, when its legs' travellers differ; {} otherwise."""
    raw = _notes_of(lead)
    groups = {leg: Group.of(raw.get(leg)) for leg in _LEGS}
    return groups if all(groups.values()) and groups[OUT] != groups[BACK] else {}


def unclear_of(lead: Optional[dict]) -> Optional[dict]:
    """The leg whose travellers read two ways: {"leg", "said", "had", "asked"}; None when there is none."""
    raw = _notes_of(lead).get("unclear")
    return raw if isinstance(raw, dict) and raw.get("leg") in _LEGS else None


def pending_leg(lead: Optional[dict]) -> Optional[str]:
    """The leg Skye asked about, whose answer may name no leg."""
    u = unclear_of(lead)
    return u["leg"] if u and u.get("asked") else None


def _has_way_back(lead: dict) -> bool:
    return bool(lead.get("return_date")) or str(lead.get("trip_type") or "") == "round_trip"


@dataclass
class Outcome:
    """The legs after one message: what trip_notes.leg_groups becomes ({}: none) and the lead's own count (the
    larger group)."""

    groups: dict
    lead_group: Optional[Group]
    changed: bool
    way_back: bool = False       # the message speaks of a way back the lead does not have yet


def _apply(base: Optional[Group], s: Said, *, answer: bool, asked_about: bool) -> tuple[Optional[Group], str]:
    """(the leg's group after what the message says of it, why it cannot be read: '' when it can)."""
    if s.two_ways:
        return base, "two_ways"
    g = base
    if s.absolute:
        if s.adults is not None and s.children is None and s.infants is None:
            if s.total is None or s.total == s.adults:
                # "3 adults" for a leg that held 3 adults and a child: the child too, or not? Asked, not guessed.
                if s.total is None and not answer and base is not None and base.minors:
                    return base, "minors"
                g = Group(s.adults)
            else:
                rest = s.total - s.adults
                g = (Group(s.adults, base.children, base.infants) if base is not None and base.minors == rest
                     else Group(s.adults, rest))
        elif s.adults is not None:
            g = Group(s.adults, s.children or 0, s.infants or 0)
        elif s.total is not None:
            if s.children is not None or s.infants is not None:
                g = Group(s.total - (s.children or 0) - (s.infants or 0), s.children or 0, s.infants or 0)
            elif base is not None and base.total == s.total:
                g = base
            elif base is not None and base.minors and base.minors < s.total:
                g = Group(s.total - base.minors, base.children, base.infants)
            elif base is not None and base.minors and not answer:
                return base, "minors"
            else:
                g = Group(s.total)
        else:  # only children or infants: the leg's adults stay
            if base is None:
                return base, "no_base"
            g = Group(base.adults, s.children if s.children is not None else base.children,
                      s.infants if s.infants is not None else base.infants)
    if s.more:
        # "One more adult" adds to a count that is clear; to one Skye is asking about, it waits for the answer.
        if g is None or (not s.absolute and asked_about):
            return base, "no_base"
        g = Group(g.adults + s.more.get("adults", 0) + s.more.get("total", 0),
                  g.children + s.more.get("children", 0), g.infants + s.more.get("infants", 0))
    if g is not None and (g.adults < 1 or g.total > _MAX):
        return base, "two_ways"
    return g, ""


def merge(lead: Optional[dict], reading: Optional[Reading]) -> Optional[Outcome]:
    """The legs once `reading` is on the lead; None when the message changes nothing a leg holds (a way back said of
    with no way out to set it against stays the trip's count, as the extractor reads it)."""
    if not isinstance(lead, dict) or reading is None or not reading.said:
        return None
    raw = _notes_of(lead)
    held = stored(lead)
    own = own_group(lead)
    base_out = held.get(OUT) or own
    if base_out is None and OUT not in reading.said:
        return None
    base_back = held.get(BACK) or base_out
    unclear = unclear_of(lead)
    new = {OUT: base_out, BACK: base_back}
    trouble: Optional[tuple[str, Said]] = None
    for leg in _LEGS:
        s = reading.said.get(leg)
        if s is None:
            continue
        asked_about = bool(unclear and unclear["leg"] == leg)
        g, why = _apply(new[leg], s, answer=reading.answer, asked_about=asked_about)
        if why:
            trouble = (leg, s)
            continue
        new[leg] = g
        if asked_about:
            unclear = None
    way_back = BACK in reading.said or BACK in reading.dates
    groups: dict = {}
    if (_has_way_back(lead) or way_back) and new[OUT] and new[BACK] and new[OUT] != new[BACK]:
        groups = {OUT: new[OUT].as_dict(), BACK: new[BACK].as_dict()}
    if trouble:
        leg, s = trouble
        had = new[leg]
        unclear = {"leg": leg, "said": s.words, "had": group_words(had) if had else "", "asked": False}
    if unclear:
        groups["unclear"] = unclear
    sizes = [g for g in ((new[OUT], new[BACK]) if groups.get(OUT) else (new[OUT],)) if g is not None]
    lead_group = max(sizes, key=lambda g: g.total) if sizes else None
    before = {k: v for k, v in raw.items() if k in (OUT, BACK, "unclear")}
    before = {k: ({kk: vv for kk, vv in v.items() if kk in ("adults", "children", "infants")} if k in _LEGS
                  and isinstance(v, dict) else v) for k, v in before.items()}
    changed = groups != before or (lead_group is not None and lead_group != own)
    return Outcome(groups, lead_group, changed, way_back=way_back and not _has_way_back(lead))


def synced(trip_notes, lead: dict, groups: Optional[dict] = None) -> Optional[dict]:
    """trip_notes with the legs' groups (`groups`, or the ones it holds) and each leg's route and date as `lead`
    holds them; None when nothing changes. A one-way trip has no way back: its legs go."""
    tn = dict(trip_notes) if isinstance(trip_notes, dict) else {}
    current = tn.get("leg_groups") if isinstance(tn.get("leg_groups"), dict) else {}
    want = dict(groups) if groups is not None else dict(current)
    if str(lead.get("trip_type") or "") == "one_way" and not lead.get("return_date"):
        want.pop(OUT, None)
        want.pop(BACK, None)
    origin, dest = lead.get("origin_code"), lead.get("destination_code")
    for leg, (frm, to, day) in ((OUT, (origin, dest, lead.get("departure_date"))),
                                (BACK, (dest, origin, lead.get("return_date")))):
        if isinstance(want.get(leg), dict):
            want[leg] = {**{k: v for k, v in want[leg].items() if k in ("adults", "children", "infants")},
                         "from": frm, "to": to, "date": _iso(day)}
    if want == current:
        return None
    if want:
        tn["leg_groups"] = want
    else:
        tn.pop("leg_groups", None)
    return tn


# ── what the client, the agent and the CRM read ────────────────────────────────────────────────────────────────

def rows(lead: Optional[dict]) -> list[tuple[str, str, Optional[str], Group]]:
    """(from, to, date, group) for the way out and the way back, when their travellers differ; [] otherwise."""
    lead = lead if isinstance(lead, dict) else {}
    held = stored(lead)
    if not held or not _has_way_back(lead):
        return []
    raw = _notes_of(lead)
    origin = str(lead.get("origin_code") or (raw.get(OUT) or {}).get("from") or "?")
    dest = str(lead.get("destination_code") or (raw.get(OUT) or {}).get("to") or "?")
    return [(origin, dest, _iso(lead.get("departure_date")), held[OUT]),
            (dest, origin, _iso(lead.get("return_date")), held[BACK])]


def summary_lines(lead: Optional[dict], lang: Optional[str] = None) -> list[str]:
    """The summary's two rows: "✈ SYD → BLR · 2026-12-18 · 2 adults, 1 child"."""
    return [f"✈ {frm} → {to}" + (f" · {day}" if day else "") + f" · {group_words(g, lang)}"
            for frm, to, day, g in rows(lead)]


def _day_words(iso: Optional[str]) -> str:
    if not iso:
        return ""
    d = date.fromisoformat(iso)
    return f"{d.day} {d.strftime('%b %Y')}"


AGENT_HEADS = ("Travellers out: ", "Travellers back: ", "To quote and compare: ", "Travellers to check: ")


def agent_lines(lead: Optional[dict]) -> list[str]:
    """What the agent reads (lead notes, the CRM): each leg's route, date and travellers, what to price, and a count
    the client gave two ways."""
    lead = lead if isinstance(lead, dict) else {}
    lines: list[str] = []
    legs = rows(lead)
    if legs:
        for head, (frm, to, day, g) in zip(AGENT_HEADS, legs):
            lines.append(f"{head}{frm} → {to}" + (f", {_day_words(day)}" if day else "") + f": {group_words(g)}")
        out_g, back_g = legs[0][3], legs[1][3]
        both = Group(min(out_g.adults, back_g.adults), min(out_g.children, back_g.children),
                     min(out_g.infants, back_g.infants))
        rest = {leg: Group(g.adults - both.adults, g.children - both.children, g.infants - both.infants)
                for leg, g in ((OUT, out_g), (BACK, back_g))}
        frm, to = legs[0][0], legs[0][1]
        parts = []
        if both.total:
            parts.append(f"a round trip {frm} ⇄ {to} for {both.total} ({group_words(both)})"
                         if both.total > 1 and both.minors else f"a round trip {frm} ⇄ {to} for {group_words(both)}")
        for leg, (a, b) in ((OUT, (frm, to)), (BACK, (to, frm))):
            if rest[leg].total:
                parts.append(f"a separate one-way {a} → {b} for {group_words(rest[leg])}")
        lines.append("To quote and compare: " + ", and ".join(parts))
    unclear = unclear_of(lead)
    if unclear:
        frm, to = ((lead.get("origin_code"), lead.get("destination_code")) if unclear["leg"] == OUT
                   else (lead.get("destination_code"), lead.get("origin_code")))
        day = _iso(lead.get("departure_date") if unclear["leg"] == OUT else lead.get("return_date"))
        had = f"; before: {unclear['had']}" if unclear.get("had") else ""
        lines.append(f"Travellers to check: {frm or '?'} → {to or '?'}" + (f", {_day_words(day)}" if day else "")
                     + f": the client said {unclear.get('said') or 'a count'}{had}"
                     + (" (Skye asked once)" if unclear.get("asked") else ""))
    return lines


def with_agent_lines(notes: Optional[str], lines: list[str]) -> Optional[str]:
    """The notes with `lines` in place of the earlier ones, before our "Chat:" line; None when nothing changes. Lines
    a person wrote stay as they are."""
    kept = [ln for ln in (notes or "").splitlines() if ln.strip() and not ln.strip().startswith(AGENT_HEADS)]
    have = [ln.strip() for ln in (notes or "").splitlines() if ln.strip().startswith(AGENT_HEADS)]
    if have == lines:
        return None
    chat = [ln for ln in kept if ln.strip().startswith("Chat: ")]
    rest = [ln for ln in kept if not ln.strip().startswith("Chat: ")]
    return "\n".join([*rest, *lines, *chat]).strip()


_QUESTIONS = {
    "en": "One check before I confirm: how many adults and children fly {route}{on}?",
    "es": "Una comprobación antes de confirmar: ¿cuántos adultos y niños vuelan {route}{on}?",
    "fr": "Une vérification avant de confirmer : combien d'adultes et d'enfants voyagent {route}{on} ?",
    "pt": "Uma verificação antes de confirmar: quantos adultos e crianças voam {route}{on}?",
}
_ON = {"en": " on {day}", "es": " el {day}", "fr": " le {day}", "pt": " em {day}"}


def question(lead: Optional[dict], lang: Optional[str] = None) -> Optional[str]:
    """The one question Skye asks before the summary, when a leg's travellers read two ways and it was not asked."""
    unclear = unclear_of(lead)
    if not unclear or unclear.get("asked"):
        return None
    lead = lead if isinstance(lead, dict) else {}
    frm, to = ((lead.get("origin_code"), lead.get("destination_code")) if unclear["leg"] == OUT
               else (lead.get("destination_code"), lead.get("origin_code")))
    day = _iso(lead.get("departure_date") if unclear["leg"] == OUT else lead.get("return_date"))
    key = lang if lang in _QUESTIONS else "en"
    route = f"{frm} → {to}" if frm and to else ("on the way back" if unclear["leg"] == BACK else "on the way out")
    return _QUESTIONS[key].format(route=route, on=_ON[key].format(day=day) if day else "")


def asked(trip_notes) -> Optional[dict]:
    """trip_notes once the question about a leg was asked; None when there was none to mark."""
    tn = dict(trip_notes) if isinstance(trip_notes, dict) else {}
    groups = tn.get("leg_groups")
    if not isinstance(groups, dict) or not isinstance(groups.get("unclear"), dict):
        return None
    tn["leg_groups"] = {**groups, "unclear": {**groups["unclear"], "asked": True}}
    return tn


def prompt_line(lead: Optional[dict]) -> Optional[str]:
    """For the model: the legs' travellers as the request holds them, to say back by leg."""
    legs = rows(lead)
    if not legs:
        return None
    said = "; ".join(f"{frm} → {to}" + (f" {day}" if day else "") + f": {group_words(g)}" for frm, to, day, g in legs)
    return (f"Travellers by leg (on the request for the agent): {said}. Say them by leg, never one count for the "
            "whole trip.")
