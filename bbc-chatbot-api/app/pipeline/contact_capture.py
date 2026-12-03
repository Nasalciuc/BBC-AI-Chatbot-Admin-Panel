"""The contact a client gives in the conversation itself.

A chat with no form behind it (the proactive card, the note, the corner
button) collects the name, the email and the phone in the conversation, and
the conversation row is where they land — the request from the widget never
carries them. Every check in the pipeline (the missing fields, the summary,
the CRM gate and its payload) reads the request's `visitor`, so on 16-17 Nov
none of the 13 chats could reach the CRM, even with a name, an email and a
phone in the chat: `with_stored_contact` fills the request's gaps from the row.

Two answers were lost on the way:
- Alex asks "And your name?" and the client answers "Paul Moreau". The
  extractor never takes a name from free text (a fragment like "looking for"
  must never become one), so all six names given that night were lost and the
  callback reply asked for them again.
- Alex asks "would a text or a quick call work better?" and the client answers
  "Text". No channel phrase matched, so the wish was lost and the reply promised
  a call to a client who had said she can't take one.

An answer is read only when Alex (or an operator) has just asked the question,
and only when it has the shape of an answer.
"""

from __future__ import annotations

import re
from typing import Optional

from app.models.chat import VisitorInfo


def with_stored_contact(visitor: Optional[VisitorInfo], stored: Optional[dict]) -> VisitorInfo:
    """The request's contact with its gaps filled from the conversation row.
    What the widget sent wins; the row only fills what it left empty — and
    completes a first name: a form that sent "John" on every turn would
    otherwise write "John" back over the "John Smith" the client gave when
    Alex asked for the last name."""
    visitor = visitor or VisitorInfo()
    row = stored or {}
    fill = {}
    for field, column in (("name", "visitor_name"), ("email", "visitor_email"), ("phone", "visitor_phone")):
        value = row.get(column)
        if not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        sent = (getattr(visitor, field, None) or "").strip()
        if not sent:
            fill[field] = value
        elif field == "name" and _completes(sent, value):
            fill[field] = value
    return visitor.model_copy(update=fill) if fill else visitor


def _completes(first: str, full: str) -> bool:
    """"John Smith" completes "John"; "Johnny" or "Mary Smith" does not."""
    sent, stored = first.split(), full.split()
    return len(sent) == 1 and len(stored) > 1 and stored[0].lower() == sent[0].lower()


def last_question(history: Optional[list]) -> str:
    """The newest message from Alex or an operator: what the client's message
    in this turn answers (this turn's reply does not exist yet). '' when
    there is none."""
    for msg in reversed(history or []):
        if isinstance(msg, dict) and msg.get("role") in ("ai", "agent"):
            return (msg.get("content") or "").strip()
    return ""


# "And your name?", "What's your last name so…?", "What name should they
# address you by?", "your name, so the consultant knows who to address?",
# "the name on the booking?", "What's the best name for your consultant to
# address you by?" (18-19 Nov: four chats asked it so, and the answer was not
# kept: #3361 was asked again). Not "the name of the airline you prefer?".
_NAME_QUESTION_RE = re.compile(
    # "your good name" is how agents in India ask it. Not a rule about the name: "Does your name match your
    # passport, and where are you flying from?" is answered "Boston" (CodeRabbit #282, round 3). The name "spelled
    # out" is still asked for; its spelling, checked, is not (round 4).
    r"\b(?:(?:your(?:\s+(?:good|full|first|last))?|full|first|last|best)\s+name(?!\s+(?:must|should|needs?\b"
    r"|has\s+to|will\b|match|appears?\b|spell(?!ed\s+out\b)))"
    r"|what\s+name|name\s+should|who\s+to\s+address|address\s+you\s+(?:by|as)\b"
    # Skye, 18-21 Nov: "a name to put on the request?", "a name for the file, who should they ask for when they
    # reach out?" — both answered with a name, neither kept.
    r"|\b(?:a|the)\s+name\s+(?:to\s+put|for\s+the|under)\b|who\s+should\s+(?:they|we|i)\s+ask\s+for\b"
    # Skye, 30 days to 29 Nov: 8 of its 91 ways of asking were not read, and #3932 was asked again by the template
    # after answering "A name to go with the booking would help personalize everything, what should I pass
    # along?". Also "Is there a name your consultant should use…?", "What's a good name to put on the request?",
    # "May I have the name this booking should be under?", "…, what should they call you?".
    r"|\b(?:a|the)\s+(?:good\s+|best\s+)?name\s+(?:to\s+(?:put|go\s+with|use|have|pass)"
    r"|(?:i|we|they|you|your\s+consultant|the\s+consultant)\s+(?:should|can|could)\b"
    r"|(?:this|the|your)\s+(?:booking|request|reservation|ticket)\s+should\s+be\s+under\b)"
    # Not "Is there a name on the booking you'd like to change?": its answer may be anything.
    r"|\bis\s+there\s+a\s+name\s+(?:i|we|they|you|your\s+consultant|the\s+consultant|to|for)\b"
    r"|\bwhat\s+should\s+(?:they|we|i|your\s+consultant|the\s+consultant)\s+call\s+you\b(?!\s+(?:about|at|on|back)\b)"
    # "How should I address you?" — not "the address you want the tickets sent to?" (CodeRabbit #271)
    r"|how\s+(?:should|shall|may|can|do|would)\s+(?:i|we|they|your\s+consultant)\s+address\s+you\b"
    r"|name\s+(?:for|on)\s+the\s+(?:booking|reservation|ticket)"
    r"|who\s+(?:am\s+i|i'?m)\s+(?:speaking|chatting)\s+(?:with|to)"
    # Spanish, French, Portuguese (#3325, 18 Nov 2026: "¿Cuál es su nombre?" was not read as the question)
    r"|(?:su|tu)\s+nombre|nombre\s+completo|c[oó]mo\s+(?:se|te)\s+llama"
    r"|(?:votre|ton)\s+nom|nom\s+complet|comment\s+(?:vous\s+vous\s+appelez|tu\s+t'?appelles?)"
    r"|(?:seu|teu)\s+nome|nome\s+completo|como\s+(?:voc[eê]\s+)?se\s+chama)\b",
    re.IGNORECASE,
)
_LAST_NAME_QUESTION_RE = re.compile(r"\b(?:last|family|sur)\s*name\b", re.IGNORECASE)
# "would a text or a quick call work better?", "call or text?", "text or call?"
_CHANNEL_QUESTION_RE = re.compile(
    r"\b(?:text|sms|mensaje|texto|message|mensagem)\b[^?]{0,40}\b(?:call|phone|llamada|appel|liga[cç][aã]o)\b"
    r"|\b(?:call|phone|llamada|appel|liga[cç][aã]o)\b[^?]{0,40}\b(?:text|sms|mensaje|texto|message|mensagem)\b",
    re.IGNORECASE,
)


_QUESTION_SENTENCE_RE = re.compile(r"[^.!?\n]*\?")


def _asked(question: str, pattern: re.Pattern) -> bool:
    """True when one of the message's QUESTIONS matches — not a statement
    next to it: "Thanks, your name is noted. Which dates work?" asks for
    dates, not for a name."""
    return any(pattern.search(s) for s in _QUESTION_SENTENCE_RE.findall(question or ""))


# An agent asks without a question mark (18-25 Nov, 7 chats whose answer was a name and none kept): "Also your
# name please to address you better.", "whats your name", "Could you please advise your name, email and phone
# number", "please your name and contact details", a list with a "Name" line. A request, never a statement: "Thanks,
# your name is noted." asks nothing. Nor a rule about the name: "Please make sure your name matches your passport.
# Where are you flying from?" is answered "Boston" (CodeRabbit #282, round 3); "please type your name exactly as in
# your passport" still asks for it.
_NAME_RULE_BEFORE = r"(?!\b(?:make\s+sure|ensure|check|note|remember|verify|double[\s-]?check|be\s+sure|confirm\s+that)\b)"
_NAME_REQUEST_RE = re.compile(
    r"\b(?:please|pls|kindly|advise|share|provide|give|send|tell|type|write|need|whats|what's|what\s+is"
    r"|help\s+me\s+with|may\s+i\s+(?:have|know|ask|get)|can\s+i\s+(?:have|get|know)|could\s+(?:you|i))\b"
    rf"(?:{_NAME_RULE_BEFORE}[^.!?\n]){{0,40}}?\byour\s+(?:good\s+|full\s+|first\s+)?name\b"
    r"(?!\s+(?:is|was|has|on\s+file|must|should|needs?\b|will\b|match|appears?\b|spell(?!ed\s+out\b)))"
    r"|\byour\s+(?:good\s+|full\s+)?name\s*(?:,\s*)?(?:please|pls|plz)\b"
    r"|^[\s\-*•\d.)]*(?:your\s+)?(?:full\s+)?name\s*:?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
# The agent says their own name and asks for the client's: "My name is Ana, what about yours?".
_OWN_NAME_RE = re.compile(r"\bmy\s+name\s+is\b", re.IGNORECASE)
_AND_YOURS_RE = re.compile(r"\b(?:and|what\s+about|how\s+about)\s+yours\b", re.IGNORECASE)


def asks_for_name(question: str) -> bool:
    q = question or ""
    return (_asked(q, _NAME_QUESTION_RE) or bool(_NAME_REQUEST_RE.search(q))
            or bool(_OWN_NAME_RE.search(q) and _AND_YOURS_RE.search(q)))


def asks_for_last_name(question: str) -> bool:
    return _asked(question, _LAST_NAME_QUESTION_RE)


def asks_for_channel(question: str) -> bool:
    return _asked(question, _CHANNEL_QUESTION_RE)


# Skye's question for the email alone ("What's the best email to send the options to?"), not one that offers a text,
# a call or a number beside it ("by text or by email?"), where the client only picks between them.
_EMAIL_WORD_RE = re.compile(r"\b(?:e-?mail|correo|courriel)\b", re.IGNORECASE)
_PHONE_WORD_RE = re.compile(
    r"\b(?:text|sms|whats\s*app|call|phone|number|mensaje|llamada|t[eé]l[eé]phone|n[uú]mero)\b", re.IGNORECASE
)


def asks_for_email_only(question: str) -> bool:
    """One of the message's questions asks for the email and names no other way to reach the client."""
    return any(
        _EMAIL_WORD_RE.search(s) and not _PHONE_WORD_RE.search(s)
        for s in _QUESTION_SENTENCE_RE.findall(question or "")
    )


# Words that answer something, never a name: "yes", "Text", "Price",
# "Waiting for price", "Email is best", "Sorry .ca", "Next week",
# "Round trip", "Just me".
_NOT_A_NAME = frozenset("""
yes yeah yep no nope ok okay sure fine thanks thank you hi hello hey
text txt sms call phone email mail number price prices fare fares quote
what why how when where who which later now not please sorry waiting wait
business economy first premium class ticket tickets flight flights trip
round one way return nonstop direct seat seats
today tomorrow tonight next week weekend month year morning afternoon evening night
mornings afternoons evenings nights weekends weekdays weekday lunch lunchtime noon
asap soon anytime monday tuesday wednesday thursday friday saturday sunday
january february march july september october november december
just only us we our family wife husband kids adults
flexible any anything whatever none nothing idk unsure
the a an and or my is it its it's i i'm im me
español espanol spanish inglés ingles english francés frances français francais french portugués portugues
português portuguese por favor porfavor gracias merci plaît plait svp obrigado obrigada hola olá bonjour oui
sí non não nao habla hablo parle parlez falo fala mensaje mensajes texto mensagem llamada correo courriel
""".split())
_NAME_INTRO_RE = re.compile(r"^(?:it'?s|its|this\s+is|i'?m|im|i\s+am|my\s+name\s+is|name\s+is|name:)\s+", re.I)
# "Ok John", "Sure, it's Ana", "Hi, Mike", "John, thanks": the courtesy around the name, taken off. What is left must
# be capitalised as typed, or "ok great" would name the client "Great".
_COURTESY_BEFORE_RE = re.compile(
    r"^(?:(?:ok(?:ay)?|sure|yes|yeah|yep|hi|hello|hey|thanks|thank\s+you|of\s+course|certainly)\b[\s,!.:-]*)+", re.I)
_COURTESY_AFTER_RE = re.compile(r"[\s,!.-]+(?:thanks|thank\s+you|thx|please|pls)\W*$", re.I)
_NAME_WORD_RE = re.compile(r"^[^\W\d_](?:[^\W\d_]|['’.-])*$")
# "A." in "John A. Smith": an initial, never the word "a".
_INITIAL_RE = re.compile(r"^[^\W\d_]\.$")


def _straight(text: str) -> str:
    """A phone types ’ (U+2019) by default; the patterns here read '."""
    return (text or "").replace("’", "'").replace("‘", "'")


# A yes on its own, in the languages the summary asks in: "Sim" alone answers, "Sim Lee" is a name
# (CodeRabbit #270: a bare Portuguese "sim" was stored as the client's name).
_A_BARE_YES = frozenset({"sim", "si", "claro", "vale", "certo", "perfeito", "perfecto", "exacto", "isso", "bueno",
                         "parfait", "daccord", "d'accord"})
# A Spanish yes that is also an English first name: a bare yes only while the client writes Spanish
# ("Dale" is a name in an English chat; CodeRabbit #270).
_A_SPANISH_YES_ALSO_A_NAME = frozenset({"dale"})


def name_from_answer(message: str) -> Optional[str]:
    """The name in a reply to "your name?" — one to four words of letters
    ("Paul Moreau", "maribel", "Mary-Ann O'Neil"), None for anything else
    (a channel, a price question, an email, a number, a sentence)."""
    text = _straight(message).strip().strip(".!,;")
    bare = _COURTESY_AFTER_RE.sub("", _COURTESY_BEFORE_RE.sub("", text)).strip().strip(".!,;")
    courteous = bare != text
    text = _NAME_INTRO_RE.sub("", bare).strip().strip(".!,;")
    if not text or len(text) > 60 or "@" in text or any(ch.isdigit() for ch in text):
        return None
    words = text.split()
    if courteous and any(not w[:1].isupper() for w in words):
        return None
    if not 1 <= len(words) <= 4:
        return None
    if len(words) == 1 and words[0].lower() in _A_BARE_YES:
        return None
    if len(words) == 1 and words[0].lower() in _A_SPANISH_YES_ALSO_A_NAME:
        from app.pipeline.language import current_lang

        if current_lang.get() == "es":
            return None
    if any(not _NAME_WORD_RE.match(w) for w in words):
        return None
    if any(w.lower().strip(".'’") in _NOT_A_NAME and not _INITIAL_RE.match(w) for w in words):
        return None
    # A sentence is no name, whatever introduced it: "My name is Ana looking to fly", "It's JFK to LHR", "Ana from
    # Boston" (CodeRabbit #282, round 3). "my name is …" is read again by name_from_intro, which keeps "Ana".
    if any(w.lower().strip(".'’") in _NOT_IN_A_NAME_REPLY for w in words):
        return None
    if sum(ch.isalpha() for ch in text) < 2:
        return None
    # "maribel" → "Maribel"; a name the client capitalised stays as written.
    return " ".join(w[:1].upper() + w[1:] if w.islower() else w for w in words)


# ── The name said another way (the owner, 25 Nov 2026) ──────────────────────────
# In the week to 25 Nov, 155 of 188 chats an agent had carried no name, and 72 of them reached the CRM without
# one: the agents seldom ask, and the answer above is the whole message or nothing. Two more ways a client
# names themselves, read as strictly:
#   - unasked, with a phrase that can mean nothing else: "Hi, my name is Ana Popescu, two of us to Rome".
#     Not "I'm …" or "this is …": too many sentences start so ("I'm looking for…", the extractor's old mistake);
#   - to the name question, beside the contact: "Ana Popescu, ana@example.com" to "your name and e-mail?".
_SELF_INTRO_RE = re.compile(
    r"\b(?:my\s+(?:full\s+|first\s+)?name\s+is|my\s+name's"
    r"|mi\s+nombre\s+es|me\s+llamo|je\s+m'appelle|mon\s+nom\s+est|meu\s+nome\s+[ée]|me\s+chamo|chamo-me)\s+",
    re.IGNORECASE,
)
# Words after "my name is" that no name holds: "my name is on the booking", "…is spelled with a K", "…as in the
# passport". The name ends at one, and a phrase that starts with one names nobody. The sentence that goes on after
# the name ends it too: "My name is Ana looking for flights" is Ana, not "Ana Looking" (CodeRabbit #282, round 3) —
# never a word a name can be ("Will", "Can", "Ming" stay).
_NEVER_IN_A_NAME = frozenset("""
on in at to for of as by under spelled written already still also there here this that same correct wrong
different missing misspelled listed above below with from but y et mas mais pero
looking searching seeking trying wanting planning hoping travelling traveling flying going coming calling writing
texting contacting reaching asking inquiring enquiring booking interested about need needs want wants would
after before until around between during
""".split())
# The same words in a reply meant to be the name alone: it is a sentence. The joining words a full name can hold
# stay out ("Ortega y Gasset", the surname Mas).
_NOT_IN_A_NAME_REPLY = _NEVER_IN_A_NAME - {"y", "et", "mas", "mais", "pero"}
# A name's last word is never one of these: "María José García de" lost its last word to the four-word limit.
_NAME_PARTICLES = frozenset("de da del della di do dos das du la le van von der den ter".split())


def name_from_intro(message: str) -> Optional[str]:
    """The name a client gives unasked: "Hi, my name is Ana Popescu, two of us to Rome" → "Ana Popescu",
    "me llamo maría josé" → "María José". None without such a phrase, or when what follows it has no name's
    shape ("my name is on the booking")."""
    text = _straight(message)
    found = _SELF_INTRO_RE.search(text)
    if not found:
        return None
    words: list[str] = []
    for token in text[found.end():].split():
        word = token.rstrip(",;:!?)\"")
        ends = word != token
        # "Popescu." ends the name; "A." is an initial inside it ("John A. Smith").
        if word.endswith(".") and len(word.rstrip(".")) > 1:
            word, ends = word.rstrip("."), True
        bare = word.lower()
        initial = _INITIAL_RE.match(word) is not None
        if (not word or bare in _NEVER_IN_A_NAME or (not initial and bare.strip(".'") in _NOT_A_NAME)
                or (bare == "e" and words)  # Portuguese "and"; "E." is an initial
                or not _NAME_WORD_RE.match(word)):
            break
        words.append(word)
        if ends or len(words) == 4:
            break
    while words and words[-1].lower() in _NAME_PARTICLES:
        words.pop()
    return name_from_answer(" ".join(words)) if words else None


_EMAIL_IN_TEXT_RE = re.compile(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+")
_NUMBER_RUN_RE = re.compile(r"\+?\d[\d\s().-]{5,}\d")
_DATE_RUN_RE = re.compile(r"^\d{1,4}[./-]\d{1,2}[./-]\d{1,4}$")
# What sits between a name and a contact and is neither: "Ana, email: ana@…, phone +…", "Ana and ana@…".
_CONTACT_GLUE = frozenset("""
and or & y et e email e-mail mail phone tel telephone mobile cell number whatsapp is my name full
""".split())
# The ask to be reached on the contact given beside the name: "Ana Popescu, call me on +40 …", "text me at …, Ana",
# "you can reach me at ana@…". It names nobody, and its "on" or "at" is no sentence (CodeRabbit #293: the name
# beside "call me on" was lost, and the call-back reply asked for it again). Nor do its own words, who is asked and
# how politely: "Could someone call me on …", "Kindly text me at …" (round 4: "Could Someone" was taken as the name).
# A name keeps its comma or stands apart from them: "Will, call me at …" and "Will Smith call me at …" name Will.
# The polite words are taken whole and never given back (`*+`, Python 3.11): nothing after them starts with one.
# The second run comes only after who is asked or "can": two runs side by side split "do do do … x" in every way
# before failing, and 600 of them held the worker for seconds (#301, the sweep of the PR's patterns).
_ASK_POLITE = r"(?:(?:please|pls|plz|kindly|just|do)\s++)*+"
_ASK_WHO = r"(?:you|u|someone|somebody|anyone|anybody|(?:an?|the|your)\s+agent|agent)\s+"
_REACH_ME_RE = re.compile(
    r"\b" + _ASK_POLITE
    + r"(?:(?:(?:you\s+)?(?:can|could|may|will|would|have)\s+(?:" + _ASK_WHO + r")?|" + _ASK_WHO + r")"
    + _ASK_POLITE + r")?"
    + r"(?:call|text|txt|ring|reach|contact|message|e-?mail|whats\s*app)\s+me(?:\s+back)?(?:\s+(?:on|at|via|by))?\b",
    re.IGNORECASE,
)
# Where a message breaks into pieces: a name, a contact, the ask, each its own.
_PIECE_BREAK_RE = re.compile(r"[,;|/\n]+|\s[-–—]\s|^[-–—]\s|\s[-–—]$")
# A contact taken out of the text while the ask beside it is read: it stays inside its piece (a private-use
# character, which no message holds).
_CONTACT_MARK = "\ue000"


def _a_phone(run: str) -> bool:
    """A run of digits that reads as a phone: 7 digits or more, and no date ("2026-12-20")."""
    return sum(ch.isdigit() for ch in run) >= 7 and not _DATE_RUN_RE.match(run.strip())


def _ask_goes_on(text: str) -> bool:
    """Whether the piece that holds the ask to be reached goes on after it with more than a contact: "call me on
    <number> after work" is a sentence, and its tail no name (CodeRabbit #293, round 2: "After Work" was taken as
    the name). Another contact after it, or another ask, is no more: "call me on <number> or email <e-mail>"."""
    for piece in _PIECE_BREAK_RE.split(text):
        ask = _REACH_ME_RE.search(piece)
        if not ask:
            continue
        after = _REACH_ME_RE.sub(" ", piece[ask.end():]).replace(_CONTACT_MARK, " ")
        words = (word.lower().strip(".:!?()\"'") for word in after.split())
        if any(word and word not in _CONTACT_GLUE for word in words):
            return True
    return False


def name_beside_contact(message: str) -> Optional[str]:
    """The name in a message that carries an e-mail or a phone and a name only: "Ana Popescu, ana@example.com",
    "ana@example.com - Ana", "Ana, +40 721 000 000", "Ana, call me on +40 721 000 000" (the ask to be reached on
    it is no text). None when the message has no contact, nothing else, more than one piece of text beside it
    ("Ana, Boston, ana@…": a name and a city read alike), words no name holds ("ana@… to Rome"), more words after
    the ask ("call me on <number> after work"), or a name after the ask not written as one ("… - ana")."""
    text = _straight(message)
    marked = _NUMBER_RUN_RE.sub(lambda m: _CONTACT_MARK if _a_phone(m.group()) else m.group(),
                                _EMAIL_IN_TEXT_RE.sub(_CONTACT_MARK, text))
    if marked == text or _ask_goes_on(marked):
        return None
    # What follows the ask is read apart: mostly when to call ("call me on <number>, after work"), so only a name
    # written as a name counts there, each word capitalised ("text me at <number> - Ana"; CodeRabbit #293, round 3).
    ask = _REACH_ME_RE.search(marked)
    parts = ((marked[:ask.start()], False), (marked[ask.end():], True)) if ask else ((marked, False),)
    pieces: list[tuple[str, bool]] = []
    for part, after_the_ask in parts:
        rest = _REACH_ME_RE.sub(",", part.replace(_CONTACT_MARK, ","))
        for piece in _PIECE_BREAK_RE.split(rest):
            words = piece.replace(":", " ").split()
            if any(w.lower().strip(".") in _NEVER_IN_A_NAME for w in words):
                return None
            kept = [w for w in words if w.lower().strip(".") not in _CONTACT_GLUE]
            if kept:
                pieces.append((" ".join(kept), after_the_ask))
    if len(pieces) != 1:
        return None
    name, after_the_ask = pieces[0]
    if after_the_ask and any(not w[:1].isupper() for w in name.split()):
        return None
    return name_from_answer(name)


# An optional name question left as it is (CONTACT_ONE_CHANNEL: "the first name, as an option"): "skip", "pass",
# "never mind", "I'm good", "anonymous". Each is letters only and short, so name_from_answer takes it for the name
# itself ("Skip", "Never Mind", "Good"). The whole message, never a word inside a name ("Skip Johnson" is a name).
_LEAVES_THE_NAME_RE = re.compile(
    r"^\W*(?:no[,\s]+)?(?:(?:i'?ll|i\s+will|i'?d|i\s+would|let'?s|just)\s+)?"
    r"(?:skip(?:\s+(?:it|that|this))?|pass(?:\s+on\s+(?:it|that|this))?|nah|nvm|never\s*mind"
    r"|(?:it\s+)?(?:doesn'?t|does\s+not)\s+matter|optional|decline|anonymous|private|unnecessary|without|blank"
    r"|go\s+ahead|continue|(?:i'?m|im|all)\s+good|no\s+name|sin\s+nombre)"
    r"(?:[\s,]+(?:thanks|thank\s+you|thx|please|pls))?\W*$",
    re.IGNORECASE,
)


def leaves_the_name(message: str) -> bool:
    """The message leaves an optional name question as it is ("skip", "pass", "never mind", "I'm good"): the client's
    way of saying no, never their name. Also beside the contact given with it ("skip, ana@example.com", "nah
    +1 312 555 0100": CodeRabbit #313, round 2), where name_beside_contact would take the decline for the name. A name
    said as one stays a name: "Skip Johnson, skip@example.com", "my name is Skip, skip@example.com"."""
    text = _straight(message or "")
    if _LEAVES_THE_NAME_RE.match(text):
        return True
    if name_from_intro(text):
        return False
    beside = name_beside_contact(text)
    if not beside:
        return False
    rest = _NUMBER_RUN_RE.sub(lambda m: " " if _a_phone(m.group()) else m.group(), _EMAIL_IN_TEXT_RE.sub(" ", text))
    return bool(_LEAVES_THE_NAME_RE.match(beside) or _LEAVES_THE_NAME_RE.match(rest.strip()))


def name_in_reply(message: str, asked: str) -> Optional[str]:
    """The client's name in this message: the answer to the name question just asked (the whole message, or
    the name beside the contact given with it), or a name given unasked with "my name is …". None otherwise:
    free text never names the client."""
    if asks_for_name(asked):
        answer = name_from_answer(message) or name_beside_contact(message)
        if answer:
            return answer
    return name_from_intro(message)


def could_name(message: str) -> bool:
    """Whether this message could hold a name at all, before anything is read to find out (the question asked,
    the stored name): most messages to an operator are not even looked at twice."""
    return bool(name_from_answer(message) or name_beside_contact(message) or name_from_intro(message))


def full_name(known: Optional[str], answer: str, last_name_asked: bool) -> str:
    """The answer to "your last name?" joins the first name already known."""
    known = (known or "").strip()
    if last_name_asked and known and len(known.split()) == 1 and len(answer.split()) == 1:
        return f"{known} {answer}"
    return answer


def name_to_store(known: Optional[str], answer: Optional[str], last_name_asked: bool) -> Optional[str]:
    """The name this answer gives us, or None when it gives nothing new:
    the first name we lacked; the last name joined to a known first name;
    the full name completing a known first name ("Lena" → "Lena Smith").
    A name already known is never replaced by a different one."""
    if not answer:
        return None
    known = (known or "").strip()
    if not known:
        return answer
    if last_name_asked and len(known.split()) == 1 and len(answer.split()) == 1:
        return full_name(known, answer, last_name_asked)
    if _completes(known, answer):
        return answer
    return None


# Spanish, French and Portuguese too (#3325: "mensaje de texto" read as nothing, so a call task).
_TEXT_ANSWER_RE = re.compile(
    r"\b(?:text(?:ing|s)?|txt|sms|message|whats\s*app|mensajes?|textos?|texte|mensage(?:m|ns)"
    r"|escr[ií]b(?:eme|ame|anme)|[ée]crivez[- ]moi|escreva)\b", re.I)
_CALL_ANSWER_RE = re.compile(
    r"\b(?:call|calls|phone\s+call|ring|llamada|ll[aá]m(?:ame|enme|eme)|llamar|appel(?:ez)?|appeler"
    r"|liga[cç][aã]o|ligar|me\s+liga)\b", re.I)
_EMAIL_ANSWER_RE = re.compile(r"\b(?:e-?mail|correo(?:\s+electr[oó]nico)?|courriel)\b", re.I)
# "I can't always take a call", "no calls", "don't text me, call": a channel
# right after a negation in the same clause is ruled out, not chosen.
_NEGATION_RE = re.compile(
    r"\b(?:can't|cant|cannot|can\s+not|don't|dont|do\s+not|won't|wont|no|never|not"
    r"|pas|ne|n'|não|nao|nunca|jamais|jamás|jamas)\b", re.I)
_CLAUSE_END_RE = re.compile(r"[.?!,;]")


def _chosen(pattern: re.Pattern, text: str) -> bool:
    for m in pattern.finditer(text):
        before = text[max(0, m.start() - 25):m.start()]
        before = _CLAUSE_END_RE.split(before)[-1]
        if not _NEGATION_RE.search(before):
            return True
    return False


def channel_from_answer(message: str) -> Optional[str]:
    """'text', 'email' or 'call' for a reply to "a text or a quick call?":
    "Text", "Text please. I can't always take a call", "Email is best",
    "a call is fine", "don't text me, call". None when the reply chooses no
    channel or more than one."""
    text = _straight(message)
    found = [
        channel
        for channel, pattern in (("text", _TEXT_ANSWER_RE), ("email", _EMAIL_ANSWER_RE), ("call", _CALL_ANSWER_RE))
        if _chosen(pattern, text)
    ]
    return found[0] if len(found) == 1 else None


def _wishes(stored_channel: Optional[str]) -> list[str]:
    return [p.strip() for p in (stored_channel or "").split(",") if p.strip()]


def calls_refused(stored_channel: Optional[str]) -> bool:
    return "no calls" in _wishes(stored_channel)


def callback_channel(message: str, cue: str, stored_channel: Optional[str], call_first: bool = False) -> str:
    """How the client wants to be reached on the number just given:
    'call' when they asked to be called ("call me", the JOSEF case), 'whatsapp'
    when they chose WhatsApp (in this message, or earlier: the button after the
    card), 'text' when they chose texts (in this message, or earlier: "Text",
    "text only", "no calls" — never over an earlier "no texts"), 'email' when
    they had chosen email and the number came with nothing more (#3932: Skye
    said a number could be shared too; the fares still go by email), 'any' when
    they gave a number and said nothing that decides it.

    WhatsApp stays WhatsApp: a client who chose it and then sent a bare number
    was noted "ASKED FOR TEXTS" and told "will text you" (CodeRabbit #270).

    A call wanted first (`call_first`, intent_signals: "preferred is call, but WhatsApp too") is a call: #4002 sent
    her number after it and was noted "ASKED FOR WHATSAPP, NOT CALLS" (1 Dec 2026). What this message says still
    wins."""
    from app.pipeline.entity_extractor import contact_channel_of

    now = channel_from_answer(message)
    whatsapp_now = "whatsapp" in _wishes(contact_channel_of(message))
    if now == "call":
        return now
    if whatsapp_now:
        return "whatsapp"
    if now == "text":
        return now
    # A call wanted first is the order for a bare number, never over an email this message chooses ("Email me
    # instead: … +61 …" was noted as a call, CodeRabbit #305).
    if cue == "words" or (call_first and now != "email"):
        return "call"
    wishes = _wishes(stored_channel)
    if "whatsapp" in wishes:
        return "whatsapp"
    if "no texts" not in wishes and ("text" in wishes or "no calls" in wishes):
        return "text"
    if cue == "number" and "email" in wishes:
        return "email"
    return "any"


TEXT_NUMBER_ASK = "Sure. What mobile number should we text the quote to?"
# The same three replies in the client's language (CodeRabbit #305: a Spanish client was asked in English): the number
# asked, the text promised soon, the text promised for when the team is back.
_TEXT_REPLIES = {
    "en": (TEXT_NUMBER_ASK, "Sure, your consultant will text you soon.",
           "Sure, your consultant will text you first thing when the team is back."),
    "es": ("Claro. ¿A qué número le enviamos la cotización por SMS?",
           "Claro, su consultor le escribirá por SMS en breve.",
           "Claro, su consultor le escribirá por SMS en cuanto vuelva el equipo."),
    "fr": ("Bien sûr. À quel numéro de portable devons-nous envoyer le devis par SMS ?",
           "Bien sûr, votre conseiller vous écrira par SMS très bientôt.",
           "Bien sûr, votre conseiller vous écrira par SMS dès le retour de l'équipe."),
    "pt": ("Claro. Para qual número enviamos a cotação por SMS?",
           "Claro, o seu consultor vai escrever por SMS em breve.",
           "Claro, o seu consultor vai escrever por SMS assim que os consultores voltarem."),
}


def _text_replies() -> tuple[str, str, str]:
    from app.pipeline.language import current_lang

    return _TEXT_REPLIES.get(current_lang.get() or "en", _TEXT_REPLIES["en"])


def text_number_ask() -> str:
    """TEXT_NUMBER_ASK in the client's language (app.pipeline.language.current_lang)."""
    return _text_replies()[0]


def asks_to_be_texted(channel_said: Optional[str]) -> bool:
    """This message asks for the fares by text ("Can you text me", "Only txt me", "text." to "a text or a quick
    call?"): the channel it names (the orchestrator's _channel_said), never a stored one."""
    return "text" in _wishes(channel_said)


def text_asked_reply(channel_said: Optional[str], phone_known: bool, team_in: bool) -> Optional[str]:
    """The reply to a client who asked to be texted where the model handed them to a person and none was free
    (#3884, 28 Nov 2026: "Can you text me" got "Our consultants are offline right now … Anything they should know?"
    and no number was asked; the client left without one). They asked for a text, not for a person: the number is
    asked, or with one on file the text is promised, by the Team line's clock. None when this message asks for no
    text. In the client's language (en, es, fr, pt)."""
    if not asks_to_be_texted(channel_said):
        return None
    ask, soon, when_back = _text_replies()
    if not phone_known:
        return ask
    return soon if team_in else when_back


def channel_after_call_request(stored_channel: Optional[str]) -> Optional[str]:
    """The wishes left once the client asks, now, to be called: "no calls"
    and a wish for texts are withdrawn by it; the rest ("email", "no
    texts", …) stays. None when nothing is left."""
    kept = [w for w in _wishes(stored_channel) if w not in ("no calls", "text")]
    return ", ".join(kept) or None


def with_turn_contact(visitor: VisitorInfo, sent: Optional[VisitorInfo], turn: dict) -> VisitorInfo:
    """`visitor` once this turn's contact is in. A field the widget did not
    send takes the value this turn gave, so a corrected email replaces the
    one the conversation row held; a field the widget sent keeps it."""
    fill = {}
    for field in ("name", "email", "phone"):
        value = turn.get(field)
        if not isinstance(value, str) or not value.strip():
            continue
        if (getattr(sent, field, None) or "").strip():
            continue
        if value.strip() != (getattr(visitor, field, None) or ""):
            fill[field] = value.strip()
    return visitor.model_copy(update=fill) if fill else visitor
