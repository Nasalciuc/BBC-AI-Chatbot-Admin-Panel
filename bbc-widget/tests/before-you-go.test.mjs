// The before-you-go after an agent (lever 6 of "Mai multe chaturi și leaduri", owner, 25 Nov 2026) and with the
// channel field left empty (lever 5's gap). Runs with: node --experimental-strip-types --test tests/before-you-go.test.mjs

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  ASKED, NOT_YET, NOT_YET_WAIT_MS, PENDING_STALE_MS, answeredAgent, contactWaiting, markAfter, markAllowsAsk, mayAsk,
  pendingMark,
} from '../src/beforeYouGo.ts'
import { askBeforeYouGo } from '../src/api.ts'
import { CONTACT_RETRY_MS, retriesContact } from '../src/channel.ts'

const SRC = join(dirname(fileURLToPath(import.meta.url)), '..', 'src')
const chat = readFileSync(join(SRC, 'ChatWindow.tsx'), 'utf8')

const free = { busy: false, field: 'none' }
const alex = [{ role: 'ai' }, { role: 'user' }, { role: 'ai' }]
const unanswered = [{ role: 'ai' }, { role: 'user' }, { role: 'agent' }]
const answered = [{ role: 'ai' }, { role: 'user' }, { role: 'agent' }, { role: 'user' }]

test('the client answered the agent when they wrote after the agent\'s newest message', () => {
  assert.equal(answeredAgent(unanswered), false)
  assert.equal(answeredAgent(answered), true)
  assert.equal(answeredAgent([...answered, { role: 'agent' }]), false, 'the agent wrote again, unanswered')
  assert.equal(answeredAgent([...answered, { role: 'agent' }, { role: 'ai' }]), false, 'Alex\'s words are not the client\'s')
  assert.equal(answeredAgent(alex), false, 'no agent at all')
  assert.equal(answeredAgent([]), false)
})

test('after an agent: asked as the client closes the chat or leaves the page, the agent unanswered', () => {
  assert.equal(mayAsk(unanswered, 'closed', free), true)
  assert.equal(mayAsk(unanswered, 'hidden', free), true)
  // Rule 5, the clients it leaves alone: a quiet page (they may be waiting for the agent), one who answered.
  assert.equal(mayAsk(unanswered, 'idle', free), false)
  assert.equal(mayAsk(answered, 'closed', free), false)
  assert.equal(mayAsk(answered, 'hidden', free), false)
  // The agent's hello to a visitor who never wrote ("On the site now"): nothing to ask after.
  assert.equal(mayAsk([{ role: 'agent' }], 'closed', free), false)
})

test('with Alex alone, every way of leaving asks, as before', () => {
  for (const why of ['closed', 'hidden', 'idle']) assert.equal(mayAsk(alex, why, free), true)
  assert.equal(mayAsk([{ role: 'ai' }], 'closed', free), false, 'the client never wrote')
})

test('the channel field: empty and the chat closed or the tab gone is leaving; typed in, or on a quiet page, it waits', () => {
  assert.equal(mayAsk(alex, 'closed', { busy: false, field: 'empty' }), true)
  assert.equal(mayAsk(alex, 'hidden', { busy: false, field: 'empty' }), true)
  assert.equal(mayAsk(alex, 'idle', { busy: false, field: 'empty' }), false)
  for (const why of ['closed', 'hidden', 'idle']) {
    assert.equal(mayAsk(alex, why, { busy: false, field: 'typed' }), false)
    assert.equal(mayAsk(alex, why, { busy: true, field: 'none' }), false)
  }
})

test('the server\'s "not yet" leaves the tab its ask; a final answer spends it', () => {
  for (const why of ['just_asked', 'answered_agent', 'agent_wrote', 'never_wrote']) {
    assert.ok(NOT_YET.has(why))
    assert.equal(markAfter({ show: false, why }), null)
  }
  for (const why of ['has_contact', 'closed', 'already_said', 'no_conversation', 'not_saved', 'unread']) {
    assert.ok(!NOT_YET.has(why))
    assert.equal(markAfter({ show: false, why }), ASKED)
  }
  assert.equal(markAfter({ show: true }), ASKED)
  assert.equal(markAfter({ show: false }), ASKED)
  assert.equal(markAfter(null), ASKED, 'a request that failed is not tried again, as before')
  assert.equal(NOT_YET_WAIT_MS, 30_000)
  assert.match(chat, /askingRef\.current = false\s+\/\/ Not now, maybe at the next leave: a "not yet" does not spend the tab's one ask \(beforeYouGo\.ts markAfter\)\.\s+ssSet\(key, markAfter\(out\)\)\s+if \(out && !out\.show && out\.why && NOT_YET\.has\(out\.why\)\) \{\s+notYetUntilRef\.current = Date\.now\(\) \+ NOT_YET_WAIT_MS/)
  assert.match(chat, /if \(why === 'idle' && Date\.now\(\) < notYetUntilRef\.current\) return/)
})

test('an ask whose answer never came back (the page went) does not hold the tab for good', () => {
  // CodeRabbit #282: a hidden tab that navigates keeps the request (keepalive), never the answer.
  const now = 1_000_000
  assert.equal(markAllowsAsk(null, now), true)
  assert.equal(markAllowsAsk(ASKED, now), false)
  assert.equal(markAllowsAsk(pendingMark(now - 2_000), now), false, 'still on its way, maybe from the page before')
  assert.equal(markAllowsAsk(pendingMark(now - PENDING_STALE_MS), now), true, 'the page that asked is gone')
  assert.equal(markAllowsAsk('something else', now), false)
  // One ask at a time on the page; the mark says "pending" while it is out.
  assert.match(chat, /if \(!cid \|\| embedded \|\| contactGivenRef\.current \|\| askingRef\.current\) return/)
  assert.match(chat, /if \(!markAllowsAsk\(ssGet\(key\), Date\.now\(\)\)\) return/)
  assert.match(chat, /askingRef\.current = true\s+ssSet\(key, pendingMark\(Date\.now\(\)\)\)/)
})

test('a reply to the agent that never left answers nothing', () => {
  // CodeRabbit #282: a failed send stays as `temp-*` beside its error note; a confirmed one is `sent-*` or stored.
  const failed = [...unanswered, { role: 'user', id: 'temp-1700000000000' }, { role: 'system', id: 'err-1' }]
  assert.equal(answeredAgent(failed), false)
  assert.equal(mayAsk(failed, 'closed', free), true)
  const sent = [...unanswered, { role: 'user', id: 'sent-1700000000000' }]
  assert.equal(answeredAgent(sent), true)
  assert.equal(mayAsk(sent, 'closed', free), false)
  const stored = [...unanswered, { role: 'user', id: '2b1f0c5e-0000-4000-8000-000000000000' }]
  assert.equal(mayAsk(stored, 'closed', free), false)
  // A first message that never left: the client has not written yet.
  assert.equal(mayAsk([{ role: 'ai' }, { role: 'user', id: 'temp-1' }], 'closed', free), false)
})

test('the ask says how the client left, keeps the page alive for it when they leave, and is measured', async () => {
  assert.match(chat, /void askBeforeYouGo\(apiUrl, cid, why !== 'idle', why\)/)
  assert.match(chat, /posthog\?\.capture\('chat_before_you_go', \{ tunnel, why, \.\.\.\(afterAgent \? \{ after_agent: true \} : \{\}\) \}\)/)
  const realFetch = globalThis.fetch
  let asked = ''
  let kept = null
  globalThis.fetch = async (url, init) => {
    asked = String(url)
    kept = init?.keepalive
    return new Response(JSON.stringify({ show: false, why: 'just_asked' }), { status: 200 })
  }
  try {
    assert.deepEqual(await askBeforeYouGo('https://api.test', 'conv-1', true, 'closed'), { show: false, why: 'just_asked' })
    assert.equal(asked, 'https://api.test/api/chat/session/conv-1/before-you-go?why=closed')
    assert.equal(kept, true)
    await askBeforeYouGo('https://api.test', 'conv-1')
    assert.equal(asked, 'https://api.test/api/chat/session/conv-1/before-you-go', 'no word, no query')
  } finally {
    globalThis.fetch = realFetch
  }
})

// #4008 (1 Dec 2026): the email's send from the field failed, the client left without tapping Retry, and the chat held
// only their "Yes". The field's contact is tried once more by itself, and while it waits on screen "before you go"
// never asks "by text or by email?", which the client had answered.

test('a contact from the field that failed waits for its retry: no "by text or by email?" meanwhile', () => {
  const failedEmail = [{ role: 'ai' }, { role: 'user' }, { role: 'user', id: 'temp-1', sendOpts: { button: 'email' } }]
  const failedSms = [{ role: 'ai' }, { role: 'user' }, { role: 'user', id: 'temp-2', sendOpts: { button: 'sms' } }]
  assert.equal(contactWaiting(failedEmail), true)
  assert.equal(contactWaiting(failedSms), true)
  for (const why of ['closed', 'hidden', 'idle']) {
    assert.equal(mayAsk(failedEmail, why, free), false, why)
    assert.equal(mayAsk(failedSms, why, free), false, why)
  }
  // Controls: a plain message that failed, a yes tapped (a button that is no channel), the contact stored.
  const failedWords = [{ role: 'ai' }, { role: 'user' }, { role: 'user', id: 'temp-3' }]
  assert.equal(contactWaiting(failedWords), false)
  assert.equal(mayAsk(failedWords, 'closed', free), true)
  const failedYes = [{ role: 'ai' }, { role: 'user' }, { role: 'user', id: 'temp-4', sendOpts: { button: 'yes' } }]
  assert.equal(contactWaiting(failedYes), false)
  assert.equal(contactWaiting([{ role: 'ai' }, { role: 'user', id: 'm-9', sendOpts: { button: 'email' } }]), false)
})

test('the field\'s contact is tried again by itself once; any other send waits for Retry', () => {
  assert.equal(retriesContact({ button: 'email' }), true)
  assert.equal(retriesContact({ button: 'sms', priceSeen: '$4,200' }), true)
  assert.equal(retriesContact({ button: 'email', retried: true }), false, 'once')
  assert.equal(retriesContact({ button: 'yes' }), false)
  assert.equal(retriesContact({}), false)
  assert.equal(retriesContact(undefined), false)
  assert.equal(retriesContact(null), false)
  assert.ok(CONTACT_RETRY_MS >= 1_000 && CONTACT_RETRY_MS <= 5_000)
  // Wired where a send fails: after the failure's own clean-up, before "Not sent", with the latest render's send.
  const failure = chat.slice(chat.indexOf("posthog?.capture('chat_message_send_failed'"))
  const retry = failure.indexOf('if (retriesContact(opts)) {')
  assert.ok(retry > 0 && retry < failure.indexOf('const errMsg: Message = {'))
  // The clean-up must be there, and before the retry (CodeRabbit #305: a missing one read -1 and passed).
  const cleanup = failure.indexOf("setMessages(prev => prev.filter(m => m.id !== '__connecting_temp__'))")
  assert.ok(cleanup >= 0 && cleanup < retry)
  assert.match(failure, /sendOrQueueRef\.current\(text, \{ \.\.\.opts, retried: true \}\)/)
  assert.match(failure, /\}, CONTACT_RETRY_MS\)\n\s+contactRetriesRef\.current\.add\(retry\)\n\s+return\n/)
  assert.match(chat, /sendOrQueueRef\.current = sendOrQueue/)
  // A chat window that goes takes its waiting retries with it; a late failure there schedules none (CodeRabbit #305).
  assert.match(failure.slice(retry), /^if \(retriesContact\(opts\)\) \{\s+\/\/[^\n]*\n\s+if \(!mountedRef\.current\) return\n/)
  assert.match(failure, /contactRetriesRef\.current\.delete\(retry\)/)
  const unmount = chat.slice(chat.indexOf('const contactRetriesRef = useRef<Set<number>>(new Set())'))
  assert.match(unmount, /return \(\) => \{\s+mountedRef\.current = false\s+retries\.forEach\(id => window\.clearTimeout\(id\)\)/)
  // Measured by the button and the second try, never by what was typed.
  assert.match(chat, /posthog\?\.capture\('chat_message_send_failed', \{ tunnel, \.\.\.\(opts\?\.button \? \{ button: opts\.button \} : \{\}\),/)
})
