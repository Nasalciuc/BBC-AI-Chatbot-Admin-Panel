"""FastAPI application — CORS, middleware, router includes."""

import logging

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from config.settings import settings
from app.api.chat import router as chat_router
from app.api.health import router as health_router
from app.api.conversations import router as conversations_router
from app.api.leads import router as leads_router
from app.api.crm_lead import router as crm_lead_router
from app.api.kb import router as kb_router
from app.api.dashboard import router as dashboard_router
from app.api.users import router as users_router
from app.api.teams import router as teams_router
from app.api.agent import router as agent_router
from app.api.integration import router as integration_router
from app.api.marketing import router as marketing_router
from app.api.tasks import router as tasks_router
from app.api.offers import router as offers_router
from app.api.qa import router as qa_router
from app.api.search import router as search_router
from app.api.live import router as live_router
from app.api.notifications import router as notifications_router
from app.api.lessons import router as lessons_router
from app.api.auth_routes import router as auth_router
from app.api.cron import router as cron_router
from app.api.canary import router as canary_router
from app.api.security_bans import router as security_bans_router
from app.api.experiments import router as experiments_router
from app.api.live_bot import router as live_bot_router
from app.api.channels import router as channels_router
from app.security.auth import get_current_user
from app.security.channel_ids import refuse_channel_ids
from app.security.request_logger import RequestLoggerMiddleware
from app.security.ban_guard import BanGuardMiddleware

# ── Logging ───────────────────────────────────────────────────
# One JSON line per event on Railway (real level, traceback inside, request
# id), the old text line anywhere else — app/log_setup.py. httpx stays at
# WARNING (its INFO line is every Supabase URL, PII included).
from app.log_setup import configure_logging

configure_logging(debug=settings.debug)

logger = logging.getLogger(__name__)

# ── App ───────────────────────────────────────────────────────
app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    docs_url="/docs" if settings.debug else None,
    redoc_url="/redoc" if settings.debug else None,
    openapi_url="/openapi.json" if settings.debug else None,
)

# ── CORS ──────────────────────────────────────────────────────
# settings.cors_origins: parsed from CORS_ORIGINS env + REQUIRED_CORS_ORIGINS merge
origins = settings.cors_origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Request Logger ────────────────────────────────────────────
app.add_middleware(RequestLoggerMiddleware)

# ── fail2ban (PR-11) ──────────────────────────────────────────
# Added LAST so it wraps everything (Starlette applies middleware outermost-
# last). Pure ASGI — it must see a request before any router or the logger.
app.add_middleware(BanGuardMiddleware)

# ── Routers ───────────────────────────────────────────────────
# Health: PUBLIC (no auth — Railway healthcheck needs it)
app.include_router(health_router, tags=["health"])

# Canary content: PUBLIC decoys (/.env, /api/admin/export). Included before the
# admin routers so /api/admin/export resolves here, not to a 404 that an admin
# route might later shadow.
app.include_router(canary_router, tags=["canary"])

# Chat: PUBLIC (customer widget — no auth)
# The widget's routes never take a WhatsApp or Messenger visitor id (app/security/channel_ids.py).
app.include_router(chat_router, prefix="/api", tags=["chat"], dependencies=[Depends(refuse_channel_ids)])

# Cron: PUBLIC with CRON_SECRET header (not JWT)
app.include_router(cron_router, prefix="/api", tags=["cron"])

# An agent's own bot in "On the site now": PUBLIC with the agent's bot key as a bearer (the bot calls it, not a
# panel session). Before the admin routers: /api/live/bot/* is never a panel route.
app.include_router(live_bot_router, prefix="/api", tags=["live-bot"])

# Other channels' gateways (Facebook Messenger: bbc-messenger): PUBLIC, each call signed by its gateway.
app.include_router(channels_router, prefix="/api", tags=["channels"])

# Auth: PUBLIC login, protected invite (auth dependency inside the route)
app.include_router(auth_router)

# Integration: PUBLIC by design — the caller is the CRM's BACKEND, not a
# panel user, and its auth is the CRM-signed token (same shared secret as
# /sso/crm-exchange). Read-only: it answers questions, it changes nothing.
app.include_router(integration_router, prefix="/api", tags=["integration"])
# The marketing team's campaign monitoring: PUBLIC by design too — its caller is their system, with its own key
# (MARKETING_API_KEY, X-API-Key). Read only; no answer carries a name, an e-mail or a phone (contracts/marketing.md).
app.include_router(marketing_router, prefix="/api", tags=["integration"])

# Admin: ALL PROTECTED by get_current_user (Basic + Bearer)
admin_deps = [Depends(get_current_user)]
app.include_router(conversations_router, prefix="/api", tags=["conversations"], dependencies=admin_deps)
app.include_router(leads_router,         prefix="/api", tags=["leads"],         dependencies=admin_deps)
app.include_router(crm_lead_router,      prefix="/api", tags=["crm-lead"],      dependencies=admin_deps)
app.include_router(kb_router,            prefix="/api", tags=["kb"],            dependencies=admin_deps)
app.include_router(dashboard_router,     prefix="/api", tags=["dashboard"],     dependencies=admin_deps)
app.include_router(users_router,         prefix="/api", tags=["users"],         dependencies=admin_deps)
app.include_router(teams_router,         prefix="/api", tags=["teams"],         dependencies=admin_deps)
app.include_router(agent_router,         prefix="/api", tags=["agent"],         dependencies=admin_deps)
app.include_router(tasks_router,         prefix="/api", tags=["tasks"],         dependencies=admin_deps)
app.include_router(offers_router,        prefix="/api", tags=["offers"],        dependencies=admin_deps)
app.include_router(qa_router,            prefix="/api", tags=["qa"],            dependencies=admin_deps)
app.include_router(search_router,        prefix="/api", tags=["search"],        dependencies=admin_deps)
app.include_router(live_router,          prefix="/api", tags=["live"],          dependencies=admin_deps)
app.include_router(notifications_router, prefix="/api", tags=["notifications"], dependencies=admin_deps)
app.include_router(lessons_router,       prefix="/api", tags=["lessons"],       dependencies=admin_deps)
app.include_router(security_bans_router, prefix="/api", tags=["security"],      dependencies=admin_deps)
app.include_router(experiments_router,   prefix="/api", tags=["experiments"],   dependencies=admin_deps)


# ── Startup / shutdown ────────────────────────────────────────
@app.on_event("startup")
async def startup() -> None:
    logger.info(f"{settings.app_name} starting — v1.0.0")
    logger.info(f"CORS origins: {settings.cors_origins}")
    logger.info(f"Claude Haiku: {settings.claude_haiku_model}")
    logger.info(f"Claude Sonnet: {settings.claude_sonnet_model}")
    logger.info(f"Qdrant: {'configured' if settings.qdrant_url else 'disabled'}")
    logger.info(f"Redis: {'configured' if settings.redis_url else 'disabled'}")
    logger.info(f"Budget: ${settings.daily_budget}/day, ${settings.per_conversation_budget}/conv")
    if not settings.ops_alert_email:
        logger.warning("ops alerts fall back to super@ — set OPS_ALERT_EMAIL")

    # Runtime switches (app/flags.py): read once now so the first requests see
    # the database's values, then every 30 s in the background.
    # Bounded: a slow database must not hold the healthcheck; the refresher
    # retries in the background either way.
    import asyncio

    from app import flags as runtime_flags

    try:
        await asyncio.wait_for(runtime_flags.refresh(), timeout=5)
    except asyncio.TimeoutError as e:
        logger.warning(f"[flags] first read took over 5 s ({type(e).__name__}) — continuing on env/defaults")
    app.state.flags_task = runtime_flags.start_refresher()

    # KB search by meaning filters on `tunnel`, and Qdrant refuses that filter
    # without a keyword index (every search was a 400 until 16 Nov 2026). In
    # the background: a slow Qdrant must not hold the healthcheck, and the
    # answer is in /health (kb_search.tunnel_index).
    from app.db import qdrant

    app.state.qdrant_index_task = asyncio.create_task(qdrant.ensure_tunnel_index(), name="qdrant_tunnel_index")

    # AI cost ledger: drain the record queue into ai_calls in the background.
    from app.ai import ledger

    app.state.ledger_task = ledger.start_flusher()
    # A/B exposures: queued on the request path, written in batches here (app/ab/exposure.py).
    from app.ab import exposure as ab_exposure

    app.state.ab_exposure_task = ab_exposure.start_flusher()
    # Bounded like the flags' first read: a slow database must not hold startup.
    await ledger.seed_budget_bounded()

    if settings.internal_scheduler_enabled:
        from app.services.scheduler import start as start_scheduler

        app.state.scheduler_tasks = start_scheduler(app.state, settings)
    else:
        app.state.scheduler_tasks = []

    # Repeated log lines held back by the grouping come out as one summary
    # line when their window closes (app/log_setup.py).
    from app.log_setup import run_flush_forever

    app.state.log_flush_task = asyncio.create_task(run_flush_forever(), name="log_flush")

    # Public lists of hostile networks (Spamhaus DROP): read from Redis or downloaded a minute after the start, then
    # once a day; never on a request (app/security/net_lists.py).
    from app.security import net_lists

    app.state.net_lists_task = net_lists.start_refresher()


# How long a shutdown waits for the Messenger recovery to stop before the answers its process holds are written.
RECOVER_STOP_S = 5.0


async def _stop_messenger_recover() -> None:
    """The scheduler's Messenger recovery (scheduler_messenger_recover) stopped and waited for, RECOVER_STOP_S at most:
    a turn of it still on its way could hold an answer Redis refused after the held ones are written (write_held), and
    that one would go with the process. A turn stops at once, its rows' inserts on their way included (each row's save
    goes on by itself, messenger_channel.save_in_order, and a row stored after the turn stopped joins no answer). Not
    stopped in time, it is in some wait that outlasts a cancel, and stops after it: a turn cancelled never reaches its
    answer's keeping, so it holds none after the flush (its event's claim runs out, and the next process answers it).
    Logged."""
    import asyncio

    task = next((t for t in getattr(app.state, "scheduler_tasks", []) if t.get_name() == "scheduler_messenger_recover"),
                None)
    if task is None or task.done():
        return
    task.cancel()
    _, pending = await asyncio.wait({task}, timeout=RECOVER_STOP_S)
    if pending:
        logger.warning(f"[messenger] shutdown: the recovery not stopped within {RECOVER_STOP_S:.0f} s (a wait that "
                       f"outlasts a cancel): it stops after it, holding no answer")


@app.on_event("shutdown")
async def shutdown() -> None:
    # First, while the database and Redis still answer: the Messenger messages on their way get a few seconds to go
    # out, and each agent whose message did not is told so in the chat (app.services.messenger_channel).
    from app.services import messenger_channel

    await messenger_channel.drain_all()
    # Then the recovery stopped (a few seconds at most), so no turn of it holds an answer after the flush below; and
    # the event answers Redis did not take as their turn ended written now, so the next process never answers them a
    # second time.
    await _stop_messenger_recover()
    await messenger_channel.write_held()
    flags_task = getattr(app.state, "flags_task", None)
    if flags_task is not None:
        flags_task.cancel()
    ledger_task = getattr(app.state, "ledger_task", None)
    if ledger_task is not None:
        # The final flush runs inside the task's CancelledError handler: wait
        # for it, or the loop closes first and the last ~2 s of ai_calls rows
        # are lost on every deploy. A batch already mid-insert when the
        # cancel lands is not retried (its thread may still write it).
        import asyncio

        ledger_task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(ledger_task, return_exceptions=True), timeout=5)
        except asyncio.TimeoutError as e:
            logger.warning(
                f"[ledger] final flush did not finish within 5 s; queued ai_calls rows may be lost: {type(e).__name__}"
            )
    ab_task = getattr(app.state, "ab_exposure_task", None)
    if ab_task is not None:
        # Like the ledger: the last exposures are written inside the task's CancelledError handler.
        import asyncio

        ab_task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(ab_task, return_exceptions=True), timeout=5)
        except asyncio.TimeoutError as e:
            logger.warning(f"[ab] final exposure flush did not finish within 5 s: {type(e).__name__}")
    for task in getattr(app.state, "scheduler_tasks", []):
        task.cancel()
    qdrant_index_task = getattr(app.state, "qdrant_index_task", None)
    if qdrant_index_task is not None:
        qdrant_index_task.cancel()
    log_flush_task = getattr(app.state, "log_flush_task", None)
    if log_flush_task is not None:
        log_flush_task.cancel()
    net_lists_task = getattr(app.state, "net_lists_task", None)
    if net_lists_task is not None:
        net_lists_task.cancel()
    # The counts held back so far are written before the process goes, or a
    # deploy would erase them.
    from app.log_setup import CAP, GROUPING

    GROUPING.flush(force=True)
    CAP.flush()
