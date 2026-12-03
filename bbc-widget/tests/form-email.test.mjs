// The row beside the quote form shows the email the visitor has already typed in that form (src/formEmail.ts), and a
// press that sends nothing puts the cursor in its field (FormRow.tsx, pinned on the source: no DOM in these tests;
// the browser runs are in the pull request). 26 Nov - 2 Dec 2026: "Send me fares" was pressed with the row's own
// field untouched in 38 of 90 visits, and 18 of those sent nothing after it.

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { validEmail } from '../src/channel.ts'
import {
  SHOWN_FIRST_MS, emailOf as readEmail, fromForm, heardFromForm, rowFollowsForm, typedInRow,
} from '../src/formEmail.ts'
import { rowSteps } from '../src/rowSteps.ts'
import { kindOfField } from '../src/siteSignals.ts'

const here = dirname(fileURLToPath(import.meta.url))
const row = readFileSync(join(here, '..', 'src', 'FormRow.tsx'), 'utf8')
const reader = readFileSync(join(here, '..', 'src', 'formEmail.ts'), 'utf8')
// Read as the row reads it: a field's kind from what the page calls it, an email by the rule the server keeps.
const emailOf = (fields) => readEmail(fields, { kind: kindOfField, valid: validEmail })

test('the form\'s email is the first of its email fields the row itself would send', () => {
  // By its type, whatever the page calls it.
  assert.equal(emailOf([{ type: 'email', name: 'x1', value: ' ana@example.com ' }]), 'ana@example.com')
  // A text field the page calls an email: its autocomplete, its name, its id.
  assert.equal(emailOf([{ type: 'text', autocomplete: 'email', value: 'ana@example.com' }]), 'ana@example.com')
  assert.equal(emailOf([{ type: 'text', name: 'contact_email', value: 'ana@example.com' }]), 'ana@example.com')
  assert.equal(emailOf([{ type: '', id: 'Email', value: 'ana@example.com' }]), 'ana@example.com')
  // The first that holds one: a field still empty or half typed is passed over.
  assert.equal(emailOf([
    { type: 'text', name: 'name', value: 'Ana' }, { type: 'email', name: 'email', value: 'ana@' },
    { type: 'email', name: 'email2', value: 'ana@example.com' }, { type: 'tel', name: 'phone', value: '2025550123' },
  ]), 'ana@example.com')
})

test('the branch not taken: nothing the visitor did not type as an email, and nothing the row would refuse', () => {
  assert.equal(emailOf([]), '')
  // An email typed in a field of another kind is not read as the form's email.
  assert.equal(emailOf([{ type: 'text', name: 'name', value: 'ana@example.com' }]), '')
  assert.equal(emailOf([{ type: 'tel', name: 'email', value: 'ana@example.com' }]), '')
  // Never a hidden or a password field, whatever it is called, nor a field switched off.
  assert.equal(emailOf([{ type: 'hidden', name: 'email', value: 'ana@example.com' }]), '')
  assert.equal(emailOf([{ type: 'password', name: 'email', value: 'ana@example.com' }]), '')
  assert.equal(emailOf([{ type: 'email', name: 'email', value: 'ana@example.com', disabled: true }]), '')
  // What the row would answer "Check the email address" to is not shown in it.
  for (const value of ['', '   ', 'ana', 'ana@', 'ana@example', '@example.com', 'ana smith@example.com', null, undefined]) {
    assert.equal(emailOf([{ type: 'email', name: 'email', value }]), '')
  }
})

test('the row that asks for a mobile number never follows the form; the other two do', () => {
  assert.equal(rowFollowsForm('any'), true)
  assert.equal(rowFollowsForm('email'), true)
  assert.equal(rowFollowsForm('sms'), false)
})

test('the field follows the form until the visitor types in the row, and never again after', () => {
  let held = fromForm('')
  assert.deepEqual(held, { value: '', own: false })
  held = heardFromForm(held, 'ana@example.com')
  assert.deepEqual(held, { value: 'ana@example.com', own: false })
  // The same email again changes nothing (the same object: no redraw).
  assert.equal(heardFromForm(held, 'ana@example.com'), held)
  // The visitor corrects it in the form, or empties it: the row follows.
  held = heardFromForm(held, 'ana.b@example.com')
  assert.equal(held.value, 'ana.b@example.com')
  assert.deepEqual(heardFromForm(held, ''), { value: '', own: false })
  // The visitor types in the row: the field is theirs, emptied or not.
  const own = typedInRow('+1 202 555 0123')
  assert.equal(heardFromForm(own, 'ana@example.com'), own)
  const emptied = typedInRow('')
  assert.equal(heardFromForm(emptied, 'ana@example.com'), emptied)
})

test('the field taking the form\'s email is told once, and each press says whether it was pressed with it', () => {
  const told = []
  const steps = rowSteps((step, props) => told.push({ step, ...props }), () => null, () => 5_000)
  steps.given(); steps.given()
  steps.send('ok', true)
  assert.deepEqual(told, [{ step: 'given', after_s: 0 }, { step: 'send', result: 'ok', attempt: 1, after_s: 0, given: true }])
  const typed = []
  rowSteps((step, props) => typed.push({ step, ...props }), () => null, () => 5_000).send('empty')
  assert.equal(typed[0].given, false)
})

test('the row reads the form it sits under, hears the visitor change it, and passes over what happens in the row itself', () => {
  // Heard on the way down (a page that keeps its events to itself is still heard); the row's own events reach the
  // form as its host.
  assert.match(row, /const FOLLOWED = \['input', 'change'\] as const/)
  assert.match(row, /const onForm = \(e: Event\) => \{ if \(e\.target !== host\) for \(const hear of hearers\) hear\(\) \}\n\s+if \(follows\) for \(const type of FOLLOWED\) form\.addEventListener\(type, onForm, true\)/)
  assert.match(row, /const follows = rowFollowsForm\(opening\.rowField \?\? 'any'\)/)
  assert.match(row, /form=\{follows \? \{\n\s+email: \(\) => formEmail\(form, EMAIL_READERS\),\n\s+onChange: \(hear\) => \{ hearers\.add\(hear\); return \(\) => \{ hearers\.delete\(hear\) \} \},\n\s+\} : undefined\}/)
  // Taken away with the row.
  assert.match(row, /for \(const type of FOLLOWED\) form\.removeEventListener\(type, onForm, true\)\n\s+hearers\.clear\(\)/)
  // In the row: the form's email when it comes, then at each change, unless the visitor has typed there.
  assert.match(row, /const follows = !!form && rowFollowsForm\(field\)\n\s+const \[held, setHeld\] = useState<RowValue>\(\(\) => fromForm\(follows \? form!\.email\(\) : ''\)\)/)
  assert.match(row, /return form!\.onChange\(\(\) => \{\n\s+const next = heardFromForm\(heldNow\.current, form!\.email\(\)\)\n\s+if \(next === heldNow\.current\) return\n\s+setHeld\(next\)\n(?:\s+\/\/[^\n]*\n)?\s+setError\(''\)\n\s+\}\)/)
  assert.match(row, /useEffect\(\(\) => \{ if \(!held\.own && held\.value\) steps\?\.given\(\) \}, \[held\]\)/)
  assert.match(row, /const EMAIL_READERS = \{ kind: kindOfField, valid: validEmail \}/)
  // Only the site's own inputs are read: the row's field lives in a tree of its own, outside form.elements.
  assert.match(reader, /for \(const el of Array\.from\(form\.elements\)\) \{\n\s+if \(!\(el instanceof HTMLInputElement\)\) continue/)
})

test('a press sends only what the field showed: an email that comes into it at the press is shown first; a press that sends nothing puts the cursor in the field', () => {
  const send = row.slice(row.indexOf('const send = () => {'), row.indexOf('return (', row.indexOf('const send = () => {')))
  // The form's email as it is at the press (a page can fill its own field without a word of it): shown, not sent.
  assert.match(send, /const now = follows \? heardFromForm\(held, form!\.email\(\)\) : held\n\s+if \(now !== held\) \{\n\s+setHeld\(now\)\n\s+if \(now\.value\) \{\n\s+if \(error\) setError\(''\)\n\s+if \(!shownAt\.current\) steps\?\.send\('filled', true\)\n\s+shownAt\.current = Date\.now\(\)\n\s+return\n\s+\}\n\s+\}/)
  // The second click of a double click is not a visitor who has seen the email: it sends nothing either. Only an
  // email the press brought in waits; one the row showed when it came, or the visitor's own typing, goes at once.
  assert.match(send, /if \(!now\.own && shownAt\.current && Date\.now\(\) - shownAt\.current < SHOWN_FIRST_MS\) return\n\s+shownAt\.current = 0\n\s+const read = readRowContact\(now\.value, COUNTRIES, country\)/)
  assert.ok(SHOWN_FIRST_MS >= 500 && SHOWN_FIRST_MS <= 1000)
  // heardFromForm gives the same object back when nothing changed, so a field already showing the email is sent.
  const shown = fromForm('ana@example.com')
  assert.equal(heardFromForm(shown, 'ana@example.com'), shown)
  assert.notEqual(heardFromForm(fromForm(''), 'ana@example.com'), shown)
  assert.match(send, /if \('error' in read\) \{\n\s+setError\([^\n]+\)\n(?:\s+\/\/[^\n]*\n)+\s+leading\.current = true\n\s+try \{ inputRef\.current\?\.focus\(\) \} finally \{ leading\.current = false \}\n\s+return\n\s+\}\n\s+onSend\(read\.kind, read\.contact\)/)
  assert.match(row, /<input\n\s+ref=\{inputRef\}\n\s+class="bw-row-offer__input"/)
  // What the field holds is never in an event: the press tells its result and one yes or no.
  assert.match(send, /steps\?\.send\(sendResult\(now\.value, 'error' in read \? read\.error : null\), !now\.own && now\.value !== ''\)/)
  assert.doesNotMatch(row.slice(row.indexOf('const steps = rowSteps('), row.indexOf('render(', row.indexOf('const steps = rowSteps('))), /value|email|held/)
})

test('the cursor a press put in the field is told as led there, once, and a visitor already in the field stays the visitor\'s', () => {
  const led = []
  rowSteps((step, props) => led.push({ step, ...props }), () => null, () => 5_000).focus(true)
  assert.deepEqual(led, [{ step: 'focus', after_s: 0, led: true }])
  const own = []
  const steps = rowSteps((step, props) => own.push({ step, ...props }), () => null, () => 5_000)
  steps.focus(); steps.focus(true)
  assert.deepEqual(own, [{ step: 'focus', after_s: 0, led: false }])
})

test('a press that only showed the form\'s email is told as such, and the one that sends it after is the "ok"', () => {
  const told = []
  const steps = rowSteps((step, props) => told.push({ step, ...props }), () => null, () => 5_000)
  steps.send('filled', true); steps.send('ok', true); steps.send('ok', true)
  assert.deepEqual(told.map(t => `${t.result}/${t.attempt}/${t.given}`), ['filled/1/true', 'ok/2/true'])
})

test('on a phone the keyboard\'s own key says what Enter does in the row\'s field', () => {
  assert.match(row, /enterKeyHint="send"/)
  assert.match(row, /onKeyDown=\{\(e\) => \{\n\s+if \(e\.key !== 'Enter'\) return\n\s+e\.preventDefault\(\)\n\s+send\(\)/)
})
