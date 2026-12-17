// What the Conversations screens say — pinned on the pure helpers in
// features/chats/view.ts. Runs with: node --experimental-strip-types --test tests/chat-view.test.ts

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import type { Conversation, Lead } from '../src/lib/types.ts'
import {
  aboutOf,
  contactOrderOf,
  closedNote,
  countdown,
  crmView,
  dayClock,
  deadlineLeft,
  firstName,
  focusKey,
  fullDate,
  initials,
  legsOf,
  levelOf,
  minutesLabel,
  missingForReady,
  agentHasChat,
  noSummaryText,
  notesOf,
  ownerOf,
  isFinished,
  presenceView,
  previewText,
  queueLine,
  routeLine,
  takenBlind,
  seconds,
  showRail,
  STALE_CLOSE_MIN,
  signalOf,
  supportRows,
  travelersText,
  tripRows,
  tripText,
  whereRows,
  notInBase,
} from '../src/features/chats/view.ts'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const read = (p: string) => readFileSync(join(root, p), 'utf-8')

const ME = 'me-1'
const NOW = Date.parse('2026-11-06T12:00:00Z')
const iso = (msAgo: number) => new Date(NOW - msAgo).toISOString()

function conv(over: Partial<Conversation> = {}): Conversation {
  return {
    id: 'c1', tunnel: 'sales', mode: 'human', status: 'active', visitor_name: 'Michael Turner',
    visitor_email: null, visitor_phone: null, assigned_agent_id: ME, message_count: 4, ai_cost_total: 0,
    created_at: iso(600_000), updated_at: iso(60_000), closed_at: null, metadata: {}, ...over,
  } as Conversation
}

function lead(over: Partial<Lead> = {}): Lead {
  return {
    id: 'L1', conversation_id: 'c1', trip_type: 'round_trip', cabin_class: 'business', passengers: 2,
    dates_flexibility: null, origin_code: 'JFK', destination_code: 'LHR', departure_date: '2026-11-16',
    return_date: '2026-11-23', route_display: 'New York → London', score: 60, tier: 'silver', status: 'new',
    intent_signals: {}, notes: '', created_at: iso(0), updated_at: iso(0), contacted_at: null, converted_at: null,
    created_in_crm: false, crm_lead_id: null, visitor_name: 'Michael Turner', visitor_email: 'm@x.com',
    visitor_phone: '+1 555 0110', ...over,
  } as Lead
}

test('names and numbers read like people write them', () => {
  assert.equal(initials('Michael Turner'), 'MT')
  assert.equal(initials('Ana'), 'AN')
  assert.equal(initials(null), '?')
  assert.equal(firstName('Sarah Collins'), 'Sarah')
  assert.equal(firstName(''), 'The client')
  assert.equal(countdown(70), '1:10')
  assert.equal(countdown(-4), '0:00')
  assert.equal(minutesLabel(0), 'just now')
  assert.equal(minutesLabel(32), '32 min')
  assert.equal(minutesLabel(65), '1 h 5 min')
  assert.equal(seconds(41), '41 s')
  assert.equal(seconds(null), '—')
})

test('presence says what the server derived, and nothing it did not', () => {
  assert.equal(presenceView('online', 5).label, 'On the site · chat open')
  assert.equal(presenceView('online', 5).state, 'here')
  assert.equal(presenceView('minimized', 60).label, 'On the site · chat closed')
  // Presence v2 (12 Nov 2026): on the site but nobody touched the page, and out of view.
  assert.equal(presenceView('idle', 720).label, 'On the site · inactive 12 min')
  assert.equal(presenceView('away', 240).label, 'In another tab or app · 4 min')
  assert.equal(presenceView('away', 20).label, 'In another tab or app')
  for (const s of ['minimized', 'idle', 'away']) {
    assert.equal(presenceView(s, 60).state, 'away', s)
    assert.equal(presenceView(s, 60).dot, 'bg-k-9c9c9c', s)
  }
  // A fresh "left" is usually a page change, not a client who is gone.
  assert.equal(presenceView('left', 30).label, 'Left just now')
  assert.equal(presenceView('left', 180).label, 'Left 3 min ago')
  assert.equal(presenceView('left', 180).state, 'left')
  assert.equal(presenceView('stale', 600).label, 'No signal for 10 min')
  assert.equal(presenceView(undefined, null).label, '', 'no signal at all: no claim')
})

test('the open chat reads the rule, and reads it again: silence is never pushed', () => {
  const detail = read('src/features/chats/detail.tsx')
  // Until the live answer comes: the derived state of the chat, not the raw stored value.
  assert.match(detail, /: \{ effective: conv\?\.client_presence \?\? null, ageSeconds: conv\?\.client_presence_age_seconds \?\? null \}/)
  assert.doesNotMatch(detail, /presenceFromMeta\(\(presenceData \?\? conv\?\.metadata/)
  // Read on every tab while the chat is open; no new polling (the polls stop while the
  // stream is open, PR-10): it is read again when the server says its answer changes.
  assert.match(detail, /refetchInterval: dormant \|\| sseLive \? false : \(activeTab === 'my_active' \? 2_000 : false\),\s*enabled: !!conv && !blindView && !isFinished\(conv\.status\),/)
  assert.match(detail, /typeof presenceData\?\.widget_presence_changes_in === 'number'/)
  // From the answer's own time (review on #251): a pause does not restart the wait,
  // a deadline already past reads at once.
  assert.match(detail, /const wait = Math\.max\(0, presenceAt \+ presenceNextS \* 1000 - Date\.now\(\)\)/)
  assert.match(detail, /const t = setTimeout\(\(\) => \{ void refetchPresence\(\) \}, wait\)/)
  assert.match(detail, /\}, \[presenceNextS, presenceAt, dormant, refetchPresence\]\)/)
  // Where nothing pushes (no stream), an answer with no change of its own ("left") is read
  // again in a minute: a client who comes back is seen (review on #251).
  assert.match(detail, /const presenceNextS = presenceChangesIn \?\? \(sseLive \? null : 60\)/)
  // Between two answers the minutes keep counting.
  assert.match(detail, /const since = presenceData && presenceAt \? Math\.max\(0, Math\.floor\(\(nowMs - presenceAt\) \/ 1000\)\) : 0/)
  // The countdown under "left" counts the same minutes as the server's sweep.
  assert.equal(STALE_CLOSE_MIN, 5)
})

test('whose chat: assigned is assigned, whatever the mode', () => {
  assert.equal(ownerOf(conv(), ME), 'mine')
  // A silent reservation (needs_agent, assigned to me) is mine to answer.
  assert.equal(ownerOf(conv({ status: 'needs_agent', mode: 'ai' }), ME), 'mine')
  assert.equal(ownerOf(conv({ assigned_agent_id: 'someone' }), ME), 'agent')
  assert.equal(ownerOf(conv({ assigned_agent_id: null, status: 'needs_agent', mode: 'ai' }), ME), 'waiting')
  assert.equal(ownerOf(conv({ assigned_agent_id: null, mode: 'ai' }), ME), 'ai')
  assert.equal(ownerOf(conv({ status: 'closed' }), ME), 'closed')
})

test('a completed chat is finished like a closed one; an open one never is (#4176, 3 Dec)', () => {
  // Confirmed, sent to the CRM, closed by itself: the Closed list shows it now, and nothing in it acts as if open.
  const completed = conv({ status: 'completed', assigned_agent_id: null, mode: 'ai', queued_at: iso(300_000) })
  assert.equal(isFinished('completed'), true)
  assert.equal(isFinished('closed'), true)
  assert.equal(ownerOf(completed, ME), 'closed', 'no Take: it is not waiting')
  assert.equal(takenBlind(completed, ME, 'sales'), false, 'read whole, like a closed chat')
  assert.equal(deadlineLeft(conv({ status: 'completed', mode: 'human', metadata: { agent_assigned_at: iso(20_000) } }), NOW, 90), null)
  // The other side: every open status stays open.
  for (const status of ['active', 'needs_agent', 'pending'] as const) assert.equal(isFinished(status), false)
  assert.equal(isFinished(undefined), false)
  assert.equal(ownerOf(conv({ assigned_agent_id: null, status: 'needs_agent', mode: 'ai' }), ME), 'waiting')
})

test('the countdown after Take is the server deadline, and stops at the first reply', () => {
  const taken = conv({ metadata: { agent_assigned_at: iso(20_000) }, last_agent_message_at: null })
  assert.equal(deadlineLeft(taken, NOW, 90), 70)
  assert.equal(deadlineLeft(taken, NOW, 120), 100)
  // Past zero, "0:00" until the 15-second sweep acts.
  assert.equal(deadlineLeft(conv({ metadata: { agent_assigned_at: iso(200_000) } }), NOW, 90), 0)
  // Answered after the take: no countdown.
  assert.equal(deadlineLeft(conv({ metadata: { agent_assigned_at: iso(60_000) }, last_agent_message_at: iso(30_000) }), NOW, 90), null)
  // An answer from BEFORE the take does not count.
  assert.equal(deadlineLeft(conv({ metadata: { agent_assigned_at: iso(20_000) }, last_agent_message_at: iso(600_000) }), NOW, 90), 70)
})

test('row signals: just taken, no reply (red from 5 min), your turn, closed', () => {
  const justTaken = conv({ metadata: { agent_assigned_at: iso(20_000) }, last_user_message_at: iso(25_000) })
  assert.equal(signalOf(justTaken, 'mine', NOW, 90)?.text, 'Just taken · reply within 1:10')
  const red = conv({ last_user_message_at: iso(32 * 60_000), last_agent_message_at: iso(40 * 60_000) })
  assert.deepEqual(signalOf(red, 'mine', NOW, 90), { text: 'No reply 32 min', urgency: 0, clock: true })
  const amber = conv({ last_user_message_at: iso(60_000), last_agent_message_at: iso(120_000) })
  assert.equal(signalOf(amber, 'mine', NOW, 90)?.text, 'Your turn · 1 min')
  // Someone else's chat: only red is the viewer's business.
  assert.equal(signalOf(amber, 'agent', NOW, 90), null)
  const answered = conv({ last_user_message_at: iso(120_000), last_agent_message_at: iso(60_000) })
  assert.equal(signalOf(answered, 'mine', NOW, 90), null)
  assert.match(signalOf(conv({ status: 'closed', closed_at: iso(60_000) }), 'closed', NOW, 90)!.text, /^Closed /)
})

test('the lead level in words', () => {
  assert.equal(levelOf(lead({ tier: 'gold' })).name, 'Ready to quote')
  assert.equal(levelOf(lead({ tier: 'silver' })).name, 'Almost ready')
  assert.equal(levelOf(lead({ tier: 'bronze', departure_date: null })).name, 'Early interest')
  assert.equal(levelOf(lead({ origin_code: null, destination_code: null })).name, 'Contact only')
  assert.equal(levelOf(null).name, 'Contact only')
  assert.deepEqual(missingForReady(lead({ return_date: null, tier: 'silver' })), ['the return date', 'the client’s yes'])
  assert.deepEqual(missingForReady(lead({ trip_type: 'one_way', return_date: null, tier: 'gold' })), [])
})

test('with an agent on the chat, the client’s yes is not something to wait for (25 Nov)', () => {
  // The assistant asks for the yes only while it has the chat; an agent read the line as what kept the lead out of
  // the CRM. The real gaps stay listed.
  assert.equal(agentHasChat(conv({ mode: 'human' })), true)
  assert.equal(agentHasChat(conv({ mode: 'ai', assigned_agent_id: 'u-1' })), true)
  assert.equal(agentHasChat(conv({ mode: 'ai', assigned_agent_id: null })), false)
  assert.equal(agentHasChat(conv({ mode: 'waiting_for_agent', assigned_agent_id: null })), false)
  assert.equal(agentHasChat(null), false)
  const almost = lead({ trip_type: 'one_way', return_date: null, tier: 'silver' })
  assert.deepEqual(missingForReady(almost, false, { agentChat: true }), [])
  assert.deepEqual(missingForReady(lead({ return_date: null, tier: 'silver' }), false, { agentChat: true }), ['the return date'])
  // The assistant's chat still waits for it (the message that does not take the new branch).
  assert.deepEqual(missingForReady(almost, false), ['the client’s yes'])
  assert.deepEqual(missingForReady(almost, false, { agentChat: false }), ['the client’s yes'])
  const level = levelOf(almost, false, { agentChat: true })
  assert.equal(level.name, 'Almost ready')
  assert.equal(level.why, 'route and dates; the agent confirms the trip')
  assert.equal(levelOf(almost, false).why, 'from the assistant: route and dates, no yes yet')
  // A yes the client did give still makes it Ready, an agent there or not.
  assert.equal(levelOf(almost, true, { agentChat: true }).name, 'Ready to quote')
})

test('the CRM card never claims what the server does not know', () => {
  const c = conv({ visitor_phone: '+1 555', visitor_email: 'm@x.com' })
  assert.equal(crmView(c, lead({ created_in_crm: true, crm_lead_id: '208131' }), { canAct: true, ownerName: null }).title, 'In the CRM · lead 208131')
  const blocked = crmView(conv({ tag: 'abandoned' }), lead(), { canAct: true, ownerName: null })
  assert.equal(blocked.state, 'blocked')
  const missing = crmView(conv(), lead({ visitor_phone: null, visitor_email: null }), { canAct: true, ownerName: null })
  assert.equal(missing.state, 'missing')
  assert.match(missing.text, /Still missing: a phone number and an e-mail\. Ask Michael in the chat\./)
  const ready = crmView(c, lead(), { canAct: true, ownerName: null })
  assert.equal(ready.state, 'ready')
  assert.match(ready.text, /Closing the chat doesn’t send it\. Send it now/)
  const theirs = crmView(c, lead(), { canAct: false, ownerName: 'Rohan Mehta' })
  assert.match(theirs.text, /Rohan can send it from the chat\./)
  const ai = crmView(conv({ mode: 'ai', visitor_phone: '+1', visitor_email: 'm@x.com' }), lead(), { canAct: true, ownerName: null })
  assert.match(ai.text, /^The assistant sends it when Michael confirms/)
  const refused = crmView(c, lead({ crm_push_gate_reason: 'email_typo_domain' }), { canAct: true, ownerName: null })
  assert.match(refused.text, /Last try was refused: the e-mail domain looks misspelled\./)
})

test('Send to CRM asks for the contacts the server asks for (one is enough with CRM_SINGLE_CONTACT, 25 Nov)', () => {
  // Chat 492c524b: an e-mail only, a server that takes it, and no Send to CRM under the chat.
  const emailOnly = conv({ visitor_phone: null, visitor_email: 'm@x.com' })
  const onlyEmail = lead({ visitor_phone: null, visitor_email: 'm@x.com' })
  const one = crmView(emailOnly, onlyEmail, { canAct: true, ownerName: null, oneContact: true })
  assert.equal(one.state, 'ready')
  assert.match(one.text, /Send it now/)
  const phoneOnly = crmView(conv({ visitor_email: null, visitor_phone: '+1 555' }), lead({ visitor_email: null, visitor_phone: '+1 555' }), { canAct: true, ownerName: null, oneContact: true })
  assert.equal(phoneOnly.state, 'ready')
  const none = crmView(conv({ visitor_phone: null, visitor_email: null }), lead({ visitor_phone: null, visitor_email: null }), { canAct: true, ownerName: null, oneContact: true })
  assert.equal(none.state, 'missing')
  assert.equal(none.text, 'The CRM needs a phone or an e-mail. Ask Michael in the chat.')
  // A server that still wants both (the answer without one_contact, or false): as before.
  const both = crmView(emailOnly, onlyEmail, { canAct: true, ownerName: null })
  assert.equal(both.state, 'missing')
  assert.match(both.text, /The CRM needs a phone and an e-mail\. Still missing: a phone number\./)
  assert.equal(crmView(emailOnly, onlyEmail, { canAct: true, ownerName: null, oneContact: false }).state, 'missing')
  // Closed: nobody to ask.
  const closed = crmView(conv({ status: 'closed', visitor_phone: null, visitor_email: null }), lead({ visitor_phone: null, visitor_email: null }), { canAct: true, ownerName: null, oneContact: true })
  assert.equal(closed.text, 'The CRM needs a phone or an e-mail.')
})

test('the summary is written once, at the 4th client message — the empty state says so', () => {
  assert.match(noSummaryText(conv(), 'mine', 2), /came to a person before that\. The trip below is what it collected\./)
  assert.equal(noSummaryText(conv(), 'waiting', 2), 'No summary yet. The assistant writes it once, at the client’s 4th message. Michael has sent 2.')
  assert.equal(noSummaryText(conv(), 'closed', 3), 'No summary. The chat ended before Michael’s 4th message.')
})

test('where they came from: site, ads, campaign words, page, device', () => {
  const rows = whereRows({
    site: 'bbc', gclid: 'x', utm_source: 'google', utm_medium: 'cpc', utm_term: 'business class london',
    page_url: 'https://buybusinessclass.com/business-class-flights/london', referrer: 'https://www.google.com/',
    user_agent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)',
  }, 'United States')
  assert.deepEqual(rows.map((r) => [r.label, r.value]), [
    ['Site', 'buybusinessclass.com'],
    ['Source', 'Google Ads · google · cpc'],
    ['Searched', '“business class london”'],
    ['Page', '/business-class-flights/london'],
    ['From', 'www.google.com'],
    ['Device', 'Phone'],
    ['Phone from', 'United States'],
  ])
  assert.deepEqual(whereRows(undefined), [])
})

test('list previews say who spoke', () => {
  assert.equal(previewText(conv({ last_message: { role: 'ai', content: 'Which dates?', created_at: iso(0) } })), 'AI: Which dates?')
  assert.equal(previewText(conv({ assigned_agent_name: 'Rohan Mehta', last_message: { role: 'agent', content: 'Hi', created_at: iso(0) } })), 'Rohan: Hi')
  assert.equal(previewText(conv({ last_message: { role: 'user', content: 'Thanks.', created_at: iso(0) } })), 'Thanks.')
  assert.equal(previewText(conv({ last_message: null })), '')
})

// ── a waiting chat is taken blind (owner, Nov 2026) ─────────────────

test('a waiting row says whether they asked for a person and how much they wrote — nothing else', () => {
  assert.equal(queueLine({ status: 'needs_agent', message_count: 6 }), 'Asked for a person')
  assert.equal(queueLine({ status: 'active', message_count: 1 }), '1 message')
  assert.equal(queueLine({ status: 'active', message_count: 4 }), '4 messages')
})

test('the waiting line never names the cities, shows no words, and opens nothing before Take', () => {
  const src = read('src/features/chats/components/queue-section.tsx')
  for (const leak of ['routeText', 'route', 'previewText', 'last_message', 'onOpen']) {
    assert.ok(!new RegExp(`\\b${leak}\\b`).test(src.replace(/\/\*[\s\S]*?\*\//g, '')), `queue-section must not use ${leak}`)
  }
  assert.match(src, /queueLine\(conv\)/)
  // Both layouts take from the line directly: the rail has its own Take.
  assert.equal(src.match(/onClick=\{\(\) => claim\(conv\)\}/g)?.length, 2)
  const page = read('src/features/chats/index.tsx')
  assert.ok(!/<QueueSection[^>]*onOpen/.test(page), 'the page must not wire a preview into the line')
})

test('blind take: the same rule as the server, for agents only', () => {
  const waiting = conv({ assigned_agent_id: null, status: 'needs_agent', mode: 'ai', queued_at: iso(60_000) })
  for (const role of ['sales', 'support']) assert.equal(takenBlind(waiting, ME, role), true)
  for (const role of ['owner', 'admin', 'dev', 'qa', 'supervisor', 'project_manager']) assert.equal(takenBlind(waiting, ME, role), false)
  // Released back into the line: mode "ai", but queued — still waiting for a person.
  assert.equal(takenBlind(conv({ assigned_agent_id: null, status: 'active', mode: 'ai', queued_at: iso(60_000) }), ME, 'sales'), true)
  assert.equal(takenBlind(conv({ assigned_agent_id: null, status: 'active', mode: 'human', queued_at: null }), ME, 'sales'), true)
  // Not blind: mine, someone else's, closed, the AI's with nobody waiting, or a chat I was talking in.
  assert.equal(takenBlind(conv({ assigned_agent_id: ME, status: 'needs_agent' }), ME, 'sales'), false)
  assert.equal(takenBlind(conv({ assigned_agent_id: 'other' }), ME, 'sales'), false)
  assert.equal(takenBlind(conv({ assigned_agent_id: null, status: 'closed', queued_at: iso(60_000) }), ME, 'sales'), false)
  assert.equal(takenBlind(conv({ assigned_agent_id: null, status: 'active', mode: 'ai', queued_at: null }), ME, 'sales'), false)
  assert.equal(takenBlind(conv({ assigned_agent_id: null, status: 'needs_agent', metadata: { engaged_agent_id: ME } }), ME, 'sales'), false)
})

test('an agent who lands on a waiting chat sees who and how long, not the chat', () => {
  const src = read('src/features/chats/detail.tsx')
  assert.match(src, /const blindView = !!conv && takenBlind\(conv, me\?\.accountNo, role\)/)
  // The gate returns before the thread and the details are built.
  const gate = src.indexOf('if (blindView) {')
  assert.ok(gate > 0 && gate < src.indexOf('const details = ('), 'the gate comes before the details')
  assert.ok(gate < src.indexOf("aria-label='Messages'"), 'the gate comes before the thread')
  // Nothing about it is polled or streamed for them: messages, presence,
  // typing, and v2's trip card (/details — route, dates, travelers).
  // Presence is read on every tab since 12 Nov 2026, never for a blind view.
  assert.equal(src.match(/enabled: !!conv && !blindView && activeTab === 'my_active'/g)?.length, 3)
  assert.match(src, /queryKey: \['presence', conversationId\],[\s\S]{0,600}enabled: !!conv && !blindView && !isFinished\(conv\.status\),/)
  assert.match(src, /queryFn: \(\) => getConversationDetails\(conversationId\),\n(\s*\/\/.*\n)*\s*enabled: !!conv && !blindView/)
  assert.match(src, /usingMock \|\| blindView\) return/)
})

// ── the Trip card: what the old panel showed, plus the answers it kept ──

test('dates carry the year; the route is the codes', () => {
  assert.equal(fullDate('2026-11-25'), '25 Nov 2026')
  assert.equal(fullDate('2027-01-04T00:00:00Z'), '4 Jan 2027')
  assert.equal(fullDate(null), '')
  assert.equal(fullDate('not a date'), '')
  assert.equal(routeLine(lead()), 'JFK → LHR')
  assert.equal(routeLine(lead({ destination_code: null })), 'JFK')
  assert.equal(routeLine(null), '')
})

test('travelers: the total, and the split the CRM gets when children fly', () => {
  assert.equal(travelersText({ passengers: 1 }), '1 traveler')
  assert.equal(travelersText({ passengers: 2, children_count: 0, infant_count: 0 }), '2 travelers')
  assert.equal(travelersText({ passengers: 3, children_count: 1 }), '3 travelers · 2 adults, 1 child')
  assert.equal(travelersText({ passengers: 4, children_count: 2, infant_count: 1 }), '4 travelers · 1 adult, 2 children, 1 infant')
  assert.equal(travelersText({ passengers: null }), '')
})

test('the notes split the way the pipeline writes them', () => {
  const n = notesOf(lead({
    notes: 'CLIENT ASKED TO BE CALLED — +1 555 0142\nItinerary: JFK → LHR → CDG → JFK\nChat: Type=value_driven | Budget~$6000\nPrefers an aisle seat',
  }))
  assert.deepEqual(n, { itinerary: 'JFK → LHR → CDG → JFK', callback: '+1 555 0142', other: ['Prefers an aisle seat'] })
  assert.equal(notesOf(lead({ notes: 'CLIENT ASKED TO BE CALLED — number not captured' })).callback, '')
  assert.deepEqual(notesOf(lead({ notes: 'Chat: Dates=flexible' })), { itinerary: '', callback: null, other: [] })
  assert.deepEqual(notesOf(null), { itinerary: '', callback: null, other: [] })
})

test('trip rows: premium economy by its name, and a cabin the client would also take beside it', () => {
  const rows = tripRows(lead({ cabin_class: 'premium_economy' }), { cabin_alternative: 'Business' })
  const pairs = rows.map((r) => [r.label, r.value])
  assert.deepEqual(pairs.filter(([l]) => l === 'Cabin' || l === 'Also OK'), [['Cabin', 'Premium Economy'], ['Also OK', 'Business']])
  // Nothing said, nothing shown.
  assert.equal(tripRows(lead(), {}).some((r) => r.label === 'Also OK'), false)
})

test('trip rows: a limit on stops sits beside the trip, or on its own row without one (#3932)', () => {
  const row = (over: Partial<Lead>, signals: Record<string, unknown>) =>
    tripRows(lead(over), signals).filter((r) => r.label === 'Trip' || r.label === 'Stops').map((r) => [r.label, r.value])
  assert.deepEqual(row({}, { max_stops: 1 }), [['Trip', 'Round trip · max 1 stop']])
  assert.deepEqual(row({}, { max_stops: 2 }), [['Trip', 'Round trip · max 2 stops']])
  assert.deepEqual(row({}, { max_stops: 1, nonstop_only: true }), [['Trip', 'Round trip · direct only']])
  assert.deepEqual(row({ trip_type: null as unknown as Lead['trip_type'] }, { max_stops: 1 }), [['Stops', 'Max 1 stop']])
  // Rule 5: no stops said, the trip alone.
  assert.deepEqual(row({}, {}), [['Trip', 'Round trip']])
  assert.deepEqual(row({ trip_type: null as unknown as Lead['trip_type'] }, { max_stops: 3 }), [])
})

test('trip rows: a window said by the client shows its two ends, never Out and Back (#3932)', () => {
  const dates = (over: Partial<Lead>, signals: Record<string, unknown>) =>
    tripRows(lead(over), signals)
      .filter((r) => ['Out', 'Back', 'When', 'Window', 'Stay', 'Dates'].includes(r.label))
      .map((r) => [r.label, r.value])
  assert.deepEqual(dates({ dates_flexibility: 'window' }, { date_flexible: true, stay_length: '2-3 weeks' }), [
    ['Window', '16 Nov 2026 – 23 Nov 2026'],
    ['Stay', '2-3 weeks'],
  ])
  assert.deepEqual(dates({}, { dates_window: true }), [['Window', '16 Nov 2026 – 23 Nov 2026']])
  const copy = tripRows(lead({ dates_flexibility: 'window' }), {}).find((r) => r.label === 'Window')?.copy
  assert.deepEqual(copy, { text: '16 Nov 2026 – 23 Nov 2026', what: 'Travel window' })
  // Rule 5: flexible dates alone stay the trip's own two dates; a stay said shows beside them.
  assert.deepEqual(dates({}, { date_flexible: true, stay_length: '10 nights' }), [
    ['Out', '16 Nov 2026'],
    ['Back', '23 Nov 2026'],
    ['Stay', '10 nights'],
    ['Dates', 'Flexible'],
  ])
  // A window needs both ends: one date alone is the departure, and the dates flexible.
  assert.deepEqual(dates({ dates_flexibility: 'window', return_date: null }, {}), [
    ['Out', '16 Nov 2026'],
    ['Dates', 'Flexible'],
  ])
  // The window replaced by exact dates ("The dates are fixed: depart … return …"): the API writes both of its marks
  // in one write (dates_flexibility 'exact', intent_signals.dates_window false; CodeRabbit #301), and the card shows
  // the trip's Out, Back and Fixed. Without a word of fixed, the column is unknown (NULL) and the client's own
  // answer, if any, decides.
  assert.deepEqual(dates({ dates_flexibility: 'exact' }, { date_flexible: false, dates_window: false }), [
    ['Out', '16 Nov 2026'],
    ['Back', '23 Nov 2026'],
    ['Dates', 'Fixed'],
  ])
  assert.deepEqual(dates({ dates_flexibility: null }, { date_flexible: true, dates_window: false }), [
    ['Out', '16 Nov 2026'],
    ['Back', '23 Nov 2026'],
    ['Dates', 'Flexible'],
  ])
})

test('trip rows: a rough time until there are dates, an area until there is a city, a destination left open', () => {
  const rows = (over: Partial<Lead>, signals: Record<string, unknown>) =>
    tripRows(lead(over), signals)
      .filter((r) => ['When', 'Area', 'Destination', 'Out', 'Back'].includes(r.label))
      .map((r) => [r.label, r.value])
  const open = { departure_date: null, return_date: null, destination_code: null } as Partial<Lead>
  assert.deepEqual(rows(open, { travel_when: '2027', destination_area: 'Japan', destination_open: true }), [
    ['When', '2027'],
    ['Area', 'Japan · no city yet'],
    ['Destination', 'Open to ideas'],
  ])
  // Rule 5: the dates and the city say more, and the rough words go.
  assert.deepEqual(rows({}, { travel_when: '2027', destination_area: 'Japan', destination_open: true }), [
    ['Out', '16 Nov 2026'],
    ['Back', '23 Nov 2026'],
  ])
  assert.deepEqual(rows(open, {}), [])
})

test('trip rows: the itinerary first, dates to copy, flexible only when the client said so', () => {
  const rows = tripRows(
    lead({
      trip_type: 'multi_city', passengers: 3, children_count: 1, dates_flexibility: 'unknown',
      notes: 'Itinerary: JFK → LHR → CDG → JFK\nChat: Budget~$6000',
    }),
    { nonstop_only: true, airline_preference: 'Qatar', airline_avoid: 'Spirit', budget_hint: '$6000', price_seen: '$4800', must_haves: 'lie-flat seat' }
  )
  assert.deepEqual(rows.map((r) => [r.label, r.value]), [
    ['Itinerary', 'JFK → LHR → CDG → JFK'],
    ['Out', '16 Nov 2026'],
    ['Back', '23 Nov 2026'],
    ['Travelers', '3 travelers · 2 adults, 1 child'],
    ['Cabin', 'Business'],
    ['Trip', 'Multi-city · direct only'],
    ['Airlines', 'Qatar'],
    ['Not with', 'Spirit'],
    ['Budget', '$6000'],
    ['Price seen', '$4800'],
    ['Must have', 'lie-flat seat'],
  ])
  assert.deepEqual(rows.filter((r) => r.copy).map((r) => r.copy), [
    { text: 'JFK → LHR → CDG → JFK', what: 'Itinerary' },
    { text: '16 Nov 2026', what: 'Departure date' },
    { text: '23 Nov 2026', what: 'Return date' },
  ])
  // The client's own answer decides; without one, the lead's dates_flexibility
  // (v2 PR-7; flexible_dates, true on every lead, went with migration 050).
  const label = (sig: Record<string, unknown>, over: Partial<Lead> = {}) =>
    tripRows(lead({ dates_flexibility: 'unknown', ...over }), sig).find((r) => r.label === 'Dates')?.value
  assert.equal(label({}), undefined)
  assert.equal(label({}, { dates_flexibility: null }), undefined)
  assert.equal(label({ date_flexible: true }), 'Flexible')
  assert.equal(label({ date_flexible: false }), 'Fixed')
  assert.equal(label({}, { dates_flexibility: 'exact' }), 'Fixed')
  assert.equal(label({}, { dates_flexibility: 'flexible' }), 'Flexible')
  // A window with both ends is its own row ("Window", #3932); with one date it is still flexible dates.
  assert.equal(label({}, { dates_flexibility: 'window' }), undefined)
  assert.equal(label({}, { dates_flexibility: 'window', return_date: null }), 'Flexible')
  assert.equal(label({ date_flexible: false }, { dates_flexibility: 'flexible' }), 'Fixed', 'the client’s own answer wins')
  // How far they move, said after the dates question (30 Nov 2026), beside Flexible; dates kept after all are Fixed.
  assert.equal(label({ date_flexible: true, dates_flex: 'departure fixed, return can move' }),
    'Flexible · departure fixed, return can move')
  assert.equal(label({ date_flexible: false, dates_flex: 'a day or two either side' }), 'Fixed')
  assert.equal(label({ date_flexible: true, dates_flex: '  ' }), 'Flexible')
  assert.equal(tripRows(lead({ trip_type: 'one_way', return_date: null }), {})[0].label, 'When')
  assert.deepEqual(tripRows(null, {}), [])
})

test('copy the trip: the route, then every row as label and value', () => {
  const rows = tripRows(lead({ notes: '', dates_flexibility: 'unknown' }), {})
  assert.equal(
    tripText(routeLine(lead()), rows),
    'JFK → LHR\nOut: 16 Nov 2026\nBack: 23 Nov 2026\nTravelers: 2 travelers\nCabin: Business\nTrip: Round trip'
  )
  assert.equal(tripText('', []), '')
})

test('about the client: the call back carries its number; airlines live on the trip now', () => {
  const withNumber = aboutOf({ callback_requested: true, airline_preference: 'Qatar', booking_for: 'parents', best_call_time: 'after 6 pm' }, lead({ notes: 'CLIENT ASKED TO BE CALLED — +1 555 0142' }))
  assert.deepEqual(withNumber.rows.map((r) => [r.label, r.value]), [
    ['Booking for', 'parents'],
    ['Asks', 'A call back on +1 555 0142'],
    ['Best time', 'after 6 pm'],
  ])
  assert.deepEqual(withNumber.rows[1].copy, { text: '+1 555 0142', what: 'Number' })
  assert.deepEqual(aboutOf({ callback_requested: true }).rows, [{ label: 'Asks', value: 'A call back' }])
  assert.deepEqual(aboutOf({}, lead({ notes: 'CLIENT ASKED TO BE CALLED — number not captured' })).rows, [{ label: 'Asks', value: 'A call back' }])
  assert.deepEqual(aboutOf({}).rows, [])
})

// ── the page's columns ─────────────────────────────────────────────────

test('the rail of faces is the wider view of an open chat: with none open, the whole list shows', () => {
  assert.equal(showRail(true, 'wide', 'c1'), true)
  // The trap of 11 Nov 2026: "Wider chat" remembered from another day and no
  // open chats. The rail has no tabs and no search, and its switch sits in
  // the open chat's header — so Closed and To read were out of reach.
  assert.equal(showRail(true, 'wide', null), false)
  assert.equal(showRail(true, 'wide', ''), false) // ?highlight= with no id
  // Not chosen, or no room for three columns: never a rail.
  assert.equal(showRail(false, 'wide', 'c1'), false)
  assert.equal(showRail(true, 'medium', 'c1'), false)
  assert.equal(showRail(true, 'narrow', 'c1'), false)
  // The page asks the rule; it does not decide on its own again.
  const page = read('src/features/chats/index.tsx')
  assert.match(page, /const rail = showRail\(wide, layout, selectedId\)/)
  assert.ok(!/const rail = wide && layout === 'wide'/.test(page))
  // The way back stays where it was: in the open chat's header.
  assert.match(read('src/features/chats/detail.tsx'), /layout === 'wide' && onToggleWide &&/)
})

test('the keyboard focus follows the same chat, or the same tab, when the column turns into another', () => {
  // The list, the rail of faces and To read are different columns: the focused
  // button is removed when one becomes another, and the browser drops focus to
  // the page. (No DOM in these tests: the rule is tested here, the wiring is
  // pinned on the source; the behaviour was checked in a browser with the
  // keyboard: a pick, a resize across the wide layout and a tab, both ways.)

  // What can be found again in the other column: a chat's row or face, a tab.
  assert.equal(focusKey({ dataset: { chatId: 'c1' } }), 'chat:c1')
  assert.equal(focusKey({ dataset: { tab: 'to_read' } }), 'tab:to_read')
  // A chat and a tab never answer to each other's name.
  assert.notEqual(focusKey({ dataset: { chatId: 'to_read' } }), focusKey({ dataset: { tab: 'to_read' } }))
  // Anything else has no twin there: the search box, a filter, the page, nothing.
  assert.equal(focusKey({ dataset: {} }), null)
  assert.equal(focusKey({ dataset: { chatId: '' } }), null)
  assert.equal(focusKey({}), null)
  assert.equal(focusKey(null), null)
  assert.equal(focusKey(undefined), null)

  const page = read('src/features/chats/index.tsx')
  // Every row and every face names its chat, every tab names itself.
  assert.equal(page.match(/data-chat-id=\{conv\.id\}/g)?.length, 2)
  assert.equal(page.match(/data-tab=\{t\.key\}/g)?.length, 1)
  // The tabs are drawn once and handed to To read: the same buttons in both columns.
  assert.equal(page.match(/\{tabBar\}/g)?.length, 2)
  assert.match(read('src/features/chats/to-read.tsx'), /\{tabBar\}/)
  // What holds the focus is read while drawing, before the column changes:
  // whatever changes it (a pick, a tab, the window crossing the wide layout),
  // not one handler at a time. 11 Nov 2026: only a pick remembered its chat,
  // so a resize or a zoom with a face focused, and every press of To read,
  // left the keyboard on the page.
  assert.match(page, /const focusedNow = focusKey\(document\.activeElement as HTMLElement \| null\)/)
  assert.ok(!/refocusId/.test(page), 'the pick no longer keeps a note of its own')
  const wiring = page.slice(page.indexOf('const focusedNow ='), page.indexOf('}, [rail, activeTab])'))
  assert.ok(wiring.length > 0 && wiring.length < 700, 'the focus wiring is where it was')
  assert.match(wiring, /useLayoutEffect\(\(\) => \{\s*focusedBefore\.current = focusedNow\s*\}\)/)
  // … and once the column changed, the same button takes the focus: only if it was lost.
  assert.match(wiring, /if \(!key \|\| \(document\.activeElement && document\.activeElement !== document\.body\)\) return/)
  assert.match(wiring, /querySelectorAll<HTMLElement>\('\[data-chat-id\], \[data-tab\]'\)/)
  assert.match(wiring, /\.find\(\(el\) => focusKey\(el\) === key\)\s*\?\.focus\(\)/)
})

// ── times that stand alone ───────────────────────────────────────────

// Local time on purpose: the helpers print the reader's own clock.
const at = (y: number, m: number, d: number, h: number, min: number) => new Date(y, m, d, h, min).toISOString()

test('a time that stands alone carries its day when that is not today', () => {
  const now = new Date(2026, 10, 11, 18, 0)
  assert.equal(dayClock(at(2026, 10, 11, 0, 35), now), '00:35')
  assert.equal(dayClock(at(2026, 10, 5, 12, 58), now), '5 Nov, 12:58')
  assert.equal(dayClock(at(2025, 10, 5, 12, 58), now), '5 Nov 2025, 12:58')
  assert.equal(dayClock(null, now), '')
  assert.equal(dayClock('not-a-date', now), '')
})

test('under a closed chat: when it closed, with its day, and a stand-in time is called what it is', () => {
  const now = new Date(2026, 10, 11, 18, 0)
  // Closed today: the time alone.
  assert.equal(
    closedNote({ closed_at: at(2026, 10, 11, 0, 35), updated_at: at(2026, 10, 11, 0, 36) }, now),
    'This chat is closed since 00:35. It stays in Closed.'
  )
  // Closed last week. On 11 Nov 2026 a chat from 5 Nov said "closed since 12:58".
  assert.equal(
    closedNote({ closed_at: at(2026, 10, 5, 12, 58), updated_at: at(2026, 10, 5, 12, 58) }, now),
    'This chat is closed since 5 Nov, 12:58. It stays in Closed.'
  )
  // No closed_at: the "client left the site" sweep never wrote one. The chat
  // said no time at all. updated_at is usually the close, but a later write
  // (a lead number saved, say) moves it: it is shown as the last change, never
  // as "closed since".
  const swept = conv({ status: 'closed', closed_at: null, updated_at: at(2026, 10, 10, 23, 35) })
  assert.equal(closedNote(swept, now), 'This chat is closed. Last change 10 Nov, 23:35. It stays in Closed.')
  assert.doesNotMatch(closedNote(swept, now), /since/)
  assert.equal(
    closedNote({ closed_at: null, updated_at: at(2026, 10, 11, 1, 44) }, now),
    'This chat is closed. Last change 01:44. It stays in Closed.'
  )
  // Nothing to go by: no time, and none invented.
  assert.equal(closedNote({ closed_at: null, updated_at: '' }, now), 'This chat is closed. It stays in Closed.')
  // A closed_at that is there always wins over a later updated_at.
  assert.equal(
    closedNote({ closed_at: at(2026, 10, 5, 12, 58), updated_at: at(2026, 10, 9, 9, 0) }, now),
    'This chat is closed since 5 Nov, 12:58. It stays in Closed.'
  )

  // The chat's footer and its facts card ask these helpers, not the bare clock.
  assert.match(read('src/features/chats/detail.tsx'), /text: closedNote\(conv, new Date\(nowMs\)\)/)
  const panel = read('src/features/chats/components/details-panel.tsx')
  assert.match(panel, /label: 'Started', value: dayClock\(conv\.created_at, now\)/)
  assert.match(panel, /label: 'Asked for a person', value: dayClock\(handoff\.created_at, now\)/)
  assert.ok(!/(?<!day)clock\(/i.test(panel), 'no bare clock() left in the facts card')
})

// ── The client's name, only as the client wrote it (the owner, 25 Nov 2026) ─────────────────────────────

test('nobody types the client’s name in the panel: it fills in by itself, and the open chat shows it at once', () => {
  const panel = read('src/features/chats/components/details-panel.tsx')
  const detail = read('src/features/chats/detail.tsx')
  const api = read('src/lib/api.ts')
  // No field, no button, no call: an agent writing a name from his own head could be taken for manipulation.
  assert.doesNotMatch(panel, /Add name|Edit name|setNameDraft|onSaveName/)
  assert.doesNotMatch(detail, /setClientName|handleSaveName/)
  assert.doesNotMatch(api, /\/name`/)
  assert.match(panel, /\{conv\.visitor_name \|\| 'No name yet'\}/)
  assert.match(panel, /It fills in by itself when the client writes it in the chat\./)
  // The stream's contact event reads the chat again at once…
  assert.match(detail, /case 'contact':\s*\/\/[^\n]*\n(?:\s*\/\/[^\n]*\n)*\s*void queryClient\.invalidateQueries\(\{ queryKey: \['conversation', conversationId\] \}\)/)
  // …and without the stream, 2 s after the client's newest message.
  assert.match(detail, /if \(accumMsgs\[i\]\.role === 'user'\) return accumMsgs\[i\]\.id/)
  assert.match(detail, /setTimeout\(\(\) => \{ void queryClient\.invalidateQueries\(\{ queryKey: \['conversation', conversationId\] \}\) \}, 2_000\)/)
})

test('a dormant panel drops the waiting contact read and reads the chat once it wakes (CodeRabbit #282, round 5)', () => {
  const detail = read('src/features/chats/detail.tsx')
  const effect = detail.slice(
    detail.indexOf('const lastClientMsgId = useMemo('),
    detail.indexOf('const cameBackId = cameBackMessage('),
  )
  // Dormant: no timer is set, and the one waiting is cleared by the effect's cleanup (dormant is in its deps).
  assert.match(effect, /if \(!lastClientMsgId \|\| dormant\) return\n\s+const t = setTimeout\(/)
  assert.match(effect, /return \(\) => clearTimeout\(t\)\n\s+\}, \[lastClientMsgId, conversationId, dormant, queryClient\]\)/)
  // Awake, with a client's message: the read is still set, 2 s on (the branch not taken).
  assert.match(effect, /const t = setTimeout\(\(\) => \{ void queryClient\.invalidateQueries\(\{ queryKey: \['conversation', conversationId\] \}\) \}, 2_000\)/)
  assert.equal(effect.split('setTimeout(').length, 2, 'one timer, the one the cleanup clears')
})

test('a reload of the chat keeps the client’s message that came after its snapshot (CodeRabbit #282, round 3)', () => {
  const detail = read('src/features/chats/detail.tsx')
  const u1 = { id: 'u1' }
  const u2 = { id: 'u2' }
  // U1 is in the reloaded chat, U2 landed while the reload was in flight: U2 stays.
  assert.deepEqual(notInBase([u1, u2], [{ id: 'a0' }, u1]), [u2])
  const kept = [u2]
  assert.equal(notInBase(kept, [u1]), kept, 'nothing leaves: the same array, no new render')
  assert.deepEqual(notInBase([u1], undefined), [u1])
  assert.match(detail, /setAccumMsgs\(prev => notInBase\(prev, conv\?\.messages\)\)/)
  // Only another chat on screen empties them, never a reload of this one (CodeRabbit #282, round 4).
  assert.equal(detail.split('setAccumMsgs([])').length, 2)
  assert.match(detail, /if \(accumOf !== conversationId\) \{\s+setAccumOf\(conversationId\)\s+setAccumMsgs\(\[\]\)\s+\}/)
  // Each time the stream opens, the chat is read again with the trip card: a contact push lost while it was shut.
  const onState = detail.slice(detail.indexOf('(state) => {'), detail.indexOf('() => setSseLive(false)'))
  assert.match(onState, /if \(state === 'open'\) \{[\s\S]*void queryClient\.invalidateQueries\(\{ queryKey: \['conversation', conversationId\] \}\)/)
})

// #4002 (1 Dec 2026): three fly out, two fly back, and the client wants a call first, then WhatsApp. The API writes a
// line for each (leg_groups.agent_lines, callback_intent.contact_order); the card shows them as their own rows.
const LEGS_NOTES = [
  'CLIENT ASKED TO BE CALLED — +61 400 000 000',
  'Contact order: call first, then WhatsApp',
  'Travellers out: MEL → MAA, 20 Dec 2026: 2 adults, 1 child',
  'Travellers back: MAA → MEL, 17 Jan 2027: 1 adult, 1 child',
  'To quote and compare: a round trip MEL ⇄ MAA for 2 (1 adult, 1 child), and a separate one-way MEL → MAA for 1 adult',
  'Prefers an aisle seat',
  'Chat: Type=value_driven | Reach by: call first, then WhatsApp',
].join('\n')

test('legs: a row for each leg and what to quote, in place of one count', () => {
  const rows = tripRows(lead({ passengers: 3, children_count: 1, notes: LEGS_NOTES }), {})
  const pairs = rows.map((r) => [r.label, r.value])
  assert.deepEqual(pairs.filter(([l]) => /^Travelers|^Quote/.test(l)), [
    ['Travelers out', 'MEL → MAA, 20 Dec 2026: 2 adults, 1 child'],
    ['Travelers back', 'MAA → MEL, 17 Jan 2027: 1 adult, 1 child'],
    ['Quote', 'a round trip MEL ⇄ MAA for 2 (1 adult, 1 child), and a separate one-way MEL → MAA for 1 adult'],
  ])
  // The lines are not shown twice as notes; a person's note still is.
  assert.deepEqual(pairs.filter(([l]) => l === 'Note'), [['Note', 'Prefers an aisle seat']])
  assert.deepEqual(notesOf(lead({ notes: LEGS_NOTES })).other, ['Prefers an aisle seat'])
  assert.ok(tripText('MEL → MAA', rows).includes('Travelers back: MAA → MEL, 17 Jan 2027: 1 adult, 1 child'))
})

test('legs: a person\'s line that starts like ours is a note, and ours is the row', () => {
  // CodeRabbit #305: the pipeline keeps it (leg_groups.with_agent_lines) and writes its own lines after it.
  const notes = ['Travellers back: confirm which adults return', LEGS_NOTES].join('\n')
  assert.equal(legsOf(lead({ notes })).back, 'MAA → MEL, 17 Jan 2027: 1 adult, 1 child')
  assert.deepEqual(notesOf(lead({ notes })).other, ['Travellers back: confirm which adults return', 'Prefers an aisle seat'])
})

test('legs: a person\'s line in our words but not ours stays a note, also with no line of ours', () => {
  // CodeRabbit #305: the API keeps it, and with no line of the pipeline's the card took it for the row.
  const notes = 'To quote and compare: a round trip with flexible dates\nTravellers back: confirm which adults return'
  assert.deepEqual(legsOf(lead({ notes })), { out: '', back: '', quote: '', check: '' })
  assert.deepEqual(notesOf(lead({ notes })).other, [
    'To quote and compare: a round trip with flexible dates', 'Travellers back: confirm which adults return'])
  const rows = tripRows(lead({ passengers: 3, children_count: 1, notes }), {})
  assert.equal(rows.find((r) => r.label === 'Travelers')?.value, '3 travelers · 2 adults, 1 child')   // one count, as before
})

test('legs: a person\'s check line in our words stays a note, with and without a line of ours', () => {
  // CodeRabbit #305, round 4: any text after "the client said" was taken for the pipeline's row.
  const mine = 'Travellers to check: SYD → BLR: the client said she may change dates'
  for (const notes of [mine, [mine, LEGS_NOTES].join('\n')]) {
    assert.equal(legsOf(lead({ notes })).check, '')
    assert.ok(notesOf(lead({ notes })).other.includes(mine))
    assert.equal(tripRows(lead({ passengers: 3, children_count: 1, notes }), {}).find((r) => r.label === 'Check'), undefined)
  }
})

test('legs: control, every check line the pipeline writes is the row', () => {
  for (const line of [
    'MEL → MAA, 20 Dec 2026: the client said 3 adults; before: 3 adults, 1 child (Skye asked once)',
    'MEL → MAA, 20 Dec 2026: the client said 1 more adult, 0 children',
    'MAA → MEL, 17 Jan 2027: the client said a count; before: 1 adult, 1 child',
    'MEL → MAA, 20 Dec 2026: the client said 3 travellers, 2 adults, 1 child; before: 2 adults, 1 child — and ' +
      'MAA → MEL, 17 Jan 2027: the client said 1 adult; before: 1 adult, 1 child (Skye asked once)',
    // What the client said, eight counts at most and then "…" (CodeRabbit #305, round 5).
    'MEL → MAA, 20 Dec 2026: the client said 2 adults, 1 child, 2 adults, 1 child, 2 adults, 1 child, 2 adults, ' +
      '1 child, …; before: 3 adults, 1 child — and MAA → MEL, 17 Jan 2027: the client said 2 adults, 1 child, ' +
      '2 adults, 1 child, 2 adults, 1 child, 2 adults, 1 child, …; before: 1 adult, 1 child (Skye asked once)',
  ]) {
    const notes = ['Prefers an aisle seat', `Travellers to check: ${line}`].join('\n')
    assert.equal(legsOf(lead({ notes })).check, line)
    assert.deepEqual(notesOf(lead({ notes })).other, ['Prefers an aisle seat'])
  }
})

test('legs: a count to check with the client has its own row', () => {
  const notes = 'Travellers to check: MEL → MAA, 20 Dec 2026: the client said 3 adults; before: 3 adults, 1 child'
  const rows = tripRows(lead({ passengers: 4, children_count: 1, notes }), {})
  assert.deepEqual(rows.find((r) => r.label === 'Check')?.value,
    'MEL → MAA, 20 Dec 2026: the client said 3 adults; before: 3 adults, 1 child')
  assert.equal(rows.find((r) => r.label === 'Travelers')?.value, '4 travelers · 3 adults, 1 child')
})

test('legs: control, the same travellers both ways keep the one row', () => {
  const rows = tripRows(lead({ passengers: 3, children_count: 1, notes: 'Prefers an aisle seat' }), {})
  assert.deepEqual(rows.filter((r) => r.label.startsWith('Travelers')).map((r) => [r.label, r.value]),
    [['Travelers', '3 travelers · 2 adults, 1 child']])
  assert.deepEqual(legsOf(lead({ notes: null })), { out: '', back: '', quote: '', check: '' })
})

test('a person\'s "Contact order:" line stays a note, with and without the pipeline\'s', () => {
  // CodeRabbit #305, round 5: any line that started with the words was taken for the order and hidden from the notes.
  const mine = 'Contact order: ask the booker which number to use'
  assert.equal(contactOrderOf(lead({ notes: mine })), '')
  assert.deepEqual(notesOf(lead({ notes: mine })).other, [mine])
  const both = [mine, 'Contact order: call first, then WhatsApp; no email'].join('\n')
  assert.equal(contactOrderOf(lead({ notes: both })), 'call first, then WhatsApp; no email')
  assert.deepEqual(notesOf(lead({ notes: both })).other, [mine])
})

test('the order the client asked to be reached in', () => {
  const about = aboutOf({ callback_requested: true }, lead({ notes: LEGS_NOTES }))
  assert.deepEqual(about.rows, [
    { label: 'Asks', value: 'A call back on +61 400 000 000', copy: { text: '+61 400 000 000', what: 'Number' } },
    { label: 'Reach', value: 'Call first, then WhatsApp' },
  ])
  assert.equal(contactOrderOf(lead({ notes: 'CLIENT ASKED FOR WHATSAPP, NOT CALLS — +61 400 000 000' })), '')
})

// ── The request Ticketing / CS took down (the API's support_desk, metadata.support) ─────────────────────────────

const SUPPORT_NOW = new Date('2026-12-17T12:00:00Z')

function supportMeta(state: Record<string, unknown>): Record<string, unknown> {
  return { site: 'bbc', support: state }
}

test('a Ticketing / CS request: what the client asked for, how to find the booking, and whether CS has it', () => {
  const rows = supportRows(
    supportMeta({
      fields: { type: 'name_correction', client_code: 'QX81ZZ', name_on_ticket: 'Ana Lopz', correct_name: 'Ana Lopes',
        agent_name: 'Maria', urgent: true },
      faq: ['faq_phone', 'faq_unknown'],
      done: '2026-12-17T11:00:00Z',
      emailed_at: '2026-12-17T11:00:05Z',
    }),
    SUPPORT_NOW
  )
  assert.deepEqual(rows.map((r) => r.label), ['Urgent', 'Request', 'Reference', 'Ticket says', 'Passport says',
    'Their agent', 'Skye told them', 'E-mail to CS'])
  assert.equal(rows[0].warn, true)
  assert.deepEqual(rows[1], { label: 'Request', value: 'Name correction', strong: true })
  assert.deepEqual(rows[2].copy, { text: 'QX81ZZ', what: 'Reference' })
  assert.equal(rows[5].copy, undefined, 'the agent’s name is not something to paste')
  assert.equal(rows[6].value, 'our phone number')
  assert.match(rows[7].value, /^Sent /)
})

test('a supervisor’s request comes masked from the API: shown, never with a copy button', () => {
  const rows = supportRows(supportMeta({ fields: { type: 'refund', client_code: '•••ZZ' } }), SUPPORT_NOW, { masked: true })
  assert.ok(rows.every((r) => r.copy === undefined))
  assert.equal(rows.find((r) => r.label === 'Reference')?.value, '•••ZZ')
})

test('what is missing or refused says so, and the e-mail line says when it goes', () => {
  const lost = supportRows(supportMeta({ fields: { no_code: true, no_contact: true } }), SUPPORT_NOW)
  assert.deepEqual(lost.filter((r) => r.warn).map((r) => r.value), ['The client does not have it',
    'No e-mail or phone given: answer in the chat'])
  assert.equal(lost.find((r) => r.label === 'Request')?.value, 'Not said yet')
  assert.equal(lost.at(-1)?.value, 'Not yet: it goes when the chat ends')
  const line = (state: Record<string, unknown>) => supportRows(supportMeta(state), SUPPORT_NOW).at(-1)?.value
  assert.equal(line({ done: '2026-12-17T11:58:00Z', agent_online_at_done: true }),
    'Not yet: it goes if nobody takes the chat in 5 minutes')
  assert.equal(line({ done: '2026-12-17T11:58:00Z', agent_online_at_done: false }),
    'Not sent yet: it is tried again every minute')
  // A code given beside "I don't have it" is the code.
  const found = supportRows(supportMeta({ fields: { no_code: true, client_code: 'QX81ZZ' } }), SUPPORT_NOW)
  assert.ok(!found.some((r) => r.value === 'The client does not have it'))
})

test('no request, no rows: a sales chat, a chat Ticketing / CS never took down, a broken state', () => {
  assert.deepEqual(supportRows({ site: 'bbc' }, SUPPORT_NOW), [])
  assert.deepEqual(supportRows(undefined, SUPPORT_NOW), [])
  assert.deepEqual(supportRows({ support: 'yes' }, SUPPORT_NOW), [])
  assert.deepEqual(supportRows({ support: ['x'] }, SUPPORT_NOW), [])
  // The panel asks only for a Ticketing / CS chat, and masks for a supervisor.
  const panel = read('src/features/chats/components/details-panel.tsx')
  assert.match(panel, /conv\.tunnel === 'support' \? supportRows\(conv\.metadata, now, \{ masked: p\.isSupervisor \}\) : \[\]/)
  assert.match(panel, /title='Ticketing \/ CS request'/)
})
