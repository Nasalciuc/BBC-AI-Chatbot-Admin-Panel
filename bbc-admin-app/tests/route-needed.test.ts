// The card says at once what is still needed, and offers the one e-mail to send (Codex on #3977, 30 Nov 2026).
// #3977 left an e-mail 3 seconds in and closed the window 55 seconds later: the card said nothing until a summary that
// never came, and the agent had an e-mail, no route, and only the page's Amsterdam. And the cabins the agent confirms
// (the owner, 30 Nov 2026): a cabin priced to compare, and cabins by traveller or leg in the client's words.
// Runs with: node --experimental-strip-types --test tests/route-needed.test.ts

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import type { Conversation, Lead } from '../src/lib/types.ts'
import { needsLine, suggestedEmail, tripRows } from '../src/features/chats/view.ts'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const panel = readFileSync(join(root, 'src/features/chats/components/details-panel.tsx'), 'utf-8')

const AMSTERDAM = { proactive_trip: { source: 'ads', destination_code: 'AMS', destination_name: 'Amsterdam', cabin: 'business' } }

function conv(over: Partial<Conversation> = {}): Conversation {
  return {
    id: 'c1', tunnel: 'sales', mode: 'ai', status: 'active', visitor_name: null, visitor_email: 'ana@example.com',
    visitor_phone: null, assigned_agent_id: null, message_count: 2, ai_cost_total: 0, created_at: '2026-11-30T17:00:00Z',
    updated_at: '2026-11-30T17:01:00Z', closed_at: null, metadata: AMSTERDAM, ...over,
  } as Conversation
}

function lead(over: Partial<Lead> = {}): Lead {
  return {
    id: 'L1', conversation_id: 'c1', trip_type: 'round_trip', cabin_class: 'business', passengers: null,
    origin_code: null, destination_code: null, departure_date: null, return_date: null, intent_signals: {}, notes: '',
    ...over,
  } as Lead
}

test('the status line: e-mail saved, route needed, the page’s destination (#3977)', () => {
  assert.equal(needsLine(conv(), lead()), 'Email saved · Route needed · Amsterdam from page')
  // No lead yet reads the same.
  assert.equal(needsLine(conv(), null), 'Email saved · Route needed · Amsterdam from page')
  // The side still needed, once the other is said; the page's place once the client said a destination is no hint.
  assert.equal(needsLine(conv(), lead({ destination_code: 'AMS' })), 'Email saved · Departure city needed')
  assert.equal(needsLine(conv(), lead({ origin_code: 'BOS' })), 'Email saved · Destination needed · Amsterdam from page')
  // The contact as held.
  assert.equal(needsLine(conv({ visitor_phone: '+1 312 555 0100' }), lead()), 'Email and phone saved · Route needed · Amsterdam from page')
  assert.equal(needsLine(conv({ visitor_email: null, visitor_phone: '+1 312 555 0100', metadata: {} }), lead()), 'Phone saved · Route needed')
  assert.equal(
    needsLine(conv({ visitor_email: null, metadata: { phone_to_check: '0412 345 678' } }), lead()),
    'Number to check saved · Route needed',
  )
  assert.equal(needsLine(conv({ visitor_email: null, metadata: {} }), lead()), 'No contact yet · Route needed')
})

test('control: no status line once the route is known, nor on a support chat', () => {
  assert.equal(needsLine(conv(), lead({ origin_code: 'BOS', destination_code: 'AMS' })), '')
  assert.equal(needsLine(conv({ tunnel: 'support' }), lead()), '')
})

test('the suggested e-mail: the page’s destination offered, never taken as said', () => {
  const mail = suggestedEmail(conv(), lead())
  assert.ok(mail)
  assert.equal(
    mail.body,
    'Hi, thanks for requesting fares. If Amsterdam is your destination, just reply with your departure city and '
      + 'approximate dates, for example “Boston, May 12–20.” If it’s a different trip, send me the route and I’ll '
      + 'check that instead.',
  )
  assert.equal(mail.subject, 'Your fare request')
  assert.equal(
    mail.href,
    `mailto:ana@example.com?subject=${encodeURIComponent('Your fare request')}&body=${encodeURIComponent(mail.body)}`,
  )
})

test('the suggested e-mail asks only what is missing', () => {
  // The destination said in the chat, by the page's name when it is the same place.
  assert.equal(
    suggestedEmail(conv(), lead({ destination_code: 'AMS' }))?.body,
    'Hi, thanks for requesting fares to Amsterdam. Just reply with your departure city and approximate dates, for '
      + 'example “Boston, May 12–20.”',
  )
  // Dates known: none asked.
  assert.equal(
    suggestedEmail(conv(), lead({ destination_code: 'AMS', departure_date: '2027-05-12' }))?.body,
    'Hi, thanks for requesting fares to Amsterdam. Just reply with your departure city, for example “Boston.”',
  )
  // No page, no route: the route and the dates.
  assert.equal(
    suggestedEmail(conv({ metadata: {} }), lead())?.body,
    'Hi, thanks for requesting fares. Just reply with your route and approximate dates, for example “Boston to '
      + 'Rome, May 12–20.”',
  )
  // The departure city known, the page's destination offered: only the dates.
  assert.equal(
    suggestedEmail(conv(), lead({ origin_code: 'BOS' }))?.body,
    'Hi, thanks for requesting fares. If Amsterdam is your destination, just reply with your approximate dates, for '
      + 'example “May 12–20.” If it’s a different trip, send me the route and I’ll check that instead.',
  )
  // No example the client could not send as it is: no "Boston" for a trip to Boston.
  const boston = { proactive_trip: { destination_code: 'BOS', destination_name: 'Boston' } }
  assert.match(suggestedEmail(conv({ metadata: boston }), lead())?.body ?? '', /for example “Chicago, May 12–20\.”/)
})

test('control: no suggested e-mail without an e-mail, on support, or once the route is known', () => {
  assert.equal(suggestedEmail(conv({ visitor_email: null }), lead()), null)
  assert.equal(suggestedEmail(conv({ tunnel: 'support' }), lead()), null)
  assert.equal(suggestedEmail(conv(), lead({ origin_code: 'BOS', destination_code: 'AMS' })), null)
})

test('a masked or odd address gets the text and no mailto link', () => {
  assert.equal(suggestedEmail(conv({ visitor_email: 'a***@example.com' }), lead())?.href, '')
  assert.equal(suggestedEmail(conv({ visitor_email: 'ana@example.com?bcc=x@y.z' }), lead())?.href, '')
  assert.ok(suggestedEmail(conv({ visitor_email: 'a***@example.com' }), lead())?.body)
})

test('the card shows both at once, before any summary', () => {
  assert.match(panel, /const needs = needsLine\(conv, lead\)/)
  assert.match(panel, /const mail = suggestedEmail\(conv, lead\)/)
  // The line stands outside the fold's open state, like the Trip card's route; the e-mail inside it.
  assert.match(panel, /\{needs && <p className='[^']*font-bold[^']*'>\{needs\}<\/p>\}\s*\{isOpen\('ai'\) &&/)
  assert.match(panel, /\{isOpen\('ai'\) && mail && \(/)
  assert.match(panel, /<CopyButton text=\{mail\.body\} what='E-mail text' \/>/)
  assert.match(panel, /\{mail\.href && \(\s*<a href=\{mail\.href\}/)
})

test('trip rows: a cabin priced to compare, and cabins by traveller or leg in the client’s words', () => {
  const rows = tripRows(lead({ origin_code: 'JFK', destination_code: 'LHR' }), {
    cabin_alternative: 'Premium Economy', cabin_compare: 'Economy', cabin_mix: '1 business and 2 economy',
  })
  const pairs = rows.map((r) => [r.label, r.value])
  assert.deepEqual(
    pairs.filter(([l]) => ['Cabin', 'Also OK', 'Compare', 'Cabins'].includes(l)),
    [['Cabin', 'Business'], ['Also OK', 'Premium Economy'], ['Compare', 'Economy'], ['Cabins', '1 business and 2 economy']],
  )
  assert.deepEqual(rows.find((r) => r.label === 'Cabins')?.copy, { text: '1 business and 2 economy', what: 'Cabins' })
  // Nothing said, nothing shown.
  assert.equal(tripRows(lead(), {}).some((r) => r.label === 'Compare' || r.label === 'Cabins'), false)
})
