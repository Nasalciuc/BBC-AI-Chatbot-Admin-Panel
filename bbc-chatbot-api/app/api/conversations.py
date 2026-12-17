"""Admin API — conversations CRUD."""
import logging
import re as _re
from typing import Annotated, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from app.db import supabase as db
from app.models.admin import ConversationUpdate
from app.security.auth import get_current_user
from app.security.input_sanitizer import sanitize_message
from app.services.conversation_service import add_message
from app.realtime.manager import manager

from config.settings import settings

logger = logging.getLogger(__name__)

# Per-instance claim counters, same shape as HANDOFF_HEALTH (handoff.py) and
# GENERATION_HEALTH (generator.py). Single-instance deploy today (ADR-5); a
# scale-out would shard these, which is why /health labels them per-instance.
CLAIM_HEALTH: dict = {"won": 0, "lost": 0, "races_detected": 0, "already_mine": 0, "last_at": None}

router = APIRouter()


def _enforce_tunnel(user: dict, tunnel: Optional[str]) -> Optional[str]:
    """Force tunnel filter for sales/support roles."""
    role = user.get("role", "sales")
    if role in ("owner", "admin", "dev", "supervisor", "qa", "project_manager"):
        return tunnel  # privileged/oversight roles filter tunnel freely (team scoping applied separately — Phase 2)
    scope = user.get("tunnel_scope", role)
    if scope == "all":
        return tunnel  # an explicit all-scope sees every tunnel (was 403 before)
    if tunnel and tunnel != scope:
        raise HTTPException(status_code=403, detail="Access denied to this tunnel")
    return scope


async def _resolve_team_scope(user: dict) -> Optional[list[str]]:
    """Phase 2 team scoping. Returns:
      - None  → caller is NOT team-scoped (owner/admin/dev/qa/sales/support) — unchanged behavior.
      - []    → caller IS team-scoped (supervisor/PM) but owns no active team — FAIL CLOSED (see nothing).
      - [ids] → caller is team-scoped to these active team ids.
    """
    role = user.get("role", "")
    uid = user.get("id", "")
    if role == "supervisor":
        return await db.get_team_ids_for_supervisor(uid)
    if role == "project_manager":
        return await db.get_team_ids_for_pm(uid)
    return None


def _known_to(row: dict, user_id: Optional[str]) -> bool:
    """The chat is this agent's: assigned to them, or engaged by them and
    back with the assistant (sticky ownership, they were already talking)."""
    if not user_id:
        return False
    engaged = row.get("engaged_agent_id") or (row.get("metadata") or {}).get("engaged_agent_id")
    return row.get("assigned_agent_id") == user_id or engaged == user_id


def _taken_blind(user: dict, row: dict) -> bool:
    """An agent takes a waiting chat blind (owner's rule, Nov 2026): until
    it is theirs they get who and how long — never the words, the trip, the
    contact or where the client came from. Same rule as the panel's gate:
    unassigned, open, waiting for a person or in the shared line, and not a
    chat this agent was already talking in. Managers are never blind."""
    if user.get("role") not in db._OPERATOR_ROLES or not row:
        return False
    if row.get("status") in db.CLOSED_STATUSES or row.get("assigned_agent_id"):
        return False
    if _known_to(row, user.get("id")):
        return False
    return (
        row.get("status") == "needs_agent"
        or row.get("mode") in ("waiting_for_agent", "human")
        or bool(row.get("queued_at"))
    )


def _has_contact(conv: dict) -> bool:
    """An e-mail, a phone, or a local number kept for the agent to check (ADR-6f)."""
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    return any(
        isinstance(v, str) and v.strip()
        for v in (conv.get("visitor_email"), conv.get("visitor_phone"), meta.get("phone_to_check"))
    )


_BLIND_DETAIL = "Take the chat to read it."
_BLIND_UNAVAILABLE = "Couldn't check this chat. Try again in a moment."

# Per-instance, like CLAIM_HEALTH. check_failed: an agent got a 503 instead of
# their chat because the check couldn't be made (it fails closed).
# streams_closed: an open stream stopped because its chat started waiting
# for a person and isn't the viewer's — not a failure, the rule working.
BLIND_HEALTH: dict = {"check_failed": 0, "last_failed_at": None, "streams_closed": 0}


async def _blind_guard(user: dict, conversation_id: str) -> bool:
    """True when this agent must not read this chat yet. One tiny read
    (five fields, by id) every time an agent asks — nothing is remembered,
    because whose chat it is can change between two polls (taken, given to
    someone else, back in the line) and a memory would answer for the old
    owner. Managers never ask. Fails CLOSED: when the check can't be made the
    agent gets a 503 (counted), never the chat. A chat that doesn't exist
    isn't blind: there is nothing in it to hide."""
    if user.get("role") not in db._OPERATOR_ROLES:
        return False
    try:
        row = await db.get_blind_inputs(conversation_id)
    except Exception as e:
        from datetime import datetime, timezone
        BLIND_HEALTH["check_failed"] += 1
        BLIND_HEALTH["last_failed_at"] = datetime.now(timezone.utc).isoformat()
        raise HTTPException(status_code=503, detail=_BLIND_UNAVAILABLE) from e
    if not row:
        return False
    return _taken_blind(user, row)


async def stream_sight(user: dict, conversation_id: str) -> str:
    """The same question for a stream that is already open, asked again
    before it sends anything: "ok" keeps it going; "blind" means the chat
    started waiting for a person and isn't this agent's (the stream tells
    the panel, then closes); "unknown" means the check couldn't be made —
    the stream closes without a word (fail closed) and the panel's
    reconnect is asked again at the door."""
    try:
        blind = await _blind_guard(user, conversation_id)
    except HTTPException as e:
        logger.warning(f"[stream] blind re-check failed for {conversation_id}: {e}")
        return "unknown"
    if blind:
        BLIND_HEALTH["streams_closed"] += 1
        return "blind"
    return "ok"


_PRESENCE_KEYS = (
    "widget_presence", "widget_presence_effective", "widget_presence_age_seconds",
    "widget_last_event_at", "widget_last_event", "widget_open", "widget_pings",
    *db.PRESENCE_V2_KEYS,
)


# Row fields a waiting chat keeps from an agent, wherever the row goes out
# (detail, list): the summary names the cities, and an e-mail or a phone
# finds the lead, which names them too.
_BLIND_FIELDS = ("summary", "visitor_email", "visitor_phone", "visitor_phone_country", "flagged_reason")


def _blind_view(conv: dict) -> dict:
    """The chat as an agent sees it before Take: the row's shape, with the
    words, the lead, the summary, the contact and the visit's metadata
    (search terms, pages, IP) taken out. Presence stays: the gate shows it."""
    out = dict(conv)
    meta = conv.get("metadata") or {}
    out["metadata"] = {k: meta[k] for k in _PRESENCE_KEYS if k in meta}
    out["messages"] = []
    out["lead"] = None
    for k in _BLIND_FIELDS:
        if k in out:
            out[k] = None
    return out


# The replay of the visit sits with where the client came from in the panel's "Where they came from" fold. The site's
# id and reference for the visit lead to the same place, and are for the CRM.
_SOURCE_ONLY_KEYS = ("posthog_session_id", "site_suid", "site_ref")


def _without_sources(row: dict) -> dict:
    """The row as an agent gets it, after Take as well: without where the client came from (the ad, the
    campaign, the Google search, the pages, the replay of the visit). The owner, 25 Nov 2026: an agent can't
    open "Where they came from"; the panel shows it locked, and the data doesn't come either. A supervisor's
    rows come without it already (mask_visitor_row). `site` stays: it is the brand the agent answers for."""
    meta = row.get("metadata")
    if not isinstance(meta, dict):
        return row
    from app.security.pii import strip_marketing_metadata

    clean = strip_marketing_metadata(meta)
    for k in _SOURCE_ONLY_KEYS:
        clean.pop(k, None)
    return {**row, "metadata": clean}


@router.get("/conversations")
async def list_conversations(
    tunnel: Optional[str] = Query(None, pattern="^(sales|support)$"),
    status: Optional[str] = Query(None, pattern="^(active|pending|closed)$"),
    assigned_to: Optional[str] = Query(None, pattern="^(me|none|all)$"),
    search: Optional[str] = Query(None, max_length=100),
    handled_by: Optional[str] = Query(None, pattern="^(human|ai|fallback)$"),
    tag: Optional[str] = Query(
        None,
        pattern="^(fresh|active|main_queue|completed|abandoned|no_engagement)$",
    ),
    limit:  int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    with_counts: bool = Query(False),
    user: dict = Depends(get_current_user),
    # The filter row (part 4, 21 Nov): days in New York, inclusive; an agent id (managers only);
    # where the client came from; the lead's airports; the lead in the CRM or not. Annotated, so a
    # direct call (the tests) gets a real None, not the Query marker.
    date_from: Annotated[Optional[str], Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    date_to: Annotated[Optional[str], Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    has_contact: Annotated[Optional[bool], Query()] = None,
    agent: Annotated[Optional[str], Query(max_length=36)] = None,
    source: Annotated[Optional[str], Query(pattern="^(kayak|ads|site)$")] = None,
    route_from: Annotated[Optional[str], Query(pattern="^[A-Z]{3}$")] = None,
    route_to: Annotated[Optional[str], Query(pattern="^[A-Z]{3}$")] = None,
    crm: Annotated[Optional[str], Query(pattern="^(in|out)$")] = None,
):
    counts_task = None
    try:
        tunnel = _enforce_tunnel(user, tunnel)
        filters = _list_filters(
            user, date_from=date_from, date_to=date_to, has_contact=has_contact, agent=agent,
            source=source, route_from=route_from, route_to=route_to, crm=crm,
        )

        # Phase 2 team scoping (supervisor/PM): restrict to their team(s).
        # Fail closed — a scoped caller with no team sees an empty list, and
        # empty badges: the unfiltered count must not even run for them.
        team_ids = await _resolve_team_scope(user)
        if team_ids is not None and len(team_ids) == 0:
            out = {"success": True, "data": [], "count": 0}
            if with_counts:
                out["counts"] = dict(_ZERO_COUNTS)
            return out

        # PR-10: the tab badges ride the list the panel already polls every
        # 5 s, instead of a second /conversations/counts poll every 10 s.
        if with_counts:
            import asyncio as _asyncio
            counts_task = _asyncio.ensure_future(
                db.get_conversation_counts(agent_id=user.get("id", ""), tunnel=tunnel)
            )

        # AI-outcome tags are supervisor/oversight only — a queue-health
        # signal, not something an agent needs filtering their own queue.
        if tag in ("completed", "abandoned", "no_engagement"):
            role = user.get("role", "")
            if role not in ("owner", "admin", "dev", "supervisor", "qa", "project_manager"):
                raise HTTPException(
                    status_code=403,
                    detail="This tag filter is restricted to supervisors and admins.",
                )

        # Resolve assigned_to into an agent_id filter
        agent_id_filter: Optional[str] = None
        agent_id_is_null: bool = False
        if assigned_to == "me":
            agent_id_filter = user.get("id")
        elif assigned_to == "none":
            agent_id_is_null = True
        # "all" or None → no agent filter (owner/admin sees everything)

        # "active" in a list means OPEN: active or needs_agent, in every list.
        #   - Mine: reserved conversations (status=needs_agent, assigned to
        #     me) — the silent reservation is silent for the CLIENT, not the
        #     operator; the agent must SEE it to answer within the deadline.
        #     Status flips to active at their first message (engagement).
        #   - The queue (assigned_to=none): the heartbeat counts needs_agent
        #     rows in the line, so the list must return them, or the panel
        #     counts a client it cannot show — the one who asked for a person.
        #   - All active: a client waiting for a person is an open chat.
        #   - "closed" in a list means FINISHED: closed, or completed (the client confirmed and the lead went to the
        #     CRM). The Closed tabs asked for 'closed' alone and no list showed a completed chat (#4176, 3 Dec).
        status_in = None
        list_status = status
        if status == "active":
            status_in = list(db.OPEN_STATUSES)
            list_status = None
        elif status == "closed":
            status_in = list(db.CLOSED_STATUSES)
            list_status = None

        quiet_before = None
        no_engagement_only = False
        if tag == "abandoned":
            from datetime import datetime, timedelta, timezone
            from config.settings import settings
            # Abandoned chip: DB pre-filter narrows to "customer went quiet a
            # while ago". Deliberately does NOT touch status/status_in — the
            # chip layers over whatever state tab the caller picked (state
            # and outcome are orthogonal). derive_conversation_tag itself
            # never returns "abandoned" for a closed conversation, so
            # "Abandoned" + "All Closed" is a valid combination that (by
            # design) comes back empty rather than silently switching tabs.
            quiet_before = (
                datetime.now(timezone.utc)
                - timedelta(minutes=settings.inactive_quiet_minutes)
            ).isoformat()
        elif tag == "no_engagement":
            # GLOBAL: no operator was ever involved, so this has no team to
            # scope by. Override even a team-scoped supervisor's team_ids —
            # otherwise they'd silently see zero results (their team_id
            # filter can never match a NULL-team row). Status is left as
            # whatever tab the caller already selected (orthogonal to tag).
            no_engagement_only = True
            team_ids = None

        rows, total = await db.get_conversations(
            tunnel=tunnel, status=list_status, status_in=status_in, search=search,
            agent_id=agent_id_filter, agent_id_is_null=agent_id_is_null,
            team_ids=team_ids,
            tag=tag, quiet_before=quiet_before, no_engagement_only=no_engagement_only,
            limit=limit, offset=offset,
            # Blind take: an agent's search can't find a waiting chat by the
            # e-mail or phone it hides from them — the match would tell.
            blind_viewer=(user.get("id") or "") if user.get("role") in db._OPERATOR_ROLES else None,
            filters=filters,
            search_route_ids=await _route_ids_for(search),
            # The rows below are masked for a supervisor: what they hide is then found only whole.
            masked_search=user.get("role") == "supervisor",
        )
        # Until when Take waits for Alex to get the contact (contact_hold), read before any field is masked below.
        from app.services import contact_hold
        for c in rows:
            c["contact_hold_until"] = contact_hold.until_iso(c, has_contact=bool(c.get("has_contact")))
        if handled_by == "human":
            rows = [c for c in rows if c.get("agent_state") == "active"]
        elif handled_by == "fallback":
            rows = [c for c in rows if c.get("agent_state") == "fallback"]
        elif handled_by == "ai":
            rows = [c for c in rows if c.get("agent_state") == "ai_only"]
        if handled_by:
            total = len(rows)
        # Supervisors (QA) never receive raw customer PII or marketing metadata.
        if user.get("role") == "supervisor":
            from app.security.pii import mask_visitor_row
            rows = [mask_visitor_row(dict(c)) for c in rows]
        elif user.get("role") != "project_manager":
            # The last thing said in each chat, for the list row. Best-effort:
            # a failed read serves the page without previews, never no page.
            # Supervisors and PMs get none: message text carries the client's
            # own phone and e-mail (their rows mask it), and their message
            # access is team-scoped while a global chip can list other teams.
            # An agent takes a waiting chat blind (owner's rule): no cities,
            # none of the client's words, until the chat is theirs.
            blind = user.get("role") in db._OPERATOR_ROLES
            if blind:
                rows = [_without_sources(c) for c in rows]
                for c in rows:
                    if not _known_to(c, user.get("id")):
                        c.pop("route", None)
                    # A waiting chat's row keeps its contact out too, as its
                    # detail does: who, never how to reach them.
                    if _taken_blind(user, c):
                        for k in _BLIND_FIELDS:
                            if k in c:
                                c[k] = None
                        # Nor where the client came from (the card's moment) until Take, as its detail
                        # (_blind_view) keeps only presence (CodeRabbit #273). Nor what Ticketing / CS took
                        # down (support_desk): the client's words, names and booking reference.
                        if isinstance(c.get("metadata"), dict):
                            c["metadata"].pop("proactive_trigger", None)
                            c["metadata"].pop("support", None)
            wanted = [c["id"] for c in rows if not blind or _known_to(c, user.get("id"))]
            try:
                previews = await db.get_last_message_previews(wanted) if wanted else {}
                for c in rows:
                    c["last_message"] = previews.get(c["id"])
            except Exception as e:
                logger.warning(f"list_conversations: previews unavailable ({e}) — serving the list without them")
        out = {"success": True, "data": rows, "count": total}
        if counts_task is not None:
            out["counts"] = await _counts_or_none(counts_task)
        return out
    except HTTPException:
        # DO NOT swallow HTTPException — _enforce_tunnel uses it to signal 403.
        if counts_task is not None:
            counts_task.cancel()
        raise
    except Exception as e:
        if counts_task is not None:
            counts_task.cancel()
        logger.error(f"list_conversations unexpected error: {e}", exc_info=True)
        return {"success": False, "data": [], "count": 0, "error": str(e)}


_ZERO_COUNTS = {"my_active": 0, "queue": 0, "my_closed": 0, "all_active": 0, "all_closed": 0}


_NEW_YORK = "America/New_York"


def _ny_midnight(day: str, *, plus_days: int = 0) -> str:
    """The start of a New York day (the business's), as a UTC instant."""
    from datetime import date as _date, datetime as _dt, time as _time, timedelta as _td, timezone as _tz
    from zoneinfo import ZoneInfo

    try:
        d = _date.fromisoformat(day) + _td(days=plus_days)
        # The instant itself can overflow too (9999-12-31 has no next day, and its New York midnight no UTC one).
        return _dt.combine(d, _time(0), tzinfo=ZoneInfo(_NEW_YORK)).astimezone(_tz.utc).isoformat()
    except (ValueError, OverflowError) as e:
        raise HTTPException(status_code=400, detail="Dates are YYYY-MM-DD, in a year the calendar has") from e


def _list_filters(user: dict, *, date_from: Optional[str], date_to: Optional[str], has_contact: Optional[bool],
                  agent: Optional[str], source: Optional[str], route_from: Optional[str],
                  route_to: Optional[str], crm: Optional[str]) -> dict:
    """The filter row as db.get_conversations reads it. Filtering by agent is for managers: an agent's
    own chats are the Mine tab, and a colleague's are not theirs to sort."""
    f: dict = {}
    if date_from:
        f["created_from"] = _ny_midnight(date_from)
    if date_to:
        f["created_to"] = _ny_midnight(date_to, plus_days=1)
    if date_from and date_to and f["created_from"] >= f["created_to"]:
        raise HTTPException(status_code=400, detail="date_from is after date_to")
    if has_contact is not None:
        f["has_contact"] = has_contact
    if agent:
        if user.get("role") in db._OPERATOR_ROLES:
            raise HTTPException(status_code=403, detail="Filtering by agent is for managers.")
        try:
            import uuid as _uuid
            _uuid.UUID(agent)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="Unknown agent") from e
        f["agent"] = agent
    # Where the chats came from is not an agent's (the owner, 25 Nov 2026): a list narrowed to Kayak would name the
    # source of every chat in it (CodeRabbit #282, round 3). Their panel never sends it; an old link is ignored.
    if user.get("role") in db._OPERATOR_ROLES:
        source = None
    for key, value in (("source", source), ("route_from", route_from), ("route_to", route_to), ("crm", crm)):
        if value:
            f[key] = value
    return f


# The panel polls the list every 5 s with the box's text: the route ids of a text are kept 30 s.
_ROUTE_IDS_TTL_S = 30.0
_ROUTE_IDS_MAX = 200
_route_ids_cache: dict[str, tuple[float, list[str]]] = {}


async def _route_ids_for(search: Optional[str]) -> Optional[list[str]]:
    """The chats whose route names what was typed, when it reads as a name or a city (chat_search).
    A failed read leaves the city out of this search, counted, rather than failing the list."""
    import time as _time
    from app.services import chat_search

    parsed = chat_search.parse(search)
    if parsed is None or parsed.kind != "text" or len(parsed.value) < chat_search.MIN_ROUTE_TEXT:
        return None
    key = parsed.value.casefold()
    now = _time.monotonic()
    kept = _route_ids_cache.get(key)
    if kept and kept[0] > now:
        return kept[1]
    try:
        ids = await db.get_route_conversation_ids(parsed.value)
        if len(_route_ids_cache) >= _ROUTE_IDS_MAX:
            _route_ids_cache.clear()
        _route_ids_cache[key] = (now + _ROUTE_IDS_TTL_S, ids)
        return ids
    except Exception as e:
        chat_search.SEARCH_HEALTH["route_read_failed"] += 1
        # The type only: the error can quote the filter, and the filter holds what was typed (a name).
        logger.warning(f"list_conversations: the route part of the search was not read ({type(e).__name__})")
        return None


async def _counts_or_none(task) -> Optional[dict]:
    """The badges are a garnish on the list: a failed count never fails it."""
    try:
        return await task
    except Exception as e:
        logger.warning(f"[conversations] counts alongside list failed: {type(e).__name__}: {e}")
        return None


# ── To read (supervisor, owner, admin, dev) ──
# The lost chats of this week by fixed rules, and last week's sample of each
# person's chats. A supervisor sees only chats of their own team(s), masked,
# as everywhere else; no team means an empty list (fail closed). The read is
# the same for everyone in a time zone, so it's shared for a minute.
TO_READ_ROLES = ("owner", "admin", "dev", "supervisor")
TO_READ_TTL_SECONDS = 60
_TO_READ_CACHE: dict[str, tuple[float, dict]] = {}
_TO_READ_LOCK = None
TO_READ_HEALTH: dict = {"reads": 0, "hits": 0, "read_failures": 0}


async def _to_read_inputs(since_iso: str) -> dict:
    import asyncio
    import time

    global _TO_READ_LOCK
    cached = _TO_READ_CACHE.get(since_iso)
    if cached and time.monotonic() - cached[0] < TO_READ_TTL_SECONDS:
        TO_READ_HEALTH["hits"] += 1
        return cached[1]
    if _TO_READ_LOCK is None:
        _TO_READ_LOCK = asyncio.Lock()
    async with _TO_READ_LOCK:
        cached = _TO_READ_CACHE.get(since_iso)
        if cached and time.monotonic() - cached[0] < TO_READ_TTL_SECONDS:
            TO_READ_HEALTH["hits"] += 1
            return cached[1]
        try:
            inputs = await db.get_to_read_inputs(since_iso)
        except Exception as e:
            TO_READ_HEALTH["read_failures"] += 1
            logger.error(f"[to_read] read failed: {e}", exc_info=True)
            raise HTTPException(status_code=502, detail="Couldn't load the chats to read") from e
        TO_READ_HEALTH["reads"] += 1
        for k in [k for k, v in _TO_READ_CACHE.items() if time.monotonic() - v[0] >= TO_READ_TTL_SECONDS]:
            _TO_READ_CACHE.pop(k, None)
        _TO_READ_CACHE[since_iso] = (time.monotonic(), inputs)
    return inputs


async def _reader_teams(user: dict) -> Optional[set[str]]:
    """None: sees every chat. A set (maybe empty): only these teams' chats."""
    if user.get("role") == "supervisor":
        return set(await db.get_team_ids_for_supervisor(user.get("id", "")))
    return None


@router.get("/conversations/to-read")
async def list_to_read(
    tz_offset_minutes: int = Query(0, ge=-840, le=840),
    user: dict = Depends(get_current_user),
):
    """The To read tab: this week's lost chats and last week's sample."""
    from datetime import datetime, timedelta, timezone
    from app.services.to_read import build_to_read, week_start

    role = user.get("role", "")
    if role not in TO_READ_ROLES:
        raise HTTPException(status_code=403, detail="To read is for supervisors and the owner")
    team_ids = await _reader_teams(user)
    now = datetime.now(timezone.utc)
    this_week = week_start(now, tz_offset_minutes)
    if team_ids is not None and not team_ids:
        empty = {
            "week_start": this_week.isoformat(),
            "sample_week": {"start": (this_week - timedelta(days=7)).isoformat(), "end": this_week.isoformat()},
            "lost": [], "sample": [], "people": [], "no_team": True,
        }
        return {"success": True, "data": empty, "count": 0}
    inputs = await _to_read_inputs((this_week - timedelta(days=7)).isoformat())
    data = build_to_read(
        now=now, offset_minutes=tz_offset_minutes, team_ids=team_ids, masked=role == "supervisor", **inputs
    )
    data["no_team"] = False
    return {"success": True, "data": data, "count": len(data["lost"]) + len(data["sample"])}


@router.get("/conversations/{conversation_id}/reading")
async def read_conversation(
    conversation_id: str,
    tz_offset_minutes: int = Query(0, ge=-840, le=840),
    user: dict = Depends(get_current_user),
):
    """One chat for the reader: messages with who sent them, what happened,
    the rules it broke, the trip and lead, the person's week. Read-only.
    Supervisors: only their team's chats; names, phones and e-mails masked,
    in the messages too."""
    from datetime import datetime, timezone
    from app.services.to_read import build_reading, week_start

    role = user.get("role", "")
    if role not in TO_READ_ROLES:
        raise HTTPException(status_code=403, detail="To read is for supervisors and the owner")
    now = datetime.now(timezone.utc)
    try:
        inputs = await db.get_reading_inputs(conversation_id, week_start(now, tz_offset_minutes).isoformat())
    except Exception as e:
        TO_READ_HEALTH["read_failures"] += 1
        logger.error(f"[to_read] reading {conversation_id} failed: {e}", exc_info=True)
        raise HTTPException(status_code=502, detail="Couldn't load the chat") from e
    if not inputs:
        raise HTTPException(status_code=404, detail="Conversation not found")
    team_ids = await _reader_teams(user)
    if team_ids is not None and inputs["conv"].get("team_id") not in team_ids:
        raise HTTPException(status_code=403, detail="You can only read chats handled by your team.")
    data = build_reading(now=now, offset_minutes=tz_offset_minutes, masked=role == "supervisor", **inputs)
    return {"success": True, "data": data, "count": 1}


@router.get("/conversations/counts")
async def get_conversation_counts(
    tunnel: Optional[str] = Query(None, pattern="^(sales|support)$"),
    user: dict = Depends(get_current_user),
):
    """Lightweight counts for queue tabs. Returns 3 numbers in 1 request."""
    tunnel = _enforce_tunnel(user, tunnel)
    agent_id = user.get("id", "")
    counts = await db.get_conversation_counts(
        agent_id=agent_id,
        tunnel=tunnel,
    )
    return {"success": True, "data": counts}


@router.get("/conversations/{conversation_id}/typing")
async def get_typing_status(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    """Agent polls every 1s to see client's live typing text.
    Returns empty state if client is not typing or Redis key expired."""
    if await _blind_guard(user, conversation_id):
        raise HTTPException(status_code=403, detail=_BLIND_DETAIL)
    from app.realtime.typing_indicator import typing_manager
    state = await typing_manager.get_typing(conversation_id)
    return {
        "success": True,
        "data": state or {"is_typing": False, "text": ""},
    }


@router.get("/conversations/{conversation_id}/presence")
async def get_conversation_presence(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    """Lightweight client presence metadata for real-time status in admin UI."""
    conv = await db.get_conversation_simple(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    _enforce_tunnel(user, conv.get("tunnel"))

    metadata = dict(conv.get("metadata") or {})
    # This endpoint drives the LIVE presence line in the open chat — the
    # one place an operator looks before typing. It must derive exactly
    # like the list and the detail, or the panel contradicts itself.
    effective, age = db.derive_effective_presence(
        metadata, last_user_message_at=conv.get("last_user_message_at")
    )
    return {
        "success": True,
        "data": {
            "widget_open": metadata.get("widget_open", False),
            "widget_presence": metadata.get("widget_presence", "minimized"),
            "widget_presence_effective": effective,
            "widget_presence_age_seconds": age,
            # When the answer changes by itself if nothing new comes: the
            # panel reads it again then (silence is never pushed).
            "widget_presence_changes_in": db.presence_changes_in(
                metadata, last_user_message_at=conv.get("last_user_message_at")
            ),
            "widget_last_close_reason": metadata.get("widget_last_close_reason"),
            "widget_last_event_at": metadata.get("widget_last_event_at"),
            "updated_at": conv.get("updated_at"),
        },
    }


@router.get("/conversations/{conversation_id}/messages")
async def get_conversation_messages(
    conversation_id: str,
    after: Optional[str] = Query(None),
    user: dict = Depends(get_current_user),
):
    """Get messages, optionally only those after a timestamp (incremental polling)."""
    # Phase 2: supervisor/PM may read message content ONLY for conversations
    # handled by their own team(s). This narrows the Phase-1 supervisor read
    # flip from "whole tunnel" down to "own team". Fail closed.
    role = user.get("role")
    if role in ("supervisor", "project_manager"):
        team_ids = await _resolve_team_scope(user)
        conv = await db.get_conversation_simple(conversation_id)
        conv_team = (conv or {}).get("team_id")
        if not team_ids or conv_team not in team_ids:
            raise HTTPException(
                status_code=403,
                detail="You can only read messages for conversations handled by your team.",
            )
    if await _blind_guard(user, conversation_id):
        raise HTTPException(status_code=403, detail=_BLIND_DETAIL)
    msgs = await db.get_messages_after(conversation_id, after)
    return {"success": True, "data": msgs}


@router.get("/conversations/{conversation_id}/details")
async def get_conversation_details(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    """Operator card first-load (PR-7): the lead's slots, what is missing and
    the suggested question. The live updates arrive on the op:{cid} SSE channel."""
    conv = await db.get_conversation_simple(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    _enforce_tunnel(user, conv.get("tunnel"))
    # Same team scope as the messages and the agent stream: the card carries
    # route, dates and trip_notes. Fail closed.
    if user.get("role") in ("supervisor", "project_manager"):
        team_ids = await _resolve_team_scope(user)
        if not team_ids or conv.get("team_id") not in team_ids:
            raise HTTPException(status_code=403, detail="Outside your team")
    # Blind take: the card is the trip (route, dates, travelers), which an
    # agent doesn't see on a waiting chat until they take it. Refused before
    # the lead is read or created; a check that can't be made is a 503.
    if await _blind_guard(user, conversation_id):
        raise HTTPException(status_code=403, detail=_BLIND_DETAIL)
    from app.services import lead_service
    from app.pipeline.operator_card import build_details_payload

    lead = await lead_service.get_or_create_lead(conversation_id)
    return {"success": True, "data": build_details_payload(lead or {}, conv), "count": 1}


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    # A failed fetch is NOT a missing conversation. This used to return HTTP 200
    # with {data: null} for both cases, and since the client only treats non-2xx
    # as an error, every transient Supabase blip told the operator the
    # conversation had been deleted. Now: absent row → 404, fetch failure → 502,
    # so the panel's retry path recovers instead of lying. See Bug 5 forensic
    # (17.04.2026) for the earlier half of this fix.
    # An id that is not a uuid comes back as no row (db.get_conversation), so 404: the queue e-mail's "-"
    # (20-21 Nov 2026) was a 502 and two ERROR lines on every click.
    try:
        conv = await db.get_conversation(conversation_id, raise_on_error=True)
    except Exception as e:
        logger.error(
            f"get_conversation({conversation_id}) fetch failed: {e}",
            exc_info=True,
        )
        raise HTTPException(status_code=502, detail="Failed to load conversation") from e

    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    # _enforce_tunnel signals 403 via HTTPException — it must propagate untouched.
    _enforce_tunnel(user, conv.get("tunnel"))

    # The search box's "opened lately" (app.services.recent_chats): best-effort, never in the way.
    from app.services import recent_chats
    await recent_chats.remember(user.get("id"), conversation_id)

    # Whether the client left any contact, said before the row is masked or blinded: "Left 3 min ago ·
    # no contact" (ADR-6c) is a fact about the chat, never the contact itself. Same rule as the list's.
    # And until when Take waits for Alex to get it (contact_hold): the panel's countdown, the claim's own rule.
    from app.services import contact_hold
    _has = _has_contact(conv)
    conv = {**conv, "has_contact": _has, "contact_hold_until": contact_hold.until_iso(conv, has_contact=_has)}

    # Phase 2: supervisor/PM see message content ONLY for their own team's
    # conversations; otherwise metadata-only (messages blanked). Fail closed.
    if user.get("role") in ("supervisor", "project_manager"):
        team_ids = await _resolve_team_scope(user)
        conv_team = conv.get("team_id")
        if not team_ids or conv_team not in team_ids:
            conv = dict(conv)
            conv["messages"] = []

    # Supervisors (QA) never receive raw customer PII or marketing metadata,
    # even within their own team.
    if user.get("role") == "supervisor":
        from app.security.pii import mask_visitor_row
        conv = mask_visitor_row(dict(conv))

    # Nor does an agent get where the client came from, on any chat (the owner, 25 Nov 2026).
    if user.get("role") in db._OPERATOR_ROLES:
        conv = _without_sources(conv)

    # An agent on a chat waiting for a person: who and how long, nothing the
    # client said or where they fly, until they take it.
    if _taken_blind(user, conv):
        conv = _blind_view(conv)

    return {"success": True, "data": conv, "count": 1}


_CONV_PII_FIELDS = ("visitor_name", "visitor_email", "visitor_phone")


@router.patch("/conversations/{conversation_id}")
async def update_conversation(
    conversation_id: str,
    body: ConversationUpdate,
    user: dict = Depends(get_current_user),
):
    # Blind take: an agent can't change a waiting chat that isn't theirs. The
    # answer is the whole row (summary, contact, the visit), and a new status
    # or mode would open the chat to them without a Take. Checked before
    # anything is written; a check that can't be made writes nothing (503).
    if await _blind_guard(user, conversation_id):
        raise HTTPException(status_code=403, detail=_BLIND_DETAIL)
    payload = body.model_dump(exclude_none=True)
    if not payload:
        return {"success": False, "data": None, "count": 0, "error": "No fields to update"}
    # Only management roles may PATCH a conversation, and only they may touch
    # the visitor's PII fields (PR-4). Log-first via ROLE_GATES_ENFORCE.
    from app.security.gates import enforce_or_log, MANAGEMENT

    touches_pii = any(f in payload for f in _CONV_PII_FIELDS)
    allowed = enforce_or_log(
        MANAGEMENT, user, "patch_conversation",
        f"conv={conversation_id} fields={sorted(payload)}",
    )
    if not allowed and touches_pii:
        # Even in log mode, never let a non-management role rewrite PII while
        # we watch: drop those fields, keep the rest.
        payload = {k: v for k, v in payload.items() if k not in _CONV_PII_FIELDS}
        if not payload:
            return {"success": False, "data": None, "count": 0, "error": "No permitted fields to update"}
    try:
        result = await db.update_conversation(conversation_id, payload)
        if not result:
            return {"success": False, "data": None, "count": 0, "error": "Conversation not found"}
        if any(f in payload for f in _CONV_PII_FIELDS) or "assigned_agent_id" in payload:
            await db.log_audit(
                user_id=user.get("id"), user_email=user.get("email"),
                action="conversation_patch", target_table="conversations",
                target_id=conversation_id, details={"fields": sorted(payload)},
            )
        return {"success": True, "data": result, "count": 1}
    except Exception as e:
        logger.error(f"update_conversation error: {type(e).__name__}: {e}")
        return {"success": False, "data": None, "count": 0, "error": "Update failed"}


class AgentMessageBody(BaseModel):
    content: str = Field(..., min_length=1, max_length=2000)


@router.post("/conversations/{conversation_id}/messages")
async def send_agent_message(
    conversation_id: str,
    body: AgentMessageBody,
    user: dict = Depends(get_current_user),
):
    """Agent sends a message in a conversation. Auto-sets mode to 'human'."""
    return await send_as_agent(conversation_id, body, user)


async def _still_held(conversation_id: str, user_id: str) -> bool:
    """The chat is still this agent's, in human mode and open, read now (a chat that can't be read is not)."""
    now = await db.get_conversation_simple(conversation_id)
    return bool(now) and now.get("mode") == "human" and now.get("assigned_agent_id") == user_id \
        and now.get("status") in db.OPEN_STATUSES


async def send_as_agent(conversation_id: str, body: AgentMessageBody, user: dict, *, must_hold: bool = False):
    """The agent's send. `must_hold`: only in a chat that is the sender's now, in human mode and open (an agent's own
    bot, app.services.live_bot): any other is refused with 409 before anything is written, and never claimed, no
    manual handoff (CodeRabbit #282, rounds 7 and 8). Its writes after an await are checked again (round 9): the chat
    is read again just before each message is stored, its status changes only by a write conditional on the chat
    still being the agent's and open, and its metadata only by merging its own keys. The panel's send claims a chat
    it doesn't hold, as before."""
    # SECURITY: role from DB, not JWT. Only hands-on roles may speak as agent.
    _sender_db = await db.get_user_by_id(user.get("id"))
    _role_db = (_sender_db or {}).get("role") or ""
    if _role_db not in db._HANDS_ON_ROLES:
        raise HTTPException(status_code=403, detail="Your role cannot send agent messages")

    # 1. Verify conversation exists and agent has tunnel access
    conv = await db.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    _enforce_tunnel(user, conv.get("tunnel"))

    _conv_meta = dict(conv.get("metadata") or {})
    _user_id = user.get("id")
    _already_mine = (
        conv.get("mode") == "human"
        and conv.get("assigned_agent_id") == _user_id
    )

    # Open too: a chat the agent closed after the bot's check keeps its owner and mode (CodeRabbit #282, round 8).
    if must_hold and (not _already_mine or conv.get("status") not in db.OPEN_STATUSES):
        raise HTTPException(status_code=409, detail="The chat is no longer yours.")

    # F1 FIX: perform_handoff ONLY when this is a NEW assignment (admin
    # jumping into an AI conv, or takeover). Re-calling it per message
    # refreshed agent_assigned_at and made the response deadline evict
    # ENGAGED agents waiting on slow visitors.
    if not _already_mine:
        from app.services.handoff import perform_handoff_to_agent
        await perform_handoff_to_agent(
            conversation_id=conversation_id,
            agent_id=_user_id,
            tunnel=conv.get("tunnel", "sales"),
            emit_messages=False,
            handoff_reason="manual_claim",
        )
        conv = await db.get_conversation(conversation_id) or conv
        _conv_meta = dict(conv.get("metadata") or {})

    # Announce-on-engage: first real agent message in a silent reservation.
    _was_announce_pending = (
        bool(_conv_meta.get("announce_pending"))
        and conv.get("assigned_agent_id") == _user_id
    )
    if _was_announce_pending:
        if must_hold and not await _still_held(conversation_id, _user_id):
            raise HTTPException(status_code=409, detail="The chat is no longer yours.")
        from config.settings import settings as _s
        _agent_name = (_sender_db or {}).get("name") or user.get("name") or "A specialist"
        _announce_row = await add_message(
            conversation_id,
            "system",
            _s.heartbeat_joined_template.format(agent_name=_agent_name),
        )
        if _announce_row:
            await manager.push(conversation_id, _announce_row)

    clean_content = sanitize_message(body.content)
    # Personalization: the visitor should see a real person, not an anonymous
    # bot. Identity goes on operator messages only — never on AI or system
    # rows — and on the one live copy add_message publishes: the widget keeps
    # the first copy of a message, so a second, signed push came too late and
    # the bubble said "Consultant" (17 Nov 2026).
    identity = {
        "agent_name": (_sender_db or {}).get("name") or "Consultant",
        "agent_avatar_url": (_sender_db or {}).get("avatar_url"),
    }
    # The bot's answer: the chat read again just before it is stored (a close or a move during the awaits above).
    if must_hold and not await _still_held(conversation_id, _user_id):
        raise HTTPException(status_code=409, detail="The chat is no longer yours.")
    msg = await add_message(
        conversation_id=conversation_id, role="agent", content=clean_content,
        live_extra=identity,
    )

    # PRESENCE: a sent reply is the strongest proof the operator is here —
    # stronger than the 5s heartbeat, which can lapse (token refresh, network
    # blip, sleeping worker) and then hand an actively-writing operator's
    # conversation back to the AI. Never let a presence write block the send.
    try:
        await db.update_user_last_seen(_user_id)
    except Exception as e:
        logger.warning(f"last_seen update after agent message failed (non-fatal): {e}")
    # That write cleared viewing_conversation_id: the next heartbeat writes it again instead of
    # reusing its last row (app.services.agent_presence).
    from app.services import agent_presence
    agent_presence.forget(_user_id)

    _at = (conv.get("metadata") or {}).get("agent_assigned_at")
    if _at and await db.count_agent_messages_since(conversation_id, _at) == 1:
        from app.services.presence import log_activity
        from app.pipeline.orchestrator import _fire_and_forget
        _rs = None
        try:
            from datetime import datetime, timezone
            _assigned = datetime.fromisoformat(_at.replace("Z", "+00:00"))
            _rs = int((datetime.now(timezone.utc) - _assigned).total_seconds())
        except (ValueError, TypeError):  # noqa: silent — an unreadable agent_assigned_at logs the first response without its seconds
            pass
        _fire_and_forget(
            log_activity(
                db, _user_id, conversation_id, "first_response",
                response_seconds=_rs,
            )
        )

    # ENGAGEMENT — one-shot write (status + metadata together; metadata
    # update is REPLACE semantics, never write it twice in a row):
    #   - engaged_agent_id: the agent who speaks OWNS the conversation
    #   - announce_pending cleared (consumed above)
    #   - needs_agent → active: the human the client waited for is HERE
    _engage_update: dict = {}
    _meta_changed = False
    if must_hold:
        await _engage_held(conversation_id, _user_id, conv, _conv_meta)
    else:
        if _conv_meta.get("engaged_agent_id") != _user_id:
            _conv_meta["engaged_agent_id"] = _user_id
            _meta_changed = True
        if _conv_meta.pop("announce_pending", None) is not None:
            _meta_changed = True
        if _meta_changed:
            _engage_update["metadata"] = _conv_meta
        if conv.get("status") == "needs_agent":
            _engage_update["status"] = "active"
        if _engage_update:
            await db.update_conversation(conversation_id, _engage_update)

    if msg:
        # The panel's answer carries the same identity as the live copy.
        msg.update(identity)

    # The reply is out — the operator is no longer typing.
    from app.realtime.typing_indicator import typing_manager
    await typing_manager.clear_agent_typing(conversation_id)

    # A promise in the reply ("I'll send you three options within the hour")
    # becomes the operator's task. The message is already with the client;
    # this never fails the send (catch_from_agent_message logs and counts).
    follow_up = None
    if msg:
        from app.services.tasks_service import catch_from_agent_message
        task = await catch_from_agent_message(conv, msg, _user_id)
        if task:
            follow_up = {k: task.get(k) for k in ("id", "title", "kind", "due_at", "due_kind", "message_id")}

    return {"success": True, "data": msg, "follow_up": follow_up}


async def _engage_held(conversation_id: str, user_id: str, conv: dict, meta: dict) -> None:
    """The bot's engagement, after its answer is stored (CodeRabbit #282, round 9): needs_agent becomes active only
    while the chat is still the agent's and open (a chat closed meanwhile is never reopened), and the engagement keys
    are merged, never the metadata read before (which would undo what another request wrote meanwhile)."""
    from app.services.live_bot import BOT_HEALTH

    if conv.get("status") == "needs_agent":
        outcome = await db.update_conversation_if_held(conversation_id, {"status": "active"}, user_id)
        if outcome == "moved":
            BOT_HEALTH["moved_while_sending"] += 1
            logger.warning(f"[{conversation_id}] the bot's answer was stored as the chat closed or moved: not reopened")
            return
    keys: dict = {}
    if meta.get("engaged_agent_id") != user_id:
        keys["engaged_agent_id"] = user_id
    if meta.get("announce_pending") is not None:
        keys["announce_pending"] = None
    if keys and await _still_held(conversation_id, user_id):
        await db.patch_conversation_presence(conversation_id, keys)


class AgentTypingBody(BaseModel):
    text: str = ""


@router.post("/conversations/{conversation_id}/agent-typing")
async def set_agent_typing_status(
    conversation_id: str,
    body: AgentTypingBody,
    user: dict = Depends(get_current_user),
):
    """Operator reports they are typing a reply; the widget shows it live.

    Mirrors the client→operator endpoint's convention: text present = typing,
    empty text = cleared. Only the operator's NAME reaches the visitor.
    """
    conv = await db.get_conversation_simple(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    _enforce_tunnel(user, conv.get("tunnel"))

    from app.realtime.manager import manager as _sse
    from app.realtime.typing_indicator import typing_manager
    if body.text.strip():
        sender = await db.get_user_by_id(user.get("id"))
        name = (sender or {}).get("name") or "Consultant"
        await typing_manager.set_agent_typing(conversation_id, name)
        # Pushed on every refresh (the panel throttles), so the widget's own
        # short expiry keeps the indicator honest if the operator walks off.
        await _sse.push_typing(conversation_id, True, name)
    else:
        await typing_manager.clear_agent_typing(conversation_id)
        await _sse.push_typing(conversation_id, False)
    return {"success": True}


@router.delete("/conversations/{conversation_id}/agent-typing")
async def clear_agent_typing_status(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    """Operator stopped typing (sent, cleared the box, or left the conversation)."""
    conv = await db.get_conversation_simple(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    _enforce_tunnel(user, conv.get("tunnel"))

    from app.realtime.manager import manager as _sse
    from app.realtime.typing_indicator import typing_manager
    await typing_manager.clear_agent_typing(conversation_id)
    await _sse.push_typing(conversation_id, False)
    return {"success": True}


@router.post("/conversations/{conversation_id}/claim")
async def claim_conversation(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    """Operator claims an unassigned conversation from the queue."""
    from datetime import datetime, timezone
    # Taken before the first read. When that read finds no owner, the cycle a
    # take starts (this request's, or another request's of the same take) began
    # after this moment: perform_handoff keeps a clock it finds from then on.
    _seen_unassigned_at = datetime.now(timezone.utc)
    conv = await db.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    _enforce_tunnel(user, conv.get("tunnel"))

    # SECURITY: role from DB, not JWT. Claim ⟺ can write (supervisor/qa = read-only).
    _claimer_db = await db.get_user_by_id(user.get("id"))
    _claimer_role = (_claimer_db or {}).get("role") or ""
    if _claimer_role not in db._HANDS_ON_ROLES:
        raise HTTPException(
            status_code=403,
            detail="Your role cannot claim conversations",
        )

    from app.services.handoff import perform_handoff_to_agent
    current_agent = conv.get("assigned_agent_id")
    _me = user.get("id")
    # Re-claiming my own conversation: allowed exactly as before. The gate would
    # answer False here (the field is not NULL), and that False would mean
    # "someone else has it" — which is not true, it is mine.
    if current_agent and current_agent == _me:
        await perform_handoff_to_agent(
            conversation_id=conversation_id,
            agent_id=_me,
            tunnel=conv.get("tunnel", "sales"),
            emit_messages=False,
            handoff_reason="manual_claim",
            _pop_meta_keys=["agent_assign_count", "agent_cooldown_until"],
        )
        return {"success": True, "data": {"conversation_id": conversation_id, "assigned_to": _me}}
    # Cheap fast path: obviously taken. The gate below is still the truth.
    if current_agent:
        _owner = await db.get_user_by_id(current_agent)
        raise HTTPException(status_code=409, detail={
            "detail": "already_claimed",
            "winner": (_owner or {}).get("name") or "another agent",
            "conversation_id": conversation_id,
        })
    # Alex is still getting the client's contact (app.services.contact_hold, 25 Nov): the take waits for it, for a
    # client who asks for a person, or for the hold to run out. The panel counts down from the same `hold_until`.
    from app.services import contact_hold
    _has = _has_contact(conv)
    _hold = contact_hold.hold_until(conv, has_contact=_has)
    if _hold is not None:
        contact_hold.count_refused()
        raise HTTPException(status_code=409, detail={
            "detail": "contact_hold",
            "retry_after": contact_hold.seconds_left(_hold),
            "hold_until": _hold.isoformat(),
            "conversation_id": conversation_id,
        })
    # The database decides. Exactly one UPDATE matches; the losers get nothing.
    _claim = await db.claim_conversation_if_unassigned(conversation_id, _me)
    if not _claim.get("won"):
        _cur = await db.get_conversation_simple(conversation_id)
        _winner_id = (_cur or {}).get("assigned_agent_id")
        if _winner_id == _me and (_cur or {}).get("status") in db.OPEN_STATUSES:
            # It is mine after all: a double click or a second tab won it a
            # moment ago, or the gate's write landed while both its answer
            # and its owner check were lost. Before, the operator read their
            # OWN name in "… took this chat a moment before you", and the chat
            # never opened. Same as re-claiming my own chat above: no second
            # win and no second point on the score. But it IS a take of mine,
            # won a moment ago: _gate_won=True starts the first-reply clock,
            # which the call that won may have died before writing (the lost
            # answer). If that call did write it, or the agent has already
            # answered, the clock is this cycle's and is kept as it is: a clock
            # restarted after the reply would send an answered chat to Alex.
            CLAIM_HEALTH["already_mine"] += 1
            await perform_handoff_to_agent(
                conversation_id=conversation_id,
                agent_id=_me,
                tunnel=conv.get("tunnel", "sales"),
                emit_messages=False,
                handoff_reason="manual_claim",
                _pop_meta_keys=["agent_assign_count", "agent_cooldown_until"],
                _gate_won=True,
                _seen_unassigned_at=_seen_unassigned_at,
            )
            return {"success": True, "data": {"conversation_id": conversation_id, "assigned_to": _me}}
        _winner = await db.get_user_by_id(_winner_id) if _winner_id else None
        from app.services.presence import log_activity
        from app.pipeline.orchestrator import _fire_and_forget
        CLAIM_HEALTH["lost"] += 1
        CLAIM_HEALTH["races_detected"] += 1
        _fire_and_forget(log_activity(db, _me, conversation_id, "claim_lost"))
        raise HTTPException(status_code=409, detail={
            "detail": "already_claimed",
            "winner": (_winner or {}).get("name") or "another agent",
            "conversation_id": conversation_id,
        })
    # Won: the gate already wrote ownership, status and queued_at atomically.
    from app.services.presence import log_activity
    from datetime import datetime, timezone
    CLAIM_HEALTH["won"] += 1
    CLAIM_HEALTH["last_at"] = datetime.now(timezone.utc).isoformat()
    _age = _claim.get("queued_age_seconds")
    # The agent's wait starts when the take was allowed: a chat held for its contact is not theirs to answer sooner.
    await log_activity(
        db, _me, conversation_id, "claim_won",
        response_seconds=contact_hold.wait_after_hold(_age, conv, has_contact=_has),
    )
    # Reset loop guards — agent chose this conv actively.
    # Single metadata write via perform_handoff (reads + merges + writes).
    await perform_handoff_to_agent(
        conversation_id=conversation_id,
        agent_id=_me,
        tunnel=conv.get("tunnel", "sales"),
        emit_messages=False,
        handoff_reason="manual_claim",
        _pop_meta_keys=["agent_assign_count", "agent_cooldown_until"],
        _gate_won=True,
        _seen_unassigned_at=_seen_unassigned_at,
    )

    return {"success": True, "data": {"conversation_id": conversation_id, "assigned_to": _me}}


@router.post("/conversations/{conversation_id}/close")
async def close_conversation(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    """Close a conversation. Sets status=closed and closed_at."""
    if user.get("role") == "qa":
        raise HTTPException(403, "QA role cannot close conversations")
    conv = await db.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    _enforce_tunnel(user, conv.get("tunnel"))
    # Blind take: a closed chat isn't waiting any more, so closing one an
    # agent hasn't taken would open it to them. The row above is fresh, so
    # the rule needs no second read.
    if _taken_blind(user, conv):
        raise HTTPException(status_code=403, detail=_BLIND_DETAIL)

    from datetime import datetime, timezone

    # WHO closed this matters more than the fact that it is closed. The
    # abandoned-conversation cron sweeps closed conversations on purpose (#200
    # — the Diana class: a client who left contact details and went quiet is
    # exactly the dialable lead). But an AGENT closing a chat is a human
    # decision — spam, resolved by phone, not a lead — and the cron must not
    # overrule it by pushing a flight request to the CRM anyway.
    #
    # Written BEFORE the status change, so there is never an instant where the
    # conversation reads `closed` without saying who closed it. A patch, not a
    # snapshot: a full metadata write would erase keys another request set in
    # between (that is what migration 031 exists for).
    _marked = await db.patch_conversation_presence(conversation_id, {
        "closed_by_agent_id": user.get("id"),
        "closed_by_role": user.get("role") or "",
    })
    if not _marked:
        # Fall back rather than lose the decision: an unmarked close is one the
        # cron will happily push to the CRM tomorrow.
        try:
            _cm = dict((conv or {}).get("metadata") or {})
            _cm["closed_by_agent_id"] = user.get("id")
            _cm["closed_by_role"] = user.get("role") or ""
            await db.update_conversation(conversation_id, {"metadata": _cm})
            logger.warning(
                f"[{conversation_id}] closed-by marker written by snapshot — "
                "patch_conv_presence unavailable (migration 031)"
            )
        except Exception as e:
            logger.error(
                f"[{conversation_id}] could not record who closed it ({e}) — "
                "the CRM cron may still push this conversation"
            )

    await db.update_conversation(conversation_id, {
        "status": "closed",
        "closed_at": datetime.now(timezone.utc).isoformat(),
    })
    from app.services.presence import log_activity
    from app.pipeline.orchestrator import _fire_and_forget
    _fire_and_forget(
        log_activity(db, user.get("id"), conversation_id, "closed")
    )

    # Auto-assign on close — OFF with the shared queue (spec v2.4 §2bis/A3).
    # Handing the oldest conversation to whoever just finished meant someone
    # received work without claiming it, while everyone else watched a row
    # vanish with no explanation. The queue is now the only distribution path
    # for ownerless conversations. Kept behind the flag for one iteration as a
    # rollback path; deleted in QUEUE-CLEANUP.
    next_conv_id = None
    agent_id = user.get("id")
    role = user.get("role", "")
    if settings.auto_dispatch_enabled and role not in db._MANAGEMENT_ROLES:
        tunnel_scope = user.get("tunnel_scope", "sales")
        tunnels = ["sales", "support"] if tunnel_scope == "all" else [tunnel_scope]

        from app.services.handoff import perform_handoff_to_agent
        for t in tunnels:
            candidates = await db.get_oldest_unassigned_conversations(t)
            for next_conv in candidates:
                _nc_meta = (next_conv.get("metadata") or {})
                if db.client_left(_nc_meta, next_conv.get("last_user_message_at")) is not None:
                    continue
                _sticky = _nc_meta.get("engaged_agent_id")
                if _sticky and _sticky != agent_id:
                    continue
                agent_name = user.get("name") or user.get("email", "A specialist")
                await perform_handoff_to_agent(
                    conversation_id=next_conv["id"],
                    agent_id=agent_id,
                    agent_name=agent_name,
                    tunnel=t,
                    emit_messages=False,
                    handoff_reason="auto_assign",
                )
                next_conv_id = next_conv["id"]
                logger.info(f"[auto-assign] Conv {next_conv['id']} → {agent_id} (on close)")
                break  # 1:1 rule — assign only 1
            if next_conv_id:
                break

    return {
        "success": True,
        "data": {
            "conversation_id": conversation_id,
            "status": "closed",
            "next_conversation_id": next_conv_id,
        },
    }


class ReassignRequest(BaseModel):
    agent_id: str = Field(..., min_length=36, max_length=36)


@router.post("/conversations/{conversation_id}/reassign")
async def reassign_conversation(
    conversation_id: str,
    body: ReassignRequest,
    user: dict = Depends(get_current_user),
):
    """Reassign conversation to another operator."""
    allowed_roles = {"supervisor", "admin", "owner", "dev"}
    if user.get("role") not in allowed_roles:
        raise HTTPException(403, "Only supervisors and admins can reassign conversations")

    conv = await db.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(404, "Conversation not found")

    if conv.get("status") in db.CLOSED_STATUSES:
        raise HTTPException(400, "Cannot reassign a closed conversation")

    target_agent = await db.get_user_by_id(body.agent_id)
    if not target_agent or not target_agent.get("is_active"):
        raise HTTPException(404, "Target agent not found or inactive")

    if target_agent.get("role") not in ("sales", "support"):
        raise HTTPException(400, "Target must be an active sales/support operator")

    from datetime import datetime, timezone
    from app.services.handoff import perform_handoff_to_agent

    await perform_handoff_to_agent(
        conversation_id=conversation_id,
        agent_id=body.agent_id,
        tunnel=conv.get("tunnel", "sales"),
        emit_messages=False,
        handoff_reason="manual_claim",
        _extra_meta={
            "reassigned_by": user.get("id"),
            "reassigned_at": datetime.now(timezone.utc).isoformat(),
            "engaged_agent_id": body.agent_id,
        },
    )

    agent_name = target_agent.get("name") or target_agent.get("email", "a specialist")
    requester_name = user.get("name") or user.get("email", "supervisor")
    await add_message(
        conversation_id,
        "system",
        f"Conversation reassigned to {agent_name} by {requester_name}.",
    )

    logger.info(
        f"[reassign] Conv {conversation_id} -> {body.agent_id} "
        f"by {user.get('email')} (role={user.get('role')})"
    )

    return {"success": True, "assigned_to": body.agent_id}


# ── Blocklist (abuse) ──
# Roles allowed to block/unblock. Deliberately NOT the same set as reassign:
# supervisors and PMs moderate abuse, sales/support/qa do not.
_BLOCK_ROLES = ("owner", "admin", "dev", "supervisor", "project_manager")


class BlockRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)


@router.post("/conversations/{conversation_id}/block")
async def block_conversation_visitor(
    conversation_id: str,
    body: BlockRequest | None = None,
    user: dict = Depends(get_current_user),
):
    """Block this visitor's phone + email (and record their IP) in one action.

    Only phone/email actually refuse future visitors; the IP row is recorded for
    audit and expires (see app/services/blocklist.py).
    """
    if user.get("role") not in _BLOCK_ROLES:
        raise HTTPException(403, "Not allowed to block visitors")

    conv = await db.get_conversation_simple(conversation_id)
    if not conv:
        raise HTTPException(404, "Conversation not found")

    from app.services.blocklist import block_from_conversation

    blocked = await block_from_conversation(
        conv,
        blocked_by_id=user.get("id"),
        reason=(body.reason if body else None),
    )
    if not blocked:
        raise HTTPException(400, "Nothing to block — no phone, email or IP on this conversation")

    logger.warning(
        f"[blocklist] BLOCK conv={conversation_id} kinds={blocked} "
        f"by={user.get('email')} (role={user.get('role')})"
    )
    return {"success": True, "blocked": blocked}


@router.post("/conversations/{conversation_id}/unblock")
async def unblock_conversation_visitor(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    """Remove this conversation's phone / email / IP from the blocklist."""
    if user.get("role") not in _BLOCK_ROLES:
        raise HTTPException(403, "Not allowed to unblock visitors")

    conv = await db.get_conversation_simple(conversation_id)
    if not conv:
        raise HTTPException(404, "Conversation not found")

    from app.services.blocklist import unblock_from_conversation

    removed = await unblock_from_conversation(conv)
    logger.warning(
        f"[blocklist] UNBLOCK conv={conversation_id} kinds={removed} "
        f"by={user.get('email')} (role={user.get('role')})"
    )
    return {"success": True, "unblocked": removed}


@router.get("/blocklist")
async def list_blocklist(user: dict = Depends(get_current_user)):
    """Current blocklist entries (management view)."""
    if user.get("role") not in _BLOCK_ROLES:
        raise HTTPException(403, "Not allowed to view the blocklist")
    return {"success": True, "data": await db.blocklist_list()}


# ── Operator History ──


def _parse_operator_events(messages: list[dict]) -> list[dict]:
    """Parse system messages for operator history (pre-activity_log fallback)."""
    events = []
    for m in messages:
        c, ts = m.get("content", ""), m.get("created_at", "")
        _assisted = _re.search(r"being assisted by (.+?)\.", c)
        if _assisted:
            events.append({
                "action": "assigned",
                "agent_name": _assisted.group(1),
                "happened_at": ts,
            })
        if "connecting you" in c.lower():
            events.append({"action": "connecting", "happened_at": ts})
        if "sorry for the wait" in c.lower() or "right where we left off" in c.lower():
            events.append({"action": "deadline_fired", "happened_at": ts})
        _joined = _re.search(r"(.+?) has joined", c)
        if _joined and "connecting" not in c.lower():
            events.append({
                "action": "agent_joined",
                "agent_name": _joined.group(1),
                "happened_at": ts,
            })
    return events


# A take: claim_won (every take since late October 2026) or assigned (the
# routing before it, and the "being assisted by" system line of June chats).
_TAKE_ACTIONS = ("claim_won", "assigned")


def _event_time(value):
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):  # noqa: silent — a time that can't be read orders nothing: the line then leaves the reply time out
        return None


def _operator_summary(events: list[dict], conv: dict) -> str:
    """The one line QA reads in the chat header: who had the chat, how it went.

    It read the first `assigned` and `first_response`. Since late October a
    take is logged as `claim_won` and those two are not: of the 219 chats with
    operator events in the 30 days to 13 Nov, 188 have a take and no
    `assigned`, so their line said "AI handled" over a chat an agent took.

    Now: the last take names the agent, and the reply is the first operator
    message at or after it, read from the chat. A logged `first_response` is
    used only when the messages were not loaded. With no take at all, an agent
    who wrote is still named (28 chats in the same 30 days).
    """
    messages = conv.get("messages")
    takes = [e for e in events if e.get("action") in _TAKE_ACTIONS]
    if not takes:
        if any(m.get("role") == "agent" for m in messages or []):
            return f"👤 {conv.get('assigned_agent_name') or conv.get('engaged_agent_name') or '?'}"
        return "🤖 AI handled"
    take = takes[-1]
    name = take.get("agent_name") or "?"
    took = _event_time(take.get("happened_at"))

    def since_take(when) -> bool:
        at = _event_time(when)
        return took is None or (at is not None and at >= took)

    reply_s: Optional[int] = None
    if messages is not None:
        reply = next(
            (m for m in messages if m.get("role") == "agent" and since_take(m.get("created_at"))),
            None,
        )
        replied = reply is not None
        reply_at = _event_time(reply.get("created_at")) if reply else None
        if took and reply_at:
            reply_s = max(0, int((reply_at - took).total_seconds()))
    else:
        logged = next(
            (e for e in events if e.get("action") == "first_response" and since_take(e.get("happened_at"))),
            None,
        )
        replied = logged is not None
        if logged and logged.get("response_seconds") is not None:
            reply_s = int(logged["response_seconds"])
    if replied:
        return f"👤 {name} → ✅ {reply_s}s" if reply_s is not None else f"👤 {name} → ✅"
    if any(e.get("action") == "deadline_fired" and since_take(e.get("happened_at")) for e in events):
        return f"👤 {name} → ❌ timeout"
    if conv.get("status") == "closed":
        return f"👤 {name} → ❌ no reply"
    return f"👤 {name} → ⏳ active"


@router.get("/conversations/{conversation_id}/operator-history")
async def get_operator_history(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    """Operator assignment history — timeline per conversation."""
    role = user.get("role", "")
    if role not in ("owner", "admin", "dev", "supervisor", "qa", "sales", "support"):
        raise HTTPException(status_code=403, detail="Access denied")

    conv = await db.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    _enforce_tunnel(user, conv.get("tunnel"))

    events = await db.get_activity_for_conversation(conversation_id)
    if events:
        return {"source": "activity_log", "events": events, "summary": _operator_summary(events, conv)}

    msgs = await db.get_system_messages_for_conversation(conversation_id)
    if msgs:
        parsed = _parse_operator_events(msgs)
        if parsed:
            return {"source": "messages", "events": parsed, "summary": _operator_summary(parsed, conv)}

    return {"source": "none", "events": [], "summary": _operator_summary([], conv)}
