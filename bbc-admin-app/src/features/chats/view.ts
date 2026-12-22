/**
 * What the Conversations screens SAY — one place, pure, node-testable.
 *
 * Every label comes from data the server keeps today (the design canvas's
 * "what we can build now" pages). Nothing here invents a field: when the
 * server does not know something, the text says so instead of guessing.
 *
 * Relative imports only (the zero-dependency node test runner resolves no
 * path aliases). Class names are written out whole so Tailwind sees them.
 */

import type { Conversation, CrmLeadStatus, Lead, Message } from '../../lib/types.ts'

// ── names and time ─────────────────────────────────────────────────────

export function initials(name: string | null | undefined): string {
  const parts = (name ?? '').trim().split(/\s+/).filter(Boolean)
  if (!parts.length) return '?'
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase()
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase()
}

/** "Michael Turner" → "Michael"; no name → "The client". */
export function firstName(name: string | null | undefined): string {
  const first = (name ?? '').trim().split(/\s+/)[0]
  return first || 'The client'
}

export function clock(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

/** Today → "14:12"; another day → "14 Oct". */
export function rowTime(iso: string | null | undefined, now: Date): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  if (d.toDateString() === now.toDateString()) return clock(iso)
  return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })
}

/** A time that stands alone, in a sentence or on a card: today → "14:12";
 *  another day → "5 Nov, 14:12"; another year → "5 Nov 2025, 14:12". The
 *  thread has its day separators; these have nothing, and "closed since
 *  12:58" on a chat from last week read as today (11 Nov 2026). */
export function dayClock(iso: string | null | undefined, now: Date): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  if (d.toDateString() === now.toDateString()) return clock(iso)
  const day = d.toLocaleDateString(
    'en-GB',
    d.getFullYear() === now.getFullYear() ? { day: 'numeric', month: 'short' } : { day: 'numeric', month: 'short', year: 'numeric' }
  )
  return `${day}, ${clock(iso)}`
}

/** Under a chat that ended: when it closed, with the day when that is not
 *  today. A chat the "client left the site" sweep closed has no closed_at (204
 *  of the 1,154 closed in ten weeks). Its updated_at is usually the close, but
 *  any later write moves it: of the 949 chats that have both, 12 were changed
 *  more than a minute after they closed, 3 of them more than a day after. So
 *  it is shown as what it is, the last change, and not as the closing time. */
export function closedNote(c: Pick<Conversation, 'closed_at' | 'updated_at'>, now: Date): string {
  const closed = dayClock(c.closed_at, now)
  if (closed) return `This chat is closed since ${closed}. It stays in Closed.`
  const changed = dayClock(c.updated_at, now)
  return `This chat is closed.${changed ? ` Last change ${changed}.` : ''} It stays in Closed.`
}

export function minutesSince(iso: string | null | undefined, nowMs: number): number | null {
  if (!iso) return null
  const t = new Date(iso).getTime()
  if (Number.isNaN(t)) return null
  return Math.max(0, Math.floor((nowMs - t) / 60_000))
}

/** 0 → "just now", 4 → "4 min", 65 → "1 h 5 min", 2880 → "2 days". */
export function minutesLabel(min: number): string {
  if (min < 1) return 'just now'
  if (min < 60) return `${min} min`
  if (min < 24 * 60) {
    const h = Math.floor(min / 60)
    const m = min % 60
    return m ? `${h} h ${m} min` : `${h} h`
  }
  const days = Math.floor(min / (24 * 60))
  return days === 1 ? '1 day' : `${days} days`
}

export function countdown(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

export function seconds(s: number | null | undefined): string {
  if (s === null || s === undefined) return '—'
  if (s < 90) return `${s} s`
  return minutesLabel(Math.round(s / 60))
}

// ── presence ───────────────────────────────────────────────────────────

export interface PresenceView {
  state: 'here' | 'away' | 'left' | 'quiet' | 'unknown'
  label: string
  dot: string
  text: string
}

const FRESH_LEFT_S = 120

/**
 * The client's presence as the server derives it (bbc-chatbot-api,
 * app/services/client_presence.py) + the seconds that go with that state.
 * The server decides; this only says it.
 *
 * - online · minimized: on the site, the chat open or closed (a beat in the
 *   last 90 s). The widget beats with the chat closed too since 12 Nov 2026.
 * - idle: on the site, nobody touched the page for 10 min (seconds since).
 * - away: the page is out of view, another tab or app (seconds since).
 * - stale: no signal and no reason given (seconds since the last one).
 * - left: gone, seconds since they were last there. A fresh "left" from an
 *   older widget is usually a page change: not gone for the first 2 minutes.
 */
export function presenceView(
  effective: string | null | undefined,
  ageSeconds: number | null | undefined
): PresenceView {
  const age = typeof ageSeconds === 'number' ? Math.floor(ageSeconds / 60) : null
  switch (effective) {
    case 'online':
      return { state: 'here', label: 'On the site · chat open', dot: 'bg-k-00a645', text: 'text-k-0a6b35' }
    case 'minimized':
      return { state: 'away', label: 'On the site · chat closed', dot: 'bg-k-9c9c9c', text: 'text-k-555555' }
    case 'idle':
      return {
        state: 'away',
        label: age !== null ? `On the site · inactive ${minutesLabel(age)}` : 'On the site · inactive',
        dot: 'bg-k-9c9c9c',
        text: 'text-k-555555',
      }
    case 'away':
      return {
        state: 'away',
        label: age !== null && age >= 1 ? `In another tab or app · ${minutesLabel(age)}` : 'In another tab or app',
        dot: 'bg-k-9c9c9c',
        text: 'text-k-555555',
      }
    case 'stale':
      return {
        state: 'quiet',
        label: age !== null ? `No signal for ${minutesLabel(age)}` : 'No signal from the site',
        dot: 'bg-k-c9c9c9',
        text: 'text-k-6b6b6b',
      }
    case 'left':
      if (typeof ageSeconds === 'number' && ageSeconds < FRESH_LEFT_S) {
        return { state: 'away', label: 'Left just now', dot: 'bg-k-9c9c9c', text: 'text-k-555555' }
      }
      return {
        state: 'left',
        label: age !== null ? `Left ${minutesLabel(age)} ago` : 'Left the site',
        dot: 'bg-k-c9c9c9',
        text: 'text-k-6b6b6b',
      }
    default:
      // No signal at all: say nothing rather than claim the client is gone.
      return { state: 'unknown', label: '', dot: 'bg-k-c9c9c9', text: 'text-k-6b6b6b' }
  }
}

/**
 * B3 (ADR-6c, 18 Nov 2026): a client who left says whether they left a way to reach them — "Left 4 min
 * ago · no contact": a message in the chat reaches nobody; "· contact saved": the written offer can
 * (Tasks → Offers to send). `hasContact` comes from the server, said even where the contact itself is
 * masked or blind; when it's unknown (an older server) the label stays as it was.
 */
export function presenceLine(p: Pick<PresenceView, 'state' | 'label'>, hasContact: boolean | null | undefined): string {
  if (p.state !== 'left' || typeof hasContact !== 'boolean') return p.label
  return `${p.label} · ${hasContact ? 'contact saved' : 'no contact'}`
}

/**
 * A chat Alex's card opened where the client left no email or phone (owner, 22 Nov 2026): on 19-22 Nov most were
 * one tap on the card's yes, and the visitor was gone at the contact step ("Where should they write"). The row
 * says it so the chat isn't read as a client who asked for fares and got none. Null for any other chat, while the
 * server can't say (`has_contact` absent), and on a blind row (its metadata has only presence).
 */
export const CARD_NO_CONTACT = 'Card · no contact'
/** The same chat while "Left … · no contact" shows: the card named, "no contact" not said twice. */
export const CARD_ONLY = 'Card'
export const CARD_NO_CONTACT_TITLE =
  'Opened from Skye’s card (or the note beside the button), and the client left no email or phone: a message here reaches them only while they’re on the site.'

export function cardNoContact(c: Pick<Conversation, 'metadata' | 'has_contact'>, leftLineShown = false): string | null {
  const trigger = (c.metadata as Record<string, unknown> | undefined)?.proactive_trigger
  if (typeof trigger !== 'string' || !trigger.trim() || c.has_contact !== false) return null
  return leftLineShown ? CARD_ONLY : CARD_NO_CONTACT
}

/** Clients still on the site first, then the ones we hear nothing from, then the ones who left (ADR-6c:
 *  the chats where someone can still read the answer come first). "Left just now" is still here: a page
 *  change looks like that for the first 2 minutes. */
export function presenceRank(p: Pick<PresenceView, 'state'>): number {
  if (p.state === 'left') return 2
  if (p.state === 'quiet' || p.state === 'unknown') return 1
  return 0
}

/** The detail's line under the chat when the client left (for whoever can write): whether a message here
 *  can still reach them, and when the chat closes by itself. A support chat is no lead: its follow-up is
 *  the contact itself, not the offers queue, which holds sales leads only (CodeRabbit #270). */
export function leftNote(
  first: string,
  leftMin: number,
  hasContact: boolean | null | undefined,
  tunnel?: string | null,
): string {
  const head = `${first} left the site ${minutesLabel(leftMin)} ago`
  const contact =
    hasContact === false
      ? ', without a contact: a message here won’t reach them.'
      : hasContact === true
        ? tunnel === 'support'
          ? '. Their contact is saved: follow up there.'
          : '. Their contact is saved: the written offer goes out from Tasks → Offers to send.'
        : '.'
  const close = leftMin >= STALE_CLOSE_MIN ? ' If they don’t come back, the chat closes by itself any moment.' : ` If they don’t come back, the chat closes by itself in about ${Math.max(1, STALE_CLOSE_MIN - leftMin)} min.`
  return `${head}${contact}${close}`
}

/** A local number kept for the agent to check (ADR-6f): typed without a country code, from a visit whose
 *  country isn't known — shown as it was typed, never dialled as a guess. Only while there's no phone. */
export function phoneToCheck(c: Pick<Conversation, 'visitor_phone' | 'metadata'>): string | null {
  if ((c.visitor_phone ?? '').trim()) return null
  const v = (c.metadata as Record<string, unknown> | undefined)?.phone_to_check
  return typeof v === 'string' && v.trim() ? v.trim() : null
}

/** presence from a detail payload's metadata (the list carries it on the row). */
export function presenceFromMeta(meta: Record<string, unknown> | undefined): {
  effective: string | null
  ageSeconds: number | null
} {
  const m = meta ?? {}
  const eff =
    (typeof m.widget_presence_effective === 'string' && m.widget_presence_effective) ||
    (typeof m.widget_presence === 'string' && m.widget_presence) ||
    null
  let age: number | null = null
  if (typeof m.widget_presence_age_seconds === 'number') age = m.widget_presence_age_seconds
  else if (typeof m.widget_last_event_at === 'string') {
    const t = new Date(m.widget_last_event_at).getTime()
    if (!Number.isNaN(t)) age = Math.max(0, Math.floor((Date.now() - t) / 1000))
  }
  return { effective: eff, ageSeconds: age }
}

/** The stale_presence job closes the chat once the client has been gone this
 *  long, counted from the last moment they were there: the same minutes as
 *  "Left N min ago" (server: PRESENCE_CLOSE_AFTER_SECONDS). */
export const STALE_CLOSE_MIN = 5

// ── whose chat, and what needs doing ───────────────────────────────────

export type Owner = 'mine' | 'ai' | 'agent' | 'waiting' | 'closed'

/** A finished chat: closed, or completed (the client confirmed, the lead went to the CRM and the chat closed
 *  itself). The server lists both under Closed (#4176, 3 Dec 2026), so neither is taken, written in or reassigned. */
export function isFinished(status: string | null | undefined): boolean {
  return status === 'closed' || status === 'completed'
}

export function ownerOf(c: Conversation, meId: string | undefined): Owner {
  if (isFinished(c.status)) return 'closed'
  // Assigned is assigned, whatever the mode: a silent reservation
  // (status needs_agent, assigned to me) is mine to answer before it is human.
  if (c.assigned_agent_id) return c.assigned_agent_id === meId ? 'mine' : 'agent'
  if (c.status === 'needs_agent' || c.mode === 'waiting_for_agent' || c.mode === 'human') return 'waiting'
  return 'ai'
}

/** Blind take (owner's rule, Nov 2026): an agent reads a waiting chat only
 *  after Take. Same rule as the server (conversations._taken_blind): an
 *  agent, the chat open and unassigned, waiting for a person or in the shared
 *  line (a released chat is mode "ai" but queued), and not a chat this agent
 *  was already talking in. Managers are never blind. */
export function takenBlind(c: Conversation, meId: string | undefined, role: string): boolean {
  if (role !== 'sales' && role !== 'support') return false
  if (isFinished(c.status) || c.assigned_agent_id) return false
  if (meId && (c.metadata?.engaged_agent_id as string | undefined) === meId) return false
  return ownerOf(c, meId) === 'waiting' || !!c.queued_at
}

/** Avatar tint by whose chat it is (the canvas's colors). */
export function avatarClasses(owner: Owner): string {
  switch (owner) {
    case 'waiting':
      return 'bg-k-fff3e0 text-k-8a4b00'
    case 'closed':
      return 'bg-k-ececec text-k-6b6b6b'
    case 'mine':
      return 'bg-k-00c450/15 text-k-0a6b35'
    case 'ai':
      return 'bg-k-efeaff text-k-4a36c4'
    default:
      return 'bg-k-e9e9e9 text-k-444444'
  }
}

/** A client waiting this long for a person's reply turns the row red. */
export const NO_REPLY_RED_MIN = 5

export interface Signal {
  text: string
  /** 0 red (no reply), 1 amber (your turn / just taken), 3 neutral */
  urgency: 0 | 1 | 3
  clock: boolean
}

/** Seconds left before an unanswered take goes back to the assistant, or null. */
export function deadlineLeft(
  c: Pick<Conversation, 'mode' | 'status' | 'assigned_agent_id' | 'last_agent_message_at' | 'metadata'>,
  nowMs: number,
  deadlineSeconds: number
): number | null {
  if (c.mode !== 'human' || isFinished(c.status) || !c.assigned_agent_id) return null
  const at = c.metadata?.agent_assigned_at
  if (typeof at !== 'string') return null
  const t0 = new Date(at).getTime()
  if (Number.isNaN(t0)) return null
  const lastAgent = c.last_agent_message_at ? new Date(c.last_agent_message_at).getTime() : NaN
  if (!Number.isNaN(lastAgent) && lastAgent >= t0) return null // answered since the take
  const left = deadlineSeconds - Math.floor((nowMs - t0) / 1000)
  // Past zero the sweep (every 15 s) has not run yet: "0:00" until it does.
  return Math.max(0, left)
}

/** Minutes the client has been waiting for a person's reply, or null. */
export function noReplyMinutes(
  c: Pick<Conversation, 'mode' | 'assigned_agent_id' | 'last_user_message_at' | 'last_agent_message_at'>,
  nowMs: number
): number | null {
  if (c.mode !== 'human' || !c.assigned_agent_id) return null
  const u = c.last_user_message_at ? new Date(c.last_user_message_at).getTime() : NaN
  if (Number.isNaN(u)) return null
  const a = c.last_agent_message_at ? new Date(c.last_agent_message_at).getTime() : NaN
  if (!Number.isNaN(a) && a >= u) return null
  return Math.max(0, Math.floor((nowMs - u) / 60_000))
}

export function signalOf(
  c: Conversation,
  owner: Owner,
  nowMs: number,
  deadlineSeconds: number
): Signal | null {
  if (owner === 'closed') {
    const at = c.closed_at ?? c.updated_at
    return { text: at ? `Closed ${rowTime(at, new Date(nowMs))}` : 'Closed', urgency: 3, clock: false }
  }
  if (owner === 'mine') {
    const left = deadlineLeft(c, nowMs, deadlineSeconds)
    if (left !== null) return { text: `Just taken · reply within ${countdown(left)}`, urgency: 1, clock: true }
  }
  const waiting = noReplyMinutes(c, nowMs)
  if (waiting !== null && waiting >= NO_REPLY_RED_MIN) {
    return { text: `No reply ${minutesLabel(waiting)}`, urgency: 0, clock: true }
  }
  if (owner === 'mine' && waiting !== null) {
    return { text: `Your turn · ${minutesLabel(waiting)}`, urgency: 1, clock: true }
  }
  return null
}

export function signalClasses(s: Signal): string {
  return s.urgency === 0 ? 'text-k-b3261e' : s.urgency === 1 ? 'text-k-8a4b00' : 'text-k-6b6b6b'
}

/** "You", "AI is answering", "Rohan Mehta" — the owner line in All active. */
export function ownerLine(c: Conversation, owner: Owner): { text: string; cls: string } {
  if (owner === 'mine') return { text: 'You', cls: 'text-k-0a6b35' }
  if (owner === 'ai') {
    if (c.agent_state === 'fallback' && c.engaged_agent_name)
      return { text: `${c.engaged_agent_name} → assistant`, cls: 'text-k-4a36c4' }
    return { text: 'AI is answering', cls: 'text-k-4a36c4' }
  }
  if (owner === 'waiting') return { text: 'Waiting for a person', cls: 'text-k-8a4b00' }
  if (owner === 'closed') return { text: 'Closed', cls: 'text-k-6b6b6b' }
  return { text: c.assigned_agent_name ?? 'An agent', cls: 'text-k-444444' }
}

/** Who had a closed chat, on its row in Closed: the agent ("You" for your own),
 *  the agent who let it go back to the assistant, or the assistant alone. The
 *  list said it on every row before the redesign ("● name", "● name → AI",
 *  "● AI"); the redesign kept it in All active only, so QA reading Closed lost it. */
export function closedByLine(
  c: Pick<Conversation, 'assigned_agent_id' | 'assigned_agent_name' | 'engaged_agent_name' | 'agent_state' | 'mode' | 'metadata'>,
  meId?: string
): { text: string; cls: string } | null {
  if (c.assigned_agent_id) {
    return meId && c.assigned_agent_id === meId
      ? { text: 'You', cls: 'text-k-0a6b35' }
      : { text: c.assigned_agent_name ?? 'An agent', cls: 'text-k-444444' }
  }
  if (c.agent_state === 'fallback') {
    const mine = !!meId && (c.metadata?.engaged_agent_id as string | undefined) === meId
    return { text: `${mine ? 'You' : c.engaged_agent_name ?? 'An agent'} → assistant`, cls: 'text-k-4a36c4' }
  }
  return c.mode === 'ai' ? { text: 'Only the AI', cls: 'text-k-4a36c4' } : null
}

/** "Agent" on the chat's facts: who has it, or who had it before it went back
 *  to the assistant. Nothing when no agent ever had it. */
export function agentOf(c: Pick<Conversation, 'assigned_agent_id' | 'assigned_agent_name' | 'engaged_agent_name' | 'agent_state'>): string | null {
  if (c.assigned_agent_id) return c.assigned_agent_name ?? 'An agent'
  if (c.agent_state === 'fallback') return `${c.engaged_agent_name ?? 'An agent'} → assistant`
  return null
}

/** "You: …", "AI: …", "Rohan: …" or the client's own words. */
export function previewText(c: Conversation): string {
  const m = c.last_message
  if (!m?.content) return ''
  if (m.role === 'ai') return `AI: ${m.content}`
  if (m.role === 'agent') return `${c.assigned_agent_name ? firstName(c.assigned_agent_name) : 'Agent'}: ${m.content}`
  return m.content
}

export function routeText(c: Pick<Conversation, 'route'>): string {
  return c.route ? `${c.route.from} → ${c.route.to}` : ''
}

/** What the API stores as `model_used` on a line the Facebook Page itself sent (an automatic reply, or someone
 *  writing from the Page inbox): messenger_channel.PAGE_MODEL. */
export const PAGE_INBOX_MODEL = 'page_inbox'

/** The system line that says the client asked for a person. Never a line the Facebook Page sent: its words are
 *  the Page's own ("Your personal travel consultant will reply soon" has "person" in it) and say nothing about
 *  what the client asked. */
export function askedForPersonLine(m: Pick<Message, 'role' | 'content' | 'model_used'>): boolean {
  return m.role === 'system' && m.model_used !== PAGE_INBOX_MODEL && /asked for a person|person/i.test(m.content)
}

/** A waiting row (taken blind): whether they asked for a person and how
 *  much they wrote. Never where they fly, never their words. */
export function queueLine(c: Pick<Conversation, 'status' | 'message_count'>): string {
  if (c.status === 'needs_agent') return 'Asked for a person'
  const n = c.message_count ?? 0
  return n === 1 ? '1 message' : `${n} messages`
}

// ── the contact hold (25 Nov 2026) ─────────────────────────────────────
// The server holds Take for up to two minutes from the client's first message while the AI gets a phone or
// an email (app/services/contact_hold.py): 17-24 Nov, an agent who came in before the contact got one in 22%
// of chats, the AI alone in 59%. A client who asks for a person is never held. The row and the detail carry
// `contact_hold_until`; the server refuses an early Take with 409 `contact_hold`, so a clock that runs early
// here costs one toast, never a chat.

/** Whole seconds until Take opens, 0 when it is open. */
export function holdLeft(c: Pick<Conversation, 'contact_hold_until'>, nowMs: number): number {
  if (!c.contact_hold_until) return 0
  const t = Date.parse(c.contact_hold_until)
  if (Number.isNaN(t)) return 0
  return Math.max(0, Math.ceil((t - nowMs) / 1000))
}

/** What a held chat says to the agent, in place of "Take the chat to answer". */
export function holdLine(first: string, left: number): string {
  return `The AI is asking ${first} for a phone or email. You can take the chat in ${countdown(left)}.`
}

/** The Take button while the hold runs. */
export function holdButton(left: number): string {
  return `Take in ${countdown(left)}`
}

/** Take's look: dark, or light while the hold runs. The button stays pressable either way and the server decides
 *  (409 contact_hold says how long, and the chat is read again): the hold ends early when the client leaves a contact
 *  or asks for a person, and nothing tells a waiting chat's screen, which has no stream and no timer (PR-10). A
 *  button shut until the cached deadline kept the agent out of a chat the server would give (CodeRabbit #282). */
export function takeClass(held: boolean): string {
  return held ? 'bg-k-ffffff text-k-202020 shadow-[0_0_0_1px_var(--k-ececec)]' : 'bg-kb-202020 text-on-btn'
}

/** A 409 from Take, read: the colleague who won it, or the seconds the contact hold still runs. apiFetch keeps
 *  the raw JSON body as the message when `detail` is an object. */
export function takeRefusal(message: string): { winner?: string; holdSeconds?: number } {
  try {
    const body = JSON.parse(message) as { detail?: { detail?: string; winner?: string; retry_after?: number } }
    const d = body?.detail
    if (d?.detail === 'contact_hold' && typeof d.retry_after === 'number' && d.retry_after > 0) {
      return { holdSeconds: Math.ceil(d.retry_after) }
    }
    if (typeof d?.winner === 'string' && d.winner) return { winner: d.winner }
  } catch {
    /* not JSON: the caller says the neutral thing */
  }
  return {}
}

/** The first message the doc's rule asks for (Tab 1, problem 4): one channel, a reason to answer. A bare
 *  "Hi, I'm …" lost 19 of 28 clients on 17-24 Nov and brought 2 contacts. No long dash: it reads as a bot. */
export const FIRST_MESSAGE = "What's your mobile number? I'll text you the fares."

/** The agent writes their first word in a chat with no contact yet: the hint and its one-tap text show. */
export function firstMessageHint(messages: Pick<Message, 'role'>[], hasContact: boolean | undefined): boolean {
  return !hasContact && !messages.some((m) => m.role === 'agent')
}

// ── the thread ─────────────────────────────────────────────────────────

export interface ThreadLine {
  id: string
  kind: 'system' | 'message'
  who: Message['role']
  text: string
  at: string
  showLabel: boolean
  showDay: boolean
  day: string
  /** The model that wrote an AI reply (model_used); null on every other line. */
  model: string | null
}

/** Messages → lines: same-speaker turns grouped, a day line when the date changes. */
export function threadLines(messages: Message[]): ThreadLine[] {
  let prevWho: string | null = null
  let prevDay: string | null = null
  return messages.map((m) => {
    const d = new Date(m.created_at)
    const day = Number.isNaN(d.getTime()) ? '' : d.toDateString()
    const showDay = !!day && day !== prevDay
    prevDay = day || prevDay
    if (m.role === 'system') {
      prevWho = null
      return { id: m.id, kind: 'system', who: m.role, text: m.content, at: m.created_at, showLabel: false, showDay, day, model: null }
    }
    const showLabel = showDay || prevWho !== m.role
    prevWho = m.role
    const model = m.role === 'ai' ? m.model_used || null : null
    return { id: m.id, kind: 'message', who: m.role, text: m.content, at: m.created_at, showLabel, showDay, day, model }
  })
}

/** An AI reply's model, as the lead drawer showed it before the redesign:
 *  "template · $0" for a fixed text, otherwise the name the server stored
 *  (sonnet, opus, …). */
export function modelLabel(model: string | null | undefined): string {
  if (!model) return ''
  return model === 'template' ? 'template · $0' : model
}

// ── what the assistant collected ───────────────────────────────────────

const CABIN: Record<string, string> = {
  business: 'Business',
  first: 'First',
  economy: 'Economy',
  premium_economy: 'Premium Economy',
  mixed: 'Mixed',
}
const TRIP: Record<string, string> = {
  one_way: 'One way',
  round_trip: 'Round trip',
  multi_city: 'Multi-city',
  open_jaw: 'Open jaw',
  tour: 'Tour',
}

export function dayMonth(date: string | null | undefined): string {
  if (!date) return ''
  const d = new Date(`${date.slice(0, 10)}T12:00:00`)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })
}

/** "25 Nov 2026": with the year, as the old panel showed it and a quote
 *  needs it (a December chat about January). One line on the Trip card. */
export function fullDate(date: string | null | undefined): string {
  if (!date) return ''
  const d = new Date(`${date.slice(0, 10)}T12:00:00`)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })
}

export interface Row {
  label: string
  value: string
  strong?: boolean
  warn?: boolean
  /** A copy button: what goes on the clipboard, and what to call it. */
  copy?: { text: string; what: string }
  /** The value is a link (opens in a new tab). */
  href?: string
}

/** Who flies. `passengers` is everyone; the CRM takes adults as the rest
 *  (crm.py), so the split shown is the one the CRM gets. */
export function travelersText(lead: Pick<Lead, 'passengers' | 'children_count' | 'infant_count'>): string {
  const total = lead.passengers ?? 0
  if (total <= 0) return ''
  const head = total === 1 ? '1 traveler' : `${total} travelers`
  const kids = Math.max(0, lead.children_count ?? 0)
  const babies = Math.max(0, lead.infant_count ?? 0)
  if (!kids && !babies) return head
  const adults = Math.max(1, total - kids - babies)
  const parts = [`${adults} ${adults === 1 ? 'adult' : 'adults'}`]
  if (kids) parts.push(`${kids} ${kids === 1 ? 'child' : 'children'}`)
  if (babies) parts.push(`${babies} ${babies === 1 ? 'infant' : 'infants'}`)
  return `${head} · ${parts.join(', ')}`
}

export interface LeadNotes {
  /** Multi-city: every leg, the real itinerary (lead_service). */
  itinerary: string
  /** null: no call asked. '': asked, no number caught. Else the number. */
  callback: string | null
  /** Lines a person wrote — never rewritten by the pipeline. */
  other: string[]
}

/** The lines the pipeline writes when the way out and the way back are not the same travellers (#4002,
 *  leg_groups.agent_lines): each leg's route, date and travellers, what to price, and a count to check with the
 *  client. Shown as their own Trip rows. */
const LEG_HEADS = {
  out: 'Travellers out: ',
  back: 'Travellers back: ',
  quote: 'To quote and compare: ',
  check: 'Travellers to check: ',
} as const
/** "call first, then WhatsApp": the order the client asked to be reached in (#4002, callback_intent.contact_order). */
const ORDER_HEAD = 'Contact order: '
/** The API's own line, every word (callback_intent._NOTE_ORDER_RE): a person's "Contact order: ask the booker which
 *  number to use" is a note, never the Reach row (CodeRabbit #305). */
const ORDER_LINE =
  /^Contact order: call first(?:, then (?:WhatsApp|SMS|email)(?: or (?:WhatsApp|SMS|email))*)?(?:; no [a-z]+(?:, no [a-z]+)*)?$/

export interface LegLines {
  out: string
  back: string
  quote: string
  check: string
}

/** The pipeline's own legs' lines, every word of them (leg_groups._GENERATED_RE in the API): a person's note that
 *  starts with the same words ("Travellers back: confirm which adults return", "To quote and compare: a round trip
 *  with flexible dates") is a note, never the row (CodeRabbit #305). */
const ROUTE_DAY = String.raw`\S+ → \S+(?:, \d{1,2} [A-Z][a-z]{2} \d{4})?`
const GROUP_WORDS = String.raw`\d+ (?:adults?|child(?:ren)?|infants?)(?:, \d+ (?:child(?:ren)?|infants?))*`
const ONE_WAY = String.raw`a separate one-way \S+ → \S+ for ${GROUP_WORDS}`
/** What the client said, as the API writes it ("3 adults", "1 more adult, 0 children", eight counts at most and
 *  then "…"), or "a count": never "the client said she may change dates" (CodeRabbit #305). */
const SAID_UNIT = String.raw`\d+ (?:more )?(?:adults?|child(?:ren)?|infants?|travellers?)`
const CHECK = String.raw`${ROUTE_DAY}: the client said (?:a count|${SAID_UNIT}(?:, ${SAID_UNIT})*(?:, …)?)(?:; before: ${GROUP_WORDS})?`
const LEG_LINES: Record<keyof typeof LEG_HEADS, RegExp> = {
  out: new RegExp(String.raw`^Travellers out: ${ROUTE_DAY}: ${GROUP_WORDS}$`),
  back: new RegExp(String.raw`^Travellers back: ${ROUTE_DAY}: ${GROUP_WORDS}$`),
  quote: new RegExp(
    String.raw`^To quote and compare: (?:a round trip \S+ ⇄ \S+ for (?:\d+ \(${GROUP_WORDS}\)|${GROUP_WORDS})|${ONE_WAY})` +
      String.raw`(?:, and ${ONE_WAY})*(?:; first check who flies both ways and adjust the quote)?$`,
  ),
  check: new RegExp(String.raw`^Travellers to check: ${CHECK}(?: — and ${CHECK})*(?: \(Skye asked once\))?$`),
}

/** Where the pipeline's line for `head` is: the last line that starts with it and, for a leg's line, is one whole.
 *  -1 when there is none. */
function lineIndex(lines: string[], head: string, whole?: RegExp): number {
  for (let i = lines.length - 1; i >= 0; i--) {
    if (lines[i].startsWith(head) && (!whole || whole.test(lines[i]))) return i
  }
  return -1
}

function lineAfter(notes: string | null | undefined, head: string, whole?: RegExp): string {
  const lines = (notes ?? '').split('\n').map((l) => l.trim())
  const i = lineIndex(lines, head, whole)
  return i >= 0 ? lines[i].slice(head.length).trim() : ''
}

/** The legs' lines from lead.notes; every field '' when the legs carry the same travellers. */
export function legsOf(lead: Pick<Lead, 'notes'> | null | undefined): LegLines {
  const notes = lead?.notes
  return {
    out: lineAfter(notes, LEG_HEADS.out, LEG_LINES.out),
    back: lineAfter(notes, LEG_HEADS.back, LEG_LINES.back),
    quote: lineAfter(notes, LEG_HEADS.quote, LEG_LINES.quote),
    check: lineAfter(notes, LEG_HEADS.check, LEG_LINES.check),
  }
}

/** The order the client asked to be reached in, '' when they asked for none. */
export function contactOrderOf(lead: Pick<Lead, 'notes'> | null | undefined): string {
  return lineAfter(lead?.notes, ORDER_HEAD, ORDER_LINE)
}

/** lead.notes as the pipeline writes it: "Itinerary: …", the "Chat: …" line
 *  (the signals, shown as rows instead), "CLIENT ASKED TO BE CALLED — …",
 *  the legs' and the contact order's lines (their own rows: legsOf, contactOrderOf),
 *  and anything a person added. The old panel showed the notes raw. */
export function notesOf(lead: Pick<Lead, 'notes'> | null | undefined): LeadNotes {
  const out: LeadNotes = { itinerary: '', callback: null, other: [] }
  const lines = (lead?.notes ?? '').split('\n').map((l) => l.trim())
  // The lines shown as their own rows; a person's line that starts like one of them stays a note.
  const rows = (Object.keys(LEG_HEADS) as (keyof typeof LEG_HEADS)[]).map((k) => lineIndex(lines, LEG_HEADS[k], LEG_LINES[k]))
  const rowLines = new Set([...rows, lineIndex(lines, ORDER_HEAD, ORDER_LINE)].filter((i) => i >= 0))
  for (const [i, line] of lines.entries()) {
    if (!line || line.startsWith('Chat: ') || rowLines.has(i)) continue
    if (line.startsWith('Itinerary: ')) {
      out.itinerary = line.slice('Itinerary: '.length).trim()
    } else if (line.startsWith('CLIENT ASKED TO BE CALLED')) {
      const n = line.split('—').slice(1).join('—').trim()
      out.callback = n && n !== 'number not captured' ? n : ''
    } else {
      out.other.push(line)
    }
  }
  return out
}

const said = (v: unknown): string => (typeof v === 'string' ? v.trim() : '')

/** Everything the assistant collected about the trip — what the old panel
 *  showed (route, dates with the year, travelers, class, notes) plus the
 *  answers it keeps only in intent_signals. Dates and the itinerary copy. */
export function tripRows(lead: Lead | null | undefined, signals: Record<string, unknown>): Row[] {
  if (!lead) return []
  const oneWay = lead.trip_type === 'one_way'
  const notes = notesOf(lead)
  const rows: Row[] = []
  if (notes.itinerary) rows.push({ label: 'Itinerary', value: notes.itinerary, copy: { text: notes.itinerary, what: 'Itinerary' } })
  const out = fullDate(lead.departure_date)
  const back = fullDate(lead.return_date)
  // A window the whole trip can fall in, said by the client (dates_flexibility 'window', intent_signals.dates_window):
  // its two ends, never a fixed Out and Back. #3932's card showed a 70-day round trip for "anytime between July 7
  // and Sept 15", and the agent had to ask.
  const window = !oneWay && out && back && (lead.dates_flexibility === 'window' || signals.dates_window === true)
  if (window) {
    const span = `${out} – ${back}`
    rows.push({ label: 'Window', value: span, copy: { text: span, what: 'Travel window' } })
  } else {
    if (out) rows.push({ label: oneWay ? 'When' : 'Out', value: out, copy: { text: out, what: 'Departure date' } })
    if (back) rows.push({ label: 'Back', value: back, copy: { text: back, what: 'Return date' } })
  }
  if (said(signals.stay_length)) rows.push({ label: 'Stay', value: said(signals.stay_length) })
  // What the client said that no column holds yet (29 Nov 2026, the answers after the contact: "Japan in 2027",
  // "sometime in June", "anywhere warm"): a rough time until there are dates, an area until there is a city.
  if (!out && !back && said(signals.travel_when)) rows.push({ label: 'When', value: said(signals.travel_when) })
  if (!lead.destination_code && said(signals.destination_area)) {
    rows.push({ label: 'Area', value: `${said(signals.destination_area)} · no city yet` })
  }
  if (!lead.destination_code && signals.destination_open === true) {
    rows.push({ label: 'Destination', value: 'Open to ideas' })
  }
  // The client's own answer (intent_signals.date_flexible) decides; without
  // one, the lead's dates_flexibility (v2 PR-7: exact | flexible | window |
  // unknown), which replaced flexible_dates — true on every lead by column
  // default, it said nothing, and migration 050 drops it. A window says it already.
  const flex = lead.dates_flexibility
  // How far the dates move, said after the dates question (30 Nov 2026, intent_signals.dates_flex): "a day or two
  // either side", "departure fixed, return can move". Beside Flexible only: dates kept after all say Fixed alone.
  const how = said(signals.dates_flex)
  const dates =
    window ? ''
    : signals.date_flexible === true ? (how ? `Flexible · ${how}` : 'Flexible')
    : signals.date_flexible === false ? 'Fixed'
    : flex === 'flexible' || flex === 'window' ? 'Flexible'
    : flex === 'exact' ? 'Fixed'
    : ''
  if (dates) rows.push({ label: 'Dates', value: dates })
  // Not the same travellers both ways (#4002): a row for each leg and what to price, in place of one count (the
  // larger group's, which the CRM gets).
  const legs = legsOf(lead)
  if (legs.out && legs.back) {
    rows.push({ label: 'Travelers out', value: legs.out, copy: { text: legs.out, what: 'Travelers out' } })
    rows.push({ label: 'Travelers back', value: legs.back, copy: { text: legs.back, what: 'Travelers back' } })
    if (legs.quote) rows.push({ label: 'Quote', value: legs.quote, copy: { text: legs.quote, what: 'What to quote' } })
  } else {
    const who = travelersText(lead)
    if (who) rows.push({ label: 'Travelers', value: who })
  }
  if (legs.check) rows.push({ label: 'Check', value: legs.check })
  if (lead.cabin_class) rows.push({ label: 'Cabin', value: CABIN[lead.cabin_class] ?? lead.cabin_class })
  // A cabin the client would also take ("otherwise premium economy"), beside the one asked for (intent_signals).
  if (said(signals.cabin_alternative)) rows.push({ label: 'Also OK', value: said(signals.cabin_alternative) })
  // A cabin priced to compare ("Can you also quote economy?") and cabins by traveller or leg in the client's words
  // ("1 business and 2 economy"): the agent confirms what the offer can include (the owner, 30 Nov 2026).
  if (said(signals.cabin_compare)) rows.push({ label: 'Compare', value: said(signals.cabin_compare) })
  if (said(signals.cabin_mix)) {
    rows.push({ label: 'Cabins', value: said(signals.cabin_mix), copy: { text: said(signals.cabin_mix), what: 'Cabins' } })
  }
  // The stops the client takes: direct only, or a limit said in the chat ("max 1 stop": #3932 said it to Skye,
  // the card showed nothing, and the agent asked again). Beside the trip, or on its own row without one.
  const stops =
    signals.nonstop_only === true ? 'direct only'
    : signals.max_stops === 1 ? 'max 1 stop'
    : signals.max_stops === 2 ? 'max 2 stops'
    : ''
  if (lead.trip_type) {
    rows.push({ label: 'Trip', value: (TRIP[lead.trip_type] ?? lead.trip_type) + (stops ? ` · ${stops}` : '') })
  } else if (stops) {
    rows.push({ label: 'Stops', value: stops[0].toUpperCase() + stops.slice(1) })
  }
  if (said(signals.airline_preference)) rows.push({ label: 'Airlines', value: said(signals.airline_preference) })
  if (said(signals.airline_avoid)) rows.push({ label: 'Not with', value: said(signals.airline_avoid) })
  if (said(signals.budget_hint)) rows.push({ label: 'Budget', value: said(signals.budget_hint) })
  if (said(signals.price_seen)) rows.push({ label: 'Price seen', value: said(signals.price_seen) })
  if (said(signals.must_haves)) rows.push({ label: 'Must have', value: said(signals.must_haves) })
  for (const n of notes.other) rows.push({ label: 'Note', value: n, copy: { text: n, what: 'Note' } })
  return rows
}

/** The route as the Trip card's big line; '' while it isn't known. */
export function routeLine(lead: Pick<Lead, 'origin_code' | 'destination_code'> | null | undefined): string {
  if (lead?.origin_code && lead?.destination_code) return `${lead.origin_code} → ${lead.destination_code}`
  return lead?.origin_code || lead?.destination_code || ''
}

/** The whole trip as plain lines: for the CRM's notes, an e-mail, a colleague. */
export function tripText(route: string, rows: Row[]): string {
  return [route, ...rows.map((r) => `${r.label}: ${r.value}`)].filter(Boolean).join('\n')
}

/** An agent has the chat (or had it): the assistant no longer asks the client to confirm the trip there. */
export function agentHasChat(c: Pick<Conversation, 'mode' | 'assigned_agent_id'> | null | undefined): boolean {
  return !!c && (c.mode === 'human' || !!c.assigned_agent_id)
}

/** What a lead still lacks before the assistant can call it Ready.
 *  `confirmed`: the conversation's confirmed_at, when the caller has it. `agentChat`: an agent has the chat, so the
 *  client's yes to the assistant never comes and is not listed (25 Nov: agents read it as what blocked the CRM). */
export function missingForReady(
  lead: Lead | null | undefined,
  confirmed?: boolean,
  opts: { agentChat?: boolean } = {}
): string[] {
  if (!lead) return []
  const out: string[] = []
  if (!lead.departure_date) out.push('a departure date')
  if (lead.trip_type !== 'one_way' && !lead.return_date) out.push('the return date')
  if (!lead.passengers) out.push('travelers')
  if (!opts.agentChat && !(confirmed ?? lead.tier === 'gold')) out.push('the client’s yes')
  return out
}

/** The conversation's YES, when its metadata is on hand; undefined otherwise. */
export function confirmedOf(c: Pick<Conversation, 'metadata'> | null | undefined): boolean | undefined {
  const meta = c?.metadata as Record<string, unknown> | undefined
  return meta ? Boolean(meta.confirmed_at) : undefined
}

export function joinAnd(items: string[]): string {
  if (items.length <= 1) return items[0] ?? ''
  return `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`
}

export interface Level {
  name: string
  why: string
  steps: number
  ready: boolean
  chip: string
}

/** The lead's level in words: what the chat collected and what the client
 *  confirmed (the server's leads_view.lead_level follows the same rule).
 *  `confirmed`: the conversation's confirmed_at; without it, the gold tier
 *  stands in for the YES (older payloads). */
export function levelOf(lead: Lead | null | undefined, confirmed?: boolean, opts: { agentChat?: boolean } = {}): Level {
  if (!lead || (!lead.origin_code && !lead.destination_code)) {
    return { name: 'Contact only', why: 'the form, no trip yet', steps: 1, ready: false, chip: 'Contact' }
  }
  if (confirmed ?? lead.tier === 'gold') {
    return { name: 'Ready to quote', why: 'the client confirmed the trip to the assistant', steps: 4, ready: true, chip: 'Ready' }
  }
  if (lead.departure_date) {
    // With an agent on the chat the assistant asks for no yes: the agent confirms the trip with the client.
    const why = opts.agentChat ? 'route and dates; the agent confirms the trip' : 'from the assistant: route and dates, no yes yet'
    return { name: 'Almost ready', why, steps: 3, ready: false, chip: 'Almost' }
  }
  return { name: 'Early interest', why: 'from the assistant: route only', steps: 2, ready: false, chip: 'Early' }
}

const PERSONA: Record<string, [string, string]> = {
  time_is_money: ['Values time', 'Wants to arrive rested and on schedule.'],
  experience_seeker: ['Wants an experience', 'The trip itself matters, not only the price.'],
  needs_based: ['Needs comfort', 'Comfort and care come first.'],
  value_driven: ['Looks for value', 'Wants a good deal for the money.'],
}
const OCCASION: Record<string, string> = {
  business: 'Work trip',
  celebration: 'Celebration',
  family: 'Family visit',
  medical: 'Medical trip',
  honeymoon: 'Honeymoon',
  vacation: 'Holiday',
}

/** The person, not the trip (airlines moved to the Trip card). A call back
 *  carries the number the client gave for it, which may not be the form's. */
export function aboutOf(
  signals: Record<string, unknown>,
  lead?: Pick<Lead, 'notes'> | null
): {
  persona: { label: string; why: string } | null
  rows: Row[]
} {
  const p = typeof signals.persona === 'string' ? PERSONA[signals.persona] : undefined
  const rows: Row[] = []
  if (typeof signals.occasion === 'string') {
    rows.push({ label: 'Occasion', value: OCCASION[signals.occasion] ?? signals.occasion })
  }
  if (said(signals.booking_for)) rows.push({ label: 'Booking for', value: said(signals.booking_for) })
  const callback = notesOf(lead).callback
  if (callback) rows.push({ label: 'Asks', value: `A call back on ${callback}`, copy: { text: callback, what: 'Number' } })
  else if (signals.callback_requested === true || callback === '') rows.push({ label: 'Asks', value: 'A call back' })
  // "call first, then WhatsApp" (#4002): the client's order, not only the newest way they named.
  const order = contactOrderOf(lead)
  if (order) rows.push({ label: 'Reach', value: order[0].toUpperCase() + order.slice(1) })
  if (said(signals.best_call_time)) rows.push({ label: 'Best time', value: said(signals.best_call_time) })
  return { persona: p ? { label: p[0], why: p[1] } : null, rows }
}

export function signalsOf(lead: Lead | null | undefined): Record<string, unknown> {
  const s = lead?.intent_signals
  return s && typeof s === 'object' && !Array.isArray(s) ? s : {}
}

// ── the summary, honestly ──────────────────────────────────────────────

/** The assistant writes the summary ONCE, at the client's 4th message, and
 *  never rewrites it (orchestrator: history is capped at 10 messages). */
export function noSummaryText(
  c: Conversation,
  owner: Owner,
  clientMessages: number
): string {
  const first = firstName(c.visitor_name)
  const rule = 'The assistant writes it once, at the client’s 4th message'
  if (owner === 'closed' && clientMessages < 4) return `No summary. The chat ended before ${first}’s 4th message.`
  if (owner === 'waiting' || owner === 'ai') {
    return clientMessages < 4
      ? `No summary yet. ${rule}. ${first} has sent ${clientMessages}.`
      : 'No summary for this chat.'
  }
  return `No summary. ${rule}, and ${first} came to a person before that.${c.tunnel === 'support' ? '' : ' The trip below is what it collected.'}`
}

export function summaryStamp(c: Conversation): string {
  return `Written once by the assistant, at ${firstName(c.visitor_name)}’s 4th message. It isn’t updated after that.`
}

export function tripNote(c: Conversation, owner: Owner): string {
  if (c.tunnel === 'support') return ''
  const first = firstName(c.visitor_name)
  if (owner === 'waiting') return `From the assistant. Ask ${first} for what’s missing once you take the chat.`
  if (owner === 'ai') return 'The assistant is still filling this in.'
  if (owner === 'closed') return `From the assistant. What ${first} said to a person in the chat isn’t added here.`
  const whose = owner === 'mine' ? 'yours' : c.assigned_agent_name ? `${firstName(c.assigned_agent_name)}’s` : 'an agent’s'
  return `From the assistant, before the chat was ${whose}. What ${first} ${owner === 'mine' ? 'tells you' : 'says'} in the chat isn’t added here.`
}

// ── the CRM ────────────────────────────────────────────────────────────

export type CrmState = 'in' | 'blocked' | 'missing' | 'ready' | 'none'

export interface CrmView {
  state: CrmState
  title: string
  text: string
  dot: string
  fg: string
}

/** Plain words for the quality gate's refusal codes (crm_push_gate_reason). */
const GATE: Record<string, string> = {
  email_invalid: 'the e-mail doesn’t look valid',
  test_email: 'it looks like a test e-mail',
  email_typo_domain: 'the e-mail domain looks misspelled',
  same_route: 'the departure and the destination are the same',
  low_score: 'the lead is too thin to send',
  past_date: 'the travel date is in the past',
  phone_format: 'the phone number doesn’t look valid',
  name_too_short: 'the name is too short',
  duplicate_contact: 'another chat with the same person was sent instead',
  // Until the CRM takes a lead with one contact (ADR-8a, CRM_SINGLE_CONTACT).
  email_missing: 'the CRM needs an e-mail too',
  no_contact: 'there’s no e-mail or phone',
}

// The fields a CRM 422 named (ADR-8d), as the panel calls them.
const CRM_FIELD: Record<string, string> = {
  'client.email': 'the e-mail',
  'client.phone': 'the phone',
  'client.name': 'the name',
  'client.first_name': 'the name',
  'client.last_name': 'the name',
}

/** Why the CRM didn't take a lead, in words. "crm_422:<fields>": the CRM itself refused these fields
 *  (ADR-8d) — the sweep stops asking again until the data changes. */
export function gateReasonText(code: string | null | undefined): string {
  if (!code) return ''
  if (code.startsWith('crm_422:')) {
    const fields = code.slice('crm_422:'.length).split(',').map((f) => f.trim()).filter((f) => f && f !== 'unknown')
    if (!fields.length) return 'the CRM rejected it without saying why'
    const named = [...new Set(fields.map((f) => CRM_FIELD[f] ?? f.replace(/[._]/g, ' ')))]
    return `the CRM rejected ${named.length > 1 ? `${named.slice(0, -1).join(', ')} and ${named[named.length - 1]}` : named[0]}`
  }
  return GATE[code] ?? code.replace(/_/g, ' ')
}

export function crmView(
  c: Conversation,
  lead: Lead | null | undefined,
  /** button: the "Create lead in CRM" button is on for this user. The CRM then takes one contact, and the lead
   *  is made with that button, under the chat. oneContact: the server's "Send to CRM" takes a phone OR an e-mail
   *  (CRM_SINGLE_CONTACT, said by GET …/crm-lead); without it, both. */
  opts: { canAct: boolean; ownerName: string | null; button?: boolean; oneContact?: boolean }
): CrmView {
  const first = firstName(c.visitor_name)
  if (!lead) {
    return { state: 'none', title: 'No lead yet', text: 'The assistant creates one once the client leaves a contact.', dot: 'bg-k-9c9c9c', fg: 'text-k-555555' }
  }
  if (lead.created_in_crm) {
    return {
      state: 'in',
      title: `In the CRM${lead.crm_lead_id ? ` · lead ${lead.crm_lead_id}` : ''}`,
      text: '',
      dot: 'bg-k-00a645',
      fg: 'text-k-0a6b35',
    }
  }
  if (c.tag === 'abandoned' || c.tag === 'no_engagement') {
    return {
      state: 'blocked',
      title: 'Not sent to the CRM',
      text:
        c.tag === 'no_engagement'
          ? `${first} left a contact but never wrote a message.`
          : `${first} went quiet before the chat was finished.`,
      dot: 'bg-k-9c9c9c',
      fg: 'text-k-555555',
    }
  }
  const phone = (lead.visitor_phone ?? c.visitor_phone ?? '').trim()
  const email = (lead.visitor_email ?? c.visitor_email ?? '').trim()
  if (opts.button) {
    if (!phone && !email) {
      return {
        state: 'missing',
        title: 'Not in the CRM yet',
        text: `The CRM needs a phone or an e-mail.${opts.canAct && !isFinished(c.status) ? ` Ask ${first} in the chat.` : ''}`,
        dot: 'bg-k-d97a00',
        fg: 'text-k-8a4b00',
      }
    }
    return {
      state: 'ready',
      title: 'Not in the CRM yet',
      text: opts.canAct
        ? 'Create it with “Create lead in CRM” under the chat: it goes to you, with the chat.'
        : `${opts.ownerName ? firstName(opts.ownerName) : 'The agent who has the chat'} can create it from the chat.`,
      dot: 'bg-kb-202020',
      fg: 'text-k-202020',
    }
  }
  const ask = opts.canAct && !isFinished(c.status) ? ` Ask ${first} in the chat.` : ''
  if (opts.oneContact) {
    // 25 Nov, chat 492c524b: an e-mail alone, a server that takes one contact, and no "Send to CRM" here.
    if (!phone && !email) {
      return { state: 'missing', title: 'Not in the CRM yet', text: `The CRM needs a phone or an e-mail.${ask}`, dot: 'bg-k-d97a00', fg: 'text-k-8a4b00' }
    }
  } else {
    const miss = [!phone && 'a phone number', !email && 'an e-mail'].filter(Boolean) as string[]
    if (miss.length) {
      return {
        state: 'missing',
        title: 'Not in the CRM yet',
        text: `The CRM needs a phone and an e-mail. Still missing: ${joinAnd(miss)}.${ask}`,
        dot: 'bg-k-d97a00',
        fg: 'text-k-8a4b00',
      }
    }
  }
  const gate = gateReasonText(lead.crm_push_gate_reason)
  const base = c.mode === 'ai' && !isFinished(c.status)
    ? `The assistant sends it when ${first} confirms the trip, or after the chat goes quiet if the lead qualifies.`
    : opts.canAct
      ? isFinished(c.status)
        ? `The chat closed without sending it. Send it now, or add ${first} in the CRM yourself and save the lead number here.`
        : `Closing the chat doesn’t send it. Send it now, or add ${first} in the CRM yourself and save the lead number here.`
      : `Closing the chat doesn’t send it. ${opts.ownerName ? `${firstName(opts.ownerName)} can send it from the chat.` : 'Whoever takes the chat can send it.'}`
  return {
    state: 'ready',
    title: 'Not in the CRM yet',
    text: gate ? `${base} Last try was refused: ${gate}.` : base,
    dot: 'bg-kb-202020',
    fg: 'text-k-202020',
  }
}

/** Under the chat, always in sight: that a lead exists ("Lead created") and,
 *  once it is sent, its number in the CRM. The chat said it there before the
 *  redesign ("Lead Created", "In CRM · {id}"); the redesign moved it into the
 *  details, which a narrower screen hides. Nothing when there is no lead. */
export function leadLine(
  lead: Lead | null | undefined,
  crm: CrmView,
  sending = false
): { head: string; tail: string; done: boolean } | null {
  if (!lead) return null
  if (crm.state === 'in') return { head: crm.title, tail: '', done: true }
  const tail = sending ? 'sending to the CRM…' : crm.title.charAt(0).toLowerCase() + crm.title.slice(1)
  return { head: 'Lead created', tail, done: false }
}

// ── the "Create lead in CRM" button (bbc-chatbot-api app/api/crm_lead.py) ─────

export interface CrmButtonView {
  /** Anything to draw under the chat. */
  show: boolean
  /** The lead the button made: "Open lead in CRM · #98765". */
  linkText: string | null
  url: string | null
  /** The CRM's warnings, in its own words (written for the agent). */
  notes: string[]
  canCreate: boolean
  /** Why not yet (no phone or e-mail). */
  reason: string | null
}

const NO_BUTTON: CrmButtonView = { show: false, linkText: null, url: null, notes: [], canCreate: false, reason: null }

/** Only an https address becomes a link: the CRM's url is data, and a javascript: one must never be clickable. */
export function safeCrmUrl(url: string | null | undefined): string | null {
  if (typeof url !== 'string' || !url) return null
  try {
    const u = new URL(url)
    return u.protocol === 'https:' ? u.toString() : null
  } catch {
    return null
  }
}

export function crmButtonView(s: CrmLeadStatus | null | undefined): CrmButtonView {
  if (!s || !s.enabled) return NO_BUTTON
  if (s.lead && s.lead.flight_request_id !== null && s.lead.flight_request_id !== undefined && s.lead.flight_request_id !== '') {
    const warnings = Array.isArray(s.lead.warnings) ? s.lead.warnings : []
    return {
      show: true,
      linkText: `Open lead in CRM · #${s.lead.flight_request_id}`,
      url: safeCrmUrl(s.lead.url),
      notes: warnings.map((w) => (w?.message || w?.code || '').trim()).filter(Boolean),
      canCreate: false,
      reason: null,
    }
  }
  if (s.can_create) return { ...NO_BUTTON, show: true, canCreate: true }
  if (s.reason) return { ...NO_BUTTON, show: true, reason: s.reason }
  return NO_BUTTON
}

/** The close dialog's sentence, by CRM state. */
export function closeSentence(c: Conversation, crm: CrmView, lead: Lead | null | undefined): string {
  const first = firstName(c.visitor_name)
  if (crm.state === 'in') return `It moves to Closed. ${first} is in the CRM.`
  if (crm.state === 'ready') return `${first} isn’t in the CRM, and closing the chat doesn’t send it.`
  if (crm.state === 'missing') {
    const phone = (lead?.visitor_phone ?? c.visitor_phone ?? '').trim()
    const email = (lead?.visitor_email ?? c.visitor_email ?? '').trim()
    const what = !phone && !email ? 'phone or e-mail' : !phone ? 'phone' : 'e-mail'
    return `${first} isn’t in the CRM: there’s no ${what} yet. Closing doesn’t send anything.`
  }
  return 'It moves to Closed.'
}

// ── where they came from ───────────────────────────────────────────────

export function deviceOf(ua: unknown): string {
  if (typeof ua !== 'string' || !ua) return ''
  if (/iPad|Tablet/i.test(ua)) return 'Tablet'
  if (/iPhone|Android|Mobile/i.test(ua)) return 'Phone'
  return 'Computer'
}

/** The site the client wrote from, by its address: the brand the agent answers for (the server keeps `site` for
 *  everyone for the same reason, app/security/pii.py). '' when the chat didn't say. */
export function siteName(meta: Record<string, unknown> | undefined): string {
  const raw = (meta ?? {}).site
  const site = typeof raw === 'string' ? raw.trim() : ''
  return site === 'bbc' ? 'buybusinessclass.com' : site === 'bct' ? 'businessclass-tickets.com' : site
}

/** Who opens "Where they came from" (the ad, the campaign, the Google search, the pages, the screen, the replay
 *  of the visit): not the agents (the owner, 25 Nov 2026: an agent can't open it) and not the supervisors (they
 *  never had it). Both see it locked. The server holds the same line: an agent's rows come without it
 *  (app/api/conversations.py), a supervisor's masked (app/security/pii.py). */
export function canSeeSources(role: string | undefined): boolean {
  return !!role && role !== 'sales' && role !== 'support' && role !== 'supervisor'
}

/** Why "Where they came from" is locked, in the panel's words for a restricted action. */
export const SOURCES_RESTRICTED = 'Not for your role: where the client came from is marketing data'

// ── the chat that opened by itself (bbc-chatbot-api app/services/proactive.py) ──

/** A word from one of the fixed tables below, for a key that came with the data: only the table's
 *  own keys count ("constructor" or "toString" would otherwise reach Object.prototype). */
function wordFor(table: Record<string, string>, key: string): string | undefined {
  return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined
}

/** Why the card opened the chat, in the words the agent reads. */
const OPENED_BY: Record<string, string> = {
  kayak: 'came from Kayak',
  // A Google or Bing ad, on a page about one destination (the widget's `ads` moment, 18 Nov).
  ads: 'came from a Google or Bing ad',
  // A Facebook or Instagram ad, read for a while (the widget's `social` moment, 25 Nov).
  social: 'came from a Facebook or Instagram ad',
  quote: 'pressed “Get free quote” and stopped',
  reader: 'read the page for a while',
  exit: 'was about to leave',
}

/** The card's moments that name where the client came from. */
const SOURCE_MOMENTS = new Set(['kayak', 'ads', 'social'])

/** "By itself: the client came from Kayak · 23:41" for a chat the card opened (no form); '' otherwise. A reader
 *  who doesn't see where clients came from (canSeeSources, `sources: false`) reads why the chat has no name for
 *  those moments without the source: "By itself: Skye’s card, no form · 23:41". */
export function openedByText(meta: Record<string, unknown> | undefined, now: Date, opts: { sources?: boolean } = {}): string {
  const m = (meta ?? {}) as Record<string, unknown>
  const trigger = typeof m.proactive_trigger === 'string' ? m.proactive_trigger : ''
  if (!trigger) return ''
  const at = typeof m.proactive_at === 'string' ? dayClock(m.proactive_at, now) : ''
  // The note beside the button did not open the chat by itself: the client tapped it, and got the chat
  // without the form (owner's decision, 16 Nov) — which is why no name, email or phone came first.
  if (trigger === 'note') return `No form: the client tapped the note beside the button${at ? ` · ${at}` : ''}`
  if (opts.sources === false && SOURCE_MOMENTS.has(trigger)) return `By itself: Skye’s card, no form${at ? ` · ${at}` : ''}`
  return `By itself: the client ${wordFor(OPENED_BY, trigger) ?? 'hesitated'}${at ? ` · ${at}` : ''}`
}

const CABIN_NAME: Record<string, string> = {
  economy: 'Economy',
  premium_economy: 'Premium Economy',
  business: 'Business',
  first: 'First',
}

/** "25 May", only for a day the calendar has. Not dayMonth: that one reads the CRM's date column,
 *  always a real day; this reads a JSON blob, where "2026-02-31" would roll over into "3 Mar". */
function shortDay(iso: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso)
  if (!m) return ''
  const [y, mo, d] = [Number(m[1]), Number(m[2]) - 1, Number(m[3])]
  const day = new Date(y, mo, d, 12)
  if (day.getFullYear() !== y || day.getMonth() !== mo || day.getDate() !== d) return ''
  return day.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })
}

/** What the client searched on the page, as the card showed it (metadata.proactive_trip, checked
 *  field by field on the server): "ATL → ICN · 25 May – 28 Jun · 4 adults · First". '' when none. */
export function pageTripText(meta: Record<string, unknown> | undefined): string {
  const raw = (meta ?? {}).proactive_trip
  if (!raw || typeof raw !== 'object') return ''
  const t = raw as Record<string, unknown>
  const s = (k: string) => (typeof t[k] === 'string' ? (t[k] as string).trim() : '')
  // A count of people: a whole number above zero, or none ("2.5 adults" and "-1 children" are no count).
  const n = (k: string) => {
    const v = t[k]
    return typeof v === 'number' && Number.isInteger(v) && v > 0 ? v : 0
  }
  const from = s('origin_code') || s('origin_name')
  const to = s('destination_code') || s('destination_name')
  const route = from && to ? `${from} → ${to}` : to ? `To ${to}` : from ? `From ${from}` : ''
  const dates = [shortDay(s('depart_date')), shortDay(s('return_date'))].filter(Boolean).join(' – ')
  const adults = n('adults')
  const kids = n('children')
  const babies = n('infants')
  const people = adults
    ? [
        `${adults} ${adults === 1 ? 'adult' : 'adults'}`,
        kids ? `${kids} ${kids === 1 ? 'child' : 'children'}` : '',
        babies ? `${babies} ${babies === 1 ? 'infant' : 'infants'}` : '',
      ].filter(Boolean).join(', ')
    : ''
  return [route, dates, people, wordFor(CABIN_NAME, s('cabin')) ?? ''].filter(Boolean).join(' · ')
}

// ── the route still needed (Codex on #3977, 30 Nov 2026) ──────────────
// #3977 left an e-mail 3 seconds in, was asked whether Amsterdam (the page's) was the destination and where from, and
// closed the window 55 seconds later. The card said nothing until a summary, written at the 4th message, that never
// came: the agent had an e-mail, no route, and only the page's Amsterdam. The card now says so at once, and offers the
// one e-mail to send in the time promised.

/** The page's destination as the client reads it ("Amsterdam"): its name, else its code. '' when none. */
function pageDestination(meta: Record<string, unknown> | undefined): { name: string; code: string } {
  const raw = (meta ?? {}).proactive_trip
  if (!raw || typeof raw !== 'object') return { name: '', code: '' }
  const t = raw as Record<string, unknown>
  const s = (k: string) => (typeof t[k] === 'string' ? (t[k] as string).trim() : '')
  return { name: s('destination_name') || s('destination_code'), code: s('destination_code').toUpperCase() }
}

/** What the card says at once, before any summary: the contact the chat holds, the side of the route still needed,
 *  and the page's destination the client hasn't said: "Email saved · Route needed · Amsterdam from page". '' on a
 *  support chat, and once the route is known. */
export function needsLine(
  c: Pick<Conversation, 'tunnel' | 'visitor_email' | 'visitor_phone' | 'metadata'>,
  lead: Pick<Lead, 'origin_code' | 'destination_code'> | null | undefined,
): string {
  if (c.tunnel === 'support') return ''
  const from = lead?.origin_code
  const to = lead?.destination_code
  if (from && to) return ''
  const email = !!c.visitor_email?.trim()
  const phone = !!c.visitor_phone?.trim()
  const contact = email && phone ? 'Email and phone saved'
    : email ? 'Email saved'
    : phone ? 'Phone saved'
    : phoneToCheck(c) ? 'Number to check saved'
    : 'No contact yet'
  const route = !from && !to ? 'Route needed' : !from ? 'Departure city needed' : 'Destination needed'
  const page = to ? '' : pageDestination(c.metadata).name
  return [contact, route, page ? `${page} from page` : ''].filter(Boolean).join(' · ')
}

export interface SuggestedEmail {
  subject: string
  body: string
  /** mailto: with the subject and the text filled in; '' when the address can't make one (masked, or odd). */
  href: string
}

/** The one e-mail the agent sends when the client left an e-mail and no route: a request answered in one line
 *  ("Boston, May 12–20"). The page's destination is offered, never taken as said: "If Amsterdam is your
 *  destination…". null without an e-mail, on a support chat, and once the route is known. */
export function suggestedEmail(
  c: Pick<Conversation, 'tunnel' | 'visitor_email' | 'metadata'>,
  lead: Pick<Lead, 'origin_code' | 'destination_code' | 'departure_date'> | null | undefined,
): SuggestedEmail | null {
  const address = c.visitor_email?.trim() ?? ''
  if (!address || c.tunnel === 'support') return null
  const from = lead?.origin_code ?? ''
  const to = lead?.destination_code ?? ''
  if (from && to) return null
  const page = pageDestination(c.metadata)
  const offered = !to && page.name ? page.name : ''
  // The lead's destination by the page's name when it is the same place ("Amsterdam", not "AMS").
  const toName = to && page.code === to.toUpperCase() && page.name ? page.name : to
  const dates = !lead?.departure_date
  const place = [
    ...(!from && !to && !offered ? ['your route'] : []),
    ...(!from && (to || offered) ? ['your departure city'] : []),
    ...(from && !to && !offered ? ['where you’d like to fly to'] : []),
  ]
  const asks = [...place, ...(dates ? [place.length ? 'approximate dates' : 'your approximate dates'] : [])]
  // An example the client could send as it is, never the destination itself ("Boston" to a Boston trip).
  const home = /boston/i.test(`${offered} ${toName}`) ? 'Chicago' : 'Boston'
  const example = [
    !from && !to && !offered ? `${home} to Rome` : !from ? home : !to && !offered ? 'Rome' : '',
    dates ? 'May 12–20' : '',
  ].filter(Boolean).join(', ')
  const reply = asks.length ? `just reply with ${joinAnd(asks)}, for example “${example}.”` : 'just reply to let me know.'
  const body = [
    `Hi, thanks for requesting fares${toName ? ` to ${toName}` : ''}.`,
    offered ? `If ${offered} is your destination, ${reply}` : `${reply[0].toUpperCase()}${reply.slice(1)}`,
    offered ? 'If it’s a different trip, send me the route and I’ll check that instead.' : '',
  ].filter(Boolean).join(' ')
  const subject = 'Your fare request'
  const href = /^[^\s@?&#*%]+@[^\s@?&#*%]+\.[^\s@?&#*%]+$/.test(address)
    ? `mailto:${address}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`
    : ''
  return { subject, body, href }
}

/** The replay of the visit that started the chat (metadata.posthog_session_id, an id the server
 *  checked) under `base`, the PostHog project's replay address (VITE_POSTHOG_REPLAY_URL, see
 *  .env.example). '' without an id, or without an https base. */
export function replayUrl(meta: Record<string, unknown> | undefined, base: string | undefined): string {
  const raw = (meta ?? {}).posthog_session_id
  const id = typeof raw === 'string' ? raw.trim() : ''
  if (!/^[0-9A-Za-z-]{16,64}$/.test(id) || !base) return ''
  let root: URL
  try {
    root = new URL(base.trim())
  } catch {
    return ''  // not an address: no link, as without one
  }
  if (root.protocol !== 'https:' || root.username || root.password || root.search || root.hash) return ''
  return `${root.origin}${root.pathname.endsWith('/') ? root.pathname : `${root.pathname}/`}${id}`
}

export function whereRows(meta: Record<string, unknown> | undefined, phoneCountry?: string | null): Row[] {
  const m = (meta ?? {}) as Record<string, unknown>
  const s = (k: string) => (typeof m[k] === 'string' ? (m[k] as string).trim() : '')
  const rows: Row[] = []
  const site = siteName(m)
  if (site) rows.push({ label: 'Site', value: site })
  const ads = s('gclid') ? 'Google Ads' : s('msclkid') ? 'Microsoft Ads' : s('fbclid') ? 'Facebook ad' : ''
  const src = [s('utm_source'), s('utm_medium')].filter(Boolean).join(' · ')
  if (ads || src) rows.push({ label: 'Source', value: [ads, src].filter(Boolean).join(' · ') })
  if (s('utm_campaign')) rows.push({ label: 'Campaign', value: s('utm_campaign') })
  if (s('utm_term')) rows.push({ label: 'Searched', value: `“${s('utm_term')}”` })
  const page = s('page_url').replace(/^https?:\/\/[^/]+/, '')
  if (s('page_url')) rows.push({ label: 'Page', value: page || '/' })
  if (s('referrer')) {
    let host = s('referrer')
    try {
      host = new URL(host).hostname
    } catch {
      /* not a URL: show what was stored */
    }
    rows.push({ label: 'From', value: host })
  }
  const device = deviceOf(m.user_agent)
  if (device) rows.push({ label: 'Device', value: device })
  if (phoneCountry) rows.push({ label: 'Phone from', value: phoneCountry })
  return rows
}

// ── the page's columns ─────────────────────────────────────────────────

/** "Wider chat" is a way to read ONE open chat: the list shrinks to a rail of
 *  faces and the thread gets the room. With no chat open there is nothing to
 *  widen, and the rail has no tabs, no search and no way back (its switch is
 *  in the open chat's header). A choice remembered from another day, on a tab
 *  with no chats, left the page with nothing to click and Closed out of reach
 *  (11 Nov 2026). So the rail holds only while a chat is open. */
export function showRail(wide: boolean, layout: 'wide' | 'medium' | 'narrow', selectedId: string | null): boolean {
  return wide && layout === 'wide' && !!selectedId
}

/** The list, the rail of faces and To read are three different columns. When
 *  one turns into another, the button that held the keyboard focus is taken
 *  off the page and the browser drops the focus to the page itself. A chat's
 *  row or face, and a tab, exist in the new column too: this names the one
 *  that holds the focus so it can be found again there. Anything else (the
 *  search box, a filter) has no twin in the other column: null. */
export function focusKey(el: { dataset?: { chatId?: string; tab?: string } } | null | undefined): string | null {
  const d = el?.dataset
  if (d?.chatId) return `chat:${d.chatId}`
  if (d?.tab) return `tab:${d.tab}`
  return null
}

/** The accumulated messages a reloaded base doesn't hold: the ones it holds leave, one that came after its snapshot
 *  stays (a client's message that landed while the reload was in flight; CodeRabbit #282, round 3). The same array
 *  back when nothing leaves. */
export function notInBase<T extends { id: string }>(accum: T[], base: readonly { id: string }[] | undefined): T[] {
  const inBase = new Set((base ?? []).map((m) => m.id))
  const kept = accum.filter((m) => !inBase.has(m.id))
  return kept.length === accum.length ? accum : kept
}

/** The request Ticketing / CS took down (the API's support_desk, metadata.support), as customer service gets it by
 *  e-mail: for the agent who takes the chat, so the client is not asked again. A supervisor's comes masked, as the
 *  contact does, and without copy buttons. Nothing for a chat that has none. */
const SUPPORT_KIND: Record<string, string> = {
  status: 'Ticket or booking status',
  change: 'Change to the booking',
  extras: 'Seats, meals, frequent flyer or upgrade',
  cancellation: 'Cancellation',
  refund: 'Refund',
  name_correction: 'Name correction',
  payment: 'Payment or charge',
  other: 'Other request',
}
const SUPPORT_FIELDS: ReadonlyArray<readonly [key: string, label: string, copy: boolean]> = [
  ['client_code', 'Reference', true],
  ['booking_email', 'Booking e-mail', true],
  ['booking_name', 'Booked as', true],
  ['name_on_ticket', 'Ticket says', true],
  ['correct_name', 'Passport says', true],
  ['change_wanted', 'Change', false],
  ['flight', 'Flight', false],
  ['details', 'Details', false],
  ['agent_name', 'Their agent', false],
  ['contact_pref', 'Reach them', false],
]
const SUPPORT_SAID: Record<string, string> = {
  faq_find_ref: 'where the reference is',
  faq_manage_online: "the airline's Manage booking",
  faq_check_in: 'check-in',
  faq_extras: 'seats and frequent flyer',
  faq_phone: 'our phone number',
}

export function supportRows(
  meta: Record<string, unknown> | undefined,
  now: Date,
  opts: { masked?: boolean } = {}
): Row[] {
  const state = meta?.support
  if (!state || typeof state !== 'object' || Array.isArray(state)) return []
  const s = state as Record<string, unknown>
  const f = (s.fields && typeof s.fields === 'object' ? s.fields : {}) as Record<string, unknown>
  const text = (v: unknown) => (typeof v === 'string' ? v.trim() : '')
  const rows: Row[] = []
  if (f.urgent === true) {
    rows.push({ label: 'Urgent', value: 'Flight within 3 days, cancelled, or at the airport', warn: true })
  }
  const kind = SUPPORT_KIND[text(f.type)]
  rows.push({ label: 'Request', value: kind || 'Not said yet', strong: !!kind })
  for (const [key, label, copy] of SUPPORT_FIELDS) {
    const v = text(f[key])
    if (!v) continue
    rows.push(copy && !opts.masked ? { label, value: v, copy: { text: v, what: label } } : { label, value: v })
  }
  if (f.no_code === true && !text(f.client_code)) {
    rows.push({ label: 'Reference', value: 'The client does not have it', warn: true })
  }
  if (f.no_contact === true) {
    rows.push({ label: 'Reach them', value: 'No e-mail or phone given: answer in the chat', warn: true })
  }
  const said = (Array.isArray(s.faq) ? s.faq : []).map((k) => SUPPORT_SAID[String(k)]).filter(Boolean)
  if (said.length) rows.push({ label: 'Skye told them', value: said.join(', ') })
  rows.push({ label: 'E-mail to CS', value: supportMailLine(s, now) })
  return rows
}

/** Whether the request went to customer service: sent and when, waiting for an agent here, or when it will go. */
function supportMailLine(s: Record<string, unknown>, now: Date): string {
  const sent = typeof s.emailed_at === 'string' ? dayClock(s.emailed_at, now) : ''
  if (sent) return `Sent ${sent}`
  if (!s.done) return 'Not yet: it goes when the chat ends'
  if (s.agent_online_at_done) return 'Not yet: it goes if nobody takes the chat in 5 minutes'
  return 'Not sent yet: it is tried again every minute'
}
