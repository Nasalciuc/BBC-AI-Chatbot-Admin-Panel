// The row beside the quote form, step by step (the handover plan of 2 Dec 2026, part 4): on the page, on the screen,
// its field, each press (src/rowSteps.ts), and its wiring in FormRow.tsx (pinned on the source: no DOM in these
// tests; the browser runs are in the pull request). Measured only: nothing the visitor sees changes.

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  MAX_SENDS, PROBES, SEEN_EVERY_MS, SEEN_READS, SEEN_SHARE, SETTLE_MS, inBand, keyboardUp, offScreenPx, probeHeights,
  rowCovered, rowInView, rowSteps, screenBand, sendResult, shareOnScreen,
} from '../src/rowSteps.ts'
import { eventToken } from '../src/visitsRead.ts'

const here = dirname(fileURLToPath(import.meta.url))
const row = readFileSync(join(here, '..', 'src', 'FormRow.tsx'), 'utf8')
const WINDOW = { top: 0, height: 800 }

test('the screen is the visual viewport when the browser has one: the keyboard shrinks it', () => {
  assert.deepEqual(screenBand(null, 800), { top: 0, height: 800 })
  assert.deepEqual(screenBand(undefined, 800), { top: 0, height: 800 })
  assert.deepEqual(screenBand({ offsetTop: 0, height: 420 }, 800), { top: 0, height: 420 })
  // Scrolled inside the layout viewport (iOS with the keyboard up): the band starts lower.
  assert.deepEqual(screenBand({ offsetTop: 120, height: 420 }, 800), { top: 120, height: 420 })
  // A viewport that says nothing usable: the window.
  assert.deepEqual(screenBand({ offsetTop: -5, height: 0 }, 800), { top: 0, height: 800 })
  assert.equal(keyboardUp({ height: 420 }, 800), true)
  assert.equal(keyboardUp({ height: 700 }, 800), false)
  assert.equal(keyboardUp(null, 800), false)
  assert.equal(keyboardUp({ height: 0 }, 800), false)
})

test('how much of the row is on the screen, and how far off it is', () => {
  assert.equal(shareOnScreen(300, 400, WINDOW), 1)
  assert.equal(shareOnScreen(760, 860, WINDOW), 0.4)
  assert.equal(shareOnScreen(900, 1000, WINDOW), 0)
  assert.equal(shareOnScreen(-80, 20, WINDOW), 0.2)
  // Behind the keyboard: the same place, a shorter screen.
  assert.equal(shareOnScreen(500, 600, { top: 0, height: 420 }), 0)
  // Nothing to measure is nothing seen.
  assert.equal(shareOnScreen(300, 300, WINDOW), 0)
  assert.equal(shareOnScreen(300, 400, { top: 0, height: 0 }), 0)
  assert.equal(offScreenPx(900, 1000, WINDOW), 100)
  assert.equal(offScreenPx(500, 600, { top: 0, height: 420 }), 80)
  assert.equal(offScreenPx(-120, -20, WINDOW), -20)
  // Any of it showing is not off the screen; right at the edge is just off it.
  assert.equal(offScreenPx(760, 860, WINDOW), 0)
  assert.equal(offScreenPx(800, 900, WINDOW), 1)
  assert.equal(offScreenPx(-100, 0, WINDOW), -1)
})

test('the row is probed down its middle, and counts as in view only where it is the thing drawn', () => {
  assert.equal(PROBES, 4)
  assert.deepEqual(probeHeights(0, 400), [50, 150, 250, 350])
  assert.deepEqual(probeHeights(300, 300), [])
  assert.equal(inBand(50, WINDOW), true)
  assert.equal(inBand(801, WINDOW), false)
  assert.equal(inBand(100, { top: 120, height: 420 }), false)
  const place = { top: 300, bottom: 700, band: WINDOW, keyboard: false, innerHeight: 800 }
  // No probe to go by (a browser that cannot say): the place alone decides.
  assert.equal(rowInView(place), true)
  assert.equal(rowInView({ ...place, probes: 0, drawn: 0 }), true)
  assert.equal(rowInView({ ...place, probes: 4, drawn: 4 }), true)
  assert.equal(rowInView({ ...place, probes: 4, drawn: 2 }), true)
  // On the screen by its place, and something else drawn there (the form's window cut it, a bar lies over it).
  assert.equal(rowInView({ ...place, probes: 4, drawn: 1 }), false)
  assert.equal(rowCovered({ ...place, probes: 4, drawn: 1 }), true)
  assert.equal(rowCovered({ ...place, probes: 4, drawn: 2 }), false)
  // Off the screen is off the screen, not covered.
  const below = { ...place, top: 700, bottom: 1100, probes: 4, drawn: 1 }
  assert.equal(rowInView(below), false)
  assert.equal(rowCovered(below), false)
})

test('a press that sent nothing says why, an empty field apart from a wrong one, never what was typed', () => {
  assert.equal(sendResult('ana@example.com', null), 'ok')
  assert.equal(sendResult('', 'either'), 'empty')
  assert.equal(sendResult('   ', 'email'), 'empty')
  assert.equal(sendResult('ana@', 'email'), 'bad_email')
  assert.equal(sendResult('12345678', 'phone'), 'bad_phone')
  assert.equal(sendResult('123', 'either'), 'bad_either')
})

// One row's place over time, and what was told of it.
function recorder(places) {
  const told = []
  let now = 1_000
  let i = 0
  const steps = rowSteps(
    (step, props) => told.push({ step, ...props }),
    () => {
      const p = places[Math.min(i++, places.length - 1)]
      return p ? { band: WINDOW, keyboard: false, innerHeight: 800, ...p } : null
    },
    () => now,
  )
  return { steps, told, tick: (ms) => { now += ms } }
}

test('a row on the screen once the page has settled is placed in view, and seen after a whole second there', () => {
  const { steps, told, tick } = recorder([{ top: 300, bottom: 380 }])
  tick(SETTLE_MS)
  steps.look()
  assert.deepEqual(told, [{
    step: 'placed', in_view: true, share: 1, covered: false, off_px: 0, keyboard: false, screen_h: 800, window_h: 800,
    row_h: 80, after_s: 1,
  }])
  tick(SEEN_EVERY_MS)
  steps.look()
  assert.equal(told.length, 1)
  tick(SEEN_EVERY_MS)
  steps.look()
  assert.deepEqual(told[1], { step: 'seen', after_s: 2 })
  assert.equal(SEEN_READS, 3)
  assert.equal((SEEN_READS - 1) * SEEN_EVERY_MS, 1_000)
  // Told once each: more reads say nothing new.
  steps.look(); steps.look()
  assert.equal(told.length, 2)
})

test('a row below the fold or behind the keyboard is placed out of view, and seen only once it stays on the screen', () => {
  const below = { top: 900, bottom: 980 }
  const shown = { top: 500, bottom: 580 }
  const { steps, told, tick } = recorder([
    { ...below, keyboard: true, band: { top: 0, height: 420 } }, below, shown, shown, below, shown, shown, shown,
  ])
  tick(SETTLE_MS)
  steps.look()
  assert.deepEqual(told[0], {
    step: 'placed', in_view: false, share: 0, covered: false, off_px: 480, keyboard: true, screen_h: 420,
    window_h: 800, row_h: 80, after_s: 1,
  })
  for (let n = 0; n < 6; n++) { tick(SEEN_EVERY_MS); steps.look() }
  // Two reads on the screen and then off it again is a scroll past, not a look.
  assert.equal(told.length, 1)
  tick(SEEN_EVERY_MS)
  steps.look()
  assert.deepEqual(told[1], { step: 'seen', after_s: 4.5 })
  assert.ok(SEEN_SHARE === 0.5)
})

test('a row cut by the window it lives in, or under a bar, is placed covered, and seen once it is the thing drawn', () => {
  const cut = { top: 300, bottom: 380, probes: 4, drawn: 0 }
  const clear = { top: 300, bottom: 380, probes: 4, drawn: 4 }
  const { steps, told, tick } = recorder([cut, cut, cut, cut, clear, clear, clear])
  tick(SETTLE_MS)
  steps.look()
  assert.equal(told[0].in_view, false)
  assert.equal(told[0].covered, true)
  assert.equal(told[0].share, 1)
  assert.equal(told[0].off_px, 0)
  for (let n = 0; n < 5; n++) { tick(SEEN_EVERY_MS); steps.look() }
  assert.equal(told.length, 1)
  tick(SEEN_EVERY_MS)
  steps.look()
  assert.deepEqual(told[1], { step: 'seen', after_s: 4 })
})

test('a row in a tab in the background is not seen: the second on the screen starts once the visitor is back', () => {
  // CodeRabbit #313: a hidden tab still gives the row its place and answers the probes, so three reads there told
  // "seen" for a row nobody was looking at.
  const there = { top: 300, bottom: 380, probes: 4, drawn: 4 }
  const away = { ...there, visible: false }
  const back = { ...there, visible: true }
  const hidden = recorder([away])
  hidden.tick(SETTLE_MS)
  for (let n = 0; n < 10; n++) { hidden.steps.look(); hidden.tick(SEEN_EVERY_MS) }
  // Placed is still told, as out of view and hidden; the place itself is the row's own.
  assert.deepEqual(hidden.told, [{
    step: 'placed', in_view: false, share: 1, covered: false, off_px: 0, keyboard: false, screen_h: 800, window_h: 800,
    row_h: 80, after_s: 1, hidden: true,
  }])
  // Two reads on the screen, the tab left, then back: the two before do not count toward the second.
  const { steps, told, tick } = recorder([back, back, away, back, back, back])
  tick(SETTLE_MS)
  steps.look()
  assert.equal(told[0].in_view, true)
  assert.equal('hidden' in told[0], false)
  for (let n = 0; n < 4; n++) { tick(SEEN_EVERY_MS); steps.look() }
  assert.equal(told.length, 1)
  tick(SEEN_EVERY_MS)
  steps.look()
  assert.deepEqual(told[1], { step: 'seen', after_s: 3.5 })
  // Hidden and back between two reads (CodeRabbit #313, round 2): no read saw it, and the count still starts over.
  const between = recorder([back])
  between.tick(SETTLE_MS)
  between.steps.look(); between.tick(SEEN_EVERY_MS); between.steps.look()
  between.steps.away()
  between.tick(SEEN_EVERY_MS); between.steps.look()
  assert.deepEqual(between.told.map(t => t.step), ['placed'])
  between.tick(SEEN_EVERY_MS); between.steps.look(); between.tick(SEEN_EVERY_MS); between.steps.look()
  assert.deepEqual(between.told.map(t => t.step), ['placed', 'seen'])
  // The branch not taken: a browser that does not say whether the tab shows is read by the place alone, as before.
  const silent = recorder([there])
  silent.tick(SETTLE_MS)
  for (let n = 0; n < SEEN_READS; n++) { silent.steps.look(); silent.tick(SEEN_EVERY_MS) }
  assert.deepEqual(silent.told.map(t => t.step), ['placed', 'seen'])
})

test('the branch not taken: a row never on the screen is never seen, and a row that is gone tells nothing', () => {
  const never = recorder([{ top: 900, bottom: 980 }])
  for (let n = 0; n < 10; n++) never.steps.look()
  assert.deepEqual(never.told.map(t => t.step), ['placed'])
  const gone = recorder([null])
  gone.steps.look()
  assert.deepEqual(gone.told, [])
  // A page that refuses the read, or a listener that fails, never costs the row.
  const failing = rowSteps(() => { throw new Error('no analytics') }, () => { throw new Error('no layout') })
  failing.look(); failing.focus(); failing.typed(); failing.send('ok')
})

test('the field entered and typed in are told once, each press up to a few, and nothing after the one that went', () => {
  const { steps, told, tick } = recorder([{ top: 300, bottom: 380 }])
  tick(2_300)
  steps.focus(); steps.focus(); steps.typed(); steps.typed()
  assert.deepEqual(told, [{ step: 'focus', after_s: 2.3, led: false }, { step: 'typed', after_s: 2.3 }])
  steps.send('empty'); steps.send('bad_email'); steps.send('ok'); steps.send('ok')
  assert.deepEqual(told.slice(2), [
    { step: 'send', result: 'empty', attempt: 1, after_s: 2.3, given: false },
    { step: 'send', result: 'bad_email', attempt: 2, after_s: 2.3, given: false },
    { step: 'send', result: 'ok', attempt: 3, after_s: 2.3, given: false },
  ])
  const hammered = recorder([{ top: 300, bottom: 380 }])
  for (let n = 0; n < 20; n++) hammered.steps.send('bad_phone')
  assert.equal(hammered.told.length, MAX_SENDS)
})

test('the row tells its steps through one event, with no word of what was typed', () => {
  const tell = row.slice(row.indexOf('const steps = rowSteps('), row.indexOf('render(', row.indexOf('const steps = rowSteps(')))
  assert.match(tell, /posthog\.capture\('proactive_row_step', \{\s+step, trigger: opening\.trigger, row_field: opening\.rowField \?\? 'any', site: brand\.id,\s+device: onPhone\(\) \? 'phone' : 'computer', \.\.\.props,\s+\}\)/)
  assert.doesNotMatch(tell, /value|contact|email|phone:/)
  // The place is the row's own, read against the visual viewport; a row no longer on the page is not read.
  assert.match(tell, /if \(!host\.isConnected\) return null\s+const at = host\.getBoundingClientRect\(\)\s+const visual = window\.visualViewport\s+const band = screenBand\(visual, window\.innerHeight\)/)
  // What is drawn at the row's place is asked only for heights on the screen, and the row's own tree answers as it.
  assert.match(tell, /if \(!inBand\(y, band\)\) continue\s+const el = document\.elementFromPoint\(x, y\)\s+if \(el && \(el === host \|\| host\.contains\(el\)\)\) drawn\+\+/)
  assert.match(tell, /\} catch \{ probes = 0 /)
  // The tab itself is read with the place: a row in a background tab is not on anybody's screen.
  assert.match(tell, /innerHeight: window\.innerHeight, drawn, probes,\n\s+\/\/ [^\n]+\n\s+visible: document\.visibilityState !== 'hidden',/)
  // The press is told before the field's error or the send: "ok" or why not.
  assert.match(row, /const read = readRowContact\(now\.value, COUNTRIES, country\)\n\s+steps\?\.send\(sendResult\(now\.value, 'error' in read \? read\.error : null\), !now\.own && now\.value !== ''\)\n\s+if \('error' in read\) \{/)
  // The cursor the row itself puts in the field (form-email.test.mjs) is told as led there.
  assert.match(row, /onFocus=\{\(\) => steps\?\.focus\(leading\.current\)\}/)
  assert.match(row, /onInput=\{\(e\) => \{ steps\?\.typed\(\); setHeld\(typedInRow\(\(e\.target as HTMLInputElement\)\.value\)\); if \(error\) setError\(''\) \}\}/)
  // Read once the page has settled after the refusal, and no more once the row is taken away; a tab put in the
  // background restarts the count even between two reads.
  assert.match(row, /const startWatch = setTimeout\(\(\) => \{ stopWatch = steps\.watch\(\) \}, SETTLE_MS\)\n/)
  assert.match(row, /const onVisibility = \(\) => \{ if \(document\.visibilityState === 'hidden'\) steps\.away\(\) \}\n\s+document\.addEventListener\('visibilitychange', onVisibility\)\n\s+return \(\) => \{\n\s+clearTimeout\(startWatch\)\n\s+stopWatch\(\)\n\s+document\.removeEventListener\('visibilitychange', onVisibility\)/)
  // The one send stays one (the row's own guard), whatever is measured around it.
  assert.match(row, /if \(sent\) return\s+sent = true\s+onSend\(kind, contact\)/)
})

test('the registry keeps none of it: the steps are for the funnel in PostHog', () => {
  assert.equal(eventToken('proactive_row_step', { step: 'seen' }), null)
})
