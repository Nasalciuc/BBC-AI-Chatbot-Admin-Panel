"""Response generation — decision tree: template → Haiku → Sonnet → fallback."""

import logging
from dataclasses import dataclass
from typing import Optional

from app.pipeline.answer_first import (
    ANSWERED_IN_CHAT, CHANNEL_FIELDS, QUESTION, asks_if_ai, for_this_reply, on_price, price_said,
)
from app.pipeline.entity_extractor import current_contact_channel, refused_contact_fields
from app.pipeline.intent import Intent
from app.models.chat import VisitorInfo, RouteCard
from app.models.lead import get_missing_fields
from app.models.kb import KBResult
from app.ai.templates import get_template
from app.ai.prompts import build_conversational_prompt
from app.ai.claude import (
    call_haiku,
    call_haiku_with_tools,
    call_opus,
    call_opus_with_tools,
    call_sonnet,
    call_sonnet_with_tools,
    stream_haiku_with_tools,
    stream_opus_with_tools,
    stream_sonnet_with_tools,
)

logger = logging.getLogger(__name__)

# ── Generation-cascade visibility (surfaced in /health) ──────
# The tiered-generation → fallback-template cascade was invisible until a
# client pasted a transcript: every model died, the dead-end template
# shipped, and no counter moved. The original exception is logged by
# app/ai/claude.py at the failing call ("Claude API error" / "Claude+Tool
# STREAM API error" immediately above this counter's ERROR line).
GENERATION_HEALTH: dict = {
    "fallbacks_since_boot": 0,
    "last_at": None,
    "last_intent": None,
    "last_reason": None,
    # Which stage fell back — a closing served as a template is a
    # different (and more expensive) failure than a mid-collection turn.
    "by_reason": {},
}


def _record_generation_fallback(
    intent, tier: str, conversation_id, reason: str = "generation"
) -> None:
    from datetime import datetime, timezone

    GENERATION_HEALTH["fallbacks_since_boot"] += 1
    GENERATION_HEALTH["last_at"] = datetime.now(timezone.utc).isoformat()
    GENERATION_HEALTH["last_intent"] = getattr(intent, "value", str(intent))
    GENERATION_HEALTH["last_reason"] = reason
    GENERATION_HEALTH["by_reason"][reason] = (
        GENERATION_HEALTH["by_reason"].get(reason, 0) + 1
    )
    logger.error(
        f"GENERATION FALLBACK: serving template | reason={reason} "
        f"model={tier} intent={getattr(intent, 'value', intent)} "
        f"conversation_id={conversation_id or 'unknown'} "
        f"(original exception in the claude.py error above)"
    )


@dataclass
class GeneratedResponse:
    text: str
    model_used: str                       # "template", "haiku", "sonnet", "opus"
    cost: float = 0.0
    route_card: Optional[RouteCard] = None
    tool_entities: Optional[dict] = None


def _has_route_data(kb_results: list[KBResult], entities: dict | None = None) -> Optional[KBResult]:
    """Check if any KB result is a relevant route entry for the user's query."""
    route_keywords = ["nonstop", "duration", "airlines", "round trip", "fares typically"]
    for result in kb_results:
        if any(w in result.content.lower() for w in route_keywords):
            # Relevance check: if user specified origin/destination,
            # the KB entry must mention them in the correct direction.
            if entities:
                origin = (entities.get("origin") or "").lower()
                destination = (entities.get("destination") or "").lower()
                title_lower = result.title.lower()
                content_lower = result.content.lower()

                # Direction-aware: split KB title by " to "
                title_parts = title_lower.split(" to ")
                if len(title_parts) == 2:
                    from_side, to_side = title_parts
                    if origin and origin not in from_side:
                        continue
                    if destination and destination not in to_side:
                        continue
                elif origin or destination:
                    origin_match = origin and (origin in content_lower or origin in title_lower)
                    dest_match = destination and (destination in content_lower or destination in title_lower)
                    if not origin_match and not dest_match:
                        continue
            return result
    return None


def _build_route_card_from_kb(kb_result: KBResult) -> RouteCard | None:
    """Try to extract route card data from a KB entry. Simple heuristic."""
    content = kb_result.content
    title = kb_result.title

    # Extract origin/destination from title like "NYC to London"
    parts = title.split(" to ")
    if len(parts) != 2:
        return None

    import re
    # No price range leaves the server (owner, 18 Nov 2026: only a consultant says a fare): the
    # card carries the route, airlines and duration, never the knowledge base's amounts.
    price_range = ""

    # Try to find duration
    dur_match = re.search(r"(\d+-\d+ hours?)", content)
    duration = dur_match.group(1) if dur_match else ""

    # Try to find airlines
    air_match = re.search(r"Airlines?:\s*([^.]+)\.", content)
    airlines = air_match.group(1).strip() if air_match else ""

    # Extract airport codes from content
    codes = re.findall(r"\(([A-Z]{3}(?:/[A-Z]{3})?)\)", content)
    origin = codes[0] if codes else parts[0].strip()
    destination = codes[1] if len(codes) > 1 else parts[1].strip()

    # A title like "London from $7,345" names a fare: the card keeps the place, never the amount, and
    # the airlines line neither (CodeRabbit #270). A side left empty by it makes no card.
    from app.ai.output_guard import without_amounts

    origin, destination, airlines = without_amounts(origin), without_amounts(destination), without_amounts(airlines)
    if not origin or not destination:
        return None

    return RouteCard(
        origin=origin,
        destination=destination,
        airlines=airlines,
        duration=duration,
        price_range=price_range,
    )


# Turns where money and trust are decided — every client gets the best brain.
PREMIUM_INTENTS = frozenset(
    {Intent.PRICE_INQUIRY, Intent.TALK_TO_AGENT, Intent.BOOKING_CHANGE}
)


def _select_sales_model(intent: Intent, lead: Optional[dict]) -> tuple[str, str]:
    """Pick the sales tier for this turn — ("opus" | "sonnet", reason).

    Deterministic and recomputed per turn from state that already exists, so
    it needs no storage. Lead tier, cabin and persona are lead state, which
    makes the escalation sticky for the whole conversation of a high-value
    client; the intent rule fires for anyone on a decisive turn.
    """
    if intent in PREMIUM_INTENTS:
        return "opus", "intent"

    if lead:
        from app.models.lead import get_lead_tier

        if get_lead_tier(lead.get("score") or 0) == "gold":
            return "opus", "tier"
        if (lead.get("cabin_class") or "").lower() == "first":
            return "opus", "cabin"
        signals = lead.get("intent_signals")
        if isinstance(signals, dict) and signals.get("persona") == "experience_seeker":
            return "opus", "persona"

    return "sonnet", "default"


def _tier_calls(model_choice: str):
    """(call_with_tools, stream_with_tools, plain_call) for a tier.

    Looked up at call time so the module-level names stay patchable in tests.
    """
    if model_choice == "opus":
        return call_opus_with_tools, stream_opus_with_tools, call_opus
    if model_choice == "sonnet":
        return call_sonnet_with_tools, stream_sonnet_with_tools, call_sonnet
    return call_haiku_with_tools, stream_haiku_with_tools, call_haiku


def _generation_tier(intent: Intent, lead: Optional[dict], tunnel: str) -> tuple[str, str]:
    """Tier + reason for a generation turn. SUPPORT never escalates."""
    if tunnel != "sales":
        return "haiku", "support_tunnel"
    return _select_sales_model(intent, lead)


def _family_55_active(conversation_id: Optional[str]) -> bool:
    """5.5 models are used only on the graph engine AND inside the
    MODEL_FAMILY_55_PERCENT arm (R11). Legacy keeps 4.x."""
    from app.flags import flag
    from app.experiments import in_arm
    try:
        from app.graph.engine import use_graph
    except Exception as _e:  # noqa: silent — no graph engine importable means legacy, never 5.5
        logger.debug(f"graph engine import failed, staying on 4.x: {type(_e).__name__}")
        return False
    if not use_graph(conversation_id):
        return False
    return in_arm("model_family_55", conversation_id, int(flag("MODEL_FAMILY_55_PERCENT", 0)))


def _router_override(tier: str, tunnel: str, conversation_id: Optional[str]) -> dict:
    """Ask the router for model/effort/max_tokens. Returns {} (today's defaults)
    when nothing special applies, so the legacy path is byte-identical."""
    from app.ai import ledger
    from app.ai.router import decide, owner_reply_route, SALES_REPLY, SUPPORT_REPLY

    from app.flags import flag

    # The owner's cost switch wins over the tiers and the families (REPLY_MODEL).
    # The 100% budget template still answers first, upstream (budget_remaining).
    _owner = owner_reply_route(decisive=(tier == "opus"))
    if _owner:
        return _owner

    family_55 = _family_55_active(conversation_id)
    frac = ledger.budget_fraction()
    # Nothing to change on the 4.x family: today's behaviour, byte-identical.
    # The 80% downshift to Haiku is a change of production models, so on the
    # legacy family it waits for BUDGET_DOWNSHIFT_ENABLED (review fix); the
    # 100% template stays with budget_remaining upstream, as before.
    if not family_55 and (frac < 0.8 or not flag("BUDGET_DOWNSHIFT_ENABLED", False)):
        return {}
    task = SUPPORT_REPLY if tunnel != "sales" else SALES_REPLY
    route = decide(task, decisive=(tier == "opus"), family_55=family_55, budget_fraction=frac)
    if route.model is None:
        return {}  # budget exhausted is handled upstream by budget_remaining
    return {"model": route.model, "effort": route.effort, "max_tokens": route.max_tokens}


def _run_tiered_generation(
    intent: Intent,
    lead: Optional[dict],
    tunnel: str,
    system_parts: tuple,
    raw_message: str,
    on_chunk=None,
    conversation_id: Optional[str] = None,
    answer_turn: Optional[str] = None,
) -> tuple[Optional[str], float, Optional[dict], str, str]:
    """One tiered generation turn. Returns (text, cost, tool_entities, tier, reason).

    Shared by the AI-FIRST path and the step-5 fallback so streaming, tool-entity
    normalization, empty-tool re-call, and the default recovery text stay identical.
    When the router overrides the model, the returned "tier" is that model id, so
    messages.model_used says which model really answered.
    """
    tier, reason = _generation_tier(intent, lead, tunnel)
    call_tools, stream_tools, plain_call = _tier_calls(tier)
    _ov = _router_override(tier, tunnel, conversation_id)
    if _ov.get("model"):
        from app.ai.claude import call_reply_plain

        # The re-call keeps the route's effort and room for thinking, not the
        # plain call's defaults (CodeRabbit #255).
        def plain_call(system, message, _model=_ov["model"], _effort=_ov.get("effort", "low"), _max=_ov.get("max_tokens")):
            return call_reply_plain(_model, system, message, effort=_effort, max_tokens=_max)

    if on_chunk:
        ai_text, ai_cost, _te = stream_tools(
            system_parts, raw_message, on_chunk=on_chunk, **_ov
        )
    else:
        ai_text, ai_cost, _te = call_tools(system_parts, raw_message, **_ov)

    tool_entities = _te if _te else None
    if (not ai_text or not str(ai_text).strip()) and tool_entities:
        # Tool call succeeded but no text — re-call without tools for natural response
        ai_text, _fallback_cost = plain_call(system_parts, raw_message)
        ai_cost += _fallback_cost
        if not ai_text or not str(ai_text).strip():
            ai_text = "Let me find the best options for your trip!"

    # One question per turn while details are missing (PR-7, SLOT_POLICY_ENABLED).
    ai_text = _apply_slot_question(ai_text, lead, tunnel, answer_turn)
    return ai_text, ai_cost, tool_entities, (_ov.get("model") or tier), reason


def _apply_slot_question(text, lead, tunnel, answer_turn: Optional[str] = None):
    """The next trip question added to a reply that asks none, while details are missing (SLOT_POLICY_ENABLED).
    Not to the answer to a question or to a refusal (answer_first, #301): its question, if any, is for what they
    asked."""
    from app.flags import flag
    if tunnel != "sales" or not flag("SLOT_POLICY_ENABLED", False):
        return text
    if answer_turn in ANSWERED_IN_CHAT:
        return text
    try:
        from app.pipeline.slots import ensure_one_question, next_slot, question_for
        return ensure_one_question(text, question_for(next_slot(lead or {})))
    except Exception:  # noqa: silent — the slot nudge must never break a reply
        return text


def _contact_channel_now(lead: Optional[dict], entities: dict) -> Optional[str]:
    """Every channel wish so far, this message's included (entity_extractor.
    current_contact_channel, shared with the prompt and the queue reply)."""
    return current_contact_channel(lead, entities)


def _all_channels_refused(lead: Optional[dict], entities: dict) -> bool:
    """No calls, no texts and no email: no channel may be promised."""
    parts = {p.strip() for p in (_contact_channel_now(lead, entities) or "").split(",")}
    return {"no calls", "no texts", "no email"} <= parts


def _preferred_contact(visitor: VisitorInfo, lead: Optional[dict], entities: dict) -> Optional[str]:
    """The email when that is how the client asked to be reached ("email me
    the quotes", or no calls and no texts) and email is not refused; None keeps
    the templates' default, the phone first. The email can be the one typed in
    this very message (the visitor object predates it) or the lead's."""
    email = visitor.email or (entities or {}).get("email") or (lead or {}).get("visitor_email")
    if not email:
        return None
    channel = _contact_channel_now(lead, entities)
    if not channel:
        return None
    parts = {p.strip() for p in channel.split(",")}
    if "no email" in parts:
        return None
    if ("email" in parts and "text" not in parts) or {"no calls", "no texts"} <= parts:
        return email
    return None


def generate_response(
    intent: Intent,
    entities: dict,
    kb_results: list[KBResult],
    visitor: VisitorInfo,
    lead: Optional[dict],
    history: list[dict],
    tunnel: str,
    budget_remaining: Optional[float] = None,
    skip_templates: bool = False,
    on_chunk=None,
    conversation_id: Optional[str] = None,
) -> GeneratedResponse:
    """Decision tree for response generation.

    1. GREETING — sales: live Sonnet/Opus (Mason DNA + SITE CONTEXT); support: template.
       Sales falls back to welcome template if generation fails (never a blank greeting).
    2. CLOSING  → template ($0)
    3. TALK_TO_AGENT → template ($0)
    4. NEW_BOOKING / ROUTE_INFO + route KB data → route card + template ($0)
    4.5a. BAGGAGE / PRICE / BOOKING_CHANGE → intent-specific template ($0)
    4.5b. Smart routing: lead has data → ask missing fields in conversation
          order: route → dates → phone → email → name → handoff ($0)
    5. Otherwise, generate with the tier _select_sales_model picks:
       a. Opus — gold lead, First cabin, experience_seeker, or a decisive intent
       b. Sonnet — every other sales turn
       c. Haiku — SUPPORT tunnel
       d. If AI fails → fallback template ($0)
    """
    # Count only real user messages in history (exclude system/agent)
    user_msg_count = sum(1 for m in (history or []) if m.get("role") == "user")
    # Answer first (#301): a question or a refusal is answered in the chat, and a refusal stands until the client
    # asks for the fares. The prompt reads the same (build_conversational_prompt); here it reaches the slot policy's
    # question and the templates served when the model cannot answer.
    _answer_turn: Optional[str] = None
    _hold = False
    if tunnel == "sales":
        _answer_turn, _hold = for_this_reply(
            history, (entities or {}).get("_raw_message"), _contact_channel_now(lead, entities or {}),
        )
    # A question about a price (Amsterdam and PVD–Madrid, 4 Dec 2026): its fallback answers the question, never the
    # trip's fields (price_inquiry asks for the cities and the dates) and never a channel.
    _price_question = _answer_turn == QUESTION and on_price(history, (entities or {}).get("_raw_message"))
    # Once the client has said the price they saw, the reply does not ask what it was (CodeRabbit #314).
    _price_key = (
        "price_question_seen" if _price_question and price_said(history, (entities or {}).get("_raw_message"))
        else "price_question"
    )

    # If conversation already has user messages, GREETING is impossible
    # Client said "hey" but already started conversation — treat as GENERAL
    if intent == Intent.GREETING and user_msg_count > 1:
        intent = Intent.GENERAL_QUESTION

    # ── AI-FIRST: All messages through Claude (templates = fallback only) ──
    # Skip AI-first for: TALK_TO_AGENT (handoff logic), CLOSING (simple goodbye),
    # and SUPPORT GREETING (canned welcome — sales GREETING stays live so Mason
    # DNA + SITE CONTEXT shape the first impression).
    # skip_templates (bad words): force AI empathetic response, not scripted handoff
    # Once AI-first has tried under this budget, step 5 must not re-bill the same turn.
    _ai_first_attempted = False
    if skip_templates:
        _template_only_intents = {Intent.CLOSING}
    else:
        _template_only_intents = {Intent.TALK_TO_AGENT, Intent.CLOSING}
        if tunnel == "support":
            _template_only_intents = _template_only_intents | {Intent.GREETING}
    if intent not in _template_only_intents:
        # Budget check before AI call
        if budget_remaining is None or budget_remaining > 0:
            try:
                _static, _dynamic = build_conversational_prompt(
                    tunnel=tunnel,
                    visitor=visitor,
                    lead=lead,
                    kb_results=kb_results if kb_results else None,
                    history=history if history else None,
                    entities=entities,
                )
                _ai_first_attempted = True
                _ai_text, _ai_cost, _tool_entities, _tier, _reason = _run_tiered_generation(
                    intent,
                    lead,
                    tunnel,
                    (_static, _dynamic),
                    entities.get("_raw_message", ""),
                    on_chunk=on_chunk,
                    conversation_id=conversation_id,
                    answer_turn=_answer_turn,
                )
                if _ai_text:
                    logger.info(
                        f"AI-first response | model={_tier} reason={_reason} | intent={intent.value}"
                    )
                    return GeneratedResponse(
                        text=_ai_text,
                        model_used=_tier,
                        cost=_ai_cost,
                        tool_entities=_tool_entities,
                    )
                logger.warning("AI-first: Claude returned empty — falling through to templates")
            except Exception as e:
                logger.error(
                    f"AI-first error intent={intent.value} (falling through to templates): {e}",
                    exc_info=True,
                )

    # ── TEMPLATE FALLBACK (original logic, unchanged) ────────
    # Templates below activate ONLY if:
    # 1. Intent is TALK_TO_AGENT or CLOSING (skipped AI above)
    # 2. Claude failed/returned empty (fell through)
    # 3. Budget exceeded (skipped AI above)

    # 1. Greeting. Not over a question asked in the same message (#4217, 4 Dec: "hey skye why are the prices so
    # high?" got "Where are you flying from and to?"): the question's own fallback answers it, below.
    if intent == Intent.GREETING and _answer_turn not in ANSWERED_IN_CHAT:
        text = get_template("welcome", tunnel, visitor)
        if text:
            return GeneratedResponse(text=text, model_used="template")

    # 1.5 First follow-up: Ask about previous contact (company split policy)
    # This triggers when:
    # - User just replied to the greeting (history has welcome + first user message)
    # - And they're not already providing route/booking data
    # - SALES tunnel only (support has different flow)
    # Not over a question or a refusal ("ai" right after the welcome): step 4.4 answers it (CodeRabbit #301).
    if tunnel == "sales" and user_msg_count == 1 and history and _answer_turn not in ANSWERED_IN_CHAT:
        # Check if last AI message was a greeting
        ai_msgs = [m for m in history if m.get("role") == "ai"]
        if ai_msgs:
            last_ai_content = ai_msgs[-1].get("content", "").lower()
            is_greeting = any(w in last_ai_content for w in ["welcome", "where are you looking", "tell me"])
            
            # Check if user is already answering with route/booking info
            has_route = bool(entities.get("origin") or entities.get("destination"))
            has_dates = bool(entities.get("departure_date"))
            
            if is_greeting and not has_route and not has_dates:
                text = get_template("ask_previous_contact", tunnel, visitor)
                if text:
                    logger.info(f"[{visitor.name or 'visitor'}] Asking about previous contact (split policy)")
                    return GeneratedResponse(text=text, model_used="template")

    # 2. Closing
    if intent == Intent.CLOSING:
        text = get_template("closing", tunnel, visitor)
        if text:
            return GeneratedResponse(text=text, model_used="template")

    # 3. Talk to agent — signal orchestrator for real routing (async)
    if intent == Intent.TALK_TO_AGENT and not skip_templates:
        return GeneratedResponse(
            text="[HANDOFF_REQUESTED]",
            model_used="handoff_signal",
        )

    # 4. Route card (NEW_BOOKING or ROUTE_INFO with KB data)
    if intent in (Intent.NEW_BOOKING, Intent.ROUTE_INFO) and kb_results:
        route_kb = _has_route_data(kb_results, entities)
        if route_kb:
            route_card = _build_route_card_from_kb(route_kb)
            if route_card:
                text = get_template(
                    "route_card_response",
                    tunnel,
                    visitor,
                    route=f"{route_card.origin} → {route_card.destination}",
                    price_range=route_card.price_range,
                    airlines=route_card.airlines,
                    duration=route_card.duration,
                )
                if text:
                    return GeneratedResponse(
                        text=text,
                        model_used="template",
                        route_card=route_card,
                    )

    # ── 4.5a Intent-specific templates ────────────────────────
    # These intents have good template responses — no need for AI
    if intent == Intent.BAGGAGE_INFO:
        text = get_template("baggage_info", tunnel, visitor)
        if text:
            return GeneratedResponse(text=text, model_used="template")

    if intent == Intent.PRICE_INQUIRY:
        text = get_template(_price_key if _price_question else "price_inquiry", tunnel, visitor)
        if text:
            return GeneratedResponse(text=text, model_used="template")

    if intent == Intent.BOOKING_CHANGE and tunnel == "support":
        text = get_template("booking_change", tunnel, visitor)
        if text:
            return GeneratedResponse(text=text, model_used="template")

    # ── 4.5a-v2 Support-specific templates (V2) ──────────────
    _support_template_intents = {
        Intent.SEAT_SELECTION: "seat_selection",
        Intent.MEAL_PREFERENCE: "meal_preference",
        Intent.LOUNGE_ACCESS: "lounge_access",
        Intent.CHECK_IN: "check_in",
        Intent.VISA_INFO: "visa_info",
        Intent.TRAVEL_INSURANCE: "travel_insurance",
        Intent.PAYMENT_METHODS: "payment_methods",
        Intent.RECEIPT_REQUEST: "receipt_request",
    }
    if intent in _support_template_intents:
        text = get_template(_support_template_intents[intent], tunnel, visitor)
        if text:
            return GeneratedResponse(text=text, model_used="template")

    # ── 4.4 Answer first (#301) ───────────────────────────────
    # The model could not answer a question ("ai", "give me two airlines to compare") or a refusal ("no email"):
    # the fixed reply stays in the chat and asks for no channel (on 30 Nov the reply to "no email" asked for a
    # number). Only while a channel is missing: with both on file there is nothing to hold. A question about a price
    # is answered either way: with both channels on file, smart routing below would ask for the dates instead
    # (CodeRabbit #314).
    _lead_d = lead if isinstance(lead, dict) else {}
    _channel_missing = not (visitor.email or _lead_d.get("visitor_email")) or not (
        visitor.phone or _lead_d.get("visitor_phone")
    )
    if tunnel == "sales" and _answer_turn in ANSWERED_IN_CHAT and (_channel_missing or _price_question):
        if _channel_missing and asks_if_ai((entities or {}).get("_raw_message")):
            _key = "ai_question"
        elif _price_question:
            _key = _price_key
        elif _answer_turn == QUESTION:
            _key = "question_in_chat"
        else:
            _key = "answer_in_chat"
        text = get_template(_key, tunnel, visitor)
        if text:
            logger.info(f"Answer first: {_key} (turn={_answer_turn})")
            return GeneratedResponse(text=text, model_used="template")

    # ── 4.5b Smart routing — lead-aware template selection ────
    # SALES tunnel only. Guides conversation to collect missing lead data.
    # Uses CONVERSATION priority order (not scoring priority):
    #   route → dates → phone → email → name
    # Only activates when lead already has SOME data (not on first anonymous msg).
    if tunnel == "sales" and lead and isinstance(lead, dict):
        has_some_data = bool(
            lead.get("origin_code") or lead.get("destination_code")
            or lead.get("visitor_name") or lead.get("visitor_email")
            or lead.get("visitor_phone")
        )

        if has_some_data:
            conv_from_visitor = {
                "visitor_name": visitor.name,
                "visitor_email": visitor.email,
                "visitor_phone": visitor.phone,
            }
            missing = get_missing_fields(lead, conv_from_visitor)

            if not missing and not skip_templates:
                # All fields captured — but don't repeat handoff template
                already_sent = False
                if history:
                    for msg in reversed(history[-8:]):
                        role = msg.get("role", "")
                        if role in ("ai", "system"):
                            content = (msg.get("content") or "").lower()
                            # The handoff says "consultant": a guard that
                            # looked for "specialist" alone never saw it, and
                            # one chat got the same promise five times. The
                            # off-hours promise to a client who refused every
                            # channel says only "first thing" (CodeRabbit #255).
                            if (
                                ("specialist" in content or "consultant" in content)
                                and (
                                    "reach out" in content
                                    or "contact you" in content
                                    or "connect" in content
                                    or "within" in content
                                    or "first thing" in content
                                )
                            ):
                                already_sent = True
                                break

                if not already_sent:
                    # The 30-minute promise only while the team is at its
                    # desks; otherwise "first thing when the team is back".
                    from app.services.closing import is_within_team_hours

                    # "We'll contact you at …" names the channel the client
                    # asked for: an "email me" client is not promised a call,
                    # and one who refused every channel is promised none.
                    _contact = _preferred_contact(visitor, lead, entities)
                    _handoff_key = (
                        "specialist_handoff" if is_within_team_hours()
                        else "specialist_handoff_off_hours"
                    )
                    if _all_channels_refused(lead, entities):
                        _handoff_key += "_no_channel"
                    text = get_template(
                        _handoff_key,
                        tunnel, visitor,
                        route=lead.get("route_display", "your route"),
                        **({"contact": _contact} if _contact else {}),
                    )
                    if text:
                        logger.info(
                            "Smart routing: specialist_handoff (lead complete, first time)"
                        )
                        return GeneratedResponse(text=text, model_used="template")
                else:
                    logger.debug(
                        "specialist_handoff already sent — AI responds normally"
                    )
                # Fall through to AI-first generation

            # Check what's missing in CONVERSATION order (not scoring order). A
            # channel the client turned down is never asked for: not by the
            # prompt, not by the queue reply, not by a template either
            # (CodeRabbit #255). "Complete" above still counts it as missing.
            _wishes_now = _contact_channel_now(lead, entities)
            _refused = refused_contact_fields(_wishes_now)
            # Nor is the other contact, once the one they chose is in (CONTACT_ONE_CHANNEL, prompts.one_channel_drops),
            # nor the optional first name once it has been asked.
            from app.ai.prompts import one_channel_drops

            _refused = _refused | one_channel_drops(lead, visitor.email, visitor.phone, _wishes_now, history)
            # A refusal that stands holds every channel until the client asks for the fares (answer_first, #301).
            _not_asked = _refused | (CHANNEL_FIELDS if _hold else set())
            missing_str = " ".join(m for m in missing if m not in _not_asked)
            if _hold and not missing_str and any(m in CHANNEL_FIELDS for m in missing):
                text = get_template("answer_in_chat", tunnel, visitor)
                if text:
                    logger.info("Smart routing: answer_in_chat (a refusal stands)")
                    return GeneratedResponse(text=text, model_used="template")

            # Loop prevention: if last AI message already asked for this field, skip
            last_ai = ""
            if history:
                ai_msgs = [m for m in history if m.get("role") == "ai"]
                if ai_msgs:
                    last_ai = ai_msgs[-1].get("content", "").lower()

            # Route incomplete → let step 4 (route_card) or AI handle it
            if "route" in missing_str:
                pass  # Don't ask for route via template — too complex

            # Dates missing → ask dates (if we didn't just ask)
            elif (
                "travel dates" in missing_str
                or "departure date" in missing_str
                or "return date" in missing_str
            ):
                if not any(w in last_ai for w in ["when", "dates", "travel", "flexibility"]):
                    # If we have origin+destination, use confirm_route template
                    if lead.get("origin_code") and lead.get("destination_code"):
                        text = get_template(
                            "confirm_route", tunnel, visitor,
                            origin=lead.get("origin_code", ""),
                            destination=lead.get("destination_code", ""),
                        )
                    else:
                        text = get_template("ask_dates", tunnel, visitor)
                    if text:
                        logger.info("Smart routing: ask_dates")
                        return GeneratedResponse(text=text, model_used="template")

            # Phone missing → ask phone (if we didn't just ask)
            elif "phone" in missing_str:
                if "phone" not in last_ai and "number" not in last_ai and "reach" not in last_ai:
                    text = get_template("ask_phone", tunnel, visitor)
                    if text:
                        logger.info("Smart routing: ask_phone")
                        return GeneratedResponse(text=text, model_used="template")

            # Email missing → ask email (if we didn't just ask)
            elif "email" in missing_str:
                if "email" not in last_ai and "e-mail" not in last_ai:
                    text = get_template("ask_email", tunnel, visitor)
                    if text:
                        logger.info("Smart routing: ask_email")
                        return GeneratedResponse(text=text, model_used="template")

            # Name missing → ask name (if we didn't just ask)
            elif "name" in missing_str:
                if "name" not in last_ai:
                    text = get_template("ask_name", tunnel, visitor)
                    if text:
                        logger.info("Smart routing: ask_name")
                        return GeneratedResponse(text=text, model_used="template")

    # ── 4.9 Budget guard ─────────────────────────────────────
    if budget_remaining is not None and budget_remaining <= 0:
        logger.warning(f"Daily budget exceeded (remaining=${budget_remaining:.2f}) — skipping AI")
        fallback_key = "no_agent_available" if skip_templates else "ai_fallback"
        text = get_template(fallback_key, tunnel, visitor) or (
            "For immediate assistance, please call +1 (888) 322-7999."
            if skip_templates
            else "Let me connect you with a specialist who can help with that right away."
        )
        return GeneratedResponse(text=text, model_used="template")

    # 5. AI generation — only when AI-first was skipped (template-only intents).
    # Re-running after an empty AI-first would double-bill the same budget snapshot.
    if not _ai_first_attempted:
        _static, _dynamic = build_conversational_prompt(
            tunnel=tunnel,
            visitor=visitor,
            lead=lead,
            kb_results=kb_results if kb_results else None,
            history=history if history else None,
            entities=entities,
        )
        ai_text, ai_cost, tool_entities, tier, reason = _run_tiered_generation(
            intent,
            lead,
            tunnel,
            (_static, _dynamic),
            entities.get("_raw_message", ""),
            on_chunk=on_chunk,
            conversation_id=conversation_id,
            answer_turn=_answer_turn,
        )
        logger.info(f"Generating | model={tier} reason={reason} | intent={intent.value}")
        if ai_text:
            return GeneratedResponse(
                text=ai_text, model_used=tier, cost=ai_cost, tool_entities=tool_entities
            )

    # 5c. Fallback — the whole cascade died; make it count and shout.
    _tier_seen = locals().get("tier") or locals().get("_tier") or "unknown"
    _record_generation_fallback(intent, _tier_seen, conversation_id)
    fallback_key = "no_agent_available" if skip_templates else "ai_fallback"
    text = get_template(fallback_key, tunnel, visitor) or (
        "For immediate assistance, please call +1 (888) 322-7999."
        if skip_templates
        else "Let me connect you with a specialist who can help with that right away."
    )
    return GeneratedResponse(text=text, model_used="template")
