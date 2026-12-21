"""Centralized configuration — all settings loaded from environment variables."""

import json

from pydantic import Field, computed_field, field_validator, model_validator
from pydantic_settings import BaseSettings

# Always allowed — merged into cors_origins even when CORS_ORIGINS env omits BCT
REQUIRED_CORS_ORIGINS: tuple[str, ...] = (
    "https://businessclass-tickets.com",
    "https://www.businessclass-tickets.com",
    "https://buybusinessclass.com",
    "https://www.buybusinessclass.com",
    "https://crm.buybusinessclass.com",
)

_DEFAULT_CORS_ORIGINS: tuple[str, ...] = (
    *REQUIRED_CORS_ORIGINS,
    "http://localhost:5173",
    "http://localhost:5174",
    "https://bbc-admin.vercel.app",
    "https://admin-panel-error.vercel.app",
    "https://bbc-admin-panel-eight.vercel.app",
    "https://chat.buybusinessclass.com",
    "https://bbc-widget.vercel.app",
)


def _parse_cors_origins_env(raw: str) -> list[str]:
    """Parse CORS_ORIGINS from JSON array or comma-separated URLs."""
    s = (raw or "").strip()
    if not s:
        return list(_DEFAULT_CORS_ORIGINS)
    if s.startswith("["):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip() for part in s.split(",") if part.strip()]


def _merge_required_cors_origins(origins: list[str]) -> list[str]:
    merged = list(REQUIRED_CORS_ORIGINS)
    for origin in origins:
        normalized = origin.strip().rstrip("/")
        if normalized and normalized not in merged:
            merged.append(normalized)
    return merged


class Settings(BaseSettings):
    # API
    app_name: str = "BBC Chatbot API"
    debug: bool = False
    # String env avoids pydantic-settings JSON-decoding list fields before validators run
    cors_origins_env: str = Field(default="", validation_alias="CORS_ORIGINS")

    # Claude
    anthropic_api_key: str = ""  # Optional for dev — required only for AI pipeline
    # Which usage-report key id is the chatbot's, for reconciliation (PR-2).
    anthropic_api_key_id: str = ""
    # Model tiers: haiku = utility (classification, extraction, support),
    # sonnet = sales default, opus = premium turns. Env-overridable so a tier
    # can be rolled back to an older model without a deploy.
    claude_haiku_model: str = "claude-haiku-4-5-20251001"
    claude_sonnet_model: str = "claude-sonnet-4-6"
    claude_opus_model: str = "claude-opus-4-8"
    # 5.5 family — used by the router (PR-6) and by UTILITY_MODEL_55 on legacy.
    claude_haiku_55_model: str = "claude-haiku-5-5"
    claude_sonnet_55_model: str = "claude-sonnet-5-5"
    claude_opus_55_model: str = "claude-opus-5-5"
    claude_timeout: int = 15
    # Emergency fallback: on a non-timeout API error (overloaded/rate-limit)
    # the call retries ONCE on this cheaper model. The collection never dies
    # with the primary; /health.ai_fallback counts activations.
    fallback_model: str = "claude-haiku-4-5-20251001"

    # Supabase
    supabase_url: str  # REQUIRED
    supabase_key: str  # REQUIRED

    # Qdrant (optional — empty = skip vector search)
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    qdrant_collection: str = "kb_entries"
    qdrant_enabled: bool = False

    # Redis (optional — empty = skip rate limiting)
    redis_url: str = ""
    # Exact IPs fail2ban never bans (office, CRM). Comma-separated.
    ban_ignore_ips: str = ""
    # PR-12: HMAC secret for the widget's visitor token; Turnstile's secret.
    visitor_token_secret: str = ""
    # Part 5 (bbc-live, "On the site now"): the key the live tokens are signed with (shared with the Go
    # service, contracts/live.md) and the service's public address. Either empty = the feature is off.
    live_token_secret: str = ""
    live_service_url: str = ""
    # Facebook Messenger (bbc-messenger, contracts/messenger.md): the gateway's address and the secret every call
    # between it and the API is signed with. Either empty = the channel is off, whatever MESSENGER_CHANNEL says.
    messenger_gateway_url: str = ""
    messenger_gateway_secret: str = ""
    # PR-13: the key the TOTP secrets are encrypted with (any long random string).
    mfa_encryption_key: str = ""
    turnstile_secret: str = ""
    # The PR-3 decoy staff account; a login attempt on it bans the IP.
    decoy_account_email: str = ""

    # JWT
    # REQUIRED in production; the Bearer path in auth.py fails closed (500) if
    # empty and debug=False. Do NOT hard-crash on import — Railway needs /health.
    jwt_secret: str = ""
    jwt_expiry_hours: int = 24

    # Profile avatar uploads (Supabase Storage bucket — see AVATAR_STORAGE_SETUP.md)
    avatar_bucket: str = "avatars"
    avatar_max_bytes: int = 2_000_000  # 2MB

    # Budget
    daily_budget: float = 50.0
    per_conversation_budget: float = 0.50
    budget_alert_threshold: float = 0.70

    # Daily learning loop
    learning_run_budget: float = 5.0        # per daily run
    learning_bootstrap_budget: float = 15.0  # the one-off historical run
    learning_regression_alert_pct: float = 30.0  # abandoned share 7d vs prior 7d
    lesson_staleness_days: int = 30         # approved but unreinforced → out of the prompt
    lesson_injection_limit: int = 8
    learning_runs_retention_days: int = 90
    # One synthesis call's wait (the chat's claude_timeout is 15 s): a day of 13 to 51 chats needs longer, and
    # from 17 Nov 2026 every call ran out at 15 s, five days without a lesson. No SDK retry on top of it.
    learning_timeout_seconds: int = 120

    # Rate Limiting
    rate_burst: int = 15
    rate_sustained_seconds: int = 3
    rate_hourly_max: int = 100
    rate_daily_max: int = 300

    # Pipeline
    pipeline_timeout: int = 20
    max_message_length: int = 2000
    max_messages_per_conversation: int = 50

    # Agent Presence & Routing
    max_concurrent_chats: int = 1
    # Two DIFFERENT clocks — do not conflate them:
    #   agent_timeout_seconds        → presence: last_seen_at (heartbeat, or an
    #                                  agent message, which also refreshes it).
    #   agent_silent_timeout_seconds → engagement: assigned but hasn't spoken,
    #                                  and how fresh an agent message must be to
    #                                  count as presence on its own.
    agent_timeout_seconds: int = 600
    # Spec v2.4 §2.1 — THREE presence windows, three jobs, three names:
    #   agent_timeout_seconds (600s)        routing + sticky. Raised
    #     deliberately: a returning client must not lose their operator over a
    #     three-minute phone call (D2).
    #   crm_presence_window_seconds (90s)   the CRM gate. Unchanged.
    #   queue_presence_window_seconds (90s) THIS one — the shared queue.
    #     "Leave the CRM and you are out of the line in ninety seconds, without
    #     pressing anything." A ten-minute window would keep ghosts visible in
    #     the line for ten minutes, which is the disease we spent June curing.
    queue_presence_window_seconds: int = 90
    # Spec v2.4 §2ter/D4 — the three automatic drains are OFF once the shared
    # queue opens: close auto-assign, heartbeat assign, and dispatch_needs_agent.
    # Only one mechanism may distribute ownerless conversations, and it is the
    # queue: someone receiving work without pressing anything, while the others
    # watch a row vanish with no explanation, is the thing we removed.
    #
    # This flag is the rollback net for a single-PR deploy: flipping it to True
    # restores yesterday's distribution WITHOUT reverting the queue. The dead
    # code is deleted in ticket QUEUE-CLEANUP (one iteration) — dead code with a
    # deadline, not dead code that rots.
    auto_dispatch_enabled: bool = False
    # Load signal, never a barrier (spec v2.4 §6.9): above this many active
    # conversations an operator's row is flagged for the supervisor. Nothing is
    # blocked — the owners asked for competition, and a hidden cap would be
    # balancing by stealth.
    operator_load_threshold: int = 5
    agent_silent_timeout_seconds: int = 900  # was 480; an operator READING a long thread before replying must not be reverted
    # First-response timeout: operator must send first message after assignment.
    # If silent → AI takes over instantly. The 480s silent timeout above is for
    # operators who HAVE responded but then went silent mid-conversation.
    agent_first_response_timeout_seconds: int = 90  # was 30 (impossible for humans; p75≈480s per 30d audit). With FIX-A, AI serves during this window anyway.

    # System messages shown during routing flow
    connecting_message: str = "Connecting you with a specialist now\u2026"
    joined_message_template: str = "You\u2019re now being assisted by {agent_name}."
    affinity_welcome_back_template: str = (
        "Welcome back! {agent_name} is joining you shortly."
    )

    # Welcome messages per tunnel
    welcome_message_sales: str = "Where would you like to fly? I\u2019ll find you the best business class options."
    welcome_message_support: str = "What can I help you with today?"
    # Template for lead confirmation summary. Populated from lead dict,
    # shown to client BEFORE CRM submit. Client must reply "yes" to confirm.
    summary_template: str = (
        "Let me confirm your request:\n\n"
        "✈ {origin_code} → {destination_code}\n"
        "📅 {departure}{return_clause}\n"
        "👥 {passengers} passenger(s)\n"
        "💺 {cabin_class} class\n\n"
        "Is everything correct? Reply YES to confirm."
    )
    post_crm_closing_message: str = (
        "Your flight request is confirmed! A travel consultant "
        "will contact you shortly. For immediate help, "
        "call +1 (888) 322-7999."
    )

    # Quick reply suggestions per tunnel
    quick_replies_sales: list = ["Round-trip to Europe", "One-way flight", "Specific route quote", "Last-minute deal"]
    quick_replies_support: list = ["Change my booking", "Cancel or refund", "Flight status", "Other question"]

    # Message shown to widget when heartbeat assigns an AI conv to a newly available agent
    heartbeat_joined_template: str = "{agent_name} has joined, they’ll take it from here."

    # CRM
    crm_api_url: str = "https://webapi.buybusinessclass.com"
    crm_api_token: str = ""
    # Private key for the website API lead routes (header X-Chatbot-Key). Set CRM_CHATBOT_KEY on Railway.
    crm_chatbot_key: str = ""
    # The agent's "Create lead in CRM" button (app/services/crm_leads_api.py): the CRM's full leads address
    # (…/chat-api/v1/leads) and its Bearer key. Server only; empty = the button answers "not set up".
    crm_chat_api_url: str = ""
    crm_chat_api_key: str = ""
    # Ticketing / CS on WhatsApp (app.services.support_desk): the CRM's booking lookup, signed with crm_chat_api_key
    # as the WhatsApp channel's calls are (CRM-chatbot WhatsApp contract v2).
    crm_booking_lookup_url: str = "https://crm.buybusinessclass.com/api/channels/whatsapp/booking-lookup"
    # A key of its own for that lookup (CRM_BOOKING_LOOKUP_KEY; security analysis of 20 Dec 2026, S13): the key that
    # signs the WhatsApp webhook then no longer reads bookings if it leaks. Empty = the lookup is signed with
    # crm_chat_api_key as before. Set it only once the CRM accepts it: a key the CRM does not know is a 401, counted
    # (/health/detail → support_desk.lookup_unauthorized), and the intake goes on without the lookup.
    crm_booking_lookup_key: str = ""

    # The marketing team's campaign monitoring (contracts/marketing.md, app/services/marketing_feed.py).
    # MARKETING_API_KEY: the key their system sends as X-API-Key to read the campaign results; empty = the two
    # endpoints answer 503 ("not set up"). MARKETING_WEBHOOK_URL (https) and MARKETING_WEBHOOK_SECRET: where we
    # post the new events and the HMAC key we sign them with; the job also waits for MARKETING_WEBHOOK (flag).
    marketing_api_key: str = ""
    marketing_webhook_url: str = ""
    marketing_webhook_secret: str = ""

    # Abuse blocklist — IP entries expire (shared IPs go stale); phone/email are
    # permanent by default. IP never blocks on its own (see services/blocklist.py).
    blocklist_ip_ttl_days: int = 30

    # Cron — abandoned conversations
    cron_secret: str = ""

    # CHAT_SSO_SECRET: shared with the CRM team, used ONLY to verify CRM-signed
    # login JWTs (docs/chatbot-sso.md). Distinct from JWT_SECRET (our own
    # session-signing secret). CRM signs, we verify → both sides use the SAME value.
    # Empty = CRM SSO disabled (503).
    chat_sso_secret: str = ""
    # CRM_PRESENCE_WINDOW_SECONDS: how fresh the agent's heartbeat must be for
    # the CRM presence gate to consider them online. The panel pings every 5s,
    # so 90s tolerates 18 missed beats — a network blink never blocks anyone.
    # Distinct from agent_timeout_seconds, which governs conversations falling
    # back to AI.
    crm_presence_window_seconds: int = 90
    abandoned_timeout_minutes: int = 30
    internal_scheduler_enabled: bool = True  # G3 kill-switch; see ADR-10

    # Bounded on purpose: both are env overrides and both comments below invite
    # an operator to change them under pressure. max_workers=0 raises at IMPORT
    # of app/db/supabase.py — the process would not start at all — and a sweep
    # interval of 0 is a hot loop against the database, which is the thing this
    # whole change exists to stop. A bad value now fails settings validation
    # with a readable message instead.
    #
    # 1 Sep 2026 — the stale/deadline sweep moved OUT of the heartbeat (where
    # every online agent ran it every 5s: 35 × 0.2/s = the same sweep seven
    # times a second, each issuing one query per open conversation) and INTO
    # the scheduler, once per interval. 15s is deliberately faster than the
    # old effective cadence would suggest is needed: the first-response
    # deadline is 90s, so 15s keeps the worst-case detection lag under 20%.
    agent_sweep_interval_seconds: int = Field(default=15, ge=5)

    # Size of the thread pool every sync supabase-py call runs on. 20 was a
    # constant; it is now an env so the NEXT capacity question is answered by
    # /health.db.peak_in_flight and a variable, not a deploy. Raise it only
    # when telemetry shows peak_in_flight pinned near the ceiling AFTER the
    # demand-side fixes — a bigger pool on the old heartbeat would just have
    # moved the cliff.
    db_executor_workers: int = Field(default=20, ge=4)

    # Background DB work (pipeline_run inserts, summaries, lead updates,
    # presence marks) is fire-and-forget: it does not delay the reply, but it
    # DOES take executor slots. With no bound, a burst of ten visitors put
    # 50-70 background calls against a 20-slot pool and the operator panel
    # started failing — "whenever the lead traffic increases". This caps how
    # many background calls run at once; the rest queue, invisibly to the user.
    #
    # 8, not fewer: _run_summary holds its slot for the whole Haiku call
    # (seconds) before its one DB write. Sizing for DB-only work would let a
    # burst of summaries starve lead updates — background, but the money path.
    # Sizing for LLM-length holds would defeat the point. Eight is the middle;
    # /health.background.waited says which way to move it.
    background_db_concurrency: int = Field(default=8, ge=2)

    # Dashboard statistics are aggregates over the same rows for everyone; the
    # per-user view is a filter applied afterwards. One computation every 30s
    # serves every panel. Before: 3 parallel 10k-row queries per panel per
    # minute, no cache — the steady 21-24/20 executor peak.
    dashboard_cache_ttl_seconds: int = Field(default=30, ge=5)

    # Infrastructure alerts are not customer events. They go here, not to the
    # supervisors' inbox. Empty → falls back to super_alert_email (with a
    # warning at startup that it should be set).
    ops_alert_email: str = ""
    # Alert only on SUSTAINED saturation: this many consecutive 60s windows
    # over the ceiling. A one-second spike in one window is not an incident.
    db_alert_sustained_windows: int = Field(default=3, ge=1)
    # 21 Aug 2026. The abandoned-CRM sweep ran from TWO places: this process's
    # scheduler (guarded by an asyncio.Lock) and GitHub Actions hitting
    # /api/cron/abandoned-crm. The lock is per-process and never saw Actions.
    # The comment in scheduler.py said the overlap was "covered by job
    # idempotency" — and that idempotency was created_in_crm, the exact flag
    # that was failing to write. Two schedules, one broken guard, six CRM
    # records for one client.
    #
    # One source now. The internal scheduler is the source, because it is in
    # the same process as the lock that protects it. The HTTP endpoint stays
    # for manual runs, but Actions must not call it on a schedule.
    abandoned_cron_enabled: bool = True
    scheduler_interval_seconds: int = 300  # real 5-min cadence (GitHub Actions
    # '*/5' measured at 1-2h due to schedule throttling on low-activity repos)

    # Postmark email
    postmark_token: str = ""
    email_from: str = "noreply@buybusinessclass.com"
    admin_panel_url: str = "https://chat.buybusinessclass.com"
    # Where the service reaches itself for the hourly IP self-test (ip_selftest).
    public_api_url: str = ""
    # Decoys (PR-3). Values set by the owner; empty = that tripwire is inert.
    decoy_bundle_key: str = ""
    canary_aws_key_id: str = ""
    canary_aws_secret: str = ""
    super_alert_email: str = "super@buybusinessclass.com"
    # Ticketing / CS (app.services.support_desk): where a client's request about a booking they already have goes,
    # once Skye has what the team needs or the chat ends; and how long a quiet support chat takes to count as ended.
    cs_email: str = "cs@buybusinessclass.com"
    support_idle_minutes: int = Field(default=30, ge=5)
    super_alert_cooldown_minutes: int = 1440  # 1 email/conv/24h (Postmark limit)
    # 48h: a 24h link that lands in a Friday inbox is dead by Monday
    # (Mitch never used his). Long enough to survive a weekend.
    invite_link_expiry_minutes: int = 2880
    invite_link_path: str = "/set-password"

    # Supervisor visibility suite — customer silence (Inactive tag) and
    # attention emails. These are about the CUSTOMER going quiet / a chat
    # needing a human, NOT the rejected 5-minute Fresh / 15-minute pool rules.
    inactive_quiet_minutes: int = 30
    attention_email_enabled: bool = True
    attention_email_to: str = ""  # empty → falls back to super_alert_email

    @field_validator("postmark_token", mode="before")
    @classmethod
    def _token_without_spaces_around(cls, value):
        # A token pasted with a space or a line break at either end is refused by the HTTP client before Postmark
        # sees it (LocalProtocolError: illegal header value). 17 Dec 2026, 12:24 UTC: every e-mail failed from the
        # new POSTMARK_TOKEN on (queue alerts, super alerts, attention, QA sample, the site's Ticketing / CS).
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _background_leaves_room_for_requests(self) -> "Settings":
        # The semaphore caps BACKGROUND work so request-path DB calls always
        # have executor slots. If it is not strictly smaller than the pool, a
        # burst of background jobs can fill the queue ahead of every request —
        # the exact failure it exists to prevent. Fail at startup, not at 3am.
        if self.background_db_concurrency >= self.db_executor_workers:
            raise ValueError(
                f"background_db_concurrency ({self.background_db_concurrency}) must be "
                f"< db_executor_workers ({self.db_executor_workers})"
            )
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cors_origins(self) -> list[str]:
        """Resolved CORS allowlist: env + required BCT/BBC domains."""
        return _merge_required_cors_origins(_parse_cors_origins_env(self.cors_origins_env))

    # extra="ignore": PR-1 removed api_user/api_pass (the Basic door). A local
    # .env that still has API_USER/API_PASS must not stop the API from
    # starting (pydantic-settings forbids unknown .env keys by default).
    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


settings = Settings()
