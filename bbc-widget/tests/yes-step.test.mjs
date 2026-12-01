/**
 * The yes-step test on the Kayak card (30 Nov 2026), and what the contact field now says about itself (Codex's Kayak
 * analysis: of 101 fields that opened by themselves after the yes on BBC phones, 23-29 Nov, 65 sent a contact, and
 * nothing said what the other 36 did in the field).
 *
 * On the TRIP side the server's answer to the yes is one line ("Where should we email your Toronto–Budapest quote?") and
 * the field's button says "Send my request", the width of the field; the NOW side is as it was. The field's events say
 * whether something was typed (or brought at once: autofill, a paste), the sends refused, how the field was left, and
 * whether its button was in the visible area: never what was typed.
 *
 * Pure parts tested directly; the wiring pinned on the source. The server's half is
 * bbc-chatbot-api/tests/test_yes_step_test.py. Every contact here is invented.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { SEND_LABEL_MAX, fetchProactiveOffer } from '../src/api.ts'
import {
  AT_ONCE_CHARS, howFilled, inView, leftForNow, runProps, secondsSince, startRun,
} from '../src/fieldMeasure.ts'
import { keepOpening, readKeptOpening } from '../src/keptOpening.ts'
import { WIDGET_CSS } from '../src/styles.ts'

const SRC = join(dirname(fileURLToPath(import.meta.url)), '..', 'src')
const read = (f) => readFileSync(join(SRC, f), 'utf8')
const chat = read('ChatWindow.tsx')
const hook = read('proactive.ts')

// ── The field's measurements (fieldMeasure.ts) ───────────────────────────────────────────────────────────────────

test('filled: six characters or more at once is the browser or a paste, fewer is typing', () => {
  assert.equal(AT_ONCE_CHARS, 6)
  assert.equal(howFilled('', 'ana.pop@example.com'), 'at_once')
  assert.equal(howFilled('', 'abcdef'), 'at_once')
  assert.equal(howFilled('', 'a'), 'typed')
  assert.equal(howFilled('ana', 'ana.p'), 'typed')
  assert.equal(howFilled('a', 'ana.pop@example.com'), 'at_once', 'a paste over what was typed')
  assert.equal(howFilled('ana.pop@example.com', ''), 'typed', 'deleting is not filling')
  assert.equal(howFilled(undefined, null), 'typed')
})

test('the seconds a field was open: whole, never negative, an hour at most', () => {
  assert.equal(secondsSince(1_000, 13_400), 12)
  assert.equal(secondsSince(1_000, 1_000), 0)
  assert.equal(secondsSince(5_000, 1_000), 0, 'a clock that went back')
  assert.equal(secondsSince(0, 10 * 3_600_000), 3600)
  assert.equal(secondsSince(NaN, 5), 0)
})

test('the button in view: wholly inside the visible area, the keyboard aside', () => {
  // A phone with the keyboard open: 812 px tall, 476 px visible from the top.
  const vv = { offsetTop: 0, height: 476 }
  assert.equal(inView({ top: 400, bottom: 448 }, vv, 812), true)
  assert.equal(inView({ top: 460, bottom: 508 }, vv, 812), false, 'half under the keyboard')
  assert.equal(inView({ top: 700, bottom: 748 }, vv, 812), false, 'under the keyboard')
  // The visible area scrolled down (iOS moves it with the keyboard).
  assert.equal(inView({ top: 700, bottom: 748 }, { offsetTop: 300, height: 476 }, 812), true)
  assert.equal(inView({ top: 250, bottom: 298 }, { offsetTop: 300, height: 476 }, 812), false, 'above it')
  // No visualViewport: the window is what is visible.
  assert.equal(inView({ top: 700, bottom: 748 }, null, 812), true)
  assert.equal(inView({ top: 800, bottom: 848 }, null, 812), false)
  // Nothing read: nothing said.
  assert.equal(inView(null, vv, 812), undefined)
  assert.equal(inView({ top: NaN, bottom: 10 }, vv, 812), undefined)
  assert.equal(inView({ top: 1, bottom: 10 }, { offsetTop: 0, height: 0 }, 0), undefined)
  // A hidden button (the chat minimized while the yes was on its way) has a rectangle of zeros: not on screen, so nothing
  // said, never "in view" because a zero box sits inside a viewport that starts at zero (CodeRabbit #302).
  assert.equal(inView({ top: 0, bottom: 0 }, vv, 812), undefined)
  assert.equal(inView({ top: 0, bottom: 0 }, null, 812), undefined)
  assert.equal(inView({ top: 300, bottom: 300 }, vv, 812), undefined)
  assert.equal(inView({ top: 310, bottom: 300 }, vv, 812), undefined)
  // Control: a button one pixel tall is measured as before.
  assert.equal(inView({ top: 0, bottom: 1 }, vv, 812), true)
})

test('how a field was left: for now with the field still there, or closed', () => {
  assert.equal(leftForNow('chat_closed'), true)
  assert.equal(leftForNow('page_hidden'), true)
  for (const how of ['back', 'switch', 'replaced']) assert.equal(leftForNow(how), false, how)
})

test('every field event says when its field opened, whether anything was typed, the sends refused, the seconds', () => {
  const run = startRun(1_000)
  assert.deepEqual(run, { openedAt: 1_000, typed: false, refused: 0 })
  run.typed = true
  run.refused = 2
  assert.deepEqual(runProps(run, 31_400), { field_at: 1_000, typed: true, refused: 2, secs: 30 })
})

// ── The offer: the side, and the field's button on the TRIP side ─────────────────────────────────────────────────

test('the offer brings the side and the button; anything else is dropped', async () => {
  const realFetch = globalThis.fetch
  let sent = null
  const answer = (extra) => async (url, init) => {
    sent = JSON.parse(init.body)
    return new Response(JSON.stringify({
      show: true, arm: 'proactive', message: 'Hi', quick_replies: ['Yes, email me the fares', 'Not now'], ...extra,
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }
  const ask = () => fetchProactiveOffer('https://api.test', {
    visitor_id: 'visitor-0123456789', trigger: 'kayak', trip: null, site: 'bbc', device: 'phone', opens_field: true,
    send_label: true,
  }, 3500)
  const confirm = (more) => ({
    message: 'Where should we email your Toronto–Budapest quote?', buttons: [{ kind: 'sms', label: 'Text message' }],
    field: 'email', ...more,
  })
  try {
    globalThis.fetch = answer({ confirm: confirm({ send: 'Send my request' }), yes_step: 'trip' })
    const trip = await ask()
    assert.equal(sent.send_label, true, 'the widget says it draws the server\'s button, so it takes part')
    assert.equal(trip.yes_step, 'trip')
    assert.equal(trip.confirm.send, 'Send my request')
    globalThis.fetch = answer({ confirm: confirm({}), yes_step: 'now' })
    const now = await ask()
    assert.equal(now.yes_step, 'now')
    assert.equal(now.confirm.send, undefined)
    // A button with no field to label, a label too long or not a string, a side the widget doesn't know: none.
    for (const odd of [
      { confirm: confirm({ field: undefined, send: 'Send my request' }), yes_step: 'TRIP' },
      { confirm: confirm({ send: 'x'.repeat(SEND_LABEL_MAX + 1) }), yes_step: 'field' },
      { confirm: confirm({ send: 42 }), yes_step: 1 },
      { confirm: confirm({ send: '   ' }) },
    ]) {
      globalThis.fetch = answer(odd)
      const got = await ask()
      assert.equal(got.confirm.send, undefined, JSON.stringify(odd))
      assert.equal(got.yes_step, undefined, JSON.stringify(odd))
    }
  } finally {
    globalThis.fetch = realFetch
  }
})

test('the opening keeps its side and its button across pages; anything else is dropped', () => {
  const o = {
    trigger: 'kayak', message: 'Hi', quickReplies: ['Yes, email me the fares', 'Not now'], trip: null, surface: 'card',
    shownAt: 5, contactTest: 'field', yesStep: 'trip',
    confirm: { message: 'Where should we email your Toronto–Budapest quote?', buttons: [{ kind: 'sms', label: 'Text message' }],
      field: 'email', send: 'Send my request' },
  }
  const back = readKeptOpening(JSON.parse(JSON.stringify(keepOpening(o))))
  assert.deepEqual(back.confirm, o.confirm)
  assert.equal(back.yesStep, 'trip')
  const now = readKeptOpening(JSON.parse(JSON.stringify(keepOpening({ ...o, yesStep: 'now' }))))
  assert.equal(now.yesStep, 'now')
  for (const [confirm, yesStep] of [
    [{ ...o.confirm, field: undefined }, 'agent'],              // a button with no field
    [{ ...o.confirm, send: 'x'.repeat(SEND_LABEL_MAX + 1) }, 'TRIP'],
    [{ ...o.confirm, send: ['Send'] }, null],
  ]) {
    const odd = readKeptOpening({ ...keepOpening(o), confirm, yesStep })
    assert.equal(odd.confirm.send, undefined)
    assert.equal(odd.yesStep, undefined)
  }
})

// ── The wiring ───────────────────────────────────────────────────────────────────────────────────────────────────

test('the widget asks to take part, the side rides on the card\'s events and goes back at /chat/init', () => {
  const ask = hook.slice(hook.indexOf('const res = await fetchProactiveOffer(apiUrl, {'), hook.indexOf('}, OFFER_TIMEOUT_MS, (t) => took.push(t))'))
  assert.match(ask, /opens_field: true,\s+send_label: true,/)
  assert.equal(hook.split('send_label: true').length, 2, 'the moments\' door only: the note is never on the Kayak card')
  assert.match(hook, /\.\.\.\(res\.yes_step \? \{ yesStep: res\.yes_step \} : \{\}\),/)
  // The card's and the field's events carry both tests' sides, from one place.
  assert.match(hook, /\.\.\.\(o\?\.contactTest \? \{ contact_test: o\.contactTest \} : \{\}\),\s+\.\.\.\(o\?\.yesStep \? \{ yes_step: o\.yesStep \} : \{\}\),/)
  assert.match(chat, /\.\.\.\(opening\.yesStep \? \{ yes_step: opening\.yesStep \} : \{\}\),/)
})

test('the field\'s button: the server\'s words the width of the field on the TRIP side, "Send" as it was otherwise', () => {
  assert.match(chat, /const sendLabelRef = useRef\(openingRef\.current\?\.confirm\?\.field \? openingRef\.current\.confirm\.send \|\| '' : ''\)/)
  assert.match(chat, /\{sendLabelRef\.current && \(\s+<button ref=\{channelSendRef\} type="submit" class="bw-channel__send bw-channel__send--wide">\s+\{sendLabelRef\.current\}/)
  assert.match(chat, /\{!sendLabelRef\.current && \(\s+<button ref=\{channelSendRef\} type="submit" class="bw-channel__send">\{w\.send\}<\/button>/)
  // The wide button comes before Back and the other channel.
  const form = chat.slice(chat.indexOf('<form class="bw-channel"'), chat.indexOf('</form>'))
  assert.ok(form.indexOf('bw-channel__send--wide') < form.indexOf('class="bw-channel__actions"'))
  assert.match(WIDGET_CSS, /\.bw-channel__send--wide \{ width: 100%;/)
})

test('the field says how it went, never what was typed', () => {
  // The first character: typed or at once.
  assert.match(chat, /if \(run && !run\.typed && value\.trim\(\)\) \{\s+run\.typed = true\s+posthog\?\.capture\('chat_channel_typed', \{\s+channel: channelForm, tunnel, filled: howFilled\(channelValue, value\),/)
  // A refused send: its reason and the tries.
  assert.match(chat, /posthog\?\.capture\('chat_channel_refused', \{\s+channel: kind, tunnel, reason, tries: run\?\.refused \?\? 1,/)
  assert.match(chat, /if \(!contact\) return refuse\('phone', w\.badPhone\)/)
  assert.match(chat, /if \(!contact\) return refuse\('email', w\.badEmail\)/)
  // How it was left: Back, the other channel, another answer, the chat closed, the page out of view.
  assert.match(chat, /const closeChannel = \(\) => \{\s+fieldLeft\('back'\)/)
  assert.match(chat, /\/\/ The other channel instead of the one open \("Text me instead"\): the one open is left for it\.\s+if \(channelForm\) fieldLeft\('switch'\)/)
  assert.match(chat, /if \(!owner \|\| autoFieldOwnerRef\.current !== owner\) return\s+\/\/[^\n]*\n\s+fieldLeftRef\.current\('replaced'\)/)
  assert.match(chat, /onClose=\{embedded \? undefined : \(\) => \{\s+fieldLeft\('chat_closed'\)/)
  assert.match(chat, /const onHidden = \(\) => \{ if \(document\.visibilityState === 'hidden'\) fieldLeftRef\.current\('page_hidden'\) \}/)
  // Left for now: once per opening, and the opening goes on (a contact may still come).
  assert.match(chat, /if \(leftForNow\(how\)\) \{\s+if \(run\.away\) return\s+run\.away = true\s+\} else \{\s+fieldRunRef\.current = null\s+\}/)
  // Every field event: the kind of field, never the value or the contact. The field's own (the row beside the refused
  // form sends its given elsewhere, as before).
  const field = chat.slice(chat.indexOf('const fieldScreen = ()'), chat.indexOf('<div class={`bw-compose'))
  for (const ev of ['chat_channel_typed', 'chat_channel_refused', 'chat_channel_left', 'chat_channel_given']) {
    const at = field.indexOf(`capture('${ev}'`)
    assert.ok(at > 0, ev)
    // The call, to its closing line.
    const call = field.slice(at).match(/^[\s\S]*?\n\s*\}\)/)[0]
    assert.doesNotMatch(call, /contact\b|channelValue\b(?!, value)|channelPrice|e164/, ev)
    assert.match(call, /fieldTestRef\.current/, `${ev} carries the tests' sides`)
  }
})

// ── CodeRabbit #303: every opening measured, every event with its opening ─────────────────────────────────────────

test('the field the chat opens on (the card\'s channel, the pill) is measured from its opening, as every other one', () => {
  // openChannel starts a run for every opening it makes; the chat that opens on the field does not go through it.
  assert.match(chat, /fieldRunRef\.current = startRun\(Date\.now\(\)\)\s+posthog\?\.capture\('chat_channel_opened'/)
  assert.match(chat, /\} else if \(o\.firstChannel\) \{[^}]*?fieldRunRef\.current = startRun\(Date\.now\(\)\)\s+requestAnimationFrame/)
  // Only there: an opening with a reply or a contact sends it, and its field (if any) opens through openChannel.
  assert.equal(chat.split('fieldRunRef.current = startRun(Date.now())').length, 3)
})

test('the field taken away by a late answer is said with the field as it is now, not as the send saw it', () => {
  // The send that opened the field by itself holds the render from before the field opened: its fieldLeft would read no
  // field and say nothing. closeAutoField asks the newest one; the owner check stays, so a late answer cannot close a
  // field the visitor opened since.
  const close = chat.slice(chat.indexOf('const closeAutoField = '), chat.indexOf('const submitChannel = '))
  assert.match(close, /if \(!owner \|\| autoFieldOwnerRef\.current !== owner\) return/)
  assert.match(close, /fieldLeftRef\.current\('replaced'\)/)
  assert.doesNotMatch(close, /[^.]fieldLeft\('replaced'\)/)
})

test('every field event carries its opening: field_at, typed, refused, secs (runProps)', () => {
  const field = chat.slice(chat.indexOf('const fieldScreen = ()'), chat.indexOf('<div class={`bw-compose'))
  for (const ev of ['chat_channel_typed', 'chat_channel_refused', 'chat_channel_left', 'chat_channel_given']) {
    const at = field.indexOf(`capture('${ev}'`)
    assert.ok(at > 0, ev)
    const call = field.slice(at).match(/^[\s\S]*?\n\s*\}\)/)[0]
    assert.match(call, /runProps\(run, Date\.now\(\)\)/, `${ev} carries its opening`)
  }
  // The pure part: what runProps gives, read for one opening.
  const run = startRun(1_000)
  run.typed = true
  run.refused = 2
  assert.deepEqual(runProps(run, 13_400), { field_at: 1_000, typed: true, refused: 2, secs: 12 })
})
