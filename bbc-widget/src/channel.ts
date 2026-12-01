/**
 * Where the agent writes: SMS or email, the client's own contact (owner, 18 Nov 2026: "spune că îi vom
 * scrie, unde: pe email și WhatsApp"; 20 Nov: "peste tot în loc de WhatsApp să fie SMS" — the agents text
 * from the company's number; the client leaves theirs).
 *
 * The buttons come from the server with what each does (`kind`), whatever the language of the label:
 * after the card's yes (SMS, Email, "I'll wait here", Change details — A2), on the card itself and
 * on the pill after "Not now" (C1, C2), beside the refused quote form (D1) and in the message before a
 * contactless client leaves (B1). A mobile number is placed in its country here, the way #3296's was
 * not ("04…" typed in Australia became an impossible US number): with + or 00 it names its own; without,
 * the country picked beside the field (guessed from the browser) and its trunk 0 dropped.
 *
 * The server's buttons are read in api.ts (readButtons). Pure (node-testable): the country list comes in
 * as an argument (countries.ts COUNTRIES).
 */
import type { Country } from './countries'

export type ChannelKind = 'sms' | 'email'
/** The buttons under the dates question after the contact (30 Nov 2026): the server answers each tap. */
export type DatesKind = 'keep_dates' | 'near_dates' | 'change_trip'
export const DATES_KINDS: readonly DatesKind[] = ['keep_dates', 'near_dates', 'change_trip']
export type ButtonKind = ChannelKind | 'wait' | 'change' | DatesKind

export interface ChatButton {
  kind: ButtonKind
  label: string
}

// The IANA zones of the countries most clients write from, when the browser's language names no region.
const TZ_COUNTRY: readonly (readonly [string, string])[] = [
  ['Australia/', 'AU'], ['Pacific/Auckland', 'NZ'], ['Europe/London', 'GB'], ['Europe/Dublin', 'IE'],
  ['Europe/Paris', 'FR'], ['Europe/Berlin', 'DE'], ['Europe/Madrid', 'ES'], ['Europe/Rome', 'IT'],
  ['Europe/Amsterdam', 'NL'], ['Europe/Brussels', 'BE'], ['Europe/Zurich', 'CH'], ['Europe/Stockholm', 'SE'],
  ['Europe/Oslo', 'NO'], ['Europe/Copenhagen', 'DK'], ['Europe/Istanbul', 'TR'], ['Asia/Jerusalem', 'IL'],
  ['Asia/Dubai', 'AE'], ['Asia/Riyadh', 'SA'], ['Asia/Qatar', 'QA'], ['Asia/Kuwait', 'KW'], ['Asia/Kolkata', 'IN'],
  ['Asia/Calcutta', 'IN'], ['Asia/Singapore', 'SG'], ['Asia/Hong_Kong', 'HK'], ['Asia/Tokyo', 'JP'],
  ['Asia/Shanghai', 'CN'], ['Africa/Johannesburg', 'ZA'], ['America/Sao_Paulo', 'BR'], ['America/Mexico_City', 'MX'],
  ['America/Toronto', 'CA'], ['America/Vancouver', 'CA'], ['America/', 'US'],
]

/** The country a number typed without its code most likely belongs to: the browser's region ("en-AU"),
 *  else its time zone, else the first of the list (the US: most of the sites' visitors). */
export function guessCountry(countries: readonly Country[], language: string, tz: string): Country {
  const region = /^[a-z]{2,3}[-_]([A-Za-z]{2})\b/.exec((language || '').trim())?.[1]?.toUpperCase()
  const byRegion = region ? countries.find(c => c.code === region) : undefined
  if (byRegion) return byRegion
  const zone = (tz || '').trim()
  const hit = TZ_COUNTRY.find(([prefix]) => zone === prefix || (prefix.endsWith('/') && zone.startsWith(prefix)))
  return (hit && countries.find(c => c.code === hit[1])) || countries[0]
}

const dialDigits = (c: Country) => c.dial.replace(/\D/g, '')

/** The country whose code a number in E.164 starts with (the longest code wins), or null. */
export function ownerOf(countries: readonly Country[], e164: string): Country | null {
  const digits = (e164 || '').replace(/\D/g, '')
  const fits = countries.filter(c => digits.startsWith(dialDigits(c)))
  return fits.sort((a, b) => dialDigits(b).length - dialDigits(a).length)[0] ?? null
}

/** Where the leading 0 is part of the number, dialled from abroad too: Italy's landlines ("02 1234 5678" is
 *  +39 02 1234 5678). The server keeps the same list (app/services/phone_country.py KEEPS_LEADING_ZERO). */
const KEEPS_LEADING_ZERO = new Set(['39'])

/** The number in E.164 for `country`, or '' when it cannot be one: "+61 412…" and "0061 412…" keep their
 *  own code; "0412 345 678" with Australia picked is +61412345678 (the trunk 0 dropped, but Italy's 0 kept);
 *  ten digits with the US picked are +1… */
export function phoneFor(value: string, country: Country): string {
  const raw = (value || '').trim()
  let digits = raw.replace(/\D/g, '')
  if (digits.length < 6) return ''
  if (raw.startsWith('+')) return `+${digits}`
  if (digits.startsWith('00')) return `+${digits.slice(2)}`
  const dial = dialDigits(country)
  if (dial === '1' && digits.length === 11 && digits.startsWith('1')) return `+${digits}`
  if (dial !== '1' && !KEEPS_LEADING_ZERO.has(dial)) digits = digits.replace(/^0+/, '')
  return `+${dial}${digits}`
}

/** A number the agent can text: placed (phoneFor) and as long as its country's numbers are; a code the
 *  list does not know is taken at 8 to 15 digits. */
export function validPhone(countries: readonly Country[], value: string, country: Country): string | null {
  const e164 = phoneFor(value, country)
  if (!e164) return null
  const owner = ownerOf(countries, e164)
  const digits = e164.slice(1)
  if (!owner) return digits.length >= 8 && digits.length <= 15 ? e164 : null
  const local = digits.length - dialDigits(owner).length
  return local >= owner.minDigits && local <= owner.maxDigits ? e164 : null
}

/** "+61412345678" written for reading: "+61 412 345 678" (the code, then groups of three). */
export function readablePhone(countries: readonly Country[], e164: string): string {
  const owner = ownerOf(countries, e164)
  const dial = owner ? owner.dial : '+'
  const rest = owner ? e164.slice(owner.dial.length) : e164.replace(/^\+/, '')
  const groups = rest.match(/.{1,3}/g) || [rest]
  if (groups.length > 1 && groups[groups.length - 1].length === 1) groups[groups.length - 2] += groups.pop()
  return `${dial}${owner ? ' ' : ''}${groups.join(' ')}`
}

/** An email the server keeps as it is typed (app/pipeline/card_buttons.py channel_email: the same pattern, and the same
 *  cases in both suites): letters, digits and . _ % + - before the @, a letter, digit or _ first; a domain with a dot
 *  and two letters or more after it; 120 characters at most. The field took anything around an @ before 25 Nov: an
 *  email typed with stars went out, the server found none in it, and the model said it was captured. */
const EMAIL = /^[A-Za-z0-9_][A-Za-z0-9._%+-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$/

export function validEmail(value: string): string | null {
  const v = (value || '').trim()
  return v.length <= 120 && EMAIL.test(v) ? v : null
}

/** A contact sent from the channel field is tried once more by itself, this long after its send failed. */
export const CONTACT_RETRY_MS = 2_000

/** Whether a send that failed is tried again by itself: the channel field's contact (the send's button is the
 *  channel), once. #4008 (1 Dec 2026): the email's send failed, the client left without tapping Retry, and the chat
 *  held only their "Yes". Any other send keeps "Not sent. Retry" for the client to decide. */
export function retriesContact(opts?: { button?: string; retried?: boolean } | null): boolean {
  return !!opts && (opts.button === 'sms' || opts.button === 'email') && !opts.retried
}

/** A typed message carries an email the server keeps (validEmail), the sentence's own marks around it set aside
 *  ("Sure: client@example.com."): a contact left in the chat (ChatWindow, proactive.ts markContactLeft). */
export function typedEmail(text: string): boolean {
  return (text || '').split(/\s+/).some(word => validEmail(word.replace(/^[("'<[]+|[)"'>\].,;:!?]+$/g, '')) !== null)
}

/** The field of the row beside the refused quote form (owner, 23 Nov 2026): the contact the visitor already typed
 *  into the form when it refused the other one ("One is enough"), else either. 65 of the visitors refused on 14-22
 *  Nov had given one contact. Read from the kinds of the refused fields (siteSignals FIELD_KINDS), never from what
 *  was typed: a refused phone and no refused email is a visitor who gave the email. */
export type RowField = 'any' | 'email' | 'sms'

export function rowField(refused: readonly string[] | null | undefined): RowField {
  const r = new Set(refused || [])
  if (r.has('phone') && !r.has('email')) return 'email'
  if (r.has('email') && !r.has('phone')) return 'sms'
  return 'any'
}

/** Whether the row shows the country it reads a number with, as the chat's field does (CodeRabbit #279): a number
 *  typed without its own code is placed in that country, and the visitor sees it and can change it. Always on the
 *  mobile-number row; on the others once what is typed looks like a number. A + or 00 names its own country, and
 *  an email needs none. */
export function rowShowsCountry(field: RowField, value: string): boolean {
  const v = (value || '').trim()
  if (v.includes('@') || /^(?:\+|00)/.test(v)) return false
  if (field === 'sms') return true
  return /\d/.test(v) && !/[a-z]/i.test(v)
}

/** What the visitor typed in the row: an email when it has an @, else a mobile number placed as the chat's field
 *  places it (a + or 00 names its own country, else `country`). The field takes either, whatever it asked for. */
export function readRowContact(
  value: string, countries: readonly Country[], country: Country,
): { kind: ChannelKind; contact: string } | { error: 'email' | 'phone' | 'either' } {
  const v = (value || '').trim()
  if (v.includes('@')) {
    const email = validEmail(v)
    return email ? { kind: 'email', contact: email } : { error: 'email' }
  }
  if (v.replace(/\D/g, '').length < 6) return { error: 'either' }
  const e164 = validPhone(countries, v, country)
  return e164 ? { kind: 'sms', contact: readablePhone(countries, e164) } : { error: 'phone' }
}
