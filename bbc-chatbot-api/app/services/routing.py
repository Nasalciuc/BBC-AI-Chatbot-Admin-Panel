"""Routing engine — sticky affinity, then the shared queue.

Order: a returning client (closed conv within 90 days) goes back to the same
operator if they are at their desk — continuity is the ONE automatic
assignment kept. Everyone else goes to the shared queue: every eligible
operator sees the conversation, and the first to press Take owns it (via the
claim gate in supabase.py). The old 1:1 cap and the casino-fair shuffle are
gone — spec v2.4 §2ter/D1; the owners asked for competition.

chats_served_today survives as the SCORE, incremented only for genuinely won
assignments (claim-gate winners and sticky hits).
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from config.settings import settings
from app.db import supabase as db

logger = logging.getLogger(__name__)

# Spec v2.4 §7 / V7 — sticky is the one automatic assignment we KEPT, and it no
# longer checks is_ready. Its only defence against a live-pulse ghost is the
# response deadline. These two numbers say whether that defence is holding:
# if fell_back approaches routed the way June's phantoms did (73% of assigns
# with zero agent messages), the supervisor can see it and deal with it person
# by person — which is what D2 asked for. Per-instance, like the others.
STICKY_HEALTH: dict = {"sticky_routed": 0, "sticky_fell_back": 0}

# needs_agent writes — every one is a client who asked for a person. Before
# migration 052 each write fails (22001: 'needs_agent' doesn't fit
# varchar(10)), and for months nothing counted it: the log said "queued".
#   queued        the conversation is needs_agent now
#   not_open      it wasn't open (closed, completed, gone): nothing to queue
#   write_failed  the database refused it — the client is NOT in the line;
#                 last_failed_code says why (22001/23514 = 052 not applied)
#   put_back_failed  a dispatch claimed the chat, the handoff failed and the
#                 chat could not be put back: it is active with nobody on it
# Per-instance, like the others.
QUEUE_HEALTH: dict = {
    "queued": 0,
    "not_open": 0,
    "write_failed": 0,
    "put_back_failed": 0,
    "last_failed_at": None,
    "last_failed_code": None,
}

AFFINITY_WINDOW_DAYS = 90  # Dan's business rule — returning-client definition

# TODO (privacy hardening): shared-browser residual risk — on a shared PC,
# user B completing the form with user A's email+phone (or being auto-
# restored via visitor_id in localStorage) will be routed to user A's
# previous operator, potentially exposing A's identity/context to B.
# Mitigation (separate ticket): add an email re-verify challenge on tab-
# close reopen. For BBC's primarily-personal-device user base the risk is
# accepted. Do NOT remove this TODO.


async def _find_sticky_operator(
    visitor,
    visitor_id: Optional[str],
) -> Optional[dict]:
    """Find the most recent operator this visitor spoke with in the last 90 days.
    Returns routing dict if found and effectively online, else None.

    Bypasses max_concurrent_chats — returning clients always go back to their
    operator regardless of load (Dan's policy).
    """
    cutoff_iso = (
        datetime.now(timezone.utc) - timedelta(days=AFFINITY_WINDOW_DAYS)
    ).isoformat()

    db_client = db.get_client()
    query = db_client.table("conversations").select(
        "assigned_agent_id, updated_at"
    )

    if visitor_id:
        query = query.eq("visitor_id", visitor_id)
    else:
        email = getattr(visitor, "email", None) if visitor else None
        phone = getattr(visitor, "phone", None) if visitor else None
        if not email and not phone:
            return None  # no way to identify visitor — treat as new lead
        # Require BOTH to match when present, to reduce shared-browser false positives
        if email and phone:
            query = query.eq("visitor_email", email).eq("visitor_phone", phone)
        elif email:
            query = query.eq("visitor_email", email)
        else:
            query = query.eq("visitor_phone", phone)

    query = (
        query.eq("status", "closed")
        .not_.is_("assigned_agent_id", "null")
        .gte("updated_at", cutoff_iso)
        .order("updated_at", desc=True)
        .limit(1)
    )

    res = await db._run_sync(lambda: query.execute())
    if not res.data:
        return None

    candidate_agent_id = res.data[0]["assigned_agent_id"]

    # Is the candidate effectively online?
    agent = await db.get_user_by_id(candidate_agent_id)
    if not agent:
        return None
    if not agent.get("is_active"):
        return None
    if not agent.get("chat_enabled", True):
        return None  # 033: removed from the chat system entirely
    # is_ready deliberately NOT checked (spec v2.4 §2bis/A2): a returning client
    # must reach the operator who already knows them if that operator is at
    # their desk. A forgotten button used to send them to a stranger, who then
    # heard the whole story again — often with different details, which is how
    # a good lead becomes a wrong one.
    # The defence against a live-pulse ghost (June's 46 phantoms) is the
    # response deadline plus the idempotent fallback from #211, and that is an
    # acceptance criterion of this work, not an accident.
    if agent.get("role") in db._MANAGEMENT_ROLES:
        return None  # guards against former operator promoted to admin/dev/owner

    last_seen = agent.get("last_seen_at")
    if not last_seen:
        return None
    try:
        last_seen_dt = datetime.fromisoformat(
            last_seen.replace("Z", "+00:00")
            if isinstance(last_seen, str)
            else last_seen.isoformat()
        )
    except (ValueError, TypeError):
        return None
    if (
        datetime.now(timezone.utc) - last_seen_dt
    ).total_seconds() > settings.agent_timeout_seconds:
        return None  # heartbeat stale — treat as offline

    agent_name = agent.get("name") or agent.get("email") or "A specialist"
    return {
        "agent_id": candidate_agent_id,
        "agent_name": agent_name,
        "mode": "human",
        "reason": "affinity",
    }


async def route_conversation(
    tunnel: str, visitor=None, visitor_id: Optional[str] = None
) -> dict:
    """Sticky affinity first; everyone else queues.

    Order:
      1. Sticky routing — returning client's previous operator, if online.
      2. Shared queue — {'agent_id': None, 'reason': 'queued'}: nobody is
         auto-picked; the first operator to press Take wins via the claim gate.
      3. Nobody online — same shape, and the caller falls through to AI.

    Returns: {"agent_id": uuid|None, "mode": "human"|"ai", "agent_name": str|None}
    """
    from app.services import whatsapp_channel

    if whatsapp_channel.current_turn() is not None:
        # A WhatsApp chat is the CRM's people's, never a panel agent's: nobody is picked here.
        return {"agent_id": None, "mode": "ai", "agent_name": None, "reason": "whatsapp"}
    try:
        # Step 0: Sticky affinity — returning client's previous operator
        try:
            sticky = await _find_sticky_operator(visitor, visitor_id)
            if sticky:
                logger.info(
                    f"[routing] Sticky affinity hit: visitor "
                    f"(id={visitor_id}) → agent "
                    f"{sticky['agent_id'][:8]}... ({sticky['agent_name']})"
                )
                await db.increment_chats_served(
                    await db.get_user_by_id(sticky["agent_id"]) or {}
                )
                STICKY_HEALTH["sticky_routed"] += 1
                return sticky
        except Exception as e:
            logger.error(f"[routing] Sticky check failed: {e} → normal routing")

        agents = await db.get_available_agents(
            tunnel=tunnel,
            timeout_seconds=settings.agent_timeout_seconds,
        )
        if not agents:
            logger.info(f"[routing] No agents online for tunnel={tunnel} → AI")
            return {"agent_id": None, "mode": "ai", "agent_name": None}

        # The 1:1 filter and the "casino" below it are gone (spec v2.4
        # §2ter/D1). An ownerless conversation is no longer handed to the
        # least-loaded operator: it goes to the shared queue, everyone eligible
        # sees it, and the first to press "Take" gets it. A fast operator
        # holding several conversations at once is the intended behaviour, not
        # an accident — the owners asked for competition, and balancing it
        # quietly would be overruling them.
        #
        # chats_served_today survives as the SCORE, not as policy: it is
        # incremented in the claim gate (winners only) and by sticky above,
        # which is an assignment that was genuinely won. No path scores twice.
        #
        # get_agent_active_count is no longer called here — one DB call per
        # eligible agent, per conversation, removed.
        logger.info(
            f"[routing] {len(agents)} eligible operator(s) online for "
            f"tunnel={tunnel} → shared queue (nobody auto-picked)"
        )
        return {"agent_id": None, "mode": "ai", "agent_name": None, "reason": "queued"}

    except Exception as e:
        logger.error(f"[routing] Unexpected error: {e} → fallback AI")
        return {"agent_id": None, "mode": "ai", "agent_name": None}


# ── Human dispatch: needs_agent gets DRAINED ─────────────────────────────
# The queue flag was set in two places and consumed in zero — a shelf label.
# This dispatcher turns it into an actual assignment: ready operator found →
# the SAME unified handoff path the manual Take button uses; none ready →
# the existing super-alert. The heartbeat/notify-assignment infra in the
# panel already rings on new assignments — no new notification framework.

async def _needs_agent_super_alert(
    conversation_id: str, conv: dict, tunnel: str
) -> None:
    """Email super@ when a client asked for a human and nobody is there.

    Extracted from dispatch_needs_agent so it survives D4: the queue removes
    the automatic ASSIGNMENT, never the shout. A visitor who asked out loud and
    got nobody is exactly the case management wants to hear about.
    """
    try:
        from app.services.closing import claim_super_alert
        from app.services.email import send_super_alert_email

        if await claim_super_alert(
            conversation_id, settings.super_alert_cooldown_minutes
        ):
            await send_super_alert_email(
                conversation_id=conversation_id,
                visitor_name=conv.get("visitor_name"),
                visitor_phone=conv.get("visitor_phone"),
                visitor_email=conv.get("visitor_email"),
                tunnel=tunnel,
                last_message="(queued: client asked for a human agent)",
                chat_number=conv.get("chat_number"),
            )
    except Exception as e:
        logger.warning(f"[dispatch] super-alert failed for {conversation_id}: {e}")


async def dispatch_needs_agent(conversation_id: str) -> bool:
    """Try to hand a needs_agent conversation to a ready operator.

    Returns True when an operator was assigned. Concurrency-safe: the
    needs_agent → active status flip is a conditional update; whichever
    dispatch wins the flip performs the handoff, the loser walks away —
    a conversation can never be double-assigned.
    """
    try:
        conv = await db.get_conversation_simple(conversation_id)
        if not conv or conv.get("status") != "needs_agent":
            return False
        if conv.get("assigned_agent_id"):
            return False

        tunnel = conv.get("tunnel") or "sales"
        # D4: automatic assignment is off — the conversation belongs to the
        # shared queue, where the first click wins. The shout still goes out:
        # a client who asked for a human and got nobody is the one case
        # management must hear about.
        if not settings.auto_dispatch_enabled:
            await _needs_agent_super_alert(conversation_id, conv, tunnel)
            logger.info(
                f"[dispatch] {conversation_id}: auto-dispatch off — "
                "stays in the shared queue (alert sent)"
            )
            return False

        class _V:  # minimal visitor shape for route_conversation's sticky check
            name = conv.get("visitor_name")
            email = conv.get("visitor_email")
            phone = conv.get("visitor_phone")

        route = await route_conversation(
            tunnel, visitor=_V, visitor_id=conv.get("visitor_id")
        )

        if not route or not route.get("agent_id"):
            # Nobody ready — the demand signal stays queued and the existing
            # super-alert path fires exactly as it does today.
            await _needs_agent_super_alert(conversation_id, conv, tunnel)
            logger.info(f"[dispatch] {conversation_id}: no ready operators — stays queued")
            return False

        # Conditional claim: only the dispatch that flips needs_agent → active
        # proceeds. rows==0 means someone else (dispatch or manual Take) won.
        client = db.get_client()
        res = await db._run_sync(
            lambda: client.table("conversations")
            .update({"status": "active"})
            .eq("id", conversation_id)
            .eq("status", "needs_agent")
            .execute()
        )
        if not res.data:
            logger.info(f"[dispatch] {conversation_id}: lost the claim race — skipping")
            return False

        try:
            from app.services.handoff import perform_handoff_to_agent

            await perform_handoff_to_agent(
                conversation_id,
                agent_id=route["agent_id"],
                agent_name=route.get("agent_name", "A specialist"),
                tunnel=tunnel,
                emit_messages=False,
                handoff_reason="auto_assign",
            )
        except Exception:
            # The handoff itself failed — put the demand signal back on the
            # shelf so a later dispatch (or /open self-heal) retries it. If
            # that write fails too, the chat is active with nobody on it:
            # counted, never swallowed. (not_open: it was closed meanwhile —
            # there is no line to put it back in.)
            outcome, code = await db.mark_needs_agent(conversation_id)
            if outcome == "failed":
                _queue_failed(code, key="put_back_failed")
                logger.error(
                    f"[dispatch] {conversation_id}: handoff failed and the chat could not "
                    f"be put back in the line (code={code}; counted in /health)"
                )
            raise
        logger.info(
            f"[dispatch] {conversation_id} → {route.get('agent_name')} "
            f"({str(route['agent_id'])[:8]}...) via auto_assign"
        )
        return True
    except Exception as e:
        logger.error(f"[dispatch] failed for {conversation_id}: {e}", exc_info=True)
        return False


def _queue_failed(code: str, *, key: str = "write_failed") -> None:
    QUEUE_HEALTH[key] += 1
    QUEUE_HEALTH["last_failed_at"] = datetime.now(timezone.utc).isoformat()
    QUEUE_HEALTH["last_failed_code"] = code


async def queue_for_person(conversation_id: str, *, reason: str, dispatch: bool = True) -> bool:
    """The client asked for a person: mark the conversation needs_agent and,
    when `dispatch`, try to hand it to someone (dispatch_needs_agent, in the
    background). True only when the conversation is needs_agent now.

    The one door for every "the client wants a human" path (an explicit ask,
    a call-back, the summary loop, nobody free, the frustration lane), so the
    outcome is counted and logged the same way everywhere, and nothing says
    "queued" when the write failed. Never raises: a failed queue write must
    not cost the client the reply they are about to get.
    """
    # A WhatsApp turn: the CRM's queue takes the chat (the answer says handover), never the panel's line, whose
    # agents could not write to WhatsApp (app.services.whatsapp_channel).
    from app.services import whatsapp_channel

    if whatsapp_channel.hand_over(conversation_id, reason):
        return True
    outcome, code = await db.mark_needs_agent(conversation_id)
    if outcome == "queued":
        QUEUE_HEALTH["queued"] += 1
        logger.info(f"[{conversation_id}] status=needs_agent ({reason})")
        if dispatch:
            from app.pipeline.orchestrator import _fire_and_forget

            _fire_and_forget(dispatch_needs_agent(conversation_id))
        return True
    if outcome == "not_open":
        QUEUE_HEALTH["not_open"] += 1
        logger.info(f"[{conversation_id}] needs_agent skipped ({reason}): the conversation is not open")
        return False
    _queue_failed(code)
    logger.error(
        f"[{conversation_id}] the client asked for a person ({reason}) and is NOT "
        f"in the line: needs_agent write failed (code={code}; counted in /health)"
    )
    return False
