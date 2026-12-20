/**
 * gen 3's scores of this visit, as the site shares them with the chat (buybusinessclass-website,
 * src/scripts/gen3-shadow.ts shareWithChat; owner, 19 Dec 2026: "gen 3 plus the Claude model that says exactly when
 * the chat starts"). The site leaves the latest score of each moment of the visit (0, 15, 30, 60, 120 s) under one
 * localStorage key and says each one as a `bbc:gen3` event. Only with the visitor's analytics consent, which the site
 * checks: without it there is nothing here, and the chat's moments are today's.
 *
 * What the chat does with them (proactive.ts, triggers.ts pickTrigger and the server's proactive_decider): every
 * moment asks the server with the visit's scores, and each new score from GEN3_FROM_S on is a moment of its own (gen3),
 * at which Claude decides whether the card comes now. The chat's prompt gets the latest score as a band (gen3Band).
 * The moments are looked at every second (proactive.ts), so a score is read within a second of its arrival.
 *
 * A share of another visit (another PostHog session), older than GEN3_FRESH_MS or dated in the future is none: it says
 * nothing about now.
 */

export const GEN3_KEY = 'bbc_gen3_chat'
/** The first score worth a moment of its own: at 0 s gen 3 tells little (AUC 0.60 on 18-19 Dec), from 15 s it does. */
export const GEN3_FROM_S = 15
export const GEN3_FRESH_MS = 30 * 60 * 1000
/** A share dated later than now by more than this was not written by this visit's clock: none (a value written by
 *  hand, far in the future, would otherwise stay "fresh" for good). */
export const GEN3_AHEAD_MS = 60 * 1000
const MOMENTS = [0, 15, 30, 60, 120]

export interface Gen3Share {
  sid: string
  version: string
  /** Seconds of the visit → score, the moments that were scored. */
  scores: Record<string, number>
  at: number
}

/** The share as the site wrote it, kept to the five moments and to scores in [0, 1]; null when it is another visit's
 *  (`sid` given and different, whatever the letters' case), too old, dated in the future, or no share at all. */
export function parseShare(raw: unknown, sid: string | null | undefined, now: number): Gen3Share | null {
  if (!raw || typeof raw !== 'object') return null
  const r = raw as Record<string, unknown>
  if (typeof r.sid !== 'string' || !r.sid) return null
  if (sid && r.sid.toLowerCase() !== sid.toLowerCase()) return null
  if (typeof r.at !== 'number' || !Number.isFinite(r.at)) return null
  if (now - r.at > GEN3_FRESH_MS || r.at - now > GEN3_AHEAD_MS) return null
  const given = r.scores && typeof r.scores === 'object' ? r.scores as Record<string, unknown> : {}
  const scores: Record<string, number> = {}
  for (const t of MOMENTS) {
    const p = given[String(t)]
    if (typeof p === 'number' && Number.isFinite(p) && p >= 0 && p <= 1) scores[String(t)] = p
  }
  if (!Object.keys(scores).length) return null
  return { sid: r.sid, version: typeof r.version === 'string' ? r.version.slice(0, 40) : '', scores, at: r.at }
}

/** This visit's share now, or null (no consent, nothing scored yet, another visit's, storage blocked). */
export function readGen3(sid: string | null | undefined, now = Date.now()): Gen3Share | null {
  try {
    return parseShare(JSON.parse(localStorage.getItem(GEN3_KEY) || 'null'), sid, now)
  } catch {
    return null  // storage blocked or the value unreadable: no scores, the chat's moments are today's
  }
}

/** The latest moment scored and its score. */
export function latestScore(share: Gen3Share | null): { t: number; p: number } | null {
  if (!share) return null
  let best: { t: number; p: number } | null = null
  for (const t of MOMENTS) {
    const p = share.scores[String(t)]
    if (typeof p === 'number') best = { t, p }
  }
  return best
}

/** Whether a gen3 moment is due: a score from GEN3_FROM_S on that this visit has not been asked about yet. */
export function gen3Due(share: Gen3Share | null, askedT: number): boolean {
  const last = latestScore(share)
  return !!last && last.t >= GEN3_FROM_S && last.t > askedT
}

/** What an offer request carries of the share: the scores and the model's version. */
export function gen3Payload(share: Gen3Share | null): { scores: Record<string, number>; version?: string } | undefined {
  if (!share) return undefined
  return { scores: { ...share.scores }, ...(share.version ? { version: share.version } : {}) }
}

/** The band the chat's prompt reads (the server's proactive_decider.gen3_band): under 0.10, under 0.40, the rest. */
export function gen3Band(p: number | null | undefined): 'low' | 'medium' | 'high' | null {
  if (typeof p !== 'number' || !Number.isFinite(p) || p < 0 || p > 1) return null
  return p < 0.1 ? 'low' : p < 0.4 ? 'medium' : 'high'
}

/** The band of the visit's latest score, for the chat's prompt: only from a score at GEN3_FROM_S on (at 0 s gen 3
 *  tells little, the same line gen3Due draws). */
export function chatBand(share: Gen3Share | null): 'low' | 'medium' | 'high' | null {
  const last = latestScore(share)
  return last && last.t >= GEN3_FROM_S ? gen3Band(last.p) : null
}

// sessionStorage: the latest gen 3 moment this visit's chat already asked about (`sid:t`, askedMark), so a page load
// does not ask the same score again.
export const GEN3_ASKED_KEY = 'bbc_gen3_asked'

/** What the tab keeps of a moment asked: the visit it was asked in (the share's `sid`) and the moment. */
export function askedMark(sid: string | null | undefined, t: number): string {
  return `${sid || ''}:${t}`
}

/** A gen3 moment's answer is waited for this long (the server's deeper model decides it, within its own 6 s): no card
 *  waits on it, the visit only keeps its moment meanwhile. Every other moment waits OFFER_TIMEOUT_MS (triggers.ts). */
export const GEN3_OFFER_TIMEOUT_MS = 9000

/** The most of the visit's codes an offer request carries (the server's visit_stream.MAX_CODES). */
export const STREAM_MAX = 80
// gen 3's token: letters and digits, a colon, seconds to one decimal (gen3/scoring/index.ts TOKEN).
const TOKEN = /^[A-Za-z0-9]{1,8}:\d{1,6}(\.\d)?$/

type Gen3Tracker = { sequence?: () => unknown; secondsSinceStart?: () => unknown }

/** The visit's own events as gen 3's tracker on the page has them (the site's window.bbcGen3, made only with the
 *  visitor's analytics consent; buybusinessclass-website src/scripts/gen3-shadow.ts): its last STREAM_MAX tokens
 *  (`code:seconds`, the codes of gen3/event_codes.md: what kind of thing happened, never what was typed) and the visit's
 *  age in seconds. null without a tracker (no consent, an older site, a page without it) or when it cannot be read. */
export function readStream(win: Window): { codes: string[]; ageS: number | null } | null {
  try {
    const tracker = (win as unknown as { bbcGen3?: Gen3Tracker | null }).bbcGen3
    if (!tracker || typeof tracker.sequence !== 'function') return null
    const seq = tracker.sequence()
    if (typeof seq !== 'string') return null
    const codes = seq ? seq.split(' ').filter((tok) => TOKEN.test(tok)).slice(-STREAM_MAX) : []
    const age = typeof tracker.secondsSinceStart === 'function' ? tracker.secondsSinceStart() : null
    const ageS = typeof age === 'number' && Number.isFinite(age) && age >= 0 ? Math.round(age) : null
    return { codes, ageS }
  } catch {
    return null  // the tracker failed to read its rows: the moment is asked without the visit's codes
  }
}

/** The latest moment asked about in this visit, as the tab keeps it (-1: none yet). A mark of another visit (the tab
 *  outlived its PostHog session, and the new visit's scores start again at 0) is none. */
export function readAskedT(kept: string | null, sid?: string | null): number {
  if (!kept) return -1
  const cut = kept.lastIndexOf(':')
  if (cut < 0) return -1
  if (kept.slice(0, cut).toLowerCase() !== (sid || '').toLowerCase()) return -1
  const raw = kept.slice(cut + 1)
  const t = Number(raw)
  return raw !== '' && Number.isInteger(t) && MOMENTS.includes(t) ? t : -1
}
