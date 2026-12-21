/**
 * The row's second chance on the card's own page (bbc-chatbot-api app/services/proactive.py, row_same_page; owner's
 * plan of 21 Dec 2026, S1).
 *
 * A visit has one moment, and the page that showed its card asks no other (proactive.ts `fired`). So a phone visitor
 * who got the Kayak or the Ads card and was then refused by the site's quote form for the contact alone, on that same
 * page, got no row beside the form: the row's second chance (triggers.ts rowAgainOpen) opened only with the next
 * page. On 14-20 Dec about 110 phone visits a week ended there (a card shown or put aside, then
 * `quote_form_invalid` for the contact fields, no row).
 *
 * While the test runs the server says so on every answer of POST /chat/live (`row_same_page`: "on" or "off", this
 * visitor's arm; nothing while it is off). The widget then starts its watch again once a phone card showed, as a new
 * page would, and that watch asks for the row alone, saying it is the card's own page (`same_page`). Both arms ask:
 * "on" gets the row; "off" gets a counted "no" (ROW_SAME_PAGE_OFF_ARM) and keeps its chance for the next page, as
 * today. The arm is the server's to say at each ask, by the visitor id: nothing is decided here.
 *
 * No imports: the tests run it in node.
 */

/** The "off" arm's answer: asked and counted, never shown. */
export const ROW_SAME_PAGE_OFF_ARM = 'row_same_page_off'

let running = false
const listeners = new Set<() => void>()

/** A /chat/live answer came: the test runs when it names an arm, and is off when it names none. Whoever listens
 *  (proactive.ts) hears it when that changed. */
export function noteRowSamePage(v: unknown): void {
  const before = running
  running = v === 'on' || v === 'off'
  if (running === before) return
  for (const hear of [...listeners]) {
    try { hear() } catch { /* one listener never costs the others their word */ }
  }
}

/** Hear when the test starts or stops running for this page. Returns how to stop listening. */
export function onRowSamePage(hear: () => void): () => void {
  listeners.add(hear)
  return () => { listeners.delete(hear) }
}

/** Whether the server said the test runs (this page's last /chat/live answer). */
export function rowSamePageRunning(): boolean {
  return running
}

/** Whether a card that just showed opens the row's second chance on its own page: a phone's card (the computer's
 *  panel is the chat itself, and its row is the recovery test's), of a moment that was not the quote form's own (that
 *  card already answered the refusal) nor test 1's, in a run that was the page's first (not the row's own, not test
 *  1's form-only round, not the recovery's), once a page. */
export function opensRowOnPage(s: {
  running: boolean; surface: string; trigger: string; row: boolean; afterCard: boolean
  rowOnly: boolean; formOnly: boolean; adsRecovery: boolean; already: boolean
}): boolean {
  return s.running && !s.already && !s.row && s.surface === 'card'
    && s.trigger !== 'quote' && s.trigger !== 'form_left' && s.trigger !== 'note'
    && !s.afterCard && !s.rowOnly && !s.formOnly && !s.adsRecovery
}

export function resetRowSamePageForTests(): void {
  running = false
  listeners.clear()
}
