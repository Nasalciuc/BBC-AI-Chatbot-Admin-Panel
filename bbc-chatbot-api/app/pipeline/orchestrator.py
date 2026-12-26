"""8-step pipeline orchestrator — THE BRAIN of the chatbot."""

import asyncio
import contextvars
import functools
import logging
from datetime import datetime, timezone
from typing import Optional

from config.settings import settings
from app.models.chat import ChatResponse, VisitorInfo
from app.models.kb import KBResult
from app.services import conversation_service, lead_service
from app.services.crm import check_crm_ready, format_phone_international, submit_to_crm
from app.db import supabase as db
from app.pipeline.intent import detect_intent, Intent
from app.pipeline.generator import generate_response, GeneratedResponse
from app.pipeline.validator import strip_guessed_name, validate_response
from app.ai.templates import get_template
from app.pipeline.contact_capture import (
    asks_for_channel,
    asks_for_email_only,
    asks_for_last_name,
    callback_channel,
    calls_refused,
    channel_after_call_request,
    channel_from_answer,
    last_question,
    leaves_the_name,
    name_in_reply,
    name_to_store,
    with_stored_contact,
    with_turn_contact,
)
from app.pipeline.entity_extractor import (
    asks_what_a_cabin_is, mentions_date, mentions_trip_type, speaks_of_leaving, turns_down_calls,
)
from app.pipeline import page_place, slots, turn_trace
from app.realtime.manager import manager
from app.flags import flag

logger = logging.getLogger(__name__)

# Background tasks that don't block the response
_background_tasks: set = set()  # prevent garbage collection

# OPEN DOOR — the free-text answer to "anything that would make this trip
# perfect?" after the summary. A "no" is fine; a route restatement is NOT a
# must-have (that was the Savannah→Auckland pollution).
_OPEN_DOOR_NO = {
    "no", "nope", "nothing", "none", "that's all", "thats all",
    "all good", "no thanks", "nothing else",
}


def decide_open_door_reply(
    message: str,
    *,
    pending: bool,
    confirmed_this_turn: bool,
    has_trip_entities: bool,
) -> tuple[Optional[str], bool]:
    """One-turn open-door window. Returns (must_haves|None, clear_pending).

    The window is exactly one client turn after the summary is shown. A route
    restatement or booking correction is never a must-have — the normal entity
    flow already handles those. A graceful "no" clears the flag and stores nothing.
    """
    if not pending:
        return None, False
    # Window closes this turn regardless of what we capture.
    if confirmed_this_turn:
        return None, True
    stripped = (message or "").strip()
    lowered = stripped.lower().rstrip(".!")
    if lowered in _OPEN_DOOR_NO:
        return None, True
    if has_trip_entities:
        return None, True
    if not (3 < len(stripped) <= 200):
        return None, True
    return stripped, True


# ── Confirmation truth: the gate speaks the clients' languages ───────────
# Conv #1347 "Purnisa": summary shown → client typed "Urs" (mobile typo for
# "Yes") → neither list matched → the LLM improvised "everything's locked
# in" while confirmed_at stayed NULL. The deterministic gate stays — but it
# must understand yes/si/da/oui/ja, tolerate one-letter typos, and on ANY
# doubt ASK instead of letting the prose outrun the state.

CONFIRM_WORDS = {
    "yes", "yeah", "yep", "yup", "ok", "okay", "sure", "correct", "right",
    "perfect", "exact", "confirmed", "confirm", "great", "absolutely",
    "da", "si", "claro", "correcto", "oui", "ja", "jawohl", "confirmo",
    "all good", "looks good", "thats right", "thats correct",
    "that works", "sounds good",
    # Spanish, French, Portuguese (the summary asks for SÍ / OUI / SIM in those languages)
    "certo", "correto", "perfeito", "isso", "vale", "perfecto", "exacto", "exactamente",
    "daccord", "parfait", "exactement", "cest correct", "cest bon", "esta bien", "todo bien",
    "todo correcto", "tudo certo", "esta certo", "claro que si",
}
REJECT_WORDS = {
    "no", "nope", "not right", "not correct", "wrong", "incorrect", "change",
    "mal", "incorrecto", "cambiar", "falsch", "non", "nu", "gresit",
    "nao", "errado", "mudar", "faux", "changer", "pas correct", "no es correcto", "nao esta certo",
}


def _normalize_reply(text: str) -> str:
    """strip → lower → drop punctuation → strip diacritics ("Sí." → "si")."""
    import re as _re
    import unicodedata as _ud

    lowered = (text or "").strip().lower()
    no_punct = _re.sub(r"[^\w\s]", "", lowered)
    decomposed = _ud.normalize("NFKD", no_punct)
    return "".join(c for c in decomposed if not _ud.combining(c)).strip()


def _lev_leq1(a: str, b: str) -> bool:
    """Levenshtein distance ≤ 1 — tiny inline check, no dependency."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la > lb:
        a, b, la, lb = b, a, lb, la
    # a is the shorter (or equal) string; allow one edit.
    i = j = edits = 0
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1; j += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if la == lb:
            i += 1  # substitution
        j += 1      # insertion into the shorter
    return edits + (lb - j) + (la - i) <= 1


# Words that turn a "yes" into a request. "yes but make it one way" is not a
# confirmation of the summary as shown — closing over it would push a wrong
# lead to a consultant.
_CORRECTION_MARKERS = {
    "but", "however", "actually", "except", "instead", "though", "although",
    "pero", "aber", "mais", "dar", "insa",
    # Portuguese, Spanish, French: "Perfeito, mas…" is a correction, never a YES (CodeRabbit #270).
    # Compared after _normalize_reply, so without accents: "porém" arrives as "porem".
    "mas", "porem", "contudo", "excepto", "salvo", "cependant", "pourtant", "sauf",
}

# A confirmation with a tail stays a confirmation only while the tail is
# short. "yes correct" and "yes thats right" agree; five more words are
# carrying content, and content belongs to the correction path — this also
# keeps a Spanish "si quieres cambiar la fecha…" from reading as agreement.
_MAX_CONFIRM_TOKENS = 4


def is_confirmation(normalized: str) -> bool:
    """Exact multilingual match, or one typo away from yes/si — and the same
    once more when the client agrees in more than one word.

    "Yes corewct" was read as a rejection on 18 Aug 2026 and got the client a
    re-ask: the whole string matched nothing, and two tokens are not one typo
    away from "yes". A client who opens with a yes has said yes.

    "Urs" is distance 2 from "yes" — deliberately still NOT a confirmation:
    it lands on the re-ask.
    """
    if normalized in CONFIRM_WORDS:
        return True
    if _lev_leq1(normalized, "yes") or _lev_leq1(normalized, "si"):
        return True

    tokens = normalized.split()
    if len(tokens) < 2 or len(tokens) > _MAX_CONFIRM_TOKENS:
        return False
    head = tokens[0]
    if not (head in CONFIRM_WORDS or _lev_leq1(head, "yes") or _lev_leq1(head, "si")):
        return False
    # "yes, but…" is a correction wearing a yes.
    return not any(t in _CORRECTION_MARKERS for t in tokens[1:])


def is_rejection(normalized: str) -> bool:
    return normalized in REJECT_WORDS


# Turns we refused to speak. Every count is a moment the bot was about to
# answer a question nobody asked — 18 Aug 2026 it invented "you plus some
# friends" out of nothing and turned a solo traveller into a 7-passenger lead.
# history_unread: the turn's history could not be read (it goes on without it; the city question after the contact
# then reads as the route's, after_contact.as_answered).
# summaries_failed: a summary that was due and could not be written (a read, the model or the write broke;
# app.pipeline.chat_summary). The panel keeps the older one.
PIPELINE_HEALTH: dict = {"phantom_turns_blocked": 0, "last_at": None, "history_unread": 0, "summaries_failed": 0}


def _is_phantom_turn(history: list) -> bool:
    """True when the last thing said in this conversation is already ours.

    The bot speaks ONLY in reply. If the newest message is an AI or agent
    message, there is no question on the table, and generating now produces a
    turn out of thin air: the model is handed a history whose last line is its
    own, and it invents a premise to continue from.
    """
    for msg in reversed(history or []):
        role = (msg or {}).get("role")
        if role == "user":
            return False          # a client message is the newest — answer it
        if role in ("ai", "agent"):
            return True           # we (or a human) spoke last — nothing to answer
    return False                  # only system messages, or none at all


# Bounded background concurrency. Fire-and-forget never delayed a reply, but
# every one of these coroutines ends in a database call that takes an executor
# slot — and there was no ceiling. Ten visitors typing at once launched 50-70
# background calls against a 20-slot pool, and the OPERATOR panel paid for it.
# The semaphore is created lazily so it binds to the running loop.
_bg_semaphore: asyncio.Semaphore | None = None
BG_HEALTH: dict = {"running": 0, "peak_running": 0, "waited": 0}


def _get_bg_semaphore() -> asyncio.Semaphore:
    global _bg_semaphore
    if _bg_semaphore is None:
        from config.settings import settings
        _bg_semaphore = asyncio.Semaphore(settings.background_db_concurrency)
    return _bg_semaphore


async def _bounded(coro):
    sem = _get_bg_semaphore()
    if sem.locked():
        BG_HEALTH["waited"] += 1
    async with sem:
        BG_HEALTH["running"] += 1
        BG_HEALTH["peak_running"] = max(BG_HEALTH["peak_running"], BG_HEALTH["running"])
        try:
            return await coro
        finally:
            BG_HEALTH["running"] -= 1


def _fire_and_forget(coro):
    """Run coroutine in background without blocking pipeline — but not without
    a queue. See _bg_semaphore."""
    task = asyncio.create_task(_bounded(coro))
    _background_tasks.add(task)
    task.add_done_callback(lambda t: (
        _background_tasks.discard(t),
        t.exception() and logger.warning(f"[bg] task failed: {t.exception()}"),
    ))
    return task


async def _persist_unambiguous_correction(cid: str, probe, *, drop_dates: bool, legs=None,
                                          multi_city: bool = False) -> None:
    """A question about ONE field must not eat the rest of the message.

    "Make it 4 passengers, business, returning Oct 1 or Oct 8" asks which
    date — and used to discard the passengers and the cabin with it, so
    the client had to say them again (and often didn't). Everything
    unambiguous is written before the question goes out; only the fields
    the question is ABOUT are held back."""
    payload: dict = {}
    if probe.passengers:
        payload["passengers"] = probe.passengers
    if probe.cabin_class:
        payload["cabin_class"] = probe.cabin_class
    # A price to compare and cabins by traveller or leg are no question's: kept too (CodeRabbit #302).
    if probe.cabin_compare:
        payload["cabin_compare"] = probe.cabin_compare
    if probe.cabin_mix:
        payload["cabin_mix"] = probe.cabin_mix
    # A leg's travellers said with the question (leg_groups.Outcome): the legs and the lead's count, as Step 4 writes
    # them ("Outbound: 4 passengers. Returning January 17 or January 24", CodeRabbit #305).
    if legs is not None:
        payload["_leg_groups"] = legs.groups
        payload["_leg_outcome"] = legs
        if legs.way_back and not multi_city and probe.trip_type != "multi_city":
            # A way back the lead did not have makes the trip a round trip in the same write, as Step 4 does: a one-way
            # lead would drop the way back's count (CodeRabbit #305, round 7).
            payload["trip_type"] = "round_trip"
        if legs.lead_group is not None:
            payload["passengers"] = legs.lead_group.total
            payload["_children_count"] = legs.lead_group.children
            payload["_infant_count"] = legs.lead_group.infants
    if not drop_dates:
        if probe.departure_date:
            payload["departure_date"] = probe.departure_date
        if probe.origin_code:
            payload["origin"] = probe.origin_code
        if probe.destination_code:
            payload["destination"] = probe.destination_code
    if not payload:
        return
    try:
        await lead_service.update_lead_from_entities(cid, payload)
        logger.info(f"[{cid}] Ask-turn kept: {', '.join(sorted(payload))}")
    except Exception as e:
        logger.warning(f"[{cid}] Ask-turn persistence failed: {e}")


async def _legs_not_saved_reply(cid: str, legs, lang: Optional[str], *, multi_city: bool = False) -> Optional[str]:
    """The legs a question's turn wrote with the rest (`legs`, a leg_groups.Outcome that changed, or None), read back:
    "4 passengers for onward, back on January 17 or January 24" and "4 passengers for onward. Change the dates." keep
    the way out's 4 (CodeRabbit #305). The reply that goes in place of the question when the legs did not save; None
    otherwise, also when the lead could not be read back (counted in /health, never said lost: an added adult sent
    again would count twice). `multi_city`: the write set no round trip for a way back (leg_groups.landed)."""
    if legs is None:
        return None
    from app.pipeline import leg_groups

    lead_after = None
    try:
        lead_after = await lead_service.get_or_create_lead(cid)
    except Exception as e:
        logger.error(f"[{cid}] Post-summary ask: the lead's read-back failed ({type(e).__name__}: {e})")
    landed = leg_groups.landed(lead_after, legs, multi_city=multi_city)
    if landed is False:
        lead_service.LEAD_WRITE_HEALTH["legs_not_saved"] += 1
        logger.warning(f"[{cid}] Post-summary ask: the legs' change was not saved — said instead")
        return leg_groups.not_saved(lang)
    if landed is None:
        # Not read back: may have saved, so never asked again; the question goes out, the summary after it says what
        # the lead holds. Counted.
        lead_service.LEAD_WRITE_HEALTH["legs_unverified"] += 1
        logger.error(f"[{cid}] Post-summary ask: the legs' change could not be read back — unverified")
    return None


def _log_unfinished_trace(cid: str, why: str) -> None:
    """A turn cut short writes no pipeline_runs row, so its trace would go with it: the steps it finished, with
    their times, are logged instead. The step it was in is the first one missing. These are the slowest turns of
    all (the timeout is the longest a turn can take), and the row's own trace never holds them.

    Nothing a client wrote is in a trace (app.pipeline.turn_trace). Never raises."""
    try:
        logger.error(f"[{cid}] The turn's trace up to the {why}: {turn_trace.snapshot()}")
    except Exception as e:  # noqa: BLE001 — broad on purpose: a log line never costs the fallback reply
        logger.warning(f"[{cid}] The unfinished turn's trace could not be logged: {type(e).__name__}")


async def _persist_fallback_reply(cid: str, text: str, reason: str) -> None:
    """Failure handlers MUST leave a trace the visitor and the admin can see.

    A pipeline that answers over HTTP but writes nothing to the DB produced
    the 12-Jun 'silent AI' incident: admin showed dead air, returning visitors
    saw an empty thread. Never raises.
    """
    try:
        row = await conversation_service.add_message(
            conversation_id=cid,
            role="ai",
            content=text,
            model_used="template_fallback",
            cost=0.0,
        )
        if row:
            logger.info(f"[{cid}] Fallback persisted ({reason})")
        else:
            logger.error(
                f"[{cid}] Fallback NOT persisted ({reason}) — add_message returned None"
            )
    except Exception as e:
        logger.error(
            f"[{cid}] Fallback persistence failed ({reason}): {e}",
            exc_info=True,
        )


def _no_agent_line(tunnel: str, visitor, phone_known: bool = True) -> Optional[str]:
    """The line for a client who asked for a person when none is free. Outside team hours nobody is "with a
    client" and nobody calls "shortly": near midnight US Eastern (#3359), the in-hours line was said four
    times to a client who wanted to book that night. Without a number nobody calls at all (#4126): the line
    promises the chat, not a call."""
    from app.ai.templates import get_template
    from app.services.closing import is_within_team_hours

    if not is_within_team_hours():
        off_hours = get_template("no_agent_available_off_hours", tunnel, visitor)
        if off_hours:
            return off_hours
    if not phone_known:
        no_phone = get_template("no_agent_available_no_phone", tunnel, visitor)
        if no_phone:
            return no_phone
    return get_template("no_agent_available", tunnel, visitor)


async def _taken_by_agent(cid: str) -> Optional[ChatResponse]:
    """The reply for a turn an agent took while the pipeline was running, or None when the AI may answer:
    never let AI and human work in parallel. Exception: silent reservation (announce_pending) — AI serves
    the visitor until the operator sends their first message or the 30s timeout fires."""
    current_mode = await db.get_conversation_mode(cid)
    _fresh_guard = await db.get_conversation_simple(cid) or {}
    _silent_reservation = bool(
        (_fresh_guard.get("metadata") or {}).get("announce_pending")
    )
    if current_mode == "human" and not _silent_reservation:
        logger.info(f"[{cid}] Pipeline aborted: conversation taken by agent while AI was processing")
        return ChatResponse(
            conversation_id=cid,
            message="One moment please, connecting you with a specialist...",
            type="queued",
            model_used="none",
        )
    return None


async def process_message(
    conversation_id: Optional[str],
    message: str,
    tunnel: str,
    visitor: VisitorInfo,
    metadata: Optional[dict] = None,
    visitor_id: Optional[str] = None,
    skip_user_save: bool = False,
) -> ChatResponse:
    """Run the 8-step pipeline. Always returns a response — never crashes.

    skip_user_save=True (FIX-C reprocess path): the visitor message is already
    persisted in the DB — do not insert it again."""
    conv = None
    # Set after the AI message row is confirmed in DB; failure handlers
    # persist a fallback ONLY if this is still False (no duplicate post-save).
    _persist_state = {"ai_persisted": False}
    # The turn's trace (step times, model calls, what the KB search saw): the pipeline's steps, the AI ledger and the
    # KB search add to it, and the turn's pipeline_runs row keeps it. Ended below whatever the turn does.
    _trace_token = turn_trace.begin(conversation_id)
    try:
        # PR-5: flow control may run through the LangGraph engine. The graph's
        # single node calls this same _pipeline, so behaviour is identical; the
        # timeout and fallback below wrap whichever engine runs.
        from app.graph.engine import run_turn_graph, use_graph

        if use_graph(conversation_id):
            _run = run_turn_graph(
                conversation_id, message, tunnel, visitor, metadata,
                visitor_id=visitor_id, persist_state=_persist_state,
                skip_user_save=skip_user_save,
            )
        else:
            _run = _pipeline(
                conversation_id,
                message,
                tunnel,
                visitor,
                metadata,
                visitor_id=visitor_id,
                _persist_state=_persist_state,
                skip_user_save=skip_user_save,
            )
        return await asyncio.wait_for(_run, timeout=settings.pipeline_timeout)
    except asyncio.TimeoutError:
        cid = conversation_id or "unknown"
        logger.error(
            f"[{cid}] Pipeline timeout ({settings.pipeline_timeout}s)",
            exc_info=True,
        )
        _log_unfinished_trace(cid, "timeout")
        fallback = get_template("ai_fallback", tunnel, visitor) or (
            "Let me connect you with a specialist right away."
        )
        if not _persist_state["ai_persisted"]:
            await _persist_fallback_reply(cid, fallback, "pipeline_timeout")
        return ChatResponse(
            conversation_id=cid,
            message=fallback,
            type="template_fallback",
            model_used="template",
        )
    except Exception as e:
        cid = conversation_id or "unknown"
        logger.error(f"[{cid}] Pipeline fatal error: {e}", exc_info=True)
        _log_unfinished_trace(cid, "fatal error")
        fallback = get_template("ai_fallback", tunnel, visitor) or (
            "Let me connect you with a specialist right away."
        )
        if not _persist_state["ai_persisted"]:
            await _persist_fallback_reply(cid, fallback, "pipeline_fatal")
        return ChatResponse(
            conversation_id=cid,
            message=fallback,
            type="template_fallback",
            model_used="template",
        )
    finally:
        turn_trace.end(_trace_token)


async def reprocess_last_user_message(conversation_id: str) -> None:
    """FIX-C backstop: re-run the pipeline on the last user message when it
    never got a reply (it arrived while the conversation was in human mode and
    the operator never engaged, then fall_back_to_ai fired).

    The visitor message is already persisted — the pipeline runs with
    skip_user_save=True. There is no HTTP response to carry the reply, so a
    non-streaming AI reply is pushed over SSE; streaming replies were already
    delivered chunk-by-chunk + push_stream_end by the pipeline itself."""
    try:
        conv = await db.get_conversation(conversation_id)
        if not conv:
            return
        if (conv.get("mode") or "ai") != "ai":
            return  # operator (re)claimed meanwhile — never talk over a human
        msgs = await db.get_recent_messages(conversation_id, limit=1)
        last = msgs[-1] if msgs else None
        if not last or last.get("role") != "user":
            return
        _last_ts = last.get("created_at")
        visitor = VisitorInfo(
            name=conv.get("visitor_name"),
            email=conv.get("visitor_email"),
            phone=conv.get("visitor_phone"),
        )
        logger.info(
            f"[{conversation_id}] FIX-C: reprocessing unanswered visitor message"
        )
        resp = await process_message(
            conversation_id=conversation_id,
            message=last.get("content") or "",
            tunnel=conv.get("tunnel") or "sales",
            visitor=visitor,
            metadata=None,  # conv metadata already persisted; site resolves from it
            visitor_id=conv.get("visitor_id"),
            skip_user_save=True,
        )
        if resp and not resp.streaming and _last_ts:
            _new = await db.get_messages_after(conversation_id, after=_last_ts)
            for _m in _new:
                if _m.get("role") == "ai":
                    await manager.push(conversation_id, _m)
    except Exception as e:
        logger.error(
            f"[{conversation_id}] reprocess_last_user_message failed: {e}",
            exc_info=True,
        )


def _name_unless_left(cid: str, message: str, name: Optional[str]) -> Optional[str]:
    """The name read from this message, or None when the message leaves the optional name question as it is
    (CONTACT_ONE_CHANNEL: "the first name, as an option"). Letters only and short, "skip", "never mind" or "skip,
    <email>" were read as the name itself ("Skip", "Never Mind") and went to the team as one (contact_capture.
    leaves_the_name). Off, the name is read as it is today. Step 4 and the callback branch both read it so."""
    if not name or not leaves_the_name(message):
        return name
    from app.ai.prompts import one_channel

    if not one_channel():
        return name
    logger.info(f"[{cid}] The name question left as it is: no name taken")
    return None


def _bounded_int(val, lo: int, hi: int) -> Optional[int]:
    """The tool's number if it is a whole number in [lo, hi], else None."""
    if isinstance(val, bool):
        return None
    if isinstance(val, str) and val.strip().isdigit():
        val = int(val.strip())
    elif isinstance(val, float) and val.is_integer():
        val = int(val)
    return val if isinstance(val, int) and lo <= val <= hi else None


def _tool_pax_breakdown(te: dict, entities: dict, stored_total=None) -> tuple[dict, bool]:
    """PR-0: children/infants from the tool, mapped onto the lead's own keys.

    Returns (updates, inconsistent). Inconsistent = fewer travelers than
    minors: the whole triple is untrustworthy and nothing of it is kept. A
    count the regex already set this turn wins over the tool, the same rule
    STEP 6.1 applies to passengers and cabin_class.

    The check runs against the total that will be SAVED, not only the
    tool's: "my husband and I and three children" can leave the regex at 2
    (the adults) while the tool says 5 with 3 children. A regex total below
    the minors is then the adults alone, and the tool's consistent total
    replaces it, so a lead never holds fewer travelers than minors.

    `stored_total` is the lead's passengers before this turn, the last
    fallback when neither the regex nor the tool says a total this turn: the
    lead keeps it, so the minors must fit inside it too.
    """
    children = _bounded_int(te.get("children"), 0, 8)
    infants = _bounded_int(te.get("infants"), 0, 8)
    if children is None and infants is None:
        return {}, False
    passengers = _bounded_int(te.get("passengers"), 1, 9)
    if passengers is not None and passengers < (children or 0) + (infants or 0):
        return {}, True
    updates: dict = {}
    if children is not None and entities.get("_children_count") is None:
        updates["_children_count"] = children
    if infants is not None and entities.get("_infant_count") is None:
        updates["_infant_count"] = infants
    minors = sum(
        (updates.get(k) if updates.get(k) is not None else entities.get(k)) or 0
        for k in ("_children_count", "_infant_count")
    )
    saved_total = entities.get("passengers") or passengers or _bounded_int(stored_total, 1, 9)
    if saved_total is not None and saved_total < minors:
        if passengers is not None and passengers >= minors and entities.get("passengers"):
            updates["passengers"] = passengers
        else:
            return {}, True
    return updates, False


async def _pipeline(
    conversation_id: Optional[str],
    message: str,
    tunnel: str,
    visitor: VisitorInfo,
    metadata: Optional[dict],
    visitor_id: Optional[str] = None,
    _persist_state: Optional[dict] = None,
    skip_user_save: bool = False,
) -> ChatResponse:
    """Internal pipeline implementation with 8 steps."""
    import time
    from app.pipeline.entity_extractor import (
        derive_t0_persona,
        extract_entities,
        extract_kb_keywords,
    )

    pipeline_start = time.perf_counter()
    _crm_submitted_this_turn = False

    # ── STEP 1: GET/CREATE CONVERSATION ───────────────────────
    conv = await conversation_service.get_or_create_conversation(
        conversation_id=conversation_id,
        tunnel=tunnel,
        visitor=visitor,
        visitor_id=visitor_id,
        metadata=metadata,
    )
    if not conv or "id" not in conv:
        raise RuntimeError("Failed to create conversation")

    cid = conv["id"]
    turn_trace.set_conversation(cid)
    logger.info(f"[{cid}] Pipeline start | tunnel={tunnel}")
    # A chat with no form behind it (card, note, corner button) collects the
    # contact IN the conversation: the row holds it, the request never does.
    # Every check below — the missing fields, the summary, the CRM gate and
    # its payload — reads `visitor`; the row fills what the widget left empty
    # (16-17 Nov: 0 of 13 chats could reach the CRM). What the widget itself
    # sent is kept apart: only a value it did not send gives way to a newer
    # one from this turn (a corrected email, a new number).
    _widget_visitor = visitor
    visitor = with_stored_contact(visitor, conv)

    # The client's language (app.pipeline.language): what this message says,
    # else what an earlier one said. The fixed replies of this turn speak it;
    # the model already does. Kept on the conversation once a message says it.
    from app.pipeline.language import current_lang, keep_lang, turn_lang

    _stored_lang = ((conv or {}).get("metadata") or {}).get("client_lang")
    _client_lang = turn_lang(message, _stored_lang)
    # Where the client probably is, for a number typed without its country
    # code (app.services.phone_country; #3296). The country the client chose
    # with the number (the booking form's) comes first (CodeRabbit #270).
    from app.services.phone_country import country_hint, known_country

    _phone_country = (
        known_country(getattr(visitor, "country_code", None))
        or known_country((conv or {}).get("visitor_phone_country"))
        or country_hint({**(((conv or {}).get("metadata")) or {}), **(metadata or {})})
    )
    current_lang.set(_client_lang)
    _lang_kept = keep_lang(message, _stored_lang)
    if _lang_kept and _lang_kept != _stored_lang:
        # One key merged server-side (no read-modify-write that could undo a
        # flag another request set in between). "en": an English message ends
        # the Spanish a card shown to a Spanish browser started (proactive_i18n).
        try:
            if await db.patch_conversation_presence(cid, {"client_lang": _lang_kept}):
                conv["metadata"] = {**((conv or {}).get("metadata") or {}), "client_lang": _lang_kept}
        except Exception as e:  # noqa: silent — logged; the turn still speaks the language, only the next one may not
            logger.warning(f"[{cid}] client language not saved: {type(e).__name__}")

    # Save user message immediately (never lose data).
    # FIX-C reprocess: the message is already in the DB — skip the insert.
    if skip_user_save:
        user_msg = None
        user_msg_id = None
    else:
        user_msg = await conversation_service.add_message(
            conversation_id=cid, role="user", content=message
        )
        user_msg_id = user_msg["id"] if user_msg and isinstance(user_msg, dict) else None

    # Step 2.5: Content moderation (non-blocking)
    try:
        from app.services.moderation import moderate_message
        asyncio.create_task(
            moderate_message(cid, message, sender_role="user"),
            name=f"moderate_{cid}",
        )
    except Exception as _mod_err:
        logger.warning(f"[{cid}] Moderation task failed to schedule: {_mod_err}")

    # ── STEP 2.6: Check flagged content — skip templates if abusive
    # A client writing Spanish, French or Portuguese gets the model, which
    # answers in their language, instead of the English templates (#3325).
    _skip_templates = bool(_client_lang)
    try:
        from app.services.moderation import detect_bad_words
        if detect_bad_words(message):
            _skip_templates = True
            logger.info(
                f"[{cid}] Bad words detected — will skip templates, AI responds with empathy"
            )
    except Exception as e:
        logger.warning(f"[{cid}] moderation check failed: {e}")

    # Fetch history (lead fetched later when needed — L359+). A read that fails is told apart from no messages: the turn
    # goes on without them, as before, and it is counted (CodeRabbit #302). The city question after the contact reads
    # its own messages (after_contact.read_ask).
    try:
        history = await db.get_recent_messages(cid, limit=10, raise_errors=True)
    except Exception as e:
        history = []
        PIPELINE_HEALTH["history_unread"] += 1
        logger.warning(f"[{cid}] history could not be read ({type(e).__name__}): the turn goes on without it")

    # ── PHANTOM TURN GUARD ───────────────────────────────────
    # Only the re-entrant path can get here without contributing a client
    # message: FIX-C's backstop is fire-and-forget, and `fall_back_to_ai` can
    # fire more than once for the same conversation, so two of them can both
    # read "the visitor's last message has no reply yet" before either reply
    # exists. The second run then answers a message that was already answered,
    # and the client sees the bot talking to itself.
    #
    # The normal path is deliberately NOT gated: its user message is saved a
    # few lines above, so it is always the newest, and if that save ever fails
    # we still owe the client an answer.
    if skip_user_save and _is_phantom_turn(history):
        PIPELINE_HEALTH["phantom_turns_blocked"] += 1
        PIPELINE_HEALTH["last_at"] = datetime.now(timezone.utc).isoformat()
        logger.warning(
            f"[{cid}] phantom_turn_blocked: last message is already ours — "
            "refusing to generate a turn nobody asked for"
        )
        return ChatResponse(
            conversation_id=cid,
            message="",
            streaming=False,
            type="blocked",
            model_used="none",
        )

    logger.info(f"[{cid}] [PERF] setup: {(time.perf_counter() - pipeline_start) * 1000:.0f}ms")
    turn_trace.mark("setup", pipeline_start)
    t_section = time.perf_counter()

    # ── STEP 2: AGENT CHECK (V3 placeholder) ─────────────────
    # V1: always AI mode. V3 will check agent availability here.

    # ── STEP 3: INTENT DETECTION ─────────────────────────────
    _user_msg_count = sum(1 for m in (history or []) if m.get("role") == "user")
    # detect_intent can call the Haiku classifier synchronously; off the loop so
    # one slow classify never freezes /health or another turn. Not to_thread —
    # test_pipeline_fallback_persistence patches orchestrator.asyncio.to_thread
    # for generation, and that mock would come back here as the intent.
    # In a copy of the turn's context (run_in_executor alone does not carry it, to_thread does): the classifier's
    # model call is then counted on the turn's trace and its ai_calls row carries the chat's id.
    intent = await asyncio.get_running_loop().run_in_executor(
        None,
        contextvars.copy_context().run,
        functools.partial(detect_intent, message, metadata, user_msg_count=_user_msg_count),
    )
    logger.info(f"[{cid}] Intent: {intent.value}")

    # Confirm override: if summary was shown and client confirms,
    # treat as CONFIRMED regardless of original intent classification.
    _conv_meta = (conv or {}).get("metadata") or {}
    # Brand-resolved phone for handoff messages (BCT uses 668-3009, not 322-7999)
    from app.ai.prompts import get_brand_vars as _get_brand
    _brand_phone = _get_brand(
        (metadata or {}).get("site") or _conv_meta.get("site")
    ).get("contact_phone", "+1 (888) 322-7999")
    _awaiting_correction_directive = False
    # Correction-turn state (post-summary). The main extraction at Step 4
    # reuses _correction_context so a value the probe resolved — a day-only
    # return, a bare "Return" — actually reaches the lead instead of being
    # re-extracted without context and lost.
    #
    # These five MUST be initialised here and not only in the branch that
    # sets them: Step 4 reads _correction_context on EVERY turn (line ~847),
    # so a turn that never enters the post-summary branch would otherwise
    # die with UnboundLocalError before the client ever gets an answer.
    # That is exactly what #204 caused by dropping this block.
    _correction_context: Optional[dict] = None
    _clear_return_date = False
    _suppress_return_date = False
    _multi_city_declared = False
    # An added leg describes ITSELF, not the trip: "return from Paris to
    # Sydney on nov 9" must not overwrite Marky's real route and departure.
    _suppress_leg_fields = False
    # What this message says of a cruise's days and of a way back from another city (trip_constraints): read at
    # Step 4, and read again by the tool's merge at Step 6.1. None until Step 4 reads it.
    _said = None
    # What this message says of each leg's travellers (leg_groups, #4002) and the legs once it is on the lead: read
    # at Step 4, and read again by the tool's merge at Step 6.1. None when it ties no count to a leg.
    _legs_read = None
    _legs_out = None
    # The legs' change this turn made, not found on the lead Step 7.5 reads (its write failed): no summary to confirm.
    _legs_unsaved = False
    # A callback request outranks the confirmation wall: JOSEF asked to be
    # rung WHILE a summary was on the table, and the ambiguity re-ask
    # answered him first — the exact state his transcript was reported in.
    # Step 3.45 owns those turns.
    from app.pipeline.callback_intent import detect_callback_request as _cb_probe

    _callback_pending = _cb_probe(message, _phone_country)
    if _callback_pending and _conv_meta.get("summary_shown_at"):
        logger.info(f"[{cid}] Callback request during summary wait — it wins")

    if (
        _conv_meta.get("summary_shown_at")
        and not _conv_meta.get("confirmed_at")
        and not _callback_pending
    ):
        _normalized = _normalize_reply(message)
        # REJECTION comes FIRST — before the confirm listener and before any
        # other post-summary listener. Conv "Costa": the client answered "no"
        # to "Is everything correct?" and no branch existed to hear it.
        if is_rejection(_normalized):
            from app.ai.templates import get_template as _get_tpl

            logger.info(f"[{cid}] Summary REJECTED (matched '{_normalized}') — asking what to correct")
            _correction_text = _get_tpl("summary_correction", tunnel, visitor) or (
                "Thanks for catching that — what should I fix: "
                "the route, the dates, or the passengers?"
            )
            await conversation_service.add_message(
                conversation_id=cid,
                role="ai",
                content=_correction_text,
                model_used="template",
                cost=0.0,
            )
            if _persist_state is not None:
                _persist_state["ai_persisted"] = True
            return ChatResponse(
                conversation_id=cid,
                message=_correction_text,
                type="template",
                model_used="template",
            )
        elif is_confirmation(_normalized):
            intent = Intent.CONFIRMED
            logger.info(
                f"[{cid}] Intent override → CONFIRMED "
                f"(matched '{_normalized}' after summary)"
            )
        else:
            # NEITHER — ambiguity must never fall through to a free LLM turn
            # (conv #1347: "Urs" → Opus improvised "everything's locked in"
            # while confirmed_at stayed NULL).
            # Day-only dates ("returning on the 17th") resolve against the
            # summary's departure — the correction probe is the ONLY caller
            # that passes context.
            _lead_for_probe = None
            try:
                _lead_for_probe = await lead_service.get_or_create_lead(cid)
            except Exception:
                pass
            _probe_ctx = {
                "departure_date": (_lead_for_probe or {}).get("departure_date")
            }
            _probe = extract_entities(message, context=_probe_ctx)
            # Who flies out and who flies back (leg_groups, #4002): a count this message ties to a leg is the leg's,
            # never the trip's; the way back named by its cities is no new route; a leg's date is that leg's. KJ's
            # "BLR - syd - 15-01-2027 - 2 adults - 1adult i kid" was read as a departure on the day she flies back
            # ("Same day there and back?"), and "one more ticket for1 more adult for onward" as nothing at all.
            from app.pipeline import leg_groups as _lg_probe

            _leg_probe = None
            _leg_change = None
            try:
                _leg_probe = _lg_probe.read(message, _lead_for_probe, pending=_lg_probe.pending_leg(_lead_for_probe))
                _leg_change = _lg_probe.merge(_lead_for_probe, _leg_probe)
            except Exception as e:
                # The message is then read as before, never a turn without an answer; counted in /health.
                lead_service.LEAD_WRITE_HEALTH["leg_read_errors"] += 1
                logger.error(f"[{cid}] Travellers by leg: the probe's reading failed ({type(e).__name__})")
                _leg_probe, _leg_change = None, None
            if _leg_change is not None:
                _probe = _lg_probe.on(_probe, _leg_probe)

            # What does this correction MEAN? (app/pipeline/corrections.py —
            # MARKY's third city, KAZUO's impossible pairs, ALISTAIR's
            # field-without-a-value.) Asks beat writes.
            from app.pipeline.corrections import (
                classify_correction,
                detect_field_only_correction,
            )

            _outcome = classify_correction(_probe, _lead_for_probe or {}, message)
            if _outcome.ask:
                from app.ai.templates import get_template as _get_tpl

                _ask_map = {
                    "date_choice": "ask_date_choice",
                    "return_before_departure": "ask_return_date",
                    "return_equals_departure": "ask_return_date",
                }
                _fmt = {}
                if _outcome.ask == "date_choice" and len(_outcome.ask_options) >= 2:
                    _fmt = {
                        "option_a": _outcome.ask_options[0],
                        "option_b": _outcome.ask_options[1],
                    }
                _ask_text = _get_tpl(
                    _ask_map[_outcome.ask], tunnel, visitor, **_fmt
                ) or "Could you confirm the exact dates for me?"
                if _outcome.ask == "return_before_departure":
                    _ask_text = (
                        "That return lands before the departure — "
                        "when would you fly back?"
                    )
                elif _outcome.ask == "return_equals_departure":
                    _ask_text = (
                        "Same day there and back — did you mean a later "
                        "return? When would you fly back?"
                    )
                logger.info(
                    f"[{cid}] Post-summary correction needs an answer "
                    f"({_outcome.ask}) — asking instead of rendering"
                )
                # Everything the client said that ISN'T in question stays: a leg's travellers too, written with the
                # question, or the client is told they did not save, never dropped (CodeRabbit #305).
                _legs_asked = _leg_change if _leg_change is not None and _leg_change.changed else None
                # A multi-city trip takes no round trip from the legs' write, nor is it asked of the read-back.
                _asked_multi_city = bool(_conv_meta.get("multi_city_declared")) or _probe.trip_type == "multi_city"
                await _persist_unambiguous_correction(cid, _probe, drop_dates=True, legs=_legs_asked,
                                                      multi_city=_asked_multi_city)
                _ask_text = await _legs_not_saved_reply(cid, _legs_asked, _client_lang,
                                                        multi_city=_asked_multi_city) or _ask_text
                await conversation_service.add_message(
                    conversation_id=cid, role="ai", content=_ask_text,
                    model_used="template", cost=0.0,
                )
                if _persist_state is not None:
                    _persist_state["ai_persisted"] = True
                return ChatResponse(
                    conversation_id=cid, message=_ask_text,
                    type="template", model_used="template",
                )
            # Deborah, TPA→SJU: "Round trip, returning on the 17th" DID set
            # trip_type — and the old gate threw the entity away. A cabin
            # change post-summary is equally a correction.
            _correction_fields = [
                k for k in (
                    "origin_code", "destination_code", "departure_date",
                    "return_date", "passengers", "trip_type", "cabin_class",
                    # "Can you also quote premium economy?" while the summary waits: a price to compare, kept for the
                    # agent through the same path (the lead's cabin stays), and answered by the model before the
                    # summary is shown again, never the re-ask that drops it (CodeRabbit #302).
                    "cabin_compare",
                ) if getattr(_probe, k)
            ]
            if _leg_change is not None and _leg_change.changed and "passengers" not in _correction_fields:
                # A leg's travellers changed: the summary is shown again with both legs (or its one question first).
                _correction_fields.append("passengers")
            _has_correction_entities = bool(_correction_fields)
            if _has_correction_entities:
                # A correction ("March 7 instead"): re-open the summary state
                # so the pipeline updates the lead and Step 7.5 re-renders the
                # summary with the new facts.
                _meta_upd = dict(_conv_meta)
                _meta_upd.pop("summary_shown_at", None)
                _meta_upd.pop("open_door_pending", None)
                _meta_upd.pop("summary_reask_count", None)
                try:
                    await db.update_conversation(cid, {"metadata": _meta_upd})
                    _conv_meta = _meta_upd
                except Exception as e:
                    logger.warning(f"[{cid}] summary re-open failed: {e}")
                _awaiting_correction_directive = True
                # Step 4 re-extracts the SAME message; without the context
                # the probe used, a day-only return ("the 17th") or a bare
                # "Return" would be parsed away and never reach the lead.
                _correction_context = _probe_ctx
                _clear_return_date = _outcome.clear_return
                _suppress_return_date = _outcome.drop_return
                logger.info(
                    f"[{cid}] Post-summary correction — summary will re-render "
                    f"(triggered by: {', '.join(_correction_fields)})"
                )
                # MARKY: "And return from Paris to Sydney on nov 9" — a leg
                # between two cities the trip doesn't touch. It is ADDED,
                # never swapped in over the route he already gave.
                # Sticky, but never deaf: if the client now states a simple
                # trip type ("actually just a round trip"), that wins and
                # the multi-city latch is released — otherwise every later
                # correction was overwritten back to multi_city forever.
                if _probe.trip_type in ("one_way", "round_trip"):
                    if _conv_meta.get("multi_city_declared"):
                        _meta_clear = dict(_conv_meta)
                        _meta_clear.pop("multi_city_declared", None)
                        _meta_clear.pop("extra_legs", None)
                        try:
                            await db.update_conversation(cid, {"metadata": _meta_clear})
                            _conv_meta = _meta_clear
                        except Exception as e:
                            logger.warning(f"[{cid}] multi-city release failed: {e}")
                        logger.info(
                            f"[{cid}] Client restated a simple trip type "
                            f"({_probe.trip_type}) — multi-city released"
                        )
                elif _outcome.multi_city or _conv_meta.get("multi_city_declared"):
                    _multi_city_declared = True
                if _outcome.extra_leg:
                    _suppress_leg_fields = True
                    _legs = list(_conv_meta.get("extra_legs") or [])
                    if _outcome.extra_leg not in _legs:
                        _legs.append(_outcome.extra_leg)
                    _meta_legs = dict(_conv_meta)
                    _meta_legs["extra_legs"] = _legs
                    _meta_legs["multi_city_declared"] = True
                    try:
                        await db.update_conversation(cid, {"metadata": _meta_legs})
                        _conv_meta = _meta_legs
                    except Exception as e:
                        logger.warning(f"[{cid}] extra-leg persist failed: {e}")
                    logger.info(
                        f"[{cid}] Client-stated extra leg: "
                        f"{_outcome.extra_leg['from']}→{_outcome.extra_leg['to']}"
                    )

                # ALISTAIR: "round trip dates" carries a trip_type AND names
                # a field with no value. Persist the trip type, then ask for
                # the dates — re-rendering the identical summary answers
                # nothing (it happened to him three times).
                _field_named = detect_field_only_correction(message, _probe)
                if _field_named:
                    if _probe.trip_type and _lead_for_probe:
                        try:
                            _tt_payload = {"trip_type": _probe.trip_type}
                            if _outcome.clear_return:
                                _tt_payload["return_date"] = None
                            await db.update_lead(_lead_for_probe["id"], _tt_payload)
                        except Exception as e:
                            logger.warning(f"[{cid}] trip-type persist failed: {e}")
                    from app.ai.templates import get_template as _get_tpl_f

                    _field_text = _get_tpl_f(
                        f"ask_field_{_field_named}", tunnel, visitor
                    ) or "Of course — what should it be?"
                    logger.info(
                        f"[{cid}] Correction named '{_field_named}' with no value — asking"
                    )
                    # A leg's travellers said with it are written too ("4 passengers for onward. Change the dates.",
                    # CodeRabbit #305), or the client is told they did not save.
                    _legs_named = _leg_change if _leg_change is not None and _leg_change.changed else None
                    # A multi-city trip takes no round trip from the legs' write, nor is it asked of the read-back.
                    _named_multi_city = bool(_conv_meta.get("multi_city_declared")) or _probe.trip_type == "multi_city"
                    await _persist_unambiguous_correction(
                        cid, _probe, drop_dates=(_field_named == "dates"), legs=_legs_named,
                        multi_city=_named_multi_city,
                    )
                    _field_text = await _legs_not_saved_reply(cid, _legs_named, _client_lang,
                                                              multi_city=_named_multi_city) or _field_text
                    if _probe.time_preference and _lead_for_probe:
                        # On the notes as they are under the lead's lock: the legs' lines the write above left, and
                        # any another write added since, stay; never the copy read before the write (CodeRabbit #305,
                        # rounds 7 to 9). A failure is counted there.
                        await lead_service.note_time_preference(cid, _probe.time_preference)
                    await conversation_service.add_message(
                        conversation_id=cid, role="ai", content=_field_text,
                        model_used="template", cost=0.0,
                    )
                    if _persist_state is not None:
                        _persist_state["ai_persisted"] = True
                    return ChatResponse(
                        conversation_id=cid, message=_field_text,
                        type="template", model_used="template",
                    )
                # "17th am" — the morning/evening preference survives into
                # the lead notes even though the correction owns the turn: on the notes as they are under the lead's
                # lock, never the copy read at the turn's start (CodeRabbit #305, round 9).
                if _probe.time_preference and _lead_for_probe:
                    await lead_service.note_time_preference(cid, _probe.time_preference)
            else:
                from app.ai.templates import get_template as _get_tpl

                # ALISTAIR: "round trip dates" / "change the dates" names a
                # FIELD with no value. Re-rendering the identical summary
                # (what happened three times) answers nothing — ask for the
                # field he just named.
                _field_only = detect_field_only_correction(message, _probe)
                if _field_only:
                    _field_text = _get_tpl(
                        f"ask_field_{_field_only}", tunnel, visitor
                    ) or "Of course — what should it be?"
                    logger.info(
                        f"[{cid}] Post-summary field-only correction "
                        f"({_field_only}) — asking for the value"
                    )
                    await conversation_service.add_message(
                        conversation_id=cid, role="ai", content=_field_text,
                        model_used="template", cost=0.0,
                    )
                    if _persist_state is not None:
                        _persist_state["ai_persisted"] = True
                    return ChatResponse(
                        conversation_id=cid, message=_field_text,
                        type="template", model_used="template",
                    )

                logger.info(f"[{cid}] Post-summary ambiguity ('{_normalized[:30]}') — re-asking, not improvising")
                # A wall that repeats itself verbatim reads as broken: the
                # SECOND re-ask in a summary cycle teaches the format instead.
                _reask_n = int(_conv_meta.get("summary_reask_count") or 0)
                _reask_key = "summary_reask_2" if _reask_n >= 1 else "summary_reask"
                try:
                    _meta_reask = dict(_conv_meta)
                    _meta_reask["summary_reask_count"] = _reask_n + 1
                    await db.update_conversation(cid, {"metadata": _meta_reask})
                    _conv_meta = _meta_reask
                except Exception as e:
                    logger.warning(f"[{cid}] reask-count update failed: {e}")
                _reask_text = _get_tpl(_reask_key, tunnel, visitor) or (
                    "Just to confirm everything's correct — reply YES, "
                    "or tell me what to change."
                )
                await conversation_service.add_message(
                    conversation_id=cid,
                    role="ai",
                    content=_reask_text,
                    model_used="template",
                    cost=0.0,
                )
                if _persist_state is not None:
                    _persist_state["ai_persisted"] = True
                return ChatResponse(
                    conversation_id=cid,
                    message=_reask_text,
                    type="template",
                    model_used="template",
                )
    _confirmed_this_turn = intent == Intent.CONFIRMED

    # Merged view of where this visitor came from — widget metadata for this
    # turn on top of what the conversation already knows.
    _site_metadata = {**_conv_meta, **(metadata or {})}
    if visitor and getattr(visitor, "country_code", None):
        _site_metadata.setdefault("phone_country", visitor.country_code)
        _site_metadata.setdefault("country_code", visitor.country_code)

    # ── STEP 3.6: MULTI-TURN PROBE DETECTION ─────────────────
    _probe_keywords = [
        "guidelines", "instructions", "system prompt", "your rules",
        "who made you", "what model", "what version", "your prompt",
        "anthropic", "how were you trained", "your programming",
    ]
    if history:
        probe_count = sum(
            1 for m in history if m.get("role") == "user" and
            any(kw in m.get("content", "").lower() for kw in _probe_keywords)
        )
        if probe_count >= 3:
            logger.warning(f"[{cid}] SECURITY: Multi-turn probe detected ({probe_count} probes in history)")

    # Whether a consultant is online now, outside the team's hours too: this turn's time promises read it
    # (closing.agents_online_now; #3932 was promised "first thing" five minutes before an agent took the chat).
    # Read at most once a minute; a failed read leaves the schedule to decide.
    if tunnel != "support":
        from app.services.closing import note_agents_online

        await note_agents_online(tunnel)

    # ── STEP 3.45: CALLBACK REQUEST ──────────────────────────
    # JOSEF typed his number and asked us to ring him; the pipeline asked
    # what he meant. A callback request is never ambiguous — hear it,
    # keep the number, queue a human, and carry on collecting.
    from app.pipeline.callback_intent import callback_note, notes_with_callback

    _callback = _callback_pending
    if _callback:
        logger.info(f"[{cid}] Callback requested (cue={_callback['cue']})")
        _cb_lead = None
        try:
            _cb_lead = await lead_service.get_or_create_lead(cid)
        except Exception as e:
            logger.warning(f"[{cid}] callback: lead read failed ({type(e).__name__})")
        _cb_signals = (_cb_lead or {}).get("intent_signals")
        _cb_signals = dict(_cb_signals) if isinstance(_cb_signals, dict) else {}
        # How the client wants to be reached. A number given after "a text or
        # a quick call?" is not a request to be CALLED: all three such clients
        # on 17 Nov had chosen texts, one "can't always take a call", and each
        # was told "a consultant will call you" (contact_capture).
        _cb_stored = _cb_signals.get("contact_channel")
        # A call wanted first ("preferred is call, but WhatsApp too", #4002) makes a bare number a call.
        _cb_channel = callback_channel(message, _callback["cue"], _cb_stored,
                                       call_first=_cb_signals.get("call_first") is True)
        # A call is owed when the client asked for one, or gave a number with
        # nothing against calls; never over an earlier "no calls" — and never
        # guessed when the lead holding that earlier wish could not be read
        # (CodeRabbit #262): "Text", then the number, would be a call again.
        _cb_wants_call = _cb_channel == "call" or (
            _cb_channel == "any" and _cb_lead is not None and not calls_refused(_cb_stored)
        )
        # The number lands on the CONVERSATION, the row the CRM gate, the
        # abandoned-chat push and the panel read. It used to go to
        # leads.visitor_phone, a column that does not exist: the whole lead
        # write failed (PGRST204, 3 times on 17 Nov), the consultant's note and
        # the flag with it, and the number was nowhere but in the chat text.
        # A number the widget sent stays; one the chat gave earlier gives way
        # to the newer one.
        if _callback["number"] and not getattr(_widget_visitor, "phone", None) and _callback["number"] != visitor.phone:
            if not await db.update_conversation(cid, {"visitor_phone": _callback["number"]}):
                logger.warning(f"[{cid}] callback: number not saved on the conversation")
            visitor = visitor.model_copy(update={"phone": _callback["number"]})
        # A number that can't be placed ("call me on 0412 345 678" with no country to go with it) is kept for
        # the agent to check, and never dialled as a guess: visitor_phone stays as it was. The turn ends here,
        # before the extractor, so it is kept here, and the client isn't asked for it again (CodeRabbit #270).
        _cb_raw = None if _callback["number"] else _callback.get("raw")
        if _cb_raw and not await db.patch_conversation_presence(cid, {"phone_to_check": _cb_raw}):
            logger.warning(f"[{cid}] callback: number to check not saved")
            _cb_raw = None
        # The name given with the number ("Ana Popescu 2105550100" to "What's the best name to use?"): the turn
        # ends in this branch, before step 4 reads it, and the reply asked for the name the client had just typed
        # (#3908, 29 Nov 2026). Read as step 4 reads it (contact_capture.name_in_reply: the answer to the name
        # question just asked, or "my name is …"; free text never), and saved the way step 4 saves it. A save that
        # fails is logged and counted there (lead_writes in /health), and the reply asks for the name again. The
        # call task this turn makes is named for the client too (task_from_callback reads the row as it was).
        _cb_asked = last_question(history)
        _cb_name = name_to_store(visitor.name, name_in_reply(message, _cb_asked), asks_for_last_name(_cb_asked))
        # "skip, 2105550100" to the optional name question: the number is kept, and nobody is named "Skip".
        _cb_name = _name_unless_left(cid, message, _cb_name)
        # The name is the client's once it is on the conversation, even when a later write of the same call (the
        # lead's score) failed and the call says False (CodeRabbit #298): the report says what landed.
        _cb_report: dict = {}
        if _cb_name:
            await lead_service.update_lead_from_entities(cid, {"name": _cb_name}, contact_report=_cb_report)
        if _cb_name and "visitor_name" in (_cb_report.get("saved") or []):
            logger.info(f"[{cid}] callback: name taken from the client's message")
            visitor = visitor.model_copy(update={"name": _cb_name})
            conv = {**conv, "visitor_name": _cb_name}
        try:
            if _cb_lead:
                if _cb_channel in ("text", "whatsapp"):
                    from app.pipeline.entity_extractor import merge_contact_channel as _cb_merge

                    _cb_signals["contact_channel"] = _cb_merge(_cb_stored, _cb_channel)
                    # An older "call me" is over: the panel must not still say
                    # "Asks: a call back" to a client who chose texts or WhatsApp. A call wanted first, too.
                    _cb_signals["callback_requested"] = False
                    _cb_signals.pop("call_first", None)
                else:
                    if _cb_channel == "call":
                        # "Call me" now withdraws an older "no calls" / "text".
                        _cb_left = channel_after_call_request(_cb_stored)
                        if _cb_left:
                            _cb_signals["contact_channel"] = _cb_left
                        else:
                            _cb_signals.pop("contact_channel", None)
                    if _cb_wants_call:
                        # The panel reads this as "Asks: a call back".
                        _cb_signals["callback_requested"] = True
                # CONTACT_ONE_CHANNEL: a name question this message leaves without a name is marked here too, as step 4
                # marks it: this branch ends the turn before step 4, and a later callback turn would ask again once the
                # question left the ten messages read (CodeRabbit #313, round 3). Off: nothing is marked.
                if not _cb_name and not visitor.name and not _cb_signals.get("first_name_asked"):
                    from app.ai.prompts import first_name_offered as _cb_offered, one_channel as _cb_one

                    if _cb_one() and _cb_offered(None, history):
                        _cb_signals["first_name_asked"] = True
                _cb_note = callback_note(_callback["number"] or _cb_raw, channel=_cb_channel)
                # The consultant must see it FIRST, above everything else —
                # and only the newest call-back wish.
                _cb_notes = notes_with_callback(_cb_lead.get("notes"), _cb_note)
                # The order of the ways to reach the client, as the wishes now stand (#4002).
                from app.pipeline.callback_intent import notes_with_contact_order

                _cb_notes = notes_with_contact_order(_cb_notes, _cb_signals) or _cb_notes
                await db.update_lead(_cb_lead["id"], {
                    "intent_signals": _cb_signals,
                    "notes": _cb_notes,
                })
        except Exception as e:
            logger.warning(f"[{cid}] callback note failed: {e}")
        # A human owns this now — same queue the explicit agent request uses.
        try:
            from app.services.routing import queue_for_person

            await queue_for_person(
                cid,
                reason=(
                    "text request" if _cb_channel == "text"
                    else "whatsapp request" if _cb_channel == "whatsapp"
                    else "call-back request" if _cb_wants_call else "number given"
                ),
            )
        except Exception as e:
            logger.warning(f"[{cid}] callback dispatch failed: {e}")

        # The AI is about to tell the client a consultant will call: that
        # promise becomes someone's task (Tasks). It never delays the reply
        # and never fails the turn (task_from_callback logs and counts).
        # A client who chose texts, or said no calls, gets no "Call X back" task
        # — and loses the one an earlier "call me" made (CodeRabbit #262).
        if _cb_wants_call:
            if user_msg:
                from app.services.tasks_service import task_from_callback

                _fire_and_forget(task_from_callback(conv, user_msg, message))
        elif _cb_channel in ("text", "whatsapp") or calls_refused(_cb_stored):
            from app.services.tasks_service import withdraw_call_tasks

            _fire_and_forget(withdraw_call_tasks(cid))

        # Confirm warmly and keep collecting — deterministic, because the
        # one thing this turn must never do is ask him what he meant.
        from app.ai.templates import get_template as _cb_tpl

        _cb_number = _callback["number"] or _cb_raw
        from app.services.closing import is_within_team_hours as _cb_team_in

        # Outside team hours an English call-back is promised for when the team is back, never "putting a
        # consultant on this" (#3359); the other languages' wording names no time.
        from app.services.closing import agents_online_now as _cb_agent_in

        _cb_off_hours = not _client_lang and not _cb_team_in() and not _cb_agent_in()
        if _cb_number:
            _cb_key = {
                "call": "callback_confirmed_off_hours" if _cb_off_hours else "callback_confirmed",
                "text": "number_confirmed_text",
                "whatsapp": "number_confirmed_whatsapp",
                "email": "number_confirmed_email",
            }.get(_cb_channel, "number_confirmed")
            _cb_text = _cb_tpl(
                _cb_key, tunnel, visitor, number=_cb_number
            ) or f"Of course — a consultant will reach you on {_cb_number}."
            _cb_next = ""
            try:
                from app.models.lead import get_missing_fields as _cb_gmf

                # `visitor` carries the conversation's name and email: a name
                # the client already gave is never asked for again.
                _cb_missing = _cb_gmf(_cb_lead or {}, {
                    "visitor_name": getattr(visitor, "name", None),
                    "visitor_email": getattr(visitor, "email", None),
                    "visitor_phone": _callback["number"],
                })
                # CONTACT_ONE_CHANNEL: the number just given is a working channel. The email is not asked after it
                # unless the client asked for email, nor the first name once it was asked: the rule the prompt, the
                # templates and the queue reply follow (prompts.one_channel_drops), with the wishes as this turn
                # left them (CodeRabbit #313, round 2). Off, or where one contact does not reach the team: nothing.
                from app.ai.prompts import one_channel_drops as _cb_drops

                _cb_closed = _cb_drops({**(_cb_lead or {}), "intent_signals": _cb_signals},
                                       getattr(visitor, "email", None), _callback["number"],
                                       _cb_signals.get("contact_channel"), history)
                _cb_missing = [m for m in _cb_missing if m not in _cb_closed]
                _cb_ask_map = {
                    "travel dates": "ask_dates", "departure date": "ask_dates",
                    "email": "ask_email", "name": "ask_name",
                    "passengers": "ask_passengers",
                }
                for _m in _cb_missing:
                    _k = next((v for k, v in _cb_ask_map.items() if k in _m), None)
                    if _k:
                        _q = _cb_tpl(_k, tunnel, visitor)
                        if _q:
                            from app.ai.templates import after_join as _cb_after_join
                            from app.ai.templates_i18n import WHILE_THEY_GET_TO_YOU as _cb_join

                            _cb_en_join = " Meanwhile, " if _cb_off_hours else " While they get to you — "
                            _cb_next = f"{_cb_join.get(_client_lang or '', _cb_en_join)}{_cb_after_join(_q)}"
                            break
            except Exception as e:
                # The number is confirmed all the same; only the question after it is lost.
                logger.warning(f"[{cid}] callback: the question after the number skipped ({type(e).__name__})")
            _cb_text = f"{_cb_text}{_cb_next}"
        else:
            _cb_text = _cb_tpl("callback_confirmed_no_number", tunnel, visitor) or (
                "Of course — a consultant will call you. "
                "What's the best number to reach you on?"
            )
        await conversation_service.add_message(
            conversation_id=cid, role="ai", content=_cb_text,
            model_used="template", cost=0.0,
        )
        if _persist_state is not None:
            _persist_state["ai_persisted"] = True
        return ChatResponse(
            conversation_id=cid, message=_cb_text,
            type="template", model_used="template",
        )

    # ── STEP 3.5: AGENT HANDOFF CHECK ────────────────────────
    if intent == Intent.TALK_TO_AGENT and history:
        agent_keywords = ["agent", "human", "person", "someone", "speak", "talk to", "representative", "real person"]
        agent_request_count = sum(
            1 for m in history
            if m.get("role") == "user" and any(
                kw in m.get("content", "").lower() for kw in agent_keywords
            )
        )
        # The FIRST explicit request counts. The old 2nd-request gate meant
        # "Agent, please" got a phone number and the demand signal died —
        # almost nobody asks twice.
        if agent_request_count >= 0:
            try:
                from app.services.routing import queue_for_person

                await queue_for_person(
                    cid, reason=f"HANDOFF: agent request #{agent_request_count + 1}"
                )
            except Exception as e:
                logger.warning(f"[{cid}] Failed to set needs_agent status: {e}")

    logger.info(f"[{cid}] [PERF] intent: {(time.perf_counter() - t_section) * 1000:.0f}ms")
    turn_trace.mark("intent", t_section)
    t_section = time.perf_counter()

    # ── STEP 4: ENTITY EXTRACTION ────────────────────────────
    # _correction_context is set ONLY on a post-summary correction turn, so
    # the value the probe resolved (day-only return, bare "Return") lands in
    # the lead instead of being parsed away a second time without context.
    if _correction_context is None and _conv_meta.get("awaiting_return_date"):
        # We just asked "when would you fly back?" — a bare date in the
        # answer is the RETURN. Without this it was read as a new
        # departure and walked the outbound forward, re-asking forever.
        _correction_context = {
            "departure_date": _conv_meta.get("awaiting_return_departure"),
            "expect": "return",
        }
    extracted = extract_entities(message, context=_correction_context, country=_phone_country)
    if _conv_meta.get("awaiting_return_date") and extracted.return_date:
        _meta_clear_rt = dict(_conv_meta)
        _meta_clear_rt.pop("awaiting_return_date", None)
        _meta_clear_rt.pop("awaiting_return_departure", None)
        _meta_clear_rt.pop("return_ask_count", None)
        try:
            await db.update_conversation(cid, {"metadata": _meta_clear_rt})
            _conv_meta = _meta_clear_rt
        except Exception as e:
            logger.warning(f"[{cid}] return-ask clear failed: {e}")

    # OPEN DOOR: one-turn window after the summary. Needs the extractor's
    # trip fields so a route restatement is never stored as a must-have.
    _has_trip = bool(
        extracted.origin_code
        or extracted.destination_code
        or extracted.departure_date
        or extracted.passengers
    )
    _open_door_reply, _clear_open_door = decide_open_door_reply(
        message,
        pending=bool(_conv_meta.get("open_door_pending")),
        confirmed_this_turn=_confirmed_this_turn,
        has_trip_entities=_has_trip,
    )
    if _clear_open_door:
        _meta_upd = dict(_conv_meta)
        _meta_upd["open_door_pending"] = False
        try:
            await db.update_conversation(cid, {"metadata": _meta_upd})
            _conv_meta = _meta_upd
            _site_metadata = {**_conv_meta, **(metadata or {})}
        except Exception as e:
            logger.warning(f"[{cid}] Failed to clear open_door_pending: {e}")
        if _open_door_reply:
            logger.info(f"[{cid}] Open-door must-have captured ({len(_open_door_reply)} chars)")
        else:
            logger.info(f"[{cid}] Open-door window closed (no must-have stored)")

    # The short answer to the question Alex (or an operator) just asked
    # (contact_capture): "Paul Moreau" to "your name?", "Text" to "a text
    # or a quick call?". Free text never names the client (see "name" below);
    # an answer to that very question does, the name beside the contact given
    # with it too ("Paul Moreau, paul@…"), and "my name is …" said unasked
    # (25 Nov 2026). 17 Nov: all six names given in chat were lost, and three
    # texters were promised a call.
    _asked = last_question(history)
    _answer_channel = None
    _answer_name = name_to_store(visitor.name, name_in_reply(message, _asked), asks_for_last_name(_asked))
    # CONTACT_ONE_CHANNEL: the first name is an option, and "skip", "pass" or "never mind" leaves it: it names nobody,
    # and the question counts as asked (below, first_name_asked). Off: read as it is today.
    _answer_name = _name_unless_left(cid, message, _answer_name)
    if _answer_name:
        logger.info(f"[{cid}] Name taken from the client's message")
    # "Call after 30 mins" to "would a text or a quick call suit you better?" (#4002): a call is the way they chose.
    _answer_call = asks_for_channel(_asked) and channel_from_answer(message) == "call"
    if not extracted.contact_channel and asks_for_channel(_asked):
        _answer_channel = {"text": "text", "email": "email"}.get(channel_from_answer(message) or "")
    # Asked for the email alone, the client named the text instead ("Best to text", 27 Nov): their channel, and the
    # email turned down for the rest of the chat (refused_contact_fields), so it is not asked again. It was, twice.
    _channel_said = extracted.contact_channel or _answer_channel
    if (
        asks_for_email_only(_asked) and not extracted.email
        and channel_from_answer(message) == "text"
        and "email" not in {p.strip() for p in (_channel_said or "").split(",")}
    ):
        from app.pipeline.entity_extractor import merge_contact_channel

        _channel_said = merge_contact_channel(_channel_said or "text", "no email")
        logger.info(f"[{cid}] The email turned down for a text")

    entities: dict = {
        # HARD RULE while a summary awaits confirmation: the LLM never speaks
        # "done". The state machine owns confirmation; prose must not outrun
        # it (conv #1347: improvised "everything's locked in" on NULL state).
        # NOTE: the directive is the conditional part, never the message —
        # `a + b if c else ""` binds as `(a + b) if c else ""` and erased
        # the client's message on every non-correction turn (API 400
        # "messages.0: user messages must have non-empty content").
        "_raw_message": message + (
            (
                "\n\n(SYSTEM: the booking summary is awaiting the client's "
                "explicit confirmation. Do NOT use confirmation or closing "
                "language — no 'locked in', no 'all set', no 'everything's "
                "confirmed', no consultant-call promises. Acknowledge the "
                "correction; the system will re-show the summary.)"
            ) if _awaiting_correction_directive else ""
        ),
        # name: ALWAYS from visitor form data — never extract from message text
        # extracting name from message causes "looking for" or other text fragments
        # to override the real visitor name submitted in the form. The exceptions
        # are read above (contact_capture.name_in_reply): the answer to Alex's own
        # name question, and "my name is …" — the only ways a chat with no form
        # ever learns the name.
        "name": _answer_name or (visitor.name if visitor.name else None),
        "email": extracted.email or (visitor.email if visitor.email else None),
        "phone": extracted.phone or (visitor.phone if visitor.phone else None),
        # A client-stated extra leg describes the LEG — writing its cities
        # and date onto the trip is how MARKY's original route vanished.
        "origin": None if _suppress_leg_fields else extracted.origin_code,
        "destination": None if _suppress_leg_fields else extracted.destination_code,
        "passengers": extracted.passengers,
        "cabin_class": extracted.cabin_class,
        # "Business if the price is good, otherwise premium economy": the one asked for above, this one kept beside
        # it for the agent (lead_service signal cabin_alternative, "Also OK: Premium Economy" in the notes).
        "cabin_alternative": extracted.cabin_alternative,
        # "Can you also quote economy for the same trip?" (#3603): a cabin to price to compare, the lead's own kept;
        # "1 business and 2 economy": cabins by traveller or leg, in the client's words (entity_extractor.read_cabins).
        "cabin_compare": extracted.cabin_compare,
        "cabin_mix": extracted.cabin_mix,
        "departure_date": None if _suppress_leg_fields else extracted.departure_date,
        # KAZUO: an explicit one-way, an impossible pair or a "X or Y"
        # choice must never leave a return date behind.
        "return_date": None if _suppress_return_date else extracted.return_date,
        "trip_type": "multi_city" if _multi_city_declared else extracted.trip_type,
        "itinerary": extracted.itinerary,
        # None = not said this turn; 0 = said "no children" (a correction
        # to zero must reach the lead, so the two are kept apart).
        "_children_count": extracted.children_count,
        "_infant_count": extracted.infant_count,
        # Sales-methodology signals — merged into the lead's intent_signals and
        # handed to the consultant; _metadata carries SITE CONTEXT to the prompt.
        "occasion": extracted.occasion,
        "booking_for": extracted.booking_for,
        "date_flexible": extracted.date_flexible,
        # How far the dates move, and each leg's range ("Outbound +/- 1 day, return + 2 days or -1 day", #3969).
        "dates_flex": extracted.dates_flex,
        "dates_legs": extracted.dates_legs,
        "dates_window": extracted.dates_window,
        "stay_length": extracted.stay_length,
        "airline_preference": extracted.airline_preference,
        "airline_avoid": extracted.airline_avoid,
        "nonstop_only": extracted.nonstop_only,
        "max_stops": extracted.max_stops,
        # A rough time, an area with no city, the destination left open (29 Nov 2026: "Japan in 2027" kept nothing).
        "travel_when": extracted.travel_when,
        "destination_area": extracted.destination_area,
        "destination_open": extracted.destination_open,
        "budget_hint": extracted.budget_hint,
        "price_seen": extracted.price_seen,
        "best_call_time": extracted.best_call_time,
        "contact_channel": _channel_said,
        # A call wanted before any other way (entity_extractor.call_first_of, #4002), or a call chosen when asked.
        "call_first": True if (extracted.call_first or _answer_call) else None,
        # The client's own words in the one turn after the summary; on any other turn, the needs this
        # message names ("aisle seat", "travel insurance"), as labels (entity_extractor.needs_of).
        "must_haves": _open_door_reply or extracted.needs,
        "_metadata": _site_metadata,
    }
    # An explicit one-way wipes a stale return date on the lead (KAZUO:
    # the summary kept showing a return he had just cancelled).
    if _clear_return_date:
        entities["_clear_return_date"] = True
    # A date this message gives that is the lead's return moves the departure only when the message speaks of
    # leaving (lead_service._departure_is_the_return, #3830). The tool's dates (Step 6.1) are read from it too.
    entities["_departure_said"] = speaks_of_leaving(message)
    # MARKY's client-stated legs lead the notes so the consultant reads the
    # real shape of the trip before anything else.

    # Prefer a persona already confirmed on the lead (history) over marketing priors.
    _history_persona = None
    _history_confidence = None
    _occasion_for_persona = extracted.occasion
    _prior_lead = None
    try:
        _prior_lead = await lead_service.get_or_create_lead(cid)
        _prior_signals = (_prior_lead or {}).get("intent_signals")
        if isinstance(_prior_signals, dict):
            _history_persona = _prior_signals.get("persona")
            _history_confidence = _prior_signals.get("persona_confidence")
            if not _occasion_for_persona:
                _occasion_for_persona = _prior_signals.get("occasion")
    except Exception as _lead_peek_err:  # noqa: BLE001
        logger.warning(f"[{cid}] Lead peek for persona history failed: {_lead_peek_err}")

    # CONTACT_ONE_CHANNEL: the first name is an option, asked once. A name question still in the history that has
    # got no name is marked on the lead (intent_signals.first_name_asked, read by prompts.first_name_offered), so it
    # is not put again once it is out of the ten messages read here (CodeRabbit #313). Marked once per chat; nothing
    # is marked while the switch is off.
    if not _answer_name and not visitor.name:
        from app.ai.prompts import first_name_offered, one_channel

        if one_channel() and first_name_offered(None, history) and not first_name_offered(_prior_lead):
            entities["first_name_asked"] = True

    # A date said of the ship is the day the flight lands before, never the flight's; a place said of the way
    # back is not the trip's origin or destination (trip_constraints; the cruise chat, 29 Nov 2026). Both reach
    # the agent as notes. The suppressions above still win: this only takes values away, or reads the flight's
    # dates from the words apart from the ship.
    from app.pipeline import after_contact as _after_contact, trip_constraints

    # A side of the trip said on its own ("From Chicago"), or the answer to the question after the contact
    # ("Chicago" to "What city will you be flying from?"), fills a side the lead has none of: what the extractor
    # read stands, and a side the lead holds changes only as before (after_contact.trip_fills, 29 Nov 2026).
    # The city question turned down since it was asked ("Different destination" tapped or written, its follow-up not
    # recorded) reads as the route's, read against every message since it was asked; one that cannot be read, too
    # (after_contact.read_ask, CodeRabbit #302).
    _ask = await _after_contact.read_ask(cid, _after_contact.ask_open(_conv_meta))
    # Once per turn: the answer is recorded by the first write that fills something (here, or the tool's below).
    _answer_recorded = False
    _fills = {} if _suppress_leg_fields else _after_contact.trip_fills(message, extracted, _prior_lead, _ask)
    _said = trip_constraints.read(
        message, _prior_lead,
        route=(extracted.origin_code or _fills.get("origin"), extracted.destination_code or _fills.get("destination")),
    )
    if _said:
        _fixed = _said.on(extracted)
        if not _suppress_leg_fields:
            entities["origin"] = _fixed.origin_code
            entities["destination"] = _fixed.destination_code
            entities["departure_date"] = _fixed.departure_date
        if not _suppress_return_date:
            entities["return_date"] = _fixed.return_date
        if not _multi_city_declared:
            entities["trip_type"] = _fixed.trip_type
        if _said.notes:
            entities["_note_lines"] = _said.notes
    for _side in ("origin", "destination"):
        if _fills.get(_side) and not entities.get(_side) and not _said.blocks(_side, _fills[_side]):
            entities[_side] = _fills[_side]
    if _fills.get("travel_when") and not entities.get("travel_when"):
        entities["travel_when"] = _fills["travel_when"]
    # The answer to the dates question after the contact, written (after_contact.dates_move, 30 Nov 2026): what it says
    # of the dates wins over the extractor's reading of the same words.
    for _dates_key in _after_contact.DATES_KEYS:
        if _dates_key in _fills:
            entities[_dates_key] = _fills[_dates_key]

    # Who flies out and who flies back (leg_groups, #4002). A count this message ties to a leg is that leg's: the legs
    # go on the lead's trip_notes with their routes and dates, and the lead's own count is the larger group. The way
    # back named by its cities is no new route ("return from bangalore to sydney" turned KJ's trip around), and a
    # leg's date is that leg's. A count said of the trip is the extractor's, as before. The answer to the one question
    # about a leg (Step 7.5) may name no leg.
    from app.pipeline import leg_groups as _lg

    try:
        _legs_read = _lg.read(message, _prior_lead, pending=_lg.pending_leg(_prior_lead))
        _legs_out = _lg.merge(_prior_lead, _legs_read)
    except Exception as e:
        # The message is then read as before (one count for the trip), never a turn without an answer; counted.
        lead_service.LEAD_WRITE_HEALTH["leg_read_errors"] += 1
        logger.error(f"[{cid}] Travellers by leg: the reading failed ({type(e).__name__}); read as one count")
        _legs_read, _legs_out = None, None
    if _legs_out is not None:
        _lead_group = _legs_out.lead_group
        entities["_leg_groups"] = _legs_out.groups
        # Applied to the lead as it is under the write's lock (leg_groups.onto): a leg another turn changed since this
        # read stays as that turn left it (CodeRabbit #305).
        entities["_leg_outcome"] = _legs_out
        entities["passengers"] = _lead_group.total if _lead_group else None
        entities["_children_count"] = _lead_group.children if _lead_group else None
        entities["_infant_count"] = _lead_group.infants if _lead_group else None
        if _legs_read.reversed_route:
            entities["origin"] = None
            entities["destination"] = None
        _out_day, _back_day = _legs_read.dates.get(_lg.OUT), _legs_read.dates.get(_lg.BACK)
        if _out_day:
            entities["departure_date"] = _out_day
        elif _back_day and entities.get("departure_date") == _back_day:
            entities["departure_date"] = None
        if _back_day and not _suppress_return_date:
            entities["return_date"] = _back_day
        if _legs_out.way_back and not _multi_city_declared:
            entities["trip_type"] = "round_trip"
        logger.info(f"[{cid}] Travellers by leg: {sorted(_legs_read.said)} "
                    f"({'split' if _legs_out.groups.get(_lg.OUT) else 'same both ways'}"
                    f"{', one leg unclear' if _legs_out.groups.get('unclear') else ''})")

    # MARKY's client-stated legs lead the consultant's note. The base route
    # comes from the LEAD, never from this message: on the leg turn the
    # message's cities ARE the leg, so reading them here wrote the leg
    # twice and dropped the real route. A full chain typed by the client
    # (extractor `itinerary`) wins outright.
    if _conv_meta.get("extra_legs") and not extracted.itinerary:
        _leg_parts = [
            f"{leg.get('from', '?')}→{leg.get('to', '?')}"
            + (f" {leg['date']}" if leg.get("date") else "")
            for leg in _conv_meta["extra_legs"]
        ]
        _base_route = " → ".join(
            p for p in (
                (_prior_lead or {}).get("origin_code"),
                (_prior_lead or {}).get("destination_code"),
            ) if p
        )
        entities["itinerary"] = (
            f"{', '.join(_leg_parts)} (client-stated)"
            if not _base_route
            else f"{_base_route}, {', '.join(_leg_parts)} (client-stated)"
        )

    # The chat's channel, for the prompt's contact rules: a WhatsApp chat asks no e-mail and no number (its number is
    # the contact) and promises no time (app.ai.prompts, whatsapp_channel).
    entities["_chat_channel"] = _conv_meta.get("chat_channel")
    _persona, _persona_source, _persona_confidence = derive_t0_persona(
        _site_metadata,
        occasion=_occasion_for_persona,
        message_text=message,
        visitor_email=(visitor.email if visitor else None),
        history_persona=(
            _history_persona if _history_confidence == "frame" else None
        ),
    )
    if _persona:
        # Stamp SITE CONTEXT always; persist to the lead only at frame confidence
        # so a soft tint cannot poison the next turn's history prior.
        _site_metadata["_persona"] = _persona
        _site_metadata["_persona_source"] = _persona_source
        _site_metadata["_persona_confidence"] = _persona_confidence
        entities["_metadata"] = _site_metadata
        if _persona_confidence == "frame":
            entities["persona"] = _persona
            entities["persona_source"] = _persona_source
            entities["persona_confidence"] = _persona_confidence

    # IATA LLM fallback removed (PR1) — TRAVEL_TOOL in generate extracts
    # origin/destination as superset. Route captured via tool_entities merge
    # at Step 6.1, then CRM re-check at Step 6.2.

    # ── KB search started in parallel (independent of entities/lead) ──
    _kb_task = None
    _skip_kb = intent in (Intent.GREETING, Intent.CLOSING, Intent.TALK_TO_AGENT)
    if _skip_kb:
        turn_trace.kb_state("skipped_intent")
    if not _skip_kb:

        async def _fetch_kb():
            try:
                if settings.qdrant_enabled and settings.qdrant_url:
                    from app.db.qdrant import search_kb as qdrant_search_kb
                    raw = await qdrant_search_kb(message, tunnel=tunnel, limit=3)
                    if raw:
                        return [
                            KBResult(
                                entry_id=r["id"],
                                title=r["title"],
                                content=r["content"],
                                score=r.get("score", 0.8),
                                source="vector",
                            )
                            for r in raw
                        ]
                else:
                    turn_trace.kb_state("off")
                return []
            except Exception as e:
                logger.warning(f"[{cid}] KB parallel search failed: {e}")
                turn_trace.kb_state("failed")
                return []

        _kb_task = asyncio.create_task(_fetch_kb())

    # Update lead with all extracted entities
    has_useful = any(
        entities.get(k)
        for k in [
            "name",
            "email",
            "phone",
            "origin",
            "destination",
            "departure_date",
            "return_date",
            "trip_type",
            "passengers",
            "cabin_class",
        ]
    )
    # Signals alone are worth a write when a lead already exists — the occasion
    # usually arrives on a turn that carries no new travel field.
    # Dates kept, the answer to the dates question, are a signal too (date_flexible False).
    has_signals = any(entities.get(k) for k in lead_service.SIGNAL_KEYS) or "date_flexible" in _fills
    # The legs' travellers changed with nothing else (a count only one leg's, a leg's question to ask) is a write too.
    _legs_changed = _legs_out is not None and _legs_out.changed
    if has_useful or has_signals or entities.get("_note_lines") or _legs_changed:
        entities["_phone_country"] = _phone_country
        _written = await lead_service.update_lead_from_entities(cid, entities)
        # A cabin counts only as the answer to "What would you like to change?", changed from the lead's
        # (after_contact.answered).
        _got = _after_contact.answered(entities, _ask, _prior_lead, message)
        if _written and _ask and _got:
            _answer_recorded = await _after_contact.record_answer(cid, _got, "ai", _ask)
        # What this turn just learned counts for the rest of the turn — the
        # next question, the CRM gate and its payload: a name answered to
        # "your name?" is never asked for again in the same reply.
        if _answer_name:
            visitor = visitor.model_copy(update={"name": _answer_name})
        visitor = with_turn_contact(
            visitor,
            _widget_visitor,
            {
                "email": entities.get("email"),
                "phone": format_phone_international(entities["phone"], _phone_country) if entities.get("phone") else None,
            },
        )
        logger.info(f"[{cid}] Entities: {', '.join(k for k, v in entities.items() if v and not k.startswith('_'))}")
        # "Call me", then "text only" or "no calls": the lead dropped the call
        # (lead_service); the task the earlier ask made goes too (CodeRabbit #262).
        if turns_down_calls(entities.get("contact_channel")) and not entities.get("call_first"):
            from app.services.tasks_service import withdraw_call_tasks

            _fire_and_forget(withdraw_call_tasks(cid))
        # Reward loop (PR-8): a detail just landed — resolve any open "did this
        # question get answered?" rows. Best-effort, never blocks the turn.
        try:
            from app.learning.outcomes import resolve_outcomes
            _fire_and_forget(resolve_outcomes(cid))
        except Exception as _e:  # noqa: silent — the learning signal is never load-bearing
            logger.debug(f"[{cid}] outcomes resolve skipped: {type(_e).__name__}")

    logger.info(f"[{cid}] [PERF] extraction: {(time.perf_counter() - t_section) * 1000:.0f}ms")
    turn_trace.mark("extraction", t_section)
    t_section = time.perf_counter()

    # ── STEP 4.5: CRM — deferred to Step 6.2 (single submit point) ──
    # Removed pre-generate CRM to prevent race conditions and premature submit.

    logger.info(f"[{cid}] [PERF] crm: {(time.perf_counter() - t_section) * 1000:.0f}ms")
    turn_trace.mark("crm", t_section)
    t_section = time.perf_counter()

    # ── STEP 5: KB results (started earlier in parallel) ──────
    kb_results: list[KBResult] = []
    if _kb_task:
        kb_results = await _kb_task
    elif not _skip_kb:
        # Keyword fallback (Qdrant disabled)
        keywords = extract_kb_keywords(message)
        if keywords:
            raw_results = await db.keyword_search_kb(keywords, tunnel=tunnel, limit=3)
            kb_results = [
                KBResult(
                    entry_id=r["id"],
                    title=r["title"],
                    content=r["content"],
                    score=1.0,
                    source="keyword",
                )
                for r in raw_results
            ]

    kb_source = kb_results[0].source if kb_results else "none"
    logger.info(f"[{cid}] KB: {len(kb_results)} results (source: {kb_source})")

    logger.info(f"[{cid}] [PERF] kb_search: {(time.perf_counter() - t_section) * 1000:.0f}ms")
    turn_trace.mark("kb_search", t_section)
    t_section = time.perf_counter()

    # ── STEP 6: GENERATE RESPONSE ────────────────────────────
    # history already fetched at line 92 — reuse (saves ~400ms roundtrip)
    # Lead may already be loaded for persona history — avoid a second round-trip.
    if _prior_lead is not None:
        today_cost = await db.get_today_cost()
        lead = _prior_lead
        # Refresh after entity write so the prompt sees this turn's signals.
        if has_useful or has_signals:
            try:
                lead = await lead_service.get_or_create_lead(cid)
            except Exception as _lead_refresh_err:  # noqa: BLE001
                logger.warning(f"[{cid}] Lead refresh failed: {_lead_refresh_err}")
    else:
        lead, today_cost = await asyncio.gather(
            lead_service.get_or_create_lead(cid),
            db.get_today_cost(),
        )
    budget_remaining = settings.daily_budget - today_cost

    # ── STEP 5.9: A GOODBYE WITH NO WAY TO REACH THE CLIENT ──
    # The goodbye template promised "We'll be in touch soon" to a client with no email and no number
    # (a quote-card chat on 19 Nov): the first goodbye now asks where the agent should write, with the
    # SMS and Email buttons; a later one promises nothing (card_buttons.goodbye_without_contact).
    # An agent who took the chat meanwhile answers it: the guard runs where the goodbye is saved.
    if intent == Intent.CLOSING and tunnel == "sales":
        from app.pipeline.card_buttons import goodbye_without_contact
        from app.pipeline.entity_extractor import current_contact_channel

        _bye = await goodbye_without_contact(
            cid, _conv_meta, visitor, lead if isinstance(lead, dict) else None,
            current_contact_channel(lead if isinstance(lead, dict) else None, entities),
            before_save=functools.partial(_taken_by_agent, cid),
            history=history,
        )
        if _bye is not None:
            if _bye.type != "queued":
                logger.info(f"[{cid}] Goodbye with no contact on file: nothing promised")
            if _persist_state is not None and _bye.message_id:
                _persist_state["ai_persisted"] = True
            return _bye

    # Streaming callback (sync→async bridge for thread pool)
    _event_loop = asyncio.get_running_loop()
    _is_streaming = False
    # A streamed chunk can't be taken back: in OUTPUT_GUARD_MODE=enforce the
    # guard lets the text out a sentence at a time, scrubbed whole.
    from app.ai.output_guard import StreamGuard, own_contacts

    _stream_guard = StreamGuard(own_contacts(getattr(visitor, "phone", None), getattr(visitor, "email", None)))

    def _on_chunk(delta: str):
        nonlocal _is_streaming
        _is_streaming = True
        out = _stream_guard.feed(delta)
        if not out:
            return
        asyncio.run_coroutine_threadsafe(
            manager.push_chunk(cid, out),
            _event_loop,
        )

    if metadata and metadata.get("site"):
        entities["site"] = metadata["site"]

    _gen_fn = functools.partial(
        generate_response,
        intent=intent,
        entities=entities,
        kb_results=kb_results,
        visitor=visitor,
        lead=lead,
        history=history,
        tunnel=tunnel,
        budget_remaining=budget_remaining,
        skip_templates=_skip_templates,
        on_chunk=_on_chunk,
        conversation_id=cid,
    )
    gen = await asyncio.to_thread(_gen_fn)
    logger.info(f"[{cid}] Generated via {gen.model_used} | cost=${gen.cost:.4f}")

    # ── STEP 6.05: Process [HANDOFF_REQUESTED] token
    if gen and gen.text and "[HANDOFF_REQUESTED]" in gen.text:
        logger.info(f"[{cid}] AI requested handoff — checking availability")
        _saved_tool_entities = gen.tool_entities
        try:
            from app.services.handoff import (
                _handoff_phrase_recently_sent,
                perform_handoff_to_agent,
            )
            from app.services.routing import route_conversation
            from app.ai.templates import get_template

            if await _handoff_phrase_recently_sent(cid):
                gen = GeneratedResponse(
                    text=(
                        "I understand you'd like to speak with someone. "
                        f"You can reach us directly at {_brand_phone} — available 24/7."
                    ),
                    model_used="template",
                )
                if _saved_tool_entities:
                    gen.tool_entities = _saved_tool_entities
            else:
                route_result = await route_conversation(
                    tunnel, visitor=visitor, visitor_id=visitor_id
                )
            if (
                gen.model_used != "template"
                and route_result
                and route_result.get("agent_id")
            ):
                await perform_handoff_to_agent(
                    cid,
                    agent_id=route_result["agent_id"],
                    agent_name=route_result.get("agent_name", "A specialist"),
                    tunnel=tunnel,
                    emit_messages=True,
                    handoff_reason="visitor_request",
                )
                gen = GeneratedResponse(
                    text=(
                        "I've connected you with a specialist. They have all the "
                        "details from our conversation."
                    ),
                    model_used="handoff",
                )
                if _saved_tool_entities:
                    gen.tool_entities = _saved_tool_entities
            elif gen.model_used != "template":
                # Queue feeding (V2): the client asked for a human and none is
                # available THIS second — mark the conversation as waiting so the
                # FIRST operator who comes online receives it (silent reservation).
                # AI keeps serving meanwhile (mode stays 'ai').
                try:
                    from app.services.routing import queue_for_person

                    await queue_for_person(cid, reason="no agent available", dispatch=False)
                except Exception as e:
                    logger.error(
                        f"[{cid}] Failed to queue needs_agent: {e}",
                        exc_info=True,
                    )
                # Asked for a text, not for a person (#3884 "Can you text me", #3934 "First text me"): the number is
                # asked, or the text promised (contact_capture.text_asked_reply). The chat stays queued for a person.
                from app.pipeline.contact_capture import text_asked_reply
                from app.services.closing import is_within_team_hours

                _phone_known = bool(
                    extracted.phone or getattr(visitor, "phone", None) or (conv or {}).get("visitor_phone")
                    or _conv_meta.get("phone_to_check")
                )
                no_agent = _no_agent_line(tunnel, visitor, phone_known=_phone_known)
                _texted = text_asked_reply(_channel_said, _phone_known, is_within_team_hours())
                if _texted:
                    logger.info(f"[{cid}] Asked to be texted: "
                                f"{'the text promised' if _phone_known else 'the number asked'}, not the no-agent line")
                gen = GeneratedResponse(
                    text=_texted or no_agent or (
                        "All specialists are currently busy. "
                        f"Please call {_brand_phone}."
                    ),
                    model_used="template",
                )
                if _saved_tool_entities:
                    gen.tool_entities = _saved_tool_entities

                # Alert super@ when no agents are available (fire-and-forget, throttled)
                # The message being answered is the client's latest sign of
                # life: `conv` was read before it was saved.
                _typed_at = (user_msg.get("created_at") if isinstance(user_msg, dict) else None) \
                    or (conv or {}).get("last_user_message_at")
                if db.client_left(_conv_meta, _typed_at) is None:

                    async def _send_super_alert():
                        from app.services.closing import claim_super_alert
                        from app.services.email import send_super_alert_email

                        claimed = await claim_super_alert(
                            cid, settings.super_alert_cooldown_minutes
                        )
                        if claimed:
                            await send_super_alert_email(
                                conversation_id=cid,
                                visitor_name=visitor.name if visitor else None,
                                visitor_phone=visitor.phone if visitor else None,
                                visitor_email=visitor.email if visitor else None,
                                tunnel=tunnel,
                                last_message=message,
                                chat_number=(conv or {}).get("chat_number"),
                            )

                    _fire_and_forget(_send_super_alert())
        except Exception as e:
            logger.error(f"[{cid}] Handoff routing error: {e}", exc_info=True)
            gen = GeneratedResponse(
                text=f"For immediate assistance, please call {_brand_phone}.",
                model_used="template",
            )
            if _saved_tool_entities:
                gen.tool_entities = _saved_tool_entities

    # ── STEP 6.1: MERGE CLAUDE TOOL ENTITIES ─────────────────
    if gen.tool_entities:
        _te = gen.tool_entities
        _merged = False
        # The tool reads the SAME client message and its prompt says "use
        # the LAST mentioned value" — so on an added-leg turn it happily
        # returns the leg's cities and date. Without this the suppressions
        # above are undone here and MARKY's route dies anyway.
        _tool_blocked = set()
        if _suppress_leg_fields:
            _tool_blocked |= {"origin", "destination", "departure_date", "return_date"}
        if _clear_return_date or _suppress_return_date:
            _tool_blocked.add("return_date")
        if _multi_city_declared:
            _tool_blocked.add("trip_type")
        # A count this message ties to a leg (leg_groups, Step 4) is the leg's, never the trip's: the tool reads the
        # same words as one count for everyone, and the way back's cities as a new route.
        if _legs_out is not None:
            _tool_blocked.add("passengers")
            if _legs_read.reversed_route:
                _tool_blocked |= {"origin", "destination"}
            if _legs_read.dates:
                _tool_blocked |= {"departure_date", "return_date"}
            if _legs_out.way_back:
                _tool_blocked.add("trip_type")
        # The dates the lead holds came from the client: the tool takes them over only on a message that
        # speaks of a date. #3579 (23 Nov 2026): a January → March trip the client had written became
        # 23 → 30 Nov on "I will"; #3403 (20 Nov): a week in February became 15 → 30 Dec on "sounds good".
        if not mentions_date(message):
            _kept_dates = [k for k in ("departure_date", "return_date")
                           if isinstance(lead, dict) and lead.get(k) and _te.get(k)]
            if _kept_dates:
                _tool_blocked.update(_kept_dates)
                logger.info(f"[{cid}] Tool {', '.join(_kept_dates)} skipped — the lead's dates kept, "
                            "no date in this message")
        # So with the trip type the lead holds from the client's own word or from the search they ran: the tool takes
        # it over only on a message that speaks of the trip's type, or gives a return. #4113 (2 Dec 2026): a one-way
        # Sydney → Osaka from Kayak became a round trip on "yes" to nearby dates, was marked as the client's word
        # (update_lead_from_entities) and went to the CRM so, with no return date; #3449 (21 Nov) the same on a
        # one-way to Milan. A type that is only the column's default is still the tool's to fill.
        if (_te.get("trip_type") and "trip_type" not in _tool_blocked and slots.trip_type_held(lead)
                and not mentions_trip_type(message) and not entities.get("return_date")):
            _tool_blocked.add("trip_type")
            # Counted when the tool's type is another than the lead's: the same one read again would have changed
            # nothing but whose word it is.
            _tool_type = str(_te.get("trip_type")).strip().lower().replace("-", "_")
            if _tool_type != (lead.get("trip_type") if isinstance(lead, dict) else None):
                lead_service.LEAD_WRITE_HEALTH["trip_type_kept"] += 1
                logger.info(f"[{cid}] Tool trip_type={_tool_type} skipped — the lead's trip type kept, "
                            "the message does not speak of it")
        # A cruise's day and the way back's place (trip_constraints, read at Step 4): the tool reads the same
        # words, and takes them for the trip's. On a message that gives a date of the ship, the tool's dates
        # are only the ones said apart from the ship: "arrive the day before" is no departure on the 9th.
        if _said:
            _flight = _said.flight_dates
            _ship_held = sorted(
                k for k in ("origin", "destination", "departure_date", "return_date")
                if _said.blocks(k, _te.get(k)) or (
                    _flight is not None and k in ("departure_date", "return_date")
                    and isinstance(_te.get(k), str) and _te.get(k).strip()[:10]
                    != (_flight[0] if k == "departure_date" else _flight[1]))
            )
            if _ship_held:
                _tool_blocked.update(_ship_held)
                logger.info(f"[{cid}] Tool {', '.join(_ship_held)} skipped — a cruise's day or the way back, "
                            "not the trip's")
        # The place the page is about is the client's only once they say it (page_place, #3823).
        _page_held = page_place.held_back(_te, _site_metadata, history, message, lead)
        if _page_held:
            _tool_blocked.update(_page_held)
            lead_service.LEAD_WRITE_HEALTH["page_place_held"] += 1
            logger.info(f"[{cid}] Tool {', '.join(f'{k}={_te.get(k)}' for k in sorted(_page_held))} skipped — "
                        "the page's place, the client has not said it")
        _pax_updates: dict = {}
        if flag("PAX_TOOL_FIELDS", False):
            _pax_updates, _pax_inconsistent = _tool_pax_breakdown(
                _te, entities, stored_total=lead.get("passengers") if isinstance(lead, dict) else None)
            if _pax_inconsistent:
                _tool_blocked.add("passengers")
                logger.info(f"[{cid}] [pax-merge] inconsistent tool counts — triple ignored")
        for key in [
            "origin",
            "destination",
            "departure_date",
            "return_date",
            "trip_type",
            "passengers",
            "cabin_class",
        ]:
            if key in _tool_blocked:
                continue
            val = _te.get(key)
            if val is None:
                continue
            if isinstance(val, str) and not val.strip():
                continue
            if key in ("origin", "destination"):
                if not isinstance(val, str):
                    continue
                val = val.strip().upper()
                if not (len(val) == 3 and val.isalpha()):
                    continue
            if key == "passengers":
                if isinstance(val, str) and val.strip().isdigit():
                    val = int(val.strip())
                elif isinstance(val, float) and val.is_integer():
                    val = int(val)
                if not (isinstance(val, int) and 1 <= val <= 9):
                    continue
            if key == "trip_type":
                if not isinstance(val, str):
                    continue
                val = val.strip().lower().replace("-", "_")
                if val not in ("one_way", "round_trip"):
                    continue
            if key == "cabin_class":
                if not isinstance(val, str):
                    continue
                val = val.strip().lower().replace(" ", "_")
                if val not in ("business", "first", "premium_economy"):
                    continue
                # A question about a cabin chooses none, from the tool as from the message
                # ("What does Premium Economy mean?": entity_extractor.asks_what_a_cabin_is).
                if asks_what_a_cabin_is(message):
                    continue
                # Nor does a cabin priced to compare ("Can you also quote premium economy?"): the message's reading
                # keeps the lead's cabin, and the tool's must not change it (#3603).
                if entities.get("cabin_compare"):
                    logger.info(f"[{cid}] Tool cabin_class={val} skipped — the message prices it to compare")
                    continue
            if key in ("departure_date", "return_date") and isinstance(val, str):
                val = val.strip()
            # Protect user-provided data from tool overwrite
            if key in ("passengers", "cabin_class") and entities.get(key):
                logger.info(
                    f"[{cid}] Tool {key}={val} skipped — user already set {entities[key]}"
                )
                continue
            entities[key] = val
            if key == "cabin_class":
                # The model's cabin, not the client's words: it never replaces cabins by traveller or leg said before
                # (lead_service.update_lead_from_entities, CodeRabbit #302).
                entities["_cabin_from_tool"] = True
            _merged = True
        if _pax_updates and _legs_out is None:
            entities.update(_pax_updates)
            _merged = True

        if _merged:
            entities["_phone_country"] = _phone_country
            _tool_written = await lead_service.update_lead_from_entities(cid, entities)
            logger.info(f"[{cid}] Claude extraction merged: {list(_te.keys())}")
            # The answer to the question after the contact, read by the AI where the words said no side ("I'm in
            # Chicago").
            _tool_got = _after_contact.answered(entities, _ask, _prior_lead, message)
            if _tool_written and _ask and _tool_got and not _answer_recorded:
                _answer_recorded = await _after_contact.record_answer(cid, _tool_got, "ai", _ask)

    # STEP 6.1.5 (RECONCILE FROM AI RESPONSE TEXT) is DELETED, permanently.
    # Lead facts come from the CLIENT's messages only. The AI's own text is
    # output, not evidence. Conv "Costa": the AI wrote "available 24/7",
    # this step parsed it as July 24, invented departure_date 2027-07-24,
    # the dates question got skipped, and a phantom itinerary shipped.

    # ── STEP 6.2: CRM SUBMIT (single point — after merge) ─────
    # A WhatsApp chat's lead is created by the CRM from the channel's answer (app.services.whatsapp_channel): never
    # sent from here.
    if tunnel == "sales" and settings.crm_api_url and _conv_meta.get("chat_channel") != "whatsapp":
        try:
            _lead_fresh = await lead_service.get_or_create_lead(cid)
            if not _lead_fresh:
                logger.warning(f"[{cid}] CRM skip: no lead row exists")
            elif _lead_fresh.get("created_in_crm"):
                logger.info(f"[{cid}] CRM skip: already submitted")
            elif not check_crm_ready(_lead_fresh, visitor):
                from app.models.lead import get_missing_fields

                _miss = get_missing_fields(
                    _lead_fresh,
                    {
                        "visitor_name": getattr(visitor, "name", None),
                        "visitor_email": getattr(visitor, "email", None),
                        "visitor_phone": getattr(visitor, "phone", None),
                    },
                    for_crm=True,
                )
                logger.warning(f"[{cid}] CRM skip: missing={_miss}")
            else:
                _already_confirmed = _conv_meta.get("confirmed_at") or _confirmed_this_turn
                if not _already_confirmed:
                    logger.info(f"[{cid}] CRM skip: awaiting client confirmation")
                else:
                    if _confirmed_this_turn and not _conv_meta.get("confirmed_at"):
                        _meta_upd = dict(_conv_meta)
                        _meta_upd["confirmed_at"] = datetime.now(timezone.utc).isoformat()
                        # Open-door arms HERE (post-confirmation), one-turn
                        # window as before — a summary "no" can no longer be
                        # swallowed by the graceful-no list.
                        _meta_upd["open_door_pending"] = True
                        await db.update_conversation(cid, {"metadata": _meta_upd})
                        _conv_meta = _meta_upd
                    _client_ip = _conv_meta.get("client_ip")
                    _suid = visitor_id or _conv_meta.get("visitor_id")
                    from app.security.form_trap import holds_crm as _holds_crm
                    if _holds_crm(_conv_meta):
                        # PR-12: a form_trap conversation waits for a human
                        # (the panel's Push); nothing goes out on its own.
                        from app.services.crm import CRMResult as _CRMResult
                        logger.info(f"[{cid}] CRM hold: suspect=form_trap")
                        # Visible state: the lead joins the panel's "CRM
                        # pending" work-list with its reason, like any gate.
                        await db.update_lead_crm_push_state(_lead_fresh["id"], gate_reason="form_trap")
                        _crm = _CRMResult(success=False, error="hold:form_trap")
                    else:
                        _crm = await submit_to_crm(
                            _lead_fresh, visitor, cid,
                            conv_metadata=_conv_meta,
                            client_ip=_client_ip,
                            suid=_suid,
                        )
                    if _crm.success:
                        # The CRM's id goes on the lead with the flag, as every other path writes it (#4176, 3 Dec: the
                        # id was in the log and the lead's crm_lead_id empty, so the panel could not show or look it up).
                        if not _crm.request_id:
                            logger.error(f"[{cid}] CRM accepted lead={_lead_fresh['id']} but named no id")
                        _marked = await db.mark_lead_created_in_crm(
                            _lead_fresh["id"], crm_lead_id=_crm.request_id or None,
                        )
                        if _marked is None:
                            # The CRM row EXISTS but our flag write died. The
                            # backstop and the abandoned cron have checked this
                            # since day one; this path did not, and that is why
                            # thirteen confirmed conversations were pushed a
                            # second time days later, and one of them six times.
                            # Loud, and NOT counted as submitted: a lead we
                            # cannot mark is a lead the crons must be told about.
                            logger.error(
                                f"[{cid}] CRM ACCEPTED lead={_lead_fresh['id']} "
                                "but the flag write FAILED — this conversation "
                                "will be re-pushed by the cron unless fixed by hand"
                            )
                        else:
                            _crm_submitted_this_turn = True
                        logger.info(f"[{cid}] CRM submitted after client confirmation")
        except Exception as e:
            logger.error(f"CRM re-check error (non-blocking): {e}")

    logger.info(f"[{cid}] [PERF] generate: {(time.perf_counter() - t_section) * 1000:.0f}ms")
    turn_trace.mark("generate", t_section)
    t_section = time.perf_counter()

    # ── STEP 7: VALIDATE OUTPUT ──────────────────────────────
    # Skip validation for template responses (trusted content).
    # Only validate AI-generated text (Haiku/Sonnet).
    if gen.model_used == "template":
        validated_text = gen.text
    else:
        validated_text = validate_response(gen.text)
        # No name in the chat: never one read from the e-mail address (validator.strip_guessed_name).
        if not (visitor and (visitor.name or "").strip()):
            validated_text, _name_removed = strip_guessed_name(
                validated_text,
                visitor.email if visitor else None,
                [m.get("content") or "" for m in (history or []) if isinstance(m, dict) and m.get("role") == "user"]
                + [message],
            )
            if _name_removed:
                logger.info(f"[{cid}] Reply addressed the client by a name read from their e-mail — taken out")

    logger.info(f"[{cid}] [PERF] validate: {(time.perf_counter() - t_section) * 1000:.0f}ms")
    turn_trace.mark("validate", t_section)
    t_section = time.perf_counter()

    # ── STEP 8: DELIVER ──────────────────────────────────────
    # Refusal detection (prevents magic string persistent DoS)
    _refusal_signals = [
        "i can't assist", "i cannot assist", "i'm not able to",
        "i can't help with", "i cannot help with",
        "i must decline", "i'm unable to",
    ]
    _is_refusal = any(s in validated_text.lower() for s in _refusal_signals)
    if _is_refusal and len(validated_text) < 100:
        logger.warning(f"[{cid}] Claude refusal detected — using fallback")
        validated_text = get_template("ai_fallback", tunnel, visitor) or (
            "Let me connect you with a specialist who can help with that right away."
        )

    # Guard: if an agent claimed this conversation while the pipeline was running,
    # discard the AI response — never let AI and human work in parallel (silent
    # reservation excepted: _taken_by_agent).
    _taken = await _taken_by_agent(cid)
    if _taken is not None:
        return _taken

    # ── STEP 7.5: Summary → Confirm → CRM → Close ────────────
    # STATE A: collection complete, summary not shown → show template
    # STATE B: summary shown + confirmed + CRM submitted → closing
    # STATE C: summary shown, not confirmed → normal AI response
    from app.models.lead import get_missing_fields as _gmf

    _fl_crm = await lead_service.get_or_create_lead(cid)
    _cc = {
        "visitor_name": getattr(visitor, "name", None),
        "visitor_email": getattr(visitor, "email", None),
        "visitor_phone": getattr(visitor, "phone", None),
        "whatsapp": _conv_meta.get("chat_channel") == "whatsapp",
    }
    _gmf_missing = _gmf(_fl_crm or {}, _cc)
    _summary_shown = _conv_meta.get("summary_shown_at")
    _is_confirmed = bool(_conv_meta.get("confirmed_at") or _confirmed_this_turn)

    from app.pipeline import leg_groups as _lg75

    # The legs this turn changed, read back from the lead: a change whose write failed is never put to the client to
    # confirm as it was before it (CodeRabbit #305). Read from the lead, not from the write's answer, which is also
    # False when the legs were saved and only the score's write failed. Counted in /health.
    _legs_landed = _lg75.landed(_fl_crm, _legs_out, multi_city=_multi_city_declared) \
        if _legs_out is not None and _legs_out.changed else True
    if _legs_landed is None:
        # The lead did not read back: the change may have saved. Counted, never said as lost (a resent "one more
        # adult" that had saved would count twice); the summary, once it shows, says what the lead holds.
        lead_service.LEAD_WRITE_HEALTH["legs_unverified"] += 1
        logger.error(f"[{cid}] Step 7.5: the legs' change could not be read back — unverified")
    if _legs_landed is False:
        _legs_unsaved = True
        lead_service.LEAD_WRITE_HEALTH["legs_not_saved"] += 1
        # Said first, whatever else is still missing, and never a question from what the lead held before the change
        # (an older leg's check, left unmarked to be asked once the change is saved) (CodeRabbit #305).
        validated_text = _lg75.not_saved(_client_lang)
        gen.model_used = "template"
        gen.cost = 0.0
        logger.warning(f"[{cid}] Step 7.5: the legs' change was not saved — said to the client")

    # A leg's travellers said two ways (leg_groups: "3 adults" for a leg that held 3 adults and a child, "one more
    # adult" with no count to add it to): asked once, before the summary, never guessed into it (#4002). The answer
    # may name no leg; a second time the summary shows what the leg held, and the agent's line says what to check. Also
    # when the trip's count is all that is missing: "one more adult for onward" on a trip with no count is asked for
    # that leg, and the answer goes to it, not to the question for the count (CodeRabbit #305).
    _leg_ask = None
    if not _legs_unsaved and not _summary_shown and all(
            f.startswith("number of travelers") for f in _gmf_missing or ()):
        _leg_ask = _lg75.question(_fl_crm, _client_lang)
    if _leg_ask:
        validated_text = _leg_ask
        gen.model_used = "template"
        gen.cost = 0.0
        # Marked under the lead's lock, read again there: legs another turn saved meanwhile are never written back
        # over (CodeRabbit #305). Not marked (counted with the lead writes): the next turn may ask again, not never.
        await lead_service.mark_leg_question_asked(cid, legs=[u["leg"] for u in _lg75.unclears(_fl_crm)])
        logger.info(f"[{cid}] Step 7.5: a leg's travellers read two ways — asking once")

    # A WhatsApp chat: its lead is ready with name, e-mail, route and date (the travellers and the return asked once):
    # the closing line, no summary to confirm (app.services.whatsapp_channel; None on any other chat).
    _wa_closing: Optional[str] = None
    if not _legs_unsaved and not _leg_ask and _conv_meta.get("chat_channel") == "whatsapp":
        from app.services import whatsapp_channel as _wa

        _wa_closing = await _wa.lead_ready_reply(cid, _fl_crm, visitor, _conv_meta, _client_lang, message)
    if _wa_closing:
        validated_text = _wa_closing
        gen.model_used = "template"
        gen.cost = 0.0
        logger.info(f"[{cid}] Step 7.5: WhatsApp lead ready — closing line, the CRM creates the lead")
    if not _gmf_missing:
        if _wa_closing:
            pass  # a WhatsApp lead ready: the closing above, no summary to confirm
        elif not _summary_shown:
            from app.ai.templates import build_summary, get_template as _tpl75
            from app.pipeline.corrections import (
                counted_marks,
                loop_action,
                needs_return_date,
                said_mark,
                summary_fingerprint,
            )

            # ALISTAIR: a round trip with no return date rendered a naked
            # "📅 2026-10-01" — no label, nothing to correct, three loops.
            # ASK before rendering; the label in build_summary is only a net.
            _return_asks = int(_conv_meta.get("return_ask_count") or 0)
            if _leg_ask:
                # Asked above: the summary waits for the answer.
                _summary_text = None
            elif _legs_unsaved:
                # A change to the legs this turn did not reach the lead (its write failed): the summary would ask the
                # client to confirm what they just changed (CodeRabbit #305). Said above instead, and the summary waits.
                _summary_text = None
            elif needs_return_date(_fl_crm or {}) and _return_asks < 2:
                _rt_ask = _tpl75("ask_return_date", tunnel, visitor) or (
                    "Round trip it is — when would you fly back?"
                )
                validated_text = _rt_ask
                gen.model_used = "template"
                gen.cost = 0.0
                # State, not just words: the NEXT turn must read a bare
                # "October 20" as the RETURN. Without this the answer to
                # our own question became a new departure date and walked
                # the outbound forward, re-triggering the same question.
                _meta_rt = dict(_conv_meta)
                _meta_rt["awaiting_return_date"] = True
                # Stored so the next turn needs no extra query to resolve
                # a day-only answer ("the 20th") against the departure.
                _meta_rt["awaiting_return_departure"] = (_fl_crm or {}).get("departure_date")
                _meta_rt["return_ask_count"] = _return_asks + 1
                try:
                    await db.update_conversation(cid, {"metadata": _meta_rt})
                    _conv_meta = _meta_rt
                except Exception as e:
                    logger.warning(f"[{cid}] return-ask state failed: {e}")
                logger.info(
                    f"[{cid}] Step 7.5: round trip without a return — "
                    f"asking (#{_return_asks + 1})"
                )
                _summary_text = None
            elif needs_return_date(_fl_crm or {}):
                # Asked twice and still nothing: stop asking, render what we
                # have (labelled) rather than loop a third time.
                logger.info(f"[{cid}] Step 7.5: return still unknown after 2 asks — rendering labelled")
                _summary_text = build_summary(
                    _fl_crm or {}, extra_legs=_conv_meta.get("extra_legs")
                )
            else:
                _summary_text = build_summary(
                    _fl_crm or {}, extra_legs=_conv_meta.get("extra_legs")
                )

            # A wall shown three times is not a conversation (LOOP BREAKER).
            # The count follows the summary's CONTENT: a client who fixes
            # three different things is iterating, not looping, and must
            # never be escalated for it.
            _render_n = int(_conv_meta.get("summary_render_count") or 0)
            # A price to compare or cabins by traveller or leg, said again while the same summary waits: the summary
            # that says them back ("Also to compare: Economy") is the answer to what was asked, not a loop step,
            # however often it is asked. It leaves the count as it was and never meets the loop, even past its
            # threshold (CodeRabbit #302, round 3).
            _cabins_said_again = False
            # The same message again (the widget's retry, the backstop's second run): its attempt was counted the
            # first time, so the count stays where it is (corrections.counted_marks).
            _counted_already = False
            # What the attempt leaves on the chat: written with the count, and again with the summary shown, so a
            # first write that failed loses none of it.
            _count_state: dict = {}
            if _summary_text:
                _last_fp = _conv_meta.get("summary_fingerprint")
                _fp = summary_fingerprint(_summary_text)
                _count_now = datetime.now(timezone.utc)
                _marks = counted_marks(_conv_meta, _fp, _count_now)
                _said = said_mark(message)
                _counted_already = _said in _marks
                if _fp != _last_fp:
                    _render_n = 0        # different trip on screen → fresh start
                _cabins_said_again = _fp == _last_fp and bool(
                    entities.get("cabin_compare") or entities.get("cabin_mix")
                )
                if not _cabins_said_again and not _counted_already:
                    _render_n += 1       # counts EVERY attempt, including asks: once per message
                    _marks[_said] = _count_now.isoformat()
                _count_state["summary_counted"] = _marks
                _count_state["summary_render_count"] = _render_n
                _count_state["summary_fingerprint"] = _fp
                _meta_count = {**_conv_meta, **_count_state}
                try:
                    await db.update_conversation(cid, {"metadata": _meta_count})
                    _conv_meta = _meta_count
                except Exception as e:
                    logger.warning(f"[{cid}] render-count update failed: {e}")
            _loop = loop_action(_render_n) if _summary_text and not _cabins_said_again else None
            if _loop:
                _loop_key = (
                    "summary_loop_consultant" if _loop == "consultant"
                    else "summary_loop_escalation"
                )
                validated_text = _tpl75(_loop_key, tunnel, visitor) or (
                    "Let's reset this cleanly — tell me the trip in one line."
                )
                gen.model_used = "template"
                gen.cost = 0.0
                logger.info(
                    f"[{cid}] Step 7.5: summary loop ×{_render_n} — {_loop}"
                )
                if _loop == "consultant":
                    # Stop asking and put a human on it — the same queue
                    # path a "talk to an agent" request takes (#187).
                    from app.services.routing import queue_for_person

                    try:
                        await queue_for_person(cid, reason="summary loop → consultant")
                    except Exception as e:
                        logger.warning(f"[{cid}] loop→needs_agent flip failed: {e}")
                _summary_text = None

            if _summary_text:
                validated_text = _summary_text
                # The attempt is counted once, above (_count_state). It was counted here again too (+1): two steps
                # for each summary shown, so the second render met the loop already (14 of the 17 chats that met it
                # in the 60 days to 30 Nov 2026 had seen one summary).
                _meta_upd = {**_conv_meta, **_count_state}
                _meta_upd["summary_shown_at"] = datetime.now(timezone.utc).isoformat()
                # Open-door arms on CONFIRMATION now, not here — a post-summary
                # "no" must reach the rejection branch, never the graceful-no
                # list of the open-door capture (the Costa collision).
                await db.update_conversation(cid, {"metadata": _meta_upd})
                _conv_meta = _meta_upd
                gen.model_used = "template"
                gen.cost = 0.0
                logger.info(f"[{cid}] Step 7.5: Summary shown (awaiting confirmation)")

        elif _conv_meta.get("confirmed_at") and (
            _confirmed_this_turn or _crm_submitted_this_turn
        ):
            # The closing no longer waits for a SUCCESSFUL CRM push: a
            # confirmed client whose push failed used to get no closing at
            # all. The push outcome only chooses what we may PROMISE.
            from app.services.closing import (
                claim_closing_sent,
                compute_closing_text,
                generate_closing,
            )

            _claimed = await claim_closing_sent(cid)
            if _claimed:
                _site = metadata.get("site") if metadata else None
                # Deliberately NOT streamed to the client: Step 7.5 REPLACES
                # whatever the main generation produced, and that answer may
                # already have streamed — appending closing chunks on top
                # would render the reply twice. The 6s budget still applies.
                _closing_text, _closing_model, _closing_cost = await generate_closing(
                    _fl_crm or {},
                    visitor,
                    crm_ok=bool(_crm_submitted_this_turn),
                    site=_site,
                )
                if _closing_text:
                    validated_text = _closing_text
                    gen.model_used = _closing_model
                    gen.cost = _closing_cost
                    logger.info(
                        f"[{cid}] Step 7.5: Confirmed → closing generated "
                        f"(model={_closing_model} crm_ok={bool(_crm_submitted_this_turn)})"
                    )
                else:
                    # Warmth failed; the client still gets closed properly.
                    from app.pipeline.generator import _record_generation_fallback

                    validated_text = compute_closing_text(_site)
                    gen.model_used = "template"
                    gen.cost = 0.0
                    _record_generation_fallback(
                        intent, "opus", cid, reason="closing"
                    )
                    logger.info(f"[{cid}] Step 7.5: Closing fell back to template")
            else:
                from app.services.closing import when_we_reach_out

                validated_text = f"You're all set! Our consultant will reach out {when_we_reach_out()}."
                gen.model_used = "template"
                gen.cost = 0.0
                logger.info(f"[{cid}] Step 7.5: Closing already sent → ack only")

    ai_msg = await conversation_service.add_message(
        conversation_id=cid,
        role="ai",
        content=validated_text,
        model_used=gen.model_used,
        cost=gen.cost,
    )
    if ai_msg:
        if _persist_state is not None:
            _persist_state["ai_persisted"] = True
    else:
        logger.error(
            f"[{cid}] AI reply generated but NOT persisted (add_message returned None)"
        )
    ai_msg_id = ai_msg["id"] if ai_msg and isinstance(ai_msg, dict) else None
    # What the customer is given is what was stored: the output guard ran on
    # it in add_message. Not stored: guarded here, so it never goes out raw.
    if ai_msg and isinstance(ai_msg, dict) and isinstance(ai_msg.get("content"), str):
        delivered_text = ai_msg["content"]
    else:
        from app.ai.output_guard import guard_ai_text

        delivered_text = await guard_ai_text(validated_text, conversation_id=cid)

    if _is_streaming and ai_msg:
        await manager.push_stream_end(cid, ai_msg)
    elif _is_streaming:
        # No stored row, so no stream_end to replace the streamed text: what
        # the guard still holds goes out, scrubbed.
        _tail = _stream_guard.flush()
        if _tail:
            await manager.push_chunk(cid, _tail)

    # ── STEP 8.1: AUTO-CLOSE POST-CRM ────────────────────────
    # Close only after client confirmed summary and CRM was submitted.
    if _crm_submitted_this_turn and _is_confirmed:
        try:
            from app.models.lead import get_missing_fields as _gmf2

            _cc2 = {
                "visitor_name": getattr(visitor, "name", None),
                "visitor_email": getattr(visitor, "email", None),
                "visitor_phone": getattr(visitor, "phone", None),
            }
            if not _gmf2(_fl_crm or {}, _cc2):
                await db.update_conversation(cid, {
                    "status": "completed",
                    "closed_at": datetime.now(timezone.utc).isoformat(),
                    "mode": "ai",
                    "assigned_agent_id": None,
                })
                logger.info(f"[{cid}] Conversation auto-closed post-CRM")
        except Exception as e:
            logger.error(f"[{cid}] Auto-close error: {e}", exc_info=True)

    # Record pipeline run (non-blocking, non-fatal)
    latency_ms = int((time.perf_counter() - pipeline_start) * 1000)
    # "deliver" ends here for the trace: the row is written now, and what follows (the summary) is not the reply's.
    turn_trace.mark("deliver", t_section)
    _steps = turn_trace.snapshot()
    if ai_msg_id:
        _run_row = {
            "message_id": ai_msg_id,
            "conversation_id": cid,
            "step_name": "orchestrator_v1",
            "intent_detected": intent.value,
            "kb_entries_used": len(kb_results),
            "model_used": gen.model_used,
            "cost": gen.cost,
            "latency_ms": latency_ms,
            "status": "success",
            "tunnel": tunnel,
            "had_fallback": gen.model_used == "template" and intent not in (
                Intent.GREETING, Intent.CLOSING, Intent.TALK_TO_AGENT
            ),
        }
        if _steps is not None:
            # Where the turn's time went, how many model calls it took and what the KB search saw (migration 063;
            # a database without the column gets the row it always got: db.create_pipeline_run).
            _run_row["steps"] = _steps
        _fire_and_forget(db.create_pipeline_run(_run_row))

    # ── Auto-summarize every 5 messages (after latency measurement) ──
    # The chat's own message count (read when the turn started) and the messages this turn saved: len(history) is
    # the last 10 at most, and a count read from it stopped at 12, so no summary came after the 10th message
    # (#4716, app.pipeline.chat_summary). The summary says what the lead holds, as this turn left it.
    from app.pipeline import chat_summary

    _summary_added = (0 if skip_user_save else 1) + (1 if ai_msg_id else 0)

    async def _run_summary():
        try:
            if chat_summary.due((conv or {}).get("message_count"), _summary_added):
                if await chat_summary.refresh(cid, _fl_crm) == "failed":
                    PIPELINE_HEALTH["summaries_failed"] += 1
        except Exception as e:
            PIPELINE_HEALTH["summaries_failed"] += 1
            logger.warning(f"[{cid}] Summary failed (non-fatal): {type(e).__name__}")

    _fire_and_forget(_run_summary())

    resp_type = "template" if gen.model_used == "template" else "ai"
    logger.info(f"[{cid}] [PERF] deliver: {(time.perf_counter() - t_section) * 1000:.0f}ms")
    logger.info(f"[{cid}] [PERF] TOTAL: {latency_ms}ms")
    logger.info(f"[{cid}] Pipeline complete | type={resp_type} | {latency_ms}ms")

    return ChatResponse(
        conversation_id=cid,
        message="" if _is_streaming else delivered_text,
        streaming=_is_streaming,
        type=resp_type,
        model_used=gen.model_used,
        cost=gen.cost,
        route_card=gen.route_card,
    )
