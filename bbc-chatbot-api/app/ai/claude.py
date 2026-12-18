"""Claude API client — Haiku + Sonnet + Opus. No abstraction, no factory."""

import logging
import re
import time
from typing import Optional

import anthropic

from config.settings import settings
from app.ai.prompts import CLASSIFIER_PROMPT
from app.flags import flag
from app.models.extraction import salvage_tool_entities, validate_tool_entities
from app.ai.prices import cost_from_usage
from app.ai.ledger import record_ai_call

logger = logging.getLogger(__name__)

# ── Emergency provider fallback (surfaced in /health as ai_fallback) ──
# The collection must never die with the primary model: on a non-timeout
# API error (overloaded / rate-limit / 5xx) the call retries ONCE against
# the cheaper fallback model. Generation quality degrades gracefully.
AI_FALLBACK_HEALTH: dict = {
    "activations_since_boot": 0,
    "last_at": None,
    "payload_errors": 0,
}


def _record_fallback(primary: str, exc: Exception) -> None:
    from datetime import datetime, timezone

    AI_FALLBACK_HEALTH["activations_since_boot"] += 1
    AI_FALLBACK_HEALTH["last_at"] = datetime.now(timezone.utc).isoformat()
    logger.error(
        f"AI FALLBACK ACTIVATED: {primary} → {settings.fallback_model} "
        f"({type(exc).__name__}: {exc})"
    )


def _is_payload_error(exc: Exception) -> bool:
    """400 invalid_request means OUR payload is broken, not the provider.
    Retrying another model resends the same broken payload (empty first
    user turn → 400 again) or silently degrades the tiering (opus's
    temperature-deprecated 400 ran the closing turns on Haiku for days)."""
    return isinstance(exc, anthropic.BadRequestError) or getattr(exc, "status_code", None) == 400


def _record_payload_error(model: str, exc: Exception) -> None:
    AI_FALLBACK_HEALTH["payload_errors"] += 1
    logger.error(
        f"AI payload-invalid, fallback skipped: model={model} "
        f"({type(exc).__name__}: {exc})"
    )

# ── Client singleton ──────────────────────────────────────────
_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    return _client


class ModelTimeout(Exception):
    """The model gave no answer within the call's time, its one retry included (raise_on_timeout): a caller
    that must tell "no answer in time" from "an answer it can't use" (the learning loop) gets this, never None."""


# ── Cost estimation ───────────────────────────────────────────
COSTS: dict[str, dict[str, float]] = {
    "claude-haiku-4-5-20251001": {
        "input": 1.0 / 1_000_000,
        "output": 5.0 / 1_000_000,
    },
    "claude-sonnet-4-20250514": {
        "input": 3.0 / 1_000_000,
        "output": 15.0 / 1_000_000,
    },
    "claude-sonnet-4-6": {
        "input": 3.0 / 1_000_000,
        "output": 15.0 / 1_000_000,
    },
    "claude-opus-4-8": {
        "input": 5.0 / 1_000_000,
        "output": 25.0 / 1_000_000,
    },
}

# Fallback rates per model family. Model ids are env-overridable, and an id
# missing from COSTS used to record $0.00 silently — a wrong-by-a-cent
# estimate beats an invisible spend.
FAMILY_COSTS: dict[str, dict[str, float]] = {
    "haiku": COSTS["claude-haiku-4-5-20251001"],
    "sonnet": COSTS["claude-sonnet-4-6"],
    "opus": COSTS["claude-opus-4-8"],
}


def _estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Legacy two-counter estimate. Kept only for callers that have no usage
    object; prefer prices.cost_from_usage, which also counts the cache tokens."""
    rates = COSTS.get(model)
    if rates is None:
        rates = next(
            (r for family, r in FAMILY_COSTS.items() if family in model), None
        )
        if rates is None:
            logger.warning(f"No cost rates for model={model} — recording $0")
            rates = {"input": 0.0, "output": 0.0}
        else:
            logger.warning(f"No exact cost entry for model={model} — using family rates")
    return round(
        input_tokens * rates["input"] + output_tokens * rates["output"], 6
    )


# ── Per-tier response caps ────────────────────────────────────
# Sales answers were clipping at 200 tokens; the premium tiers get room to
# finish a thought.
HAIKU_TOOL_MAX_TOKENS = 200
SONNET_MAX_TOKENS = 400
OPUS_MAX_TOKENS = 450
# Offline synthesis, not a chat reply — it returns JSON, not two sentences.
LEARNING_MAX_TOKENS = 2500


def _build_system(system_prompt):
    """Convert system prompt to cached blocks if tuple (static, dynamic)."""
    if isinstance(system_prompt, tuple):
        static, dynamic = system_prompt
        blocks = [
            {"type": "text", "text": static, "cache_control": {"type": "ephemeral"}},
        ]
        if dynamic and dynamic.strip():
            blocks.append({"type": "text", "text": dynamic})
        return blocks
    return system_prompt  # string — classify, summary, legacy


# ── Payload guards ────────────────────────────────────────────
# Anthropic requires a NON-EMPTY user-first message. Greet-first (#170)
# made ai-first histories the norm, and an empty client turn reaching
# messages[0] 400s the whole call ("messages.0: user messages must have
# non-empty content") — live mid-purchase conversations got the dead-end
# template. The stub keeps the payload valid; the conversation context
# lives in the system prompt ([CONVERSATION] block), so nothing is lost.
_EMPTY_USER_STUB = "(client opened the chat)"


def _build_messages(user_message: str) -> list[dict]:
    """Single-turn payload that never carries an empty user message."""
    content = user_message if (user_message or "").strip() else _EMPTY_USER_STUB
    return [{"role": "user", "content": content}]


# ── Per-model sampling-parameter policy ───────────────────────
# claude-opus-4-8 rejects `temperature` ("400 'temperature' is deprecated
# for this model") — every opus call died and the provider fallback
# quietly rescued the decisive tiers onto Haiku. Strip what a model
# rejects; keep the params for the models that accept them. Prefix match
# so env-pinned versioned ids stay covered.
_PARAM_DENYLIST: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("claude-opus-4-8", ("temperature",)),
)
_STRIP_LOGGED: set[str] = set()  # log once per model per process


def _sampling_params(model: str, **params) -> dict:
    for prefix, denied in _PARAM_DENYLIST:
        if model.startswith(prefix):
            kept = {k: v for k, v in params.items() if k not in denied}
            if model not in _STRIP_LOGGED:
                _STRIP_LOGGED.add(model)
                logger.info(
                    f"[model-params] {model}: stripping "
                    f"{sorted(set(params) - set(kept))} (deprecated for this model)"
                )
            return kept
    return params


def _family_call_kwargs(model: str, temperature: float, max_tokens: int, effort: str = "low") -> dict:
    """The model-specific call kwargs. 5.5 takes effort, no sampling knobs, and
    needs room for thinking inside max_tokens; 4.x keeps temperature."""
    if _is_55(model):
        return {"max_tokens": max(max_tokens, 512), "output_config": {"effort": effort}}
    return {"max_tokens": max_tokens, **_sampling_params(model, temperature=temperature)}


# ── API calls ─────────────────────────────────────────────────

def call_haiku(system_prompt, user_message: str, task: str = "haiku") -> tuple[Optional[str], float]:
    """Call Claude Haiku (cheap, fast). Returns (text, cost) — (None, 0) on failure."""
    return _call_model(
        model=settings.claude_haiku_model,
        system_prompt=system_prompt,
        user_message=user_message,
        max_tokens=150,
        temperature=0.3,
        task=task,
    )


def call_sonnet(system_prompt, user_message: str) -> tuple[Optional[str], float]:
    """Call Claude Sonnet (sales default). Returns (text, cost) — (None, 0) on failure."""
    return _call_model(
        model=settings.claude_sonnet_model,
        system_prompt=system_prompt,
        user_message=user_message,
        max_tokens=SONNET_MAX_TOKENS,
        temperature=0.6,
        task="sales_reply",
    )


def call_opus(system_prompt, user_message: str) -> tuple[Optional[str], float]:
    """Call Claude Opus (premium turns). Returns (text, cost) — (None, 0) on failure."""
    return _call_model(
        model=settings.claude_opus_model,
        system_prompt=system_prompt,
        user_message=user_message,
        max_tokens=OPUS_MAX_TOKENS,
        temperature=0.6,
        task="opus",
    )


def call_sonnet_learning(system_prompt, user_message: str, task: str = "learn") -> tuple[Optional[str], float]:
    """Call Sonnet for offline pattern synthesis (the daily learning loop).

    Separate from call_sonnet because synthesis needs room the chat caps deny,
    and a colder temperature: this reads conversations, it does not talk to
    clients.
    """
    return _call_model(
        model=settings.claude_sonnet_model,
        system_prompt=system_prompt,
        user_message=user_message,
        max_tokens=LEARNING_MAX_TOKENS,
        temperature=0.2,
        task=task,
        # Its own wait: up to 2,500 tokens over a day's chats don't come in the chat's 15 s. No SDK retry on
        # top (with it, each try waited three times over), and a timeout is told apart (ModelTimeout).
        timeout=settings.learning_timeout_seconds,
        sdk_retries=0,
        raise_on_timeout=True,
    )


def classify_intent(message: str) -> tuple[Optional[str], float]:
    """Classify message intent using Haiku. Returns (category_string, cost)."""
    text, cost = _call_model(
        model=settings.claude_haiku_model,
        system_prompt=CLASSIFIER_PROMPT,
        user_message=message,
        max_tokens=20,
        temperature=0,
        task="classify",
    )
    return text, cost


def call_haiku_extract(system_prompt, user_message: str, task: str = "extract",
                       max_tokens: int = 600) -> tuple[Optional[str], float]:
    """Haiku reading facts out of a client's words as JSON: cold, with room for a handful of fields (call_haiku's 150
    tokens cut an object short). Returns (text, cost); (None, 0) on failure."""
    return _call_model(
        model=settings.claude_haiku_model,
        system_prompt=system_prompt,
        user_message=user_message,
        max_tokens=max_tokens,
        temperature=0,
        task=task,
    )


def _is_55(model: str) -> bool:
    return "-5-5" in model


def _text_from_blocks(response) -> str:
    """Concatenate the text blocks. On a 5.5 model the first block can be
    `thinking`, so response.content[0].text is not safe there."""
    parts = []
    for block in getattr(response, "content", None) or []:
        if getattr(block, "type", None) == "text":
            parts.append(getattr(block, "text", "") or "")
    if parts:
        # A block that says again what an earlier one said keeps only its new sentences (_not_said_before).
        out = ""
        for part in parts:
            rest = _not_said_before(out, part) if out.strip() else part.strip()
            if rest == part.strip():
                out += part
            elif rest:
                out = f"{out.rstrip()} {rest}"
        return out.strip()
    # Pre-5.5 shape, or a response with a single text block.
    try:
        return response.content[0].text.strip()
    except (AttributeError, IndexError, TypeError):  # noqa: silent — no text block; '' is the right empty answer
        return ""


_UTILITY_TASKS = frozenset({"classify", "iata", "summary"})


def _utility_model(model: str, task: str) -> str:
    """Route a utility task (classify/iata/summary) to Haiku 5.5 when the flag
    is on — the quick win on the legacy engine, before the full router. Scoped
    by task, never by the wrapper: call_haiku also serves customer replies."""
    if task in _UTILITY_TASKS and flag("UTILITY_MODEL_55", False) and model == settings.claude_haiku_model:
        return settings.claude_haiku_55_model
    return model


def _call_model(
    model: str,
    system_prompt,
    user_message: str,
    max_tokens: int,
    temperature: float,
    _is_fallback: bool = False,
    task: str = "other",
    effort: str = "low",
    timeout: Optional[float] = None,
    sdk_retries: Optional[int] = None,
    raise_on_timeout: bool = False,
) -> tuple[Optional[str], float]:
    """Internal: make a single Claude API call with logging and 1 retry on timeout. Returns (text, cost).
    `effort` applies to the 5.5 family only (output_config); every caller but
    the REPLY_MODEL re-call keeps the default. `timeout`: this call's wait
    (settings.claude_timeout when None); `sdk_retries`: the SDK's own retries
    for it (the client's default when None); `raise_on_timeout`: ModelTimeout
    instead of (None, 0.0) when both tries ran out of time."""
    # Never on the fallback: fallback_model is the old Haiku, and routing it
    # back to Haiku 5.5 would retry the model that just failed.
    if not _is_fallback:
        model = _utility_model(model, task)
    wait = timeout or settings.claude_timeout
    client = _get_client() if sdk_retries is None else _get_client().with_options(max_retries=sdk_retries)
    start = time.time()
    logger.info(f"Claude START | model={model} max_tokens={max_tokens} task={task}")

    for attempt in range(2):
        try:
            # 5.5 takes no temperature/top_p/top_k and needs room for thinking
            # inside max_tokens; effort replaces the sampling knobs.
            if _is_55(model):
                # Through extra_body: requirements allow SDKs older than the
                # typed output_config parameter, and there a keyword is a
                # TypeError that never reaches the provider fallback.
                params = dict(extra_body={"output_config": {"effort": effort}})
                call_max = max(max_tokens, 512)
            else:
                params = _sampling_params(model, temperature=temperature)
                call_max = max_tokens
            response = client.messages.create(
                model=model,
                max_tokens=call_max,
                **params,
                system=_build_system(system_prompt),
                messages=_build_messages(user_message),
                timeout=wait,
            )

            elapsed = round(time.time() - start, 3)
            usage = response.usage
            input_tokens = usage.input_tokens
            output_tokens = usage.output_tokens
            cost = cost_from_usage(model, usage)
            if getattr(response, "stop_reason", None) == "refusal":
                record_ai_call(task=task, model=model, usage=usage,
                               latency_ms=int(elapsed * 1000), status="refusal",
                               request_id=getattr(response, "id", None))
                logger.warning(f"Claude refusal | model={model} task={task}")
                return None, cost
            text = _text_from_blocks(response)

            record_ai_call(task=task, model=model, usage=usage,
                           latency_ms=int(elapsed * 1000), status="ok",
                           request_id=getattr(response, "id", None))
            logger.info(
                f"Claude SUCCESS | model={model} in={input_tokens} out={output_tokens} "
                f"cost=${cost:.6f} time={elapsed}s"
            )
            return text, cost

        except anthropic.APITimeoutError as e:
            logger.error(f"Claude timeout ({wait}s) model={model} attempt={attempt + 1}/2: {type(e).__name__}")
            if attempt == 0:
                continue  # retry once — timeouts never trigger the fallback model
            record_ai_call(task=task, model=model, cost=0.0, status="timeout")
            if raise_on_timeout:
                raise ModelTimeout(f"no answer from {model} in {wait}s, twice") from e
            return None, 0.0
        except anthropic.APIError as e:
            logger.error(f"Claude API error: {e} | model={model} | status={getattr(e, 'status_code', 'N/A')}")
            if _is_payload_error(e):
                _record_payload_error(model, e)
                record_ai_call(task=task, model=model, cost=0.0, status="error")
                return None, 0.0
            if not _is_fallback and model != settings.fallback_model:
                _record_fallback(model, e)
                record_ai_call(task=task, model=model, cost=0.0, status="fallback")
                return _call_model(
                    settings.fallback_model, system_prompt, user_message,
                    max_tokens, temperature, _is_fallback=True, task=task,
                    timeout=timeout, sdk_retries=sdk_retries, raise_on_timeout=raise_on_timeout,
                )
            record_ai_call(task=task, model=model, cost=0.0, status="error")
            return None, 0.0
        except Exception as e:
            logger.error(f"Claude unexpected error: {type(e).__name__}: {e} | model={model}")
            record_ai_call(task=task, model=model, cost=0.0, status="error")
            return None, 0.0

    return None, 0.0


# ── Travel extraction tool ────────────────────────────────────
TRAVEL_TOOL = {
    "name": "save_travel_details",
    "description": (
        "IMPORTANT: Always write a helpful response to the customer AND save their travel details. Never call this tool without also responding. "
        "Save travel details from the customer's message. "
        "Call when customer mentions route, destination, dates, or trip type. Do NOT call on greetings, confirmations, or questions without travel details.\n"
        "RULES:\n"
        "1. CITIES: Convert to 3-letter IATA code. Handle typos: londn=LHR, dubei=DXB, millan=MXP, pariz=CDG. "
        "Handle slang: nyc=JFK, la=LAX, lon=LHR, chi=ORD, sf=SFO, bos=BOS, vegas=LAS.\n"
        "2. ORIGIN/DEST: First city mentioned=origin, second=destination. "
        "'jfk lhr' means origin=JFK dest=LHR. 'I am from London, fly to Dubai' means origin=LHR dest=DXB.\n"
        "3. CHANGED MIND: Use LAST mentioned value. 'from JFK no wait LAX' means origin=LAX. "
        "Signals: actually, no wait, I mean, sorry, not X but Y.\n"
        "4. IGNORE IRRELEVANT: 'friend works at JFK' — JFK is NOT origin. "
        "'last time I flew to London' — ignore past trips, extract only CURRENT request.\n"
        "5. TRIP TYPE: oneway/ow/single=one_way. roundtrip/rt/return=round_trip. "
        "If return date exists, use round_trip even if they said one way.\n"
        "6. DATES: Convert to YYYY-MM-DD, counted from today's date (VISITOR CONTEXT): a date with no "
        "year is its NEXT occurrence — asked in November, 'june 15' is June 15 of next year. "
        "If too vague like 'next month', omit. "
        "Dates must be today or in the future — never return a past date; resolve a past-looking date "
        "to its next future occurrence. For numeric dates like 09/05 assume MM/DD unless the first "
        "number is > 12 (then DD/MM)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "origin": {
                "type": "string",
                "description": (
                    "3-letter IATA airport code for departure city (e.g. JFK, LHR, CDG, DXB). "
                    "Use the MAIN international airport."
                ),
            },
            "destination": {
                "type": "string",
                "description": (
                    "3-letter IATA airport code for arrival city (e.g. MXP for Milan, "
                    "FLR for Florence, NRT for Tokyo)."
                ),
            },
            "departure_date": {
                "type": "string",
                "description": "Departure date in YYYY-MM-DD format. Must be today or later — never a past date.",
            },
            "return_date": {
                "type": "string",
                "description": "Return date in YYYY-MM-DD format. Must be today or later. Omit if one-way.",
            },
            "trip_type": {
                "type": "string",
                "enum": ["one_way", "round_trip"],
                "description": "one_way or round_trip based on customer message.",
            },
        },
    },
}


# PR-0: the tool had nowhere to put the travelers. The model would write
# "2 travelers" in its reply and the lead kept passengers NULL — the merge in
# orchestrator STEP 6.1 already accepted passengers and cabin_class, but the
# schema never offered them. Behind PAX_TOOL_FIELDS so the old schema stays
# byte-for-byte what it was until the owner turns it on.
_PAX_RULES = (
    "\n7. PASSENGERS: the total number of travelers, children and infants included. "
    "A senior is an adult. 'only me', 'just me', 'solo', 'myself' = 1. "
    "'my wife and I', 'me and my husband' = 2. 'N tickets' = N. "
    "Omit it when the customer has not said a number or is undecided ('2 maybe 3') — never guess. "
    "Also call the tool when the customer gives only the number of travelers or the cabin.\n"
    "8. CABIN: only when the customer names it."
)

_PAX_PROPERTIES = {
    "passengers": {
        "type": "integer",
        "minimum": 1,
        "maximum": 9,
        "description": "Total travelers (adults + children + infants), only when the customer said it.",
    },
    "children": {
        "type": "integer",
        "minimum": 0,
        "maximum": 8,
        "description": "Children aged 2-11, already counted in passengers.",
    },
    "infants": {
        "type": "integer",
        "minimum": 0,
        "maximum": 8,
        "description": "Infants under 2, already counted in passengers.",
    },
    "cabin_class": {
        "type": "string",
        "enum": ["business", "first", "premium_economy"],
        "description": "Cabin, only when the customer names it.",
    },
}


def travel_tool() -> dict:
    """The tool schema for this call: today's, or today's plus the travelers."""
    if not flag("PAX_TOOL_FIELDS", False):
        return TRAVEL_TOOL
    return {
        **TRAVEL_TOOL,
        "description": TRAVEL_TOOL["description"] + _PAX_RULES,
        "input_schema": {
            **TRAVEL_TOOL["input_schema"],
            "properties": {**TRAVEL_TOOL["input_schema"]["properties"], **_PAX_PROPERTIES},
        },
    }


def call_haiku_with_tools(
    system_prompt, user_message: str, *, model: Optional[str] = None,
    max_tokens: Optional[int] = None, effort: str = "low",
) -> tuple[Optional[str], float, dict]:
    """Call Haiku with travel extraction tool. Returns (text, cost, entities)."""
    return _call_model_with_tools(
        model or settings.claude_haiku_model, system_prompt, user_message,
        max_tokens=max_tokens or HAIKU_TOOL_MAX_TOKENS, temperature=0.3, effort=effort,
    )


def call_sonnet_with_tools(
    system_prompt, user_message: str, *, model: Optional[str] = None,
    max_tokens: Optional[int] = None, effort: str = "low",
) -> tuple[Optional[str], float, dict]:
    """Call Sonnet with travel extraction tool. Returns (text, cost, entities)."""
    return _call_model_with_tools(
        model or settings.claude_sonnet_model, system_prompt, user_message,
        max_tokens=max_tokens or SONNET_MAX_TOKENS, temperature=0.6, effort=effort,
    )


def call_opus_with_tools(
    system_prompt, user_message: str, *, model: Optional[str] = None,
    max_tokens: Optional[int] = None, effort: str = "medium",
) -> tuple[Optional[str], float, dict]:
    """Call Opus with travel extraction tool. Returns (text, cost, entities)."""
    return _call_model_with_tools(
        model or settings.claude_opus_model, system_prompt, user_message,
        max_tokens=max_tokens or OPUS_MAX_TOKENS, temperature=0.6, effort=effort,
    )


def _tool_input(response) -> dict:
    """The arguments of every save_travel_details call in a response, merged:
    a second call adds to the first (a later value wins), it does not erase
    it — every call is answered "saved" (CodeRabbit #261)."""
    merged: dict = {}
    for block in getattr(response, "content", None) or []:
        if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == "save_travel_details":
            raw_in = getattr(block, "input", None)
            if isinstance(raw_in, dict):
                merged.update(raw_in)
    return merged


def _parse_tool_response(response) -> tuple[str, dict]:
    """(text, raw_tool_entities) from a messages response."""
    text = ""
    for block in response.content:
        if getattr(block, "type", None) == "text":
            text = (getattr(block, "text", None) or "").strip()
    return text, _tool_input(response)


def _validate_with_reprompt(
    model: str,
    system_prompt,
    user_message: str,
    max_tokens: int,
    temperature: float,
    raw_entities: dict,
    effort: str = "low",
) -> tuple[dict, float]:
    """Typed gate on tool arguments. Returns (entities_to_use, extra_cost).

    Valid → cleaned dict. Invalid → ONE re-prompt with the validation error
    appended; a second failure drops the invalid fields (salvage) — the reply
    must never crash over a bad tool argument.
    """
    if not raw_entities:
        return {}, 0.0
    validated, verr = validate_tool_entities(raw_entities)
    if verr is None:
        return validated, 0.0

    logger.warning(f"Tool args failed validation — re-prompting once: {verr}")
    try:
        retry_message = (
            f"{user_message}\n\n(SYSTEM: your save_travel_details arguments "
            f"failed validation:\n{verr}\nCall the tool again with corrected "
            f"arguments.)"
        )
        response = _get_client().messages.create(
            model=model,
            **_family_call_kwargs(model, temperature, max_tokens, effort),
            system=_build_system(system_prompt),
            messages=_build_messages(retry_message),
            tools=[travel_tool()],
            timeout=settings.claude_timeout,
        )
        extra_cost = cost_from_usage(model, response.usage)
        record_ai_call(task="sales_reply", model=model, usage=response.usage,
                       status="ok", request_id=getattr(response, "id", None))
        _text2, raw2 = _parse_tool_response(response)
        if raw2:
            validated2, verr2 = validate_tool_entities(raw2)
            if verr2 is None:
                logger.info("Tool args corrected on re-prompt")
                return validated2, extra_cost
        logger.error(
            "Tool args still invalid after re-prompt — dropping invalid fields"
        )
        return salvage_tool_entities(raw_entities), extra_cost
    except Exception as e:
        logger.error(f"Validation re-prompt failed ({e}) — dropping invalid fields")
        return salvage_tool_entities(raw_entities), 0.0


# ── The rest of a reply that stopped at the tool call ─────────
# stop_reason "tool_use" is a turn that is not finished: the model waits for
# the tool's answer and writes its reply after it. It often calls the tool
# first, or writes one short line before it ("I'll save those details for
# you.") — and the reply ended there: the client got that line alone (16 Nov
# 2026), or no words at all, which the plain re-call without the tool then
# had to cover (generator._run_tiered_generation). Railway, 1-16 Nov: of the
# streamed turns that saved details, about half had no words and most of the
# rest one short line. The tool's answer now goes back and the model finishes
# its reply; it cannot call the tool a second time (tool_choice none).
# How the rest of the reply is written, whatever was saved: short, one
# question at most, and nothing about saving, a system or a tool. 17 Nov:
# "I notice the system needs your departure date" (to a client who had
# given it), and replies past the widget's 350 characters lost their
# closing question to the cut (validator.MAX_LENGTH).
_FINISH_RULES = (
    "Now finish your reply to the client in one or two short sentences, with "
    "at most one question, never mentioning saving, a system or a tool"
)
_TOOL_SAVED = (
    f"Saved. {_FINISH_RULES} — or, if your words before the tool call already "
    "answer the client, end your turn without writing more."
)
_NO_TOOL = {"type": "none"}


def _same_value(sent, kept) -> bool:
    # The check only tidies a value ("jfk" is kept as "JFK"); that is not a change.
    return str(sent).strip().upper() == str(kept).strip().upper()


def _tool_answer(sent: dict, kept: dict) -> str:
    """What the tool answers. Everything the model sent was kept: _TOOL_SAVED.
    The typed check dropped or a re-prompt changed something: exactly what the
    lead now holds and what it does not, so the reply never confirms a detail
    that was not saved (a return before the departure, say — CodeRabbit #261).
    Travel details only (codes, dates, counts, cabin): no contact data."""
    sent = {k: v for k, v in (sent or {}).items() if v is not None}
    kept = kept or {}
    if all(k in kept and _same_value(v, kept[k]) for k, v in sent.items()):
        return _TOOL_SAVED
    held = ", ".join(f"{k} {v}" for k, v in kept.items()) or "nothing"
    lost = [k for k in sent if k not in kept]
    return (
        f"Saved as: {held}."
        + (f" Not saved, not valid: {', '.join(lost)}." if lost else "")
        + f" {_FINISH_RULES}. Confirm only the details as saved above"
        + ("; ask the client again for what was not saved." if lost else ".")
    )


def _assistant_turn(response) -> list[dict]:
    """The model's own turn, sent back as plain params: its thinking (with the
    signature the API checks), its words and its tool calls. Empty words are
    left out — the API refuses an empty text block."""
    blocks: list[dict] = []
    for block in getattr(response, "content", None) or []:
        kind = getattr(block, "type", None)
        if kind == "thinking":
            blocks.append({
                "type": "thinking",
                "thinking": getattr(block, "thinking", "") or "",
                "signature": getattr(block, "signature", "") or "",
            })
        elif kind == "redacted_thinking":
            blocks.append({"type": "redacted_thinking", "data": getattr(block, "data", "") or ""})
        elif kind == "text":
            words = getattr(block, "text", None) or ""
            if words.strip():
                blocks.append({"type": "text", "text": words})
        elif kind == "tool_use":
            raw_in = getattr(block, "input", None)
            blocks.append({
                "type": "tool_use",
                "id": getattr(block, "id", None),
                "name": getattr(block, "name", None),
                "input": dict(raw_in) if isinstance(raw_in, dict) else {},
            })
    return blocks


def _after_tool_messages(user_message: str, response, answer: str = _TOOL_SAVED) -> Optional[list[dict]]:
    """The conversation that lets the model finish: the client's message, the
    model's turn up to the tool call, and the tool's answer for every call in
    it (the API wants one per call). None when the turn did not stop at a
    tool call."""
    if getattr(response, "stop_reason", None) != "tool_use":
        return None
    turn = _assistant_turn(response)
    answers = [
        {"type": "tool_result", "tool_use_id": block["id"], "content": answer}
        for block in turn
        if block["type"] == "tool_use" and block["id"]
    ]
    if not answers:
        return None
    return _build_messages(user_message) + [
        {"role": "assistant", "content": turn},
        {"role": "user", "content": answers},
    ]


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _said(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def _not_said_before(before: str, after: str) -> str:
    """`after` without the sentences `before` already holds. The model often writes its question before the tool call
    and again after it: 18 Dec 2026, "When are you looking to depart? When are you looking to depart?" (#4685) and a
    whole paragraph twice (#4659), sent to the client as one reply."""
    held = {_said(s) for s in _SENTENCE_END.split(before or "") if s.strip()}
    if not held:
        return (after or "").strip()
    kept = [s for s in _SENTENCE_END.split((after or "").strip()) if s.strip() and _said(s) not in held]
    return " ".join(s.strip() for s in kept)


def _join_reply(before: str, after: str) -> str:
    """The words before the tool call and the rest, as one reply, with no sentence said twice."""
    before = (before or "").strip()
    after = _not_said_before(before, after)
    if before and after:
        return f"{before} {after}"
    return before or after


def _finish_after_tool(
    model: str, system_prompt, user_message: str, response, tool: dict,
    max_tokens: int, temperature: float, effort: str, answer: str = _TOOL_SAVED,
) -> tuple[str, float]:
    """The rest of a reply that stopped at the tool call: (words, cost).
    ('', 0.0) when it did not stop there, or when this call fails — the turn
    then keeps what it has, as before; it is never lost over this call.
    `answer` is the tool's answer (_tool_answer: what was really saved)."""
    messages = _after_tool_messages(user_message, response, answer)
    if messages is None:
        return "", 0.0
    start = time.time()
    try:
        rest = _get_client().messages.create(
            model=model,
            **_family_call_kwargs(model, temperature, max_tokens, effort),
            system=_build_system(system_prompt),
            messages=messages,
            tools=[tool],
            tool_choice=_NO_TOOL,
            timeout=settings.claude_timeout,
        )
        words = _text_from_blocks(rest)
    except Exception as e:  # noqa: BLE001 — broad on purpose: the reply must survive this call
        logger.warning(f"Claude+Tool rest of the reply failed ({type(e).__name__}): keeping the words before the tool call")
        record_ai_call(task="sales_reply", model=model, cost=0.0, status="error")
        return "", 0.0
    cost = cost_from_usage(model, rest.usage)
    record_ai_call(task="sales_reply", model=model, usage=rest.usage,
                   latency_ms=int((time.time() - start) * 1000), status="ok",
                   request_id=getattr(rest, "id", None))
    return words, cost


def _stream_finish_after_tool(
    model: str, system_prompt, user_message: str, response, tool: dict,
    max_tokens: int, temperature: float, effort: str,
    on_chunk=None, after_words: bool = False, answer: str = _TOOL_SAVED,
) -> tuple[str, float]:
    """_finish_after_tool, streamed: the rest goes to the client as it comes,
    one space after the words already sent (`after_words`). A stream that
    breaks halfway gives ('', 0.0): what it sent is replaced at stream_end by
    the stored reply, which keeps the words before the tool call."""
    messages = _after_tool_messages(user_message, response, answer)
    if messages is None:
        return "", 0.0
    start = time.time()
    words = ""
    try:
        with _get_client().messages.stream(
            model=model,
            **_family_call_kwargs(model, temperature, max_tokens, effort),
            system=_build_system(system_prompt),
            messages=messages,
            tools=[tool],
            tool_choice=_NO_TOOL,
            timeout=settings.claude_timeout,
        ) as stream:
            for chunk in stream.text_stream:
                if not words:
                    chunk = (chunk or "").lstrip()
                    if not chunk:
                        continue
                    if after_words and on_chunk:
                        on_chunk(" ")
                words += chunk
                if on_chunk and chunk:
                    on_chunk(chunk)
            rest = stream.get_final_message()
    except Exception as e:  # noqa: BLE001 — broad on purpose: the reply must survive this call
        logger.warning(f"Claude+Tool STREAM rest of the reply failed ({type(e).__name__}): keeping the words before the tool call")
        record_ai_call(task="sales_reply", model=model, cost=0.0, status="error")
        return "", 0.0
    cost = cost_from_usage(model, rest.usage)
    record_ai_call(task="sales_reply", model=model, usage=rest.usage,
                   latency_ms=int((time.time() - start) * 1000), status="ok",
                   request_id=getattr(rest, "id", None))
    return words.strip(), cost


def _call_model_with_tools(
    model: str,
    system_prompt,
    user_message: str,
    max_tokens: int,
    temperature: float,
    _is_fallback: bool = False,
    effort: str = "low",
) -> tuple[Optional[str], float, dict]:
    """Internal: one generation call carrying the travel extraction tool.

    entities contains keys Claude extracted (origin, destination, etc.),
    validated through app.models.extraction (typed boundary).
    Empty dict if Claude did not call the tool or on failure.
    """
    start = time.time()
    logger.info(f"Claude+Tool START | model={model}")
    tool = travel_tool()

    try:
        response = _get_client().messages.create(
            model=model,
            **_family_call_kwargs(model, temperature, max_tokens, effort),
            system=_build_system(system_prompt),
            messages=_build_messages(user_message),
            tools=[tool],
            timeout=settings.claude_timeout,
        )

        elapsed = round(time.time() - start, 3)
        cost = cost_from_usage(model, response.usage)
        record_ai_call(task="sales_reply", model=model, usage=response.usage,
                       latency_ms=int(elapsed * 1000), status="ok",
                       request_id=getattr(response, "id", None))

        text, raw_entities = _parse_tool_response(response)
        tool_entities, extra_cost = _validate_with_reprompt(
            model, system_prompt, user_message, max_tokens, temperature,
            raw_entities,
        )
        cost += extra_cost
        # After the check: the tool answers with what was really saved.
        rest, rest_cost = _finish_after_tool(
            model, system_prompt, user_message, response, tool,
            max_tokens, temperature, effort,
            answer=_tool_answer(raw_entities, tool_entities),
        )
        if rest:
            text = _join_reply(text, rest)
        cost += rest_cost

        logger.info(
            f"Claude+Tool SUCCESS | text={len(text)}ch entities={list(tool_entities.keys())} "
            f"cost=${cost:.6f} time={elapsed}s"
            + (f" after_tool={len(rest)}ch total={round(time.time() - start, 3)}s" if rest else "")
        )
        return text, cost, tool_entities

    except anthropic.APITimeoutError:
        logger.warning(f"Claude+Tool timeout ({settings.claude_timeout}s) — retrying once")
        try:
            response = _get_client().messages.create(
                model=model,
                **_family_call_kwargs(model, temperature, max_tokens, effort),
                system=_build_system(system_prompt),
                messages=_build_messages(user_message),
                tools=[tool],
                timeout=settings.claude_timeout,
            )
            elapsed = round(time.time() - start, 3)
            cost = cost_from_usage(model, response.usage)
            record_ai_call(task="sales_reply", model=model, usage=response.usage,
                           latency_ms=int(elapsed * 1000), status="ok",
                           request_id=getattr(response, "id", None))
            text, raw_entities = _parse_tool_response(response)
            tool_entities, extra_cost = _validate_with_reprompt(
                model, system_prompt, user_message, max_tokens, temperature,
                raw_entities,
            )
            cost += extra_cost
            rest, rest_cost = _finish_after_tool(
                model, system_prompt, user_message, response, tool,
                max_tokens, temperature, effort,
                answer=_tool_answer(raw_entities, tool_entities),
            )
            if rest:
                text = _join_reply(text, rest)
            cost += rest_cost
            logger.info(f"Claude+Tool RETRY SUCCESS | time={elapsed}s")
            return text, cost, tool_entities
        except Exception as retry_err:
            logger.error(f"Claude+Tool retry also failed: {retry_err}")
            return None, 0.0, {}
    except anthropic.APIError as e:
        logger.error(
            f"Claude+Tool API error: {e} | status={getattr(e, 'status_code', 'N/A')}"
        )
        if _is_payload_error(e):
            _record_payload_error(model, e)
            return None, 0.0, {}
        if not _is_fallback and model != settings.fallback_model:
            _record_fallback(model, e)
            return _call_model_with_tools(
                settings.fallback_model, system_prompt, user_message,
                max_tokens, temperature, _is_fallback=True,
            )
        return None, 0.0, {}
    except Exception as e:
        logger.error(f"Claude+Tool error: {type(e).__name__}: {e}")
        return None, 0.0, {}


def stream_haiku_with_tools(
    system_prompt, user_message: str, on_chunk=None, *, model: Optional[str] = None,
    max_tokens: Optional[int] = None, effort: str = "low",
) -> tuple[Optional[str], float, dict]:
    """Stream Haiku with tool support. Calls on_chunk(text) per delta."""
    return _stream_model_with_tools(
        model or settings.claude_haiku_model, system_prompt, user_message,
        max_tokens=max_tokens or HAIKU_TOOL_MAX_TOKENS, temperature=0.3, on_chunk=on_chunk, effort=effort,
    )


def stream_sonnet_with_tools(
    system_prompt, user_message: str, on_chunk=None, *, model: Optional[str] = None,
    max_tokens: Optional[int] = None, effort: str = "low",
) -> tuple[Optional[str], float, dict]:
    """Stream Sonnet with tool support. Calls on_chunk(text) per delta."""
    return _stream_model_with_tools(
        model or settings.claude_sonnet_model, system_prompt, user_message,
        max_tokens=max_tokens or SONNET_MAX_TOKENS, temperature=0.6, on_chunk=on_chunk, effort=effort,
    )


def stream_opus_with_tools(
    system_prompt, user_message: str, on_chunk=None, *, model: Optional[str] = None,
    max_tokens: Optional[int] = None, effort: str = "medium",
) -> tuple[Optional[str], float, dict]:
    """Stream Opus with tool support. Calls on_chunk(text) per delta."""
    return _stream_model_with_tools(
        model or settings.claude_opus_model, system_prompt, user_message,
        max_tokens=max_tokens or OPUS_MAX_TOKENS, temperature=0.6, on_chunk=on_chunk, effort=effort,
    )


def _stream_model_with_tools(
    model: str,
    system_prompt,
    user_message: str,
    max_tokens: int,
    temperature: float,
    on_chunk=None,
    effort: str = "low",
) -> tuple[Optional[str], float, dict]:
    """Internal: streamed generation carrying the travel extraction tool.

    Returns the same (text, cost, tool_entities) as _call_model_with_tools.
    """
    start = time.time()
    logger.info(f"Claude+Tool STREAM START | model={model}")
    tool = travel_tool()

    try:
        with _get_client().messages.stream(
            model=model,
            **_family_call_kwargs(model, temperature, max_tokens, effort),
            system=_build_system(system_prompt),
            messages=_build_messages(user_message),
            tools=[tool],
            timeout=settings.claude_timeout,
        ) as stream:
            full_text = ""
            for text_chunk in stream.text_stream:
                full_text += text_chunk
                if on_chunk and text_chunk:
                    on_chunk(text_chunk)

            final = stream.get_final_message()

        # Log prompt cache stats
        try:
            _usage = getattr(final, 'usage', None)
            if _usage:
                _cc = getattr(_usage, 'cache_creation_input_tokens', 0) or 0
                _cr = getattr(_usage, 'cache_read_input_tokens', 0) or 0
                if _cc or _cr:
                    logger.info(
                        f"[CACHE] create={_cc} read={_cr} "
                        f"input={getattr(_usage, 'input_tokens', 0)}"
                    )
        except Exception:
            pass  # Non-critical logging

        elapsed = round(time.time() - start, 3)
        cost = cost_from_usage(model, final.usage)
        record_ai_call(task="sales_reply", model=model, usage=final.usage,
                       latency_ms=int(elapsed * 1000), status="ok",
                       request_id=getattr(final, "id", None))

        raw_entities = _tool_input(final)

        # Typed boundary. No re-prompt on the streamed path — the reply text
        # already reached the client chunk by chunk; invalid fields are
        # salvaged/dropped instead.
        tool_entities: dict = {}
        if raw_entities:
            validated, verr = validate_tool_entities(raw_entities)
            if verr is None:
                tool_entities = validated
            else:
                logger.warning(
                    f"STREAM tool args failed validation — dropping invalid fields: {verr}"
                )
                tool_entities = salvage_tool_entities(raw_entities)

        if not full_text.strip():
            for block in final.content:
                if getattr(block, "type", None) == "text":
                    full_text = (getattr(block, "text", None) or "").strip()

        rest, rest_cost = _stream_finish_after_tool(
            model, system_prompt, user_message, final, tool,
            max_tokens, temperature, effort,
            on_chunk=on_chunk, after_words=bool(full_text.strip()),
            answer=_tool_answer(raw_entities, tool_entities),
        )
        if rest:
            full_text = _join_reply(full_text, rest)
        cost += rest_cost

        logger.info(
            f"Claude+Tool STREAM SUCCESS | text={len(full_text)}ch entities={list(tool_entities.keys())} "
            f"cost=${cost:.6f} time={elapsed}s"
            + (f" after_tool={len(rest)}ch total={round(time.time() - start, 3)}s" if rest else "")
        )
        return full_text, cost, tool_entities

    except anthropic.APITimeoutError:
        logger.warning(f"Claude+Tool STREAM timeout after {time.time() - start:.1f}s")
        return None, 0.0, {}
    except anthropic.APIError as e:
        logger.error(f"Claude+Tool STREAM API error: {e}")
        if _is_payload_error(e):
            _record_payload_error(model, e)
            return None, 0.0, {}
        if model != settings.fallback_model:
            # Provider fallback degrades to a non-streamed reply — the text
            # arrives as one chunk instead of a stream, but the chat survives.
            _record_fallback(model, e)
            text, cost, entities = _call_model_with_tools(
                settings.fallback_model, system_prompt, user_message,
                max_tokens, temperature, _is_fallback=True,
            )
            if text and on_chunk:
                on_chunk(text)
            return text, cost, entities
        return None, 0.0, {}
    except Exception as e:
        logger.error(f"Claude+Tool STREAM unexpected error: {e}")
        return None, 0.0, {}


def stream_sonnet(
    system_prompt,
    user_message: str,
    on_chunk=None,
) -> tuple[Optional[str], float]:
    """Stream Sonnet response. Returns (text, cost)."""
    return _stream_model(
        settings.claude_sonnet_model, system_prompt, user_message,
        max_tokens=SONNET_MAX_TOKENS, temperature=0.6, on_chunk=on_chunk,
    )


def stream_opus(
    system_prompt,
    user_message: str,
    on_chunk=None,
) -> tuple[Optional[str], float]:
    """Stream Opus response. Returns (text, cost)."""
    return _stream_model(
        settings.claude_opus_model, system_prompt, user_message,
        max_tokens=OPUS_MAX_TOKENS, temperature=0.6, on_chunk=on_chunk,
    )


def stream_reply(
    model: str,
    system_prompt,
    user_message: str,
    on_chunk=None,
    effort: str = "low",
    max_tokens: Optional[int] = None,
) -> tuple[Optional[str], float]:
    """Stream a customer-facing text on an explicit model (the REPLY_MODEL switch,
    router.owner_reply_route): the closing. `max_tokens` is the route's, so a
    higher effort keeps its room for thinking. Returns (text, cost)."""
    return _stream_model(
        model, system_prompt, user_message,
        max_tokens=max_tokens or OPUS_MAX_TOKENS, temperature=0.6, on_chunk=on_chunk, effort=effort,
    )


def call_reply_plain(
    model: str,
    system_prompt,
    user_message: str,
    effort: str = "low",
    max_tokens: Optional[int] = None,
) -> tuple[Optional[str], float]:
    """A customer reply without tools on an explicit model (REPLY_MODEL): the
    re-call when the tool call brought entities but no text, with the route's
    effort and max_tokens. Returns (text, cost)."""
    return _call_model(
        model=model,
        system_prompt=system_prompt,
        user_message=user_message,
        max_tokens=max_tokens or SONNET_MAX_TOKENS,
        temperature=0.6,
        task="sales_reply",
        effort=effort,
    )


def _stream_model(
    model: str,
    system_prompt,
    user_message: str,
    max_tokens: int,
    temperature: float,
    on_chunk=None,
    effort: str = "low",
) -> tuple[Optional[str], float]:
    """Internal: streamed generation without tools. Returns (text, cost).

    Mirrors _call_model: one retry on APITimeoutError, then the same
    APIError / unexpected-error logging and (None, 0.0) contract.
    """
    start = time.time()
    logger.info(f"Claude STREAM START | model={model}")

    for attempt in range(2):
        try:
            with _get_client().messages.stream(
                model=model,
                **_family_call_kwargs(model, temperature, max_tokens, effort),
                system=_build_system(system_prompt),
                messages=_build_messages(user_message),
                timeout=settings.claude_timeout,
            ) as stream:
                full_text = ""
                for text_chunk in stream.text_stream:
                    full_text += text_chunk
                    if on_chunk and text_chunk:
                        on_chunk(text_chunk)

                final = stream.get_final_message()

            # Log prompt cache stats
            try:
                _usage = getattr(final, 'usage', None)
                if _usage:
                    _cc = getattr(_usage, 'cache_creation_input_tokens', 0) or 0
                    _cr = getattr(_usage, 'cache_read_input_tokens', 0) or 0
                    if _cc or _cr:
                        logger.info(
                            f"[CACHE] create={_cc} read={_cr} "
                            f"input={getattr(_usage, 'input_tokens', 0)}"
                        )
            except Exception:
                pass  # Non-critical logging

            cost = cost_from_usage(model, final.usage)
            record_ai_call(task="closing", model=model, usage=final.usage,
                           latency_ms=int((time.time() - start) * 1000), status="ok",
                           request_id=getattr(final, "id", None))
            logger.info(
                f"Claude STREAM SUCCESS | model={model} text={len(full_text)}ch cost=${cost:.6f} "
                f"time={round(time.time() - start, 3)}s"
            )
            return full_text, cost

        except anthropic.APITimeoutError:
            logger.error(
                f"Claude STREAM timeout ({settings.claude_timeout}s) model={model} "
                f"attempt={attempt + 1}/2"
            )
            if attempt == 0:
                continue  # retry once
            return None, 0.0
        except anthropic.APIError as e:
            logger.error(
                f"Claude STREAM API error: {e} | model={model} "
                f"| status={getattr(e, 'status_code', 'N/A')}"
            )
            if _is_payload_error(e):
                _record_payload_error(model, e)
            return None, 0.0
        except Exception as e:
            logger.error(
                f"Claude STREAM unexpected error: {type(e).__name__}: {e} | model={model}"
            )
            return None, 0.0

    return None, 0.0
