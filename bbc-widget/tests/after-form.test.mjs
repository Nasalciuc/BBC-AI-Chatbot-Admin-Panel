/**
 * A contact given in the chat after the visit already sent the quote form is marked (tracking audit, 7 Dec 2026).
 *
 * From 27 Nov to 3 Dec 2026, 57 of 95 computer sessions with `chat_channel_given` had sent the quote form first.
 * `chat_channel_given` now carries `after_form: true` when proactive.ts quoteSentInVisit() says the form was sent in
 * this tab's visit; the key is absent otherwise.
 *
 * The pure part (afterForm.ts) tested directly; the wiring in ChatWindow.tsx pinned on the source (no DOM in these
 * tests). Plain .mjs + strip-types import: the widget's zero-dep test pattern.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterFormProps } from '../src/afterForm.ts'

const SRC = join(dirname(fileURLToPath(import.meta.url)), '..', 'src')
const chat = readFileSync(join(SRC, 'ChatWindow.tsx'), 'utf8')
const hook = readFileSync(join(SRC, 'proactive.ts'), 'utf8')

test('the form was sent before the contact: after_form is true', () => {
  assert.deepEqual(afterFormProps(() => true), { after_form: true })
})

test('no form sent: the key is absent, not false (every chart reads as before)', () => {
  const props = afterFormProps(() => false)
  assert.deepEqual(props, {})
  assert.equal('after_form' in { channel: 'sms', ...props }, false)
})

test('a visit record that cannot be read claims nothing', () => {
  assert.deepEqual(afterFormProps(() => { throw new Error('storage refused') }), {})
})

test('it is read at the moment the contact is given, not when the chat opened', () => {
  let sent = false
  const read = () => afterFormProps(() => sent)
  assert.deepEqual(read(), {})
  sent = true                      // the site's quote_form_submitted came while the chat was open
  assert.deepEqual(read(), { after_form: true })
})

test('all four chat_channel_given captures carry it, through the one helper', () => {
  assert.match(chat, /const afterForm = \(\) => afterFormProps\(quoteSentInVisit\)/)
  // Each call to the line that closes it (as proactive.test.mjs reads payloads).
  const calls = [...chat.matchAll(/capture\('chat_channel_given', \{([\s\S]*?)\n\s*\}\)/g)].map((m) => m[1])
  assert.equal(calls.length, 4)
  for (const call of calls) assert.match(call, /\.\.\.afterForm\(\),\s*$/, call)
  // Nothing else reads the form for this event: one helper, one rule.
  assert.equal(chat.split('afterFormProps(').length - 1, 1)
})

test('quoteSentInVisit is what says the form was sent: this tab\'s visit, the thank-you page, or the site\'s event', () => {
  const fn = hook.slice(hook.indexOf('export function quoteSentInVisit'), hook.indexOf('function rowAgainNow'))
  assert.match(fn, /ssGet\(QUOTE_SENT_KEY\) === '1'/)
  assert.match(fn, /siteEvents\(\)\.some\(e => e\.name === 'quote_form_submitted'\)/)
})

test('nothing personal rides it: the fact alone, never what the form or the field held', () => {
  const src = readFileSync(join(SRC, 'afterForm.ts'), 'utf8')
  assert.doesNotMatch(src.replace(/\/\*\*[\s\S]*?\*\//, ''), /email|phone|name|contact|detail/i)
})
