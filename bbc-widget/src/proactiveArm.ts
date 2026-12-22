/**
 * The proactive chat's side for this visit (bbc-chatbot-api app/services/proactive.py, visit_arm; owner, 21 Dec 2026:
 * 5% of the visitors see no card). The server names it on every answer of POST /chat/live while some visitors get no
 * card ("proactive" or "control"; nothing while everyone gets cards). posthog.ts puts it on the PostHog session
 * (tagSession), so every event of the visit carries it, the widget's and the site's own (the quote form's, the page
 * views): the visits with a lead are counted per side, also the visits that never reach a card's moment, which
 * proactive_eligible's `arm` does not see.
 *
 * It decides nothing here: the server answers each moment by the same side (arm_for), and a control visitor's
 * moments get its "no" as before. The side is the visitor's (as test 1's, formLeftTest.ts): kept with the visitor id
 * it was named for, and it counts only while that id is this browser's (api.ts VISITOR_KEY).
 *
 * No imports: the tests run it in node. Storage refused: it lives in this page's memory.
 */

export type ProactiveArm = 'proactive' | 'control'

/** The name the side has on every event of the visit. */
export const PROACTIVE_ARM_PROP = 'proactive_arm'

/** Where this browser keeps its visitor id (api.ts VISITOR_KEY, the same key). */
const VISITOR_ID_KEY = 'bbc_visitor_id'
const ARM_KEY = 'bbc_proactive_arm'

/** A side the server named, with the visitor it named it for. */
export interface HeldProactiveArm { arm: ProactiveArm; visitorId: string }

let armInPage: HeldProactiveArm | null | undefined

function ssGet(k: string): string | null { try { return sessionStorage.getItem(k) } catch { return null } }
function ssSet(k: string, v: string) { try { sessionStorage.setItem(k, v) } catch { /* this page's memory holds it */ } }
function ssRemove(k: string) { try { sessionStorage.removeItem(k) } catch { /* this page's memory holds it */ } }
function lsGet(k: string): string | null { try { return localStorage.getItem(k) } catch { return null } }

/** The visitor id this browser keeps now, or null (none, or storage refused: no visitor a side can follow). */
function currentVisitor(): string | null {
  return lsGet(VISITOR_ID_KEY) || null
}

/** Only the two sides the server names; anything else is no side. */
export function readProactiveArm(v: unknown): ProactiveArm | null {
  return v === 'proactive' || v === 'control' ? v : null
}

/** "<side>:<visitor id>" as kept in sessionStorage, or null for anything else. */
export function readHeldProactiveArm(v: string | null): HeldProactiveArm | null {
  const i = v ? v.indexOf(':') : -1
  if (!v || i < 0) return null
  const arm = readProactiveArm(v.slice(0, i))
  const visitorId = v.slice(i + 1)
  return arm && visitorId ? { arm, visitorId } : null
}

/** The visit's side for the visitor this browser has now, or null (everyone gets cards, no answer yet, or the side
 *  another visitor's). */
export function proactiveArm(): ProactiveArm | null {
  const held = armInPage !== undefined ? armInPage : readHeldProactiveArm(ssGet(ARM_KEY))
  return held && held.visitorId === currentVisitor() ? held.arm : null
}

/** A /chat/live answer for `visitorId` came: its `proactive_chat` is that visitor's side; an answer without one means
 *  everyone gets cards. */
export function noteProactiveArm(v: unknown, visitorId: string): void {
  const a = readProactiveArm(v)
  armInPage = a && visitorId ? { arm: a, visitorId } : null
  if (armInPage) ssSet(ARM_KEY, `${armInPage.arm}:${visitorId}`)
  else ssRemove(ARM_KEY)
}

/** A PostHog that can tag its session (posthog-js: register_for_session, unregister_for_session). */
export interface SessionTagger {
  register_for_session?: (props: Record<string, unknown>) => unknown
  unregister_for_session?: (name: string) => unknown
  get_session_id?: () => unknown
}

/** What tagSession did last: the PostHog it tagged, with which side (null: it took the tag off), and in which of its
 *  sessions (null: it names none). */
export interface SessionTag { on: SessionTagger; arm: ProactiveArm | null; sid: string | null }

/**
 * Puts the side on `ph`'s session, so the events the site itself sends (the quote form's, the page views) carry it as
 * the widget's do; takes it off when the visit has no side any more (everyone gets cards again, or the visitor id
 * changed). Does nothing when `ph` already holds this side in this session (`last`), so it can be called before every
 * event. Returns what it holds now, for the next call. Never throws: a PostHog without these calls is left as it is.
 *
 * PostHog drops what was registered for a session when it starts a new one (30 minutes idle, 24 hours long): the
 * side is put on the new session at the next call (CodeRabbit #340). And it keeps a session's properties across the
 * pages of a visit, while `last` starts empty on each page: so the first call of a page with no side takes the tag
 * off once, whether or not this page put it there (the server stopped naming sides while the visit went on).
 */
export function tagSession(ph: SessionTagger | undefined, arm: ProactiveArm | null, last: SessionTag | null): SessionTag | null {
  if (!ph) return last
  let sid: string | null = null
  try {
    const id = ph.get_session_id?.()
    sid = typeof id === 'string' && id ? id : null
  } catch { /* a PostHog that names no session: tagged once */ }
  const same = !!last && last.on === ph
  if (same && last.arm === arm && (!arm || last.sid === sid)) return last
  try {
    if (arm) ph.register_for_session?.({ [PROACTIVE_ARM_PROP]: arm })
    else ph.unregister_for_session?.(PROACTIVE_ARM_PROP)
  } catch {
    // Tracking never breaks the chat; not held, so the next event tries again.
    return same ? last : null
  }
  return { on: ph, arm, sid }
}

/** For the tests alone: this page's memory as at its start. */
export function resetProactiveArmForTests(): void {
  armInPage = undefined
}
