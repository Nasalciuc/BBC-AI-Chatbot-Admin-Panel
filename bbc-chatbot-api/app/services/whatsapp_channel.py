"""Skye on WhatsApp, for the CRM (the CRM-chatbot WhatsApp contract, v1 of 14 Dec 2026).

The CRM is the gateway: it receives each WhatsApp message from Twilio, and while the conversation's AI is on it calls
POST /api/channels/whatsapp/inbound from a queued job, signed with the shared chat lead key (settings.crm_chat_api_key)
as the Messenger gateway signs its calls. It waits for the answer (45 s) and sends the replies itself; a 5xx or a
timeout is tried again with the same event_id, which gets the same answer and never a second turn.

A person's WhatsApp thread is an ordinary sales chat: visitor id `wa-<sha256 of the phone>`, metadata.chat_channel
"whatsapp", utm_source "whatsapp", visitor_phone the WhatsApp number from the start (never asked for). Their message
takes the widget's own turn (app.api.chat.chat): the same Skye, tone, languages and rules (no prices, no promises).
What the turn stores for the person is the reply.

What differs from the widget, for this channel only:
- the number is the contact: the lead is ready with route + departure date (travellers, the return and the name asked
  once, else Business and one adult; the e-mail never asked), also at the reminder of a client gone quiet: Skye says
  a short closing line, the chat's lead is marked as sent (no automatic push ever sends it), and the answer carries
  the lead for the CRM to create. Nothing here calls a CRM endpoint;
- a person is wanted (asked for, an angry client, an existing booking, Skye unsure or failing): the answer says
  "handover" and the CRM's queue takes the chat. The chatbot panel's routing never puts an agent on it (an agent
  there could not write to WhatsApp);
- no SMS/e-mail choice card, no summary to confirm.

WHATSAPP_CHANNEL (app.flags, ON by default; off: 503 with X-WhatsApp-Off and the CRM stops forwarding). Nothing here
logs what a person wrote, their phone, a name or an e-mail.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, Field

from app.flags import flag
from app.infra.redis_client import get_redis, redis_failed

logger = logging.getLogger(__name__)

CHANNEL = "whatsapp"
FLAG = "WHATSAPP_CHANNEL"
# A thread goes on in the chat it had while it was written to this lately; older, a new chat starts.
THREAD_DAYS = 7
# The one reminder the CRM may ask for, this long after Skye's message, while the client is quiet.
REMIND_AFTER_S = 1800
MAX_REPLIES = 3
MAX_REPLY_CHARS = 1500
SIGNED_SKEW_S = 300
_SIGNATURE = re.compile(r"sha256=[0-9a-f]{64}")
# An event being answered, then its answer, in Redis: what a call made again with the same event_id gets.
PENDING_S = 120
ANSWERED_S = 2 * 86400
# A call made again while the first is still being answered waits for its answer this long (the CRM's own call
# waits 45 s), then is told to try again (503).
WAIT_S = 30.0
WAIT_STEP_S = 0.25
# The answers this process gave, by event: a call made again gets one even without Redis.
_MEMORY_KEEP = 2000
# The ids of the rows the channel itself stores (a client's message kept without a turn): one per event and part.
ROW_IDS = uuid.UUID("2b7f6a1e-5c3d-4e9a-8f10-7d4c2b9e6a53")

STATES = ("collecting", "lead_ready", "handover", "closed")
# A chat in one of these is the CRM's: further messages get no reply and the same state.
FINAL = ("lead_ready", "handover", "closed")
STATE_KEY = "whatsapp_state"
# Travellers, the return or the name missing once the route and the date are known: Skye's next answer asks (the
# widget's order), once. The turn after, the lead goes with Business and one adult, with or without the name.
EXTRAS_ASKED_KEY = "whatsapp_extras_asked_at"
# The last Skye message a reminder was sent after: one reminder in each quiet time.
REMINDED_KEY = "whatsapp_reminded_after"
SET_BY = "whatsapp-ai"

WHATSAPP_HEALTH: dict[str, int] = {
    "events": 0,             # calls the CRM signed and sent
    "turns": 0,              # messages answered by the chat's turn
    "replies": 0,            # replies given back to the CRM
    "duplicates": 0,         # calls made again, answered with the answer kept
    "still_answering": 0,    # calls made again while the first was being answered, past the wait (503, tried again)
    "turns_failed": 0,       # calls that failed (503): the CRM tries again
    "turns_refused": 0,      # turns the chat refused (blocklist, a limit): no reply
    "bad_signature": 0,      # calls refused: not signed with the shared key
    "unreadable": 0,         # signed calls whose body is not an event (422)
    "off": 0,                # calls while the channel is off (503 X-WhatsApp-Off)
    "lead_ready": 0,         # leads handed to the CRM to create
    "lead_mark_failed": 0,   # of those, the chat's lead not marked as sent (no push sends a WhatsApp chat anyway)
    "handover": 0,           # chats handed to the CRM's people
    "after_end": 0,          # messages for a chat already handed over or with its lead: kept, no reply
    "attachments": 0,        # messages with no text: kept, Skye asks for words
    "reminders": 0,          # reminders said
    "reminders_skipped": 0,  # reminders asked for with nothing to say (the client wrote since, said already)
    "lead_at_reminder": 0,   # of lead_ready: leads sent at the reminder (the trip known, the client quiet after)
    "closed_not_buying": 0,  # chats closed at the reminder: the client said there is no trip ("already booked")
    "replies_cut": 0,        # answers longer than three messages: the rest not sent
    "translated": 0,         # fixed lines put in the client's language by the model
    "state_unsaved": 0,      # a chat's state not written (the next message may take a turn again)
    "no_dedupe": 0,          # events answered with Redis away: a call made again on another process may be answered
    "sweep_skipped": 0,      # WhatsApp chats the abandoned sweep and the orphan backstop left alone
    "push_refused": 0,       # CRM pushes refused for a WhatsApp chat (the CRM creates its lead)
}


def enabled() -> bool:
    from config.settings import settings

    return bool(flag(FLAG, True)) and bool((settings.crm_chat_api_key or "").strip())


def health() -> dict:
    return {**WHATSAPP_HEALTH, "enabled": enabled()}


def is_whatsapp(conv_or_meta: Optional[dict]) -> bool:
    """A WhatsApp chat (a conversation row, or its metadata)."""
    if not isinstance(conv_or_meta, dict):
        return False
    meta = conv_or_meta.get("metadata") if "metadata" in conv_or_meta else conv_or_meta
    return isinstance(meta, dict) and meta.get("chat_channel") == CHANNEL


# ── the call ──────────────────────────────────────────────────────


def _secret() -> bytes:
    from config.settings import settings

    return (settings.crm_chat_api_key or "").strip().encode()


def sign(secret: bytes, unix: int, body: bytes) -> str:
    """The Messenger channel's scheme: "sha256=" + hex(HMAC-SHA256(secret, "<unix>." + raw body))."""
    from app.services.messenger_channel import sign as messenger_sign

    return messenger_sign(secret, unix, body)


def valid_signed(unix_header: Optional[str], signature: Optional[str], body: bytes, *,
                 now: Optional[float] = None) -> bool:
    """A call signed with the shared key, its time within SIGNED_SKEW_S of ours. Only what the CRM sends is read
    (unix seconds, a lower-case hex signature): anything else is refused, never raised."""
    secret = _secret()
    if not secret or not unix_header or not signature:
        return False
    unix_header, signature = unix_header.strip(), signature.strip()
    if not (unix_header.isascii() and unix_header.isdigit() and len(unix_header) <= 12):
        return False
    if not _SIGNATURE.fullmatch(signature):
        return False
    unix = int(unix_header)
    if abs((now if now is not None else time.time()) - unix) > SIGNED_SKEW_S:
        return False
    return hmac.compare_digest(sign(secret, unix, body).encode(), signature.encode())


def visitor_id_for(phone: str) -> str:
    """One WhatsApp number: the chat's visitor id (the number itself is never in it)."""
    return "wa-" + hashlib.sha256(phone.encode()).hexdigest()[:40]


class InboundEvent(BaseModel):
    """One call as the CRM makes it (the CRM-chatbot WhatsApp contract, v1 of 14 Dec 2026)."""
    event_id: str = Field(..., min_length=1, max_length=200)
    kind: Literal["message", "reminder"]
    crm_conversation_id: Optional[int] = None
    phone: str = Field(..., pattern=r"^\+[1-9][0-9]{6,14}$")
    profile_name: Optional[str] = Field(default=None, max_length=200)
    text: Optional[str] = Field(default=None, max_length=20000)
    attachments: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list, max_length=20)
    site: Literal["bbc", "bct"] = "bbc"
    timestamp: int = 0

    def key(self) -> str:
        """What makes a call made again the same event."""
        return hashlib.sha256(self.event_id.encode()).hexdigest()[:40]


class StillAnswering(Exception):
    """The same event is being answered and its answer did not come within WAIT_S: the CRM tries again (503)."""


def _out(replies: list[str], state: str, *, remind: bool = False, lead: Optional[dict] = None,
         support: Optional[dict] = None) -> dict:
    out = {
        "replies": [{"text": t} for t in replies],
        "state": state,
        "remind_after_s": REMIND_AFTER_S if remind and state == "collecting" else None,
        "lead": lead if state == "lead_ready" else None,
    }
    if state == "handover" and support:
        # Contract v2: a Ticketing / CS handover carries the request (support_desk.handover_payload). A sales
        # handover carries no handover_to, as in v1.
        out["handover_to"] = "support"
        out["support"] = support
    return out


# ── what a turn says, and what it decides ─────────────────────────


@dataclass
class _Turn:
    """A WhatsApp turn: the rows it stores for the client, and what it decided (the lead ready, a person wanted)."""
    conversation_id: str
    rows: list[dict] = field(default_factory=list)
    handover: Optional[str] = None
    # The turn's own words already tell the client what happens (support_desk): no handover line after them.
    handover_said: bool = False
    lead_ready: bool = False
    # The WhatsApp number of this turn (support_desk's booking lookup); never logged.
    phone: Optional[str] = None
    # A Ticketing / CS handover: the request for the CRM (contract v2, support_desk.handover_payload).
    support: Optional[dict] = None


_TURN: contextvars.ContextVar[Optional[_Turn]] = contextvars.ContextVar("whatsapp_turn", default=None)


@contextlib.contextmanager
def _collecting(conversation_id: str):
    turn = _Turn(conversation_id)
    token = _TURN.set(turn)
    try:
        yield turn
    finally:
        _TURN.reset(token)


def current_turn(conversation_id: Optional[str] = None) -> Optional[_Turn]:
    """The WhatsApp turn running in this task (of this chat, when one is named), or None."""
    turn = _TURN.get()
    if turn is None or (conversation_id is not None and turn.conversation_id != conversation_id):
        return None
    return turn


def collect(conversation_id: str, role: str, row: Any) -> None:
    """A row stored (conversation_service.add_message): Skye's words in a WhatsApp turn join its replies. Never raises."""
    turn = current_turn(conversation_id)
    if turn is not None and role == "ai" and isinstance(row, dict):
        turn.rows.append(row)


def hand_over(conversation_id: str, reason: str, *, said: bool = False, support: Optional[dict] = None) -> bool:
    """routing.queue_for_person in a WhatsApp turn: the person is wanted, and the CRM's queue takes the chat (the
    answer says handover). The chatbot panel's own line is left alone: an agent there could not write to WhatsApp.
    False outside a WhatsApp turn of this chat (the line as before). `said`: the turn's words already told the client
    (support_desk), so no handover line follows them."""
    turn = current_turn(conversation_id)
    if turn is None:
        return False
    if said:
        turn.handover_said = True
    if support:
        turn.support = support
    if not turn.handover:
        turn.handover = reason
        logger.info(f"[whatsapp] conv {conversation_id}: a person is wanted ({reason})")
    return True


def required_known(lead: Optional[dict], visitor: Any = None) -> bool:
    """Route and departure date: what this channel's lead needs. The number the client writes from is the contact
    (the event carries it); the name and the e-mail go with the lead when the client gave them, and a lead never
    waits for them (18 Dec 2026: #4755, #4762, #4685 and #4664 had the trip and stopped at the e-mail or the name,
    one after Skye said the request was all set)."""
    lead = lead or {}
    return bool(lead.get("origin_code") and lead.get("destination_code") and lead.get("departure_date"))


def _extras_missing(lead: dict, visitor: Any) -> list[str]:
    """What is still asked once, after the route and the date: the travellers, the return, the name (never the
    e-mail or a number: app.models.lead.get_missing_fields, "whatsapp")."""
    from app.models.lead import get_missing_fields

    return get_missing_fields(lead, {
        "visitor_name": getattr(visitor, "name", None),
        "visitor_email": getattr(visitor, "email", None),
        "visitor_phone": getattr(visitor, "phone", None),
        "whatsapp": True,
    })


async def lead_ready_reply(conversation_id: str, lead: Optional[dict], visitor: Any, conv_meta: Optional[dict],
                           lang: Optional[str], message: str = "") -> Optional[str]:
    """The orchestrator's Step 7.5 on a WhatsApp chat: the closing line when its lead is ready, None otherwise (the
    turn's answer goes, as on the widget). Ready: route and departure date, with the travellers, the return and the
    name asked once (the widget's order; the turn's answer asks). Then the chat's lead is marked as sent, so no
    automatic push ever sends it, and the answer says lead_ready (the CRM creates the lead). Never raises."""
    from app.db import supabase as db

    try:
        meta = conv_meta if isinstance(conv_meta, dict) else {}
        if not is_whatsapp(meta) or not required_known(lead, visitor):
            return None
        lead = lead or {}
        if _extras_missing(lead, visitor) and not meta.get(EXTRAS_ASKED_KEY):
            at = datetime.now(timezone.utc).isoformat()
            if not await db.patch_conversation_presence(conversation_id, {EXTRAS_ASKED_KEY: at}):
                logger.warning(f"[whatsapp] conv {conversation_id}: the extras' ask not noted (asked again next turn)")
            meta[EXTRAS_ASKED_KEY] = at
            return None
        text = await _localized("closing", lang, message)
        await _mark_sent(conversation_id, lead)
        turn = current_turn(conversation_id)
        if turn is not None:
            turn.lead_ready = True
        return text
    except Exception as e:
        logger.error(f"[whatsapp] conv {conversation_id}: the lead's readiness not decided: {type(e).__name__}: {e}")
        return None


async def _mark_sent(conversation_id: str, lead: dict) -> None:
    """The chat's lead marked as sent (the CRM creates it from the answer), so no automatic push ever sends it. A mark
    that fails is counted and logged: the sweep and the backstop leave WhatsApp chats alone all the same."""
    from app.db import supabase as db

    if not lead.get("id"):
        WHATSAPP_HEALTH["lead_mark_failed"] += 1
        logger.error(f"[whatsapp] conv {conversation_id}: the lead is ready and has no row to mark")
        return
    marked = await db.mark_lead_created_in_crm(lead["id"], crm_lead_id=None, source="push", set_by=SET_BY)
    if marked is None:
        WHATSAPP_HEALTH["lead_mark_failed"] += 1
        logger.error(f"[whatsapp] conv {conversation_id}: the lead is ready and NOT marked as sent "
                     f"(the sweep and the backstop leave WhatsApp chats alone all the same)")


# ── the words this channel says itself ────────────────────────────


_LINES: dict[str, dict[str, str]] = {
    "closing": {
        "en": "Thank you! An agent will contact you shortly with your quote.",
        "es": "¡Gracias! Un agente se pondrá en contacto con usted en breve con su cotización.",
        "fr": "Merci ! Un agent vous contactera très bientôt avec votre devis.",
        "pt": "Obrigado! Um agente entrará em contato em breve com a sua cotação.",
    },
    "handover": {
        "en": "Thank you. One of our travel specialists will reply to you here shortly.",
        "es": "Gracias. Uno de nuestros especialistas en viajes le responderá aquí en breve.",
        "fr": "Merci. L'un de nos spécialistes voyage vous répondra ici très bientôt.",
        "pt": "Obrigado. Um dos nossos especialistas em viagens responderá aqui em breve.",
    },
    "attachment": {
        "en": "Thanks! I can only read text here. Could you type your question?",
        "es": "¡Gracias! Aquí solo puedo leer texto. ¿Podría escribir su pregunta?",
        "fr": "Merci ! Je ne peux lire que du texte ici. Pourriez-vous écrire votre question ?",
        "pt": "Obrigado! Aqui só consigo ler texto. Poderia escrever a sua pergunta?",
    },
    "remind_trip": {
        "en": "Just checking in: are you still planning this trip? Reply here whenever you're ready and I'll help "
              "you get your quote request to our team.",
        "es": "Solo quería saber: ¿sigue planeando este viaje? Responda aquí cuando quiera y le ayudaré a enviar "
              "su solicitud de cotización a nuestro equipo.",
        "fr": "Je reviens vers vous : préparez-vous toujours ce voyage ? Répondez ici quand vous voulez et je vous "
              "aiderai à transmettre votre demande de devis à notre équipe.",
        "pt": "Só para saber: ainda está a planear esta viagem? Responda aqui quando quiser e ajudo a enviar o seu "
              "pedido de cotação à nossa equipa.",
    },
    "remind_dates": {
        "en": "Just checking in: what dates are you looking at? Flexible dates are fine too, and an agent will "
              "prepare your quote.",
        "es": "Solo quería saber: ¿qué fechas tiene en mente? También sirven fechas flexibles, y un agente preparará "
              "su cotización.",
        "fr": "Je reviens vers vous : quelles dates envisagez-vous ? Des dates flexibles conviennent aussi, et un "
              "agent préparera votre devis.",
        "pt": "Só para saber: que datas tem em mente? Datas flexíveis também servem, e um agente prepara a sua "
              "cotação.",
    },
}
_TRANSLATE_S = 6.0
_TRANSLATE_PROMPT = (
    "You translate one short customer-service message for a business class travel agency (BuyBusinessClass). "
    "Write it in the language of the customer's text. If that text is English, or you cannot tell its language, "
    "return the message unchanged. Keep the meaning exactly: add nothing, no prices, no promises. Plain text only: "
    "reply with the message alone."
)


def _foreign(sample: str) -> bool:
    """The client's words are plainly in a language the fixed lines do not have: letters outside ASCII (an accent,
    another script) in two words or more. Plain-ASCII words are read as English: a translation is never asked for
    "JFK to Paris"."""
    words = re.findall(r"[^\W\d_]+", sample or "")
    return len(words) >= 2 and any(not w.isascii() for w in words)


async def _localized(key: str, lang: Optional[str], sample: str = "") -> str:
    """One of this channel's fixed lines in the client's language (localized)."""
    return await localized(_LINES[key], lang, sample)


async def localized(lines: dict[str, str], lang: Optional[str], sample: str = "") -> str:
    """A fixed line in the client's language: Spanish, French and Portuguese as written in `lines`
    (app.pipeline.language tells them); another language the client plainly writes in, put in it by the model (cost
    logged there); else English. Never raises. Also the Ticketing / CS lines' (app.services.support_desk)."""
    if lang in lines:
        return lines[lang]
    english = lines["en"]
    if not _foreign(sample):
        return english
    try:
        from app.ai.claude import call_haiku

        text, _cost = await asyncio.wait_for(asyncio.to_thread(
            call_haiku, _TRANSLATE_PROMPT,
            f"Customer's text:\n{sample[:400]}\n\nMessage to translate:\n{english}", "whatsapp_line",
        ), timeout=_TRANSLATE_S)
    except Exception as e:
        logger.warning(f"[whatsapp] a fixed line not translated, English sent: {type(e).__name__}: {e}")
        return english
    text = (text or "").strip()
    if not text or len(text) > 3 * len(english):
        return english
    WHATSAPP_HEALTH["translated"] += 1
    return text


# ── a person wanted, before any turn ──────────────────────────────


_ANGRY_RE = re.compile(
    r"\b(ridiculous|unacceptable|terrible|horrible|awful|useless|scam|fraud|complain(?:t)?|furious|angry|"
    r"disgusting|worst|wtf|stupid)\b",
    re.I,
)
# The widget's frustration words include "I just need a quote": on WhatsApp that is how most chats start.
_ASKS_A_QUOTE_RE = re.compile(r"\bi\s+(just\s+)?need\s+a\s+quote\b", re.I)
_EXISTING_BOOKING_RE = re.compile(
    r"\b(my|our)\s+(booking|reservation|e-?tickets?|tickets?|itinerary)\b"
    r"|\b(booking|reservation|confirmation)\s+(ref(erence)?|number|code|no\b|#)"
    r"|\bpnr\b"
    r"|\b(i|we)\s+(have\s+|had\s+|already\s+)*(booked|purchased|bought|paid\s+for)\b"
    r"|\brefund\b"
    r"|\b(cancel|change|reschedule|modify)\s+(my|our)\s+(booking|reservation|flight|ticket)s?\b"
    r"|\b(mi|nuestra)\s+(reserva|boleto|billete)\b|\breembolso\b"
    r"|\b(ma|notre)\s+r[ée]servation\b|\b(mon|notre)\s+billet\b|\bremboursement\b"
    r"|\b(minha|nossa)\s+reserva\b|\b(meu|nosso)\s+bilhete\b",
    re.I,
)


def existing_booking(text: str) -> bool:
    """The client writes about a booking they already have (a reference, a refund, "my booking"): a person's."""
    return bool(_EXISTING_BOOKING_RE.search(text or ""))


async def _wants_a_person(cid: str, text: str, *, booking: bool = True) -> Optional[str]:
    """Why this message goes to a person before Skye answers it: an angry client (the widget's frustration lane,
    without its "I need a quote", and words it has no use for on the site), an existing booking. None: Skye's.
    `booking` False: a booking is not a reason (Ticketing / CS takes it down first: support_desk)."""
    from app.security.behavior import _short_answer, frustration_signal
    from app.services.moderation import detect_bad_words

    if booking and existing_booking(text):
        return "existing booking"
    recent_users: list[str] = []
    if _short_answer(text):
        from app.db import supabase as db

        recent = await db.get_recent_messages(cid, limit=6)
        recent_users = [m.get("content") or "" for m in recent or [] if m.get("role") == "user"][-2:]
    angry = (frustration_signal(text, recent_users) and not _ASKS_A_QUOTE_RE.search(text)) \
        or bool(_ANGRY_RE.search(text))
    try:
        angry = angry or bool(detect_bad_words(text))
    except Exception as e:
        logger.warning(f"[whatsapp] conv {cid}: the bad-words check failed: {type(e).__name__}: {e}")
    return "angry client" if angry else None


# ── handling one call ─────────────────────────────────────────────


_ANSWERS: "OrderedDict[str, dict]" = OrderedDict()
_RUNNING: dict[str, asyncio.Future] = {}
# Each person's events one at a time in this process: [the lock, how many hold or wait for it].
_PERSON: dict[str, list] = {}


@contextlib.asynccontextmanager
async def _one_at_a_time(vid: str):
    slot = _PERSON.setdefault(vid, [asyncio.Lock(), 0])
    slot[1] += 1
    try:
        async with slot[0]:
            yield
    finally:
        slot[1] -= 1
        if not slot[1] and _PERSON.get(vid) is slot:
            del _PERSON[vid]


def _keep_in_memory(key: str, answer: dict) -> None:
    _ANSWERS[key] = answer
    _ANSWERS.move_to_end(key)
    while len(_ANSWERS) > _MEMORY_KEEP:
        _ANSWERS.popitem(last=False)


def _redis_key(key: str) -> str:
    return f"wa:event:{key}"


async def _claim(key: str):
    """("mine", None): this call answers the event; ("answered", answer): answered before; ("pending", None):
    another process answers it now; ("no_redis", None): nothing to ask, answered here (counted)."""
    r = get_redis()
    if r is None:
        WHATSAPP_HEALTH["no_dedupe"] += 1
        return "no_redis", None
    try:
        if await r.set(_redis_key(key), "pending", nx=True, ex=PENDING_S):
            return "mine", None
        held = await r.get(_redis_key(key))
    except Exception as e:
        redis_failed("whatsapp event", e)
        WHATSAPP_HEALTH["no_dedupe"] += 1
        logger.warning(f"[whatsapp] an event's claim not read, answered without it: {type(e).__name__}: {e}")
        return "no_redis", None
    if held is None:
        return ("mine", None) if await _claim_again(key) else ("pending", None)
    if isinstance(held, bytes):
        held = held.decode()
    if held == "pending":
        return "pending", None
    try:
        return "answered", json.loads(held)
    except ValueError as e:
        logger.warning(f"[whatsapp] an event's kept answer is unreadable, answered again: {e}")
        return "no_redis", None


async def _claim_again(key: str) -> bool:
    """The claim let go of between the SET NX and the GET: taken again once."""
    r = get_redis()
    if r is None:
        return False
    try:
        return bool(await r.set(_redis_key(key), "pending", nx=True, ex=PENDING_S))
    except Exception as e:
        redis_failed("whatsapp event", e)
        logger.warning(f"[whatsapp] an event's claim not taken again: {type(e).__name__}: {e}")
        return False


async def _wait_for_answer(key: str) -> dict:
    """The answer another process is giving this event, waited for WAIT_S at most; then StillAnswering."""
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        await asyncio.sleep(WAIT_STEP_S)
        r = get_redis()
        if r is None:
            break
        try:
            held = await r.get(_redis_key(key))
        except Exception as e:
            redis_failed("whatsapp event", e)
            logger.warning(f"[whatsapp] an event's answer not read while waiting: {type(e).__name__}: {e}")
            break
        if held is None:
            break  # let go of (its turn failed): the next call made again answers it
        if isinstance(held, bytes):
            held = held.decode()
        if held != "pending":
            try:
                return json.loads(held)
            except ValueError as e:
                logger.warning(f"[whatsapp] an event's kept answer is unreadable: {e}")
                break
    WHATSAPP_HEALTH["still_answering"] += 1
    raise StillAnswering()


async def _remember(key: str, answer: dict) -> None:
    r = get_redis(even_cooling_down=True)
    if r is None:
        return
    try:
        await r.set(_redis_key(key), json.dumps(answer), ex=ANSWERED_S)
    except Exception as e:
        redis_failed("whatsapp event", e)
        logger.warning(f"[whatsapp] an event's answer not kept in Redis (kept in this process): "
                       f"{type(e).__name__}: {e}")


async def _let_go(key: str) -> None:
    r = get_redis(even_cooling_down=True)
    if r is None:
        return
    try:
        if (await r.get(_redis_key(key))) in ("pending", b"pending"):
            await r.delete(_redis_key(key))
    except Exception as e:
        redis_failed("whatsapp event", e)
        logger.warning(f"[whatsapp] a failed event's claim not let go of (it runs out): {type(e).__name__}: {e}")


async def handle(event: InboundEvent) -> dict:
    """One call: the same answer for the same event_id, whatever the calls made again; one turn for it."""
    WHATSAPP_HEALTH["events"] += 1
    key = event.key()
    kept = _ANSWERS.get(key)
    if kept is not None:
        WHATSAPP_HEALTH["duplicates"] += 1
        return json.loads(json.dumps(kept))
    running = _RUNNING.get(key)
    if running is not None:
        WHATSAPP_HEALTH["duplicates"] += 1
        try:
            return json.loads(json.dumps(await asyncio.wait_for(asyncio.shield(running), timeout=WAIT_S)))
        except asyncio.TimeoutError as e:
            WHATSAPP_HEALTH["still_answering"] += 1
            raise StillAnswering() from e
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    future.add_done_callback(lambda f: f.cancelled() or f.exception())  # waiters read it; never "never retrieved"
    _RUNNING[key] = future
    try:
        how, answer = await _claim(key)
        if how == "answered":
            WHATSAPP_HEALTH["duplicates"] += 1
        elif how == "pending":
            WHATSAPP_HEALTH["duplicates"] += 1
            answer = await _wait_for_answer(key)
        else:
            try:
                answer = await _answer(event)
            except BaseException:
                if how == "mine":
                    await _let_go(key)
                raise
            WHATSAPP_HEALTH["replies"] += len(answer["replies"])
            await _remember(key, answer)
        _keep_in_memory(key, answer)
        future.set_result(answer)
        return json.loads(json.dumps(answer))
    except BaseException as e:
        if not future.done():
            future.set_exception(e if isinstance(e, Exception) else RuntimeError("the event was cancelled"))
        raise
    finally:
        if _RUNNING.get(key) is future:
            del _RUNNING[key]


def _state_of(conv: dict) -> str:
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    state = meta.get(STATE_KEY)
    if state in FINAL:
        return state
    return "collecting"


async def _answer(event: InboundEvent) -> dict:
    vid = visitor_id_for(event.phone)
    async with _one_at_a_time(vid):
        conv = await _thread(vid, event)
        cid = conv["id"]
        meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
        state = _state_of(conv)
        if event.kind == "reminder":
            return await _reminder(cid, meta, state, event.phone)
        text = _text_of(event)
        if state in FINAL:
            # Rule 4: what the client wrote is kept first; the CRM has the chat now.
            await _save_once(event, "user", cid, "user", text)
            WHATSAPP_HEALTH["after_end"] += 1
            lead = await lead_payload(cid, event.phone) if state == "lead_ready" else None
            return _out([], state, lead=lead)
        lang = meta.get("client_lang") if meta.get("client_lang") in ("es", "fr", "pt") else None
        if not (event.text or "").strip():
            await _save_once(event, "user", cid, "user", text)
            line = await _localized("attachment", lang)
            await _save_once(event, "prompt", cid, "ai", line, model_used="template")
            WHATSAPP_HEALTH["attachments"] += 1
            return _out([line], "collecting", remind=True)
        from app.services import support_desk

        # SUPPORT_DESK on: a booking the client already has is taken down for Ticketing / CS in the turn (support_desk),
        # then handed over; off, it goes to a person at once, as before.
        why = await _wants_a_person(cid, text, booking=not support_desk.enabled(whatsapp=True))
        if why:
            await _save_once(event, "user", cid, "user", text)
            # Upset about a booking they have (an intake under way, or booking words now): the handover carries the
            # request, so the CRM treats it as Ticketing / CS's and sends its e-mail. A sales chat: as in v1.
            support = await support_desk.person_handover(cid, meta, text) if support_desk.enabled(whatsapp=True) \
                else None
            return await _hand_over_now(event, cid, lang, text, why, support=support)
        with _collecting(cid) as turn:
            turn.phone = event.phone
            resp, refused = await _turn(cid, vid, text, event)
        if refused is not None:
            await _set_state(cid, refused)
            return _out([], refused)
        if turn.lead_ready:
            await _set_state(cid, "lead_ready", {"status": "completed",
                                                 "closed_at": datetime.now(timezone.utc).isoformat()})
            WHATSAPP_HEALTH["lead_ready"] += 1
            replies = await _replies(turn, resp)
            return _out(replies, "lead_ready", lead=await lead_payload(cid, event.phone))
        resp_type = getattr(resp, "type", None)
        if turn.handover and turn.handover_said:
            await _set_state(cid, "handover")
            WHATSAPP_HEALTH["handover"] += 1
            logger.info(f"[whatsapp] conv {cid}: handed over ({turn.handover})")
            return _out(await _replies(turn, resp), "handover", support=turn.support)
        if turn.handover or resp_type in ("queued", "template_fallback"):
            reason = turn.handover or ("an agent holds the chat" if resp_type == "queued" else "Skye could not answer")
            return await _hand_over_now(event, cid, lang, text, reason)
        return _out(await _replies(turn, resp), "collecting", remind=True)


async def _hand_over_now(event: InboundEvent, cid: str, lang: Optional[str], text: str, why: str,
                         support: Optional[dict] = None) -> dict:
    line = await _localized("handover", lang, text)
    await _save_once(event, "handover", cid, "ai", line, model_used="template")
    await _set_state(cid, "handover")
    WHATSAPP_HEALTH["handover"] += 1
    with_request = ", with the Ticketing / CS request" if support else ""
    logger.info(f"[whatsapp] conv {cid}: handed over ({why}{with_request})")
    return _out([line], "handover", support=support)


async def _set_state(cid: str, state: str, columns: Optional[dict] = None) -> None:
    """The chat's state, kept on it (metadata, merged server-side): a later message reads it. Not kept: counted and
    logged (the next message may take a turn again; the CRM keeps its own state)."""
    from app.db import supabase as db

    saved = await db.patch_conversation_presence(cid, {STATE_KEY: state,
                                                       "whatsapp_state_at": datetime.now(timezone.utc).isoformat()})
    if columns and not await db.update_conversation(cid, columns):
        saved = False
    if not saved:
        WHATSAPP_HEALTH["state_unsaved"] += 1
        logger.error(f"[whatsapp] conv {cid}: the chat's state ({state}) not saved")


def _text_of(event: InboundEvent) -> str:
    text = (event.text or "").strip()
    if text:
        return text
    kinds = {"image": "[photo]", "audio": "[voice message]", "video": "[video]", "document": "[file]",
             "file": "[file]", "location": "[location]", "sticker": "[sticker]", "contacts": "[contact card]"}
    names = [kinds.get(a, "[attachment]") for a in event.attachments]
    return " ".join(dict.fromkeys(names)) or "[empty message]"


def row_id(event: InboundEvent, part: str) -> str:
    return str(uuid.uuid5(ROW_IDS, f"{event.key()}:{part}"))


async def _save_once(event: InboundEvent, part: str, cid: str, role: str, text: str, **kw) -> dict:
    """A row the channel stores itself, once whatever the calls made again (its id is the event's and the part's).
    Not stored: raises, and the CRM tries again."""
    from app.services.conversation_service import add_message

    row = await add_message(cid, role, text, message_id=row_id(event, part), **kw)
    if not row:
        raise RuntimeError(f"the event's {part} row was not saved")
    return row


async def _thread(vid: str, event: InboundEvent) -> dict:
    """The person's chat: their newest one while it was written to in the last THREAD_DAYS (closed or not), else a
    new one (an older one still open is closed first: one open chat per visitor)."""
    from app.db import supabase as db
    from app.models.chat import VisitorInfo
    from app.services.conversation_service import get_or_create_conversation

    latest = await db.latest_conversation_of_visitor(vid)
    if latest is None:
        raise RuntimeError("the person's chat could not be read")
    if latest and _recent(latest):
        return latest
    if latest and latest.get("status") in db.OPEN_STATUSES:
        closed = await db.update_conversation(latest["id"], {"status": "closed",
                                                             "closed_at": datetime.now(timezone.utc).isoformat()})
        if not closed:
            logger.warning(f"[whatsapp] conv {latest['id']}: an old chat not closed: the new message goes on in it")
    meta: dict[str, Any] = {
        "site": event.site, "chat_channel": CHANNEL, "visitor_id": vid, "utm_source": CHANNEL,
        "whatsapp": {"crm_conversation_id": event.crm_conversation_id}, STATE_KEY: "collecting",
    }
    conv = await get_or_create_conversation(None, "sales", VisitorInfo(phone=event.phone), visitor_id=vid,
                                            metadata=meta)
    if not conv or not conv.get("id"):
        raise RuntimeError("the person's chat could not be made")
    return conv


def _recent(conv: dict) -> bool:
    """Written to in the last THREAD_DAYS: the latest of the chat's own change, the person's last message and its
    start."""
    times: list[datetime] = []
    for at in (conv.get("updated_at"), conv.get("last_user_message_at"), conv.get("created_at")):
        if not at:
            continue
        try:
            when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        except ValueError as e:
            logger.warning(f"[whatsapp] conv {conv.get('id')}: a time that is not one ({e}), left out")
            continue
        times.append(when if when.tzinfo else when.replace(tzinfo=timezone.utc))
    return bool(times) and datetime.now(timezone.utc) - max(times) < timedelta(days=THREAD_DAYS)


def _request():
    """The request the chat's turn reads: no address, no browser (the person is on WhatsApp, not the site)."""
    from starlette.requests import Request

    return Request({"type": "http", "method": "POST", "path": "/api/channels/whatsapp/inbound",
                    "headers": [], "query_string": b"", "client": None})


async def _turn(cid: str, vid: str, text: str, event: InboundEvent):
    """The widget's turn for one WhatsApp message: (its answer, None), or (None, the state) for a turn the chat
    refused (a 4xx: blocked, "closed"; a limit, "handover"). One it could not take now (a 5xx) raises: the CRM tries
    again."""
    from fastapi import HTTPException

    from app.api.chat import chat
    from app.models.chat import ChatRequest, VisitorInfo
    from app.security.visitor_token import issue
    from app.services.crm import format_phone_international

    WHATSAPP_HEALTH["turns"] += 1
    phone = format_phone_international(event.phone) or event.phone
    req = ChatRequest(message=text[:2000], conversation_id=cid, visitor_id=vid, tunnel="sales",
                      visitor=VisitorInfo(phone=phone), metadata={"site": event.site})
    try:
        return await chat(req, _request(), None, issue(vid)), None
    except HTTPException as e:
        if e.status_code >= 500:
            raise
        WHATSAPP_HEALTH["turns_refused"] += 1
        logger.warning(f"[whatsapp] conv {cid}: the turn was refused ({e.status_code})")
        return None, ("closed" if e.status_code == 403 else "handover")


async def _replies(turn: _Turn, resp) -> list[str]:
    """What the turn said to the client: Skye's rows as stored (through the output guard), then its answer when it
    stored none (guarded on the way). At most MAX_REPLIES messages of MAX_REPLY_CHARS."""
    from app.ai.output_guard import guard_ai_text

    texts = [str(r.get("content") or "").strip() for r in turn.rows]
    texts = [t for t in texts if t]
    message = str(getattr(resp, "message", "") or "").strip() if resp is not None else ""
    if message and not getattr(resp, "streaming", False) and not turn.rows \
            and getattr(resp, "type", None) not in ("queued", "ack"):
        guarded = str(await guard_ai_text(message, conversation_id=turn.conversation_id) or "").strip()
        if guarded:
            texts.append(guarded)
    return _pieces(texts, turn.conversation_id)


def _pieces(texts: list[str], cid: str = "") -> list[str]:
    out: list[str] = []
    for t in texts:
        while len(t) > MAX_REPLY_CHARS:
            cut = t.rfind("\n", 0, MAX_REPLY_CHARS)
            if cut < MAX_REPLY_CHARS // 2:
                cut = t.rfind(" ", 0, MAX_REPLY_CHARS)
            if cut < MAX_REPLY_CHARS // 2:
                cut = MAX_REPLY_CHARS
            out.append(t[:cut].rstrip())
            t = t[cut:].lstrip()
        if t:
            out.append(t)
    if len(out) > MAX_REPLIES:
        WHATSAPP_HEALTH["replies_cut"] += 1
        logger.warning(f"[whatsapp] conv {cid}: {len(out)} messages in one answer, the first {MAX_REPLIES} sent")
        out = out[:MAX_REPLIES]
    return out


# ── the reminder ──────────────────────────────────────────────────


# "Already have" and "no need" only about the trip itself: "we already have the dates", "one way, no need for a
# return", "not interested in economy" and "return not needed" are a trip still to quote.
_NOT_BUYING_RE = re.compile(
    r"\b(?:already\s+(?:booked|bought|purchased)"
    r"|already\s+(?:got|have)\s+(?:(?:a|my|our|the)\s+)?(?:tickets?|bookings?|reservations?|flights?)"
    r"|got\s+(?:my|the|our)\s+tickets?|too\s+late|no\s+need\b(?!\s+(?:for|to|of)\b)"
    r"|not\s+interested\b(?!\s+in\b)|not\s+needed\s+any\s*more|booked\s+(?:it\s+)?elsewhere)\b",
    re.IGNORECASE,
)


# A request in the same words: about a booking they have, or a question. Ticketing / CS's words alone are not one
# (support_desk reads "already booked" as a booking, and "Already booked but thank you" asks nothing).
_ASKS_RE = re.compile(
    r"\?|\b(?:can'?t|cannot|change|refund|cancel\w*|help|problem|issue|check.?in|seat|receipt|e-?ticket|status)\b",
    re.IGNORECASE,
)


def _not_buying(text: str) -> bool:
    """The client says there is no trip to quote ("Already booked but thank you", "Too late", "No need now"). Not a
    request about a booking they have ("already booked but can't check in"): that one is Ticketing / CS's."""
    return bool(_NOT_BUYING_RE.search(text or "")) and not _ASKS_RE.search(text or "")


async def _reminder(cid: str, meta: dict, state: str, phone: str) -> dict:
    """At the CRM's one reminder, while the client has been quiet since Skye's last message (once in that quiet
    time; nothing when the client wrote since, it was said already, or the chat is the CRM's): with the route and
    the date known, the lead goes; to a client who said there is no trip, nothing, and the chat is closed; else one
    short line asking for what is missing (the dates, or the trip)."""
    from app.db import supabase as db
    from app.services import lead_service
    from app.services.conversation_service import add_message

    if state in FINAL:
        WHATSAPP_HEALTH["reminders_skipped"] += 1
        return _out([], state)
    recent = await db.get_recent_messages(cid, limit=10, raise_errors=True)
    talk = [m for m in recent or [] if m.get("role") in ("user", "ai", "agent")]
    if not talk or talk[-1].get("role") != "ai" or (meta.get(REMINDED_KEY)
                                                    and meta.get(REMINDED_KEY) == talk[-1].get("created_at")):
        WHATSAPP_HEALTH["reminders_skipped"] += 1
        return _out([], "collecting")
    lang = meta.get("client_lang") if meta.get("client_lang") in ("es", "fr", "pt") else None
    sample = next((m.get("content") or "" for m in reversed(talk) if m.get("role") == "user"), "")
    from app.services import support_desk

    support = meta.get(support_desk.KEY) if isinstance(meta.get(support_desk.KEY), dict) else None
    if support is not None:
        # Ticketing / CS: nothing once the request is taken down, nor after "anything else?" (answered from the CRM).
        if support.get("done") or support.get("emailed_at") or support.get("crm_answered"):
            WHATSAPP_HEALTH["reminders_skipped"] += 1
            return _out([], "collecting")
        # Quiet in the middle of the intake. The CRM asks nothing after this one reminder, so the request goes to its
        # people now, with what was taken down; else it would wait for no one. The line is stored first: a line not
        # stored leaves the state as it was, and the CRM's retry of the reminder does it all again.
        text, payload, done = await support_desk.quiet_handover(support, lang, sample)
        row = await add_message(cid, "ai", text, model_used="template")
        if not row:
            raise RuntimeError("the handover line was not saved")
        await support_desk.handed_quiet(cid, done)
        await _set_state(cid, "handover")
        WHATSAPP_HEALTH["handover"] += 1
        logger.info(f"[whatsapp] conv {cid}: handed over at the reminder (quiet in the Ticketing / CS intake)")
        return _out([text], "handover", support=payload)
    lead = await lead_service.get_or_create_lead(cid) or {}
    if required_known(lead):
        # The trip is known and the client went quiet on the last questions (the travellers, the return, the name).
        # The CRM asks nothing after this one reminder: the lead goes now, with what is known, as the turn after the
        # extras would send it (18 Dec 2026: #4685 and #4762 waited with the route, the dates and four travellers).
        # The line is stored first: one not stored changes nothing, and the CRM's retry does it all again.
        text = await _localized("closing", lang, sample)
        row = await add_message(cid, "ai", text, model_used="template")
        if not row:
            raise RuntimeError("the closing line was not saved")
        await _mark_sent(cid, lead)
        await _set_state(cid, "lead_ready", {"status": "completed",
                                             "closed_at": datetime.now(timezone.utc).isoformat()})
        WHATSAPP_HEALTH["lead_ready"] += 1
        WHATSAPP_HEALTH["lead_at_reminder"] += 1
        logger.info(f"[whatsapp] conv {cid}: the lead goes at the reminder (the trip known, the client quiet)")
        return _out([text], "lead_ready", lead=await lead_payload(cid, phone))
    said = [m.get("content") or "" for m in talk if m.get("role") == "user"][-2:]
    if not lead.get("origin_code") and any(_not_buying(t) for t in said):
        # "Already booked", "too late": nothing to remind of. The chat leaves the open list (status closed, its
        # WhatsApp state left as it is, so a message from the client opens it again and Skye answers).
        if not await db.update_conversation(cid, {"status": "closed",
                                                  "closed_at": datetime.now(timezone.utc).isoformat()}):
            WHATSAPP_HEALTH["state_unsaved"] += 1
            logger.error(f"[whatsapp] conv {cid}: a chat with nothing to remind of not closed (open in the panel)")
        WHATSAPP_HEALTH["reminders_skipped"] += 1
        WHATSAPP_HEALTH["closed_not_buying"] += 1
        logger.info(f"[whatsapp] conv {cid}: no reminder, the client said they are not buying: closed")
        return _out([], "collecting")
    route_known = bool(lead.get("origin_code") and lead.get("destination_code"))
    line = await _localized("remind_dates" if route_known else "remind_trip", lang, sample)
    row = await add_message(cid, "ai", line, model_used="template")
    if not row:
        raise RuntimeError("the reminder was not saved")
    if not await db.patch_conversation_presence(cid, {REMINDED_KEY: row.get("created_at")}):
        logger.warning(f"[whatsapp] conv {cid}: the reminder's mark not saved (its own row stops a second one)")
    WHATSAPP_HEALTH["reminders"] += 1
    return _out([line], "collecting")


# ── the lead the CRM creates ──────────────────────────────────────


_CABINS = {"business": "business", "first": "first", "premium_economy": "premium_economy",
           "premium economy": "premium_economy", "economy": "economy"}


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):  # noqa: silent — a count the lead does not hold reads as the default
        return default


def trip_of(lead: dict, extra_legs: Any = None) -> dict:
    """The lead's trip as the contract has it: Business and one adult where the client said nothing."""
    from app.services.crm import format_date_iso

    origin = (lead.get("origin_code") or "").upper()
    dest = (lead.get("destination_code") or "").upper()
    segments = [{"from": origin, "to": dest, "date": format_date_iso(lead.get("departure_date")) or None}]
    if lead.get("return_date"):
        segments.append({"from": dest, "to": origin, "date": format_date_iso(lead.get("return_date")) or None})
    legs = [leg for leg in extra_legs or [] if isinstance(leg, dict) and leg.get("from") and leg.get("to")]
    for leg in legs:
        segments.append({"from": str(leg["from"]).upper(), "to": str(leg["to"]).upper(),
                         "date": format_date_iso(leg.get("date")) or None})
    kind = "multi_city" if legs else ("round_trip" if lead.get("return_date") else "one_way")
    pax = max(1, min(9, _int(lead.get("passengers"), 1) or 1))
    children = max(0, _int(lead.get("children_count")))
    infants = max(0, _int(lead.get("infant_count")))
    signals = lead.get("intent_signals") if isinstance(lead.get("intent_signals"), dict) else {}
    return {
        "type": kind,
        "segments": segments,
        "cabin": _CABINS.get(str(lead.get("cabin_class") or "business").lower(), "business"),
        "passengers": {"adults": max(1, pax - children - infants), "children": children, "infants": infants},
        "flexible_dates": bool(signals.get("date_flexible") is True or signals.get("dates_window") is True
                               or lead.get("dates_flexibility") == "window"),
    }


def _note(lead: dict, trip: dict, conv: dict) -> str:
    """One paragraph for the agent: the trip, what Skye learned, what was defaulted."""
    from app.services.lead_service import build_chat_context_line

    seg = trip["segments"]
    route = " / ".join(f"{s['from']}-{s['to']} {s['date'] or 'date?'}" for s in seg)
    pax = trip["passengers"]
    who = f"{pax['adults']} adult(s)" + (f", {pax['children']} child(ren)" if pax["children"] else "") \
        + (f", {pax['infants']} infant(s)" if pax["infants"] else "")
    parts = [f"WhatsApp AI lead: {trip['type'].replace('_', ' ')}, {route}, {who}, {trip['cabin'].replace('_', ' ')}."]
    defaulted = [w for w, missing in (("cabin", not lead.get("cabin_class")), ("travellers", not lead.get("passengers")))
                 if missing]
    if defaulted:
        parts.append(f"Not given by the client, defaulted: {', '.join(defaulted)}.")
    if lead.get("trip_type") == "round_trip" and not lead.get("return_date"):
        parts.append("The client said round trip; the return date is not known.")
    if trip["flexible_dates"]:
        parts.append("Dates are flexible.")
    try:
        from app.pipeline import leg_groups

        parts.extend(leg_groups.agent_lines(lead))
    except Exception as e:
        logger.warning(f"[whatsapp] the legs' lines not read for the note: {type(e).__name__}: {e}")
    signals = lead.get("intent_signals") if isinstance(lead.get("intent_signals"), dict) else None
    context = build_chat_context_line(signals)
    if context:
        parts.append(context)
    if conv.get("summary"):
        parts.append(str(conv["summary"]).strip())
    return " ".join(p.strip() for p in parts if p and p.strip())[:2000]


def _unix(at: Any) -> int:
    try:
        when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except (TypeError, ValueError):  # noqa: silent — a row with no readable time is sent with 0, the CRM's "unknown"
        return 0
    return int((when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp())


async def lead_payload(cid: str, phone: str) -> dict:
    """The lead the CRM creates, read from the chat as it is now. A read that fails raises: the CRM tries again."""
    from app.db import supabase as db
    from app.services import lead_service

    conv = await db.get_conversation_simple(cid)
    if not conv:
        raise RuntimeError("the chat could not be read for its lead")
    lead = await lead_service.get_or_create_lead(cid)
    if not lead:
        raise RuntimeError("the chat's lead could not be read")
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    trip = trip_of(lead, meta.get("extra_legs"))
    rows = await db.get_recent_messages(cid, limit=100, raise_errors=True)
    transcript = [{"from": "client" if m.get("role") == "user" else "bot", "text": m.get("content") or "",
                   "at": _unix(m.get("created_at"))}
                  for m in rows or [] if m.get("role") in ("user", "ai", "agent") and (m.get("content") or "").strip()]
    lang = meta.get("client_lang") if meta.get("client_lang") in ("es", "fr", "pt") else "en"
    return {
        "name": (conv.get("visitor_name") or lead.get("visitor_name") or "").strip(),
        "email": (conv.get("visitor_email") or lead.get("visitor_email") or "").strip().lower(),
        "phone": phone,
        "trip": trip,
        "note": _note(lead, trip, conv),
        "transcript": transcript,
        "language": lang,
    }
