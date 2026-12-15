"""Gen-3 visit features: one definition for training and for live scoring.

The event codes and their timing mirror the HogQL of the PostHog endpoint `bbc_gen3_full_visits`
(project 348558), which builds `sequence_from_start` in `full_visits.csv.gz`.

Layers:
    encode_event(...)      one PostHog event -> one code, or '' for an event the model ignores
    Visit                  browser-clock export: time from the event uuid, as gen3_tracker.js sees it
    VisitClock             server-time export: time from PostHog's `timestamp` (kept to check that export)
    features_at(...)       the model's feature vector at second t of the visit

This file is the training and reference implementation. The live features are computed by its port, gen3_tracker.js:
the browser runs it, and the scoring service (scoring/index.ts, Bun) runs its copy, scoring/gen3_tracker.js; neither
imports this file. A change to a feature goes into this file, gen3_tracker.js and that copy, which the tests compare
(README.md) (CodeRabbit #321). Standard library only, so the training scripts and the Python scorer (onnx/gen3_onnx.py)
import it with no other package. It needs the IANA time zone database (America/New_York, for hour_et and dow): zoneinfo
reads the system's, and on a host without one (Windows, a slim container) `pip install tzdata` provides it; without
either, importing this file fails (ZoneInfoNotFoundError).
"""
from __future__ import annotations

import json
import math
import numbers
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

MAX_TOKENS = 200            # the export keeps the first 200 codes of a visit (and the contact codes after them)
SITE_HOST_MARK = "businessclass"
CONTACT_FIELD_CODES = ("Fe", "Fp", "Fn")
OUTCOME_CODES = frozenset({"D", "U", "H", "O"})   # labels: never used as features
US_EASTERN = ZoneInfo("America/New_York")

# --------------------------------------------------------------------------- event -> code
FIELD_LETTER = {"email": "e", "phone": "p", "name": "n", "origin": "o", "destination": "d", "dates": "t"}
SIMPLE_CODES = {
    "quote_form_submitting": "S", "quote_form_submitted": "D", "quote_form_failed": "Z",
    "quote_unfinished_sent": "U", "proactive_dismissed": "Q", "proactive_card_aside": "A",
    "proactive_engaged": "E", "proactive_row_step": "R", "chat_channel_opened": "h",
    "chat_channel_given": "H", "chat_message_sent": "M", "$pageview": "V", "$pageleave": "L",
    "contact_clicked": "O", "quote_window_closed": "G", "offer_popup_shown": "J", "$rageclick": "X",
    "quote_price_seen": "N", "quote_trip_price_shown": "N", "trip_prefilled": "T",
    "search_submitted": "s", "quote_form_opened": "q", "quote_window_opened": "w",
}


def as_text(v) -> str:
    """A property value as HogQL's toString(properties.x) gives it."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, dict)):
        return json.dumps(v, separators=(",", ":"))
    return str(v)


def encode_event(event: str, props: Mapping | None = None, elements_chain: str = "") -> str:
    """Code of one event, exactly as the endpoint's multiIf; '' means the event is not a token.

    elements_chain is PostHog's `elements_chain` string of an autocapture event (posthog-js sends it as
    `$elements_chain`). Only two substrings matter: 'form.qf' (the quote form) and 'bbc-widget' (chat widget).
    """
    props = props or {}
    if event == "quote_field_focus":
        return "F" + FIELD_LETTER.get(as_text(props.get("field")), "x")
    if event == "$autocapture":
        et = as_text(props.get("$event_type"))
        chain = elements_chain or ""
        if et == "change":
            return "Cf" if "form.qf" in chain else "Co"
        if et == "submit":
            return "B"
        if "bbc-widget" in chain:
            return "W"
        return "K" if "form.qf" in chain else "Y"
    if event == "quote_form_invalid":
        fields = as_text(props.get("fields"))
        return ("I"
                + ("0" if as_text(props.get("empty_press")) == "true" else "")
                + ("e" if "email" in fields else "")
                + ("p" if "phone" in fields else "")
                + ("n" if "name" in fields else "")
                + ("t" if ("origin" in fields or "destination" in fields or "date" in fields) else ""))
    if event == "proactive_shown":
        # no trigger, no code, as the export's tok writes it (if(properties.trigger IS NULL, '', ...)): HogQL's
        # concat reads a missing value as '', so concat('P', ...) alone said "P" (CodeRabbit #321). A trigger that does
        # not begin with a letter or digit of ASCII gives P alone, as an empty one does: a code with a space or a dash
        # is one the service's token pattern refuses, with the whole sequence (CodeRabbit #321, round 46)
        trigger = props.get("trigger")
        if trigger is None:
            return ""
        text = as_text(trigger)
        return "P" + (text[:1] if re.match(r"[A-Za-z0-9]", text) else "")
    return SIMPLE_CODES.get(event, "")


# --------------------------------------------------------------------------- timing
def offset_seconds(off_ms: int) -> float:
    """ClickHouse round(off_ms / 1000, 1) as the export saw it: tenths of a second, ties to even.

    Checked against ClickHouse for every tie from 0.05 s to 99.95 s; integer arithmetic keeps it exact at any length.
    """
    tenths, rest = divmod(int(off_ms), 100)
    if rest > 50 or (rest == 50 and tenths % 2 == 1):
        tenths += 1
    return tenths / 10


def format_seconds(t: float) -> str:
    """ClickHouse toString(Float64): '0', '8.4', '100'."""
    return str(int(t)) if float(t).is_integer() else repr(t)


@dataclass
class VisitClock:
    """Server-time export: codes timed by PostHog's `timestamp`. start_ms is the session's first event on a
    businessclass host, of any kind. The browser cannot rebuild these times (see Visit)."""
    start_ms: int
    _raw: list = field(default_factory=list)   # (offset_ms, code)

    def add(self, ts_ms: int, code: str) -> None:
        off = ts_ms - self.start_ms
        if code and off >= 0:
            self._raw.append((off, code))

    def timed(self) -> list[tuple[int, str]]:
        """Every code as (offset_ms, code), in time order; codes of one millisecond stay in the order they were added."""
        return sorted(self._raw, key=lambda r: r[0])

    def tokens(self) -> list[tuple[str, float]]:
        """First MAX_TOKENS codes in time order, with rounded seconds, as in sequence_from_start of the server-time
        export (versions 1 and 2), which kept no code after the 200th. The browser-clock sequence (tokens_from_events)
        also keeps the contact codes that come later."""
        return [(code, offset_seconds(off)) for off, code in self.timed()[:MAX_TOKENS]]


def tokens_to_string(tokens: Sequence[tuple[str, float]]) -> str:
    return " ".join(f"{c}:{format_seconds(t)}" for c, t in tokens)


def parse_sequence(s: str) -> list[tuple[str, float]]:
    """'V:0 Cf:0.8 L:8.4' -> [('V', 0.0), ('Cf', 0.8), ('L', 8.4)]; '' -> []. A sequence that is no text is refused with
    ValueError, as a code it cannot read is: 15 raised AttributeError, which a caller that catches ValueError for a
    refused input (gen3_onnx.score_visit) did not catch, and 0 or None was read as no codes (CodeRabbit #321). So is a
    code with no name, or a time that is no finite number: "15", a code with no colon, was read as ("", 15.0), and
    enough of them in an export put "" among the codes build_vocab.py lists, in place of a real one (CodeRabbit
    #321)."""
    if not isinstance(s, str):
        raise ValueError(f"a sequence is text, codes and their seconds, not {type(s).__name__} {s!r}")
    out = []
    for tok in (s.split(" ") if s else []):
        code, _, t = tok.rpartition(":")
        seconds = float(t)   # ValueError for a time that is no number
        if not _CODE_RE.fullmatch(code) or not math.isfinite(seconds):   # no colon leaves no code
            raise ValueError(f"{tok!r} is no code and its second: a code of letters and digits (1 to 8), a colon and a "
                             "finite number of seconds")
        out.append((code, seconds))
    return out


# A code as the scoring service takes one (scoring/index.ts TOKEN): letters and digits of ASCII, 1 to 8 of them. A
# token of another form is no code: "V:bad:0" was read as the code "V:bad", which build_vocab.py could list in place
# of a code the tracker sends (CodeRabbit #321, round 47)
_CODE_RE = re.compile(r"[A-Za-z0-9]{1,8}")


# --------------------------------------------------------------------------- browser-clock export: the browser's view
# A UUID of version 7 as it is written: five groups of hex digits, 8-4-4-4-12, the version 7 first in the third. The
# whole id is checked, not only the time read from it, so "00000000-0000-7000-8000-zzzzzzzzzzzz" starts no visit and
# gives no code (CodeRabbit #321). Its variant is not checked: the export (sql/full_visits_browser_clock.sql) keeps
# every event whose uuid has the version 7, ClickHouse writing a uuid in this form always, and the reference keeps the
# events the export keeps; posthog-js writes the variant RFC 9562 names (8, 9, a or b) in each. gen3_tracker.js
# uuidMs() is the same rule.
_UUID7_RE = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-7[0-9A-Fa-f]{3}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")


def uuid_ms(uuid) -> int | None:
    """Browser clock in ms from a UUIDv7 event id (posthog-js makes one per event at capture), else None: an id
    of any other form (_UUID7_RE) has none."""
    if not isinstance(uuid, str) or not _UUID7_RE.fullmatch(uuid):
        return None
    return int(uuid[:8] + uuid[9:13], 16)


def kept_code(a: str, b: str) -> str:
    """Of two codes given for one uuid (two tabs' rows that disagree), the one kept, whatever their order: a contact
    (OUTCOME_CODES) over any other, so that no contact is lost, else the one that sorts first. The first given was
    kept, and the page's storage lists its rows in no order it promises: one visit could give two sequences
    (CodeRabbit #321, round 46). gen3_tracker.js keptCode: the same rule."""
    if (a in OUTCOME_CODES) != (b in OUTCOME_CODES):
        return a if a in OUTCOME_CODES else b
    return min(a, b)


def tokens_from_events(events: Iterable[tuple[str, str]], start_ms: int) -> list[tuple[str, float]]:
    """Version 2 sequence: (uuid, code) pairs ordered by uuid, codes at or after start_ms, seconds rounded: the first
    200, then only the contact codes (OUTCOME_CODES) that come later, so that a contact after the 200th code still ends
    the visit's eligibility. The codes a visit has before its contact are the first 200 either way.

    Ordering by the uuid string is ordering by browser time, then, within a millisecond, by capture order in one tab
    and by a fixed tie-break between tabs, as the export orders them (sql/full_visits_browser_clock.sql). An id is read
    in small letters, as Visit.add reads it: one event given by both cases of its id is one code, and ids in capitals
    are ordered as the same ids in small letters, which decides the 200 codes kept (CodeRabbit #321). Two codes given
    for one id give one, whatever their order (kept_code) (CodeRabbit #321, round 46).
    """
    codes = {}
    for u, code in events:
        u = u.lower() if isinstance(u, str) else u
        if code:
            codes[u] = kept_code(codes[u], code) if u in codes else code
    out = []
    for u in sorted(codes):
        off = uuid_ms(u) - start_ms
        if off >= 0 and (len(out) < MAX_TOKENS or codes[u] in OUTCOME_CODES):
            out.append((codes[u], offset_seconds(off)))
    return out


def extract_url_parameter(url: str, name: str) -> str:
    """ClickHouse extractURLParameter: the first `name=value` after the first '?' or '#', not decoded."""
    marks = [i for i in (url.find("?"), url.find("#")) if i >= 0]
    if not marks or min(marks) + 1 >= len(url):
        return ""
    needle, pos = name + "=", min(marks) + 1
    while True:
        i = url.find(needle, pos)
        if i < 0:
            return ""
        if url[i - 1] in "?#&":
            j = k = i + len(needle)
            while k < len(url) and url[k] not in "&#":
                k += 1
            return url[j:k]
        pos = i + len(needle)


def url_path(url: str) -> str:
    """ClickHouse path() (src/Functions/URL/path.h, ExtractPath<false>), step by step, as the export's landing_path is
    made of it: the first '/', or when a second follows it ('scheme://'), the next '/' after those two, wherever it is,
    a query's or a fragment's too; from there up to the first '?' or '#'. '' when there is none. So
    "https://a.com?next=/lp/europe" has the path "/lp/europe", as the export gave the models, and "a.com/p" has "/p"
    (CodeRabbit #321). gen3_tracker.js urlPath is the same."""
    i = url.find("/")
    if i < 0:
        return ""
    if i + 1 < len(url) and url[i + 1] == "/":
        i = url.find("/", i + 2)
        if i < 0:
            return ""
    k = i
    while k < len(url) and url[k] not in "?#":
        k += 1
    return url[i:k]


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
# The export keeps a campaign's first 80 characters and a landing path's first 120 (sql/full_visits_browser_clock.sql).
# What the cut leaves out is not known, and it can be what made the value personal data (the end of an email address),
# so a value as long as its cut is never a feature's level (listed), never in the lists (build_vocab.py) and never sent
# (gen3_tracker.js scoringStatic), and the page checks the whole value before its cut (keptEntry) (CodeRabbit #321).
CAMPAIGN_CUT = 80
PATH_CUT = 120


def entry_from_url(url: str, host: str) -> dict:
    """Entry fields of the browser-clock export from the $current_url and $host of the visit's first event.

    Values stay URL-encoded, as extractURLParameter returns them. Browsers serialise location.href as ASCII,
    so ClickHouse's byte-based substring and lower() match these character-based ones.
    """
    url = url or ""
    return {"utm_source": extract_url_parameter(url, "utm_source").translate(_ASCII_LOWER),
            "utm_campaign": extract_url_parameter(url, "utm_campaign")[:CAMPAIGN_CUT],
            "landing_path": url_path(url)[:PATH_CUT],
            "has_gclid": int(extract_url_parameter(url, "gclid") != ""),
            "has_msclkid": int(extract_url_parameter(url, "msclkid") != ""),
            "site": "tickets" if "tickets" in (host or "") else "main"}


# properties the export reads from the visit's first event, the one that starts it (argMin over a tuple, which keeps a
# NULL): a property that event lacks stays empty, even when a later event has it, since the page scores from second 0
# on and has only that event then (CodeRabbit #321)
FIRST_EVENT_PROPS = ("$device_type", "$os", "$browser", "$viewport_width", "$timezone", "$host", "$current_url")


@dataclass
class Visit:
    """One visit as the browser sees it, from any number of tabs: the definition of the browser-clock export."""
    codes: dict = field(default_factory=dict)    # uuid -> code
    start: str | None = None                    # smallest uuid among events on a businessclass host
    first: dict = field(default_factory=dict)    # property -> (uuid, value): the start event's non-null values

    def add(self, uuid: str, event: str, props: Mapping | None = None, elements_chain: str = "") -> bool:
        """Add one captured event. Returns False for an event without a UUIDv7 id (the export drops it too)."""
        uuid = uuid.lower() if isinstance(uuid, str) else uuid
        if uuid_ms(uuid) is None or event.startswith("gen3_"):   # the export leaves both out
            return False
        props = props or {}
        if SITE_HOST_MARK in as_text(props.get("$host")) and (self.start is None or uuid < self.start):
            self.start = uuid
            self.first = {p: (uuid, props[p]) for p in FIRST_EVENT_PROPS if props.get(p) is not None}
        code = encode_event(event, props, elements_chain)
        if code:   # two codes for one uuid give one, whatever their order (kept_code): the first kept was the one
            # given first, so a pageview that came before a form sent with its uuid hid the contact, and the visit
            # stayed eligible (CodeRabbit #321, round 47)
            self.codes[uuid] = kept_code(self.codes[uuid], code) if uuid in self.codes else code
        return True

    def start_ms(self) -> int | None:
        return uuid_ms(self.start) if self.start else None

    def tokens(self) -> list[tuple[str, float]]:
        return tokens_from_events(self.codes.items(), self.start_ms()) if self.start else []

    def static(self) -> "VisitStatic | None":
        """The entry fields, from the visit's start event; None for a visit with no start (no event on a businessclass
        host), which has no codes either (tokens), as gen3_tracker.js visitStatic() is null then (CodeRabbit #321)."""
        if not self.start:
            return None
        val = {p: v for p, (_, v) in self.first.items()}
        entry = entry_from_url(as_text(val.get("$current_url")), as_text(val.get("$host")))
        # the width read by the one grammar of the static fields (width_number), then cut to whole pixels: an empty or
        # blank width is none, as the export reads it (HogQL's toFloat gives NULL), and so is a string out of the
        # grammar ("3_90", "0x186") or a number that is not finite, which float() alone read as 390 or stopped on;
        # gen3_tracker.js staticOf() the same (CodeRabbit #321)
        vw = width_number(val["$viewport_width"]) if "$viewport_width" in val else math.nan
        return VisitStatic(start_unix=self.start_ms() // 1000, utm_source=entry["utm_source"],
                           utm_campaign=entry["utm_campaign"], landing_path=entry["landing_path"], site=entry["site"],
                           device=as_text(val.get("$device_type")), os=as_text(val.get("$os")),
                           browser=as_text(val.get("$browser")),
                           viewport_width=float(int(vw)) if math.isfinite(vw) else None,
                           has_gclid=entry["has_gclid"], has_msclkid=entry["has_msclkid"])


# --------------------------------------------------------------------------- frozen vocabulary
_VOCAB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frozen_vocab.json")
_VOCAB_READ = []   # the default vocabulary, once read (default_vocab)


def default_vocab():
    """The vocabulary of frozen_vocab.json, None with no such file: read the first time a feature or a caller asks for
    it (VOCAB), never as the module is imported. build_vocab.py, which writes that file, imports this module, and a
    file left malformed stopped it before it could write a new one (CodeRabbit #321)."""
    if not _VOCAB_READ:
        if os.path.exists(_VOCAB_PATH):
            with open(_VOCAB_PATH, encoding="utf-8") as fh:
                _VOCAB_READ.append(json.load(fh))
        else:
            _VOCAB_READ.append(None)
    return _VOCAB_READ[0]


def __getattr__(name):
    """gen3_features.VOCAB, the default vocabulary, read when it is first asked for (default_vocab)."""
    if name == "VOCAB":
        return default_vocab()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# A value a link carries that looks like personal data: an email address, or a phone number of 10 to 15 digits with up
# to three of " ().-" between two digits ("(202) 555-0123", "+1 (202) 555-0123", "202 - 555 - 0123": a hyphen with a
# space either side, three, passed where two were taken (CodeRabbit #321, round 48)), also percent-encoded, once or more
# ("traveler%40example.org", "%2B12025550123", "traveler%2540example.org": the escapes are decoded until none is left).
# A longer run of digits, such as an ad platform's 18-digit campaign id, is none. Such a value is never a feature's
# level: the source becomes missing, and a landing path or campaign "other" even when a list names it, so neither the
# lists the models carry (build_vocab.py, train_final.py) nor what the page keeps or sends (gen3_tracker.js keptEntry,
# scoringStatic) holds one (CodeRabbit #321). gen3_tracker.js looksPersonal() is the same rule. An address whose domain
# is not in ASCII is one too ("traveler@example.рф", its last label percent-encoded as UTF-8 in a link): the escapes of
# bytes past ASCII are read as UTF-8, a run of them at a time, and the last label of the domain is two or more ASCII
# letters or characters past ASCII (CodeRabbit #321). A run that is no UTF-8 leaves the value unread, and it is taken as
# personal data: such a run kept the valid escapes of an address's domain beside it escaped too, and the address
# passed (CodeRabbit #321); none of the vocabulary's values, nor of the parity sample's, has an escape past ASCII. The
# address's own part before the "@" takes any character but a space and "@": "?", "/", "=", "&" and "#" are characters
# of an address (RFC 5322), not a link's separators, in a value read out of its link already, so "ops?@example.org" is
# one (CodeRabbit #321). A phone number's digits can be split by a no-break space, a figure space, a thin space or a
# narrow no-break space as by a space, which a link can carry escaped ("202%C2%A0555-0123") (CodeRabbit #321). A number
# with an extension after it, "x42", "ext. 42" or "extension 42" in any case, is one too, where the letter after its
# digits kept it out and the page stored it (CodeRabbit #321); a run of digits a word goes on from is still none. An
# address whose domain is an IP address in brackets ("traveler@[192.0.2.1]", "ops@[IPv6:2001:db8::1]", RFC 5321) is
# one too, where its domain had no letters to end it and the page stored it (CodeRabbit #321).
_ASCII_ESCAPE = re.compile(r"%([0-7][0-9A-Fa-f])")
_UTF8_ESCAPES = re.compile(r"(?:%[89A-Fa-f][0-9A-Fa-f])+")
_EMAIL = re.compile(r"[^ \t\r\n@]+@(?:[^ \t\r\n@/?&=#]+\.(?:[A-Za-z]|[^\x00-\x7F]){2,}"
                    r"|\[(?:[0-9]{1,3}(?:\.[0-9]{1,3}){3}|[Ii][Pp][Vv]6:[0-9A-Fa-f:.]+)\])")
_PHONE = re.compile(r"(?:^|[^0-9A-Za-z])\+?[0-9](?:[ ().-]{0,3}[0-9]){9,14}"
                    r"(?=(?:[ .]{0,2}(?:[xX]|[eE][xX][tT](?:[eE][nN][sS][iI][oO][nN])?)[ .:]{0,2}[0-9]{1,6})?"
                    r"(?![0-9A-Za-z]))")
_SPACES_OF_DIGITS = re.compile("[\u00a0\u2007\u2009\u202f]")


def looks_personal(value) -> bool:
    text = str(value or "")
    while True:   # each pass that decodes an escape shortens the text, so this ends (CodeRabbit #321)
        decoded = _ASCII_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
        if decoded == text:
            break
        text = decoded
    text = _utf8_runs(text)
    if text is None:   # a run that is no UTF-8: the value cannot be screened (CodeRabbit #321)
        return True
    # an email address is looked for as decoded, since it can hold a "+" ("ops+@example.org"); a phone number with each
    # "+" read as the space a link writes ("(202)+555-0123") (CodeRabbit #321), and each space of digits as a space
    return bool(_EMAIL.search(text) or _PHONE.search(_SPACES_OF_DIGITS.sub(" ", text.replace("+", " "))))


def _utf8_runs(text: str):
    """`text` with each run of escapes of bytes past ASCII read as UTF-8; None when one is no UTF-8 (gen3_tracker.js reads
    them with decodeURIComponent, which refuses the same runs)."""
    out, last = [], 0
    for m in _UTF8_ESCAPES.finditer(text):
        try:
            out += [text[last:m.start()], bytes.fromhex(m.group(0).replace("%", "")).decode("utf-8")]
        except UnicodeDecodeError:   # noqa: silent — a run that is no UTF-8: None, the caller's answer for it
            return None
        last = m.end()
    return "".join(out) + text[last:]


def listed(value: str, values, cut: int) -> bool:
    """Whether a landing path or campaign is the level a list names: listed, no personal data (looks_personal) and
    shorter than its cut (CAMPAIGN_CUT, PATH_CUT). gen3_tracker.js listed() is the same."""
    return value in values and not looks_personal(value) and len(value) < cut


# The lists a vocabulary holds for the features (build_vocab.py): each a list of strings. A file without one of them
# would stop a run on its first frame, after it had made its output folder (CodeRabbit #321).
VOCAB_LISTS = ("dyn_codes", "landing_top", "campaign_top")


def vocab_problems(vocab) -> list:
    """What keeps `vocab` from being read by the features: [] when it can be."""
    if not isinstance(vocab, dict):
        return ["it is no JSON object"]
    return [f"{k} is {'missing' if k not in vocab else 'no list of strings'}" for k in VOCAB_LISTS
            if not (isinstance(vocab.get(k), list) and all(isinstance(x, str) for x in vocab[k]))]


def landing_group(path: str) -> str:
    if path == "/compare/kayak":
        return "/compare/kayak"
    if path.startswith("/business-class-flights/"):
        return "city pages"
    if path.startswith("/lp/"):
        return "/lp/*"
    if path.startswith("/flight/"):
        return "/flight/*"
    if path == "/":
        return "home /"
    return "other"


# --------------------------------------------------------------------------- features
@dataclass
class VisitStatic:
    """What is known when the visit starts. Field names follow full_visits.csv.gz."""
    start_unix: float
    utm_source: str = ""
    utm_campaign: str = ""
    landing_path: str = ""
    site: str = "main"
    device: str = ""
    os: str = ""
    browser: str = ""
    viewport_width: float | None = None
    country: str = ""
    channel_type: str = ""
    has_gclid: int = 0
    has_msclkid: int = 0


@dataclass
class VisitorHistory:
    """The same visitor's earlier visits, counted from the start of the history window."""
    visit_no: int = 1                 # this visit's number, 1 for a first visit
    prior_contact: int = 0            # 1 if an earlier visit left a contact before this visit started
    prev_gap_h: float | None = None   # hours since the previous visit started


def visitor_histories(rows) -> dict:
    """Each visit's history, VisitorHistory's fields by visit_key, from the export's rows (start_unix, visitor_key,
    t_first_contact_s): the same visitor's visits that started before it. The export writes a visit's start in whole
    seconds, so of a visitor's visits that start in the same second none is before another: each gets the history of
    the seconds before, whatever the order of the rows (on 27b6a7f the later of two visits in one second could count
    the earlier as before it, or the other way round, by the order the rows came in) (CodeRabbit #321). Kept per
    visitor as the number of visits, the last start and the earliest contact, so a visitor's visits cost one step each
    (on 27b6a7f each looked at every earlier one, the square of their number) (CodeRabbit #321); a contact made at the
    visit's start is no prior contact, the comparison strict as before. train.py, train_final.py and
    tests/make_fixtures.py build the history with it. The export gives the start in whole seconds and the first contact
    to 0.1 s, so prior_contact is exact to about a second: a contact made up to a second after a later visit began can
    count as before it. Only the full model reads it; exact times need a new export (README, Open decisions)
    (CodeRabbit #321)."""
    by_second = sorted(rows, key=lambda r: int(r["start_unix"]))
    seen = {}   # visitor -> (visits, last start, earliest contact)
    out = {}
    i = 0
    while i < len(by_second):
        st = int(by_second[i]["start_unix"])
        j = i
        while j < len(by_second) and int(by_second[j]["start_unix"]) == st:
            j += 1
        group = by_second[i:j]
        for r in group:
            n, last, first_contact = seen.get(r["visitor_key"], (0, None, None))
            out[r["visit_key"]] = {"visit_no": n + 1,
                                   "prior_contact": int(first_contact is not None and first_contact < st),
                                   "prev_gap_h": (st - last) / 3600 if last is not None else None}
        for r in group:
            n, last, first_contact = seen.get(r["visitor_key"], (0, None, None))
            contact = st + float(r["t_first_contact_s"]) if r["t_first_contact_s"] != "" else None
            if contact is not None and (first_contact is None or contact < first_contact):
                first_contact = contact
            seen[r["visitor_key"]] = (n + 1, st, first_contact)
        i = j
    return out


# The IP country as PostHog writes it ($geoip_country_code, read by the export): two capital letters. is_us compares
# it as it is, so " US " or "us" would score a US visit as another country's without a word: any other spelling is
# refused, by training (train.py, train_final.py) and by scoring (onnx/gen3_onnx.py) alike, which differ only in how
# they say the IP gave none: the export's blank, the scorer's "unknown" (CodeRabbit #321).
def country_written(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Z]{2}", value) is not None


def odd_countries(rows) -> list:
    """The countries of export rows written neither as two capital letters nor blank: training stops on any."""
    return sorted({r["country"] for r in rows if r["country"] and not country_written(r["country"])})


# The export's four contact flags, each 0 or 1: a visit's label is whether any is 1.
CONTACT_FLAGS = ("y_form_sent", "y_partial_email", "y_chat_contact", "y_contact_click")
# The columns of the export each reader reads (export_problem's `needed`), all written by
# sql/full_visits_browser_clock.sql: one missing stopped the reader with a KeyError at the row that read it, visitor_key
# in visitor_histories among them, with not a word of the export (CodeRabbit #321). bot_rule is bot_rule_problem's.
FEATURE_COLUMNS = ("visit_key", "visitor_key", "start_unix", "sequence_from_start", "t_first_contact_s", "utm_source",
                   "utm_campaign", "landing_path", "site", "device", "os", "browser", "viewport_width", "country",
                   "channel_type", "has_gclid", "has_msclkid")   # tests/make_fixtures.py
TRAIN_COLUMNS = FEATURE_COLUMNS + ("t_exit_s",) + CONTACT_FLAGS   # train.py, train_final.py
VOCAB_COLUMNS = ("start_unix", "sequence_from_start", "landing_path", "utm_campaign")   # build_vocab.py


def bot_rule_problem(fieldnames, rows) -> str | None:
    """Why the bot filter of an export cannot be trusted for training, or None. The browser-clock export has no bot_rule
    column: bot_rules.py adds it, blank for a visit of a person and the name of a rule for one of a robot: the export's
    single-visit rules, which bot_rule_codes repeats for the page (its first six), and `swarm`, a rule across the visits
    of an hour that only bot_rules.py has. bot_rules.py is not in this repository (gen3/README.md, Going live). An
    export without the column stopped every reader at its first row with a KeyError (build_vocab.py, train.py,
    train_final.py, tests/make_fixtures.py); one whose column is blank on every row, which no export the rules ran on
    is, would train on the robots too (CodeRabbit #321)."""
    if "bot_rule" not in (fieldnames or ()):
        return ("the export has no bot_rule column: add it with bot_rules.py, which is not in this repository "
                "(gen3/README.md, Going live)")
    if rows and not any(r["bot_rule"] for r in rows):
        return ("no visit of the export is flagged as a robot (bot_rule is blank on every row): a column of blanks is no "
                "bot filter; add it with bot_rules.py (gen3/README.md, Going live)")
    return None


def export_problem(fieldnames, rows, needed=()) -> str | None:
    """Why an export cannot be read for training, or None: what every reader of it checks before it uses a row
    (build_vocab.py, train.py, train_final.py, tests/make_fixtures.py). A column named twice in the header, whose first
    cells csv.DictReader drops for the last one's: a y_chat_contact of 1 read as a second column's 0 trained a visit
    with a contact as one without (CodeRabbit #321); a row with fewer cells than the header, whose missing ones
    DictReader reads as None: a bot_rule of None is neither a person's blank nor a robot's rule, and the filter left the
    visit out without a word (CodeRabbit #321); or one with more cells than the header names. Then a visit named by two
    rows (visit_key): visitor_histories keeps one history per visit, the last row's, and the cases of both rows read it
    (CodeRabbit #321); two visits of one visitor are two keys. Then the times a reader takes as numbers of seconds
    (finite_text): t_exit_s, which the export always writes, and t_first_contact_s, blank for no contact: an exit of
    "inf" put a visit whose last event came at 8 s in the frame at 15 s, and a contact of "nan" became a visitor's
    earliest, which no later contact replaced, so a later visit lost its prior contact (CodeRabbit #321). Then the bot
    filter (bot_rule_problem). Last the columns of `needed`, those the reader reads (TRAIN_COLUMNS and the like): an
    export without visitor_key passed, and the trainer stopped with a KeyError in visitor_histories (CodeRabbit #321).
    An empty t_first_contact_s stays a visit with no contact. Then start_unix, a whole number as int() reads it
    (whole_text): a blank one stopped the trainers in their sort, with a traceback (CodeRabbit #321, round 46)."""
    names = list(fieldnames or ())
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        return f"the export names {', '.join(twice)} more than once in its header: a reader keeps the last one's cells"
    for i, r in enumerate(rows, 1):
        if None in r:   # DictReader's key for the cells past the header's
            return f"row {i} after the header has more cells than the header names"
        if any(v is None for v in r.values()):   # its value for a cell the row lacks
            return f"row {i} after the header has fewer cells than the header names"
    if "visit_key" in names:
        first = {}
        for i, r in enumerate(rows, 1):
            if r["visit_key"] in first:   # the value is not written out: an export's keys stay in the export
                return (f"row {i} after the header names the visit row {first[r['visit_key']]} names (visit_key): one "
                        f"visit's history would be one of its rows'")
            first[r["visit_key"]] = i
    for col, blank_ok in (("t_exit_s", False), ("t_first_contact_s", True)):
        if col in names:
            for i, r in enumerate(rows, 1):
                if not (blank_ok and r[col] == "") and not finite_text(r[col]):
                    return f"row {i} after the header has {col} {r[col][:20]!r}, no finite number of seconds"
    # ... and the start, which every reader takes as int() reads it, to sort the visits and find their splits: a blank
    # start_unix stopped the trainers with a ValueError in the sort, a traceback where the other times have this
    # message (CodeRabbit #321, round 46)
    if "start_unix" in names:
        for i, r in enumerate(rows, 1):
            if not whole_text(r["start_unix"]):
                return f"row {i} after the header has start_unix {r['start_unix'][:20]!r}, no whole number of seconds"
    problem = bot_rule_problem(fieldnames, rows)
    if problem:
        return problem
    missing = [c for c in needed if c not in names]
    if missing:
        return (f"the export has no {', '.join(missing)} column{'s' if len(missing) > 1 else ''}, which this reader "
                "reads: export it with sql/full_visits_browser_clock.sql")
    return None


def finite_text(value) -> bool:
    """Whether `value`, a cell of the export, is a finite number as float() reads it: not blank, "inf" or "nan"."""
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):   # noqa: silent — a cell that is no number is the answer, False
        return False


def whole_text(value) -> bool:
    """Whether `value`, a cell of the export, is a whole number as int() reads it, as every reader reads start_unix:
    not blank, "1.5" or "x" (CodeRabbit #321, round 46)."""
    try:
        int(value)
    except (TypeError, ValueError):   # noqa: silent — a cell that is no whole number is the answer, False
        return False
    return True


def odd_labels(rows) -> list:
    """The contact flags of export rows written as anything but 0 or 1, as "flag=value": training stops on any before
    it takes its output folder (train.py, train_final.py). A flag of 2 would pass the check that each split has both
    labels, by the sum, and stop the run in the AUC, which takes two labels only, after the folder was taken
    (CodeRabbit #321)."""
    return sorted({f"{c}={r.get(c)!r}" for r in rows for c in CONTACT_FLAGS if r.get(c) not in ("0", "1")})


# What the page keeps and sends in place of a source that looks like personal data (gen3_tracker.js keptEntry,
# scoringStatic): a missing source, as that one is. No URL holds a "#" there, so the export never has it.
UNLISTED = "#unlisted"
# ... and of a landing path, by the path's group (gen3_tracker.js GROUP_PATH, the same): the features read it as the
# path itself, its group the same (landing_group) and 'other' for landing_top
GROUP_PATH = {"/compare/kayak": "/compare/kayak", "city pages": "/business-class-flights/#unlisted",
              "/lp/*": "/lp/#unlisted", "/flight/*": "/flight/#unlisted", "home /": "/", "other": "/#unlisted"}


def screened_entry(static: dict) -> dict:
    """`static` with each entry field that looks like personal data in the stand-in the page keeps for it
    (gen3_tracker.js keptEntry): UNLISTED for the source and the campaign, the group's stand-in for the landing path
    (GROUP_PATH). The features read each as they read the value itself, so a case written with the stand-ins checks the
    same features; tests/make_fixtures.py writes the export's cases so, and no personal value of the export is copied
    into a fixture (CodeRabbit #321). So is a campaign or a path as long as the export's cut, or longer: the export
    holds only its first characters, which can end in part of an address the rule no longer sees ("traveler%40example"
    without its ".org"), and its features are those of the stand-in, a value at its cut being no level (listed); a
    shorter one is kept as it is (CodeRabbit #321)."""
    out = dict(static)
    for k in ("utm_source", "utm_campaign"):
        if looks_personal(out.get(k)):
            out[k] = UNLISTED
    if len(out.get("utm_campaign") or "") >= CAMPAIGN_CUT:
        out["utm_campaign"] = UNLISTED
    path = out.get("landing_path")
    if looks_personal(path) or len(path or "") >= PATH_CUT:
        out["landing_path"] = GROUP_PATH[landing_group(path)]
    return out


# The one grammar a string is read as a number by, in the static fields here and in the ONNX adapters (gen3_onnx.py
# imports it; gen3_tracker.js and gen3_onnx.js hold the same as DECIMAL): a decimal number in ASCII digits, with ASCII
# spaces, tabs and line ends around it ("390", " 390 ", "-0.5", "1e3"). float() alone also reads "3_90", "inf" and other
# scripts' digits, Number() in JavaScript "0x186" and "Infinity": the two would give the model different inputs for one
# visit (onnx/tests/number_strings.json, both runners) (CodeRabbit #321).
DECIMAL_RE = re.compile(r"[ \t\n\r\f\v]*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[ \t\n\r\f\v]*")


def width_number(v) -> float:
    """The viewport width of the static fields as a number: a number as it is (a bool as 0 or 1), a string only in the
    one grammar (DECIMAL_RE), anything else NaN, as gen3_tracker.js staticFeatures reads it. float() alone read "3_90"
    as 390 where the JavaScript scorer had none, and stopped on "0x186", which Number() read as 390 (CodeRabbit #321)."""
    if isinstance(v, str):
        return float(v) if DECIMAL_RE.fullmatch(v) else math.nan
    if isinstance(v, numbers.Real):
        try:
            return float(v)
        except OverflowError:   # an int too large for a float: no width, as one float32 cannot hold (gen3_onnx.py)
            return math.nan
    return math.nan


NO_NUMBER = ("", "\\N", "null", "NULL")   # how an export file can write a missing number (ClickHouse, HogQL)
# the largest number a float32 holds: the ONNX adapters read one beyond it as missing (gen3_onnx.py, gen3_onnx.js)
FLOAT32_MAX = 3.4028234663852886e38


def export_width(text: str) -> float | None:
    """A viewport width as an export file writes it (full_visits*.csv.gz, the parity files), as training and the
    fixtures take it: None for a missing number (NO_NUMBER), and for one a float32 cannot hold (beyond FLOAT32_MAX, as
    "1e39", or not finite, as "1e400", which overflows to inf, or "nan"), which the ONNX adapters read as missing (NaN)
    when they score, so a model is trained on what scoring gives it and no fixture holds a number JSON cannot write; the
    number otherwise, in whole pixels, cut toward zero, as scoring reads the same capture (Visit.static,
    gen3_tracker.js staticOf): "390.5" is 390 in training as in scoring; read whole, a fraction gave the model a width
    scoring never sends (CodeRabbit #321). Anything else float() cannot read stops the run, a column the export does
    not write so (CodeRabbit #321)."""
    if text in NO_NUMBER:
        return None
    x = float(text)
    return float(math.trunc(x)) if abs(x) <= FLOAT32_MAX else None


def static_features(s: VisitStatic, vocab: Mapping | None = None) -> dict:
    vocab = vocab or default_vocab()
    src = s.utm_source.strip().lower() or "(none)"
    when = datetime.fromtimestamp(s.start_unix, tz=timezone.utc).astimezone(US_EASTERN)
    return {
        "src": math.nan if looks_personal(src) or src == UNLISTED else src,
        "device": s.device, "os": s.os, "browser": s.browser, "site": s.site,
        "landing": landing_group(s.landing_path),
        "landing_top": s.landing_path if listed(s.landing_path, vocab["landing_top"], PATH_CUT) else "other",
        "campaign_top": s.utm_campaign if listed(s.utm_campaign, vocab["campaign_top"], CAMPAIGN_CUT) else "other",
        "channel_type": s.channel_type,
        "viewport_width": width_number(s.viewport_width),
        "is_us": int(s.country == "US"),
        "hour_et": when.hour,
        "dow": when.weekday(),
        "has_gclid": int(s.has_gclid), "has_msclkid": int(s.has_msclkid),
    }


def history_features(h: VisitorHistory) -> dict:
    return {"visit_no": h.visit_no, "prior_contact": h.prior_contact,
            "prev_gap_h": h.prev_gap_h if h.prev_gap_h is not None else math.nan}


def dynamic_features(tokens: Sequence[tuple[str, float]], t: float, vocab: Mapping | None = None) -> dict:
    """Counts of each frozen code and activity measures over the codes seen by second t, the contact codes left out:
    they are the labels, never features (event_codes.md). A visit is scored and trained on only while it has none by t
    (eligible_at, in_training_frame), so this changes no model's input; a direct call with one no longer counts it as
    activity either (gen3_tracker.js dynamicFeatures, the same) (CodeRabbit #321)."""
    vocab = vocab or default_vocab()
    seen = [(c, x) for c, x in tokens if x <= t and c not in OUTCOME_CODES]
    f = {f"n_{c}": 0 for c in vocab["dyn_codes"]}
    for c, _ in seen:
        k = f"n_{c}"
        if k in f:
            f[k] += 1
    f["n_tok"] = len(seen)
    f["n_distinct"] = len({c for c, _ in seen})
    f["t_since_last"] = (t - max(x for _, x in seen)) if seen else t   # the latest code, whatever the order given
    f["n_last10"] = sum(1 for _, x in seen if x > t - 10)
    f["reached_cs"] = int(any(c in CONTACT_FIELD_CODES for c, _ in seen))
    f["any_F"] = int(any(c.startswith("F") for c, _ in seen))
    f["any_card"] = int(any(c.startswith("P") for c, _ in seen))
    return f


def features_at(tokens: Sequence[tuple[str, float]], t: float, static: VisitStatic,
                history: VisitorHistory, vocab: Mapping | None = None) -> dict:
    """The full feature vector at second t. Training and live scoring both call this."""
    out = static_features(static, vocab)
    out.update(history_features(history))
    out.update(dynamic_features(tokens, t, vocab))
    return out


def kept_tokens(tokens: Sequence[tuple[str, float]]) -> list[tuple[str, float]]:
    """A sequence as the tracker keeps it (tokens_from_events): its first MAX_TOKENS codes, then only the contact codes,
    so that a sequence given from outside (the scoring service's seq) reaches the features as the tracker's would and as
    the models were trained, the 201st code and on left out, while a later contact still ends eligibility (CodeRabbit
    #321). gen3_tracker.js keptTokens() is the same."""
    return [x for i, x in enumerate(tokens) if i < MAX_TOKENS or x[0] in OUTCOME_CODES]


def eligible_at(tokens: Sequence[tuple[str, float]], t: float) -> bool:
    """A visit is scored at t only if it has no contact yet (no outcome code by t)."""
    return not any(c in OUTCOME_CODES and x <= t for c, x in tokens)


def no_contact_by(tokens: Sequence[tuple[str, float]], t: float, t_first_contact_s: str | float | None) -> bool:
    """No contact by t, in the sequence or in the export's t_first_contact_s (all events, '' when none, 0 a contact at
    the start): an export that kept no code after the 200th (the server-time export, or the browser-clock export of
    10 Dec) loses a later contact from its sequence, and the moments after that contact must still be left out, by
    training and by the feature cases of tests/make_fixtures.py alike (CodeRabbit #321)."""
    if t_first_contact_s not in (None, "") and float(t_first_contact_s) <= t:
        return False
    return eligible_at(tokens, t)


def in_training_frame(tokens: Sequence[tuple[str, float]], t: float, t_exit_s: float,
                      t_first_contact_s: str | float | None) -> bool:
    """A visit is a training row at t when it still sent an event after t and had no contact by t (no_contact_by)."""
    return t_exit_s > t and no_contact_by(tokens, t, t_first_contact_s)


# --------------------------------------------------------------------------- bot rules at visit start
def bot_rule_codes(s: VisitStatic, timezone_name: str, utm_source_raw: str | None = None) -> list[str]:
    """The export's single-visit bot rules (bot_rules.py) plus the three groups found unflagged.

    'swarm' needs other visits of the same hour and is left to a shared counter in the service. The two rules that
    split the afj setup by country need it known, as PostHog writes it (country_written): a live visit has none
    (Visit.static leaves it blank, README Open decisions), nor does "unknown", the scorer's word for an IP that gave
    none. While it is unknown neither applies, so a US visit is never flagged afj_machine for a country no one knows
    (CodeRabbit #321).
    """
    vw = None if s.viewport_width is None else int(s.viewport_width)
    src = (utm_source_raw if utm_source_raw is not None else s.utm_source).strip().lower()
    afj_setup = (vw == 1920 and timezone_name == "America/Los_Angeles" and s.os == "Windows" and s.browser == "Chrome")
    rules = [
        ("afj_source", src == "afjfyfggfe"),
        ("afj_machine", afj_setup and country_written(s.country) and s.country != "US"),
        ("no_client", s.os == "" or s.browser == ""),
        ("mail_scanner", vw == 1024 and timezone_name == "America/Vancouver" and s.os == "Windows" and s.browser == "Microsoft Edge"),
        ("ad_checker", vw == 1024 and timezone_name == "America/Los_Angeles" and s.browser == "Chrome"),
        ("meta_checker", vw == 1050 and timezone_name == "America/Los_Angeles"),
        # found in the v1 analysis, not in the export's rules
        ("afj_us_unpaid", afj_setup and s.country == "US" and src in ("", "newsletter", "email")),
        ("country_cn", s.country == "CN"),
        ("staff_md", s.country == "MD"),
    ]
    return [name for name, hit in rules if hit]
