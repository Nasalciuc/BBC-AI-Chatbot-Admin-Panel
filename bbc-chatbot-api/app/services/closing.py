"""Closing message utilities — single source of truth for brand text + atomic claim."""

import logging
from datetime import datetime, timezone

from app.ai.prompts import get_brand_vars
from app.db import supabase as db
from config.settings import settings

logger = logging.getLogger(__name__)


def compute_closing_text(site: str | None = None) -> str:
    """Resolve closing message for the correct brand (BBC vs BCT).
    Always use this — never reference settings.post_crm_closing_message directly.

    Since the warmth restoration this is the FALLBACK, not the default:
    a static brand line is what a client gets when generation fails or
    runs out of time, never what they get for saying YES."""
    brand = get_brand_vars(site)
    return brand.get("closing_message") or settings.post_crm_closing_message


# ── The last thing a paying client reads ──────────────────────
# #188 took confirmation away from the LLM (correctly — the state machine
# owns YES) and accidentally took the CLOSING with it: every confirmation
# since has ended on the same static brand line (the Donna transcript).
# The state stays deterministic; the WORDS come back to life.

TEAM_HOURS = (9, 18)  # 9 AM – 6 PM, US Eastern (matches the after_hours template)
CLOSING_FIRST_CHUNK_BUDGET = 6.0   # seconds — past this, the client waits too long
CLOSING_TOTAL_BUDGET = 15.0


def _team_clock(now: datetime | None = None) -> datetime:
    """The team's own time (US Eastern). python:3.11-slim ships without tzdata: a missing zoneinfo database degrades
    to a fixed EST offset instead of raising."""
    now = now or datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        return now.astimezone(ZoneInfo("America/New_York"))
    except Exception:  # noqa: silent — no tzdata on slim images: a fixed EST offset still reads the hours
        from datetime import timedelta

        return now.astimezone(timezone.utc) - timedelta(hours=5)


def is_within_team_hours(now: datetime | None = None) -> bool:
    """Are consultants at their desks right now? Drives the PROMISE, so it
    must never crash (_team_clock)."""
    local = _team_clock(now)
    if local.weekday() >= 5:  # Saturday/Sunday
        return False
    return TEAM_HOURS[0] <= local.hour < TEAM_HOURS[1]


def team_back(now: datetime | None = None) -> str | None:
    """When the team is next at its desks, as the words after the contact say it (30 Nov 2026, the owner: "if we only
    know when the team is back, we say the hours"): "today" before the first hour of a working day, "tomorrow" when
    the next working day is the next day, "monday" after a Friday evening and on a Saturday. None while the team is
    at its desks. The first hour is TEAM_HOURS[0], US Eastern, as is_within_team_hours reads it."""
    from datetime import timedelta

    local = _team_clock(now)
    if is_within_team_hours(now):
        return None
    if local.weekday() < 5 and local.hour < TEAM_HOURS[0]:
        return "today"
    day = local.date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return "tomorrow" if day == local.date() + timedelta(days=1) else "monday"


# ── A consultant online outside the team's hours ─────────────
# #3932 (Sunday 29 Nov 2026, 15:47 US Eastern): the schedule said the team was away, so the chat promised the
# fares "first thing when our team is back"; an agent took the chat five minutes after the first request. The time
# promises read the consultants online too: outside the hours, with one online now, they say "soon", never a
# number of minutes (those stay the hours' own) and never "first thing". Read at most once a minute and shared
# by every turn of this process; a reading older than two minutes counts as none, and a failed read leaves the
# schedule to decide, as before.
AGENTS_ONLINE_TTL_S = 60.0
_AGENTS_ONLINE: dict = {"checked": None, "online": False}
TEAM_PRESENCE_HEALTH: dict = {"reads": 0, "online": 0, "unknown": 0}


async def note_agents_online(tunnel: str = "sales") -> bool:
    """Whether a consultant of this tunnel is online now (db.get_available_agents), read at most once a minute.
    False when nobody is, and when the read fails (counted as unknown)."""
    import time

    now = time.monotonic()
    checked = _AGENTS_ONLINE["checked"]
    if checked is not None and now - checked < AGENTS_ONLINE_TTL_S:
        return bool(_AGENTS_ONLINE["online"])
    online = False
    try:
        online = bool(await db.get_available_agents(tunnel=tunnel, timeout_seconds=settings.agent_timeout_seconds))
    except Exception as e:
        TEAM_PRESENCE_HEALTH["unknown"] += 1
        logger.warning(f"team presence: consultants online unknown ({type(e).__name__}), the schedule decides")
    TEAM_PRESENCE_HEALTH["reads"] += 1
    if online:
        TEAM_PRESENCE_HEALTH["online"] += 1
    _AGENTS_ONLINE.update(checked=now, online=online)
    return online


def agents_online_now() -> bool:
    """The last reading of note_agents_online while it is fresh (two minutes); False when stale or never read."""
    import time

    checked = _AGENTS_ONLINE["checked"]
    return bool(_AGENTS_ONLINE["online"]) and checked is not None and time.monotonic() - checked < 2 * AGENTS_ONLINE_TTL_S


def _reset_presence_for_tests() -> None:
    _AGENTS_ONLINE.update(checked=None, online=False)


def when_we_reach_out(now: datetime | None = None) -> str:
    """When the short acknowledgements after the closing say the consultant writes: "soon" while the team
    is at its desks or a consultant is online (#3932), "first thing when the team is back" otherwise. "Our
    consultant will reach out shortly" was said at 01:54 US Eastern (#3361, 19 Nov), with nobody there until nine."""
    return "soon" if (is_within_team_hours(now) or agents_online_now()) else "first thing when the team is back"


def closing_promise(crm_ok: bool, now: datetime | None = None) -> str:
    """What we are allowed to promise — nothing more.

    A lead that did NOT reach the CRM must never carry a 30-minute
    promise: it is sitting in the work-list waiting for a human to notice
    it, and a broken promise costs more than a vaguer one."""
    if not crm_ok:
        return "your consultant will pick this up personally"
    if is_within_team_hours(now):
        # SKYE_TONE_V2: a time the team cannot keep for certain is not promised as a number.
        from app.ai.prompts import tone_v2

        if tone_v2():
            return "your consultant will reach out soon"
        return "your consultant typically reaches out within ~30 minutes"
    return "your consultant will reach out first thing when the team comes online"


def _trip_context(lead: dict, visitor) -> str:
    """Only what we actually know — a thin lead must not be dressed up."""
    bits = []
    name = (getattr(visitor, "name", "") or "").strip()
    if name:
        bits.append(f"Client name: {name}")
    route = " → ".join(
        p for p in (lead.get("origin_code"), lead.get("destination_code")) if p
    )
    if route:
        bits.append(f"Route: {route}")
    if lead.get("departure_date"):
        bits.append(f"Departure: {lead['departure_date']}")
    if lead.get("return_date"):
        bits.append(f"Return: {lead['return_date']}")
    if lead.get("passengers"):
        bits.append(f"Travelers: {lead['passengers']}")
    if lead.get("cabin_class"):
        bits.append(f"Cabin: {lead['cabin_class']}")
    signals = lead.get("intent_signals")
    if isinstance(signals, dict):
        if signals.get("occasion"):
            bits.append(f"Occasion: {signals['occasion']}")
        if signals.get("must_haves"):
            bits.append(f"They asked for: {signals['must_haves']}")
    return "\n".join(bits) or "No trip details captured."


def is_thin_lead(lead: dict) -> bool:
    """A lead with no real route or date — the AAA class. Nothing specific
    to reference, so the closing must NOT pretend there is."""
    origin = (lead.get("origin_code") or "").upper()
    dest = (lead.get("destination_code") or "").upper()
    has_route = bool(origin and dest and origin != "AAA" and dest != "AAA")
    return not (has_route and lead.get("departure_date"))


def build_closing_prompt(
    lead: dict, visitor, promise: str, phone: str
) -> tuple[str, str]:
    """(system, user) for the closing turn. Deliberately narrow: this model
    call has ONE job and a long list of things it may not do."""
    from app.ai.prompts import tone_v2

    thin = is_thin_lead(lead)
    detail_rule = (
        "Do NOT invent or imply any trip detail — you have none. Acknowledge "
        "warmly and say their consultant will confirm the details directly."
        if thin else
        # SKYE_TONE_V2 (the reviewer's plan, point 5): the closing no longer repeats the client's ideal back.
        "You may name ONE detail of their trip (their route or their dates) in a few words. Never repeat "
        "their wishes, their occasion or their ideal back to them: they just said it."
        if tone_v2() else
        "MANDATORY: reference one CONCRETE detail of THEIR trip (their route, "
        "their dates, their occasion) in your own words. A closing that would "
        "fit any other client is a failure."
    )
    system = (
        "You are Mason, a senior private-travel consultant's voice at the very "
        "end of a chat. The client just confirmed their trip summary. Write "
        "their closing message.\n\n"
        f"{detail_rule}\n\n"
        "RULES — all of them are hard:\n"
        f"- The promise is EXACTLY this and nothing stronger: {promise}.\n"
        "- Ask NO questions. The conversation is finished.\n"
        "- Never mention connections, hubs, airlines, aircraft, flight "
        "durations, seat maps or prices — you do not have live inventory and "
        "inventing it is a lie the consultant has to walk back.\n"
        f"- The phone number ({phone}) is a SAFETY NET only: at most a short "
        "closing offer, never the main path.\n"
        "- 2-3 sentences. Warm, calm, human. No emoji, no exclamation storm, "
        "no 'Great choice!' filler, no restating the whole summary back.\n"
        "- Plain text only."
    )
    user = (
        "Their confirmed trip:\n"
        f"{_trip_context(lead, visitor)}\n\n"
        "Write the closing message now."
    )
    return system, user


async def generate_closing(
    lead: dict,
    visitor,
    *,
    crm_ok: bool,
    site: str | None = None,
    on_chunk=None,
) -> tuple[str | None, str, float]:
    """Stream the closing on the premium tier. Returns (text|None, model, cost).

    None means "use compute_closing_text" — the client waited long enough.
    A first chunk that has not arrived within CLOSING_FIRST_CHUNK_BUDGET is
    abandoned: warmth is worth six seconds, not sixteen."""
    import asyncio

    from app.ai.claude import stream_opus, stream_reply
    from app.ai.router import owner_reply_route

    # The owner's cost switch (REPLY_MODEL) covers the closing too; it counts
    # as a decisive turn, so DECISIVE_MODEL=sonnet55 lifts it to Sonnet 5.5.
    # The whole route goes through — effort AND max_tokens — so a higher
    # REPLY_EFFORT keeps its room for thinking (CodeRabbit #255).
    owner = owner_reply_route(decisive=True)
    owner_model = owner.get("model")

    brand = get_brand_vars(site)
    phone = brand.get("contact_phone") or ""
    promise = closing_promise(crm_ok)
    system, user = build_closing_prompt(lead, visitor, promise, phone)

    loop = asyncio.get_running_loop()
    first_chunk = asyncio.Event()

    def _chunk(text: str):
        if not first_chunk.is_set():
            loop.call_soon_threadsafe(first_chunk.set)
        if on_chunk:
            on_chunk(text)

    task = asyncio.create_task(
        asyncio.to_thread(
            stream_reply, owner_model, system, user, _chunk,
            effort=owner["effort"], max_tokens=owner["max_tokens"],
        )
        if owner_model
        else asyncio.to_thread(stream_opus, system, user, _chunk)
    )
    try:
        await asyncio.wait_for(first_chunk.wait(), timeout=CLOSING_FIRST_CHUNK_BUDGET)
        text, cost = await asyncio.wait_for(task, timeout=CLOSING_TOTAL_BUDGET)
    except asyncio.TimeoutError:
        task.cancel()
        logger.warning("Closing generation too slow — brand template served")
        return None, "template", 0.0
    except Exception as e:  # noqa: BLE001 — the client must still be closed
        logger.error(f"Closing generation failed: {e}")
        return None, "template", 0.0

    if not text or not text.strip():
        logger.warning("Closing generation returned empty — brand template served")
        return None, "template", 0.0
    return text.strip(), (owner_model or settings.claude_opus_model), cost


async def claim_closing_sent(conversation_id: str) -> bool:
    """Claim the right to send closing message. Returns True ONLY for the
    first caller. Second+ callers get False (closing already sent).

    Not fully atomic (read-then-write via Supabase client), but at ~2 conv/hour
    the race window is <50ms. Logs ERROR on failure per learning:
    'silent swallow on critical paths converts bugs into multi-day mysteries.'
    """
    try:
        conv = await db.get_conversation_simple(conversation_id)
        meta = dict((conv or {}).get("metadata") or {})
        if meta.get("closing_sent_at"):
            logger.info(f"[{conversation_id}] closing_sent_at already set — skip duplicate")
            return False
        meta["closing_sent_at"] = datetime.now(timezone.utc).isoformat()
        await db.update_conversation(conversation_id, {"metadata": meta})
        logger.info(f"[{conversation_id}] closing_sent_at claimed — sending closing")
        return True
    except Exception as e:
        logger.error(f"[{conversation_id}] claim_closing_sent FAILED: {e}")
        return False


async def claim_super_alert(conversation_id: str, cooldown_minutes: int) -> bool:
    """Returns True if this caller should send the super alert (claims it).
    Read-then-write like claim_closing_sent — accepts ~50ms race window.
    Prevents repeated alerts within cooldown for the same conversation."""
    try:
        conv = await db.get_conversation_simple(conversation_id)
        if not conv:
            return False
        meta = dict((conv or {}).get("metadata") or {})
        last = meta.get("super_notified_at")
        if last:
            try:
                last_dt = datetime.fromisoformat(
                    last.replace("Z", "+00:00") if isinstance(last, str) else last
                )
                if (datetime.now(timezone.utc) - last_dt).total_seconds() < cooldown_minutes * 60:
                    logger.info(f"[{conversation_id}] super_notified_at within cooldown — skip")
                    return False
            except (ValueError, TypeError):
                pass
        meta["super_notified_at"] = datetime.now(timezone.utc).isoformat()
        await db.update_conversation(conversation_id, {"metadata": meta})
        logger.info(f"[{conversation_id}] super_notified_at claimed — sending alert")
        return True
    except Exception as e:
        logger.error(f"[{conversation_id}] claim_super_alert FAILED: {e}")
        return False


def has_closing_been_sent(metadata: dict | None) -> bool:
    """Check if closing was already sent (for guards without DB call)."""
    return bool((metadata or {}).get("closing_sent_at"))
