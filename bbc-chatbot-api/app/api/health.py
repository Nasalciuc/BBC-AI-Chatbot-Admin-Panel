"""Health.

GET /health          public, for the Railway healthcheck and uptime pings:
                     `{"status": "ok"}` and nothing else.
GET /health/detail   the counters (and, with ?full=true, the live DB checks).
                     CRON_SECRET bearer, or a session of owner/admin/dev.
GET /health/ip-echo  what client_ip() sees for this request — the production
                     IP test and the hourly self-test. CRON_SECRET only.
"""

import hmac
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from config.settings import settings
from app.security.client_ip import CLIENT_IP_HEALTH, client_ip
from app.db.supabase import check_connection, supervisor_columns_status
from app.services.scheduler import get_scheduler_health

logger = logging.getLogger(__name__)

router = APIRouter()

_OPS_ROLES = frozenset({"owner", "admin", "dev"})


def _is_cron_bearer(request: Request) -> bool:
    secret = (settings.cron_secret or "").strip()
    if not secret:
        return False
    auth = request.headers.get("Authorization", "")
    return hmac.compare_digest(auth.encode("utf-8"), f"Bearer {secret}".encode("utf-8"))


def require_cron(request: Request) -> None:
    if not _is_cron_bearer(request):
        raise HTTPException(status_code=401, detail="Authentication required")


def require_ops(request: Request) -> None:
    """CRON_SECRET, or a logged-in owner/admin/dev."""
    if _is_cron_bearer(request):
        return
    from app.security.auth import get_current_user

    user = get_current_user(request)  # 401 on anything that is not a session
    if user.get("role") not in _OPS_ROLES:
        raise HTTPException(status_code=403, detail="Forbidden")


@router.get("/health")
async def health() -> dict:
    """Liveness only. Everything internal moved to /health/detail."""
    return {"status": "ok"}


@router.get("/health/ip-echo", dependencies=[Depends(require_cron)])
async def ip_echo(request: Request) -> dict:
    from app.security.client_ip import source_ip

    # source_ip: the configured header alone, which the self-test judges;
    # client_ip may be the spoofable fallback and would hide the problem.
    return {"client_ip": client_ip(request), "source_ip": source_ip(request)}


def _ab_exposure_health() -> dict:
    from app.ab import exposure, report

    return {**exposure.health(), "report": dict(report.AB_REPORT_HEALTH)}


@router.get("/health/detail", dependencies=[Depends(require_ops)])
async def health_detail(full: bool = False) -> dict:
    """Counters by default (no DB calls, safe to poll); live checks with ?full=true."""
    from app.flags import FLAGS_HEALTH

    scheduler = get_scheduler_health()
    # Always surface: a sticky False here freezes activity clocks and poisons
    # derived tags (false no_engagement). Ops must see it without log diving.
    supervisor_columns = supervisor_columns_status()
    # Money-path counter: lead writes must never fail silently.
    from app.services.lead_service import LEAD_WRITE_HEALTH
    # Provider fallback counter: primary-model failures must be visible.
    from app.ai.claude import AI_FALLBACK_HEALTH
    # Missed handoffs: every count is a client who asked for a human.
    from app.services.handoff import HANDOFF_HEALTH
    # Generation cascade deaths: each count is a client who got a template
    # because every model failed.
    from app.pipeline.generator import GENERATION_HEALTH
    # CRM push truth: ok = proven (2xx+id); failed/refused = flag stayed false.
    from app.services.crm import CRM_PUSH_HEALTH
    # The agent's "Create lead in CRM" button: created/existing, every warning and error by code.
    from app.services.crm_leads_api import CRM_LEADS_API_HEALTH
    # Executor saturation: the thing nothing measured while we blamed the network
    # for two weeks. peak_in_flight near `workers` is the cliff, not a symptom.
    from app.db.supabase import db_health_snapshot, DASHBOARD_CACHE_HEALTH, _DASH_RAW
    from app.api.agent import DEADLINE_HEALTH, heartbeat_health_snapshot
    # Live SSE subscribers: the panel and the widget share a conversation's
    # fan-out now, so a count that never rises means the panel is still polling.
    from app.realtime.manager import manager as _sse
    # Presence gate: aggregate only — never who was blocked, or when.
    from app.api.integration import PRESENCE_GATE_HEALTH
    # Claim races: exactly one wins; the losers are counted, not punished.
    from app.api.conversations import CLAIM_HEALTH
    # Takes the contact hold turned away while Alex was getting the contact (25 Nov), and first-message times it
    # could not read (those chats are taken at once, as before the hold).
    from app.services.contact_hold import HOLD_HEALTH as CONTACT_HOLD_HEALTH
    # The claim gate's write failed or came back empty, and the owner read
    # said whose the chat is: won_after_check = a Take that used to read as
    # lost ("… took it a moment before you") although the agent had it.
    from app.db.supabase import CLAIM_GATE_HEALTH
    # CRM sign-ins: one per CRM page (the dock reopens the panel) — counted,
    # not logged; refusals by reason.
    from app.api.auth_routes import SSO_HEALTH
    # What the log said today: warnings and errors by kind, held back or not.
    from app.log_setup import log_health_snapshot
    # Blind take: checks that failed closed (an agent got a 503, not their
    # chat) and streams stopped because their chat started waiting.
    from app.api.conversations import BLIND_HEALTH
    # Sticky's only defence is the deadline — these two say if it is holding.
    from app.services.routing import STICKY_HEALTH
    # Clients who asked for a person: queued, or NOT in the line (write_failed,
    # put_back_failed; last_failed_code 22001/23514 = migration 052 missing).
    from app.services.routing import QUEUE_HEALTH
    # Turns we refused to speak: every count is a moment the bot was about to
    # answer a question nobody asked.
    from app.pipeline.orchestrator import PIPELINE_HEALTH, BG_HEALTH
    from app.api.cron import _DB_ALERT
    # The queue alert's e-mails to super@: sent, and not sent (tried again the next minute).
    from app.api.cron import QUEUE_ALERT_HEALTH
    # The owner's Dashboard: one paged read a minute, shared; failures 502.
    from app.api.dashboard import OWNER_DASHBOARD_HEALTH
    # The Leads page's shared read: how often it reads, and how many rows.
    from app.db.supabase import LEADS_UNIVERSE_HEALTH
    # To read (Conversations): one shared read a minute; failures 502.
    from app.api.conversations import TO_READ_HEALTH
    # Team · Now: one shared read every 10 s; failures 502.
    from app.api.teams import TEAM_NOW_HEALTH
    # Tasks: promises caught, call-backs, moves on Not ready, and failures
    # (schema_missing until migration 051 runs).
    from app.db.supabase import TASKS_HEALTH
    from app.db.supabase import pipeline_run_status
    # KB search by meaning: failed = turns that got no KB entry at all (no
    # keyword search runs behind it); last_error = the kind of the latest
    # failure, refused_because = the reason Qdrant gives.
    from app.db.qdrant import QDRANT_HEALTH
    # Online minutes: ticks skipped because the day could not be read or saved.
    from app.services.presence import PRESENCE_HEALTH
    # The abandoned sweep's scan: one read a tick (embedded), or the old
    # read-per-conversation (message_reads) when that one is refused.
    from app.db.supabase import ABANDONED_SCAN_HEALTH
    # Sign-in: the users table could not be read (answered "try again", not
    # "no such account").
    from app.db.supabase import USER_LOOKUP_HEALTH

    from app.ai.ledger import LEDGER_HEALTH
    from app.ai.output_guard import OUTPUT_GUARD_HEALTH
    from app.security.decoys import DECOY_HEALTH
    from app.security.gates import GATE_HEALTH
    from app.pipeline.slots import SLOTS_HEALTH
    from app.security.ban_guard import FAIL2BAN_HEALTH
    # The ban store: calls Redis did not answer, and the answers this process gave instead (20 Dec 2026).
    from app.security.ban_store import STORE_HEALTH
    # Public lists of hostile networks (Spamhaus DROP): what is in use, and what was let through or refused.
    from app.security.net_lists import LISTS_HEALTH
    from app.security.visitor_token import VISITOR_TOKEN_HEALTH
    from app.security.turnstile import TURNSTILE_HEALTH
    from app.security.form_trap import FORM_TRAP_HEALTH
    from app.security.mfa import MFA_HEALTH
    from app.services.retention import RETENTION_HEALTH
    from app.security.behavior import BEHAVIOR_HEALTH
    from app.learning.outcomes import OUTCOMES_HEALTH
    # The daily learning's model calls: timed out, no answer, not JSON (each apart).
    from app.services.learning import LEARNING_HEALTH
    from app.security.token_version import TOKEN_VERSION_HEALTH
    from app.services.proactive import PROACTIVE_HEALTH
    # gen 3 plus Claude: the decisions asked, by word, and those the rules made instead (timeout, error, output, cap).
    from app.services.proactive_decider import DECIDER_HEALTH
    # Its numbers: the value cells' counts read and the cards counted; the visits' plans read and written.
    from app.services.proactive_value import VALUE_HEALTH
    from app.services.proactive_plan import PLAN_HEALTH
    # What follows the card: the yes answered at once, the channel taps, "I'll wait here", before-you-go.
    from app.pipeline.card_buttons import CARD_BUTTONS_HEALTH
    # Consultants online outside the team's hours, read for the time promises: reads, online, unknown (#3932).
    from app.services.closing import TEAM_PRESENCE_HEALTH
    # Offers to send (ADR-6b): marks saved, and saves that failed (the agent saw "try again").
    from app.api.offers import OFFERS_HEALTH
    # /chat for a conversation of another visitor, refused (CodeRabbit #270); after the closing: kept, resent,
    # unsaved (#271).
    from app.api.chat import AFTER_CONTACT_HEALTH, CHAT_OWNER_HEALTH, POST_SALE_HEALTH
    # The widget's door: channel ids refused there, chats with no visitor id counted (20 Dec 2026); who may not
    # change the knowledge base.
    from app.security.channel_ids import CHAT_DOOR_HEALTH
    from app.api.kb import KB_GATE_HEALTH
    # The answers to the question after the contact that filled the lead, by path; those not recorded, and the
    # questions that could not be read (29 Nov 2026).
    from app.pipeline.after_contact import ANSWER_HEALTH as AFTER_CONTACT_ANSWER_HEALTH
    from app.services.note_bandit import NOTE_BANDIT_HEALTH
    from app.pipeline.operator_contact import OPERATOR_CONTACT_HEALTH
    # The shared Redis client, the conversation locks on it, and the heartbeat's presence writes.
    from app.infra.redis_client import REDIS_HEALTH
    from app.services.conversation_lock import LOCK_HEALTH
    from app.services.agent_presence import AGENT_PRESENCE_HEALTH
    # How each CRM id got there, who may act on a lead, the morning QA sample.
    from app.db.supabase import CRM_SOURCE_HEALTH
    from app.services.lead_access import LEAD_ACCESS_HEALTH
    from app.services.qa_sample import QA_HEALTH
    from app.services.crm import CRM_LOOKUP_HEALTH
    # The search box: the route part, the message search, its limit, the recent chats.
    from app.services.chat_search import SEARCH_HEALTH
    from app.services.recent_chats import RECENT_HEALTH
    # "On the site now": tokens handed out, hellos sent or refused, taps honoured or not.
    from app.services.live_visitors import LIVE_HEALTH
    # Agents' own bots there: keys made, revoked or refused, hellos and answers sent, refused or lost.
    from app.services.live_bot import BOT_HEALTH
    # The owner's agent-first test: who waited for an agent, who was greeted first, what Redis missed.
    from app.services import agent_first_test
    # The owner's contact test: the card answers on each side (the field at once, or the choice first).
    from app.services import contact_field_test
    # The yes-step test on the Kayak card: the card answers on each side, and the sides the test could not give.
    from app.services import yes_step_test
    # The visit registry: visits stored, lost, a table not there yet, the queue's length.
    from app.services.visit_registry import VISIT_HEALTH
    # Facebook Messenger: events taken, answered, kept without a reply, agents' messages sent or refused, and why.
    from app.services import messenger_channel
    # WhatsApp (the CRM's AI first reply): events answered, leads handed over, chats handed to people, reminders.
    from app.services import whatsapp_channel
    # Ticketing / CS: chats moved to support, requests e-mailed to customer service, e-mails that failed.
    from app.services import support_desk
    # The idle backstop: open chats closed because nobody will answer them (and why), reads and closes that failed.
    from app.services import idle_close
    # The marketing team's feed: reads, refused keys, events posted and posts they did not take.
    from app.services import marketing_feed

    # The six problems' counters (Nov 2026), in both answers under the same keys: an operator who asks for the
    # full payload while looking into a lock or the live list must not lose them.
    six_problems = {
        "redis": dict(REDIS_HEALTH),
        "locks": dict(LOCK_HEALTH),
        "agent_presence": dict(AGENT_PRESENCE_HEALTH),
        "crm_source": dict(CRM_SOURCE_HEALTH),
        "lead_access": dict(LEAD_ACCESS_HEALTH),
        "qa_sample": dict(QA_HEALTH),
        "crm_lookup": dict(CRM_LOOKUP_HEALTH),
        "search": {**SEARCH_HEALTH, "recent": dict(RECENT_HEALTH)},
        "live": dict(LIVE_HEALTH),
        "live_bot": dict(BOT_HEALTH),
        "agent_first_test": agent_first_test.health(),
        "contact_field_test": contact_field_test.health(),
        "yes_step_test": yes_step_test.health(),
        "visit_registry": dict(VISIT_HEALTH),
        "messenger": messenger_channel.health(),
        "whatsapp": whatsapp_channel.health(),
        "support_desk": support_desk.health(),
        "idle_close": idle_close.health(),
        "marketing": marketing_feed.health(),
    }

    if not full:
        return {
            "status": "ok",
            "flags": dict(FLAGS_HEALTH),
            "client_ip": dict(CLIENT_IP_HEALTH),
            "cost": dict(LEDGER_HEALTH),
        # A/B exposures (app/ab/exposure.py): every exposure not written is counted here, never silent.
        "ab_exposures": _ab_exposure_health(),
            "decoys": dict(DECOY_HEALTH),
            "role_gates": dict(GATE_HEALTH),
            "output_guard": dict(OUTPUT_GUARD_HEALTH),
            "slots": dict(SLOTS_HEALTH),
            "fail2ban": {**FAIL2BAN_HEALTH, "store": dict(STORE_HEALTH), "net_lists": dict(LISTS_HEALTH)},
            "visitor_token": dict(VISITOR_TOKEN_HEALTH),
            "turnstile": dict(TURNSTILE_HEALTH),
            "form_trap": dict(FORM_TRAP_HEALTH),
            "mfa": dict(MFA_HEALTH),
            "retention": dict(RETENTION_HEALTH),
            "behavior": dict(BEHAVIOR_HEALTH),
            "learning_outcomes": dict(OUTCOMES_HEALTH),
            "learning": dict(LEARNING_HEALTH),
            "queue_alert": dict(QUEUE_ALERT_HEALTH),
            "token_version": dict(TOKEN_VERSION_HEALTH),
            "scheduler": scheduler,
            "supervisor_columns": supervisor_columns,
            "lead_writes": dict(LEAD_WRITE_HEALTH),
            "proactive": dict(PROACTIVE_HEALTH),
            "proactive_decider": dict(DECIDER_HEALTH),
            "proactive_value": dict(VALUE_HEALTH),
            "proactive_plan": dict(PLAN_HEALTH),
            "card_buttons": dict(CARD_BUTTONS_HEALTH),
            "team_presence": dict(TEAM_PRESENCE_HEALTH),
            "offers": dict(OFFERS_HEALTH),
            "chat_owner": dict(CHAT_OWNER_HEALTH),
            "chat_door": dict(CHAT_DOOR_HEALTH),
            "kb_gate": dict(KB_GATE_HEALTH),
            "post_sale": dict(POST_SALE_HEALTH),
            "after_contact": dict(AFTER_CONTACT_HEALTH),
            "after_contact_answers": dict(AFTER_CONTACT_ANSWER_HEALTH),
            "note_bandit": dict(NOTE_BANDIT_HEALTH),
            "operator_contacts": dict(OPERATOR_CONTACT_HEALTH),
            **six_problems,
            "ai_fallback": dict(AI_FALLBACK_HEALTH),
            "handoffs_expired": dict(HANDOFF_HEALTH),
            "claims": dict(CLAIM_HEALTH),
            "contact_hold": dict(CONTACT_HOLD_HEALTH),
            "claim_gate": dict(CLAIM_GATE_HEALTH),
            "sso": dict(SSO_HEALTH),
            "logs": log_health_snapshot(),
            "blind_take": dict(BLIND_HEALTH),
            "sticky": dict(STICKY_HEALTH),
            "needs_agent": dict(QUEUE_HEALTH),
            "generation_fallbacks": dict(GENERATION_HEALTH),
            "crm_pushes": dict(CRM_PUSH_HEALTH),
        "crm_leads_api": dict(CRM_LEADS_API_HEALTH),
            "crm_leads_api": dict(CRM_LEADS_API_HEALTH),
            "db": db_health_snapshot(),
            "dashboard_cache": {
                **DASHBOARD_CACHE_HEALTH,
                # When any of these reaches 10,000 we are truncating (oldest first).
                "rows": {k: len(_DASH_RAW[k]) for k in ("convos", "leads", "runs")},
            },
            "background": dict(BG_HEALTH),
            "db_alert": {"over_streak": _DB_ALERT["over_streak"], "episode_open": _DB_ALERT["episode_open"]},
            "heartbeat": heartbeat_health_snapshot(),
            "deadline_skips": dict(DEADLINE_HEALTH),
            "sse": {"subscribers": _sse.subscriber_count()},
            "presence_gate": dict(PRESENCE_GATE_HEALTH),
            "phantom_turns": dict(PIPELINE_HEALTH),
            "reply_trace": pipeline_run_status(),
            "owner_dashboard": dict(OWNER_DASHBOARD_HEALTH),
            "leads_universe": dict(LEADS_UNIVERSE_HEALTH),
            "to_read": dict(TO_READ_HEALTH),
            "team_now": dict(TEAM_NOW_HEALTH),
            "tasks": dict(TASKS_HEALTH),
            "kb_search": dict(QDRANT_HEALTH),
            "presence_ticks": dict(PRESENCE_HEALTH),
            "abandoned_scan": dict(ABANDONED_SCAN_HEALTH),
            "user_lookup": dict(USER_LOOKUP_HEALTH),
        }

    # Check Supabase connectivity
    db_ok = await check_connection()

    # Queue visibility — DB-backed, so only in the full (debug) payload; the
    # lightweight payload keeps to in-memory counters (UptimeRobot pings it).
    from app.db import supabase as _db
    _queue_stats = await _db.get_queue_stats()
    _load = await _db.get_operator_load(settings.queue_presence_window_seconds)
    _thr = settings.operator_load_threshold
    _load["over_threshold"] = sum(
        1 for v in _load["per_agent"].values() if v["active"] > _thr
    )

    # Check service configuration (don't make live calls)
    claude_ok = bool(settings.anthropic_api_key)
    qdrant_configured = bool(settings.qdrant_url)
    redis_configured = bool(settings.redis_url)

    services = {
        "supabase": "connected" if db_ok else "disconnected",
        "claude": "configured" if claude_ok else "missing_key",
        "qdrant": "configured" if qdrant_configured else "disabled",
        "redis": "configured" if redis_configured else "disabled",
    }

    # Determine overall status
    if not db_ok:
        status = "critical"
    elif not claude_ok:
        status = "degraded"
    else:
        status = "healthy"

    return {
        "status": status,
        "version": "1.0.0",
        "services": services,
        **six_problems,
        "flags": dict(FLAGS_HEALTH),
        "client_ip": dict(CLIENT_IP_HEALTH),
        "cost": dict(LEDGER_HEALTH),
        # A/B exposures (app/ab/exposure.py): every exposure not written is counted here, never silent.
        "ab_exposures": _ab_exposure_health(),
        "decoys": dict(DECOY_HEALTH),
        "role_gates": dict(GATE_HEALTH),
        "output_guard": dict(OUTPUT_GUARD_HEALTH),
        "slots": dict(SLOTS_HEALTH),
        "fail2ban": {**FAIL2BAN_HEALTH, "store": dict(STORE_HEALTH), "net_lists": dict(LISTS_HEALTH)},
        "visitor_token": dict(VISITOR_TOKEN_HEALTH),
        "turnstile": dict(TURNSTILE_HEALTH),
        "form_trap": dict(FORM_TRAP_HEALTH),
        "mfa": dict(MFA_HEALTH),
        "retention": dict(RETENTION_HEALTH),
        "behavior": dict(BEHAVIOR_HEALTH),
        "learning_outcomes": dict(OUTCOMES_HEALTH),
        "learning": dict(LEARNING_HEALTH),
        "queue_alert": dict(QUEUE_ALERT_HEALTH),
        "token_version": dict(TOKEN_VERSION_HEALTH),
        "scheduler": scheduler,
        "supervisor_columns": supervisor_columns,
        "lead_writes": dict(LEAD_WRITE_HEALTH),
        "proactive": dict(PROACTIVE_HEALTH),
        "proactive_decider": dict(DECIDER_HEALTH),
        "proactive_value": dict(VALUE_HEALTH),
        "proactive_plan": dict(PLAN_HEALTH),
        "card_buttons": dict(CARD_BUTTONS_HEALTH),
        "team_presence": dict(TEAM_PRESENCE_HEALTH),
        "offers": dict(OFFERS_HEALTH),
        "chat_owner": dict(CHAT_OWNER_HEALTH),
        "chat_door": dict(CHAT_DOOR_HEALTH),
        "kb_gate": dict(KB_GATE_HEALTH),
        "post_sale": dict(POST_SALE_HEALTH),
        "after_contact_answers": dict(AFTER_CONTACT_ANSWER_HEALTH),
        "note_bandit": dict(NOTE_BANDIT_HEALTH),
        "operator_contacts": dict(OPERATOR_CONTACT_HEALTH),
        "ai_fallback": dict(AI_FALLBACK_HEALTH),
        "handoffs_expired": dict(HANDOFF_HEALTH),
        "claims": dict(CLAIM_HEALTH),
        "contact_hold": dict(CONTACT_HOLD_HEALTH),
        "claim_gate": dict(CLAIM_GATE_HEALTH),
        "sso": dict(SSO_HEALTH),
        "logs": log_health_snapshot(),
        "blind_take": dict(BLIND_HEALTH),
        "sticky": dict(STICKY_HEALTH),
        "needs_agent": dict(QUEUE_HEALTH),
        "queue": _queue_stats,
        "operator_load": _load,
        "generation_fallbacks": dict(GENERATION_HEALTH),
        "crm_pushes": dict(CRM_PUSH_HEALTH),
        "crm_leads_api": dict(CRM_LEADS_API_HEALTH),
        "db": db_health_snapshot(),
        "dashboard_cache": {
            **DASHBOARD_CACHE_HEALTH,
            # When any of these reaches 10,000 we are truncating (oldest first).
            "rows": {k: len(_DASH_RAW[k]) for k in ("convos", "leads", "runs")},
        },
        "background": dict(BG_HEALTH),
        "db_alert": {"over_streak": _DB_ALERT["over_streak"], "episode_open": _DB_ALERT["episode_open"]},
        "heartbeat": heartbeat_health_snapshot(),
        "deadline_skips": dict(DEADLINE_HEALTH),
        "sse": {"subscribers": _sse.subscriber_count()},
        "presence_gate": dict(PRESENCE_GATE_HEALTH),
        "phantom_turns": dict(PIPELINE_HEALTH),
        "reply_trace": pipeline_run_status(),
        "owner_dashboard": dict(OWNER_DASHBOARD_HEALTH),
        "leads_universe": dict(LEADS_UNIVERSE_HEALTH),
        "to_read": dict(TO_READ_HEALTH),
        "team_now": dict(TEAM_NOW_HEALTH),
        "tasks": dict(TASKS_HEALTH),
        "kb_search": dict(QDRANT_HEALTH),
        "presence_ticks": dict(PRESENCE_HEALTH),
        "abandoned_scan": dict(ABANDONED_SCAN_HEALTH),
        "user_lookup": dict(USER_LOOKUP_HEALTH),
    }
