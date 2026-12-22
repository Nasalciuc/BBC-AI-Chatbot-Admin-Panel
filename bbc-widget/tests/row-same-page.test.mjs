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
const {
  ROW_SAME_PAGE_OFF_ARM, ROW_SAME_PAGE_NONE_ARM, noteRowSamePage, rowSamePageRunning, opensRowOnPage,
  resetRowSamePageForTests, samePageAsks, samePageNo, samePageWidthHolds, skipsOlderRefusal,
} = rowSamePage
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

test('this test\'s own "no": the off arm\'s and the stopped test\'s, nothing else', () => {
  assert.equal(ROW_SAME_PAGE_NONE_ARM, 'row_same_page_none')
  assert.equal(samePageNo({ show: false, arm: ROW_SAME_PAGE_OFF_ARM }), true)
  // The test switched off after this page's watch started: its "no" spends no chance either.
  assert.equal(samePageNo({ show: false, arm: ROW_SAME_PAGE_NONE_ARM }), true)
  // The branches not taken: the "on" arm's row, any other "no" (the control side, the quote moment off), no answer.
  assert.equal(samePageNo({ show: true, arm: 'row_same_page_on' }), false)
  assert.equal(samePageNo({ show: true, arm: ROW_SAME_PAGE_OFF_ARM }), false)
  for (const arm of ['control', 'off', 'trigger_off', 'proactive', undefined]) {
    assert.equal(samePageNo({ show: false, arm }), false, String(arm))
  }
  assert.equal(samePageNo(null), false)
  assert.equal(samePageNo(undefined), false)
})

test('the row on the card\'s page is a phone\'s and is asked once after its "no"; a later page\'s row keeps neither rule', () => {
  const page = { rowOnly: true, samePage: true, phone: true, answered: false }
  assert.equal(samePageAsks(page), true)
  // Asked once a page after this test's "no".
  assert.equal(samePageAsks({ ...page, answered: true }), false)
  // A window turned or widened past a phone's width since the card showed.
  assert.equal(samePageAsks({ ...page, phone: false }), false)
  assert.equal(samePageWidthHolds({ rowOnly: true, samePage: true, phone: false }), false)
  // The row's second chance on a later page is not this test's: asked at a computer's width, as before the test.
  assert.equal(samePageAsks({ rowOnly: true, samePage: false, phone: false, answered: false }), true)
  assert.equal(samePageWidthHolds({ rowOnly: true, samePage: false, phone: false }), true)
  // A watch that is not the row's own is never stopped here, whatever the page remembers.
  for (const phone of [true, false]) {
    for (const answered of [true, false]) {
      for (const samePage of [true, false]) {
        assert.equal(samePageAsks({ rowOnly: false, samePage, phone, answered }), true)
        assert.equal(samePageWidthHolds({ rowOnly: false, samePage, phone }), true)
      }
    }
  }
})

test('a refusal older than the press taken over is not said again; everything else is', () => {
  // The send taken over was pressed at 5000: the site's refusal of an earlier send (its phone) would join its fields.
  assert.equal(skipsOlderRefusal('quote_form_invalid', 3000, 5000), true)
  // The site's word for that press itself comes after it, and a newer send's later still.
  assert.equal(skipsOlderRefusal('quote_form_invalid', 5000, 5000), false)
  assert.equal(skipsOlderRefusal('quote_form_invalid', 5040, 5000), false)
  assert.equal(skipsOlderRefusal('quote_form_invalid', 9000, 5000), false)
  // The stops and every other event are said again, however old.
  for (const name of ['quote_form_submitted', 'contact_clicked', 'quote_form_opened', 'quote_form_failed']) {
    assert.equal(skipsOlderRefusal(name, 3000, 5000), false, name)
  }
  // The branch not taken: a run that took over no press (every run but the row's on the card's page) skips nothing.
  assert.equal(skipsOlderRefusal('quote_form_invalid', 3000, null), false)
  assert.match(hook, /if \(skipsOlderRefusal\(e\.name, e\.at, takenPressAt\)\) continue/)
  assert.match(hook, /press = keptPress\.press\n\s+takenPressAt = keptPress\.press\.at/)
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
  // This test's own "no" (the "off" arm's, or the stopped test's) gives the chance back, where the generic "no" below
  // it would keep it used; so does an answer that comes to a window no longer a phone's. The branch stands before the
  // line that drops every other "no", and the page remembers the answer also when its run has ended.
  const ends = ask.indexOf('const samePageEnds = !passed && (samePageNo(res)')
  const dropped = ask.indexOf('if (disposed || !res || !res.show || !res.message || passed) {')
  assert.ok(ends > 0 && dropped > ends)
  assert.match(ask, /const samePageEnds = !passed && \(samePageNo\(res\)\n\s+\|\| \(!!res\?\.show && trigger === 'quote'\n\s+&& !samePageWidthHolds\(\{ rowOnly, samePage: samePageRef\.current, phone: matches\(PHONE\) \}\)\)\)\n\s+if \(samePageEnds\) samePageOffRef\.current = true\n\s+if \(samePageEnds && !disposed\) \{\n\s+giveBack\(\)\n\s+release\(\)\n\s+return\n\s+\}/)
  // Whether the moment passed while the answer was on its way is read for this test's "no" as for the "on" arm, before
  // the decision is logged (so both say `decision: passed`), and a passed moment never reaches the branch above: it
  // ends as the "on" arm's does. A form pressed again is a new send, asked again (the flag stays down).
  assert.match(ask, /let passed = dropped \?\? [^\n]+\n(?:\s*\/\/[^\n]*\n)*\s+if \(!passed && !disposed && !dropped && samePageNo\(res\)\) \{\n\s+passed = momentPassed\(trigger, before, askedTrip\)\n\s+\}/)
  assert.ok(ask.indexOf('passed = momentPassed(trigger, before, askedTrip)\n      }') < ask.indexOf("posthog?.capture('proactive_eligible'"))
  assert.ok(ends < ask.indexOf('if (givesRowBack(passed, rowOnly)) {'))
  assert.equal(givesRowBack('quote_form', true), true)
  for (const other of [null, 'typing', 'hidden', 'popup', 'chat_opened']) assert.equal(givesRowBack(other, true), false)
  // evaluate asks through one rule (samePageAsks, tested below by what it answers), right after the chance is read.
  const evaluate = hook.slice(hook.indexOf('const evaluate = () => {'), hook.indexOf('const pointerEvents = ['))
  assert.match(evaluate, /if \(rowOnly && !rowAgainNow\(\)\) return\n(?:\s*\/\/[^\n]*\n)*\s+if \(!samePageAsks\(\{\n\s+rowOnly, samePage: samePageRef\.current, phone: matches\(PHONE\), answered: samePageOffRef\.current,\n\s+\}\)\) return/)
  // The form pressed before the watch started again is handed to the new run while it is still on the page.
  assert.match(hook, /keptPressRef\.current = samePageRef\.current && press \? \{ press, refused, refusedUnread \} : null/)
  assert.match(hook, /const keptPress = keptPressRef\.current\n\s+keptPressRef\.current = null\n(?:\s*\/\/[^\n]*\n)*\s+let takenPressAt: number \| null = null\n\s+if \(rowOnly && samePageRef\.current && keptPress\?\.press\?\.form\?\.isConnected\) \{\n\s+press = keptPress\.press\n\s+takenPressAt = keptPress\.press\.at\n\s+refused = keptPress\.refused\n\s+refusedUnread = keptPress\.refusedUnread\n\s+\}/)
  assert.equal(ROW_SAME_PAGE_OFF_ARM, 'row_same_page_off')
  // The request is told apart in api.ts, on its way out: the hook's own request is as it was.
  assert.doesNotMatch(hook, /same_page/)
  assert.match(src('api.ts'), /body: JSON\.stringify\(withCardPage\(withSession\(body\)\)\),/)
})
