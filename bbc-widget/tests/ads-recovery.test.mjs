// The recovery test (the handover plan of 2 Dec 2026, part 2): the row in place of an untouched Ads panel, by arms the
// server names on /chat/live (src/adsRecoveryTest.ts, liveRead.ts) and its wiring in proactive.ts (pinned on the source:
// no DOM in these tests; the browser runs are in the pull request). The server's half is
// bbc-chatbot-api/tests/test_proactive_ads_recovery.py.

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  ADS_RECOVERY_ASK, ADS_RECOVERY_OFF_ARM, adsRecoveryArm, adsRecoveryAsked, noteAdsRecoveryArm, noteAdsRecoveryAsked,
  onAdsRecoveryArm, readHeldRecoveryArm, readRecoveryArm, resetAdsRecoveryForTests,
} from '../src/adsRecoveryTest.ts'
import { readConfig } from '../src/liveRead.ts'
import { eventToken } from '../src/visitsRead.ts'

const here = dirname(fileURLToPath(import.meta.url))
const src = (f) => readFileSync(join(here, '..', 'src', f), 'utf8')
const hook = src('proactive.ts')
const VISITOR_ID_KEY = 'bbc_visitor_id'
const PASS = `b1.${'a'.repeat(20)}.${'0'.repeat(64)}`

// A browser for adsRecoveryTest.ts in node: localStorage (shared by its tabs) and one tab's sessionStorage, as Maps.
const fakeStore = (m) => ({
  getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => { m.set(k, String(v)) }, removeItem: (k) => { m.delete(k) },
})
function inBrowser(local, session, run) {
  const had = ['localStorage', 'sessionStorage'].map((k) => [k, Object.getOwnPropertyDescriptor(globalThis, k)])
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: fakeStore(local) })
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: fakeStore(session) })
  resetAdsRecoveryForTests()
  try { run() } finally {
    for (const [k, d] of had) { if (d) Object.defineProperty(globalThis, k, d); else delete globalThis[k] }
    resetAdsRecoveryForTests()
  }
}

test('the arm is the server’s word on /chat/live: two arms, anything else none', () => {
  for (const a of ['on', 'off']) assert.equal(readRecoveryArm(a), a)
  for (const bad of ['ON', 'a', 'b', 'true', '', null, undefined, 1, true, {}]) assert.equal(readRecoveryArm(bad), null)
  // On every shape of the answer: off, "for now", the registry alone, and the live list on.
  assert.equal(readConfig({ enabled: false, ads_recovery: 'on' }).ads_recovery, 'on')
  assert.equal(readConfig({ enabled: false, later: true, ads_recovery: 'off' }).ads_recovery, 'off')
  assert.equal(readConfig({ enabled: false, visits: true, url: 'https://live.example', pass: PASS, ads_recovery: 'on' }).ads_recovery, 'on')
  assert.equal(readConfig({ enabled: true, url: 'https://live.example', pass: PASS, ads_recovery: 'off' }).ads_recovery, 'off')
  assert.equal(readConfig({ enabled: false, ads_recovery: 'yes' }).ads_recovery, undefined)
  // Beside test 1's arm, neither taking the other's place.
  assert.deepEqual(readConfig({ enabled: false, form_left: 'b', ads_recovery: 'on' }), { enabled: false, form_left: 'b', ads_recovery: 'on' })
  // The message that takes no branch: an answer without the key (the test off, or an API from before it) has no arm.
  assert.equal(readConfig({ enabled: false }).ads_recovery, undefined)
  assert.equal('ads_recovery' in readConfig({ enabled: false, form_left: 'a' }), false)
  // Kept with the visitor it was asked for, as test 1's arm is.
  assert.match(src('live.ts'), /if \(res\.ok && ensureVisitorId\(\) === visitorId\) noteAdsRecoveryArm\(cfg\.ads_recovery, visitorId\)/)
  // The same key api.ts keeps the visitor id under.
  assert.match(src('api.ts'), new RegExp(`const VISITOR_KEY = '${VISITOR_ID_KEY}'`))
})

test('the arm is the visitor’s: kept for the visit, and it counts only while that id is this browser’s', () => {
  const local = new Map([[VISITOR_ID_KEY, 'v1']])
  const session = new Map()
  inBrowser(local, session, () => {
    assert.equal(adsRecoveryArm(), null)
    noteAdsRecoveryArm('on', 'v1')
    assert.equal(adsRecoveryArm(), 'on')
    assert.equal(session.get('bbc_ads_recovery_arm'), 'on:v1')
    // A form for someone else changed the id: the arm named for v1 is not theirs. It comes back with the id.
    local.set(VISITOR_ID_KEY, 'v2')
    assert.equal(adsRecoveryArm(), null)
    local.set(VISITOR_ID_KEY, 'v1')
    assert.equal(adsRecoveryArm(), 'on')
    // The next page of the visit reads it from the tab, before its own answer comes.
    resetAdsRecoveryForTests()
    assert.equal(adsRecoveryArm(), 'on')
    // An answer without an arm: the test is off, and the kept arm goes.
    noteAdsRecoveryArm(undefined, 'v1')
    assert.equal(adsRecoveryArm(), null)
    assert.equal(session.has('bbc_ads_recovery_arm'), false)
    resetAdsRecoveryForTests()
    assert.equal(adsRecoveryArm(), null)
  })
  assert.deepEqual(readHeldRecoveryArm('off:visitor-1'), { arm: 'off', visitorId: 'visitor-1' })
  for (const bad of [null, '', 'on', 'on:', ':v1', 'b:v1']) assert.equal(readHeldRecoveryArm(bad), null)
  // No browser storage at all (node here): this page's memory holds the arm, for a visitor it cannot name: none.
  resetAdsRecoveryForTests()
  noteAdsRecoveryArm('on', 'v1')
  assert.equal(adsRecoveryArm(), null)
  resetAdsRecoveryForTests()
})

test('whoever listens hears the arm when it changes, and only then', () => {
  inBrowser(new Map([[VISITOR_ID_KEY, 'v1']]), new Map(), () => {
    let heard = 0
    const stop = onAdsRecoveryArm(() => { heard++ })
    onAdsRecoveryArm(() => { throw new Error('a listener that fails') })
    noteAdsRecoveryArm('off', 'v1')
    assert.equal(heard, 1)
    // The same arm again (every /chat/live answer names it): nothing new to hear.
    noteAdsRecoveryArm('off', 'v1')
    assert.equal(heard, 1)
    noteAdsRecoveryArm('on', 'v1')
    assert.equal(heard, 2)
    // An arm named for a visitor this browser no longer has is no arm of now: from "on" to none.
    noteAdsRecoveryArm('on', 'v9')
    assert.equal(heard, 3)
    noteAdsRecoveryArm(undefined, 'v9')
    assert.equal(heard, 3)
    stop()
    noteAdsRecoveryArm('on', 'v1')
    assert.equal(heard, 3)
  })
})

test('the "off" arm’s answer is the visit’s: asked once, on this page and the next ones, never in another tab', () => {
  const local = new Map([[VISITOR_ID_KEY, 'v1']])
  const session = new Map()
  inBrowser(local, session, () => {
    assert.equal(adsRecoveryAsked(), false)
    noteAdsRecoveryAsked()
    assert.equal(adsRecoveryAsked(), true)
    resetAdsRecoveryForTests()
    assert.equal(adsRecoveryAsked(), true)
  })
  inBrowser(local, new Map(), () => assert.equal(adsRecoveryAsked(), false))
})

test('the words are the server’s, and the registry keeps the moment with its arm', () => {
  assert.equal(ADS_RECOVERY_ASK, 'ads_panel')
  assert.equal(ADS_RECOVERY_OFF_ARM, 'ads_recovery_off')
  assert.match(src('api.ts'), /recovery\?: 'ads_panel'/)
  // proactive_eligible carries the server's arm on both arms: the registry reads the test without PostHog.
  assert.equal(eventToken('proactive_eligible', { trigger: 'quote', arm: 'ads_recovery_on', recovery: 'bing_ads_panel' }), 'moment:quote:ads_recovery_on')
  assert.equal(eventToken('proactive_eligible', { trigger: 'quote', arm: ADS_RECOVERY_OFF_ARM }), 'moment:quote:ads_recovery_off')
  // The quote moment asked as today keeps its own arm.
  assert.equal(eventToken('proactive_eligible', { trigger: 'quote', arm: 'proactive' }), 'moment:quote:proactive')
})

test('no arm, no recovery: the open panel stops the watch as it always did', () => {
  // Heard only on BBC, for a visit from a paid Bing click: no other visit's widget draws again for the test.
  assert.match(hook, /const \[recoveryArm, setRecoveryArm\] = useState<AdsRecoveryArm \| null>\(null\)\n\s+useEffect\(\(\) => \{\n\s+if \(embedded \|\| brand\.id !== 'bbc'\) return\n\s+const read = \(\) => setRecoveryArm\(bingAdVisit\(getUtm\(\)\) \? adsRecoveryArm\(\) : null\)\n\s+read\(\)\n\s+return onAdsRecoveryArm\(read\)\n\s+\}, \[embedded\]\)/)
  // The window's width is never read when the arm is named (it can be narrow then and wide when the panel opens,
  // CodeRabbit #306): the arm waits for an open panel, and the width is read where the watch starts and at the press.
  assert.doesNotMatch(hook.slice(hook.indexOf('const [recoveryArm, setRecoveryArm]'), hook.indexOf('const recoveryOpen =')), /matches\(PHONE\)/)
  assert.match(hook, /const recoveryOpen = adsPanelOpen && recoveryArm !== null/)
  assert.match(hook, /if \(adsRecovery && \(!retireAdsPanelRef\.current \|\| matches\(PHONE\) \|\| !contactOnlyRefusal\(\)\)\) return/)
  // The watch starts over an open panel only then; the branch not taken is the line that has always ended it.
  assert.match(hook, /const adsRecovery = step === 'chat' && recoveryOpen && allowed && !embedded && brand\.id === 'bbc'\n\s+&& bingAdVisit\(getUtm\(\)\) && !matches\(PHONE\)\n\s+if \(step !== 'buttons' && !adsRecovery\) return/)
  assert.doesNotMatch(hook, /const adsRecovery = [^\n]*adsPanelOpen/)
  // Its run starts again when the arm comes or goes, never for a visit outside the test (recoveryOpen stays false).
  // `rowWatch`: once a phone card showed, the run starts again for the row alone (row-same-page.test.mjs).
  assert.match(hook, /\}, \[allowed, rowAgain, step, apiUrl, recoveryOpen, embedded, rowWatch\]\)/)
  // Once a visit: the "off" arm's answer on record keeps the next pages as they were.
  assert.match(hook, /if \(adsRecovery && \(!rowChance \|\| adsRecoveryAsked\(\) \|\| pauseRunning\(lsGet\(PAUSE_KEY\), Date\.now\(\)\)\n\s+\|\| ssGet\(NOTE_CLOSED_KEY\)\)\) return/)
  const evaluate = hook.slice(hook.indexOf('const evaluate = () => {'), hook.indexOf('const tick = setInterval(evaluate, 1000)'))
  // Read again at every tick, before anything is asked.
  assert.match(evaluate, /if \(adsRecovery && \(!adsRecoveryArm\(\) \|\| adsRecoveryAsked\(\)\)\) return/)
  assert.ok(evaluate.indexOf('if (adsRecovery && (!adsRecoveryArm() || adsRecoveryAsked())) return') < evaluate.indexOf('const trigger = pickTrigger(state)'))
})

test('both arms ask at the moment itself; "off" is counted and never shown, its panel and its chance left as they were', () => {
  const ask = hook.slice(hook.indexOf('const ask = async'), hook.indexOf('const evaluate = () => {'))
  // The ask says it is the recovery's, so the server answers by the arm; no other ask carries the word.
  assert.equal(ask.split('recovery: ADS_RECOVERY_ASK').length - 1, 1)
  assert.match(ask, /\.\.\.\(adsRecovery \? \{ recovery: ADS_RECOVERY_ASK \} : \{\}\),\n(?:\s*\/\/[^\n]*\n)*\s+\}, trigger === 'gen3' \? GEN3_OFFER_TIMEOUT_MS : OFFER_TIMEOUT_MS/)
  // The "off" arm's moment is read as the "on" arm's: what would have dropped the row, and a popup waited for.
  assert.match(ask, /const recoveryOff = adsRecovery && !!res && !res\.show && res\.arm === ADS_RECOVERY_OFF_ARM\n\s+const comes = !dropped && \(recoveryOff \|\| \(!!res\?\.show && !!res\.message\)\)\n\s+let passed = dropped \?\? \(!disposed && comes \? momentPassed\(trigger, before, askedTrip\) : null\)/)
  // Counted on both arms, with the server's arm, before anything is decided about the row.
  const eligible = ask.indexOf("posthog?.capture('proactive_eligible', {")
  const off = ask.indexOf('if (recoveryOff && !disposed && !passed) {')
  const retire = ask.indexOf('if (adsRecovery && !retireAdsPanelRef.current?.()) {')
  const shown = ask.indexOf("posthog?.capture('proactive_shown', {")
  assert.ok(eligible > 0 && eligible < off && off < retire && retire < shown)
  assert.match(ask.slice(eligible, off), /trigger, arm: res \? res\.arm : 'no_answer', device,/)
  assert.match(ask.slice(eligible, off), /\.\.\.\(adsRecovery \? \{ recovery: 'bing_ads_panel' \} : \{\}\),/)
  // The panel is never retired for it and nothing is shown: the visit asks no more, and the row's chance goes back.
  assert.match(ask, /if \(recoveryOff && !disposed && !passed\) \{\n(?:\s*\/\/[^\n]*\n)*\s+noteAdsRecoveryAsked\(\)\n\s+giveBack\(\)\n\s+release\(\)\n\s+return\n\s+\}\n\s+if \(givesMomentBack\(passed, tripAskedAgain\)\) \{/)
  // A moment that passed while its answer was on the way ends as the "on" arm's does (given back for a new press, or
  // used): the branch above leaves it to the lines that follow.
  assert.ok(off < ask.indexOf('if (givesRowBack(passed, rowOnly)) {'))
  assert.ok(off < ask.indexOf('if (disposed || !res || !res.show || !res.message || passed) {'))
  // The answer is the visitor's it was asked for, as test 1's.
  assert.match(ask, /if \(!\(trigger === 'form_left' \|\| afterCard \|\| adsRecovery\) \|\| stillVisitor\(askedFor\)\) return false/)
})
