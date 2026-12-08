// bbc-widget/src/utm.ts — where the visitor came from: campaign tags, click ids, referrer (first campaign touch)

const UTM_KEY = 'bbc_utm'
const UTM_PARAMS = ['utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content'] as const
// Platform click IDs (Google/Facebook/Microsoft auto-tagging), under the names the lead keeps them by. gbraid and wbraid
// are Google's click ids for visits from Apple devices and apps, where gclid is not set; oppref is ChatGPT's ad click.
// The site keeps all three (its attribution.ts CLICK_ID_PARAMS); the chat did not, so the same visitor's form lead had
// them and the chat lead had not.
const CLICK_IDS = ['gclid', 'gbraid', 'wbraid', 'fbclid', 'msclkid', 'ttclid', 'kayak_click_id', 'kclid', 'oppref'] as const
/**
 * Kayak's click id reaches the address as `kayakclickid` (what the site reads, its attribution.ts). The chat looked
 * only for `kayak_click_id` and `kclid`, so none of 14,303 Kayak sessions in 14 days (to 7 Dec 2026) gave the chat
 * lead a click id. It is kept under `kayak_click_id`, the name the server, the CRM block and the visit registry
 * already read. The name Kayak sends today comes first; the older names stay as fallbacks.
 */
const KAYAK_ID_PARAMS = ['kayakclickid', 'kayak_click_id', 'kclid'] as const

/** The click ids an address names, by the lead's names (CLICK_IDS); Kayak's under `kayak_click_id` (KAYAK_ID_PARAMS).
 *  `read` shapes each value as its caller always did (the page load keeps it as it came; the PostHog entry trims it). */
function clickIdsOf(params: URLSearchParams, read: (v: string) => string = (v) => v): Kept {
  const out: Kept = {}
  for (const cid of CLICK_IDS) {
    const val = read(params.get(cid) || '')
    if (val) out[cid] = val
  }
  for (const name of KAYAK_ID_PARAMS) {
    const val = read(params.get(name) || '')
    if (val) {
      out.kayak_click_id = val
      break
    }
  }
  return out
}

export type UtmFields = Partial<Record<(typeof UTM_PARAMS)[number], string>>

type Kept = Record<string, string>

/**
 * What THIS page load saw in the address bar. The tab's storage carries it from page to page; it is not the
 * only place it is kept. Between 10 Sep and 4 Nov 2026, 90 of the 725 chats started in Apple's browsers (Safari,
 * Chrome on iPhone, the Facebook and Instagram apps on iPhone) reached the server with nothing at all, not even
 * their page: when the form was sent, the tab's storage gave nothing back. In every other browser: 0 of 596.
 * Why it happens there is not known (a blocked storage, or one emptied after the capture). Either way, with
 * this copy what the page load saw still reaches the lead.
 */
let seen: Kept | null = null
// The site let the chat keep where the visitor came from (captureUtm's `attribution`): the session's source too.
let attributionOn = true

function readStored(): Kept | null {
  try {
    const raw = sessionStorage.getItem(UTM_KEY)
    const kept = raw ? JSON.parse(raw) : null
    return kept && typeof kept === 'object' && !Array.isArray(kept) ? kept : null
  } catch {
    return null // storage blocked, or a value that is not ours
  }
}

/** A campaign tag or an ad click id: something that says where the visitor came from. */
function namesASource(kept: Kept | null): boolean {
  return !!kept && [...UTM_PARAMS, ...CLICK_IDS].some((k) => !!kept[k])
}

/**
 * Capture UTM params from the current URL (first campaign touch of the tab).
 * Call once at widget init — before render.
 *
 * First touch: what the tab already knows is kept. One exception: a tab whose first page named no source
 * (a visitor who typed the address, then came back through an ad in the same tab) takes the first page that
 * does. A page without tags never replaces one with tags.
 *
 * `attribution: false`: the site loaded the chat for a visitor who has not accepted marketing cookies (the script
 * tag's data-attribution="off"). Then nothing is kept, no campaign tags, click ids, referrer or Analytics id, and
 * anything an earlier page of the tab kept is dropped; the lead still names its page (getUtm).
 */
export function captureUtm({ attribution = true }: { attribution?: boolean } = {}): void {
  attributionOn = attribution
  if (!attribution) {
    seen = null
    try { sessionStorage.removeItem(UTM_KEY) } catch { /* storage blocked: nothing was kept */ }
    return
  }
  const data: Kept = {}
  try {
    const params = new URLSearchParams(window.location.search)
    for (const k of UTM_PARAMS) {
      const v = params.get(k)
      if (v) data[k] = v
    }
    // Also capture page context
    const pageUrl = window.location.href.split('?')[0]
    if (pageUrl) data.page_url = pageUrl
    if (document.referrer) data.referrer = document.referrer

    Object.assign(data, clickIdsOf(params))

    // Google Analytics client ID from _ga cookie
    try {
      const gaCookie = document.cookie.split(';').map(c => c.trim()).find(c => c.startsWith('_ga='))
      if (gaCookie) {
        // _ga=GA1.2.XXXXXXXXXX.XXXXXXXXXX → extract client ID part
        const parts = gaCookie.split('=')[1]?.split('.')
        if (parts && parts.length >= 4) {
          data.google_analytics_client_id = parts.slice(2).join('.')
        }
      }
    } catch { /* cookie access blocked */ }
  } catch { /* SSR / iframe sandbox — ignore */ }

  if (Object.keys(data).length === 0) return
  seen = data
  try {
    const stored = readStored()
    if (!stored || (!namesASource(stored) && namesASource(data))) {
      sessionStorage.setItem(UTM_KEY, JSON.stringify(data))
    }
  } catch { /* storage blocked: `seen` still carries this page's tags to the lead */ }
}

const bareHost = (h: string) => h.trim().toLowerCase().replace(/^www\./, '')

/** Another site's address: http(s), on a host that is not `host` (this site's own page leads nowhere new). */
function otherSite(url: string, host: string): boolean {
  try {
    const u = new URL(url)
    return (u.protocol === 'http:' || u.protocol === 'https:') && bareHost(u.hostname) !== bareHost(host)
  } catch {
    return false
  }
}

/** The tab's record says where the visit came from: a campaign tag, a click id, or another site's page before it. */
export function namesWhereFrom(kept: Kept | null | undefined, host: string): boolean {
  return namesASource(kept ?? null) || (!!kept?.referrer && otherSite(kept.referrer, host))
}

/**
 * Where the visit came from as the PostHog session of the visit says it (posthog.ts posthogSessionEntry): its first
 * page's campaign tags and click ids, and the site it came from — the lead's own keys, plus `source_via: 'posthog'`.
 * `source_via: 'direct'` alone when PostHog saw no site before it ("$direct"). Nothing when it says nothing.
 *
 * Point D of "Conversia în chat" (23 Nov): on 14-22 Nov 33 chats reached the server with no source at all, 14 of them
 * with a contact, over half from Apple's browsers (the tab's storage, above), and PostHog knew 29 of them: 16 direct,
 * 10 from Facebook or Instagram, 3 others. Only the known keys are read from its first page's address, never the rest
 * of it. Pure: the entry comes in as an argument.
 */
export function sessionSource(entry: unknown, host: string): Kept {
  if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return {}
  const e = entry as Record<string, unknown>
  const str = (v: unknown, max: number) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : '')
  const out: Kept = {}
  for (const k of [...UTM_PARAMS, ...CLICK_IDS]) {
    const v = str(e[`$session_entry_${k}`], 200)
    if (v) out[k] = v
  }
  const url = str(e.$session_entry_url, 2000)
  if (url) {
    try {
      const params = new URL(url).searchParams
      for (const k of UTM_PARAMS) {
        const v = (params.get(k) || '').trim().slice(0, 200)
        if (v && !out[k]) out[k] = v
      }
      for (const [k, v] of Object.entries(clickIdsOf(params, (v) => v.trim().slice(0, 200)))) {
        if (!out[k]) out[k] = v
      }
    } catch { /* not an address: its tags stay unread */ }
  }
  const referrer = str(e.$session_entry_referrer, 1000)
  if (referrer && otherSite(referrer, host)) out.referrer = referrer
  if (Object.keys(out).length) return { ...out, source_via: 'posthog' }
  return referrer === '$direct' ? { source_via: 'direct' } : {}
}

/** What the chat adds to the tab's record about where the visit came from: the PostHog session's word
 *  (sessionSource) when the record names nothing, and only where the site let the chat keep it (captureUtm). */
export function sourceToAdd(kept: Kept, entry: unknown, host: string): Kept {
  if (!attributionOn || namesWhereFrom(kept, host)) return {}
  return sessionSource(entry, host)
}

/**
 * What the lead carries: the tab's first touch, else what this page load saw, else the page alone.
 */
export function getUtm(): UtmFields & {
  page_url?: string
  referrer?: string
  google_analytics_client_id?: string
  kayak_click_id?: string
  gclid?: string
  gbraid?: string
  wbraid?: string
  fbclid?: string
  msclkid?: string
  ttclid?: string
  kclid?: string
  oppref?: string
} {
  const stored = readStored()
  // The tab's record wins, unless it names no source and this page load saw one (the write was refused).
  if (stored && (namesASource(stored) || !namesASource(seen))) return stored
  if (seen) return seen
  // Nothing kept (attribution off, or nothing to capture): the page the chat is on, without its query.
  try {
    const page_url = window.location.href.split('?')[0]
    return page_url ? { page_url } : {}
  } catch {
    return {}
  }
}
