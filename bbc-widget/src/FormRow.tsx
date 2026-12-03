import { render } from 'preact'
import { useEffect, useRef, useState } from 'preact/hooks'
import { guessCountry, readRowContact, rowShowsCountry, validEmail, type ChannelKind } from './channel'
import brand from './config'
import { COUNTRIES, type Country } from './countries'
import {
  SHOWN_FIRST_MS, formEmail, fromForm, heardFromForm, rowFollowsForm, typedInRow, type RowValue,
} from './formEmail'
import { browserLanguage, timeZone, widgetLang, words } from './i18n'
import { IconClose } from './icons'
import { posthog } from './posthog'
import type { ProactiveOpening } from './proactive'
import {
  SETTLE_MS, inBand, keyboardUp, probeHeights, rowSteps, screenBand, sendResult, type SendResult,
} from './rowSteps'
import { kindOfField } from './siteSignals'
import { ROW_CSS } from './styles'

/**
 * D1 (ADR-4a, 18 Nov 2026): a row beside the site's quote form after it refused a send, in place of the
 * chat card ("Looks like the quote form is giving you trouble" caught 0 of 23). 64 sends were refused in a
 * day and 54 of those people never sent anything after: they pressed "Get free quote" to see a price, and
 * the form asked for three personal details first. The row offers a shortcut, never a reproach.
 *
 * Since 23 Nov (owner) the row takes the contact itself: one field, an email or a mobile number, and "Send me
 * fares". It comes at once after the refusal (triggers.ts QUOTE_ROW_IDLE_S): about 73 visitors a day were refused
 * without a whole contact and 71% of them left within 5 s, while the row came after 2 s and asked for a tap on a
 * channel first. A visitor who gave the form one contact and was refused the other is told one is enough
 * (channel.ts rowField). What they leave goes out as their first message in the chat, which opens on it.
 *
 * It sits under the form's button, inside the form's card and outside the widget's root, in a tree of its own (a
 * shadow root): its field belongs to no form of the site, so the site's form never checks, sends or reads it, and
 * Enter in it never sends the site's form; the site's styles stay out (styles.ts ROW_CSS) and the brand's colour
 * comes from its host. It covers nothing and does not fight the site's own error messages, which stay beside
 * their fields above it.
 *
 * Since 3 Dec its field holds the email the visitor has already typed in the form, until they type in the row
 * themselves (formEmail.ts): "Send me fares" was pressed with the row's field untouched in 38 of 90 visits. A press
 * that sends nothing puts the cursor in the field.
 */
export function FormRow({ opening, onSend, onClose, steps, form }: {
  opening: ProactiveOpening
  onSend: (kind: ChannelKind, contact: string) => void
  onClose: () => void
  /** The row's steps, measured (rowSteps.ts): its field entered, typed in, each press. Never what was typed. */
  steps?: {
    given: () => void; focus: (led?: boolean) => void; typed: () => void
    send: (result: SendResult, given?: boolean) => void
  }
  /** The form the row sits under: its email now, and a word each time the visitor changes it. */
  form?: { email: () => string; onChange: (hear: () => void) => () => void }
}) {
  const w = words(widgetLang())
  const field = opening.rowField ?? 'any'
  const follows = !!form && rowFollowsForm(field)
  const [held, setHeld] = useState<RowValue>(() => fromForm(follows ? form!.email() : ''))
  const value = held.value
  const [error, setError] = useState('')
  const inputRef = useRef<HTMLInputElement>(null)
  // The cursor put in the field by a press that sent nothing is the row's doing, and told as such.
  const leading = useRef(false)
  // When a press brought the form's email into the field (formEmail.ts SHOWN_FIRST_MS).
  const shownAt = useRef(0)
  const heldNow = useRef(held)
  heldNow.current = held
  useEffect(() => {
    if (!follows) return
    return form!.onChange(() => {
      const next = heardFromForm(heldNow.current, form!.email())
      if (next === heldNow.current) return
      setHeld(next)
      // The reason the row gave was about what its field held before.
      setError('')
    })
  }, [])
  useEffect(() => { if (!held.own && held.value) steps?.given() }, [held])
  // The country a number typed without its code goes to: the browser's guess, shown beside the field and changeable,
  // as in the chat's own field (CodeRabbit #279: an en-GB browser placed a US number in the UK, unseen).
  const [country, setCountry] = useState<Country>(() => guessCountry(COUNTRIES, browserLanguage(), timeZone()))
  const one = field === 'email' ? w.rowOneEmail : field === 'sms' ? w.rowOneSms : ''
  const label = field === 'email' ? w.emailLabel : field === 'sms' ? w.phoneLabel : w.rowAny
  const showCountry = rowShowsCountry(field, value)
  const send = () => {
    // A field the visitor has not typed in holds the form's email as it is at the press (a page can fill its own
    // field without a word of it). The row sends only what its field showed when it was pressed: an email that comes
    // into it at the press is there to see first, and goes at the next one.
    const now = follows ? heardFromForm(held, form!.email()) : held
    if (now !== held) {
      setHeld(now)
      if (now.value) {
        if (error) setError('')
        if (!shownAt.current) steps?.send('filled', true)
        shownAt.current = Date.now()
        return
      }
    }
    // The second click of the double click that brought the email in: not yet a visitor who has seen it.
    if (!now.own && shownAt.current && Date.now() - shownAt.current < SHOWN_FIRST_MS) return
    shownAt.current = 0
    const read = readRowContact(now.value, COUNTRIES, country)
    steps?.send(sendResult(now.value, 'error' in read ? read.error : null), !now.own && now.value !== '')
    if ('error' in read) {
      setError(read.error === 'email' ? w.badEmail : read.error === 'phone' ? w.badPhone : w.badEither)
      // The field is what the press was missing: the cursor goes in it (on a phone the keyboard comes up, and the
      // browser brings the field on the screen).
      leading.current = true
      try { inputRef.current?.focus() } finally { leading.current = false }
      return
    }
    onSend(read.kind, read.contact)
  }
  return (
    <div class="bw-row-offer" role="region" aria-label={opening.message}>
      <p class="bw-row-offer__text">{opening.message}</p>
      {one && <p class="bw-row-offer__one">{one}</p>}
      <div class="bw-row-offer__form">
        {showCountry && (
          <select
            class="bw-row-offer__cc"
            aria-label={w.country}
            value={country.code}
            onChange={(e) => {
              const picked = COUNTRIES.find(c => c.code === (e.target as HTMLSelectElement).value)
              if (picked) setCountry(picked)
              if (error) setError('')
            }}
          >
            {COUNTRIES.map(c => <option key={c.code} value={c.code}>{`${c.flag} ${c.dial}`}</option>)}
          </select>
        )}
        <input
          ref={inputRef}
          class="bw-row-offer__input"
          // Text, not email: an email or a number go in the same field, and a text field is never "invalid".
          type="text"
          inputMode={field === 'sms' ? 'tel' : field === 'email' ? 'email' : 'text'}
          autoComplete={field === 'sms' ? 'tel' : 'email'}
          autoCapitalize="off"
          // The phone keyboard's own key says what Enter does here: on a phone the row's button sits under its field,
          // where the open keyboard can cover it.
          enterKeyHint="send"
          spellcheck={false}
          placeholder={label}
          aria-label={label}
          aria-invalid={error ? 'true' : undefined}
          aria-describedby={error ? 'bw-row-error' : undefined}
          value={value}
          onFocus={() => steps?.focus(leading.current)}
          onInput={(e) => { steps?.typed(); setHeld(typedInRow((e.target as HTMLInputElement).value)); if (error) setError('') }}
          onKeyDown={(e) => {
            if (e.key !== 'Enter') return
            e.preventDefault()
            send()
          }}
        />
        <button type="button" class="bw-row-offer__btn" onClick={send}>{w.rowSend}</button>
      </div>
      {error && <p class="bw-row-offer__error" id="bw-row-error" role="alert">{error}</p>}
      <button type="button" class="bw-row-offer__x" onClick={onClose} aria-label={w.hide}><IconClose size={16} /></button>
    </div>
  )
}

/** Where the row stands: right under the button the visitor just pressed, inside the form's own card (beside
 *  the form, a page lays it out in its own grid: the row could land in another column, on another
 *  background); at the end of the form when the form has no button we know. */
function rowPlace(form: HTMLFormElement): { at: Element; where: InsertPosition } {
  const button = form.querySelector('button[type="submit"], input[type="submit"], button:not([type])')
  return button ? { at: button, where: 'afterend' } : { at: form, where: 'beforeend' }
}

// What the visitor does in the row stays in the row: the site's own form scripts never hear its keys or its typing.
const KEPT_IN_ROW = ['keydown', 'keypress', 'keyup', 'input', 'change', 'beforeinput', 'focusin', 'focusout'] as const
const keep = (e: Event) => e.stopPropagation()
// What the visitor does in the site's form that the row follows for its email (formEmail.ts), and how that email
// is read: from a field the page calls an email, when it is one the row would send.
const FOLLOWED = ['input', 'change'] as const
const EMAIL_READERS = { kind: kindOfField, valid: validEmail }
// The same width the moments read a phone by (proactive.ts PHONE).
const onPhone = (): boolean => { try { return window.matchMedia('(max-width: 767px)').matches } catch { return false } }

/** Puts the row under the form's button and returns the way to take it away. */
export function placeFormRow(
  form: HTMLFormElement, opening: ProactiveOpening, onSend: (kind: ChannelKind, contact: string) => void,
  onClose: () => void,
): () => void {
  const host = document.createElement('div')
  // Every browser the sites see has shadow roots (Safari 10, Chrome 53, Firefox 63). One without them gets no row:
  // its field would belong to the site's form, which would then check it and send it with its own.
  if (typeof host.attachShadow !== 'function') return () => {}
  host.id = 'bbc-form-row'
  host.style.setProperty('--bw-primary', brand.look.primary)
  host.style.setProperty('--bw-primary-rgb', brand.look.primaryRgb)
  host.style.setProperty('--bw-primary-hover', brand.look.primaryHover)
  const { at, where } = rowPlace(form)
  if (where === 'afterend') {
    // As wide as the button above it, whatever the site's layout gives the form's children.
    try {
      const cs = window.getComputedStyle(at)
      host.style.marginLeft = cs.marginLeft
      host.style.marginRight = cs.marginRight
    } catch { /* no styles to read: the row takes the form's width */ }
  }
  at.insertAdjacentElement(where, host)
  for (const type of KEPT_IN_ROW) host.addEventListener(type, keep)
  const root = host.attachShadow({ mode: 'open' })
  let sent = false
  // The form's own email for the row's field (formEmail.ts): read when the row comes, and again at each change the
  // visitor makes in the form. Heard on the way down, so a page that keeps its own events to itself is still heard;
  // what happens in the row reaches the form as the row's host and is passed over.
  const hearers = new Set<() => void>()
  const follows = rowFollowsForm(opening.rowField ?? 'any')
  const onForm = (e: Event) => { if (e.target !== host) for (const hear of hearers) hear() }
  if (follows) for (const type of FOLLOWED) form.addEventListener(type, onForm, true)
  // The row's steps, measured (rowSteps.ts): on the page, on the screen, its field, each press. `proactive_shown` says
  // only that the row was put on the page; under the form's button it can sit below the fold, behind the keyboard, or
  // cut by the window the form lives in.
  const steps = rowSteps(
    (step, props) => posthog.capture('proactive_row_step', {
      step, trigger: opening.trigger, row_field: opening.rowField ?? 'any', site: brand.id,
      device: onPhone() ? 'phone' : 'computer', ...props,
    }),
    () => {
      if (!host.isConnected) return null
      const at = host.getBoundingClientRect()
      const visual = window.visualViewport
      const band = screenBand(visual, window.innerHeight)
      // What is drawn where the row is, at a few heights down its middle: the row itself (its shadow tree answers as
      // its host), or what cuts or covers it. Only heights on the screen are asked.
      const heights = probeHeights(at.top, at.bottom)
      let drawn = 0
      let probes = heights.length
      try {
        const x = at.left + at.width / 2
        for (const y of heights) {
          if (!inBand(y, band)) continue
          const el = document.elementFromPoint(x, y)
          if (el && (el === host || host.contains(el))) drawn++
        }
      } catch { probes = 0 /* a browser that cannot say: the row's place alone decides */ }
      return {
        top: at.top, bottom: at.bottom, band, keyboard: keyboardUp(visual, window.innerHeight),
        innerHeight: window.innerHeight, drawn, probes,
        // A tab in the background still gives the row a place: seen only in the tab the visitor is looking at.
        visible: document.visibilityState !== 'hidden',
      }
    },
  )
  render(
    <>
      <style>{ROW_CSS}</style>
      <FormRow opening={opening} onSend={(kind, contact) => {
        if (sent) return
        sent = true
        onSend(kind, contact)
      }} onClose={onClose} steps={steps} form={follows ? {
        email: () => formEmail(form, EMAIL_READERS),
        onChange: (hear) => { hearers.add(hear); return () => { hearers.delete(hear) } },
      } : undefined} />
    </>,
    root,
  )
  // Read once the page has settled after the refusal (the site's scroll to the refused field, the keyboard opening):
  // a moment after the row is placed.
  let stopWatch: () => void = () => {}
  const startWatch = setTimeout(() => { stopWatch = steps.watch() }, SETTLE_MS)
  // The tab put in the background between two reads still restarts the second the row must stay on the screen.
  const onVisibility = () => { if (document.visibilityState === 'hidden') steps.away() }
  document.addEventListener('visibilitychange', onVisibility)
  return () => {
    clearTimeout(startWatch)
    stopWatch()
    document.removeEventListener('visibilitychange', onVisibility)
    for (const type of FOLLOWED) form.removeEventListener(type, onForm, true)
    hearers.clear()
    render(null, root)
    for (const type of KEPT_IN_ROW) host.removeEventListener(type, keep)
    host.remove()
  }
}
