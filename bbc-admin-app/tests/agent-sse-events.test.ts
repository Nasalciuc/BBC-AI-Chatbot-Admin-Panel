/**
 * Agent SSE frames are validated once, into a discriminated union.
 * Consumers must never see `unknown`.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { parseAgentSseEvent } from '../src/lib/types.ts'

test('parseAgentSseEvent: each variant becomes a typed object; garbage is null', () => {
  const typing = parseAgentSseEvent({ event: 'typing', is_typing: 1, text: 'hi' })
  assert.deepEqual(typing, { event: 'typing', is_typing: true, text: 'hi' })

  const presence = parseAgentSseEvent({
    event: 'presence',
    widget_open: false,
    widget_presence: 'left',
  })
  assert.equal(presence && 'event' in presence && presence.event, 'presence')
  assert.equal((presence as { widget_open?: boolean }).widget_open, false)

  const chunk = parseAgentSseEvent({ event: 'stream_chunk', delta: 9 })
  assert.deepEqual(chunk, { event: 'stream_chunk', delta: '9' })

  const end = parseAgentSseEvent({
    event: 'stream_end',
    id: 'm1',
    role: 'ai',
    content: 'done',
    created_at: 't',
  })
  assert.equal(end && 'event' in end && end.event, 'stream_end')
  assert.equal((end as { id: string }).id, 'm1')

  const row = parseAgentSseEvent({
    id: 'm2',
    role: 'agent',
    content: 'hello',
    created_at: 't',
  })
  assert.ok(row && !('event' in row))
  assert.equal((row as { id: string }).id, 'm2')

  assert.equal(parseAgentSseEvent(null), null)
  assert.equal(parseAgentSseEvent({}), null)
  assert.equal(parseAgentSseEvent({ event: 'x' }), null)
})

test('parseAgentSseEvent: an unknown event with an id is not a message row', () => {
  assert.equal(parseAgentSseEvent({ event: 'x', id: 'm1' }), null)

  const row = parseAgentSseEvent({ id: 'm1', role: 'agent', content: 'hi' })
  assert.ok(row && !('event' in row))
  assert.equal((row as { id: string }).id, 'm1')
  assert.equal((row as { content: string }).content, 'hi')

  const end = parseAgentSseEvent({
    event: 'stream_end',
    id: 'm1',
    role: 'ai',
    content: 'done',
    created_at: 't',
  })
  assert.equal(end && 'event' in end && end.event, 'stream_end')
  assert.equal((end as { id: string }).id, 'm1')
})

test('parseAgentSseEvent: the blind frame is its own event, never a row', () => {
  assert.deepEqual(parseAgentSseEvent({ event: 'blind' }), { event: 'blind' })
  // Whatever rides along is dropped: the frame says one thing.
  assert.deepEqual(parseAgentSseEvent({ event: 'blind', id: 'm1', content: 'Boston to Dubai' }), { event: 'blind' })
})

test('the open chat swaps to the gate on the blind frame', async () => {
  const { readFileSync } = await import('node:fs')
  const src = readFileSync(new URL('../src/features/chats/detail.tsx', import.meta.url), 'utf8')
  assert.match(
    src,
    /case 'blind':[\s\S]{0,240}invalidateQueries\(\{ queryKey: \['conversation', conversationId\] \}\)/,
    'the frame reloads the chat, and the reload is what shows the gate',
  )
})

test('parseAgentSseEvent: a user row without event is a message row', () => {
  const row = parseAgentSseEvent({ id: 'u1', role: 'user', content: 'hi', created_at: 't' })
  assert.ok(row && !('event' in row))
  assert.equal((row as { role: string }).role, 'user')
  assert.equal((row as { id: string }).id, 'u1')
})

test('parseAgentSseEvent: the contact event names fields, never values', () => {
  assert.deepEqual(parseAgentSseEvent({ event: 'contact', fields: ['visitor_name', 3, 'visitor_email'] }),
    { event: 'contact', fields: ['visitor_name', 'visitor_email'] })
  assert.deepEqual(parseAgentSseEvent({ event: 'contact' }), { event: 'contact', fields: [] })
})

test('parseAgentSseEvent: the lead event names the columns that changed, never their values', () => {
  assert.deepEqual(parseAgentSseEvent({ event: 'lead', fields: ['intent_signals', null, 'notes'] }),
    { event: 'lead', fields: ['intent_signals', 'notes'] })
  assert.deepEqual(parseAgentSseEvent({ event: 'lead' }), { event: 'lead', fields: [] })
  // Anything riding along is dropped: the frame only says what to read again.
  assert.deepEqual(parseAgentSseEvent({ event: 'lead', fields: ['notes'], notes: 'Return from Rome' }),
    { event: 'lead', fields: ['notes'] })
})

test('the open chat reads the trip again on the lead frame', async () => {
  const { readFileSync } = await import('node:fs')
  const src = readFileSync(new URL('../src/features/chats/detail.tsx', import.meta.url), 'utf8')
  assert.match(
    src,
    /case 'lead':[\s\S]{0,320}invalidateQueries\(\{ queryKey: \['conversation', conversationId\] \}\)[\s\S]{0,120}invalidateQueries\(\{ queryKey: \['conversation-details', conversationId\] \}\)/,
    'the Trip card reads conv.lead: the chat is read again, and the old details card with it',
  )
})
