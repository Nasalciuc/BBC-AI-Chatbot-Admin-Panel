/**
 * The site's hold after a refused send (16 Dec 2026, the site's "contact-step" test): nothing the chat opens by itself
 * comes over the form until the time the site wrote on the window. The rule tested directly; its place in the moments'
 * clock pinned on the source, as the other wirings are (ads-recovery.test.mjs).
 *
 * Plain .mjs + strip-types import: the widget's zero-dep test pattern.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { SITE_HOLD_KEY, SITE_HOLD_MAX_MS, siteHolds } from '../src/siteHold.ts'

const hook = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', 'src', 'proactive.ts'), 'utf8')
const NOW = 1_765_900_000_000
const held = (until) => siteHolds({ [SITE_HOLD_KEY]: until }, NOW)

test('the name the site writes (src/scripts/prompt-hold.ts there)', () => {
  assert.equal(SITE_HOLD_KEY, '__bbcHoldPopupsUntil')
})

test('holds until the time the site wrote, and not a moment longer', () => {
  assert.equal(held(NOW + 30_000), true)
  assert.equal(held(NOW + 1), true)
  assert.equal(held(NOW), false)
  assert.equal(held(NOW - 1), false)
})

test('a page that never writes it holds nothing', () => {
  assert.equal(siteHolds({}, NOW), false)
  assert.equal(siteHolds(null, NOW), false)
  assert.equal(siteHolds(undefined, NOW), false) // node has no window
})

test('a value that is no time of the next minute does not silence the chat', () => {
  assert.equal(held(NOW + SITE_HOLD_MAX_MS), true)
  for (const bad of [NOW + SITE_HOLD_MAX_MS + 1, NOW * 1000, Infinity, NaN, String(NOW + 30_000), true, null, {}]) {
    assert.equal(held(bad), false, String(bad))
  }
})

test('read at every look of the moments\' clock, before any moment is asked', () => {
  const from = hook.indexOf('const evaluate = () => {')
  const body = hook.slice(from, hook.indexOf('const cap: AddEventListenerOptions', from))
  const hold = body.indexOf('if (siteHolds()) {')
  assert.ok(hold > 0)
  assert.ok(hold < body.indexOf('formLeftDue(Date.now())'), 'before test 1\'s moment')
  assert.ok(hold < body.indexOf('pickTrigger(state)'), 'before every other moment, the row\'s included')
  assert.equal(hook.split('siteHolds()').length - 1, 1, 'one place decides')
  // The hold spends nothing: the moment is still the visit's when it ends.
  const block = body.slice(hold, body.indexOf('}', hold))
  assert.doesNotMatch(block, /fired|ssSet|stopped/)
  assert.match(block, /popups\.open\(\)/)
})
