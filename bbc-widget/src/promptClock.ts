/**
 * One prompt at a time on the page (owner, 14 Dec 2026: the chat "comes out three times in 11 seconds"). In the 14 days
 * to 14 Dec (PostHog, by session): the site's "$100 off" offer and then a card of this widget within 11 s, 567 times
 * (433 of them after the offer's bar, which E1's popup look never sees: it covers far less than POPUP_SHARE); a card
 * and then the offer, 113 times; two cards of this widget, 130 times (mostly the Kayak card, then test 1's after the
 * fare window, 7.6 s apart).
 *
 * The rule (triggers.ts PROMPT_QUIET_S): no moment's card while a prompt of the site is on screen, nor in the
 * PROMPT_QUIET_S after a prompt was last on screen, the site's or one of this widget's. The quote moment, the answer to
 * the visitor's own refused send, keeps its timing: it waits only while a prompt of the site is on screen, as for a
 * popup. A prompt of the site on screen for longer than PROMPT_ON_SCREEN_MAX_S is the page's by then (a bar the visitor
 * leaves open), as a popup is after a minute (overlay.ts LAYOUT_AFTER_MS): the quiet runs from that moment on. Each
 * prompt counts its own time on screen: another that comes after it is a new prompt, and holds the cards again.
 *
 * The site and the widget tell each other on the page:
 *   - the site's prompts: the elements marked `data-site-prompt`, and its offer's three (`data-offer-a`, `-b`, `-c`)
 *     until it marks them. One is on screen while it is not `hidden`, is an open dialog if it is a dialog, has a box,
 *     and is drawn (its computed visibility and display): the offer's bar stepping aside (`is-away`) is not on screen.
 *   - this widget's: `html[data-chat-prompt]` while a card, panel or row of a moment is on screen (its surface), and
 *     `html[data-chat-prompt-at]`, the time (ms since 1970) one was last on screen, written as it shows and as it goes.
 */

// No imports: the tests run it in node (tests/prompt-clock.test.mjs). The quiet's length is the moments' rule
// (triggers.ts PROMPT_QUIET_S, promptQuiet).

/** How long a prompt of the site counts as on screen: after this it is part of the page (see above). */
export const PROMPT_ON_SCREEN_MAX_S = 60

/** The site's prompts (see above). */
export const SITE_PROMPTS = '[data-site-prompt], [data-offer-a], [data-offer-b], [data-offer-c]'

/** This widget's prompt on screen now (its surface), on the page's <html>. */
export const CHAT_PROMPT_ATTR = 'data-chat-prompt'
/** When this widget's prompt was last on screen (ms), on the page's <html>. */
export const CHAT_PROMPT_AT_ATTR = 'data-chat-prompt-at'

/** Whose prompt was last on screen. */
export type PromptBy = 'site' | 'chat'

interface PromptElement {
  hidden?: boolean
  tagName?: string
  open?: boolean
  closest?: (selector: string) => unknown
  getClientRects?: () => { length: number }
}

interface PromptDocument {
  querySelectorAll: (selector: string) => ArrayLike<unknown>
  defaultView?: { getComputedStyle?: (el: never) => { visibility?: string; display?: string } } | null
}

/** The prompts of the site on screen now (see above), each its element. Never throws: a page it cannot read has
 *  none. */
export function sitePromptsShown(
  doc: PromptDocument | null = typeof document === 'undefined' ? null : document,
): unknown[] {
  const out: unknown[] = []
  if (!doc) return out
  try {
    for (const node of Array.from(doc.querySelectorAll(SITE_PROMPTS))) {
      const el = node as PromptElement
      if (el.hidden) continue
      // The widget's own elements are never the site's.
      if (el.closest?.('#bbc-widget-root')) continue
      if (String(el.tagName || '').toUpperCase() === 'DIALOG' && !el.open) continue
      if (!el.getClientRects || el.getClientRects().length === 0) continue
      const cs = doc.defaultView?.getComputedStyle?.(node as never)
      if (cs && (cs.visibility === 'hidden' || cs.display === 'none')) continue
      out.push(node)
    }
  } catch { /* a page it cannot read has no prompt */ }
  return out
}

/** A prompt of the site is on screen now (see above). Never throws: a page it cannot read has none. */
export function sitePromptShown(
  doc: PromptDocument | null = typeof document === 'undefined' ? null : document,
): boolean {
  return sitePromptsShown(doc).length > 0
}

export interface PromptWatch {
  /** Looks at the site's prompts now (each tick of the moments, and while a card waits): true while one is on screen
   *  and still counts (PROMPT_ON_SCREEN_MAX_S). */
  look: () => boolean
  /** One of this widget's prompts came on screen at `at` (`on`), or left it then. While one is on screen the quiet
   *  holds: another moment's card never takes its place. */
  own: (on: boolean, at?: number) => void
  /** Seconds since a prompt was last on screen (the site's as counted above, or this widget's: 0 while one is); null:
   *  none on this page yet. */
  sinceS: () => number | null
  /** Whose prompt that was; null: none yet. */
  by: () => PromptBy | null
}

/** One watch for the page, so the moments and a card waiting for its answer count the same prompts. `shown` reads the
 *  site's prompts on screen, each its element (sitePromptsShown), or only whether one is (true counts as one prompt);
 *  `clock` the time. */
export function watchPrompts(
  shown: () => unknown[] | boolean = () => sitePromptsShown(), clock: () => number = Date.now,
): PromptWatch {
  // When each prompt of the site on screen now was first seen in its unbroken run on screen: each counts for
  // PROMPT_ON_SCREEN_MAX_S of its own. One run for them all let a second prompt that came after a bar had been on
  // screen for that long count as part of the page at once, and a card could show over it (CodeRabbit #321, round 47).
  const since = new Map<unknown, number>()
  const ONE = {}   // the one prompt a `shown` that says only true stands for
  let last: number | null = null
  let lastBy: PromptBy | null = null
  // This widget's prompt is on screen now.
  let chatOn = false
  const seen = (at: number, by: PromptBy) => {
    if (last !== null && at < last) return
    last = at
    lastBy = by
  }
  return {
    look: () => {
      const now = clock()
      const got = shown()
      const on = Array.isArray(got) ? got : got ? [ONE] : []
      for (const key of Array.from(since.keys())) if (!on.includes(key)) since.delete(key)   // gone: its run ends
      if (on.length === 0) return false
      for (const key of on) if (!since.has(key)) since.set(key, now)
      const MAX_MS = PROMPT_ON_SCREEN_MAX_S * 1000
      const counts = on.some((key) => now - (since.get(key) as number) < MAX_MS)
      seen(counts ? now : Math.max(...on.map((key) => (since.get(key) as number) + MAX_MS)), 'site')
      return counts
    },
    own: (on, at = clock()) => {
      chatOn = on
      seen(at, 'chat')
    },
    sinceS: () => (chatOn ? 0 : last === null ? null : Math.max(0, (clock() - last) / 1000)),
    by: () => (chatOn ? 'chat' : lastBy),
  }
}

/** This widget's prompt on the page, for the site: on screen as `surface`, or gone (null), and when it last was. Never
 *  throws. */
export function markChatPrompt(
  surface: string | null, at: number,
  root: { setAttribute: (n: string, v: string) => void; removeAttribute: (n: string) => void } | null =
    typeof document === 'undefined' ? null : document.documentElement,
): void {
  if (!root) return
  try {
    if (surface) root.setAttribute(CHAT_PROMPT_ATTR, surface)
    else root.removeAttribute(CHAT_PROMPT_ATTR)
    root.setAttribute(CHAT_PROMPT_AT_ATTR, String(Math.round(at)))
  } catch { /* the page's own element: nothing of the widget depends on it */ }
}
