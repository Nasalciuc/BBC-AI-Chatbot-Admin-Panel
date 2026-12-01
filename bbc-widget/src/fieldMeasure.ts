/**
 * What happens in the contact field, for the measurements (Codex's Kayak analysis, 30 Nov 2026). BBC on phones, 23-29
 * Nov: after the Kayak card's yes the email field opened by itself 101 times and a contact went out from it 65 times.
 * Of the 36 others PostHog saw only that most closed the chat within half a minute: nothing said whether they typed,
 * whether the field refused what they typed, or whether the button was in view over the keyboard. ChatWindow now says
 * so, never with what was typed:
 *
 *   chat_channel_typed    once per field opened, at the first character: `filled` "at_once" when the first input
 *                         brought six characters or more (the browser's autofill, or a paste), else "typed";
 *   chat_channel_refused  each send the field refused (`reason` email | phone, `tries`);
 *   chat_channel_left     the field left without a contact (`how`, below), with whether anything was typed and how many
 *                         sends were refused;
 *   chat_channel_given    as before, with the same.
 *
 * Every one of them carries `field_at`, the time the field opened (one opening's events read together), whether the
 * field's button was wholly in the visible area (`send_in_view`) and whether a keyboard was open (`keyboard`). How the
 * field was left: Back, the other channel instead ("Text me instead", `switch`), another answer that took its place
 * (`replaced`); or, the field still there to come back to, the chat closed (`chat_closed`) or the page out of view
 * (`page_hidden`: another tab or app, or the page closing), said once per opening. The last of an opening's events is
 * how it ended. Pure (node-testable): ChatWindow reads the screen and hands the numbers in.
 */

/** How the field was left without a contact. */
export type FieldLeft = 'back' | 'switch' | 'replaced' | 'chat_closed' | 'page_hidden'

/** Left with the field still there to come back to: said once per opening, and the opening goes on. */
export function leftForNow(how: FieldLeft): boolean {
  return how === 'chat_closed' || how === 'page_hidden'
}

/** One opening of the field, as measured: kept by ChatWindow from the opening to the contact or the leaving. */
export interface FieldRun {
  openedAt: number
  typed: boolean
  refused: number
  /** Left for now already (leftForNow): said once. */
  away?: boolean
}

export function startRun(now: number): FieldRun {
  return { openedAt: now, typed: false, refused: 0 }
}

/** The characters one input brought at once that read as the browser's autofill or a paste, not as typing. */
export const AT_ONCE_CHARS = 6

/** "at_once" when one input brought AT_ONCE_CHARS or more characters, else "typed". */
export function howFilled(before: string, after: string): 'at_once' | 'typed' {
  return (after || '').length - (before || '').length >= AT_ONCE_CHARS ? 'at_once' : 'typed'
}

/** Whole seconds since `t0`, capped at an hour (a field left open longer is one, not a measure of it). */
export function secondsSince(t0: number, now: number): number {
  if (!Number.isFinite(t0) || !Number.isFinite(now) || now <= t0) return 0
  return Math.min(3600, Math.round((now - t0) / 1000))
}

/** A box on screen, as getBoundingClientRect gives it. */
export interface Box { top: number; bottom: number }
/** The visible area, as window.visualViewport gives it. */
export interface Visible { offsetTop: number; height: number }

/** The field's button is wholly in the visible area (a pixel of slack), or undefined when nothing could be read. With no
 *  visualViewport the layout viewport is what is visible. A button with no height is not on screen at all (a minimized
 *  chat hides the panel, and a hidden element's rectangle is all zeros), so it reads as nothing (CodeRabbit #302). */
export function inView(box: Box | null | undefined, vv: Visible | null | undefined, innerHeight: number): boolean | undefined {
  if (!box || !Number.isFinite(box.top) || !Number.isFinite(box.bottom) || box.bottom <= box.top) return undefined
  const top = vv && Number.isFinite(vv.offsetTop) ? vv.offsetTop : 0
  const height = vv && Number.isFinite(vv.height) && vv.height > 0 ? vv.height : innerHeight
  if (!(height > 0)) return undefined
  return box.top >= top - 1 && box.bottom <= top + height + 1
}

/** What every field event says about its opening: when it opened, typed or not, the sends refused, the seconds open. */
export function runProps(run: FieldRun, now: number): { field_at: number; typed: boolean; refused: number; secs: number } {
  return { field_at: run.openedAt, typed: run.typed, refused: run.refused, secs: secondsSince(run.openedAt, now) }
}
