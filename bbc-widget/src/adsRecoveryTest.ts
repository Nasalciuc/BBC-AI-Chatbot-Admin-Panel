/**
 * The recovery test (bbc-chatbot-api app/services/proactive.py, ads_recovery; the handover plan of 2 Dec 2026, part 2).
 * On BBC, a computer visit from a paid Bing click: the Ads panel opened by itself, the visitor left it untouched, and
 * the site's quote form refused only contact fields. The server names this visitor's arm on every answer of
 * POST /chat/live while the test runs ("on" or "off"; nothing while it is off). With an arm, the widget asks for the row
 * beside that form at the moment itself (proactive.ts, `adsRecovery`), on both arms: "on" gets the row and the panel
 * makes room for it; "off" is asked and counted, never shown, and its panel stays. No arm: the widget never asks and the
 * panel stays for everyone, as before the test.
 *
 * The arm is the visitor's (as test 1's, formLeftTest.ts): kept with the visitor id it was named for, and it counts only
 * while that id is this browser's (api.ts VISITOR_KEY). The ask is once a visit: what came of it stays the visit's.
 *
 * No imports: the tests run it in node. Storage refused: it lives in this page's memory.
 */

export type AdsRecoveryArm = 'on' | 'off'

/** The word the widget says when it asks for the row in the panel's place (the server's ADS_RECOVERY). */
export const ADS_RECOVERY_ASK = 'ads_panel'
/** The "off" arm's answer (the server's ADS_RECOVERY_OFF): asked and counted, never shown. */
export const ADS_RECOVERY_OFF_ARM = 'ads_recovery_off'

/** Where this browser keeps its visitor id (api.ts VISITOR_KEY, the same key). */
const VISITOR_ID_KEY = 'bbc_visitor_id'
const ARM_KEY = 'bbc_ads_recovery_arm'
const ASKED_KEY = 'bbc_ads_recovery_asked'

/** An arm the server named, with the visitor it named it for. */
export interface HeldRecoveryArm { arm: AdsRecoveryArm; visitorId: string }

let armInPage: HeldRecoveryArm | null | undefined
let askedInPage = false
const listeners = new Set<() => void>()

function ssGet(k: string): string | null { try { return sessionStorage.getItem(k) } catch { return null } }
function ssSet(k: string, v: string) { try { sessionStorage.setItem(k, v) } catch { /* this page's memory holds it */ } }
function ssRemove(k: string) { try { sessionStorage.removeItem(k) } catch { /* this page's memory holds it */ } }
function lsGet(k: string): string | null { try { return localStorage.getItem(k) } catch { return null } }

/** The visitor id this browser keeps now, or null (none, or storage refused: no visitor the test can follow). */
function currentVisitor(): string | null {
  return lsGet(VISITOR_ID_KEY) || null
}

/** Only the two arms the server names; anything else is no arm. */
export function readRecoveryArm(v: unknown): AdsRecoveryArm | null {
  return v === 'on' || v === 'off' ? v : null
}

/** "<arm>:<visitor id>" as kept in sessionStorage, or null for anything else. */
export function readHeldRecoveryArm(v: string | null): HeldRecoveryArm | null {
  const i = v ? v.indexOf(':') : -1
  if (!v || i < 0) return null
  const arm = readRecoveryArm(v.slice(0, i))
  const visitorId = v.slice(i + 1)
  return arm && visitorId ? { arm, visitorId } : null
}

/** The visit's arm for the visitor this browser has now, or null (the test off, no answer yet, or the arm another
 *  visitor's). */
export function adsRecoveryArm(): AdsRecoveryArm | null {
  const held = armInPage !== undefined ? armInPage : readHeldRecoveryArm(ssGet(ARM_KEY))
  return held && held.visitorId === currentVisitor() ? held.arm : null
}

/** A /chat/live answer for `visitorId` came: its `ads_recovery` is that visitor's arm; an answer without one means the
 *  test is off. Whoever listens (proactive.ts) hears it when the arm of now changed. */
export function noteAdsRecoveryArm(v: unknown, visitorId: string): void {
  const before = adsRecoveryArm()
  const a = readRecoveryArm(v)
  armInPage = a && visitorId ? { arm: a, visitorId } : null
  if (armInPage) ssSet(ARM_KEY, `${armInPage.arm}:${visitorId}`)
  else ssRemove(ARM_KEY)
  if (adsRecoveryArm() === before) return
  for (const hear of [...listeners]) {
    try { hear() } catch { /* one listener never costs the others their word */ }
  }
}

/** Hear when the arm of now changes (named, taken back, or another visitor's). Returns how to stop listening. */
export function onAdsRecoveryArm(hear: () => void): () => void {
  listeners.add(hear)
  return () => { listeners.delete(hear) }
}

/** This visit asked for the row in the panel's place and the "off" arm's answer came: it asks no more. */
export function noteAdsRecoveryAsked(): void {
  askedInPage = true
  ssSet(ASKED_KEY, '1')
}

export function adsRecoveryAsked(): boolean {
  return askedInPage || ssGet(ASKED_KEY) === '1'
}

/** For the tests alone: this page's memory as at its start. */
export function resetAdsRecoveryForTests(): void {
  armInPage = undefined
  askedInPage = false
  listeners.clear()
}
