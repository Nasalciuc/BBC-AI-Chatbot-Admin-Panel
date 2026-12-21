// The proactive chat's side on the whole visit (owner, 21 Dec 2026: 5% of the visitors see no card), by the word the
// server names on /chat/live (src/proactiveArm.ts, liveRead.ts), and each moment's situation (src/triggers.ts
// situationOf). The wiring in posthog.ts, live.ts and proactive.ts is pinned on the source: no DOM in these tests.
// The server's half is bbc-chatbot-api/tests/test_proactive_visit_arm.py.

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  PROACTIVE_ARM_PROP, noteProactiveArm, proactiveArm, readHeldProactiveArm, readProactiveArm,
  resetProactiveArmForTests, tagSession,
} from '../src/proactiveArm.ts'
import { readConfig } from '../src/liveRead.ts'
import { situationOf, situationProps } from '../src/triggers.ts'

const here = dirname(fileURLToPath(import.meta.url))
const src = (f) => readFileSync(join(here, '..', 'src', f), 'utf8')
const VISITOR_ID_KEY = 'bbc_visitor_id'
const PASS = `b1.${'a'.repeat(20)}.${'0'.repeat(64)}`

// A browser for proactiveArm.ts in node: localStorage (shared by its tabs) and one tab's sessionStorage, as Maps.
const fakeStore = (m) => ({
  getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => { m.set(k, String(v)) }, removeItem: (k) => { m.delete(k) },
})
function inBrowser(local, session, run) {
  const had = ['localStorage', 'sessionStorage'].map((k) => [k, Object.getOwnPropertyDescriptor(globalThis, k)])
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: fakeStore(local) })
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: fakeStore(session) })
  resetProactiveArmForTests()
  try { return run() } finally {
    for (const [k, d] of had) {
      if (d) Object.defineProperty(globalThis, k, d)
      else delete globalThis[k]
    }
    resetProactiveArmForTests()
  }
}

// ── the word of /chat/live ──────────────────────────────────────────────────────────────────────────────────────

test('only the two sides the server names are a side', () => {
  assert.equal(readProactiveArm('proactive'), 'proactive')
  assert.equal(readProactiveArm('control'), 'control')
  for (const v of ['off', 'on', '', 'Control', null, undefined, 1, true, {}]) assert.equal(readProactiveArm(v), null)
})

test('readConfig keeps the side on every answer, off and later included, and nothing else under that name', () => {
  assert.equal(readConfig({ enabled: false, proactive_chat: 'control' }).proactive_chat, 'control')
  assert.equal(readConfig({ later: true, proactive_chat: 'proactive' }).proactive_chat, 'proactive')
  assert.equal(readConfig({ enabled: true, url: 'https://live.example', pass: PASS, proactive_chat: 'control' }).proactive_chat, 'control')
  for (const v of ['off', 'yes', 5, null]) assert.equal('proactive_chat' in readConfig({ enabled: false, proactive_chat: v }), false)
  // The branch not taken: an answer without the word reads exactly as before.
  assert.deepEqual(readConfig({ enabled: false }), { enabled: false })
  // The other tests' words ride beside it.
  assert.deepEqual(readConfig({ enabled: false, form_left: 'a', ads_recovery: 'on', proactive_chat: 'control' }),
    { enabled: false, form_left: 'a', ads_recovery: 'on', proactive_chat: 'control' })
})

test('the side is kept with the visitor it was named for, and counts only while that id is this browser\'s', () => {
  const local = new Map([[VISITOR_ID_KEY, 'visitor-1']])
  const session = new Map()
  inBrowser(local, session, () => {
    assert.equal(proactiveArm(), null)
    noteProactiveArm('control', 'visitor-1')
    assert.equal(proactiveArm(), 'control')
    assert.equal(PROACTIVE_ARM_PROP, 'proactive_arm')
    assert.equal(session.get('bbc_proactive_arm'), 'control:visitor-1')
    // A form for someone else gave the browser another visitor: the old one's side is not theirs.
    local.set(VISITOR_ID_KEY, 'visitor-2')
    assert.equal(proactiveArm(), null)
  })
  // The next page of the tab reads it from the tab's storage.
  inBrowser(new Map([[VISITOR_ID_KEY, 'visitor-1']]), session, () => assert.equal(proactiveArm(), 'control'))
  // Another tab of the same visitor has no word until its own /chat/live answer.
  inBrowser(new Map([[VISITOR_ID_KEY, 'visitor-1']]), new Map(), () => assert.equal(proactiveArm(), null))
})

test('an answer without the word takes the side back: everyone gets cards again', () => {
  const session = new Map()
  inBrowser(new Map([[VISITOR_ID_KEY, 'visitor-1']]), session, () => {
    noteProactiveArm('proactive', 'visitor-1')
    assert.equal(proactiveArm(), 'proactive')
    noteProactiveArm(undefined, 'visitor-1')
    assert.equal(proactiveArm(), null)
    assert.equal(session.has('bbc_proactive_arm'), false)
    noteProactiveArm('control', '')
    assert.equal(proactiveArm(), null)
  })
})

test('with the storage refused the side lives in the page', () => {
  const had = ['localStorage', 'sessionStorage'].map((k) => [k, Object.getOwnPropertyDescriptor(globalThis, k)])
  const refuse = { getItem() { throw new Error('refused') }, setItem() { throw new Error('refused') }, removeItem() { throw new Error('refused') } }
  for (const k of ['localStorage', 'sessionStorage']) Object.defineProperty(globalThis, k, { configurable: true, value: refuse })
  resetProactiveArmForTests()
  try {
    noteProactiveArm('control', 'visitor-1')
    // No visitor id this browser keeps: no visitor a side can follow, so none, and nothing thrown.
    assert.equal(proactiveArm(), null)
  } finally {
    for (const [k, d] of had) {
      if (d) Object.defineProperty(globalThis, k, d)
      else delete globalThis[k]
    }
    resetProactiveArmForTests()
  }
})

test('what the tab kept is read back only as "<side>:<visitor id>"', () => {
  assert.deepEqual(readHeldProactiveArm('control:visitor-1'), { arm: 'control', visitorId: 'visitor-1' })
  assert.deepEqual(readHeldProactiveArm('proactive:a:b'), { arm: 'proactive', visitorId: 'a:b' })
  for (const v of [null, '', 'control', 'control:', 'on:visitor-1', ':visitor-1']) assert.equal(readHeldProactiveArm(v), null)
})

// ── the session's tag ───────────────────────────────────────────────────────────────────────────────────────────

const fakePostHog = () => {
  const calls = []
  return {
    calls,
    register_for_session: (p) => { calls.push(['register', p]) },
    unregister_for_session: (n) => { calls.push(['unregister', n]) },
  }
}

test('the session is tagged once per side and PostHog, and asked before every event it does nothing more', () => {
  const ph = fakePostHog()
  let tag = tagSession(ph, 'control', null)
  assert.deepEqual(ph.calls, [['register', { proactive_arm: 'control' }]])
  for (let i = 0; i < 5; i++) tag = tagSession(ph, 'control', tag)
  assert.equal(ph.calls.length, 1)
  // The visitor accepted the cookies: the site's PostHog is the one in use now, and gets the tag too.
  const site = fakePostHog()
  tag = tagSession(site, 'control', tag)
  assert.deepEqual(site.calls, [['register', { proactive_arm: 'control' }]])
  assert.equal(ph.calls.length, 1)
})

test('the tag comes off when the visit has no side any more, and never off a session we did not tag', () => {
  const ph = fakePostHog()
  let tag = tagSession(ph, 'proactive', null)
  tag = tagSession(ph, null, tag)
  assert.deepEqual(ph.calls, [['register', { proactive_arm: 'proactive' }], ['unregister', 'proactive_arm']])
  tag = tagSession(ph, null, tag)
  assert.equal(ph.calls.length, 2)
  // The branch not taken: a visit that never had a side touches no PostHog.
  const clean = fakePostHog()
  let none = tagSession(clean, null, null)
  none = tagSession(clean, null, none)
  assert.deepEqual(clean.calls, [])
  // A side named later is still put on.
  tagSession(clean, 'control', none)
  assert.deepEqual(clean.calls, [['register', { proactive_arm: 'control' }]])
})

test('no PostHog, one without the calls, or one that throws: nothing breaks, and a throw is tried again', () => {
  assert.equal(tagSession(undefined, 'control', null), null)
  assert.deepEqual(tagSession({}, 'control', null).arm, 'control')
  let n = 0
  const bad = { register_for_session: () => { n++; throw new Error('no') } }
  const after = tagSession(bad, 'control', null)
  assert.equal(after, null)
  tagSession(bad, 'control', after)
  assert.equal(n, 2)
})

// ── the wiring (pinned on the source) ───────────────────────────────────────────────────────────────────────────

test('the session is tagged before every event of the widget, and at once when /chat/live names the side', () => {
  const ph = src('posthog.ts')
  // The session's tag is asked before the event goes; the event's own line and the registry's are as before.
  assert.match(ph, /tagVisit\(\)\n(?:\s*\/\/[^\n]*\n)*\s+try \{ active\(\)\?\.capture\(event, \{ \.\.\.agentTestProps\(\), \.\.\.formLeftProps\(\), \.\.\.properties \}\)/)
  assert.match(ph, /visitTag = tagSession\(active\(\), proactiveArm\(\), visitTag\)/)
  const live = src('live.ts')
  assert.match(live, /if \(res\.ok && ensureVisitorId\(\) === visitorId\) \{\n\s+noteProactiveArm\(cfg\.proactive_chat, visitorId\)\n\s+posthog\.tagVisit\(\)/)
})

test('the side decides nothing in the widget: no moment reads it', () => {
  for (const f of ['proactive.ts', 'triggers.ts', 'Widget.tsx', 'ChatWindow.tsx']) {
    assert.equal(/proactiveArm|proactive_chat/.test(src(f)), false, f)
  }
})

// ── the situation of a moment ───────────────────────────────────────────────────────────────────────────────────

test('each trigger has its situation', () => {
  assert.equal(situationOf('kayak'), 'kayak_arrival')
  assert.equal(situationOf('ads'), 'ad_arrival')
  assert.equal(situationOf('social'), 'ad_arrival')
  assert.equal(situationOf('reader'), 'reading')
  assert.equal(situationOf('exit'), 'reading')
  assert.equal(situationOf('gen3'), 'score')
  assert.equal(situationOf('note'), 'asked')
  assert.equal(situationOf('form_left'), 'form_stalled')
})

test('the quote form\'s moment is told apart by what the send was refused for', () => {
  assert.equal(situationOf('quote'), 'form_stalled')
  assert.equal(situationOf('quote', []), 'form_stalled')
  assert.equal(situationOf('quote', ['email', 'phone', 'name']), 'contact_wall')
  assert.equal(situationOf('quote', ['phone']), 'contact_wall')
  // A contact field among others is still the contact's wall: the row beside the form answers it.
  assert.equal(situationOf('quote', ['date', 'email']), 'contact_wall')
  assert.equal(situationOf('quote', ['date', 'place']), 'form_refused')
  // The refusal belongs to the quote form's moment alone.
  assert.equal(situationOf('kayak', ['email']), 'kayak_arrival')
})

test('a trigger this does not know carries no situation', () => {
  assert.equal(situationOf('something_new'), null)
  assert.deepEqual(situationProps('something_new'), {})
  assert.deepEqual(situationProps('quote', ['phone']), { situation: 'contact_wall' })
})

test('the three events of a card carry the situation of its moment', () => {
  const hook = src('proactive.ts')
  // proactive_eligible: the moment asked, with what its send was refused for.
  assert.match(hook, /posthog\?\.capture\('proactive_eligible', \{\n[^\n]+\n[^\n]+\n\s+\.\.\.situationProps\(trigger, refusedAsked\),/)
  // proactive_shown: the moment's situation, not the card's name (a gen3 moment shows another card's face).
  assert.match(hook, /const situation = situationProps\(trigger, refusedAsked\)\n\s+situationRef\.current = situation/)
  assert.match(hook, /\.\.\.situation,\n\s+\.\.\.\(heldMs > 0 \? \{ after_held_ms: heldMs \} : \{\}\),\n\s+\}\)/)
  // proactive_engaged: the situation its opening came in.
  assert.match(hook, /\.\.\.contactTestProps\(o\),\n[^\n]+\n\s+\.\.\.situationRef\.current,\n\s+\}\)/)
  // The note the visitor tapped: set before its shown, sent with it.
  assert.match(hook, /situationRef\.current = situationProps\('note'\)/)
  assert.match(hook, /\.\.\.contactTestProps\(opening\),\n\s+\.\.\.situationRef\.current,\n\s+\}\)\n\s+return opening/)
})

// ── the visit's session beside the decider's word ───────────────────────────────────────────────────────────────

test('an offer request with gen 3 scores names the visit\'s session; one without scores goes out as it is', async () => {
  const { GEN3_KEY, GEN3_FRESH_MS } = await import('../src/gen3.ts')
  const { withSession } = await import('../src/api.ts')
  // api.ts takes no imports that run, so it names the share's key and its freshness itself: the same as gen3.ts.
  assert.match(src('api.ts'), new RegExp(`const GEN3_SHARE_KEY = '${GEN3_KEY}'`))
  assert.equal(GEN3_FRESH_MS, 30 * 60 * 1000)
  const SID = '0193b2c0-7a1e-7c3d-9e5f-0a1b2c3d4e5f'
  const now = 1_797_850_000_000
  const share = JSON.stringify({ sid: SID, version: 'gen3-bc-2026-12-10', scores: { 15: 0.2 }, at: now - 1000 })
  inBrowser(new Map([[GEN3_KEY, share]]), new Map(), () => {
    const body = { visitor_id: 'v', trigger: 'gen3', gen3: { scores: { 15: 0.2 } } }
    assert.deepEqual(withSession(body, now), { ...body, session: SID })
    // The branch not taken: no scores in the request (no consent, or nothing scored yet), no session named.
    const bare = { visitor_id: 'v', trigger: 'kayak' }
    assert.equal(withSession(bare, now), bare)
  })
  // The share gone or too old meanwhile: the request goes out as it is.
  inBrowser(new Map(), new Map(), () => {
    const body = { trigger: 'gen3', gen3: { scores: { 15: 0.2 } } }
    assert.equal(withSession(body, now), body)
  })
  inBrowser(new Map([[GEN3_KEY, share]]), new Map(), () => {
    const body = { trigger: 'gen3', gen3: { scores: { 15: 0.2 } } }
    assert.equal(withSession(body, now + 31 * 60 * 1000), body)
    // A share dated in the future was not written by this visit's clock.
    assert.equal(withSession(body, now - 5 * 60 * 1000), body)
  })
  // A share that is no share: nothing named, nothing thrown.
  for (const bad of ['not json', '{}', JSON.stringify({ sid: 5, at: now }), JSON.stringify({ sid: SID })]) {
    inBrowser(new Map([[GEN3_KEY, bad]]), new Map(), () => {
      const body = { trigger: 'gen3', gen3: { scores: { 15: 0.2 } } }
      assert.equal(withSession(body, now), body)
    })
  }
  assert.match(src('api.ts'), /body: JSON\.stringify\(withCardPage\(withSession\(body\)\)\),/)
})
