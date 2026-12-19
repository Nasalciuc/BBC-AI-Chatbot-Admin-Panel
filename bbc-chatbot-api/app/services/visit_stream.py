"""The visit's own events, as gen 3 reads them, for the decider (owner, 19 Dec 2026: "Fă mai avansată logica că e
prea slabă"; the TikTok idea of Dec 2026: the model sees what the visitor does, not a summary of it).

The widget reads the visit's codes from gen 3's tracker on the page (the site's window.bbcGen3, made only with the
visitor's analytics consent) and sends the last MAX_CODES of them with each moment: `code:seconds` tokens, the codes of
gen3/event_codes.md and the seconds from the visit's start, as the tracker writes them (gen3_tracker.js
tokensToString). A code says what kind of thing happened (a page opened, a click in the quote form, the email field
focused, a price seen), never what was in it: nothing the visitor typed, no address, no name.

Kept here: tokens of the tracker's own pattern (the scoring service's TOKEN), whose code is one the tracker writes,
seconds in [0, MAX_S], the last MAX_CODES in their order. Anything else is dropped, never a 422. `lines()` says them in
words for the model, a run of one code in one line; `summary()` counts what the model and the rules read first.
"""

from __future__ import annotations

import re
from typing import Any, Optional

MAX_CODES = 80
MAX_S = 7200.0
# The scoring service's pattern (gen3/scoring/index.ts TOKEN): letters and digits, a colon, seconds to one decimal.
TOKEN = re.compile(r"^([A-Za-z0-9]{1,8}):(\d{1,6}(?:\.\d)?)$")
_MAX_RAW = 4000  # characters read of a string, or items of a list: the widget sends far fewer

# The codes with one meaning each (gen3/event_codes.md). The contacts are said loud: after one, no card is needed.
_ONE = {
    "V": "opened a page", "L": "left a page", "X": "rage click", "T": "trip filled in from the link",
    "s": "searched flights", "q": "opened the quote form", "w": "opened the quote window",
    "G": "closed the quote window", "S": "sending the quote form", "D": "SENT THE QUOTE FORM (a contact)",
    "N": "saw a price", "Z": "the quote form failed to send", "U": "LEFT AN EMAIL IN THE QUOTE FORM (a contact)",
    "J": "an offer popup showed", "Q": "closed the chat's card", "A": "put the chat's card aside",
    "E": "answered the chat's card", "R": "went a step on in the chat's card", "h": "opened a chat channel",
    "H": "GAVE A CONTACT IN THE CHAT", "M": "wrote in the chat", "O": "CLICKED TO CALL OR WRITE (a contact)",
    "B": "submitted a form", "W": "clicked in the chat", "K": "clicked in the quote form", "Y": "clicked",
    "Cf": "changed a quote form field", "Co": "changed a field",
}
CONTACT_CODES = frozenset({"D", "U", "H", "O"})
_FIELDS = {"e": "email", "p": "phone", "n": "name", "o": "from", "d": "to", "t": "dates", "x": "another"}
# The chat's card shown at a moment: P and the first letter of the moment (proactive_shown's trigger).
_MOMENTS = {"k": "kayak", "a": "ad", "f": "after the quote window", "q": "quote", "r": "reading", "s": "social",
            "g": "gen 3", "e": "exit", "n": "note"}
_REFUSED = re.compile(r"^I(0?)(e?)(p?)(n?)(t?)$")
_FOCUS = re.compile(r"^F([epnodtx])$")
_CARD = re.compile(r"^P([A-Za-z0-9]?)$")


def words(code: str) -> Optional[str]:
    """The code in words, or None when the tracker writes no such code."""
    if code in _ONE:
        return _ONE[code]
    m = _FOCUS.match(code)
    if m:
        return f"quote form: the {_FIELDS[m.group(1)]} field"
    m = _REFUSED.match(code)
    if m:
        empty, e, p, n, t = m.groups()
        fields = [w for flag, w in ((e, "email"), (p, "phone"), (n, "name"), (t, "trip")) if flag]
        what = ", ".join(fields) if fields else "a field"
        return f"the quote form refused the send ({what}{', pressed with them empty' if empty else ''})"
    m = _CARD.match(code)
    if m:
        moment = _MOMENTS.get(m.group(1).lower(), "another") if m.group(1) else "another"
        return f"the chat's card showed (the {moment} moment)"
    return None


def clean(raw: Any) -> tuple:
    """((code, seconds), ...) from the widget's `stream`: a list of tokens or one string of them, space-separated.
    Tokens that are not the tracker's own, or whose code it never writes, are dropped; the last MAX_CODES are kept."""
    if isinstance(raw, str):
        items = raw[:_MAX_RAW].split()
    elif isinstance(raw, (list, tuple)):
        items = [x for x in raw[:_MAX_RAW] if isinstance(x, str)]
    else:
        return ()
    out = []
    for tok in items:
        m = TOKEN.match(tok)
        if not m or words(m.group(1)) is None:
            continue
        s = float(m.group(2))
        if s > MAX_S:
            continue
        out.append((m.group(1), round(s, 1)))
    return tuple(out[-MAX_CODES:])


def _sec(s: float) -> str:
    return f"{s:.0f}" if float(s).is_integer() else f"{s:.1f}"


def lines(stream: tuple) -> list[str]:
    """The codes in words, oldest first; a run of one code is one line ("12-15.3 s: clicked (3 times)")."""
    out: list[str] = []
    i = 0
    while i < len(stream):
        code, start = stream[i]
        j = i
        while j + 1 < len(stream) and stream[j + 1][0] == code:
            j += 1
        end = stream[j][1]
        said = words(code) or code
        if j > i:
            out.append(f"{_sec(start)}-{_sec(end)} s: {said} ({j - i + 1} times)")
        else:
            out.append(f"{_sec(start)} s: {said}")
        i = j + 1
    return out


def contact_made(stream: tuple) -> bool:
    """The visit already left a contact (a sent form, a partial email, a contact in the chat, a call or write click)."""
    return any(code in CONTACT_CODES for code, _ in stream)


def summary(stream: tuple) -> dict:
    """Counts the model reads first: pages, clicks, the quote form's fields touched, refusals, prices seen, the chat's
    cards shown and closed, and the second of the last code."""
    if not stream:
        return {}
    codes = [c for c, _ in stream]
    fields = sorted({_FIELDS[c[1]] for c in codes if _FOCUS.match(c)})
    out: dict[str, Any] = {
        "codes": len(codes),
        "pages": codes.count("V"),
        "clicks": sum(1 for c in codes if c in ("Y", "K", "W")),
        "last_code_s": stream[-1][1],
    }
    if fields:
        out["quote_fields"] = fields
    refusals = sum(1 for c in codes if _REFUSED.match(c))
    if refusals:
        out["refused_sends"] = refusals
    prices = codes.count("N")
    if prices:
        out["prices_seen"] = prices
    cards = sum(1 for c in codes if _CARD.match(c))
    if cards:
        out["chat_cards_shown"] = cards
    closed = codes.count("Q")
    if closed:
        out["chat_cards_closed"] = closed
    if contact_made(stream):
        out["contact_made"] = True
    return out
