// The row's second chance on the card's own page (src/rowSamePage.ts; owner's plan of 21 Dec 2026, S1).
// Run: npm test (node --experimental-strip-types).
//
// Pins: off at merge (the server names no arm), nothing here runs and the page that showed a card asks no other
// moment, as before; while the test runs, a phone card that was the visit's first moment starts the watch again once,
// for the row alone; that watch's ask says it is the card's own page, and only that ask does; the "off" arm's "no"
// gives the row's chance back, so the next page may still bring the row as today.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const rowSamePage = await import('../src/rowSamePage.ts')
const { ROW_SAME_PAGE_OFF_ARM, noteRowSamePage, rowSamePageRunning, opensRowOnPage, resetRowSamePageForTests } = rowSamePage
const { withCardPage, noteCardPage, resetCardPageForTests } = await import('../src/api.ts')
const { readConfig } = await import('../src/liveRead.ts')
const { givesRowBack } = await import('../src/triggers.ts')

const src = (f) => readFileSync(new URL(`../src/${f}`, import.meta.url), 'utf8')
const hook = src('proactive.ts')

// A phone's Kayak card, shown by the page's first run, with the test running.
const CARD = {
  running: true, surface: 'card', trigger: 'kayak', row: false, afterCard: false,
  rowOnly: false, formOnly: false, adsRecovery: false, already: false,
}

test('the test runs only while the server names an arm; an answer without one switches it off', () => {
  resetRowSamePageForTests()
  assert.equal(rowSamePageRunning(), false)
  for (const arm of ['on', 'off']) {
    noteRowSamePage(arm)
    assert.equal(rowSamePageRunning(), true, arm)
  }
  for (const none of [undefined, null, '', 'yes', true, 1, 'ON', {}]) {
    noteRowSamePage('on')
    noteRowSamePage(none)
    assert.equal(rowSamePageRunning(), false, String(none))
  }
  // The server's word, read from POST /chat/live: two arms, anything else no arm; it rides on "off" and "later" too.
  assert.equal(readConfig({ enabled: false, row_same_page: 'on' }).row_same_page, 'on')
  assert.equal(readConfig({ later: true, row_same_page: 'off' }).row_same_page, 'off')
  for (const bad of ['yes', true, 1, null]) {
    assert.equal('row_same_page' in readConfig({ enabled: false, row_same_page: bad }), false)
  }
  assert.equal('row_same_page' in readConfig({ enabled: false }), false)
  // live.ts says it at every answer, also one that names no arm (the test switched off meanwhile).
  assert.match(src('live.ts'), /if \(res\.ok\) noteRowSamePage\(cfg\.row_same_page\)/)
  resetRowSamePageForTests()
})

test('whoever listens hears when the test starts or stops running, and only then', () => {
  resetRowSamePageForTests()
  const { onRowSamePage } = rowSamePage
  let heard = 0
  const stop = onRowSamePage(() => { heard++ })
  noteRowSamePage(undefined)  // still off
  assert.equal(heard, 0)
  noteRowSamePage('off')      // the test runs (either arm)
  noteRowSamePage('on')       // still running
  assert.equal(heard, 1)
  noteRowSamePage(undefined)
  assert.equal(heard, 2)
  // One listener that throws never costs the others their word.
  let other = 0
  onRowSamePage(() => { throw new Error('no') })
  onRowSamePage(() => { other++ })
  noteRowSamePage('on')
  assert.equal(other, 1)
  stop()
  noteRowSamePage(undefined)
  assert.equal(heard, 3)
  resetRowSamePageForTests()
})

test('a phone card that was the visit\'s first moment opens the row on its own page, once', () => {
  assert.equal(opensRowOnPage(CARD), true)
  for (const trigger of ['ads', 'social', 'reader', 'gen3', 'exit']) {
    assert.equal(opensRowOnPage({ ...CARD, trigger }), true, trigger)
  }
  // The branches not taken.
  const not = {
    'the test is off': { running: false },
    'this page already started that watch': { already: true },
    'the card was the row itself': { row: true, surface: 'row' },
    'the computer\'s panel (the chat itself; its row is the recovery test\'s)': { surface: 'panel' },
    'the quote form\'s own card: it already answered the refusal': { trigger: 'quote' },
    'test 1\'s card': { trigger: 'form_left' },
    'the note': { trigger: 'note' },
    'test 1\'s row after a card': { afterCard: true },
    'the run was already the row\'s own': { rowOnly: true },
    'test 1\'s form-only round': { formOnly: true },
    'the recovery test\'s run': { adsRecovery: true },
  }
  for (const [why, change] of Object.entries(not)) {
    assert.equal(opensRowOnPage({ ...CARD, ...change }), false, why)
  }
})

test('only the row\'s ask on the card\'s own page says so; every other request goes out as it is', () => {
  resetCardPageForTests()
  const row = { trigger: 'quote', place: 'form', visitor_id: 'v-1' }
  // Before a card showed on this page (and on every page while the test is off): nothing is added.
  assert.equal(withCardPage(row), row)
  noteCardPage()
  assert.deepEqual(withCardPage(row), { ...row, same_page: true })
  // Not the quote card over the page (no form to stand beside), not test 1's row, not the recovery's, no other moment.
  for (const other of [
    { trigger: 'quote' },
    { trigger: 'quote', place: 'form', after_card: true },
    { trigger: 'quote', place: 'form', recovery: 'ads_panel' },
    { trigger: 'kayak', place: 'form' },
    { trigger: 'form_left', place: 'form' },
    { trigger: 'gen3' },
  ]) {
    assert.equal(withCardPage(other), other, JSON.stringify(other))
  }
  resetCardPageForTests()
  assert.equal(withCardPage(row), row)
})

test('wired: the watch starts again after the card, and the off arm keeps its chance for the next page', () => {
  const ask = hook.slice(hook.indexOf('const ask = async'), hook.indexOf('const evaluate = () => {'))
  // Decided where the card is marked shown, after the visit's moment is 'shown' (the new run reads it: rowAgainOpen).
  assert.match(ask, /if \(row\) ssSet\(ROW_AGAIN_KEY, 'used'\)\n\s+const samePageCard = \{\n\s+surface, trigger, row, afterCard, rowOnly, formOnly, adsRecovery, already: samePageRef\.current,\n\s+\}\n\s+if \(opensRowOnPage\(\{ \.\.\.samePageCard, running: rowSamePageRunning\(\) \}\)\) \{\n(?:\s*\/\/[^\n]*\n)*\s+samePageRef\.current = true\n\s+noteCardPage\(\)\n\s+setRowWatch\(n => n \+ 1\)\n\s+\}/)
  // A card that showed before /chat/live said whether the test runs: only the server's word is missing, and the watch
  // starts when it names an arm, once a page as the other (CodeRabbit #340).
  assert.match(ask, /\} else if \(opensRowOnPage\(\{ \.\.\.samePageCard, running: true \}\)\) \{\n(?:\s*\/\/[^\n]*\n)*\s+samePageWaitsRef\.current = true\n\s+\}/)
  assert.match(hook, /useEffect\(\(\) => onRowSamePage\(\(\) => \{\n\s+if \(!rowSamePageRunning\(\) \|\| !samePageWaitsRef\.current \|\| samePageRef\.current\) return\n\s+samePageWaitsRef\.current = false\n\s+samePageRef\.current = true\n\s+noteCardPage\(\)\n\s+setRowWatch\(n => n \+ 1\)\n\s+\}\), \[\]\)/)
  // The run starts again because `rowWatch` is one of its dependencies; nothing else changes it.
  assert.match(hook, /\}, \[allowed, rowAgain, step, apiUrl, recoveryOpen, embedded, rowWatch\]\)/)
  assert.equal(hook.split('setRowWatch(').length - 1, 2)
  // The new run decides at its start what it watches for, as a new page's does: nothing of that is new.
  assert.match(hook, /const rowChance = rowAgain && rowAgainNow\(\)/)
  assert.match(hook, /const rowOnly = rowChance && !formOnly/)
  // The off arm: a "no" by that name gives the chance back (the generic "no" below it would keep it used), and the
  // branch stands before the line that drops every other "no".
  const off = ask.indexOf('res.arm === ROW_SAME_PAGE_OFF_ARM')
  const dropped = ask.indexOf('if (disposed || !res || !res.show || !res.message || passed) {')
  assert.ok(off > 0 && dropped > off)
  assert.match(ask, /if \(!disposed && !passed && res && !res\.show && res\.arm === ROW_SAME_PAGE_OFF_ARM\) \{\n(?:\s*\/\/[^\n]*\n)*\s+samePageOffRef\.current = true\n\s+giveBack\(\)\n\s+release\(\)\n\s+return\n\s+\}/)
  // Whether the moment passed while the answer was on its way is read for the "off" arm as for the "on" arm, before
  // the decision is logged (so both say `decision: passed`), and a passed moment never reaches the off branch: it
  // ends as the "on" arm's does. A form pressed again is a new send, asked again (the flag stays down).
  assert.match(ask, /let passed = dropped \?\? [^\n]+\n(?:\s*\/\/[^\n]*\n)*\s+if \(!passed && !disposed && !dropped && !!res && !res\.show && res\.arm === ROW_SAME_PAGE_OFF_ARM\) \{\n\s+passed = momentPassed\(trigger, before, askedTrip\)\n\s+\}/)
  assert.ok(ask.indexOf('passed = momentPassed(trigger, before, askedTrip)\n      }') < ask.indexOf("posthog?.capture('proactive_eligible'"))
  assert.ok(off < ask.indexOf('if (givesRowBack(passed, rowOnly)) {'))
  assert.equal(givesRowBack('quote_form', true), true)
  for (const other of [null, 'typing', 'hidden', 'popup', 'chat_opened']) assert.equal(givesRowBack(other, true), false)
  // The chance given back and the refusal still standing, the next tick would ask and count again: this page asks no
  // more after that answer (CodeRabbit #340); the next page starts with the chance free.
  const evaluate = hook.slice(hook.indexOf('const evaluate = () => {'), hook.indexOf('const pointerEvents = ['))
  assert.match(evaluate, /if \(rowOnly && !rowAgainNow\(\)\) return\n(?:\s*\/\/[^\n]*\n)*\s+if \(rowOnly && samePageOffRef\.current\) return/)
  // A phone's test: a window no longer a phone's width asks for no row on the card's page; the next page's second
  // chance (samePageRef false there) is asked on any width, as before the test.
  assert.match(evaluate, /if \(rowOnly && samePageRef\.current && !matches\(PHONE\)\) return/)
  assert.doesNotMatch(evaluate, /if \(rowOnly && !matches\(PHONE\)\) return/)
  assert.equal(ROW_SAME_PAGE_OFF_ARM, 'row_same_page_off')
  // The request is told apart in api.ts, on its way out: the hook's own request is as it was.
  assert.doesNotMatch(hook, /same_page/)
  assert.match(src('api.ts'), /body: JSON\.stringify\(withCardPage\(withSession\(body\)\)\),/)
})
