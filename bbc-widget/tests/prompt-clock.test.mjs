// One prompt at a time on the page (src/promptClock.ts; owner, 14 Dec 2026): the site's prompts read from the page, the
// watch that counts the quiet after the last prompt (the site's or this widget's), the rule in the moments
// (triggers.ts pickTrigger, formLeftBlocks, givesPromptBack) and its wiring in proactive.ts (pinned on the source: no
// DOM in these tests). Each rule with the case that does not enter it (CLAUDE.md, rule 5).

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  CHAT_PROMPT_AT_ATTR, CHAT_PROMPT_ATTR, PROMPT_ON_SCREEN_MAX_S, SITE_PROMPTS, markChatPrompt, sitePromptShown,
  sitePromptsShown, watchPrompts,
} from '../src/promptClock.ts'
import {
  DECISION_POLICY, KAYAK_VISIBLE_S, PROMPT_ASKS_AGAIN, PROMPT_QUIET_S, decisionOf, decisionProps, formLeftBlocks,
  givesMomentBack, givesPromptBack, givesRowBack, pickTrigger, promptQuiet,
} from '../src/triggers.ts'

const here = dirname(fileURLToPath(import.meta.url))
const hook = readFileSync(join(here, '..', 'src', 'proactive.ts'), 'utf8')

// A page for sitePromptShown: its prompts as plain objects, and the styles the browser would compute for them.
const el = (over = {}) => ({
  hidden: false, tagName: 'ASIDE', open: false, inWidget: false, rects: 1, visibility: 'visible', display: 'block',
  ...over,
  closest(sel) { return sel === '#bbc-widget-root' && this.inWidget ? {} : null },
  getClientRects() { return { length: this.rects } },
})
const pageWith = (...els) => ({
  asked: [],
  querySelectorAll(sel) { this.asked.push(sel); return els },
  defaultView: { getComputedStyle: (e) => ({ visibility: e.visibility, display: e.display }) },
})

test('the site\'s prompts: the marked ones and the offer\'s three, on screen only while drawn', () => {
  assert.equal(SITE_PROMPTS, '[data-site-prompt], [data-offer-a], [data-offer-b], [data-offer-c]')
  const page = pageWith(el())
  assert.equal(sitePromptShown(page), true)
  assert.deepEqual(page.asked, [SITE_PROMPTS])
  // An open dialog (the offer's A) is on screen; a closed one is not.
  assert.equal(sitePromptShown(pageWith(el({ tagName: 'DIALOG', open: true }))), true)
  assert.equal(sitePromptShown(pageWith(el({ tagName: 'dialog', open: false }))), false)
  // Not on screen: hidden (the offer before it shows), no box, the bar stepping aside (visibility), display none, and
  // anything of the widget's own.
  assert.equal(sitePromptShown(pageWith(el({ hidden: true }))), false)
  assert.equal(sitePromptShown(pageWith(el({ rects: 0 }))), false)
  assert.equal(sitePromptShown(pageWith(el({ visibility: 'hidden' }))), false)
  assert.equal(sitePromptShown(pageWith(el({ display: 'none' }))), false)
  assert.equal(sitePromptShown(pageWith(el({ inWidget: true }))), false)
  // One drawn among several that are not is enough.
  assert.equal(sitePromptShown(pageWith(el({ hidden: true }), el({ visibility: 'hidden' }), el())), true)
  // A page with none, a page it cannot read, no page: no prompt, and never a throw.
  assert.equal(sitePromptShown(pageWith()), false)
  assert.equal(sitePromptShown({ querySelectorAll() { throw new Error('no') } }), false)
  assert.equal(sitePromptShown(null), false)
  // A page without computed styles still reads its prompts by the rest.
  assert.equal(sitePromptShown({ querySelectorAll: () => [el()] }), true)
})

test('the watch counts the quiet from when a prompt was last on screen, the site\'s or the widget\'s', () => {
  let now = 1_000_000
  let shown = false
  const w = watchPrompts(() => shown, () => now)
  // Nothing yet: no quiet, nobody's prompt.
  assert.equal(w.look(), false)
  assert.equal(w.sinceS(), null)
  assert.equal(w.by(), null)
  // The site's offer shows, stays 4 s, goes.
  shown = true
  assert.equal(w.look(), true)
  assert.equal(w.sinceS(), 0)
  assert.equal(w.by(), 'site')
  now += 4000
  assert.equal(w.look(), true)
  shown = false
  now += 1000
  assert.equal(w.look(), false)
  now += 25_000
  assert.equal(w.sinceS(), 26)
  assert.equal(promptQuiet(w.sinceS()), true)
  now += 34_000
  assert.equal(w.sinceS(), PROMPT_QUIET_S)
  assert.equal(promptQuiet(w.sinceS()), false)
  // A card of the widget: the quiet holds for as long as it is on screen, a minute or ten.
  w.own(true, now)
  assert.equal(w.sinceS(), 0)
  assert.equal(w.by(), 'chat')
  now += 600_000
  assert.equal(w.sinceS(), 0)
  assert.equal(promptQuiet(w.sinceS()), true)
  // It goes: the quiet runs from then. A look that finds nothing changes neither.
  w.own(false, now)
  now += 2000
  assert.equal(w.look(), false)
  assert.equal(w.sinceS(), 2)
  assert.equal(w.by(), 'chat')
  // An earlier time never moves the last prompt back.
  w.own(false, now - 10_000)
  assert.equal(w.sinceS(), 2)
})

test('a prompt of the site left on screen counts for a minute, then its quiet runs; gone and back, again', () => {
  assert.equal(PROMPT_ON_SCREEN_MAX_S, 60)
  let now = 5_000_000
  let shown = true
  const w = watchPrompts(() => shown, () => now)
  assert.equal(w.look(), true)
  now += 59_000
  assert.equal(w.look(), true)
  assert.equal(w.sinceS(), 0)
  // A minute on screen: the page's by now. It counts from the minute's end.
  now += 2000
  assert.equal(w.look(), false)
  assert.equal(w.sinceS(), 1)
  now += 59_000
  assert.equal(w.look(), false)
  assert.equal(w.sinceS(), 60)
  assert.equal(promptQuiet(w.sinceS()), false)
  // It goes and comes back: a new prompt.
  shown = false
  assert.equal(w.look(), false)
  shown = true
  now += 1000
  assert.equal(w.look(), true)
  assert.equal(w.sinceS(), 0)
  assert.equal(w.by(), 'site')
})

test('each prompt of the site counts its own minute: one after a bar left open holds the cards again', () => {
  // CodeRabbit #321, round 47: one run for every prompt let a second prompt, come after a bar had been on screen for
  // 121 s, count as the page's at once, and a card could show over it.
  let now = 6_000_000
  const bar = { name: 'bar' }
  const offer = { name: 'offer' }
  let on = [bar]
  const w = watchPrompts(() => on, () => now)
  assert.equal(w.look(), true)
  now += 121_000
  assert.equal(w.look(), false)   // the bar alone, a minute past: the page's
  assert.equal(w.sinceS(), 61)
  on = [bar, offer]
  assert.equal(w.look(), true)    // a new prompt: it counts, the bar beside it or not
  assert.equal(w.sinceS(), 0)
  now += 59_000
  assert.equal(w.look(), true)
  now += 2000
  assert.equal(w.look(), false)   // its own minute past too
  assert.equal(w.sinceS(), 1)
  // ... and the bar gone and back is a new prompt as well; the same element seen again in one run is not
  on = [offer]
  assert.equal(w.look(), false)
  on = [offer, bar]
  assert.equal(w.look(), true)
  // ... and the elements of sitePromptsShown, the page's own, are what it is given by default
  assert.deepEqual(sitePromptsShown(pageWith(el({}), el({ hidden: true }))).length, 1)
  assert.deepEqual(sitePromptsShown(null), [])
})

test('the quiet: under PROMPT_QUIET_S after a prompt; none without one', () => {
  assert.equal(PROMPT_QUIET_S, 60)
  for (const s of [0, 1, 59.9]) assert.equal(promptQuiet(s), true, String(s))
  for (const s of [60, 61, 600, null, undefined, NaN]) assert.equal(promptQuiet(s), false, String(s))
})

// A phone visit from Kayak whose moment is due now (triggers.ts): what the quiet holds.
const page = (over = {}) => ({
  path: '/', kayak: true, ad: false, destination: false, social: false, direct: false, visibleS: KAYAK_VISIBLE_S + 1,
  watchedS: 10, sinceActivityS: 1, scrolledScreens: 0, phone: true, sinceSiteTypingS: null, quote: null,
  sinceQuoteFormS: null, exitIntent: false, off: [], siteSignals: true, ...over,
})

test('the moments wait for the quiet after a prompt; the quote moment, the visitor\'s refused send, does not', () => {
  assert.equal(pickTrigger(page()), 'kayak')
  assert.equal(pickTrigger(page({ sincePromptS: null })), 'kayak')
  assert.equal(pickTrigger(page({ sincePromptS: 10 })), null)
  assert.equal(pickTrigger(page({ sincePromptS: 59 })), null)
  assert.equal(pickTrigger(page({ sincePromptS: 60 })), 'kayak')
  // The reader too (a visit from nowhere that read the page).
  const reader = page({ kayak: false, direct: true, visibleS: 30, scrolledScreens: 1 })
  assert.equal(pickTrigger(reader), 'reader')
  assert.equal(pickTrigger({ ...reader, sincePromptS: 2 }), null)
  // A refused send: the row comes at once, prompt or not.
  const refused = { sincePressS: 3, sinceFormActivityS: 3, invalid: true, busy: false, row: true }
  assert.equal(pickTrigger(page({ quote: refused, sincePromptS: 0 })), 'quote')
  assert.equal(pickTrigger(page({ quote: refused })), 'quote')
})

test('test 1\'s moment counts a recent prompt among its reasons; without one it is not', () => {
  const left = (over = {}) => ({
    how: 'x', pageVisible: true, sitePopup: false, sinceSiteTypingS: null, chatOpen: false, hasChat: false,
    alreadyUsed: false, visitorId: true, ...over,
  })
  assert.deepEqual(formLeftBlocks(left({ recentPrompt: true })), ['recent_prompt'])
  assert.deepEqual(formLeftBlocks(left({ recentPrompt: false })), [])
  assert.deepEqual(formLeftBlocks(left()), [])
})

test('an answer a prompt held gives its moment back once a page; no other reason does', () => {
  assert.equal(PROMPT_ASKS_AGAIN, 1)
  assert.equal(givesPromptBack('prompt', 0), true)
  assert.equal(givesPromptBack('prompt', 1), false)
  for (const p of ['popup', 'trip_changed', 'typing', null]) assert.equal(givesPromptBack(p, 0), false, String(p))
  // The trip's own give-back is unchanged by it.
  assert.equal(givesMomentBack('prompt', 0), false)
})

test('the widget tells the site on <html>: its prompt while on screen, and when it last was', () => {
  assert.equal(CHAT_PROMPT_ATTR, 'data-chat-prompt')
  assert.equal(CHAT_PROMPT_AT_ATTR, 'data-chat-prompt-at')
  const attrs = new Map()
  const root = { setAttribute: (n, v) => attrs.set(n, v), removeAttribute: (n) => attrs.delete(n) }
  markChatPrompt('card', 1_700_000_000_123.4, root)
  assert.deepEqual([...attrs], [['data-chat-prompt', 'card'], ['data-chat-prompt-at', '1700000000123']])
  markChatPrompt(null, 1_700_000_009_000, root)
  assert.deepEqual([...attrs], [['data-chat-prompt-at', '1700000009000']])
  // No page, or one that refuses: nothing breaks.
  markChatPrompt('panel', 1, null)
  markChatPrompt('panel', 1, { setAttribute() { throw new Error('no') }, removeAttribute() { throw new Error('no') } })
})

// The decision log (owner, 14 Dec 2026): what the page was like when a moment was decided, and what it decided.
const ctx = (over = {}) => ({
  pageType: 'destination', visibleS: 12.4, scrolledScreens: 0.873, idleS: 1.6, returning: false, sincePromptS: 7.2,
  promptBy: 'site', ...over,
})

test('the decision log: rounded numbers of the widget\'s own; page type and last prompt only when known', () => {
  assert.equal(DECISION_POLICY, 'rules_v1')
  assert.deepEqual(decisionProps(ctx()), {
    policy: 'rules_v1', visible_s: 12, scrolled: 0.9, idle_s: 2, returning: false, page_type: 'destination',
    since_prompt_s: 7, prompt_by: 'site',
  })
  // No page type from the site, no prompt yet: those keys are left out, the rest stays.
  assert.deepEqual(decisionProps(ctx({ pageType: null, sincePromptS: null, promptBy: null, returning: true })), {
    policy: 'rules_v1', visible_s: 12, scrolled: 0.9, idle_s: 2, returning: true,
  })
  // A prompt whose owner is unknown keeps its time alone; numbers that are no numbers, or below zero, read as 0.
  const odd = decisionProps(ctx({ visibleS: NaN, scrolledScreens: -1, idleS: Infinity, sincePromptS: 3,
    promptBy: null }))
  assert.equal(odd.visible_s, 0)
  assert.equal(odd.scrolled, 0)
  assert.equal(odd.idle_s, 0)
  assert.equal(odd.since_prompt_s, 3)
  assert.equal('prompt_by' in odd, false)
  assert.equal('since_prompt_s' in decisionProps(ctx({ sincePromptS: NaN })), false)
  // Never a word the visitor typed: every value is the widget's own number, flag or word.
  for (const v of Object.values(decisionProps(ctx()))) assert.ok(['number', 'boolean', 'string'].includes(typeof v))
})

test('what a moment\'s answer decided: timeout, passed, the server\'s no, or show', () => {
  assert.equal(decisionOf(false, null, false), 'timeout')
  assert.equal(decisionOf(false, 'prompt', true), 'timeout')
  assert.equal(decisionOf(true, 'prompt', true), 'passed')
  assert.equal(decisionOf(true, null, false), 'no')
  assert.equal(decisionOf(true, null, true), 'show')
})

// The source with its spacing made one space, so a pin reads as the code does.
const flat = (t) => t.replace(/\s+/g, ' ')
const has = (src, code) => assert.ok(flat(src).includes(flat(code)), code)
const before = (src, a, b) => assert.ok(src.indexOf(a) >= 0 && src.indexOf(a) < src.indexOf(b), `${a} before ${b}`)

test('the wiring: one watch for the page, read at every tick, by an answer on its way and by test 1', () => {
  has(hook, 'const [pagePrompts] = useState(() => watchPrompts())')
  assert.match(hook, /const popups = pagePopups\n\s+\/\/[^\n]*\n\s+const prompts = pagePrompts\n/)
  // This widget's own prompt: marked as it shows and as it goes, never in the CRM's iframe; only while it is drawn, a
  // panel the site holds as its button and a card put aside no prompt until they come back (CodeRabbit #321, round 47)
  has(hook, `useEffect(() => {
    if (!prompt || embedded) return
    const surface = prompt.surface
    let on = false
    const set = (drawn: boolean) => {
      if (drawn === on) return
      on = drawn
      const at = Date.now()
      pagePrompts.own(drawn, at)
      markChatPrompt(drawn ? surface : null, at)
    }`)
  has(hook, `const drawn = () => (surface === 'card' ? !aside : surface === 'panel' ? !heldByPage() : true)
    set(drawn())`)
  has(hook, "try { return document.documentElement.hasAttribute(HELD_ATTR) } catch { return false }")
  has(hook, `const t = surface === 'panel' ? setInterval(() => set(drawn()), 250) : null
    return () => {
      if (t) clearInterval(t)
      set(false)
    }
  }, [prompt, embedded, aside])`)
  // ... and the automatic panel that became the chat still is one, in the same panel, until the chat closes or another
  // opening comes: `opened` cleared the offer, and the page's watch counted no prompt of this widget's while the panel
  // stood open (CodeRabbit #321, round 49). The same opening object, so the watch is not set again as it becomes the
  // chat; a card or a row opened as the chat keeps none
  // ... and so is the panel the chat came back in on this page, while the chat is open (CodeRabbit #321, round 52):
  // a restored panel was no prompt until another opening came; a restored card, or no chat open, keeps none
  has(hook, 'const [panelChat, setPanelChat] = useState<ProactiveOpening | null>(\n'
    + "    () => (step === 'chat' && restored?.surface === 'panel' ? restored : null))")
  has(hook, "useEffect(() => { if (step !== 'chat') setPanelChat(null) }, [step])")
  has(hook, "const prompt = offer ?? (step === 'chat' ? panelChat : null)")
  has(hook, "opened: () => { setPanelChat(offer?.surface === 'panel' ? offer : null); "
    + 'setOffer(null); setRowForm(null) },')
  before(hook, "const prompt = offer ?? (step === 'chat' ? panelChat : null)", 'if (!prompt || embedded) return')
  const evaluate = hook.slice(hook.indexOf('const evaluate = () => {'), hook.indexOf('const pointerEvents = ['))
  // Looked at every tick, before test 1's moment, so the quiet counts from when the prompt was last on screen.
  before(evaluate, 'const siteOn = prompts.look()', 'const leftNow =')
  has(evaluate, 'siteSignals: !!sitePage(), sincePromptS: prompts.sinceS(), }')
  // The quote moment waits while a prompt of the site is on screen, as for a popup; measured as such.
  has(evaluate, "if (popups.open(trigger === 'quote' ? (el) => !!pressedForm && el.contains(pressedForm) : undefined)"
    + ' || siteOn) {')
  has(evaluate, '...(siteOn ? { site_prompt: true } : {}) })')
  // What the rule holds is measured once, for the page's moments only (never the quote's), before the moment is read.
  has(evaluate, `const due = !promptHeldOnce && !rowOnly && !formOnly && promptQuiet(state.sincePromptS)
        ? pickTrigger({ ...state, sincePromptS: null })
        : null
      // Not for a gen3 moment: it is no card the rule holds (nothing comes of it until Claude says now), and it would
      // take the page's one measurement from a card that is.
      if (due && due !== 'quote' && due !== 'gen3') {
        promptHeldOnce = true`)
  before(evaluate, "capture('proactive_prompt_held'", 'const trigger = pickTrigger(state)')
  // Test 1: the quiet is one of its reasons, at the moment and in its step-1 count.
  has(hook, 'recentPrompt: promptQuiet(prompts.sinceS()), }) return pickFormLeft')
  has(hook, 'recentPrompt: pagePrompts.look() || promptQuiet(pagePrompts.sinceS()), }) if (reasons.length)')
  // An answer on its way: held for every moment but the quote's, then given back once; the quote's card waits.
  const ask = hook.slice(hook.indexOf('const ask = async'), hook.indexOf('const evaluate = () => {'))
  has(ask, `if (!passed && !disposed && comes && trigger !== 'quote'
    && (prompts.look() || promptQuiet(prompts.sinceS()))) { passed = 'prompt' }`)
  has(ask, `if (!passed && !disposed && comes && trigger === 'quote' && prompts.look()) {
    await untilPopupCloses(ignore)`)
  // ... and after the prompt's wait the quote's card looks at the popups again too: one that came during the wait and
  // was open as it ended began a second wait, a minute of its own (CodeRabbit #321, round 48)
  has(ask, "const siteHolds = (): boolean => prompts.look() || popups.open(ignore)")
  has(ask, `passed = disposed ? 'popup' : momentPassed(trigger, before, askedTrip) ?? (siteHolds() ? 'popup' : null)
    if (goneVisitor()) return
  }
  if (!passed && !disposed && comes && popups.open(ignore)) {`)
  // ... and after a popup's wait, the quote's card looks at the site's prompts again too: a prompt that came while the
  // popup held it, still on screen as the wait ended, passed (CodeRabbit #321, round 47)
  has(ask, `passed = disposed ? 'popup' : momentPassed(trigger, before, askedTrip)
          ?? (popups.open(ignore) || (trigger === 'quote' && prompts.look()) ? 'popup' : null)`)
  const promptBack =
    "if (trigger !== 'form_left' && givesPromptBack(passed, isGen3 ? gen3PromptAskedAgain : promptAskedAgain)) {"
  has(ask, `${promptBack} // The moment was due before the site's prompt came: it goes back,`)
  // (a gen3 moment's score goes back with it, on a count of its own: gen3-chat.test.mjs)
  has(ask, 'if (isGen3) { gen3PromptAskedAgain++ askGen3Again() } else promptAskedAgain++ ' +
    'giveBack() release() return }')
  // ... the page's moments alone: test 1's moment is due only in the 2 s after its window was left, so a give-back
  // would never ask it again and would take the page's one from a moment that can be. Held by a prompt, it ends where
  // a moment passed ends, used: no other give-back takes a prompt's hold (CodeRabbit #321, round 51). The other
  // moments still go back, by the one call above.
  assert.equal(ask.match(/givesPromptBack\(/g).length, 1)
  before(ask, promptBack, 'if (disposed || !res || !res.show || !res.message || passed) {')
  assert.equal(givesMomentBack('prompt', 0), false)
  assert.equal(givesRowBack('prompt', true), false)
  assert.equal(givesRowBack('prompt', false), false)
  // Read after any wait (a prompt that came while a popup held the card holds it too), and measured before it goes
  // back (proactive_eligible carries moment_passed 'prompt').
  before(ask, 'if (!passed && !disposed && comes && popups.open(ignore)) {', "passed = 'prompt'")
  before(ask, "passed = 'prompt'", "posthog?.capture('proactive_eligible'")
  before(ask, "posthog?.capture('proactive_eligible'", promptBack)
  // The decision log: read when the moment is decided (before the answer's wait), sent with what it decided.
  before(ask, 'const decided = decisionContext()', 'await fetchProactiveOffer(')
  has(ask, '...decided, decision: decisionOf(!!res, passed, !!res?.show && !!res.message),')
  has(evaluate, "posthog?.capture('proactive_prompt_held', { trigger: due, after, device, site: brand.id, "
    + '...decisionContext() })')
  has(hook, `const decisionContext = () => decisionProps({
      pageType: sitePage()?.pageType ?? null, visibleS: visibleS(),
      scrolledScreens: maxScroll / Math.max(1, window.innerHeight || 1), idleS: (Date.now() - lastActivity) / 1000,
      returning: isReturning(), sincePromptS: prompts.sinceS(), promptBy: prompts.by(),
    })`)
  // The wait ends when no popup is open and no prompt of the site is on screen.
  has(hook, 'if (disposed || (!popups.open(ignore) && !prompts.look()) || Date.now() > until) return resolve()')
})
