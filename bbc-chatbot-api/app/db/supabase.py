"""Supabase DB client — all queries for BBC Chatbot.
Client: supabase-py (HTTP). NO asyncpg. NO SQLAlchemy.
"""
import asyncio
import contextvars
import logging
import re
import statistics
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import httpx
from postgrest import SyncPostgrestClient
from postgrest.utils import SyncClient as _PostgrestSession
from supabase import create_client, Client
from supabase.lib.client_options import ClientOptions
from config.settings import settings

logger = logging.getLogger(__name__)


def list_count_mode() -> str:
    """The count the paged lists ask PostgREST for (PR-14).

    "exact" (today) runs a full COUNT(*) on every page of the panel's lists.
    LIST_COUNT_ESTIMATED on → "estimated": PostgREST counts exactly while the
    result is small and switches to the planner's estimate above its
    threshold (db-max-rows), so a big table costs one plan, not one scan.
    The badge on a long list may then read "about N"; nothing else changes."""
    from app.flags import flag
    return "estimated" if flag("LIST_COUNT_ESTIMATED", False) else "exact"

_client: Optional[Client] = None

# Dedicated thread pool for sync supabase-py calls (D-01). Size from settings
# (db_executor_workers) so capacity is a variable, not a deploy.
_executor = ThreadPoolExecutor(max_workers=settings.db_executor_workers)

# ── DB telemetry (1 Sep 2026) ────────────────────────────────────────────
# We hunted "network flakiness" for two weeks because nothing measured the
# executor. Every DB call passes through _run_sync, so this is the one place
# that sees saturation coming. Per-instance, like CRM_PUSH_HEALTH.
from collections import deque as _deque

DB_HEALTH: dict = {
    "in_flight": 0,          # threads busy right now
    "peak_in_flight": 0,     # max since last /health alert evaluation
    "calls": 0,
    "errors": 0,
    "disconnects": 0,        # errors matching _DISCONNECT_MARKERS
    "retries_ok": 0,
    "retries_failed": 0,
    "latency_ms": _deque(maxlen=1000),
    "by_label": {},          # label -> {"calls": n, "errors": n}
    "slow_by_label": {},     # label -> count of calls over 1000ms since boot
}

# One warning line per label per 10s. During an incident a line per slow
# call would bury everything else that still needs to be read.
_SLOW_LOG: dict[str, dict] = {}
_SLOW_LOG_INTERVAL_S = 10.0


def _note_slow_call(label: str, ms: float, now: float) -> None:
    extra = ""
    elapsed = 0.0
    bucket = DB_HEALTH["slow_by_label"]
    bucket[label] = bucket.get(label, 0) + 1
    state = _SLOW_LOG.get(label)
    if state is None:
        state = {"last_at": 0.0, "suppressed": 0, "worst_ms": 0.0}
        _SLOW_LOG[label] = state
    elapsed = now - state["last_at"]
    if state["last_at"] == 0.0 or elapsed >= _SLOW_LOG_INTERVAL_S:
        if state["suppressed"]:
            extra = (
                f" (+{state['suppressed']} more in 10s, "
                f"worst {state['worst_ms']:.0f}ms)"
            )
        logger.warning(f"[db-slow] {label} {ms:.0f}ms{extra}")
        state["last_at"] = now
        state["suppressed"] = 0
        state["worst_ms"] = ms
    else:
        state["suppressed"] += 1
        if ms > state["worst_ms"]:
            state["worst_ms"] = ms


def latency_window_stats(
    samples, window_seconds: float | None = None, *, slow_ms: float = 1000.0
) -> dict:
    """Percentiles over `(monotonic_ts, ms)` tuples. No window = whole buffer."""
    now = time.monotonic()
    ms: list[float] = []
    for v in samples:
        if not isinstance(v, tuple) or len(v) < 2:
            continue
        ts, val = v[0], v[1]
        if window_seconds is not None and ts < now - window_seconds:
            continue
        ms.append(float(val))
    n = len(ms)
    if n == 0:
        return {
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "max_ms": 0.0,
            "n": 0,
            "slow_count": 0,
        }
    lat = sorted(ms)

    def _pct(p: float) -> float:
        return round(lat[min(n - 1, int(n * p))], 1)

    return {
        "p50_ms": _pct(0.50),
        "p95_ms": _pct(0.95),
        "p99_ms": _pct(0.99),
        "max_ms": round(lat[-1], 1),
        "n": n,
        "slow_count": sum(1 for x in ms if x > slow_ms),
    }


def db_health_snapshot(window_seconds: float | None = None) -> dict:
    """Serializable view for /health: percentiles computed here, not stored."""
    stats = latency_window_stats(DB_HEALTH["latency_ms"], window_seconds)
    return {
        "in_flight": DB_HEALTH["in_flight"],
        "peak_in_flight": DB_HEALTH["peak_in_flight"],
        "workers": settings.db_executor_workers,
        "calls": DB_HEALTH["calls"],
        "errors": DB_HEALTH["errors"],
        "disconnects": DB_HEALTH["disconnects"],
        "retries_ok": DB_HEALTH["retries_ok"],
        "retries_failed": DB_HEALTH["retries_failed"],
        **stats,
        "by_label": {k: dict(v) for k, v in DB_HEALTH["by_label"].items()},
        "slow_by_label": dict(DB_HEALTH["slow_by_label"]),
    }


# Errors that mean "the pooled HTTP connection died under us", not "the
# query is wrong": Supabase's pooler closes idle keep-alive connections
# server-side; the next query on that socket raises RemoteProtocolError
# ("Server disconnected"). One retry on a fresh connection heals it —
# a second failure is a real outage and raises as before.
_DISCONNECT_MARKERS = (
    "Server disconnected",
    "RemoteProtocolError",
    "Connection reset",
    "ConnectionTerminated",
    # The dominant error in two weeks of Railway logs was NOT in this list.
    # ssl.SSLEOFError — "EOF occurred in violation of protocol" — is what the
    # client sees when Supabase's edge closes a keep-alive socket while the
    # thread that owned it was queued behind a saturated executor. It is the
    # same transient class as the four above, and it was reaching the panel
    # as a 500 ("Couldn't load conversation") instead of being retried.
    "EOF occurred in violation of protocol",
    "SSLEOFError",
    "SSLError",
    "RemoteDisconnected",
)


def _is_disconnect(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}"
    return any(m in text for m in _DISCONNECT_MARKERS)


async def _run_sync(fn, idempotent: bool = True, *, label: str = "other"):
    """Run a sync supabase-py call on the thread pool to avoid blocking the loop.

    Retries ONCE when the pooled connection was dropped server-side. The old
    version also did `_client = None` here — that was theatre: `fn` is a
    lambda that captured the client BEFORE the call, so the retry hit the same
    object anyway, while the reset left the old client's socket pool orphaned
    (never closed). Under a burst of disconnects that was N orphaned pools.
    httpx already discards a dead socket and opens a fresh one on the next
    request from the same client — that is what actually made the retry work.

    idempotent=False (every INSERT site) disables the retry: a disconnect can
    land AFTER the server committed the write, and re-running an INSERT would
    duplicate the row. SELECT/UPDATE/DELETE re-run to the same end state.

    label: telemetry bucket for the handful of hot call sites (heartbeat, list,
    messages, typing, queue). Everything else is "other". Keyword-only so it
    can never be confused with `idempotent`."""
    loop = asyncio.get_event_loop()
    bucket = DB_HEALTH["by_label"].setdefault(label, {"calls": 0, "errors": 0})
    DB_HEALTH["calls"] += 1
    bucket["calls"] += 1
    DB_HEALTH["in_flight"] += 1
    if DB_HEALTH["in_flight"] > DB_HEALTH["peak_in_flight"]:
        DB_HEALTH["peak_in_flight"] = DB_HEALTH["in_flight"]
    t0 = time.monotonic()
    try:
        try:
            # The DB thread runs in a copy of this task's context, so a line
            # written inside fn carries the request id (app/log_setup.py).
            return await loop.run_in_executor(_executor, contextvars.copy_context().run, fn)
        except Exception as e:
            if not idempotent or not _is_disconnect(e):
                DB_HEALTH["errors"] += 1
                bucket["errors"] += 1
                raise
            DB_HEALTH["disconnects"] += 1
            logger.warning(
                f"[db-retry] dead connection ({type(e).__name__}: {e}) — retrying once "
                f"(label={label})",
                extra={"event": "db.retry", "label": label},
            )
            try:
                out = await loop.run_in_executor(_executor, contextvars.copy_context().run, fn)
                DB_HEALTH["retries_ok"] += 1
                return out
            except Exception:
                DB_HEALTH["retries_failed"] += 1
                DB_HEALTH["errors"] += 1
                bucket["errors"] += 1
                raise
    finally:
        DB_HEALTH["in_flight"] -= 1
        now = time.monotonic()
        ms = (now - t0) * 1000.0
        DB_HEALTH["latency_ms"].append((now, ms))
        if ms > 1000:
            _note_slow_call(label, ms, now)


class _PostgrestOverHttp1(SyncPostgrestClient):
    """PostgREST over HTTP/1.1: one request per connection, one thread per
    connection.

    postgrest-py 0.16.11 opens its session with http2=True, so every thread
    of _executor shared ONE HTTP/2 connection. httpcore 1.0.9's sync HTTP/2
    takes no lock between choosing a stream id and sending the headers, and
    when the server ends the connection (GOAWAY) every request it had already
    processed fails on our side. A write that landed then reads as an error:
    chat #3245 (4 Nov) — the Take's UPDATE returned the row to the edge at
    19:53:50.808, the API logged claim_lost at 19:53:51.074, and the operator
    who won was told a colleague had the chat. Same headers, base URL,
    timeout (10s) and redirects as before; only the protocol changes."""

    def create_session(self, base_url, headers, timeout, verify=True):
        return _PostgrestSession(
            base_url=base_url,
            headers=headers,
            timeout=timeout,
            verify=verify,
            follow_redirects=True,
            http2=False,
            # One connection per busy thread: keep as many alive as there
            # are workers, so a burst doesn't pay a new TLS handshake each.
            limits=httpx.Limits(
                max_connections=100,
                max_keepalive_connections=max(20, settings.db_executor_workers),
            ),
        )


def _postgrest_over_http1(rest_url, headers, schema, timeout=10, verify=True):
    return _PostgrestOverHttp1(
        rest_url, headers=headers, schema=schema, timeout=timeout, verify=verify
    )


def get_client() -> Client:
    global _client
    if _client is None:
        # PostgREST default read timeout is 120s (postgrest 0.16.11). A wedged
        # query must not hold a turn for two minutes — cap it at 10s (PR-9).
        _client = create_client(
            settings.supabase_url,
            settings.supabase_key,
            options=ClientOptions(postgrest_client_timeout=10),
        )
        # Every table() and rpc() goes through client.postgrest, which
        # supabase-py builds on first use (and again if it ever drops it):
        # built here, it is HTTP/1.1. test_db_transport pins that this holds.
        _client._init_postgrest_client = _postgrest_over_http1
    return _client


# ════════════════════════════════════════════════════════════════
# HEALTH CHECK
# ════════════════════════════════════════════════════════════════

async def check_connection() -> bool:
    """Check if Supabase is reachable."""
    try:
        db = get_client()
        await _run_sync(lambda: db.table("kb_categories").select("id").limit(1).execute())
        return True
    except Exception:
        return False


# ════════════════════════════════════════════════════════════════
# CONVERSATIONS — pipeline (existing + complete)
# ════════════════════════════════════════════════════════════════

# A conversation is OPEN while the client can still be answered: 'active',
# or 'needs_agent' — the same open chat, with the client waiting for a
# person (migration 052). Every read that means "open" includes both,
# never 'active' alone: a read that misses needs_agent loses exactly the
# client who asked for a human (the widget drops the chat on the next page,
# the abandoned sweep never pushes the lead, the queue can't list the row
# it counts). A few reads add one status of their own on purpose and keep
# their own list: get_handover_facts and leads_view's OPEN_STATUSES add
# 'waiting' (no status the CHECK allows, so it matches nothing),
# get_attention_email_candidates adds 'pending'.
OPEN_STATUSES: tuple[str, ...] = ("active", "needs_agent")
# A finished chat: closed by a person or a job, or completed (the client confirmed the summary, the lead went to the
# CRM and the chat closed itself). The panel's "Closed" lists and counts read both: with 'closed' alone the 418
# completed chats to 3 Dec 2026 were in no list at all (#4176, #4173 that day), the best ones of all.
CLOSED_STATUSES: tuple[str, ...] = ("closed", "completed")

async def _merge_conv_metadata(conv_id: str, incoming: Optional[dict]) -> None:
    """Merge incoming metadata into conversation (first-touch: don't overwrite existing keys)."""
    if not incoming:
        return
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("conversations").select("metadata").eq("id", conv_id).single().execute()
        )
        existing = (res.data or {}).get("metadata") or {}
        merged = {**existing}
        for k, v in incoming.items():
            if v is not None and k not in merged:
                merged[k] = v
        if merged != existing:
            await _run_sync(
                lambda: db.table("conversations").update({"metadata": merged}).eq("id", conv_id).execute()
            )
    except Exception as e:
        logger.warning(f"_merge_conv_metadata error: {e}")


async def get_or_create_conversation(
    conversation_id: Optional[str],
    tunnel: str,
    visitor: Any,
    visitor_id: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> Optional[dict]:
    """Return existing conversation or create a new one.

    Dual-path matching:
      Path A — conversation_id supplied & passes fingerprint check → return it.
      Path B — visitor_id supplied → find newest open conv for this visitor.
      Fallback — create new conversation.
    """
    try:
        db = get_client()

        # Defence-in-depth: reject non-UUID conversation_id early so the
        # Supabase query never sends an invalid value (avoids 22P02).
        if conversation_id is not None:
            import uuid as _uuid
            try:
                _uuid.UUID(conversation_id)
            except (ValueError, AttributeError, TypeError):
                logger.warning(
                    f"get_or_create_conversation: invalid conversation_id "
                    f"{conversation_id!r}, treating as new conversation"
                )
                conversation_id = None

        # ── Path A: conversation_id supplied ──────────────────────
        if conversation_id:
            res = await _run_sync(lambda: db.table("conversations").select("*").eq("id", conversation_id).single().execute())
            if res.data:
                existing = res.data

                req_email = (getattr(visitor, "email", None) or "").strip().lower()
                req_phone = (getattr(visitor, "phone", None) or "").strip()
                req_name = (getattr(visitor, "name", None) or "").strip()

                ex_email = (existing.get("visitor_email") or "").strip().lower()
                ex_phone = (existing.get("visitor_phone") or "").strip()
                ex_name = (existing.get("visitor_name") or "").strip()

                has_req_identity = bool(req_email or req_phone or req_name)
                has_ex_identity = bool(ex_email or ex_phone or ex_name)

                mismatch = False
                if req_email and ex_email and req_email != ex_email:
                    mismatch = True
                if req_phone and ex_phone and req_phone != ex_phone:
                    mismatch = True
                if not has_req_identity and has_ex_identity:
                    mismatch = True

                if not mismatch:
                    # Back-fill visitor_id if missing on existing row
                    if visitor_id and not existing.get("visitor_id"):
                        await _run_sync(
                            lambda: db.table("conversations")
                            .update({"visitor_id": visitor_id})
                            .eq("id", conversation_id)
                            .execute()
                        )
                    if metadata:
                        await _merge_conv_metadata(conversation_id, metadata)
                        ex_meta = existing.get("metadata") or {}
                        for k, v in metadata.items():
                            if v is not None and k not in ex_meta:
                                ex_meta[k] = v
                        existing["metadata"] = ex_meta
                    return existing

                logger.warning(
                    "get_or_create_conversation: rejected stale/mismatched conversation_id "
                    f"{conversation_id} (tunnel={tunnel})"
                )

        # ── Path B: visitor_id supplied — find open conv ──────────
        if visitor_id:
            res = await _run_sync(
                lambda: db.table("conversations")
                .select("*")
                .eq("visitor_id", visitor_id)
                .in_("status", list(OPEN_STATUSES))
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            if res.data:
                found = res.data[0]
                if metadata:
                    await _merge_conv_metadata(found["id"], metadata)
                    ex_meta = found.get("metadata") or {}
                    for k, v in metadata.items():
                        if v is not None and k not in ex_meta:
                            ex_meta[k] = v
                    found["metadata"] = ex_meta
                return found

        # ── Fallback: create new conversation ─────────────────────
        payload: dict = {"tunnel": tunnel, "mode": "ai", "status": "active"}
        if metadata:
            payload["metadata"] = metadata
        if visitor_id:
            payload["visitor_id"] = visitor_id
        if visitor and visitor.name:  payload["visitor_name"]  = visitor.name
        if visitor and visitor.email: payload["visitor_email"] = visitor.email
        if visitor and visitor.phone:
            from app.services.crm import format_phone_international
            from app.services.phone_country import known_country

            # The country chosen with the number places one typed the local way (CodeRabbit #270); one that
            # can't be placed is not written as an empty string.
            _phone = format_phone_international(visitor.phone, known_country(visitor.country_code))
            if _phone:
                payload["visitor_phone"] = _phone
        if visitor and visitor.country_code: payload["visitor_phone_country"] = visitor.country_code
        try:
            res = await _run_sync(lambda: db.table("conversations").insert(payload).execute(), idempotent=False)
            return res.data[0] if res.data else None
        except Exception as ins_err:
            # Twin /start lost the uq_conv_active_visitor race (029) —
            # the winner's row IS this visitor's conversation. Re-select.
            _msg = str(ins_err)
            if visitor_id and ("23505" in _msg or "uq_conv_active_visitor" in _msg):
                logger.info(
                    f"get_or_create_conversation: duplicate /start for visitor "
                    f"{visitor_id} — returning the winner's active conversation"
                )
                res = await _run_sync(
                    lambda: db.table("conversations")
                    .select("*")
                    .eq("visitor_id", visitor_id)
                    .in_("status", list(OPEN_STATUSES))
                    .order("created_at", desc=True)
                    .limit(1)
                    .execute()
                )
                if res.data:
                    return res.data[0]
            raise
    except Exception as e:
        logger.error(f"get_or_create_conversation error: {e}")
        return None


class StoredBefore(dict):
    """The row an earlier insert with the same id stored (add_message with message_id): found, nothing stored now."""


async def get_message(message_id: str) -> Optional[dict]:
    """One message by its id; None when there is none. Raises when it could not be read, so "not there" is never
    told from "not known" by a None (rule 7)."""
    db = get_client()
    res = await _run_sync(lambda: db.table("messages").select("*").eq("id", message_id).limit(1).execute(),
                          label="messages")
    return res.data[0] if res.data else None


def _stored(on_stored: Optional[Callable[[dict], None]], row: dict, conversation_id: str) -> None:
    """add_message's caller told the row is stored, never at the save's cost."""
    if on_stored is None:
        return
    try:
        on_stored(row)
    except Exception as e:
        logger.error(f"add_message: the caller's on_stored failed conv={conversation_id}: {type(e).__name__}: {e}")


async def _place_if_stored(landing: "asyncio.Future", on_stored: Callable[[dict], None], conversation_id: str) -> None:
    """add_message's caller cancelled while its insert was on its way: the database may store the row all the same.
    A chat's row with a place to take is saved by a piece of work no request's or turn's cancel reaches
    (conversation_service.add_message, messenger_channel.save_in_order), so this is that work itself stopped (its
    loop closing). Its answer is waited for once, and a row stored is given its place (on_stored) before the cancel
    goes on. No row for an answer, or a second cancel while it waits: nothing placed (an agent's message stays written
    down for the next process's minute; a turn's event is answered again)."""
    try:
        res = await asyncio.shield(landing)
    except Exception as e:
        logger.warning(f"add_message: a cancelled caller's insert not known stored conv={conversation_id}: "
                       f"{type(e).__name__}: {e}")
        res = None
    row = res.data[0] if res is not None and res.data else None
    if row:
        _stored(on_stored, row, conversation_id)


async def add_message(
    conversation_id: str,
    role: str,
    content: str,
    model_used: Optional[str] = None,
    cost: float = 0.0,
    *,
    message_id: Optional[str] = None,
    on_stored: Optional[Callable[[dict], None]] = None,
) -> Optional[dict]:
    """Insert a message. Never loses a message.

    `message_id`: the row's id, fixed by the caller from what the message is (a Messenger event and its part), so
    an insert made again finds the row an earlier one stored, its answer lost included: that row comes back as a
    StoredBefore, and nothing is stored twice. None back: not stored, or not known to be (it could not be read):
    the caller tries again later.

    `on_stored`: called with the row the moment it is known stored (or found stored before), before anything else
    is awaited here: a caller's place in an order (a chat's Messenger sends) follows the order rows were stored.
    Never raises into the save."""
    try:
        db = get_client()
        if role == "ai":
            # Output guard: strip any non-brand contact from a bot reply before
            # it is stored (PR-4). 'log' mode leaves the text unchanged. A guard
            # that breaks never costs the message (guard_failed counts it).
            from app.ai.output_guard import guard_ai_text, guard_failed
            try:
                content = await guard_ai_text(content, conversation_id=conversation_id)
            except Exception as guard_err:
                logger.error(f"add_message: output guard failed, reply kept conv={conversation_id}: {type(guard_err).__name__}")
                content = guard_failed(content, guard_err)
        payload: dict = {"conversation_id": conversation_id, "role": role, "content": content, "cost": cost}
        if model_used:
            payload["model_used"] = model_used
        if message_id:
            payload["id"] = message_id
        try:
            insert = _run_sync(lambda: db.table("messages").insert(payload).execute(), idempotent=False,
                               label="messages")
            if on_stored is None:
                res = await insert
            else:
                # A row with a place to take (a chat's Messenger order), saved by work no request's cancel reaches: one
                # that stops anyway (its loop closing) while its insert is on its way waits for the answer first, so a
                # row the database stored is placed before that work's hold on the order goes (never inserted again:
                # idempotent=False).
                landing = asyncio.ensure_future(insert)
                try:
                    res = await asyncio.shield(landing)
                except asyncio.CancelledError:
                    await _place_if_stored(landing, on_stored, conversation_id)
                    raise
        except Exception as e:
            # By the database's code only (23505 on the id, the table's one unique key): its text quotes the row.
            if not message_id or _error_code(e) != "23505":
                raise
            logger.info(f"add_message: message {message_id} stored before, conv={conversation_id} role={role} "
                        f"({_loggable_code(_error_code(e))})")
            before = await get_message(message_id)
            if before is None:
                logger.error(f"add_message: message {message_id} refused as stored before, then not found "
                             f"conv={conversation_id}")
                return None
            _stored(on_stored, before, conversation_id)
            # The insert whose answer was lost never moved the chat's clocks: they catch up to the row's time now,
            # never back from a newer message's.
            await _touch_conversation_activity(conversation_id, role, before.get("created_at"), catch_up=True)
            return StoredBefore(before)
        row = res.data[0] if res.data else None
        if row:
            _stored(on_stored, row, conversation_id)
            await _touch_conversation_activity(
                conversation_id, role, row.get("created_at")
            )
        return row
    except Exception as e:
        logger.error(
            f"add_message failed conv={conversation_id} role={role}: {e}",
            exc_info=True,
        )
        return None


# Which activity clock each speaker moves. 'system' is absent on purpose:
# a system note is neither the customer speaking nor a reply to them.
_ACTIVITY_CLOCKS: dict[str, tuple[str, ...]] = {
    "user": ("last_user_message_at",),
    "agent": ("last_agent_message_at", "last_reply_at"),
    "ai": ("last_reply_at",),
}


async def _touch_conversation_activity(
    conversation_id: str, role: str, created_at: Optional[str], *, catch_up: bool = False
) -> None:
    """Keep the conversation's activity clocks current (migration 024).

    Tag derivation needs to know who spoke last and when. Answering that from
    `messages` would be one extra query per row on every 5-second list poll,
    so the answer is cached on the conversation and refreshed here.

    `catch_up`: a row found stored before (add_message: its insert's answer
    was lost, so that insert never moved the clocks). Each clock moves to the
    row's own time only while it is unset or earlier, in the UPDATE itself:
    a newer message's time is never put back. No time on the row: nothing.

    Never fatal: a message must not be lost because a denormalised timestamp
    failed to write, and the columns may not exist yet if the code deploys
    ahead of the migration.
    """
    fields = _ACTIVITY_CLOCKS.get(role)
    if not fields or not _supervisor_columns_available() or (catch_up and not created_at):
        return
    stamp = created_at or datetime.now(timezone.utc).isoformat()
    try:
        if catch_up:
            db = get_client()
            for f in fields:
                await _run_sync(lambda f=f: db.table("conversations").update({f: stamp}).eq("id", conversation_id)
                                .or_(f'{f}.is.null,{f}.lt."{stamp}"').execute(), label="conv_activity")
            return
        await update_conversation(conversation_id, {f: stamp for f in fields})
    except Exception as e:
        logger.warning(
            f"activity clocks not updated conv={conversation_id} role={role}: {e}"
        )


async def count_messages(conversation_id: str, role: str | None = None) -> int:
    """Count messages, optionally scoped to one role.

    role=None keeps every existing caller identical. Errors fail OPEN
    toward routing (return 0) — intended — but no longer silently."""
    try:
        db = get_client()

        def _q():
            q = db.table("messages").select("id", count="exact").eq("conversation_id", conversation_id)  # type: ignore[arg-type]
            if role is not None:
                q = q.eq("role", role)
            return q.execute()

        res = await _run_sync(_q)
        return res.count or 0
    except Exception as e:
        logger.warning(f"count_messages failed conv={conversation_id}: {e}")
        return 0


async def get_recent_messages(conversation_id: str, limit: int = 5, raise_errors: bool = False) -> list:
    """Last N messages from a conversation (for AI context). A read that fails is logged and reads as no messages;
    `raise_errors`: it raises instead, for a caller that must tell "no messages" from "could not read them" (the
    question after the contact turned down since it was asked, after_contact.as_answered; CodeRabbit #302)."""
    try:
        db = get_client()
        def _query():
            return (
                db.table("messages")
                .select("role,content,model_used,created_at")
                .eq("conversation_id", conversation_id)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
        res = await _run_sync(_query)
        return list(reversed(res.data)) if res.data else []
    except Exception as e:
        if raise_errors:
            raise
        logger.warning(f"get_recent_messages failed conv={conversation_id}: {type(e).__name__}")
        return []


async def keyword_search_kb(keywords: list[str], tunnel: str = "sales", limit: int = 3) -> list:
    """Full-text search on KB entries. Handles multi-word keywords safely."""
    try:
        db = get_client()
        tokens = []
        for kw in keywords:
            for word in kw.split():
                clean = re.sub(r'[^a-zA-Z0-9]', '', word).strip()
                if clean and len(clean) >= 2:
                    tokens.append(clean)
        if not tokens:
            return []
        query = " | ".join(tokens)
        def _query():
            return (
                db.table("kb_entries")
                .select("id,title,content,tunnel")
                .eq("is_active", True)
                .in_("tunnel", [tunnel, "all"])
                .text_search("search_vector", query)
                .execute()
            )
        res = await _run_sync(_query)
        return (res.data or [])[:limit]
    except Exception as e:
        logger.warning(f"keyword_search_kb error: {e}")
        return []


# ════════════════════════════════════════════════════════════════
# ADMIN — CONVERSATIONS
# ════════════════════════════════════════════════════════════════

# Columns the conversations LIST actually renders. `metadata` is deliberately
# absent: it averages 816 bytes per row (~two thirds of a full row) and the list
# never displays any of it. Selecting these columns instead of "*" takes a
# 50-row page from 61.9 kB to 5.2 kB. The one metadata key the list logic needs
# (engaged_agent_id, for agent_state and the "→ AI" label) is lifted out via a
# jsonb path. The conversation DETAIL endpoint still returns everything.
_LIST_COLUMNS_BASE = (
    "id,tunnel,status,mode,visitor_name,message_count,updated_at,"
    "has_flagged_content,flagged_reason,assigned_agent_id,"
    "engaged_agent_id:metadata->>engaged_agent_id,"
    # Presence is DERIVED on read, so the two keys it needs are lifted
    # here too — without them the list showed a dot computed from
    # updated_at while the detail showed the real thing.
    "widget_presence:metadata->>widget_presence,"
    "widget_last_event_at:metadata->>widget_last_event_at,"
    "widget_pings:metadata->>widget_pings,"
    # And what the v2 widget signals carry (PRESENCE_V2_KEYS): `->` keeps the
    # number and the two booleans typed, the timestamps come as text.
    "pres_v:metadata->pres_v,"
    "pres_seen_at:metadata->>pres_seen_at,"
    "pres_active_at:metadata->>pres_active_at,"
    "pres_chat_open:metadata->pres_chat_open,"
    "pres_mobile:metadata->pres_mobile,"
    "pres_hidden_at:metadata->>pres_hidden_at,"
    "pres_leaving_at:metadata->>pres_leaving_at,"
    # The form-trap hold flag (PR-12), for the list's Suspect badge: the list
    # carries no metadata, so the badge had nothing to read.
    "suspect:metadata->>suspect,"
    # When the chat became this operator's — the first-reply deadline counts
    # from here, and the list row shows the countdown the server will act on.
    "agent_assigned_at:metadata->>agent_assigned_at,"
    # A local number kept for the agent to check (ADR-6f): read only to say whether the client left any
    # contact ("Left 3 min ago · no contact", ADR-6c) — the number itself never leaves the db layer here.
    "phone_to_check:metadata->>phone_to_check,"
    # The e-mail and the phone, under their own names, for the same answer when the list falls back to
    # this projection (no visitor_email / visitor_phone in it): dropped once read (CodeRabbit #270).
    "contact_email:visitor_email,contact_phone:visitor_phone,"
    # The moment that opened the chat by itself (proactive.init_metadata): the row says "Card · no contact" for
    # a card chat with no way to reach the client (owner, 22 Nov; CodeRabbit #273: the list had dropped it).
    "proactive_trigger:metadata->>proactive_trigger"
)
# Added by migrations 023/024 (chat number + activity clocks). Kept separate
# because the app can deploy BEFORE the SQL is applied: asking PostgREST for a
# column that doesn't exist 400s the whole request, which would take the chats
# list down for everyone. See _supervisor_columns_available().
_LIST_COLUMNS_SUPERVISOR = (
    ",created_at,chat_number,"
    "last_user_message_at,last_agent_message_at,last_reply_at,"
    "visitor_phone,visitor_email,queued_at"
)
_LIST_COLUMNS = _LIST_COLUMNS_BASE + _LIST_COLUMNS_SUPERVISOR


def _list_columns(full: bool, with_queue: bool) -> str:
    """The chat list's projection: the legacy one, or the supervisor one with queued_at only while the column
    is there (034). Without queued_at the rest of the supervisor columns stay: a missing queued_at must not
    cost the list its chat numbers and its tags (CodeRabbit #273)."""
    if not full:
        return _LIST_COLUMNS_BASE
    return _LIST_COLUMNS if with_queue else _LIST_COLUMNS.replace(",queued_at", "")

# None = not probed yet, True = migrations applied, False = temporarily
# downgraded after a real missing-column error. Transient network/HTTP errors
# must NEVER flip this — that froze activity clocks process-wide and tagged
# engaged clients as no_engagement (see conv #1140).
SUPERVISOR_COLUMNS_RETRY_SECONDS = 60
_supervisor_columns_ok: Optional[bool] = None
_supervisor_columns_downgraded_at: Optional[float] = None  # time.time()

_MISSING_COLUMN_RE = re.compile(r"column\s+.+\s+does\s+not\s+exist", re.I)


_NOT_A_UUID_RE = re.compile(r"invalid input syntax for type uuid\b", re.I)


def _is_not_a_uuid_error(err: BaseException) -> bool:
    """Postgres refused a value as a uuid (22P02, invalid_text_representation): the id asked for names no
    row. Only for a read by id, where the id is the one uuid the query carries.

    The type is read where Postgres names it, at the start of the primary message (PostgREST's
    APIError.message), never anywhere in the error: 'invalid input syntax for type integer: "uuid"' is a
    refused integer whose value says uuid, a failure, not a missing chat (CodeRabbit #274)."""
    code = getattr(err, "code", None) or getattr(err, "pgcode", None)
    if str(code) != "22P02":
        return False
    message = getattr(err, "message", None)
    if not isinstance(message, str):
        first = (getattr(err, "args", ()) or (None,))[0]
        message = first.get("message") if isinstance(first, dict) else None
    return isinstance(message, str) and bool(_NOT_A_UUID_RE.match(message.strip()))


def _is_missing_column_error(err: BaseException) -> bool:
    """True only for a genuine Postgres/PostgREST missing-column failure.

    Timeout, 503, connection reset, etc. are NOT missing columns — treating
    them as such is what poisoned the tag clocks.
    """
    code = getattr(err, "code", None) or getattr(err, "pgcode", None)
    if str(code) == "42703":
        return True
    if _MISSING_COLUMN_RE.search(str(err)):
        return True
    for arg in getattr(err, "args", ()) or ():
        if isinstance(arg, dict):
            if str(arg.get("code") or "") == "42703":
                return True
            if _MISSING_COLUMN_RE.search(str(arg.get("message") or "")):
                return True
    return False


def _supervisor_columns_available() -> bool:
    """Optimistic: True unless a real missing-column error is still in its TTL."""
    if _supervisor_columns_ok is not False:
        return True
    if _supervisor_columns_downgraded_at is None:
        return True
    if time.time() - _supervisor_columns_downgraded_at >= SUPERVISOR_COLUMNS_RETRY_SECONDS:
        # TTL expired — re-probe. A still-missing column will re-downgrade
        # for another 60s; applying the migration heals without a redeploy.
        return True
    return False


def _downgrade_supervisor_columns(err: Exception) -> None:
    """Flip the flag ONLY for a real missing-column error. Logs every flip."""
    global _supervisor_columns_ok, _supervisor_columns_downgraded_at
    if not _is_missing_column_error(err):
        return
    _supervisor_columns_ok = False
    _supervisor_columns_downgraded_at = time.time()
    logger.error(
        "conversations is missing the chat_number / activity-clock columns — "
        "apply migrations 023_chat_number.sql and "
        "024_conversation_activity_clocks.sql. Supervisor columns disabled for "
        f"{SUPERVISOR_COLUMNS_RETRY_SECONDS}s, then re-probed. ({err})"
    )


# ── 033/034: optional-column detection, same shape as the supervisor columns ──
# The code must run BEFORE the migration is applied (deploy order is not
# guaranteed) and must heal WITHOUT a redeploy once it is. Optimistic by
# default; a real missing-column error downgrades for a TTL, then re-probes.
_chat_enabled_ok: bool | None = None
_chat_enabled_downgraded_at: float | None = None
_queued_at_ok: bool | None = None
_queued_at_downgraded_at: float | None = None
OPTIONAL_COLUMNS_RETRY_SECONDS = 60


def _chat_enabled_column_available() -> bool:
    """True unless a real missing-column error for users.chat_enabled is in TTL."""
    if _chat_enabled_ok is not False:
        return True
    if _chat_enabled_downgraded_at is None:
        return True
    return time.time() - _chat_enabled_downgraded_at >= OPTIONAL_COLUMNS_RETRY_SECONDS


def _downgrade_chat_enabled(err: Exception) -> None:
    """Flip the flag ONLY for a real missing-column error. Never silent."""
    global _chat_enabled_ok, _chat_enabled_downgraded_at
    # Only when the error names THIS column: a missing 030/038 column on the
    # same query must not switch the chat_enabled filter off.
    if not _is_missing_column_error(err) or "chat_enabled" not in str(err):
        return
    if _chat_enabled_ok is not False:
        logger.error(
            "users.chat_enabled is missing — apply migrations/033_chat_enabled.sql. "
            "Running WITHOUT the filter (everyone is treated as chat_enabled=true) "
            "and re-probing in 60s."
        )
    _chat_enabled_ok = False
    _chat_enabled_downgraded_at = time.time()


def _queued_at_column_available() -> bool:
    """True unless a real missing-column error for conversations.queued_at is in TTL."""
    if _queued_at_ok is not False:
        return True
    if _queued_at_downgraded_at is None:
        return True
    return time.time() - _queued_at_downgraded_at >= OPTIONAL_COLUMNS_RETRY_SECONDS


def _downgrade_queued_at(err: Exception) -> None:
    """Flip the flag ONLY for a real missing-column error. Never silent."""
    global _queued_at_ok, _queued_at_downgraded_at
    if not _is_missing_column_error(err):
        return
    if _queued_at_ok is not False:
        logger.error(
            "conversations.queued_at is missing — apply migrations/034_queued_at.sql. "
            "The shared queue is INERT until then; re-probing in 60s."
        )
    _queued_at_ok = False
    _queued_at_downgraded_at = time.time()


# ── Decoy filtering (038) ─────────────────────────────────────
# A decoy row (users/leads/conversations.is_decoy = true) is filtered out of
# every server-side list so no operator or job ever touches it. The column may
# not exist yet (migration not applied): on a real missing-column error the
# probe downgrades and re-probes, running WITHOUT the filter meanwhile — which
# is safe, because no decoy row exists until the owner seeds it after 038.
_decoy_ok: dict[str, bool] = {}
_decoy_downgraded_at: dict[str, float] = {}


def _decoy_column_readable(table: str) -> bool:
    """True unless a real missing-column error for <table>.is_decoy is in TTL, whatever DECOYS_ENABLED says:
    a reader that must never act on a decoy (the QA sample) reads the marker whenever
    the column is there. A decoy stored while the switch was on stays one after it is turned off."""
    if _decoy_ok.get(table) is not False:
        return True
    at = _decoy_downgraded_at.get(table)
    if at is None:
        return True
    return time.time() - at >= OPTIONAL_COLUMNS_RETRY_SECONDS


def _decoy_filterable(table: str) -> bool:
    from app.flags import flag

    if not flag("DECOYS_ENABLED", True):
        return False
    return _decoy_column_readable(table)


def _downgrade_decoy(table: str, err: Exception) -> None:
    # Only when the error names is_decoy: a missing chat_enabled (033) or
    # crm_push_gate_reason (030) column must not unhide the decoy rows.
    if not _is_missing_column_error(err) or "is_decoy" not in str(err):
        return
    if _decoy_ok.get(table) is not False:
        logger.error(
            f"{table}.is_decoy is missing — apply migrations/038_decoys.sql. "
            "Running WITHOUT the decoy filter (no rows are hidden) and re-probing in 60s."
        )
    _decoy_ok[table] = False
    _decoy_downgraded_at[table] = time.time()


def _hide_decoys(q, table: str):
    """Append the is_decoy=false filter when the column is usable."""
    if _decoy_filterable(table):
        return q.eq("is_decoy", False)
    return q


def supervisor_columns_status() -> dict:
    """Surface for /health — ops must see a freeze without reading logs."""
    downgraded_at = None
    if _supervisor_columns_downgraded_at is not None:
        downgraded_at = datetime.fromtimestamp(
            _supervisor_columns_downgraded_at, tz=timezone.utc
        ).isoformat()
    return {
        "ok": _supervisor_columns_available(),
        "downgraded_at": downgraded_at,
    }


# How many newest rows a derived-tag filter scans before deriving. ~1,350
# conversations exist; 400 covers every realistic supervisor filter window
# while keeping the scan one PostgREST page-batch. Overflow logs loudly.
_TAG_SCAN_CAP = 400


def _readable_to_agent(viewer_id: str, with_queue: bool) -> str:
    """PostgREST twin of conversations._taken_blind, negated: a chat this agent
    may read — finished (closed or completed), someone's, one they were already
    talking in, or not waiting for a person. Keep the two in step:
    test_blind_take evaluates this filter against _taken_blind row by row.
    `with_queue`: queued_at exists (migrations 023/024); without it the column
    can't be named."""
    not_waiting = "status.neq.needs_agent,mode.not.in.(waiting_for_agent,human)"
    if with_queue:
        not_waiting += ",queued_at.is.null"
    return (
        f"or(status.in.({','.join(CLOSED_STATUSES)}),assigned_agent_id.not.is.null,"
        f"metadata->>engaged_agent_id.eq.{viewer_id},and({not_waiting}))"
    )


def _search_kind(search: str) -> Optional[str]:
    from app.services.chat_search import parse

    parsed = parse(search)
    return parsed.kind if parsed else None


_phone_digits_ok: bool | None = None
_phone_digits_downgraded_at: float | None = None


def _phone_digits_column_available() -> bool:
    """visitor_phone_digits (054, a computed field PostgREST resolves like a column) usable, unless a
    missing-column error is in its TTL."""
    if _phone_digits_ok is not False or _phone_digits_downgraded_at is None:
        return True
    return time.time() - _phone_digits_downgraded_at >= OPTIONAL_COLUMNS_RETRY_SECONDS


def _downgrade_phone_digits(err: Exception) -> bool:
    """True when the error was the missing 054 column (then the phone search falls back)."""
    global _phone_digits_ok, _phone_digits_downgraded_at
    if not _is_missing_column_error(err) or "visitor_phone_digits" not in str(err):
        return False
    if _phone_digits_ok is not False:
        logger.warning(
            "conversations.visitor_phone_digits is missing — apply migrations/054_conversations_phone_digits.sql. "
            "The phone search reads the digits with a regex instead (row by row, same answers); re-probing in 60s."
        )
    _phone_digits_ok = False
    _phone_digits_downgraded_at = time.time()
    return True


def _readable_inner(readable: str) -> str:
    """`or(a,b,...)` as the inside, for a top-level or= that ANDs with the rest of the query."""
    return readable[3:-1] if readable.startswith("or(") and readable.endswith(")") else readable


def _apply_search(q, search: str, readable: Optional[str], with_supervisor_cols: bool,
                  route_ids: Optional[list[str]], *, masked: bool = False):
    """The search box (app.services.chat_search): one condition, every value quoted. `masked`: the reader's
    rows mask the name and the contact (a supervisor); those are then found only whole (chat_search)."""
    from app.services import chat_search as cs

    parsed = cs.parse(search)
    if parsed is None:
        return q
    if parsed.kind == "number" and with_supervisor_cols:
        return q.or_(f"chat_number.eq.{int(parsed.value)}")
    if parsed.kind == "email":
        email = cs.email_whole(parsed.value) if masked else cs.contains("visitor_email", parsed.value)
        return q.or_(cs.guarded(email, readable))
    if parsed.kind == "phone":
        digits_column = _phone_digits_column_available()
        phone = (cs.phone_whole_condition(parsed.value, digits_column=digits_column) if masked
                 else cs.phone_condition(parsed.value, digits_column=digits_column))
        return q.or_(cs.guarded(phone, readable))
    if parsed.kind == "airport":
        q = q.or_(cs.airport_condition(parsed.value), reference_table="leads")
        return q.or_(_readable_inner(readable)) if readable else q
    if masked:
        # A whole word of the name, or a city in the route; never part of a contact (found only whole above).
        by_route = cs.ids_condition(route_ids or [])
        parts = [p for p in (cs.name_words_condition(parsed.value), by_route and cs.guarded(by_route, readable)) if p]
        return q.or_(",".join(parts) if parts else "id.is.null")  # nothing to look for: no chat
    # A name; and, as before this change, an e-mail or a phone that contains the text; or a city in the route.
    text = parsed.value
    contact = f"{cs.contains('visitor_email', text)},{cs.contains('visitor_phone', text)}"
    parts = [cs.contains("visitor_name", text), cs.guarded(contact, readable)]
    by_route = cs.ids_condition(route_ids or [])
    if by_route:
        parts.append(cs.guarded(by_route, readable))
    return q.or_(",".join(parts))


# Absent, empty or only spaces: no contact, as the row's has_contact reads it (a value with .strip()). The
# regex goes quoted, its backslash escaped for PostgREST (chat_search.quoted).
_BLANK = '"^\\\\s*$"'
_NO_CONTACT = (
    f"or(visitor_email.is.null,visitor_email.match.{_BLANK})",
    f"or(visitor_phone.is.null,visitor_phone.match.{_BLANK})",
    f"or(metadata->>phone_to_check.is.null,metadata->>phone_to_check.match.{_BLANK})",
)


def _apply_filters(q, f: dict, readable: Optional[str]):
    """The filter row (see get_conversations). Values come typed from the endpoint; inside an or=()
    they go quoted all the same. For an agent, where the client came from and the trip are what the
    blind take keeps back: those filters only keep chats the agent may read."""
    from app.services import chat_search as cs

    if f.get("created_from"):
        q = q.gte("created_at", f["created_from"])
    if f.get("created_to"):
        q = q.lt("created_at", f["created_to"])
    agent = f.get("agent")
    if agent:
        who = cs.quoted(agent)
        q = q.or_(f"assigned_agent_id.eq.{who},metadata->>closed_by_agent_id.eq.{who},"
                  f"metadata->>engaged_agent_id.eq.{who}")
    # The list row's has_contact: an e-mail, a phone, or a local number kept to check (ADR-6f).
    if f.get("has_contact") is True:
        q = q.or_(",".join(f"not.{c}" for c in _NO_CONTACT))
    elif f.get("has_contact") is False:
        for c in _NO_CONTACT:
            q = q.or_(c[3:-1])
    hidden_from_blind = False
    if f.get("source"):
        for condition in cs.source_conditions(f["source"]):
            q = q.or_(condition)
        hidden_from_blind = True
    if f.get("route_from"):
        q = q.eq("leads.origin_code", f["route_from"])
        hidden_from_blind = True
    if f.get("route_to"):
        q = q.eq("leads.destination_code", f["route_to"])
        hidden_from_blind = True
    if f.get("crm") in ("in", "out"):
        q = q.eq("leads.created_in_crm", f["crm"] == "in")
        hidden_from_blind = True
    if hidden_from_blind and readable:
        q = q.or_(_readable_inner(readable))
    return q


async def get_route_conversation_ids(text: str, limit: int = 200) -> list[str]:
    """The chats whose lead's route names `text` ("Istanbul" in "New York → Istanbul"), newest first:
    the city part of the search box, read before the list and matched there by id. A top-level ilike
    takes its value unquoted (PostgREST), LIKE's wildcards escaped. RAISES on a failed read."""
    from app.services.chat_search import contains_pattern

    def _q():
        return (
            get_client().table("leads").select("conversation_id")
            .ilike("route_display", contains_pattern(text))
            .order("created_at", desc=True).limit(limit).execute()
        )

    res = await _run_sync(_q, label="search")
    return [r["conversation_id"] for r in (res.data or []) if r.get("conversation_id")]


SEARCHED_ROLES = ("user", "ai", "agent")  # what was said in the chat; system lines are the app's own


async def search_messages(text: str, *, since_iso: str, limit: int = 60, tunnel: Optional[str] = None,
                          blind_viewer: Optional[str] = None) -> list[dict]:
    """Messages that contain `text` (case-insensitive, LIKE's wildcards literal) since `since_iso`, newest
    first: id, conversation_id, role, content, created_at. Without 055 this reads the window's rows one by
    one (37k messages in all on 21 Nov, about 5k a month). RAISES on a failed read.

    `tunnel` and `blind_viewer` (an agent's id) narrow the chats in the query itself, through an inner embed of
    the conversation, so the limit counts only messages the asker may read: filtered after it, newer matches in
    other chats would push their own out (the route checks every row again)."""
    from app.services.chat_search import contains_pattern

    def _q(with_queue: bool):
        narrowed = bool(tunnel or blind_viewer)
        q = (get_client().table("messages")
             .select("id,conversation_id,role,content,created_at" + (",conversations!inner(id)" if narrowed else ""))
             .in_("role", list(SEARCHED_ROLES))
             .gte("created_at", since_iso)
             .ilike("content", contains_pattern(text)))
        if tunnel:
            q = q.eq("conversations.tunnel", tunnel)
        if blind_viewer:
            q = q.or_(_readable_inner(_readable_to_agent(blind_viewer, with_queue=with_queue)),
                      reference_table="conversations")
        return q.order("created_at", desc=True).limit(limit).execute()

    use_queue = _queued_at_column_available()
    try:
        res = await _run_sync(lambda: _q(use_queue), label="search")
    except Exception as e:
        if not (blind_viewer and use_queue and _is_missing_column_error(e) and "queued_at" in str(e)):
            raise
        _downgrade_queued_at(e)
        res = await _run_sync(lambda: _q(False), label="search")
    rows = res.data or []
    for row in rows:
        row.pop("conversations", None)
    return rows


_BRIEF_COLUMNS = ("id,tunnel,team_id,status,mode,assigned_agent_id,visitor_name,updated_at,"
                  "engaged_agent_id:metadata->>engaged_agent_id")


async def get_conversations_brief(conv_ids: list[str]) -> dict[str, dict]:
    """{id: the few fields a search result or the recent list shows, and the blind take reads}, one read
    per 100 ids. chat_number and queued_at (023/024) when they exist. A chat that no longer exists is
    absent. RAISES on a failed read: the caller shows nothing rather than guess who may read what."""
    ids = list(dict.fromkeys(i for i in conv_ids if i))
    out: dict[str, dict] = {}
    with_number = _supervisor_columns_available()
    # queued_at decides the blind take: read whenever the column exists (its own tracker), never dropped
    # with the optional display field.
    with_queue = _queued_at_column_available()
    for start in range(0, len(ids), 100):
        chunk = ids[start:start + 100]

        def _q(number: bool, queue: bool, chunk=chunk):
            cols = _BRIEF_COLUMNS + (",chat_number" if number else "") + (",queued_at" if queue else "")
            return get_client().table("conversations").select(cols).in_("id", chunk).execute()

        res = None
        for attempt in range(3):
            try:
                res = await _run_sync(lambda: _q(with_number, with_queue), label="search")
                break
            except Exception as e:
                if attempt == 2 or not _is_missing_column_error(e):
                    logger.error(f"get_conversations_brief({len(chunk)} chats) failed: {type(e).__name__}")
                    raise
                if with_queue and "queued_at" in str(e):
                    _downgrade_queued_at(e)
                    with_queue = False
                elif with_number:
                    _downgrade_supervisor_columns(e)
                    with_number = False
                else:
                    logger.error(f"get_conversations_brief({len(chunk)} chats) failed: {type(e).__name__}")
                    raise
        for row in res.data or []:
            if row.get("id"):
                out[row["id"]] = row
    return out


async def get_conversations(
    tunnel: Optional[str] = None,
    status: Optional[str] = None,
    status_in: Optional[list[str]] = None,
    search: Optional[str] = None,
    agent_id: Optional[str] = None,
    agent_id_is_null: bool = False,
    team_ids: Optional[list[str]] = None,
    tag: Optional[str] = None,
    quiet_before: Optional[str] = None,
    no_engagement_only: bool = False,
    limit: int = 50,
    offset: int = 0,
    blind_viewer: Optional[str] = None,
    filters: Optional[dict] = None,
    search_route_ids: Optional[list[str]] = None,
    masked_search: bool = False,
) -> tuple[list, int]:
    """List conversations with filters. Returns (rows, total_count).

    search: what the panel's box holds, read by app.services.chat_search (the
    chat number, an e-mail, a phone by its digits, an airport, else a name or a
    city in the route: search_route_ids, read beforehand from the leads). Every
    value goes in quoted (hole A, 21 Nov): nothing typed can add a condition.

    filters (the panel's filter row, every one optional): created_from and
    created_to (ISO times), has_contact (bool), agent (an id, managers only),
    source (kayak | ads | site), route_from and route_to (airport codes) and
    crm (in | out), the last three on the chat's lead (an inner join: a chat
    without a lead does not match them). For an agent, a filter on the trip
    keeps only chats they may read, like the search.

    blind_viewer: the id of an agent (sales/support) searching. Their search
    still finds any chat by name, but by e-mail or phone only the chats they
    may read — never a waiting chat they haven't taken (blind take). Rows
    would hide the contact anyway; the match itself would give it away.

    masked_search: the reader's rows mask the name, the e-mail and the phone
    (a supervisor, app.security.pii). Those then match only whole: the whole
    address, the whole number, whole words of the name (chat_search), so the
    search can't read back letter by letter what the rows hide.

    team_ids (Phase 2): when a non-empty list is passed, restrict to
    conversations whose frozen team_id is in that set. PostgREST ANDs
    separate filter calls, so this composes with tunnel/status/agent/search
    (a team-scoped caller cannot widen results via other query params).

    tag: supervisor outcome/state filter (fresh/active/main_queue/completed/
    abandoned/no_engagement), applied after derive_conversation_tag.
    quiet_before: ISO cutoff DB pre-filter for tag="abandoned".
    no_engagement_only: DB pre-filter for tag="no_engagement" — pushes the
    "customer never wrote, but left contact" predicate into the query
    instead of loading every row and filtering in Python. This tag is
    GLOBAL (no operator involved), so its caller passes team_ids=None even
    for an otherwise team-scoped supervisor — this pre-filter is what keeps
    that global scan cheap.
    """
    try:
        db = get_client()
        f = filters or {}
        lead_filtered = bool(f.get("route_from") or f.get("route_to") or f.get("crm")) or (
            bool(search) and _search_kind(search) == "airport"
        )

        def _query(columns: str, with_supervisor_cols: bool):
            if lead_filtered:
                columns = columns + ", leads!inner(id)"
            q = db.table("conversations").select(columns, count=list_count_mode()).order("updated_at", desc=True)  # type: ignore[arg-type]
            if tunnel:  q = q.eq("tunnel", tunnel)
            if team_ids:
                q = q.in_("team_id", team_ids)
            if status_in:
                q = q.in_("status", status_in)
            elif status:
                q = q.eq("status", status)
            if agent_id:
                # Assigned OR engaged: after AI fallback assigned_agent_id is
                # nulled but metadata.engaged_agent_id is preserved. PostgREST
                # ANDs chained filters, so tunnel/status stay AND-ed with this OR.
                q = q.or_(
                    f"assigned_agent_id.eq.{agent_id},"
                    f"metadata->>engaged_agent_id.eq.{agent_id}"
                )
            elif agent_id_is_null:
                q = q.is_("assigned_agent_id", "null")
            # The blind guard names queued_at whenever the column exists (its own tracker, 034), whatever the
            # projection: a retry on the legacy columns must not read a chat waiting by queued_at as readable.
            readable = (
                _readable_to_agent(blind_viewer, with_queue=use_queue)
                if blind_viewer is not None else None
            )
            if search:
                q = _apply_search(q, search, readable, with_supervisor_cols, search_route_ids,
                                  masked=masked_search)
            q = _apply_filters(q, f, readable)
            if quiet_before and with_supervisor_cols:
                # Pre-filter for the Abandoned chip: customer silence older
                # than the cutoff. Final tag still comes from derive_*.
                q = q.lt("last_user_message_at", quiet_before)
                q = q.not_.is_("last_reply_at", "null")
            if no_engagement_only and with_supervisor_cols:
                # Pre-filter for the No engagement chip: customer never wrote
                # (last_user_message_at IS NULL, see migration 025) but left
                # contact info. DB-level so this GLOBAL, unscoped scan never
                # loads the full conversations table just to filter in Python.
                q = (
                    q.is_("last_user_message_at", "null")
                    .not_.is_("visitor_name", "null").neq("visitor_name", "")
                    .not_.is_("visitor_phone", "null").neq("visitor_phone", "")
                    .not_.is_("visitor_email", "null").neq("visitor_email", "")
                )
            return q.range(_rng[0], _rng[1]).execute()

        # Derived tags can't be a SQL WHERE: PostgREST cannot compare two
        # columns (main_queue/active hinge on last_user_message_at >
        # last_agent_message_at) and `completed` needs the lead join. So a
        # tag-filtered request scans a SUPERSET (up to _TAG_SCAN_CAP rows,
        # newest first, plus the cheap DB pre-filters above), derives on all
        # of them, filters, and pages in Python — a page-local filter used
        # to hide matching rows beyond page 1 and returned page-local counts.
        # no_engagement keeps its exact DB predicate (cheap + global).
        _tag_scan = bool(tag) and not no_engagement_only
        _rng = (0, _TAG_SCAN_CAP - 1) if _tag_scan else (offset, offset + limit - 1)

        use_supervisor_cols = _supervisor_columns_available()
        use_queue = _queued_at_column_available()
        full = use_supervisor_cols
        res = None
        # Each optional piece falls back on its own, on either projection: 054's digits (a phone search asks
        # for the digits in order instead), 034's queued_at (without the column no chat waits by it), then the
        # supervisor columns (the legacy projection). Four tries at most; anything else raises.
        for attempt in range(4):
            try:
                res = await _run_sync(
                    lambda columns=_list_columns(full, use_queue), with_sup=full: _query(columns, with_sup),
                    label="list",
                )
                break
            except Exception as e:
                if attempt == 3:
                    raise
                if _downgrade_phone_digits(e):
                    continue
                if use_queue and _is_missing_column_error(e) and "queued_at" in str(e):
                    _downgrade_queued_at(e)
                    use_queue = False
                    continue
                if not full:
                    raise
                # Only a real missing-column error flips the flag. Transient
                # network/HTTP failures fall through to the legacy retry without
                # freezing activity clocks process-wide.
                if _is_missing_column_error(e):
                    _downgrade_supervisor_columns(e)
                else:
                    logger.error(
                        "get_conversations: supervisor-columns query failed "
                        f"(not a missing-column error — not downgrading): {e}"
                    )
                full = False
        rows = res.data or []
        # Put the lifted key back under `metadata` so the agent-info enrichment
        # and the panel keep the row shape they already expect.
        for row in rows:
            row.pop("leads", None)  # the inner join of a filter on the lead, not a field
            _to_check = row.pop("phone_to_check", None)
            _email, _phone = row.pop("contact_email", None), row.pop("contact_phone", None)
            row["has_contact"] = any(
                isinstance(v, str) and v.strip()
                for v in (row.get("visitor_email"), row.get("visitor_phone"), _email, _phone, _to_check)
            )
            row["metadata"] = {
                "engaged_agent_id": row.pop("engaged_agent_id", None),
                "widget_presence": row.pop("widget_presence", None),
                "widget_last_event_at": row.pop("widget_last_event_at", None),
                # jsonb ->> yields the STRING "true"; the derivation only
                # needs truthiness, but None must stay falsy.
                "widget_pings": row.pop("widget_pings", None) in ("true", True),
                "agent_assigned_at": row.pop("agent_assigned_at", None),
                "proactive_trigger": row.pop("proactive_trigger", None),
                **{k: row.pop(k, None) for k in PRESENCE_V2_KEYS},
            }
        rows = await enrich_conversations_agent_info(rows)
        if _supervisor_columns_available():
            lead_map = await _get_lead_completeness_inputs([r["id"] for r in rows])
            for row in rows:
                attach_derived_tag(row, lead=lead_map.get(row["id"]))
                attach_effective_presence(row)
                # The route the pipeline extracted, already in hand for the
                # tag: the list row and the waiting card show it, no query.
                _lead = lead_map.get(row["id"]) or {}
                if _lead.get("origin_code") and _lead.get("destination_code"):
                    row["route"] = {"from": _lead["origin_code"], "to": _lead["destination_code"]}
        if tag:
            rows = [r for r in rows if r.get("tag") == tag]
            if no_engagement_only:
                # Already DB-filtered above — res.count is the true total.
                return rows, res.count or 0
            # Derived-tag paging over the scanned superset: true count over
            # the scan, then the caller's page. Never silently truncate.
            if (res.count or 0) > _TAG_SCAN_CAP:
                logger.warning(
                    f"get_conversations: tag='{tag}' scan capped at "
                    f"{_TAG_SCAN_CAP} of {res.count} candidate rows — "
                    "oldest conversations not scanned"
                )
            return rows[offset:offset + limit], len(rows)
        return rows, res.count or 0
    except Exception as e:
        logger.error(f"get_conversations error: {e}")
        return [], 0


async def _get_lead_completeness_inputs(conversation_ids: list[str]) -> dict[str, dict]:
    """Batch-fetch just the travel fields needed for the `completed` tag.

    One query for the WHOLE page (never per-row) — mirrors the pattern
    enrich_conversations_agent_info already uses for agent lookups, so this
    doesn't reintroduce the N+1 / payload-weight problems #156 fixed.
    """
    if not conversation_ids:
        return {}
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("leads")
            .select(
                "conversation_id,origin_code,destination_code,"
                "departure_date,return_date,trip_type,passengers"
            )
            .in_("conversation_id", conversation_ids)
            .execute()
        )
        return {row["conversation_id"]: row for row in (res.data or []) if row.get("conversation_id")}
    except Exception as e:
        logger.error(f"_get_lead_completeness_inputs error: {e}")
        return {}


_SIMPLE_COLUMNS_BASE = (
    "id, tunnel, status, mode, assigned_agent_id, team_id, visitor_id, "
    "metadata, updated_at, created_at, visitor_name, visitor_phone, visitor_email, visitor_phone_country"
)
_SIMPLE_COLUMNS = (
    _SIMPLE_COLUMNS_BASE
    + ", chat_number, last_user_message_at, last_agent_message_at, last_reply_at"
)


async def get_conversation_simple(conv_id: str) -> Optional[dict]:
    """Get minimal conversation info — status and mode only. Fast check.

    Also carries the fields tag derivation needs, so callers that only have a
    conversation id (the CRM-submit block) can derive without a full load.
    """
    db = get_client()

    def _q(columns: str):
        return (
            db.table("conversations")
            .select(columns)
            .eq("id", conv_id)
            .single()
            .execute()
        )

    use_supervisor_cols = _supervisor_columns_available()
    try:
        res = await _run_sync(lambda: _q(_SIMPLE_COLUMNS if use_supervisor_cols else _SIMPLE_COLUMNS_BASE), label="conv_simple")
        from app.models.rows import observe_conversation_row
        return observe_conversation_row(res.data)
    except Exception as e:
        if use_supervisor_cols:
            # Could be a missing column (pre-migration) or a genuinely absent
            # row — retrying on the legacy set tells the two apart. Only a
            # real missing-column error flips the process-wide flag.
            try:
                res = await _run_sync(lambda: _q(_SIMPLE_COLUMNS_BASE), label="conv_simple")
                if _is_missing_column_error(e):
                    _downgrade_supervisor_columns(e)
                else:
                    logger.error(
                        "get_conversation_simple: supervisor-columns query "
                        f"failed (not a missing-column error — not downgrading): {e}"
                    )
                return res.data
            except Exception:
                pass
        logger.error(f"get_conversation_simple error: {e}")
        return None


async def get_conversation_metadata(conv_id: str) -> Optional[dict]:
    """A chat's id and metadata (where it answers to: Messenger's outbound); None when there is no such chat. A read
    that fails is logged and RAISED, never None: the caller tells "no chat" from "couldn't look" (rule 7), because
    it drops a delivery on the first and keeps it for later on the second."""
    def _q():
        return get_client().table("conversations").select("id, metadata").eq("id", conv_id).limit(1).execute()

    try:
        res = await _run_sync(_q, label="conv_metadata")
    except Exception as e:
        logger.error(f"get_conversation_metadata failed conv={conv_id}: {type(e).__name__}: {e}")
        raise
    rows = res.data or []
    return rows[0] if rows else None


async def get_blind_inputs(conv_id: str) -> Optional[dict]:
    """The five fields that decide whether an agent may read a chat yet
    (blind take): status, mode, who has it, who was talking in it, and
    whether it is in the shared line — plus its tunnel and team, for a
    caller that checks the whole door (a task linking the chat). One tiny
    row; None when there is no such chat. A read that fails is logged and
    RAISED, never None: the caller must tell "no chat" from "couldn't look"
    (rule 7), because it fails closed on the second and lets the first through."""
    cols = "id, status, mode, assigned_agent_id, engaged_agent_id:metadata->>engaged_agent_id, tunnel, team_id"

    def _q(with_queued_at: bool):
        return (
            get_client().table("conversations")
            .select(cols + (", queued_at" if with_queued_at else ""))
            .eq("id", conv_id)
            .limit(1)
            .execute()
        )

    use_queued_at = _queued_at_column_available()
    try:
        try:
            res = await _run_sync(lambda: _q(use_queued_at), label="blind")
        except Exception as e:
            if not use_queued_at or not _is_missing_column_error(e):
                raise
            _downgrade_queued_at(e)
            res = await _run_sync(lambda: _q(False), label="blind")
        rows = res.data or []
        return rows[0] if rows else None
    except Exception as e:
        logger.error(f"get_blind_inputs({conv_id}) failed: {e}")
        raise


async def get_blind_inputs_many(conv_ids: list[str]) -> dict[str, dict]:
    """get_blind_inputs for many chats: {id: the five fields}, one read per 100. The offers queue reads
    the blind state here, fresh, rather than from the leads universe it may have cached for 20 s: a chat
    that entered the shared line a moment ago is blind already (CodeRabbit #270). A chat that no longer
    exists is simply absent. A failed read RAISES: the caller fails closed."""
    # closed_by_agent_id too: the offers queue names a closed lead's owner from it, fresh, and only while closed.
    cols = ("id, status, mode, assigned_agent_id, engaged_agent_id:metadata->>engaged_agent_id, "
            "closed_by_agent_id:metadata->>closed_by_agent_id")
    ids = list(dict.fromkeys(i for i in conv_ids if i))
    out: dict[str, dict] = {}
    use_queued_at = _queued_at_column_available()
    for start in range(0, len(ids), 100):
        chunk = ids[start:start + 100]

        def _q(with_queued_at: bool, chunk=chunk):
            return (
                get_client().table("conversations")
                .select(cols + (", queued_at" if with_queued_at else ""))
                .in_("id", chunk)
                .execute()
            )

        try:
            res = await _run_sync(lambda: _q(use_queued_at), label="blind")
        except Exception as e:
            if not use_queued_at or not _is_missing_column_error(e):
                logger.error(f"get_blind_inputs_many({len(ids)} chats) failed: {type(e).__name__}")
                raise
            _downgrade_queued_at(e)
            use_queued_at = False
            res = await _run_sync(lambda: _q(False), label="blind")
        for row in res.data or []:
            if row.get("id"):
                out[row["id"]] = row
    return out


async def get_last_agent_for_visitor(
    email: Optional[str],
    phone: Optional[str],
) -> Optional[str]:
    """Get assigned_agent_id from visitor's most recent conversation.
    Used for returning visitor routing — route back to same operator.
    Searches by email OR phone. Returns None if no previous agent found."""
    email_clean = email.lower().strip() if email else None
    phone_clean = phone.strip() if phone else None
    if not email_clean and not phone_clean:
        return None
    try:
        db_client = get_client()

        def _q():
            q = (
                db_client.table("conversations")
                .select("assigned_agent_id")
                .not_.is_("assigned_agent_id", "null")
                .order("created_at", desc=True)
                .limit(1)
            )
            if email_clean and phone_clean:
                # Quoted: a phone like "+1 (214) 208-5185" broke the or=() parse (hole A, 21 Nov).
                from app.services.chat_search import quoted
                q = q.or_(
                    f"visitor_email.eq.{quoted(email_clean)},"
                    f"visitor_phone.eq.{quoted(phone_clean)}"
                )
            elif email_clean:
                q = q.eq("visitor_email", email_clean)
            else:
                q = q.eq("visitor_phone", phone_clean)
            return q.execute()

        res = await _run_sync(_q)
        if res and res.data:
            return res.data[0].get("assigned_agent_id")
        return None
    except Exception as e:
        logger.error(f"get_last_agent_for_visitor error: {e}")
        return None

async def get_conversation(
    conversation_id: str,
    *,
    raise_on_error: bool = False,
) -> Optional[dict]:
    """One conversation + all its messages + associated lead.
    Messages and lead queries run in PARALLEL (don't depend on each other).

    raise_on_error=True separates "this row does not exist" (returns None) from
    "the fetch failed" (raises). Collapsing both into None made a transient
    Supabase blip surface in the panel as "Conversation not found", i.e. told
    the operator a live conversation had been deleted. Callers that genuinely
    only care whether a row is usable keep the lenient default.
    """
    try:
        import asyncio
        db_client = get_client()
        # limit(1) rather than single(): a missing row is an ordinary empty
        # result here, not an exception, which is what lets a real absence be
        # told apart from a failure.
        conv = await _run_sync(
            lambda: db_client.table("conversations").select("*, assigned_agent:users!conversations_assigned_agent_id_fkey(name, email)").eq("id", conversation_id).limit(1).execute()
        )
        conv_rows = conv.data or []
        if not conv_rows:
            return None
        conv_row = conv_rows[0]

        # Run msgs + lead in PARALLEL — both only need conversation_id
        msgs_future = _run_sync(
            lambda: db_client.table("messages")
            .select("*")
            .eq("conversation_id", conversation_id)
            .order("created_at", desc=False)
            .execute()
        )
        lead_future = _run_sync(
            lambda: db_client.table("leads")
            .select("*")
            .eq("conversation_id", conversation_id)
            .limit(1)
            .execute()
        )
        msgs, lead_res = await asyncio.gather(msgs_future, lead_future)

        from app.models.rows import observe_conversation_row, observe_lead_row

        result = dict(conv_row)
        # Flatten nested agent data into top-level field
        agent_data = result.pop("assigned_agent", None)
        result["assigned_agent_name"] = (
            agent_data.get("name") or agent_data.get("email")
            if agent_data else None
        )
        observe_conversation_row(conv_row)
        result["messages"] = msgs.data or []
        result["lead"] = (
            observe_lead_row(lead_res.data[0]) if lead_res.data else None
        )
        await enrich_conversations_agent_info([result])
        attach_derived_tag(result)
        attach_effective_presence(result)
        return result
    except Exception as e:
        if _is_not_a_uuid_error(e):
            # An id that is not a uuid names no chat: an ordinary absence (None), not a failed fetch. The queue
            # e-mail's "-" (20-21 Nov 2026) read as one: a 502 and an ERROR line on every click.
            logger.info("get_conversation: an id that is not a uuid, read as no chat")
            return None
        logger.error(f"get_conversation error: {e}")
        if raise_on_error:
            raise
        return None


# One page of open chats is enough to count them by owner: there are a few
# dozen at the busiest hour. Past it, the three counts are asked for.
_OPEN_COUNT_PAGE = 1000


async def get_conversation_counts(
    agent_id: str,
    tunnel: Optional[str] = None,
) -> dict:
    """Counts for the queue tabs.

    ONE read answers the three open badges (mine, the queue, all open): it
    brings each open chat's owner and they are counted here, instead of three
    counts over the same rows. The two closed totals stay exact counts. Three
    reads where there were five, every 5 s for every open panel — and still
    one after the other: the DB executor paged ops as saturated on 9 Nov
    (18 of 20 in flight), so this asks for fewer reads, not for more at once."""
    try:
        db_client = get_client()

        async def _count(agent_filter: Optional[str], statuses: tuple[str, ...]) -> int:
            def _q():
                q = db_client.table("conversations").select("id", count="exact")  # type: ignore[arg-type]
                if tunnel:
                    q = q.eq("tunnel", tunnel)
                q = q.in_("status", list(statuses))
                if agent_filter == "me":
                    q = q.eq("assigned_agent_id", agent_id)
                elif agent_filter == "none":
                    q = q.is_("assigned_agent_id", "null")
                return q.limit(0).execute()
            res = await _run_sync(_q)
            return res.count or 0

        # Open = active or needs_agent, in all three: my_active includes the
        # conversations reserved for me (status=needs_agent, assigned to me) —
        # the silent reservation is silent for the CLIENT, not the operator,
        # who must SEE it to answer within the deadline; the queue counts the
        # client who asked for a person; all_active counts both.
        async def _open():
            def _q():
                q = db_client.table("conversations").select("id, assigned_agent_id", count="exact")  # type: ignore[arg-type]
                if tunnel:
                    q = q.eq("tunnel", tunnel)
                return q.in_("status", list(OPEN_STATUSES)).limit(_OPEN_COUNT_PAGE).execute()
            return await _run_sync(_q)

        open_res = await _open()
        my_closed = await _count("me", CLOSED_STATUSES)
        all_closed = await _count(None, CLOSED_STATUSES)
        open_rows = [r for r in (getattr(open_res, "data", None) or []) if isinstance(r, dict)]
        _exact = getattr(open_res, "count", None)
        all_active = max(_exact if isinstance(_exact, int) else 0, len(open_rows))
        if all_active > len(open_rows):
            # More open chats than the page holds: the page cannot say whose
            # the rest are. Ask for the two counts, as before.
            my_active = await _count("me", OPEN_STATUSES)
            queue_count = await _count("none", OPEN_STATUSES)
        else:
            # The database compares ids as uuids; here they are text, so case
            # must not decide whose a chat is.
            _me = str(agent_id or "").lower()
            my_active = sum(
                1 for r in open_rows
                if r.get("assigned_agent_id") and str(r["assigned_agent_id"]).lower() == _me
            )
            queue_count = sum(1 for r in open_rows if not r.get("assigned_agent_id"))

        return {
            "my_active": my_active,
            "queue": queue_count,
            "my_closed": my_closed,
            "all_active": all_active,
            "all_closed": all_closed,
        }
    except Exception as e:
        logger.error(f"get_conversation_counts error: {e}")
        return {"my_active": 0, "queue": 0, "my_closed": 0, "all_active": 0, "all_closed": 0}


async def get_messages_after(
    conversation_id: str,
    after: Optional[str] = None,
    raise_errors: bool = False,
) -> list:
    """Get messages, optionally only those created after a timestamp.
    When 'after' is provided, returns only NEW messages (incremental polling).
    When 'after' is None, returns ALL messages (initial load).
    A read that fails is logged and reads as no messages; `raise_errors`: it raises instead, for a caller that must
    tell "no messages" from "could not read them" (every message since the city question, after_contact.read_ask;
    CodeRabbit #302)."""
    try:
        db_client = get_client()
        def _q():
            q = db_client.table("messages").select("*") \
                .eq("conversation_id", conversation_id) \
                .order("created_at", desc=False)
            if after:
                q = q.gt("created_at", after)
            return q.execute()
        res = await _run_sync(_q, label="messages")
        return res.data or []
    except Exception as e:
        if raise_errors:
            raise
        logger.error(f"get_messages_after error: {e}")
        return []


async def list_live_bot_chats(agent_id: str, limit: int = 50) -> Optional[list]:
    """The open chats an agent's bot started with its hellos (metadata.live_hello.bot, app/services/live_bot.py) that
    are still the agent's, in human mode, the most recently updated first: its own hellos (live_hello.agent_id), not a
    colleague's bot's chat moved to the agent (CodeRabbit #282, round 7). None when they can't be read: the caller
    says so, never "no chats"."""
    db_client = get_client()
    cols = "id, visitor_id, status, mode, created_at, updated_at, live_hello:metadata->live_hello"
    if _supervisor_columns_available():
        cols += ", last_user_message_at, last_agent_message_at"

    def _q(columns: str):
        return (
            db_client.table("conversations").select(columns)
            .eq("assigned_agent_id", agent_id).eq("mode", "human")
            .in_("status", list(OPEN_STATUSES))
            .eq("metadata->live_hello->>bot", "true")
            .eq("metadata->live_hello->>agent_id", agent_id)
            .order("updated_at", desc=True).limit(limit)
            .execute()
        )

    try:
        res = await _run_sync(lambda: _q(cols), label="live_bot_chats")
        return res.data or []
    except Exception as e:
        logger.error(f"list_live_bot_chats error: {type(e).__name__}: {e}")
        return None


async def get_conversation_mode(conversation_id: str) -> Optional[str]:
    """Get ONLY the mode of a conversation. Lightweight query for routing check."""
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("conversations")
            .select("mode")
            .eq("id", conversation_id)
            .single()
            .execute()
        )
        return res.data.get("mode") if res.data else None
    except Exception as e:
        logger.warning(f"get_conversation_mode error: {e}")
        return None


async def update_conversation(conversation_id: str, payload: dict) -> Optional[dict]:
    try:
        db = get_client()
        res = await _run_sync(lambda: db.table("conversations").update(payload).eq("id", conversation_id).execute())
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"update_conversation error: {e}")
        return None


async def update_conversation_if_held(conversation_id: str, payload: dict, agent_id: str) -> str:
    """update_conversation for an agent's own bot's send (conversations.send_as_agent, must_hold): written only while
    the chat is still this agent's, in human mode and open, so a chat closed or moved meanwhile is never reopened or
    changed by it (CodeRabbit #282, round 9). "written"; "moved" when it no longer is (nothing written); "failed"
    when the database did not answer (logged)."""
    db = get_client()
    try:
        res = await _run_sync(
            lambda: db.table("conversations").update(payload)
            .eq("id", conversation_id)
            .eq("assigned_agent_id", agent_id)
            .eq("mode", "human")
            .in_("status", list(OPEN_STATUSES))
            .execute(),
            label="conversation_update",
        )
    except Exception as e:
        logger.error(f"[{conversation_id}] a held chat's update failed: {type(e).__name__} {_error_code(e) or e}")
        return "failed"
    return "written" if res.data else "moved"


async def update_conversation_keeping_receipts(
    conversation_id: str, payload: dict, receipt_keys: tuple[str, ...]
) -> Optional[dict]:
    """update_conversation for a payload carrying the whole metadata blob read a moment ago, without erasing a
    receipt another request merged in since (patch_conv_presence: the CRM button's metadata.crm_lead).

    The write lands only while the receipt keys its blob lacks are still absent on the row. If one appeared, it is
    read and put into the blob and the write goes again; after two such rounds it goes plainly (a receipt is written
    once per chat). Answers like update_conversation: the row, or None when the write failed (logged)."""
    meta = payload.get("metadata")
    if not isinstance(meta, dict):
        return await update_conversation(conversation_id, payload)
    try:
        db = get_client()
        for _attempt in (1, 2):
            absent = tuple(k for k in receipt_keys if k not in meta)
            if not absent:
                break
            body = {**payload, "metadata": meta}

            def _guarded(b=body, keys=absent):
                q = db.table("conversations").update(b).eq("id", conversation_id)
                for k in keys:
                    q = q.is_(f"metadata->>{k}", "null")
                return q.execute()

            # Idempotent: the same blob under the same guards lands the same way twice.
            res = await _run_sync(_guarded)
            if res.data:
                return res.data[0]
            cur = await _run_sync(
                lambda: db.table("conversations").select("metadata").eq("id", conversation_id).limit(1).execute()
            )
            rows = cur.data or []
            if not rows:
                return None  # no such chat: nothing to write
            now_meta = rows[0].get("metadata") if isinstance(rows[0].get("metadata"), dict) else {}
            carried = {k: now_meta[k] for k in absent if now_meta.get(k) is not None}
            if carried:
                logger.info(
                    f"[{conversation_id}] a receipt saved since the handoff's read is kept: {sorted(carried)}"
                )
            meta = {**meta, **carried}
        res = await _run_sync(
            lambda: db.table("conversations").update({**payload, "metadata": meta}).eq("id", conversation_id).execute()
        )
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"update_conversation_keeping_receipts error conv={conversation_id}: {type(e).__name__}: {e}")
        return None


async def update_conversation_if_clock_unchanged(
    conversation_id: str,
    payload: dict,
    *,
    clock: Optional[str],
    last_agent_message_at: Optional[str] = None,
    check_last_agent: bool = False,
    absent_keys: tuple[str, ...] = (),
    owner: Optional[str] = None,
) -> tuple[str, str]:
    """update_conversation, but only while the first-reply clock is what the caller read.

    update_conversation replaces the whole metadata blob. A handoff to the agent
    who already holds the chat writes back the copy it read, and two requests of
    one Take run side by side (a double click, a second tab, the gate's answer
    lost and found again): a copy read before the other request started the
    clock erases it, and a clock started after the agent's reply makes an
    answered chat look unanswered to the deadline sweep. A check on the copy
    cannot close the window between that read and this write; the WHERE clause
    can. The row is written only if metadata->>agent_assigned_at is still
    `clock` (absent when None) and, with check_last_agent, last_agent_message_at
    is still the value read.

    absent_keys: metadata keys the copy read did not have and that must not be
    lost if another request added them since (the CRM receipts, written by a
    server-side merge): the row is written only while they are still absent,
    so a stale copy never erases one. owner: only while assigned_agent_id is
    still this agent.

    Returns (outcome, code), never None:
      ("written", "")  the row matched and the payload is on it;
      ("changed", "")  the clock or the agent's last message moved since the
                       read: nothing written;
      ("failed", code) the write raised. Only the database's code is logged.
    """
    try:
        db = get_client()

        def _q():
            q = db.table("conversations").update(payload).eq("id", conversation_id)
            if clock is None:
                q = q.is_("metadata->>agent_assigned_at", "null")
            else:
                q = q.eq("metadata->>agent_assigned_at", clock)
            if check_last_agent:
                if last_agent_message_at is None:
                    q = q.is_("last_agent_message_at", "null")
                else:
                    q = q.eq("last_agent_message_at", last_agent_message_at)
            for key in absent_keys:
                q = q.is_(f"metadata->>{key}", "null")
            if owner is not None:
                q = q.eq("assigned_agent_id", owner)
            return q.execute()

        res = await _run_sync(_q, idempotent=False)
        return ("written", "") if res.data else ("changed", "")
    except Exception as e:
        code = _loggable_code(_error_code(e)) or "none"
        logger.error(
            f"[{conversation_id}] conditional conversation write failed "
            f"(code={code}, {type(e).__name__})"
        )
        return ("failed", code)


async def mark_needs_agent(conversation_id: str) -> tuple[str, str]:
    """The client asked for a person: status needs_agent, on an open conversation only.

    Returns (outcome, code), never None — "nothing to do" and "it broke"
    are different answers:
      ("queued", "")     the row is needs_agent now (or already was);
      ("not_open", "")   no open conversation has that id (closed, completed,
                         pending or gone): nothing to queue, nothing failed;
      ("failed", code)   the write raised. Before migration 052 every call
                         ends here: 'needs_agent' is too long for
                         varchar(10) (22001) and outside the CHECK (23514).
    Only the database's code is logged: the error's text can carry the
    refused row whole ("Failing row contains (…)": name, e-mail, phone).
    """
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("conversations")
            .update({"status": "needs_agent"})
            .eq("id", conversation_id)
            .in_("status", list(OPEN_STATUSES))
            .execute()
        )
        return ("queued", "") if res.data else ("not_open", "")
    except Exception as e:
        code = _loggable_code(_error_code(e)) or "none"
        logger.error(f"[{conversation_id}] needs_agent write failed (code={code}, {type(e).__name__})")
        return ("failed", code)


async def patch_conversation_presence(conversation_id: str, patch: dict) -> bool:
    """Merge ONLY these keys into metadata — no read, no full-blob write.

    The heartbeat runs 120×/hour per open widget. Reading the whole blob
    and writing it back would revert any flag another request claimed in
    between (closing_sent_at, confirmed_at, summary state…), and would
    cost a full conversation read every time. patch_conv_presence merges
    server-side under 029's no-touch discipline (migration 031)."""
    try:
        db = get_client()
        await _run_sync(
            lambda: db.rpc(
                "patch_conv_presence",
                {"p_conversation_id": conversation_id, "p_patch": patch},
            ).execute(),
            idempotent=False,
        )
        return True
    except Exception as e:
        # 031 not applied yet → skip the heartbeat rather than fall back
        # to a read-modify-write that could clobber a claim flag.
        logger.warning(
            f"patch_conv_presence unavailable conv={conversation_id} ({e}) — "
            "presence ping skipped (apply migrations/031_security_hardening.sql)"
        )
        return False


async def update_conversation_presence(conversation_id: str, metadata: dict) -> bool:
    """Presence-only metadata write that does NOT bump updated_at.

    Goes through the update_conv_presence PG function (migration 029) —
    SET LOCAL app.skip_touch makes trg_conversations_updated_at leave
    updated_at alone, so a widget open/close/heartbeat can't resurrect a
    ghost conversation to the top of updated_at-sorted lists. rpc is
    deliberate here (not CRUD): a PostgREST UPDATE cannot carry the
    transaction-local GUC. Falls back to the plain touching update when
    029 isn't applied yet, so presence never breaks on deploy order."""
    try:
        db = get_client()
        await _run_sync(
            lambda: db.rpc(
                "update_conv_presence",
                {"p_conversation_id": conversation_id, "p_metadata": metadata},
            ).execute()
        )
        return True
    except Exception as e:
        logger.warning(
            f"update_conv_presence rpc failed conv={conversation_id} ({e}) — "
            "falling back to touching update (apply migration 029)"
        )
        res = await update_conversation(conversation_id, {"metadata": metadata})
        return res is not None


# ════════════════════════════════════════════════════════════════
# ADMIN — LEADS
# ════════════════════════════════════════════════════════════════

async def get_leads(
    status: Optional[str] = None,
    tier: Optional[str] = None,
    tunnel: Optional[str] = None,
    search: Optional[str] = None,
    assigned_to: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    include_drafts: bool = False,
    reviewed_filter: Optional[str] = None,
    team_ids: Optional[list[str]] = None,
    crm_pending: bool = False,
) -> tuple[list, int]:
    """List leads with JOIN on conversations for contact details. Returns (rows, total_count).

    team_ids (Phase 2): non-empty ⇒ restrict to leads whose frozen team_id is
    in that set (supervisor scoping). ANDs with all other filters.

    crm_pending: the "CRM pending" work-list — leads the CRM never received
    and a human should look at: gold orphans (score>=70) OR anything the
    quality gate refused (crm_push_gate_reason set). Overrides the default
    created_in_crm=true view.
    """
    try:
        db = get_client()
        def _query(with_030_cols: bool = True):
            q = db.table("leads").select(
                "*, conversations!inner(visitor_name, visitor_email, visitor_phone, tunnel, assigned_agent_id)",
                count=list_count_mode()  # type: ignore[arg-type]
            )
            if reviewed_filter == "false":
                q = q.order("created_at", desc=False)
            else:
                q = q.order("score", desc=True)
            if crm_pending:
                q = q.or_("created_in_crm.is.null,created_in_crm.eq.false")
                if with_030_cols:
                    # Gold orphans OR gate-refused OR push-failed — a 40-69
                    # lead whose push failed must not vanish from every view.
                    q = q.or_(
                        "crm_push_gate_reason.not.is.null,"
                        "score.gte.70,"
                        "crm_push_attempts.gt.0"
                    )
                else:
                    q = q.gte("score", 70)
            elif not include_drafts:
                q = q.eq("created_in_crm", True)
            if team_ids:
                q = q.in_("team_id", team_ids)
            if status:  q = q.eq("status", status)
            if tier:    q = q.eq("tier", tier)
            if tunnel:  q = q.eq("conversations.tunnel", tunnel)
            if reviewed_filter == "true":
                q = q.eq("reviewed_by_qa", True)
            elif reviewed_filter == "false":
                q = q.eq("reviewed_by_qa", False)
            if search:
                q = q.or_(
                    f"conversations.visitor_name.ilike.%{search}%,"
                    f"conversations.visitor_email.ilike.%{search}%,"
                    f"origin_code.ilike.%{search}%,"
                    f"destination_code.ilike.%{search}%"
                )
            if assigned_to == "none":
                q = q.is_("conversations.assigned_agent_id", "null")
            elif assigned_to and assigned_to != "all":
                q = q.eq("conversations.assigned_agent_id", assigned_to)
            q = _hide_decoys(q, "leads")
            return q.range(offset, offset + limit - 1).execute()
        try:
            res = await _run_sync(_query)
        except Exception as col_err:
            _downgrade_decoy("leads", col_err)
            # 030 not applied → the work-list degrades to gold orphans only.
            if crm_pending and _is_missing_column_error(col_err):
                logger.warning(
                    "get_leads(crm_pending): 030 columns missing — gate "
                    "reasons unavailable (apply migrations/030_crm_lead_id.sql)"
                )
                res = await _run_sync(lambda: _query(with_030_cols=False))
            elif _is_missing_column_error(col_err) and not _decoy_filterable("leads"):
                # leads.is_decoy missing (038 not applied) — retry unfiltered.
                res = await _run_sync(_query)
            else:
                raise
        rows = []
        for row in (res.data or []):
            flat = dict(row)
            conv = flat.pop("conversations", {}) or {}
            flat["visitor_name"]  = conv.get("visitor_name")
            flat["visitor_email"] = conv.get("visitor_email")
            flat["visitor_phone"] = conv.get("visitor_phone")
            flat["assigned_agent_id"] = conv.get("assigned_agent_id")
            rows.append(flat)
        return rows, res.count or 0
    except Exception as e:
        logger.error(f"get_leads error: {e}")
        return [], 0


def _apply_leads_list_filters(
    q,
    *,
    status: Optional[str] = None,
    tier: Optional[str] = None,
    tunnel: Optional[str] = None,
    search: Optional[str] = None,
    assigned_to: Optional[str] = None,
    include_drafts: bool = False,
    reviewed_filter: Optional[str] = None,
    team_ids: Optional[list[str]] = None,
):
    if not include_drafts:
        q = q.eq("created_in_crm", True)
    if team_ids:
        q = q.in_("team_id", team_ids)
    if status:
        q = q.eq("status", status)
    if tier:
        q = q.eq("tier", tier)
    if tunnel:
        q = q.eq("conversations.tunnel", tunnel)
    if reviewed_filter == "true":
        q = q.eq("reviewed_by_qa", True)
    elif reviewed_filter == "false":
        q = q.eq("reviewed_by_qa", False)
    if search:
        q = q.or_(
            f"conversations.visitor_name.ilike.%{search}%,"
            f"conversations.visitor_email.ilike.%{search}%,"
            f"origin_code.ilike.%{search}%,"
            f"destination_code.ilike.%{search}%"
        )
    if assigned_to == "none":
        q = q.is_("conversations.assigned_agent_id", "null")
    elif assigned_to and assigned_to != "all":
        q = q.eq("conversations.assigned_agent_id", assigned_to)
    return q


async def get_leads_review_counts(
    status: Optional[str] = None,
    tier: Optional[str] = None,
    tunnel: Optional[str] = None,
    search: Optional[str] = None,
    assigned_to: Optional[str] = None,
    include_drafts: bool = False,
    team_ids: Optional[list[str]] = None,
) -> tuple[int, int]:
    """Return (reviewed_count, total_count) for QA progress bar."""
    try:
        db = get_client()

        def _count(reviewed_only: Optional[bool]) -> int:
            q = db.table("leads").select(
                "id, conversations!inner(tunnel, assigned_agent_id, visitor_name, visitor_email)",
                count="exact",  # type: ignore[arg-type]
            )
            q = _apply_leads_list_filters(
                q,
                status=status,
                tier=tier,
                tunnel=tunnel,
                search=search,
                assigned_to=assigned_to,
                include_drafts=include_drafts,
                reviewed_filter="true" if reviewed_only else None,
                team_ids=team_ids,
            )
            return q.limit(0).execute()

        total_res = await _run_sync(lambda: _count(None))
        reviewed_res = await _run_sync(lambda: _count(True))
        return reviewed_res.count or 0, total_res.count or 0
    except Exception as e:
        logger.error(f"get_leads_review_counts error: {e}")
        return 0, 0


async def get_lead_full(lead_id: str) -> Optional[dict]:
    """Full lead: lead + conversation contact info + route_segments."""
    try:
        db = get_client()
        lead_res = await _run_sync(
            lambda: db.table("leads")
            .select("*, conversations(visitor_name, visitor_email, visitor_phone, tunnel, metadata)")
            .eq("id", lead_id).single().execute()
        )
        if not lead_res.data:
            return None
        segs_res = await _run_sync(
            lambda: db.table("route_segments").select("*")
            .eq("lead_id", lead_id).order("segment_order", desc=False).execute()
        )
        from app.models.rows import observe_lead_row

        result = dict(lead_res.data)
        conv = result.pop("conversations", {}) or {}
        observe_lead_row(result)
        result["visitor_name"]  = conv.get("visitor_name")
        result["visitor_email"] = conv.get("visitor_email")
        result["visitor_phone"] = conv.get("visitor_phone")
        result["route_segments"] = segs_res.data or []
        return result
    except Exception as e:
        logger.error(f"get_lead_full error: {e}")
        return None


async def get_lead_link(lead_id: str) -> Optional[dict]:
    """A lead's id and its chat's, for a task made on the lead. None when
    there is no such lead; a read that fails is logged and RAISED, never
    None (rule 7): "no lead" is a 404, "couldn't look" must not be one."""
    def _q():
        return get_client().table("leads").select("id, conversation_id").eq("id", lead_id).limit(1).execute()

    try:
        res = await _run_sync(_q, label="tasks")
        rows = res.data or []
        return rows[0] if rows else None
    except Exception as e:
        logger.error(f"get_lead_link({lead_id}) failed: {e}")
        raise


async def update_lead(lead_id: str, payload: dict) -> Optional[dict]:
    """Update lead fields. Recalculates tier if score is modified."""
    try:
        db = get_client()
        if "score" in payload:
            s = payload["score"]
            payload["tier"] = "gold" if s >= 80 else "silver" if s >= 50 else "bronze"
        res = await _run_sync(lambda: db.table("leads").update(payload).eq("id", lead_id).execute())
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"update_lead error: {e}")
        return None


async def get_existing_lead_by_contact(
    email: Optional[str] = None,
    phone: Optional[str] = None,
) -> Optional[dict]:
    """The newest lead whose chat has this e-mail or this phone, with the chat's contact and agent; None when
    there is none. Raises when it cannot read, so the caller tells "none" from "couldn't look" (rule 7).

    The chat is an inner embed (a filter on it narrows the leads, not only the embed), and e-mail OR phone is one
    condition on the embed: a top-level or() cannot name an embedded column in PostgREST v12. Values inside it
    are quoted (chat_search.quoted): a comma in what was typed adds no condition."""
    if not email and not phone:
        return None
    from app.services.chat_search import quoted

    email_clean = email.lower().strip() if email else None
    phone_clean = phone.strip() if phone else None
    db_client = get_client()

    def _q():
        q = (
            db_client.table("leads")
            .select("*, conversations!inner(id, visitor_name, visitor_email, visitor_phone, assigned_agent_id, tunnel)")
            .order("created_at", desc=True)
            .limit(1)
        )
        if email_clean and phone_clean:
            q = q.or_(f"visitor_email.eq.{quoted(email_clean)},visitor_phone.eq.{quoted(phone_clean)}",
                      reference_table="conversations")
        elif email_clean:
            q = q.eq("conversations.visitor_email", email_clean)
        else:
            q = q.eq("conversations.visitor_phone", phone_clean)
        return q.execute()

    try:
        res = await _run_sync(_q)
    except Exception as e:
        logger.error(f"get_existing_lead_by_contact failed: {type(e).__name__}: {e}")
        raise
    if not (res and res.data):
        return None
    lead = dict(res.data[0])
    conv = lead.pop("conversations", {}) or {}
    lead["visitor_name"] = conv.get("visitor_name")
    lead["visitor_email"] = conv.get("visitor_email")
    lead["visitor_phone"] = conv.get("visitor_phone")
    lead["assigned_agent_id"] = conv.get("assigned_agent_id")
    lead["conversation_id"] = conv.get("id")
    lead["tunnel"] = conv.get("tunnel")
    return lead


async def mark_lead_created_in_crm(
    lead_id: str, crm_lead_id: Optional[str] = None, *,
    source: str = "push", set_by: Optional[str] = None, shape: Optional[str] = None,
) -> Optional[dict]:
    """Mark a lead as successfully created in the CRM system.
    Updates: created_in_crm=true, created_in_crm_at=NOW(), and — when the
    caller has the CRM's id (the proof) — crm_lead_id, clearing any gate
    refusal. Falls back without the 030 columns if the migration isn't
    applied yet.

    Then says how the lead got there, on its conversation (metadata.crm, merged
    server-side, no migration): source push (the system sent it, the panel's
    button included), cron (a scheduled job sent it) or manual (an agent pasted
    the id), who, when, and for a pasted id whether it looks like the CRM's own
    (shape). Until 21 Nov nothing told a pushed id from a pasted one. That note
    never fails the mark: a note that is not saved is counted
    (CRM_SOURCE_HEALTH) and logged."""
    try:
        db_client = get_client()
        from datetime import datetime
        payload: dict = {
            "created_in_crm": True,
            "created_in_crm_at": datetime.utcnow().isoformat(),
        }
        if crm_lead_id:
            payload["crm_lead_id"] = crm_lead_id
            payload["crm_push_gate_reason"] = None
        try:
            res = await _run_sync(
                lambda: db_client.table("leads").update(payload).eq("id", lead_id).execute()
            )
        except Exception as col_err:
            if crm_lead_id and _is_missing_column_error(col_err):
                logger.warning(
                    "mark_lead_created_in_crm: 030 columns missing — flag set "
                    "without crm_lead_id (apply migrations/030_crm_lead_id.sql)"
                )
                payload.pop("crm_lead_id", None)
                payload.pop("crm_push_gate_reason", None)
                res = await _run_sync(
                    lambda: db_client.table("leads").update(payload).eq("id", lead_id).execute()
                )
            else:
                raise
        if not res.data:
            # A successful UPDATE that matched NOTHING. Until today this
            # returned None with no log at all, indistinguishable from a
            # database error — and the two callers that ignore the return
            # value turned it into six CRM records for one client. Whatever
            # the cause (a lead_id that no longer resolves, a row the write
            # cannot see), it must announce itself.
            logger.error(
                f"mark_lead_created_in_crm: UPDATE matched NO ROW for "
                f"lead_id={lead_id} crm_lead_id={crm_lead_id} — the CRM row "
                "exists but our flag does not. This lead WILL be re-pushed."
            )
            return None
        row = res.data[0]
        await _note_crm_source(row, source=source, set_by=set_by, shape=shape)
        return row
    except Exception as e:
        logger.error(f"mark_lead_created_in_crm error: {e}")
        return None


CRM_SOURCE_HEALTH: dict[str, int] = {"push": 0, "cron": 0, "manual": 0, "odd_shape": 0, "not_noted": 0}


async def _note_crm_source(lead_row: dict, *, source: str, set_by: Optional[str], shape: Optional[str]) -> None:
    """metadata.crm on the lead's conversation: {source, set_by, set_at, shape}. Never raises."""
    from app.flags import flag

    if not flag("CRM_SOURCE_RECORD", True):
        return
    conv_id = lead_row.get("conversation_id") if isinstance(lead_row, dict) else None
    if not conv_id:
        return
    note = {"source": source if source in ("push", "cron", "manual") else "push",
            "set_by": set_by, "set_at": datetime.now(timezone.utc).isoformat()}
    if shape:
        note["shape"] = shape
    CRM_SOURCE_HEALTH[note["source"]] += 1
    if shape == "odd":
        CRM_SOURCE_HEALTH["odd_shape"] += 1
    saved = False
    try:
        saved = await patch_conversation_presence(conv_id, {"crm": note})
    except Exception as e:
        saved = False
        logger.warning(f"[crm-source] {conv_id}: note not saved ({type(e).__name__}: {e})")
    if not saved:
        CRM_SOURCE_HEALTH["not_noted"] += 1
        logger.warning(f"[crm-source] {conv_id}: how the lead reached the CRM was not noted ({note['source']})")


async def update_lead_crm_push_state(
    lead_id: str,
    gate_reason: Optional[str] = None,
    bump_attempts_from: Optional[int] = None,
) -> None:
    """Record visible push state on the lead: the gate refusal reason
    and/or the backstop's attempt counter. Never raises; missing 030
    columns degrade to a warning (the health counters still moved)."""
    payload: dict = {}
    if gate_reason is not None:
        payload["crm_push_gate_reason"] = gate_reason
    if bump_attempts_from is not None:
        payload["crm_push_attempts"] = bump_attempts_from + 1
    if not payload:
        return
    try:
        db_client = get_client()
        await _run_sync(
            lambda: db_client.table("leads").update(payload).eq("id", lead_id).execute()
        )
    except Exception as e:
        if _is_missing_column_error(e):
            logger.warning(
                "update_lead_crm_push_state: 030 columns missing — apply "
                "migrations/030_crm_lead_id.sql"
            )
        else:
            logger.error(f"update_lead_crm_push_state error: {e}")


async def get_crm_orphan_leads(
    min_score: int = 70,
    older_than_iso: str = "",
    younger_than_iso: str = "",
    max_attempts: int = 3,
    limit: int = 20,
    offset: int = 0,
) -> list[dict]:
    """Gold leads the CRM never received: score>=min, flag false/null,
    created inside (younger_than, older_than] — the backstop's auto
    window. Attempt-capped so a permanently failing lead stops burning
    CRM calls and stays visible in the work-list instead. Newest first,
    `limit` rows from `offset`: the backstop pages past the leads it may
    not send (an agent's chat), so they never use up its page."""
    try:
        db_client = get_client()

        def _q():
            q = (
                db_client.table("leads")
                .select("*")
                .gte("score", min_score)
                .or_("created_in_crm.is.null,created_in_crm.eq.false")
                .lt("crm_push_attempts", max_attempts)
                .order("created_at", desc=True)
                .order("id")
                .range(offset, offset + limit - 1)
            )
            if older_than_iso:
                q = q.lt("created_at", older_than_iso)
            if younger_than_iso:
                q = q.gt("created_at", younger_than_iso)
            return q.execute()

        res = await _run_sync(_q, label="cron")
        return res.data or []
    except Exception as e:
        if _is_missing_column_error(e):
            logger.warning(
                "get_crm_orphan_leads: 030 columns missing — backstop idle "
                "until migrations/030_crm_lead_id.sql is applied"
            )
        else:
            logger.error(f"get_crm_orphan_leads error: {e}")
        return []


# ════════════════════════════════════════════════════════════════
# ADMIN — KNOWLEDGE BASE
# ════════════════════════════════════════════════════════════════

async def get_kb_categories(tunnel: Optional[str] = None) -> list:
    """KB categories with article count per category.

    A failed read raises: an empty list means the knowledge base has no
    categories, never that the database didn't answer."""
    try:
        db = get_client()
        def _query():
            q = db.table("kb_categories").select("*, kb_entries(count)").order("sort_order")
            if tunnel:
                q = q.eq("tunnel", tunnel)
            return q.execute()
        res = await _run_sync(_query)
        result = []
        for row in (res.data or []):
            flat = dict(row)
            entries = flat.pop("kb_entries", []) or []
            flat["entry_count"] = entries[0].get("count", 0) if entries else 0
            result.append(flat)
        return result
    except Exception as e:
        logger.error(f"get_kb_categories error: {e}")
        raise


async def get_kb_entries(
    tunnel: Optional[str] = None,
    category_id: Optional[str] = None,
    is_active: Optional[bool] = None,
    limit: int = 100,
) -> list:
    """KB entries, newest change first. A failed read raises: an empty list
    means there are no entries, never that the database didn't answer."""
    try:
        db = get_client()
        def _query():
            q = db.table("kb_entries").select("*").order("updated_at", desc=True)
            if tunnel:      q = q.eq("tunnel", tunnel)
            if category_id: q = q.eq("category_id", category_id)
            if is_active is not None: q = q.eq("is_active", is_active)
            return q.limit(limit).execute()
        res = await _run_sync(_query)
        return res.data or []
    except Exception as e:
        logger.error(f"get_kb_entries error: {e}")
        raise


async def create_kb_entry(payload: dict) -> Optional[dict]:
    try:
        db = get_client()
        res = await _run_sync(lambda: db.table("kb_entries").insert(payload).execute(), idempotent=False)
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"create_kb_entry error: {e}")
        return None


async def update_kb_entry(entry_id: str, payload: dict) -> Optional[dict]:
    try:
        db = get_client()
        res = await _run_sync(lambda: db.table("kb_entries").update(payload).eq("id", entry_id).execute())
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"update_kb_entry error: {e}")
        return None


async def delete_kb_entry(entry_id: str) -> bool:
    try:
        db = get_client()
        await _run_sync(lambda: db.table("kb_entries").delete().eq("id", entry_id).execute())
        return True
    except Exception as e:
        logger.error(f"delete_kb_entry error: {e}")
        return False


# ════════════════════════════════════════════════════════════════
# ADMIN — USERS
# ════════════════════════════════════════════════════════════════

async def get_users(
    role: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    team_ids: Optional[list[str]] = None,
    include_self_id: Optional[str] = None,
) -> tuple[list, int]:
    """List users with filters. Returns (rows, total_count).

    team_ids (Phase 2): non-empty ⇒ restrict to members whose team_id is in
    that set (supervisor/PM scoping), OR the caller themselves
    (include_self_id) so a supervisor without a team_id still sees their own
    row. ANDs with role/search.
    """
    db = get_client()
    def _query(with_chat_enabled: bool = True):
        _cols = (
            "id,email,name,role,tunnel_scope,avatar_url,is_active,"
            "last_seen_at,phone,team_id,created_at,updated_at"
        )
        if with_chat_enabled and _chat_enabled_column_available():
            # 033: the panel renders the management toggle from this list.
            _cols += ",chat_enabled"
        q = db.table("users").select(
            _cols,
            count="exact",  # type: ignore[arg-type]
        ).order("created_at", desc=True)
        if role:    q = q.eq("role", role)
        if team_ids:
            _in = ",".join(team_ids)
            if include_self_id:
                q = q.or_(f"team_id.in.({_in}),id.eq.{include_self_id}")
            else:
                q = q.in_("team_id", team_ids)
        if search:
            # Quoted, LIKE wildcards literal (hole A, 21 Nov): "Smith, John" is one search, not two filters.
            from app.services.chat_search import contains
            q = q.or_(f"{contains('name', search)},{contains('email', search)}")
        q = _hide_decoys(q, "users")
        return q.range(offset, offset + limit - 1).execute()
    try:
        res = await _run_sync(_query)
    except Exception as _e:
        if not _is_missing_column_error(_e):
            raise           # not a missing-column error — surface it
        _downgrade_chat_enabled(_e)
        _downgrade_decoy("users", _e)
        # Again without the column(s) just downgraded, and only those: a
        # missing is_decoy must not cost the list its chat_enabled (the panel
        # would show every chat toggle as on).
        res = await _run_sync(_query)
    return res.data or [], res.count or 0


# Rule 7. get_user_by_email answers None for "no such address" AND for a read
# that failed, and sign-in told real agents "No matching BBC account" /
# "Invalid email or password" for the second — 48 times in the week before the
# HTTP/1.1 switch (3-9 Nov 2026), each counted as a failed attempt against the
# office's one IP. Why the last None was returned is kept per request: a
# context variable, so two sign-ins at the same moment cannot read each
# other's.
_USER_LOOKUP_FAILED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "user_lookup_failed", default=False
)
USER_LOOKUP_HEALTH: dict = {"failed": 0}


def user_lookup_failed() -> bool:
    """True when this request's last get_user_by_email returned None because
    the users table could not be read — not because the address is unknown."""
    return _USER_LOOKUP_FAILED.get()


def _is_no_rows(exc: Exception) -> bool:
    """PostgREST's answer to .single() when nothing matches: its code,
    PGRST116, never the error's text (which can quote the address asked for)."""
    code = getattr(exc, "code", None)
    return isinstance(code, str) and code.strip() == "PGRST116"


async def get_user_by_email(email: str) -> Optional[dict]:
    """Get single user by email for login.

    None means "no such address" — or that the read failed; user_lookup_failed()
    says which, right after the call."""
    _USER_LOOKUP_FAILED.set(False)
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("users").select("*").eq("email", email).single().execute()
        )
        return res.data if res.data else None
    except Exception as e:
        if _is_no_rows(e):
            # An address nobody has: the ordinary answer, not an error — and
            # no ERROR line for it (the caller logs the refusal it turns into).
            return None
        _USER_LOOKUP_FAILED.set(True)
        USER_LOOKUP_HEALTH["failed"] += 1
        # The kind of error and the database's code, never its text: an error
        # about this request can quote the address that was looked up.
        logger.error(
            f"get_user_by_email error: {type(e).__name__} "
            f"{_loggable_code(_error_code(e))}".rstrip()
        )
        return None


async def get_user_by_id(user_id: str) -> Optional[dict]:
    """Get single user by id."""
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("users").select("*").eq("id", user_id).single().execute(),
            label="heartbeat",
        )
        return res.data if res.data else None
    except Exception as e:
        logger.error(f"get_user_by_id error: {e}")
        return None


async def get_conversation_agent_identity(conversation_id: str) -> Optional[dict]:
    """Display identity of the operator on this conversation: {name, avatar_url}.

    Used to label operator messages in the widget. Falls back to the engaged
    operator when the conversation has already been handed back to the AI
    (assigned_agent_id cleared but metadata.engaged_agent_id survives).
    Returns None when no operator has ever handled the conversation.
    """
    conv = await get_conversation_simple(conversation_id)
    if not conv:
        return None
    agent_id = conv.get("assigned_agent_id") or (
        (conv.get("metadata") or {}).get("engaged_agent_id")
    )
    if not agent_id:
        return None
    agent = await get_user_by_id(agent_id)
    if not agent:
        return None
    return {
        "name": agent.get("name") or "Consultant",
        "avatar_url": agent.get("avatar_url"),
    }


def _user_display_name(user: Optional[dict]) -> Optional[str]:
    if not user:
        return None
    return user.get("name") or user.get("email")


async def get_users_by_ids(user_ids: list[str]) -> dict[str, dict]:
    """Batch-fetch users by id — one query for list enrichment."""
    unique = list({uid for uid in user_ids if uid})
    if not unique:
        return {}
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("users").select("id, name, email").in_("id", unique).execute()
        )
        return {row["id"]: row for row in (res.data or [])}
    except Exception as e:
        logger.error(f"get_users_by_ids error: {e}")
        return {}


def _compute_agent_state(
    assigned_id: Optional[str],
    engaged_id: Optional[str],
    mode: str,
) -> str:
    if assigned_id:
        return "active"
    if engaged_id and mode == "ai":
        return "fallback"
    return "ai_only"


def _enrich_row_agent_fields(row: dict, users: dict[str, dict]) -> None:
    assigned_id = row.get("assigned_agent_id")
    meta = row.get("metadata") or {}
    engaged_id = meta.get("engaged_agent_id")
    if assigned_id:
        row["assigned_agent_name"] = _user_display_name(users.get(assigned_id))
        row["engaged_agent_name"] = None
    elif engaged_id:
        row["assigned_agent_name"] = None
        row["engaged_agent_name"] = _user_display_name(users.get(engaged_id))
    else:
        row["assigned_agent_name"] = None
        row["engaged_agent_name"] = None
    row["agent_state"] = _compute_agent_state(
        assigned_id, engaged_id, row.get("mode") or "ai"
    )


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _sticky_agent_id(conv: dict) -> Optional[str]:
    """Operator who owns the chat from first spoken message.

    Production stores this as metadata.engaged_agent_id. The design contract
    calls it sticky_agent_id — accept either key so derivation stays honest.
    """
    meta = conv.get("metadata") or {}
    return meta.get("engaged_agent_id") or meta.get("sticky_agent_id") or None


def _lead_is_complete(lead: Optional[dict], conv: dict) -> bool:
    """CRM-ready per get_missing_fields(for_crm=True): route + passengers +
    departure date + contact. Same bar the manual "Create Lead" button and
    check_crm_ready use — `completed` means a real, submittable lead exists.
    """
    if not isinstance(lead, dict) or not lead:
        return False
    from app.models.lead import get_missing_fields

    return len(get_missing_fields(lead, conv, for_crm=True)) == 0


def derive_conversation_tag(
    conv: dict,
    *,
    quiet_minutes: Optional[int] = None,
    now: Optional[datetime] = None,
    lead: Optional[dict] = None,
) -> str:
    """Auto-derived supervisor tag. Never stored; recomputed from state.

    Two independent axes, per the "no Inactive tab" redesign: `status`
    (active/closed) is the lifecycle STATE; this function returns the
    OUTCOME/ownership tag, orthogonal to it. Six possible values:

      AI/customer-outcome tags (#159 — this PR):
        no_engagement — contact left, customer wrote ZERO messages. GLOBAL:
                         no operator was ever involved, so callers must NOT
                         team-scope this one (see get_conversations).
        completed     — customer wrote AND the lead is CRM-ready (route +
                         dates + contact). A good, complete lead.
        abandoned     — (was "inactive" in #158) operator-owned chat, customer
                         went quiet after we replied. Team-scoped like the
                         tags below. Requires an operator (sticky/last_agent)
                         so plain AI-abandoned chats aren't double-flagged —
                         those already go through the abandoned-CRM cron.

      Operator tags (#158 — unchanged):
        fresh      — no operator has spoken yet (AI may have)
        main_queue — returned to sticky operator (came back / needs them)
        active     — sticky operator, live with them

    Precedence: no_engagement and completed are checked first — they're
    terminal outcomes that matter regardless of who's currently on the chat.
    Then abandoned/fresh/main_queue/active, unchanged from #158.
    """
    from config.settings import settings as _settings

    quiet = quiet_minutes if quiet_minutes is not None else _settings.inactive_quiet_minutes
    now_dt = now or datetime.now(timezone.utc)
    status = conv.get("status") or "active"
    mode = conv.get("mode") or "ai"
    sticky = _sticky_agent_id(conv)
    last_user = _parse_iso_dt(conv.get("last_user_message_at"))
    last_agent = _parse_iso_dt(conv.get("last_agent_message_at"))
    last_reply = _parse_iso_dt(conv.get("last_reply_at"))
    assigned = conv.get("assigned_agent_id")

    has_customer_message = last_user is not None
    has_full_contact = bool(
        conv.get("visitor_name") and conv.get("visitor_phone") and conv.get("visitor_email")
    )
    lead = lead if lead is not None else conv.get("lead")

    # no_engagement: contact present, customer NEVER wrote. No operator, no
    # team — this is checked before anything operator-related.
    if not has_customer_message and has_full_contact:
        return "no_engagement"

    # completed: a real, CRM-ready lead — outranks the live-state tags below
    # (a finished good outcome is worth flagging even if still being chatted).
    if has_customer_message and _lead_is_complete(lead, conv):
        return "completed"

    # abandoned: customer silence after our side replied. Requires an operator
    # to have spoken (sticky/last_agent) so plain AI-abandoned chats aren't
    # double-flagged (those already go through the abandoned-CRM cron).
    if (
        status != "closed"
        and (sticky or last_agent)
        and last_user
        and last_reply
        and last_reply >= last_user
        and (now_dt - last_user).total_seconds() >= quiet * 60
    ):
        return "abandoned"

    if not sticky and not last_agent:
        return "fresh"

    # Main Queue: sticky exists, chat is back on their plate (not live human).
    customer_returned = bool(
        last_user and last_agent and last_user > last_agent
    )
    awaiting_sticky = (
        status == "needs_agent"
        or (mode == "ai" and sticky and (not assigned or customer_returned))
    )
    if awaiting_sticky:
        return "main_queue"

    return "active"


# The presence rule lives in app.services.client_presence (pure, no database);
# re-exported here for the callers that read it from this module.
from app.services.client_presence import (  # noqa: E402,F401
    PRESENCE_CLOSE_AFTER_SECONDS,
    PRESENCE_LEAVE_GRACE_SECONDS,
    PRESENCE_LEFT_SECONDS,
    PRESENCE_STALE_SECONDS,
    PRESENCE_V2_KEYS,
    client_left,
    derive_effective_presence,
    presence_changes_in,
)


def attach_effective_presence(row: dict, now: Optional[datetime] = None) -> dict:
    """Stamp the derived presence onto the ROW (never into `metadata`).

    metadata is written back to the DB elsewhere; a derived, read-time
    value living inside it would eventually be persisted as if the client
    had reported it."""
    meta = row.get("metadata")
    if not isinstance(meta, dict):
        return row
    effective, age = derive_effective_presence(
        meta, now, row.get("last_user_message_at")
    )
    if effective is not None:
        row["client_presence"] = effective
    if age is not None:
        row["client_presence_age_seconds"] = age
    return row


def attach_derived_tag(
    row: dict, *, quiet_minutes: Optional[int] = None, lead: Optional[dict] = None
) -> dict:
    """Mutate a conversation row with `tag` (and keep request_id if lead present)."""
    row["tag"] = derive_conversation_tag(row, quiet_minutes=quiet_minutes, lead=lead)
    row_lead = row.get("lead")
    if isinstance(row_lead, dict) and row_lead.get("id"):
        row["request_id"] = row_lead["id"]
    elif row.get("request_id") is None:
        row.setdefault("request_id", None)
    return row


async def enrich_conversations_agent_info(rows: list[dict]) -> list[dict]:
    """Add assigned_agent_name, engaged_agent_name, agent_state to conversation rows."""
    if not rows:
        return rows
    agent_ids: set[str] = set()
    for row in rows:
        if row.get("assigned_agent_id"):
            agent_ids.add(row["assigned_agent_id"])
        eid = (row.get("metadata") or {}).get("engaged_agent_id")
        if eid:
            agent_ids.add(eid)
    users = await get_users_by_ids(list(agent_ids))
    for row in rows:
        _enrich_row_agent_fields(row, users)
    return rows


async def create_user(payload: dict) -> Optional[dict]:
    """Create a new user (for invite flow)."""
    try:
        db = get_client()
        res = await _run_sync(lambda: db.table("users").insert(payload).execute(), idempotent=False)
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"create_user error: {e}")
        return None


async def update_user(user_id: str, payload: dict) -> Optional[dict]:
    try:
        db = get_client()
        res = await _run_sync(lambda: db.table("users").update(payload).eq("id", user_id).execute())
        # Ready, a role, a scope: the heartbeat must not answer from the row it wrote before.
        from app.services import agent_presence
        agent_presence.forget(user_id)
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"update_user error: {e}")
        return None


async def bump_token_version(user_id: str) -> None:
    """Invalidate a user's live sessions (role/scope change, deactivation).

    Read, then compare-and-set: the write applies only over the version just
    read. That is what lets it be retried after a dropped connection (the
    write may have landed before the drop): a second try over a version that
    already moved matches nothing and can never step it back over a newer
    bump. Matching nothing is success either way — the version moved past
    the one read, which is all a bump has to do.
    A missing token_version column is tolerated (feature inert until 039);
    any other failure raises, so the caller can say the sessions are still
    live instead of reporting a clean demotion."""
    try:
        db = get_client()
        cur = await _run_sync(
            lambda: db.table("users").select("token_version").eq("id", user_id).limit(1).execute()
        )
        rows = getattr(cur, "data", None) or []
        if not rows:
            return  # no such user: no session to invalidate
        seen = int(rows[0].get("token_version") or 0)
        await _run_sync(
            lambda: db.table("users").update({"token_version": seen + 1})
            .eq("id", user_id).eq("token_version", seen).execute(),
            idempotent=True,
        )
    except Exception as e:
        if _is_missing_column_error(e):
            logger.warning("[token-version] users.token_version missing — apply 039")
            return
        logger.error(f"bump_token_version error: {type(e).__name__}: {e}")
        raise
    finally:
        try:
            from app.security.token_version import invalidate_cache
            invalidate_cache(user_id)
        except Exception as _e:  # noqa: silent — cache invalidation is best-effort
            logger.debug(f"token_version cache invalidate skipped: {type(_e).__name__}")


async def create_user_access_audit(payload: dict) -> Optional[dict]:
    """Record access rights change for a user."""
    try:
        db = get_client()
        res = await _run_sync(lambda: db.table("user_access_audit").insert(payload).execute(), idempotent=False)
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"create_user_access_audit error: {e}")
        return None


async def get_user_access_audit(target_user_id: str, limit: int = 50) -> list:
    """Get recent access-rights history for a specific user."""
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("user_access_audit")
            .select("*, actor:users!changed_by_user_id(name,email)")
            .eq("target_user_id", target_user_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        rows = []
        for row in (res.data or []):
            flat = dict(row)
            actor = flat.pop("actor", {}) or {}
            flat["changed_by_name"] = actor.get("name")
            flat["changed_by_email"] = actor.get("email")
            rows.append(flat)
        return rows
    except Exception as e:
        logger.error(f"get_user_access_audit error: {e}")
        return []


# ════════════════════════════════════════════════════════════════
# TEAMS (Phase 1 — model + admin CRUD; no team filtering yet)
# ════════════════════════════════════════════════════════════════

async def create_team(payload: dict) -> Optional[dict]:
    """Insert a team row. Caller sets name/created_by/etc. Returns row or None."""
    try:
        db = get_client()
        data = dict(payload)
        now_iso = datetime.now(timezone.utc).isoformat()
        data.setdefault("created_at", now_iso)
        data["updated_at"] = now_iso
        res = await _run_sync(lambda: db.table("teams").insert(data).execute(), idempotent=False)
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"create_team error: {e}")
        return None


async def update_team(team_id: str, payload: dict) -> Optional[dict]:
    """Patch a team row. Always stamps updated_at from Python. Returns row or None."""
    try:
        db = get_client()
        data = dict(payload)
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        res = await _run_sync(
            lambda: db.table("teams").update(data).eq("id", team_id).execute()
        )
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"update_team error: {e}")
        return None


async def get_teams(
    is_active: Optional[bool] = None,
    pm_id: Optional[str] = None,
    supervisor_id: Optional[str] = None,
) -> list:
    """List teams, optionally filtered by active flag / pm / supervisor."""
    try:
        db = get_client()

        def _q():
            q = db.table("teams").select("*").order("created_at", desc=True)
            if is_active is not None:
                q = q.eq("is_active", is_active)
            if pm_id:
                q = q.eq("pm_id", pm_id)
            if supervisor_id:
                q = q.eq("supervisor_id", supervisor_id)
            return q.execute()

        res = await _run_sync(_q)
        return res.data or []
    except Exception as e:
        logger.error(f"get_teams error: {e}")
        return []


async def get_team(team_id: str) -> Optional[dict]:
    """Fetch a single team by id."""
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("teams").select("*").eq("id", team_id).single().execute()
        )
        return res.data if res.data else None
    except Exception as e:
        logger.error(f"get_team error: {e}")
        return None


# ── Phase 2: team-scope resolution (fail-closed) ─────────────────
# All three log-and-return-[] on error. Combined with the API layer's
# "no team_ids ⇒ empty result" rule, a DB error yields "see nothing",
# never "see everything".

async def get_team_ids_for_supervisor(user_id: str) -> list[str]:
    """Active team ids supervised by this user (teams.supervisor_id = user_id)."""
    if not user_id:
        return []
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("teams")
            .select("id")
            .eq("supervisor_id", user_id)
            .eq("is_active", True)
            .execute()
        )
        return [r["id"] for r in (res.data or []) if r.get("id")]
    except Exception as e:
        logger.error(f"get_team_ids_for_supervisor error: {e}")
        return []


async def get_team_ids_for_pm(user_id: str) -> list[str]:
    """Active team ids managed by this project_manager (teams.pm_id = user_id)."""
    if not user_id:
        return []
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("teams")
            .select("id")
            .eq("pm_id", user_id)
            .eq("is_active", True)
            .execute()
        )
        return [r["id"] for r in (res.data or []) if r.get("id")]
    except Exception as e:
        logger.error(f"get_team_ids_for_pm error: {e}")
        return []


async def get_operator_ids_for_teams(team_ids: list[str]) -> list[str]:
    """User ids whose team_id is in the given set (team members)."""
    if not team_ids:
        return []
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("users")
            .select("id")
            .in_("team_id", team_ids)
            .execute()
        )
        return [r["id"] for r in (res.data or []) if r.get("id")]
    except Exception as e:
        logger.error(f"get_operator_ids_for_teams error: {e}")
        return []


async def set_user_team(user_id: str, team_id: Optional[str]) -> Optional[dict]:
    """Assign (or clear, when team_id is None) a user's team membership."""
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("users")
            .update({"team_id": team_id})
            .eq("id", user_id)
            .execute()
        )
        # The heartbeat reads the queue for the team in the row it last wrote.
        from app.services import agent_presence
        agent_presence.forget(user_id)
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"set_user_team error: {e}")
        return None


async def count_team_members(team_id: str) -> int:
    """Count users whose team_id references this team."""
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("users")
            .select("id", count="exact")  # type: ignore[arg-type]
            .eq("team_id", team_id)
            .limit(0)
            .execute()
        )
        return res.count or 0
    except Exception as e:
        logger.error(f"count_team_members error: {e}")
        return 0


def hash_invite_token(token: str) -> str:
    """Invite links are stored as SHA-256 (PR-14): a leaked table row can no
    longer set someone's password. The link itself still carries the raw
    token; only its hash is written."""
    import hashlib
    return hashlib.sha256((token or "").encode()).hexdigest()


def _invite_keys(token: str) -> list[str]:
    """What a presented token may be stored as: its hash, or — for a link
    minted before PR-14 and still inside its 30 minutes — the raw value.

    Never the raw value when the token is itself hash-shaped (64 hex): the
    stored hash presented as a token must not match its own row through the
    legacy fallback (review fix — a leaked row would otherwise still set a
    password). Generated tokens are url-safe base64, never 64 hex."""
    t = token or ""
    if re.fullmatch(r"[0-9a-f]{64}", t):
        return [hash_invite_token(t)]
    return [hash_invite_token(t), t]


async def create_invite_token(payload: dict) -> Optional[dict]:
    """Create one-time invite token row. The token is stored hashed."""
    try:
        db = get_client()
        payload = dict(payload)
        if payload.get("token"):
            payload["token"] = hash_invite_token(payload["token"])
        res = await _run_sync(lambda: db.table("invite_tokens").insert(payload).execute(), idempotent=False)
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"create_invite_token error: {e}")
        return None


async def invalidate_active_invite_tokens(
    user_id: str, purpose: str = "set_password", except_token: str | None = None
) -> int:
    """Invalidate previous unused tokens for a user (single active link policy).

    except_token spares the link that was JUST minted: callers now create
    the new token first and invalidate afterwards, so a failed create can
    no longer leave an operator with no valid link at all."""
    try:
        db = get_client()
        now_iso = datetime.now(timezone.utc).isoformat()
        res = await _run_sync(
            lambda: db.table("invite_tokens")
            .update({"used_at": now_iso})
            .eq("user_id", user_id)
            .eq("purpose", purpose)
            .is_("used_at", "null")
            .neq("token", hash_invite_token(except_token) if except_token else "")
            .execute()
        )
        return len(res.data or [])
    except Exception as e:
        logger.error(f"invalidate_active_invite_tokens error: {e}")
        return 0


async def diagnose_invite_token(token: str, purpose: str = "set_password") -> str:
    """WHY a token failed: expired | used | superseded | unknown.

    "Invite link expired or invalid" for all four made every failure look
    like the operator's fault. The reason decides what the page tells
    them to do next — and only one of the four is worth re-issuing."""
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("invite_tokens")
            .select("used_at, expires_at, user_id, created_at")
            .in_("token", _invite_keys(token))
            .eq("purpose", purpose)
            .limit(1)
            .execute()
        )
        row = (res.data or [None])[0]
        if not row:
            return "unknown"
        if row.get("used_at"):
            # used_at is ALSO how a re-invite retires the older links
            # (invalidate_active_invite_tokens). An account that still has no
            # password never used this one: a newer link replaced it, and
            # "Sign in with your password" would send them to a dead end.
            uid = row.get("user_id")
            if not uid:
                return "used"
            has_pw = await _run_sync(
                lambda: db.table("users")
                .select("id")
                .eq("id", uid)
                .not_.is_("password_hash", "null")
                .limit(1)
                .execute()
            )
            return "used" if (has_pw.data or []) else "superseded"
        now = datetime.now(timezone.utc)
        try:
            exp = datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            return "unknown"
        if exp <= now:
            # A NEWER token for the same user means this one was replaced
            # by a re-invite, not simply left to rot.
            newer = await _run_sync(
                lambda: db.table("invite_tokens")
                .select("id")
                .eq("user_id", row.get("user_id"))
                .eq("purpose", purpose)
                .gt("created_at", row.get("created_at") or "")
                .limit(1)
                .execute()
            )
            return "superseded" if (newer.data or []) else "expired"
        return "unknown"
    except Exception as e:
        logger.error(f"diagnose_invite_token error: {e}")
        return "unknown"


async def find_recent_invite_token(
    user_id: str, purpose: str = "set_password", within_seconds: int = 5
) -> Optional[dict]:
    """A token minted for this user seconds ago — a double-clicked Invite
    button must not mint twins (Kate got two 240ms apart, and the second
    silently invalidated the one in her email)."""
    try:
        db = get_client()
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=within_seconds)
        ).isoformat()
        res = await _run_sync(
            lambda: db.table("invite_tokens")
            .select("*")
            .eq("user_id", user_id)
            .eq("purpose", purpose)
            .is_("used_at", "null")
            .gte("created_at", cutoff)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        return (res.data or [None])[0]
    except Exception as e:
        logger.error(f"find_recent_invite_token error: {e}")
        return None


async def get_valid_invite_token(token: str, purpose: str = "set_password") -> Optional[dict]:
    """Return invite token row only if unused and not expired."""
    try:
        db = get_client()
        now_iso = datetime.now(timezone.utc).isoformat()
        res = await _run_sync(
            lambda: db.table("invite_tokens")
            .select("*")
            .in_("token", _invite_keys(token))
            .eq("purpose", purpose)
            .is_("used_at", "null")
            .gt("expires_at", now_iso)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"get_valid_invite_token error: {e}")
        return None


async def mark_invite_token_used(token: str) -> Optional[dict]:
    """Mark token as consumed (first successful use)."""
    try:
        db = get_client()
        now_iso = datetime.now(timezone.utc).isoformat()
        res = await _run_sync(
            lambda: db.table("invite_tokens")
            .update({"used_at": now_iso})
            .in_("token", _invite_keys(token))
            .is_("used_at", "null")
            .execute()
        )
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"mark_invite_token_used error: {e}")
        return None


async def consume_valid_invite_token(token: str, purpose: str = "set_password") -> Optional[dict]:
    """Atomically consume invite token if still unused and not expired."""
    try:
        db = get_client()
        now_iso = datetime.now(timezone.utc).isoformat()
        res = await _run_sync(
            lambda: db.table("invite_tokens")
            .update({"used_at": now_iso})
            .in_("token", _invite_keys(token))
            .eq("purpose", purpose)
            .is_("used_at", "null")
            .gt("expires_at", now_iso)
            .execute()
        )
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"consume_valid_invite_token error: {e}")
        return None


# ════════════════════════════════════════════════════════════════
# PIPELINE RUNS — recording
# ════════════════════════════════════════════════════════════════

# pipeline_runs.steps (migration 063): the turn's trace. A database without the column gets the row it always got.
#   written          rows stored (with or without the trace)
#   failed           rows that could not be stored at all
#   steps_refused    times the database said it has no `steps` column (the row was then stored without it)
#   steps_left_out   rows stored without the trace while the column is known to be missing
PIPELINE_RUN_HEALTH: dict = {"written": 0, "failed": 0, "steps_refused": 0, "steps_left_out": 0}
_pipeline_steps_refused_at: Optional[float] = None


def _pipeline_steps_usable() -> bool:
    """Optimistic: True unless the database refused the column less than OPTIONAL_COLUMNS_RETRY_SECONDS ago. Applying
    the migration heals without a redeploy: the next row after the wait carries the trace again."""
    at = _pipeline_steps_refused_at
    return at is None or time.time() - at >= OPTIONAL_COLUMNS_RETRY_SECONDS


def pipeline_run_status() -> dict:
    """For /health/detail: the counters, and what the database last said about the column (nothing yet is "ok")."""
    return {**PIPELINE_RUN_HEALTH,
            "steps_column": "ok" if _pipeline_steps_refused_at is None else "missing (migration 063)"}


async def create_pipeline_run(payload: dict) -> Optional[dict]:
    """Insert a pipeline run record. Non-fatal — never blocks the pipeline. Returns the stored row; None when it
    could not be stored (PIPELINE_RUN_HEALTH["failed"] counts those, "written" the ones that were).

    `steps` is sent while the column is there or untested. The database refusing it (PGRST204 from PostgREST, 42703
    from Postgres: nothing was written) stores the same row without it, once, and leaves the column out for a minute.
    """
    global _pipeline_steps_refused_at
    row = dict(payload)
    if "steps" in row and not _pipeline_steps_usable():
        row.pop("steps")
        PIPELINE_RUN_HEALTH["steps_left_out"] += 1

    async def _insert(values: dict) -> Optional[dict]:
        global _pipeline_steps_refused_at
        db_client = get_client()
        res = await _run_sync(lambda: db_client.table("pipeline_runs").insert(values).execute(),
                              idempotent=False, label="pipeline")
        PIPELINE_RUN_HEALTH["written"] += 1
        if "steps" in values:
            _pipeline_steps_refused_at = None      # the column took a trace: it is there (again)
        return res.data[0] if res.data else None

    try:
        return await _insert(row)
    except Exception as e:
        if "steps" not in row or _error_code(e) not in ("PGRST204", "42703") or "steps" not in str(e):
            PIPELINE_RUN_HEALTH["failed"] += 1
            logger.warning(f"create_pipeline_run error (non-fatal): {e}")
            return None
        if _pipeline_steps_refused_at is None:
            logger.error("pipeline_runs.steps is missing — apply migrations/063_pipeline_runs_steps.sql. Rows are "
                         f"stored WITHOUT the turn's trace, and the column is tried again every "
                         f"{OPTIONAL_COLUMNS_RETRY_SECONDS}s.")
        _pipeline_steps_refused_at = time.time()
        PIPELINE_RUN_HEALTH["steps_refused"] += 1
        row.pop("steps")
    try:
        return await _insert(row)
    except Exception as e:
        PIPELINE_RUN_HEALTH["failed"] += 1
        logger.warning(f"create_pipeline_run error (non-fatal): {e}")
        return None


async def get_today_cost() -> float:
    """Total AI cost today. Aggregate query — returns single number, not all rows."""
    try:
        db = get_client()
        now = datetime.now(timezone.utc)
        today_str = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        res = await _run_sync(
            lambda: db.table("pipeline_runs")
            .select("cost")
            .gte("created_at", today_str)
            .limit(500)
            .execute()
        )
        # Sum in Python — PostgREST doesn't support SUM() directly
        return sum(float(r.get("cost", 0)) for r in (res.data or []))
    except Exception as e:
        logger.warning(f"get_today_cost error: {e}")
        return 0.0


# ════════════════════════════════════════════════════════════════
# ADMIN — DASHBOARD STATS
# ════════════════════════════════════════════════════════════════

# ── Dashboard raw cache ─────────────────────────────────────────────────
# The aggregates are computed over the same rows for every panel; only the
# scope differs. Fetch once, filter per caller in memory. Single-flight: when
# the entry expires, ONE caller refetches while the others await its result —
# otherwise six aligned 60s timers would each fire the 3-way gather.
_DASH_RAW: dict = {"at": 0.0, "convos": [], "leads": [], "runs": [], "msgs": 0}
_DASH_LOCK = asyncio.Lock()
DASHBOARD_CACHE_HEALTH: dict = {"hits": 0, "misses": 0, "single_flight_waits": 0}


def _scope_rows(rows: list, key_tunnel: str | None, key_agent: str | None,
                tunnel_filter: str | None, agent_filter: str | None) -> list:
    """Pure, and the ONLY place scope is applied. Must produce exactly what the
    old SQL .eq() filters produced — pinned by test. key_* name the columns on
    each row that carry tunnel / assigned agent (None = not applicable)."""
    out = rows
    if tunnel_filter and key_tunnel:
        out = [r for r in out if r.get(key_tunnel) == tunnel_filter]
    if agent_filter and key_agent:
        out = [r for r in out if r.get(key_agent) == agent_filter]
    return out


async def get_dashboard_stats(
    tunnel_filter: Optional[str] = None,
    agent_filter: Optional[str] = None,
) -> dict:
    """Dashboard statistics — all fields expected by frontend DashboardStats interface.
    Fetches bulk data via parallel _run_sync calls, then processes in Python.
    If tunnel_filter is set, only rows matching that tunnel are included.
    """
    try:
        db = get_client()

        # ── Raw fetch, cached and single-flight; scope applied in memory ──
        from config.settings import settings as _s
        _now = time.monotonic()
        if _now - _DASH_RAW["at"] > _s.dashboard_cache_ttl_seconds:
            if _DASH_LOCK.locked():
                DASHBOARD_CACHE_HEALTH["single_flight_waits"] += 1
            async with _DASH_LOCK:
                # Re-check with a FRESH clock: a waiter's _now predates the refetch
                # that just finished, so the stale value would only skip by accident.
                if time.monotonic() - _DASH_RAW["at"] > _s.dashboard_cache_ttl_seconds:
                    DASHBOARD_CACHE_HEALTH["misses"] += 1
                    # ORDER before LIMIT: without it, past 10,000 rows Supabase
                    # returns an unspecified subset. The dashboard reads
                    # today/yesterday/7d/30d — if we must truncate, drop the OLDEST.
                    convos_q = db.table("conversations").select(
                        "id, tunnel, status, visitor_name, created_at, closed_at, assigned_agent_id"
                    ).order("created_at", desc=True).limit(10000)
                    # Leads carry the parent conversation's tunnel + agent so scope
                    # can be applied in memory without a per-caller join.
                    leads_q = db.table("leads").select(
                        "id, score, tier, status, origin_code, destination_code, "
                        "route_display, created_at, conversation_id, "
                        "conversations!inner(tunnel, assigned_agent_id)"
                    ).order("created_at", desc=True).limit(10000)
                    pipeline_q = db.table("pipeline_runs").select(
                        "cost, latency_ms, status, had_fallback, tunnel, created_at"
                    ).order("created_at", desc=True).limit(10000)
                    convos, leads_res, pipeline_res, msgs_res = await asyncio.gather(
                        _run_sync(lambda: convos_q.execute(), label="dashboard"),
                        _run_sync(lambda: leads_q.execute(), label="dashboard"),
                        _run_sync(lambda: pipeline_q.execute(), label="dashboard"),
                        _run_sync(lambda: db.table("messages").select("id", count="exact").limit(0).execute(), label="dashboard"),  # type: ignore[arg-type]
                    )
                    _leads = []
                    for lead in (leads_res.data or []):
                        _c = lead.pop("conversations", None) or {}
                        lead["_tunnel"] = _c.get("tunnel")
                        lead["_agent"] = _c.get("assigned_agent_id")
                        _leads.append(lead)
                    _DASH_RAW.update({
                        "at": time.monotonic(),
                        "convos": convos.data or [],
                        "leads": _leads,
                        "runs": pipeline_res.data or [],
                        "msgs": msgs_res.count or 0,
                    })
        else:
            DASHBOARD_CACHE_HEALTH["hits"] += 1

        all_convos = _scope_rows(_DASH_RAW["convos"], "tunnel", "assigned_agent_id", tunnel_filter, agent_filter)
        all_leads = _scope_rows(_DASH_RAW["leads"], "_tunnel", "_agent", tunnel_filter, agent_filter)
        all_runs = _scope_rows(_DASH_RAW["runs"], "tunnel", None, tunnel_filter, agent_filter)
        messages_total_month = _DASH_RAW["msgs"]

        now = datetime.now(timezone.utc)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday_start = today_start - timedelta(days=1)
        week_ago = now - timedelta(days=7)
        month_ago = now - timedelta(days=30)

        def parse_dt(s):
            if not s:
                return None
            try:
                return datetime.fromisoformat(s.replace("Z", "+00:00"))
            except Exception:
                return None

        conversations_today = sum(
            1 for c in all_convos
            if (dt := parse_dt(c.get("created_at"))) and dt >= today_start
        )
        conversations_yesterday = sum(
            1 for c in all_convos
            if (dt := parse_dt(c.get("created_at"))) and yesterday_start <= dt < today_start
        )
        conversations_week = sum(
            1 for c in all_convos
            if (dt := parse_dt(c.get("created_at"))) and dt >= week_ago
        )
        conversations_month = sum(
            1 for c in all_convos
            if (dt := parse_dt(c.get("created_at"))) and dt >= month_ago
        )
        conversations_active = sum(
            1 for c in all_convos if c.get("status") in OPEN_STATUSES
        )

        # ── Leads aggregates ──
        leads_total = len(all_leads)
        leads_new = sum(1 for l in all_leads if l.get("status") == "new")
        leads_contacted = sum(1 for l in all_leads if l.get("status") == "contacted")
        leads_qualified = sum(1 for l in all_leads if l.get("status") == "qualified")
        leads_converted = sum(1 for l in all_leads if l.get("status") == "converted")
        leads_lost = sum(1 for l in all_leads if l.get("status") == "lost")
        leads_gold = sum(1 for l in all_leads if l.get("tier") == "gold")
        leads_silver = sum(1 for l in all_leads if l.get("tier") == "silver")
        leads_bronze = sum(1 for l in all_leads if l.get("tier") == "bronze")
        leads_uncalled = leads_new

        sla_cutoff = now - timedelta(hours=2)
        leads_sla_breach = sum(
            1 for l in all_leads
            if l.get("status") == "new" and (dt := parse_dt(l.get("created_at"))) and dt < sla_cutoff
        )

        cost_today = sum(
            float(r.get("cost", 0)) for r in all_runs
            if (dt := parse_dt(r.get("created_at"))) and dt >= today_start
        )
        cost_week = sum(
            float(r.get("cost", 0)) for r in all_runs
            if (dt := parse_dt(r.get("created_at"))) and dt >= week_ago
        )
        cost_month = sum(
            float(r.get("cost", 0)) for r in all_runs
            if (dt := parse_dt(r.get("created_at"))) and dt >= month_ago
        )

        latencies = [
            r["latency_ms"] for r in all_runs
            if r.get("latency_ms")
            and (dt := parse_dt(r.get("created_at")))
            and dt >= week_ago
        ]
        latency_median = round(statistics.median(latencies)) if latencies else 0
        if latencies:
            sorted_lat = sorted(latencies)
            p95_idx = min(int(len(sorted_lat) * 0.95), len(sorted_lat) - 1)
            logger.info(
                "Dashboard latency 7d: median=%sms p95=%sms n=%s",
                latency_median,
                sorted_lat[p95_idx],
                len(latencies),
            )

        total_runs = len(all_runs)
        fallback_count = sum(1 for r in all_runs if r.get("had_fallback") or r.get("status") == "fallback")
        fallback_rate = (fallback_count / total_runs * 100) if total_runs > 0 else 0

        daily_budget = settings.daily_budget
        cost_vs_budget = (cost_today / daily_budget * 100) if daily_budget > 0 else 0

        # ── avg_duration_minutes — from closed conversations ──
        durations = []
        for c in all_convos:
            if c.get("status") == "closed" and c.get("closed_at"):
                start = parse_dt(c.get("created_at"))
                end = parse_dt(c.get("closed_at"))
                if start and end:
                    durations.append((end - start).total_seconds() / 60)
        avg_duration_minutes = round(statistics.mean(durations), 1) if durations else 0.0

        # ── Messages total month (already fetched in parallel) ─
        # messages_total_month set above from parallel gather

        # ── Top routes ────────────────────────────────────────
        route_counter: Counter = Counter()
        for l in all_leads:
            origin = l.get("origin_code", "")
            dest = l.get("destination_code", "")
            if origin and dest:
                route_counter[f"{origin} → {dest}"] += 1
        top_routes = [{"route": r, "count": c} for r, c in route_counter.most_common(5)]

        # ── Conversations trend (14 days) ─────────────────────
        conversations_trend = []
        conversations_trend_v2 = []
        for i in range(13, -1, -1):
            day = today_start - timedelta(days=i)
            day_str = day.strftime("%Y-%m-%d")
            day_convos = [
                c for c in all_convos
                if (dt := parse_dt(c.get("created_at"))) and dt.date() == day.date()
            ]
            conversations_trend.append({"date": day_str, "count": len(day_convos)})
            sales = sum(1 for c in day_convos if c.get("tunnel") == "sales")
            support = sum(1 for c in day_convos if c.get("tunnel") == "support")
            conversations_trend_v2.append({"date": day_str, "sales": sales, "support": support})

        # ── Leads trend (14 days) ─────────────────────────────
        leads_trend = []
        for i in range(13, -1, -1):
            day = today_start - timedelta(days=i)
            day_str = day.strftime("%Y-%m-%d")
            day_leads = [
                l for l in all_leads
                if (dt := parse_dt(l.get("created_at"))) and dt.date() == day.date()
            ]
            leads_trend.append({"date": day_str, "count": len(day_leads)})

        # ── Leads sparkline 7d ────────────────────────────────
        leads_sparkline_7d = []
        for i in range(6, -1, -1):
            day = today_start - timedelta(days=i)
            count = sum(
                1 for l in all_leads
                if (dt := parse_dt(l.get("created_at"))) and dt.date() == day.date()
            )
            leads_sparkline_7d.append(count)

        # ── Hot leads (top 5 by score, new status) ────────────
        # Build conv_id→visitor_name lookup from already-fetched conversations (no N+1)
        conv_name_map = {c["id"]: c.get("visitor_name") for c in all_convos}
        hot_leads = []
        new_leads_sorted = sorted(
            [l for l in all_leads if l.get("status") == "new"],
            key=lambda x: x.get("score", 0), reverse=True
        )[:5]
        for l in new_leads_sorted:
            created = parse_dt(l.get("created_at"))
            minutes_since = int((now - created).total_seconds() / 60) if created else 0
            hot_leads.append({
                "id": l["id"],
                "visitor_name": conv_name_map.get(l.get("conversation_id", ""), None),
                "route": l.get("route_display") or f"{l.get('origin_code', '?')} → {l.get('destination_code', '?')}",
                "score": l.get("score", 0),
                "tier": l.get("tier", "bronze"),
                "minutes_since_created": minutes_since,
            })

        # ── Funnel ────────────────────────────────────────────
        funnel = [
            {"name": "New", "count": leads_new, "color": "#3b82f6"},
            {"name": "Contacted", "count": leads_contacted, "color": "#f59e0b"},
            {"name": "Qualified", "count": leads_qualified, "color": "#8b5cf6"},
            {"name": "Converted", "count": leads_converted, "color": "#22c55e"},
            {"name": "Lost", "count": leads_lost, "color": "#ef4444"},
        ]

        result = {
            "conversations_today": conversations_today,
            "conversations_yesterday": conversations_yesterday,
            "conversations_week": conversations_week,
            "conversations_month": conversations_month,
            "conversations_active": conversations_active,
            "leads_total": leads_total,
            "leads_new": leads_new,
            "leads_contacted": leads_contacted,
            "leads_qualified": leads_qualified,
            "leads_converted": leads_converted,
            "leads_lost": leads_lost,
            "leads_gold": leads_gold,
            "leads_silver": leads_silver,
            "leads_bronze": leads_bronze,
            "cost_today": round(cost_today, 4),
            "cost_week": round(cost_week, 4),
            "cost_month": round(cost_month, 4),
            "top_routes": top_routes,
            "conversations_trend": conversations_trend,
            "leads_trend": leads_trend,
            "leads_uncalled": leads_uncalled,
            "leads_sla_breach": leads_sla_breach,
            "cost_avg_30d": round(cost_month / 30, 4) if cost_month else 0,
            "daily_budget": daily_budget,
            "latency_median_ms": latency_median,
            "fallback_rate_percent": round(fallback_rate, 1),
            "cost_vs_budget_percent": round(cost_vs_budget, 1),
            "avg_duration_minutes": avg_duration_minutes,
            "messages_total_month": messages_total_month,
            "conversations_trend_v2": conversations_trend_v2,
            "hot_leads": hot_leads,
            "leads_sparkline_7d": leads_sparkline_7d,
            "funnel": funnel,
        }

        # Agent-scoped view: hide financial + team-level metrics
        if agent_filter is not None:
            result["cost_today"] = None
            result["cost_week"] = None
            result["cost_month"] = None
            result["cost_avg_30d"] = None
            result["cost_vs_budget_percent"] = None
            result["daily_budget"] = None
            result["top_routes"] = []
            result["messages_total_month"] = None
            result["conversations_trend_v2"] = None
            result["latency_median_ms"] = None
            result["fallback_rate_percent"] = None

        return result
    except Exception as e:
        logger.error(f"get_dashboard_stats error: {e}")
        return {
            "conversations_today": 0, "conversations_yesterday": 0,
            "conversations_week": 0, "conversations_month": 0, "conversations_active": 0,
            "leads_total": 0, "leads_new": 0, "leads_contacted": 0,
            "leads_qualified": 0, "leads_converted": 0, "leads_lost": 0,
            "leads_gold": 0, "leads_silver": 0, "leads_bronze": 0,
            "cost_today": 0, "cost_week": 0, "cost_month": 0,
            "top_routes": [], "conversations_trend": [], "leads_trend": [],
            "leads_uncalled": 0, "leads_sla_breach": 0,
            "cost_avg_30d": 0, "daily_budget": 50.0,
            "latency_median_ms": 0, "fallback_rate_percent": 0,
            "cost_vs_budget_percent": 0, "avg_duration_minutes": 0,
            "messages_total_month": 0,
            "conversations_trend_v2": [], "hot_leads": [],
            "leads_sparkline_7d": [0, 0, 0, 0, 0, 0, 0], "funnel": [],
        }


# ════════════════════════════════════════════════════════════════
# AGENT PRESENCE & ROUTING
# ════════════════════════════════════════════════════════════════


_VIEWING_COLUMN_WARNED = False


async def update_user_last_seen(
    user_id: str, viewing_conversation_id: str | None = None
) -> Optional[dict]:
    """Update agent's last_seen_at timestamp (heartbeat).

    Returns the user's row as this UPDATE left it (PostgREST answers a PATCH
    with the row it wrote), or None when the write failed or matched nobody.
    The heartbeat reads role, readiness and scope from it instead of asking
    for the same row again: the second read was a quarter of all the
    requests this API made to the database (Nov 2026).

    Also records what the operator is looking at (035). Written on EVERY
    heartbeat — value or NULL — so a closed tab cannot leave a stale claim
    behind; the sweep additionally ignores it once last_seen_at is >30s old.
    Same UPDATE as before: zero extra queries.

    If 035 is not applied yet, the UPDATE is retried without the new column:
    a heartbeat that dies on an unapplied migration is exactly the 13-16 Aug
    class of incident."""
    global _VIEWING_COLUMN_WARNED
    try:
        db_client = get_client()
        from datetime import datetime, timezone
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            res = await _run_sync(
                lambda: db_client.table("users")
                .update({
                    "last_seen_at": now_iso,
                    "viewing_conversation_id": viewing_conversation_id or None,
                })
                .eq("id", user_id)
                .execute(),
                label="heartbeat",
            )
        except Exception as col_err:
            if not _is_missing_column_error(col_err):
                raise
            if not _VIEWING_COLUMN_WARNED:
                _VIEWING_COLUMN_WARNED = True
                logger.error(
                    "users.viewing_conversation_id is missing — migration 035 is not "
                    "applied. Presence still writes; the sweep loses the "
                    "'operator is viewing → 120s' extension until it is."
                )
            res = await _run_sync(
                lambda: db_client.table("users")
                .update({"last_seen_at": now_iso})
                .eq("id", user_id)
                .execute(),
                label="heartbeat",
            )
        rows = getattr(res, "data", None)
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return None
    except Exception as e:
        logger.warning(f"update_user_last_seen error: {e}")
        return None


# Roles excluded from chat distribution (auto-assignment, sticky routing, stale cleanup).
# These users manage/observe but never handle visitor conversations directly.
# If adding a new role, decide: does this role HANDLE chats? If NO → add here.
_MANAGEMENT_ROLES = ("owner", "admin", "dev", "supervisor", "qa", "project_manager")

# Roles that actively HANDLE visitor conversations — auto-assign ALLOWLIST.
# A new role added tomorrow does NOT receive chats until explicitly listed here.
_OPERATOR_ROLES = ("sales", "support")

# Roles allowed to manually claim a conversation AND send agent messages.
# Rule: you can claim ⟺ you can write. supervisor/qa observe only.
_HANDS_ON_ROLES = _OPERATOR_ROLES + ("owner", "admin", "dev")


async def get_available_agents(tunnel: str, timeout_seconds: int = 120) -> list:
    """Get agents online (heartbeat within timeout) matching tunnel scope.
    Only operator roles (sales/support) receive conversations."""
    try:
        db_client = get_client()
        from datetime import datetime, timezone, timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)).isoformat()

        def _q(with_chat_enabled: bool):
            _cols = (
                "id, name, email, role, tunnel_scope, last_seen_at, "
                "chats_served_today, chats_served_date"
            )
            if with_chat_enabled:
                _cols += ", chat_enabled"
            q = (
                db_client.table("users")
                .select(_cols)
                .eq("is_active", True)
                .gt("last_seen_at", cutoff)
                .or_(f"tunnel_scope.eq.{tunnel},tunnel_scope.eq.all")
                .in_("role", list(_OPERATOR_ROLES))
                .eq("is_ready", True)   # legacy first-message routing keeps this
            )
            if with_chat_enabled:
                # 033: management-level right to receive chats at all.
                q = q.eq("chat_enabled", True)
            return q.execute()
        try:
            res = await _run_sync(lambda: _q(_chat_enabled_column_available()))
        except Exception as _e:
            _downgrade_chat_enabled(_e)
            if _chat_enabled_column_available():
                raise           # not a missing-column error — let it surface
            res = await _run_sync(lambda: _q(False))
        return res.data or []
    except Exception as e:
        logger.error(f"get_available_agents error: {e}")
        return []


async def get_agent_active_count(agent_id: str) -> int:
    """Count active conversations assigned to an agent."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .select("id", count="exact")  # type: ignore[arg-type]
            .eq("assigned_agent_id", agent_id)
            .in_("status", list(OPEN_STATUSES))
            .limit(0)
            .execute()
        )
        return res.count or 0
    except Exception:
        return 0


async def get_stale_agent_conversations(timeout_seconds: int) -> list:
    """Get active human-mode conversations assigned to agents who went offline.
    Uses !inner join on users table to filter by last_seen_at."""
    try:
        db_client = get_client()
        from datetime import datetime, timezone, timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)).isoformat()
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .select("id, assigned_agent_id, users!conversations_assigned_agent_id_fkey!inner(last_seen_at)")
            .in_("status", list(OPEN_STATUSES))
            .eq("mode", "human")
            .not_.is_("assigned_agent_id", "null")
            .lt("users.last_seen_at", cutoff)
            .execute(),
            label="sweep",
        )
        return res.data or []
    except Exception as e:
        logger.error(f"get_stale_agent_conversations error: {e}")
        return []


async def get_last_agent_message_time(conversation_id: str):
    """Get timestamp of the most recent agent message in a conversation.
    Returns datetime or None."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("messages")
            .select("created_at")
            .eq("conversation_id", conversation_id)
            .eq("role", "agent")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if res.data and res.data[0].get("created_at"):
            from datetime import datetime
            raw = res.data[0]["created_at"]
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return None
    except Exception as e:
        logger.error(f"get_last_agent_message_time error: {e}")
        return None


async def get_all_agents_status(timeout_seconds: int = 120) -> list:
    """All agents with computed online/offline status."""
    try:
        db_client = get_client()
        from datetime import datetime, timezone, timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)).isoformat()
        res = await _run_sync(
            lambda: db_client.table("users")
            .select("id, name, email, role, tunnel_scope, is_active, last_seen_at, is_ready")
            .in_("role", ["sales", "support", "admin", "owner"])
            .execute()
        )
        agents = res.data or []
        for a in agents:
            a["is_online"] = bool(
                a.get("is_active")
                and a.get("last_seen_at")
                and a["last_seen_at"] > cutoff
            )
        return agents
    except Exception as e:
        logger.error(f"get_all_agents_status error: {e}")
        return []



async def increment_chats_served(agent: dict) -> None:
    """Increment daily chat counter. Uses data already in agent dict — 1 DB call.
    Lazy reset: if date changed, resets to 1 instead of incrementing."""
    try:
        from datetime import date
        db_client = get_client()
        today = date.today().isoformat()
        served_date = agent.get("chats_served_date") or ""
        current = agent.get("chats_served_today", 0) if served_date == today else 0
        new_count = current + 1
        await _run_sync(
            lambda: db_client.table("users")
            .update({"chats_served_today": new_count, "chats_served_date": today})
            .eq("id", agent["id"])
            .execute()
        )
    except Exception as e:
        logger.warning(f"increment_chats_served error (non-blocking): {e}")


async def _rows_with_last_message(build, base_columns: str, *, paged: str = "", label: str = "other") -> list[dict]:
    """build(columns) → rows, with last_user_message_at (migration 024) when
    the activity clocks exist: a message is presence too, and the presence
    rule reads it. A database without the column is a normal case, not a
    failure: the read is made again without it and the flag is downgraded,
    as get_conversations does. Any other failure is raised to the caller.

    paged="<label>": every matching row, page after page by id (_select_after),
    for a read that must not stop at PostgREST's 1000; the builder then orders
    the rows by id. label: _run_sync's telemetry bucket for a read of one page."""
    with_clock = _supervisor_columns_available()
    columns = base_columns + (", last_user_message_at" if with_clock else "")

    async def read(cols: str) -> list[dict]:
        if paged:
            return await _select_after(lambda: build(cols), label=paged)
        res = await _run_sync(lambda: build(cols).execute(), label=label)
        return res.data or []

    try:
        return await read(columns)
    except Exception as e:
        if not (with_clock and _is_missing_column_error(e)):
            raise
        logger.warning(f"last_user_message_at missing, read again without it: {e}")
        _downgrade_supervisor_columns(e)
        return await read(base_columns)


async def get_oldest_unassigned_conversations(tunnel: str, limit: int = 5) -> list:
    """Get up to `limit` oldest conversations explicitly WAITING for a human
    (status=needs_agent) with no assigned agent.

    Only conversations explicitly WAITING for a human (status=needs_agent).
    Active AI conversations are never grabbed — mid-collection is protected
    (M2: AI reaches CRM in p75=4.6 min); the manual-claim button is the
    human override."""
    try:
        db_client = get_client()
        return await _rows_with_last_message(
            lambda columns: db_client.table("conversations")
            .select(columns)
            .eq("status", "needs_agent")
            .eq("mode", "ai")
            .is_("assigned_agent_id", "null")
            .eq("tunnel", tunnel)
            .order("created_at", desc=False)
            .limit(limit),
            "id, tunnel, mode, status, created_at, metadata",
        )
    except Exception as e:
        logger.error(f"get_oldest_unassigned_conversations error: {e}")
        return []


_SWEEP_JOIN_WARNED = False


async def get_active_human_conversations() -> list:
    """Active conversations in human mode with an assigned agent.
    Used by the response-deadline sweep.

    Carries everything the sweep needs so the loop issues ZERO further
    queries: last_agent_message_at (has the agent replied since assignment?)
    and the assigned user's last_seen_at + viewing_conversation_id (is the
    operator looking at this one right now?). Before this, the sweep called
    has_agent_message_since() once per row — and ran on every heartbeat.

    If 035 is not applied the join is retried without it. Returning [] there
    would silently stop every fallback in the system — the deadline matters
    more than the 120s viewing courtesy."""
    global _SWEEP_JOIN_WARNED

    def _select(fields: str):
        return (
            db_client.table("conversations")
            .select(fields)
            .in_("status", list(OPEN_STATUSES))
            .eq("mode", "human")
            .not_.is_("assigned_agent_id", "null")
            .execute()
        )

    try:
        db_client = get_client()
        try:
            res = await _run_sync(
                lambda: _select(
                    "id, assigned_agent_id, metadata, last_agent_message_at, "
                    "users!conversations_assigned_agent_id_fkey(last_seen_at, viewing_conversation_id)"
                ),
                label="sweep",
            )
        except Exception as col_err:
            if not _is_missing_column_error(col_err):
                raise
            if not _SWEEP_JOIN_WARNED:
                _SWEEP_JOIN_WARNED = True
                logger.error(
                    "sweep join dropped viewing_conversation_id — migration 035 is not "
                    "applied. Deadlines still fire; the viewing extension does not."
                )
            res = await _run_sync(
                lambda: _select(
                    "id, assigned_agent_id, metadata, last_agent_message_at, "
                    "users!conversations_assigned_agent_id_fkey(last_seen_at)"
                ),
                label="sweep",
            )
        return res.data or []
    except Exception as e:
        logger.error(f"get_active_human_conversations error: {e}")
        return []


async def has_agent_message_since(conversation_id: str, since_iso: str) -> bool:
    """True if any role='agent' message exists after the given ISO timestamp."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("messages")
            .select("id")
            .eq("conversation_id", conversation_id)
            .eq("role", "agent")
            .gt("created_at", since_iso)
            .limit(1)
            .execute()
        )
        return bool(res.data)
    except Exception as e:
        logger.error(f"has_agent_message_since error: {e}")
        return False


async def has_ai_or_agent_message_since(conversation_id: str, since_iso: str) -> bool:
    """True if any role in ('ai','agent') message exists after the given ISO
    timestamp. Used by FIX-C (fall_back_to_ai backstop) to detect a visitor
    message that never got a reply. Errors return True — fail SAFE: never
    double-answer on a DB hiccup."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("messages")
            .select("id")
            .eq("conversation_id", conversation_id)
            .in_("role", ["ai", "agent"])
            .gt("created_at", since_iso)
            .limit(1)
            .execute()
        )
        return bool(res.data)
    except Exception as e:
        logger.error(f"has_ai_or_agent_message_since error: {e}")
        return True


# ════════════════════════════════════════════════════════════════
# TASKS — follow-ups (migration 051)
# ════════════════════════════════════════════════════════════════
# What an agent promised a client, what a client asked for, or a to-do.
# Until migration 051 runs, every read and write here raises TasksNotSetUp:
# the page says the feature isn't set up, and catching from the chats skips
# (counted in /health). A send never waits on it.

FOLLOW_UP_COLUMNS = (
    "id, task_number, title, kind, source, conversation_id, lead_id, message_id, quote, "
    "due_at, due_kind, assignee_id, created_by, unowned_reason, unowned_from, unowned_at, "
    "done_at, done_by, dismissed_at, dismissed_by, created_at, updated_at"
)
TASKS_HEALTH: dict = {
    "schema_missing": 0, "caught": 0, "client_asked": 0, "catch_failures": 0,
    "moved_unowned": 0, "moved_to_ready": 0, "move_failures": 0,
    # A history line not written after its task was saved: the task stands.
    "event_failures": 0,
    # The departure task (app/services/departure.py): made, made Unowned
    # (nobody Ready), and a run or a task that failed.
    "departure": 0, "departure_unowned": 0, "departure_failures": 0,
    # A client's call task withdrawn when they then chose texts or said no
    # calls (tasks_service.withdraw_call_tasks), and a withdrawal that failed.
    "withdrawn": 0, "withdraw_failures": 0,
}
_OPEN_LIMIT = 500


class TasksNotSetUp(RuntimeError):
    """Migration 051 hasn't run: the tasks columns or task_events are missing."""


_SCHEMA_MISSING_CODES = ("42703", "42P01", "PGRST204", "PGRST205")


def _error_code(e: Exception) -> Optional[str]:
    """The database's own code for an error (PostgREST's APIError carries one), or None."""
    code = getattr(e, "code", None)
    return code.strip() if isinstance(code, str) and code.strip() else None


# The database's codes, and only those, reach a log line: PostgREST's own
# (PGRST and three digits) or a SQLSTATE: five characters, a class from
# PostgreSQL's list (Appendix A) and at least one digit, as every SQLSTATE
# has. An exception that isn't the database's could carry a name in .code
# ("MARIA" has the shape of a SQLSTATE, but no class and no digit).
_SQLSTATE_CLASSES = frozenset(
    "00 01 02 03 08 09 0A 0B 0F 0L 0P 0Z 20 21 22 23 24 25 26 27 28 2B 2D 2F "
    "34 38 39 3B 3D 3F 40 42 44 53 54 55 57 58 72 F0 HV P0 XX".split()
)
_POSTGREST_CODE = re.compile(r"PGRST\d{3}")
_SQLSTATE = re.compile(r"[0-9A-Z]{5}")


def _loggable_code(code: Optional[str]) -> str:
    """A code safe to log: the database's own as it is, '' for none,
    "unrecognised-code" for anything else."""
    if not code:
        return ""
    if _POSTGREST_CODE.fullmatch(code):
        return code
    if _SQLSTATE.fullmatch(code) and code[:2] in _SQLSTATE_CLASSES and any(c.isdigit() for c in code):
        return code
    return "unrecognised-code"


def _is_schema_missing(e: Exception) -> bool:
    """Migration 051 not applied: PostgREST's own code for a missing column
    or table, and nothing else. Never the error's text: it includes the
    details, where a refused row comes back whole ("Failing row contains
    (…)"), and a phone number in a quote holding "42703" read as a missing
    column. Every schema error from the database carries its code."""
    return _error_code(e) in _SCHEMA_MISSING_CODES


def _as_not_set_up(e: Exception) -> None:
    """Migration 051 still missing is TasksNotSetUp, counted; anything else is the caller's to raise."""
    if _is_schema_missing(e):
        TASKS_HEALTH["schema_missing"] += 1
        # These four codes name a column or a table, never a value; the details stay out.
        said = f"{_error_code(e)} {getattr(e, 'message', None) or ''}".strip()
        logger.warning(f"[tasks] migration 051 not applied: {said}")
        raise TasksNotSetUp(said) from e


async def _tasks_call(fn, *, idempotent: bool = True, label: str = "tasks"):
    try:
        return await _run_sync(fn, idempotent, label=label)
    except Exception as e:
        _as_not_set_up(e)
        raise


async def _task_pages(build) -> list[dict]:
    """Every row of a tasks read, page by page (_select_pages): a bigger
    .limit() is cut at PostgREST's 1000 without a word. Raises, with
    migration 051 still missing as TasksNotSetUp, like every tasks read."""
    try:
        return await _select_pages(build, label="tasks")
    except Exception as e:
        _as_not_set_up(e)
        raise


async def get_task_rules_raw() -> Optional[dict]:
    """The stored Tasks → Rules (None = the defaults). Raises on failure."""
    db_client = get_client()
    res = await _tasks_call(lambda: db_client.table("app_settings").select("task_rules").eq("id", 1).limit(1).execute())
    rows = res.data or []
    raw = rows[0].get("task_rules") if rows else None
    return raw if isinstance(raw, dict) else None


async def save_task_rules(rules: dict) -> None:
    db_client = get_client()
    now = datetime.now(timezone.utc).isoformat()
    await _tasks_call(lambda: db_client.table("app_settings").update({"task_rules": rules, "updated_at": now}).eq("id", 1).execute())


async def insert_follow_up(row: dict) -> Optional[dict]:
    """Insert a task. None when its chat message already made one (a retry)."""
    db_client = get_client()
    payload = {**row, "updated_at": datetime.now(timezone.utc).isoformat()}
    try:
        res = await _tasks_call(lambda: db_client.table("tasks").insert(payload).execute(), idempotent=False)
    except TasksNotSetUp:
        raise
    except Exception as e:
        # A retry of the same chat message (uq_tasks_message), or a second
        # departure task for the same chat (uq_tasks_departure, migration 053),
        # by the code only: the whole text includes the refused row, and a
        # quote can hold "23505".
        if _error_code(e) == "23505":
            return None
        raise
    return (res.data or [None])[0]


async def add_task_event(task_id: str, kind: str, actor_id: Optional[str] = None, details: Optional[dict] = None) -> None:
    db_client = get_client()
    row = {"task_id": task_id, "kind": kind, "actor_id": actor_id, "details": details or {}}
    await _tasks_call(lambda: db_client.table("task_events").insert(row).execute(), idempotent=False)


async def list_follow_ups(
    *,
    assignee_ids: Optional[list[str]] = None,
    with_unowned: bool = False,
    only_unowned: bool = False,
    done_since: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> tuple[list[dict], list[dict]]:
    """(open tasks by due time, tasks done since `done_since`, newest first).

    assignee_ids None = everyone's; `conversation_id`: only that chat's (in the
    query, so the 500-row cap never hides a chat's task). Raises on failure."""
    db_client = get_client()

    def scoped(q):
        if conversation_id:
            q = q.eq("conversation_id", conversation_id)
        if only_unowned:
            return q.is_("assignee_id", "null")
        if assignee_ids is None:
            return q
        ids = ",".join(sorted({i for i in assignee_ids if i}))
        if with_unowned:
            return q.or_(f"assignee_id.in.({ids}),assignee_id.is.null" if ids else "assignee_id.is.null")
        return q.in_("assignee_id", sorted({i for i in assignee_ids if i}) or ["00000000-0000-0000-0000-000000000000"])

    open_res = await _tasks_call(lambda: scoped(
        db_client.table("tasks").select(FOLLOW_UP_COLUMNS).is_("done_at", "null").is_("dismissed_at", "null")
    ).order("due_at", nullsfirst=False).limit(_OPEN_LIMIT).execute())
    done: list[dict] = []
    if done_since:
        done_res = await _tasks_call(lambda: scoped(
            db_client.table("tasks").select(FOLLOW_UP_COLUMNS).gte("done_at", done_since)
        ).order("done_at", desc=True).limit(_OPEN_LIMIT).execute())
        done = done_res.data or []
    return open_res.data or [], done


async def get_follow_up(task_id: str) -> Optional[dict]:
    db_client = get_client()
    res = await _tasks_call(lambda: db_client.table("tasks").select(FOLLOW_UP_COLUMNS).eq("id", task_id).limit(1).execute())
    rows = res.data or []
    return rows[0] if rows else None


async def update_follow_up(task_id: str, payload: dict) -> Optional[dict]:
    db_client = get_client()
    body = {**payload, "updated_at": datetime.now(timezone.utc).isoformat()}
    res = await _tasks_call(lambda: db_client.table("tasks").update(body).eq("id", task_id).execute())
    rows = res.data or []
    return rows[0] if rows else None


async def withdraw_open_call_task(task_id: str, at: str) -> Optional[dict]:
    """Dismiss the task only while it is still the open call a client asked
    for — client_asked, a call, not done, not dismissed — checked by the same
    UPDATE. A task someone finished, dismissed or turned into another kind
    after it was read stays as it is (CodeRabbit #262). None when it no longer
    matched."""
    db_client = get_client()
    body = {"dismissed_at": at, "updated_at": datetime.now(timezone.utc).isoformat()}
    res = await _tasks_call(lambda: db_client.table("tasks").update(body)
                            .eq("id", task_id).eq("source", "client_asked").eq("kind", "call")
                            .is_("done_at", "null").is_("dismissed_at", "null").execute())
    rows = res.data or []
    return rows[0] if rows else None


async def delete_follow_up(task_id: str) -> bool:
    db_client = get_client()
    res = await _tasks_call(lambda: db_client.table("tasks").delete().eq("id", task_id).execute())
    return bool(res.data)


async def get_task_events(task_id: str) -> list[dict]:
    db_client = get_client()
    res = await _tasks_call(lambda: db_client.table("task_events").select("kind, actor_id, details, at")
                            .eq("task_id", task_id).order("at").limit(200).execute())
    return res.data or []


async def get_follow_up_context(
    conversation_ids: list[str], *, with_signals: bool = False,
) -> tuple[dict[str, dict], dict[str, dict]]:
    """The chats and leads behind tasks: ({conversation_id: conv}, {conversation_id: lead}).

    with_signals: the leads carry intent_signals too (the departure task reads how the client asked
    to be reached); the task views never need them."""
    ids = sorted({i for i in conversation_ids if i})
    if not ids:
        return {}, {}
    db_client = get_client()
    convs: dict[str, dict] = {}
    leads: dict[str, dict] = {}
    lead_cols = ("id, conversation_id, route_display, origin_code, destination_code, departure_date, "
                 "passengers, children_count, infant_count, created_in_crm, crm_lead_id"
                 + (", intent_signals" if with_signals else ""))
    for i in range(0, len(ids), _IDS_PER_REQUEST):
        chunk = ids[i:i + _IDS_PER_REQUEST]
        conv_res, lead_res = await asyncio.gather(
            _run_sync(lambda chunk=chunk: db_client.table("conversations")
                      .select("id, chat_number, visitor_name, visitor_email, visitor_phone, status, mode, assigned_agent_id, tunnel")
                      .in_("id", chunk).execute(), label="tasks"),
            _run_sync(lambda chunk=chunk: db_client.table("leads")
                      .select(lead_cols)
                      .in_("conversation_id", chunk).execute(), label="tasks"),
        )
        for c in conv_res.data or []:
            convs[c["id"]] = c
        for lead in lead_res.data or []:
            leads.setdefault(lead["conversation_id"], lead)
    return convs, leads


async def client_messages_since(conversation_ids: list[str], since_iso: str) -> list[dict]:
    """The clients' messages in these chats since `since_iso` (for "wrote again")."""
    ids = sorted({i for i in conversation_ids if i})
    if not ids:
        return []
    db_client = get_client()
    out: list[dict] = []
    for i in range(0, len(ids), _IDS_PER_REQUEST):
        chunk = ids[i:i + _IDS_PER_REQUEST]
        out.extend(await _select_pages(
            lambda chunk=chunk: db_client.table("messages").select("conversation_id, created_at")
            .in_("conversation_id", chunk).eq("role", "user").gt("created_at", since_iso).order("created_at"),
            label="tasks", max_pages=5,
        ))
    return out


async def messages_around(conversation_id: str, at_iso: str, before: int = 2, after: int = 4) -> list[dict]:
    """A few messages before and after a moment in a chat (the promise and its replies)."""
    db_client = get_client()
    cols = "id, role, content, created_at"
    older, newer = await asyncio.gather(
        _run_sync(lambda: db_client.table("messages").select(cols).eq("conversation_id", conversation_id)
                  .neq("role", "system").lte("created_at", at_iso).order("created_at", desc=True).limit(before + 1).execute(), label="tasks"),
        _run_sync(lambda: db_client.table("messages").select(cols).eq("conversation_id", conversation_id)
                  .neq("role", "system").gt("created_at", at_iso).order("created_at").limit(after).execute(), label="tasks"),
    )
    return list(reversed(older.data or [])) + (newer.data or [])


async def open_task_ids_of(user_id: str) -> list[str]:
    db_client = get_client()
    res = await _tasks_call(lambda: db_client.table("tasks").select("id").eq("assignee_id", user_id)
                            .is_("done_at", "null").is_("dismissed_at", "null").limit(_OPEN_LIMIT).execute())
    return [r["id"] for r in res.data or []]


async def ready_operators() -> list[dict]:
    """Agents who are Ready now: id, role, tunnel_scope (for "give them to whoever is Ready")."""
    db_client = get_client()
    res = await _run_sync(lambda: db_client.table("users").select("id, role, tunnel_scope, last_seen_at")
                          .eq("is_ready", True).eq("is_active", True).in_("role", list(_OPERATOR_ROLES)).execute(), label="tasks")
    return res.data or []


async def open_task_counts(user_ids: list[str]) -> dict[str, int]:
    """Open tasks per person, for "give them to the Ready agent with the
    fewest". Every row: a count cut at 1000 would read someone short and give
    them more. Raises."""
    ids = sorted({i for i in user_ids if i})
    if not ids:
        return {}
    db_client = get_client()
    counts: dict[str, int] = {i: 0 for i in ids}
    for i in range(0, len(ids), _IDS_PER_REQUEST):
        chunk = ids[i:i + _IDS_PER_REQUEST]
        rows = await _task_pages(lambda chunk=chunk: db_client.table("tasks").select("assignee_id").in_("assignee_id", chunk)
                                 .is_("done_at", "null").is_("dismissed_at", "null").order("id"))
        for r in rows:
            counts[r["assignee_id"]] = counts.get(r["assignee_id"], 0) + 1
    return counts


async def get_departure_candidates() -> list[dict]:
    """Open sales chats with a phone or an email, for the departure task
    (app/services/departure.py decides the rest: the client wrote, left,
    nobody is on the chat). With last_user_message_at when the clocks exist.
    Every row, page after page by id: a chat past PostgREST's 1000 would never
    get its task (open chats close ~35 minutes after the client goes, so a
    normal hour has a handful; a stuck close job must not hide the rest), and
    a chat that closes while the pages are read must not push another past a
    page boundary, as an offset would.
    Raises: the job counts a failed read."""
    db_client = get_client()
    rows = await _rows_with_last_message(
        lambda columns: db_client.table("conversations")
        .select(columns)
        .in_("status", list(OPEN_STATUSES))
        .eq("tunnel", "sales")
        .or_("visitor_phone.not.is.null,visitor_email.not.is.null")
        .order("id"),
        "id, visitor_name, visitor_phone, visitor_email, mode, assigned_agent_id, metadata, status",
        paged="departure",
    )
    return rows


async def departure_still_free(conversation_id: str) -> bool:
    """The chat is still open and nobody's, read again just before its
    departure task is made: the candidates were read a few queries earlier,
    and an agent may have taken the chat meanwhile. This narrows that window;
    it does not close it (the database guards only the second departure task
    of a chat: uq_tasks_departure, migration 053).
    Raises: the job counts a failed read and tries the chat on its next run."""
    db_client = get_client()
    res = await _run_sync(
        lambda: db_client.table("conversations")
        .select("status, mode, assigned_agent_id")
        .eq("id", conversation_id)
        .limit(1)
        .execute(),
        label="departure",
    )
    rows = res.data or []
    if not rows:
        return False
    row = rows[0]
    return row.get("status") in OPEN_STATUSES and row.get("mode") != "human" and not row.get("assigned_agent_id")


async def tasks_of_conversations(conversation_ids: list[str]) -> list[dict]:
    """Every task of these chats, open or not: conversation_id, source, kind
    and whether it is open. Raises (TasksNotSetUp before migration 051)."""
    ids = sorted({i for i in conversation_ids if i})
    if not ids:
        return []
    db_client = get_client()
    out: list[dict] = []
    for i in range(0, len(ids), _IDS_PER_REQUEST):
        chunk = ids[i:i + _IDS_PER_REQUEST]
        out.extend(await _task_pages(lambda chunk=chunk: db_client.table("tasks")
                                     .select("id, conversation_id, source, kind, done_at, dismissed_at")
                                     .in_("conversation_id", chunk).order("id")))
    return out


async def get_task_people() -> list[dict]:
    """Everyone who can hold a task: active agents, supervisors, PMs and
    managers (QA has no Tasks page). Raises."""
    db_client = get_client()
    res = await _run_sync(lambda: db_client.table("users").select("id, name, email, role, team_id")
                          .eq("is_active", True).neq("role", "qa").execute(), label="tasks")
    return res.data or []


async def caught_stats_since(since_iso: str) -> dict:
    """Tasks caught from agents' messages since `since_iso`, and how many were "Not a promise". Every row; raises."""
    db_client = get_client()
    rows = await _task_pages(lambda: db_client.table("tasks").select("id, dismissed_at")
                             .eq("source", "caught").gte("created_at", since_iso).order("id"))
    return {"caught": len(rows), "not_a_promise": sum(1 for r in rows if r.get("dismissed_at"))}


# ════════════════════════════════════════════════════════════════
# NOTIFICATIONS
# ════════════════════════════════════════════════════════════════

async def get_pending_conversations(agent_id: Optional[str] = None) -> list[dict]:
    """Get conversations waiting for agent response > 5 minutes.
    If agent_id provided → only that agent's conversations.
    If None (owner/admin) → all stale conversations."""
    try:
        db_client = get_client()

        def _q():
            q = (
                db_client.table("conversations")
                .select("id, visitor_name, tunnel, assigned_agent_id, created_at, messages(role, created_at)")
                .in_("status", list(OPEN_STATUSES))
                .eq("mode", "human")
                .not_.is_("assigned_agent_id", "null")
            )
            if agent_id:
                q = q.eq("assigned_agent_id", agent_id)
            return q.execute()

        res = await _run_sync(_q)
        conversations = res.data or []

        stale = []
        now = datetime.now(timezone.utc)

        for conv in conversations:
            messages = conv.get("messages", [])
            client_msgs = [m for m in messages if m.get("role") == "user"]
            agent_msgs = [m for m in messages if m.get("role") == "agent"]

            if not client_msgs:
                continue

            last_client = max(client_msgs, key=lambda m: m["created_at"])
            last_agent = max(agent_msgs, key=lambda m: m["created_at"]) if agent_msgs else None

            last_client_ts = datetime.fromisoformat(
                last_client["created_at"].replace("Z", "+00:00")
            )

            if last_agent:
                last_agent_ts = datetime.fromisoformat(
                    last_agent["created_at"].replace("Z", "+00:00")
                )
                if last_client_ts <= last_agent_ts:
                    continue  # Agent already responded

            minutes_waiting = int((now - last_client_ts).total_seconds() / 60)

            if minutes_waiting >= 5:
                stale.append({
                    "id": conv["id"],
                    "visitor_name": conv.get("visitor_name"),
                    "tunnel": conv.get("tunnel"),
                    "minutes_waiting": minutes_waiting,
                })

        return sorted(stale, key=lambda x: x["minutes_waiting"], reverse=True)

    except Exception as e:
        logger.error(f"get_pending_conversations error: {e}")
        return []


# Newest-first page size for the abandoned sweep. The caller runs on a shared
# scheduler tick — a 30-day closed+human window must not turn one tick into a
# table scan.
_ABANDONED_SCAN_CAP = 200

# The older page the sweep reads next, after the newest one, when that one is full: 1 is rows 200-399, then 2,
# and back to 1 after the window's last page, so every candidate of the 30 days comes up within a few ticks, at
# two reads a tick. Until 28 Nov 2026 the scan read the newest page only, and a chat past the first 200 was never
# seen again: six BCT leads the CRM refused on 17-20 Nov stayed out after the CRM began taking them. Per process,
# like the counters: a restart starts again at 1.
_older_page = 1

_ABANDONED_COLUMNS = (
    "id, visitor_name, visitor_phone, visitor_email, visitor_phone_country, "
    "tunnel, message_count, mode, status, metadata, visitor_id, created_at, assigned_agent_id"
)

# What the sweep's scan cost, for /health. `embedded`: one read brought every
# conversation with its newest message and its lead's CRM flag.
# `embedded_failed`: that read was refused and the plain one ran instead.
# `message_reads`: conversations asked for one by one (all 200 of them, every
# 5 minutes, until Nov 2026). `cap_hits`: the newest page was full, so an older
# page was asked for too; `older_reads`: it came; `older_failed`: it could not be
# read, and that tick swept the newest page only.
ABANDONED_SCAN_HEALTH: dict = {
    "scans": 0, "embedded": 0, "embedded_failed": 0, "message_reads": 0,
    "cap_hits": 0, "older_reads": 0, "older_failed": 0,
}

_NOT_EMBEDDED = object()


def _embedded_lead_in_crm(leads) -> Optional[bool]:
    """True/False from the lead rows that came with a conversation; None when
    none came (the plain read), so the caller reads the lead itself."""
    if leads is _NOT_EMBEDDED:
        return None
    if isinstance(leads, dict):
        leads = [leads]
    if not isinstance(leads, list):
        return False  # embedded, and no lead yet
    return any(isinstance(lead, dict) and bool(lead.get("created_in_crm")) for lead in leads)


async def get_abandoned_conversations(timeout_minutes: int = 30) -> list[dict]:
    """Sales convs with contact whose last activity is older than timeout.

    BUSINESS RULE (owner, explicit): every captured contact is dialable —
    contact means visitor_email OR visitor_phone (name no longer required;
    the CRM payload defaults to "Customer"). Silent conversations (form
    filled, ZERO messages) are included — their age is measured from
    created_at and they come back flagged `_no_engagement` so the payload
    carries the "form only" note. 30-day window: never resurrect ancient
    contacts.

    status AND mode are both WIDE (127-orphan census): a CLOSED
    conversation with contact inside the window is exactly the dialable
    lead the rule protects (Diana class), and `mode='ai'` silently
    excluded every conversation a human ever touched — the Paulette class
    (human took over, the push was orphaned, nothing ever retried).
    'completed' is excluded on purpose: post-CRM, already sold.
    'needs_agent' is in: the client asked for a person — the hottest lead
    of all must not be the one the sweep skips.

    ONE read for the page: each conversation comes with its newest message
    and its lead's CRM flag (returned as `_in_crm`), instead of one message
    read per conversation and, in the sweep, one lead read per conversation:
    400 reads every 5 minutes, 199 of them to learn "already in the CRM".
    Which rows are selected, and which count as abandoned, is unchanged. If
    that read is refused the plain one runs and each row is asked for, as
    before; the row then carries no `_in_crm` and the sweep reads the lead.

    A full newest page means older candidates: one older page is read with it,
    a different one each tick (_older_page), by the same embedded read; when that
    read fails, the tick sweeps the newest page only and says so."""
    global _older_page
    db = get_client()
    _window_start = (
        datetime.now(timezone.utc) - timedelta(days=30)
    ).isoformat()
    # The older page read this tick, when the newest one is full.
    older_rows: list = []

    def _candidates(columns: str, offset: int = 0):
        q = (
            db.table("conversations")
            .select(columns)
            .in_("status", [*OPEN_STATUSES, "closed"])
            .in_("mode", ["ai", "human"])
            # …but never one a HUMAN closed. #200 widened this to closed+human
            # to rescue the Diana/Paulette classes — conversations the SYSTEM
            # abandoned. An agent closing a chat has already decided it is not
            # a lead; pushing it to the CRM anyway overrules them, and the
            # consultant calls someone who was handled hours ago. If the agent
            # does want it pushed, the panel button still does exactly that.
            .is_("metadata->>closed_by_agent_id", "null")
            .eq("tunnel", "sales")
            .gte("created_at", _window_start)
            .or_(
                "and(visitor_phone.not.is.null,visitor_phone.neq.),"
                "and(visitor_email.not.is.null,visitor_email.neq.)"
            )
            .order("created_at", desc=True)
            # The id breaks ties: the pages are separate reads, and two chats with the same created_at at a page's
            # edge could otherwise come twice, or not at all (CodeRabbit #291).
            .order("id")
            .limit(_ABANDONED_SCAN_CAP)
        )
        return q.offset(offset) if offset else q

    def _embedded_read(offset: int = 0):
        # The newest message per conversation, the way the list's previews
        # read it (order + limit inside the embedded rows), and the lead's flag.
        return _order_inside(
            _candidates(_ABANDONED_COLUMNS + ", messages(created_at, role), leads(created_in_crm)", offset)
            .limit(1, foreign_table="messages"),
            "messages", "created_at", desc=True,
        ).execute()

    ABANDONED_SCAN_HEALTH["scans"] += 1
    result = None
    try:
        result = await _run_sync(_embedded_read, label="cron")
        ABANDONED_SCAN_HEALTH["embedded"] += 1
    except Exception as e:
        ABANDONED_SCAN_HEALTH["embedded_failed"] += 1
        logger.warning(
            "get_abandoned_conversations: the one-read scan was refused "
            f"({type(e).__name__}: {e}) — reading each conversation instead"
        )
    if result is None:
        try:
            result = await _run_sync(
                lambda: _candidates(_ABANDONED_COLUMNS).execute(), label="cron"
            )
        except Exception as e:
            logger.error(f"get_abandoned_conversations query error: {e}")
            return []

    rows = list(result.data or [])
    # The widened select (closed + human, 30 days) returns more rows than one
    # page. Capped, never silently: a full newest page brings one older page
    # along, in turn, and /health counts both.
    if len(rows) >= _ABANDONED_SCAN_CAP:
        ABANDONED_SCAN_HEALTH["cap_hits"] += 1
        page = _older_page
        # The embedded read only, never the plain one: that asks each of the page's rows for its newest message and
        # leaves the sweep to read each lead, up to 400 reads more a tick, the reads this scan was rid of after the
        # executor saturated on 9-10 Nov 2026. While the embedded read is refused, the newest page keeps its own
        # fallback, and the older ones wait, counted (older_failed), until it is back.
        try:
            older = await _run_sync(lambda: _embedded_read(page * _ABANDONED_SCAN_CAP), label="cron")
            older_rows = list(older.data or [])
            ABANDONED_SCAN_HEALTH["older_reads"] += 1
            # A page short of the cap is the window's last: the next tick starts again right behind the newest.
            _older_page = page + 1 if len(older_rows) >= _ABANDONED_SCAN_CAP else 1
            logger.debug(
                f"get_abandoned_conversations: hit the {_ABANDONED_SCAN_CAP}-row scan cap — "
                f"older page {page} read too ({len(older_rows)} rows)"
            )
        except Exception as e:
            ABANDONED_SCAN_HEALTH["older_failed"] += 1
            logger.warning(
                f"get_abandoned_conversations: hit the {_ABANDONED_SCAN_CAP}-row scan cap, and older page {page} "
                f"could not be read ({type(e).__name__}: {e}) — this tick sweeps the newest page only"
            )
        # A chat that moved between the two reads (new chats push the pages back) comes once.
        seen = {r.get("id") for r in rows}
        rows.extend(r for r in older_rows if r.get("id") not in seen)

    if not rows:
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=timeout_minutes)
    abandoned = []

    for conv in rows:
        cid = conv["id"]
        try:
            # What the one read brought comes off the row: the sweep and the
            # CRM payload get the row shape they always had, plus `_in_crm`.
            newest = conv.pop("messages", _NOT_EMBEDDED)
            in_crm = _embedded_lead_in_crm(conv.pop("leads", _NOT_EMBEDDED))
            if in_crm is not None:
                conv["_in_crm"] = in_crm
            if not isinstance(newest, list):
                # CRM=true convs now handled by cron close-only path
                msg_res = await _run_sync(lambda cid=cid: (
                    db.table("messages")
                    .select("created_at, role")
                    .eq("conversation_id", cid)
                    .order("created_at", desc=True)
                    .limit(1)
                    .execute()
                ), label="cron")
                ABANDONED_SCAN_HEALTH["message_reads"] += 1
                newest = msg_res.data
            if not newest:
                # Silent lead: form filled, nobody ever spoke. Age from
                # conversation creation; the old `continue` here was the
                # third layer strangling the AAA design.
                created_raw = conv.get("created_at")
                if not created_raw:
                    continue
                created = datetime.fromisoformat(
                    str(created_raw).replace("Z", "+00:00")
                )
                if created > cutoff:
                    continue
                conv["_no_engagement"] = True
                abandoned.append(conv)
                continue

            raw_ts = newest[0]["created_at"]
            last_msg = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if last_msg > cutoff:
                continue

            abandoned.append(conv)
        except Exception as e:
            logger.warning(f"get_abandoned check error conv={cid}: {e}")
            continue

    return abandoned


async def get_support_conversations(since_iso: str, limit: int = 300) -> Optional[list[dict]]:
    """Support-tunnel chats started since `since_iso`, newest first (app.services.support_desk's sweep: at its limit,
    a new chat is never the one left out). None: they could not be read, told apart from none (rule 7)."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .select("id,chat_number,status,mode,assigned_agent_id,visitor_name,visitor_email,visitor_phone,"
                    "metadata,last_user_message_at,created_at,closed_at")
            .eq("tunnel", "support")
            .gte("created_at", since_iso)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return list(res.data or [])
    except Exception as e:
        logger.error(f"get_support_conversations failed: {type(e).__name__}: {e}")
        return None


async def get_recent_contact_conversations(days: int = 30) -> list[dict]:
    """The AAA backfill's select: every sales conversation from the last
    N days that captured contact (email OR phone) — active AND closed
    (the live abandoned cron historically only saw active), any mode.
    'completed' is excluded: post-CRM, already sold. Idempotency lives on
    the lead flag (created_in_crm), not here."""
    try:
        db = get_client()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        result = await _run_sync(lambda: (
            db.table("conversations")
            .select(
                "id, visitor_name, visitor_phone, visitor_email, visitor_phone_country, "
                "tunnel, message_count, mode, status, metadata, visitor_id, "
                "created_at, last_user_message_at"
            )
            .eq("tunnel", "sales")
            .in_("status", [*OPEN_STATUSES, "closed"])
            # Same rule as get_abandoned_conversations: a chat an agent
            # CLOSED is the agent's decision, not an orphan. Without this
            # line the backfill pushed every operator-handled chat of the
            # last 30 days on each deploy (72 on 4 Nov 2026, AAA defaults,
            # many already entered in the CRM by hand).
            .is_("metadata->>closed_by_agent_id", "null")
            .gte("created_at", cutoff)
            .or_(
                "and(visitor_phone.not.is.null,visitor_phone.neq.),"
                "and(visitor_email.not.is.null,visitor_email.neq.)"
            )
            .order("created_at", desc=True)
            .limit(500)
            .execute()
        ), label="cron")
        rows = result.data or []
        if len(rows) >= 500:
            # No silent truncation: the backfill's whole promise is "the
            # full window" — say it out loud when it wasn't.
            logger.warning(
                "get_recent_contact_conversations: hit the 500-row cap — "
                f"the oldest of the {days}-day window were NOT returned; "
                "re-run the backfill after the first batch is processed"
            )
        return rows
    except Exception as e:
        logger.error(f"get_recent_contact_conversations error: {e}")
        return []


_CRM_CONTACT_SCAN_CAP = 5000
# Rows asked for per request. The server may return fewer (PostgREST
# max-rows, 1000 by default on Supabase) — the loop advances by what it
# actually got and stops on the exact count, never on a short page.
_CRM_CONTACT_PAGE = 1000


async def get_crm_contact_rows(days: int = 30) -> list[dict] | None:
    """Contacts (phone, email) of every lead that reached the CRM in the
    last N days — the "this human is already in the CRM" guard.

    The created_in_crm flag lives on ONE conversation's lead; the same
    human writing again from a second conversation (new tab, typo in the
    email) has a second lead whose flag is false, and the automatic paths
    pushed it again. Returns None when the read FAILED, so the caller can
    tell "nobody is in the CRM" ([]) from "we could not look" (None).

    Paged: a single .limit() above the server's max-rows is silently cut
    to max-rows, and a guard that sees 1000 of 1200 contacts misses
    duplicates without a word. Newest first, so a push landing between
    two pages shifts rows down (one is read twice, harmless in a set)
    instead of skipping one."""
    try:
        db = get_client()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

        def _page(first: int, last: int, with_count: bool):
            return (
                db.table("leads")
                .select(
                    "id, conversations!inner(visitor_phone, visitor_email)",
                    count="exact" if with_count else None,  # type: ignore[arg-type]
                )
                .eq("created_in_crm", True)
                .gte("created_in_crm_at", cutoff)
                .order("created_in_crm_at", desc=True)
                .order("id")
                .range(first, last)
                .execute()
            )

        rows: list[dict] = []
        total: int | None = None
        offset = 0
        while offset < _CRM_CONTACT_SCAN_CAP:
            last = min(offset + _CRM_CONTACT_PAGE, _CRM_CONTACT_SCAN_CAP) - 1
            res = await _run_sync(
                lambda f=offset, l=last, c=(total is None): _page(f, l, c),
                label="cron",
            )
            if total is None:
                total = res.count if isinstance(res.count, int) else None
                if total is None:
                    logger.error(
                        "get_crm_contact_rows: no exact count returned — "
                        "cannot prove the contact list is complete"
                    )
                    return None
            page = res.data or []
            rows.extend(r.get("conversations") or {} for r in page)
            offset += len(page)
            if not page or offset >= total:
                break

        if total > _CRM_CONTACT_SCAN_CAP:
            logger.warning(
                f"get_crm_contact_rows: {total} CRM contacts in the {days}-day "
                f"window, only the newest {_CRM_CONTACT_SCAN_CAP} were loaded — "
                "a duplicate of an older one would not be caught"
            )
        return rows[:_CRM_CONTACT_SCAN_CAP]
    except Exception as e:
        logger.error(f"get_crm_contact_rows error: {e}")
        return None


async def get_button_lead_contact_rows(days: int = 30) -> list[dict] | None:
    """Contacts (phone, email) of every chat whose lead the agent's "Create lead in CRM" button made in the
    last N days (metadata.crm_lead, its `at`): the same guard as get_crm_contact_rows, for the button.

    The button marks the lead row too, and get_crm_contact_rows reads those marks. A mark that failed leaves
    only the receipt on the chat, and a second chat from the same person must still not be pushed behind it
    (CodeRabbit #280). Returns None when the read failed, [] when there is none; paged like the leads."""
    try:
        db = get_client()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

        def _page(first: int, last: int, with_count: bool):
            return (
                db.table("conversations")
                .select(
                    "id, visitor_phone, visitor_email",
                    count="exact" if with_count else None,  # type: ignore[arg-type]
                )
                .gte("metadata->crm_lead->>at", cutoff)
                .order("id")
                .range(first, last)
                .execute()
            )

        rows: list[dict] = []
        total: int | None = None
        offset = 0
        while offset < _CRM_CONTACT_SCAN_CAP:
            last = min(offset + _CRM_CONTACT_PAGE, _CRM_CONTACT_SCAN_CAP) - 1
            res = await _run_sync(
                lambda f=offset, l=last, c=(total is None): _page(f, l, c),
                label="cron",
            )
            if total is None:
                total = res.count if isinstance(res.count, int) else None
                if total is None:
                    logger.error(
                        "get_button_lead_contact_rows: no exact count returned — "
                        "cannot prove the contact list is complete"
                    )
                    return None
            page = res.data or []
            rows.extend(
                {"visitor_phone": r.get("visitor_phone"), "visitor_email": r.get("visitor_email")} for r in page
            )
            offset += len(page)
            if not page or offset >= total:
                break
        if (total or 0) > _CRM_CONTACT_SCAN_CAP:
            # A list that cannot hold every receipt is not a guard: the automatic pushes wait (CodeRabbit #280).
            logger.error(
                f"get_button_lead_contact_rows: {total} button leads in the {days}-day window, over the "
                f"{_CRM_CONTACT_SCAN_CAP} that can be loaded: the contact list is not complete"
            )
            return None
        return rows
    except Exception as e:
        logger.error(f"get_button_lead_contact_rows error: {type(e).__name__}: {e}")
        return None


async def close_conversation_if_unowned(conversation_id: str, payload: dict) -> tuple[str, str]:
    """The abandoned sweep's close, written only while no agent holds the chat (assigned_agent_id empty, mode not
    human): an agent who took it after the sweep's read keeps it (CodeRabbit #280).

    ("closed", "") written; ("owned", "") an agent holds it now (or the chat is gone): nothing written;
    ("failed", code) the write raised. Only the database's code is logged."""
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("conversations")
            .update(payload)
            .eq("id", conversation_id)
            .is_("assigned_agent_id", "null")
            .neq("mode", "human")
            .execute(),
            label="cron",
        )
        return ("closed", "") if res.data else ("owned", "")
    except Exception as e:
        code = _loggable_code(_error_code(e)) or "none"
        logger.error(f"[{conversation_id}] the sweep's close failed (code={code}, {type(e).__name__})")
        return ("failed", code)


async def get_crm_receipts(conversation_id: str) -> Optional[dict]:
    """What says this chat's lead is in the CRM already, read now: the button's receipt (metadata.crm_lead) and
    the lead row's mark (created_in_crm, crm_lead_id) from every other path. One query.

    The automatic paths (the sweep, the backstop) read their rows minutes before they send; this is read again
    under the chat's CRM lock right before they do. Returns {"crm_lead": dict | None, "created_in_crm": bool,
    "crm_lead_id": str | None}; None when the read failed, and the caller waits a cycle (rule 7: "nothing
    sent" and "could not look" are different answers)."""
    try:
        db = get_client()
        res = await _run_sync(
            lambda: db.table("conversations")
            .select("id, metadata, assigned_agent_id, status, mode, leads(created_in_crm, crm_lead_id)")
            .eq("id", conversation_id)
            .limit(1)
            .execute(),
            label="crm_receipts",
        )
        row = (res.data or [{}])[0] or {}
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        leads = row.get("leads")
        leads = [leads] if isinstance(leads, dict) else [x for x in (leads or []) if isinstance(x, dict)]
        marked = [x for x in leads if x.get("created_in_crm")]
        crm_lead = meta.get("crm_lead")
        return {
            "crm_lead": crm_lead if isinstance(crm_lead, dict) else None,
            "created_in_crm": bool(marked),
            "crm_lead_id": next((str(x["crm_lead_id"]) for x in marked if x.get("crm_lead_id")), None),
            # Who holds the chat now: an automatic submit read its rows minutes ago (CodeRabbit #280).
            "assigned_agent_id": row.get("assigned_agent_id"),
            "status": row.get("status"),
            "mode": row.get("mode"),
        }
    except Exception as e:
        logger.error(f"get_crm_receipts conv={conversation_id}: {type(e).__name__}: {e}")
        return None


async def get_last_system_message(conversation_id: str) -> dict | None:
    """Get the most recent system message in a conversation."""
    try:
        db = get_client()
        result = await _run_sync(lambda cid=conversation_id: (
            db.table("messages")
            .select("id, content, created_at")
            .eq("conversation_id", cid)
            .eq("role", "system")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        ))
        return result.data[0] if result.data else None
    except Exception as e:
        logger.warning(f"get_last_system_message error: {e}")
        return None


async def ensure_lead_for_conversation(conversation_id: str) -> dict | None:
    """Get existing lead or create minimal one. Handles UNIQUE constraint race."""
    db = get_client()
    try:
        existing = await _run_sync(lambda conv_id=conversation_id: (
            db.table("leads")
            .select("*")
            .eq("conversation_id", conv_id)
            .limit(1)
            .execute()
        ))
        if existing.data:
            return existing.data[0]

        # Phase 2 (frozen history): stamp the lead with the conversation's
        # team_id at creation so it stays with the team that handled it.
        _team_id = None
        try:
            _cres = await _run_sync(lambda conv_id=conversation_id: (
                db.table("conversations")
                .select("team_id")
                .eq("id", conv_id)
                .single()
                .execute()
            ))
            _team_id = (_cres.data or {}).get("team_id")
        except Exception:
            _team_id = None

        _insert = {"conversation_id": conversation_id}
        if _team_id:
            _insert["team_id"] = _team_id
        result = await _run_sync(lambda payload=_insert: (
            db.table("leads")
            .insert(payload)
            .execute()
        ), idempotent=False)
        return result.data[0] if result.data else None
    except Exception as e:
        logger.error(f"ensure_lead_for_conversation error: {e}")
        try:
            existing = await _run_sync(lambda conv_id=conversation_id: (
                db.table("leads")
                .select("*")
                .eq("conversation_id", conv_id)
                .limit(1)
                .execute()
            ))
            return existing.data[0] if existing.data else None
        except Exception:
            return None


# ════════════════════════════════════════════════════════════════
# AGENT TRACKING (presence + activity)
# ════════════════════════════════════════════════════════════════


async def get_presence_day(user_id: str, day: str) -> dict | None:
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("agent_presence_daily")
            .select("*")
            .eq("user_id", user_id)
            .eq("day", day)
            .execute(),
            label="presence",
        )
        return res.data[0] if res.data else None
    except Exception as e:
        logger.warning(f"get_presence_day error: {e}")
        return None


async def read_presence_day(user_id: str, day: str) -> dict | None:
    """The day's presence row, or None when the day has not started.

    RAISES when the read fails. get_presence_day (above) answers None for
    both, and the heartbeat's tick took a failed read for a new day: it wrote
    first_seen_at = now and minutes_online = 0 over a day already counted.
    Measured 11 Oct - 9 Nov 2026: of the 154 days on which an agent claimed,
    answered or closed a chat, 101 have a row that "starts" more than five
    minutes AFTER that first action (86 of them more than an hour after)."""
    db_client = get_client()
    res = await _run_sync(
        lambda: db_client.table("agent_presence_daily")
        .select("*")
        .eq("user_id", user_id)
        .eq("day", day)
        .execute(),
        label="presence",
    )
    return res.data[0] if res.data else None


async def insert_presence_day(user_id: str, day: str, d: dict) -> None:
    """The first tick of the day. Raises on failure (the caller decides)."""
    db_client = get_client()
    await _run_sync(
        lambda: db_client.table("agent_presence_daily")
        .insert({"user_id": user_id, "day": day, **d})
        .execute(),
        idempotent=False,
        label="presence",
    )


async def update_presence_day(user_id: str, day: str, d: dict) -> None:
    """A later tick: only the fields given. Raises on failure."""
    db_client = get_client()
    await _run_sync(
        lambda: db_client.table("agent_presence_daily")
        .update(d)
        .eq("user_id", user_id)
        .eq("day", day)
        .execute(),
        label="presence",
    )


async def insert_ready_log(user_id: str, is_ready: bool) -> None:
    try:
        db_client = get_client()
        await _run_sync(
            lambda: db_client.table("agent_ready_log")
            .insert({"user_id": user_id, "is_ready": is_ready})
            .execute(),
            idempotent=False,
        )
    except Exception as e:
        logger.warning(f"insert_ready_log error: {e}")


async def insert_activity_log(
    uid: str,
    cid: str,
    action: str,
    reason: str | None = None,
    resp_s: int | None = None,
) -> None:
    try:
        db_client = get_client()
        row: dict = {"user_id": uid, "conversation_id": cid, "action": action}
        if reason:
            row["handoff_reason"] = reason
        if resp_s is not None:
            row["response_seconds"] = resp_s
        await _run_sync(
            lambda: db_client.table("agent_activity_log").insert(row).execute(),
            idempotent=False,
        )
    except Exception as e:
        logger.warning(f"insert_activity_log error: {e}")


async def get_last_take(conversation_id: str, user_id: str) -> tuple[str, Optional[str]]:
    """When this agent's current hold on this chat began with a Take: their latest claim_won in agent_activity_log,
    written before the Take's handoff (and on the database's clock, like every message's created_at).

    ("found", happened_at); ("none", None) when they never took it, or their latest assignment of it came another
    way ("assigned": a new cycle writes its clock with the rest of its metadata); ("failed", None) when the read
    failed (rule 7)."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("agent_activity_log")
            .select("action, happened_at")
            .eq("conversation_id", conversation_id)
            .eq("user_id", user_id)
            .in_("action", ["claim_won", "assigned"])
            .order("happened_at", desc=True)
            .limit(1)
            .execute(),
            label="sweep",
        )
        rows = res.data or []
        if not rows or rows[0].get("action") != "claim_won" or not rows[0].get("happened_at"):
            return ("none", None)
        return ("found", str(rows[0]["happened_at"]))
    except Exception as e:
        logger.error(f"get_last_take conv={conversation_id}: {type(e).__name__}: {e}")
        return ("failed", None)


async def count_agent_messages_since(conversation_id: str, since_iso: str) -> int:
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("messages")
            .select("id", count="exact")  # type: ignore[arg-type]
            .eq("conversation_id", conversation_id)
            .eq("role", "agent")
            .gt("created_at", since_iso)
            .execute()
        )
        return res.count or 0
    except Exception as e:
        logger.warning(f"count_agent_messages_since error: {e}")
        return 0


async def get_agent_ops_status(timeout_seconds: int = 600) -> list:
    from datetime import datetime, timezone

    agents = await get_all_agents_status(timeout_seconds=timeout_seconds)
    today = datetime.now(timezone.utc).date().isoformat()
    today_start = f"{today}T00:00:00+00:00"
    now = datetime.now(timezone.utc)
    db_client = get_client()

    for a in agents:
        aid = a["id"]
        user_row = await get_user_by_id(aid)
        a["is_ready"] = bool((user_row or {}).get("is_ready", False))

        if a.get("last_seen_at"):
            try:
                at = datetime.fromisoformat(
                    a["last_seen_at"].replace("Z", "+00:00")
                )
                a["last_seen_seconds_ago"] = int((now - at).total_seconds())
            except (ValueError, TypeError):
                a["last_seen_seconds_ago"] = None
        else:
            a["last_seen_seconds_ago"] = None

        p = await get_presence_day(aid, today)
        a["today_minutes_online"] = p["minutes_online"] if p else 0
        a["today_first_seen"] = p["first_seen_at"] if p else None

        acts_res = await _run_sync(
            lambda uid=aid: db_client.table("agent_activity_log")
            .select("action,response_seconds")
            .eq("user_id", uid)
            .gte("happened_at", today_start)
            .execute()
        )
        acts = acts_res.data or []
        assigned = [r for r in acts if r["action"] == "assigned"]
        responded = [r for r in acts if r["action"] == "first_response"]
        a["today_chats_assigned"] = len(assigned)
        a["today_chats_responded"] = len(responded)
        resps = [r["response_seconds"] for r in responded if r.get("response_seconds")]
        a["today_avg_response_seconds"] = (
            round(sum(resps) / len(resps)) if resps else None
        )
        a["active_chats_now"] = await get_agent_active_count(aid)

        rl_res = await _run_sync(
            lambda uid=aid: db_client.table("agent_ready_log")
            .select("is_ready,changed_at")
            .eq("user_id", uid)
            .order("changed_at", desc=True)
            .limit(1)
            .execute()
        )
        rl = rl_res.data[0] if rl_res.data else None
        a["ready_since"] = (
            rl["changed_at"] if rl and rl.get("is_ready") else None
        )

    return agents


async def get_agent_history(user_id: str, days: int = 7) -> dict:
    from datetime import datetime, timedelta, timezone

    db_client = get_client()
    fr = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    fr_ts = f"{fr}T00:00:00+00:00"

    pres_res = await _run_sync(
        lambda: db_client.table("agent_presence_daily")
        .select("*")
        .eq("user_id", user_id)
        .gte("day", fr)
        .order("day", desc=True)
        .execute()
    )
    ready_res = await _run_sync(
        lambda: db_client.table("agent_ready_log")
        .select("*")
        .eq("user_id", user_id)
        .gte("changed_at", fr_ts)
        .order("changed_at")
        .execute()
    )
    acts_res = await _run_sync(
        lambda: db_client.table("agent_activity_log")
        .select("*")
        .eq("user_id", user_id)
        .gte("happened_at", fr_ts)
        .order("happened_at")
        .execute()
    )
    return {
        "presence": pres_res.data or [],
        "ready_log": ready_res.data or [],
        "activity": acts_res.data or [],
    }


_PAGE = 1000          # PostgREST's default max-rows: a bigger .limit() is silently cut
_IDS_PER_REQUEST = 100  # keeps an in.(...) filter well under URL limits


async def _select_pages(build, *, label: str = "other", max_pages: int = 20) -> list[dict]:
    """Every row of a read, one PostgREST page at a time.

    `build()` returns a fresh query builder; this adds .range() per page. Stops
    at a short page. Raises on failure — the caller decides what a failed read
    means, a partial list is never passed off as the whole one. That includes
    a read still full at `max_pages`: the rows past the cap are the newest
    ones (every read is ordered oldest first), so it raises instead."""
    rows: list[dict] = []
    for page in range(max_pages):
        lo = page * _PAGE
        res = await _run_sync(lambda lo=lo: build().range(lo, lo + _PAGE - 1).execute(), label=label)
        chunk = res.data or []
        rows.extend(chunk)
        if len(chunk) < _PAGE:
            return rows
    # Full at the cap: one more row says whether anything was left out.
    lo = max_pages * _PAGE
    more = await _run_sync(lambda: build().range(lo, lo).execute(), label=label)
    if not (more.data or []):
        return rows
    logger.error(f"_select_pages[{label}]: still full after {max_pages} pages ({len(rows)} rows); refusing a partial read")
    raise RuntimeError(f"{label}: more than {max_pages * _PAGE} rows, the read would be partial")


async def _select_after(build, *, key: str = "id", label: str = "other", max_pages: int = 20) -> list[dict]:
    """Every row of a read ordered by a unique `key`, one page at a time, each
    page after the last row seen (`key > last`), not at an offset.

    For a set that changes while it is read (open chats that close): under
    .range(), a row that leaves the set between two pages shifts the next page
    by one and the row at the seam is never read. `build()` returns a fresh
    builder ordered by `key`. Raises like _select_pages: a partial list is
    never passed off as the whole one."""
    rows: list[dict] = []
    last = None
    for _ in range(max_pages):
        def page(after=last):
            q = build()
            if after is not None:
                q = q.gt(key, after)
            return q.limit(_PAGE).execute()

        res = await _run_sync(page, label=label)
        chunk = res.data or []
        rows.extend(chunk)
        if len(chunk) < _PAGE:
            return rows
        last = chunk[-1].get(key)
        if last is None:
            raise RuntimeError(f"{label}: a row without {key}, the read can't go on after it")
    # Full at the cap: one more row says whether anything was left out.
    more = await _run_sync(lambda: build().gt(key, last).limit(1).execute(), label=label)
    if not (more.data or []):
        return rows
    logger.error(f"_select_after[{label}]: still full after {max_pages} pages ({len(rows)} rows); refusing a partial read")
    raise RuntimeError(f"{label}: more than {max_pages * _PAGE} rows, the read would be partial")


def _order_inside(q, embedded: str, column: str, *, desc: bool = False):
    """Order the rows INSIDE an embedded resource: `<embedded>.order=<column>.<dir>`.

    Not .order(foreign_table=…): postgrest-py 0.16 writes that as
    `order=<embedded>(<column>)`, PostgREST's related order, which sorts the
    PARENT rows by a to-one relation and answers 400 (PGRST118) for a to-many
    one like conversations → messages."""
    q.params = q.params.add(f"{embedded}.order", f"{column}.{'desc' if desc else 'asc'}")
    return q


async def get_last_message_previews(conversation_ids: list[str], max_len: int = 140) -> dict[str, dict]:
    """The newest non-system message of each conversation on a list page.

    ONE request for the page: PostgREST embeds messages per conversation and
    applies order + limit per parent (a lateral join on idx_msg_conv_created),
    so no thread is ever loaded. Raises on failure; the list endpoint logs it
    and serves the page without previews."""
    ids = [i for i in conversation_ids if i]
    if not ids:
        return {}
    db_client = get_client()
    res = await _run_sync(
        lambda: _order_inside(
            db_client.table("conversations")
            .select("id, messages(role, content, created_at)")
            .in_("id", ids)
            .neq("messages.role", "system")
            .limit(1, foreign_table="messages"),
            "messages", "created_at", desc=True,
        ).execute(),
        label="list_previews",
    )
    out: dict[str, dict] = {}
    for row in res.data or []:
        msgs = row.get("messages") or []
        if not msgs:
            continue
        m = msgs[0]
        text = " ".join(str(m.get("content") or "").split())
        if len(text) > max_len:
            text = text[: max_len - 1].rstrip() + "\u2026"
        out[row["id"]] = {"role": m.get("role"), "content": text, "created_at": m.get("created_at")}
    return out


_DAY_CONV_COLUMNS = (
    "id, chat_number, visitor_name, visitor_phone, visitor_email, status, mode, tunnel, "
    "assigned_agent_id, metadata, last_user_message_at, last_agent_message_at"
)


async def get_agent_day_inputs(user_id: str, since_iso: str) -> dict:
    """Everything "Your day" needs for one operator since `since_iso`.

    Reads only: the operator's activity rows, their open chats, the rows of the
    conversations involved, the operator messages in them (for the first reply)
    and the leads (for the CRM). Raises on any failure — a day built from a
    partial read would show wrong numbers as if they were right."""
    db_client = get_client()
    activity = await _select_pages(
        lambda: db_client.table("agent_activity_log")
        .select("action, conversation_id, happened_at, response_seconds")
        .eq("user_id", user_id)
        .gte("happened_at", since_iso)
        .in_("action", ["claim_won", "deadline_fired", "closed"])
        .order("happened_at"),
        label="agent_day",
    )
    open_res = await _run_sync(
        lambda: db_client.table("conversations")
        .select(_DAY_CONV_COLUMNS)
        .eq("assigned_agent_id", user_id)
        .in_("status", list(OPEN_STATUSES))
        .eq("mode", "human")
        .execute(),
        label="agent_day",
    )
    open_conversations = open_res.data or []

    ids = list({a["conversation_id"] for a in activity if a.get("conversation_id")})
    conversations: dict[str, dict] = {c["id"]: c for c in open_conversations}
    leads: dict[str, dict] = {}
    agent_messages: list[dict] = []
    claimed = list({a["conversation_id"] for a in activity
                    if a.get("action") == "claim_won" and a.get("conversation_id")})
    for i in range(0, len(ids), _IDS_PER_REQUEST):
        chunk = ids[i:i + _IDS_PER_REQUEST]
        res = await _run_sync(
            lambda chunk=chunk: db_client.table("conversations")
            .select(_DAY_CONV_COLUMNS).in_("id", chunk).execute(),
            label="agent_day",
        )
        for c in res.data or []:
            conversations[c["id"]] = c
        lead_res = await _run_sync(
            lambda chunk=chunk: db_client.table("leads")
            .select("conversation_id, created_in_crm, crm_lead_id")
            .in_("conversation_id", chunk).execute(),
            label="agent_day",
        )
        for row in lead_res.data or []:
            if row.get("conversation_id"):
                leads[row["conversation_id"]] = row
    for i in range(0, len(claimed), _IDS_PER_REQUEST):
        chunk = claimed[i:i + _IDS_PER_REQUEST]
        agent_messages.extend(await _select_pages(
            lambda chunk=chunk: db_client.table("messages")
            .select("conversation_id, created_at")
            .in_("conversation_id", chunk)
            .eq("role", "agent")
            .gte("created_at", since_iso)
            .order("created_at"),
            label="agent_day",
        ))
    return {
        "activity": activity,
        "agent_messages": agent_messages,
        "conversations": conversations,
        "leads": leads,
        "open_conversations": open_conversations,
    }


# The owner's Dashboard reads only these columns. The visitor's phone is turned
# into has_phone right after the read: the page needs to know a phone exists,
# never the number.
_OWNER_CONV_COLUMNS = (
    "id, chat_number, tunnel, mode, status, created_at, closed_at, assigned_agent_id, "
    "visitor_name, visitor_phone, "
    "confirmed_at:metadata->>confirmed_at, site:metadata->>site, "
    "utm_source:metadata->>utm_source, page_url:metadata->>page_url, "
    "user_agent:metadata->>user_agent, closed_by_agent_id:metadata->>closed_by_agent_id, team_id"
)
_OWNER_LEAD_COLUMNS = (
    "conversation_id, created_at, origin_code, destination_code, departure_date, return_date, "
    "passengers, trip_type, created_in_crm, crm_push_gate_reason, reviewed_by_qa, reviewed_at"
)


def _strip_phone(row: dict) -> dict:
    phone = row.pop("visitor_phone", None)
    row["has_phone"] = bool((phone or "").strip()) if isinstance(phone, str) else bool(phone)
    return row


async def get_owner_dashboard_inputs(since_iso: str, ready_since_iso: str) -> dict:
    """Everything the owner's Dashboard needs since `since_iso`, read-only.

    Chats created in the window, their leads, every take/went-back/close in it,
    the message timestamps (and the assistant's text, for "where people
    leave"), the AI runs, the Ready log and the user names. Chats taken in the
    window but started before it are read by id. Raises on any failure: a
    dashboard built from a partial read would show wrong numbers as if they
    were right."""
    db_client = get_client()

    def pages(build, label="owner_dash"):
        return _select_pages(build, label=label, max_pages=40)

    (
        convs, leads_rows, activity, user_msgs, agent_msgs, ai_msgs, runs, ready_log,
        users_res, review_res,
    ) = await asyncio.gather(
        pages(lambda: db_client.table("conversations").select(_OWNER_CONV_COLUMNS)
              .gte("created_at", since_iso).order("created_at")),
        pages(lambda: db_client.table("leads").select(_OWNER_LEAD_COLUMNS)
              .gte("created_at", since_iso).order("created_at")),
        pages(lambda: db_client.table("agent_activity_log")
              .select("user_id, conversation_id, action, happened_at, response_seconds")
              .gte("happened_at", since_iso)
              .in_("action", ["claim_won", "assigned", "deadline_fired", "closed"])
              .order("happened_at")),
        pages(lambda: db_client.table("messages").select("conversation_id, created_at")
              .eq("role", "user").gte("created_at", since_iso).order("created_at")),
        pages(lambda: db_client.table("messages").select("conversation_id, created_at")
              .eq("role", "agent").gte("created_at", since_iso).order("created_at")),
        pages(lambda: db_client.table("messages").select("id, conversation_id, content, created_at")
              .eq("role", "ai").gte("created_at", since_iso).order("created_at")),
        pages(lambda: db_client.table("pipeline_runs")
              .select("conversation_id, message_id, cost, latency_ms, had_fallback, intent_detected, created_at")
              .gte("created_at", since_iso).order("created_at")),
        pages(lambda: db_client.table("agent_ready_log").select("user_id, is_ready, changed_at")
              .gte("changed_at", ready_since_iso).order("changed_at")),
        _run_sync(lambda: db_client.table("users").select("id, name, role, tunnel_scope, is_active, avatar_url").execute(),
                  label="owner_dash"),
        _run_sync(lambda: db_client.table("leads").select("reviewed_at")
                  .eq("reviewed_by_qa", True).not_.is_("reviewed_at", "null")
                  .order("reviewed_at", desc=True).limit(1).execute(),
                  label="owner_dash"),
    )
    conversations = {c["id"]: _strip_phone(c) for c in convs if c.get("id")}
    leads: dict[str, dict] = {
        row["conversation_id"]: row for row in leads_rows if row.get("conversation_id")
    }

    # Chats taken in the window but started before it.
    older = sorted({a["conversation_id"] for a in activity
                    if a.get("conversation_id") and a["conversation_id"] not in conversations})
    for i in range(0, len(older), _IDS_PER_REQUEST):
        chunk = older[i:i + _IDS_PER_REQUEST]
        conv_res, lead_res = await asyncio.gather(
            _run_sync(lambda chunk=chunk: db_client.table("conversations")
                      .select(_OWNER_CONV_COLUMNS).in_("id", chunk).execute(), label="owner_dash"),
            _run_sync(lambda chunk=chunk: db_client.table("leads")
                      .select(_OWNER_LEAD_COLUMNS).in_("conversation_id", chunk).execute(), label="owner_dash"),
        )
        for c in conv_res.data or []:
            conversations[c["id"]] = _strip_phone(c)
        for row in lead_res.data or []:
            if row.get("conversation_id"):
                leads.setdefault(row["conversation_id"], row)

    review = (review_res.data or [None])[0] if review_res else None
    return {
        "conversations": list(conversations.values()),
        "leads": leads,
        "activity": activity,
        "user_msgs": user_msgs,
        "agent_msgs": agent_msgs,
        "ai_msgs": ai_msgs,
        "runs": runs,
        "ready_log": ready_log,
        "users": {u["id"]: u for u in (users_res.data or []) if u.get("id")},
        "last_review_at": (review or {}).get("reviewed_at"),
    }


# ── The marketing team's campaign feed (app/services/marketing_feed.py) ──
# Where a chat came from and what came of it, never who: the e-mail and the phone are read only to become
# has_email / has_phone at once (_marketing_strip), and no name is read at all.
_MARKETING_CONV_BASE = (
    "id, chat_number, created_at, visitor_email, visitor_phone, "
    "site:metadata->>site, confirmed_at:metadata->>confirmed_at, "
    "utm_source:metadata->>utm_source, utm_medium:metadata->>utm_medium, utm_campaign:metadata->>utm_campaign, "
    "utm_content:metadata->>utm_content, utm_term:metadata->>utm_term, "
    "gclid:metadata->>gclid, msclkid:metadata->>msclkid, fbclid:metadata->>fbclid, "
    # Google's click ids where gclid is not set (Apple devices and apps) and ChatGPT's ad click: the widget has read
    # them since 8 Dec 2026 (app/security/metadata.py), the feed sends them since 21 Dec 2026.
    "gbraid:metadata->>gbraid, wbraid:metadata->>wbraid, oppref:metadata->>oppref, "
    "kayak_click_id:metadata->>kayak_click_id, page_url:metadata->>page_url, referrer:metadata->>referrer, "
    "card:metadata->>proactive_trigger, user_agent:metadata->>user_agent"
)
# Columns of later migrations (024 the activity clocks, 059 contact_at): a database without one is a normal case,
# read again without it (CLAUDE.md, the activity clocks' own rule in _rows_with_last_message).
_MARKETING_CONV_OPTIONAL = ("contact_at", "last_user_message_at")
_MARKETING_LEAD_COLUMNS = (
    "conversation_id, created_in_crm, created_in_crm_at, origin_code, destination_code, cabin_class, trip_type, "
    "passengers"
)
# How many id chunks are read at once.
_MARKETING_CHUNKS_AT_ONCE = 5


def _marketing_strip(row: dict) -> dict:
    email = row.pop("visitor_email", None)
    phone = row.pop("visitor_phone", None)
    row["has_email"] = bool(email.strip()) if isinstance(email, str) else bool(email)
    row["has_phone"] = bool(phone.strip()) if isinstance(phone, str) else bool(phone)
    return row


def _marketing_conv_columns(drop: frozenset) -> str:
    return _MARKETING_CONV_BASE + "".join(f", {c}" for c in _MARKETING_CONV_OPTIONAL if c not in drop)


async def _marketing_read(table: str, read):
    """read(hide_decoys, dropped_columns) → its result. A stored decoy is always left out when is_decoy exists,
    whatever DECOYS_ENABLED says (a decoy stays one after the switch is off). A missing is_decoy (038) or optional
    column is a normal case: the read is made again without it. Any other failure is raised."""
    # The filter is always tried first, even in the minute after a failed probe: a decoy written then would reach the
    # totals and the posted events, and a post cannot be called back (CodeRabbit #315). A column that is really
    # missing costs one failed read, then the read is made without it.
    hide = True
    drop: set[str] = set()
    for _ in range(1 + 1 + len(_MARKETING_CONV_OPTIONAL)):
        try:
            return await read(hide, frozenset(drop))
        except Exception as e:
            if not _is_missing_column_error(e):
                raise
            msg = str(e)
            if hide and "is_decoy" in msg:
                logger.warning(f"marketing: {table}.is_decoy missing, read again without the decoy filter")
                _downgrade_decoy(table, e)
                hide = False
                continue
            gone = [c for c in _MARKETING_CONV_OPTIONAL if c in msg and c not in drop]
            if not gone:
                raise
            logger.warning(f"marketing: {table} has no {', '.join(gone)}, read again without it")
            drop.update(gone)
    raise RuntimeError(f"marketing: {table} read kept failing on missing columns")


async def _marketing_by_ids(ids: list[str], one_chunk) -> list[dict]:
    """one_chunk(ids) for each chunk of ids, a few at a time, rows together. Raises on any failure."""
    chunks = [ids[i:i + _IDS_PER_REQUEST] for i in range(0, len(ids), _IDS_PER_REQUEST)]
    rows: list[dict] = []
    for i in range(0, len(chunks), _MARKETING_CHUNKS_AT_ONCE):
        for part in await asyncio.gather(*(one_chunk(c) for c in chunks[i:i + _MARKETING_CHUNKS_AT_ONCE])):
            rows.extend(part)
    return rows


async def _marketing_leads(conversation_ids: list[str]) -> dict[str, dict]:
    """The lead of each of these chats (whenever it was made), one per chat: the one that reached the CRM if two."""
    db_client = get_client()

    async def chunk(ids: list[str]) -> list[dict]:
        async def read(hide: bool, _drop: frozenset):
            q = db_client.table("leads").select(_MARKETING_LEAD_COLUMNS).in_("conversation_id", ids)
            res = await _run_sync(lambda: (q.eq("is_decoy", False) if hide else q).execute(), label="marketing")
            return res.data or []
        return await _marketing_read("leads", read)

    leads: dict[str, dict] = {}
    for row in await _marketing_by_ids(conversation_ids, chunk):
        cid = row.get("conversation_id")
        if cid and (cid not in leads or (row.get("created_in_crm") and not leads[cid].get("created_in_crm"))):
            leads[cid] = row
    return leads


async def get_marketing_chats(since_iso: str, until_iso: str) -> tuple[list[dict], dict[str, dict], bool]:
    """Chats started in [since, until), not decoys, the lead of each, and whether the activity clock
    (last_user_message_at) was there to read. Raises on any failure: a campaign total read in part would be sent as
    if it were whole."""
    db_client = get_client()
    seen: dict[str, frozenset] = {}

    async def read(hide: bool, drop: frozenset):
        seen["drop"] = drop

        def build(after: Optional[tuple[str, str]]):
            q = (db_client.table("conversations").select(_marketing_conv_columns(drop))
                 .gte("created_at", since_iso).lt("created_at", until_iso))
            if after:
                q = q.or_(f'created_at.gt."{after[0]}",and(created_at.eq."{after[0]}",id.gt.{after[1]})')
            return (q.eq("is_decoy", False) if hide else q).order("created_at").order("id")

        # Page after the last row seen by (created_at, id), not at an offset: a row arriving between two pages
        # cannot shift the next one (CodeRabbit #315; the caller stops at a settled bound too).
        rows: list[dict] = []
        after = None
        for _ in range(40):
            res = await _run_sync(lambda a=after: build(a).limit(_PAGE).execute(), label="marketing")
            chunk = res.data or []
            rows.extend(chunk)
            if len(chunk) < _PAGE:
                return rows
            last = chunk[-1]
            if not last.get("created_at") or not last.get("id"):
                raise RuntimeError("marketing: a chat without created_at or id, the read can't go on after it")
            after = (last["created_at"], last["id"])
        more = await _run_sync(lambda: build(after).limit(1).execute(), label="marketing")
        if more.data:
            raise RuntimeError(f"marketing: more than {40 * _PAGE} chats in the window, the read would be partial")
        return rows

    convs = [_marketing_strip(c) for c in await _marketing_read("conversations", read)]
    leads = await _marketing_leads([c["id"] for c in convs if c.get("id")])
    return convs, leads, "last_user_message_at" not in seen.get("drop", frozenset())


async def get_marketing_chats_by_id(ids: list[str]) -> tuple[dict[str, dict], dict[str, dict]]:
    """The chats (not decoys) and leads of these conversation ids, for the events."""
    db_client = get_client()

    async def chunk(part: list[str]) -> list[dict]:
        async def read(hide: bool, drop: frozenset):
            q = db_client.table("conversations").select(_marketing_conv_columns(drop)).in_("id", part)
            res = await _run_sync(lambda: (q.eq("is_decoy", False) if hide else q).execute(), label="marketing")
            return res.data or []
        return await _marketing_read("conversations", read)

    convs = {c["id"]: _marketing_strip(c) for c in await _marketing_by_ids(ids, chunk) if c.get("id")}
    return convs, await _marketing_leads(list(convs))


# The moments the feed's events are read from: (table, time column, id column).
_MARKETING_EVENT_SOURCES = {
    "chat.started": ("conversations", "created_at", "id"),
    "contact.left": ("conversations", "contact_at", "id"),
    "lead.in_crm": ("leads", "created_in_crm_at", "conversation_id"),
}


async def get_marketing_moments(kind: str, after_iso: str, after_id: str, until_iso: str, limit: int) -> list[dict]:
    """Up to `limit` rows of one kind of event after the position (after_iso, after_id) and at or before `until`,
    oldest first then by id, as {conversation_id, at}. The position is applied before the limit, so any number of
    events at one instant are read page after page. after_id "" = before every id at after_iso. Decoys are left
    out. A database without the event's column (contact_at before 059) has no such events. Raises on failure."""
    table, col, id_col = _MARKETING_EVENT_SOURCES[kind]
    db_client = get_client()

    async def read(hide: bool, drop: frozenset):
        if col in drop:
            return []
        q = db_client.table(table).select(f"{id_col}, {col}").lte(col, until_iso)
        if after_id:
            q = q.or_(f'{col}.gt."{after_iso}",and({col}.eq."{after_iso}",{id_col}.gt.{after_id})')
        else:
            q = q.gte(col, after_iso)
        if hide:
            q = q.eq("is_decoy", False)
        if kind == "lead.in_crm":
            q = q.eq("created_in_crm", True)
        q = q.order(col).order(id_col).limit(min(limit, _PAGE))
        res = await _run_sync(lambda: q.execute(), label="marketing")
        return res.data or []

    rows = await _marketing_read(table, read)
    return [{"conversation_id": r.get(id_col), "at": r.get(col)} for r in rows if r.get(id_col) and r.get(col)]


# ── To read: chats taken in the last two weeks, and one chat for reading ──
_READ_CONV_COLUMNS = (
    "id, chat_number, visitor_name, tunnel, status, mode, created_at, closed_at, team_id, "
    "assigned_agent_id, confirmed_at:metadata->>confirmed_at, closed_by_agent_id:metadata->>closed_by_agent_id"
)
_READ_LEAD_COLUMNS = (
    "id, conversation_id, origin_code, destination_code, route_display, departure_date, return_date, "
    "passengers, trip_type, cabin_class, created_in_crm, crm_lead_id, crm_push_gate_reason"
)
_TAKE_LOG_ACTIONS = ["claim_won", "assigned", "deadline_fired", "closed"]


async def get_to_read_inputs(since_iso: str) -> dict:
    """Every take, went-back and close since `since_iso`, the chats they
    belong to, those chats' client and operator messages and their leads.
    Read-only. Raises on any failure: a list built from a partial read would
    leave lost chats out without saying so."""
    db_client = get_client()
    activity, users_res = await asyncio.gather(
        _select_pages(lambda: db_client.table("agent_activity_log")
                      .select("user_id, conversation_id, action, happened_at")
                      .gte("happened_at", since_iso).in_("action", _TAKE_LOG_ACTIONS)
                      .order("happened_at"), label="to_read", max_pages=20),
        _run_sync(lambda: db_client.table("users").select("id, name, role").execute(), label="to_read"),
    )
    ids = sorted({a["conversation_id"] for a in activity if a.get("conversation_id")})
    convs: list[dict] = []
    leads: list[dict] = []
    messages: list[dict] = []
    for i in range(0, len(ids), _IDS_PER_REQUEST):
        chunk = ids[i:i + _IDS_PER_REQUEST]
        conv_res, lead_res, msg_rows = await asyncio.gather(
            _run_sync(lambda chunk=chunk: db_client.table("conversations").select(_READ_CONV_COLUMNS)
                      .in_("id", chunk).execute(), label="to_read"),
            _run_sync(lambda chunk=chunk: db_client.table("leads").select(_READ_LEAD_COLUMNS)
                      .in_("conversation_id", chunk).execute(), label="to_read"),
            _select_pages(lambda chunk=chunk: db_client.table("messages")
                          .select("conversation_id, role, content, created_at")
                          .in_("conversation_id", chunk).in_("role", ["user", "agent"])
                          .order("created_at"), label="to_read", max_pages=20),
        )
        convs.extend(conv_res.data or [])
        leads.extend(lead_res.data or [])
        messages.extend(msg_rows)
    return {
        "activity": activity, "conversations": convs, "leads": leads, "messages": messages,
        "users": {u["id"]: u for u in (users_res.data or []) if u.get("id")},
    }


async def get_reading_inputs(conversation_id: str, week_since_iso: str) -> Optional[dict]:
    """One chat for the To read reader: the chat, its lead, every message,
    its take log, the Ready changes of the people who had it, and the week of
    the last person who had it. None when the chat doesn't exist. Raises on
    any failure."""
    db_client = get_client()
    conv_res = await _run_sync(
        lambda: db_client.table("conversations")
        .select(_READ_CONV_COLUMNS + ", visitor_phone, visitor_email")
        .eq("id", conversation_id).limit(1).execute(),
        label="to_read",
    )
    conv = (conv_res.data or [None])[0]
    if not conv:
        return None
    lead_res, messages, activity, users_res = await asyncio.gather(
        _run_sync(lambda: db_client.table("leads").select(_READ_LEAD_COLUMNS)
                  .eq("conversation_id", conversation_id).limit(1).execute(), label="to_read"),
        _select_pages(lambda: db_client.table("messages").select("id, role, content, created_at")
                      .eq("conversation_id", conversation_id).order("created_at"),
                      label="to_read", max_pages=10),
        _run_sync(lambda: db_client.table("agent_activity_log")
                  .select("user_id, conversation_id, action, happened_at")
                  .eq("conversation_id", conversation_id).in_("action", _TAKE_LOG_ACTIONS)
                  .order("happened_at").execute(), label="to_read"),
        _run_sync(lambda: db_client.table("users").select("id, name, role").execute(), label="to_read"),
    )
    acts = activity.data or []
    people = sorted({a["user_id"] for a in acts if a.get("user_id")})
    last = next((a.get("user_id") for a in reversed(acts) if a.get("action") in ("claim_won", "assigned")), None)
    ready_log: list[dict] = []
    week: list[dict] = []
    if people:
        ready_res = await _run_sync(
            lambda: db_client.table("agent_ready_log").select("user_id, is_ready, changed_at")
            .in_("user_id", people).gte("changed_at", conv.get("created_at") or week_since_iso)
            .order("changed_at").limit(500).execute(),
            label="to_read",
        )
        ready_log = ready_res.data or []
    if last:
        week = await _select_pages(
            lambda: db_client.table("agent_activity_log")
            .select("user_id, conversation_id, action, happened_at")
            .eq("user_id", last).gte("happened_at", week_since_iso).in_("action", _TAKE_LOG_ACTIONS)
            .order("happened_at"), label="to_read", max_pages=5,
        )
    for m in messages:
        m["conversation_id"] = conversation_id
    return {
        "conv": conv,
        "lead": (lead_res.data or [None])[0],
        "messages": messages,
        "activity": acts,
        "ready_log": ready_log,
        "agent_week": week,
        "users": {u["id"]: u for u in (users_res.data or []) if u.get("id")},
    }


# ── Team · Now: the floor right now, and one person's day ──
_FLOOR_CONV_COLUMNS = (
    "id, chat_number, tunnel, status, mode, created_at, queued_at, assigned_agent_id, team_id, "
    "visitor_name, last_user_message_at, last_agent_message_at, message_count"
)
_TEAM_USER_COLUMNS = "id, name, email, role, tunnel_scope, team_id, is_ready, last_seen_at, is_active, avatar_url"


async def get_team_now_inputs(day_start_iso: str) -> dict:
    """Everyone active, the active teams, every open chat (with its lead's
    route), today's take log and operator messages, and the Ready log since
    the day before. Read-only. Raises on any failure: a floor drawn from a
    partial read would show people as free who aren't."""
    db_client = get_client()
    ready_since = (datetime.fromisoformat(day_start_iso) - timedelta(days=1)).isoformat()
    users_res, teams_res, convs, activity, agent_msgs, ready_log = await asyncio.gather(
        _run_sync(lambda: db_client.table("users").select(_TEAM_USER_COLUMNS)
                  .eq("is_active", True).execute(), label="team_now"),
        _run_sync(lambda: db_client.table("teams").select("id, name, shift_start, shift_end, supervisor_id, pm_id")
                  .eq("is_active", True).execute(), label="team_now"),
        _select_pages(lambda: db_client.table("conversations").select(_FLOOR_CONV_COLUMNS)
                      .in_("status", list(OPEN_STATUSES)).order("created_at"),
                      label="team_now", max_pages=5),
        _select_pages(lambda: db_client.table("agent_activity_log")
                      .select("user_id, conversation_id, action, happened_at")
                      .gte("happened_at", day_start_iso).in_("action", _TAKE_LOG_ACTIONS)
                      .order("happened_at"), label="team_now", max_pages=10),
        _select_pages(lambda: db_client.table("messages").select("conversation_id, created_at")
                      .eq("role", "agent").gte("created_at", day_start_iso).order("created_at"),
                      label="team_now", max_pages=10),
        _select_pages(lambda: db_client.table("agent_ready_log").select("user_id, is_ready, changed_at")
                      .gte("changed_at", ready_since).order("changed_at"), label="team_now", max_pages=5),
    )
    ids = [c["id"] for c in convs if c.get("id")]
    leads: list[dict] = []
    for i in range(0, len(ids), _IDS_PER_REQUEST):
        chunk = ids[i:i + _IDS_PER_REQUEST]
        res = await _run_sync(lambda chunk=chunk: db_client.table("leads").select(_READ_LEAD_COLUMNS)
                              .in_("conversation_id", chunk).execute(), label="team_now")
        leads.extend(res.data or [])
    return {
        "users": users_res.data or [],
        "teams": teams_res.data or [],
        "conversations": convs,
        "leads": leads,
        "activity": activity,
        "agent_msgs": agent_msgs,
        "ready_log": ready_log,
    }


async def get_person_day_inputs(user_id: str, day_start_iso: str) -> Optional[dict]:
    """One person's day: the user and their team, today's take log (with
    takes lost) and their chats' operator messages, the Ready log since the
    day before, seven days of hours online, the chats they have now. None
    when the user doesn't exist. Raises on any failure."""
    db_client = get_client()
    user_res = await _run_sync(lambda: db_client.table("users").select(_TEAM_USER_COLUMNS)
                               .eq("id", user_id).limit(1).execute(), label="team_now")
    user = (user_res.data or [None])[0]
    if not user:
        return None
    day_start = datetime.fromisoformat(day_start_iso)
    week_day = (day_start - timedelta(days=7)).date().isoformat()
    activity, ready_log, presence_res, open_res = await asyncio.gather(
        _select_pages(lambda: db_client.table("agent_activity_log")
                      .select("user_id, conversation_id, action, happened_at")
                      .eq("user_id", user_id).gte("happened_at", day_start_iso)
                      .in_("action", [*_TAKE_LOG_ACTIONS, "claim_lost"]).order("happened_at"),
                      label="team_now", max_pages=5),
        _select_pages(lambda: db_client.table("agent_ready_log").select("user_id, is_ready, changed_at")
                      .eq("user_id", user_id).gte("changed_at", (day_start - timedelta(days=1)).isoformat())
                      .order("changed_at"), label="team_now", max_pages=3),
        _run_sync(lambda: db_client.table("agent_presence_daily")
                  .select("day, first_seen_at, last_seen_at, minutes_online")
                  .eq("user_id", user_id).gte("day", week_day).order("day").execute(), label="team_now"),
        _run_sync(lambda: db_client.table("conversations").select(_FLOOR_CONV_COLUMNS)
                  .eq("assigned_agent_id", user_id).in_("status", list(OPEN_STATUSES)).execute(),
                  label="team_now"),
    )
    ids = sorted({a["conversation_id"] for a in activity if a.get("conversation_id")})
    convs: dict[str, dict] = {}
    agent_msgs: list[dict] = []
    for i in range(0, len(ids), _IDS_PER_REQUEST):
        chunk = ids[i:i + _IDS_PER_REQUEST]
        conv_res, msg_rows = await asyncio.gather(
            _run_sync(lambda chunk=chunk: db_client.table("conversations").select("id, visitor_name")
                      .in_("id", chunk).execute(), label="team_now"),
            _select_pages(lambda chunk=chunk: db_client.table("messages").select("conversation_id, created_at")
                          .in_("conversation_id", chunk).eq("role", "agent").gte("created_at", day_start_iso)
                          .order("created_at"), label="team_now", max_pages=5),
        )
        for c in conv_res.data or []:
            convs[c["id"]] = c
        agent_msgs.extend(msg_rows)
    team = None
    if user.get("team_id"):
        team_res = await _run_sync(lambda: db_client.table("teams").select("id, name, shift_start, shift_end")
                                   .eq("id", user["team_id"]).limit(1).execute(), label="team_now")
        team = (team_res.data or [None])[0]
    return {
        "user": user,
        "team": team,
        "activity": activity,
        "agent_msgs": agent_msgs,
        "conversations": convs,
        "ready_log": ready_log,
        "presence_days": presence_res.data or [],
        "open_chats": open_res.data or [],
    }


# ── Leads: every lead with the fields of its chat the Leads page needs ──
# The page's tabs, filters and counts all need the conversation's
# confirmed_at, status and closer, which live in metadata. Reading the whole
# set (two paged reads, ~3.3k rows in Nov 2026) and filtering in memory keeps
# one definition for every number on the page. Shared for a short while and
# dropped on every lead write made through the panel.
_LEADS_UNIVERSE_TTL = 20
_LEADS_UNIVERSE: dict = {"at": 0.0, "rows": []}
_LEADS_UNIVERSE_LOCK = asyncio.Lock()
LEADS_UNIVERSE_HEALTH: dict = {"hits": 0, "reads": 0, "rows": 0}

# No date-flexibility column: flexible_dates is gone with migration 050 and
# dates_flexibility arrives with 040, so either one would 400 this read for
# part of the rollout. The list never shows it; the opened lead reads it
# whole (select *).
_UNIVERSE_LEAD_COLUMNS = (
    "id, conversation_id, created_at, updated_at, origin_code, destination_code, route_display, "
    "departure_date, return_date, passengers, children_count, infant_count, trip_type, cabin_class, "
    "score, tier, status, team_id, created_in_crm, created_in_crm_at, crm_lead_id, "
    "crm_push_gate_reason, crm_push_attempts, reviewed_by_qa, reviewed_at, reviewed_by, qa_notes, "
    # How the client asked to be reached and the price they saw (the offers queue, offers_view).
    "contact_channel:intent_signals->>contact_channel, "
    "callback_requested:intent_signals->>callback_requested, price_seen:intent_signals->>price_seen"
)
_UNIVERSE_CONV_COLUMNS = (
    "id, chat_number, visitor_name, visitor_email, visitor_phone, status, mode, tunnel, "
    "assigned_agent_id, last_agent_message_at, closed_at, queued_at, "
    "confirmed_at:metadata->>confirmed_at, closed_by_agent_id:metadata->>closed_by_agent_id, "
    # The offers queue: the blind rule's last input, a number to check, and the marks.
    "engaged_agent_id:metadata->>engaged_agent_id, phone_to_check:metadata->>phone_to_check, "
    "offer_sent_at:metadata->>offer_sent_at, offer_sent_by:metadata->>offer_sent_by, "
    "offer_skipped_at:metadata->>offer_skipped_at, offer_skipped_by:metadata->>offer_skipped_by, "
    # The decoys, which the QA sample never picks.
    "is_decoy, "
    # The QA sample (app/services/qa_sample.py): how the lead reached the CRM, and the client's last word.
    "crm:metadata->crm, last_user_message_at"
)


def _universe_conv_columns(with_queued_at: bool, with_decoy: bool = True) -> str:
    cols = _UNIVERSE_CONV_COLUMNS if with_queued_at else _UNIVERSE_CONV_COLUMNS.replace("closed_at, queued_at, ", "closed_at, ")
    return cols if with_decoy else cols.replace("is_decoy, ", "")


async def _universe_convs(db_client) -> list[dict]:
    """The conversations half of the universe. Without conversations.queued_at (034 not applied) or
    is_decoy (038) it is read without that column, as the chat list, get_blind_inputs and the decoy helpers
    do (a row without is_decoy reads as no decoy); any other failure raises."""
    use_queued_at = _queued_at_column_available()
    # The marker whenever the column exists, not only while DECOYS_ENABLED is on: the QA sample skips every
    # row it marks (CodeRabbit #273).
    use_decoy = _decoy_column_readable("conversations")

    def read(with_queued_at: bool, with_decoy: bool):
        return _select_pages(lambda: db_client.table("conversations")
                             .select(_universe_conv_columns(with_queued_at, with_decoy))
                             .order("created_at"), label="leads_universe", max_pages=50)

    for _ in range(3):
        try:
            return await read(use_queued_at, use_decoy)
        except Exception as e:
            if not _is_missing_column_error(e):
                raise
            if use_decoy and "is_decoy" in str(e):
                _downgrade_decoy("conversations", e)
                use_decoy = False
            elif use_queued_at and "queued_at" in str(e):
                _downgrade_queued_at(e)
                use_queued_at = False
            else:
                raise
    return await read(use_queued_at, use_decoy)


def invalidate_leads_universe() -> None:
    _LEADS_UNIVERSE["at"] = 0.0


async def get_leads_universe() -> list[dict]:
    """Every lead joined with its conversation's fields. Raises on failure: a
    list built from half a read would hide leads as if they didn't exist."""
    if time.monotonic() - _LEADS_UNIVERSE["at"] < _LEADS_UNIVERSE_TTL:
        LEADS_UNIVERSE_HEALTH["hits"] += 1
        return _LEADS_UNIVERSE["rows"]
    async with _LEADS_UNIVERSE_LOCK:
        if time.monotonic() - _LEADS_UNIVERSE["at"] < _LEADS_UNIVERSE_TTL:
            LEADS_UNIVERSE_HEALTH["hits"] += 1
            return _LEADS_UNIVERSE["rows"]
        db_client = get_client()
        leads_rows, conv_rows = await asyncio.gather(
            _select_pages(lambda: db_client.table("leads").select(_UNIVERSE_LEAD_COLUMNS)
                          .order("created_at"), label="leads_universe", max_pages=50),
            _universe_convs(db_client),
        )
        convs = {c["id"]: c for c in conv_rows if c.get("id")}
        rows = []
        for lead in leads_rows:
            c = convs.get(lead.get("conversation_id"))
            if not c:
                continue
            row = dict(lead)
            row.update({
                "chat_number": c.get("chat_number"),
                "visitor_name": c.get("visitor_name"),
                "visitor_email": c.get("visitor_email"),
                "visitor_phone": c.get("visitor_phone"),
                "conversation_status": c.get("status"),
                "conversation_mode": c.get("mode"),
                "tunnel": c.get("tunnel"),
                "assigned_agent_id": c.get("assigned_agent_id"),
                "last_agent_message_at": c.get("last_agent_message_at"),
                "conversation_closed_at": c.get("closed_at"),
                "confirmed_at": c.get("confirmed_at"),
                "closed_by_agent_id": c.get("closed_by_agent_id"),
                "queued_at": c.get("queued_at"),
                "engaged_agent_id": c.get("engaged_agent_id"),
                "phone_to_check": c.get("phone_to_check"),
                "offer_sent_at": c.get("offer_sent_at"),
                "offer_sent_by": c.get("offer_sent_by"),
                "offer_skipped_at": c.get("offer_skipped_at"),
                "offer_skipped_by": c.get("offer_skipped_by"),
                "is_decoy": bool(c.get("is_decoy")),
                "crm": c.get("crm") if isinstance(c.get("crm"), dict) else None,
                "last_user_message_at": c.get("last_user_message_at"),
            })
            rows.append(row)
        _LEADS_UNIVERSE.update({"at": time.monotonic(), "rows": rows})
        LEADS_UNIVERSE_HEALTH["reads"] += 1
        LEADS_UNIVERSE_HEALTH["rows"] = len(rows)
        return rows


async def get_user_names() -> dict[str, str]:
    """id → name for every user, for "chat with" and "closed by". Raises."""
    db_client = get_client()
    res = await _run_sync(lambda: db_client.table("users").select("id, name, email").execute(), label="names")
    return {u["id"]: (u.get("name") or u.get("email") or "") for u in (res.data or []) if u.get("id")}


async def get_user_names_and_photos() -> tuple[dict[str, str], dict[str, str]]:
    """id → name (as get_user_names) and id → photo link for the users who
    have one, from one read. Raises."""
    db_client = get_client()
    res = await _run_sync(lambda: db_client.table("users").select("id, name, email, avatar_url").execute(), label="names")
    rows = [u for u in (res.data or []) if u.get("id")]
    names = {u["id"]: (u.get("name") or u.get("email") or "") for u in rows}
    photos = {u["id"]: url for u in rows if (url := (u.get("avatar_url") or "").strip())}
    return names, photos


async def get_earlier_leads(lead_id: str, email: Optional[str], phone: Optional[str]) -> list[dict]:
    """Other chats with this phone or e-mail, newest first, at most 10.
    Raises on failure; the caller decides."""
    db_client = get_client()
    found: dict[str, dict] = {}
    for col, value in (("visitor_email", (email or "").strip()), ("visitor_phone", (phone or "").strip())):
        if not value:
            continue
        res = await _run_sync(
            lambda col=col, value=value: db_client.table("conversations")
            .select("id, chat_number, created_at, status, assigned_agent_id, leads(id, origin_code, destination_code, created_in_crm, crm_lead_id)")
            .eq(col, value)
            .order("created_at", desc=True)
            .limit(11)
            .execute(),
            label="earlier_leads",
        )
        for c in res.data or []:
            found[c["id"]] = c
    out = []
    for c in sorted(found.values(), key=lambda x: x.get("created_at") or "", reverse=True):
        lead = (c.get("leads") or [None])[0] if isinstance(c.get("leads"), list) else c.get("leads")
        if lead and lead.get("id") == lead_id:
            continue
        out.append({
            "conversation_id": c["id"],
            "chat_number": c.get("chat_number"),
            "created_at": c.get("created_at"),
            "status": c.get("status"),
            "lead_id": (lead or {}).get("id"),
            "route": f"{lead.get('origin_code')} → {lead.get('destination_code')}"
            if lead and lead.get("origin_code") and lead.get("destination_code") else None,
            "in_crm": bool((lead or {}).get("created_in_crm")),
            "crm_lead_id": (lead or {}).get("crm_lead_id"),
        })
    return out[:10]


# ── Users & access: how each person signs in, their invite, the access log ──


async def get_sign_in_facts(user_ids: list[str]) -> dict[str, dict]:
    """Per user: whether a password is set (never the hash itself) and their
    newest set-password invite. Raises on failure."""
    ids = [i for i in user_ids if i]
    if not ids:
        return {}
    db_client = get_client()
    out: dict[str, dict] = {i: {"has_password": False, "invite": None} for i in ids}
    for k in range(0, len(ids), _IDS_PER_REQUEST):
        chunk = ids[k:k + _IDS_PER_REQUEST]
        pw_res, tok_res = await asyncio.gather(
            _run_sync(lambda chunk=chunk: db_client.table("users").select("id, password_hash")
                      .in_("id", chunk).execute(), label="sign_in_facts"),
            _run_sync(lambda chunk=chunk: db_client.table("invite_tokens")
                      .select("user_id, expires_at, used_at, created_at, created_by")
                      .eq("purpose", "set_password").in_("user_id", chunk)
                      .order("created_at", desc=True).execute(), label="sign_in_facts"),
        )
        for row in pw_res.data or []:
            out[row["id"]]["has_password"] = bool(row.get("password_hash"))
        for tok in tok_res.data or []:
            uid = tok.get("user_id")
            if uid in out and out[uid]["invite"] is None:
                out[uid]["invite"] = {
                    "expires_at": tok.get("expires_at"),
                    "used_at": tok.get("used_at"),
                    "sent_at": tok.get("created_at"),
                    "sent_by": tok.get("created_by"),
                }
    return out


async def get_access_log_inputs(limit: int = 200) -> dict:
    """The raw rows behind the access log, newest first. Never the invite
    token itself. Raises on failure."""
    db_client = get_client()
    audit, toggles, invites, users = await asyncio.gather(
        _run_sync(lambda: db_client.table("user_access_audit")
                  .select("target_user_id, changed_by_user_id, old_role, new_role, old_tunnel_scope, "
                          "new_tunnel_scope, old_is_active, new_is_active, changed_fields, created_at")
                  .order("created_at", desc=True).limit(limit).execute(), label="access_log"),
        _run_sync(lambda: db_client.table("audit_log")
                  .select("user_id, action, target_id, details, created_at")
                  .in_("action", ["chat_enabled_toggle", "password_reset_manual"])
                  .order("created_at", desc=True).limit(limit).execute(), label="access_log"),
        _run_sync(lambda: db_client.table("invite_tokens")
                  .select("user_id, created_by, created_at")
                  .eq("purpose", "set_password").not_.is_("created_by", "null")
                  .order("created_at", desc=True).limit(limit).execute(), label="access_log"),
        _run_sync(lambda: db_client.table("users").select("id, name, email, role, created_at").execute(),
                  label="access_log"),
    )
    return {
        "audit": audit.data or [],
        "toggles": toggles.data or [],
        "invites": invites.data or [],
        "users": {u["id"]: u for u in (users.data or []) if u.get("id")},
    }


async def get_handover_facts(user_id: str, since_iso: str) -> dict:
    """What deactivating someone touches: their open chats, the clients who
    would come back to them (the 90-day sticky routing), and their leads.
    Raises on failure."""
    db_client = get_client()
    open_res, closed, leads_res = await asyncio.gather(
        _run_sync(lambda: db_client.table("conversations")
                  .select("id, chat_number, visitor_name, status, tunnel")
                  .eq("assigned_agent_id", user_id).in_("status", ["active", "needs_agent", "waiting"])
                  .execute(), label="handover"),
        _select_pages(lambda: db_client.table("conversations")
                      .select("visitor_id, visitor_email, visitor_phone")
                      .eq("assigned_agent_id", user_id).eq("status", "closed")
                      .gte("updated_at", since_iso).order("updated_at"), label="handover"),
        _run_sync(lambda: db_client.table("leads")
                  .select("id, conversations!inner(assigned_agent_id)", count="exact")  # type: ignore[arg-type]
                  .eq("conversations.assigned_agent_id", user_id).limit(1).execute(), label="handover"),
    )
    clients = set()
    for c in closed:
        key = c.get("visitor_id") or c.get("visitor_email") or c.get("visitor_phone")
        if key:
            clients.add(key)
    return {
        "open_chats": [
            {"id": c["id"], "chat_number": c.get("chat_number"), "tunnel": c.get("tunnel"),
             "first_name": ((c.get("visitor_name") or "").strip().split() or [""])[0]}
            for c in (open_res.data or [])
        ],
        "clients_90_days": len(clients),
        "leads": leads_res.count or 0,
    }


async def reset_stale_ready_users(timeout_seconds: int = 600) -> list[dict]:
    """Reset is_ready for operators whose heartbeat stopped (tab closed, etc.)."""
    try:
        db_client = get_client()
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)
        ).isoformat()

        def _select():
            return (
                db_client.table("users")
                .select("id, name")
                .eq("is_ready", True)
                .lt("last_seen_at", cutoff)
                .execute()
            )

        res = await _run_sync(_select)
        stale = res.data or []
        for u in stale:
            uid = u["id"]

            def _reset(user_id=uid):
                return (
                    db_client.table("users")
                    .update({"is_ready": False})
                    .eq("id", user_id)
                    .execute()
                )

            await _run_sync(_reset)
            from app.services import agent_presence
            agent_presence.forget(uid)
            try:

                def _audit(user_id=uid):
                    return (
                        db_client.table("agent_ready_log")
                        .insert({"user_id": user_id, "is_ready": False})
                        .execute()
                    )

                await _run_sync(_audit, idempotent=False)
            except Exception:
                pass  # table may not exist on older deployments
        return stale
    except Exception as e:
        logger.error(f"reset_stale_ready_users error: {e}")
        return []


# ── Operator History per Conversation ──


async def get_activity_for_conversation(conversation_id: str) -> list[dict]:
    """Operator events for a conversation from activity_log."""
    try:
        db_client = get_client()

        def _q():
            return (
                db_client.table("agent_activity_log")
                .select("action, user_id, happened_at, handoff_reason, response_seconds")
                .eq("conversation_id", conversation_id)
                .order("happened_at")
                .execute()
            )

        res = await _run_sync(_q)
        events = res.data or []
        uids = list({e["user_id"] for e in events if e.get("user_id")})
        names: dict = {}
        if uids:
            def _u():
                return (
                    db_client.table("users")
                    .select("id, name")
                    .in_("id", uids)
                    .execute()
                )

            u_res = await _run_sync(_u)
            names = {u["id"]: u["name"] for u in (u_res.data or [])}
        for e in events:
            e["agent_name"] = names.get(e.get("user_id"), "Unknown")
        return events
    except Exception as e:
        logger.warning(f"get_activity_for_conversation: {e}")
        return []


async def get_system_messages_for_conversation(conversation_id: str) -> list[dict]:
    """All system messages for operator history fallback."""
    try:
        db_client = get_client()

        def _q():
            return (
                db_client.table("messages")
                .select("content, created_at")
                .eq("conversation_id", conversation_id)
                .eq("role", "system")
                .order("created_at")
                .execute()
            )

        res = await _run_sync(_q)
        return res.data or []
    except Exception:
        return []


async def get_idle_open_conversations(started_before: str, limit: int = 500) -> list[dict]:
    """Open chats in AI mode that no agent holds, started before `started_before` (oldest first): what the idle
    backstop (app.services.idle_close) reads its clocks from (it leaves a client waiting for a person alone). A read
    that fails raises: the caller counts it, and "no chat to close" is never told from "could not read" by an empty
    list."""
    db_client = get_client()
    res = await _run_sync(
        lambda: db_client.table("conversations")
        .select("id, status, metadata, created_at, last_user_message_at, last_reply_at, visitor_email, visitor_phone")
        .in_("status", list(OPEN_STATUSES))
        .eq("mode", "ai")
        .is_("assigned_agent_id", "null")
        .lt("created_at", started_before)
        .order("created_at")
        .limit(limit)
        .execute(),
        label="cron",
    )
    return res.data or []


_FOLLOW_UP_COLUMNS = ("id, status, mode, tunnel, assigned_agent_id, metadata, last_user_message_at, last_reply_at, "
                      "visitor_email, visitor_phone")


async def get_messenger_follow_up_candidates(wrote_after: str, wrote_before: str, limit: int = 20,
                                             after_id: Optional[str] = None) -> list[dict]:
    """Open sales chats on Messenger in AI mode, with no e-mail and no phone, that no agent holds and no follow-up
    was decided for, whose person last
    wrote between `wrote_after` and `wrote_before` (the longest quiet first; a chat decided leaves this read, so it
    never stands before one that is not): what app.services.messenger_follow_up decides on, row by row (it
    checks each again). A read that fails raises: "nobody to write to" is never told from "could not read".

    `after_id`: the next page. The rows after the one whose last message is `wrote_after` and whose id is
    `after_id`, in the read's order (the time, then the id): chats of that same instant with a later id are still
    brought, which a time alone would pass over."""
    from datetime import datetime
    from uuid import UUID

    def _q():
        q = (db_client.table("conversations")
             .select(_FOLLOW_UP_COLUMNS)
             .in_("status", list(OPEN_STATUSES))
             .eq("mode", "ai")
             .is_("assigned_agent_id", "null")
             .eq("metadata->>chat_channel", "messenger")
             .is_("metadata->>messenger_follow_up", "null")
             # Who is never owed it leaves the read here, not on the row: a support chat, a chat with a contact.
             # Left for a day in front of the limit, enough of them hid every chat behind them.
             .or_("tunnel.is.null,tunnel.eq.sales")
             .or_("visitor_email.is.null,visitor_email.eq.")
             .or_("visitor_phone.is.null,visitor_phone.eq."))
        if after_id:
            # Both go into a filter written by hand: only what parses as a time and as an id does (they raise).
            at = datetime.fromisoformat(str(wrote_after).replace("Z", "+00:00")).isoformat()
            q = q.or_(f'last_user_message_at.gt."{at}",'
                      f'and(last_user_message_at.eq."{at}",id.gt.{UUID(str(after_id))})')
        else:
            q = q.gt("last_user_message_at", wrote_after)
        return (q.lte("last_user_message_at", wrote_before)
                .order("last_user_message_at").order("id")
                .limit(limit)
                .execute())

    db_client = get_client()
    res = await _run_sync(_q, label="cron")
    return res.data or []


async def get_messenger_follow_up_chat(conversation_id: str) -> Optional[dict]:
    """One chat as it is now, in the candidates' columns: what the follow-up checks again right before it decides.
    {} when the chat is gone, None when it could not be read (rule 7): nothing is sent on a chat not read."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .select(_FOLLOW_UP_COLUMNS)
            .eq("id", conversation_id)
            .limit(1)
            .execute(),
            label="cron",
        )
        rows = res.data or []
        return dict(rows[0]) if rows else {}
    except Exception as e:
        logger.warning(f"get_messenger_follow_up_chat failed conv={conversation_id}: {type(e).__name__}: {e}")
        return None


async def get_messenger_follow_up_notes_owed(limit: int = 20) -> list[dict]:
    """Chats whose follow-up may owe the chat a line (metadata.messenger_follow_up.note = "owed"): sent or not
    confirmed by Messenger with its line not stored yet, or still "sending". A read that fails raises."""
    db_client = get_client()
    res = await _run_sync(
        lambda: db_client.table("conversations")
        .select("id, metadata")
        .eq("metadata->messenger_follow_up->>note", "owed")
        .limit(limit)
        .execute(),
        label="cron",
    )
    return res.data or []


async def get_lead_trip(conversation_id: str) -> Optional[dict]:
    """The route a chat's lead has so far: {"origin_code", "destination_code"} (either may be empty), {} when the
    chat has no lead yet. None when it could not be read (rule 7): the caller waits a minute, it never guesses."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("leads")
            .select("origin_code, destination_code")
            .eq("conversation_id", conversation_id)
            .order("created_at", desc=True)
            .limit(1)
            .execute(),
            label="cron",
        )
        rows = res.data or []
        return dict(rows[0]) if rows else {}
    except Exception as e:
        logger.warning(f"get_lead_trip failed conv={conversation_id}: {type(e).__name__}: {e}")
        return None


async def count_online_operators(tunnels, timeout_seconds: int = 120) -> Optional[int]:
    """How many operators who could take a chat of one of `tunnels` are online now (a heartbeat within
    `timeout_seconds`; "all" sees every tunnel). None when it could not be read (rule 7): the queue alert then goes
    on as if someone were, never quieter for a read that failed."""
    wanted = sorted({str(t) for t in (tunnels or ()) if t} | {"all"})
    try:
        from datetime import datetime, timedelta, timezone

        db_client = get_client()
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)).isoformat()
        res = await _run_sync(
            lambda: db_client.table("users")
            .select("id")
            .eq("is_active", True)
            .gt("last_seen_at", cutoff)
            .in_("tunnel_scope", wanted)
            .in_("role", list(_OPERATOR_ROLES))
            .limit(50)
            .execute(),
            label="cron",
        )
        return len(res.data or [])
    except Exception as e:
        logger.warning(f"count_online_operators failed: {type(e).__name__}: {e}")
        return None


async def get_stale_presence_left_conversations(timeout_minutes: int = 5) -> list[dict]:
    """Open conversations whose client left the website at least
    timeout_minutes ago, by the same rule the panel shows
    (derive_effective_presence): a lost "left" beacon no longer keeps a
    chat open for ever, and a page change is not a departure."""
    try:
        db_client = get_client()
        rows = await _rows_with_last_message(
            lambda columns: db_client.table("conversations")
            .select(columns)
            .in_("status", list(OPEN_STATUSES)),
            "id, metadata",
        )
        now = datetime.now(timezone.utc)
        stale = []
        for c in rows:
            gone = client_left(c.get("metadata") or {}, c.get("last_user_message_at"), now)
            if gone is not None and gone >= timeout_minutes * 60:
                stale.append(c)
        return stale
    except Exception as e:
        logger.warning(f"get_stale_presence_left: {e}")
        return []


async def get_attention_email_candidates(limit: int = 100) -> list[dict]:
    """Open chats that may need a one-shot attention email.

    Candidates are status=needs_agent OR have a sticky agent with mode=ai
    (returning / Main Queue shape). Caller still derives the tag and
    enforces one-email-per-chat dedupe via metadata.attention_email_sent_at.
    """
    if not _supervisor_columns_available():
        return []
    try:
        db_client = get_client()

        def _q():
            return (
                db_client.table("conversations")
                .select(
                    "id, chat_number, created_at, visitor_name, status, mode, "
                    "assigned_agent_id, metadata, last_user_message_at, "
                    "last_agent_message_at, last_reply_at"
                )
                .in_("status", ["active", "needs_agent", "pending"])
                .order("updated_at", desc=True)
                .limit(limit)
                .execute()
            )

        res = await _run_sync(_q)
        out: list[dict] = []
        for row in res.data or []:
            meta = row.get("metadata") or {}
            if meta.get("attention_email_sent_at"):
                continue
            sticky = meta.get("engaged_agent_id") or meta.get("sticky_agent_id")
            if row.get("status") == "needs_agent" or sticky:
                out.append(row)
        return out
    except Exception as e:
        logger.warning(f"get_attention_email_candidates: {e}")
        return []


async def claim_attention_email(conversation_id: str) -> bool:
    """One email per chat. Returns True only for the first successful claim."""
    try:
        conv = await get_conversation_simple(conversation_id)
        if not conv:
            return False
        meta = dict(conv.get("metadata") or {})
        if meta.get("attention_email_sent_at"):
            return False
        meta["attention_email_sent_at"] = datetime.now(timezone.utc).isoformat()
        updated = await update_conversation(conversation_id, {"metadata": meta})
        return bool(updated)
    except Exception as e:
        logger.error(f"[{conversation_id}] claim_attention_email FAILED: {e}")
        return False


# ── Blocklist (abuse) — see migrations/022_blocklist.sql ──────────────
# Values are stored ALREADY NORMALIZED by app/services/blocklist.py
# (phone = digits only, email = lowercased, ip = trimmed). Callers must
# normalize on both write and read or matching will silently fail.


# PGRST205 (blocklist table absent) is chronic until 022 is applied —
# without this flag it logged twice per client message and buried real errors.
_BLOCKLIST_TABLE_MISSING_WARNED = False


async def blocklist_has_active(kind: str, value: str) -> bool:
    """True if (kind, value) has a non-expired blocklist entry.

    Fails CLOSED-as-open: on DB error we return False so a blocklist outage
    cannot lock every visitor out of the chat.
    """
    if not value:
        return False
    try:
        db_client = get_client()
        now_iso = datetime.now(timezone.utc).isoformat()

        def _q():
            return (
                db_client.table("blocklist")
                .select("id, expires_at")
                .eq("kind", kind)
                .eq("value", value)
                .limit(50)
                .execute()
            )

        res = await _run_sync(_q)
        for row in (res.data or []):
            exp = row.get("expires_at")
            if exp is None or str(exp) > now_iso:
                return True
        return False
    except Exception as e:
        if "PGRST205" in str(e):
            # Table missing = migration 022_blocklist.sql never applied in
            # production. Fail-open ("not blocked") is correct; warn once
            # per process, not twice per message.
            global _BLOCKLIST_TABLE_MISSING_WARNED
            if not _BLOCKLIST_TABLE_MISSING_WARNED:
                _BLOCKLIST_TABLE_MISSING_WARNED = True
                logger.warning(
                    "blocklist table missing (PGRST205) — blocklist disabled; "
                    "apply migrations/022_blocklist.sql (warned once per process)"
                )
            return False
        logger.error(f"blocklist_has_active({kind}) error: {e}")
        return False


async def blocklist_upsert(
    kind: str,
    value: str,
    *,
    reason: str | None = None,
    blocked_by: str | None = None,
    conversation_id: str | None = None,
    expires_at: str | None = None,
) -> bool:
    """Insert or refresh one blocklist entry. Returns True on success."""
    if not value:
        return False
    try:
        db_client = get_client()
        payload = {
            "kind": kind,
            "value": value,
            "reason": reason,
            "blocked_by": blocked_by,
            "conversation_id": conversation_id,
            "expires_at": expires_at,
        }

        def _q():
            return (
                db_client.table("blocklist")
                .upsert(payload, on_conflict="kind,value")
                .execute()
            )

        res = await _run_sync(_q)
        return bool(res.data)
    except Exception as e:
        logger.error(f"blocklist_upsert({kind}) error: {e}")
        return False


async def blocklist_delete(kind: str, value: str) -> bool:
    """Remove one blocklist entry (unblock). Returns True if a row was deleted."""
    if not value:
        return False
    try:
        db_client = get_client()

        def _q():
            return (
                db_client.table("blocklist")
                .delete()
                .eq("kind", kind)
                .eq("value", value)
                .execute()
            )

        res = await _run_sync(_q)
        return bool(res.data)
    except Exception as e:
        logger.error(f"blocklist_delete({kind}) error: {e}")
        return False


async def blocklist_list(limit: int = 200) -> list[dict]:
    """All blocklist entries, newest first (admin management view)."""
    try:
        db_client = get_client()

        def _q():
            return (
                db_client.table("blocklist")
                .select("*")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )

        res = await _run_sync(_q)
        return res.data or []
    except Exception as e:
        logger.error(f"blocklist_list error: {e}")
        return []


async def insert_audit_rows_strict(rows: list[dict]) -> None:
    """audit_log rows that ARE the record (the QA sample's picks and verdicts), not a trace of an action:
    one insert, so all of them land or none, never retried (idempotent=False), and a failure RAISES. Each row:
    action, target_table, details, and user_id / user_email / target_id when known."""
    if not rows:
        return
    db_client = get_client()
    clean = [{k: v for k, v in r.items() if v is not None} for r in rows]
    res = await _run_sync(lambda: db_client.table("audit_log").insert(clean).execute(), idempotent=False,
                          label="audit")
    if len(res.data or []) != len(clean):
        raise RuntimeError(f"audit_log took {len(res.data or [])} of {len(clean)} rows")


async def log_audit(
    user_id: str | None,
    user_email: str | None,
    action: str,
    target_table: str,
    target_id: str | None = None,
    details: dict | None = None,
    ip_address: str | None = None,
) -> None:
    """Write one row into audit_log. Management decisions leave a trace.

    audit_log exists in production and is formalised by migration 032. Failures
    are logged, never raised: an audit write must not break the action it
    records, and must never disappear silently either.
    """
    try:
        db_client = get_client()
        row: dict = {
            "action": action,
            "target_table": target_table,
            "details": details or {},
        }
        if user_id:
            row["user_id"] = user_id
        if user_email:
            row["user_email"] = user_email
        if target_id:
            row["target_id"] = target_id
        if ip_address:
            row["ip_address"] = ip_address
        await _run_sync(
            lambda: db_client.table("audit_log").insert(row).execute(),
            idempotent=False,
        )
    except Exception as e:
        logger.warning(f"log_audit error ({action}/{target_table}): {e}")


async def claim_conversation_if_unassigned(
    conversation_id: str, agent_id: str
) -> dict:
    """Assign an operator ONLY if nobody holds this conversation yet.

    This is the ONLY compare-and-swap for ownership (spec v2.4 §2ter/D5).
    Ownership lives on assigned_agent_id; status FOLLOWS it, it does not decide
    it. Before this, claim_conversation read the field and perform_handoff wrote
    it tens of milliseconds later: two agents pressing inside that window both
    passed the read and both wrote. The database decides instead — exactly one
    UPDATE matches, everyone else gets zero rows.

    One UPDATE writes, atomically:
        assigned_agent_id, mode="human", status="active", queued_at=None
    status: a needs_agent conversation becomes active in the same write, so no
    second mechanism can win on a different axis.
    queued_at: "NULL once claimed" — and the waiting age is read BEFORE the
    write and returned to the winner, because avg_time_to_claim computed after
    the NULL would read nothing and produce an average that looks fine.

    Returns {"won": bool, "queued_age_seconds": float | None}.
    won=False means THIS call did not take it: someone else holds it, it is
    no longer open, or the owner could not be read. The caller performs no
    side effects (the claim endpoint still checks whether it is already the
    caller's — a double click or a second tab won it a moment earlier).

    An error from the UPDATE does not prove the write did not land: the
    connection can break after the database committed. Chat #2678 (13 Oct)
    and #3245 (4 Nov): the UPDATE returned the row to the edge, the API saw a
    failure, and the operator who won was told a colleague had taken it — the
    chat never opened for them, and nothing joined the client. So after an
    error the gate reads the owner; if it is this agent, this call won
    (CLAIM_GATE_HEALTH["won_after_check"]). A clean empty answer is different:
    the database matched nothing for this call, so it is not a win even when
    the owner is this agent — counting it would score the same chat twice.
    """
    _age: float | None = None
    won = False
    answer_lost = False
    try:
        db_client = get_client()
        # Read the waiting age first. Telemetry only — never a gate.
        if _queued_at_column_available():
            try:
                _cur = await _run_sync(
                    lambda: db_client.table("conversations")
                    .select("queued_at")
                    .eq("id", conversation_id)
                    .limit(1)
                    .execute()
                )
                _rows = _cur.data or []
                _qa = _rows[0].get("queued_at") if _rows else None
                if _qa:
                    _age = (
                        datetime.now(timezone.utc)
                        - datetime.fromisoformat(str(_qa).replace("Z", "+00:00"))
                    ).total_seconds()
            except Exception as _e:
                _downgrade_queued_at(_e)
                logger.warning(
                    f"[{conversation_id}] queue age read failed: {_e} — "
                    "claim proceeds, avg_time_to_claim loses this sample"
                )
                _age = None
        _update: dict = {
            "assigned_agent_id": agent_id,
            "mode": "human",
            "status": "active",
        }
        if _queued_at_column_available():
            _update["queued_at"] = None
        def _claim(with_queued_at: bool):
            _u = dict(_update)
            if not with_queued_at:
                _u.pop("queued_at", None)
            return (
                db_client.table("conversations")
                .update(_u)
                .eq("id", conversation_id)
                .is_("assigned_agent_id", "null")
                .in_("status", list(OPEN_STATUSES))
                .execute()
            )
        try:
            res = await _run_sync(
                lambda: _claim(_queued_at_column_available()), idempotent=False
            )
        except Exception as _e:
            _downgrade_queued_at(_e)
            if _queued_at_column_available():
                raise
            res = await _run_sync(lambda: _claim(False), idempotent=False)
        won = bool(res.data)
    except Exception as e:
        answer_lost = True
        CLAIM_GATE_HEALTH["write_failed"] += 1
        logger.warning(
            f"[{conversation_id}] claim gate write failed: {type(e).__name__} "
            f"(code={_loggable_code(_error_code(e)) or 'none'}) — checking the owner"
        )
    if answer_lost:
        owner = await _owner_of(conversation_id)
        if owner == agent_id:
            CLAIM_GATE_HEALTH["won_after_check"] += 1
            CLAIM_GATE_HEALTH["last_won_after_check_at"] = datetime.now(timezone.utc).isoformat()
            logger.warning(f"[{conversation_id}] claim gate: the write landed but its answer was lost — won after the owner check")
            won = True
    if won:
        # The competition score is incremented HERE and only here for queue
        # claims. increment_chats_served reads chats_served_today and
        # chats_served_date OUT OF THE DICT it is given: passing {"id": ...}
        # would make it write 1 every single time instead of incrementing.
        # So the full user row is fetched first.
        try:
            _agent_row = await get_user_by_id(agent_id)
            if _agent_row:
                await increment_chats_served(_agent_row)
        except Exception as _e:
            logger.warning(f"[{conversation_id}] score increment skipped: {_e}")
    return {"won": won, "queued_age_seconds": _age if won else None}


# The claim gate's own failures (/health → claim_gate). won_after_check: the
# UPDATE's answer was lost but the row is this agent's — before this check,
# each of these was an operator told they had lost a chat they had won.
CLAIM_GATE_HEALTH: dict = {
    "write_failed": 0, "won_after_check": 0, "owner_check_failed": 0, "last_won_after_check_at": None,
}


async def _owner_of(conversation_id: str) -> Optional[str]:
    """Who holds this OPEN conversation now (assigned_agent_id); None when
    nobody does, it is no longer open, or it cannot be read (counted: the
    caller then answers "lost", as before)."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("conversations").select("assigned_agent_id, status")
            .eq("id", conversation_id).limit(1).execute(),
            label="claim_check",
        )
        rows = res.data or []
        if not rows or rows[0].get("status") not in OPEN_STATUSES:
            return None
        return rows[0].get("assigned_agent_id")
    except Exception as e:
        CLAIM_GATE_HEALTH["owner_check_failed"] += 1
        logger.warning(
            f"[{conversation_id}] claim gate owner check failed: {type(e).__name__} "
            f"(code={_loggable_code(_error_code(e)) or 'none'})"
        )
        return None


async def reassign_conversation(
    conversation_id: str, from_agent_id: str, to_agent_id: str
) -> bool:
    """Supervisor move, or re-claim after a timeout: A -> B, only if it is still A's.

    Same compare-and-swap mechanic as _release_from_agent (#211), with a target
    instead of None. Deliberately NOT routed through the claim gate: that would
    require emptying assigned_agent_id first, which is exactly the window this
    work closes.
    """
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .update({"assigned_agent_id": to_agent_id})
            .eq("id", conversation_id)
            .eq("assigned_agent_id", from_agent_id)
            .execute(),
            idempotent=False,
        )
        return bool(res.data)
    except Exception as e:
        logger.warning(f"[{conversation_id}] reassign failed: {e}")
        return False


async def enqueue_conversation(conversation_id: str) -> bool:
    """Put a conversation into the shared queue: stamp queued_at, leave it unassigned.

    Conditional on purpose: queued_at is written ONLY if it is still NULL, so
    the age the queue displays — and the >2min alert — is the real waiting time
    and is never reset by the visitor's later messages.

    The opposite rule applies to _release_from_agent: a release overwrites
    queued_at unconditionally, because a release starts a NEW life in the line
    and its age must start then. The two are not in conflict; they are the two
    halves of one lifecycle (spec v2.4 §6.2).

    Silent no-op until migration 034 is applied — one error line, never a raise.
    """
    if not _queued_at_column_available():
        return False
    try:
        from datetime import datetime, timezone
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .update({"queued_at": datetime.now(timezone.utc).isoformat()})
            .eq("id", conversation_id)
            .is_("assigned_agent_id", "null")
            .is_("queued_at", "null")
            .execute(),
            idempotent=False,
        )
        return bool(res.data)
    except Exception as e:
        _downgrade_queued_at(e)
        logger.warning(f"[{conversation_id}] enqueue_conversation failed: {e}")
        return False


async def restart_queue_age(conversation_id: str) -> bool:
    """A closed chat its client wrote in again starts a new life in the line: its age starts now, only while it
    was in the line (queued_at set) and nobody holds it. Without this the chat came back with the queued_at of its
    first life: on 21 Dec 2026 a chat queued on 16 Dec was reopened and the queue alert said the oldest client had
    waited 118 hours. False when nothing was written (not in the line, held, or the write failed: logged)."""
    if not _queued_at_column_available():
        return False
    try:
        from datetime import datetime, timezone
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .update({"queued_at": datetime.now(timezone.utc).isoformat()})
            .eq("id", conversation_id)
            .is_("assigned_agent_id", "null")
            .not_.is_("queued_at", "null")
            .execute(),
            idempotent=False,
        )
        if res.data:
            # The queue rows cached before the close carry the old age: in this process the next read is new.
            # (Another worker keeps its own for the 5 seconds of QUEUE_CACHE_SECONDS.) The generation moves too:
            # a queue read that began before this write does not put its old rows back.
            global _queue_cache_generation
            _queue_cache_generation += 1
            _queue_cache.clear()
        return bool(res.data)
    except Exception as e:
        _downgrade_queued_at(e)
        logger.warning(f"[{conversation_id}] restart_queue_age failed: {type(e).__name__}: {e}")
        return False


# ── Shared queue: one raw fetch per (tunnel, team) per 5s, filtered per viewer ──
# The heartbeat runs every 5s per operator. Querying conversations once per
# operator per beat would be ~120 queries/minute on the hottest table with ten
# people online — the very cost that ruled out a separate poll. The raw rows are
# cached for 5s; the per-viewer parts (the 60s reservation) are applied after.
_queue_cache: dict = {}          # (tunnel, team_id) -> {"at": float, "rows": list}
_queue_cache_generation = 0      # moved by restart_queue_age: rows read before it are not cached after it
QUEUE_CACHE_SECONDS = 5


async def get_queue_for_operator(
    tunnel: str,
    team_id: str | None = None,
    viewer_agent_id: str | None = None,
    limit: int = 20,
) -> list:
    """Conversations waiting for ANY operator — the shared line, as one person sees it.

    Filters (spec v2.4 §6.5). Note what is NOT here: status = 'needs_agent'.
    A brand-new conversation is 'active', so filtering on needs_agent alone
    would give a queue that is permanently empty for exactly the visitors it
    exists for — a bug that looks like a working system.

        queued_at IS NOT NULL
        AND assigned_agent_id IS NULL
        AND status IN ('active', 'needs_agent')
        AND tunnel = :tunnel
        AND (team_id IS NULL OR team_id = :team_id)
        ORDER BY queued_at ASC          -- oldest wait first, not oldest creation

    team_id NULL is visible to EVERYONE eligible in the tunnel: new
    conversations have no team yet, and a strict equality would empty the line
    for all teams at once, with each team assuming it belonged to the other.

    Applied afterwards, in Python (metadata cannot be filtered efficiently in
    PostgREST):
      * the 60s silent reservation — a conversation released by the sweeper
        stays invisible to everyone except the operator who was already talking
        to that client, so they can resume without a race and the client is not
        greeted a second time by a stranger;
      * needs_agent rows sort first — the visitor asked for a human out loud.
    """
    _key = (tunnel, team_id or "")
    _now = time.time()
    _hit = _queue_cache.get(_key)
    if _hit and _now - _hit["at"] < QUEUE_CACHE_SECONDS:
        rows = _hit["rows"]
    else:
        if not _queued_at_column_available():
            return []
        try:
            db_client = get_client()
            _generation = _queue_cache_generation
            def _q():
                q = (
                    db_client.table("conversations")
                    .select(
                        "id, chat_number, tunnel, status, created_at, queued_at, "
                        "team_id, last_user_message_at, last_reply_at, "
                        "message_count, metadata"
                    )
                    .not_.is_("queued_at", "null")
                    .is_("assigned_agent_id", "null")
                    .in_("status", list(OPEN_STATUSES))
                    .eq("tunnel", tunnel)
                    .order("queued_at", desc=False)
                    .limit(limit)
                )
                if team_id:
                    q = q.or_(f"team_id.is.null,team_id.eq.{team_id}")
                return q.execute()
            res = await _run_sync(_q, label="queue")
            rows = res.data or []
            if _generation == _queue_cache_generation:
                _queue_cache[_key] = {"at": _now, "rows": rows}
        except Exception as e:
            _downgrade_queued_at(e)
            logger.warning(f"get_queue_for_operator error (tunnel={tunnel}): {e}")
            return []
    # --- per-viewer filtering, after the cache ---
    from datetime import datetime, timezone
    _cut = datetime.now(timezone.utc).timestamp() - 60
    out = []
    for r in rows:
        _meta = r.get("metadata") or {}
        _engaged = _meta.get("engaged_agent_id")
        if _engaged and viewer_agent_id and _engaged != viewer_agent_id:
            try:
                _qa = datetime.fromisoformat(
                    str(r.get("queued_at")).replace("Z", "+00:00")
                ).timestamp()
            except (ValueError, TypeError):  # noqa: silent — unparseable queued_at treats the reservation as expired; the row is still shown
                _qa = 0
            if _qa > _cut:
                continue        # silent reservation still running — not yours yet
        out.append(r)
    # The visitor who asked for a human out loud goes to the top.
    out.sort(key=lambda r: 0 if r.get("status") == "needs_agent" else 1)
    return out


# A chat that has waited this long with nobody on it is the queue alert's (app.api.cron.QUEUE_ALERT_AFTER_SECONDS
# reads this one number).
QUEUE_STALLED_AFTER_SECONDS = 120


def _stalled_by_tunnel(rows: list, now) -> dict:
    """{"sales": 2, "support": 1}: the waiting chats past QUEUE_STALLED_AFTER_SECONDS, per tunnel. A row with no
    tunnel is a sales chat (the column's default); a queued_at that is no time is left out."""
    from datetime import datetime, timezone

    out: dict = {}
    for row in rows:
        try:
            at = datetime.fromisoformat(str(row.get("queued_at")).replace("Z", "+00:00"))
        except (ValueError, TypeError):  # noqa: silent — a malformed timestamp: waiting_now still counts the row
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if (now - at).total_seconds() >= QUEUE_STALLED_AFTER_SECONDS:
            tunnel = str(row.get("tunnel") or "sales")
            out[tunnel] = out.get(tunnel, 0) + 1
    return out


# The people with users.queue_alerts on are read a page at a time, all of them: there is no ceiling, because
# whoever falls past one could be the only person of the tunnel that stalled.
QUEUE_ALERT_PEOPLE_PAGE = 200
# get_queue_stats reads this many waiting chats, the oldest first.
QUEUE_SAMPLE_ROWS = 200
# conversations.tunnel: a chat with none is a sales chat (the column's default).
QUEUE_TUNNELS = ("sales", "support")


async def _stalled_beyond_the_sample(db_client, stalled: dict, now) -> dict:
    """When the queue read came back full (QUEUE_SAMPLE_ROWS, the oldest first), a tunnel with no stalled chat
    in it may still have one further down the line: each such tunnel is asked for on its own. A tunnel found is
    counted 1 ("at least one"). One that could not be asked is taken as stalled: its people are told once too
    often rather than not at all, and the log says so."""
    from datetime import timedelta

    out = dict(stalled)
    cutoff = (now - timedelta(seconds=QUEUE_STALLED_AFTER_SECONDS)).isoformat()
    for tunnel in QUEUE_TUNNELS:
        if out.get(tunnel):
            continue
        try:
            def ask(tunnel=tunnel):
                q = (db_client.table("conversations").select("id")
                     .not_.is_("queued_at", "null").lte("queued_at", cutoff)
                     .is_("assigned_agent_id", "null").in_("status", list(OPEN_STATUSES)))
                q = q.eq("tunnel", tunnel) if tunnel != "sales" else q.or_("tunnel.is.null,tunnel.eq.sales")
                return q.limit(1).execute()

            res = await _run_sync(ask)
            if res.data:
                out[tunnel] = 1
        except Exception as e:
            logger.warning(f"get_queue_stats: the {tunnel} tunnel could not be asked for a stalled chat past the "
                           f"sample, taken as stalled: {type(e).__name__}: {e}")
            out[tunnel] = 1
    return out


async def get_queue_alert_recipients() -> Optional[list]:
    """The active people who asked to be told when the line stalls (users.queue_alerts, 060), as
    [{"email", "tunnel_scope"}]. [] when nobody did, and while the column is not there (060 not applied: nobody can
    have asked; said at INFO). None when they could not be read: the caller then tells super@ alone, and counts it."""
    try:
        db_client = get_client()
        people: list = []
        after = None
        # Every one of them, a page at a time: who is copied is decided after, by the tunnel that stalled, so a
        # read cut short could keep only people of the other tunnel. Each page starts after the last id read, not
        # at an offset: a person switched off between two pages would move everybody after them up by one, and the
        # first of the next page would be skipped.
        while True:
            def ask(after=after):
                q = (db_client.table("users").select("id, email, tunnel_scope")
                     .eq("queue_alerts", True).eq("is_active", True))
                if after is not None:
                    q = q.gt("id", after)
                return q.order("id").limit(QUEUE_ALERT_PEOPLE_PAGE).execute()

            page = (await _run_sync(ask)).data or []
            people.extend(page)
            if len(page) < QUEUE_ALERT_PEOPLE_PAGE:
                break
            last = page[-1].get("id")
            if last is None or last == after:
                # A full page that does not move the reading on would be read for ever: it ends here, and says so.
                logger.warning(f"get_queue_alert_recipients: a page of {len(page)} people did not move past the last "
                               "id read, the people after it are not read")
                break
            after = last
        return [{"email": r.get("email"), "tunnel_scope": r.get("tunnel_scope")}
                for r in people if (r.get("email") or "").strip()]
    except Exception as e:
        if _is_missing_column_error(e) and "queue_alerts" in str(e):
            # The state between the deploy and migration 060: nobody can have asked yet. Not a failed read.
            logger.info("get_queue_alert_recipients: users.queue_alerts is not there yet (migration 060 not applied)")
            return []
        logger.warning(f"get_queue_alert_recipients error: {type(e).__name__}: {e}")
        return None


async def get_queue_alert_flags(user_ids: list) -> Optional[dict]:
    """{user id: True} for the people of this list with users.queue_alerts on (060), for the switch in Users &
    access. None when it cannot be told: the column is not there yet (060 not applied; said once at INFO, the page
    then shows no switch) or the read failed (WARNING)."""
    ids = [i for i in (user_ids or []) if i]
    if not ids:
        return {}
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("users").select("id").in_("id", ids).eq("queue_alerts", True).execute()
        )
        return {r["id"]: True for r in (res.data or [])}
    except Exception as e:
        if _is_missing_column_error(e):
            logger.info("get_queue_alert_flags: users.queue_alerts is not there yet (migration 060 not applied)")
        else:
            logger.warning(f"get_queue_alert_flags error: {type(e).__name__}: {e}")
        return None


async def get_queue_stats() -> dict:
    """Numbers for /health.queue: how long are clients waiting, and how fast are
    they picked up.

    avg_time_to_claim comes from agent_activity_log rows with action='claim_won'
    and their response_seconds — the age captured INSIDE the gate. It cannot be
    computed from queued_at, because the gate sets that to NULL on the way in:
    that is the whole point of capturing it first.
    """
    out = {
        "waiting_now": 0,
        "oldest_seconds": 0,
        # Per tunnel, the chats waiting past the queue alert's threshold: who is told by name depends on it (060).
        "stalled_by_tunnel": {},
        "claimed_today": 0,
        "avg_time_to_claim_seconds": None,
    }
    if not _queued_at_column_available():
        return out
    try:
        from datetime import datetime, timezone, date
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .select("queued_at, tunnel")
            .not_.is_("queued_at", "null")
            .is_("assigned_agent_id", "null")
            .in_("status", list(OPEN_STATUSES))
            .order("queued_at", desc=False)
            .limit(QUEUE_SAMPLE_ROWS)
            .execute()
        )
        rows = res.data or []
        # One clock for both ages: a chat crossing the threshold between two reads of it would raise the alert
        # (oldest_seconds) and leave its tunnel's people out (stalled_by_tunnel).
        now = datetime.now(timezone.utc)
        out["waiting_now"] = len(rows)
        out["stalled_by_tunnel"] = _stalled_by_tunnel(rows, now)
        if len(rows) >= QUEUE_SAMPLE_ROWS:
            out["stalled_by_tunnel"] = await _stalled_beyond_the_sample(db_client, out["stalled_by_tunnel"], now)
        if rows:
            _oldest = str(rows[0].get("queued_at"))
            try:
                out["oldest_seconds"] = int(
                    (
                        now
                        - datetime.fromisoformat(_oldest.replace("Z", "+00:00"))
                    ).total_seconds()
                )
            except (ValueError, TypeError):  # noqa: silent — a malformed timestamp reads as age 0; waiting_now still counts the row
                out["oldest_seconds"] = 0
        _today = date.today().isoformat()
        res2 = await _run_sync(
            lambda: db_client.table("agent_activity_log")
            .select("response_seconds")
            .eq("action", "claim_won")
            .gte("happened_at", f"{_today}T00:00:00+00:00")
            .limit(1000)
            .execute()
        )
        claims = res2.data or []
        out["claimed_today"] = len(claims)
        _vals = [c["response_seconds"] for c in claims if c.get("response_seconds") is not None]
        if _vals:
            out["avg_time_to_claim_seconds"] = round(sum(_vals) / len(_vals), 1)
        return out
    except Exception as e:
        logger.warning(f"get_queue_stats error: {e}")
        return out


async def get_operator_load(timeout_seconds: int = 90) -> dict:
    """How many active conversations each online operator is holding right now.

    A SIGNAL, never a barrier (spec v2.4 §6.9). The owners asked for
    competition; a hidden cap would be balancing by stealth. This exists so the
    supervisor can start a conversation with a person, not so the router can
    refuse them work.
    """
    out: dict = {"per_agent": {}, "over_threshold": 0}
    try:
        from datetime import datetime, timezone, timedelta
        db_client = get_client()
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)
        ).isoformat()
        agents = await _run_sync(
            lambda: db_client.table("users")
            .select("id, name")
            .eq("is_active", True)
            .gt("last_seen_at", cutoff)
            .in_("role", list(_OPERATOR_ROLES))
            .execute()
        )
        for a in (agents.data or []):
            n = await get_agent_active_count(a["id"])
            out["per_agent"][a["id"]] = {"name": a.get("name"), "active": n}
        return out
    except Exception as e:
        logger.warning(f"get_operator_load error: {e}")
        return out


async def release_live_claim(conversation_id: str, agent_id: str) -> bool:
    """Give back a chat a tapped hello claimed when the hello could not be stored as its first message:
    unassigned and in AI mode again, only while it is still that agent's (live_visitors.start_with_the_agent).
    False when it was not given back (no longer theirs, or the write failed: logged)."""
    try:
        db_client = get_client()
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .update({"assigned_agent_id": None, "mode": "ai"})
            .eq("id", conversation_id)
            .eq("assigned_agent_id", agent_id)
            .execute(),
            label="live",
        )
        return bool(res.data)
    except Exception as e:
        logger.error(f"[live] giving back {conversation_id} failed: {type(e).__name__}: {e}")
        return False


async def get_operator_rows(
    user_ids: Optional[list[str]] = None, *, seen_within_seconds: Optional[int] = None,
) -> Optional[list[dict]]:
    """The operators who take chats, with what decides who may be given work (the QA sample).

    By id, or by last_seen_at. None when the read failed: "nobody" and "could not
    ask" are different answers (rule 7). Without chat_enabled (033 not applied)
    every row reads as chat on, as the heartbeat does. is_ready (011) is the
    agent's ready button."""
    if user_ids is not None and not user_ids:
        return []
    db_client = get_client()

    def _q(cols: str):
        q = db_client.table("users").select(cols).in_("role", list(_OPERATOR_ROLES))
        if user_ids is not None:
            q = q.in_("id", list(dict.fromkeys(user_ids)))
        if seen_within_seconds is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seen_within_seconds)).isoformat()
            q = q.gte("last_seen_at", cutoff)
        return q.execute()

    base = "id, name, role, is_active, is_ready, tunnel_scope, last_seen_at, created_at, team_id"
    try:
        try:
            res = await _run_sync(lambda: _q(base + ", chat_enabled"), label="operators")
        except Exception as col_err:
            if not _is_missing_column_error(col_err):
                raise
            logger.warning(f"[operators] users.chat_enabled missing, every operator reads as chat on: {col_err}")
            res = await _run_sync(lambda: _q(base), label="operators")
        return [r for r in (res.data or []) if isinstance(r, dict) and r.get("id")]
    except Exception as e:
        logger.warning(f"[operators] operators not read: {e}")
        return None


# ════════════════════════════════════════════════════════════════
# CRM ids and the QA sample (app/api/leads.py, app/services/qa_sample.py)
# ════════════════════════════════════════════════════════════════


async def get_leads_by_crm_id(crm_lead_id: str) -> list[dict]:
    """The leads that carry this CRM id. Raises: a duplicate check that cannot run must not pass."""
    db_client = get_client()
    res = await _run_sync(
        lambda: db_client.table("leads").select("id, conversation_id")
        .eq("crm_lead_id", crm_lead_id).limit(20).execute(),
        label="crm_id",
    )
    return [r for r in (res.data or []) if isinstance(r, dict)]


async def get_audit_rows(actions: list[str], since_iso: str, *, until_iso: Optional[str] = None,
                         limit: int = 5000) -> list[dict]:
    """audit_log rows of these actions in [since, until), oldest first. Raises."""
    db_client = get_client()

    def _q():
        q = (db_client.table("audit_log")
             .select("action, user_id, target_table, target_id, details, created_at")
             .in_("action", list(actions)).gte("created_at", since_iso))
        if until_iso:
            q = q.lt("created_at", until_iso)
        return q.order("created_at").limit(limit).execute()

    res = await _run_sync(_q, label="audit_read")
    return [r for r in (res.data or []) if isinstance(r, dict)]


async def get_agent_messages(conversation_ids: list[str], since_iso: str, until_iso: str) -> list[dict]:
    """What agents wrote in these chats in [since, until): conversation_id and content. Raises.

    The content holds what the client and the agent said: read in memory, never logged."""
    ids = [c for c in dict.fromkeys(conversation_ids) if c]
    if not ids:
        return []
    db_client = get_client()
    out: list[dict] = []
    for start in range(0, len(ids), 100):
        chunk = ids[start:start + 100]
        # Every page: one answer stops at PostgREST's max-rows (1000) without an error.
        rows = await _select_pages(
            lambda chunk=chunk: db_client.table("messages").select("conversation_id, content")
            .in_("conversation_id", chunk).eq("role", "agent")
            .gte("created_at", since_iso).lt("created_at", until_iso).order("id"),
            label="qa_messages",
        )
        out.extend(r for r in rows if isinstance(r, dict))
    return out


async def get_active_emails_for_role(role: str) -> list[str]:
    """The e-mails of the active people with this role (the QA sample's recipients). Raises."""
    db_client = get_client()
    res = await _run_sync(
        lambda: db_client.table("users").select("email, is_active").eq("role", role).execute(),
        label="role_emails",
    )
    return [r["email"] for r in (res.data or [])
            if isinstance(r, dict) and r.get("email") and r.get("is_active", True)]


# ── The visit registry (app/services/visit_registry.py, migration 056) ─────────────────────────────────────────────


async def store_site_visits(rows: list[dict]) -> str:
    """The registry's rows: "stored", "table_missing" (056 not applied: the queue waits in Redis) or "failed".

    One row a visit (UNIQUE visitor_id, started_at; ON CONFLICT DO NOTHING): a visit stored twice, by a retry after a
    disconnect or by the two schedulers of a deploy, is still one row, so the retry this call gets is safe. The log
    names the database's code, never a row (a row carries the visitor's address)."""
    if not rows:
        return "stored"
    db_client = get_client()
    try:
        await _run_sync(
            lambda: db_client.table("site_visits")
            .upsert(rows, on_conflict="visitor_id,started_at", ignore_duplicates=True)
            .execute(),
            idempotent=True,
            label="visit_registry",
        )
        return "stored"
    except Exception as e:
        code = _error_code(e)
        if code in _SCHEMA_MISSING_CODES:
            logger.warning(f"[visit-registry] site_visits is not there yet (056 not applied): {type(e).__name__} {code}")
            return "table_missing"
        logger.error(f"[visit-registry] {len(rows)} visits not stored: {type(e).__name__} {code or 'no code'}")
        return "failed"


async def first_chat_of_visit(visitor_id: str, since_iso: str, until_iso: str) -> Optional[dict]:
    """The first chat this visitor began within one visit's window, {"id", "created_at"}: {} when there is none, None
    when the database could not say (the caller keeps the visit for its next run).

    One visit's window, one row: the visit takes the first chat it began, so a single bounded read is the whole
    answer, with no page that can run past a limit and no guard that turns the answer into none (CodeRabbit #282,
    round 7, second look: the batch's lookup read every page up to a guard, and past the guard the visits went
    without their chat)."""
    db_client = get_client()
    try:
        res = await _run_sync(
            lambda: db_client.table("conversations")
            .select("id, created_at")
            .eq("visitor_id", visitor_id)
            .gte("created_at", since_iso)
            .lte("created_at", until_iso)
            .order("created_at")
            .order("id")
            .limit(1)
            .execute(),
            label="visit_registry",
        )
    except Exception as e:
        logger.warning(f"[visit-registry] a visit's chat not read: {type(e).__name__} {_error_code(e) or e}")
        return None
    rows = [r for r in (res.data or []) if isinstance(r, dict) and r.get("id") and r.get("created_at")]
    return rows[0] if rows else {}


# ── Facebook Messenger (app/services/messenger_channel.py, contracts/messenger.md) ────────────────────────────────


async def latest_conversation_of_visitor(visitor_id: str) -> Optional[dict]:
    """The newest conversation of a visitor, whatever its status (id, status, mode, assigned_agent_id, updated_at,
    created_at, metadata, and last_user_message_at where migration 024's clocks exist: a database without them is
    read without it, as the chats list is): {} when there is none, None when the database could not say (rule 7). A
    Messenger thread goes on in the chat it had, closed or not, as the widget's does with the chat it keeps."""
    db_client = get_client()
    try:
        rows = await _rows_with_last_message(
            lambda columns: db_client.table("conversations")
            .select(columns)
            .eq("visitor_id", visitor_id)
            .order("created_at", desc=True)
            .limit(1),
            "id, status, mode, assigned_agent_id, updated_at, created_at, metadata",
            label="messenger",
        )
    except Exception as e:
        logger.warning(f"[messenger] a thread's chat not read: {type(e).__name__} {_error_code(e) or e}")
        return None
    rows = [r for r in rows if isinstance(r, dict) and r.get("id")]
    return rows[0] if rows else {}
