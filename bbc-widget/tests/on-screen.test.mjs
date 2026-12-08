/**
 * "Shown" means on screen (tracking audit, 7 Dec 2026). Since 27 Nov the site keeps the chat's own window hidden, as its
 * button, while it would lie over a form (html[data-chat-held], set one frame after the window is drawn), and
 * proactive_shown still fired: on computers about 277 sessions a day became about 412, closes about 158 became 52.
 *
 * onScreen.ts tested directly with a stand-in document: the site's rule is played by hand (the attribute on <html>
 * makes the window's computed visibility "hidden"), and the observer is a small stand-in that sees attribute writes.
 *
 * Plain .mjs + strip-types import: the widget's zero-dep test pattern.
 */
import { test, mock, beforeEach, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { CHAT_PANEL, FIRST_LOOK_MS, HELD_ATTR, panelOnScreen, whenOnScreen } from '../src/onScreen.ts'

/** A page with the chat's window drawn (or not) and the site's hold played by hand. */
function page({ drawn = true, held = false, box = { width: 400, height: 680 } } = {}) {
  const attrs = new Set(held ? [HELD_ATTR] : [])
  const observers = new Set()
  const html = {
    hasAttribute: (a) => attrs.has(a),
    toggleAttribute(a, on) {
      if (on) attrs.add(a)
      else attrs.delete(a)
      for (const ob of observers) if (!ob.filter || ob.filter.includes(a)) ob.cb([{ type: 'attributes', attributeName: a }])
    },
  }
  const panel = {
    isConnected: true,
    getBoundingClientRect: () => box,
  }
  class Observer {
    constructor(cb) { this.cb = cb }
    observe(target, opts) {
      assert.equal(target, html, 'the <html> element is what it watches')
      this.filter = opts.attributeFilter
      observers.add(this)
    }
    disconnect() { observers.delete(this) }
  }
  const doc = {
    documentElement: html,
    querySelector: (sel) => (sel === CHAT_PANEL && drawn ? panel : null),
    defaultView: {
      // The site's rule: html[data-chat-held] #bbc-widget-root .bw-panel { visibility: hidden !important }.
      getComputedStyle: () => ({ visibility: attrs.has(HELD_ATTR) ? 'hidden' : 'visible' }),
      MutationObserver: Observer,
    },
  }
  return { doc, html, panel, observers, hold: (on) => html.toggleAttribute(HELD_ATTR, on) }
}

function calls() {
  const seen = []
  let held = 0
  return { seen, get held() { return held }, onSeen: (ms) => seen.push(ms), onHeld: () => { held++ } }
}

let clock = 0
const now = () => clock

beforeEach(() => {
  clock = 1_000
  mock.timers.enable({ apis: ['setTimeout'] })
})
afterEach(() => mock.timers.reset())

const wait = (ms) => { clock += ms; mock.timers.tick(ms) }

// ── panelOnScreen ─────────────────────────────────────────────────────────────────────────────────────────────────

test('the window is on screen when it is drawn, has a box and is not hidden', () => {
  assert.equal(panelOnScreen(page().doc), true)
  assert.equal(panelOnScreen(page({ held: true }).doc), false, 'the site holds it')
  assert.equal(panelOnScreen(page({ drawn: false }).doc), false, 'not drawn')
  assert.equal(panelOnScreen(page({ box: { width: 0, height: 0 } }).doc), false, 'display: none (the chat closed)')
  const p = page()
  p.panel.isConnected = false
  assert.equal(panelOnScreen(p.doc), false, 'taken off the page')
})

test('a document that cannot be read says nothing is on screen', () => {
  assert.equal(panelOnScreen({ querySelector: () => { throw new Error('sandboxed') } }), false)
})

// ── whenOnScreen ──────────────────────────────────────────────────────────────────────────────────────────────────

test('visible at the first look: seen(0) once, held never', () => {
  const p = page()
  const c = calls()
  whenOnScreen(p.doc, c.onSeen, c.onHeld, { now })
  wait(FIRST_LOOK_MS - 1)
  assert.deepEqual(c.seen, [], 'nothing before the first look')
  wait(1)
  assert.deepEqual(c.seen, [0])
  assert.equal(c.held, 0)
  assert.equal(p.observers.size, 0, 'nothing left watching')
})

test('the site holds it one frame after it is drawn: the first look waits for that', () => {
  const p = page()
  const c = calls()
  whenOnScreen(p.doc, c.onSeen, c.onHeld, { now })
  wait(16)
  p.hold(true)                     // corner-away.ts, a frame later
  wait(FIRST_LOOK_MS)
  assert.deepEqual(c.seen, [])
  assert.equal(c.held, 1)
})

test('hidden, then the site lets it show: held once, then seen once with the time it was held', () => {
  const p = page({ held: true })
  const c = calls()
  whenOnScreen(p.doc, c.onSeen, c.onHeld, { now })
  wait(FIRST_LOOK_MS)
  assert.equal(c.held, 1)
  assert.deepEqual(c.seen, [])
  clock += 5_000
  p.hold(false)                    // the form was scrolled away, or the visitor pressed the waiting button
  assert.deepEqual(c.seen, [5_000])
  assert.equal(c.held, 1)
  assert.equal(p.observers.size, 0, 'it stops watching once seen')
})

test('hidden and stopped (dismissed, retired, replaced): held once, seen never', () => {
  const p = page({ held: true })
  const c = calls()
  const stop = whenOnScreen(p.doc, c.onSeen, c.onHeld, { now })
  wait(FIRST_LOOK_MS)
  stop()
  p.hold(false)
  wait(10_000)
  assert.deepEqual(c.seen, [])
  assert.equal(c.held, 1)
  assert.equal(p.observers.size, 0)
})

test('stopped before the first look: nothing at all', () => {
  const p = page({ held: true })
  const c = calls()
  const stop = whenOnScreen(p.doc, c.onSeen, c.onHeld, { now })
  stop()
  wait(FIRST_LOOK_MS * 2)
  assert.deepEqual(c.seen, [])
  assert.equal(c.held, 0)
})

test('visible, then hidden again later: seen stays at one call', () => {
  const p = page()
  const c = calls()
  whenOnScreen(p.doc, c.onSeen, c.onHeld, { now })
  wait(FIRST_LOOK_MS)
  p.hold(true)
  p.hold(false)
  p.hold(true)
  assert.deepEqual(c.seen, [0])
  assert.equal(c.held, 0)
})

test('held, and the window closes before the site lets it go: no "shown" for a window nobody saw', () => {
  const p = page({ held: true })
  const c = calls()
  whenOnScreen(p.doc, c.onSeen, c.onHeld, { now })
  wait(FIRST_LOOK_MS)
  p.panel.getBoundingClientRect = () => ({ width: 0, height: 0 })   // the chat closed it (display: none)
  p.hold(false)                    // the site lets go, as the window is gone
  assert.deepEqual(c.seen, [])
  assert.equal(c.held, 1)
})

test('only the hold attribute is followed', () => {
  const p = page({ held: true })
  const c = calls()
  whenOnScreen(p.doc, c.onSeen, c.onHeld, { now })
  wait(FIRST_LOOK_MS)
  const [ob] = p.observers
  assert.deepEqual(ob.filter, [HELD_ATTR])
})
