// ── Conversations ─────────────────────────────────────────────
export interface Message {
  id: string
  conversation_id: string
  role: 'user' | 'ai' | 'agent' | 'system'
  content: string
  model_used: string | null
  cost: number
  created_at: string
}

export type ConversationTag =
  | 'fresh'
  | 'active'
  | 'main_queue'
  | 'completed'
  | 'abandoned'
  | 'no_engagement'

export interface Conversation {
  id: string
  chat_number?: number | null
  tag?: ConversationTag | null
  request_id?: string | null
  tunnel: 'sales' | 'support'
  mode: 'ai' | 'human' | 'waiting_for_agent'
  /** completed: the client confirmed, the lead went to the CRM and the chat closed itself. Finished, like closed. */
  status: 'active' | 'pending' | 'closed' | 'completed' | 'needs_agent'
  visitor_name: string | null
  visitor_email: string | null
  visitor_phone: string | null
  assigned_agent_id: string | null
  assigned_agent_name?: string | null
  engaged_agent_name?: string | null
  agent_state?: 'active' | 'fallback' | 'ai_only'
  message_count: number
  ai_cost_total: number
  created_at: string
  updated_at: string
  /** Activity clocks (migration 024). The list returns them whenever the
   *  supervisor columns are available; the Idle badge is derived from them.
   *  Optional because the backend drops them if 023/024 are not applied. */
  last_user_message_at?: string | null
  last_agent_message_at?: string | null
  closed_at: string | null
  summary?: string | null
  messages?: Message[]
  lead?: Lead | null
  metadata?: Record<string, unknown>
  has_flagged_content?: boolean
  flagged_reason?: string | null
  /** metadata.suspect lifted by the list (PR-12 form trap): 'form_trap' when held. */
  suspect?: string | null
  /** List rows only: the newest non-system message, trimmed to 140 chars.
   *  Absent for supervisors and PMs, and when the preview read failed.
   *  An agent gets null on a chat that isn't theirs (blind take). */
  last_message?: { role: Message['role']; content: string; created_at: string } | null
  /** List rows only: the route the pipeline extracted (lead origin → destination).
   *  Never sent to an agent for a chat that isn't theirs (blind take). */
  route?: { from: string; to: string } | null
  /** When the chat entered the shared queue (waiting for a person). */
  queued_at?: string | null
  /** The client's presence as the server's rule says it, on list rows and the
   *  detail (online / minimized / idle / away / stale / left), and the seconds
   *  that go with that state (features/chats/view.ts, presenceView). */
  client_presence?: string | null
  client_presence_age_seconds?: number | null
  /** Whether the client left an e-mail, a phone or a number to check — said even where the contact
   *  itself is masked or blind ("Left 3 min ago · no contact", ADR-6c). List rows and the detail. */
  has_contact?: boolean
  /** Until when Take waits while the AI gets the client's phone or email (the server's contact hold,
   *  25 Nov 2026): ISO time, null when the chat may be taken now. List rows and the detail. */
  contact_hold_until?: string | null
  /** Country of the client's phone number (detail payload). */
  visitor_phone_country?: string | null
}

export interface ConversationsResponse {
  success: boolean
  data: Conversation[]
  count: number
  /** Tab badges, present when the list was asked `with_counts=true` (PR-10).
   *  null when the count failed alongside a list that did not. */
  counts?: Partial<Record<'my_active' | 'my_closed' | 'all_active' | 'all_closed', number>> | null
}

// ── The agent's "Create lead in CRM" button (bbc-chatbot-api app/api/crm_lead.py) ──
export interface CrmLeadWarning {
  code: string
  /** Written by the CRM for the agent. */
  message: string
}

/** The lead the button made, as kept on the chat (metadata.crm_lead). */
export interface CrmLeadRecord {
  flight_request_id: number | string
  url: string | null
  client_id?: number | string | null
  site?: string | null
  assigned_agent_id?: number | string | null
  assigned_to_requested_agent?: boolean | null
  merge_approval_request_id?: number | string | null
  warnings: CrmLeadWarning[]
  created: boolean
  agent_user_id?: string | null
  by?: string | null
  at?: string | null
}

/** GET/POST /api/conversations/{id}/crm-lead. enabled=false: the panel keeps "Send to CRM". */
export interface CrmLeadStatus {
  enabled: boolean
  lead: CrmLeadRecord | null
  can_create: boolean
  /** Why not yet, in words for the agent (no phone or e-mail). */
  reason: string | null
  /** "Send to CRM" (the old path) takes a phone OR an e-mail: the server's CRM_SINGLE_CONTACT. Older servers leave it
   *  out: both, as before. */
  one_contact?: boolean
}

// ── Leads ─────────────────────────────────────────────────────
export interface Lead {
  id: string
  conversation_id: string
  trip_type: 'one_way' | 'round_trip' | 'multi_city' | 'open_jaw' | 'tour'
  cabin_class: 'business' | 'first' | 'economy' | 'premium_economy' | 'mixed'
  /** Everyone flying: adults + children + infants (the CRM takes adults as the rest). */
  passengers: number | null
  children_count?: number | null
  infant_count?: number | null
  /** exact | flexible | window | unknown (PR-7); replaces flexible_dates,
   *  which migration 050 drops. */
  dates_flexibility?: 'exact' | 'flexible' | 'window' | 'unknown' | null
  origin_code: string | null
  destination_code: string | null
  departure_date: string | null
  return_date: string | null
  route_display: string | null
  score: number
  tier: 'gold' | 'silver' | 'bronze'
  status: 'new' | 'contacted' | 'qualified' | 'converted' | 'lost'
  /** jsonb object from the pipeline: persona, occasion, nonstop_only, max_stops (1 | 2),
   *  callback_requested, airline_preference, date_flexible, dates_flex ("a day or two either side"),
   *  dates_window, stay_length, travel_when ("June 2027"), destination_area ("Japan"), destination_open (true), … */
  intent_signals: Record<string, unknown> | null
  notes: string
  created_at: string
  updated_at: string
  contacted_at: string | null
  converted_at: string | null
  created_in_crm?: boolean
  created_in_crm_at?: string | null
  /** The CRM's own id — the proof behind created_in_crm (migration 030). */
  crm_lead_id?: string | null
  crm_push_attempts?: number
  /** Why the quality gate refused the push (visible, never silent). */
  crm_push_gate_reason?: string | null
  visitor_name: string | null
  visitor_email: string | null
  visitor_phone: string | null
  reviewed_by_qa?: boolean
  reviewed_at?: string | null
  reviewed_by?: string | null
  qa_notes?: string | null
}

export interface LeadsResponse {
  success: boolean
  data: Lead[]
  count: number
  review_stats?: { reviewed: number; total: number }
}

// ── Knowledge Base ────────────────────────────────────────────
export interface KBCategory {
  id: string
  name: string
  tunnel: 'sales' | 'support'
  icon: string
  sort_order: number
  entry_count: number
}

export interface KBEntry {
  id: string
  category_id: string
  title: string
  content: string
  tunnel: 'sales' | 'support'
  is_active: boolean
  view_count: number
  created_at: string
  updated_at: string
}

export interface KBEntryCreate {
  category_id: string
  title: string
  content: string
  tunnel: 'sales' | 'support'
  is_active?: boolean
}

// ── Dashboard ─────────────────────────────────────────────────
export interface DashboardStats {
  conversations_today:  number
  conversations_week:   number
  conversations_month:  number
  conversations_active: number
  leads_total:     number
  leads_new:       number
  leads_contacted: number
  leads_qualified: number
  leads_converted: number
  leads_lost:      number
  leads_gold:   number
  leads_silver: number
  leads_bronze: number
  cost_today: number | null
  cost_week:  number | null
  cost_month: number | null
  top_routes:          Array<{ route: string; count: number }>
  conversations_trend: Array<{ date: string; count: number }>
  leads_trend:         Array<{ date: string; count: number }>

  // === V2 ADDITIONS ===
  conversations_yesterday: number
  leads_uncalled:          number
  leads_sla_breach:        number
  cost_avg_30d:            number | null
  daily_budget:            number | null
  latency_median_ms:       number | null
  fallback_rate_percent:   number | null
  cost_vs_budget_percent:  number | null
  avg_duration_minutes:    number
  messages_total_month:    number | null

  conversations_trend_v2: Array<{ date: string; sales: number; support: number }> | null

  hot_leads: Array<{
    id: string
    visitor_name: string | null
    route: string
    score: number
    tier: 'gold' | 'silver' | 'bronze'
    minutes_since_created: number
  }>

  leads_sparkline_7d: number[]

  funnel: Array<{ name: string; count: number; color: string }>
}

// ── Your day (GET /api/agent/day) ─────────────────────────────
export interface AgentDayBucket {
  took: number
  wait_median_s: number | null
  first_reply_median_s: number | null
  went_back: number
  closed: number
  with_lead: number
  in_crm: number
}

export interface AgentDay {
  days: 1 | 7 | 30
  tz_offset_minutes: number
  now: string
  range_start: string
  totals: AgentDayBucket & { still_open: number }
  /** Newest first; at least 7 rows. */
  by_day: Array<AgentDayBucket & { date: string }>
  went_back: Array<{ conversation_id: string; first_name: string; at: string }>
  not_in_crm: Array<{ conversation_id: string; first_name: string; has_phone: boolean; has_email: boolean; status: string | null }>
  waiting_on_you: Array<{ conversation_id: string; first_name: string; minutes: number; left_minutes_ago: number | null }>
  first_reply_week: { this: number | null; previous: number | null }
}

// ── The owner's Dashboard (GET /api/dashboard/owner) ──────────
export interface OwnerCohort {
  started: number
  wrote: number
  contact_only: number
  ready: number
  ready_ai_only: number
  ready_with_agent: number
  ai_only: number
  ai_only_ready: number
  with_agent: number
}

/** A chat a number points at, for "Open". */
export interface ChatRef {
  id: string
  first_name: string
  chat_number: number | null
}

export type LeaveKey =
  | 'from' | 'to' | 'route' | 'dates' | 'flexible' | 'travelers' | 'occasion' | 'contact'
  | 'summary' | 'specialist' | 'callback' | 'goodbye' | 'phone' | 'other'

export interface LeaveRow {
  key: LeaveKey
  label: string
  chats: number
  before: number
  conversations: ChatRef[]
}

export interface SourceRow {
  name: string
  chats: number
  wrote: number
  ready: number
  /** On the "Other" row: how many names it groups. */
  names?: number
}

export interface AgentBlock {
  given: number
  first_reply_median_s: number | null
  replies_measured: number
  replies_over_deadline: number
  went_back: number
  after_yes: number
  never_wrote: number
}

export interface AgentRow {
  user_id: string
  name: string
  /** Their photo; null = initials. */
  avatar_url: string | null
  role: string | null
  ready_hours: number
  chats: number
  first_reply_median_s: number | null
  first_reply_before_s: number | null
  went_back: number
  after_yes: number
  never_wrote: number
  not_in_crm: number
  not_in_crm_conversations: ChatRef[]
}

export interface HourRow {
  hour: number
  given: number
  went_back: number
  ready_people: number
}

export interface AiReviewRow {
  key: 'phone' | 'price' | 'repeat'
  chats: number
  left_after: number
  conversations: ChatRef[]
}

export interface CrmBreakdown {
  reached: number
  confirmed: number
  from_agent_chats: number
  defaults: number
  not_in_crm: number
  closed_by_agent: number
  refused: number
  refused_reasons: Record<string, number>
  not_sent_yet: number
}

export type AttentionItem =
  | { kind: 'agent'; level: 'urgent'; user_id: string; name: string; went_back: number; chats: number; first_reply_s: number; ready_hours: number }
  | { kind: 'hour'; level: 'check'; hour: number; went_back: number; given: number; ready_people: number }
  | { kind: 'review'; level: 'check'; waiting: number; waiting_long: number; last_review_at: string | null }
  | { kind: 'ai_latency'; level: 'check'; latency_ms: number; line_ms: number }

export type SourceTab = 'source' | 'site' | 'device' | 'page' | 'route'

export interface OwnerDashboard {
  days: 1 | 7 | 30
  tz_offset_minutes: number
  now: string
  range_start: string
  previous: { start: string; end: string }
  sites: string[]
  overview: {
    now: OwnerCohort
    before: OwnerCohort
    /** Oldest first; "Today" still has 7 bars. */
    by_day: Array<{ date: string; ready: number; other: number; contact_only: number }>
  }
  funnel: {
    /** Route, + a date in the future, + travelers and the return, confirmed, ready. */
    ai_only: number[]
    with_agent: number[]
    time_to_ready_median_s: number | null
  }
  leave: { total: number; total_before: number; rows: LeaveRow[] }
  /** null for supervisor, PM and QA: marketing sources are the owner's. */
  sources: Record<SourceTab, SourceRow[]> | null
  source_spellings: string[]
  agents: {
    now: AgentBlock
    before: AgentBlock
    by_agent: AgentRow[]
    by_hour: HourRow[]
    ready_hours_before: Record<string, number>
  }
  quality: {
    ready: number
    reviewed: number
    to_review: number
    waiting_long: number
    oldest_waiting_since: string | null
    last_review_at: string | null
    qa_accounts: number
    sent_to_phone: number
    sent_to_phone_conversations: ChatRef[]
    ai_review: AiReviewRow[]
    /** null for supervisor, PM and QA: the AI's cost and answers are the owner's. */
    ai: {
      cost: number
      cost_per_ready: number | null
      answers: number
      template_answers: number
      latency_median_ms: number | null
      latency_line_ms: number
    } | null
    crm: CrmBreakdown
  }
  attention: AttentionItem[]
  /** Whose chats these are. team_scoped_links: the chat links keep only the
   *  viewer's own teams' chats (the ones Conversations opens for them). */
  scope: { tunnel: 'all' | 'sales' | 'support'; team_scoped_links: boolean }
}

// ── Leads page (GET /api/leads?view=…) ────────────────────────
export type LeadLevel = 'ready' | 'almost' | 'early' | 'contact'
export type LeadsView = 'not_in_crm' | 'to_review' | 'reviewed' | 'all'
export type LeadsOrder = 'newest' | 'oldest' | 'closest'
export type LeadCrmState =
  | 'in_crm' | 'no_phone' | 'refused' | 'open' | 'closed_by_agent' | 'ready_never_sent' | 'never_sent'

/** A lead as the Leads page lists it: the lead, its chat's fields, and the
 *  level / chat-with / CRM state the server derived (one definition for the
 *  rows, the tabs and the counts). */
export interface LeadRow {
  id: string
  conversation_id: string
  chat_number: number | null
  created_at: string
  updated_at?: string
  origin_code: string | null
  destination_code: string | null
  route_display: string | null
  departure_date: string | null
  return_date: string | null
  passengers: number | null
  children_count?: number | null
  infant_count?: number | null
  trip_type: Lead['trip_type'] | null
  cabin_class: Lead['cabin_class'] | null
  score: number
  tier: Lead['tier']
  status: Lead['status']
  team_id?: string | null
  created_in_crm: boolean | null
  created_in_crm_at: string | null
  crm_lead_id: string | null
  crm_push_gate_reason: string | null
  crm_push_attempts?: number | null
  reviewed_by_qa: boolean | null
  reviewed_at: string | null
  reviewed_by: string | null
  /** QA's notes, saved with the review. */
  qa_notes?: string | null
  visitor_name: string | null
  visitor_email: string | null
  visitor_phone: string | null
  conversation_status: string | null
  conversation_mode: string | null
  tunnel: string | null
  assigned_agent_id: string | null
  last_agent_message_at: string | null
  conversation_closed_at: string | null
  confirmed_at: string | null
  closed_by_agent_id: string | null
  level: LeadLevel
  chat_with: 'person' | 'ai'
  crm_state: LeadCrmState
  agent_name: string | null
  closed_by_name: string | null
}

export interface LeadsViewResponse {
  success: boolean
  data: LeadRow[]
  count: number
  counts: Record<LeadsView, number>
  order: LeadsOrder
  summary?: {
    open: number
    closed_by_agent: number
    ready_never_sent: number
    never_sent: number
    refused: Record<string, number>
  }
  /** QA's cards, on To review and Reviewed. */
  review?: { to_review: number; reviewed_today_by_me: number; ai_only_to_review: number }
}

export interface EarlierLead {
  conversation_id: string
  chat_number: number | null
  created_at: string | null
  status: string | null
  lead_id: string | null
  route: string | null
  in_crm: boolean
  crm_lead_id: string | null
}

// ── Users & access ────────────────────────────────────────────
export interface PanelUser {
  id: string
  email: string
  name: string | null
  role: string
  tunnel_scope: string | null
  avatar_url: string | null
  is_active: boolean
  last_seen_at: string | null
  phone: string | null
  team_id: string | null
  created_at: string
  updated_at?: string
  chat_enabled?: boolean
  /** Owner/admin/dev only: e-mailed when a chat of their tunnel waits with nobody on it. Absent = the server
   * can't tell (migration 060 not applied): no switch is shown. */
  queue_alerts?: boolean
  /** Owner/admin/dev only. Never the hash. */
  has_password?: boolean
  /** The newest set-password invite (owner/admin/dev only). */
  invite?: { expires_at: string | null; used_at: string | null; sent_at: string | null; sent_by: string | null } | null
}

export type AccessEventKind =
  | 'invited' | 'invite_again' | 'role' | 'tunnel' | 'deactivated' | 'reactivated'
  | 'chats_on' | 'chats_off' | 'password_reset'

export interface AccessEvent {
  at: string
  kind: AccessEventKind
  actor_id: string | null
  actor_name: string | null
  target_id: string | null
  target_name: string | null
  old?: string | null
  new?: string | null
  /** For invites: the role it was sent for. */
  role?: string | null
}

export interface Handover {
  open_chats: Array<{ id: string; chat_number: number | null; tunnel: string | null; first_name: string }>
  clients_90_days: number
  leads: number
  window_days: number
}

// ── Notifications ────────────────────────────────────────
export interface StaleConversation {
  id: string
  visitor_name: string | null
  minutes_waiting: number
  tunnel: 'sales' | 'support'
}

export interface NotificationsResponse {
  success: boolean
  stale_conversations: StaleConversation[]
  tasks: TaskAlerts
  count: number
}

// ── Tasks: follow-ups (migration 051) ──────────────────
export type TaskKind = 'call' | 'email' | 'todo'
export type TaskSource = 'caught' | 'client_asked' | 'added' | 'dashboard' | 'departure'
/** Late, due today (business zone), later; done for the week's list. */
export type TaskState = 'late' | 'today' | 'later' | 'done'
/** How the due time was decided. */
export type TaskDueKind = 'said' | 'default' | 'end_of_day' | 'picked' | 'day'

export interface TaskRow {
  id: string
  number: number | null
  title: string
  kind: TaskKind
  kind_label: string
  source: TaskSource
  source_label: string
  /** The sentence from the chat (masked contacts for a supervisor), or the Dashboard line. */
  quote: string | null
  conversation_id: string | null
  /** The chat message it was caught from (an agent's promise, a client's "call me"). */
  message_id: string | null
  lead_id: string | null
  chat_number: number | null
  client: string | null
  route: string | null
  departure_date: string | null
  passengers: number | null
  children_count: number | null
  infant_count: number | null
  /** The trip's departure city and its zone: our guess at where the client is. */
  client_city: string | null
  client_zone: string | null
  due_at: string | null
  due_kind: TaskDueKind
  state: TaskState
  assignee_id: string | null
  assignee_name: string | null
  /** The assignee's photo; null = initials. */
  assignee_avatar_url: string | null
  unowned_reason: 'ai_only' | 'left_shift' | 'no_ready_agent' | null
  unowned_from_name: string | null
  unowned_at: string | null
  created_by_name: string | null
  /** The client's latest message after the task was made. */
  client_wrote_at: string | null
  created_at: string | null
  done_at: string | null
  done_by_name: string | null
}

export interface TaskPerson {
  id: string
  name: string
  role: string | null
}

export interface TasksView {
  tasks: TaskRow[]
  done: TaskRow[]
  counts: { late: number; today: number; later: number; unowned: number }
  /** Of the tasks due since Monday (up to now), how many were done by their time. */
  on_time: { on_time: number; due: number }
  time_zone: string
  day_end: string
  now: string
  view: 'mine' | 'team' | 'unowned' | 'all'
  unowned_open: number | null
  has_team: boolean
  can: { assign: boolean; rules: boolean }
  people: TaskPerson[]
}

export interface TasksViewResponse {
  success: boolean
  data: TasksView
  count: number
}

// ── Offers to send (ADR-6b, ADR-8b): leads waiting for a consultant's written offer ──
/** What the client asked to be reached by; "call" is a call back they asked for. */
export type OfferChannel = 'whatsapp' | 'text' | 'call' | 'email'
export type OfferRefusal = 'no calls' | 'no texts' | 'no email'
export type OfferMark = 'sent' | 'not_needed' | 'open'

/** One client (their chats that share an e-mail or a phone): the newest trip. Contacts are masked for a
 *  supervisor; a chat still waiting for a person is blind to an agent (who and since when only). */
export interface OfferClient {
  conversation_id: string
  lead_id: string | null
  chat_number: number | null
  client: string | null
  email: string | null
  phone: string | null
  /** A local number with no country to place it (ADR-6f): to check with the client, never dialled as is. */
  phone_to_check: string | null
  route: string | null
  departure_date: string | null
  return_date: string | null
  trip_type: string | null
  passengers: number | null
  children_count: number | null
  infant_count: number | null
  cabin_class: string | null
  /** Every chat of this client; a mark goes on all of them. */
  chats: { conversation_id: string; chat_number: number | null }[]
  blind: boolean
}

export interface OfferRow extends OfferClient {
  channels: OfferChannel[]
  refused: OfferRefusal[]
  /** The price the client said they saw, when they said one. */
  price_seen: string | null
  /** null on a blind row: the CRM's verdict tells about the contact. */
  crm_state: LeadCrmState | null
  crm_gate: string | null
  crm_lead_id: string | null
  agent_name: string | null
  chat_status: string | null
  /** Since the client's oldest chat in the window. */
  waiting_since: string
  /** Whose lead this is: given to them, closed by them, or the agent who took the chat. */
  agent_id?: string | null
}

export interface OfferDone extends OfferClient {
  state: 'sent' | 'not_needed'
  at: string
  by_name: string | null
}

export interface OffersView {
  waiting: OfferRow[]
  done: OfferDone[]
  counts: { waiting: number; sent: number; not_needed: number }
  days: number
  can: { mark: boolean }
}

export interface OffersResponse {
  success: boolean
  data: OffersView
}

export interface TaskExcerptLine {
  id: string | null
  role: string
  who: string
  at: string | null
  text: string | null
  /** The message the task was caught from. */
  source: boolean
  /** A client message after the task was made. */
  after: boolean
}

export interface TaskHistoryLine {
  at: string | null
  kind: string
  text: string
}

export interface TaskDetail extends TaskRow {
  contact: { email: string | null; phone: string | null }
  crm: { in_crm: boolean; crm_lead_id: string | null; has_lead: boolean }
  excerpt: TaskExcerptLine[]
  history: TaskHistoryLine[]
  can: { assign: boolean; edit: boolean; not_a_promise: boolean; delete: boolean }
  time_zone: string
}

export type TaskDefaultDue = '1h' | '2h' | 'end_of_day' | 'next_morning'

export interface TaskRules {
  catch_promises: boolean
  default_due: TaskDefaultDue
  time_zone: string
  day_start: string
  day_end: string
  leave_shift: 'unowned' | 'ready'
  phrases: string[]
  last_7_days?: { caught: number; not_a_promise: number }
  /** Minutes after leaving the panel when someone counts as Not ready. */
  left_after_minutes?: number
}

export interface TaskTry {
  makes_task: boolean
  reason?: string
  kind?: TaskKind
  kind_label?: string
  phrase?: string
  due_at?: string
  due_kind?: TaskDueKind
  due_words?: string
}

export interface TaskAlertRow {
  id: string
  title: string
  kind: TaskKind
  due_at: string | null
  state: TaskState
  conversation_id: string | null
  client: string | null
  route: string | null
  assignee_name: string | null
}

/** The tasks part of /api/notifications: menu count, CRM dock band, reminders. */
export interface TaskAlerts {
  set_up: boolean
  failed?: boolean
  /** The business zone the times are written in (absent when the tasks part failed). */
  time_zone?: string
  mine: TaskAlertRow[]
  team_late: TaskAlertRow[]
  /** team_late: every late task a supervisor or manager sees, Unowned too (older APIs: absent). */
  counts: { late: number; today: number; unowned: number; team_late?: number }
}

/** What an agent's reply made, in the send response ("Follow-up caught"). */
export interface FollowUpCaught {
  id: string
  title: string
  kind: TaskKind
  due_at: string | null
  due_kind: TaskDueKind
  message_id: string | null
}

export interface NewTaskBody {
  kind: TaskKind
  title: string
  due_at?: string | null
  due_kind?: 'picked' | 'day'
  assignee_id?: string | null
  unowned?: boolean
  conversation_id?: string | null
  lead_id?: string | null
  source?: 'added' | 'dashboard'
  note?: string | null
}

export interface TaskPatchBody {
  due_at?: string
  due_kind?: 'picked' | 'day'
  assignee_id?: string
  unowned?: boolean
  title?: string
  kind?: TaskKind
  done?: boolean
  not_a_promise?: boolean
}

export interface UserOption {
  id: string
  name: string
  email: string
  role: string
}

export interface UserAccessAuditItem {
  id: string
  target_user_id: string
  changed_by_user_id: string | null
  action: string
  old_role: string | null
  new_role: string | null
  old_tunnel_scope: string | null
  new_tunnel_scope: string | null
  old_is_active: boolean | null
  new_is_active: boolean | null
  changed_fields: string[]
  changed_by_name?: string | null
  changed_by_email?: string | null
  created_at: string
}

/** /api/admin/agents/live — who's live right now (Team live card). */
export interface LiveAgent {
  id: string
  name: string | null
  role: 'sales' | 'support' | 'supervisor' | string
  is_ready: boolean
  is_online: boolean
  last_seen: string | null
}

/** Why a panel considers itself off-screen. Any one reason is enough. */
export type PanelDormancyReason = 'tab_hidden' | 'crm_hidden' | 'not_leader'

/** Injected into installCrmBridge so the bridge stays dependency-free and
 *  node-testable: it never imports a store or a router itself. */
export interface CrmBridgeDeps {
  /** `isAllowedCrmOrigin` from crm-embed-auth — the ONE allow-list. */
  isAllowedOrigin: (origin: string) => boolean
  /** Current queue depth, read at handshake time. Injected rather than
   *  imported so this module stays dependency-free and node-testable. */
  getQueueCount?: () => number
  /** Show the queue view. The CRM sends `crm:focus-queue` right before it
   *  opens the panel for a queued conversation; without this the agent lands
   *  on whatever screen they left, on a panel that opened itself. */
  onFocusQueue?: () => void
  /** The CRM's dock was minimised or restored. An iframe hidden by CSS is not
   *  "hidden" to Page Visibility — the CRM tab is visible — so the CRM is the
   *  only one who can tell us the panel is off-screen. */
  onVisibility?: (hidden: boolean) => void
}

/** SSE message rows are not a full `Message`: the stream does not always
 *  carry conversation_id / model_used / cost. Consumers that need the rest
 *  already have the conversation in scope. */
export type SseMessageRow = Pick<Message, 'id' | 'role' | 'content' | 'created_at'> & Partial<Message>

/** Every frame the agent stream can emit. Discriminated on `event`; a message
 *  row has no `event` and is recognised by its `id`. Validated once in the
 *  reader so consumers never cast `unknown`. */
export type AgentSseEvent =
  | { event: 'typing'; is_typing: boolean; text: string }
  | { event: 'presence'; widget_open?: boolean; widget_presence?: string;
      widget_presence_effective?: string; widget_presence_age_seconds?: number;
      widget_last_close_reason?: string; widget_last_event_at?: string }
  | { event: 'stream_chunk'; delta: string }
  | ({ event: 'stream_end' } & SseMessageRow)
  | ({ event: 'lead_details' } & LeadDetails)
  /** The chat started waiting for a person and isn't yours (blind take):
   *  the server closes the stream right after this frame. */
  | { event: 'blind' }
  /** The client's name, e-mail or phone just landed on the chat (lead_service._tell_the_panel): the fields'
   *  names only, never their values. The chat is read again. */
  | { event: 'contact'; fields: string[] }
  /** The trip on the lead just changed (lead_service._tell_the_panel_lead): a wish, a date, a note. The columns'
   *  names only, never their values. The chat is read again, and its Trip card with it. */
  | { event: 'lead'; fields: string[] }
  | SseMessageRow   // plain message row (agent / system / ai)

// ── Learning loop (PR-8) ──────────────────────────────────────
/** Every admin endpoint answers { success, data, count, error? }. */
export type AdminEnvelope<T> = {
  success: boolean
  data: T
  count: number
  error?: string
}

export type QuestionVariant = {
  id: string
  slot: string
  text: string
  status: 'proposed' | 'active' | 'retired'
  origin: string
  shows: number
  answered: number
  answer_rate: number | null
  prob_best: number
}

export type LearningReport = {
  treatment_answer_rate: number | null
  control_answer_rate: number | null
  treatment_n: number
  control_n: number
  by_slot: Record<string, { treatment: number | null; control: number | null }>
  error?: string
}

export type LeadDetails = {
  type?: 'lead_details'
  route: string | null
  departure_date: string | null
  return_date: string | null
  trip_type: string | null
  passengers: number | null
  notes: Record<string, unknown>
  missing: string[]
  suggested_question: string | null
}

export function parseAgentSseEvent(raw: unknown): AgentSseEvent | null {
  if (!raw || typeof raw !== 'object') return null
  const r = raw as Record<string, unknown>
  const ev = r.event
  if (ev === 'blind') return { event: 'blind' }
  if (ev === 'contact' || ev === 'lead') {
    const fields = Array.isArray(r.fields) ? r.fields.filter((f): f is string => typeof f === 'string') : []
    return { event: ev, fields }
  }
  if (ev === 'typing') return { event: 'typing', is_typing: Boolean(r.is_typing), text: String(r.text ?? '') }
  if (ev === 'presence') return { ...(r as object), event: 'presence' } as AgentSseEvent
  if (ev === 'stream_chunk') return { event: 'stream_chunk', delta: String(r.delta ?? '') }
  if (r.type === 'lead_details') return { ...(r as object), event: 'lead_details' } as AgentSseEvent
  if (typeof r.id === 'string') {
    if (ev === 'stream_end') return { ...(r as object), event: 'stream_end' } as AgentSseEvent
    // A message row has NO event field. An unknown event that happens to carry
    // an id must not pass as a row — the consumer would see `event` and drop
    // the frame silently, which is worse than rejecting it here.
    if (ev === undefined) return r as unknown as SseMessageRow
  }
  return null
}

// ── To read (GET /api/conversations/to-read, /conversations/{id}/reading) ──
export type LostReason = 'back' | 'anyone' | 'never' | 'yes'

export interface ToReadRow {
  id: string
  chat_number: number | null
  kind: 'lost' | 'sample' | 'help'
  at: string
  /** "Olga V.", or the masked name for a supervisor. */
  client: string
  agent_id: string | null
  agent_name: string | null
  route: string | null
  status: string | null
  reasons: { key: LostReason; at: string; user_id: string | null; name: string | null }[]
}

export interface ToReadList {
  week_start: string
  sample_week: { start: string; end: string }
  lost: ToReadRow[]
  sample: ToReadRow[]
  people: { id: string; name: string | null }[]
  no_team: boolean
}

export interface ReadingEvent {
  at: string
  kind: 'started' | 'taken' | 'first_reply' | 'went_back' | 'closed' | 'not_ready' | 'ended'
  user_id?: string | null
  name?: string | null
  seconds?: number
}

export interface Reading {
  id: string
  chat_number: number | null
  client: string
  status: string | null
  tunnel: string | null
  created_at: string | null
  closed_at: string | null
  person: { user_id: string; name: string | null } | null
  messages: { id: string | null; role: 'user' | 'ai' | 'agent' | 'system'; at: string; text: string | null; user_id: string | null; name: string | null }[]
  events: ReadingEvent[]
  reasons: ToReadRow['reasons']
  lead: {
    id: string | null
    route: string | null
    origin_code: string | null
    destination_code: string | null
    departure_date: string | null
    return_date: string | null
    passengers: number | null
    trip_type: string | null
    cabin_class: string | null
    level: LeadLevel
    crm_state: LeadCrmState
    crm_lead_id: string | null
    crm_push_gate_reason: string | null
    phone: string | null
    email: string | null
  } | null
  week: { user_id: string; name: string | null; chats: number; went_back: number; since: string } | null
}

// ── Team · Now (GET /api/admin/team/now, /admin/team/people/{id}/today) ──
export type FloorPresence = 'ready' | 'no_signal' | 'online' | 'offline'

export interface FloorChat {
  id: string
  chat_number: number | null
  tunnel: 'sales' | 'support' | string | null
  client: string
  route: string | null
  messages: number | null
  preview: string | null
  since: string | null
}

export interface FloorPerson {
  id: string
  name: string | null
  /** Their photo; null = initials. */
  avatar_url: string | null
  role: string
  tunnel: 'sales' | 'support' | null
  team_id: string | null
  team_name: string | null
  presence: FloorPresence
  ready_since: string | null
  last_seen_at: string | null
  chats_now: number
  took_today: number
  first_reply_today_s: number | null
  went_back_today: number
}

export type FloorAttention =
  | { kind: 'client_waiting'; level: 'urgent'; user_id: string; name: string | null; conversation_id: string; client: string; chat_number: number | null; minutes: number }
  | { kind: 'no_signal'; level: 'check'; user_id: string; name: string | null; minutes: number | null; off_after_minutes: number }
  | { kind: 'queue_wait'; level: 'check'; tunnel: string; conversation_id: string; client: string; chat_number: number | null; minutes: number; ready: number; ready_chats: number[] }
  | { kind: 'coverage'; level: 'check'; tunnel: string; user_id: string; name: string | null; since: string | null }
  | { kind: 'went_back'; level: 'info'; user_id: string; name: string | null; at: string; conversation_id: string; presence: FloorPresence | null; last_seen_at: string | null }

/** A team on Teams & shifts, with today's numbers and Ready per hour. */
export interface TeamCard {
  id: string
  name: string | null
  shift_start: string | null
  shift_end: string | null
  supervisor_name: string | null
  pm_name: string | null
  members: { id: string; name: string | null }[]
  ready_now: number
  won_today: number
  back_today: number
  /** 24 hours of the viewer's day: how many were Ready; null = not yet. */
  coverage: (number | null)[]
}

export interface TeamNow {
  no_team: boolean
  now: string
  day_start?: string
  stats?: {
    ready: number
    no_signal: number
    online: number
    waiting: number
    oldest_waiting: { client: string; since: string } | null
    first_reply_today_s: number | null
    replies_today: number
    back_today: number
  }
  attention?: FloorAttention[]
  queue?: (FloorChat & { asked_for_person: boolean })[]
  with_person?: (FloorChat & { agent_id: string; agent_name: string | null; agent_avatar_url: string | null; client_waiting: boolean })[]
  ai_only?: { count: number; chats: FloorChat[] }
  people?: FloorPerson[]
  teams?: TeamCard[]
  windows?: { queue_s: number; ready_off_s: number }
  can_give?: boolean
}

export interface PersonDay {
  user: {
    id: string
    name: string | null
    /** Their photo; null = initials. */
    avatar_url: string | null
    email: string | null
    role: string
    tunnel: 'sales' | 'support' | null
    is_active: boolean | null
    team: { id: string; name: string | null; shift_start: string | null; shift_end: string | null } | null
    presence: FloorPresence
    ready_since: string | null
    last_seen_at: string | null
  }
  today: {
    chats_now: number
    took: number
    first_reply_median_s: number | null
    replied_to: number
    went_back: number
    takes_lost: number
    minutes_online: number
    first_seen_at: string | null
  }
  ready_today: [string, string | null][]
  week_online: { date: string; minutes_online: number }[]
  activity: {
    at: string
    kind: 'ready' | 'not_ready' | 'took' | 'replied' | 'went_back' | 'closed' | 'take_lost' | 'client_waiting'
    conversation_id?: string
    client?: string
    seconds?: number
    live?: boolean
  }[]
  day_start: string
}

// ── Settings › Profile: your access (GET /api/auth/me) ───────────────────
export interface AccessTeam {
  id: string | null
  name: string | null
  shift_name: string | null
  /** "12:00:00" */
  shift_start: string | null
  shift_end: string | null
  /** The supervisor's name only; null for teams you lead. */
  supervisor_name: string | null
}

export interface MyAccess {
  /** From the database now; the session may still carry an older one. */
  role: string
  tunnel_scope: string
  is_active: boolean
  chat_enabled: boolean
  /** The queue and routing can give you a chat. */
  receives_chats: boolean
  team: AccessTeam | null
  /** Supervisor or project manager: the teams you lead. */
  leads_teams: AccessTeam[]
  /** The role this session signed in with. */
  session_role: string | null
}

// ── The chat widget on the panel's own pages ──────────────────
/** Where the widget script stands on /widget-preview, /chat/* and
 *  /widget-embed: a load that fails, or that runs no widget, is "failed". */
export type WidgetScriptState = 'loading' | 'ready' | 'failed'

declare global {
  interface Window {
    /** Set by the widget bundle (bbc-widget/src/entry.tsx) once it runs. */
    __BBC_WIDGET_LOADED__?: boolean
    /** Set by the widget bundle once it renders: unmounts it (every effect's
     *  cleanup runs) and removes its root, so it can be loaded again. */
    __BBC_WIDGET_TEARDOWN__?: () => void
  }
}

// ── On the site now (bbc-live, contracts/live.md) ─────────────────────

/** The heartbeat's pass to bbc-live: its address, a 60 s token, whether this person may say hello first. */
export interface LivePass {
  url: string
  token: string
  expires_at: string
  can_say_hello: boolean
  /** The owner's agent-first test, while it runs: the share of visitors on the agent's side, and how long Alex
   *  waits for an agent before his card (bbc-chatbot-api app/services/agent_first_test.py). */
  test?: { percent: number; hold_s: number }
}

/** A visitor on the site now, anonymous: the page, the page's trip, where they came from. */
export interface LiveVisitor {
  visitor_id: string
  first_at: number
  last_at: number
  seconds_on_site: number
  page: string
  trip?: { from?: string; to?: string; depart?: string; return?: string; cabin?: string; pax?: number }
  source: 'kayak' | 'ads' | 'site' | string
  device?: 'phone' | 'computer' | string
  site?: 'bbc' | 'bct' | string
  chat_open: boolean
  has_chat: boolean
  /** The agent holding them to say hello, absent when nobody does. */
  claimed_by?: string
  /** They said "not now" to a hello lately: nobody says hello for an hour. */
  dismissed: boolean
  /** What the site says the page is (home, search, quote, …), when it says. */
  page_type?: string
  /** Their last steps on the site, oldest first ("search:JFK-LHR:2026-12-14", "quote_opened", …): kinds, codes and
   *  dates, never what they typed (contracts/live.md). */
  activity?: string[]
  /** The agent-first test: when Alex's card may come (unix seconds), while he waits for an agent to say hello. */
  alex_at?: number
  /** What came of Alex's card on this visit: shown (no answer yet), dismissed ("Not now" or its ✕) or engaged (they
   *  answered him). Absent when his card didn't show (contracts/live.md). */
  alex_card?: 'shown' | 'dismissed' | 'engaged'
  /** Seconds since Alex's card showed, by bbc-live's clock when it listed them. */
  alex_card_s?: number
  /** The moment that showed it (kayak, ads, quote, reader, exit; note: the visitor opened the chat themselves). */
  alex_trigger?: string
  /** The browser's time zone ("Australia/Sydney"), when the widget said it. */
  tz?: string
  /** The browser was on the site before this visit (the widget's visitCount.ts); absent when it wasn't. */
  returning?: boolean
}

/** The agent's own bot key (bbc-chatbot-api app/services/live_bot.py): whether one works now, and until when. */
export interface LiveBotKey {
  active: boolean
  expires_at: string | null
}

/** A key just made: the only time it is shown. The one before stops working. */
export interface LiveBotKeyMade {
  key: string
  expires_at: string
}

export interface LiveListResponse {
  ok: boolean
  data: LiveVisitor[]
  count: number
  max_claims: number
  claim_seconds: number
}

export type LiveClaimState = 'claimed' | 'mine' | 'gone' | 'taken' | 'full' | 'declined' | 'in_a_chat'

export interface LiveClaimResponse {
  ok: boolean
  state: LiveClaimState
  claim_seconds: number
}

export interface LiveHelloSent {
  hello_id: string
  sent_at: string
  expires_at: string
}

// ── The search box (part 4) ─────────────────────────────────────────

/** A chat this person opened lately (GET /api/search/recent). */
export interface RecentChat {
  id: string
  chat_number: number | null
  visitor_name: string | null
  status: string | null
  updated_at: string | null
}

/** A message that holds the words searched (GET /api/search/messages), the last 30 days. */
export interface MessageHit {
  conversation_id: string
  chat_number: number | null
  visitor_name: string | null
  status: string | null
  message_id: string
  said_by: 'client' | 'assistant' | 'agent' | string
  said_at: string
  snippet: string
}

// ── The morning QA sample (part 3) ──────────────────────────────────

export type QaVerdict = 'ok' | 'problem' | 'discuss'

export interface QaItem {
  conversation_id: string
  chat_number: number | null
  lead_id: string | null
  agent_id: string | null
  agent_name: string | null
  reasons: { code: string; label: string }[]
  verdict: QaVerdict | null
  note: string | null
  verdict_by: string | null
  verdict_at: string | null
}

export interface QaSample {
  day: string
  items: QaItem[]
  counts: Record<QaVerdict | 'open', number>
}

export interface QaAgentStats {
  agent_id: string
  agent_name: string | null
  picked: number
  ok: number
  problem: number
  discuss: number
  open: number
}
