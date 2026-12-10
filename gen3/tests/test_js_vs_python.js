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
  if (st === null) { failed = true; console.log('no start (no event on a businessclass host)', v.visit_key); continue; }
  clock = v.python.start_ms + 12345;
  if (one.secondsSinceStart() === 12.345 && st.start_unix === Math.floor(v.python.start_ms / 1000)
      && String(v.python.start_ms) === v.expected.s0_ms) startSame += 1;
  else { failed = true; console.log('visit start differs', v.visit_key, one.secondsSinceStart()); }
  // as the export file writes them: a missing viewport as '' (tests/parity_data.py) (CodeRabbit #321)
  const bad = FIELDS.filter((f) => (st[f] === null ? '' : String(st[f])) !== v.expected[f]);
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

// 2) feature vectors, case by case and key by key, against Python's: made-up visits at the edges the features turn on
// (features_synthetic.json, written with or without the export), then 3,000 visits of the export (features_sample.json,
// which needs the export: CI has none)
function compareVectors(cases) {
  let same = 0;
  const badKeys = {};
  for (const c of cases) {
    const f = G.featuresAt(G.parseSequence(c.sequence), c.t, c.static, c.history, vocab);
    let ok = Object.keys(c.expected).length === Object.keys(f).length;
    for (const k of Object.keys(c.expected)) {
      const a = c.expected[k];
      const b = f[k];
      // Python writes a missing value (NaN) as null: JS must give NaN for it, never null (CodeRabbit #321)
      const eq = a === null ? typeof b === 'number' && Number.isNaN(b)
        : (typeof a === 'number' && typeof b === 'number' && Math.abs(a - b) < 1e-9) || a === b;
      if (!eq) { ok = false; badKeys[k] = (badKeys[k] || 0) + 1; }
    }
    if (ok) same += 1;
  }
  return { same, badKeys };
}
const synthFile = path.join(dir, 'features_synthetic.json');
const synth = fs.existsSync(synthFile) ? JSON.parse(fs.readFileSync(synthFile, 'utf8')) : null;
if (!Array.isArray(synth) || !synth.length) { failed = true; console.log('no cases in features_synthetic.json (make_fixtures.py writes it): nothing compared'); }
else {
  const r = compareVectors(synth);
  console.log(`feature vectors of made-up visits identical to Python: ${r.same} of ${synth.length}`);
  if (Object.keys(r.badKeys).length) { failed = true; console.log('keys that differ:', r.badKeys); }
  if (r.same !== synth.length) failed = true;
}
// the rule for values that look like personal data, against Python's verdicts (personal_values.json)
const personalFile = path.join(dir, 'personal_values.json');
const personal = fs.existsSync(personalFile) ? JSON.parse(fs.readFileSync(personalFile, 'utf8')) : [];
const personalBad = personal.filter(([v, py]) => G.looksPersonal(v) !== py);
const personalOk = personal.length > 0 && personalBad.length === 0 && personal.some(([, py]) => py) && personal.some(([, py]) => !py);
console.log(`values that look like personal data, as Python reads them: ${personal.length - personalBad.length} of ${personal.length}`);
if (!personalOk) { failed = true; console.log('differ from Python (or none written):', personalBad); }
const casesFile = path.join(dir, 'features_sample.json');
const casesExist = fs.existsSync(casesFile);   // absent: skipped; present: must hold at least one case
const cases = casesExist ? JSON.parse(fs.readFileSync(casesFile, 'utf8')) : null;
if (!casesExist) console.log('feature vectors of the export: skipped, no features_sample.json (make_fixtures.py with the export writes it)');
else if (!Array.isArray(cases) || !cases.length) { failed = true; console.log('features_sample.json has no cases: nothing compared'); }
if (casesExist && Array.isArray(cases) && cases.length) {
  const r = compareVectors(cases);
  console.log(`feature vectors identical: ${r.same} of ${cases.length}`);
  if (Object.keys(r.badKeys).length) { failed = true; console.log('keys that differ:', r.badKeys); }
  if (r.same !== cases.length) failed = true;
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
// session ids as posthog-js makes them: a UUIDv7 made as the session starts, so the ids order the sessions
const sidAt = (ms) => uu(ms, 1);
// the clock of the trackers below: a day after the first visit starts, so after every event of these cases, whose reads
// then never depend on the clock of the machine the test runs on (CodeRabbit #321)
const LATE = () => T0 + 86400000;
const S0 = sidAt(T0 - 2000);
const S1 = sidAt(T0 - 1000);
const S2 = sidAt(T0 + 3600000 - 1000);
const S3 = sidAt(T0 + 7200000 - 1000);
// a session another tab started removes the old session's rows: a tab still on the old one reads the new visit, as the
// tab that started it does, until it captures an event of its own; a tab whose session still has rows keeps it, and a
// tab given posthog-js reads the session posthog-js names
const shared = memoryStorage();
const oldTab = G.createGen3Tracker(null, vocab, { storage: shared, now: LATE });
made(5, -1).events.forEach((e) => feed(oldTab, { visit_key: S1 }, e, 'tab-a'));
const oldSeq = oldTab.sequence();
const newTab = G.createGen3Tracker(null, vocab, { storage: shared, now: LATE });
made(8, -1).events.forEach((e) => feed(newTab, { visit_key: S2 },
  Object.assign({}, e, { uuid: uu(G.uuidMs(e.uuid) + 3600000) }), 'tab-b'));
const viaPosthog = G.createGen3Tracker({ get_session_id: () => S2 }, vocab, { storage: shared, now: LATE });
const stalePosthog = G.createGen3Tracker({ get_session_id: () => S1 }, vocab, { storage: shared, now: LATE });   // rows gone
// Control: before the new session, a tab given posthog-js reads the session it names, whose rows are there
const unrotated = memoryStorage();
made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: unrotated, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
const sessionOk = oldSeq === made(5, -1).events.map((e, i) => (i ? 's:' : 'V:') + i).join(' ')
  && oldTab.sequence() === newTab.sequence() && newTab.sequence().split(' ').length === 8
  && JSON.stringify(oldTab.visitStatic()) === JSON.stringify(newTab.visitStatic())
  && viaPosthog.sequence() === newTab.sequence() && stalePosthog.sequence() === newTab.sequence()
  // the snapshot names the session it read: the new one, so the page skips the score while its posthog-js still
  // names the ended one (gen3/README.md), and scores when the two agree
  && stalePosthog.snapshotAt(15).sid === S2 && viaPosthog.snapshotAt(15).sid === S2
  && !scoreable(stalePosthog, S1) && scoreable(viaPosthog, S2)
  && G.createGen3Tracker({ get_session_id: () => S1 }, vocab, { storage: unrotated, now: LATE }).sequence() === oldSeq
  && run(made(5, -1), memoryStorage()).sequence() === oldSeq;
// an event stamped with the ended session reaches a tab after that: the new session's rows hold later uuids, so they
// stay and the event is left out; an event of a still newer session, later than every row, replaces them
const staleTab = G.createGen3Tracker(null, vocab, { storage: shared, now: LATE });
feed(staleTab, { visit_key: S1 }, made(5, -1).events[2], 'tab-c');
const keptNew = newTab.sequence() === viaPosthog.sequence() && newTab.sequence().split(' ').length === 8
  && staleTab.sequence() === newTab.sequence();
const nextTab = G.createGen3Tracker(null, vocab, { storage: shared, now: LATE });
made(3, -1).events.forEach((e) => feed(nextTab, { visit_key: S3 },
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
// the keys of a storage's rows: those under the tracker's prefix, not the room it keeps (gen3_bc_room)
const rowKeys = (st) => Array.from({ length: st.length }, (_, i) => st.key(i)).filter((k) => k.indexOf('gen3_bc|') === 0);
const quota = memoryStorage();
const stuck = G.createGen3Tracker(null, vocab, { storage: failingWrites(quota), now: LATE });
made(5, 3).events.forEach((e) => feed(stuck, { visit_key: S1 }, e, 'tab-a'));   // S1 ends with a contact at 3 s
const stuckBefore = stuck.snapshotAt(15);
const storedBefore = quota.length;   // 0: every write of that tab failed
const movedOn = G.createGen3Tracker(null, vocab, { storage: quota, now: LATE });
made(8, -1).events.forEach((e) => feed(movedOn, { visit_key: S2 }, later(e, 3600000), 'tab-b'));
const stuckAfter = stuck.snapshotAt(15);
const quota2 = memoryStorage();
const own = G.createGen3Tracker(null, vocab, { storage: failingWrites(quota2), now: LATE });
made(5, -1).events.forEach((e) => feed(own, { visit_key: S1 }, later(e, 3600000), 'tab-a'));
const olderTab = G.createGen3Tracker(null, vocab, { storage: quota2, now: LATE });
made(3, -1).events.forEach((e) => feed(olderTab, { visit_key: S0 }, e, 'tab-b'));
const fallbackOk = storedBefore === 0 && stuckBefore.sid === S1 && stuckBefore.eligible === false
  && stuckAfter.sid === S2 && stuckAfter.eligible === true && stuckAfter.seq === movedOn.snapshotAt(15).seq
  && stuck.sequence() === movedOn.sequence() && stuck.sequence().split(' ').length === 8
  && rowKeys(quota2).length === 1 && own.snapshotAt(15).sid === S1 && own.sequence() === run(made(5, -1), memoryStorage()).sequence();
// The ids order the sessions, whatever the time of an event stamped with one. A tab whose posthog-js has not seen the
// new session S2 yet captures an event of S1 a minute after S2's last row: S2's rows stay and the event is left out,
// and a tab still on S1, whose later S1 rows stayed in its memory, reads S2 too; an event of a still newer session S3
// replaces them (CodeRabbit #321).
const byId = memoryStorage();
const onS1 = G.createGen3Tracker(null, vocab, { storage: failingWrites(byId), now: LATE });   // on S1 from before S2
made(5, -1).events.forEach((e) => feed(onS1, { visit_key: S1 }, e, 'tab-a'));
const onS2 = G.createGen3Tracker(null, vocab, { storage: byId, now: LATE });
made(8, -1).events.forEach((e) => feed(onS2, { visit_key: S2 }, later(e, 3600000), 'tab-b'));
const lateS1 = G.createGen3Tracker(null, vocab, { storage: byId, now: LATE });
const staleCapture = later(made(5, -1).events[2], 3600000 + 60000);   // stamped S1, a minute after S2's last row
feed(lateS1, { visit_key: S1 }, staleCapture, 'tab-c');
feed(onS1, { visit_key: S1 }, staleCapture, 'tab-a');
const keptById = onS2.sequence().split(' ').length === 8 && lateS1.sequence() === onS2.sequence()
  && lateS1.snapshotAt(15).sid === S2 && onS1.snapshotAt(15).sid === S2 && onS1.sequence() === onS2.sequence()
  && G.uuidMs(staleCapture.uuid) > G.uuidMs(later(made(8, -1).events[7], 3600000).uuid);
const onS3 = G.createGen3Tracker(null, vocab, { storage: byId, now: LATE });
made(3, -1).events.forEach((e) => feed(onS3, { visit_key: S3 }, later(e, 7200000), 'tab-d'));
// A tab on S1 whose posthog-js has not seen S2 yet: a late S1 event of its own, after S2's tab removed S1's rows, is
// left out, not stored again for the tab to read and score; with S2 not stored, the same event is kept. And a tab whose
// S1 rows are in its memory (its writes fail) reads S2 once S2 is stored, though its posthog-js names S1, so the page
// skips the score and S1's contact does not end S2's eligibility; with S2 not stored, it reads and scores S1
// (CodeRabbit #321)
const storedKeys = (st) => Array.from({ length: st.length }, (_, i) => st.key(i));
const namingS1 = { get_session_id: () => S1 };
const sessionRun = (withS2, failing, contactAt) => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: failing ? failingWrites(st) : st, now: LATE });
  made(5, contactAt).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  if (withS2) {
    const b = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
    made(8, -1).events.forEach((e) => feed(b, { visit_key: S2 }, later(e, 3600000), 'tab-b'));
  }
  feed(a, { visit_key: S1 }, later(made(5, -1).events[2], 3600000 + 60000), 'tab-a');   // late, stamped S1
  return { st, a, snap: a.snapshotAt(15), s1Keys: storedKeys(st).filter((k) => k.indexOf('gen3_bc|' + S1) === 0).length };
};
const goneS1 = sessionRun(true, false, -1);
const keptS1 = sessionRun(false, false, -1);
const memS1 = sessionRun(true, true, 3);
const memOnly = sessionRun(false, true, -1);
// A tab's check for a newer session and its write are not one step: S2's tab can store S2 and remove S1 between them,
// and the S1 row then lands after S2's rows, with a later uuid. The reader goes by the ids: S2, without that row.
const raced = memoryStorage();
const onS2r = G.createGen3Tracker(null, vocab, { storage: raced, now: LATE });
made(8, -1).events.forEach((e) => feed(onS2r, { visit_key: S2 }, later(e, 3600000), 'tab-b'));
const lateRow = later(made(5, -1).events[2], 3600000 + 60000);
raced.setItem('gen3_bc|' + S1 + '|tab-a', JSON.stringify({ start: lateRow.uuid, first: {}, ev: [[lateRow.uuid, 's']] }));
const reader = G.createGen3Tracker(null, vocab, { storage: raced, now: LATE });
const racedOk = rowKeys(raced).length === 2 && reader.snapshotAt(15).sid === S2 && reader.sequence() === onS2r.sequence();
// The tab that starts S2 but cannot write it yet keeps S1's rows: the tab still on S1 cannot see S2 in that tab's
// memory, and goes on with S1 and its history rather than starting S1 again from nothing. Once S2's row is written,
// S1's rows go, and S1's next event is left out (CodeRabbit #321)
const held = memoryStorage();
const writes = { fail: true };
const failingNow = { getItem: (k) => held.getItem(k), removeItem: (k) => held.removeItem(k), key: (i) => held.key(i),
  get length() { return held.length; },
  setItem: (k, x) => { if (writes.fail) throw new Error('QuotaExceededError'); held.setItem(k, x); } };
const onS1h = G.createGen3Tracker(namingS1, vocab, { storage: held, now: LATE });
made(5, -1).events.forEach((e) => feed(onS1h, { visit_key: S1 }, e, 'tab-a'));
const onS2h = G.createGen3Tracker(null, vocab, { storage: failingNow, now: LATE });
made(8, -1).events.forEach((e) => feed(onS2h, { visit_key: S2 }, later(e, 3600000), 'tab-b'));
const s1Held = storedKeys(held).filter((k) => k.indexOf('gen3_bc|' + S1) === 0).length;
feed(onS1h, { visit_key: S1 }, later(made(5, -1).events[2], 3600000 + 60000), 'tab-a');   // S1 goes on in tab A
const heldSnap = onS1h.snapshotAt(15);
const heldSeq = onS1h.sequence();
const heldScoreable = scoreable(onS1h, S1);
writes.fail = false;
feed(onS2h, { visit_key: S2 }, later(made(9, -1).events[8], 3600000), 'tab-b');   // S2's row is written now
const s1After = storedKeys(held).filter((k) => k.indexOf('gen3_bc|' + S1) === 0).length;
feed(onS1h, { visit_key: S1 }, later(made(5, -1).events[3], 3600000 + 120000), 'tab-a');
const heldOk = s1Held === 1 && heldSnap.sid === S1 && heldScoreable
  && heldSeq.split(' ').length === 6 && heldSeq.startsWith('V:0 s:1')
  && onS2h.snapshotAt(15).sid === S2 && s1After === 0 && onS1h.snapshotAt(15).sid === S2 && !scoreable(onS1h, S1)
  && storedKeys(held).filter((k) => k.indexOf('gen3_bc|' + S1) === 0).length === 0;
// Ids that are not UUIDv7 order no sessions (posthog-js does not make them): a late event of the ended session k1, with
// a later uuid than every row of k2, is kept beside k2's rows, which stay, and a tab reads the session posthog-js names
// while its rows are stored; with none named, the one whose rows hold the latest uuid, even in a tab whose own events
// are k2's. Between UUIDv7 ids the same event is left out (goneS1 above) (CodeRabbit #321)
const plain = memoryStorage();
made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: plain, now: LATE }), { visit_key: 'k1' }, e, 'tab-a'));
const onK2 = G.createGen3Tracker({ get_session_id: () => 'k2' }, vocab, { storage: plain, now: LATE });
made(8, -1).events.forEach((e) => feed(onK2, { visit_key: 'k2' }, later(e, 3600000), 'tab-b'));
const onK2bare = G.createGen3Tracker(null, vocab, { storage: plain, now: LATE });
made(8, -1).events.slice(0, 2).forEach((e) => feed(onK2bare, { visit_key: 'k2' }, later(e, 3600000), 'tab-d'));
feed(G.createGen3Tracker(null, vocab, { storage: plain, now: LATE }), { visit_key: 'k1' }, later(made(5, -1).events[2], 3600000 + 60000), 'tab-c');
const plainKeys = storedKeys(plain);
const plainOk = plainKeys.filter((k) => k.indexOf('gen3_bc|k2|') === 0).length === 2
  && plainKeys.filter((k) => k.indexOf('gen3_bc|k1|') === 0).length === 2
  && onK2.snapshotAt(15).sid === 'k2' && onK2.sequence().split(' ').length === 8 && scoreable(onK2, 'k2')
  && onK2bare.snapshotAt(15).sid === 'k1';
// A row of an id that is not a UUIDv7, left by another script or an older tracker, does not keep the session posthog-js
// still names from giving way to a newer UUIDv7 session stored: a tab whose rows of S1 stayed in its memory reads S2
// and is not scored as S1; with no newer session stored it reads S1 (CodeRabbit #321).
function legacyBeside(withS2) {
  const st = memoryStorage();
  made(2, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: 'legacy-1' }, e, 'tab-z'));
  const a = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(st), now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, later(e, 3600000), 'tab-a'));
  if (withS2) made(8, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S2 }, later(e, 7200000), 'tab-b'));
  return { sid: a.snapshotAt(15).sid, s1: scoreable(a, S1) };
}
const legacyOk = JSON.stringify(legacyBeside(true)) === JSON.stringify({ sid: S2, s1: false })
  && JSON.stringify(legacyBeside(false)) === JSON.stringify({ sid: S1, s1: true });
// A storage too full for the new session's first row beside the old session's rows. The tracker keeps a room for that
// row, 4,096 characters under a key of its own, written once a row is written while the storage has space for it: the
// new session's tab frees it and writes its row there, only then do the old rows go (they are of an ended session: the
// tab still on S1 reads S2), and the room is written again in the space they leave. With no room kept (the storage never
// had space for it), or a row bigger than the room, every old row stays as it was, the tab still on S1 reads and scores
// S1, and the new session's tab reads S2 from its memory: no old row goes before the new session's row is written, and
// none comes back from a copy (CodeRabbit #321). The storage follows the Web Storage standard, whose setItem of a key's
// own value returns at once, before any quota check.
function quotaStorage(budget) {
  const m = new Map();
  const size = () => Array.from(m.entries()).reduce((n, [k, v]) => n + k.length + v.length, 0);
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), removeItem: (k) => { m.delete(k); },
    key: (i) => Array.from(m.keys())[i] ?? null, get length() { return m.size; },
    setItem: (k, x) => {
      const v = String(x);
      if (m.has(k) && m.get(k) === v) return;   // the standard's early return
      if (size() - (m.has(k) ? k.length + m.get(k).length : 0) + k.length + v.length > budget) {
        const e = new Error('the quota is full'); e.name = 'QuotaExceededError'; throw e;
      }
      m.set(k, v);
    } };
}
const ROOM_KEY = 'gen3_bc_room';   // the room a tracker keeps for a new session's first row (gen3_tracker.js keepRoom)
const ROOM_LEN = ROOM_KEY.length + 4096;
// the space a storage's rows take, the room left out
const usedBy = (st) => rowKeys(st).reduce((n, k) => n + k.length + st.getItem(k).length, 0);
// the rows a storage holds of a session: by their key, the one place a tab's row goes (CodeRabbit #321)
const rowsOf = (st, sid) => storedKeys(st).filter((k) => k.indexOf('gen3_bc|' + sid + '|') === 0).length;
const EMPTY_ROW = JSON.stringify({ start: null, first: {}, ev: [] });   // a row with nothing in it yet
const s2First = later(made(8, -1).events[0], 3600000);
const s2Huge = Object.assign({}, s2First, { props: Object.assign({}, s2First.props, { $os: 'o'.repeat(5000) }) });   // bigger than the room
// wrap: the new session's tab's view of the storage (another tab taking room, say)
function rotateWhenFull(first, budgetOf, wrap = (st) => st) {
  const sizes = [made(5, -1).events, [first]].map((evs, i) => {
    const st = memoryStorage();
    evs.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: i ? S2 : S1 }, e, i ? 'tab-b' : 'tab-a'));
    return usedBy(st);
  });
  const st = quotaStorage(budgetOf(sizes[0], sizes[1]));
  const a = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const rows = () => JSON.stringify(rowKeys(st).sort().map((k) => [k, st.getItem(k)]));
  const before = rows();
  const roomBefore = st.getItem(ROOM_KEY) !== null;
  const b = G.createGen3Tracker(null, vocab, { storage: wrap(st), now: LATE });
  feed(b, { visit_key: S2 }, first, 'tab-b');
  const s2Row = rowKeys(st).filter((k) => k.indexOf('gen3_bc|' + S2 + '|') === 0).map((k) => st.getItem(k))[0];
  return { st, b, s1Keys: rowsOf(st, S1), s2Keys: rowsOf(st, S2), sid: (a.snapshotAt(15) || {}).sid,   // none: no visit
    s1: scoreable(a, S1), bigger: sizes[1] > ROOM_LEN, s2Row, bSid: (b.snapshotAt(15) || {}).sid, roomBefore,
    room: st.getItem(ROOM_KEY) !== null, others: storedKeys(st).filter((k) => k.indexOf('gen3_bc') !== 0).length,
    same: rows() === before, aErrors: a.diagnostics().storageErrors };
}
const roomy = rotateWhenFull(s2First, (s1) => s1 + ROOM_LEN);   // the room beside the old rows: the new row fits only there
const tight = rotateWhenFull(s2First, (s1) => s1);              // no space for the room, nor for the new row beside the old
const huge = rotateWhenFull(s2Huge, (s1) => s1 + ROOM_LEN);     // the room kept, the new row bigger than it
const quotaOk = roomy.roomBefore && roomy.s1Keys === 0 && roomy.s2Keys === 1 && roomy.sid === S2 && !roomy.s1
  && JSON.parse(roomy.s2Row).ev.length === 1 && roomy.room && roomy.others === 0
  && !tight.roomBefore && tight.same && tight.s1Keys === 1 && tight.s2Keys === 0 && tight.sid === S1 && tight.s1
  && tight.bSid === S2 && tight.aErrors === 0   // a room that does not fit is no failed write of a row
  && huge.roomBefore && huge.bigger && huge.same && huge.s1Keys === 1 && huge.s2Keys === 0 && huge.sid === S1 && huge.s1
  && huge.bSid === S2 && huge.others === 0;
// ... and the tab goes on writing its row under its own key, as does the same tab loaded again: one row of S2, holding
// every code (CodeRabbit #321)
made(8, -1).events.slice(1, 3).forEach((e) => feed(roomy.b, { visit_key: S2 }, later(e, 3600000), 'tab-b'));
feed(G.createGen3Tracker(null, vocab, { storage: roomy.st, now: LATE }), { visit_key: S2 }, later(made(8, -1).events[3], 3600000), 'tab-b');
const slotReader = G.createGen3Tracker(null, vocab, { storage: roomy.st, now: LATE });
const slotOk = rowsOf(roomy.st, S2) === 1 && rowsOf(roomy.st, S1) === 0 && slotReader.sequence() === 'V:0 s:1 s:2 s:3'
  && (slotReader.snapshotAt(15) || {}).sid === S2;
// A storage that takes removals but no new value (its setItem of a key's own value returns at once, as the standard
// says): the new session's tab frees the room, its row does not fit there either, and every old row stays as it was:
// the tab still on S1 reads and scores S1 (CodeRabbit #321)
function noNewValue(inner) {
  return { getItem: (k) => inner.getItem(k), removeItem: (k) => inner.removeItem(k), key: (i) => inner.key(i),
    get length() { return inner.length; },
    setItem: (k, x) => {
      if (inner.getItem(k) === String(x)) return;
      const e = new Error('no new value'); e.name = 'QuotaExceededError'; throw e;
    } };
}
const frozen = memoryStorage();
const onS1f = G.createGen3Tracker(namingS1, vocab, { storage: frozen, now: LATE });
made(5, -1).events.forEach((e) => feed(onS1f, { visit_key: S1 }, e, 'tab-a'));
const frozenRows = () => JSON.stringify(rowKeys(frozen).map((k) => [k, frozen.getItem(k)]));
const frozenBefore = frozenRows();
feed(G.createGen3Tracker(null, vocab, { storage: noNewValue(frozen), now: LATE }), { visit_key: S2 }, s2First, 'tab-b');
const frozenOk = frozenRows() === frozenBefore && (onS1f.snapshotAt(15) || {}).sid === S1 && scoreable(onS1f, S1);
// Another tab takes whatever room a removal frees, at once: the new session's tab frees the room, its row then fits
// nowhere, and every old row stays as it was: the tab still on S1 reads and scores S1, and the new session's tab reads
// S2 from its memory (CodeRabbit #321)
function thief(st) {
  let n = 0;
  return { getItem: (k) => st.getItem(k), key: (i) => st.key(i), get length() { return st.length; },
    setItem: (k, x) => st.setItem(k, x),
    removeItem: (k) => {
      const x = st.getItem(k);
      st.removeItem(k);
      if (x === null) return;
      n += 1;
      const name = 'other-script-' + n;
      st.setItem(name, 'x'.repeat(Math.max(0, k.length + x.length - name.length)));
    } };
}
const robbed = rotateWhenFull(s2First, (s1) => s1 + ROOM_LEN, thief);
const thiefOk = robbed.roomBefore && robbed.same && robbed.s1Keys === 1 && robbed.s2Keys === 0 && robbed.others === 1
  && robbed.sid === S1 && robbed.s1 && robbed.bSid === S2;
// A reader in another tab, run after every write and removal of the new session's tab while it writes its row in the
// room: the old session has its contact in tab C and its pageview in tab A. The reader sees the old visit whole, with
// its contact, until the new session's row is written, and the new one from then on (CodeRabbit #321)
function watched(st, look) {
  return { getItem: (k) => st.getItem(k), key: (i) => st.key(i), get length() { return st.length; },
    setItem: (k, x) => { st.setItem(k, x); look(); }, removeItem: (k) => { st.removeItem(k); look(); } };
}
const contactC = { event: 'quote_form_submitted', uuid: uu(T0 + 3000, 5),
  props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' };
const twoS1 = (st) => {
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, contactC, 'tab-c');   // stored first
  made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
};
const sized = memoryStorage();
twoS1(sized);
const s2Alone = memoryStorage();
feed(G.createGen3Tracker(null, vocab, { storage: s2Alone, now: LATE }), { visit_key: S2 }, s2First, 'tab-b');
const duringSt = quotaStorage(usedBy(sized) + ROOM_LEN);
twoS1(duringSt);
const duringReader = G.createGen3Tracker(namingS1, vocab, { storage: duringSt, now: LATE });
const sum = (x) => (x === null ? null : { sid: x.sid, eligible: x.eligible, seq: x.seq });
const wholeS1 = sum(duringReader.snapshotAt(15));
const looks = [];
feed(G.createGen3Tracker(null, vocab, { storage: watched(duringSt, () => looks.push(sum(duringReader.snapshotAt(15)))), now: LATE }),
  { visit_key: S2 }, s2First, 'tab-b');
const firstS2 = looks.findIndex((x) => x !== null && x.sid === S2);
const readersOk = wholeS1 !== null && wholeS1.sid === S1 && wholeS1.eligible === false && looks.length > 2
  && firstS2 > 0 && looks.slice(0, firstS2).every((x) => JSON.stringify(x) === JSON.stringify(wholeS1))
  && looks.slice(firstS2).every((x) => x !== null && x.sid === S2 && x.eligible)
  && rowsOf(duringSt, S1) === 0 && rowsOf(duringSt, S2) === 1 && duringSt.getItem(ROOM_KEY) !== null;
// The reviewer's case, the contact written at each point of the new session's attempt: tab A, still on S1, captures its
// contact (a sent form) inside each storage call of the new session's tab, in a storage with space for that contact
// but not for the new session's row beside the old ones and the room. When the new row is bigger than the room, no row
// of S1 goes: from the contact on, and at the end, a reader in a third tab reads S1 with its contact, never without
// it, and A's row holds the contact. When the new row fits in the room, the reader reads S1 with its contact until the
// new row is written, and S2 from then on, at the end too, and A's row is gone (a contact row A wrote during the attempt
// can stay, a row of the ended session that no read takes). When A's write right after the room is freed writes the
// room again, as any tab does once its row is written, the new row does not fit, and S1 stays whole, with its contact,
// until the new session's tab writes again (CodeRabbit #321)
const contactA = { event: 'quote_form_submitted', uuid: uu(T0 + 6000),
  props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' };
const withContact = (() => {
  const st = memoryStorage();
  const t = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  made(5, -1).events.concat([contactA]).forEach((e) => feed(t, { visit_key: S1 }, e, 'tab-a'));
  return usedBy(st);
})();
function contactDuring(first, at) {   // at: the call of the new session's tab inside which A captures its contact
  const st = quotaStorage(withContact + ROOM_LEN);
  const a = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const reader = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  let calls = 0;
  let sent = false;
  const seen = [];
  const call = (f) => {
    try { return f(); } finally {
      calls += 1;
      if (calls === at) { feed(a, { visit_key: S1 }, contactA, 'tab-a'); sent = true; }
      if (sent) seen.push(sum(reader.snapshotAt(15)));
    }
  };
  const view = { getItem: (k) => call(() => st.getItem(k)), setItem: (k, x) => call(() => st.setItem(k, x)),
    removeItem: (k) => call(() => st.removeItem(k)), key: (i) => st.key(i), get length() { return st.length; } };
  feed(G.createGen3Tracker(null, vocab, { storage: view, now: LATE }), { visit_key: S2 }, first, 'tab-b');
  const aRow = st.getItem('gen3_bc|' + S1 + '|tab-a');
  return { calls, sent, seen, end: sum(reader.snapshotAt(15)), s1: rowsOf(st, S1), s2: rowsOf(st, S2),
    aContact: aRow !== null && aRow.indexOf(contactA.uuid) >= 0, aGone: aRow === null };
}
const callsOf = (first) => contactDuring(first, 0).calls;
const during = (first) => Array.from({ length: callsOf(first) }, (_, i) => contactDuring(first, i + 1));
const failedRuns = during(s2Huge);
const fittedRuns = during(s2First);
const isS1WithContact = (x) => x !== null && x.sid === S1 && x.eligible === false && x.seq.indexOf('D:6') >= 0;
const contactKeptOk = failedRuns.length > 3 && fittedRuns.length > 3
  && failedRuns.every((r) => r.sent && r.seen.every(isS1WithContact) && isS1WithContact(r.end) && r.s2 === 0
    && r.s1 === 2 && r.aContact)
  && fittedRuns.every((r) => {
    const to = r.seen.findIndex((x) => x !== null && x.sid === S2);
    const written = r.end !== null && r.end.sid === S2 && r.aGone && r.s2 === 1;
    const kept = isS1WithContact(r.end) && r.s2 === 0 && r.s1 === 2 && r.aContact;
    return r.sent && (written || kept) && r.seen.slice(0, to < 0 ? r.seen.length : to).every(isS1WithContact)
      && (to < 0 || r.seen.slice(to).every((x) => x !== null && x.sid === S2));
  })
  && fittedRuns.filter((r) => r.s2 === 1).length >= fittedRuns.length - 1 && fittedRuns.some((r) => r.seen.some(isS1WithContact));
// Tab A's S1 row is stored, then a write of A's fails and A keeps its S1 row in memory; tab B starts S2 in a storage too
// full for both rows and writes its row in the room. B writes only its own key, so A's memory copy can hide nothing: A
// reads S2 and is not scored as S1 (CodeRabbit #321)
function failsAfter(inner, n) {   // a tab's view of the storage whose writes of rows fail from the (n+1)-th on (its quota)
  let writes = 0;
  return { getItem: (k) => inner.getItem(k), removeItem: (k) => inner.removeItem(k), key: (i) => inner.key(i),
    get length() { return inner.length; },
    setItem: (k, x) => {
      if (k.indexOf('gen3_bc|') === 0) { writes += 1; if (writes > n) throw new Error('QuotaExceededError'); }
      inner.setItem(k, x);
    } };
}
const keptBefore = memoryStorage();
made(3, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: keptBefore, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
const memSt = quotaStorage(usedBy(keptBefore) + ROOM_LEN);
const memA = G.createGen3Tracker(namingS1, vocab, { storage: failsAfter(memSt, 3), now: LATE });
made(5, 4).events.forEach((e) => feed(memA, { visit_key: S1 }, e, 'tab-a'));   // the last two writes fail: in memory
const memHeld = { stored: rowsOf(memSt, S1), seq: memA.sequence(), sid: (memA.snapshotAt(15) || {}).sid };
const memB = G.createGen3Tracker(null, vocab, { storage: memSt, now: LATE });
feed(memB, { visit_key: S2 }, s2First, 'tab-b');
const memOk = memHeld.stored === 1 && memHeld.sid === S1 && memHeld.seq.split(' ').length === 5
  && rowKeys(memSt).join() === 'gen3_bc|' + S2 + '|tab-b' && JSON.parse(memSt.getItem('gen3_bc|' + S2 + '|tab-b')).ev.length === 1
  && memA.snapshotAt(15).sid === S2 && memA.sequence() === memB.sequence() && !scoreable(memA, S1);
// A tab whose stored S2 row can no longer be written as it grows, beside an S1 row a tab still on S1 stored late: S2 is
// the session every tab reads, so the S1 row goes, and the tab keeps its stored row; the other tabs read S2 as it was
// stored, the tab itself all of it (CodeRabbit #321)
const grown = memoryStorage();
const onS2g = G.createGen3Tracker(null, vocab, { storage: grown, now: LATE });
made(8, -1).events.slice(0, 3).forEach((e) => feed(onS2g, { visit_key: S2 }, later(e, 3600000), 'tab-b'));
const lateS1Row = later(made(5, -1).events[2], 3600000 + 60000);
grown.setItem('gen3_bc|' + S1 + '|tab-a', JSON.stringify({ start: lateS1Row.uuid, first: {}, ev: [[lateS1Row.uuid, 's']] }));
const s2Stored = grown.getItem('gen3_bc|' + S2 + '|tab-b');
function noLonger(inner, max) {   // takes no value longer than max: the row as it was stored, not as it grows
  return { getItem: (k) => inner.getItem(k), removeItem: (k) => inner.removeItem(k), key: (i) => inner.key(i),
    get length() { return inner.length; },
    setItem: (k, x) => { if (String(x).length > max) throw new Error('QuotaExceededError'); inner.setItem(k, x); } };
}
const onS2gTight = G.createGen3Tracker(null, vocab, { storage: noLonger(grown, s2Stored.length), now: LATE });
feed(onS2gTight, { visit_key: S2 }, later(made(8, -1).events[3], 3600000), 'tab-b');
const grownOk = grown.getItem('gen3_bc|' + S2 + '|tab-b') === s2Stored && rowsOf(grown, S1) === 0
  && G.createGen3Tracker(null, vocab, { storage: grown, now: LATE }).sequence() === 'V:0 s:1 s:2'
  && onS2gTight.sequence() === 'V:0 s:1 s:2 s:3';
// ... and a storage that holds exactly the stored S2 row and the late S1 row: the grown row fits once the S1 row is gone,
// and written again it holds every code, for the other tabs too (CodeRabbit #321)
const lateS1Stored = JSON.stringify({ start: lateS1Row.uuid, first: {}, ev: [[lateS1Row.uuid, 's']] });
const twoRows = [['gen3_bc|' + S2 + '|tab-b', s2Stored], ['gen3_bc|' + S1 + '|tab-a', lateS1Stored]];
const fitsSt = quotaStorage(twoRows.reduce((n, [k, x]) => n + k.length + x.length, 0));
twoRows.forEach(([k, x]) => fitsSt.setItem(k, x));
feed(G.createGen3Tracker(null, vocab, { storage: fitsSt, now: LATE }), { visit_key: S2 }, later(made(8, -1).events[3], 3600000), 'tab-b');
const grownFitsOk = rowsOf(fitsSt, S1) === 0 && rowsOf(fitsSt, S2) === 1
  && G.createGen3Tracker(null, vocab, { storage: fitsSt, now: LATE }).sequence() === 'V:0 s:1 s:2 s:3';
// A read that another tab's rotation runs through. The reader lists the keys and reads the rows one storage call at a
// time; between any two of those calls, in one burst or two, the new session's tab stores S2 (in full, or an empty row
// first and in full after) and removes S1's two rows (C's with the contact, A's with the pageview, in either order),
// with the storage listing its keys oldest or newest first. The snapshot is the old visit whole, with its contact, the
// new one, or none: never the old one without its contact, nor the old one chosen beside the new one's row
// (CodeRabbit #321)
function hookedStorage(newestFirst) {
  const m = new Map();
  const s = {
    hooks: {}, calls: 0,   // hooks[i] runs inside the reader's i-th call (getItem or key), on the storage itself
    tick: () => { s.calls += 1; const f = s.hooks[s.calls]; if (f) { delete s.hooks[s.calls]; f(m); } },
    getItem: (k) => { s.tick(); return m.has(k) ? m.get(k) : null; },
    key: (i) => { s.tick(); const ks = Array.from(m.keys()); if (newestFirst) ks.reverse(); return ks[i] ?? null; },
    get length() { return m.size; },
    setItem: (k, x) => { m.set(k, String(x)); }, removeItem: (k) => { m.delete(k); },
  };
  return s;
}
const s2Full = s2Alone.getItem('gen3_bc|' + S2 + '|tab-b');
const [K2, KA, KC] = [S2 + '|tab-b', S1 + '|tab-a', S1 + '|tab-c'].map((x) => 'gen3_bc|' + x);
const READ_AT = T0 + 3600000 + 15100;   // after S2's first event: either visit can be read
const tornRuns = [];
[false, true].forEach((newestFirst) => [[KC, KA], [KA, KC]].forEach((drops) => [false, true].forEach((small) => {
  const steps = [(m) => m.set(K2, small ? EMPTY_ROW : s2Full), ...drops.map((k) => (m) => m.delete(k)),
    ...(small ? [(m) => m.set(K2, s2Full)] : [])];
  for (let cut = 1; cut <= steps.length; cut += 1) {
    for (let p = 1; p <= 20; p += 1) {
      for (let q = p; q <= (cut < steps.length ? 20 : p); q += 1) {
        const st = hookedStorage(newestFirst);
        twoS1(st);
        const reader = G.createGen3Tracker(namingS1, vocab, { storage: st, now: () => READ_AT });
        const plan = {};
        const add = (i, fs) => { const g = plan[i]; plan[i] = (m) => { if (g) g(m); fs.forEach((f) => f(m)); }; };
        add(p, steps.slice(0, cut));
        if (cut < steps.length) add(q, steps.slice(cut));
        st.calls = 0;
        st.hooks = plan;
        const snap = sum(reader.snapshotAt(15));
        tornRuns.push({ snap, fired: Object.keys(st.hooks).length === 0 });
      }
    }
  }
})));
const tornOk = tornRuns.length > 0
  && tornRuns.every((r) => r.snap === null || r.snap.sid === S2 || JSON.stringify(r.snap) === JSON.stringify(wholeS1))
  && tornRuns.some((r) => r.fired && r.snap !== null && r.snap.sid === S2 && r.snap.eligible)
  && tornRuns.some((r) => r.fired && r.snap === null)
  && tornRuns.some((r) => JSON.stringify(r.snap) === JSON.stringify(wholeS1));
// key(i) gives null once in a tab's listing, as when another tab's removal has just put that index past the end: it is
// no key, and the tab's event is stored all the same, beside the other tab's row (CodeRabbit #321)
const nullBase = memoryStorage();
made(2, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: nullBase, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
let nullArmed = true;
const nullOnce = { getItem: (k) => nullBase.getItem(k), setItem: (k, x) => nullBase.setItem(k, x),
  removeItem: (k) => nullBase.removeItem(k), get length() { return nullBase.length; },
  key: (i) => { if (nullArmed && i === nullBase.length - 1) { nullArmed = false; return null; } return nullBase.key(i); } };
let nullThrew = false;
try {
  feed(G.createGen3Tracker(null, vocab, { storage: nullOnce, now: LATE }), { visit_key: S1 }, made(3, -1).events[2], 'tab-b');
} catch (e) { nullThrew = true; }
const nullKeyOk = !nullArmed && !nullThrew && rowsOf(nullBase, S1) === 2
  && G.createGen3Tracker(null, vocab, { storage: nullBase, now: LATE }).sequence() === 'V:0 s:1 s:2';
// The old visit's rows as twoS1 stores them (A with the pageview, C with the contact), for storages made by hand below,
// and the session's contact row, which C's tab wrote with its contact
const KS1C = 'gen3_bc|' + S1 + '|!contact';
const s1Rows = (() => { const st = memoryStorage(); twoS1(st); return [KA, KC].map((k) => [k, st.getItem(k)]); })();
const s1ContactRow = (() => { const st = memoryStorage(); twoS1(st); return [KS1C, st.getItem(KS1C)]; })();
// C's row cannot be read: getItem throws for it, what it holds does not decode, or it decodes to no row: not an object,
// a code that is no [uuid, code] pair of strings (null, a number), a first-event field that is no [uuid, value] pair, a
// start that is no uuid. The read is not whole, so there is no snapshot, never the visit without its contact, and no
// error; read as it is, the visit has its contact and is not eligible. A tab that captures an event beside such a row,
// of its session or of a newer one (which weighs the old rows' latest uuid), stores it, and throws nothing (CodeRabbit
// #321)
const BROKEN = { garbled: '{"start":', 'no row': '[]', 'null code': '{"start":null,"first":{},"ev":[null]}',
  'number code': JSON.stringify({ start: null, first: {}, ev: [[uu(T0 + 3000, 5), 5]] }),
  'bad field': '{"start":null,"first":{"$os":"Linux"},"ev":[]}', 'bad start': '{"start":5,"first":{},"ev":[]}' };
function brokenRow(how) {
  const st = memoryStorage();
  s1Rows.forEach(([k, x]) => st.setItem(k, x));
  return { getItem: (k) => {
    if (k === KC && how === 'throws') throw new Error('SecurityError');
    if (k === KC && how in BROKEN) return BROKEN[how];
    return st.getItem(k);
  }, setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
  get length() { return st.length; } };
}
const brokenSnap = (how) => {
  try { return sum(G.createGen3Tracker(namingS1, vocab, { storage: brokenRow(how), now: LATE }).snapshotAt(15)); } catch (e) { return 'threw'; }
};
const besideBroken = (how) => [[S1, made(3, -1).events[2]], [S2, s2First]].every(([sid, e]) => {   // its session, or a newer one
  const st = brokenRow(how);
  try { feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: sid }, e, 'tab-b'); } catch (err) { return false; }
  return st.getItem('gen3_bc|' + sid + '|tab-b') !== null;
});
const unreadableOk = ['throws', ...Object.keys(BROKEN)].every((how) => brokenSnap(how) === null && besideBroken(how))
  && JSON.stringify(brokenSnap('none')) === JSON.stringify(wholeS1) && wholeS1.eligible === false;
// Another script adds and removes keys of its own while the reader lists the keys, and the storage reorders its keys at
// each change, as Web Storage allows: up to three changes, each between two key(i) calls of the reader, to every order
// of the keys. The listing can then meet a key twice and miss C's row, the same way when it lists again. The read is
// never taken as whole without C's row: no snapshot, or the old visit whole, with its contact (CodeRabbit #321).
function reordering(plan) {   // plan[i]: [change, order] made inside the reader's i-th key(i) call
  const m = new Map();
  let order = [];
  let calls = 0;
  const ordered = (o) => { const ks = Array.from(m.keys()).sort(); const r = o % ks.length;
    const turned = ks.slice(r).concat(ks.slice(0, r)); return o >= 3 ? turned.reverse() : turned; };
  const st = {
    getItem: (k) => (m.has(k) ? m.get(k) : null), get length() { return m.size; },
    setItem: (k, x) => { const add = !m.has(k); m.set(k, String(x)); if (add) order.push(k); },
    removeItem: (k) => { if (m.delete(k)) order = order.filter((x) => x !== k); },
    key: (i) => {
      calls += 1;
      const step = plan[calls];
      if (step) {
        const [change, o] = step;
        if (change === 'swap') { if (m.has('script-x')) { m.delete('script-x'); m.set('script-y', 'y'); } else { m.delete('script-y'); m.set('script-x', 'x'); } }
        if (change === 'add') m.set('script-' + calls, 'z');
        if (change === 'remove') { const z = Array.from(m.keys()).find((k) => k.indexOf('script-') === 0); if (z) m.delete(z); }
        order = ordered(o);
      }
      return order[i] ?? null;
    },
  };
  st.setItem(KA, s1Rows[0][1]); st.setItem('script-x', 'x'); st.setItem(KC, s1Rows[1][1]);
  return { st, fired: () => Object.keys(plan).every((c) => Number(c) <= calls) };
}
const reorderRuns = [];
const CHANGES = ['swap', 'add', 'remove'];
for (let p = 1; p <= 9; p += 1) {
  for (let q = p + 1; q <= 9; q += 1) {
    for (const c1 of CHANGES) for (const c2 of CHANGES) for (let o1 = 0; o1 < 6; o1 += 1) for (let o2 = 0; o2 < 6; o2 += 1) {
      reorderRuns.push({ [p]: [c1, o1], [q]: [c2, o2] });
    }
    for (let r = q + 1; r <= 9; r += 1) {
      for (let o1 = 0; o1 < 6; o1 += 1) for (let o2 = 0; o2 < 6; o2 += 1) for (let o3 = 0; o3 < 6; o3 += 1) {
        reorderRuns.push({ [p]: ['swap', o1], [q]: ['swap', o2], [r]: ['swap', o3] });
      }
    }
  }
}
// the case written out: the listing meets A twice in place of C, and the order goes back between two listings
reorderRuns.push({ 2: ['swap', 1], 4: ['swap', 0], 5: ['swap', 1] });
const reorderSnaps = reorderRuns.map((plan) => {
  const { st, fired } = reordering(plan);
  return { snap: sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)), fired: fired() };
});
const reorderOk = reorderSnaps.length > 10000
  && reorderSnaps.every((r) => r.snap === null || JSON.stringify(r.snap) === JSON.stringify(wholeS1))
  && reorderSnaps.some((r) => r.fired && JSON.stringify(r.snap) === JSON.stringify(wholeS1))
  && reorderSnaps.some((r) => r.fired && r.snap === null);
// ... and the other script's key the listing met comes back as the read looks it up, after the script swapped it for a
// new one while the listing went on: each key listed is there when it is looked up, and only `length`, read again
// after them, tells that the listing missed C's row. No snapshot from that read; the next one is whole (CodeRabbit #321)
function toggling() {
  const m = new Map([[KA, s1Rows[0][1]], ['script-x', 'x'], [KC, s1Rows[1][1]]]);
  let order = Array.from(m.keys());
  let keyCalls = 0;
  const s = { back: 0, get length() { return m.size; },
    key: (i) => {
      keyCalls += 1;
      if (keyCalls === 3) { m.delete('script-x'); m.set('script-y', 'y'); order = [KA, KC, 'script-y']; }
      return order[i] ?? null;
    },
    getItem: (k) => {
      if (k === 'script-x' && !m.has(k)) { m.set(k, 'x'); order.push(k); s.back += 1; }
      return m.has(k) ? m.get(k) : null;
    },
    setItem: (k, x) => { if (!m.has(k)) order.push(k); m.set(k, String(x)); },
    removeItem: (k) => { if (m.delete(k)) order = order.filter((x) => x !== k); } };
  return s;
}
const toggledSt = toggling();
const toggledSnap = sum(G.createGen3Tracker(namingS1, vocab, { storage: toggledSt, now: LATE }).snapshotAt(15));
const toggledOk = toggledSt.back === 1 && JSON.stringify(toggledSnap) === JSON.stringify(wholeS1);
// What no check made one call at a time can rule out (gen3_tracker.js collect): other tabs remove a key before each
// read of `length` and put it back before it is looked up, so the listing misses C's row and the session's contact row
// and the read still looks whole. Here key(i) gives A's row and another script's key, and `length` says two. The read
// takes A's row alone, and the contact row, read by its key, still gives the visit its contact: the snapshot is the
// old visit with its contact, not eligible; a contact row read so that cannot be decoded gives no visit. Control: with
// no contact row (a storage an older tracker wrote), the same read has no contact, which is the case the row is there
// for (CodeRabbit #321)
function fooled(contactRow) {   // contactRow: the contact row's value, or null for none
  const m = new Map(s1Rows.concat([['script-x', 'x']], contactRow === null ? [] : [[KS1C, contactRow]]));
  const listed = [KA, 'script-x'];
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), key: (i) => listed[i] ?? null, get length() { return listed.length; },
    setItem: (k, x) => { m.set(k, String(x)); }, removeItem: (k) => { m.delete(k); } };
}
const fooledSnap = (contactRow) => sum(G.createGen3Tracker(namingS1, vocab, { storage: fooled(contactRow), now: LATE }).snapshotAt(15));
const unfooled = fooledSnap(null);
const fooledOk = JSON.parse(s1ContactRow[1]).ev[0][1] === 'D' && JSON.stringify(fooledSnap(s1ContactRow[1])) === JSON.stringify(wholeS1)
  && fooledSnap('{"start":') === null && fooledSnap('{"start":null,"first":{},"ev":[null]}') === null
  && unfooled !== null && unfooled.sid === S1 && unfooled.eligible === true && unfooled.seq.indexOf('D:') < 0;
// The contact row holds the earliest contact the tabs wrote there: a later contact in another tab leaves it, an earlier
// one replaces it, and it goes with the session's other rows when a newer session's row is written (CodeRabbit #321)
const contactSt = memoryStorage();
const contactAt = (ms, tab) => feed(G.createGen3Tracker(null, vocab, { storage: contactSt, now: LATE }), { visit_key: S1 },
  { event: 'contact_clicked', uuid: uu(ms, 3), props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' }, tab);
made(2, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: contactSt, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
contactAt(T0 + 9000, 'tab-x');
const firstHeld = JSON.parse(contactSt.getItem(KS1C)).ev[0][0];
contactAt(T0 + 4000, 'tab-y');
contactAt(T0 + 12000, 'tab-z');
const earliestHeld = JSON.parse(contactSt.getItem(KS1C)).ev[0][0];
feed(G.createGen3Tracker(null, vocab, { storage: contactSt, now: LATE }), { visit_key: S2 }, s2First, 'tab-b');
const earliestOk = firstHeld === uu(T0 + 9000, 3) && earliestHeld === uu(T0 + 4000, 3) && contactSt.getItem(KS1C) === null
  && rowsOf(contactSt, S1) === 0 && rowsOf(contactSt, S2) === 1;
const ownSessionOk = legacyOk && quotaOk && plainOk && heldOk && racedOk && goneS1.s1Keys === 0 && goneS1.snap.sid === S2 && !scoreable(goneS1.a, S1)
  && goneS1.a.sequence().split(' ').length === 8
  && keptS1.s1Keys === 1 && keptS1.snap.sid === S1 && scoreable(keptS1.a, S1) && keptS1.a.sequence().split(' ').length === 6
  && memS1.s1Keys === 0 && memS1.snap.sid === S2 && memS1.snap.eligible === true && !scoreable(memS1.a, S1)
  && memOnly.s1Keys === 0 && memOnly.snap.sid === S1 && scoreable(memOnly.a, S1);
const idOrderOk = keptById && onS3.sequence().split(' ').length === 3 && onS2.sequence() === onS3.sequence()
  && ownSessionOk;
// the time since the last code is from the latest one, whatever order the codes come in (test_encode_event.py: same)
const since = (toks) => G.dynamicFeatures(toks, 15, vocab).t_since_last;
const recencyOk = since([['V', 15], ['K', 0]]) === 0 && since([['K', 0], ['V', 15]]) === 0
  && since([['V', 0], ['K', 4.1]]) === 15 - 4.1 && since([]) === 15;
console.log(`tracker edges: inherited field names are Fx ${fieldOk}; a contact after the 200th code ${capOk}; `
  + `events seen twice ${dedupeOk}; failed storage writes ${storageOk}; mixed hosts ${mixedOk}; `
  + `codes before the start and out of order ${keptOk}; a session another tab started ${sessionOk}; `
  + `an event of the ended session after it ${staleOk}; a newer session over rows kept in memory ${fallbackOk}; `
  + `sessions ordered by their ids, an event of the ended one captured late, in the tab still on it too, its rows `
  + `kept in memory while posthog-js names it, a new session whose first write failed, ids that are not UUIDv7, a row of `
  + `one beside UUIDv7 sessions, and a storage too full for two sessions' rows ${idOrderOk}; `
  + `time since the last code ${recencyOk}`);
if (!(fieldOk && capOk && dedupeOk && storageOk && mixedOk && keptOk && sessionOk && staleOk && fallbackOk && idOrderOk
  && recencyOk)) failed = true;
// A start that comes after a tab left out codes it held before the start it knew (a thousand of them): a code left out
// on or after the visit's start leaves the visit without one of its first codes, so there is no visit to score; one
// left out before the start, or none left out, leaves the visit whole (CodeRabbit #321)
const lostRun = (pageMs, nCodes) => {
  const st = memoryStorage();
  const off = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  const codes = Array.from({ length: nCodes }, (_, i) => offHost(T0 + i * 100));
  codes.forEach((e) => feed(off, { visit_key: 'lost' }, e, 'tab-a'));
  const on = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  const pageEv = Object.assign({}, made(1, -1).events[0], { uuid: uu(pageMs, 9) });
  feed(on, { visit_key: 'lost' }, pageEv, 'tab-b');
  return { snap: on.snapshotAt(15), seq: on.sequence(), off: off.sequence(), whole: wantSeq([pageEv, ...codes], pageMs) };
};
const lostEarly = lostRun(T0 - 1000, 1001);   // the first code, left out, is after the start
const lostBefore = lostRun(T0 + 50, 1001);    // the code left out is before the start
const noneLost = lostRun(T0 - 1000, 1000);    // nothing left out
const lostOk = lostEarly.snap === null && lostEarly.seq === '' && lostEarly.off === ''
  && lostBefore.snap !== null && lostBefore.seq === lostBefore.whole && lostBefore.seq.split(' ').length === 200
  && noneLost.snap !== null && noneLost.seq === noneLost.whole && noneLost.seq.startsWith('V:0 s:1 s:1.1 ');
// A visit whose first event another tab stored while the read went on, at or after the millisecond the read began, has
// nothing yet to score: no snapshot. One that started a millisecond before the read has its pageview (CodeRabbit #321)
const readAt = (ms) => {
  const st = memoryStorage();
  made(1, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: 'read' }, e, 'tab-a'));
  return G.createGen3Tracker(null, vocab, { storage: st, now: () => ms }).snapshotAt(15);
};
const boundaryOk = readAt(T0) === null && readAt(T0 - 1) === null
  && readAt(T0 + 1) !== null && readAt(T0 + 1).seq === 'V:0' && readAt(T0 + 1).at === 0.001;
// What a tab keeps of its first event's URL: the entry fields, read once and kept as values (keptEntry), so a parameter
// they do not read (an email), a click id's value and a fragment never reach localStorage, and nothing is parsed again:
// a '?' in the source leaves the campaign the link had first (CodeRabbit #321). The fields are entryFromUrl's, for the
// URLs HogQL was asked about and more.
const withEmail = 'https://buybusinessclass.com/lp/europe?email=traveler%40example.org&utm_source=Google'
  + '&utm_campaign=spring&gclid=abc123&msclkid=zz9#frag';
const twoCampaigns = 'https://buybusinessclass.com/p?utm_campaign=spring&utm_source=x?utm_campaign=summer';
const entryCases = urlCases.map((c) => c[1]).concat([withEmail, twoCampaigns, 'https://a.com/p?utm_source=a?b&utm_campaign=c=d',
  'https://a.com/?utm_campaign=' + 'c'.repeat(100) + '&utm_source=x', 'https://a.com/' + 'p'.repeat(130) + '?gclid=1',
  'https://a.com/p?utm_source=xutm_campaign=z&utm_campaign=real', 'https://a.com/p#x?utm_source=f', '', 'not a url',
  '//a.com/q?utm_source=s', 'a//b/c?msclkid=m']);
const ENTRY = ['utm_source', 'utm_campaign', 'landing_path', 'has_gclid', 'has_msclkid'];
const sameEntry = entryCases.every((url) => {
  const kept = G.keptEntry(url);
  const want = G.entryFromUrl(url, '');
  return JSON.stringify(Object.keys(kept)) === JSON.stringify(ENTRY) && ENTRY.every((k) => kept[k] === want[k]);
});
const firstUrl = (url) => {   // a tab whose first event has this URL: the tracker and the text its storage holds
  const st = memoryStorage();
  const t = G.createGen3Tracker(null, vocab, { storage: st });
  feed(t, { visit_key: 'url' }, { event: '$pageview', uuid: uu(T0),
    props: { $host: 'buybusinessclass.com', $current_url: url }, chain: '' }, 'tab-a');
  return { t, text: storedKeys(st).map((k) => st.getItem(k)).join('\n') };
};
const urlTab = firstUrl(withEmail);
const wantEntry = G.entryFromUrl(withEmail, 'buybusinessclass.com');
const twoTab = firstUrl(twoCampaigns).t.visitStatic();
const keptUrlOk = sameEntry && !/email|traveler|abc123|zz9|frag|example/.test(urlTab.text)
  && urlTab.text.indexOf('"utm_source":"google"') >= 0 && urlTab.text.indexOf('"utm_campaign":"spring"') >= 0
  && urlTab.text.indexOf('"has_gclid":1') >= 0 && urlTab.text.indexOf('"has_msclkid":1') >= 0
  && Object.keys(wantEntry).every((k) => urlTab.t.visitStatic()[k] === wantEntry[k]) && wantEntry.has_gclid === 1
  && twoTab.utm_campaign === 'spring' && twoTab.utm_source === 'x?utm_campaign=summer'
  && G.entryFromUrl(twoCampaigns, '').utm_campaign === 'spring';
console.log(`tracker storage: a storage too full for two sessions' rows, the new one written in the room kept for it `
  + `${quotaOk}; a tab's own key kept ${slotOk}; one that takes no new value ${frozenOk}; another tab taking freed room `
  + `at once ${thiefOk}; a reader during the rotation ${readersOk}; a contact the old session's tab writes at each call `
  + `of the rotation (${failedRuns.length} failed, ${fittedRuns.length} written) ${contactKeptOk}; a newer session beside `
  + `a row kept in memory ${memOk}; a stored row that can no longer grow ${grownOk}, and that fits in the room the old `
  + `rows leave ${grownFitsOk}; ${tornRuns.length} reads a rotation runs through ${tornOk}; a row that cannot be read, `
  + `or is no row ${unreadableOk}; a null key(i) in a tab's listing ${nullKeyOk}; ${reorderSnaps.length} listings another `
  + `script's keys reorder ${reorderOk}; a key it puts back while the read looks the keys up ${toggledOk}; a listing that `
  + `misses the contact's rows and still looks whole ${fooledOk}; the earliest contact kept ${earliestOk}; codes `
  + `left out before a late start ${lostOk}; a visit that started after the read began ${boundaryOk}; the URL a tab `
  + `keeps ${keptUrlOk}`);
if (!(quotaOk && slotOk && frozenOk && thiefOk && readersOk && contactKeptOk && memOk && grownOk && grownFitsOk && tornOk
  && unreadableOk && nullKeyOk && reorderOk && toggledOk && fooledOk && earliestOk && lostOk && boundaryOk && keptUrlOk)) failed = true;

// 5b) snapshotAt(t), what a score logs, against sql/live_parity_monitor.sql, which keeps the stored codes rounding to t
// or less whose uuid time is before gen3_at, the second the read began. The read goes over the tabs' rows one after
// another while other tabs capture codes: the storage lets two codes in at any two getItem calls of the read, K in
// tab A and then Y in tab B, with the rows in each order the read can meet them (CodeRabbit #321: K after the read
// met A's row, Y before it meets B's, so the read sees Y and not K). Whatever the read saw of them, seq and the
// monitor's rebuild are the codes from before the read began. The latest code the read saw would be no boundary. A code
// that is no contact adds to a row its tab has: no key comes or goes, so the read is whole at once, and what it saw of
// a row is its first getItem of that key (the second checks that the key is still there). A contact also writes the
// session's contact row, a key the read either meets or sees come during it, so the read is made again with the
// contact, or finds the row by its key after it: a contact made during the read always ends eligibility (CodeRabbit
// #321).
function racingStorage() {
  const inner = memoryStorage();
  const s = {
    hooks: {}, calls: 0, inHook: false, log: [],   // hooks[i] runs inside the i-th getItem since race(); log: the reads
    getItem: (k) => {
      if (s.inHook) return inner.getItem(k);   // another tab's own reads, while it captures inside a hook
      s.calls += 1;
      const f = s.hooks[s.calls];
      if (f) { delete s.hooks[s.calls]; s.inHook = true; try { f(); } finally { s.inHook = false; } }
      const x = inner.getItem(k);
      s.log.push([k, x]);
      return x;
    },
    setItem: (k, x) => inner.setItem(k, x), removeItem: (k) => inner.removeItem(k), key: (i) => inner.key(i),
    get length() { return inner.length; },
    race: (hooks) => { s.hooks = hooks; s.calls = 0; s.log = []; },
  };
  return s;
}
const saw = (st, e, rowsOnly) => st.log.some(([k, x], i) => st.log.findIndex((y) => y[0] === k) === i
  && !(rowsOnly && k.indexOf('|!contact') >= 0) && typeof x === 'string' && x.indexOf(e.uuid) >= 0);
const onSite = (event, ms, n = 0) => ({ event, uuid: uu(ms, n), props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' });
// the monitor's rule (sql/live_parity_monitor.sql): the stored codes rounding to t or less whose uuid time is before at
const monitorSeq = (evs, t, at) => G.tokensToString(G.tokensFromEvents(allCodes(evs)
  .filter((p) => G.uuidMs(p[0]) - T0 < Math.round(at * 1000)), T0).filter((x) => x[1] <= t));
const READ = T0 + 15000;   // the read begins at 15 s (a site reads at 15.1 s; here the codes around the boundary matter)
const raceRead = (order, n, m, yContact) => {   // order: the tabs, in the order their rows were stored
  const st = racingStorage();
  const r = G.createGen3Tracker(null, vocab, { storage: st, now: () => READ });   // the tab that reads
  const a = G.createGen3Tracker(null, vocab, { storage: st });
  const b = G.createGen3Tracker(null, vocab, { storage: st });
  const at = (tab, e) => feed(tab, { visit_key: 'snap' }, e, tab === r ? 'tab-r' : (tab === a ? 'tab-a' : 'tab-b'));
  const evs = [[r, onSite('$pageview', T0)], [a, onSite('search_submitted', T0 + 5000)],
    [b, onSite('search_submitted', T0 + 14000)], [b, onSite('quote_form_opened', READ - 1)]];   // 14.999 s rounds to 15
  order.forEach((name) => evs.forEach(([tab, e]) => { if (tab === { r, a, b }[name]) at(tab, e); }));
  const K = onSite('search_submitted', T0 + 15010);
  const Y = onSite(yContact ? 'contact_clicked' : 'quote_window_opened', T0 + 15030);
  const hooks = {};
  const add = (i, f) => { const g = hooks[i]; hooks[i] = g ? () => { g(); f(); } : f; };
  add(n, () => at(a, K));
  add(m, () => at(b, Y));
  st.race(hooks);
  const snap = r.snapshotAt(15);
  const fired = Object.keys(st.hooks).length === 0;
  return { n, m, yContact, snap, fired, sawK: saw(st, K), sawY: saw(st, Y), sawYRow: saw(st, Y, true),
    evs: evs.map((x) => x[1]).concat([K, Y]) };
};
const races = [['r', 'a', 'b'], ['b', 'r', 'a'], ['a', 'b', 'r']].flatMap((order) => [false, true].flatMap((yContact) =>
  Array.from({ length: 10 }, (_, i) => i + 1).flatMap((n) => Array.from({ length: 11 - n },
    (_, j) => raceRead(order, n, n + j, yContact))))).filter((x) => x.fired);
const both = (k, y) => races.some((x) => !x.yContact && x.sawK === k && x.sawY === y);
const raceOk = races.length > 0
  && races.every((x) => x.snap.sid === 'snap' && x.snap.seq === 'V:0 s:5 s:14 q:15' && x.snap.at === 15
    && monitorSeq(x.evs, 15, x.snap.at) === x.snap.seq && x.snap.eligible === !x.yContact)
  && both(false, true) && both(true, true) && both(true, false) && both(false, false)
  // the read's first look at B's row could lack the contact: the contact row still ended eligibility
  && races.some((x) => x.yContact && !x.sawYRow) && races.some((x) => x.yContact && x.sawYRow)
  && races[0].snap.static.start_unix === Math.floor(T0 / 1000) && races[0].snap.static.site === 'main';
// the millisecond the read began: its codes are left out by both, the one captured before the read (n = 0) and the
// one captured after it (n = 1); the code of the millisecond before is in both
const tie = G.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: () => T0 + 15010 });
const tieEvs = [onSite('$pageview', T0), onSite('search_submitted', T0 + 14000), onSite('search_submitted', T0 + 15009),
  onSite('quote_form_opened', T0 + 15010, 0)];
tieEvs.forEach((e) => feed(tie, { visit_key: 'tie' }, e, 'tab-a'));
const tieSnap = tie.snapshotAt(15);
tieEvs.push(onSite('quote_window_opened', T0 + 15010, 1));   // after the read, the same millisecond
feed(tie, { visit_key: 'tie' }, tieEvs[4], 'tab-a');
const msTieOk = tieSnap.seq === 'V:0 s:14 s:15' && tieSnap.at === 15.01 && monitorSeq(tieEvs, 15, tieSnap.at) === tieSnap.seq
  && tie.sequenceAt(15) === 'V:0 s:14 s:15 q:15 w:15';
// a contact the read holds ends eligibility, even one made since t (15.06 s, rounding to 15.1) that seq leaves out,
// where eligibleAt(t) would still say eligible
const contact = G.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: () => T0 + 15100 });
[onSite('$pageview', T0), onSite('quote_form_submitted', T0 + 15060)].forEach((e) => feed(contact, { visit_key: 'c' }, e, 'tab-a'));
const contactSnap = contact.snapshotAt(15);
const snapshotOk = raceOk && msTieOk
  && contactSnap.eligible === false && contactSnap.seq === 'V:0' && G.eligibleAt(contact.tokens(), 15) === true
  && G.createGen3Tracker(null, vocab, { storage: memoryStorage() }).snapshotAt(15) === null;
console.log(`snapshot and monitor: two codes other tabs captured during the read (${races.length} interleavings, `
  + `seen or not, a contact among them), and the millisecond the read began ${snapshotOk}`);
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
  if (t.visitStatic() === null) continue;   // no start: already a failure above
  if (sameInput(t.visitStatic(), t.tokens()) && JSON.stringify(t.scoringStatic()) === JSON.stringify(G.scoringStatic(t.visitStatic(), vocab))
    && onlyModelFields(t.scoringStatic()) && 'timezone' in t.visitStatic()) sentSame += 1;
}
const base = G.entryFromUrl('https://buybusinessclass.com/', 'buybusinessclass.com');
const leaky = ['?utm_source=john%40mail.com', '?utm_source=Google&utm_campaign=jane.doe%40mail.com', '?utm_campaign=%2B37369123456',
  'business-class-flights/paris?utm_source=newsletter&x=1', 'lp/europe/mary%40mail.com', 'flight/x/john@mail.com', 'compare/kayak',
  'about/john%40mail.com', '?utm_source=%20google%20', '', '?utm_campaign=%28202%29%20555-0123',
  'lp/(202)%20555-0123?utm_source=(202)+555-0123']
  .map((q) => G.entryFromUrl('https://buybusinessclass.com/' + q, 'buybusinessclass.com'));
const leakyOk = leaky.every((e) => {
  const st = Object.assign({ start_unix: 1796585132, device: 'Mobile', os: 'iOS', browser: 'Safari', viewport_width: 390,
    timezone: 'Europe/Chisinau', country: 'MD', channel_type: 'Paid Search' }, e);
  const sent = G.scoringStatic(st, vocab);
  return sameInput(st, [['V', 0], ['q', 4.1]]) && !/@|%40|%2B373|%28202|\(202|555/i.test(JSON.stringify(sent)) && onlyModelFields(sent);
}) && G.scoringStatic(Object.assign({}, base, { utm_source: 'google' }), vocab).utm_source === 'google'
  // the area code in brackets is a phone number too; brackets around a year are not (CodeRabbit #321)
  && G.looksPersonal('(202) 555-0123') && G.looksPersonal('%28202%29%20555-0123') && G.looksPersonal('+1 (202) 555-0123')
  && !G.looksPersonal('Campaign 2026 (12)') && !G.looksPersonal('120253513391830723');
// A first URL whose source, campaign and path look like personal data (an email, a phone number with its area code in
// brackets): the tab keeps none of them, only their stand-ins, which give the features of the URL itself (the source
// missing, the campaign and path 'other', the path's group), the models' input, and what the page sends; a listed
// campaign and a click id are kept as they are (CodeRabbit #321)
const personalUrl = 'https://buybusinessclass.com/lp/jane.doe%40mail.com?utm_source=john%40mail.com'
  + '&utm_campaign=%28202%29%20555-0123&gclid=x';
const personalTab = firstUrl(personalUrl);
const keptSt = personalTab.t.visitStatic();
const rawSt = Object.assign({}, keptSt, G.entryFromUrl(personalUrl, 'buybusinessclass.com'));
const sameModelInput = (x, y, toks) => site.every((m) => {
  const a = O.toModelInput(G.featuresAt(toks, m.moment_s, x, null, vocab), m);
  const b = O.toModelInput(G.featuresAt(toks, m.moment_s, y, null, vocab), m);
  return a.length === b.length && a.every((z, i) => Object.is(z, b[i]));
});
const listedUrl = firstUrl('https://buybusinessclass.com/?utm_campaign=' + vocab.campaign_top[0] + '&msclkid=y').t;
const keptPersonalOk = !/%40|@|jane|john|%28|\(202|555/i.test(personalTab.text)
  && keptSt.utm_source === '#unlisted' && keptSt.utm_campaign === '#unlisted' && keptSt.landing_path === '/lp/#unlisted'
  && keptSt.has_gclid === 1 && keptSt.site === 'main'
  && JSON.stringify(personalTab.t.featuresAt(15)) === JSON.stringify(G.featuresAt(personalTab.t.tokens(), 15, rawSt, null, vocab))
  && Number.isNaN(personalTab.t.featuresAt(15).src) && personalTab.t.featuresAt(15).landing === '/lp/*'
  && sameModelInput(rawSt, keptSt, personalTab.t.tokens())
  && JSON.stringify(personalTab.t.scoringStatic()) === JSON.stringify(G.scoringStatic(rawSt, vocab))
  && listedUrl.visitStatic().utm_campaign === vocab.campaign_top[0] && listedUrl.scoringStatic().utm_campaign === vocab.campaign_top[0]
  && listedUrl.visitStatic().has_msclkid === 1;
// An email address the cut ends in the middle of (the campaign's at 80 characters, the path's at 120): the part before
// the cut does not look like personal data alone, so the tab checks the whole value and keeps the stand-ins, never that
// part. A value as long as its cut is no level, even when a list names it, and is not sent, so the features of the
// stand-ins kept are those of the export's cut values; a value one character shorter is still a level. A long value
// with no personal data is kept cut, as the export has it (CodeRabbit #321)
const cutEmailUrl = 'https://buybusinessclass.com/lp/' + 'p'.repeat(100) + '/jane.doe%40mail.com?utm_source=google'
  + '&utm_campaign=' + 'x'.repeat(65) + 'traveler%40example.org';
const cutRaw = G.entryFromUrl(cutEmailUrl, 'buybusinessclass.com');
const cutTab = firstUrl(cutEmailUrl);
const cutKept = cutTab.t.visitStatic();
const listsCut = Object.assign({}, vocab, { landing_top: [cutRaw.landing_path, ...vocab.landing_top.slice(1)],
  campaign_top: [cutRaw.utm_campaign, 'y'.repeat(79), ...vocab.campaign_top.slice(2)] });
const cutExport = Object.assign({}, cutKept, cutRaw);   // the visit as the export has it: its values cut
const longPlain = firstUrl('https://buybusinessclass.com/?utm_campaign=' + 'y'.repeat(100)).t.visitStatic();
const level = (camp) => G.staticFeatures(Object.assign({}, cutKept, { utm_campaign: camp }), listsCut).campaign_top;
const cutOk = cutRaw.utm_campaign.length === 80 && cutRaw.landing_path.length === 120
  && !G.looksPersonal(cutRaw.utm_campaign) && !G.looksPersonal(cutRaw.landing_path)
  && !/traveler|example|jane|mail|%40/i.test(cutTab.text)
  && cutKept.utm_campaign === '#unlisted' && cutKept.landing_path === '/lp/#unlisted' && cutKept.utm_source === 'google'
  && ['landing', 'landing_top', 'campaign_top'].every((k) => G.staticFeatures(cutKept, listsCut)[k] === G.staticFeatures(cutExport, listsCut)[k])
  && G.staticFeatures(cutExport, listsCut).campaign_top === 'other' && G.staticFeatures(cutExport, listsCut).landing_top === 'other'
  && sameModelInput(cutExport, cutKept, cutTab.t.tokens())
  && G.scoringStatic(cutExport, listsCut).utm_campaign === '#unlisted' && G.scoringStatic(cutExport, listsCut).landing_path === '/lp/#unlisted'
  && longPlain.utm_campaign === 'y'.repeat(80) && level('y'.repeat(80)) === 'other' && level('y'.repeat(79)) === 'y'.repeat(79)
  && G.scoringStatic(longPlain, Object.assign({}, listsCut, { campaign_top: ['y'.repeat(80)] })).utm_campaign === '#unlisted';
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
// a vocabulary that lists values that look like personal data (as one counted before build_vocab.py left them out
// could): the page sends none of them, and the models' input is the one the visit's own fields give, where such a value
// is no level either; a listed value that is none is sent as itself (CodeRabbit #321)
const listsPersonal = Object.assign({}, vocab, {
  landing_top: ['/lp/jane.doe%40mail.com', ...vocab.landing_top.slice(1)],
  campaign_top: ['traveler%40example.org', 'spring-sale', ...vocab.campaign_top.slice(2)],
  site_sources: [...(vocab.site_sources || []), 'john%40mail.com'] });
const [withPersonal, withPlain] = ['lp/jane.doe%40mail.com?utm_source=john%40mail.com&utm_campaign=traveler%40example.org',
  'lp/europe?utm_campaign=spring-sale&utm_source=google']
  .map((q) => Object.assign({ start_unix: 1796585132 }, G.entryFromUrl('https://buybusinessclass.com/' + q, 'buybusinessclass.com')));
const sameInputWith = (voc, st, toks) => site.every((m) => {
  const a = O.toModelInput(G.featuresAt(toks, m.moment_s, st, null, voc), m);
  const b = O.toModelInput(G.featuresAt(toks, m.moment_s, G.scoringStatic(st, voc), null, voc), m);
  return a.length === b.length && a.every((x, i) => Object.is(x, b[i]));
});
const personalFeatures = G.staticFeatures(withPersonal, listsPersonal);
const listedPersonalOk = !/@|%40/i.test(JSON.stringify(G.scoringStatic(withPersonal, listsPersonal)))
  && Number.isNaN(personalFeatures.src) && personalFeatures.landing_top === 'other' && personalFeatures.campaign_top === 'other'
  && sameInputWith(listsPersonal, withPersonal, [['V', 0], ['q', 4.1]])
  && G.scoringStatic(withPlain, listsPersonal).utm_campaign === 'spring-sale'
  && G.scoringStatic(withPlain, listsPersonal).utm_source === 'google'
  && G.staticFeatures(withPlain, listsPersonal).campaign_top === 'spring-sale';
console.log(`scoringStatic: same model input and only the models' fields on ${sentSame} of ${visits.length} visits; `
  + `links with personal data ${leakyOk}; a first URL with personal data, kept as stand-ins ${keptPersonalOk}; `
  + `personal data the cut ends in the middle of, and values as long as their cut ${cutOk}; `
  + `a vocabulary that lists the old stand-ins ${standInOk}; `
  + `a vocabulary that lists personal data ${listedPersonalOk}; site_sources and models.json vocabulary ${vocabOk}`);
if (!(sentSame === visits.length && visits.length && leakyOk && keptPersonalOk && cutOk && standInOk && listedPersonalOk
  && vocabOk)) failed = true;

// 7) The scoring service's copies load in Node as these do, under the package.json of their folder: as ES modules (a
// package of "type": "module") they would set no module.exports and give nothing to require (CodeRabbit #321)
const apiOf = (file) => { try { return Object.keys(require(file)).sort().join(); } catch (e) { return 'fails: ' + e.message; } };
const copiesOk = apiOf(path.join(__dirname, '..', 'scoring', 'gen3_tracker.js')) === Object.keys(G).sort().join()
  && apiOf(path.join(__dirname, '..', 'scoring', 'gen3_onnx.js')) === Object.keys(O).sort().join() && Object.keys(O).length > 0;
console.log(`the scoring service's copies of the tracker and gen3_onnx.js load in Node ${copiesOk}`);
if (!copiesOk) failed = true;

process.exitCode = failed ? 1 : 0;   // not process.exit(): the lines above reach a pipe whole
