/**
 * Whether the chat's own window is really on screen, for `proactive_shown` on a computer (tracking audit, 7 Dec 2026).
 *
 * Since 27 Nov 2026 the site keeps the window the chat opens by itself hidden, as its button, while it would lie over a
 * form or a picker (the site's corner-away.ts sets html[data-chat-held] one frame after the window is drawn; its
 * FloatingContact.astro hides `#bbc-widget-root .bw-panel:not(.bw-panel--embedded)` with `visibility: hidden` then).
 * `proactive_shown` kept firing when the window opened, seen or not: on computers it went from about 277 sessions a day
 * to about 412, and closes from about 158 to 52. "Shown" again means what it meant before 27 Nov: the window was on
 * screen. A window that opens hidden says so once (`held`), and says "shown" when it first appears.
 *
 * No imports, nothing read but the document: the tests run it in node with a stand-in document.
 */

/** The chat's own window as the site's corner-away.ts names it (not a window a page embeds). */
export const CHAT_PANEL = '#bbc-widget-root .bw-panel:not(.bw-panel--embedded)'
/** The attribute the site sets on <html> while it holds the window as its button. */
export const HELD_ATTR = 'data-chat-held'
/** How long after the window opens it is first looked at. The site decides one frame after the window is drawn, and
 *  the window is drawn a render after the opening: a fraction of a second covers both with room to spare. */
export const FIRST_LOOK_MS = 400

/** Whether the chat's own window is drawn and visible now: connected, a box with width and height, computed
 *  visibility not "hidden". */
export function panelOnScreen(doc: Document): boolean {
  try {
    const el = doc.querySelector<HTMLElement>(CHAT_PANEL)
    if (!el || !el.isConnected) return false
    const box = el.getBoundingClientRect()
    if (!(box.width > 0 && box.height > 0)) return false
    const view = doc.defaultView
    const style = view ? view.getComputedStyle(el) : null
    return !style || style.visibility !== 'hidden'
  } catch {
    return false // no document to read (a sandboxed frame): nothing is said to be on screen
  }
}

/**
 * Calls `seen(heldMs)` once, when the panel is on screen: at once (heldMs 0) or when it first becomes visible. Calls
 * `held()` once if it is hidden at the first look. Returns a stop function; stopping before it was seen calls nothing
 * more.
 *
 * The first look waits `firstLookMs` (the site sets its attribute one frame after the window is drawn); later looks
 * follow the <html> element's `data-chat-held`, the one attribute the site changes when it lets the window show.
 */
export function whenOnScreen(
  doc: Document,
  seen: (heldMs: number) => void,
  held: () => void,
  o: { firstLookMs?: number; now?: () => number } = {},
): () => void {
  const now = o.now ?? Date.now
  let done = false
  let heldAt: number | null = null
  let observer: MutationObserver | null = null
  const stop = () => {
    done = true
    clearTimeout(timer)
    observer?.disconnect()
    observer = null
  }
  const look = () => {
    if (done || !panelOnScreen(doc)) return false
    const heldMs = heldAt === null ? 0 : Math.max(1, now() - heldAt)
    stop()
    seen(heldMs)
    return true
  }
  const timer = setTimeout(() => {
    if (done || look()) return
    heldAt = now()
    held()
    try {
      const Observer = doc.defaultView?.MutationObserver ?? globalThis.MutationObserver
      if (!Observer) return // nothing to follow it with: it stays held, and no "shown" is guessed
      observer = new Observer(() => { look() })
      observer.observe(doc.documentElement, { attributes: true, attributeFilter: [HELD_ATTR] })
    } catch {
      observer = null // no document to watch: it stays held, and no "shown" is guessed
    }
  }, o.firstLookMs ?? FIRST_LOOK_MS)
  return stop
}
