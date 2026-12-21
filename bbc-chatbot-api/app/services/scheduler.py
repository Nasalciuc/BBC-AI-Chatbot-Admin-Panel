"""Internal heartbeat — replaces reliance on GitHub Actions cadence.

GitHub throttles scheduled workflows on low-activity repos: our
'*/5 * * * *' ran every 1-2 HOURS in reality (measured 12 Jun).
Consequences: abandoned conversations closed at 36-108 min instead of
~35, and — worse — the #101 agent-response sweep (the 8-minute
deadline's proactive half) released silently-waiting clients only when
GitHub felt like it. The app now beats its own drum; Actions stays on
as best-effort redundancy (jobs are idempotent). See ADR-10.

Safe under the single-worker invariant (ADR-5): one process, one
scheduler, no distributed coordination. If the app ever scales out,
this migrates together with SSE/rate-limit, not separately.
"""

import asyncio
import logging
import random
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable

logger = logging.getLogger(__name__)

# Canary: readable heartbeat per job (exposed via /health).
last_runs: dict[str, dict] = {}

# A result that says "nothing happened" is not a log line. On 9 Nov,
# agent_sweep wrote `swept=0` twice every 15 s and abandoned_crm printed 200
# conversation ids every 5 minutes, while the error that mattered sat among
# them. A job writes INFO on its first run after a start, whenever its result
# says it did something, and on the first quiet run after that (so a recovery
# is visible); the quiet runs in between are DEBUG. last_runs keeps every
# result either way. A job without a rule here is always written.
_QUIET_WHEN: dict[str, Callable[[dict], bool]] = {
    "agent_sweep": lambda r: not r.get("swept"),
    "queue_stall_alert": lambda r: r.get("state") == "ok",
    "db_saturation_alert": lambda r: r.get("state") == "ok",
    "stale_ready": lambda r: not r.get("reset"),
    "stale_presence": lambda r: not r.get("closed"),
    "attention_emails": lambda r: not r.get("sent"),
    "departure_tasks": lambda r: not r.get("created"),
    "qa_sample": lambda r: r.get("state") in ("off", "not_yet", "done"),
    "visit_registry": lambda r: r.get("state") == "empty",
    "messenger_recover": lambda r: r.get("state") in ("off", "empty", "busy"),
    "crm_chat_api_check": lambda r: r.get("state") in ("ok", "not_configured"),
    "marketing_webhook": lambda r: r.get("state") in ("off", "empty", "busy"),
    "support_sweep": lambda r: r.get("state") == "off" or (r.get("state") == "ran" and not r.get("sent")),
}
_was_quiet: dict[str, Any] = {}

# What abandoned_crm reports per conversation that is NOT work left undone.
_SWEEP_DONE = frozenset({"already_done", "success", "closed_existing_crm", "skipped"})


def _loggable(job_name: str, result: Any) -> Any:
    """The result as the log line shows it: a sweep's per-conversation list
    becomes counts per status plus the ids still not done (first 10)."""
    if not isinstance(result, dict) or not isinstance(result.get("results"), list):
        return result
    rows = [r for r in result["results"] if isinstance(r, dict)]
    out = {k: v for k, v in result.items() if k != "results"}
    out["by_status"] = dict(Counter(str(r.get("status", "?")) for r in rows))
    not_done = [str(r.get("id", ""))[:8] for r in rows if r.get("status") not in _SWEEP_DONE]
    if not_done:
        out["not_done"] = not_done[:10]
    return out


def _is_quiet(job_name: str, shown: Any) -> bool:
    """True when this run is not worth a line (see _QUIET_WHEN)."""
    if job_name == "abandoned_crm" and isinstance(shown, dict):
        # Quiet when nothing was pushed and the conversations still not done
        # are the same ones as last time (a refusal repeats every tick).
        state = tuple(shown.get("not_done") or ())
        quiet = not shown.get("success") and _was_quiet.get(job_name) == state
        _was_quiet[job_name] = state
        return quiet
    rule = _QUIET_WHEN.get(job_name)
    if rule is None or not isinstance(shown, dict):
        return False
    try:
        now_quiet = bool(rule(shown))
    except Exception as e:  # noqa: silent — the run is then written in full, which is the safe side
        logger.debug(f"[scheduler:internal] quiet rule for {job_name} failed: {type(e).__name__}")
        now_quiet = False
    quiet = now_quiet and _was_quiet.get(job_name) is True
    _was_quiet[job_name] = now_quiet
    return quiet

_locks: dict[str, asyncio.Lock] = {}


def job_lock(job_name: str) -> asyncio.Lock:
    """The one lock a job runs under, shared by the internal loop and any
    manual HTTP trigger of the same job, so the two can never overlap
    inside this process (ADR-5: there is only one process)."""
    return _locks.setdefault(job_name, asyncio.Lock())


def get_scheduler_health() -> dict[str, dict[str, Any]]:
    """Per-job last_run_at and seconds_ago for /health canary."""
    now = datetime.now(timezone.utc)
    out: dict[str, dict[str, Any]] = {}
    for job, v in last_runs.items():
        raw_at = v.get("at", "")
        try:
            at = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
            seconds_ago = int((now - at).total_seconds())
        except (ValueError, TypeError):
            seconds_ago = None
        out[job] = {"last_run_at": raw_at, "seconds_ago": seconds_ago}
    return out


async def _run_forever(job_name: str, job_fn, interval_seconds: int):
    # G5: small start jitter so Railway restarts don't sync with Actions
    await asyncio.sleep(random.uniform(5, 15))
    lock = job_lock(job_name)
    while True:
        try:
            # G2: no internal overlap. A manual HTTP run of the same job
            # takes this same lock (cron.py), so it waits instead of racing.
            async with lock:
                result = await job_fn()
            last_runs[job_name] = {
                "at": datetime.now(timezone.utc).isoformat(),
                "result": result,
            }
            shown = _loggable(job_name, result)
            logger.log(
                logging.DEBUG if _is_quiet(job_name, shown) else logging.INFO,
                f"[scheduler:internal] {job_name}: {shown}",
            )
        except Exception as e:
            # G1: a job crash must never kill the loop — and never be
            # silent (the RC6 lesson, learned four times this month)
            logger.error(
                f"[scheduler:internal] {job_name} failed: {e}",
                exc_info=True,
            )
        await asyncio.sleep(interval_seconds)


def start(app_state, settings) -> list[asyncio.Task]:
    """Called from startup. Returns tasks so shutdown can cancel them."""
    from app.services.departure import run_departure_tasks
    from app.services.ip_selftest import run_ip_selftest
    from app.services.qa_sample import run_qa_sample
    from app.services.learning import run_learning_tick
    from app.services.visit_registry import run_visit_registry
    from app.services.messenger_channel import run_messenger_recover
    from app.services.messenger_follow_up import run_messenger_follow_up
    from app.services.support_desk import run_support_sweep
    from app.services.idle_close import run_close_idle_chats
    from app.services.crm_leads_api import check_key as run_crm_chat_api_check
    from app.services.marketing_feed import run_marketing_webhook
    from app.api.cron import (
        run_abandoned_crm,
        run_agent_sweep,
        run_attention_emails,
        run_cleanup_stale_ready,
        run_close_stale_presence,
        run_crm_orphan_backstop,
        run_db_saturation_alert,
        run_queue_stall_alert,
    )

    # (name, fn, interval_override) — None = the shared default cadence.
    # The CRM backstop runs every 30 min: fast enough that a fresh failed
    # push retries within the client's attention window, slow enough that
    # 3 attempts spread over a real CRM outage instead of burning out in
    # minutes.
    jobs = [
        ("abandoned_crm", run_abandoned_crm, None),
        # One sweep for everyone. Interval from settings (15s): the heartbeat no
        # longer sweeps, so this is now the only thing that falls conversations
        # back — it must run reliably and not slower than a fraction of the 90s
        # first-response deadline.
        ("agent_sweep", run_agent_sweep, settings.agent_sweep_interval_seconds),
        ("db_saturation_alert", run_db_saturation_alert, 60),
        ("stale_ready", run_cleanup_stale_ready, None),
        ("stale_presence", run_close_stale_presence, None),
        ("attention_emails", run_attention_emails, None),
        ("crm_orphan_backstop", run_crm_orphan_backstop, 1800),
        # Every 60s: the two-minute stall must be noticed inside the client's
        # attention window, not on the shared cadence.
        ("queue_stall_alert", run_queue_stall_alert, 60),
        # Every 60s: a client who left with a contact becomes a task for the
        # free agent while they are still warm (off until DEPARTURE_TASKS_ENABLED).
        ("departure_tasks", run_departure_tasks, 60),
        # Every 5 min: once it is 07:00 in New York, yesterday's chats QA checks (app/services/qa_sample.py).
        ("qa_sample", run_qa_sample, 300),
        # Every 60s: the visits bbc-live ended go into site_visits (app/services/visit_registry.py).
        ("visit_registry", run_visit_registry, 60),
        # Every 60s: a Messenger message whose turn failed is answered once the gateway's tries are over
        # (app/services/messenger_channel.py; nothing while MESSENGER_CHANNEL is off).
        ("messenger_recover", run_messenger_recover, 60),
        # Every 60s: a sales chat on Messenger whose person went quiet with no contact is written to once more by
        # Skye (app/services/messenger_follow_up.py; MESSENGER_FOLLOW_UP: shadow by default, nothing is sent).
        ("messenger_follow_up", run_messenger_follow_up, 60),
        # Every 60s: Ticketing / CS chats owed their e-mail to customer service (ended, nobody took them, a send that
        # failed, the client writing again after it went: app/services/support_desk.py; nothing while SUPPORT_DESK
        # is off).
        ("support_sweep", run_support_sweep, 60),
        # Every 10 min: open chats nobody will answer leave All active (a WhatsApp chat the CRM has, a WhatsApp
        # thread over, a site or Messenger chat with no contact quiet a day: app/services/idle_close.py).
        ("close_idle_chats", run_close_idle_chats, 600),
        # At each start, then every 6 h: does the CRM take our chat API key? (crm_leads_api.check_key: no lead made)
        ("crm_chat_api_check", run_crm_chat_api_check, 21600),
        # Every 60s: the marketing team's new events, posted to their monitoring (app/services/marketing_feed.py;
        # nothing while MARKETING_WEBHOOK is off or its address and secret are not set).
        ("marketing_webhook", run_marketing_webhook, 60),
        # Hourly: does the edge let a client forge its IP? (ip_selftest)
        ("ip_selftest", run_ip_selftest, 3600),
        # Hourly tick; runs the daily learning once per day at LEARNING_HOUR_UTC.
        ("daily_learning", run_learning_tick, 3600),
    ]
    tasks = [
        asyncio.create_task(
            _run_forever(name, fn, interval or settings.scheduler_interval_seconds),
            name=f"scheduler_{name}",
        )
        for name, fn, interval in jobs
    ]
    logger.info(
        f"[scheduler:internal] started {len(tasks)} jobs @ "
        f"{settings.scheduler_interval_seconds}s"
    )
    return tasks
