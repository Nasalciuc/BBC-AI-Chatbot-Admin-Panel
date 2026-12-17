import { useState } from 'react'
import { ChevronDown, Copy, Lock } from 'lucide-react'
import { toast } from 'sonner'
import type { Conversation, Lead, Message } from '@/lib/types'
import { cn } from '@/lib/utils'
import { OperatorHistory } from '../operator-history'
import {
  aboutOf,
  agentOf,
  type CrmView,
  dayClock,
  firstName,
  agentHasChat,
  confirmedOf,
  levelOf,
  missingForReady,
  joinAnd,
  needsLine,
  noSummaryText,
  openedByText,
  type Owner,
  pageTripText,
  phoneToCheck,
  replayUrl,
  routeLine,
  signalsOf,
  siteName,
  SOURCES_RESTRICTED,
  suggestedEmail,
  summaryStamp,
  supportRows,
  tripNote,
  tripRows,
  tripText,
  whereRows,
  type Row,
} from '../view'

/** The PostHog project's replay address, from the build (.env.example). Unset: no Replay row. */
const REPLAY_BASE = import.meta.env.VITE_POSTHOG_REPLAY_URL as string | undefined

type FoldKey = 'ai' | 'support' | 'trip' | 'about' | 'contact' | 'lead' | 'where' | 'chat' | 'history'

function Fold({
  id,
  title,
  open,
  onToggle,
  extra,
  children,
}: {
  id: FoldKey
  title: React.ReactNode
  open: boolean
  onToggle: (k: FoldKey) => void
  extra?: React.ReactNode
  children?: React.ReactNode
}) {
  return (
    <section className='flex flex-col gap-3 rounded-2xl bg-k-ffffff px-4 py-3.5 shadow-[0_1px_2px_rgba(32,32,32,0.05)]'>
      <h3 className='m-0'>
        <button
          type='button'
          aria-expanded={open}
          onClick={() => onToggle(id)}
          className='flex w-full items-center gap-2 text-start text-[11px] font-bold tracking-[0.05em] text-k-6b6b6b uppercase focus-visible:outline-2 focus-visible:outline-k-6ea8ff'
        >
          <span className='flex flex-1 items-center gap-1.5'>{title}</span>
          {extra}
          <ChevronDown aria-hidden='true' className={cn('size-3.5 flex-none transition-transform', open && 'rotate-180')} />
        </button>
      </h3>
      {children}
    </section>
  )
}

async function copyText(text: string, what: string) {
  try {
    await navigator.clipboard.writeText(text)
    toast.success(`${what} copied`)
  } catch {
    toast.error(`Couldn’t copy the ${what.toLowerCase()}.`)
  }
}

/** The Contact card's copy button, for anything an agent pastes elsewhere. */
function CopyButton({ text, what }: { text: string; what: string }) {
  return (
    <button
      type='button'
      aria-label={`Copy ${what.toLowerCase()}`}
      title={`Copy ${what.toLowerCase()}`}
      onClick={() => copyText(text, what)}
      className='flex size-8 flex-none items-center justify-center rounded-full bg-k-f7f7f7 text-k-202020 hover:bg-k-f2f2f2 focus-visible:outline-2 focus-visible:outline-k-6ea8ff'
    >
      <Copy aria-hidden='true' className='size-3.5' />
    </button>
  )
}

function Rows({ rows, wide }: { rows: Row[]; wide: boolean }) {
  return (
    <dl className='m-0 flex flex-col gap-2'>
      {rows.map((r, i) => (
        <div key={`${r.label}-${i}`} className={cn('flex gap-3 text-[13px] leading-[1.4]', r.copy && 'min-h-8 items-center')}>
          <dt className={cn('flex-none text-k-6b6b6b', wide ? 'w-[104px]' : 'w-[84px]')}>{r.label}</dt>
          <dd className={cn('m-0 min-w-0 flex-1 [overflow-wrap:anywhere]', r.warn ? 'font-bold text-k-8a4b00' : 'text-k-202020', r.strong && 'font-bold')}>
            {r.href ? (
              <a href={r.href} target='_blank' rel='noopener noreferrer' className='font-bold text-k-5b45e0 hover:underline'>
                {r.value}
              </a>
            ) : (
              r.value
            )}
          </dd>
          {r.copy && <CopyButton text={r.copy.text} what={r.copy.what} />}
        </div>
      ))}
    </dl>
  )
}

export interface DetailsPanelProps {
  conv: Conversation
  lead: Lead | null | undefined
  owner: Owner
  messages: Message[]
  isSupervisor: boolean
  /** "Where they came from" opens (canSeeSources): not for agents or supervisors, who see it locked. */
  canSeeSources: boolean
  showCost: boolean
  canViewHistory: boolean
  wide: boolean
  crm: CrmView
  canPush: boolean
  canManual: boolean
  pushing: boolean
  pushError: string | null
  onPush: () => void
  onSaveManual: (crmId: string) => Promise<boolean>
}

/** About this visitor: what the assistant understood, the trip, the person,
 *  the contact, the lead and the CRM, where they came from, and the chat. */
export function DetailsPanel(p: DetailsPanelProps) {
  const { conv, lead, owner } = p
  const [folds, setFolds] = useState<Partial<Record<FoldKey, boolean>>>({})
  const [sumAll, setSumAll] = useState(false)
  const [manualOpen, setManualOpen] = useState(false)
  const [manualId, setManualId] = useState('')
  const [savingManual, setSavingManual] = useState(false)
  // "Who handled it" opens with the chat, as Operator History did before the
  // redesign: it is what QA and supervisors open a chat to read. For the same
  // people "This chat" opens too, with its Agent row (the old Details card).
  const closedByDefault: FoldKey[] = ['about', 'where', ...(p.wide || p.canViewHistory ? [] : (['chat'] as FoldKey[]))]
  const isOpen = (k: FoldKey) => (k in folds ? !!folds[k] : !closedByDefault.includes(k))
  const toggle = (k: FoldKey) => setFolds((f) => ({ ...f, [k]: !isOpen(k) }))

  const first = firstName(conv.visitor_name)
  const named = !!conv.visitor_name?.trim()
  // ADR-6f: a local number with no country to place it, shown as typed (masked for a supervisor).
  const toCheck = phoneToCheck(conv)
  const signals = signalsOf(lead)
  const trip = tripRows(lead, signals)
  const about = aboutOf(signals, lead)
  // An agent on the chat: no "client’s yes" to wait for (the assistant doesn't ask it there).
  const agentChat = agentHasChat(conv)
  const level = levelOf(lead, confirmedOf(conv), { agentChat })
  const missing = conv.tunnel === 'support' ? [] : missingForReady(lead, confirmedOf(conv), { agentChat })
  // The chat the proactive card opened (no form): why it opened, the search the page gave, and the
  // replay of the visit. The replay sits with "Where they came from", which agents and supervisors see
  // locked (the owner, 25 Nov 2026); the site stays theirs, in "This chat": it is the brand they answer for.
  const replay = p.canSeeSources ? replayUrl(conv.metadata, REPLAY_BASE) : ''
  const where = [
    ...whereRows(conv.metadata, conv.visitor_phone_country),
    ...(replay ? [{ label: 'Replay', value: 'Watch the visit in PostHog', href: replay }] : []),
  ]
  const site = p.canSeeSources ? '' : siteName(conv.metadata)
  const pageTrip = conv.tunnel === 'support' ? '' : pageTripText(conv.metadata)
  // At once, before any summary (#3977): the contact held, the route still needed, the page's destination; and the
  // one e-mail to send when the client left an e-mail and no route.
  const needs = needsLine(conv, lead)
  const mail = suggestedEmail(conv, lead)
  const clientMsgs = p.messages.filter((m) => m.role === 'user').length
  const note = tripNote(conv, owner)
  const route = routeLine(lead)
  // route_display is written as "ORIG → DEST" (lead_service): shown only if
  // someone changed it to something else.
  const small = lead?.route_display && lead.route_display !== route ? lead.route_display : ''
  const tripTitle = conv.tunnel === 'support' ? 'Booking' : 'Trip'
  const handoff = p.messages.find((m) => m.role === 'system' && /asked for a person|person/i.test(m.content))
  const firstAgent = p.messages.find((m) => m.role === 'agent')
  const firstReplyMin =
    handoff && firstAgent && new Date(firstAgent.created_at) > new Date(handoff.created_at)
      ? Math.max(0, Math.round((new Date(firstAgent.created_at).getTime() - new Date(handoff.created_at).getTime()) / 60_000))
      : null
  // With the day when the chat is not from today: these stand alone, away
  // from the thread's day separators.
  const now = new Date()
  const agent = agentOf(conv)
  const opened = openedByText(conv.metadata, now, { sources: p.canSeeSources })
  // What Ticketing / CS took down, so the agent who takes the chat doesn't ask it again.
  const support = conv.tunnel === 'support' ? supportRows(conv.metadata, now, { masked: p.isSupervisor }) : []
  const chatRows: Row[] = [
    {
      label: 'Chat',
      value:
        (conv.chat_number != null ? `#${conv.chat_number} · ` : '') +
        (conv.tunnel === 'support' ? 'Ticketing / CS' : 'Sales'),
    },
    ...(site ? [{ label: 'Site', value: site }] : []),
    { label: 'Started', value: dayClock(conv.created_at, now) || '—' },
    ...(opened ? [{ label: 'Opened', value: opened, strong: true }] : []),
    { label: 'Messages', value: String(p.messages.filter((m) => m.role !== 'system').length) },
    ...(agent ? [{ label: 'Agent', value: agent }] : []),
    ...(handoff ? [{ label: 'Asked for a person', value: dayClock(handoff.created_at, now) }] : []),
    ...(firstReplyMin !== null ? [{ label: 'First reply', value: firstReplyMin < 1 ? 'in under a minute' : `in ${firstReplyMin} min` }] : []),
    ...(p.showCost ? [{ label: 'AI cost', value: `$${conv.ai_cost_total.toFixed(2)}` }] : []),
  ]

  const saveManual = async () => {
    const v = manualId.trim()
    if (!v || savingManual) return
    setSavingManual(true)
    const ok = await p.onSaveManual(v)
    setSavingManual(false)
    if (ok) {
      setManualOpen(false)
      setManualId('')
    }
  }

  return (
    <div className='flex flex-col gap-3 p-3.5'>
      <Fold
        id='ai'
        open={isOpen('ai')}
        onToggle={toggle}
        title={
          <>
            <span className='rounded-full bg-k-efeaff px-1.5 py-px text-[11px] tracking-[0.03em] text-k-4a36c4'>AI</span>
            What it understood
          </>
        }
      >
        {needs && <p className='m-0 text-[13px] leading-[1.45] font-bold text-k-202020'>{needs}</p>}
        {isOpen('ai') &&
          (conv.summary ? (
            <>
              <p className={cn('m-0 text-sm leading-normal text-k-444444', !sumAll && 'line-clamp-3')}>{conv.summary}</p>
              {conv.summary.length > 150 && (
                <button type='button' onClick={() => setSumAll((v) => !v)} className='self-start text-[13px] font-bold text-k-5b45e0'>
                  {sumAll ? 'Show less' : 'Show all'}
                </button>
              )}
              <p className='m-0 text-xs leading-[1.45] text-k-6b6b6b'>{summaryStamp(conv)}</p>
            </>
          ) : (
            <p className='m-0 text-[13px] leading-[1.45] text-k-555555'>{noSummaryText(conv, owner, clientMsgs)}</p>
          ))}
        {isOpen('ai') && mail && (
          <div className='flex flex-col gap-2 rounded-xl bg-k-f7f7f7 px-3 py-2.5'>
            <div className='flex items-center gap-2'>
              <span className='flex-1 text-xs font-bold text-k-6b6b6b'>Suggested e-mail</span>
              <CopyButton text={mail.body} what='E-mail text' />
            </div>
            <p className='m-0 text-[13px] leading-[1.45] text-k-202020'>{mail.body}</p>
            {mail.href && (
              <a href={mail.href} className='self-start text-[13px] font-bold text-k-5b45e0 hover:underline'>
                Open in your e-mail
              </a>
            )}
          </div>
        )}
      </Fold>

      {support.length > 0 && (
        <Fold id='support' open={isOpen('support')} onToggle={toggle} title='Ticketing / CS request'>
          {isOpen('support') && <Rows rows={support} wide={p.wide} />}
        </Fold>
      )}

      {/* A closed chat with no lead keeps the section when the page gave a search: it is what's left. */}
      {(lead || pageTrip || (conv.tunnel === 'sales' && owner !== 'closed')) && (
        <Fold id='trip' open={isOpen('trip')} onToggle={toggle} title={tripTitle}>
          <div className='flex items-center gap-2'>
            <div className='flex min-w-0 flex-1 flex-col gap-0.5'>
              <div className='text-2xl leading-[1.15] font-bold tracking-[0.02em] text-k-202020'>{route || 'Not known yet'}</div>
              {small && <div className='text-[13px] text-k-555555'>{small}</div>}
            </div>
            {route && <CopyButton text={route} what='Route' />}
          </div>
          {isOpen('trip') && (
            <>
              {trip.length > 0 && <Rows rows={trip} wide={p.wide} />}
              {(route || trip.length > 0) && (
                <button
                  type='button'
                  onClick={() => copyText(tripText(route, trip), tripTitle)}
                  className='flex min-h-8 items-center gap-1.5 self-start text-[13px] font-bold text-k-5b45e0'
                >
                  <Copy aria-hidden='true' className='size-3.5' />
                  Copy the {tripTitle.toLowerCase()}
                </button>
              )}
              {pageTrip && (
                <p className='m-0 text-xs leading-[1.45] text-k-555555'>
                  <strong className='text-k-202020'>From the page:</strong> {pageTrip}. What the client searched before
                  writing, not what they said in the chat.
                </p>
              )}
              {note && <p className='m-0 text-xs leading-[1.45] text-k-6b6b6b'>{note}</p>}
            </>
          )}
        </Fold>
      )}

      {(about.persona || about.rows.length > 0) && (
        <Fold id='about' open={isOpen('about')} onToggle={toggle} title={named ? `About ${first}` : 'About the client'}>
          {!isOpen('about') && (
            <span className='text-[13px] leading-[1.45] text-k-444444'>
              {[about.persona?.label, ...about.rows.slice(0, 3).map((r) => r.value)].filter(Boolean).join(' · ')}
            </span>
          )}
          {isOpen('about') && (
            <>
              {about.persona && (
                <div className='flex flex-col gap-1'>
                  <span className='self-start rounded-full bg-k-f2f2f2 px-2.5 py-1 text-[13px] font-bold text-k-202020'>{about.persona.label}</span>
                  <span className='text-[13px] text-k-555555'>{about.persona.why}</span>
                </div>
              )}
              {about.rows.length > 0 && <Rows rows={about.rows} wide={p.wide} />}
            </>
          )}
        </Fold>
      )}

      <Fold id='contact' open={isOpen('contact')} onToggle={toggle} title='Contact'>
        {isOpen('contact') &&
          (p.isSupervisor ? (
            <>
              <div className='text-sm leading-[1.45] text-k-202020'>
                {[conv.visitor_phone ?? (toCheck ? `number to check ${toCheck}` : null), conv.visitor_email].filter(Boolean).join(' · ') || 'No phone or e-mail yet'}
              </div>
              <div className='text-xs leading-[1.45] text-k-6b6b6b'>Masked for supervisors. The agent on the chat and the CRM have the full contact.</div>
            </>
          ) : (
            <div className='flex flex-col gap-1.5'>
              {/* The name only as the client wrote it (the owner, 25 Nov 2026: a name an agent types from his own head
                  could be taken for manipulation). It fills in by itself, and the open chat shows it at once. */}
              <div className={cn('text-sm font-bold', conv.visitor_name ? 'text-k-202020' : 'text-k-6b6b6b')}>
                {conv.visitor_name || 'No name yet'}
              </div>
              {!conv.visitor_name && (
                <div className='text-xs leading-[1.45] text-k-6b6b6b'>It fills in by itself when the client writes it in the chat.</div>
              )}
              <div className='flex min-h-8 items-center gap-2 text-sm'>
                <span className={cn('flex-1', conv.visitor_phone ? 'text-k-202020' : toCheck ? 'font-bold text-k-8a4b00' : 'text-k-6b6b6b')}>
                  {conv.visitor_phone ? (
                    <a href={`tel:${conv.visitor_phone}`} className='hover:underline'>{conv.visitor_phone}</a>
                  ) : toCheck ? (
                    `Number to check: ${toCheck}`
                  ) : (
                    'No phone yet'
                  )}
                </span>
                {conv.visitor_phone && <CopyButton text={conv.visitor_phone} what='Phone' />}
                {toCheck && <CopyButton text={toCheck} what='Number' />}
              </div>
              {toCheck && (
                <div className='text-xs leading-[1.45] text-k-6b6b6b'>
                  Typed without a country code, and the visit’s country isn’t known: confirm the country with the client before calling.
                </div>
              )}
              <div className='flex min-h-8 items-center gap-2 text-sm'>
                <span className={cn('min-w-0 flex-1 [overflow-wrap:anywhere]', conv.visitor_email ? 'text-k-202020' : 'text-k-6b6b6b')}>
                  {conv.visitor_email ? <a href={`mailto:${conv.visitor_email}`} className='hover:underline'>{conv.visitor_email}</a> : 'No e-mail yet'}
                </span>
                {conv.visitor_email && <CopyButton text={conv.visitor_email} what='E-mail' />}
              </div>
            </div>
          ))}
      </Fold>

      {lead && (
        <Fold
          id='lead'
          open={isOpen('lead')}
          onToggle={toggle}
          title='Lead & CRM'
          extra={
            <span className={cn('rounded-full px-2 py-0.5 text-xs tracking-normal normal-case', level.ready ? 'bg-k-fff3e0 text-k-8a4b00' : 'bg-k-f0f0f0 text-k-444444')}>
              {level.chip}
            </span>
          }
        >
          {isOpen('lead') && (
            <>
              <div className='flex flex-col gap-1.5'>
                <div className='flex flex-wrap items-baseline gap-1.5'>
                  <strong className='text-lg text-k-202020'>{level.name}</strong>
                  <span className='text-[13px] text-k-6b6b6b'>{level.why}</span>
                </div>
                <div role='img' aria-label={`Level: ${level.name}`} className='flex gap-1'>
                  {[1, 2, 3, 4].map((n) => (
                    <span
                      key={n}
                      className={cn('h-1.5 flex-1 rounded-full', n <= level.steps ? (level.ready ? 'bg-k-d9a400' : 'bg-k-202020') : 'bg-k-f0f0f0')}
                    />
                  ))}
                </div>
                {missing.length > 0 && <span className='text-[13px] leading-[1.4] font-bold text-k-8a4b00'>Missing for Ready: {joinAnd(missing)}.</span>}
              </div>
              <div className='h-px bg-k-f0f0f0' />
              <div className='flex flex-col gap-1.5'>
                <div className={cn('flex items-center gap-2 text-sm font-bold', p.crm.fg)}>
                  <span aria-hidden='true' className={cn('size-2 rounded-full', p.crm.dot)} />
                  {p.pushing ? 'Sending to the CRM…' : p.crm.title}
                </div>
                {p.crm.text && <p className='m-0 text-[13px] leading-[1.45] text-k-555555'>{p.crm.text}</p>}
                {p.pushError && (
                  <p role='alert' className='m-0 rounded-[10px] bg-k-fdecea px-2.5 py-1.5 text-xs text-k-b3261e'>
                    {p.pushError}
                  </p>
                )}
                {p.canPush && (
                  <button
                    type='button'
                    onClick={p.onPush}
                    disabled={p.pushing}
                    className='mt-1 h-10 rounded-full bg-kb-202020 text-sm font-bold text-on-btn disabled:opacity-50'
                  >
                    {p.pushing ? 'Sending…' : 'Send to CRM'}
                  </button>
                )}
                {p.canManual &&
                  (!manualOpen ? (
                    <button type='button' onClick={() => setManualOpen(true)} className='min-h-8 self-start py-1 text-[13px] font-bold text-k-5b45e0'>
                      I added {named ? first : 'them'} in the CRM
                    </button>
                  ) : (
                    <div className='flex flex-col gap-2 pt-1'>
                      <label className='flex flex-col gap-1 text-xs text-k-555555'>
                        Lead number in the CRM
                        <input
                          type='text'
                          inputMode='numeric'
                          value={manualId}
                          onChange={(e) => setManualId(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') saveManual()
                          }}
                          placeholder='e.g. 208131'
                          className='h-10 rounded-[10px] border border-k-c9c9c9 bg-k-ffffff px-3 text-sm text-k-202020'
                        />
                      </label>
                      <div className='flex gap-2'>
                        <button type='button' onClick={saveManual} disabled={!manualId.trim() || savingManual} className='h-9 rounded-full bg-kb-202020 px-4 text-[13px] font-bold text-on-btn disabled:opacity-50'>
                          {savingManual ? 'Saving…' : 'Save'}
                        </button>
                        <button type='button' onClick={() => setManualOpen(false)} className='h-9 rounded-full border border-k-c9c9c9 bg-k-ffffff px-4 text-[13px] font-bold text-k-202020'>
                          Cancel
                        </button>
                      </div>
                    </div>
                  ))}
              </div>
            </>
          )}
        </Fold>
      )}

      {p.canSeeSources ? (where.length > 0 && (
        <Fold id='where' open={isOpen('where')} onToggle={toggle} title={`Where ${named ? first : 'they'} came from`}>
          {isOpen('where') && <Rows rows={where} wide={p.wide} />}
        </Fold>
      )) : (
        // The panel's rule for a restricted action: shown, disabled, a lock and the reason. An agent can't
        // open it (the owner, 25 Nov 2026); their rows come without it anyway (app/api/conversations.py), so
        // the lock shows whatever the rows hold (CodeRabbit #282, round 3).
        <section className='flex flex-col rounded-2xl bg-k-ffffff px-4 py-3.5 shadow-[0_1px_2px_rgba(32,32,32,0.05)]'>
          <h3 className='m-0'>
            <button
              type='button'
              disabled
              title={SOURCES_RESTRICTED}
              aria-label={`Where ${named ? first : 'they'} came from (${SOURCES_RESTRICTED.toLowerCase()})`}
              className='flex w-full cursor-not-allowed items-center gap-2 text-start text-[11px] font-bold tracking-[0.05em] text-k-6b6b6b uppercase opacity-60'
            >
              <span className='flex flex-1 items-center gap-1.5'>{`Where ${named ? first : 'they'} came from`}</span>
              <Lock aria-hidden='true' className='size-3.5 flex-none' />
            </button>
          </h3>
        </section>
      )}

      <Fold
        id='chat'
        open={isOpen('chat')}
        onToggle={toggle}
        title='This chat'
        extra={conv.chat_number != null ? <span className='font-normal tracking-normal normal-case'>#{conv.chat_number}</span> : undefined}
      >
        {isOpen('chat') && <Rows rows={chatRows} wide={p.wide} />}
      </Fold>

      {p.canViewHistory && (
        <Fold id='history' open={isOpen('history')} onToggle={toggle} title='Who handled it'>
          {isOpen('history') && <OperatorHistory conversationId={conv.id} />}
        </Fold>
      )}
    </div>
  )
}
