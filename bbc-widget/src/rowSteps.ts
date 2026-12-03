/**
 * The row beside the quote form, step by step (the handover plan of 2 Dec 2026, part 4, Bing on a phone first).
 *
 * Between 26 Nov and 2 Dec the row came in 497 phone visits (BBC 237, BCT 260) and two in three of them ended with
 * no request of any kind. Nothing said which step was lost: `proactive_shown` says the row was put on the page, not
 * that it was on the screen (under the form's button it can sit below the fold, behind the keyboard the refused field
 * opened, or cut by the window the form lives in), and the clicks PostHog keeps by itself say nothing of what was
 * typed in it or why a press sent nothing. One event, `proactive_row_step`, for each step:
 *
 *   placed  where the row is once the page has settled after the refusal: on the screen or not, how far off it, the
 *           keyboard up, something drawn over it (`hidden` when the tab itself was in the background);
 *   seen    half of it has been on the screen for a whole second (at once, or after a scroll), in a tab the visitor
 *           is looking at: how long after it came;
 *   given   its field took the email the visitor had typed in the form (formEmail.ts);
 *   focus   the visitor went into its field (`led`: a press that sent nothing put the cursor there);
 *   typed   they typed in it;
 *   send    each press of its button or Enter: "ok", or why not ("empty", "bad_email", "bad_phone", "bad_either";
 *           "filled" when the press only brought the form's email into the field, for the visitor to see first),
 *           and whether what was pressed with was the form's email (`given`).
 *
 * Never what was typed: step names and reasons only. Measured, nothing else changes.
 *
 * No imports: the tests run it in node.
 */

/** The share of the row's height that must be on the screen for it to count as there. */
export const SEEN_SHARE = 0.5
/** The page settles after a refusal (the site scrolls to the refused field, the keyboard opens): the row's place is
 *  first read this long after it came. */
export const SETTLE_MS = 1_000
/** How often the row's place is read while it is up, and how many reads in a row make it "seen": half of it on the
 *  screen for one continuous second (the measure advertising uses for a thing that could be noticed). */
export const SEEN_EVERY_MS = 500
export const SEEN_READS = 3
/** At most this many presses are told apart: a field hammered a hundred times says nothing new. */
export const MAX_SENDS = 5
/** The row is probed at this many heights for what is drawn there (FormRow reads them with elementFromPoint). */
export const PROBES = 4

export interface Band { top: number; height: number }
export type SendResult = 'ok' | 'empty' | 'bad_email' | 'bad_phone' | 'bad_either' | 'filled'

/** One reading of the row's place: its top and bottom as getBoundingClientRect gives them, the part of the page the
 *  visitor sees, and at how many of the probed heights the row itself is what is drawn (`probes` of them were asked;
 *  0 when the browser cannot say, and then the place alone decides). `visible`: the tab is the one the visitor is
 *  looking at; a tab in the background still gives the row a place and answers the probes (CodeRabbit #313). Left
 *  out by a browser that cannot say, and then the place decides. */
export interface RowPlace {
  top: number; bottom: number; band: Band; keyboard: boolean; innerHeight: number
  drawn?: number; probes?: number; visible?: boolean
}

/** The part of the page the visitor sees, in the layout viewport's own coordinates: the visual viewport (the
 *  keyboard and a pinch zoom shrink it) when the browser has one, else the window. */
export function screenBand(visual: { offsetTop?: number; height?: number } | null | undefined, innerHeight: number): Band {
  const height = visual && typeof visual.height === 'number' && visual.height > 0 ? visual.height : innerHeight
  const top = visual && typeof visual.offsetTop === 'number' && visual.offsetTop > 0 ? visual.offsetTop : 0
  return { top, height: Math.max(0, height) }
}

/** How much of the row (its top and bottom, as getBoundingClientRect gives them) is on the screen: 0 to 1. */
export function shareOnScreen(top: number, bottom: number, band: Band): number {
  const height = bottom - top
  if (!(height > 0) || !(band.height > 0)) return 0
  const seen = Math.min(bottom, band.top + band.height) - Math.max(top, band.top)
  return Math.max(0, Math.min(1, seen / height))
}

/** Where the row is when it is not on the screen: whole pixels below its lower edge (positive) or above its upper
 *  edge (negative); 0 when any of it shows. */
export function offScreenPx(top: number, bottom: number, band: Band): number {
  const edge = band.top + band.height
  if (top >= edge) return Math.round(top - edge) || 1
  if (bottom <= band.top) return Math.round(bottom - band.top) || -1
  return 0
}

/** The keyboard is taking part of the screen: the visual viewport is well short of the window's height. A guess
 *  from sizes alone (no browser says it): a quarter of the window gone. */
export function keyboardUp(visual: { height?: number } | null | undefined, innerHeight: number): boolean {
  return !!visual && typeof visual.height === 'number' && visual.height > 0 && innerHeight > 0
    && visual.height < innerHeight * 0.75
}

/** The heights the row is probed at: the middle of each of `n` equal slices of it, top to bottom. */
export function probeHeights(top: number, bottom: number, n: number = PROBES): number[] {
  const height = bottom - top
  if (!(height > 0) || !(n > 0)) return []
  return Array.from({ length: n }, (_, i) => top + (height * (i + 0.5)) / n)
}

/** Whether a height is on the screen. */
export function inBand(y: number, band: Band): boolean {
  return band.height > 0 && y >= band.top && y <= band.top + band.height
}

/** Half of the row is where the visitor can see it: on the screen by its place, and the row itself drawn at half of
 *  the probed heights (a window that cuts its content, or a bar over the page, leaves the place and hides the row). */
export function rowInView(p: RowPlace): boolean {
  if (shareOnScreen(p.top, p.bottom, p.band) < SEEN_SHARE) return false
  return !(p.probes && p.probes > 0) || (p.drawn ?? 0) / p.probes >= SEEN_SHARE
}

/** The row's place is on the screen and something else is drawn there. */
export function rowCovered(p: RowPlace): boolean {
  return shareOnScreen(p.top, p.bottom, p.band) >= SEEN_SHARE && !rowInView(p)
}

/** Why a press sent nothing, as the event says it: the field's own reading (channel.ts readRowContact) with an
 *  empty field told apart from a wrong one. */
export function sendResult(value: string, error: 'email' | 'phone' | 'either' | null): SendResult {
  if (error === null) return 'ok'
  if (!(value || '').trim()) return 'empty'
  return error === 'email' ? 'bad_email' : error === 'phone' ? 'bad_phone' : 'bad_either'
}

/**
 * The steps of one row, each told once (`send` up to MAX_SENDS times) through `tell`. `read` gives the row's place
 * now, or null once it is gone. `watch()` starts the reads and returns how to stop them.
 */
export function rowSteps(
  tell: (step: string, props: Record<string, unknown>) => void,
  read: () => RowPlace | null,
  clock: () => number = () => Date.now(),
) {
  const placedAt = clock()
  const told = new Set<string>()
  let sends = 0
  let sentOk = false
  let reads = 0
  let timer: ReturnType<typeof setInterval> | null = null
  const since = () => Math.round((clock() - placedAt) / 100) / 10
  const once = (step: string, props: Record<string, unknown> = {}) => {
    if (told.has(step)) return
    told.add(step)
    try { tell(step, props) } catch { /* a measurement never costs the row */ }
  }
  const look = () => {
    let now: RowPlace | null = null
    try { now = read() } catch { now = null }
    if (!now) return
    // A tab in the background shows the visitor nothing, wherever the row is on its page: such a read is never in
    // view, and the second the row must stay on the screen starts over once they are back.
    const hidden = now.visible === false
    const inView = !hidden && rowInView(now)
    if (!told.has('placed')) {
      once('placed', {
        in_view: inView, share: Math.round(shareOnScreen(now.top, now.bottom, now.band) * 10) / 10,
        covered: rowCovered(now), off_px: offScreenPx(now.top, now.bottom, now.band), keyboard: now.keyboard,
        screen_h: Math.round(now.band.height), window_h: Math.round(now.innerHeight),
        row_h: Math.round(now.bottom - now.top), after_s: since(), ...(hidden ? { hidden: true } : {}),
      })
    }
    if (told.has('seen')) return
    reads = inView ? reads + 1 : 0
    if (reads >= SEEN_READS) {
      once('seen', { after_s: since() })
      stop()
    }
  }
  const stop = () => {
    if (timer !== null) clearInterval(timer)
    timer = null
  }
  return {
    watch(): () => void {
      look()
      if (!told.has('seen')) timer = setInterval(look, SEEN_EVERY_MS)
      return stop
    },
    look,
    /** The tab went to the background: the second on the screen starts over, even when the visitor is back before
     *  the next read (CodeRabbit #313, round 2: a hidden spell between two reads went unseen). */
    away: () => { reads = 0 },
    given: () => once('given', { after_s: since() }),
    focus: (led = false) => once('focus', { after_s: since(), led }),
    typed: () => once('typed', { after_s: since() }),
    send(result: SendResult, given = false) {
      // After the one that went, a second click of the same send says nothing new.
      if (sentOk || sends >= MAX_SENDS) return
      sentOk = result === 'ok'
      sends++
      try { tell('send', { result, attempt: sends, after_s: since(), given }) } catch { /* a measurement never costs the row */ }
    },
  }
}
