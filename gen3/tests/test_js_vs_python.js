// Check the browser code against the Python reference and the browser-clock export.
// Usage: node tests/test_js_vs_python.js <fixtures dir> <frozen_vocab.json>
'use strict';
const fs = require('fs');
const path = require('path');
const G = require(path.join(__dirname, '..', 'gen3_tracker.js'));

const dir = process.argv[2];
const vocab = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
let failed = false;

function memoryStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, x) => { m.set(k, String(x)); },
    removeItem: (k) => { m.delete(k); }, key: (i) => Array.from(m.keys())[i] ?? null, get length() { return m.size; },
  };
}
const FIELDS = ['site', 'start_unix', 'device', 'os', 'browser', 'viewport_width', 'utm_source', 'utm_campaign', 'has_gclid', 'has_msclkid', 'landing_path'];

function feed(tracker, v, e, tab) {
  tracker.onEvent({ event: e.event, uuid: e.uuid, properties: Object.assign({ $session_id: v.visit_key, $window_id: tab, $elements_chain: e.chain }, e.props) });
}

// 1) real PostHog events of 31 visits -> the browser-clock export, through the tracker as a browser runs it
const visits = JSON.parse(fs.readFileSync(path.join(dir, 'parity_browser_clock.json'), 'utf8'));
if (!Array.isArray(visits) || !visits.length) { failed = true; console.log('no visits in parity_browser_clock.json: nothing compared'); }
let seqExport = 0; let seqPython = 0; let startSame = 0; let staticSame = 0; let tabsSame = 0;
for (const v of visits) {
  let clock = 0;   // a clock the test sets: the time since the start must be the one from Python's start
  const one = G.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: () => clock });
  v.events.forEach((e) => feed(one, v, e, 'tab-a'));
  const seq = one.sequence();
  // in order (tests/parity_data.py refuses a sample whose order within a millisecond matters)
  if (JSON.stringify(G.parseSequence(seq)) === JSON.stringify(G.parseSequence(v.expected.sequence_from_start))) seqExport += 1;
  else { failed = true; console.log('sequence differs from the export', v.visit_key, '\n  js:    ', seq, '\n  export:', v.expected.sequence_from_start); }
  if (seq === v.python.sequence) seqPython += 1;
  else { failed = true; console.log('sequence differs from Python', v.visit_key, '\n  js:    ', seq, '\n  python:', v.python.sequence); }
  const st = one.visitStatic();
  clock = v.python.start_ms + 12345;
  if (one.secondsSinceStart() === 12.345 && st.start_unix === Math.floor(v.python.start_ms / 1000)
      && String(v.python.start_ms) === v.expected.s0_ms) startSame += 1;
  else { failed = true; console.log('visit start differs', v.visit_key, one.secondsSinceStart()); }
  const bad = FIELDS.filter((f) => String(st[f]) !== v.expected[f]);
  if (bad.length === 0) staticSame += 1;
  else { failed = true; console.log('first-event fields differ', v.visit_key, bad.map((f) => [f, st[f], v.expected[f]])); }
  // the same events spread over three tabs that share storage, in time order
  const storage = memoryStorage();
  const tabs = ['tab-a', 'tab-b', 'tab-c'].map(() => G.createGen3Tracker(null, vocab, { storage }));
  v.events.forEach((e, i) => feed(tabs[Math.floor(i / 3) % 3], v, e, ['tab-a', 'tab-b', 'tab-c'][Math.floor(i / 3) % 3]));
  const merged = tabs.map((t) => t.sequence());
  if (merged.every((x) => x === seq) && JSON.stringify(tabs[2].visitStatic()) === JSON.stringify(st)) tabsSame += 1;
  else { failed = true; console.log('three tabs differ from one', v.visit_key, merged); }
}
console.log(`browser clock, ${visits.length} visits: sequence = export ${seqExport}, = Python (exact string) ${seqPython}, `
  + `visit start ${startSame}, first-event fields ${staticSame}, three tabs = one tab ${tabsSame}`);

// 2) feature vectors, case by case and key by key (features_sample.json needs the export: CI has none)
const casesFile = path.join(dir, 'features_sample.json');
const casesExist = fs.existsSync(casesFile);   // absent: skipped; present: must hold at least one case
const cases = casesExist ? JSON.parse(fs.readFileSync(casesFile, 'utf8')) : null;
if (!casesExist) console.log('feature vectors: skipped, no features_sample.json (make_fixtures.py with the export writes it)');
else if (!Array.isArray(cases) || !cases.length) { failed = true; console.log('features_sample.json has no cases: nothing compared'); }
if (casesExist && Array.isArray(cases) && cases.length) {
  let same = 0;
  const badKeys = {};
  for (const c of cases) {
    const f = G.featuresAt(G.parseSequence(c.sequence), c.t, c.static, c.history, vocab);
    let ok = Object.keys(c.expected).length === Object.keys(f).length;
    for (const k of Object.keys(c.expected)) {
      const a = c.expected[k];
      const b = f[k];
      const eq = (a === null && typeof b === 'number' && Number.isNaN(b))
        || (typeof a === 'number' && typeof b === 'number' && Math.abs(a - b) < 1e-9)
        || a === b;
      if (!eq) { ok = false; badKeys[k] = (badKeys[k] || 0) + 1; }
    }
    if (ok) same += 1;
  }
  console.log(`feature vectors identical: ${same} of ${cases.length}`);
  if (Object.keys(badKeys).length) { failed = true; console.log('keys that differ:', badKeys); }
  if (same !== cases.length) failed = true;
}

// 3) rounding at the ties: ClickHouse returned, for ms = n*100+50 with n = 0..999, n/10 for even n and (n+1)/10 for odd n
let tieOk = true;
for (let n = 0; n < 1000; n++) if (G.offsetSeconds(n * 100 + 50) !== (n % 2 === 0 ? n : n + 1) / 10) tieOk = false;
const literal = [[50, 0], [150, 0.2], [1050, 1], [1350, 1.4], [1450, 1.4], [99950, 100], [8449, 8.4], [8451, 8.5], [0, 0]];
if (!literal.every(([ms, want]) => G.offsetSeconds(ms) === want)) tieOk = false;
console.log(`rounding ties as ClickHouse: ${tieOk}`);
if (!tieOk) failed = true;

// 4) URL functions: the answers HogQL's extractURLParameter and path gave for these inputs
const urlCases = [
  ['p', 'https://a.com/p?x=1&utm_source=a+b%20c&utm_source=z#f', 'a+b%20c'], ['p', 'https://a.com/p?xutm_source=1&utm_source=ok', 'ok'],
  ['p', 'https://a.com/p#utm_source=frag', 'frag'], ['p', 'https://a.com/p?a=1#x&utm_source=afterhash', 'afterhash'],
  ['p', 'https://a.com/p?utm_source=v#tail', 'v'], ['p', 'https://a.com/p?utm_source=', ''], ['p', 'https://a.com/p?utm_source', ''],
  ['p', 'https://a.com/p?a=1&&utm_source=w&b', 'w'], ['p', 'https://a.com/utm_source=path?q=1', ''],
  ['path', 'https://a.com/lp/europe?x=1', '/lp/europe'], ['path', 'https://a.com', ''], ['path', 'https://a.com/', '/'],
  ['path', 'https://a.com/a/b#frag', '/a/b'], ['path', 'https://a.com:8080/x/y?q', '/x/y'], ['path', 'https://a.com?q=1', ''],
  ['path', 'https://a.com/a%20b/c', '/a%20b/c'],
];
const urlOk = urlCases.every(([kind, url, want]) => (kind === 'p' ? G.extractURLParameter(url, 'utm_source') : G.urlPath(url)) === want);
console.log(`URL functions as HogQL: ${urlOk}`);
if (!urlOk) failed = true;

// 5) the live tracker at its edges, on made-up visits (tests/test_encode_event.py checks the same in Python)
const fieldOk = ['constructor', 'toString', '__proto__', 'hasOwnProperty'].every((f) => G.encodeEvent('quote_field_focus', { field: f }) === 'Fx')
  && G.encodeEvent('quote_field_focus', { field: 'email' }) === 'Fe';
const uu = (ms, n = 0) => { const h = ms.toString(16).padStart(12, '0'); return `${h.slice(0, 8)}-${h.slice(8)}-7${n.toString(16).padStart(3, '0')}-8000-000000000000`; };
const T0 = 1796585132000;
// n coded events one second apart, from a pageview; the one at index `contactAt` is the contact `contact` (a sent quote
// form, D, unless named)
const made = (n, contactAt, contact = 'quote_form_submitted') => ({
  visit_key: 'made-up',
  events: Array.from({ length: n }, (_, i) => ({
    event: i === contactAt ? contact : (i === 0 ? '$pageview' : 'search_submitted'), uuid: uu(T0 + i * 1000),
    props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '',
  })),
});
const run = (v, storage, twice) => {
  const t = G.createGen3Tracker(null, vocab, { storage });
  v.events.forEach((e) => { feed(t, v, e, 'tab-a'); if (twice) feed(t, v, e, 'tab-a'); });
  return t;
};
// a contact after the 200th code is kept, ends eligibility, and leaves the features before it as they were
const late = run(made(230, 219), memoryStorage());
const lateToks = late.tokens();
const first200 = lateToks.slice(0, 200);
const capOk = lateToks.length === 201 && lateToks[200][0] === 'D' && lateToks[200][1] === 219
  && first200[199][1] === 199 && late.eligibleAt(218) && !late.eligibleAt(219)
  && JSON.stringify(late.featuresAt(150)) === JSON.stringify(G.featuresAt(first200, 150, late.visitStatic(), null, vocab))
  && G.tokensToString(G.tokensFromEvents(made(230, 219).events.map((e) => [e.uuid, G.encodeEvent(e.event, e.props, '')]), T0)) === late.sequence()
  && late.sequence() === ['V:0', ...Array.from({ length: 199 }, (_, i) => `s:${i + 1}`), 'D:219'].join(' ')   // as in Python
  // ... and so is each of the four contact codes
  && [['quote_form_submitted', 'D'], ['quote_unfinished_sent', 'U'], ['chat_channel_given', 'H'], ['contact_clicked', 'O']]
    .every(([event, code]) => {
      const c = run(made(230, 219, event), memoryStorage());
      return c.tokens().length === 201 && c.tokens()[200][0] === code && c.eligibleAt(218) && !c.eligibleAt(219);
    });
// every event seen twice (before_send and eventCaptured both wired) gives the very sequence of every event seen once
const twice = run(made(250, -1), memoryStorage(), true).sequence();
const dedupeOk = twice === run(made(250, -1), memoryStorage()).sequence() && twice.split(' ').length === 200;
// the visit starts at its earliest event on a businessclass host, and its fields are that event's, the only one the
// page has at second 0: an earlier event on another host neither starts the visit nor gives a field, and a field the
// start lacks stays empty although the pageview a second later has it; without that event the pageview starts the visit
// and gives its fields, which a later event's never replace (test_encode_event.py: the same visits). Over two tabs, the
// fields are those of the tab whose event starts the visit, not the earliest of each field over the tabs.
const MIXED = [[3000, '$pageview', { $host: 'checkout.example.com', $current_url: 'https://checkout.example.com/x?utm_source=Y', $os: 'Linux' }],
  [5000, '$pageview', { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/?utm_source=X', $os: 'iOS' }],
  [4000, '$web_vitals', { $host: 'buybusinessclass.com' }],
  [9000, 'quote_form_opened', { $host: 'buybusinessclass.com', $os: 'Android' }]];
const mixedRun = (rows, tabOf) => {
  const storage = memoryStorage();
  const tabs = {};
  rows.forEach(([ms, event, props], i) => {
    const tab = tabOf(i);
    tabs[tab] = tabs[tab] || G.createGen3Tracker(null, vocab, { storage });
    feed(tabs[tab], { visit_key: 'mixed' }, { event, uuid: uu(ms), props, chain: '' }, tab);
  });
  return tabs[tabOf(0)];
};
const mixed = mixedRun(MIXED, () => 'tab-a');
const mixedStatic = mixed.visitStatic();
const noStart = mixedRun(MIXED.filter((r) => r[1] !== '$web_vitals'), () => 'tab-a').visitStatic();
const split = mixedRun(MIXED, (i) => (i === 2 ? 'tab-b' : 'tab-a'));   // the URL-less start in tab B, the pageview in A
const mixedOk = mixed.sequence() === 'V:1 q:5' && mixedStatic.start_unix === 4 && mixedStatic.os === ''
  && mixedStatic.utm_source === '' && mixedStatic.landing_path === '' && mixedStatic.site === 'main'
  && noStart.start_unix === 5 && noStart.os === 'iOS' && noStart.utm_source === 'x' && noStart.landing_path === '/'
  && split.sequence() === 'V:1 q:5' && JSON.stringify(split.visitStatic()) === JSON.stringify(mixedStatic);
// a storage whose writes fail keeps the tab's codes in memory; when writes work again, the row goes back to storage
function flakyStorage(fails) {   // fails(n): whether the n-th write (from 1) throws, as a full quota does
  const m = new Map(); let n = 0;
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, x) => { n += 1; if (fails(n)) throw new Error('QuotaExceededError'); m.set(k, String(x)); },
    removeItem: (k) => { m.delete(k); }, key: (i) => Array.from(m.keys())[i] ?? null, get length() { return m.size; },
  };
}
const small = made(30, -1);
const want = run(small, memoryStorage()).sequence();
const never = run(small, flakyStorage(() => true));
const stale = run(small, flakyStorage((n) => n > 3));
const healed = flakyStorage((n) => n >= 2 && n <= 5);
const tabA = run(small, healed);
const tabB = G.createGen3Tracker(null, vocab, { storage: healed });   // another tab: reads only what storage has
const storageOk = never.sequence() === want && never.visitStatic() !== null && never.diagnostics().storageErrors === 30
  && stale.sequence() === want && tabA.sequence() === want && tabB.sequence() === want
  && run(small, null).sequence() === want;
// what a tab keeps does not depend on the cap counting codes before the start, or on the order of delivery: 250 codes
// on another host, then the businessclass pageview, give the sequence from that pageview (not an empty one); and 230
// codes delivered in reverse, a contact among the last, give the first 200 by uuid and the contact, as Python does
const allCodes = (evs) => evs.map((e) => [e.uuid, G.encodeEvent(e.event, e.props, '')]);
const wantSeq = (evs, startMs) => G.tokensToString(G.tokensFromEvents(allCodes(evs), startMs));
const away = { visit_key: 'away', events: [
  ...Array.from({ length: 250 }, (_, i) => ({
    event: 'search_submitted', uuid: uu(T0 + i * 1000), props: { $host: 'checkout.example.com' }, chain: '' })),
  ...made(11, -1).events.map((e) => Object.assign({}, e, { uuid: uu(T0 + 300000 + G.uuidMs(e.uuid) - T0) }))] };
const awaySeq = run(away, memoryStorage()).sequence();
const reversed = made(230, 225);
const backwards = { visit_key: 'backwards', events: [reversed.events[0], ...reversed.events.slice(1).reverse()] };
const backSeq = run(backwards, memoryStorage()).sequence();
// ... and a tab with no businessclass event of its own counts from the start another tab stored: 1,000 codes on another
// host in tab A, the visit's pageview in tab B, then one more code in tab A, after the start, which the visit holds
const twoTabs = memoryStorage();
const tabOff = G.createGen3Tracker(null, vocab, { storage: twoTabs });
const tabOn = G.createGen3Tracker(null, vocab, { storage: twoTabs });
const offHost = (ms) => ({ event: 'search_submitted', uuid: uu(ms), props: { $host: 'checkout.example.com' }, chain: '' });
const before = Array.from({ length: 1000 }, (_, i) => offHost(T0 + i * 100));
const page = made(1, -1).events.map((e) => Object.assign({}, e, { uuid: uu(T0 + 200000) }))[0];
const after = offHost(T0 + 205000);
before.forEach((e) => feed(tabOff, { visit_key: 'tabs' }, e, 'tab-a'));
feed(tabOn, { visit_key: 'tabs' }, page, 'tab-b');
feed(tabOff, { visit_key: 'tabs' }, after, 'tab-a');
const tabsSeq = tabOn.sequence();
// ... and in the other delivery order: tab A stores its code after the start before tab B stores the pageview that
// starts the visit, with an earlier uuid. While no tab has stored a start, a tab keeps its latest 1,000 codes, so the
// code is still there when the start comes
const lateStart = memoryStorage();
const lateOff = G.createGen3Tracker(null, vocab, { storage: lateStart });
const lateOn = G.createGen3Tracker(null, vocab, { storage: lateStart });
before.forEach((e) => feed(lateOff, { visit_key: 'tabs' }, e, 'tab-a'));
feed(lateOff, { visit_key: 'tabs' }, after, 'tab-a');
feed(lateOn, { visit_key: 'tabs' }, page, 'tab-b');
const lateSeq = lateOn.sequence();
const keptOk = awaySeq === wantSeq(away.events, T0 + 300000) && awaySeq.startsWith('V:0 s:1')
  && backSeq === wantSeq(reversed.events, T0) && backSeq === run(reversed, memoryStorage()).sequence()
  && / D:225$/.test(backSeq)
  && tabsSeq === 'V:0 s:5' && tabsSeq === wantSeq([...before, page, after], T0 + 200000) && tabOff.sequence() === tabsSeq
  && lateSeq === tabsSeq && lateOff.sequence() === lateSeq;
// the guard of gen3/README.md before a score: a visit, no contact yet, and the session posthog-js names
const scoreable = (tracker, named) => { const snap = tracker.snapshotAt(15); return snap !== null && snap.eligible && snap.sid === named; };
// a session another tab started removes the old session's rows: a tab still on the old one reads the new visit, as the
// tab that started it does, until it captures an event of its own; a tab whose session still has rows keeps it, and a
// tab given posthog-js reads the session posthog-js names
const shared = memoryStorage();
const oldTab = G.createGen3Tracker(null, vocab, { storage: shared });
made(5, -1).events.forEach((e) => feed(oldTab, { visit_key: 's1' }, e, 'tab-a'));
const oldSeq = oldTab.sequence();
const newTab = G.createGen3Tracker(null, vocab, { storage: shared });
made(8, -1).events.forEach((e) => feed(newTab, { visit_key: 's2' },
  Object.assign({}, e, { uuid: uu(G.uuidMs(e.uuid) + 3600000) }), 'tab-b'));
const viaPosthog = G.createGen3Tracker({ get_session_id: () => 's2' }, vocab, { storage: shared });
const stalePosthog = G.createGen3Tracker({ get_session_id: () => 's1' }, vocab, { storage: shared });   // rows gone
// Control: before the new session, a tab given posthog-js reads the session it names, whose rows are there
const unrotated = memoryStorage();
made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: unrotated }), { visit_key: 's1' }, e, 'tab-a'));
const sessionOk = oldSeq === made(5, -1).events.map((e, i) => (i ? 's:' : 'V:') + i).join(' ')
  && oldTab.sequence() === newTab.sequence() && newTab.sequence().split(' ').length === 8
  && JSON.stringify(oldTab.visitStatic()) === JSON.stringify(newTab.visitStatic())
  && viaPosthog.sequence() === newTab.sequence() && stalePosthog.sequence() === newTab.sequence()
  // the snapshot names the session it read: the new one, so the page skips the score while its posthog-js still
  // names the ended one (gen3/README.md), and scores when the two agree
  && stalePosthog.snapshotAt(15).sid === 's2' && viaPosthog.snapshotAt(15).sid === 's2'
  && !scoreable(stalePosthog, 's1') && scoreable(viaPosthog, 's2')
  && G.createGen3Tracker({ get_session_id: () => 's1' }, vocab, { storage: unrotated }).sequence() === oldSeq
  && run(made(5, -1), memoryStorage()).sequence() === oldSeq;
// an event stamped with the ended session reaches a tab after that: the new session's rows hold later uuids, so they
// stay and the event is left out; an event of a still newer session, later than every row, replaces them
const staleTab = G.createGen3Tracker(null, vocab, { storage: shared });
feed(staleTab, { visit_key: 's1' }, made(5, -1).events[2], 'tab-c');
const keptNew = newTab.sequence() === viaPosthog.sequence() && newTab.sequence().split(' ').length === 8
  && staleTab.sequence() === newTab.sequence();
const nextTab = G.createGen3Tracker(null, vocab, { storage: shared });
made(3, -1).events.forEach((e) => feed(nextTab, { visit_key: 's3' },
  Object.assign({}, e, { uuid: uu(G.uuidMs(e.uuid) + 7200000) }), 'tab-d'));
const staleOk = keptNew && nextTab.sequence().split(' ').length === 3 && newTab.sequence() === nextTab.sequence();
// a tab whose writes fail keeps its rows in memory, where the tab that starts a new session cannot remove them. Once
// that tab has stored the new session, the first tab reads it, not the ended one, whose contact would end the new
// visit's eligibility; while no newer session is stored, it reads its own rows, even beside an older session another
// tab stored after them (CodeRabbit #321)
function failingWrites(inner) {   // one tab's view of the shared storage, whose writes fail for it alone (a full quota)
  return { getItem: (k) => inner.getItem(k), setItem: () => { throw new Error('QuotaExceededError'); },
    removeItem: (k) => inner.removeItem(k), key: (i) => inner.key(i), get length() { return inner.length; } };
}
const later = (e, ms) => Object.assign({}, e, { uuid: uu(G.uuidMs(e.uuid) + ms) });
const quota = memoryStorage();
const stuck = G.createGen3Tracker(null, vocab, { storage: failingWrites(quota) });
made(5, 3).events.forEach((e) => feed(stuck, { visit_key: 's1' }, e, 'tab-a'));   // s1 ends with a contact at 3 s
const stuckBefore = stuck.snapshotAt(15);
const storedBefore = quota.length;   // 0: every write of that tab failed
const movedOn = G.createGen3Tracker(null, vocab, { storage: quota });
made(8, -1).events.forEach((e) => feed(movedOn, { visit_key: 's2' }, later(e, 3600000), 'tab-b'));
const stuckAfter = stuck.snapshotAt(15);
const quota2 = memoryStorage();
const own = G.createGen3Tracker(null, vocab, { storage: failingWrites(quota2) });
made(5, -1).events.forEach((e) => feed(own, { visit_key: 's1' }, later(e, 3600000), 'tab-a'));
const olderTab = G.createGen3Tracker(null, vocab, { storage: quota2 });
made(3, -1).events.forEach((e) => feed(olderTab, { visit_key: 's0' }, e, 'tab-b'));
const fallbackOk = storedBefore === 0 && stuckBefore.sid === 's1' && stuckBefore.eligible === false
  && stuckAfter.sid === 's2' && stuckAfter.eligible === true && stuckAfter.seq === movedOn.snapshotAt(15).seq
  && stuck.sequence() === movedOn.sequence() && stuck.sequence().split(' ').length === 8
  && quota2.length === 1 && own.snapshotAt(15).sid === 's1' && own.sequence() === run(made(5, -1), memoryStorage()).sequence();
// the time since the last code is from the latest one, whatever order the codes come in (test_encode_event.py: same)
const since = (toks) => G.dynamicFeatures(toks, 15, vocab).t_since_last;
const recencyOk = since([['V', 15], ['K', 0]]) === 0 && since([['K', 0], ['V', 15]]) === 0
  && since([['V', 0], ['K', 4.1]]) === 15 - 4.1 && since([]) === 15;
console.log(`tracker edges: inherited field names are Fx ${fieldOk}; a contact after the 200th code ${capOk}; `
  + `events seen twice ${dedupeOk}; failed storage writes ${storageOk}; mixed hosts ${mixedOk}; `
  + `codes before the start and out of order ${keptOk}; a session another tab started ${sessionOk}; `
  + `an event of the ended session after it ${staleOk}; a newer session over rows kept in memory ${fallbackOk}; `
  + `time since the last code ${recencyOk}`);
if (!(fieldOk && capOk && dedupeOk && storageOk && mixedOk && keptOk && sessionOk && staleOk && fallbackOk && recencyOk)) failed = true;

// 5b) snapshotAt(t), what a score logs, against sql/live_parity_monitor.sql, which keeps the stored codes rounding to t
// or less and at or before gen3_at. Another tab captures a code that rounds to t while the read is under way (the
// storage lets it in at the read's n-th getItem, for every n the read reaches): whether the read saw it or not, the
// monitor rebuilds the read, and both happen. A boundary read from the clock before the read would leave out a code
// the read saw.
function racingStorage() {
  const inner = memoryStorage();
  const s = {
    during: null, at: 0,   // run `during` once, inside the at-th getItem from now
    getItem: (k) => { if (s.during && (s.at -= 1) === 0) { const f = s.during; s.during = null; f(); } return inner.getItem(k); },
    setItem: (k, x) => inner.setItem(k, x), removeItem: (k) => inner.removeItem(k), key: (i) => inner.key(i),
    get length() { return inner.length; },
  };
  return s;
}
const onSite = (event, ms) => ({ event, uuid: uu(ms), props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' });
const monitorSeq = (evs, t, at) => G.tokensToString(G.tokensFromEvents(
  allCodes(evs).filter((p) => G.uuidMs(p[0]) - T0 <= Math.round(at * 1000)), T0).filter((x) => x[1] <= t));
const snapRead = (tabBFirst, n) => {   // tab B already has a row of its own, or not
  const st = racingStorage();
  const a = G.createGen3Tracker(null, vocab, { storage: st });
  const b = G.createGen3Tracker(null, vocab, { storage: st });
  const evs = [onSite('$pageview', T0), onSite('search_submitted', T0 + 14000)];
  evs.forEach((e) => feed(a, { visit_key: 'snap' }, e, 'tab-a'));
  if (tabBFirst) { evs.push(onSite('search_submitted', T0 + 5000)); feed(b, { visit_key: 'snap' }, evs[2], 'tab-b'); }
  const late = onSite('search_submitted', T0 + 15010);   // rounds to 15
  evs.push(late);
  st.at = n;
  st.during = () => feed(b, { visit_key: 'snap' }, late, 'tab-b');
  const snap = a.snapshotAt(15);
  return { tabBFirst, snap, evs, during: st.during === null };
};
const reads = [true, false].flatMap((first) => [1, 2, 3, 4, 5, 6, 7, 8].map((n) => snapRead(first, n))).filter((r) => r.during);
const got = (first, seq, at) => reads.find((r) => r.tabBFirst === first && r.snap.seq === seq && r.snap.at === at);
const seen = got(true, 'V:0 s:5 s:14 s:15', 15.01);
const unseen = got(false, 'V:0 s:14', 14);
// a contact the read holds ends eligibility, even one made since t whose rounded second (15.1) is past the read's
// latest code (15.06), where eligibleAt(max(t, at)) would still say eligible
const contact = G.createGen3Tracker(null, vocab, { storage: memoryStorage() });
[onSite('$pageview', T0), onSite('quote_form_submitted', T0 + 15060)].forEach((e) => feed(contact, { visit_key: 'c' }, e, 'tab-a'));
const contactSnap = contact.snapshotAt(15);
const snapshotOk = reads.length > 0 && seen !== undefined && unseen !== undefined && got(false, 'V:0 s:14 s:15', 15.01) !== undefined
  && reads.every((r) => r.snap.sid === 'snap' && r.snap.eligible === true && r.snap.seq === monitorSeq(r.evs, 15, r.snap.at))
  && seen.snap.static.start_unix === Math.floor(T0 / 1000) && seen.snap.static.site === 'main'
  && monitorSeq(seen.evs, 15, 15.0) !== seen.snap.seq
  && contactSnap.eligible === false && G.eligibleAt(contact.tokens(), Math.max(15, contactSnap.at)) === true
  && G.createGen3Tracker(null, vocab, { storage: memoryStorage() }).snapshotAt(15) === null;
console.log(`snapshot and monitor: a code another tab captured during the read, seen and not seen ${snapshotOk}`);
if (!snapshotOk) failed = true;

// 6) scoringStatic(): what the page sends. The five site models get the same input as from visitStatic(), on every
// parity visit and on links that carry an email in each field; nothing a link wrote outside the models' lists leaves
// the page, and no field the site models do not read (the timezone, say) is sent at all. vocab.site_sources must be
// the site models' sources, and frozen_vocab.json the vocabulary of models.json.
const SENT_KEYS = ['browser', 'device', 'has_gclid', 'has_msclkid', 'landing_path', 'os', 'site', 'start_unix',
  'utm_campaign', 'utm_source', 'viewport_width'];
const onlyModelFields = (sent) => JSON.stringify(Object.keys(sent).sort()) === JSON.stringify(SENT_KEYS);
const O = require(path.join(__dirname, '..', 'onnx', 'gen3_onnx.js'));
const meta = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'onnx', 'models.json'), 'utf8'));
const site = Object.keys(meta.models).filter((n) => n.startsWith('live_safe_t')).map((n) => meta.models[n]);
const knownSources = Array.from(new Set(site.flatMap((m) => m.categorical.src))).sort();
const vocabOk = JSON.stringify(vocab.site_sources) === JSON.stringify(knownSources)
  && JSON.stringify(meta.vocab) === JSON.stringify(vocab);
const sameInput = (st, toks) => site.every((m) => {
  const a = O.toModelInput(G.featuresAt(toks, m.moment_s, st, null, vocab), m);
  const b = O.toModelInput(G.featuresAt(toks, m.moment_s, G.scoringStatic(st, vocab), null, vocab), m);
  return a.length === b.length && a.every((x, i) => Object.is(x, b[i]));
});
let sentSame = 0;
for (const v of visits) {
  const t = G.createGen3Tracker(null, vocab, { storage: memoryStorage() });
  v.events.forEach((e) => feed(t, v, e, 'tab-a'));
  if (sameInput(t.visitStatic(), t.tokens()) && JSON.stringify(t.scoringStatic()) === JSON.stringify(G.scoringStatic(t.visitStatic(), vocab))
    && onlyModelFields(t.scoringStatic()) && 'timezone' in t.visitStatic()) sentSame += 1;
}
const base = G.entryFromUrl('https://buybusinessclass.com/', 'buybusinessclass.com');
const leaky = ['?utm_source=john%40mail.com', '?utm_source=Google&utm_campaign=jane.doe%40mail.com', '?utm_campaign=%2B37369123456',
  'business-class-flights/paris?utm_source=newsletter&x=1', 'lp/europe/mary%40mail.com', 'flight/x/john@mail.com', 'compare/kayak',
  'about/john%40mail.com', '?utm_source=%20google%20', '']
  .map((q) => G.entryFromUrl('https://buybusinessclass.com/' + q, 'buybusinessclass.com'));
const leakyOk = leaky.every((e) => {
  const st = Object.assign({ start_unix: 1796585132, device: 'Mobile', os: 'iOS', browser: 'Safari', viewport_width: 390,
    timezone: 'Europe/Chisinau', country: 'MD', channel_type: 'Paid Search' }, e);
  const sent = G.scoringStatic(st, vocab);
  return sameInput(st, [['V', 0], ['q', 4.1]]) && !/@|%40|%2B373/i.test(JSON.stringify(sent)) && onlyModelFields(sent);
}) && G.scoringStatic(Object.assign({}, base, { utm_source: 'google' }), vocab).utm_source === 'google';
// a vocabulary a refresh could count that lists the values the page once sent in place of others ('/lp/', '/unlisted',
// a campaign 'unlisted'): a path or campaign outside its lists still reaches the features as training reads it, the
// same group and 'other', since a stand-in holds '#', which no value read from a URL holds; a listed one is sent as
// itself (CodeRabbit #321)
const listsStandIns = Object.assign({}, vocab, {
  landing_top: ['/lp/', '/flight/', '/business-class-flights/', '/unlisted', ...vocab.landing_top.slice(4)],
  campaign_top: ['unlisted', ...vocab.campaign_top.slice(1)] });
const standInOk = ['lp/new-offer', 'flight/abc', 'business-class-flights/paris', 'unlisted/x', 'about-us?utm_campaign=spring-sale',
  'lp/', 'unlisted?utm_campaign=unlisted', 'compare/kayak', '']
  .map((q) => Object.assign({ start_unix: 1796585132 }, G.entryFromUrl('https://buybusinessclass.com/' + q, 'buybusinessclass.com')))
  .every((st) => {
    const a = G.staticFeatures(st, listsStandIns);
    const b = G.staticFeatures(G.scoringStatic(st, listsStandIns), listsStandIns);
    return ['landing', 'landing_top', 'campaign_top'].every((k) => a[k] === b[k]);
  });
console.log(`scoringStatic: same model input and only the models' fields on ${sentSame} of ${visits.length} visits; `
  + `links with personal data ${leakyOk}; a vocabulary that lists the old stand-ins ${standInOk}; `
  + `site_sources and models.json vocabulary ${vocabOk}`);
if (!(sentSame === visits.length && visits.length && leakyOk && standInOk && vocabOk)) failed = true;

process.exitCode = failed ? 1 : 0;   // not process.exit(): the lines above reach a pipe whole
