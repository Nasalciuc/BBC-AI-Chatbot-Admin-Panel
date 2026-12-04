"""Answer first: whether this reply may ask for a way to reach the client (#301, the review of the 30 Nov chat).

The chat (30 Nov 2026, Perth to Rhodes in First for three, opened by the card): the client wrote "ai", then "give me
two airlinews to compare", then "no email". Every reply asked for a contact: the email in the answer to the AI
question and in the one to the comparison, a number in the one to the refusal. The client left. The lead had "no
email" saved: the refusal was understood, and the rules let the next ask through all the same.

turn_of() reads one client message, with the words said just before it:

- CONSENT: they asked to receive the fares, a quote or the options, said yes to the offer of an agent's check or
  to a question for the contact, chose a channel ("text me", "email me", "call me") or typed an email address;
- REFUSAL: they turned a channel down ("no email", "don't call me", "I'd rather not give my number", a "no" to a
  question for the contact or to the offer of an agent) and chose no other;
- QUESTION: they asked whether Skye is an AI, or about airlines, cabins, connections, stops or the itinerary, or
  to compare options, or about a price (whether it is good, what it includes, what one saves: asks_about_price);
- None: anything else (a trip detail, a request for the fares such as "how much is it?", a greeting): today's flow,
  unchanged.

for_this_reply() says whether this reply asks for no contact: a QUESTION or a REFUSAL now (answer it, keep helping
in the chat), or a refusal that stands (the newest refusal or consent in the chat is a refusal; with none in view,
the lead keeps a refused channel and no chosen one). It ends at the client's next CONSENT. "No calls" or "no texts"
alone holds only the reply to it: the clients who said no in 3,255 chats were refusing calls, not contact, and a text
(or a call) stays open, as before (#255). The prompt (VISITOR CONTEXT), the templates served when the model cannot
answer, the slot policy's question and the before-you-go read the same answer.

Every pattern reads text the client typed, up to the 2000 characters a message may hold, without two ways to cut a
run of spaces (tests/test_answer_first.py times them).
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

CONSENT, REFUSAL, QUESTION = "consent", "refusal", "question"
# The answers that hold the contact for this reply.
ANSWERED_IN_CHAT = frozenset({QUESTION, REFUSAL})
# The missing-field labels that are a channel (models.lead.get_missing_fields): what a held reply does not ask for.
CHANNEL_FIELDS = frozenset({"email", "phone number"})

_POSITIVE = frozenset({"text", "whatsapp", "email"})
_REFUSED = frozenset({"no email", "no texts", "no calls"})

# "Am I speaking to AI?", "r u a bot", "is this a real person", "¿eres un bot?", "êtes-vous un robot ?", or the
# message "ai" alone (the 30 Nov chat).
_AI_ALONE_RE = re.compile(r"^[\s?¿!.]*a\.?\s?i\.?[\s?!.]*$", re.I)
_AI_QUESTION_RE = re.compile(
    r"\b(?:are|r)\s+(?:you|u)\s+(?:(?:an?|just\s+an?|actually\s+an?|really\s+an?)\s+)?"
    r"(?:ai|a\.i\.|bot|chat\s?bot|robot|human|real\b(?!\s+estate)|person|machine|computer|automated)"
    r"|\b(?:is\s+(?:this|it)|am\s+i\s+(?:talking|speaking|chatting|writing)\s+(?:to|with))\s+(?:(?:an?|the)\s+)?"
    r"(?:ai|a\.i\.|bot|chat\s?bot|robot|real\s+person|human|person|machine|computer|automated)\b"
    r"|\b(?:eres|es\s+usted)\s+(?:(?:un|una)\s+)?(?:bot|robot|humano|persona\s+real|ia)\b"
    r"|\b[êe]tes[- ]vous\s+(?:(?:un|une)\s+)?(?:bot|robot|humain|vraie\s+personne|ia)\b",
    re.I,
)
# Two options side by side: a question by itself ("Emirates vs Qatar", "give me two airlines to compare").
_COMPARE_RE = re.compile(
    r"\bcompar\w*|\bvs\b|\bversus\b|\bwhich\s+(?:one|airline|option|is)\b[^?.!\n]{0,20}?\bbetter\b"
    r"|\bdifference\s+between\b",
    re.I,
)
# What else they may ask about: the airlines ("airlinews" too), the cabin, the way there.
_OPTIONS_TOPIC_RE = re.compile(
    r"\bairlin\w*|\bcarriers?\b|\blay\s?overs?\b|\bstop\s?overs?\b|\bconnections?\b|\bconnecting\s+flights?\b"
    r"|\bnon[\s-]?stops?\b|\bdirect\s+flights?\b|\bstops\b|\bitinerar(?:y|ies)\b|\broutings?\b|\baircraft\b"
    r"|\bplanes?\b|\blie[\s-]?flat\b|\bflat\s+beds?\b|\bsuites?\b|\bwhich\s+cabin\b"
    r"|\baerol[ií]neas?\b|\bescalas?\b|\bvuelos?\s+directos?\b|\bcompagnies?\s+a[ée]riennes?\b|\bescales?\b"
    r"|\bvols?\s+directs?\b",
    re.I,
)
# ...and that they ask it: a question mark, a question word, or "give me / show me / compare".
_ASKING_RE = re.compile(
    r"\?|\b(?:which|what|who|how|is\s+there|are\s+there|do\s+(?:you|they)|does|can\s+(?:you|i|we)"
    r"|could\s+(?:you|i|we)|would\s+(?:you|it)|will\s+(?:it|they|there)|give\s+me|show\s+me|tell\s+me|list|compare"
    r"|recommend|suggest|explain|qu[ée]|cu[aá]l(?:es)?|c[oó]mo|hay|dame|dime|mu[ée]strame|quel(?:le)?s?|comment"
    r"|donnez[- ]moi|montrez[- ]moi)\b",
    re.I,
)

# A question about a price, not for one (Amsterdam and PVD–Madrid, the reviewers' cases, 4 Dec 2026): whether a fare
# is good, what it includes, whether it is per person or the total, why it is lower, what one saves. The client wants
# to understand a price before going on; the reply that went back to the trip's fields lost them. "How much is it?"
# and "what's the price?" ask for the fares, and keep today's flow (#301): the contact is how the fares reach them.
_PRICE_ABOUT_RE = re.compile(
    r"\b(?:good|fair|reasonable|decent|great|competitive|normal|bad)\s+(?:price|deal|fare|rate|offer)s?\b"
    r"|\bworth\s+(?:it|the\s+(?:money|price))\b|\b(?:too|that|so)\s+(?:expensive|cheap|high|low)\b"
    r"|\b(?:include|includes|included|including|inclusive\s+of|with)\s+(?:the\s+|all\s+)?(?:tax(?:es)?|fees"
    r"|surcharges?|bag(?:s|gage)?|luggage|meals?|lounges?|seats?)\b"
    r"|\bper\s+(?:person|pax|passenger|adult|ticket)\b|\b(?:the\s+)?total\s+(?:price|cost|fare|amount)\b"
    r"|\bis\s+(?:that|this|it)\s+(?:the\s+)?total\b"
    # What one saves, said of money ("how much would I save", "the savings"); "can you save my search?" is not.
    r"|\bsavings\b|\bhow\s+much\s+(?:[\w']+\s+){0,3}sav(?:e|es|ing)\b|\b(?:what|any|the|a)\s+saving\b"
    r"|\bsav(?:e|es|ing)\s+(?:(?:me|us|you)\s+)?(?:money|anything|much|(?:up\s+to\s+)?\$?\d"
    r"|on\s+(?:the\s+|this\s+|my\s+)?(?:fares?|tickets?|prices?|flights?))"
    r"|\bcheaper\s+than\b"
    r"|\bwhy\s+(?:is\s+(?:it|this|that|yours?)|are\s+(?:they|yours|these|your\s+fares))\s+(?:so\s+)?"
    r"(?:cheap(?:er)?|lower|expensive|higher|different)\b"
    r"|\b(?:how|why)\s+(?:are|is|do|does|can)\s+(?:you(?:r)?|these|the)\s+(?:fares?|prices?|offers?)?\s*"
    r"(?:cheaper|lower|so\s+low|work)\b|\bprivate\s+fares?\b[^.!\n]*\?"
    r"|\bbuen\s+precio\b|\bincluye\s+(?:los\s+)?impuestos\b|\bbon\s+prix\b|\btaxes\s+comprises\b"
    r"|\bbom\s+pre[cç]o\b",
    re.I,
)
# ...asked: a question mark, a question word, or a yes-no question's opening ("is this a good price").
_PRICE_ASKED_RE = re.compile(r"\?|^\W*(?:is|are|does|do|did|would|should|why|how|was|es|est-ce|est|[ée]|isso)\b",
                             re.I)


def asks_about_price(text: Optional[str]) -> bool:
    """The message asks about a price (whether it is good, what it includes, what one saves), not for the fares."""
    t = (text or "").split(_SYSTEM_SUFFIX, 1)[0].replace("’", "'").strip()
    return bool(t) and bool(_PRICE_ABOUT_RE.search(t)) and bool(_PRICE_ASKED_RE.search(t) or _ASKING_RE.search(t))


# The client pushes on what they asked, in a few words (#4126, 2 Dec: "is this a good price" got an answer and the
# email ask, then "are u sure", then "that not whaat im asking buddy", each answered with something else).
# A complaint about the answer pushes on the question whatever follows it ("that not whaat im asking buddy").
_FOLLOW_UP_RE = re.compile(
    r"^\W*(?:not\s+what\s+i|that'?s\s+not|that\s+not\b|that\s+is\s+not|you\s+didn'?t\s+answer"
    r"|you\s+did\s+not\s+answer|answer\s+(?:my|the)\s+question)",
    re.I,
)
# A push that is a question of its own ("why?", "but is it good or not?") continues the price question only when it
# brings nothing new: every word after its opening is one of these. "Why do I need a visa?" asks something else
# (CodeRabbit #314).
# "really, I want to fly to Madrid on Dec 10" is a new message, not a push (CodeRabbit #314): an opening like this
# counts only with nothing new after it.
_CONTINUE_RE = re.compile(
    r"^\W*(?:but\s+)?(?:why|so|but|how|what|does|is|do|are|r|really|seriously)\b", re.I)
_CONTINUE_WORDS = frozenset(
    "but so why how what does do did is it its it's this that that's those these they them a the or not no yes ok "
    "okay then really sure good bad fair ok great deal price prices fare fares worth cheap cheaper expensive high "
    "higher low lower much mean you u think say said true right wrong one exactly actually just still are r sure "
    "about really seriously".split()
)
_FOLLOW_UP_MAX = 80


_FOLLOW_UP_CHAIN = 3


def _is_push(text: str) -> bool:
    t = (text or "").split(_SYSTEM_SUFFIX, 1)[0].replace("’", "'").strip()
    if not t or len(t) > _FOLLOW_UP_MAX:
        return False
    if _FOLLOW_UP_RE.match(t):
        return True
    # Digits count as words: "really, 12/10/2027" brings a date, not a push (CodeRabbit #314).
    words = re.findall(r"[a-z0-9']+", t.lower())
    return bool(_CONTINUE_RE.match(t)) and bool(words) and all(w in _CONTINUE_WORDS for w in words)


def _price_follow_up(text: str, rows: list[dict]) -> bool:
    """A short push on a question about a price the client asked before it, with nothing but pushes between ("is
    this a good price" → "are u sure" → "that not whaat im asking buddy", #4126): the same question, still open."""
    if not _is_push(text):
        return False
    asked = [_content(m) for m in rows if m.get("role") == "user"]
    for earlier in reversed(asked[-(_FOLLOW_UP_CHAIN + 1):]):
        if asks_about_price(earlier):
            return True
        if not _is_push(earlier):
            return False
    return False


# A price the client typed: "$5,800", "€4.200", "4200 USD", "5k", "900 pounds".
_AMOUNT_RE = re.compile(
    r"[$€£]\s?\d|\b\d[\d,.]*\s?(?:k|usd|eur|gbp|cad|aud|dollars?|euros?|bucks)\b", re.I)
_POUNDS_RE = re.compile(r"\b\d[\d,.]*\s?pounds?\b", re.I)
# "50 pounds" of a bag is a weight (CodeRabbit #314): pounds count as money only in a message about no weight.
_WEIGHT_RE = re.compile(r"\bweigh(?:s|t|ing)?\b|\b(?:bags?|baggage|luggage|suitcases?|lbs?|kgs?|kilos?|heavy)\b",
                        re.I)
_AMOUNT_LOOKBACK = 10


def _has_amount(text: str) -> bool:
    t = (text or "").split(_SYSTEM_SUFFIX, 1)[0]
    return bool(_AMOUNT_RE.search(t)) or (bool(_POUNDS_RE.search(t)) and not _WEIGHT_RE.search(t))


def price_said(history: Optional[list[dict]], message: Optional[str] = None) -> bool:
    """The client already typed the price they saw, in this message or one of their last ones (in the history the
    reply is built from): the reply does not ask it."""
    text, rows = _this_message(history, message)
    theirs = [_content(m) for m in rows if m.get("role") == "user"]
    said = [text] + theirs[-_AMOUNT_LOOKBACK:]
    return any(_has_amount(t) for t in said)


def on_price(history: Optional[list[dict]], message: Optional[str] = None) -> bool:
    """This message asks about a price, or pushes on the one the client asked just before."""
    text, rows = _this_message(history, message)
    return asks_about_price(text) or _price_follow_up(text, rows)


# A contact typed: an email address.
_EMAIL_RE = re.compile(r"[\w.%+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")
# "call me", "give me a call", "llámeme", "appelez-moi". Never after "don't": that is "no calls".
_CALL_ME_RE = re.compile(
    r"\b(?:call|ring|phone)\s+(?:me|us)\b|\bgive\s+(?:me|us)\s+a\s+(?:call|ring)\b|\bll[aá]m(?:e|ame|enme)\b"
    r"|\bappelez[- ]moi\b",
    re.I,
)
# They ask to receive the fares, a quote or the options, or for an agent to check or write.
_WANTS_FARES_RE = re.compile(
    r"\b(?:e-?mail|text)\s+(?:me|us)\b"
    # "send" with what it sends: the fares, a quote, the options, them. "Can you send me two airlines to compare?"
    # asks for an answer here, not for a channel (CodeRabbit #301).
    r"|\b(?:send|share|forward)\s+(?:(?:me|us)\s+)?(?:it|them|those|these"
    r"|(?:(?:the|a|some|your|any|my)\s+)?(?:(?:best|private|cheapest)\s+)?(?:quotes?|fares?|prices?|options|offers?"
    r"|deals?|itinerar(?:y|ies)|details))\b"
    r"|\b(?:get|find)\s+(?:me|us)\s+(?:(?:a|the|some)\s+)?(?:quotes?|fares?|prices?|deals?)\b"
    r"|\b(?:i'?d\s+like|i\s+would\s+like|i\s+want|i\s+need|can\s+i\s+(?:get|have)|could\s+i\s+(?:get|have)"
    r"|please\s+send|i'?ll\s+take)\s+(?:(?:a|the|some|your)\s+)?(?:quotes?|fares?|prices?|offers?|deals?)\b"
    r"|\b(?:quotes?|fares?)\s+please\b"
    r"|\b(?:have|get|let)\s+(?:(?:an?|the|your|my)\s+)?(?:agent|consultant|specialist|someone)\s+(?:to\s+)?"
    r"(?:check|send|contact|call|e-?mail|text|reach|look)\b"
    r"|\b(?:contact|reach)\s+me\b|\bpass\s+(?:it|this|my\s+request)\s+on\b"
    r"|\b(?:env[ií]en|m[aá]nden)me\b|\benv[ií]ame\b|\bm[aá]ndame\b|\bcotizaci[oó]n\b"
    r"|\b(?:envoyez|envoie)[- ]moi\b|\bdevis\b",
    re.I,
)
# "I'd rather not give my email", "I don't want to share my number", "not giving my details".
_DECLINE_RE = re.compile(
    r"\b(?:rather\s+not|prefer\s+not\s+to|(?:don'?t|do\s+not|won'?t|will\s+not|not\s+going\s+to|not\s+gonna)"
    r"(?:\s+want\s+to)?)\s+(?:give|share|leave|provide|send)\s+(?:(?:you|me)\s+)?(?:(?:my|an?|any|the)\s+)?"
    r"(?:e-?mails?|phone|number|contact|details|info)\b"
    r"|\bnot\s+(?:giving|sharing|leaving)\s+(?:you\s+)?(?:(?:my|an?|any)\s+)?(?:e-?mails?|phone|number|contact"
    r"|details|info)\b",
    re.I,
)
_NOT_BEFORE_RE = re.compile(r"\b(?:don'?t|do\s+not|never|not|no|won'?t)\s*$", re.I)
# A short yes or no, read against the question it answers (an offer of an agent, or a question for the contact).
_YES_START_RE = re.compile(
    r"^\W*(?:yes|yeah|yep|yup|ya|sure|ok|okay|please|go\s+ahead|do\s+it|sounds\s+good|absolutely|of\s+course"
    r"|definitely|why\s+not|let'?s\s+do\s+it|s[ií]|claro|oui|d'accord|bien\s+s[uû]r|sim)\b",
    re.I,
)
_NO_START_RE = re.compile(
    r"^\W*(?:no\b(?!\s+(?:problem|worries|rush|doubt))|nope|nah|neither|none|not\s+now|not\s+yet|not\s+really"
    r"|maybe\s+later|i'?ll\s+pass|pass|non\b)",
    re.I,
)
_SHORT_ANSWER = 60
_QUESTION_RE = re.compile(r"[^.!?\n]*\?")
_CONTACT_ASK_RE = re.compile(
    r"\b(?:e-?mail|sms|text|whatsapp|phone|call|reach\s+you|contact|correo|courriel|t[eé]l[eé]phone|n[uú]mero)\b"
    r"|\bnumber\b(?!\s+of\b)",
    re.I,
)
_AGENT_OFFER_RE = re.compile(
    r"\b(?:agent|consultant|specialist|someone|person)\b[^?]*\b(?:fares?|options|quotes?|prices?|deals?)\b",
    re.I,
)
_AIRLINE_ASKED_RE = re.compile(r"\b(?:airlines?|carriers?)\b", re.I)
_SYSTEM_SUFFIX = "\n\n(SYSTEM:"


def _questions(text: Optional[str]) -> list[str]:
    return _QUESTION_RE.findall(text or "")


def _offered_or_asked_contact(before: Optional[str]) -> bool:
    """The words just before ask for a contact or offer an agent's fares: what a short yes or no answers."""
    return any(_CONTACT_ASK_RE.search(q) or _AGENT_OFFER_RE.search(q) for q in _questions(before))


def _said(rx: re.Pattern, text: str) -> bool:
    """`rx` is said in `text`, not right after a "don't" ("please don't call me" is no wish for a call)."""
    return any(not _NOT_BEFORE_RE.search(text[max(0, m.start() - 12):m.start()]) for m in rx.finditer(text))


def _channel_parts(text: str) -> set[str]:
    from app.pipeline.entity_extractor import contact_channel_of

    return {p.strip() for p in (contact_channel_of(text) or "").split(",") if p.strip()}


def asks_if_ai(text: Optional[str], before: Optional[str] = None) -> bool:
    """They ask whether Skye is an AI ("ai" alone counts, except as the answer to a question about the airline:
    there "AI" is Air India)."""
    t = (text or "").split(_SYSTEM_SUFFIX, 1)[0].replace("’", "'")
    if _AI_ALONE_RE.match(t):
        return not any(_AIRLINE_ASKED_RE.search(q) for q in _questions(before))
    return bool(_AI_QUESTION_RE.search(t))


def turn_of(text: Optional[str], before: Optional[str] = None) -> Optional[str]:
    """CONSENT, REFUSAL, QUESTION or None for one client message; `before` is the reply it answers."""
    t = (text or "").split(_SYSTEM_SUFFIX, 1)[0].replace("’", "'").replace("‘", "'").strip()
    if not t:
        return None
    # A number typed is not read here: the lead takes it, and the reply asks for nothing it holds. (The phone finder
    # takes tens of milliseconds on a long run of digits, and the history is read on every reply.)
    if "@" in t and _EMAIL_RE.search(t):
        return CONSENT
    parts = _channel_parts(t)
    if parts & _POSITIVE or _said(_CALL_ME_RE, t) or _said(_WANTS_FARES_RE, t):
        return CONSENT
    short = len(t) <= _SHORT_ANSWER
    answers_an_offer = short and _offered_or_asked_contact(before)
    if answers_an_offer and "?" not in t and _YES_START_RE.match(t):
        return CONSENT
    if parts & _REFUSED or _DECLINE_RE.search(t) or (answers_an_offer and _NO_START_RE.match(t)):
        return REFUSAL
    if asks_if_ai(t, before) or _COMPARE_RE.search(t) or (_OPTIONS_TOPIC_RE.search(t) and _ASKING_RE.search(t)) \
            or asks_about_price(t):
        return QUESTION
    return None


def _refused_without_choice(channel: Optional[str]) -> bool:
    """The lead's wishes turn a channel down (the email, or the phone for calls and texts alike) and choose none."""
    from app.pipeline.entity_extractor import refused_contact_fields

    parts = {p.strip() for p in (channel or "").split(",") if p.strip()}
    return bool(refused_contact_fields(channel)) and not parts & _POSITIVE


def _narrows_the_phone(text: str) -> bool:
    """"No calls" or "no texts" alone: the client keeps the other way to the phone and the email (in 3,255 chats the
    clients who said no were refusing calls, not contact). This reply asks nothing; it does not hold the next ones."""
    if _DECLINE_RE.search(text):
        return False
    refused = _channel_parts(text) & _REFUSED
    return bool(refused) and refused < {"no calls", "no texts"}


def _content(m: dict) -> str:
    return str(m.get("content") or "")


def refusal_stands(history: Iterable[dict], channel: Optional[str] = None) -> bool:
    """The client turned a channel down and has not asked for the fares or chosen a channel since: the newest
    refusal or consent among their messages is a refusal; with none in view, the lead's wishes (`channel`) keep a
    refused channel and no chosen one."""
    latest: Optional[str] = None
    before = ""
    for m in history or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("ai", "assistant", "agent"):
            before = _content(m)
        elif role == "user":
            text = _content(m)
            turn = turn_of(text, before)
            if turn == REFUSAL and _narrows_the_phone(text.replace("’", "'")):
                continue
            if turn in (CONSENT, REFUSAL):
                latest = turn
    if latest is not None:
        return latest == REFUSAL
    return _refused_without_choice(channel)


def _this_message(history: Optional[list[dict]], message: Optional[str]) -> tuple[str, list[dict]]:
    """(the client's message being answered, the history before it). `message` is the orchestrator's _raw_message
    (its system note cut off); without one, the last message of `history` when it is the client's."""
    rows = [m for m in (history or []) if isinstance(m, dict)]
    text = (message or "").split(_SYSTEM_SUFFIX, 1)[0].strip()
    if rows and rows[-1].get("role") == "user" and (not text or _content(rows[-1]).strip() == text):
        text = text or _content(rows[-1])
        rows = rows[:-1]
    return text, rows


def said_now(history: Optional[list[dict]], message: Optional[str] = None) -> str:
    """The client's message this reply answers ('' when there is none)."""
    return _this_message(history, message)[0]


def for_this_reply(
    history: Optional[list[dict]], message: Optional[str] = None, channel: Optional[str] = None,
) -> tuple[Optional[str], bool]:
    """(this message's turn, whether this reply asks for no contact).

    `message` is the client's message being answered (the orchestrator's _raw_message); without one, the last
    message of `history` when it is the client's. `history` may end with that message (the orchestrator saves it
    before it reads the history): it is read once."""
    text, rows = _this_message(history, message)
    before = next((_content(m) for m in reversed(rows) if m.get("role") in ("ai", "assistant", "agent")), "")
    turn = turn_of(text, before)
    if turn is None and _price_follow_up(text, rows):
        # The question about a price is still open: answered here, as it was, never the fields or a channel.
        turn = QUESTION
    if turn == CONSENT:
        return turn, False
    if turn in ANSWERED_IN_CHAT:
        return turn, True
    return turn, refusal_stands(rows, channel)
