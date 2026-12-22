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
/** The answer when there is no arm to name any more (the test was switched off after this page's watch started). */
export const ROW_SAME_PAGE_NONE_ARM = 'row_same_page_none'

/** Whether an answer is this test's own "no": the "off" arm's, or the stopped test's. Neither shows anything, and
 *  neither spends the row's second chance: the next page may still bring the row, as before the test. */
export function samePageNo(res: { show?: unknown; arm?: unknown } | null | undefined): boolean {
  return !!res && !res.show && (res.arm === ROW_SAME_PAGE_OFF_ARM || res.arm === ROW_SAME_PAGE_NONE_ARM)
}

/** Whether a window is still this test's on the card's own page: the test is a phone's, so a window turned or widened
 *  past a phone's width since the card showed is not. False only there; the row's second chance on a later page
 *  (`samePage` false) is asked on any width, as before the test. */
export function samePageWidthHolds(s: { rowOnly: boolean; samePage: boolean; phone: boolean }): boolean {
  return !(s.rowOnly && s.samePage && !s.phone)
}

/** Whether this page's watch for the row still asks: not after this test answered "no" on this page (asked once a
 *  page: the refusal still stands, and each tick would ask and count it anew), and not at a width that is not the
 *  test's. A watch that is not the row's own is not this function's to stop. */
export function samePageAsks(s: { rowOnly: boolean; samePage: boolean; phone: boolean; answered: boolean }): boolean {
  if (!s.rowOnly) return true
  return !s.answered && samePageWidthHolds(s)
}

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

/** Whether an event of the site, said again when a watch starts, is left out because the new run took over the form
 *  the visitor pressed (`takenAt`: when that press was; null: nothing taken over): a refusal the site said before
 *  that press is an earlier send's, and would add its fields to the send taken over. Every other event is said
 *  again as before: the site's word for that press itself (it comes after it), a newer one, and the stops. */
export function skipsOlderRefusal(name: string, at: number, takenAt: number | null): boolean {
  return takenAt !== null && name === 'quote_form_invalid' && at < takenAt
}

export function resetRowSamePageForTests(): void {
  running = false
  listeners.clear()
}
