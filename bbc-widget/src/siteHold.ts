/**
 * The site's word to keep quiet for a while (16 Dec 2026, the site's "contact-step" test, masterplan v2.5 "Variant B").
 * After a press of the quote form that stopped only on empty contact fields, the test's arm asks for the contacts in one
 * line and lets nothing open by itself over the form for 30 s: the site's own $100 offer, and this widget's cards, panel
 * and row. The site writes when the hold ends (ms since 1970) on the window, before it says `quote_form_invalid`, which
 * the row beside the form answers at once (proactive.ts refusedNow).
 *
 * Only what comes by itself waits (proactive.ts evaluate). The chat's button opens it as always, and an agent's message
 * is shown as it comes. A moment still due when the hold ends comes then: the row, within the press's watch
 * (triggers.ts QUOTE_WATCH_S). A page that never writes it (BCT, the site while its test is off) changes nothing.
 *
 * No imports: the tests run it in node.
 */

/** Where the site writes the hold's end, on `window`. */
export const SITE_HOLD_KEY = '__bbcHoldPopupsUntil'
/** No hold is longer than this: a wrong value (seconds for ms, a time of another day) must not silence the chat. */
export const SITE_HOLD_MAX_MS = 60_000

/** Whether the site holds what opens by itself now. Anything but a time in the next SITE_HOLD_MAX_MS is no hold. */
export function siteAsksQuiet(
  win: object | null = typeof window === 'undefined' ? null : window,
  now: number = Date.now(),
): boolean {
  const until = (win as Record<string, unknown> | null)?.[SITE_HOLD_KEY]
  return typeof until === 'number' && until > now && until - now <= SITE_HOLD_MAX_MS
}
