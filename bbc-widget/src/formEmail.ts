/**
 * The row beside the quote form shows the email the visitor has already typed in that form (3 Dec 2026).
 *
 * Between 26 Nov and 2 Dec the row's "Send me fares" was pressed in 90 visits, and in 38 of them (BBC 34) before its
 * own field was ever touched: the visitor had typed their contact in the form above, or was told "One is enough: just
 * your email" about an email the form already held, and pressed the nearest button that promised fares. The row said
 * "Enter your email or mobile number" under an empty field, and 18 of the 38 sent nothing after it (the site kept an
 * unfinished request of its own for 2 of them). Every one of the 52 visitors who went into the row's field first and
 * then pressed got their contact through.
 *
 * So the row's field holds the form's email until the visitor types in the row themselves: in the row that asks for
 * an email or for either contact, never in the one that asks for a mobile number (a number typed without its country
 * is placed by a guess the visitor should see first, channel.ts rowShowsCountry). It is read in the browser and shown
 * in the row's own field; it leaves the page only when the visitor presses "Send me fares" with it there to see, as
 * what they type there does (the handover plan of 2 Dec: an email from the form is reused with the client's own
 * confirmation). An email the row had not shown yet when it was pressed is shown first, and sent at the next press.
 * Nothing of it is in any event.
 *
 * No imports but a type: the tests run it in node. The two readings it stands on are handed to it (FormRow.tsx).
 */
import type { RowField } from './channel'

/** One field of a form, as far as the row reads it. */
export interface FormField {
  type?: string | null; autocomplete?: string | null; name?: string | null; id?: string | null
  value?: string | null; disabled?: boolean
}

/** How a field's kind and an email are read: what the page calls the field (siteSignals kindOfField) and the email
 *  the server keeps as it is typed (channel.ts validEmail). */
export interface EmailReaders {
  kind: (autocomplete?: unknown, ...names: unknown[]) => string | null
  valid: (value: string) => string | null
}

/** The row follows the form's email unless it asks for a mobile number. */
export function rowFollowsForm(field: RowField): boolean {
  return field !== 'sms'
}

// The kinds of input a visitor types an email in. Never a hidden or a password field, whatever it is called.
const TYPED_IN = new Set(['email', 'text', 'search', ''])

/** The email the form holds: the first of its email fields (by their type, else by what the page calls them)
 *  whose value the row itself would send, else nothing. */
export function emailOf(fields: Iterable<FormField>, read: EmailReaders): string {
  for (const f of fields) {
    const type = (f.type || '').toLowerCase()
    if (f.disabled || !TYPED_IN.has(type)) continue
    if (type !== 'email' && read.kind(f.autocomplete, f.name, f.id) !== 'email') continue
    const email = read.valid(f.value || '')
    if (email) return email
  }
  return ''
}

/** The email in the site's form now. The row's own field is no part of it: it lives in a tree of its own. */
export function formEmail(form: HTMLFormElement, read: EmailReaders): string {
  try {
    const fields: FormField[] = []
    for (const el of Array.from(form.elements)) {
      if (!(el instanceof HTMLInputElement)) continue
      fields.push({
        type: el.type, autocomplete: el.getAttribute('autocomplete'), name: el.name, id: el.id, value: el.value,
        disabled: el.disabled,
      })
    }
    return emailOf(fields, read)
  } catch { return '' /* a form that cannot be read gives the row nothing */ }
}

/** An email the press itself brought into the field is sent by a press at least this long after it was shown:
 *  the second click of a double click is not a visitor who has seen it. */
export const SHOWN_FIRST_MS = 600

/** What the row's field holds, and whose it is: the visitor's own typing (`own`), or the form's email. */
export interface RowValue { value: string; own: boolean }

export function fromForm(email: string): RowValue {
  return { value: email, own: false }
}

/** The visitor typed in the row: from here the field is theirs, emptied or not, and the form is followed no more. */
export function typedInRow(value: string): RowValue {
  return { value, own: true }
}

/** The form's email changed: the row's field follows it unless the visitor has typed there. */
export function heardFromForm(now: RowValue, email: string): RowValue {
  if (now.own || now.value === email) return now
  return fromForm(email)
}
