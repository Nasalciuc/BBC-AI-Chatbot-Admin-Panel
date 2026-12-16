// Check the browser code against the Python reference and the browser-clock export.
// Usage: node tests/test_js_vs_python.js <fixtures dir> <frozen_vocab.json>
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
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
// The visits of the fixture, a list: anything else ({}, say) is reported as none and replayed as none, so the checks
// after the replay still run; the loop below threw on {} before (visitsIn, checked at the end) (CodeRabbit #321)
const visitsIn = (read) => (Array.isArray(read) ? read : []);
const visits = visitsIn(JSON.parse(fs.readFileSync(path.join(dir, 'parity_browser_clock.json'), 'utf8')));
if (!visits.length) { failed = true; console.log('no visits in parity_browser_clock.json: nothing compared'); }
let seqExport = 0; let seqPython = 0; let startSame = 0; let staticSame = 0; let tabsSame = 0; let copiedVisits = 0;
// The first-event fields a visit of the files of 4-7 Dec has no events' own values of: tests/parity_data.py copies the
// export's into every event, so read back from them they are the export's, and are not compared, as
// tests/test_browser_clock_parity.py COPIED leaves them out; the others come from the events and the entry URL
// (CodeRabbit #321)
const COPIED = ['device', 'os', 'browser', 'viewport_width'];
// the fields of a visit's static part that differ from the export's, as the export file writes them (a missing
// viewport as '', tests/parity_data.py) (CodeRabbit #321), the copied ones left out
const staticDiff = (st, v) => FIELDS.filter((f) => !(v.copied && COPIED.includes(f)))
  .filter((f) => (st[f] === null ? '' : String(st[f])) !== v.expected[f]);
// whether every tab's sequence and first-event fields are those of the one tab (`seq`, `st`)
const sameAsOne = (seqs, fields, seq, st) => seqs.every((x) => x === seq)
  && fields.length === seqs.length && fields.every((x) => x === JSON.stringify(st));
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
  const bad = staticDiff(st, v);
  copiedVisits += v.copied ? 1 : 0;
  if (bad.length === 0) staticSame += 1;
  else { failed = true; console.log('first-event fields differ', v.visit_key, bad.map((f) => [f, st[f], v.expected[f]])); }
  // the same events spread over three tabs that share storage, in time order
  const storage = memoryStorage();
  const tabs = ['tab-a', 'tab-b', 'tab-c'].map(() => G.createGen3Tracker(null, vocab, { storage }));
  v.events.forEach((e, i) => feed(tabs[Math.floor(i / 3) % 3], v, e, ['tab-a', 'tab-b', 'tab-c'][Math.floor(i / 3) % 3]));
  const merged = tabs.map((t) => t.sequence());
  // ... each tab's sequence and first-event fields: the fields of tab C alone were compared, and a tab whose fields
  // were stale passed (CodeRabbit #321, round 45)
  const fields = tabs.map((t) => JSON.stringify(t.visitStatic()));
  if (sameAsOne(merged, fields, seq, st)) tabsSame += 1;
  else { failed = true; console.log('three tabs differ from one', v.visit_key, merged, fields); }
}
console.log(`browser clock, ${visits.length} visits: sequence = export ${seqExport}, = Python (exact string) ${seqPython}, `
  + `visit start ${startSame}, first-event fields ${staticSame}, three tabs = one tab ${tabsSame}; of these, `
  + `${COPIED.join(', ')} came from the events in ${visits.length - copiedVisits} visits and were copied from the export `
  + `in ${copiedVisits}, where they are not compared`);
// ... the copied fields left out only where copied: a visit with its events' own fields compares them all (CodeRabbit
// #321)
const someStatic = { site: 'main', start_unix: 1, device: 'Desktop', os: 'Mac OS X', browser: 'Chrome', viewport_width: 1920,
  utm_source: '', utm_campaign: '', has_gclid: 0, has_msclkid: 0, landing_path: '/' };
const itsExport = Object.fromEntries(FIELDS.map((f) => [f, String(someStatic[f])]));
const otherDevice = Object.assign({}, itsExport, { device: 'Mobile', viewport_width: '390' });
const copiedOk = staticDiff(someStatic, { copied: false, expected: itsExport }).length === 0
  && JSON.stringify(staticDiff(someStatic, { copied: false, expected: otherDevice })) === '["device","viewport_width"]'
  && staticDiff(someStatic, { copied: true, expected: otherDevice }).length === 0
  && JSON.stringify(staticDiff(someStatic, { copied: true, expected: Object.assign({}, otherDevice, { landing_path: '/x' }) }))
    === '["landing_path"]';
console.log(`the copied first-event fields left out of the comparison only where copied: ${copiedOk}`);
if (!copiedOk) failed = true;
// ... and the three tabs agree with one tab only where each tab's fields do: tab B's stale while C's agree is caught
// (CodeRabbit #321, round 45). Control: all three agreeing pass
const oneFields = JSON.stringify(someStatic);
const staleB = JSON.stringify(Object.assign({}, someStatic, { landing_path: '/old' }));
const tabsCheckedOk = sameAsOne(['s', 's', 's'], [oneFields, oneFields, oneFields], 's', someStatic)
  && !sameAsOne(['s', 's', 's'], [oneFields, staleB, oneFields], 's', someStatic)
  && !sameAsOne(['s', 's', 's'], [oneFields, oneFields], 's', someStatic)
  && !sameAsOne(['s', 'x', 's'], [oneFields, oneFields, oneFields], 's', someStatic);
console.log(`three tabs agree with one only where each tab's sequence and first-event fields do: ${tabsCheckedOk}`);
if (!tabsCheckedOk) failed = true;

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
// ... and the negative ties as gen3_features.offset_seconds gives them, to the even tenth: -50 ms is 0, -150 ms -0.2
// (CodeRabbit #321, round 47: JavaScript's -1 % 2 is -1, and -50 ms gave -0.1). Controls: -49 and -51 ms
for (let n = 1; n <= 1000; n++) if (G.offsetSeconds(-n * 100 + 50) !== ((n - 1) % 2 === 0 ? -(n - 1) : -n) / 10 + 0) {
  tieOk = false;
}
if (!(Object.is(G.offsetSeconds(-50) + 0, 0) && G.offsetSeconds(-150) === -0.2 && G.offsetSeconds(-49) === 0
  && G.offsetSeconds(-51) === -0.1)) tieOk = false;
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
// ... and the paths ClickHouse's path() gives by its source (src/Functions/URL/path.h, ExtractPath<false>), for URLs the
// answers above do not cover: after 'scheme://' the next '/' wherever it is, in a query or a fragment too, and with no
// '//' the first '/' (CodeRabbit #321; tests/test_encode_event.py has the same cases)
const pathsBySource = [['https://a.com?next=/lp/europe', '/lp/europe'], ['https://a.com#/lp/europe?x=1', '/lp/europe'],
  ['https://a.com?next=x', ''], ['a.com/p?q=1', '/p'], ['/p', '/p'], ['x/', '/'], ['https:/a.com/p', '/a.com/p'],
  ['//a.com/q?x', '/q'], ['a//b/c?m', '/c'], ['', ''], ['not a url', ''], ['https://a.com/lp/europe?next=/x', '/lp/europe']];
const urlOk = urlCases.every(([kind, url, want]) => (kind === 'p' ? G.extractURLParameter(url, 'utm_source') : G.urlPath(url)) === want)
  && pathsBySource.every(([url, want]) => G.urlPath(url) === want);
console.log(`URL functions as HogQL: ${urlOk}`);
if (!urlOk) failed = true;

// 5) the live tracker at its edges, on made-up visits (tests/test_encode_event.py checks the same in Python)
const fieldOk = ['constructor', 'toString', '__proto__', 'hasOwnProperty'].every((f) => G.encodeEvent('quote_field_focus', { field: f }) === 'Fx')
  && G.encodeEvent('quote_field_focus', { field: 'email' }) === 'Fe'
  // a trigger that does not begin with a letter or digit of ASCII gives P alone, as an empty one, the code always one
  // the service's token pattern takes; "P " broke the sequence (CodeRabbit #321, round 46; test_encode_event.py: the
  // same cases). Controls: a capital, a digit and a Boolean keep theirs, no trigger gives no code
  && [[' kayak', 'P'], ['   ', 'P'], ['\tads', 'P'], ['-x', 'P'], ['_x', 'P'], ['\u00e9a', 'P'], ['\u{1F600}', 'P'],
    ['\u0661', 'P'], ['', 'P'], ['kayak', 'Pk'], ['Kayak', 'PK'], ['5x', 'P5'], [true, 'Pt'], ['k ', 'Pk']]
    .every(([trigger, want]) => G.encodeEvent('proactive_shown', { trigger }) === want
      && /^[A-Za-z0-9]{1,8}$/.test(want))
  && G.encodeEvent('proactive_shown', {}) === '' && G.encodeEvent('proactive_shown', { trigger: null }) === '';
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
// ... and one event given by both cases of its id is one code, ids in capitals ordered as the same ids in small
// letters, as gen3_features.tokens_from_events reads them; before, a direct call gave two codes (CodeRabbit #321)
const mixedCase = G.tokensFromEvents([[uu(1050, 0xb).toUpperCase(), 'K'], [uu(1050, 0xa), 'V'], [uu(1050, 0xb), 'K'],
  [uu(2349).toUpperCase(), 'q']], 1000);
// ... and two codes given for one uuid, by two tabs' rows that disagree, give one whatever their order: a contact over
// any other, else the code that sorts first (CodeRabbit #321, round 46: the first given was kept, and the storage's
// order chose the sequence; test_encode_event.py: the same cases)
const bothOrders = (rows) => [JSON.stringify(G.tokensFromEvents(rows, 1000)),
  JSON.stringify(G.tokensFromEvents(rows.slice().reverse(), 1000))];
const conflictOk = bothOrders([[uu(1050), 's'], [uu(1050), 'q']]).every((x) => x === '[["q",0]]')
  && bothOrders([[uu(1050), 's'], [uu(1050), 'D']]).every((x) => x === '[["D",0]]')
  && bothOrders([[uu(1050), 'B'], [uu(1050), 'D']]).every((x) => x === '[["D",0]]')
  && bothOrders([[uu(1050), 'U'], [uu(1050), 'D']]).every((x) => x === '[["D",0]]')
  && bothOrders([[uu(1050), 's'], [uu(1050).toUpperCase(), 's']]).every((x) => x === '[["s",0]]');
// ... and so for one tab given a uuid it holds already, with another code: the code kept of the two, a contact over any
// other, published as a contact, the visit no longer eligible; the same code again, or one that loses, changes nothing
// (CodeRabbit #321, round 47: the second delivery was skipped, its contact lost, and the visit read as eligible)
// The tab's stored row holds the uuid once, with the code kept: the one it held is taken out, not kept beside it
const sameTab = (events) => {
  const st = memoryStorage();
  const t = G.createGen3Tracker(null, vocab, { storage: st });
  [['$pageview', T0]].concat(events).forEach(([event, ms]) => feed(t, { visit_key: 'same-tab' }, { event, uuid: uu(ms),
    props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' }, 'tab-a'));
  const row = st.getItem('gen3_bc|same-tab|tab-a');
  const held = row === null ? null : JSON.parse(row).ev.filter((e) => e[0] === uu(AT1)).map((e) => e[1]).join();
  return JSON.stringify([t.sequence(), t.eligibleAt(5), held]);
};
const AT1 = T0 + 1000;
const sameTabOk = sameTab([['search_submitted', AT1], ['quote_form_submitted', AT1]]) === '["V:0 D:1",false,"D"]'
  && sameTab([['quote_form_submitted', AT1], ['search_submitted', AT1]]) === '["V:0 D:1",false,"D"]'
  && sameTab([['search_submitted', AT1], ['quote_form_opened', AT1]]) === '["V:0 q:1",true,"q"]'
  && sameTab([['quote_form_opened', AT1], ['search_submitted', AT1]]) === '["V:0 q:1",true,"q"]'
  && sameTab([['search_submitted', AT1], ['search_submitted', AT1]]) === '["V:0 s:1",true,"s"]';
if (!sameTabOk) {
  console.log('one tab given a uuid twice, with two codes:',
    sameTab([['search_submitted', AT1], ['quote_form_submitted', AT1]]),
    sameTab([['quote_form_submitted', AT1], ['search_submitted', AT1]]));
}
const dedupeOk = twice === run(made(250, -1), memoryStorage()).sequence() && twice.split(' ').length === 200
  && JSON.stringify(mixedCase) === JSON.stringify([['V', 0], ['K', 0], ['q', 1.3]]) && conflictOk && sameTabOk;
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
// every write fails: each event's write of the session's own row is counted, and the tab's row, which that row does
// not name, stays in memory unwritten
const storageOk = never.sequence() === want && never.visitStatic() !== null
  && never.diagnostics().storageErrors === small.events.length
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
// the keys of a storage's rows: those under the tracker's prefix, not the room it keeps (gen3_bc_room); and of its
// tabs' rows, each session's own rows left out: its own row (gen3_bc|<session>|!session, which names the session's
// tabs) and its contact rows (gen3_bc|<session>|!D and the like, one per contact code) (CodeRabbit #321)
const rowKeys = (st) => Array.from({ length: st.length }, (_, i) => st.key(i)).filter((k) => k.indexOf('gen3_bc|') === 0);
const isHeadKey = (k) => k.endsWith('|!session');
const isOwnKey = (k) => /\|![^|]*$/.test(k);
const tabKeys = (st) => rowKeys(st).filter((k) => !isOwnKey(k));
const headKey = (sid) => 'gen3_bc|' + sid + '|!session';
const contactKey = (sid, code) => 'gen3_bc|' + sid + '|!' + code;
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
// S1's events half a second after the older session's, as S1 begins (an hour later, with no row of S1 stored, S1 would
// lack its first events, and give no visit: FRESH_MS, round 27 below)
made(5, -1).events.forEach((e) => feed(own, { visit_key: S1 }, later(e, 500), 'tab-a'));
const olderTab = G.createGen3Tracker(null, vocab, { storage: quota2, now: LATE });
made(3, -1).events.forEach((e) => feed(olderTab, { visit_key: S0 }, e, 'tab-b'));
const fallbackOk = storedBefore === 0 && stuckBefore.sid === S1 && stuckBefore.eligible === false
  && stuckAfter.sid === S2 && stuckAfter.eligible === true && stuckAfter.seq === movedOn.snapshotAt(15).seq
  && stuck.sequence() === movedOn.sequence() && stuck.sequence().split(' ').length === 8
  && tabKeys(quota2).length === 1 && own.snapshotAt(15).sid === S1 && own.sequence() === run(made(5, -1), memoryStorage()).sequence();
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
// the rows a storage holds of a session's tabs: by their key, the one place a tab's row goes (CodeRabbit #321)
const rowsOf = (st, sid) => storedKeys(st).filter((k) => k.indexOf('gen3_bc|' + sid + '|') === 0 && !isOwnKey(k)).length;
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
  return { st, a, snap: a.snapshotAt(15), s1Keys: rowsOf(st, S1), s1Head: st.getItem(headKey(S1)) !== null };
};
const goneS1 = sessionRun(true, false, -1);
const keptS1 = sessionRun(false, false, -1);
const memS1 = sessionRun(true, true, 3);
const memOnly = sessionRun(false, true, -1);
// ... and so is the late S1 event of a tab S1's own row never named, its writes failing until S2's tab stored S2 and
// working again by then: no row of S1 is stored again, its own row neither, as goneS1's tab, named in it, stores none
// (CodeRabbit #321)
const lateUnnamed = (() => {
  const st = memoryStorage();
  let failing = true;
  const gated = { getItem: (k) => st.getItem(k), setItem: (k, x) => { if (failing) throw new Error('QuotaExceededError'); st.setItem(k, x); },
    removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: gated, now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const b = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  made(8, -1).events.forEach((e) => feed(b, { visit_key: S2 }, later(e, 3600000), 'tab-b'));
  failing = false;
  feed(a, { visit_key: S1 }, later(made(5, -1).events[2], 3600000 + 60000), 'tab-a');   // late, stamped S1
  return { snap: a.snapshotAt(15), s1Keys: rowsOf(st, S1), s1Head: st.getItem(headKey(S1)) !== null };
})();
// A tab's check for a newer session and its write are not one step: S2's tab can store S2 and remove S1 between them,
// and the S1 row then lands after S2's rows, with a later uuid. The reader goes by the ids: S2, without that row.
const raced = memoryStorage();
const onS2r = G.createGen3Tracker(null, vocab, { storage: raced, now: LATE });
made(8, -1).events.forEach((e) => feed(onS2r, { visit_key: S2 }, later(e, 3600000), 'tab-b'));
const lateRow = later(made(5, -1).events[2], 3600000 + 60000);
raced.setItem('gen3_bc|' + S1 + '|tab-a', JSON.stringify({ start: lateRow.uuid, first: {}, ev: [[lateRow.uuid, 's']] }));
const reader = G.createGen3Tracker(null, vocab, { storage: raced, now: LATE });
const racedOk = tabKeys(raced).length === 2 && reader.snapshotAt(15).sid === S2 && reader.sequence() === onS2r.sequence();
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
const s1Held = rowsOf(held, S1);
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
const plainOk = plainKeys.filter((k) => k.indexOf('gen3_bc|k2|') === 0 && !isOwnKey(k)).length === 2
  && plainKeys.filter((k) => k.indexOf('gen3_bc|k1|') === 0 && !isOwnKey(k)).length === 2
  && onK2.snapshotAt(15).sid === 'k2' && onK2.sequence().split(' ').length === 8 && scoreable(onK2, 'k2')
  && onK2bare.snapshotAt(15).sid === 'k1';
// ... and an id given by hand that holds '|' or '%' is one part of its keys, '|' and '%' written %7C and %25, and
// read back whole: its tab and a tab reading the storage alone take its visit, its sequence its own; on c3217d6 its
// rows were read as session "manual", whose own row no read found, and no visit was given (CodeRabbit #321, round
// 43). Controls: the ids with neither keep their keys as they were (k1, k2 above), and ids that differ by '|' and its
// escape, or by '%' and its, stay two sessions, each read whole
function byHand(...sids) {
  const st = memoryStorage();
  const tabs = sids.map((sid, i) => {
    const t = G.createGen3Tracker({ get_session_id: () => sid }, vocab, { storage: st, now: LATE });
    made(5 + i, -1).events.forEach((e) => feed(t, { visit_key: sid }, later(e, i * 3600000), 'tab-' + i));
    return t;
  });
  const bare = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  return { snaps: tabs.map((t) => (t.snapshotAt(15) || {}).sid),
    lengths: tabs.map((t) => t.sequence().split(' ').length),
    scoreable: tabs.map((t, i) => scoreable(t, sids[i])), bare: (bare.snapshotAt(15) || {}).sid, keys: storedKeys(st) };
}
const pipe = byHand('manual|visit');
const escapes = byHand('a|b', 'a%7Cb', '50%', '50%25');
const byHandOk = JSON.stringify(pipe.snaps) === '["manual|visit"]' && pipe.bare === 'manual|visit'
  && pipe.lengths[0] === 5 && pipe.scoreable[0]
  && pipe.keys.includes('gen3_bc|manual%7Cvisit|!session') && pipe.keys.includes('gen3_bc|manual%7Cvisit|tab-0')
  && pipe.keys.every((k) => !k.startsWith('gen3_bc|manual|'))
  && JSON.stringify(escapes.snaps) === JSON.stringify(['a|b', 'a%7Cb', '50%', '50%25'])
  && JSON.stringify(escapes.lengths) === '[5,6,7,8]' && escapes.scoreable.every((x) => x)
  && ['a%7Cb', 'a%257Cb', '50%25', '50%2525'].every((p) => escapes.keys.includes('gen3_bc|' + p + '|!session'));
// A row of an id that is not a UUIDv7, left by another script or an older tracker, does not keep the session posthog-js
// still names from giving way to a newer UUIDv7 session stored: a tab whose rows of S1 stayed in its memory reads S2
// and is not scored as S1; with no newer session stored it reads S1 (CodeRabbit #321).
function legacyBeside(withS2) {
  const st = memoryStorage();
  made(2, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: 'legacy-1' }, e, 'tab-z'));
  const a = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(st), now: LATE });
  // each session's events as it begins (FRESH_MS), after the legacy session's
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, later(e, 500), 'tab-a'));
  if (withS2) made(8, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S2 }, later(e, 3600000), 'tab-b'));
  return { sid: a.snapshotAt(15).sid, s1: scoreable(a, S1) };
}
const legacyOk = JSON.stringify(legacyBeside(true)) === JSON.stringify({ sid: S2, s1: false })
  && JSON.stringify(legacyBeside(false)) === JSON.stringify({ sid: S1, s1: true });
// A storage too full for the new session's first row beside the old session's rows. The tracker keeps a room for that
// row, 4,096 characters under a key of its own, written once a row is written while the storage has space for it: the
// new session's tab frees it and writes the new session's own row and its own row there, only then do the old rows go
// (they are of an ended session: the tab still on S1 reads S2), and the room is written again in the space they leave.
// With no room kept (the storage never had space for it), or a row bigger than the room, every old row stays as it was,
// the tab still on S1 reads and scores S1, and the new session's tab reads S2 from its memory: no old row goes before
// the new session's row is written, and none comes back from a copy (CodeRabbit #321). With no room, the new session's
// own row is not written either; with a row bigger than the room, it is, and moves no visit on. The storage follows the
// Web Storage standard, whose setItem of a key's own value returns at once, before any quota check.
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
// the space a storage's rows take, the sessions' own rows in, the room left out
const usedBy = (st) => rowKeys(st).reduce((n, k) => n + k.length + st.getItem(k).length, 0);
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
  // the old session's rows, its own row among them
  const rows = () => JSON.stringify(rowKeys(st).filter((k) => k.indexOf('gen3_bc|' + S1 + '|') === 0).sort().map((k) => [k, st.getItem(k)]));
  const before = rows();
  const roomBefore = st.getItem(ROOM_KEY) !== null;
  const b = G.createGen3Tracker(null, vocab, { storage: wrap(st), now: LATE });
  feed(b, { visit_key: S2 }, first, 'tab-b');
  const s2Row = tabKeys(st).filter((k) => k.indexOf('gen3_bc|' + S2 + '|') === 0).map((k) => st.getItem(k))[0];
  return { st, b, s1Keys: rowsOf(st, S1), s2Keys: rowsOf(st, S2), s2Head: st.getItem(headKey(S2)) !== null,
    sid: (a.snapshotAt(15) || {}).sid,   // none: no visit
    s1: scoreable(a, S1), bigger: sizes[1] > ROOM_LEN, s2Row, bSid: (b.snapshotAt(15) || {}).sid, roomBefore,
    room: st.getItem(ROOM_KEY) !== null, others: storedKeys(st).filter((k) => k.indexOf('gen3_bc') !== 0).length,
    same: rows() === before, aErrors: a.diagnostics().storageErrors };
}
const roomy = rotateWhenFull(s2First, (s1) => s1 + ROOM_LEN);   // the room beside the old rows: the new row fits only there
const tight = rotateWhenFull(s2First, (s1) => s1);              // no space for the room, nor for the new row beside the old
const huge = rotateWhenFull(s2Huge, (s1) => s1 + ROOM_LEN);     // the room kept, the new row bigger than it
// ... and space for the new session's own row, its mark (BORN) and the claim of that row (CLAIM) beside the old rows
// as well: only its tab's row needs the room, which that row's own write frees. The claim's space counts since round
// 33: without it, the claim's write freed the room, and the row's own freeing of it went untested (CodeRabbit #321)
const s2HeadLen = (() => {
  const st = memoryStorage();
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S2 }, s2First, 'tab-b');
  return [headKey(S2), 'gen3_bc|' + S2 + '|!born', 'gen3_bc|' + S2 + '|!claim']
    .reduce((n, k) => n + k.length + st.getItem(k).length, 0);
})();
const roomRow = rotateWhenFull(s2First, (s1) => s1 + ROOM_LEN + s2HeadLen);
// ... and space beside the old rows for the claim alone, or for the claim and the mark: the mark's own write, or the
// session's own row's, frees the room then. Since round 34 the claim is written first (CLAIM), and its write freed the
// room in every case above, so neither of the other two writes' own freeing of it was tested: without it, the
// session's own row was not written at all
const s2Part = (names) => {
  const st = memoryStorage();
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S2 }, s2First, 'tab-b');
  return names.map((n) => 'gen3_bc|' + S2 + '|' + n).reduce((n, k) => n + k.length + st.getItem(k).length, 0);
};
const roomMark = rotateWhenFull(s2First, (s1) => s1 + ROOM_LEN + s2Part(['!claim']));
const roomHead = rotateWhenFull(s2First, (s1) => s1 + ROOM_LEN + s2Part(['!claim', '!born']));
const quotaOk = roomy.roomBefore && roomy.s1Keys === 0 && roomy.s2Keys === 1 && roomy.s2Head && roomy.sid === S2
  && [roomMark, roomHead].every((r) => r.roomBefore && r.s1Keys === 0 && r.s2Keys === 1 && r.s2Head && r.sid === S2
    && !r.s1 && r.room && r.others === 0)
  && !roomy.s1 && JSON.parse(roomy.s2Row).ev.length === 1 && roomy.room && roomy.others === 0
  && !tight.roomBefore && tight.same && tight.s1Keys === 1 && tight.s2Keys === 0 && !tight.s2Head && tight.sid === S1
  && tight.s1 && tight.bSid === S2 && tight.aErrors === 0   // a room that does not fit is no failed write of a row
  && huge.roomBefore && huge.bigger && huge.same && huge.s1Keys === 1 && huge.s2Keys === 0 && huge.s2Head
  && huge.sid === S1 && huge.s1 && huge.bSid === S2 && huge.others === 0
  && roomRow.roomBefore && roomRow.s1Keys === 0 && roomRow.s2Keys === 1 && roomRow.s2Head && roomRow.sid === S2
  && !roomRow.s1 && roomRow.room && roomRow.others === 0;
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
const thiefOk = robbed.roomBefore && robbed.same && robbed.s1Keys === 1 && robbed.s2Keys === 0 && !robbed.s2Head
  && robbed.others === 1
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
// ... the new visit whole once it is seen, its sequence the one its pageview alone gives, read from a storage that
// holds it alone: S2 read with S1's sequence passed (CodeRabbit #321, round 52)
const s2AloneSeq = sum(G.createGen3Tracker({ get_session_id: () => S2 }, vocab, { storage: s2Alone, now: LATE })
  .snapshotAt(15));
const readersOk = wholeS1 !== null && wholeS1.sid === S1 && wholeS1.eligible === false && looks.length > 2
  && s2AloneSeq !== null && s2AloneSeq.sid === S2 && s2AloneSeq.seq !== wholeS1.seq
  && firstS2 > 0 && looks.slice(0, firstS2).every((x) => JSON.stringify(x) === JSON.stringify(wholeS1))
  && looks.slice(firstS2).every((x) => x !== null && x.sid === S2 && x.eligible && x.seq === s2AloneSeq.seq)
  && rowsOf(duringSt, S1) === 0 && rowsOf(duringSt, S2) === 1 && duringSt.getItem(ROOM_KEY) !== null;
// The reviewer's case, the contact written at each point of the new session's attempt: tab A, still on S1, captures its
// contact (a sent form) inside each storage call of the new session's tab, in a storage with space for that contact but
// not for the new session's row beside the old ones and the room. When the new row is bigger than the room, no row of
// S1 goes: from the contact on, and at the end, a reader in a third tab reads S1 with its contact, never without it,
// and A's row and S1's contact row hold the contact; or, when the new session's tab has just taken the space A's
// contact row needed, A's row holds it, S1's own row is removed, and the reader reads no visit (CodeRabbit #321). When
// the new row fits in the room, the reader reads S1 with its contact, or no visit, until the new row is written, and
// S2 from then on, at the end too, and A's row is gone (a row A wrote during the attempt can stay, of the ended
// session, which no read takes). When A's write right after the room is freed writes the room again, as any tab does
// once its row is written, the new row does not fit, and S1 stays whole, with its contact, until the new session's tab
// writes again (CodeRabbit #321)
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
  const s1Contact = st.getItem(contactKey(S1, 'D'));
  return { calls, sent, seen, end: sum(reader.snapshotAt(15)), s1: rowsOf(st, S1), s2: rowsOf(st, S2),
    aContact: aRow !== null && aRow.indexOf(contactA.uuid) >= 0, aGone: aRow === null,
    contactRow: s1Contact !== null && s1Contact.indexOf(contactA.uuid) >= 0, s1Head: st.getItem(headKey(S1)) !== null };
}
const callsOf = (first) => contactDuring(first, 0).calls;
const during = (first) => Array.from({ length: callsOf(first) }, (_, i) => contactDuring(first, i + 1));
const failedRuns = during(s2Huge);
const fittedRuns = during(s2First);
// S2's sequence as its pageview alone gives it, read from a storage that holds it alone
const S2_SEQ = (() => {
  const st = memoryStorage();
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S2 }, s2First, 'tab-b');
  const x = G.createGen3Tracker({ get_session_id: () => S2 }, vocab, { storage: st, now: LATE }).snapshotAt(15);
  return x === null ? null : x.seq;
})();
const isS1WithContact = (x) => x !== null && x.sid === S1 && x.eligible === false && x.seq.indexOf('D:6') >= 0;
// S1 with its contact, or no visit: never S1 without its contact
const withOrNone = (x) => x === null || isS1WithContact(x);
// A's contact in its row, and in S1's contact row or, when that could not be written, with S1's own row gone
const contactHeld = (r) => r.aContact && (r.contactRow ? r.s1Head : !r.s1Head);
const contactKeptOk = failedRuns.length > 3 && fittedRuns.length > 3
  && failedRuns.every((r) => r.sent && r.seen.every(withOrNone) && withOrNone(r.end) && r.s2 === 0
    && r.s1 === 1 && contactHeld(r) && (r.end === null) === !r.contactRow)
  && fittedRuns.every((r) => {
    // S2 read with S2's own verdict, eligible, at each read from the switch on and at the end: S1's contact, A's
    // capture, never vetoes the new session (CodeRabbit #321)
    // ... and with the sequence S2's own pageview gives, alone: one with an old sequence passed (CodeRabbit #321, round
    // 47)
    const isS2 = (x) => x !== null && x.sid === S2 && x.eligible === true && x.seq === S2_SEQ;
    const to = r.seen.findIndex((x) => x !== null && x.sid === S2);
    const written = isS2(r.end) && r.aGone && r.s2 === 1;
    const kept = withOrNone(r.end) && r.s2 === 0 && r.s1 === 1 && contactHeld(r) && (r.end === null) === !r.contactRow;
    return r.sent && (written || kept) && r.seen.slice(0, to < 0 ? r.seen.length : to).every(withOrNone)
      && (to < 0 || r.seen.slice(to).every(isS2));
  })
  && fittedRuns.filter((r) => r.s2 === 1).length >= fittedRuns.length - 1 && fittedRuns.some((r) => r.seen.some(isS1WithContact))
  && S2_SEQ === 'V:0'
  && failedRuns.some((r) => r.contactRow && isS1WithContact(r.end)) && failedRuns.some((r) => !r.contactRow);
// Tab A's S1 row is stored, then a write of A's fails and A keeps its S1 row in memory; tab B starts S2 in a storage too
// full for both rows and writes its row in the room. B writes only its own key, so A's memory copy can hide nothing: A
// reads S2 and is not scored as S1 (CodeRabbit #321)
function failsAfter(inner, n) {   // a tab's view of the storage whose writes of its rows fail from the (n+1)-th on (its quota)
  let writes = 0;
  return { getItem: (k) => inner.getItem(k), removeItem: (k) => inner.removeItem(k), key: (i) => inner.key(i),
    get length() { return inner.length; },
    setItem: (k, x) => {
      if (k.indexOf('gen3_bc|') === 0 && !isOwnKey(k)) { writes += 1; if (writes > n) throw new Error('QuotaExceededError'); }
      inner.setItem(k, x);
    } };
}
const keptBefore = memoryStorage();
made(3, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: keptBefore, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
const memSt = quotaStorage(usedBy(keptBefore) + ROOM_LEN);
const memA = G.createGen3Tracker(namingS1, vocab, { storage: failsAfter(memSt, 3), now: LATE });
made(5, 4).events.forEach((e) => feed(memA, { visit_key: S1 }, e, 'tab-a'));   // the last two writes fail: in memory
// A's contact, last, fits neither its row nor A's key: S1's own row takes the value that is no row, in place, and no
// read of S1 gives a visit, A's own neither (CodeRabbit #321)
const memHeld = { stored: rowsOf(memSt, S1), seq: memA.sequence(), snap: memA.snapshotAt(15),
  head: memSt.getItem(headKey(S1)) };
const memB = G.createGen3Tracker(null, vocab, { storage: memSt, now: LATE });
feed(memB, { visit_key: S2 }, s2First, 'tab-b');
const memOk = memHeld.stored === 1 && memHeld.snap === null && memHeld.head === '0' && memHeld.seq === ''
  && tabKeys(memSt).join() === 'gen3_bc|' + S2 + '|tab-b' && JSON.parse(memSt.getItem('gen3_bc|' + S2 + '|tab-b')).ev.length === 1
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
// ... and a storage that holds exactly the stored S2 row, S2's own row and the late S1 row: the grown row fits once the
// S1 row is gone, and written again it holds every code, for the other tabs too (CodeRabbit #321)
const lateS1Stored = JSON.stringify({ start: lateS1Row.uuid, first: {}, ev: [[lateS1Row.uuid, 's']] });
const twoRows = [['gen3_bc|' + S2 + '|tab-b', s2Stored], [headKey(S2), grown.getItem(headKey(S2))],
  ['gen3_bc|' + S1 + '|tab-a', lateS1Stored]];
const fitsSt = quotaStorage(twoRows.reduce((n, [k, x]) => n + k.length + x.length, 0));
twoRows.forEach(([k, x]) => fitsSt.setItem(k, x));
feed(G.createGen3Tracker(null, vocab, { storage: fitsSt, now: LATE }), { visit_key: S2 }, later(made(8, -1).events[3], 3600000), 'tab-b');
const grownFitsOk = rowsOf(fitsSt, S1) === 0 && rowsOf(fitsSt, S2) === 1
  && G.createGen3Tracker(null, vocab, { storage: fitsSt, now: LATE }).sequence() === 'V:0 s:1 s:2 s:3';
// A read that another tab's rotation runs through. The reader lists the keys and reads the rows one storage call at a
// time; between any two of those calls, in one burst or two, the new session's tab names itself in S2's own row,
// stores S2 (in full, or an empty row first and in full after) and removes S1's rows as the tracker does (retire): S1's
// own row first, then its contact row, then its two rows (C's with the contact, A's with the pageview) in either order,
// with the storage listing its keys oldest or newest first. The snapshot is the old visit whole, with its contact, the
// new one, or none: never the old one without its contact or without a row it had (CodeRabbit #321)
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
const s2Head = s2Alone.getItem(headKey(S2));
const [K2, KA, KC] = [S2 + '|tab-b', S1 + '|tab-a', S1 + '|tab-c'].map((x) => 'gen3_bc|' + x);
const KS1S = headKey(S1);
const KD1 = contactKey(S1, 'D');
const earlyKey = (sid, tab) => 'gen3_bc|' + sid + '|!early:' + tab;   // a tab's early row (publishContact)
const READ_AT = T0 + 3600000 + 15100;   // after S2's first event: either visit can be read
// the storage calls of one read left alone, and one more: the changes come at each of them, and after the read
const LAST_CALL = (() => {
  const st = hookedStorage(false);
  twoS1(st);
  st.calls = 0;
  G.createGen3Tracker(namingS1, vocab, { storage: st, now: () => READ_AT }).snapshotAt(15);
  return st.calls + 1;
})();
const tornRuns = [];
[false, true].forEach((newestFirst) => [[KS1S, KD1, KC, KA], [KS1S, KD1, KA, KC]].forEach((drops) => [false, true].forEach((small) => {
  const steps = [(m) => m.set(headKey(S2), s2Head), (m) => m.set(K2, small ? EMPTY_ROW : s2Full),
    ...drops.map((k) => (m) => m.delete(k)), ...(small ? [(m) => m.set(K2, s2Full)] : [])];
  for (let cut = 1; cut <= steps.length; cut += 1) {
    for (let p = 1; p <= LAST_CALL; p += 1) {
      for (let q = p; q <= (cut < steps.length ? LAST_CALL : p); q += 1) {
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
// the new visit as a read gives it once S2 is written whole and S1's rows are gone: what every snapshot of S2 the torn
// reads give must be, never one of S2's empty first row (CodeRabbit #321)
const wholeS2 = sum(G.createGen3Tracker(namingS1, vocab, { storage: s2Alone, now: () => READ_AT }).snapshotAt(15));
const tornOk = tornRuns.length > 0 && wholeS2 !== null && wholeS2.sid === S2 && wholeS2.eligible && wholeS2.seq === 'V:0'
  && tornRuns.every((r) => r.snap === null || JSON.stringify(r.snap) === JSON.stringify(r.snap.sid === S2 ? wholeS2 : wholeS1))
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
// the session's own row, which names both tabs, and C's contact row
const s1Rows = (() => { const st = memoryStorage(); twoS1(st); return [KA, KC].map((k) => [k, st.getItem(k)]); })();
const s1Head = (() => { const st = memoryStorage(); twoS1(st); return [KS1S, st.getItem(KS1S)]; })();
const s1Contact = (() => { const st = memoryStorage(); twoS1(st); return [KD1, st.getItem(KD1)]; })();
// C's row cannot be read: getItem throws for it, what it holds does not decode, or it decodes to no row: not an object,
// a code that is no [uuid, code] pair (null, a number), a first-event field that is no [uuid, value] pair, a start that
// is no uuid, or a code, start, lost code or field whose id is no UUIDv7 in lower case, whose time cannot be read (a
// code so would be left out of the visit as if it came before the start), or tabs that are no window ids. The read is
// not whole, so there is no snapshot, never the visit without its contact, and no error; read as it is, the visit has
// its contact and is not eligible. A tab that captures an event beside such a row, of its session or of a newer one
// (which weighs the old rows' latest uuid), stores it, and throws nothing (CodeRabbit #321)
const BROKEN = { garbled: '{"start":', 'no row': '[]', 'null code': '{"start":null,"first":{},"ev":[null]}',
  'number code': JSON.stringify({ start: null, first: {}, ev: [[uu(T0 + 3000, 5), 5]] }),
  'bad field': '{"start":null,"first":{"$os":"Linux"},"ev":[]}', 'bad start': '{"start":5,"first":{},"ev":[]}',
  'code id no uuid': JSON.stringify({ start: null, first: {}, ev: [['not-a-uuid', 'D']] }),
  'code id in upper case': JSON.stringify({ start: null, first: {}, ev: [[uu(T0 + 3000, 5).toUpperCase(), 'D']] }),
  // an id whose time reads but which is no UUIDv7 as a whole (CodeRabbit #321)
  'code id no hex after its time': JSON.stringify({ start: null, first: {},
    ev: [[uu(T0 + 3000, 5).slice(0, 24) + 'zzzzzzzzzzzz', 'D']] }),
  'start id no uuid': JSON.stringify({ start: 'not-a-uuid', first: {}, ev: [] }),
  'lost id no uuid': JSON.stringify({ start: null, first: {}, ev: [], lost: 'not-a-uuid' }),
  'field id no uuid': JSON.stringify({ start: null, first: { $os: ['not-a-uuid', 'Linux'] }, ev: [] }),
  'tabs no ids': JSON.stringify({ start: null, first: {}, ev: [], tabs: [5] }),
  // an entry field whose values are not those keptEntry() gives, in the row with the earliest start: its static fields
  // would reach scoringStatic(), which a path or a source that is no text stops (CodeRabbit #321)
  'entry path a number': JSON.stringify({ start: uu(T0 - 500), first: { entry: [uu(T0 - 500), { landing_path: 42 }] }, ev: [] }),
  'entry source a list': JSON.stringify({ start: uu(T0 - 500), first: { entry: [uu(T0 - 500), { utm_source: ['x'] }] }, ev: [] }),
  'entry click flag 2': JSON.stringify({ start: uu(T0 - 500), first: { entry: [uu(T0 - 500), { has_gclid: 2 }] }, ev: [] }),
  'entry no object': JSON.stringify({ start: uu(T0 - 500), first: { entry: [uu(T0 - 500), 'https://x/'] }, ev: [] }),
  'entry field unknown': JSON.stringify({ start: uu(T0 - 500), first: { entry: [uu(T0 - 500), { utm_term: 'x' }] }, ev: [] }) };
function brokenRow(how) {
  const st = memoryStorage();
  s1Rows.concat([s1Head, s1Contact]).forEach(([k, x]) => st.setItem(k, x));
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
// ... and a row that cannot be read beside the visit's rows, of a tab S1's own row does not name, or of a newer
// session: the read is not whole either, so no snapshot, rather than the visit without that row, or the older session
// chosen beside the newer one (CodeRabbit #321)
const besideRows = (key) => {
  const st = memoryStorage();
  s1Rows.concat([s1Head, s1Contact, [key, '{"start":']]).forEach(([k, x]) => st.setItem(k, x));
  return sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15));
};
// an id is a UUIDv7 as a whole, five groups of hex digits with the version 7, not only one whose time reads: no hex
// after the time, a group of another length, other separators, a space; in capitals it reads (gen3_features.py
// uuid_ms: the same, tests/test_encode_event.py) (CodeRabbit #321)
const uuidShapeOk = G.uuidMs(uu(T0)) === T0 && G.uuidMs(uu(T0).toUpperCase()) === T0
  && ['00000000-0000-7000-8000-zzzzzzzzzzzz', uu(T0).slice(0, 24) + 'zzzzzzzzzzzz', '0000000g' + uu(T0).slice(8),
    uu(T0).replace(/-/g, '_'), uu(T0).slice(0, 35), uu(T0) + '0', ' ' + uu(T0).slice(1)].every((x) => G.uuidMs(x) === null);
const unreadableOk = uuidShapeOk
  && ['throws', ...Object.keys(BROKEN)].every((how) => brokenSnap(how) === null && besideBroken(how))
  && JSON.stringify(brokenSnap('none')) === JSON.stringify(wholeS1) && wholeS1.eligible === false
  && besideRows('gen3_bc|' + S1 + '|tab-d') === null && besideRows('gen3_bc|' + S2 + '|tab-b') === null;
// S1's own row cannot be decoded, or is no session's row: not an object, tabs that are no list of window ids (a number,
// a session's own row's name) or none at all, a contact whose id is no UUIDv7. No visit, never one made from the rows
// the listing gave alone. A tab that captures an event beside it does not write it again: a row an older tracker wrote
// keeps contacts among its codes (ev), which a first row written over it, its codes empty, would lose, and the visit
// read then would be eligible past such a contact. The value stays, and the session gives no visit, before the other
// tabs' next events and after them; on 4f6c718 the next event wrote it over, and the visit read again (CodeRabbit #321)
const BROKEN_HEAD = { garbled: '{"tabs":', 'no row': '[]',
  'tabs no list': JSON.stringify({ start: null, first: {}, ev: [], tabs: 'tab-a' }),
  'tabs no ids': JSON.stringify({ start: null, first: {}, ev: [], tabs: ['tab-a', 5] }),
  'tabs that are own rows': JSON.stringify({ start: null, first: {}, ev: [], tabs: ['tab-a', '!D'] }),
  'no tabs': JSON.stringify({ start: null, first: {}, ev: [] }),
  'contact id no uuid': JSON.stringify({ start: null, first: {}, ev: [['not-a-uuid', 'D']], tabs: ['tab-c', 'tab-a'] }) };
const keptBrokenOk = Object.keys(BROKEN_HEAD).every((how) => {
  const st = memoryStorage();
  s1Rows.concat([s1Contact]).forEach(([k, x]) => st.setItem(k, x));
  st.setItem(KS1S, BROKEN_HEAD[how]);
  const snap = () => sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15));
  const at = (e, tab) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, tab);
  const broken = snap();
  at(made(5, -1).events[2], 'tab-b');
  const kept = st.getItem(KS1S) === BROKEN_HEAD[how];
  const beside = snap();
  at(made(5, -1).events[3], 'tab-a');
  at(made(5, -1).events[4], 'tab-c');
  return broken === null && kept && beside === null && snap() === null && st.getItem(KS1S) === BROKEN_HEAD[how];
});
// Another script adds and removes keys of its own while the reader lists the keys, and the storage reorders its keys at
// each change, as Web Storage allows: up to three changes, each between two key(i) calls of the reader, to every order
// of the keys. The listing can then meet a key twice and miss C's row, the same way when it lists again. When S1's own
// row names C's tab, the read has C's row all the same, read by its key: the old visit whole, with its contact. When it
// does not (another tab wrote its older copy over it, and no tab has put C's name back yet), the read has C's contact
// all the same, read from its own row by its key: the old visit whole, or no snapshot (a listing that missed C's row is
// not taken as whole, stillThere), never the visit without its contact (CodeRabbit #321).
const unnamedHead = JSON.stringify({ start: null, first: {}, ev: [], tabs: ['tab-a'] });
// The n-th order of `keys` among all their orders (n from 0 to keys.length! - 1, taken modulo that), by the factorial
// number system: an order named 'p<n>' in a plan (reordering) is any order of the keys, where the numbers 0 to 5 name
// six of them, the turns of the sorted keys and those reversed (CodeRabbit #321, round 49)
function nthOrder(keys, n) {
  const rest = keys.slice();
  let f = 1;
  for (let i = 2; i <= rest.length; i += 1) f *= i;
  let k = n % f;
  const out = [];
  for (let left = rest.length; left > 0; left -= 1) {
    f /= left;
    out.push(rest.splice(Math.floor(k / f), 1)[0]);
    k %= f;
  }
  return out;
}
function reordering(plan, head, rows = s1Rows, contact = s1Contact[1]) {   // plan[i]: [change, order] made inside the reader's i-th key(i) call
  const m = new Map();
  let order = [];
  let calls = 0;
  const ordered = (o) => {
    const ks = Array.from(m.keys()).sort();
    if (typeof o === 'string') return nthOrder(ks, Number(o.slice(1)));
    const r = o % ks.length;
    const turned = ks.slice(r).concat(ks.slice(0, r));
    return o >= 3 ? turned.reverse() : turned;
  };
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
  st.setItem(KA, rows[0][1]); st.setItem('script-x', 'x'); st.setItem(KC, rows[1][1]); st.setItem(KS1S, head);
  if (contact !== null) st.setItem(KD1, contact);
  return { st, fired: () => Object.keys(plan).every((c) => Number(c) <= calls) };
}
// The plans run in the parent run alone: the child run of the {} fixture (below), which the parent marks
// (GEN3_JS_PLANS_LEFT), checks how a fixture of visits that is no list is read, and ran these plans all again, three
// reads each, though they read no fixture (CodeRabbit #321, round 44). The child says it left them to the parent. A run
// given GEN3_JS_ONE_RUN alone, with no child of its own, runs them
const ONE_RUN = process.env.GEN3_JS_PLANS_LEFT === '1';
const reorderRuns = [];
const CHANGES = ['swap', 'add', 'remove'];
for (let p = 1; p <= 9 && !ONE_RUN; p += 1) {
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
// ... and one change, at each of the reader's first nine key(i) calls, to every order of the keys it leaves: the
// orders above, the turns of the sorted keys and those reversed, are six of 120 for five keys, and never the one that
// swaps the middle two alone; the plans of two and three changes keep those six, as every order of each would take
// too long (CodeRabbit #321, round 49)
const ORDERS_AFTER = { swap: 120, add: 720, remove: 24 };   // 5 keys; 6 once one is added, 4 once one is removed
for (let p = 1; p <= 9 && !ONE_RUN; p += 1) {
  for (const c of CHANGES) for (let n = 0; n < ORDERS_AFTER[c]; n += 1) reorderRuns.push({ [p]: [c, `p${n}`] });
}
// the case written out: the listing meets A twice in place of C, and the order goes back between two listings
if (!ONE_RUN) reorderRuns.push({ 2: ['swap', 1], 4: ['swap', 0], 5: ['swap', 1] });
// ... and C's row holding a code that is no contact, left out of S1's own row: a listing that misses it is not taken as
// whole (stillThere), so the read lists again or gives no visit, never the visit without C's code (CodeRabbit #321)
const plainRows = (() => {
  const st = memoryStorage();
  made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 },
    { event: 'search_submitted', uuid: uu(T0 + 3000, 5), props: { $host: 'buybusinessclass.com' }, chain: '' }, 'tab-c');
  return [KA, KC].map((k) => [k, st.getItem(k)]);
})();
const wholePlain = (() => {
  const st = memoryStorage();
  plainRows.concat([[KS1S, unnamedHead]]).forEach(([k, x]) => st.setItem(k, x));
  return sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15));
})();
const reorderSnaps = reorderRuns.map((plan) => {
  const named = reordering(plan, s1Head[1]);
  const unnamed = reordering(plan, unnamedHead);
  const plain = reordering(plan, unnamedHead, plainRows, null);
  return { named: sum(G.createGen3Tracker(namingS1, vocab, { storage: named.st, now: LATE }).snapshotAt(15)), fired: named.fired(),
    unnamed: sum(G.createGen3Tracker(namingS1, vocab, { storage: unnamed.st, now: LATE }).snapshotAt(15)),
    plain: sum(G.createGen3Tracker(namingS1, vocab, { storage: plain.st, now: LATE }).snapshotAt(15)), plainFired: plain.fired() };
});
const isWholeS1 = (x) => JSON.stringify(x) === JSON.stringify(wholeS1);
const reorderOk = ONE_RUN ? reorderSnaps.length === 0 : reorderSnaps.length > 10000
  && reorderSnaps.every((r) => [r.named, r.unnamed].every((x) => x === null || isWholeS1(x)))
  && reorderSnaps.some((r) => r.fired && isWholeS1(r.named)) && reorderSnaps.some((r) => r.fired && isWholeS1(r.unnamed))
  && wholePlain !== null && wholePlain.seq === 'V:0 s:1 s:2 s:3 s:3 s:4' && wholePlain.eligible
  && reorderSnaps.every((r) => r.plain === null || JSON.stringify(r.plain) === JSON.stringify(wholePlain))
  && reorderSnaps.some((r) => r.plainFired && JSON.stringify(r.plain) === JSON.stringify(wholePlain));
// ... and the other script's key the listing met comes back as the read looks it up, after the script swapped it for a
// new one while the listing went on: each key listed is there when it is looked up, and only `length`, read again
// after them, tells that the listing missed C's row. The visit is whole all the same, from that read or the next,
// which meets C's row: with S1's own row naming C or not, and with C's row holding a code that is no contact, which no
// other row holds (CodeRabbit #321)
function toggling(head, rows = s1Rows, contact = s1Contact[1]) {
  const m = new Map([[KA, rows[0][1]], ['script-x', 'x'], [KC, rows[1][1]], [KS1S, head]]
    .concat(contact === null ? [] : [[KD1, contact]]));
  let order = Array.from(m.keys());
  let keyCalls = 0;
  const s = { back: 0, get length() { return m.size; },
    key: (i) => {
      keyCalls += 1;
      if (keyCalls === 3) {
        m.delete('script-x'); m.set('script-y', 'y');
        order = [KA, KC, KS1S].concat(contact === null ? [] : [KD1], ['script-y']);
      }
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
const [toggledNamed, toggledUnnamed] = [s1Head[1], unnamedHead].map((head) => toggling(head));
const toggledSnaps = [toggledNamed, toggledUnnamed].map((st) => sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)));
const toggledPlain = toggling(unnamedHead, plainRows, null);
const toggledPlainSnap = sum(G.createGen3Tracker(namingS1, vocab, { storage: toggledPlain, now: LATE }).snapshotAt(15));
const toggledOk = toggledNamed.back === 1 && toggledUnnamed.back === 1 && toggledSnaps.every(isWholeS1)
  && toggledPlain.back === 1 && JSON.stringify(toggledPlainSnap) === JSON.stringify(wholePlain);
// What no check made one call at a time can rule out (gen3_tracker.js collect): other tabs remove a key before each
// read of `length` and put it back before it is looked up, so the listing misses C's row and the read still looks
// whole. Here key(i) gives A's row and another script's key, and `length` says two. S1's own row, read by its key,
// names C's tab, whose row is read by its key too: the snapshot is the old visit whole, with its contact. With an older
// copy of that row, which leaves C out (another tab wrote it over the one C wrote, CodeRabbit #321), C's contact row,
// read by its key, still has the contact. Without S1's own row (it is removed when a contact cannot be written), or
// with one that cannot be decoded, there is no visit (CodeRabbit #321).
const listingOnly = (st, listed) => ({ getItem: (k) => st.getItem(k), setItem: (k, x) => st.setItem(k, x),
  removeItem: (k) => st.removeItem(k), key: (i) => listed[i] ?? null, get length() { return listed.length; } });
// A Web Storage object as a browser gives one (localStorage): its keys are its own properties, which Object.keys takes
// all in one step (HTML, Web storage: "get the keys"; WebIDL, [[OwnPropertyKeys]]), whatever key(i) and `length` give
// meanwhile. Here key(i) misses the keys `hidden`, as other tabs' changes can make it miss them, and `length` leaves
// them out too when `lying`, as other tabs that remove a key before each read of it can make it (CodeRabbit #321)
function webStorage(st, hidden, lying) {
  const shown = () => Array.from({ length: st.length }, (_, i) => st.key(i)).filter((k) => hidden.indexOf(k) < 0);
  const methods = { getItem: (k) => st.getItem(k), setItem: (k, x) => st.setItem(k, x),
    removeItem: (k) => st.removeItem(k), key: (i) => shown()[i] ?? null,
    get length() { return lying ? shown().length : st.length; } };
  return new Proxy(Object.create(methods), {
    ownKeys: () => Array.from({ length: st.length }, (_, i) => st.key(i)),
    getOwnPropertyDescriptor: (target, k) => (typeof k === 'string' && st.getItem(k) !== null
      ? { value: st.getItem(k), writable: true, enumerable: true, configurable: true } : undefined),
  });
}
function fooled(head) {   // head: S1's own row's value, or null for none
  const st = memoryStorage();
  s1Rows.concat([s1Contact, ['script-x', 'x']], head === null ? [] : [[KS1S, head]]).forEach(([k, x]) => st.setItem(k, x));
  return listingOnly(st, [KA, 'script-x']);
}
const fooledSnap = (head) => sum(G.createGen3Tracker(namingS1, vocab, { storage: fooled(head), now: LATE }).snapshotAt(15));
const fooledOk = JSON.parse(s1Contact[1]).ev[0][1] === 'D' && JSON.parse(s1Head[1]).ev.length === 0
  && JSON.stringify(JSON.parse(s1Head[1]).tabs) === '["tab-c","tab-a"]'
  && isWholeS1(fooledSnap(s1Head[1])) && isWholeS1(fooledSnap(unnamedHead)) && fooledSnap(null) === null
  && fooledSnap('{"tabs":') === null;
// The reviewer's case: a contact before the visit's first businessclass event (on another host, in tab X), a second one
// after the visit starts, in tab C, and a listing that misses C's row. S1's contact rows hold each code's latest
// contact, and S1's own row names C's tab, whose row is read by its key: the later contact ends eligibility. Without
// the later contact, the one before the start does not (CodeRabbit #321). It is in X's early row, not in S1's O row:
// its tab knew no start before it (publishContact)
const preStart = (withLater) => {
  const st = memoryStorage();
  const at = (e, tab) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, tab);
  at({ event: 'contact_clicked', uuid: uu(T0 - 500, 7), props: { $host: 'checkout.example.com' }, chain: '' }, 'tab-x');
  made(5, -1).events.forEach((e) => at(e, 'tab-a'));
  if (withLater) at(Object.assign({}, contactC, { uuid: uu(T0 + 5000, 7) }), 'tab-c');
  const listed = listingOnly(st, [KA, 'gen3_bc|' + S1 + '|tab-x']);
  return { head: JSON.parse(st.getItem(KS1S)), o: st.getItem(contactKey(S1, 'O')), d: st.getItem(KD1),
    early: st.getItem(earlyKey(S1, 'tab-x')),
    snap: sum(G.createGen3Tracker(namingS1, vocab, { storage: listed, now: LATE }).snapshotAt(15)) };
};
const [laterToo, beforeOnly] = [true, false].map(preStart);
const isEarlyO = (x) => x !== null && JSON.parse(x).ev[0][0] === uu(T0 - 500, 7) && JSON.parse(x).ev[0][1] === 'O';
const preStartOk = laterToo.o === null && isEarlyO(laterToo.early) && laterToo.d !== null
  && laterToo.head.tabs.indexOf('tab-c') >= 0
  && laterToo.snap !== null && laterToo.snap.sid === S1 && laterToo.snap.eligible === false && laterToo.snap.seq.indexOf('D:5') >= 0
  && beforeOnly.o === null && isEarlyO(beforeOnly.early) && beforeOnly.d === null && beforeOnly.snap !== null
  && beforeOnly.snap.eligible === true && beforeOnly.snap.seq === laterToo.snap.seq.replace(' D:5', '');
// The reviewer's case: tabs X and C each read S1's D row before either writes it. C's contact, after the visit's start,
// is written in the D row; X's, before the start (on another host), goes in X's early row, as X knew no start before
// it, and never in the D row, whatever X's read of that row gave. S1's own row does not name C (another tab wrote an
// older copy over the one that did) and key(i) misses C's row: the D row still holds C's contact, read into the
// sequence, and the visit is not eligible (CodeRabbit #321). In a Web Storage object, Object.keys gives C's row all
// the same: with `length` true the visit is whole, C's code in it; with `length` giving the listed keys only, as
// other tabs removing a key before each read of it can make it, the read is not whole, and there is no visit. Control:
// the same tabs and rows with no contact in them, never a visit without C's code: whole and eligible, or none
// (CodeRabbit #321).
const sameCode = (withContacts) => {
  const st = memoryStorage();
  const at = (e, tab, storage = st) => feed(G.createGen3Tracker(null, vocab, { storage, now: LATE }), { visit_key: S1 }, e, tab);
  const KX = 'gen3_bc|' + S1 + '|tab-x';
  const after = withContacts ? contactC
    : { event: 'search_submitted', uuid: uu(T0 + 5000, 7), props: { $host: 'buybusinessclass.com' }, chain: '' };
  made(5, -1).events.forEach((e) => at(e, 'tab-a'));
  at(Object.assign({}, after, { uuid: uu(T0 + 5000, 7) }), 'tab-c');
  // X read the D row before C wrote it: X's reads of it give nothing
  const stale = { getItem: (k) => (k === KD1 ? null : st.getItem(k)), setItem: (k, x) => st.setItem(k, x),
    removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; } };
  at(Object.assign({}, after, { uuid: uu(T0 - 500, 7), props: { $host: 'checkout.example.com' } }), 'tab-x', stale);
  const head = JSON.parse(st.getItem(KS1S));
  st.setItem(KS1S, JSON.stringify(Object.assign({}, head, { tabs: head.tabs.filter((w) => w !== 'tab-c') })));
  const listed = [KA, KX, KS1S].concat(withContacts ? [KD1, earlyKey(S1, 'tab-x')] : []);
  const read = (storage) => sum(G.createGen3Tracker(namingS1, vocab, { storage, now: LATE }).snapshotAt(15));
  return { named: head.tabs, d: st.getItem(KD1), early: st.getItem(earlyKey(S1, 'tab-x')), cStored: st.getItem(KC) !== null,
    snap: withContacts ? read(listingOnly(st, listed)) : undefined, web: read(webStorage(st, [KC], false)),
    lying: read(webStorage(st, [KC], true)) };
};
const [codeRaced, codePlain] = [true, false].map(sameCode);
const sameCodeOk = codeRaced.named.indexOf('tab-c') >= 0 && codeRaced.cStored && codeRaced.d !== null
  && JSON.parse(codeRaced.d).ev[0][0] === uu(T0 + 5000, 7) && codeRaced.early !== null
  && JSON.parse(codeRaced.early).ev[0][0] === uu(T0 - 500, 7) && codeRaced.snap !== null && codeRaced.snap.sid === S1
  && codeRaced.snap.eligible === false && codeRaced.snap.seq === 'V:0 s:1 s:2 s:3 s:4 D:5'
  && codeRaced.web !== null && codeRaced.web.eligible === false && codeRaced.web.seq === 'V:0 s:1 s:2 s:3 s:4 D:5'
  && codeRaced.lying === null
  && codePlain.d === null && codePlain.early === null && codePlain.cStored && codePlain.web !== null
  && codePlain.web.eligible === true && codePlain.web.seq === 'V:0 s:1 s:2 s:3 s:4 s:5' && codePlain.lying === null;
// The reviewer's case: Q, the visit's first tab, makes its contact, and its row is never stored (each write of it
// fails), while its contact's row and S1's own row, naming Q, are written. A starts later and knows no start before its
// own: the read finds A's start, after Q's contact, and skips Q's row, named and never stored. A contact read from its
// code's row is the visit's whatever start the read finds: not eligible (CodeRabbit #321). Control: Q without a
// contact, eligible.
const noRow = (withContact) => {
  const st = memoryStorage();
  const KQ = 'gen3_bc|' + S1 + '|tab-q';
  const failsQ = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (k === KQ) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const page = { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' };
  const q = G.createGen3Tracker(null, vocab, { storage: failsQ, now: LATE });
  feed(q, { visit_key: S1 }, { event: '$pageview', uuid: uu(T0, 9), props: page, chain: '' }, 'tab-q');
  if (withContact) feed(q, { visit_key: S1 }, Object.assign({}, contactC, { uuid: uu(T0 + 1000, 9) }), 'tab-q');
  const a = (e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, 'tab-a');
  a({ event: '$pageview', uuid: uu(T0 + 5000, 9), props: page, chain: '' });
  a({ event: 'search_submitted', uuid: uu(T0 + 6000, 9), props: page, chain: '' });
  return { qStored: st.getItem(KQ) !== null, named: JSON.parse(st.getItem(KS1S)).tabs, d: st.getItem(KD1),
    snap: sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)) };
};
const [qContact, qPlain] = [true, false].map(noRow);
const noRowOk = !qContact.qStored && qContact.named.indexOf('tab-q') >= 0 && qContact.d !== null
  && qContact.snap !== null && qContact.snap.sid === S1 && qContact.snap.eligible === false && qContact.snap.seq === 'V:0 s:1'
  && !qPlain.qStored && qPlain.d === null && qPlain.snap !== null && qPlain.snap.eligible === true
  && qPlain.snap.seq === qContact.snap.seq;
// A contact made on another host before any start its tab knew goes in its tab's early row. When a businessclass event
// with an earlier uuid is stored after it (A's write of it failed, then went through), the contact comes after the
// visit's start: read from the early row, it ends eligibility, also with X's row missed by the listing and not named in
// S1's own row (CodeRabbit #321). In a Web Storage object X's row is listed all the same (Object.keys), and so is its
// code. Control: X's event without a contact, eligible, X's code in the visit (CodeRabbit #321).
const earlyAfter = (withContact) => {
  const st = memoryStorage();
  let aFails = true;
  const aStorage = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (aFails && k === KA) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const a = G.createGen3Tracker(null, vocab, { storage: aStorage, now: LATE });
  const page = { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' };
  feed(a, { visit_key: S1 }, { event: '$pageview', uuid: uu(T0, 9), props: page, chain: '' }, 'tab-a');
  const off = { $host: 'checkout.example.com' };
  const xEvent = withContact ? Object.assign({}, contactC, { uuid: uu(T0 + 500, 9), props: off })
    : { event: 'search_submitted', uuid: uu(T0 + 500, 9), props: off, chain: '' };
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, xEvent, 'tab-x');
  // and one more of X's, captured earlier and delivered later: the early row keeps both, in uuid order (CodeRabbit #321)
  if (withContact) {
    feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 },
      Object.assign({}, contactC, { uuid: uu(T0 + 300, 9), props: off }), 'tab-x');
  }
  aFails = false;
  feed(a, { visit_key: S1 }, { event: 'search_submitted', uuid: uu(T0 + 2000, 9), props: page, chain: '' }, 'tab-a');
  const head = JSON.parse(st.getItem(KS1S));
  st.setItem(KS1S, JSON.stringify(Object.assign({}, head, { tabs: head.tabs.filter((w) => w !== 'tab-x') })));
  const keys = [KA, KS1S, KD1, earlyKey(S1, 'tab-x')].filter((k) => st.getItem(k) !== null);
  const KX = 'gen3_bc|' + S1 + '|tab-x';
  const listed = withContact ? listingOnly(st, keys) : webStorage(st, [KX], false);
  return { early: st.getItem(earlyKey(S1, 'tab-x')), d: st.getItem(KD1), aStored: st.getItem(KA) !== null,
    snap: sum(G.createGen3Tracker(namingS1, vocab, { storage: listed, now: LATE }).snapshotAt(15)),
    web: sum(G.createGen3Tracker(namingS1, vocab, { storage: webStorage(st, [KX], false), now: LATE }).snapshotAt(15)),
    // ... and a read that began between the two contacts, at 0.4 s, or before both, at 0.2 s: the read holds them, so
    // not eligible, also with only contacts made after the read began, and the sequence leaves them out
    during: sum(G.createGen3Tracker(namingS1, vocab, { storage: listed, now: () => T0 + 400 }).snapshotAt(0)),
    duringFirst: sum(G.createGen3Tracker(namingS1, vocab, { storage: listed, now: () => T0 + 200 }).snapshotAt(0)) };
};
const [lateContact, latePlain] = [true, false].map(earlyAfter);
const lateStartOk = lateContact.early !== null
  && JSON.parse(lateContact.early).ev.map((e) => e[0]).join() === [uu(T0 + 300, 9), uu(T0 + 500, 9)].join()
  && lateContact.d === null && lateContact.aStored && lateContact.snap !== null && lateContact.snap.sid === S1
  && lateContact.snap.eligible === false && lateContact.snap.seq.indexOf('D') >= 0
  && lateContact.web !== null && lateContact.web.eligible === false
  && latePlain.early === null && latePlain.aStored && latePlain.snap !== null && latePlain.snap.eligible === true
  && latePlain.snap.seq.indexOf('D') < 0 && latePlain.snap.seq === 'V:0 s:0.5 s:2'
  && lateContact.during !== null && lateContact.during.eligible === false && lateContact.during.seq === 'V:0'
  && lateContact.duringFirst !== null && lateContact.duringFirst.eligible === false
  && lateContact.duringFirst.seq === 'V:0'
  && latePlain.during !== null && latePlain.during.eligible === true && latePlain.during.seq === 'V:0'
  && latePlain.duringFirst !== null && latePlain.duringFirst.eligible === true;
// The reviewer's case: A's row is stored, without a contact. A's next event is a contact whose row and A's row both
// fail to be written: S1's own row takes the value that is no row (A's key takes none), and A's row with the contact
// stays in A's memory, the stored one without it. At A's next event, with only A's row still failing, S1's own row is
// not written again: no tab writes it over that value, and the read gives no visit, never A's stored row without its
// contact (CodeRabbit #321). With no write at all made at the contact, S1's own row not even the value, that row goes,
// as it can (invalidate); at A's next event A still writes no new one, its own stored row counting, and the read gives
// no visit either (CodeRabbit #321). Control: a session with no row stored writes its own row at its first event, its
// tab's row failing; that event comes as the session begins (FRESH_MS, round 27). The same with no mark of S1 (BORN),
// as rows an older tracker wrote have none: A's stored row still counts, and A writes no new own row (CodeRabbit #321).
const restoring = (withRow, noWrite = false, unmarked = false) => {
  const st = memoryStorage();
  let failing = () => false;
  const wrapped = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (failing(k)) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const a = G.createGen3Tracker(null, vocab, { storage: wrapped, now: LATE });
  if (withRow) {
    made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
    failing = noWrite ? () => true : (k) => k === KA || (k.indexOf(S1 + '|!') >= 0 && k !== KS1S);
    feed(a, { visit_key: S1 }, Object.assign({}, contactC, { uuid: uu(T0 + 9000, 9) }), 'tab-a');
    if (unmarked) st.removeItem('gen3_bc|' + S1 + '|!born');
  }
  const before = st.getItem(KS1S);
  failing = (k) => k === KA;
  feed(a, { visit_key: S1 }, { event: 'search_submitted', uuid: uu(withRow ? T0 + 10000 : T0 + 2000, 9),
    props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' }, 'tab-a');
  return { before, head: st.getItem(KS1S), stored: st.getItem(KA),
    snap: sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)) };
};
const [restored, firstHead, unwritten, unmarkedUnwritten] = [restoring(true), restoring(false), restoring(true, true),
  restoring(true, true, true)];
const restoreOk = restored.before === '0' && restored.head === '0' && restored.stored !== null
  && JSON.parse(restored.stored).ev.every((e) => e[1] !== 'D') && restored.snap === null
  && firstHead.before === null && firstHead.head !== null && JSON.parse(firstHead.head).tabs.indexOf('tab-a') >= 0
  && firstHead.stored === null
  && unwritten.before === null && unwritten.head === null && unwritten.stored !== null
  && JSON.parse(unwritten.stored).ev.every((e) => e[1] !== 'D') && unwritten.snap === null
  && unmarkedUnwritten.before === null && unmarkedUnwritten.head === null && unmarkedUnwritten.stored !== null
  && unmarkedUnwritten.snap === null;
// The reviewer's case: tab B, new to S1, reads S1's own row to name itself; before B writes it, tab A captures a contact,
// and both A's contact row and A's row with it fail to be written (a full storage, which still takes a value shorter
// than the one it replaces). A removes S1's own row and gives its own key a value that is no row; B then writes the
// copy it read, which names A. A reader meets A's key and gives no visit, never the visit from A's older row, without
// the contact; once A's row is written, at A's next event, the visit has its contact, not eligible. Control: the same
// with A's event no contact, its writes going through: B's row named, the visit whole, eligible (CodeRabbit #321).
const staleHead = (withContact) => {
  const st = memoryStorage();
  let aFails = false;
  const aView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (aFails && (k === KD1 || (k === KA && String(x).length > 1))) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  const a = G.createGen3Tracker(null, vocab, { storage: aView, now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const aEvent = withContact ? contactA
    : { event: 'search_submitted', uuid: uu(T0 + 6000), props: { $host: 'buybusinessclass.com' }, chain: '' };
  let reads = 0;
  const bView = { setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    getItem: (k) => {
      const x = st.getItem(k);
      reads += k === KS1S ? 1 : 0;
      if (k === KS1S && reads === 2) {   // B's read of S1's own row it names itself in (storeSessionRow)
        aFails = withContact;
        feed(a, { visit_key: S1 }, aEvent, 'tab-a');
      }
      return x;
    } };
  const K_B = 'gen3_bc|' + S1 + '|tab-b';
  feed(G.createGen3Tracker(null, vocab, { storage: bView, now: LATE }), { visit_key: S1 },
    { event: 'search_submitted', uuid: uu(T0 + 7000), props: { $host: 'buybusinessclass.com' }, chain: '' }, 'tab-b');
  const read = () => sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15));
  const raced = { head: st.getItem(KS1S), a: st.getItem(KA), b: st.getItem(K_B), snap: read() };
  aFails = false;
  feed(a, { visit_key: S1 }, { event: 'search_submitted', uuid: uu(T0 + 8000),
    props: { $host: 'buybusinessclass.com' }, chain: '' }, 'tab-a');
  return Object.assign(raced, { after: read() });
};
const [headRaced, headPlain] = [true, false].map(staleHead);
const staleHeadOk = headRaced.head !== null && JSON.parse(headRaced.head).tabs.join() === 'tab-a,tab-b'
  && headRaced.a === '1' && headRaced.b !== null && headRaced.snap === null
  && headRaced.after !== null && headRaced.after.eligible === false && headRaced.after.seq.indexOf('D:6') >= 0
  && headPlain.a !== '0' && headPlain.b !== null && headPlain.snap !== null && headPlain.snap.eligible === true
  && headPlain.snap.seq === 'V:0 s:1 s:2 s:3 s:4 s:6 s:7';
// The reviewer's case: tabs X and Y each make a contact before any start they know (on another host), X's 0.5 s before
// the visit's start and Y's 0.5 s after it, Y's row never stored (its writes of it fail), and X's read of the early rows
// made before Y wrote. Each early contact is in its own tab's early row, which only that tab writes, so X's, written
// last and earlier, cannot take Y's place, in either order; with A's start stored after both, the read finds Y's
// contact after the start: not eligible. Control: Y's event no contact, eligible (CodeRabbit #321).
const twoEarly = (withY, xLast) => {
  const st = memoryStorage();
  const off = { $host: 'checkout.example.com' };
  const KY = 'gen3_bc|' + S1 + '|tab-y';
  const yView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (k === KY) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  // X's read of any early row gives nothing, as one made before Y wrote it
  const xView = { setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; }, getItem: (k) => (k.indexOf('|!early') >= 0 ? null : st.getItem(k)) };
  const x = () => feed(G.createGen3Tracker(null, vocab, { storage: xView, now: LATE }), { visit_key: S1 },
    Object.assign({}, contactC, { uuid: uu(T0 - 500, 9), props: off }), 'tab-x');
  const y = () => feed(G.createGen3Tracker(null, vocab, { storage: yView, now: LATE }), { visit_key: S1 },
    withY ? Object.assign({}, contactC, { uuid: uu(T0 + 500, 9), props: off })
      : { event: 'search_submitted', uuid: uu(T0 + 500, 9), props: off, chain: '' }, 'tab-y');
  if (xLast) { y(); x(); } else { x(); y(); }
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 },
    { event: '$pageview', uuid: uu(T0, 9), props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' },
      chain: '' }, 'tab-a');
  return { yStored: st.getItem(KY) !== null, yEarly: st.getItem(earlyKey(S1, 'tab-y')),
    xEarly: st.getItem(earlyKey(S1, 'tab-x')),
    snap: sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)) };
};
const earlyRuns = [[true, true], [true, false]].map(([withY, xLast]) => twoEarly(withY, xLast));
const earlyPlain = twoEarly(false, true);
const twoEarlyOk = earlyRuns.every((r) => !r.yStored && r.yEarly !== null && JSON.parse(r.yEarly).ev[0][0] === uu(T0 + 500, 9)
    && r.xEarly !== null && JSON.parse(r.xEarly).ev[0][0] === uu(T0 - 500, 9) && r.snap !== null
    && r.snap.eligible === false && r.snap.seq.indexOf('D:0.5') >= 0)
  && !earlyPlain.yStored && earlyPlain.yEarly === null && earlyPlain.snap !== null && earlyPlain.snap.eligible === true;
// A tab's event names every stored row of its session the one-step listing holds (Object.keys), also one key(i) misses
// and S1's own row does not name: C's, whose code is no contact (CodeRabbit #321)
const namedAtOnce = (() => {
  const st = memoryStorage();
  plainRows.concat([[KS1S, unnamedHead]]).forEach(([k, x]) => st.setItem(k, x));
  feed(G.createGen3Tracker(null, vocab, { storage: webStorage(st, [KC], false), now: LATE }), { visit_key: S1 },
    { event: 'search_submitted', uuid: uu(T0 + 4000, 5), props: { $host: 'buybusinessclass.com' }, chain: '' }, 'tab-a');
  return JSON.parse(st.getItem(KS1S)).tabs;
})();
const namedAtOnceOk = namedAtOnce.indexOf('tab-c') >= 0 && namedAtOnce.indexOf('tab-a') >= 0;
// The reviewer's case after round 18: tab A's first event of S1 is a contact, and neither its contact row nor its own
// key fits in the storage beside C's five rows and S1's own row, while tab B, new to S1, reads S1's own row to name
// itself and writes its copy after. With the room kept for a new session's row, A gives its key the value that is no
// row in the space the room leaves, and its row, with the contact, then fits there too: the read finds the contact, not
// eligible, also when B's copy lands between A's removal of S1's own row and A's value. With no room, the value fits in
// the space S1's own row leaves once removed, B's copy no longer fits, and the read gives no visit. On 646c253 A's key
// could not be written, B's copy brought S1's own row back without A, and the visit was eligible without A's contact.
// Control: the same with A's event no contact: eligible (CodeRabbit #321).
const firstContact = (withContact, room, between, aRowFails) => {
  const pre = memoryStorage();
  made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: pre, now: LATE }),
    { visit_key: S1 }, e, 'tab-c'));
  const rows = rowKeys(pre).map((k) => [k, pre.getItem(k)]);
  const head = pre.getItem(KS1S);
  // B's copy of S1's own row fits once that row is removed; A's key, with the value, does not fit alone
  const st = quotaStorage(rows.reduce((n, [k, x]) => n + k.length + x.length, 0) + (room ? ROOM_LEN : 0) + 30);
  rows.forEach(([k, x]) => st.setItem(k, x));
  if (room) st.setItem(ROOM_KEY, '0'.repeat(4096));
  // between: another tab's copy of S1's own row written right as A removes it, before A's value, and right as A gives
  // that row the value in place, before A's key gets it (CodeRabbit #321); aRowFails: A's row does not fit, whatever
  // the space left
  const aView = { getItem: (k) => st.getItem(k), key: (i) => st.key(i), get length() { return st.length; },
    setItem: (k, x) => {
      if (aRowFails && k === KA && String(x).length > 1) throw new Error('QuotaExceededError');
      st.setItem(k, x);
      if (between && k === KS1S && String(x) === '0') st.setItem(KS1S, head);
    },
    removeItem: (k) => { st.removeItem(k); if (between && k === KS1S) st.setItem(KS1S, head); } };
  const a = G.createGen3Tracker(null, vocab, { storage: aView, now: LATE });
  const aEvent = withContact ? contactA
    : { event: 'search_submitted', uuid: uu(T0 + 6000), props: { $host: 'buybusinessclass.com' }, chain: '' };
  let reads = 0;
  const bView = { setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    getItem: (k) => {
      const x = st.getItem(k);
      reads += k === KS1S ? 1 : 0;
      if (k === KS1S && reads === 2) feed(a, { visit_key: S1 }, aEvent, 'tab-a');   // the read B names itself from
      return x;
    } };
  feed(G.createGen3Tracker(null, vocab, { storage: bView, now: LATE }), { visit_key: S1 },
    { event: 'search_submitted', uuid: uu(T0 + 7000), props: { $host: 'buybusinessclass.com' }, chain: '' }, 'tab-b');
  return { a: st.getItem(KA), c: st.getItem(KC), st,
    snap: sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)) };
};
const firstRuns = [[true, true, false], [true, false, false], [true, true, true]].map((x) => firstContact(...x));
const firstPlain = [true, false].map((room) => firstContact(false, room, false));
const withRow = (r) => r.a !== null && r.a !== '0' && JSON.parse(r.a).ev.some((e) => e[1] === 'D')
  && r.snap !== null && r.snap.eligible === false && r.snap.seq.indexOf('D:6') >= 0;
const firstContactOk = withRow(firstRuns[0]) && withRow(firstRuns[2])
  && firstRuns[1].a === '0' && firstRuns[1].snap === null
  && firstPlain.every((r) => r.a === null && r.snap !== null && r.snap.eligible === true
    && r.snap.seq === 'V:0 s:1 s:2 s:3 s:4');
// The reviewer's case: a tab of a new session S2, its first event a contact whose row cannot be written, gives its key
// the value that is no row; its row, which does not fit, is not written either, beside the older session S1's rows.
// Those stay: an older session's rows go only once a row of the new session is stored in full, which the value is not.
// On 646c253 they went, the new row still not stored. Control (the grown rows above): a whole row stored, they go
// (CodeRabbit #321).
const retireConcealed = (() => {
  const st = memoryStorage();
  made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }),
    { visit_key: S1 }, e, 'tab-c'));
  const s1Rows = () => rowKeys(st).filter((k) => k.indexOf('gen3_bc|' + S1 + '|') === 0).sort()
    .map((k) => [k, st.getItem(k)]);
  const s1Before = s1Rows();
  const KA2 = 'gen3_bc|' + S2 + '|tab-a';
  const aView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if ((isOwnKey(k) && k.indexOf('gen3_bc|' + S2 + '|') === 0) || (k === KA2 && String(x).length > 1)) {
        throw new Error('QuotaExceededError');
      }
      st.setItem(k, x);
    } };
  feed(G.createGen3Tracker(null, vocab, { storage: aView, now: LATE }), { visit_key: S2 }, later(contactA, 3600000),
    'tab-a');
  const s1After = s1Rows();
  return { same: JSON.stringify(s1After) === JSON.stringify(s1Before) && s1Before.length > 0, a: st.getItem(KA2), st };
})();
const retireConcealedOk = retireConcealed.same && retireConcealed.a === '0';
// The reviewer's cases after round 19 (CodeRabbit #321), on retireConcealed's storage, where S2's only key holds the
// value that is no row: a fresh read in a tab still on S1 gives S1's visit, as no row of S2 is stored, so S2 is no newer
// session; the value withholds S2's visit alone (a read in a tab on S2 gives S1's, whose sid tells the page not to
// score). And C's next event of S1 is kept, for the same reason. On ba972f2 the read gave no visit, and the event was
// left out. Control (staleOk above): a newer session with a row stored leaves an older session's event out.
const readOn = (st, posthog) => sum(G.createGen3Tracker(posthog, vocab, { storage: st, now: LATE }).snapshotAt(15));
const concealedS2 = (() => {
  const st = retireConcealed.st;
  const before = readOn(st, namingS1);
  const onS2 = readOn(st, { get_session_id: () => S2 });
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 },
    { event: 'search_submitted', uuid: uu(T0 + 5000), props: { $host: 'buybusinessclass.com' }, chain: '' }, 'tab-c');
  return { before, onS2, after: readOn(st, namingS1) };
})();
// ... while a key of the session read that holds the value gives no visit, also one its own row does not name and its
// listing alone meets (A's, beside C's rows and S1's own row naming C). Control: the same rows without it (CodeRabbit
// #321).
const concealedOwn = [true, false].map((withValue) => {
  const st = memoryStorage();
  made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }),
    { visit_key: S1 }, e, 'tab-c'));
  if (withValue) st.setItem(KA, '0');
  return readOn(st, namingS1);
});
const concealedS2Ok = concealedS2.before !== null && concealedS2.before.sid === S1 && concealedS2.before.eligible === true
  && concealedS2.before.seq === 'V:0 s:1 s:2 s:3 s:4' && concealedS2.onS2 !== null && concealedS2.onS2.sid === S1
  && concealedS2.after !== null && concealedS2.after.seq === 'V:0 s:1 s:2 s:3 s:4 s:5'
  && concealedOwn[0] === null && concealedOwn[1] !== null && concealedOwn[1].eligible === true;
// The reviewer's case after round 19: the visit's UUIDv7 session S2 stores its pageview at 0 s, a session whose id is
// not a UUIDv7 then an event at 10 s, and S2 a contact captured at 5 s. The contact is kept, as a read in S2's tab takes
// S2, the session posthog-js names, beside that row: not eligible. On ba972f2 the row's later event left the contact
// out, and the read gave the visit eligible. Control: no contact, eligible (CodeRabbit #321).
const mixedIds = (withContact) => {
  const st = memoryStorage();
  const at = (ms) => uu(T0 + 3600000 + ms);
  const host = { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' };
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S2 },
    { event: '$pageview', uuid: at(0), props: host, chain: '' }, 'tab-b');
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: 'legacy-session' },
    { event: 'search_submitted', uuid: at(10000), props: host, chain: '' }, 'tab-l');
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S2 },
    { event: withContact ? 'quote_form_submitted' : 'search_submitted', uuid: at(5000), props: host, chain: '' },
    'tab-b');
  return readOn(st, { get_session_id: () => S2 });
};
const mixedRuns = [true, false].map(mixedIds);
const mixedIdsOk = mixedRuns[0] !== null && mixedRuns[0].sid === S2 && mixedRuns[0].eligible === false
  && mixedRuns[0].seq === 'V:0 D:5' && mixedRuns[1] !== null && mixedRuns[1].eligible === true
  && mixedRuns[1].seq === 'V:0 s:5';
// The reviewer's case after round 19: A's contact, whose row cannot be written, comes as a read starts its last pass
// over the contact rows: A gives its key the value that is no row and removes S1's own row (invalidate). The read reads
// S1's own row and its tabs' rows once more after that pass, and gives no visit; so it does when only the value is
// written by then, and when the contact is the first event of a tab the read knows no row of (its key is not read
// again, S1's own row is). On ba972f2 it gave the visit eligible, from A's row before the contact. Control: nothing
// written during the read, eligible (CodeRabbit #321).
const lateInvalidation = (change) => {
  const st = memoryStorage();
  made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }),
    { visit_key: S1 }, e, 'tab-a'));
  const aView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if ((isOwnKey(k) && !isHeadKey(k)) || (k === KA && String(x).length > 1)) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  const a = G.createGen3Tracker(null, vocab, { storage: aView, now: LATE });
  let passes = 0;
  const rView = { setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    getItem: (k) => {
      if (k === KD1 && (passes += 1) === 2) {   // the last pass over the contact rows begins
        if (change === 'contact') feed(a, { visit_key: S1 }, contactA, 'tab-a');
        if (change === 'value') st.setItem(KA, '0');
        // a tab new to S1, the read knowing no row of it, its first event the contact
        if (change === 'first') feed(G.createGen3Tracker(null, vocab, { storage: aView, now: LATE }), { visit_key: S1 },
          contactA, 'tab-d');
      }
      return st.getItem(k);
    } };
  const snap = readOn(rView, namingS1);
  return { snap, a: st.getItem(KA), head: st.getItem(KS1S) };
};
const lateRuns = ['contact', 'value', 'first', null].map(lateInvalidation);
const lateInvalidationOk = lateRuns[0].a === '1' && lateRuns[0].head === null && lateRuns[0].snap === null
  && lateRuns[1].snap === null && lateRuns[2].head === null && lateRuns[2].snap === null
  && lateRuns[3].snap !== null && lateRuns[3].snap.eligible === true && lateRuns[3].snap.seq === 'V:0 s:1 s:2 s:3 s:4';
// The reviewer's case after round 19, as firstContact with no room: B's copy of S1's own row lands between A's removal
// of that row and A's value, and A's own row does not fit either. A's value then goes over C's row, which C does not
// write its row over at its next event: the read gives no visit, then and after. On ba972f2 nothing of A was stored,
// and the visit was eligible without A's contact. Control: the same with A's event no contact: eligible, and C's row
// stays (CodeRabbit #321).
const noRoomBetween = [true, false].map((withContact) => {
  const r = firstContact(withContact, false, true, true);
  feed(G.createGen3Tracker(null, vocab, { storage: r.st, now: LATE }), { visit_key: S1 },
    { event: 'search_submitted', uuid: uu(T0 + 8000), props: { $host: 'buybusinessclass.com' }, chain: '' }, 'tab-c');
  return Object.assign(r, { cAfter: r.st.getItem(KC), after: readOn(r.st, namingS1) });
});
const noRoomBetweenOk = noRoomBetween[0].a === null && noRoomBetween[0].c === '1' && noRoomBetween[0].snap === null
  && noRoomBetween[0].cAfter === '1' && noRoomBetween[0].after === null
  && noRoomBetween[1].c !== '0' && noRoomBetween[1].snap !== null && noRoomBetween[1].snap.eligible === true
  && noRoomBetween[1].after !== null && noRoomBetween[1].after.eligible === true;
// The reviewer's case after round 20: A's row is only in A's memory (its last write failed) when another tab, whose
// contact cannot be written, gives A's stored key the value that is no row. A's own read takes that value over the row
// in its memory and gives no visit, as a fresh reader does, also when the value comes during the read's last pass.
// On bc1f04d A's read gave the visit eligible from its memory. Control: no value, A's visit from its memory, eligible,
// with the event only its memory holds (CodeRabbit #321).
const markedOver = (when) => {
  const st = memoryStorage();
  let failA = false;
  let passes = 0;
  const aView = { removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; },
    getItem: (k) => {
      if (when === 'read' && k === KD1 && (passes += 1) === 2) st.setItem(KA, '0');   // the read's last pass begins
      return st.getItem(k);
    },
    setItem: (k, x) => { if (failA && k === KA) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  failA = true;
  feed(a, { visit_key: S1 }, { event: 'search_submitted', uuid: uu(T0 + 5000), props: { $host: 'buybusinessclass.com' },
    chain: '' }, 'tab-a');
  if (when === 'before') st.setItem(KA, '0');
  return { snap: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
};
const markedRuns = ['before', 'read', null].map(markedOver);
// ... and A, beside the rows of a session whose id is no UUIDv7 (which S1's rows retire nothing of), reads what a
// fresh reader reads, rather than S1 from its memory: S1, the session posthog-js names, had its own row written (its
// mark) and its key holds the value, a contact of S1 written nowhere, so both choose S1 and give no visit
// (CodeRabbit #321). On 3ad367a both chose the other session (round 28)
const markedBeside = (() => {
  const st = memoryStorage();
  made(3, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }),
    { visit_key: 'legacy-session' }, e, 'tab-z'));
  let failA = false;
  const aView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (failA && k === KA) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  failA = true;
  feed(a, { visit_key: S1 }, { event: 'search_submitted', uuid: uu(T0 + 5000), props: { $host: 'buybusinessclass.com' },
    chain: '' }, 'tab-a');
  st.setItem(KA, '0');
  return { a: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1),
    legacyKept: st.getItem('gen3_bc|legacy-session|tab-z') !== null };
})();
// ... and with S1's own row never written, no room for it from the start: its mark stays (storeSessionRow; it went
// before round 43), and the value at A's key says that a contact of S1 was written nowhere. A reads what a fresh
// reader reads, the other session, rather than S1 from its memory: the value is another tab's, over the row A holds in
// memory (markedElsewhere), and S1 has no row of its own a read could count (CodeRabbit #321)
const markedUnborn = (() => {
  const st = memoryStorage();
  made(3, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }),
    { visit_key: 'legacy-session' }, e, 'tab-z'));
  let failA = false;
  const aView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (k === KS1S || (failA && k === KA)) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  failA = true;
  feed(a, { visit_key: S1 }, { event: 'search_submitted', uuid: uu(T0 + 5000), props: { $host: 'buybusinessclass.com' },
    chain: '' }, 'tab-a');
  st.setItem(KA, '0');
  return { a: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1), head: st.getItem(KS1S),
    mark: st.getItem('gen3_bc|' + S1 + '|!born') !== null };
})();
// The reviewer's case after round 30: A's row in its memory alone, another tab's value at A's key, and A's look at
// that key failing at its next event, while its write would go through: A holds its row in memory, the value stays,
// and a fresh read gives no visit. On 4edbdf6 the failed look read as no value, A's row went over the value, and the
// visit was eligible without the contact the value stands for. Controls: with the look working and no value there, A's
// row is written, eligible; with the look failing and no value there, the row waits in memory, and is written at the
// next event whose look works (CodeRabbit #321).
const lookFails = (withValue, failing) => {
  const st = memoryStorage();
  let failA = false;
  let failLook = false;
  const aView = { removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; },
    getItem: (k) => { if (failLook && k === KA) throw new Error('SecurityError'); return st.getItem(k); },
    setItem: (k, x) => { if (failA && k === KA) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  const next = (ms) => feed(a, { visit_key: S1 }, { event: 'search_submitted', uuid: uu(T0 + ms),
    props: { $host: 'buybusinessclass.com' }, chain: '' }, 'tab-a');
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  failA = true;
  next(5000);   // A's row in its memory alone
  failA = false;
  if (withValue) st.setItem(KA, '0');   // another tab's value, a contact of S1 written nowhere
  failLook = failing;
  next(6000);
  failLook = false;
  const during = st.getItem(KA);
  next(7000);
  return { during, after: st.getItem(KA), fresh: readOn(st, namingS1) };
};
const lookRuns = [[true, true], [false, false], [false, true]].map(([v, f]) => lookFails(v, f));
const rowCodes = (x) => (x === null || x === '0' || x === '1' ? x : JSON.parse(x).ev.length);
const lookFailsOk = lookRuns[0].during === '0' && lookRuns[0].after === '0' && lookRuns[0].fresh === null
  && rowCodes(lookRuns[1].during) === 7 && lookRuns[1].fresh !== null && lookRuns[1].fresh.eligible === true
  && rowCodes(lookRuns[2].during) === 5 && rowCodes(lookRuns[2].after) === 8 && lookRuns[2].fresh !== null
  && lookRuns[2].fresh.eligible === true;
// The reviewer's case after round 30: A starts S1, writes S1's mark (BORN) for S1's first own row, cannot write that
// row, and its look at it, to remove the mark, fails: the mark stays, A's own, and A gives no visit meanwhile, as when
// the mark's removal fails (bornAlone). Once the storage works again A's next event writes the first row and A's row,
// and a fresh read gives the visit; on 4edbdf6 the mark read as a row a contact removed, and S1 was never scored.
// Controls: with the look working the same, the mark kept (round 43: before, the mark went, and A read its memory
// meanwhile), and the next event writes the first row; with another tab's value at its key meanwhile (a contact of
// S1 written nowhere), the mark and the value keep S1 unwritten, and no read gives the visit (CodeRabbit #321)
const unfinishedFirst = (lookFails, valueBetween) => {
  const st = memoryStorage();
  let failing = true;
  let justFailed = false;   // the look right after a failed write of S1's own row fails, once
  const aView = { removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; },
    getItem: (k) => {
      if (justFailed && lookFails && k === KS1S) { justFailed = false; throw new Error('SecurityError'); }
      return st.getItem(k);
    },
    setItem: (k, x) => {
      if (failing && k === KS1S) { justFailed = true; throw new Error('QuotaExceededError'); }
      st.setItem(k, x);
    } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const marked = st.getItem('gen3_bc|' + S1 + '|!born') !== null;
  const meanwhile = sum(a.snapshotAt(15));
  failing = false;
  if (valueBetween) st.setItem(KC, '0');
  feed(a, { visit_key: S1 }, { event: 'search_submitted', uuid: uu(T0 + 3000), props: { $host: 'buybusinessclass.com' },
    chain: '' }, 'tab-a');
  return { marked, meanwhile, head: st.getItem(KS1S) !== null, fresh: readOn(st, namingS1) };
};
const unfinishedRuns = [[true, false], [false, false], [true, true]].map(([f, v]) => unfinishedFirst(f, v));
const unfinishedOk = unfinishedRuns[0].marked && unfinishedRuns[0].meanwhile === null && unfinishedRuns[0].head
  && unfinishedRuns[0].fresh !== null && unfinishedRuns[0].fresh.eligible === true
  && unfinishedRuns[0].fresh.seq === 'V:0 s:1 s:2 s:3'
  && unfinishedRuns[1].marked && unfinishedRuns[1].meanwhile === null
  && unfinishedRuns[1].head && unfinishedRuns[1].fresh !== null
  && unfinishedRuns[1].fresh.seq === 'V:0 s:1 s:2 s:3'
  && unfinishedRuns[2].marked && unfinishedRuns[2].meanwhile === null && !unfinishedRuns[2].head
  && unfinishedRuns[2].fresh === null;
const markedOverOk = unfinishedOk && lookFailsOk && markedRuns[0].snap === null && markedRuns[0].fresh === null
  && markedRuns[1].snap === null
  && markedRuns[2].snap !== null && markedRuns[2].snap.eligible === true
  && markedRuns[2].snap.seq === 'V:0 s:1 s:2 s:3 s:4 s:5'
  && markedBeside.legacyKept && markedBeside.fresh === null && markedBeside.a === null
  && markedUnborn.head === null && markedUnborn.mark && markedUnborn.fresh !== null
  && markedUnborn.fresh.sid === 'legacy-session' && JSON.stringify(markedUnborn.a) === JSON.stringify(markedUnborn.fresh);
// The reviewer's case after round 20: B's first event, a contact at 5 s, is written in its code's row, but B's own row
// only in B's memory; C's contact of that code at 20 s leaves the earlier one there. A fresh read finds the contact at
// 5 s: not eligible at 15 s. On bc1f04d C's contact took its place, and the read was eligible at 15 s. Control: C's
// contact alone, eligible at 15 s and not at 20 s; neither visit scored (CodeRabbit #321).
const firstOfCode = (withB) => {
  const st = memoryStorage();
  const host = { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' };
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 },
    { event: '$pageview', uuid: uu(T0), props: host, chain: '' }, 'tab-a');
  if (withB) {
    const KB = 'gen3_bc|' + S1 + '|tab-b';
    const bView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
      get length() { return st.length; },
      setItem: (k, x) => { if (k === KB) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
    feed(G.createGen3Tracker(null, vocab, { storage: bView, now: LATE }), { visit_key: S1 },
      { event: 'quote_form_submitted', uuid: uu(T0 + 5000), props: host, chain: '' }, 'tab-b');
  }
  const c = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  feed(c, { visit_key: S1 }, { event: '$pageview', uuid: uu(T0 + 10000), props: host, chain: '' }, 'tab-c');
  feed(c, { visit_key: S1 }, { event: 'quote_form_submitted', uuid: uu(T0 + 20000), props: host, chain: '' }, 'tab-c');
  const r = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  return { at15: r.eligibleAt(15), at20: r.eligibleAt(20), snap: sum(r.snapshotAt(15)), held: st.getItem(KD1) };
};
const firstRunsOfCode = [true, false].map(firstOfCode);
const firstOfCodeOk = firstRunsOfCode[0].at15 === false && JSON.parse(firstRunsOfCode[0].held).ev[0][0] === uu(T0 + 5000)
  && firstRunsOfCode[0].snap !== null && firstRunsOfCode[0].snap.eligible === false
  && firstRunsOfCode[1].at15 === true && firstRunsOfCode[1].at20 === false
  && firstRunsOfCode[1].snap !== null && firstRunsOfCode[1].snap.eligible === false;
// The reviewer's case: C's contact row cannot be written (C's write of it fails; the room kept for a new session's row
// stays), while C's writes of its row succeed. S1's own row is removed, C's row is written with the contact, and the
// read gives no visit, with the listing whole or missing C's row; also after A's next event, which does not write S1's
// own row again, and whose row stays in A's memory, as no session's row names A now. Control: the same with C's contact
// row written, and A's next event written (CodeRabbit #321)
const failsContact = (inner) => ({ getItem: (k) => inner.getItem(k), removeItem: (k) => inner.removeItem(k),
  key: (i) => inner.key(i), get length() { return inner.length; },
  setItem: (k, x) => {
    if (k === KD1) {
      const e = new Error('the quota is full'); e.name = 'QuotaExceededError'; throw e;
    }
    inner.setItem(k, x);
  } });
const headFailed = (failing) => {
  const st = memoryStorage();
  made(5, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
  const c = G.createGen3Tracker(null, vocab, { storage: failing ? failsContact(st) : st, now: LATE });
  feed(c, { visit_key: S1 }, { event: '$pageview', uuid: uu(T0 + 2000, 6),
    props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' }, 'tab-c');
  const cStored = st.getItem(KC) !== null;
  const roomBefore = st.getItem(ROOM_KEY) !== null;
  feed(c, { visit_key: S1 }, contactC, 'tab-c');
  const read = () => [st, listingOnly(st, [KA])].map((x) => sum(G.createGen3Tracker(namingS1, vocab, { storage: x, now: LATE }).snapshotAt(15)));
  const first = read();
  const aNext = later(made(5, -1).events[4], 1000);
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, aNext, 'tab-a');
  const head = st.getItem(KS1S);
  return { first, next: read(), cStored, roomBefore, room: st.getItem(ROOM_KEY) !== null, head,
    errors: c.diagnostics().storageErrors,
    cContact: st.getItem(KC) !== null && st.getItem(KC).indexOf(contactC.uuid) >= 0,
    contactRow: st.getItem(KD1) !== null, aGrew: st.getItem(KA).indexOf(aNext.uuid) >= 0 };
};
const [failedHead, writtenHead] = [true, false].map(headFailed);
const contactFailOk = failedHead.cStored && failedHead.roomBefore && failedHead.room && failedHead.head === null
  && failedHead.cContact && !failedHead.contactRow && failedHead.errors === 1 && !failedHead.aGrew
  && failedHead.first.concat(failedHead.next).every((x) => x === null)
  && writtenHead.cStored && writtenHead.contactRow && writtenHead.head !== null && writtenHead.cContact
  && writtenHead.errors === 0 && writtenHead.aGrew
  && writtenHead.first.concat(writtenHead.next).every((x) => x !== null && x.sid === S1 && x.eligible === false);
// ... and a row without a contact that the listing misses: B's codes reach the visit all the same, read by B's key, so
// the features are those of the whole visit (CodeRabbit #321)
const nonContact = (() => {
  const st = memoryStorage();
  const evs = made(5, -1).events;
  evs.slice(0, 2).forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
  evs.slice(2).forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, 'tab-b'));
  return [st, listingOnly(st, [KA])].map((x) => sum(G.createGen3Tracker(namingS1, vocab, { storage: x, now: LATE }).snapshotAt(15)));
})();
const nonContactOk = nonContact[0] !== null && nonContact[0].seq.split(' ').length === 5
  && JSON.stringify(nonContact[1]) === JSON.stringify(nonContact[0]);
// A row S1's own row names that was never stored: C named itself, and the writes of its row fail (its codes stay in
// its memory, and C may be closed then). The read gives the visit the storage holds, without C's codes, rather than no
// visit for as long as C's row is not there; once C's row is written, the visit is whole (CodeRabbit #321)
const namedAbsent = (() => {
  const st = memoryStorage();
  made(5, -1).events.slice(0, 3).forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
  const cWrites = { fail: true };
  const cView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (cWrites.fail && k.indexOf('gen3_bc|') === 0 && !isOwnKey(k)) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  const c = G.createGen3Tracker(null, vocab, { storage: cView, now: LATE });
  made(5, -1).events.slice(3).forEach((e) => feed(c, { visit_key: S1 }, e, 'tab-c'));
  const read = () => sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15));
  const missing = { named: JSON.parse(st.getItem(KS1S)).tabs, stored: st.getItem(KC) !== null, snap: read() };
  cWrites.fail = false;
  feed(c, { visit_key: S1 }, later(made(5, -1).events[4], 1000), 'tab-c');
  return { missing, whole: read() };
})();
const namedAbsentOk = JSON.stringify(namedAbsent.missing.named) === '["tab-a","tab-c"]' && !namedAbsent.missing.stored
  && namedAbsent.missing.snap !== null && namedAbsent.missing.snap.sid === S1 && namedAbsent.missing.snap.eligible
  && namedAbsent.missing.snap.seq === 'V:0 s:1 s:2'
  && namedAbsent.whole !== null && namedAbsent.whole.seq.split(' ').length === 6;
// A contact made during the read in a row the read has already read: tab A captures its contact while the read takes
// C's row by its key (the listing missed it). The read's last look at S1's own row holds the contact: not eligible
// (CodeRabbit #321)
const duringByKey = (() => {
  const st = memoryStorage();
  const at = (e, tab) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, tab);
  made(5, -1).events.slice(0, 3).forEach((e) => at(e, 'tab-a'));
  made(5, -1).events.slice(3).forEach((e) => at(e, 'tab-c'));
  let armed = true;
  const view = Object.assign(listingOnly(st, [KA]), {
    getItem: (k) => { if (k === KC && armed) { armed = false; at(contactA, 'tab-a'); } return st.getItem(k); } });
  return { snap: sum(G.createGen3Tracker(namingS1, vocab, { storage: view, now: LATE }).snapshotAt(15)), fired: !armed };
})();
const duringByKeyOk = duringByKey.fired && duringByKey.snap !== null && duringByKey.snap.eligible === false
  && duringByKey.snap.seq.indexOf('D:6') >= 0;
// A tab whose rows are in its memory alone (its writes fail), and then, written by another script, an S1 own row without
// tabs: no visit, not one made from those rows; with an S1 own row whose list of tabs is empty, the tab reads its rows
// (CodeRabbit #321)
const memoryBeside = (head) => {
  const st = memoryStorage();
  const m = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(st), now: LATE });
  made(3, -1).events.forEach((e) => feed(m, { visit_key: S1 }, e, 'tab-m'));
  st.setItem(KS1S, head);
  return sum(m.snapshotAt(15));
};
const noTabsOk = memoryBeside(JSON.stringify({ start: null, first: {}, ev: [] })) === null
  && memoryBeside(JSON.stringify({ start: null, first: {}, ev: [], tabs: [] })) !== null;
// A new session's own row alone moves no visit on, nor does its contact row: tab B starts S2, names itself in S2's own
// row, and cannot write its row (its writes of rows fail). Tab A, still on S1, stores its next event of S1, S1's rows
// stay, and a reader reads and scores S1. Once B's row is written, S1's rows go, A's next event of S1 is left out, the
// reader reads S2, and a contact in B's row ends S2's eligibility (CodeRabbit #321)
const headOnly = memoryStorage();
const onS1o = G.createGen3Tracker(namingS1, vocab, { storage: headOnly, now: LATE });
made(5, -1).events.forEach((e) => feed(onS1o, { visit_key: S1 }, e, 'tab-a'));
const bWrites = { fail: true };
const bView = { getItem: (k) => headOnly.getItem(k), removeItem: (k) => headOnly.removeItem(k), key: (i) => headOnly.key(i),
  get length() { return headOnly.length; },
  setItem: (k, x) => {
    if (bWrites.fail && k.indexOf('gen3_bc|') === 0 && !isOwnKey(k)) throw new Error('QuotaExceededError');
    headOnly.setItem(k, x);
  } };
const onS2o = G.createGen3Tracker(null, vocab, { storage: bView, now: LATE });
feed(onS2o, { visit_key: S2 }, s2First, 'tab-b');
const s2HeadAlone = headOnly.getItem(headKey(S2)) !== null && rowsOf(headOnly, S2) === 0;
feed(onS1o, { visit_key: S1 }, later(made(5, -1).events[2], 3600000 + 60000), 'tab-a');   // after B's first event
const keptOn = { s1: rowsOf(headOnly, S1), seq: onS1o.sequence(), sid: (onS1o.snapshotAt(15) || {}).sid, ok: scoreable(onS1o, S1) };
bWrites.fail = false;
feed(onS2o, { visit_key: S2 }, later(made(8, -1).events[1], 3600000), 'tab-b');   // B's row is written now
feed(onS1o, { visit_key: S1 }, later(made(5, -1).events[3], 3600000 + 120000), 'tab-a');
const s2Written = { s1: rowsOf(headOnly, S1), s1Head: headOnly.getItem(headKey(S1)), s2: rowsOf(headOnly, S2),
  snap: sum(onS1o.snapshotAt(15)), seq: onS1o.sequence(), bSeq: onS2o.sequence() };
feed(onS2o, { visit_key: S2 }, later(contactA, 3600000), 'tab-b');
const vetoed = sum(onS1o.snapshotAt(15));
// ... and a new session whose first event is a contact: its own row and its contact row are written, its tab's row is
// not. S1 stays the visit, read and scored, and A's next event of S1 is stored (CodeRabbit #321). The contact comes as
// S2 begins (FRESH_MS, round 27).
const failsTabRows = (inner) => ({ getItem: (k) => inner.getItem(k), removeItem: (k) => inner.removeItem(k),
  key: (i) => inner.key(i), get length() { return inner.length; },
  setItem: (k, x) => { if (k.indexOf('gen3_bc|') === 0 && !isOwnKey(k)) throw new Error('QuotaExceededError'); inner.setItem(k, x); } });
const contactFirst = (() => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  feed(G.createGen3Tracker(null, vocab, { storage: failsTabRows(st), now: LATE }), { visit_key: S2 }, later(contactA, 3600000 - 3000), 'tab-b');
  const s2Own = st.getItem(contactKey(S2, 'D')) !== null && st.getItem(headKey(S2)) !== null && rowsOf(st, S2) === 0;
  feed(a, { visit_key: S1 }, later(made(5, -1).events[2], 3600000 + 60000), 'tab-a');
  return { s2Own, s1: rowsOf(st, S1), seq: a.sequence(), sid: (a.snapshotAt(15) || {}).sid, ok: scoreable(a, S1),
    reader: sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)) };
})();
// A tab whose writes of its row and of the session's own row fail, while its contact row is written: it reads its own
// visit from its memory, beside that contact row, not no visit (CodeRabbit #321)
const contactOnly = (() => {
  const st = memoryStorage();
  const view = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (!/\|![DUHO]$/.test(k)) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const m = G.createGen3Tracker(namingS1, vocab, { storage: view, now: LATE });
  made(4, 3).events.forEach((e) => feed(m, { visit_key: S1 }, e, 'tab-m'));
  return { stored: storedKeys(st), seq: m.sequence(), snap: sum(m.snapshotAt(15)) };
})();
const headAloneOk = s2HeadAlone && keptOn.s1 === 1 && keptOn.seq.split(' ').length === 6 && keptOn.sid === S1 && keptOn.ok
  && s2Written.s1 === 0 && s2Written.s1Head === null && s2Written.s2 === 1 && s2Written.snap.sid === S2 && s2Written.snap.eligible
  && s2Written.seq === s2Written.bSeq && vetoed.sid === S2 && vetoed.eligible === false
  && contactFirst.s2Own && contactFirst.s1 === 1 && contactFirst.seq.split(' ').length === 6 && contactFirst.sid === S1
  && contactFirst.ok && contactFirst.reader !== null && contactFirst.reader.sid === S1 && contactFirst.reader.eligible
  && JSON.stringify(contactOnly.stored) === JSON.stringify([KD1]) && contactOnly.seq === 'V:0 s:1 s:2 D:3'
  && contactOnly.snap !== null && contactOnly.snap.eligible === false;
// S1's contact row of a code holds the earliest contact of that code any tab kept, an earlier one captured after a
// later one among them, never a later one (CodeRabbit #321), and S1's own row names every tab; they go with the
// session's other rows when a newer session's row is written (CodeRabbit #321)
const contactSt = memoryStorage();
const contactAt = (ms, tab) => feed(G.createGen3Tracker(null, vocab, { storage: contactSt, now: LATE }), { visit_key: S1 },
  { event: 'contact_clicked', uuid: uu(ms, 3), props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' }, tab);
made(2, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: contactSt, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
const KO1 = contactKey(S1, 'O');
contactAt(T0 + 9000, 'tab-x');
const firstHeld = JSON.parse(contactSt.getItem(KO1));
contactAt(T0 + 4000, 'tab-y');
const earlierHeld = JSON.parse(contactSt.getItem(KO1));
contactAt(T0 + 12000, 'tab-z');
const allHeld = JSON.parse(contactSt.getItem(KO1));
const allNamed = JSON.parse(contactSt.getItem(KS1S)).tabs;
feed(G.createGen3Tracker(null, vocab, { storage: contactSt, now: LATE }), { visit_key: S2 }, s2First, 'tab-b');
const heldIds = (row) => JSON.stringify(row.ev.map((e) => e[0]));
const everyContactOk = heldIds(firstHeld) === JSON.stringify([uu(T0 + 9000, 3)])
  && heldIds(earlierHeld) === JSON.stringify([uu(T0 + 4000, 3)])
  && heldIds(allHeld) === JSON.stringify([uu(T0 + 4000, 3)])
  && JSON.stringify(allNamed) === JSON.stringify(['tab-a', 'tab-x', 'tab-y', 'tab-z'])
  && contactSt.getItem(KS1S) === null && contactSt.getItem(KO1) === null && rowsOf(contactSt, S1) === 0
  && rowsOf(contactSt, S2) === 1
  && contactSt.getItem(headKey(S2)) !== null;
// The reviewer's race: tabs B and C read S1's own row at once; C writes its contact and its row, naming itself, then B
// writes its older copy of S1's own row, which leaves C out; and a listing misses C's row and still looks whole. C's
// contact is read from its own row by its key: no eligible snapshot without it. Without a contact the read lacks C's
// codes until any tab's next event, C closed or not, names C again from what its listing met; then C's row is read by
// its key, and the visit is whole (CodeRabbit #321)
const staleRace = (cEvent) => {
  const st = memoryStorage();
  const at = (e, tab, storage = st) => feed(G.createGen3Tracker(null, vocab, { storage, now: LATE }), { visit_key: S1 }, e, tab);
  made(3, -1).events.forEach((e) => at(e, 'tab-a'));
  let old = null;
  const bView = { getItem: (k) => {   // B's view of S1's own row stays the one it read before C wrote
    if (k !== KS1S) return st.getItem(k);
    if (old === null) { old = st.getItem(k); at(cEvent, 'tab-c'); }
    return old;
  }, setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
  get length() { return st.length; } };
  at(made(5, -1).events[3], 'tab-b', bView);
  const missC = () => listingOnly(st, storedKeys(st).filter((k) => k !== KC));
  const read = (x) => sum(G.createGen3Tracker(namingS1, vocab, { storage: x, now: LATE }).snapshotAt(15));
  const race = { fired: old !== null, named: JSON.parse(st.getItem(KS1S)).tabs, cStored: st.getItem(KC) !== null,
    snap: read(missC()) };
  at(made(5, -1).events[4], 'tab-a');   // A's next event; C is closed
  return Object.assign(race, { renamed: JSON.parse(st.getItem(KS1S)).tabs, after: read(missC()), whole: read(st) });
};
const cPlain = { event: 'search_submitted', uuid: uu(T0 + 3000, 5), props: { $host: 'buybusinessclass.com' }, chain: '' };
const [raceContact, racePlain] = [contactC, cPlain].map(staleRace);
const staleRaceOk = [raceContact, racePlain].every((r) => r.fired && JSON.stringify(r.named) === '["tab-a","tab-b"]'
    && r.cStored && JSON.stringify(r.renamed) === '["tab-a","tab-b","tab-c"]' && r.whole !== null && r.whole.sid === S1
    && JSON.stringify(r.after) === JSON.stringify(r.whole) && r.whole.seq.split(' ').length === 6)
  && raceContact.snap !== null && raceContact.snap.sid === S1 && raceContact.snap.eligible === false
  && raceContact.snap.seq.indexOf('D:3') >= 0 && raceContact.whole.eligible === false
  && racePlain.snap !== null && racePlain.snap.eligible === true && racePlain.whole.eligible === true;
// A tab named in S1's own row whose row was never stored, with a contact: C names itself and writes its contact row,
// the writes of its row fail, and C closes. The other tabs read the visit the storage holds, A's codes beside C's
// contact, read from its own row: no visit to score, and no error (CodeRabbit #321)
const closedC = (() => {
  const st = memoryStorage();
  const at = (e, tab, storage = st) => feed(G.createGen3Tracker(null, vocab, { storage, now: LATE }), { visit_key: S1 }, e, tab);
  made(5, -1).events.slice(0, 3).forEach((e) => at(e, 'tab-a'));
  const cView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (k === KC) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  at(contactC, 'tab-c', cView);
  at(made(5, -1).events[3], 'tab-a');
  return { named: JSON.parse(st.getItem(KS1S)).tabs, cStored: st.getItem(KC) !== null, contactRow: st.getItem(KD1) !== null,
    snap: sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)) };
})();
const closedOk = closedC.named.indexOf('tab-c') >= 0 && !closedC.cStored && closedC.contactRow && closedC.snap !== null
  && closedC.snap.sid === S1 && closedC.snap.eligible === false && closedC.snap.seq === 'V:0 s:1 s:2 s:3 D:3';
// Tab B's name does not fit in S1's own row: the storage is full (with no room kept, or the room freed and still too
// little). S1's own row stays as it was, B's row stays in B's memory, and the other tabs read S1 as before, not no
// visit; once the storage has space, B's next event names B and stores its row. A contact of B's that cannot be written
// leaves no visit instead, and S1's own row is not written again (CodeRabbit #321)
const keepHead = (bEvent) => {
  const st = memoryStorage();
  const box = { full: false };
  const view = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (box.full && st.getItem(k) !== String(x)) { const e = new Error('the quota is full'); e.name = 'QuotaExceededError'; throw e; }
      st.setItem(k, x);
    } };
  made(3, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: view, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
  const headBefore = st.getItem(KS1S);
  box.full = true;
  const b = G.createGen3Tracker(null, vocab, { storage: view, now: LATE });
  feed(b, { visit_key: S1 }, bEvent, 'tab-b');
  const read = () => sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15));
  const full = { head: st.getItem(KS1S), bStored: st.getItem('gen3_bc|' + S1 + '|tab-b') !== null, snap: read(),
    bSnap: sum(b.snapshotAt(15)) };
  box.full = false;
  feed(b, { visit_key: S1 }, made(5, -1).events[4], 'tab-b');
  return { headBefore, full, head: st.getItem(KS1S), snap: read() };
};
const [headKept, headGone] = [made(5, -1).events[3], contactC].map(keepHead);
const keepHeadOk = headKept.full.head === headKept.headBefore && !headKept.full.bStored && headKept.full.snap !== null
  && headKept.full.snap.sid === S1 && headKept.full.snap.seq === 'V:0 s:1 s:2' && headKept.full.snap.eligible
  && headKept.full.bSnap.seq === 'V:0 s:1 s:2 s:3'
  && JSON.stringify(JSON.parse(headKept.head).tabs) === '["tab-a","tab-b"]' && headKept.snap.seq === 'V:0 s:1 s:2 s:3 s:4'
  && headGone.full.head === null && headGone.full.snap === null && headGone.head === null && headGone.snap === null;
// C's row read by its key (the listing missed it), there but unreadable in each of the ways above, or C's contact row
// so: no visit, never the visit without them; read as they are, the old visit whole (CodeRabbit #321)
const byKeySnap = (how) => sum(G.createGen3Tracker(namingS1, vocab,
  { storage: listingOnly(brokenRow(how), [KA, KS1S, KD1]), now: LATE }).snapshotAt(15));
const brokenContact = (value) => {
  const st = memoryStorage();
  s1Rows.concat([s1Head, [KD1, value]]).forEach(([k, x]) => st.setItem(k, x));
  return sum(G.createGen3Tracker(namingS1, vocab, { storage: listingOnly(st, [KA, KS1S]), now: LATE }).snapshotAt(15));
};
// ... and C's early row so, read by its key as S1's own row names C: no visit; holding a contact before the start, the
// old visit whole (CodeRabbit #321)
const brokenEarly = (value) => {
  const st = memoryStorage();
  s1Rows.concat([s1Head, s1Contact, [earlyKey(S1, 'tab-c'), value]]).forEach(([k, x]) => st.setItem(k, x));
  return sum(G.createGen3Tracker(namingS1, vocab, { storage: listingOnly(st, [KA, KS1S]), now: LATE }).snapshotAt(15));
};
const brokenByKeyOk = ['throws', ...Object.keys(BROKEN)].every((how) => byKeySnap(how) === null) && isWholeS1(byKeySnap('none'))
  && ['{"start":', '[]', JSON.stringify({ start: null, first: {}, ev: [] }),
    JSON.stringify({ start: null, first: {}, ev: [[uu(T0 + 3000, 5), 'O']] }),
    JSON.stringify({ start: null, first: {}, ev: [[uu(T0 + 3000, 5), 'D']], tabs: [] })].every((x) => brokenContact(x) === null)
  && isWholeS1(brokenContact(s1Contact[1]))
  && ['{"start":', JSON.stringify({ start: null, first: {}, ev: [[uu(T0 - 500, 7), 's']] }),
    JSON.stringify({ start: null, first: {}, ev: [[uu(T0 - 500, 7), 'O']], tabs: [] })].every((x) => brokenEarly(x) === null)
  && isWholeS1(brokenEarly(JSON.stringify({ start: null, first: {}, ev: [[uu(T0 - 500, 7), 'O']] })));
// The tab that moves the visit on removes S1's own row first, then S1's contact rows, the early rows among them (of a
// tab S1's own row names, read before it goes, and of one only the listing gives), then S1's tabs' rows, and S1's marks
// last, its publication's (PUB), its first own row's claim (CLAIM), then its own row's (BORN) (retire) (CodeRabbit #321)
const removals = [];
const retiring = memoryStorage();
twoS1(retiring);
const earlyO = JSON.stringify({ start: null, first: {}, ev: [[uu(T0 - 500, 7), 'O']] });
retiring.setItem(earlyKey(S1, 'tab-c'), earlyO);
retiring.setItem(earlyKey(S1, 'tab-x'), earlyO);
feed(G.createGen3Tracker(null, vocab, { storage: { getItem: (k) => retiring.getItem(k), setItem: (k, x) => retiring.setItem(k, x),
  key: (i) => retiring.key(i), get length() { return retiring.length; },
  removeItem: (k) => { if (retiring.getItem(k) !== null) removals.push(k); retiring.removeItem(k); } }, now: LATE }),
{ visit_key: S2 }, s2First, 'tab-b');
// ... also when that tab's listing misses S1's own row, its contact row and the early row of a tab S1's own row names:
// they go, by their keys (CodeRabbit #321)
const missedRetire = memoryStorage();
twoS1(missedRetire);
missedRetire.setItem(earlyKey(S1, 'tab-c'), earlyO);
feed(G.createGen3Tracker(null, vocab, { storage: listingOnly(missedRetire,
  storedKeys(missedRetire).filter((k) => k !== KS1S && k !== KD1 && k !== earlyKey(S1, 'tab-c'))), now: LATE }),
{ visit_key: S2 }, s2First, 'tab-b');
const retireOk = removals.length === 9 && removals[0] === KS1S && removals[1] === KD1
  && removals[2] === earlyKey(S1, 'tab-c') && removals[3] === earlyKey(S1, 'tab-x')
  && removals.slice(4, 6).sort().join() === [KA, KC].sort().join() && removals[6] === 'gen3_bc|' + S1 + '|!pub'
  && removals[7] === 'gen3_bc|' + S1 + '|!claim' && removals[8] === 'gen3_bc|' + S1 + '|!born'
  && rowsOf(retiring, S2) === 1
  && missedRetire.getItem(KS1S) === null && missedRetire.getItem(KD1) === null
  && missedRetire.getItem(earlyKey(S1, 'tab-c')) === null && rowsOf(missedRetire, S1) === 0
  && rowsOf(missedRetire, S2) === 1;
// A contact made while the read takes its last look at S1's own row, after it has read the contact rows: tab A
// captures it then, and the read reads the contact rows once more, last: not eligible (CodeRabbit #321)
const duringLast = (() => {
  const st = memoryStorage();
  const at = (e, tab) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, tab);
  made(5, -1).events.forEach((e) => at(e, 'tab-a'));
  let contactsRead = false;
  let fired = false;
  const view = { getItem: (k) => {
    if (/\|![DUHO]$/.test(k)) contactsRead = true;
    else if (k === KS1S && contactsRead && !fired) { fired = true; at(contactA, 'tab-a'); }
    return st.getItem(k);
  }, setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
  get length() { return st.length; } };
  const snap = sum(G.createGen3Tracker(namingS1, vocab, { storage: view, now: LATE }).snapshotAt(15));
  return { fired, snap };
})();
const duringLastOk = duringLast.fired && duringLast.snap !== null && duringLast.snap.eligible === false
  && duringLast.snap.seq.indexOf('D:6') >= 0;
// An empty or blank viewport width is none, as the export reads it (HogQL's toFloat gives NULL), not 0: the visit's
// field, what the page sends and the feature; a width of 0, or one given as text, is that number (CodeRabbit #321)
const widthOf = (vw) => {
  const t = G.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: LATE });
  feed(t, { visit_key: 'vw' }, { event: '$pageview', uuid: uu(T0),
    props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/', $viewport_width: vw }, chain: '' }, 'tab-a');
  return { kept: t.visitStatic().viewport_width, sent: t.scoringStatic().viewport_width, feature: t.featuresAt(15).viewport_width };
};
// ... and the width of the static fields, as staticFeatures reads it, follows the one grammar of the ONNX adapters
// (onnx/tests/number_strings.json, which gen3_features.static_features passes in onnx/tests/test_python.py): "0x186"
// and "3_90" are no width, where Number() read the first as 390 (CodeRabbit #321)
const NUMBER_STRINGS = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'onnx', 'tests', 'number_strings.json'),
  'utf8')).cases;
const staticWidth = (vw) => G.staticFeatures({ start_unix: 1796585132, viewport_width: vw }, vocab).viewport_width;
// the model's input for it: no number float32 cannot hold ("1e39"), as gen3_onnx.js toModelInput gives
const asInput = (x) => (typeof x === 'number' && Math.abs(x) <= 3.4028234663852886e38 ? x : NaN);
const staticWidthBad = NUMBER_STRINGS.filter(([text, want]) => (want === null
  ? !Number.isNaN(asInput(staticWidth(text))) : asInput(staticWidth(text)) !== want));
const widthOk = ['', '  '].every((vw) => widthOf(vw).kept === null && widthOf(vw).sent === null && Number.isNaN(widthOf(vw).feature))
  && widthOf(0).kept === 0 && widthOf(0).sent === 0 && widthOf(0).feature === 0
  && widthOf(390).kept === 390 && widthOf('390').kept === 390 && widthOf('390').feature === 390
  && NUMBER_STRINGS.length > 0 && staticWidthBad.length === 0 && Number.isNaN(staticWidth(null))
  && staticWidth(390) === 390 && staticWidth(true) === 1;
if (staticWidthBad.length) console.log('widths the static fields read off the grammar', JSON.stringify(staticWidthBad));
// ... and so does the width a tab keeps from the visit's first event (staticOf: visitStatic(), scoringStatic()), cut to
// whole pixels, the model's input for each case the shared one cut: "0x186" and "3_90" are no width there either, where
// Number() read the first as 390 (CodeRabbit #321); gen3/onnx/tests/test_python.py checks Visit.static() the same
const sameNumber = (x, y) => (Number.isNaN(y) ? Number.isNaN(x) : x === y);
const capturedWidthBad = NUMBER_STRINGS.filter(([text, want]) => {
  const got = widthOf(text);
  return !sameNumber(asInput(got.kept === null ? NaN : got.kept), want === null ? NaN : Math.trunc(want))
    || got.sent !== got.kept;
});
if (capturedWidthBad.length) console.log('widths a tab keeps off the grammar', JSON.stringify(capturedWidthBad));
const capturedWidthOk = capturedWidthBad.length === 0 && widthOf('0x186').kept === null && widthOf('3_90').kept === null
  && widthOf(' 390.9 ').kept === 390;
// Two tabs that stored one start, the same uuid, with other first-event fields (two copies of the start event, its
// device another in each): the read gives no snapshot, whichever row the storage lists first; before, it took the
// fields of the row it listed first, Desktop or Mobile by the order (CodeRabbit #321, round 48). Control: the same
// fields in both rows give the visit, the same in both orders; one row's start the earlier gives its fields; and a
// tie of two later rows listed before a third tab's earlier start leaves that start's visit (the tie no longer the
// start)
function startsIn(starts) {   // [tab, device, ms after T0], in the order the tabs store their rows
  const st = memoryStorage();
  const v = { visit_key: sidAt(T0 - 2000) };
  const events = made(5, -1).events;
  const tabs = {};
  starts.forEach(([tab]) => { tabs[tab] = tabs[tab] || G.createGen3Tracker(null, vocab, { storage: st, now: LATE }); });
  starts.forEach(([tab, device, ms]) => feed(tabs[tab], v, Object.assign({}, events[0], { uuid: uu(T0 + ms),
    props: Object.assign({}, events[0].props, { $device_type: device }) }), tab));
  events.slice(1).forEach((e) => feed(tabs[starts[0][0]], v, e, starts[0][0]));
  const snap = G.createGen3Tracker(null, vocab, { storage: st, now: LATE }).snapshotAt(15);
  return snap === null ? null : JSON.stringify([snap.seq, snap.static.device]);
}
const tiedStart = (devices, aFirst, bLater) => {
  const rows = [['tab-a', devices[0], 0], ['tab-b', devices[1], bLater ? 1 : 0]];
  return startsIn(aFirst ? rows : rows.reverse());
};
const tiedStartOk = tiedStart(['Desktop', 'Mobile'], true) === null && tiedStart(['Desktop', 'Mobile'], false) === null
  && tiedStart(['Desktop', 'Desktop'], true) !== null
  && tiedStart(['Desktop', 'Desktop'], true) === tiedStart(['Desktop', 'Desktop'], false)
  && JSON.parse(tiedStart(['Desktop', 'Desktop'], true))[1] === 'Desktop'
  && JSON.parse(tiedStart(['Desktop', 'Mobile'], false, true) || '[]')[1] === 'Desktop'
  && JSON.parse(tiedStart(['Mobile', 'Desktop'], true, true) || '[]')[1] === 'Mobile'
  && JSON.parse(startsIn([['tab-b', 'Mobile', 1], ['tab-c', 'Tablet', 1], ['tab-a', 'Desktop', 0]]) || '[]')[1]
    === 'Desktop';
if (!tiedStartOk) {
  console.log('a start two tabs stored with other fields',
    [true, false].map((a) => tiedStart(['Desktop', 'Mobile'], a)),
    tiedStart(['Desktop', 'Desktop'], true), tiedStart(['Desktop', 'Mobile'], false, true),
    startsIn([['tab-b', 'Mobile', 1], ['tab-c', 'Tablet', 1], ['tab-a', 'Desktop', 0]]));
}
const ownSessionOk = legacyOk && quotaOk && plainOk && byHandOk && heldOk && racedOk && tiedStartOk
  && goneS1.s1Keys === 0
  && !goneS1.s1Head
  && goneS1.snap.sid === S2 && !scoreable(goneS1.a, S1) && goneS1.a.sequence().split(' ').length === 8
  && keptS1.s1Keys === 1 && keptS1.s1Head && keptS1.snap.sid === S1 && scoreable(keptS1.a, S1) && keptS1.a.sequence().split(' ').length === 6
  && memS1.s1Keys === 0 && memS1.snap.sid === S2 && memS1.snap.eligible === true && !scoreable(memS1.a, S1)
  && memOnly.s1Keys === 0 && memOnly.snap.sid === S1 && scoreable(memOnly.a, S1)
  && lateUnnamed.s1Keys === 0 && !lateUnnamed.s1Head && lateUnnamed.snap.sid === S2;
const idOrderOk = keptById && onS3.sequence().split(' ').length === 3 && onS2.sequence() === onS3.sequence()
  && ownSessionOk;
// the time since the last code is from the latest one, whatever order the codes come in (test_encode_event.py: same)
const since = (toks) => G.dynamicFeatures(toks, 15, vocab).t_since_last;
const recencyOk = since([['V', 15], ['K', 0]]) === 0 && since([['K', 0], ['V', 15]]) === 0
  && since([['V', 0], ['K', 4.1]]) === 15 - 4.1 && since([]) === 15;
console.log(`tracker edges: inherited field names are Fx, and a trigger gives a code the service takes ${fieldOk}; `
  + `a contact after the 200th code ${capOk}; `
  + `events seen twice, and ids in either case, ${dedupeOk}; failed storage writes ${storageOk}; mixed hosts ${mixedOk}; `
  + `codes before the start and out of order ${keptOk}; a session another tab started ${sessionOk}; `
  + `an event of the ended session after it ${staleOk}; a newer session over rows kept in memory ${fallbackOk}; `
  + `sessions ordered by their ids, an event of the ended one captured late, in the tab still on it too, its rows `
  + `kept in memory while posthog-js names it, a new session whose first write failed, ids that are not UUIDv7, `
  + `those given by hand with '|' or '%' read back whole, a row of `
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
// The text a tab's storage holds, its rows, with the tracker's own random ids (randomId: a row's gen, a claim's token,
// 32 hex digits) left out: the checks below look in it for an address or a phone number, and an id that held "555" or
// "0123" by chance failed them, in about one run in twenty
const storedText = (st) => storedKeys(st).map((k) => st.getItem(k)).join('\n').replace(/[0-9a-f]{32}/g, '#id');
const firstUrl = (url) => {   // a tab whose first event has this URL: the tracker, the text its storage holds, the storage
  const st = memoryStorage();
  const t = G.createGen3Tracker(null, vocab, { storage: st });
  feed(t, { visit_key: 'url' }, { event: '$pageview', uuid: uu(T0),
    props: { $host: 'buybusinessclass.com', $current_url: url }, chain: '' }, 'tab-a');
  return { t, text: storedText(st), st };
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
// A newer session's tab row in a tab's memory alone (its write failed) does not leave out a late event of the older
// session there: a fresh tab reads the older session, which then holds that contact, and is not scored; once the newer
// row is in the shared storage, the late event is left out as before, and no contact row of the older session is written
// (CodeRabbit #321)
function failingKeys(inner, fails) {   // a tab's view of the storage whose writes of the keys `fails` names throw
  return { getItem: (k) => inner.getItem(k), removeItem: (k) => inner.removeItem(k), key: (i) => inner.key(i),
    get length() { return inner.length; },
    setItem: (k, x) => { if (fails(k)) throw new Error('QuotaExceededError'); inner.setItem(k, x); } };
}
const lateS1Contact = Object.assign({}, made(5, 4).events[4], { uuid: uu(T0 + 4500) });
const vetoRun = (s2Shared) => {
  const st = memoryStorage();
  made(4, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
  const x = G.createGen3Tracker(null, vocab, {
    storage: failingKeys(st, (k) => !s2Shared && k === 'gen3_bc|' + S2 + '|tab-x'), now: LATE });
  feed(x, { visit_key: S2 }, s2First, 'tab-x');
  feed(x, { visit_key: S1 }, lateS1Contact, 'tab-x');
  const fresh = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  return { snap: sum(fresh.snapshotAt(15)), d: st.getItem(contactKey(S1, 'D')), own: (x.snapshotAt(15) || {}).sid };
};
const vetoHeld = vetoRun(false);
const vetoShared = vetoRun(true);
const sharedVetoOk = vetoHeld.snap !== null && vetoHeld.snap.sid === S1 && vetoHeld.snap.eligible === false
  && vetoHeld.d !== null && vetoHeld.own === S2
  && vetoShared.snap !== null && vetoShared.snap.sid === S2 && vetoShared.d === null;
// A read takes no visit from a session whose rows changed under it in ways a listing cannot show: a named tab's row
// stored after the read looked for it and found none; the session's own row naming, at the read's last look, a tab it
// did not name at the first (whose rows, an early contact row among them, the read did not take); and the session's own
// row appearing during a read that began without one, beside a tab whose rows are in its memory alone, with a contact
// before every start its tab knew in the new tab's early row. Each time the next read takes the visit whole (CodeRabbit
// #321)
function triggerOn(inner, key, nth, act) {   // the storage, whose nth read of `key` after arm() runs act() after it reads
  let n = 0; let armed = false;
  const view = { getItem: (k) => {
    const x = inner.getItem(k);
    if (armed && k === key) { n += 1; if (n === nth) { armed = false; act(); } }
    return x;
  }, setItem: (k, x) => inner.setItem(k, x), removeItem: (k) => inner.removeItem(k), key: (i) => inner.key(i),
  get length() { return inner.length; } };
  return { view, arm: () => { armed = true; n = 0; } };
}
const codeAt = (ms, tab) => ({ event: 'search_submitted', uuid: uu(ms), chain: '',
  props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' } });
// `unstored`: C's row never stored (its write fails), so no key of C comes during the read (CodeRabbit #321, round 39)
const midRead = (how, look = (r) => sum(r.snapshotAt(15)), unstored = false) => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const c = G.createGen3Tracker(null, vocab, {
    storage: failingKeys(st, (k) => unstored && k === 'gen3_bc|' + S1 + '|tab-c'), now: LATE });
  let act;
  let key = 'gen3_bc|' + S1 + '|tab-c';
  let nth = 1;
  if (how === 'row') {
    // C named itself before its row was stored; its row, a code at 5 s, is stored right after the read looked for it
    const head = JSON.parse(st.getItem(headKey(S1)));
    st.setItem(headKey(S1), JSON.stringify(Object.assign(head, { tabs: head.tabs.concat(['tab-c']) })));
    act = () => feed(c, { visit_key: S1 }, codeAt(T0 + 5000), 'tab-c');
  } else {
    // C names itself and stores its row, a code at 5 s, right after the read's first look at the session's own row
    // (the whole read's are the first two of that key: its read of each key listed, and its check that each is still
    // there; the read's own look is the third)
    key = headKey(S1);
    nth = 3;
    act = () => feed(c, { visit_key: S1 }, codeAt(T0 + 5000), 'tab-c');
  }
  const t = triggerOn(st, key, nth, act);
  const r = G.createGen3Tracker(namingS1, vocab, { storage: t.view, now: LATE });
  t.arm();
  const during = look(r);
  return { during, after: look(r) };
};
const rowMid = midRead('row');
const headMid = midRead('head');
// ... and a contact captured before the read began, written to an early row the read found, after its last contact
// pass read that row: C's early row holds a contact at -1 s, before the visit's start, and C, its own row's write
// failing, adds one at 5 s there as the read's second pass has read it. The read found the key, and took the visit
// eligible at 15 s without that contact; it reads the rows it found once more, last, and gives no visit (CodeRabbit
// #321, round 49). Controls: the same read with no write gives the visit eligible, its -1 s contact before the start,
// and so does one whose write adds a contact from after the read began; the next read has the contact, not eligible
const earlyMid = (added) => {
  const st = memoryStorage();
  const before = { start: null, first: {}, ev: [[uu(T0 - 1000, 9), 'O']] };
  plainRows.concat([[KS1S, unnamedHead], [earlyKey(S1, 'tab-c'), JSON.stringify(before)]])
    .forEach(([k, x]) => st.setItem(k, x));
  const plain = sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15));
  const write = () => st.setItem(earlyKey(S1, 'tab-c'), JSON.stringify(Object.assign({}, before,
    { ev: before.ev.concat([[added, 'O']]) })));
  // right after the read of C's early row by the read's second contact pass, its fourth: the listing's read and its
  // look that the key is still there, then the two passes
  const t = triggerOn(st, earlyKey(S1, 'tab-c'), 4, write);
  t.arm();
  const during = sum(G.createGen3Tracker(namingS1, vocab, { storage: t.view, now: LATE }).snapshotAt(15));
  return { plain, during, after: sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)) };
};
const lateEarly = earlyMid(uu(T0 + 5000, 9));
const afterReadEarly = earlyMid(uu(LATE() + 5000, 9));
// ... and one at the uuid of a code the read took from C's own row (a forwarded event recorded first as that code): its
// pair is new, and the read gives no visit; read by its uuid alone, it passed, the visit eligible without the contact
// (CodeRabbit #321, round 50)
const sameUuidEarly = earlyMid(uu(T0 + 3000, 5));
const earlyMidOk = [lateEarly, afterReadEarly].every((x) => x.plain !== null && x.plain.eligible
  && x.plain.seq === wholePlain.seq)
  && lateEarly.during === null && lateEarly.after !== null && !lateEarly.after.eligible
  && lateEarly.after.seq === `${wholePlain.seq} O:5`
  && JSON.stringify(afterReadEarly.during) === JSON.stringify(afterReadEarly.plain)
  && sameUuidEarly.plain !== null && sameUuidEarly.plain.eligible && sameUuidEarly.during === null;
// ... and C named during the read with its row never stored: the read's last listing meets no key of C, so only its
// last look at the session's own row, which names C by then, gives no visit; the next read gives the visit as stored,
// without C. Since round 39 that listing meets C's row when it is stored (headMid), so this keeps the look at the
// session's own row tested alone (CodeRabbit #321)
const headMidUnstored = midRead('head', undefined, true);
// ... and a read that is no score's (sequence(), with no time the read began): C's row stored after the read looked
// for it, whatever it holds, gives no visit either (CodeRabbit #321)
const rowMidSeq = midRead('row', (r) => {
  const toks = r.tokens();
  return toks.length > 0 ? G.tokensToString(toks) : null;
});
// the session's own row appearing during the read: R's writes all fail, so its rows are in its memory alone and it
// never saw the session's own row; C, which knows no start, writes its contact at 3.5 s in its early row, names
// itself and stores its row right after R's first look at the session's own row (R's listing met none). C's first
// event comes as the session begins (FRESH_MS, round 27): a later one writes no first row
const appeared = (() => {
  const st = memoryStorage();
  const c = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  const offHostContact = { event: 'quote_form_submitted', uuid: uu(T0 + 3500), chain: '', props: { $host: 'checkout.example.com' } };
  const t = triggerOn(failingWrites(st), headKey(S1), 1, () => feed(c, { visit_key: S1 }, offHostContact, 'tab-c'));
  const r = G.createGen3Tracker(namingS1, vocab, { storage: t.view, now: LATE });
  made(3, -1).events.forEach((e) => feed(r, { visit_key: S1 }, e, 'tab-r'));
  t.arm();
  const during = sum(r.snapshotAt(15));
  return { during, early: st.getItem('gen3_bc|' + S1 + '|!early:tab-c') !== null, head: st.getItem(headKey(S1)) !== null };
})();
// ... and C's mark (BORN) and row written right after R looked for S1's mark and found none, later in R's read than
// its first look at the session's own row: R's last look at that row finds it, and R gives no visit either
// (CodeRabbit #321)
const appearedLate = (() => {
  const st = memoryStorage();
  const c = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  const offHostContact = { event: 'quote_form_submitted', uuid: uu(T0 + 3500), chain: '', props: { $host: 'checkout.example.com' } };
  const t = triggerOn(failingWrites(st), 'gen3_bc|' + S1 + '|!born', 1,
    () => feed(c, { visit_key: S1 }, offHostContact, 'tab-c'));
  const r = G.createGen3Tracker(namingS1, vocab, { storage: t.view, now: LATE });
  made(3, -1).events.forEach((e) => feed(r, { visit_key: S1 }, e, 'tab-r'));
  t.arm();
  const during = sum(r.snapshotAt(15));
  return { during, early: st.getItem('gen3_bc|' + S1 + '|!early:tab-c') !== null, head: st.getItem(headKey(S1)) !== null };
})();
// ... and C's first event on the site as the session begins, a code and no contact, after R looked for S1's mark: C
// writes the session's own row and its tab's row, and no early row, so only R's last look at the session's own row
// tells R of C, and R gives no visit. The two cases above write C's early row, which the last listing meets as well
// since round 36; this one writes C's row, which the last listing meets since round 39, so the one after it, with C's
// row never stored, needs the look at the session's own row alone (CodeRabbit #321)
const appearedOnSite = (unstored = false) => {
  const st = memoryStorage();
  const c = G.createGen3Tracker(null, vocab, {
    storage: failingKeys(st, (k) => unstored && k === 'gen3_bc|' + S1 + '|tab-c'), now: LATE });
  const t = triggerOn(failingWrites(st), 'gen3_bc|' + S1 + '|!born', 1,
    () => feed(c, { visit_key: S1 }, codeAt(T0 + 500), 'tab-c'));
  const r = G.createGen3Tracker(namingS1, vocab, { storage: t.view, now: LATE });
  made(3, -1).events.forEach((e) => feed(r, { visit_key: S1 }, e, 'tab-r'));
  t.arm();
  const during = sum(r.snapshotAt(15));
  return { during, early: st.getItem('gen3_bc|' + S1 + '|!early:tab-c') !== null,
    head: st.getItem(headKey(S1)) !== null, row: st.getItem('gen3_bc|' + S1 + '|tab-c') !== null };
};
// ... the same with C's row never stored: C's own row and mark alone come during the read, which the last listing does
// not weigh, so the look at the session's own row is the one that gives no visit (CodeRabbit #321, round 39)
const appearedOnSiteRun = appearedOnSite();
const appearedUnstored = appearedOnSite(true);
const midReadOk = rowMid.during === null && rowMid.after !== null && rowMid.after.seq.split(' ').length === 4
  && headMid.during === null && headMid.after !== null && headMid.after.seq.split(' ').length === 4
  && rowMidSeq.during === null && rowMidSeq.after === rowMid.after.seq
  && appeared.during === null && appeared.early && appeared.head
  && appearedLate.during === null && appearedLate.early && appearedLate.head
  && appearedOnSiteRun.during === null && !appearedOnSiteRun.early && appearedOnSiteRun.head && appearedOnSiteRun.row
  && appearedUnstored.during === null && !appearedUnstored.early && appearedUnstored.head && !appearedUnstored.row
  && headMidUnstored.during === null && headMidUnstored.after !== null
  && headMidUnstored.after.seq.split(' ').length === 3 && earlyMidOk;
// The session's own row named B, whose row could not be stored (in its memory alone), and A, whose contact, row and
// marker could not be written, removed it: B gives no visit from its memory, which lacks A's contact, where before it
// gave one, eligible. A tab whose session's own row never named it (no space for it from the start) reads its memory
// still, and so does the tab that removed the row itself, its contact in its memory (CodeRabbit #321)
const goneHead = (() => {
  const st = memoryStorage();
  const b = G.createGen3Tracker(namingS1, vocab, {
    storage: failingKeys(st, (k) => k === 'gen3_bc|' + S1 + '|tab-b'), now: LATE });
  made(3, -1).events.forEach((e) => feed(b, { visit_key: S1 }, e, 'tab-b'));
  const named = st.getItem(headKey(S1)) !== null;
  const before = sum(b.snapshotAt(15));
  const a = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(st), now: LATE });
  feed(a, { visit_key: S1 }, Object.assign({}, made(4, 3).events[3], { uuid: uu(T0 + 3500) }), 'tab-a');
  const after = sum(b.snapshotAt(15));
  const headGone = st.getItem(headKey(S1)) === null;
  // ... and B's next event, an ordinary one, whose row still does not fit: B, named once, writes no session's own row
  // again, so the visit, without A's contact, stays unread (CodeRabbit #321)
  feed(b, { visit_key: S1 }, codeAt(T0 + 4000), 'tab-b');
  return { named, before, after, headGone, a: sum(a.snapshotAt(15)), next: sum(b.snapshotAt(15)),
    stillGone: st.getItem(headKey(S1)) === null };
})();
// The reviewer's case after round 21, with no room: S1's own row names B, whose row is in its memory alone; the
// storage is full. A's contact fits neither its row nor A's key, and nothing of another tab of S1 is stored. Right as
// A first changes S1's own row (on facc9bf its removal, now the value given in place), tab E, new to S1, writes its
// own copy of that row if it can, taking the space; then E's next event registers it again. B gives no visit: S1's own
// row holds the value, which E does not write over. On facc9bf E's copy took the space A's value needed, A removed it
// again, E's next event wrote a new one, and B's visit, from its memory, was eligible without A's contact. Controls:
// with A's event no contact, B's visit is eligible; with room for A's key once S1's own row holds the value (that row
// naming more tabs), A's key takes it and the row goes, and E's next event writes no row either (CodeRabbit #321).
const headBack = (contact, wide) => {
  // A's window id longer than any test's: the space S1's own row leaves when given the value, its mark (`gen`, round
  // 27) among what that frees, holds no key of A's but in the wider row's case (CodeRabbit #321)
  const WA = 'tab-a-' + 'a'.repeat(42);
  const m = new Map();
  let budget = Infinity;
  const size = () => Array.from(m.entries()).reduce((n, [k, v]) => n + k.length + v.length, 0);
  const st = { getItem: (k) => (m.has(k) ? m.get(k) : null), removeItem: (k) => { m.delete(k); },
    key: (i) => Array.from(m.keys())[i] ?? null, get length() { return m.size; },
    setItem: (k, x) => {
      const v = String(x);
      if (m.has(k) && m.get(k) === v) return;
      if (size() - (m.has(k) ? k.length + m.get(k).length : 0) + k.length + v.length > budget) {
        const e = new Error('the quota is full'); e.name = 'QuotaExceededError'; throw e;
      }
      m.set(k, v);
    } };
  const KB = 'gen3_bc|' + S1 + '|tab-b';
  const b = G.createGen3Tracker(namingS1, vocab, { storage: failingKeys(st, (k) => k === KB), now: LATE });
  made(3, -1).events.forEach((e) => feed(b, { visit_key: S1 }, e, 'tab-b'));
  if (wide) {   // S1's own row names more tabs, none of whose rows is stored: the space its value leaves holds A's key
    const head = JSON.parse(st.getItem(headKey(S1)));
    st.setItem(headKey(S1), JSON.stringify(Object.assign(head, { tabs: head.tabs.concat(['tab-x', 'tab-y', 'tab-z']) })));
  }
  m.delete(ROOM_KEY);
  budget = size();   // full
  const e = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  const eEvent = (ms) => feed(e, { visit_key: S1 }, codeAt(T0 + ms), 'tab-e');
  let changed = false;
  const once = () => { if (!changed) { changed = true; eEvent(4000); } };
  const aView = { getItem: (k) => st.getItem(k), key: (i) => st.key(i), get length() { return st.length; },
    setItem: (k, x) => { st.setItem(k, x); if (k === headKey(S1) && String(x) === '0') once(); },
    removeItem: (k) => { st.removeItem(k); if (k === headKey(S1)) once(); } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  feed(a, { visit_key: S1 }, contact ? Object.assign({}, made(4, 3).events[3], { uuid: uu(T0 + 3500) })
    : codeAt(T0 + 3500), WA);
  const afterA = st.getItem(headKey(S1));
  eEvent(5000);   // E's next event: its registration again
  return { snap: sum(b.snapshotAt(15)), afterA, head: st.getItem(headKey(S1)), aKey: st.getItem('gen3_bc|' + S1 + '|' + WA),
    eKey: st.getItem('gen3_bc|' + S1 + '|tab-e'), changed };
};
// ... and the tab whose contact could not be written, its own key taking the value and S1's own row gone by its hand,
// reads its own visit from its memory, with the contact: not eligible, while a fresh reader gives none. A's row was
// stored and named before the contact, so S1's own row named A (CodeRabbit #321).
const ownRead = (() => {
  const st = memoryStorage();
  let failing = false;
  const aView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (failing && ((isOwnKey(k) && !isHeadKey(k)) || (k === KA && String(x).length > 1))) {
        throw new Error('QuotaExceededError');
      }
      st.setItem(k, x);
    } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const named = JSON.parse(st.getItem(KS1S)).tabs.indexOf('tab-a') >= 0;
  failing = true;
  feed(a, { visit_key: S1 }, contactA, 'tab-a');
  return { named, own: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1), key: st.getItem(KA), head: st.getItem(KS1S) };
})();
const ownReadOk = ownRead.named && ownRead.key === '1' && ownRead.head === null && ownRead.fresh === null
  && ownRead.own !== null && ownRead.own.eligible === false && ownRead.own.seq.indexOf('D:6') >= 0;
// The reviewer's case: tab X makes two contacts before any start it knows (on another host), at 5 s and at 20 s, and its
// own row never reaches the storage; tab B then stores the visit's start, at 0 s. X's early row keeps both, so a fresh
// reader's eligibleAt(15) finds the one at 5 s: not eligible. Controls: with the contact at 20 s alone, or with one
// 3 s before the start in place of the one at 5 s, eligible at 15 s; snapshotAt vetoes each (CodeRabbit #321)
const earlyFirst = (firstAt) => {
  const st = memoryStorage();
  const KX = 'gen3_bc|' + S1 + '|tab-x';
  const off = { $host: 'checkout.example.com' };
  const x = G.createGen3Tracker(null, vocab, { storage: failingKeys(st, (k) => k === KX), now: LATE });
  [firstAt, 20000].filter((ms) => ms !== null).forEach((ms) => feed(x, { visit_key: S1 },
    Object.assign({}, contactC, { uuid: uu(T0 + ms, 9), props: off }), 'tab-x'));
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, { event: '$pageview',
    uuid: uu(T0, 9), props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' },
  'tab-b');
  const r = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  const early = st.getItem(earlyKey(S1, 'tab-x'));
  return { early: early === null ? null : JSON.parse(early).ev.map((e) => e[0]).join(), xStored: st.getItem(KX) !== null,
    at15: r.eligibleAt(15), snap: sum(r.snapshotAt(15)) };
};
const [fiveFirst, twentyAlone, beforeFirst] = [5000, null, -3000].map(earlyFirst);
const earlyFirstOk = fiveFirst.early === [uu(T0 + 5000, 9), uu(T0 + 20000, 9)].join() && !fiveFirst.xStored
  && fiveFirst.at15 === false && fiveFirst.snap !== null && fiveFirst.snap.eligible === false
  && twentyAlone.early === uu(T0 + 20000, 9) && twentyAlone.at15 === true && twentyAlone.snap !== null
  && twentyAlone.snap.eligible === false
  && beforeFirst.early === [uu(T0 - 3000, 9), uu(T0 + 20000, 9)].join() && beforeFirst.at15 === true
  && beforeFirst.snap !== null && beforeFirst.snap.eligible === false;
// The reviewer's case: a score's read takes C's row, and C writes it again before the read's last look, with a code from
// before the read began (captured earlier, delivered late): the visit made of the copy taken lacks it, while the
// monitor, which reads the stored codes up to `at`, holds it: no visit, and the next read holds it. Controls: the row
// written again with a code from after the read began, which no score's sequence holds, or with what it held, gives the
// visit the read gives with no write. C's row written again with a contact from before the read began, which the read
// takes from the contact's own row too, gives a visit with that contact, as the next read's. C's row written again with
// a lost code, or with an earlier start and no code of it, from before the read began, gives no visit either: the next
// read has none for the lost code, and the visit from the earlier start (CodeRabbit #321). So does C's row given an
// earlier start by an event it held as a code, captured with no businessclass host and delivered again with one during
// the read, its uuid held as that code all the same, and C's row with its first-event fields changed: the read
// compares each row's start and fields, not only its uuids; the next read gives the visit from that start. The event
// delivered again as it was, and a start from after the read began, give the visit the read gives with no write
// (CodeRabbit #321). C's row whose start is an event of no code (a web vital at 2.5 s), written again during the read
// with a code at that start's uuid (the event delivered again with the code its first delivery lacked), gives no visit
// either: the read took that uuid as a start alone, and its visit lacks the code; the next read holds it. With no
// write, that start gives the visit the read gives with C's own
const OFF_SITE = { event: 'search_submitted', uuid: uu(T0 - 500), chain: '',
  props: { $current_url: 'https://buybusinessclass.com/' } };
const BARE_START = { event: '$web_vitals', uuid: uu(T0 + 2500, 9), chain: '', props: codeAt(T0).props };
const rowAgain = (how) => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const c = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  feed(c, { visit_key: S1 }, codeAt(T0 + 3000), 'tab-c');
  if (how.startsWith('held')) feed(c, { visit_key: S1 }, OFF_SITE, 'tab-c');
  if (how.startsWith('bare')) feed(c, { visit_key: S1 }, BARE_START, 'tab-c');
  const rowWith = (f) => { const row = JSON.parse(st.getItem(KC)); st.setItem(KC, JSON.stringify(f(row))); };
  const act = { none: () => {}, same: () => st.setItem(KC, st.getItem(KC)),
    before: () => feed(c, { visit_key: S1 }, codeAt(T0 + 4000), 'tab-c'),
    after: () => feed(c, { visit_key: S1 }, codeAt(LATE() + 1000), 'tab-c'),
    contact: () => feed(c, { visit_key: S1 }, Object.assign({}, contactC, { uuid: uu(T0 + 4000, 9) }), 'tab-c'),
    // C's row written again with a code it left out (lost), from before its own start at 3 s but after the visit's
    lost: () => st.setItem(KC, JSON.stringify(Object.assign(JSON.parse(st.getItem(KC)), { lost: uu(T0 + 2500, 9) }))),
    // C's row written again with an earlier start, an event of the site it captured before the one it had, with no
    // code: its start and its first-event fields, none in its codes
    start: () => {
      const row = JSON.parse(st.getItem(KC));
      const u = uu(T0 - 1000, 9);
      st.setItem(KC, JSON.stringify(Object.assign(row, { start: u,
        first: Object.fromEntries(Object.keys(row.first).map((p) => [p, [u, row.first[p][1]]])) })));
    },
    heldStart: () => feed(c, { visit_key: S1 }, Object.assign({}, OFF_SITE, { props: codeAt(T0).props }), 'tab-c'),
    heldSame: () => feed(c, { visit_key: S1 }, OFF_SITE, 'tab-c'),
    firstOnly: () => rowWith((row) => Object.assign(row, {
      first: Object.assign({}, row.first, { $host: [row.start, 'tickets.buybusinessclass.com'] }) })),
    // ... a first-event field of the row that holds the visit's start, A's, written during the read: its OS
    startOs: () => {
      const row = JSON.parse(st.getItem(KA));
      const first = Object.assign({}, row.first, { $os: [row.start, 'iOS'] });
      st.setItem(KA, JSON.stringify(Object.assign(row, { first })));
    },
    lateStart: () => rowWith((row) => Object.assign(row, { start: uu(LATE() + 1000, 9),
      first: Object.fromEntries(Object.keys(row.first).map((p) => [p, [uu(LATE() + 1000, 9), row.first[p][1]]])) })),
    bareNone: () => {},
    bareCode: () => rowWith((row) => Object.assign(row, { ev: [[row.start, 's']].concat(row.ev) })),
    // a late copy of A's event at 1 s, held there as s, given to C's row with another code, or with the same one
    otherCode: () => rowWith((row) => Object.assign(row, { ev: [[uu(T0 + 1000), 'V']].concat(row.ev) })),
    // ... or with another code that s is kept over (keptCode: no contact, w sorts after s)
    otherLoses: () => rowWith((row) => Object.assign(row, { ev: [[uu(T0 + 1000), 'w']].concat(row.ev) })),
    sameCode: () => rowWith((row) => Object.assign(row, { ev: [[uu(T0 + 1000), 's']].concat(row.ev) })),
  }[how];
  // the read's first two reads of C's row: the one it takes, and its check that the row is still there
  const t = triggerOn(st, KC, 2, act);
  const r = G.createGen3Tracker(namingS1, vocab, { storage: t.view, now: LATE });
  t.arm();
  const during = r.snapshotAt(15);
  const next = r.snapshotAt(15);
  return { during: sum(during), next: sum(next), nextOs: next === null ? null : next.static.os };
};
const againRuns = Object.fromEntries(['none', 'same', 'before', 'after', 'contact', 'lost', 'start', 'heldStart',
  'heldSame', 'firstOnly', 'startOs', 'lateStart', 'bareNone', 'bareCode', 'otherCode', 'otherLoses', 'sameCode']
  .map((how) => [how, rowAgain(how)]));
const rowAgainOk = againRuns.none.during !== null && againRuns.none.during.seq === 'V:0 s:1 s:2 s:3'
  && againRuns.before.during === null && againRuns.before.next !== null
  && againRuns.before.next.seq === 'V:0 s:1 s:2 s:3 s:4'
  && JSON.stringify(againRuns.same.during) === JSON.stringify(againRuns.none.during)
  && JSON.stringify(againRuns.after.during) === JSON.stringify(againRuns.none.during)
  && againRuns.contact.during !== null && againRuns.contact.during.eligible === false
  && JSON.stringify(againRuns.contact.during) === JSON.stringify(againRuns.contact.next)
  && againRuns.lost.during === null && againRuns.lost.next === null
  && againRuns.start.during === null && againRuns.start.next !== null
  && JSON.stringify(againRuns.start.next) !== JSON.stringify(againRuns.none.during)
  && againRuns.heldStart.during === null && againRuns.heldStart.next !== null
  && againRuns.heldStart.next.seq === 's:0 V:0.5 s:1.5 s:2.5 s:3.5'
  && JSON.stringify(againRuns.heldSame.during) === JSON.stringify(againRuns.none.during)
  && againRuns.firstOnly.during === null
  && JSON.stringify(againRuns.firstOnly.next) === JSON.stringify(againRuns.none.during)
  // ... and the start's own row given another OS during the read: no visit, and the next read gives the visit with the
  // OS written, where the visit of no write keeps its own; the projection compared drops the static fields, and a read
  // that gave the old ones passed (CodeRabbit #321, round 47)
  && againRuns.startOs.during === null && againRuns.startOs.nextOs === 'iOS'
  && againRuns.none.nextOs !== null && againRuns.none.nextOs !== 'iOS'
  && JSON.stringify(againRuns.startOs.next) === JSON.stringify(againRuns.none.during)
  && JSON.stringify(againRuns.lateStart.during) === JSON.stringify(againRuns.none.during)
  && JSON.stringify(againRuns.bareNone.during) === JSON.stringify(againRuns.none.during)
  && againRuns.bareCode.during === null && againRuns.bareCode.next !== null
  && againRuns.bareCode.next.seq === 'V:0 s:1 s:2 s:2.5 s:3'
  // ... and a code at a uuid the read held with another: no visit, and the next read gives one; the same code there
  // again gives the visit the read gives with no write (CodeRabbit #321, round 41: on 9798d57 the read's visit passed)
  && againRuns.otherCode.during === null && againRuns.otherCode.next !== null
  // ... and so for another code there that changes no code kept: the read weighs no codes at a uuid it held
  // (heldPairs), and gives no visit; the next read gives the visit of no write (CodeRabbit #321, round 46)
  && againRuns.otherLoses.during === null
  && JSON.stringify(againRuns.otherLoses.next) === JSON.stringify(againRuns.none.during)
  && JSON.stringify(againRuns.sameCode.during) === JSON.stringify(againRuns.none.during);
// ... and a code at a uuid two later rows hold with two codes (B's s, C's V), given during the read to A's row, which
// the read takes first. While the first code given was kept, B's s, C's code there made a fresh read take V in place of
// s, and the read gave no visit (CodeRabbit #321, round 45: on d184f62 the read's visit passed with s). The code kept
// is the same whatever the order of the rows, V (keptCode, CodeRabbit #321, round 46): with either code written there
// the read gives the visit it gives with no write, the next read the same
const firstRowAgain = (code) => {
  const st = memoryStorage();
  const tab = (name, events) => {
    const t = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
    events.forEach((e) => feed(t, { visit_key: S1 }, e, name));
  };
  const u = uu(T0 + 1500);
  tab('tab-a', made(3, -1).events);
  tab('tab-b', [codeAt(T0 + 1500)]);
  tab('tab-c', [codeAt(T0 + 3000)]);
  const KB = 'gen3_bc|' + S1 + '|tab-b';
  const rowWith = (k, f) => st.setItem(k, JSON.stringify(f(JSON.parse(st.getItem(k)))));
  const withU = (c) => (row) => Object.assign(row, { ev: row.ev.concat([[u, c]])
    .sort((x, y) => (x[0] < y[0] ? -1 : x[0] > y[0] ? 1 : 0)) });
  rowWith(KC, withU('V'));   // C holds B's event at 1.5 s as V: a late copy delivered with another code
  const t = triggerOn(st, KA, 2, () => { if (code !== null) rowWith(KA, withU(code)); });
  const r = G.createGen3Tracker(namingS1, vocab, { storage: t.view, now: LATE });
  t.arm();
  return { during: sum(r.snapshotAt(15)), next: sum(r.snapshotAt(15)), b: JSON.parse(st.getItem(KB)).ev.length };
};
const [firstNone, firstOther, firstSame] = [null, 'V', 's'].map(firstRowAgain);
const firstRowOk = firstNone.b === 1 && firstNone.during !== null && firstNone.during.seq === 'V:0 s:1 V:1.5 s:2 s:3'
  && [firstNone, firstOther, firstSame].every((x) => JSON.stringify(x.during) === JSON.stringify(firstNone.during)
    && JSON.stringify(x.next) === JSON.stringify(firstNone.during));
// A tab's early row keeps its latest EARLY_MAX (50) contacts, each once: a 51st drops the earliest, and one delivered
// twice is kept once. A row there that the tracker never writes is none of its early rows, so the read is not whole (no
// snapshot, never the visit without a contact of it): more than 50 contacts, two out of uuid order or one twice, or
// none; 50 in uuid order are read (CodeRabbit #321)
const earlyCap = (() => {
  const st = memoryStorage();
  const KX = 'gen3_bc|' + S1 + '|tab-x';
  const off = { $host: 'checkout.example.com' };
  const x = G.createGen3Tracker(null, vocab, { storage: failingKeys(st, (k) => k === KX), now: LATE });
  const contactAt = (i) => Object.assign({}, contactC, { uuid: uu(T0 + 1000 * i, 9), props: off });
  for (let i = 1; i <= 51; i += 1) feed(x, { visit_key: S1 }, contactAt(i), 'tab-x');
  // delivered again, to another page of the same tab (its window id the same), whose memory does not hold it
  feed(G.createGen3Tracker(null, vocab, { storage: failingKeys(st, (k) => k === KX), now: LATE }), { visit_key: S1 },
    contactAt(51), 'tab-x');
  const early = st.getItem(earlyKey(S1, 'tab-x'));
  return early === null ? [] : JSON.parse(early).ev;
})();
const earlyCode = earlyCap.length > 0 ? earlyCap[0][1] : null;
const earlyRead = (ms) => {
  const st = memoryStorage();
  twoS1(st);
  st.setItem(earlyKey(S1, 'tab-z'), JSON.stringify({ start: null, first: {},
    ev: ms.map((m) => [uu(T0 + m, 9), earlyCode]) }));
  return sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: () => READ_AT }).snapshotAt(15));
};
const fifty = Array.from({ length: 50 }, (_, i) => 4000 + 10 * i);
const earlyRowsOk = earlyCap.map((e) => e[0]).join()
    === Array.from({ length: 50 }, (_, i) => uu(T0 + 1000 * (i + 2), 9)).join()
  && earlyRead(fifty) !== null && earlyRead(fifty.concat([4600])) === null && earlyRead([5000, 4000]) === null
  && earlyRead([4000, 4000]) === null && earlyRead([]) === null;
const headRuns = [headBack(true, false), headBack(false, false), headBack(true, true)];
const headBackOk = headRuns[0].changed && headRuns[0].afterA === '0' && headRuns[0].head === '0'
  && headRuns[0].aKey === null && headRuns[0].eKey === null && headRuns[0].snap === null
  && !headRuns[1].changed && headRuns[1].snap !== null && headRuns[1].snap.eligible === true
  && headRuns[2].changed && headRuns[2].aKey === '0' && headRuns[2].head === null && headRuns[2].eKey === null
  && headRuns[2].snap === null;
// ... and the same with no mark of S1 (BORN), as a session's own row written by an older tracker has none: B, which
// that row named, gives no visit from its memory, by the name it saw (namedHere), with no mark to go by (CodeRabbit
// #321)
const goneUnmarked = (() => {
  const st = memoryStorage();
  const b = G.createGen3Tracker(namingS1, vocab, {
    storage: failingKeys(st, (k) => k === 'gen3_bc|' + S1 + '|tab-b'), now: LATE });
  made(3, -1).events.forEach((e) => feed(b, { visit_key: S1 }, e, 'tab-b'));
  const before = sum(b.snapshotAt(15));
  st.removeItem('gen3_bc|' + S1 + '|!born');
  const a = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(st), now: LATE });
  feed(a, { visit_key: S1 }, Object.assign({}, made(4, 3).events[3], { uuid: uu(T0 + 3500) }), 'tab-a');
  const headGone = st.getItem(headKey(S1)) === null;
  const after = sum(b.snapshotAt(15));
  // ... and B's next event, its first of S1 having come as S1 began: B, named once, writes no own row anew
  feed(b, { visit_key: S1 }, codeAt(T0 + 4000), 'tab-b');
  return { before, headGone, after, next: sum(b.snapshotAt(15)), stillGone: st.getItem(headKey(S1)) === null,
    fresh: readOn(st, namingS1) };
})();
const neverNamed = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(memoryStorage()), now: LATE });
made(3, -1).events.forEach((e) => feed(neverNamed, { visit_key: S1 }, e, 'tab-n'));
const goneHeadOk = goneHead.named && goneHead.before !== null && goneHead.before.eligible === true && goneHead.headGone
  && goneHead.after === null && goneHead.a !== null && goneHead.a.eligible === false
  && goneHead.next === null && goneHead.stillGone
  && sum(neverNamed.snapshotAt(15)) !== null && sum(neverNamed.snapshotAt(15)).eligible === true
  && goneUnmarked.before !== null && goneUnmarked.before.eligible === true && goneUnmarked.headGone
  && goneUnmarked.after === null && goneUnmarked.next === null && goneUnmarked.stillGone && goneUnmarked.fresh === null;
console.log(`tracker reads: a newer session's row in memory alone leaves a late contact of the older one in `
  + `${sharedVetoOk}; a named tab's row stored during the read ${rowMid.during === null}, a tab named during it `
  + `${headMid.during === null}, the session's own row appearing during it ${appeared.during === null}, also after the `
  + `look for its mark ${appearedLate.during === null}, with no early row ${appearedOnSiteRun.during === null}, `
  + `C's row never stored ${appearedUnstored.during === null} ${headMidUnstored.during === null}: no visit, `
  + `the next read whole ${midReadOk}; the session's own `
  + `row another tab removed, no visit from memory, with its mark or without ${goneHeadOk}; `
  + `with no room, the session's own row given the value in place, not written again by a tab's registration `
  + `${headBackOk}; the tab whose key took the value reads its own visit, with its contact ${ownReadOk}; two contacts in `
  + `a tab's early row, the first at 5 s found by eligibleAt(15) ${earlyFirstOk}; a row a score's read took written `
  + `again during it, with a code from before the read began ${rowAgainOk}, also one that changes the code a uuid two `
  + `later rows hold gives ${firstRowOk}; a tab's early row kept to its latest 50 `
  + `contacts, each once, and one the tracker never writes not read as one ${earlyRowsOk}`);
if (!(sharedVetoOk && midReadOk && goneHeadOk && headBackOk && ownReadOk && earlyFirstOk && rowAgainOk && firstRowOk
  && earlyRowsOk)) failed = true;

// Round 24 of CodeRabbit #321. eligibleAt(t) of a tracker whose read gives no visit is false: a stored row that cannot
// be decoded (no read is whole), or no visit at all; a visit read whole is eligible at t with no contact by then, and
// not with one (CodeRabbit #321)
const noViewAt = (st) => G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).eligibleAt(15);
const eligibleViewOk = noViewAt(brokenRow('garbled')) === false && noViewAt(memoryStorage()) === false
  && run(made(5, -1), memoryStorage()).eligibleAt(15) === true && run(made(5, 3), memoryStorage()).eligibleAt(15) === false;
// Contact codes are labels, never features: a contact by t counts in no activity measure, as in Python
// (gen3_features.dynamic_features) (CodeRabbit #321)
const dynWith = G.dynamicFeatures([['V', 0], ['D', 1], ['q', 2]], 15, vocab);
const dynWithout = G.dynamicFeatures([['V', 0], ['q', 2]], 15, vocab);
const labelsOk = JSON.stringify(dynWith) === JSON.stringify(dynWithout) && dynWith.n_tok === 2 && dynWith.n_distinct === 2
  && dynWith.t_since_last === 13 && dynWith.n_last10 === 0;
// The reviewer's case at the cap: tab X, its own row never stored, makes a contact at 5 s and 50 more from 20 s on,
// before any start it knows; its early row keeps the latest 50, and the one at 5 s as `lost`. Tab B then stores the
// start, at 0 s: a fresh reader gives no visit, as a contact left out comes after the start (eligibleAt(15) false, no
// snapshot), never one eligible at 15 s. Controls: the contact left out 3 s before the start, or none left out (50 from
// 20 s on): eligible at 15 s, the snapshot not eligible (CodeRabbit #321)
const offContact = (ms) => Object.assign({}, contactC, { uuid: uu(T0 + ms, 9), props: { $host: 'checkout.example.com' } });
const sitePage = (ms) => ({ event: '$pageview', uuid: uu(T0 + ms, 9),
  props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' });
// ... `olderAt`: a contact older than the row's, delivered after them, which the row leaves out at once while it keeps
// the later one it left out before as `lost`; `startAt`: the start B stores
const earlyCut = (firstAt, olderAt = null, startAt = 0) => {
  const st = memoryStorage();
  const KX = 'gen3_bc|' + S1 + '|tab-x';
  const x = G.createGen3Tracker(null, vocab, { storage: failingKeys(st, (k) => k === KX), now: LATE });
  (firstAt === null ? [] : [firstAt]).concat(Array.from({ length: 50 }, (_, i) => 20000 + 100 * i),
    olderAt === null ? [] : [olderAt]).forEach((ms) => feed(x, { visit_key: S1 }, offContact(ms), 'tab-x'));
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, sitePage(startAt), 'tab-b');
  const r = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  const early = JSON.parse(st.getItem(earlyKey(S1, 'tab-x')));
  return { kept: early.ev.length, lost: early.lost === undefined ? null : early.lost, xStored: st.getItem(KX) !== null,
    at15: r.eligibleAt(15), snap: sum(r.snapshotAt(15)) };
};
const [cutAfter, cutBefore, cutNone] = [5000, -3000, null].map((ms) => earlyCut(ms));
// ... and a contact at 3 s delivered last, left out at once: the row keeps the one at 5 s as `lost`, the later of the
// two, so a start at 4 s, after the one at 3 s, still gives no visit (CodeRabbit #321)
const cutOlder = earlyCut(5000, 3000, 4000);
// ... and an early row's `lost` as a read takes it: one before the start, before the row's first contact, leaves the
// visit readable; one after the start gives no visit; one after the row's first contact is no row the tracker writes,
// so no read is whole (CodeRabbit #321)
const earlyLost = (lostMs, firstMs = 4000) => {
  const st = memoryStorage();
  twoS1(st);
  st.setItem(earlyKey(S1, 'tab-z'), JSON.stringify({ start: null, first: {}, ev: [[uu(T0 + firstMs, 9), 'D']],
    lost: uu(T0 + lostMs, 9) }));
  return sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: () => READ_AT }).snapshotAt(15));
};
// ... and a code's row is never written with `lost`: one that holds it is no row the tracker writes, so no read is
// whole; the same row without it is read (CodeRabbit #321)
const codeRowLost = (lost) => {
  const st = memoryStorage();
  twoS1(st);
  if (lost) st.setItem(KD1, JSON.stringify(Object.assign(JSON.parse(st.getItem(KD1)), { lost: uu(T0 - 2000, 9) })));
  return sum(G.createGen3Tracker(namingS1, vocab, { storage: st, now: () => READ_AT }).snapshotAt(15));
};
const earlyCutOk = cutAfter.kept === 50 && cutAfter.lost === uu(T0 + 5000, 9) && !cutAfter.xStored
  && cutAfter.at15 === false && cutAfter.snap === null
  && cutBefore.kept === 50 && cutBefore.lost === uu(T0 - 3000, 9) && cutBefore.at15 === true
  && cutBefore.snap !== null && cutBefore.snap.eligible === false
  && cutNone.kept === 50 && cutNone.lost === null && cutNone.at15 === true && cutNone.snap !== null
  && cutNone.snap.eligible === false
  && cutOlder.kept === 50 && cutOlder.lost === uu(T0 + 5000, 9) && cutOlder.at15 === false && cutOlder.snap === null
  && earlyLost(-500) !== null && earlyLost(2000) === null && earlyLost(4500) === null && earlyLost(-500, -1000) === null
  && codeRowLost(false) !== null && codeRowLost(true) === null;
// A contact before every start its tab knew, its early row not written, beside another tab's stored start: the tab's
// row, with the contact, is named and stored in its place, so a read places the contact against the start it finds,
// before it (eligible) or, once a still earlier start is stored, after it (not eligible). With the tab's row not
// stored either, no visit, then and after (CodeRabbit #321)
const earlyUnwritten = (rowFails) => {
  const st = memoryStorage();
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, sitePage(0), 'tab-b');
  const KX = 'gen3_bc|' + S1 + '|tab-x';
  const x = G.createGen3Tracker(null, vocab, {
    storage: failingKeys(st, (k) => k === earlyKey(S1, 'tab-x') || (rowFails && k === KX)), now: LATE });
  feed(x, { visit_key: S1 }, offContact(-500), 'tab-x');
  const first = readOn(st, namingS1);
  const row = st.getItem(KX);
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, sitePage(-1000), 'tab-c');
  return { first, then: readOn(st, namingS1), early: st.getItem(earlyKey(S1, 'tab-x')), row };
};
const [unwrittenKept, unwrittenLost] = [false, true].map(earlyUnwritten);
const earlyUnwrittenOk = unwrittenKept.early === null && unwrittenKept.row !== null && unwrittenKept.row !== '0'
  && unwrittenKept.first !== null && unwrittenKept.first.eligible === true && unwrittenKept.first.seq === 'V:0'
  && unwrittenKept.then !== null && unwrittenKept.then.eligible === false && unwrittenKept.then.seq === 'V:0 D:0.5 V:1'
  && unwrittenLost.first === null && unwrittenLost.then === null;
// A tab whose own row cannot be read at its next events (getItem throws for its key): the row stored stays as it was,
// never replaced by one made from those events alone, whose first search would become the visit's start; they wait,
// and this tab gives no visit while they do, a score's read among them, while a fresh reader reads the row as stored.
// A contact among them is written in its own row at once: a fresh reader's visit is not eligible. Once the row reads,
// the tab's next score's read records them first, with no event since, as its next event does: the visit whole, in
// this tab and in a fresh reader's (CodeRabbit #321). A read that is no score's (tokens) tries none of them, and gives
// no visit while they wait, the row read again or not: it would lack them
const unreadOwn = (contactAt) => {
  const st = memoryStorage();
  let failing = false;
  const aView = { getItem: (k) => { if (failing && k === KA) throw new Error('SecurityError'); return st.getItem(k); },
    setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  const evs = made(4, contactAt).events;
  feed(a, { visit_key: S1 }, evs[0], 'tab-a');
  failing = true;
  feed(a, { visit_key: S1 }, evs[1], 'tab-a');
  feed(a, { visit_key: S1 }, evs[2], 'tab-a');
  const row = JSON.parse(st.getItem(KA));
  const during = { own: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1), start: row.start, codes: row.ev.length };
  failing = false;
  const waiting = a.sequence();
  const between = sum(a.snapshotAt(15));
  const betweenFresh = readOn(st, namingS1);
  feed(a, { visit_key: S1 }, evs[3], 'tab-a');
  return { during, waiting, between, betweenFresh, own: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
};
// ... the contact the second event waiting, set aside as the tab's next event finds its key's first one waiting, or the
// first one waiting itself, set aside as its own record fails (CodeRabbit #321)
const [unreadPlain, unreadContact, unreadFirst] = [-1, 2, 1].map(unreadOwn);
// ... and past 1,000 events waiting, the oldest is given up: its session gives no visit, to this tab and to a fresh
// reader, as the tab's row would lack it; with 1,000 waiting, the visit is whole once the row reads again (CodeRabbit
// #321)
const manyWaiting = (n) => {
  const st = memoryStorage();
  let failing = false;
  const aView = { getItem: (k) => { if (failing && k === KA) throw new Error('SecurityError'); return st.getItem(k); },
    setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  feed(a, { visit_key: S1 }, made(1, -1).events[0], 'tab-a');
  failing = true;
  for (let i = 1; i <= n; i += 1) feed(a, { visit_key: S1 }, codeAt(T0 + 10 * i), 'tab-a');
  failing = false;
  feed(a, { visit_key: S1 }, codeAt(T0 + 10 * (n + 1)), 'tab-a');
  return { own: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
};
const [waitedAll, gaveUp] = [1000, 1001].map(manyWaiting);
const unreadOwnOk = unreadPlain.during.own === null && unreadPlain.during.start === uu(T0) && unreadPlain.during.codes === 1
  && [unreadPlain, unreadContact, unreadFirst].every((r) => r.waiting === '')
  && unreadPlain.during.fresh !== null && unreadPlain.during.fresh.seq === 'V:0' && unreadPlain.during.fresh.eligible
  && unreadPlain.between !== null && unreadPlain.between.seq === 'V:0 s:1 s:2' && unreadPlain.between.eligible
  && JSON.stringify(unreadPlain.betweenFresh) === JSON.stringify(unreadPlain.between)
  && unreadPlain.own !== null && unreadPlain.own.seq === 'V:0 s:1 s:2 s:3' && unreadPlain.own.eligible
  && JSON.stringify(unreadPlain.fresh) === JSON.stringify(unreadPlain.own)
  && unreadContact.during.start === uu(T0) && unreadContact.during.fresh !== null
  && unreadContact.during.fresh.eligible === false
  && unreadContact.between !== null && unreadContact.between.seq === 'V:0 s:1 D:2' && !unreadContact.between.eligible
  && JSON.stringify(unreadContact.betweenFresh) === JSON.stringify(unreadContact.between)
  && unreadContact.own !== null && unreadContact.own.seq === 'V:0 s:1 D:2 s:3' && unreadContact.own.eligible === false
  && JSON.stringify(unreadContact.fresh) === JSON.stringify(unreadContact.own)
  && unreadFirst.during.fresh !== null && unreadFirst.during.fresh.eligible === false
  && unreadFirst.between !== null && unreadFirst.between.seq === 'V:0 D:1 s:2' && !unreadFirst.between.eligible
  && JSON.stringify(unreadFirst.betweenFresh) === JSON.stringify(unreadFirst.between)
  && unreadFirst.own !== null && unreadFirst.own.seq === 'V:0 D:1 s:2 s:3' && unreadFirst.own.eligible === false
  && JSON.stringify(unreadFirst.fresh) === JSON.stringify(unreadFirst.own)
  && waitedAll.own !== null && waitedAll.own.seq.split(' ').length === 200 && waitedAll.own.eligible
  && JSON.stringify(waitedAll.fresh) === JSON.stringify(waitedAll.own)
  && gaveUp.own === null && gaveUp.fresh === null;
// A contact whose code's row cannot be read (getItem throws for it) is not written over that row, as a row of it alone
// would replace the earlier contact there; the session gives no visit instead. The earlier contact, at 3 s, is in that
// row alone (its tab's own row never stored): a fresh reader never finds the visit eligible at 5 s (CodeRabbit #321)
const codeRowUnread = (() => {
  const st = memoryStorage();
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, made(1, -1).events[0], 'tab-a');
  feed(G.createGen3Tracker(null, vocab, { storage: failingKeys(st, (k) => k === KC), now: LATE }), { visit_key: S1 },
    contactC, 'tab-c');
  const held = st.getItem(KD1);
  const aView = { getItem: (k) => { if (k === KD1) throw new Error('SecurityError'); return st.getItem(k); },
    setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; } };
  feed(G.createGen3Tracker(null, vocab, { storage: aView, now: LATE }), { visit_key: S1 },
    Object.assign({}, contactC, { uuid: uu(T0 + 6000, 5) }), 'tab-a');
  const r = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  return { held, d: st.getItem(KD1), at5: r.eligibleAt(5), snap: sum(r.snapshotAt(15)) };
})();
const codeRowUnreadOk = codeRowUnread.held !== null && JSON.parse(codeRowUnread.held).ev[0][0] === contactC.uuid
  && codeRowUnread.d === codeRowUnread.held && codeRowUnread.at5 === false && codeRowUnread.snap === null;
// Two tabs forwarding events by hand, without a window id: each tracker files them under an id of its own, so tab A,
// whose row stayed in its memory (its write failed), writes it later beside tab B's row, never over it; a fresh reader
// has both tabs' codes. With a window id, the key is the window's (CodeRabbit #321)
const noWindow = (() => {
  const st = memoryStorage();
  let failA = true;
  const aView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (failA && !isOwnKey(k)) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const a = G.createGen3Tracker(null, vocab, { storage: aView, now: LATE });
  const b = G.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  const evs = made(4, -1).events;
  feed(a, { visit_key: S1 }, evs[0], undefined);
  feed(a, { visit_key: S1 }, evs[1], undefined);
  feed(b, { visit_key: S1 }, Object.assign({}, evs[2], { event: 'quote_form_opened' }), undefined);
  failA = false;
  feed(a, { visit_key: S1 }, evs[3], undefined);
  return { seq: G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).sequence(), keys: tabKeys(st) };
})();
const noWindowOk = noWindow.seq === 'V:0 s:1 q:2 s:3' && noWindow.keys.length === 2
  && noWindow.keys.every((k) => /\|-[0-9a-f]{32}$/.test(k)) && tabKeys((() => {
    const st = memoryStorage();
    feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, made(1, -1).events[0], 'tab-w');
    return st;
  })()).join() === 'gen3_bc|' + S1 + '|tab-w';
// The README's example gives the tracker posthog-js's session id through a getter, and no second capture hook: beside
// a row of a session whose id is no UUIDv7 with a later event, the read takes the UUIDv7 session posthog-js names,
// scored by its timer; with no getter (null), the read takes the other session's row (CodeRabbit #321)
const README_TEXT = fs.readFileSync(path.join(__dirname, '..', 'README.md'), 'utf8');
const besideLegacy = (posthog) => {
  const st = memoryStorage();
  made(3, -1).events.forEach((e) => feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 }, e, 'tab-a'));
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: 'legacy-session' },
    later(made(1, -1).events[0], 60000), 'tab-l');
  return sum(G.createGen3Tracker(posthog, vocab, { storage: st, now: LATE }).snapshotAt(15));
};
const viaGetter = besideLegacy({ get_session_id: () => S1 });
const viaNone = besideLegacy(null);
const getterOk = README_TEXT.indexOf('Gen3.createGen3Tracker({ get_session_id: () => posthog.get_session_id() }, GEN3_VOCAB)') >= 0
  && README_TEXT.indexOf('createGen3Tracker(null,') < 0
  && viaGetter !== null && viaGetter.sid === S1 && viaGetter.eligible && viaGetter.seq === 'V:0 s:1 s:2'
  && viaNone !== null && viaNone.sid === 'legacy-session';
console.log(`tracker, round 24: eligibleAt with no visit read ${eligibleViewOk}; contact codes no feature `
  + `${labelsOk}; an early row past its cap, the contact it left out after the start ${earlyCutOk}; a contact before `
  + `the start whose early row could not be written, kept in its tab's row ${earlyUnwrittenOk}; a tab's own row that `
  + `cannot be read, its events waiting ${unreadOwnOk}; a contact whose code's row cannot be read ${codeRowUnreadOk}; `
  + `events with no window id, one key per tracker ${noWindowOk}; `
  + `the README's session-id getter beside a row of a session whose id is no UUIDv7 ${getterOk}`);
if (!(eligibleViewOk && labelsOk && earlyCutOk && earlyUnwrittenOk && unreadOwnOk && codeRowUnreadOk && noWindowOk
  && getterOk)) failed = true;

// Round 25 of CodeRabbit #321. A contact read from its code's row before the start the read finds: tab A, whose own row
// could not be stored, started the visit at 0 s and made a contact at 1 s, written in the contact's row; tab B stored
// its own start at 2 s. A fresh reader's eligibleAt(15) is false, as its snapshot is not eligible; with the start whole,
// a contact at 20 s alone leaves the visit eligible at 15 s and not at 20 s (CodeRabbit #321)
const hiddenStart = (() => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: failingKeys(st, (k) => k === KA), now: LATE });
  made(2, 1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  feed(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }), { visit_key: S1 },
    later(made(1, -1).events[0], 2000), 'tab-b');
  const fresh = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  return { d: st.getItem(KD1), a: st.getItem(KA), e15: fresh.eligibleAt(15), snap: sum(fresh.snapshotAt(15)) };
})();
const contactAt20 = run(made(21, 20), memoryStorage());
const hiddenStartOk = hiddenStart.d !== null && hiddenStart.a === null && hiddenStart.e15 === false
  && hiddenStart.snap !== null && hiddenStart.snap.eligible === false
  && contactAt20.eligibleAt(15) === true && contactAt20.eligibleAt(20) === false;
// The events waiting are tried key by key: tab A's event of S1 waits (its S1 row cannot be read), then one of S2 (its S2
// row cannot be read either); once S2's row reads, A's next S2 event records the waiting S2 one first, while S1's still
// waits: the S2 visit is whole, here and for a fresh reader (CodeRabbit #321)
const twoKeysWaiting = (() => {
  const st = memoryStorage();
  const unreadable = new Set();
  const aView = { getItem: (k) => { if (unreadable.has(k)) throw new Error('SecurityError'); return st.getItem(k); },
    setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; } };
  const a = G.createGen3Tracker(null, vocab, { storage: aView, now: LATE });
  const kS2 = 'gen3_bc|' + S2 + '|tab-a';
  unreadable.add(KA);
  unreadable.add(kS2);
  feed(a, { visit_key: S1 }, made(1, -1).events[0], 'tab-a');
  feed(a, { visit_key: S2 }, later(made(1, -1).events[0], 3600000), 'tab-a');
  unreadable.delete(kS2);
  feed(a, { visit_key: S2 }, later(made(2, -1).events[1], 3600000), 'tab-a');
  return { own: sum(a.snapshotAt(15)), fresh: readOn(st, null) };
})();
const twoKeysOk = twoKeysWaiting.own !== null && twoKeysWaiting.own.sid === S2 && twoKeysWaiting.own.seq === 'V:0 s:1'
  && JSON.stringify(twoKeysWaiting.fresh) === JSON.stringify(twoKeysWaiting.own);
// ... and a row with no entry field is a row: its entry fields empty, its other fields read (the bad entry values are
// cases of BROKEN above) (CodeRabbit #321)
const noEntry = (() => {
  const st = memoryStorage();
  s1Rows.concat([s1Head, s1Contact]).forEach(([k, x]) => st.setItem(k, x));
  st.setItem(KC, JSON.stringify({ start: uu(T0 - 500), first: { $os: [uu(T0 - 500), 'Linux'] }, ev: [] }));
  return G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15);
})();
const noEntryOk = noEntry !== null && noEntry.static.os === 'Linux' && noEntry.static.utm_source === ''
  && noEntry.static.has_gclid === 0 && typeof noEntry.static.landing_path === 'string';
// The session's own row holds the value invalidate() writes, and its read throws for tab B: B's event writes no
// session's own row over it, and a fresh reader gives no visit still (CodeRabbit #321)
const headReadFails = (() => {
  const st = memoryStorage();
  made(3, -1).events.forEach((e) => feed(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }),
    { visit_key: S1 }, e, 'tab-a'));
  st.setItem(KS1S, '0');
  const bView = { getItem: (k) => { if (k === KS1S) throw new Error('SecurityError'); return st.getItem(k); },
    setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; } };
  feed(G.createGen3Tracker(namingS1, vocab, { storage: bView, now: LATE }), { visit_key: S1 }, codeAt(T0 + 4000), 'tab-b');
  return { head: st.getItem(KS1S), fresh: readOn(st, namingS1) };
})();
const headReadOk = headReadFails.head === '0' && headReadFails.fresh === null;
// The session's own row A removed (goneHead), and tab F, new to S1, whose writes work, captures its first event `fAt`
// ms after T0, S1 having begun 1 s before T0. S1's mark (BORN), written with S1's first own row, is there: F writes no
// first row anew, keeps its row in its memory and gives no visit, nor does a fresh reader after F's event, nor B, which
// that row named, its row in its memory alone, before its next event or after it (CodeRabbit #321)
const headRewritten = (readFirst, fAt) => {
  const st = memoryStorage();
  const b = G.createGen3Tracker(namingS1, vocab, {
    storage: failingKeys(st, (k) => k === 'gen3_bc|' + S1 + '|tab-b'), now: LATE });
  made(3, -1).events.forEach((e) => feed(b, { visit_key: S1 }, e, 'tab-b'));
  const a = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(st), now: LATE });
  feed(a, { visit_key: S1 }, Object.assign({}, made(4, 3).events[3], { uuid: uu(T0 + 3500) }), 'tab-a');
  const gone = st.getItem(KS1S) === null;
  const f = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  feed(f, { visit_key: S1 }, codeAt(T0 + fAt), 'tab-f');
  const rewritten = st.getItem(KS1S) !== null;
  const fresh = readOn(st, namingS1);   // a reader after F published, or did not
  const bSnap = readFirst ? sum(b.snapshotAt(15)) : null;
  feed(b, { visit_key: S1 }, codeAt(T0 + 6000), 'tab-b');
  const head = st.getItem(KS1S);
  return { gone, rewritten, fresh, fOwn: sum(f.snapshotAt(15)), fKey: st.getItem('gen3_bc|' + S1 + '|tab-f'), bSnap,
    bNext: sum(b.snapshotAt(15)), bNamed: head !== null && JSON.parse(head).tabs.indexOf('tab-b') >= 0 };
};
// ... F's first event 4.9 s after S1 began, within FRESH_MS, with and without a read of B before B's next event: on
// 3ad367a F wrote a first row anew there, and a fresh reader took the visit from it, eligible, without A's contact
// (CodeRabbit #321)
const headRewrittenOk = [true, false].every((readFirst) => {
  const r = headRewritten(readFirst, 3900);
  return r.gone && !r.rewritten && r.fresh === null && r.fOwn === null && r.fKey === null
    && r.bSnap === null && r.bNext === null && !r.bNamed;
});
// A value there that is no row is not written over: tab A's own key holds one (another script's), and A's next event
// waits, never a row made from it alone written over the value; a code's row holding one is not written over by a
// contact either, and the session gives no visit (CodeRabbit #321)
const malformedOwn = (() => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  made(2, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  st.setItem(KA, '{"start":');
  feed(a, { visit_key: S1 }, codeAt(T0 + 2000), 'tab-a');
  return { kept: st.getItem(KA) === '{"start":', own: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
})();
const malformedCode = (() => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  made(2, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  st.setItem(KD1, '[]');
  feed(a, { visit_key: S1 }, made(3, 2).events[2], 'tab-a');
  return { kept: st.getItem(KD1) === '[]', fresh: readOn(st, namingS1) };
})();
const malformedOk = malformedOwn.kept && malformedOwn.own === null && malformedOwn.fresh === null
  && malformedCode.kept && malformedCode.fresh === null;
console.log(`tracker, round 25: a contact from its code's row before the start the read finds ${hiddenStartOk}; events `
  + `waiting tried key by key ${twoKeysOk}; a row with no entry field ${noEntryOk}; the session's own row whose read `
  + `fails not written over ${headReadOk}; that row written again without a tab it named ${headRewrittenOk}; a value `
  + `that is no row not written over ${malformedOk}`);
if (!(hiddenStartOk && twoKeysOk && noEntryOk && headReadOk && headRewrittenOk && malformedOk)) failed = true;

// Round 26 of CodeRabbit #321, in both copies of the tracker (gen3/ and gen3/scoring/). Tab A's own row cannot be read at
// its next event (getItem throws for its key), a contact, whose code's row cannot be written either: A's row stays as
// stored, its start and its codes, never given the value that is no row in their place (aside), and the session gives no
// visit, to A and to a fresh reader. Once both work again, A's next event records the one waiting, and the session gives
// no visit still. On 4117e24 A's key took the value, and the row was lost. Control (unreadContact above): the contact's
// row written, the row kept, the visit not eligible (CodeRabbit #321)
const GS = require(path.join(__dirname, '..', 'scoring', 'gen3_tracker.js'));
const readWith = (M, st) => sum(M.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15));
const unreadUnwritten = (M) => {
  const st = memoryStorage();
  let failing = false;
  const aView = { removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; },
    getItem: (k) => { if (failing && k === KA) throw new Error('SecurityError'); return st.getItem(k); },
    setItem: (k, x) => {
      if (failing && isOwnKey(k) && !isHeadKey(k)) throw new Error('QuotaExceededError');   // the contact rows
      st.setItem(k, x);
    } };
  const a = M.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  const evs = made(4, 2).events;
  feed(a, { visit_key: S1 }, evs[0], 'tab-a');
  feed(a, { visit_key: S1 }, evs[1], 'tab-a');
  failing = true;
  feed(a, { visit_key: S1 }, evs[2], 'tab-a');   // the contact, at 2 s
  const row = st.getItem(KA);
  const during = { row, head: st.getItem(KS1S), own: sum(a.snapshotAt(15)), fresh: readWith(M, st) };
  failing = false;
  feed(a, { visit_key: S1 }, evs[3], 'tab-a');
  return { during, own: sum(a.snapshotAt(15)), fresh: readWith(M, st), d: st.getItem(KD1) };
};
const keptRow = (text) => {
  try { const r = JSON.parse(text); return r.start === uu(T0) && r.ev.map((e) => e[1]).join(' ') === 'V s'; } catch (e) { return false; }
};
const unreadUnwrittenOk = [G, GS].map(unreadUnwritten).every((r) => keptRow(r.during.row) && r.during.head === '0'
  && r.during.own === null && r.during.fresh === null && r.own === null && r.fresh === null);
// Tab A's contact cannot be written in its code's row: A gives its key the value that is no row, then stores its row,
// with the contact, in its place. Tab B, whose contact cannot be written and whose own key takes no write, then gives
// A's stored key the value: A's next event keeps it there, and A's read takes it over the row in its memory, as a fresh
// reader does: no visit. On 4117e24 A still counted that value as its own, and its read gave the visit from its memory
// without either contact. Control: B's event no contact: A's key keeps A's row, and A's read gives the visit from its
// memory, with A's contact, not eligible (CodeRabbit #321)
const ownedMarker = (bContact) => {
  const st = memoryStorage();
  const KB = 'gen3_bc|' + S1 + '|tab-b';
  let failA = false;
  const aView = failingKeys(st, (k) => failA && isOwnKey(k) && !isHeadKey(k));
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  made(5, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  failA = true;
  feed(a, { visit_key: S1 }, contactA, 'tab-a');   // the contact, at 6 s
  failA = false;
  const afterA = st.getItem(KA);
  const b = G.createGen3Tracker(namingS1, vocab, {
    storage: failingKeys(st, (k) => k === KB || (isOwnKey(k) && !isHeadKey(k))), now: LATE });
  feed(b, { visit_key: S1 }, bContact ? later(contactA, 1000) : later(codeAt(T0 + 6000), 1000), 'tab-b');
  const afterB = st.getItem(KA);
  feed(a, { visit_key: S1 }, { event: 'search_submitted', uuid: uu(T0 + 8000), chain: '',
    props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' } }, 'tab-a');
  return { afterA, afterB, kept: st.getItem(KA), own: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
};
const [markedByB, notMarked] = [true, false].map(ownedMarker);
const holdsD = (text) => { try { return JSON.parse(text).ev.some((e) => e[1] === 'D'); } catch (e) { return false; } };
const ownedMarkerOk = holdsD(markedByB.afterA)
  && markedByB.afterB === '1' && markedByB.kept === '1' && markedByB.own === null && markedByB.fresh === null
  && notMarked.afterB === notMarked.afterA && notMarked.kept === notMarked.afterA && holdsD(notMarked.kept)
  && notMarked.own !== null && notMarked.own.eligible === false && notMarked.own.seq === 'V:0 s:1 s:2 s:3 s:4 D:6 s:8';
console.log(`tracker, round 26: a tab's own row that cannot be read beside a contact that cannot be written, its start `
  + `and codes kept, in both copies ${unreadUnwrittenOk}; a value another tab gives a key whose own value this tab wrote `
  + `over ${ownedMarkerOk}`);
if (!(unreadUnwrittenOk && ownedMarkerOk)) failed = true;

// Round 27 of CodeRabbit #321, in both copies of the tracker. Tab A's own row cannot be read (getItem throws for its key)
// at its next 1,001 events: past 1,000 waiting, the oldest is given up, and the session gives no visit, to A and to a
// fresh reader, while the row still fails and after it reads again. A's key is not written over: it keeps the row as
// stored, its start and its one code, and the session's own row holds the value that is no row. On 20bf490 A's key took
// the value, and the row was lost. Control: with 1,000 waiting none is given up; A's row and the session's own row stay
// as stored while the row fails, and once it reads again A and a fresh reader read the same visit (CodeRabbit #321)
const overflow = (M, n) => {
  const st = memoryStorage();
  let failing = false;
  const aView = { removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; },
    getItem: (k) => { if (failing && k === KA) throw new Error('SecurityError'); return st.getItem(k); },
    setItem: (k, x) => st.setItem(k, x) };
  const a = M.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  feed(a, { visit_key: S1 }, made(1, -1).events[0], 'tab-a');
  const before = { row: st.getItem(KA), head: st.getItem(KS1S) };
  failing = true;
  for (let i = 1; i <= n; i += 1) feed(a, { visit_key: S1 }, codeAt(T0 + 10 * i), 'tab-a');
  const during = { row: st.getItem(KA), head: st.getItem(KS1S), own: sum(a.snapshotAt(15)), fresh: readWith(M, st) };
  failing = false;
  feed(a, { visit_key: S1 }, codeAt(T0 + 10 * (n + 1)), 'tab-a');
  return { before, during, row: st.getItem(KA), head: st.getItem(KS1S), own: sum(a.snapshotAt(15)),
    fresh: readWith(M, st) };
};
const firstRow = (text) => {
  try { const r = JSON.parse(text); return r.start === uu(T0) && r.ev.map((e) => e[1]).join(' ') === 'V'; } catch (e) { return false; }
};
const overflowOk = [G, GS].every((M) => {
  const [kept, gone] = [1000, 1001].map((n) => overflow(M, n));
  return firstRow(gone.before.row) && gone.before.head !== null && gone.before.head !== '0'
    && gone.during.row === gone.before.row && gone.during.head === '0' && gone.during.own === null
    && gone.during.fresh === null && gone.row === gone.before.row && gone.head === '0' && gone.own === null
    && gone.fresh === null
    && kept.during.row === kept.before.row && kept.during.head === kept.before.head && kept.during.own === null
    && kept.own !== null && kept.own.eligible && kept.own.seq.split(' ').length === 200
    && JSON.stringify(kept.fresh) === JSON.stringify(kept.own);
});
// The reviewer's case after round 26 (headRewritten above, F's first event at 5 s): S1's own row named B, whose row is
// in its memory alone; A's contact, row and value could not be written, and A removed that row. F, new to S1, whose
// writes work, captures its first event 6 s after S1 began, with no row of S1 stored at all: F writes no first row
// anew, keeps its row in its memory, and gives no visit, nor does a fresh reader after it, nor B, named nowhere. On
// 20bf490 F wrote a first row and its own, and a fresh reader took the visit from F's row, eligible, without A's
// contact (CodeRabbit #321)
const lateF = [true, false].map((readFirst) => headRewritten(readFirst, 5000));
const lateFOk = lateF.every((r) => r.gone && !r.rewritten && r.fresh === null && r.fOwn === null && r.fKey === null
  && r.bSnap === null && r.bNext === null && !r.bNamed);
// ... a session's first own row is written by a tab whose first event of it comes as it begins: 4.9 s after its id's
// time, the session's own row and the tab's row are written, and the tab and a fresh reader read one visit; 5.1 s
// after, neither is written, and neither the tab nor a fresh reader reads a visit. A session whose id is no UUIDv7
// tells no time: its first own row is written whenever its first event comes (CodeRabbit #321)
const firstAt = (sid, ms) => {
  const st = memoryStorage();
  const posthog = { get_session_id: () => sid };
  const a = G.createGen3Tracker(posthog, vocab, { storage: st, now: LATE });
  feed(a, { visit_key: sid }, Object.assign({}, made(1, -1).events[0], { uuid: uu(ms) }), 'tab-a');
  feed(a, { visit_key: sid }, codeAt(ms + 1000), 'tab-a');
  return { head: st.getItem(headKey(sid)) !== null, row: st.getItem('gen3_bc|' + sid + '|tab-a') !== null,
    own: sum(a.snapshotAt(15)), fresh: sum(G.createGen3Tracker(posthog, vocab, { storage: st, now: LATE }).snapshotAt(15)) };
};
const [inTime, tooLate, legacyLate] = [firstAt(S1, T0 + 3900), firstAt(S1, T0 + 4100), firstAt('legacy-late', T0 + 600000)];
const firstAtOk = inTime.head && inTime.row && inTime.own !== null && inTime.own.eligible
  && JSON.stringify(inTime.fresh) === JSON.stringify(inTime.own)
  && !tooLate.head && !tooLate.row && tooLate.own === null && tooLate.fresh === null
  && legacyLate.head && legacyLate.row && legacyLate.own !== null && legacyLate.own.eligible;
// A lost update of S1's own row is no invalidation, in both copies: tabs A and B read the row before either writes it.
// A names itself there, its own row's write failing (kept in its memory); B then writes its copy, naming B and not A.
// A's next event, its writes working again, names A in the row again and stores A's row: A and a fresh reader read the
// codes of all three tabs. On 20bf490 A took the missing name for the row written anew (replaced), gave the session up,
// and never stored its row. Control (headRewrittenOk above): a row written anew, with a mark of its own, still gives
// the session up (CodeRabbit #321)
const lostUpdate = (M) => {
  const st = memoryStorage();
  feed(M.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }), { visit_key: S1 }, made(1, -1).events[0], 'tab-x');
  const stale = st.getItem(KS1S);   // B's read of S1's own row, before A writes it
  let aFails = true;
  const a = M.createGen3Tracker(namingS1, vocab, { storage: failingKeys(st, (k) => aFails && k === KA), now: LATE });
  feed(a, { visit_key: S1 }, codeAt(T0 + 1000), 'tab-a');
  const namedA = JSON.parse(st.getItem(KS1S)).tabs.indexOf('tab-a') >= 0;
  let stalely = true;
  const bView = { getItem: (k) => (stalely && k === KS1S ? stale : st.getItem(k)),
    setItem: (k, x) => { st.setItem(k, x); if (k === KS1S) stalely = false; },
    removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; } };
  feed(M.createGen3Tracker(namingS1, vocab, { storage: bView, now: LATE }), { visit_key: S1 }, codeAt(T0 + 2000), 'tab-b');
  const lost = JSON.parse(st.getItem(KS1S)).tabs.indexOf('tab-a') < 0;
  aFails = false;
  feed(a, { visit_key: S1 }, codeAt(T0 + 3000), 'tab-a');
  return { namedA, lost, back: JSON.parse(st.getItem(KS1S)).tabs.indexOf('tab-a') >= 0, aRow: st.getItem(KA) !== null,
    own: sum(a.snapshotAt(15)), fresh: readWith(M, st) };
};
const lostUpdateOk = [G, GS].map(lostUpdate).every((r) => r.namedA && r.lost && r.back && r.aRow && r.own !== null
  && r.own.eligible && r.own.seq === 'V:0 s:1 s:2 s:3' && JSON.stringify(r.fresh) === JSON.stringify(r.own));
// ... the session's own row with a mark that is no text, or an empty one, is no session's own row: a read gives no
// visit, as for any value there that is no row; with a mark of text, or none (a row an older tracker wrote), it gives
// the visit (CodeRabbit #321)
const markOf = (gen) => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const head = JSON.parse(st.getItem(KS1S));
  st.setItem(KS1S, JSON.stringify(Object.assign(head, { gen })));
  return readOn(st, namingS1);
};
const markOk = markOf(5) === null && markOf('') === null && markOf(['g']) === null
  && markOf('g1') !== null && markOf('g1').eligible && markOf(undefined) !== null && markOf(undefined).eligible;
console.log(`tracker, round 27: past 1,000 events waiting, the oldest given up without a write over the tab's own key, `
  + `its start and code kept and the session no visit, in both copies ${overflowOk}; a session's own row another tab `
  + `removed, not written anew by a tab whose first event came 6 s after the session began: no visit ${lateFOk}; a `
  + `first row at 4.9 s, none at 5.1 s, and one at any time for an id that is no UUIDv7 ${firstAtOk}; a lost update of `
  + `the session's own row named in again, in both copies ${lostUpdateOk}; a mark that is no text read as no row `
  + `${markOk}`);
if (!(overflowOk && lateFOk && firstAtOk && lostUpdateOk && markOk)) failed = true;

// Round 28. A row of S1's own written anew, with a mark of its own, as only a tab that met no mark of S1 (BORN) writes
// one (a tab of an older tracker, say): B, which the row it replaced named, its row in its memory alone, gives S1 up,
// before its next event and after it, and does not name itself there, also when that event comes before any read of
// B since the row was written anew. The mark kept (lostUpdate above) names it in again (CodeRabbit #321)
const rewrittenAnew = (readFirst) => {
  const st = memoryStorage();
  const b = G.createGen3Tracker(namingS1, vocab, {
    storage: failingKeys(st, (k) => k === 'gen3_bc|' + S1 + '|tab-b'), now: LATE });
  made(3, -1).events.forEach((e) => feed(b, { visit_key: S1 }, e, 'tab-b'));
  const named = JSON.parse(st.getItem(KS1S)).tabs.indexOf('tab-b') >= 0;
  st.setItem(KS1S, JSON.stringify({ start: null, first: {}, ev: [], tabs: ['tab-f'], gen: 'another-mark' }));
  const snap = readFirst ? sum(b.snapshotAt(15)) : null;
  feed(b, { visit_key: S1 }, codeAt(T0 + 4000), 'tab-b');
  return { named, snap, next: sum(b.snapshotAt(15)), bNamed: JSON.parse(st.getItem(KS1S)).tabs.indexOf('tab-b') >= 0 };
};
const rewrittenAnewOk = [true, false].map(rewrittenAnew).every((r) => r.named && r.snap === null && r.next === null
  && !r.bNamed);
// A first row's mark is written before the row (storeSessionRow): tab U's first event comes while tab T, which has
// written S1's mark, has yet to write S1's own row. U writes no row then, its row in its memory, and gives no visit;
// at its next event S1's own row is there, and U names itself and stores its row: a fresh reader reads both tabs'
// codes, eligible (CodeRabbit #321)
const bornRace = (() => {
  const st = memoryStorage();
  const u = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  let uFirst = null;
  const tView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (k === KS1S && uFirst === null) {
        feed(u, { visit_key: S1 }, codeAt(T0 + 1000), 'tab-u');
        uFirst = { mark: st.getItem('gen3_bc|' + S1 + '|!born') !== null, head: st.getItem(KS1S),
          uKey: st.getItem('gen3_bc|' + S1 + '|tab-u'), u: sum(u.snapshotAt(15)) };
      }
      st.setItem(k, x);
    } };
  const t = G.createGen3Tracker(namingS1, vocab, { storage: tView, now: LATE });
  feed(t, { visit_key: S1 }, made(1, -1).events[0], 'tab-t');
  feed(u, { visit_key: S1 }, codeAt(T0 + 2000), 'tab-u');
  return { uFirst, uKey: st.getItem('gen3_bc|' + S1 + '|tab-u') !== null, tabs: JSON.parse(st.getItem(KS1S)).tabs,
    fresh: readOn(st, namingS1) };
})();
const bornRaceOk = bornRace.uFirst !== null && bornRace.uFirst.mark && bornRace.uFirst.head === null
  && bornRace.uFirst.uKey === null && bornRace.uFirst.u === null && bornRace.uKey
  && bornRace.tabs.indexOf('tab-t') >= 0 && bornRace.tabs.indexOf('tab-u') >= 0
  && bornRace.fresh !== null && bornRace.fresh.eligible && bornRace.fresh.seq === 'V:0 s:1 s:2';
// ... and a first row that cannot be written after its mark: the mark stays, and the claim with it, whether the
// storage takes removals or not; the tab gives no visit until it finishes its row, nor does another tab, which writes
// no row of S1. Once the storage writes again, the tab's next event writes the first row, and a fresh reader gives the
// visit. On c3217d6 the mark went when it could, and a contact's removal of the claim around it let a fresh tab publish
// S1 without the contact (CodeRabbit #321, round 43). Before, with the mark gone, another tab wrote the first row
const bornAlone = (removable) => {
  const st = memoryStorage();
  let rowFails = true;
  const tView = { getItem: (k) => st.getItem(k), key: (i) => st.key(i), get length() { return st.length; },
    removeItem: (k) => { if (!removable && k.endsWith('|!born')) throw new Error('SecurityError'); st.removeItem(k); },
    setItem: (k, x) => { if (rowFails && k === KS1S) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const t = G.createGen3Tracker(namingS1, vocab, { storage: tView, now: LATE });
  made(2, -1).events.forEach((e) => feed(t, { visit_key: S1 }, e, 'tab-t'));
  const mark = st.getItem('gen3_bc|' + S1 + '|!born') !== null;
  const claim = st.getItem('gen3_bc|' + S1 + '|!claim') !== null;
  const tRead = sum(t.snapshotAt(15));
  const u = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  feed(u, { visit_key: S1 }, codeAt(T0 + 2000), 'tab-u');
  const seen = { mark, claim, t: tRead, u: sum(u.snapshotAt(15)), head: st.getItem(KS1S) };
  rowFails = false;
  feed(t, { visit_key: S1 }, codeAt(T0 + 3000), 'tab-t');
  return Object.assign(seen, { finished: st.getItem(KS1S) !== null, fresh: readOn(st, namingS1) });
};
const [bornGone, bornStays] = [true, false].map(bornAlone);
const bornAloneOk = [bornGone, bornStays].every((r) => r.mark && r.claim && r.t === null && r.u === null
  && r.head === null && r.finished && r.fresh !== null && r.fresh.eligible && r.fresh.seq === 'V:0 s:1 s:3');
// The reviewer's case after round 27: tab A's writes all fail, so its S1 row, eligible, is in its memory alone, never
// named. B publishes S2: B's row, S2's own row and S2's mark are stored. B's next event is a contact whose row cannot
// be written, and of B's key only the value that is no row fits: S2's own row goes (invalidate). A, whose posthog-js
// still names S1, reads S2, which S2's mark and that value keep: no visit, nor for a fresh reader; on 3ad367a A read
// S1 from its memory, eligible. Control, a first publication that failed: B's first event of S2 is that contact, so
// nothing of S2 was written but the value, and A reads S1 from its memory, eligible, as before (CodeRabbit #321)
const hiddenS2 = (published) => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(st), now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const before = sum(a.snapshotAt(15));
  const KB2 = 'gen3_bc|' + S2 + '|tab-b';
  let failing = !published;
  const bView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (failing && (k === contactKey(S2, 'D') || (k === KB2 && String(x).length > 1))) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  const b = G.createGen3Tracker({ get_session_id: () => S2 }, vocab, { storage: bView, now: LATE });
  if (published) feed(b, { visit_key: S2 }, s2First, 'tab-b');
  const stored = st.getItem(KB2) !== null && st.getItem(headKey(S2)) !== null;
  failing = true;
  feed(b, { visit_key: S2 }, later(made(2, 1).events[1], 3600000), 'tab-b');
  return { before, stored, key: st.getItem(KB2), head: st.getItem(headKey(S2)),
    mark: st.getItem('gen3_bc|' + S2 + '|!born') !== null, pub: st.getItem('gen3_bc|' + S2 + '|!pub') !== null,
    a: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
};
const [s2Published, s2Failed] = [true, false].map(hiddenS2);
const hiddenS2Ok = [s2Published, s2Failed].every((r) => r.before !== null && r.before.eligible && r.head === null)
  && s2Published.key === '1' && s2Failed.key === '0'
  && s2Published.stored && s2Published.mark && s2Published.pub && s2Published.a === null && s2Published.fresh === null
  && !s2Failed.stored && !s2Failed.mark && !s2Failed.pub && s2Failed.a !== null && s2Failed.a.sid === S1
  && s2Failed.a.eligible && JSON.stringify(s2Failed.a) === JSON.stringify(s2Failed.before);
// The reviewer's case after round 27, with no session named (no SDK getter): A holds S1's row in its memory alone, its
// last event later than any of S2's; B then publishes S2; a row of a session whose id is no UUIDv7 has an earlier last
// event than both. A reads S2: the older UUIDv7 session gives way to the newest one before the time of the events
// decides between that one and the other; on 3ad367a A read S1, whose last event is the latest. Control: without S2, A
// reads S1, eligible (CodeRabbit #321)
const legacyOrder = (withS2) => {
  const st = memoryStorage();
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: 'legacy-session' },
    later(made(1, -1).events[0], -5000), 'tab-z');
  const a = G.createGen3Tracker(null, vocab, { storage: failingWrites(st), now: LATE });
  feed(a, { visit_key: S1 }, made(1, -1).events[0], 'tab-a');
  feed(a, { visit_key: S1 }, codeAt(T0 + 3700000), 'tab-a');
  if (withS2) feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S2 }, s2First, 'tab-b');
  return sum(a.snapshotAt(15));
};
const [withS2, withoutS2] = [true, false].map(legacyOrder);
const legacyOrderOk = withS2 !== null && withS2.sid === S2 && withS2.eligible
  && withoutS2 !== null && withoutS2.sid === S1 && withoutS2.eligible;
console.log(`tracker, round 28: a row of the session's own written anew with a mark of its own gives the session up `
  + `${rewrittenAnewOk}; a tab's first event between another's mark and row waits, then names itself ${bornRaceOk}; a `
  + `first row that cannot be written keeps its mark, the visit given once its tab writes it ${bornAloneOk}; a newer `
  + `session whose only row gave way to the value is still the newer, one never published is not ${hiddenS2Ok}; a `
  + `row whose `
  + `id is no UUIDv7 leaves an older UUIDv7 session behind the newest ${legacyOrderOk}`);
if (!(rewrittenAnewOk && bornRaceOk && bornAloneOk && hiddenS2Ok && legacyOrderOk)) failed = true;
// The reviewer's case after round 28 (hiddenS2 above, in its thread): B writes S2's mark (BORN) and S2's own row, but
// no row of its own fits; its next event is a contact whose row cannot be written, and of B's key only the value that
// is no row fits. S2 was never published (no PUB): A reads S1, from its memory or, its writes working, from the
// storage, where a fresh reader reads it too; on 27b6a7f S2's mark beside that value took S2 for the newer session, and
// gave no visit (CodeRabbit #321)
const unpublishedS2 = (aStores) => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aStores ? st : failingWrites(st), now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const before = sum(a.snapshotAt(15));
  const KB2 = 'gen3_bc|' + S2 + '|tab-b';
  const bView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (k === contactKey(S2, 'D') || (k === KB2 && String(x).length > 1)) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  const b = G.createGen3Tracker({ get_session_id: () => S2 }, vocab, { storage: bView, now: LATE });
  feed(b, { visit_key: S2 }, s2First, 'tab-b');
  const ownWritten = st.getItem(headKey(S2)) !== null && st.getItem('gen3_bc|' + S2 + '|!born') !== null
    && st.getItem(KB2) === null;
  feed(b, { visit_key: S2 }, later(made(2, 1).events[1], 3600000), 'tab-b');
  return { before, ownWritten, key: st.getItem(KB2), head: st.getItem(headKey(S2)),
    pub: st.getItem('gen3_bc|' + S2 + '|!pub'), a: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
};
// ... and the mark of a publication that does not fit beside the older session's rows is written in the space they
// leave once they go: B's row of S2 is stored, its mark refused while S1's rows are there (CodeRabbit #321)
const pubAfterRetire = (() => {
  const st = memoryStorage();
  made(3, -1).events.forEach((e) => feed(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }),
    { visit_key: S1 }, e, 'tab-a'));
  const KA1 = 'gen3_bc|' + S1 + '|tab-a';
  const before = st.getItem(KA1) !== null;
  const bView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (k === 'gen3_bc|' + S2 + '|!pub' && st.getItem(KA1) !== null) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  feed(G.createGen3Tracker({ get_session_id: () => S2 }, vocab, { storage: bView, now: LATE }), { visit_key: S2 },
    s2First, 'tab-b');
  return { before, s1Gone: st.getItem(KA1) === null, b: st.getItem('gen3_bc|' + S2 + '|tab-b') !== null,
    pub: st.getItem('gen3_bc|' + S2 + '|!pub') !== null };
})();
// The reviewer's case after round 29 (hiddenS2 above, in its thread): B's row of S2 is stored in full, but neither
// write of S2's publication mark (PUB) goes through, before or after the older rows go; B's next event is a contact
// whose row cannot be written, nor B's row with it, and B's key takes the value in place of its row. That value says
// the row was stored ('1', UNREADABLE_PUBLISHED), so S2 stays the newer session: A, whose SDK still names S1 and whose
// memory alone holds S1's row, and a fresh reader give no visit; on b1d7739 the value ('0') left no trace of the
// publication, and A read S1 again, eligible (CodeRabbit #321). A second contact of B's, written nowhere either, has
// B write the value again over its own '1': it stays '1', and A and a fresh reader still give no visit (CodeRabbit
// #321). unpublishedS2 above stays its control: a row never stored gives '0'.
const pubRefused = (aStores) => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aStores ? st : failingWrites(st), now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const before = sum(a.snapshotAt(15));
  const KB2 = 'gen3_bc|' + S2 + '|tab-b';
  let contacts = false;
  const bView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (k === 'gen3_bc|' + S2 + '|!pub' || (contacts && (k === contactKey(S2, 'D') || (k === KB2 && String(x).length > 1)))) {
        throw new Error('QuotaExceededError');
      }
      st.setItem(k, x);
    } };
  const b = G.createGen3Tracker({ get_session_id: () => S2 }, vocab, { storage: bView, now: LATE });
  feed(b, { visit_key: S2 }, s2First, 'tab-b');
  const stored = st.getItem(KB2) !== null && String(st.getItem(KB2)).length > 1;
  contacts = true;
  feed(b, { visit_key: S2 }, later(made(2, 1).events[1], 3600000), 'tab-b');
  const once = { key: st.getItem(KB2), a: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
  feed(b, { visit_key: S2 }, later(made(2, 1).events[1], 3601000), 'tab-b');
  return { before, stored, once, key: st.getItem(KB2), pub: st.getItem('gen3_bc|' + S2 + '|!pub'),
    a: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
};
const pubRefusedOk = [false, true].map(pubRefused).every((r) => r.before !== null && r.before.sid === S1
  && r.before.eligible && r.stored && r.pub === null && r.once.key === '1' && r.once.a === null
  && r.once.fresh === null && r.key === '1' && r.a === null && r.fresh === null);
// ... and the value another tab wrote over this tab's stored row, read where this tab holds a newer copy of that row in
// its memory (markedElsewhere): A stores its row of S2 in full, neither write of S2's mark (PUB) going through, then
// keeps its next copy in memory (its write fails); B, whose own key takes nothing, gives A's stored row the value of a
// contact it cannot write, '1'. C's row of S1 is still there: A's removal of S1's rows failed. A gives no visit, as a
// fresh reader gives none: S2 is published by the value, whichever way it is read; read from memory as unpublished,
// it gave A C's visit of S1, eligible (CodeRabbit #321)
const pubElsewhere = (() => {
  const st = memoryStorage();
  made(3, -1).events.forEach((e) => feed(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }),
    { visit_key: S1 }, e, 'tab-c'));
  const before = readOn(st, namingS1);
  const KA2 = 'gen3_bc|' + S2 + '|tab-a';
  let aFails = false;
  const aView = { getItem: (k) => st.getItem(k), key: (i) => st.key(i), get length() { return st.length; },
    removeItem: (k) => { if (k.indexOf('gen3_bc|' + S1 + '|') === 0) throw new Error('SecurityError'); st.removeItem(k); },
    setItem: (k, x) => {
      if (k === 'gen3_bc|' + S2 + '|!pub' || (aFails && k === KA2)) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  const a = G.createGen3Tracker({ get_session_id: () => S2 }, vocab, { storage: aView, now: LATE });
  feed(a, { visit_key: S2 }, s2First, 'tab-a');
  const stored = String(st.getItem(KA2)).length > 1;
  aFails = true;
  feed(a, { visit_key: S2 }, later(s2First, 1000), 'tab-a');
  const KB2 = 'gen3_bc|' + S2 + '|tab-b';
  const bView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (k === KB2 || k === contactKey(S2, 'D')) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  feed(G.createGen3Tracker({ get_session_id: () => S2 }, vocab, { storage: bView, now: LATE }), { visit_key: S2 },
    later(made(2, 1).events[1], 3602000), 'tab-b');
  return { before, stored, key: st.getItem(KA2), c: st.getItem('gen3_bc|' + S1 + '|tab-c') !== null,
    pub: st.getItem('gen3_bc|' + S2 + '|!pub'), a: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
})();
const pubElsewhereOk = pubElsewhere.before !== null && pubElsewhere.before.sid === S1 && pubElsewhere.before.eligible
  && pubElsewhere.stored && pubElsewhere.key === '1' && pubElsewhere.c && pubElsewhere.pub === null
  && pubElsewhere.a === null && pubElsewhere.fresh === null;
const [unpubMemory, unpubStored] = [false, true].map(unpublishedS2);
const unpublishedOk = [unpubMemory, unpubStored].every((r) => r.before !== null && r.before.sid === S1 && r.before.eligible
  && r.ownWritten && r.key === '0' && r.head === null && r.pub === null
  && JSON.stringify(r.a) === JSON.stringify(r.before))
  && unpubMemory.fresh === null && JSON.stringify(unpubStored.fresh) === JSON.stringify(unpubStored.before)
  && pubAfterRetire.before && pubAfterRetire.s1Gone && pubAfterRetire.b && pubAfterRetire.pub;
// Two tabs start S1 together: U finds no own row of S1 and no mark; so does T, which then writes S1's mark, S1's own
// row and its own row, as U writes the mark; U's write of S1's own row fails. The mark stays: the row T wrote is S1's,
// and the mark is its too, so that the row, once removed by a contact that could not be written, is not written anew;
// on 27b6a7f U took the mark away. Control (bornAlone above): with no own row there, U's failed first row takes its mark
// away (CodeRabbit #321)
const bornShared = (() => {
  const st = memoryStorage();
  const t = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  let tFed = false;
  const uView = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (k === 'gen3_bc|' + S1 + '|!born' && !tFed) {
        tFed = true;
        feed(t, { visit_key: S1 }, made(1, -1).events[0], 'tab-t');   // T's whole first event, between U's look and write
      }
      if (k === KS1S) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  const u = G.createGen3Tracker(namingS1, vocab, { storage: uView, now: LATE });
  feed(u, { visit_key: S1 }, codeAt(T0 + 1000), 'tab-u');
  return { tFed, mark: st.getItem('gen3_bc|' + S1 + '|!born') !== null, head: st.getItem(KS1S) !== null };
})();
const bornSharedOk = bornShared.tFed && bornShared.mark && bornShared.head;
// Tab C's row, read whole at the read's first look, holds a code of the visit; C, which knew no start, then left that
// code out (its `lost`) and wrote its row again, with a code captured in the millisecond the read began. The read's
// last look at C's row meets that `lost`, at or after the visit's start: no visit, as a fresh read gives none; on
// 27b6a7f the code's uuid, held from the first look, passed the last look's check, and the score's read was taken.
// Control: C's row written again as it was passes (CodeRabbit #321)
const lostDuring = (changed) => {
  const st = memoryStorage();
  feed(G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }), { visit_key: S1 }, made(1, -1).events[0], 'tab-a');
  const head = JSON.parse(st.getItem(KS1S));
  st.setItem(KS1S, JSON.stringify(Object.assign(head, { tabs: head.tabs.concat(['tab-c']) })));
  const KC = 'gen3_bc|' + S1 + '|tab-c';
  const code = uu(T0 + 2000, 3);
  const old = JSON.stringify({ start: null, first: {}, ev: [[code, 's']] });
  st.setItem(KC, old);
  const now = JSON.stringify({ start: null, first: {}, ev: [[uu(LATE(), 4), 's']], lost: code });
  // the read's second look at C's key, its check that each key listed is still there; its last look is the next
  const t = triggerOn(st, KC, 2, () => st.setItem(KC, changed ? now : old));
  const r = G.createGen3Tracker(namingS1, vocab, { storage: t.view, now: LATE });
  t.arm();
  const during = sum(r.snapshotAt(15));
  return { during, fresh: readOn(st, namingS1) };
};
const [lostChanged, lostSame] = [true, false].map(lostDuring);
const lostDuringOk = lostChanged.during === null && lostChanged.fresh === null
  && lostSame.during !== null && lostSame.during.seq === 'V:0 s:2' && lostSame.fresh !== null;
// The reviewer's case after round 29 (H9): A holds its row of S1 in its memory alone, its writes failing; at the read's
// last look another tab has just written the value over A's key, and the look at it throws. A gives no visit, as the
// value may be there; on b1d7739 a look that failed read as no value, and the row in memory passed. Controls: the look
// reads the value: no visit; no value and no failure: A's visit, eligible (CodeRabbit #321).
const lastLook = (mode) => {
  const st = memoryStorage();
  let armed = false;
  let calls = 0;
  const aView = { getItem: (k) => {
      if (armed && k === KA && (calls += 1) >= 2 && mode !== 'none') {
        st.setItem(KA, '0');
        if (mode === 'throws') throw new Error('SecurityError');
      }
      return st.getItem(k);
    },
    setItem: () => { throw new Error('QuotaExceededError'); }, removeItem: (k) => st.removeItem(k),
    key: (i) => st.key(i), get length() { return st.length; } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  armed = true;
  const snap = sum(a.snapshotAt(15));
  return { snap, calls };
};
const [lookThrows, lookValue, lookNone] = ['throws', 'value', 'none'].map(lastLook);
const lastLookOk = lookThrows.snap === null && lookThrows.calls >= 2 && lookValue.snap === null
  && lookNone.snap !== null && lookNone.snap.eligible && lookNone.calls >= 2;
// Round 40. One session's events of two window ids, A and B, in one tracker: A's early pageview starts the visit, its
// row in memory alone (its writes fail); B, whose rows are stored, then records 200 off-site codes and its own pageview.
// B's row is cut from the starts the storage holds, B's own, not A's in memory: cut from A's, it lost its pageview,
// the 201st code from there, and a fresh reader, which knows B's start alone, read the visit with no code and scored
// it (CodeRabbit #321). That reader gives "V:0"; the tracker, which knows A's start, its 200 codes from it; B's row
// keeps its 201 codes. So too when A's row was stored once, before its pageview, its later writes failing: the stored
// version has no start, and a fresh reader none of A's. And when A's pageview was stored, a later write of A's failing,
// B's row is cut from A's stored start, to 200, as both readers know it. Control: with A's writes working, both read
// the 200 codes from A's start, and B's row is cut to the 200 from it, as before
const memoryStart = (aEvents, failAfter) => {
  const st = memoryStorage();
  let aFails = failAfter === 0;
  const view = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (aFails && k.endsWith('|tab-a')) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const t = G.createGen3Tracker(namingS1, vocab, { storage: view, now: LATE });
  aEvents.forEach((e, i) => {
    feed(t, { visit_key: S1 }, e, 'tab-a');
    if (i + 1 === failAfter) aFails = true;
  });
  for (let i = 0; i < 200; i += 1) feed(t, { visit_key: S1 }, offHost(T0 + 1000 + i * 10), 'tab-b');
  feed(t, { visit_key: S1 }, pageAt(T0 + 300000), 'tab-b');
  const fresh = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15);
  const aRow = st.getItem(`gen3_bc|${S1}|tab-a`);
  const bRow = st.getItem(`gen3_bc|${S1}|tab-b`);
  return { fresh: sum(fresh), own: sum(t.snapshotAt(15)),
    aStart: aRow === null ? undefined : JSON.parse(aRow).start, bCodes: bRow === null ? null : JSON.parse(bRow).ev.length };
};
const pageAt = (ms) => Object.assign({}, made(1, -1).events[0], { uuid: uu(ms) });
const FROM_A = 'V:0 ' + Array(199).fill(null)
  .map((_, i) => `s:${G.formatSeconds(G.offsetSeconds(1000 + i * 10))}`).join(' ');
const memoryStarts = {
  failing: memoryStart([pageAt(T0)], 0),
  storedBefore: memoryStart([offHost(T0 - 500), pageAt(T0)], 1),
  storedStart: memoryStart([pageAt(T0), offHost(T0 + 500)], 1),
  working: memoryStart([pageAt(T0)], -1),
};
const same = (x, y) => JSON.stringify(x) === JSON.stringify(y);
const fromB = { sid: S1, eligible: true, seq: 'V:0' };
const fromA = { sid: S1, eligible: true, seq: FROM_A };
const memoryStartOk = memoryStarts.failing.aStart === undefined && same(memoryStarts.failing.fresh, fromB)
  && same(memoryStarts.failing.own, fromA) && memoryStarts.failing.bCodes === 201
  && memoryStarts.storedBefore.aStart === null && same(memoryStarts.storedBefore.fresh, fromB)
  && same(memoryStarts.storedBefore.own, fromA) && memoryStarts.storedBefore.bCodes === 201
  && memoryStarts.storedStart.aStart === uu(T0) && same(memoryStarts.storedStart.fresh, fromA)
  && memoryStarts.storedStart.bCodes === 200
  && memoryStarts.working.aStart === uu(T0) && same(memoryStarts.working.fresh, fromA)
  && same(memoryStarts.working.own, fromA) && memoryStarts.working.bCodes === 200;
console.log(`tracker, round 40: a row cut from the starts the storage holds, not one in memory alone: a fresh reader `
  + `reads the start's code ${memoryStartOk} (${Object.entries(memoryStarts).map(([k, v]) => `${k}: fresh `
    + `${v.fresh && v.fresh.seq.slice(0, 12)}, B's codes ${v.bCodes}`).join('; ')})`);
if (!memoryStartOk) failed = true;
console.log(`tracker, round 30: a session whose row was stored, its mark refused, stays the newer once that row gives `
  + `way to the value ${pubRefusedOk}, also in the tab that holds that row in memory ${pubElsewhereOk}; a look at a key `
  + `held in memory that fails at the read's end gives no visit ${lastLookOk}`);
if (!(pubRefusedOk && pubElsewhereOk && lastLookOk)) failed = true;
console.log(`tracker, round 29: a newer session whose own row and mark were written, never published, leaves the `
  + `older one readable, and a publication's mark that does not fit is written in the space the older rows leave `
  + `${unpublishedOk}; a first row another tab wrote while this tab's failed keeps its mark `
  + `${bornSharedOk}; a code left out during the read, met at its last look, gives no visit ${lostDuringOk}`);
if (!(unpublishedOk && bornSharedOk && lostDuringOk)) failed = true;
console.log(`tracker storage: a storage too full for two sessions' rows, the new one written in the room kept for it `
  + `${quotaOk}; a tab's own key kept ${slotOk}; one that takes no new value ${frozenOk}; another tab taking freed room `
  + `at once ${thiefOk}; a reader during the rotation ${readersOk}; a contact the old session's tab writes at each call `
  + `of the rotation (${failedRuns.length} failed, ${fittedRuns.length} written) ${contactKeptOk}; a newer session beside `
  + `a row kept in memory ${memOk}; a stored row that can no longer grow ${grownOk}, and that fits in the room the old `
  + `rows leave ${grownFitsOk}; ${tornRuns.length} reads a rotation runs through ${tornOk}; a row that cannot be read, `
  + `or is no row ${unreadableOk}; a session's own row that is no row, never written over, the session no visit ${keptBrokenOk}; a `
  + `null key(i) in a tab's listing ${nullKeyOk}; ${ONE_RUN ? 'no (left to the parent run)' : reorderSnaps.length} `
  + `listings another script's keys reorder, with C `
  + `named in the session's own row and not, and with a code only C's row holds ${reorderOk}; a key it puts back while `
  + `the read looks the keys up `
  + `${toggledOk}; a listing that misses the contact's rows and still looks whole ${fooledOk}, with a contact before the `
  + `start too ${preStartOk}; a contact before the start of the same code as a later one, written after it, beside a `
  + `listing that misses the later one's row ${sameCodeOk}; a session's own row written back from a copy read before a `
  + `contact that could not be written ${staleHeadOk}; two tabs' contacts before any start they knew, the later one's `
  + `row never stored ${twoEarlyOk}; a row key(i) misses named from the one-step listing ${namedAtOnceOk}; `
  + `a first event that is a contact neither its row nor its key fits for, beside a session's own row written back `
  + `from a copy ${firstContactOk}; an older session's rows beside a key that holds no row ${retireConcealedOk}; `
  + `an older session read beside a key of a newer one that holds no row, and its next event kept ${concealedS2Ok}; `
  + `a contact kept beside a row of a session whose id is no UUIDv7 ${mixedIdsOk}; a contact that could not be `
  + `written during a read's last pass ${lateInvalidationOk}; a value that is no row over another tab's row when its `
  + `own does not fit ${noRoomBetweenOk}; another tab's value over a row this tab holds in memory ${markedOverOk}; `
  + `a code's first contact kept for eligibleAt ${firstOfCodeOk}; `
  + `a contact whose tab's row was never stored, before the `
  + `start the read finds ${noRowOk}; a contact in the early row that a start stored later puts after it ${lateStartOk}; `
  + `a session's own row not written again while a contact is only in a tab's memory, also when no write could be `
  + `made at the contact ${restoreOk}; a contact row that cannot be written ${contactFailOk}; a listing that misses a row `
  + `without a contact ${nonContactOk}; a named row that is not there ${namedAbsentOk}; a contact made while a row is `
  + `read by its key ${duringByKeyOk}; a session's own row without tabs beside rows in memory ${noTabsOk}; a new `
  + `session's own row alone ${headAloneOk}; every contact kept ${everyContactOk}; an older copy of the session's own `
  + `row written over the one that named a tab, beside a listing that misses its row ${staleRaceOk}; a named tab `
  + `closed before its row was stored ${closedOk}; a name that does not fit ${keepHeadOk}; a named row or a contact row `
  + `there but unreadable, the early row among them ${brokenByKeyOk}; an older session's own row removed first, then its `
  + `contact rows ${retireOk}; a contact made `
  + `during the read's last look at the session's own row ${duringLastOk}; `
  + `codes left out before a late start ${lostOk}; a visit that started after the read began `
  + `${boundaryOk}; the URL a tab keeps ${keptUrlOk}; an empty viewport width ${widthOk}; the width a tab keeps `
  + `by the grammar ${capturedWidthOk}`);
if (!(quotaOk && slotOk && frozenOk && thiefOk && readersOk && contactKeptOk && memOk && grownOk && grownFitsOk && tornOk
  && unreadableOk && keptBrokenOk && nullKeyOk && reorderOk && toggledOk && fooledOk && preStartOk && sameCodeOk && noRowOk
  && lateStartOk && restoreOk && contactFailOk && nonContactOk && staleHeadOk && twoEarlyOk && namedAtOnceOk
  && firstContactOk && retireConcealedOk && concealedS2Ok && mixedIdsOk && lateInvalidationOk && noRoomBetweenOk
  && markedOverOk && firstOfCodeOk
  && namedAbsentOk && duringByKeyOk && noTabsOk && headAloneOk && everyContactOk && staleRaceOk && closedOk && keepHeadOk
  && brokenByKeyOk && retireOk && duringLastOk && lostOk && boundaryOk && keptUrlOk && widthOk && capturedWidthOk))
  failed = true;

// Round 33 of CodeRabbit #321, in both copies of the tracker. With nothing of S1 stored, tab A gets a search 5.1 s after
// S1 began, then the pageview at S1's start, delivered after it: A writes no first row of S1 at the late event, and
// reads no visit from its memory then, as before (FRESH_MS); the pageview, earlier, makes A's first event of S1 come as
// S1 began, and A writes the first row and gives the visit, as the same events in time order do. On 4f6c718 the late
// event gave S1 up for good, and A never gave the visit. Controls: the late event alone, and a tab whose every event
// is late, write no first row and give no visit (CodeRabbit #321)
// ... each case with the module `M`, its fresh reader too, run with both copies: on df267a5 it ran with G alone, so a
// copy that gave the visit up would have passed (CodeRabbit #321)
const outOfOrder = (events, M) => {
  const st = memoryStorage();
  const a = M.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  const seen = events.map((e) => { feed(a, { visit_key: S1 }, e, 'tab-a'); return [st.getItem(KS1S) !== null, sum(a.snapshotAt(15))]; });
  return { seen, fresh: sum(M.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15)) };
};
const late51 = codeAt(T0 + 4100);   // 5.1 s after S1 began (T0 - 1 s)
const atStart = made(1, -1).events[0];   // the pageview, 1 s after S1's id: within FRESH_MS
const reorderedOk = [G, GS].every((M) => {
  const reordered = outOfOrder([late51, atStart], M);
  const inOrder = outOfOrder([atStart, late51], M);
  const allLate = outOfOrder([late51, codeAt(T0 + 4500)], M);
  return reordered.seen[0][0] === false && reordered.seen[0][1] === null
    && reordered.seen[1][0] === true && reordered.seen[1][1] !== null && reordered.seen[1][1].eligible === true
    && JSON.stringify(reordered.seen[1][1]) === JSON.stringify(inOrder.seen[1][1])
    && JSON.stringify(reordered.fresh) === JSON.stringify(inOrder.fresh) && inOrder.fresh !== null
    && allLate.seen.every(([head, snap]) => head === false && snap === null) && allLate.fresh === null;
});
// A starts S1, writes S1's mark (BORN) and its claim (CLAIM), cannot write S1's own row, and its look at it, to remove
// the mark, fails: A's first row is unfinished. B wrote S1's own row meanwhile, its writes failing then, its row in its
// memory alone; B's contact cannot be written anywhere, in a storage that takes removals: B removes S1's own row, and
// S1's claim with it. A's next event, the storage writing again, writes no row of S1: the claim is no longer A's, and
// no read gives the visit, which would lack B's contact. On 4f6c718 A wrote the row anew, and a fresh reader took the
// visit, eligible. Control: with no contact removal between, A's next event writes the first row, and a fresh read
// gives the visit (the reviewer's case after round 30, unfinishedFirst) (CodeRabbit #321)
const claimRemoved = (between) => {
  const st = memoryStorage();
  let aFails = true;
  let justFailed = false;
  const aView = { removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; },
    getItem: (k) => {
      if (justFailed && k === KS1S) { justFailed = false; throw new Error('SecurityError'); }
      return st.getItem(k);
    },
    setItem: (k, x) => {
      if (aFails && k === KS1S) { justFailed = true; throw new Error('QuotaExceededError'); }
      st.setItem(k, x);
    } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  feed(a, { visit_key: S1 }, made(1, -1).events[0], 'tab-a');
  const claimed = st.getItem('gen3_bc|' + S1 + '|!claim') !== null && st.getItem(KS1S) === null;
  let headBefore = false;
  if (between === 'another claim') {   // another tab's claim written over A's meanwhile
    st.setItem('gen3_bc|' + S1 + '|!claim', JSON.stringify({ start: null, first: {}, ev: [], claim: 'another-tab' }));
  }
  if (between === 'contact') {
    // B: S1's own row written as by a tab whose first row went through, its own row not stored (in its memory alone)
    st.setItem(KS1S, JSON.stringify({ start: null, first: {}, ev: [], tabs: ['tab-b'], gen: 'b-gen' }));
    headBefore = true;
    const b = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(st), now: LATE });
    feed(b, { visit_key: S1 }, Object.assign({}, made(4, 3).events[3], { uuid: uu(T0 + 3500) }), 'tab-b');
  }
  const removed = st.getItem(KS1S) === null && (between === 'another claim'
    || st.getItem('gen3_bc|' + S1 + '|!claim') === null);
  aFails = false;
  feed(a, { visit_key: S1 }, codeAt(T0 + 4000), 'tab-a');
  return { claimed, headBefore, removed, head: st.getItem(KS1S) !== null, a: sum(a.snapshotAt(15)),
    fresh: readOn(st, namingS1) };
};
// ... and with another tab's claim over A's meanwhile, A writes no row either: the claim is not A's (CodeRabbit #321)
const claimRuns = [claimRemoved('contact'), claimRemoved('nothing'), claimRemoved('another claim')];
// ... and a first row that cannot be written, the look at it working: the mark and the claim stay, the row A's to
// finish at a later event (bornAlone, claimRemoved above); on c3217d6 both went (CodeRabbit #321, round 43)
const claimKept = (() => {
  const st = memoryStorage();
  const view = { removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; },
    getItem: (k) => st.getItem(k),
    setItem: (k, x) => { if (k === KS1S) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  feed(G.createGen3Tracker(namingS1, vocab, { storage: view, now: LATE }), { visit_key: S1 }, made(1, -1).events[0],
    'tab-a');
  return st.getItem('gen3_bc|' + S1 + '|!born') !== null && st.getItem('gen3_bc|' + S1 + '|!claim') !== null;
})();
// ... and the same first row that cannot be written while a contact's removal takes the claim away: A writes S1's
// claim and mark, its row fails, and C, whose contact cannot be written in a storage that takes removals, removes S1's
// claim and row (invalidate), during A's failed write, or after A's event. A never removes the mark, so the mark stays
// whatever came between, and in a storage that still takes no write as in one that does: U, a fresh tab once the
// storage writes again, writes no row of S1 and reads no visit, which would lack C's contact; nor does A's next
// event, its claim gone, nor a fresh reader. On cc5db3f A removed the mark whatever the claim; on c3217d6 it removed
// it while its claim held, and a removal of the claim right after, or a mark that could not be written back, let U
// publish S1 without the contact (CodeRabbit #321, rounds 42 and 43). Control: claimRemoved('nothing') above
const claimTaken = (when) => {
  const st = memoryStorage();
  let pending = true;   // C's contact not made yet
  let bornRemovals = 0;
  const contactOfC = () => {
    pending = false;
    const c = G.createGen3Tracker(namingS1, vocab, { storage: failingWrites(st), now: LATE });
    feed(c, { visit_key: S1 }, Object.assign({}, made(4, 3).events[3], { uuid: uu(T0 + 3500) }), 'tab-c');
  };
  let aFails = true;
  const aView = { key: (i) => st.key(i), get length() { return st.length; }, getItem: (k) => st.getItem(k),
    removeItem: (k) => {
      if (k === 'gen3_bc|' + S1 + '|!born') bornRemovals += 1;
      st.removeItem(k);
    },
    setItem: (k, x) => {
      if (aFails && k === KS1S) {
        if (when === 'during the failed write' && pending) contactOfC();
        throw new Error('QuotaExceededError');
      }
      st.setItem(k, x);
    } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  feed(a, { visit_key: S1 }, made(1, -1).events[0], 'tab-a');
  if (when === 'after the failed write') contactOfC();
  const after = { taken: !pending, claim: st.getItem('gen3_bc|' + S1 + '|!claim') !== null,
    mark: st.getItem('gen3_bc|' + S1 + '|!born') !== null };
  aFails = false;
  feed(a, { visit_key: S1 }, codeAt(T0 + 4000), 'tab-a');
  const u = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  feed(u, { visit_key: S1 }, codeAt(T0 + 2000), 'tab-u');
  return Object.assign(after, { bornRemovals, head: st.getItem(KS1S) !== null, a: sum(a.snapshotAt(15)),
    u: sum(u.snapshotAt(15)), fresh: readOn(st, namingS1) });
};
const taken = ['during the failed write', 'after the failed write'].map(claimTaken);
const takenOk = taken.every((r) => r.taken && !r.claim && r.mark && r.bornRemovals === 0 && !r.head && r.a === null
  && r.u === null && r.fresh === null);
const claimOk = takenOk && claimRuns[0].claimed && claimRuns[0].headBefore && claimRuns[0].removed && !claimRuns[0].head
  && claimRuns[0].a === null && claimRuns[0].fresh === null
  && claimRuns[1].claimed && claimRuns[1].head && claimRuns[1].fresh !== null && claimRuns[1].fresh.eligible === true
  && claimRuns[1].a !== null && JSON.stringify(claimRuns[1].a) === JSON.stringify(claimRuns[1].fresh)
  && claimRuns[2].claimed && !claimRuns[2].head && claimRuns[2].a === null && claimRuns[2].fresh === null && claimKept;
// ... and a session given up in a storage that takes no write: A stores S1's first event, then its storage takes no
// write and its own row cannot be read (getItem throws) at its next 1,001 events: past 1,000 waiting, the oldest is
// given up, and the value that is no row cannot be written, so S1's own row is removed. Once the row reads again, A
// keeps it in its memory, which lacks the event given up: A gives no visit from it, nor does a fresh reader. A late
// first event gives the session up no more (above), so this is the read's guard for a session given up (abandoned)
// that no stored value conceals (CodeRabbit #321). Control: with 1,000 waiting, none is given up, and A gives the
// visit from its memory, eligible (CodeRabbit #321)
const noWriteOverflow = (M, n) => {
  const st = memoryStorage();
  let failing = null;   // null: the storage works; true: no write, and A's row cannot be read; false: no write
  const aView = { removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; },
    getItem: (k) => { if (failing && k === KA) throw new Error('SecurityError'); return st.getItem(k); },
    setItem: (k, x) => { if (failing !== null) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const a = M.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  feed(a, { visit_key: S1 }, made(1, -1).events[0], 'tab-a');   // S1's first event stored
  const stored = st.getItem(KS1S) !== null && st.getItem(KA) !== null;
  failing = true;
  for (let i = 1; i <= n; i += 1) feed(a, { visit_key: S1 }, codeAt(T0 + 10 * i), 'tab-a');
  failing = false;   // the row reads again; still no write
  feed(a, { visit_key: S1 }, codeAt(T0 + 10 * (n + 1)), 'tab-a');
  return { stored, head: st.getItem(KS1S) !== null, own: sum(a.snapshotAt(15)), fresh: readWith(M, st) };
};
const noWriteOk = [G, GS].every((M) => {
  const [kept, gone] = [1000, 1001].map((n) => noWriteOverflow(M, n));
  return gone.stored && !gone.head && gone.own === null && gone.fresh === null
    && kept.stored && kept.head && kept.own !== null && kept.own.eligible && kept.own.seq.split(' ').length === 200;
});
// ... and the claim is written before the mark, so a first publication left unfinished always has its owner's claim.
// A's first event of S1: the write of `failKey` fails (QuotaExceededError) and no removal can be made (removeItem
// throws). With the claim's write failing, nothing is written, neither mark nor row, and A's next event, the storage
// working again, writes the claim, the mark and the row: A and a fresh reader give the visit. On c936a83 the mark was
// written first and could not be removed: A's first row was unfinished without a claim, no later event finished it,
// and the session gave no visit. With the mark's write failing, the claim it followed goes again, and the next event
// publishes as well. Control: with the row's write failing, the mark that cannot be removed stays A's, beside A's
// claim, and A's next event finishes the row (CodeRabbit #321)
const claimFirst = (failKey) => {
  const st = memoryStorage();
  let failing = true;
  const aView = { key: (i) => st.key(i), get length() { return st.length; }, getItem: (k) => st.getItem(k),
    removeItem: (k) => { if (failing) throw new Error('SecurityError'); st.removeItem(k); },
    setItem: (k, x) => { if (failing && k === failKey) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const a = G.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  feed(a, { visit_key: S1 }, made(1, -1).events[0], 'tab-a');
  const after = { claim: st.getItem('gen3_bc|' + S1 + '|!claim') !== null, born: st.getItem('gen3_bc|' + S1 + '|!born') !== null,
    head: st.getItem(KS1S) !== null };
  failing = false;
  feed(a, { visit_key: S1 }, codeAt(T0 + 4000), 'tab-a');
  return { after, head: st.getItem(KS1S) !== null, a: sum(a.snapshotAt(15)), fresh: readOn(st, namingS1) };
};
const [claimFails, bornFails, headFails] = ['gen3_bc|' + S1 + '|!claim', 'gen3_bc|' + S1 + '|!born', KS1S].map(claimFirst);
const ownerOk = JSON.stringify(claimFails.after) === JSON.stringify({ claim: false, born: false, head: false })
  // the claim taken away when the mark's write fails: the removal throws here, so the claim stays, its owner's alone
  && bornFails.after.born === false && bornFails.after.head === false
  && JSON.stringify(headFails.after) === JSON.stringify({ claim: true, born: true, head: false })
  && [claimFails, bornFails, headFails].every((r) => r.head && r.a !== null && r.a.eligible === true
    && JSON.stringify(r.a) === JSON.stringify(r.fresh));
console.log(`tracker, round 34: a first row's claim written before its mark, so a first publication left unfinished is `
  + `finished at a later event, a claim that cannot be written leaving nothing ${ownerOk}`);
if (!ownerOk) failed = true;
console.log(`tracker, round 33: a session's first event delivered after a late one makes the tab write the first row, `
  + `as in time order, and late events alone write none ${reorderedOk}; a contact's removal of the session's own row `
  + `removes the claim of an unfinished first row, which is then not written anew ${claimOk}; a session given up where `
  + `no write can be made gives no visit from the tab's memory, in both copies ${noWriteOk}`);
if (!(reorderedOk && claimOk && noWriteOk)) failed = true;
// The reviewer's case after round 41: S1 has a stored pageview and a contact, and a tab forwards a later event with the
// capitals of S1's id. It joins S1, kept under the same small letters: no key is made under the capitals, none of S1's
// rows goes, and S1 stays not eligible, read through either case of its id. On cc5db3f the event's rows were stored
// under the capitals as a newer session's, and S1's went with its contact (CodeRabbit #321, round 42). Controls: an id
// that is no UUIDv7 is kept as given; sameSession takes the same UUIDv7 in either case for one session, and two
// UUIDv7s, two cases of another id, or what is no text for none
const upperS1 = S1.toUpperCase();
const caseJoined = (() => {
  const st = memoryStorage();
  const a = G.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE });
  made(3, 2).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const before = readOn(st, namingS1);
  const b = G.createGen3Tracker({ get_session_id: () => upperS1 }, vocab, { storage: st, now: LATE });
  feed(b, { visit_key: upperS1 }, codeAt(T0 + 4000), 'tab-b');
  const plain = memoryStorage();
  feed(G.createGen3Tracker(null, vocab, { storage: plain, now: LATE }), { visit_key: 'K2' }, codeAt(T0), 'tab-k');
  const keysOf = (store) => Array.from({ length: store.length }, (_, i) => store.key(i));
  const seen = { before, upperKeys: keysOf(st).filter((k) => k.indexOf(upperS1) >= 0).length,
    lowerKeys: keysOf(st).filter((k) => k.indexOf(S1) >= 0).length, lower: readOn(st, namingS1),
    upper: readOn(st, { get_session_id: () => upperS1 }), b: sum(b.snapshotAt(15)),
    asGiven: keysOf(plain).some((k) => k.indexOf('|K2|') >= 0) && !keysOf(plain).some((k) => k.indexOf('|k2|') >= 0) };
  // ... and posthog-js naming S1 in capitals beside a session whose id is no UUIDv7, with a later event: the read takes
  // S1, the session named, where a name compared as given found no such session and read the later one; named, that
  // one is read, a control
  feed(G.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: 'k2' }, codeAt(T0 + 9000), 'tab-k');
  return Object.assign(seen, { beside: readOn(st, { get_session_id: () => upperS1 }),
    k2: readOn(st, { get_session_id: () => 'k2' }) });
})();
const caseOk = upperS1 !== S1 && caseJoined.before !== null && caseJoined.before.eligible === false
  && caseJoined.upperKeys === 0 && caseJoined.lowerKeys > 0
  && [caseJoined.lower, caseJoined.upper, caseJoined.b].every((x) => x !== null && x.sid === S1 && x.eligible === false
    && x.seq === `${caseJoined.before.seq} s:4`)
  && caseJoined.asGiven && caseJoined.beside !== null && caseJoined.beside.sid === S1
  && caseJoined.beside.eligible === false && caseJoined.k2 !== null && caseJoined.k2.sid === 'k2'
  && G.sameSession(S1, upperS1) && G.sameSession(upperS1, S1) && G.sameSession(S1, S1) && G.sameSession('K2', 'K2')
  && !G.sameSession(S1, S2) && !G.sameSession('K2', 'k2') && !G.sameSession(null, null) && !G.sameSession(S1, `${S1} `);
console.log(`tracker, round 42: an event forwarded with the capitals of a stored session's id joins that session, `
  + `whose rows and contact stay; an id that is no UUIDv7 kept as given ${caseOk}`);
if (!caseOk) failed = true;
// Round 35 of CodeRabbit #321, in both copies of the tracker. Tab A's writes all fail: S1's own row is never stored,
// and A reads S1's visit from its memory alone. During A's read, after its listing, tab B's first event of S1 is a
// contact that cannot be written, nor B's row: only the value that is no row fits (one character), under B's key,
// which A's read did not know. A gives no visit, which would lack B's contact; on 68218b2 it gave the visit, eligible.
// Controls: with no event of B, A gives the visit from its memory, as before; with B's contact before A's read began, A
// gives none (its listing meets the value); with B's contact in another session (S2) during A's read, A gives S1's
// visit; B itself, whose own key holds the value, reads its visit, its contact in it (not eligible); and a last
// listing that fails gives no visit, as a first one does (CodeRabbit #321)
const newTabConcealed = (M, when) => {
  const st = memoryStorage();
  const bornS1 = 'gen3_bc|' + S1 + '|!born';
  let armed = false;
  let keysFail = false;
  const onlyMarks = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => { if (String(x).length > 1) throw new Error('QuotaExceededError'); st.setItem(k, x); } };
  const bSid = when === 'other session' ? S2 : S1;
  const b = M.createGen3Tracker({ get_session_id: () => bSid }, vocab, { storage: onlyMarks, now: LATE });
  const bContact = () => feed(b, { visit_key: bSid }, Object.assign({}, made(4, 3).events[3],
    { uuid: uu(G.uuidMs(bSid) + 4000) }), 'tab-b');
  // A's look at S1's mark (BORN), which its read makes after its listing, before its last looks
  const aView = { setItem: () => { throw new Error('QuotaExceededError'); }, removeItem: (k) => st.removeItem(k),
    key: (i) => { if (keysFail) throw new Error('SecurityError'); return st.key(i); },
    get length() { return st.length; },
    getItem: (k) => {
      if (armed && k === bornS1) {
        armed = false;
        if (when === 'listing fails') keysFail = true; else bContact();
      }
      return st.getItem(k);
    } };
  const a = M.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const nothing = rowKeys(st).length === 0;   // A stored nothing of S1: its visit is in its memory alone
  if (when === 'before') bContact();
  // another site's key, so the last listing reads one by key(i), which then fails (keysFail)
  if (when === 'listing fails') st.setItem('another-app', '1');
  armed = when === 'during' || when === 'other session' || when === 'listing fails';
  const snap = sum(a.snapshotAt(15));
  return { nothing, fired: !armed, value: st.getItem('gen3_bc|' + bSid + '|tab-b'), snap,
    own: when === 'during' ? sum(b.snapshotAt(15)) : undefined };
};
const concealedOk = [G, GS].every((M) => {
  const [during, none, before, other, failing] = ['during', 'none', 'before', 'other session', 'listing fails']
    .map((w) => newTabConcealed(M, w));
  return during.nothing && during.fired && during.value === '0' && during.snap === null
    && during.own !== null && during.own.sid === S1 && during.own.eligible === false
    && failing.fired && failing.value === null && failing.snap === null
    && none.nothing && none.value === null && none.snap !== null && none.snap.eligible === true
    && before.value === '0' && before.snap === null
    && other.fired && other.value === '0' && other.snap !== null
    && JSON.stringify(other.snap) === JSON.stringify(none.snap);
});
console.log(`tracker, round 35: a read from memory alone gives no visit once a tab it did not know gives its key the `
  + `value that is no row during the read, in both copies ${concealedOk}`);
if (!concealedOk) failed = true;

// Round 36 of CodeRabbit #321, in both copies of the tracker. As above, tab A reads S1 from memory alone, its writes
// all failing. During A's read, after its first listing, tab C's first event is a contact before every start it knew
// (on another host): C's storage takes its early row (and nothing of S1's own row, its claim or its mark), so C's
// contact is in the early row alone, under a key A's first listing did not have, and no key holds the value
// invalidate() writes. A now gives no visit (on df267a5 it gave the visit, eligible, without C's contact). Controls:
// with no event of C, A gives the visit; with C's contact before A's read, A's first listing has the early row, and A
// reads the contact (not eligible); with C's contact in another session during A's read, A gives S1's visit as with
// none.
const newEarlyRow = (M, when) => {
  const st = memoryStorage();
  const bornS1 = 'gen3_bc|' + S1 + '|!born';
  let armed = false;
  const cSid = when === 'other session' ? S2 : S1;
  const noOwnRow = { getItem: (k) => st.getItem(k), removeItem: (k) => st.removeItem(k), key: (i) => st.key(i),
    get length() { return st.length; },
    setItem: (k, x) => {
      if (/\|!(?:session|claim|born)$/.test(k)) throw new Error('QuotaExceededError');
      st.setItem(k, x);
    } };
  const c = M.createGen3Tracker({ get_session_id: () => cSid }, vocab, { storage: noOwnRow, now: LATE });
  // on another host, so it is no start of C's: a contact before every start C knew, which goes in C's early row
  const sent = made(4, 3).events[3];
  const offHost = { $host: 'checkout.example.com', $current_url: 'https://checkout.example.com/' };
  const cContact = () => feed(c, { visit_key: cSid }, Object.assign({}, sent, { uuid: uu(G.uuidMs(cSid) + 4000),
    props: Object.assign({}, sent.props, offHost) }), 'tab-c');
  const aView = { setItem: () => { throw new Error('QuotaExceededError'); }, removeItem: (k) => st.removeItem(k),
    key: (i) => st.key(i), get length() { return st.length; },
    getItem: (k) => {
      if (armed && k === bornS1) { armed = false; cContact(); }
      return st.getItem(k);
    } };
  const a = M.createGen3Tracker(namingS1, vocab, { storage: aView, now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const nothing = rowKeys(st).length === 0;
  if (when === 'before') cContact();
  armed = when === 'during' || when === 'other session';
  const snap = sum(a.snapshotAt(15));
  const keys = [];
  for (let i = 0; i < st.length; i += 1) keys.push(st.key(i));
  return { nothing, fired: !armed, early: keys.filter((k) => k.indexOf('|!early:tab-c') >= 0),
    marked: keys.some((k) => st.getItem(k) === '0' || st.getItem(k) === '1'), snap };
};
const earlyRowOk = [G, GS].every((M) => {
  const [during, none, before, other] = ['during', 'none', 'before', 'other session'].map((w) => newEarlyRow(M, w));
  return during.nothing && during.fired && during.early.length === 1 && !during.marked && during.snap === null
    && none.nothing && none.early.length === 0 && none.snap !== null && none.snap.eligible === true
    && before.early.length === 1 && !before.marked && before.snap !== null && before.snap.eligible === false
    && other.fired && other.early.length === 1 && other.early[0].indexOf(S2) >= 0 && other.snap !== null
    && JSON.stringify(other.snap) === JSON.stringify(none.snap);
});
console.log(`tracker, round 36: a read gives no visit once a tab it did not know writes its early contact row during `
  + `the read, a row its contact reads did not take, in both copies ${earlyRowOk}`);
if (!earlyRowOk) failed = true;

// Round 39 of CodeRabbit #321, in both copies of the tracker. Tab A's rows and tab B's are stored (B's an off-host
// search before the visit's start), and the session's own row names both. During a read, right after its second
// contact read of a key, B stores a contact there that neither contact read found: one after the visit's start in its
// code's row (D), or one before every start B knew in its early row (before the visit's start here, so not its first;
// the read cannot tell that of a row it never read). Or, right after the read's last look at the session's own row, a
// tab C stores its first row, a search before the read. Each time the read gives no visit (on 79e910e it gave the visit
// without the contact, eligible, or without C's search), and the next read takes what the write left, as a read made
// after it does. Controls: with no write the read gives the visit; with B's contact, or C's row, stored before the
// read, the read takes it.
const lateKey = (M, how) => {
  const st = memoryStorage();
  const a = M.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  made(3, -1).events.forEach((e) => feed(a, { visit_key: S1 }, e, 'tab-a'));
  const b = M.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  const offHost = { $host: 'checkout.example.com', $current_url: 'https://checkout.example.com/' };
  feed(b, { visit_key: S1 }, Object.assign({}, codeAt(T0 - 2000), { props: offHost }), 'tab-b');
  const sent = made(4, 3).events[3];   // a sent quote form (D)
  const acts = {
    code: () => feed(b, { visit_key: S1 }, Object.assign({}, sent, { uuid: uu(T0 + 4000, 7) }), 'tab-b'),
    early: () => feed(b, { visit_key: S1 }, Object.assign({}, sent, { uuid: uu(T0 - 1000, 7),
      props: Object.assign({}, sent.props, offHost) }), 'tab-b'),
    tab: () => feed(M.createGen3Tracker(null, vocab, { storage: st, now: LATE }), { visit_key: S1 },
      Object.assign({}, codeAt(T0 + 2500), { uuid: uu(T0 + 2500, 7) }), 'tab-c'),
  };
  const kind = how.replace(/^before /, '');
  let fired = false;
  const act = () => { fired = true; acts[kind](); };
  if (how.startsWith('before ')) act();
  // the read's second contact read of the key, or its last look at the session's own row (the fifth read of it)
  const [key, nth] = { code: ['!D', 2], early: ['!early:tab-b', 2], tab: ['!session', 5] }[kind] || ['!D', 0];
  const t = triggerOn(st, 'gen3_bc|' + S1 + '|' + key, nth, act);
  const r = M.createGen3Tracker(namingS1, vocab, { storage: t.view, now: LATE });
  t.arm();
  const during = r.visitStatic();
  return { fired, during: during !== null, eligible: r.eligibleAt(15), seq: r.sequence() };
};
const lateKeyOk = [G, GS].every((M) => {
  const runs = Object.fromEntries(['none', 'code', 'early', 'tab', 'before code', 'before early', 'before tab']
    .map((how) => [how, lateKey(M, how)]));
  const none = runs.none;
  return !none.fired && none.during && none.eligible === true && none.seq === 'V:0 s:1 s:2'
    && ['code', 'early', 'tab'].every((k) => runs[k].fired && !runs[k].during && runs['before ' + k].during
      && runs[k].eligible === runs['before ' + k].eligible && runs[k].seq === runs['before ' + k].seq)
    && runs['before code'].eligible === false && runs['before code'].seq === 'V:0 s:1 s:2 D:4'
    && runs['before early'].eligible === true && runs['before early'].seq === 'V:0 s:1 s:2'
    && runs['before tab'].during && runs['before tab'].seq === 'V:0 s:1 s:2 s:2.5';
});
console.log(`tracker, round 39: a read gives no visit once a contact row or early row neither contact read found, or `
  + `a tab's row it did not take, is stored during it, in both copies ${lateKeyOk}`);
if (!lateKeyOk) failed = true;

// 5b) snapshotAt(t), what a score logs, against sql/live_parity_monitor.sql, which keeps the stored codes rounding to t
// or less whose uuid time is before gen3_at, the second the read began. The read goes over the tabs' rows one after
// another while other tabs capture codes: the storage lets two codes in at any two getItem calls of the read, K in
// tab A and then Y in tab B, with the rows in each order the read can meet them (CodeRabbit #321: K after the read
// met A's row, Y before it meets B's, so the read sees Y and not K). Whatever the read saw of them, seq and the
// monitor's rebuild are the codes from before the read began. The latest code the read saw would be no boundary. A code
// that is no contact adds to a row its tab has: no key comes or goes, so the read is whole at once, and what it saw of
// a row is its first getItem of that key (the second checks that the key is still there). A contact also has a row of
// its own, which the read reads last, by its key: a contact made during the read always ends eligibility (CodeRabbit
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
  && !(rowsOnly && isOwnKey(k)) && typeof x === 'string' && x.indexOf(e.uuid) >= 0);
const onSite = (event, ms, n = 0) => ({ event, uuid: uu(ms, n), props: { $host: 'buybusinessclass.com', $current_url: 'https://buybusinessclass.com/' }, chain: '' });
// A JavaScript reference of the monitor's rule (sql/live_parity_monitor.sql), not the query run: the stored codes
// rounding to t or less whose uuid time is before at, in whole milliseconds, every time counted from s0, the start the
// read found (gen3_start). The query itself cannot run here (no ClickHouse), so its text is held to the same rule: the
// code's millisecond strictly before at's, and t compared with the code's time rounded to 0.1 s; an "<=" at gen3_at
// would let in the code of 15.010 s these tests leave out (CodeRabbit #321).
const monitorSeq = (evs, t, at, s0 = T0) => G.tokensToString(G.tokensFromEvents(allCodes(evs)
  .filter((p) => G.uuidMs(p[0]) - s0 < Math.round(at * 1000)), s0).filter((x) => x[1] <= t));
const MONITOR_SQL = fs.readFileSync(path.join(__dirname, '..', 'sql', 'live_parity_monitor.sql'), 'utf8');
// A pattern of the query's code that matches that code whatever whitespace, line breaks included, stands between its
// tokens, and nothing else: each word, number, string and operator as written, a word kept apart from the next one by
// some space. An editor that wraps the cutoff after "x ->" changes no code, where the check passed one layout alone
// (CodeRabbit #321)
const SQL_TOKEN = /'[^']*'|[A-Za-z_$][\w$]*(?:\.[\w$]+)*|\d+|->|<=|>=|!=|\S/g;
const sqlPattern = (text) => {
  const tokens = text.match(SQL_TOKEN);
  const wordy = (x) => /^[\w$']/.test(x);
  const esc = (x) => x.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&');
  let source = wordy(tokens[0]) ? '(?<![\\w$.])' : '';
  tokens.forEach((x, i) => {
    if (i > 0) source += wordy(tokens[i - 1]) && wordy(x) ? '\\s+' : '\\s*';
    source += esc(x);
  });
  return new RegExp(source + (wordy(tokens[tokens.length - 1]) ? '(?![\\w$])' : ''));
};
// The whole cutoff, to the end of the filter's condition: a bound that adds to at's millisecond ("+ 1") lets in the code
// of the millisecond the read began, as "<=" would; the SQL with either is refused, as a control (CodeRabbit #321). The
// condition is read whole, from the lambda's arrow: one more conjunct before it ("x -> 0 AND ...") keeps no code, and
// the SQL with it is refused too (CodeRabbit #321). The codes it filters are the score's own, from its start (toks)
const RULE_TEXT = 'arrayFilter(x -> round(x.1 / 1000, 1) <= b.t AND x.1 < round(b.at * 1000), toks)';
// An item of the select list, whole: the expression from the list's comma (or SELECT) to its alias, so a conjunct put
// before it, `0 AND found AND matches AS same`, is no such item, where a search for the text passed it and the monitor
// counted no score identical (CodeRabbit #321)
// ... read in the query's code, not in a string it holds: a select item's text kept in a quoted column, say
// ', countIf(same) AS identical' beside a live countIf(0) AS identical, passed (CodeRabbit #321, round 50). Quoted text
// of every kind ClickHouse reads (quotedSpans, below): double quotes and backticks were read as code, and the same item
// in a double-quoted name passed (CodeRabbit #321, round 52)
const inQuotes = (code) => {
  const spans = quotedSpans(code);
  return (at) => spans.some(([a, b]) => at >= a && at < b);
};
const selectItem = (text) => {
  const re = new RegExp(`(?:,|(?<![\\w$])SELECT(?![\\w$]))\\s*${sqlPattern(text).source}`, 'g');
  return { source: re.source,
    test: (code) => {
      const quoted = inQuotes(code);
      return Array.from(code.matchAll(re)).some((m) => !quoted(m.index));
    } };
};
// ... and seq_at is that cutoff's whole result, each code written as the stored sequence writes it: the filter
// wrapped in another call, arraySlice(<filter>, 1, 1) say, gives the rebuild the first code alone (CodeRabbit #321)
const SEQ_AT_TEXT = "arrayStringConcat(arrayMap(x -> concat(x.2, ':', toString(round(x.1 / 1000, 1))), "
  + `${RULE_TEXT}), ' ') AS seq_at`;
const MONITOR_RULE = selectItem(SEQ_AT_TEXT);
// ... and a score with gen3_at is compared with those codes (seq_at), that comparison the verdict itself: `matches` is
// the if() whole, from the select list's comma to "AS matches", and a score found and matching is identical, counted
// so. Compared with every code rounding to t (seq_stored), the code of 15.010 s these reads leave out would count as a
// mismatch, and a verdict negated, not(if(...)), NOT if(...) or if(...) = 0, would count a score whose sequence is the
// stored one as one: the SQL with any of these is refused, as a control (CodeRabbit #321)
const MONITOR_COMPARE = sqlPattern('if(b.at IS NOT NULL, seq_live = seq_at,');
const wholeCall = (x) => {   // the text is one call: its first "(" closes at its last character
  const end = x.trimEnd().length - 1;
  let depth = 0;
  for (let i = 0; i <= end; i += 1) {
    if (x[i] === '(') depth += 1;
    else if (x[i] === ')' && (depth -= 1) === 0) return i === end;
  }
  return false;
};
// ... and a score without gen3_at compared as the query's header says: identical when its live sequence is the stored
// codes up to t followed by the first k of those that round to t, for some k (arrayExists). Any call there passed,
// `1` too, which counted every such score found as identical (CodeRabbit #321, round 45)
const MONITOR_FALLBACK_TEXT = "arrayExists(k -> seq_live = arrayStringConcat(arrayMap(x -> concat(x.2, ':', "
  + "toString(round(x.1 / 1000, 1))), arrayConcat(by_t, arraySlice(late, 1, k))), ' '), range(length(late) + 1))";
const MONITOR_VERDICT = new RegExp(`^${MONITOR_COMPARE.source}\\s*${sqlPattern(MONITOR_FALLBACK_TEXT + ')').source}$`);
// (read from the first comparison in the code, not in quoted text: a note that held its text came first, and the
// verdict read was the note's (CodeRabbit #321, round 52))
const verdictHolds = (code) => {
  const quoted = inQuotes(code);
  const first = Array.from(code.matchAll(new RegExp(`,\\s*${MONITOR_COMPARE.source}`, 'g')))
    .find((x) => !quoted(x.index));
  const whole = new RegExp(`,\\s*(${MONITOR_COMPARE.source}[\\s\\S]*?)\\s+AS\\s+matches(?![\\w$])`, 'y');
  if (first !== undefined) whole.lastIndex = first.index;
  const m = first === undefined ? null : whole.exec(code);
  return m !== null && wholeCall(m[1]) && MONITOR_VERDICT.test(m[1].trim())
    && selectItem('found AND matches AS same').test(code) && selectItem('countIf(same) AS identical').test(code);
};
// ... each score read from the start its read found, gen3_start, else from the stored one: the codes from it, each at
// its time from it, the first 200 counted from it; and a read that found another start than the stored visit's counted
// apart, start_moved. A query that reads every score from the stored start, times its codes from it, or counts no
// moved start, is refused, as a control (CodeRabbit #321). Each is a whole select item (selectItem), as `same` is: a
// conjunct put before `moved`, `0 AND found AND ...`, made it always false, and the pattern matched its end all the
// same (CodeRabbit #321)
const MONITOR_START = [
  'toInt(properties.gen3_start) AS s0_live',
  'if(s.s0_live IS NOT NULL, s.s0_live, a.s0_stored) AS s0',
  'arrayMap(x -> tuple(x.1 - b.s0, x.2, x.3), arrayFilter(x -> x.1 >= b.s0, b.coded)) AS from_s0',
  "arrayConcat(arraySlice(from_s0, 1, 200), arrayFilter(x -> has(['D', 'U', 'H', 'O'], x.2), arraySlice(from_s0, 201)))"
    + ' AS toks',
  'found AND s0_live IS NOT NULL AND s0_live != s0_stored AS moved',
  'countIf(moved) AS start_moved',
].map(selectItem);
// ... and b.at, the cutoff's second, is the score's gen3_at, the second its read began, carried from the score's row:
// the cutoff checked alone passed a query whose at was the second asked for (gen3_t), which leaves out the code of
// 15.009 s a read that began at 15.01 s holds, and the monitor counted a right score as a mismatch. A query that takes
// at from gen3_t, or b's at from s's t, is refused, as a control (CodeRabbit #321, round 48)
const MONITOR_AT = ['toFloat(properties.gen3_at) AS at', 's.at AS at'].map(selectItem);
// The rule is read in the SQL's code alone, its "--" comments left out: a comment that held the strict filter above a
// live one that adds "+ 1" passed the check, and the controls below changed the comment (CodeRabbit #321). So are its
// other comments, as HogQL's lexer reads them, left to right: "/* */" blocks, and lines from "#" or "//" on; a block
// comment that held the old filter beside a live "+ 1" passed (CodeRabbit #321). A "/*" or "*/" left after that, a
// block not closed or one inside another, is no SQL this check reads, and it is refused. A mark inside quoted text is
// none: the URL of a column of the query's own ('https://example.org/') was read as a comment to the line's end, its
// closing quote with it, and a sound query failed (CodeRabbit #321, round 51). Quoted text as ClickHouse reads it: in
// single quotes, double quotes or backticks, a quote doubled or after a backslash part of it
const SQL_QUOTED = /'(?:[^'\\]|\\[\s\S]|'')*'|"(?:[^"\\]|\\[\s\S]|"")*"|`(?:[^`\\]|\\[\s\S]|``)*`/g;
const SQL_COMMENT_OR_QUOTED = new RegExp(`${SQL_QUOTED.source}|\\/\\*[\\s\\S]*?\\*\\/|(?:--|#|\\/\\/)[^\\n]*`, 'g');
const sqlCode = (sql) => sql.replace(SQL_COMMENT_OR_QUOTED, (x) => (/^['"`]/.test(x) ? x : ' '));
// the spans of the quoted text of `code`, [start, end) each
const quotedSpans = (code) => Array.from(code.matchAll(SQL_QUOTED), (m) => [m.index, m.index + m[0].length]);
const ruleHolds = (sql) => {
  const code = sqlCode(sql);
  return !/\/\*|\*\//.test(code.replace(SQL_QUOTED, "''")) && MONITOR_RULE.test(code) && verdictHolds(code)
    && MONITOR_START.every((re) => re.test(code)) && MONITOR_AT.every((re) => re.test(code))
    && !Array.from(code.matchAll(/x\.1\s*<=\s*round\(\s*b\.at/g)).some((m) => !inQuotes(code)(m.index));
};
const MONITOR_CODE = sqlCode(MONITOR_SQL);
// The controls change the query's code where a pattern of the text they name matches it (sqlPattern), whatever its
// layout, and only where it matches once: a control written against one layout of the text, by replace(), changed
// nothing once an editor wrapped it, and a query whose code was the same failed the check (CodeRabbit #321). null
// where the text is not met once, which fails the control as one that changed nothing. Met in the code alone, not in
// quoted text: a column whose text was 'seq_live = seq_at,' met it twice, and the control changed nothing (CodeRabbit
// #321, round 51)
const swapped = (code, from, to) => {
  const spans = quotedSpans(code);
  const met = Array.from(code.matchAll(new RegExp(sqlPattern(from).source, 'g')))
    .filter((m) => !spans.some(([a, b]) => m.index >= a && m.index < b));
  return met.length === 1 ? code.slice(0, met[0].index) + to + code.slice(met[0].index + met[0][0].length) : null;
};
const refused = (code) => code !== null && !ruleHolds(code);
const kept = (code) => code !== null && ruleHolds(code);
const VERDICT_RE = new RegExp(`${MONITOR_COMPARE.source}([\\s\\S]*?)\\)\\s*AS\\s+matches(?![\\w$])`);
const wrapped = RULE_TEXT.replace(/ /g, '\n                   ');
const LATE_BY_ONE = ['x.1 < round(b.at * 1000)', 'x.1 < round(b.at * 1000) + 1'];
const RELAID = MONITOR_CODE.replace(/'[^']*'| +/g, (x) => (x[0] === "'" ? x : '\n  '));
const monitorRuleOk = ruleHolds(MONITOR_SQL)
  && refused(swapped(MONITOR_CODE, 'seq_live = seq_at,', 'seq_live = seq_stored,'))
  && refused(swapped(MONITOR_CODE, ...LATE_BY_ONE))
  && refused(swapped(MONITOR_CODE, 'x.1 < round(b.at * 1000)', 'x.1 <= round(b.at * 1000)'))
  && refused(swapped(MONITOR_CODE, 'x.1 < round(b.at * 1000)', 'x.1 < round(b.at * 1000 + 1)'))
  && refused(swapped(MONITOR_CODE, 'x -> round(x.1 / 1000, 1) <= b.t AND x.1 < round(b.at',
    'x -> 0 AND round(x.1 / 1000, 1) <= b.t AND x.1 < round(b.at'))
  // ... the cutoff wrapped after "x ->", or at its every space, is the same code and passes; so wrapped, "+ 1" and
  // "<=" are refused still (CodeRabbit #321)
  && kept(swapped(MONITOR_CODE, 'x -> round(x.1 / 1000, 1) <= b.t', 'x ->\n               round(x.1 / 1000, 1) <= b.t'))
  && kept(swapped(MONITOR_CODE, RULE_TEXT, wrapped))
  && refused(swapped(MONITOR_CODE, RULE_TEXT, wrapped.replace('1000),', '1000)\n + 1,')))
  && refused(swapped(MONITOR_CODE, RULE_TEXT, wrapped.replace('x.1\n                   <', 'x.1\n <=')))
  // ... and the controls hold whatever the query's layout: its code with every space a line break, in the cutoff and
  // beside it (none in a string, which is no layout), passes, and the same controls made on it refuse it (CodeRabbit
  // #321)
  && kept(RELAID) && RELAID !== MONITOR_CODE
  && refused(swapped(RELAID, ...LATE_BY_ONE))
  && refused(swapped(RELAID, 'found AND matches AS same', '0 AND found AND matches AS same'))
  // ... seq_at the cutoff's whole result: the filter wrapped so that it gives its first code alone is refused
  // (CodeRabbit #321)
  && refused(swapped(MONITOR_CODE, RULE_TEXT, `arraySlice(${RULE_TEXT}, 1, 1)`))
  // ... the verdict negated, or compared with 0, is refused; the score counted identical only when found and
  // matching, the whole select item: a conjunct put before it, or before the count, is refused (CodeRabbit #321)
  && VERDICT_RE.test(MONITOR_CODE)
  && [(x) => `not(${x})`, (x) => `NOT ${x}`, (x) => `${x} = 0`].every((negate) => refused(MONITOR_CODE
    .replace(VERDICT_RE, (m, rest) => `${negate(`if(b.at IS NOT NULL, seq_live = seq_at,${rest})`)} AS matches`)))
  // ... the verdict as it is, rebuilt by the same replacement, passes: the controls above change the verdict alone
  && kept(MONITOR_CODE.replace(VERDICT_RE, (m) => m))
  // ... and the comparison of a score without gen3_at replaced by 1, or made with every code rounding to t, is refused
  // (CodeRabbit #321, round 45)
  && refused(swapped(MONITOR_CODE, MONITOR_FALLBACK_TEXT, '1'))
  && refused(swapped(MONITOR_CODE, 'arraySlice(late, 1, k)', 'late'))
  && refused(swapped(MONITOR_CODE, 'found AND matches AS same', 'found AND NOT matches AS same'))
  && refused(swapped(MONITOR_CODE, 'found AND matches AS same', '0 AND found AND matches AS same'))
  && refused(swapped(MONITOR_CODE, 'countIf(same) AS identical', '0 * countIf(same) AS identical'))
  // ... nor the item's text in a string the query holds, the live count another (CodeRabbit #321, round 50)
  && refused(swapped(MONITOR_CODE, 'countIf(same) AS identical',
    "countIf(0) AS identical, ', countIf(same) AS identical' AS note"))
  && kept(swapped(MONITOR_CODE, 'countIf(same) AS identical', "countIf(same) AS identical, 'x' AS note"))
  // ... every score read from the stored start, its codes timed from it, or no moved start counted, is refused
  // (CodeRabbit #321)
  && refused(swapped(MONITOR_CODE, 'if(s.s0_live IS NOT NULL, s.s0_live, a.s0_stored) AS s0', 'a.s0_stored AS s0'))
  && refused(swapped(MONITOR_CODE, 'tuple(x.1 - b.s0, x.2, x.3)', 'tuple(x.1 - b.s0_stored, x.2, x.3)'))
  && refused(swapped(MONITOR_CODE, 'countIf(moved) AS start_moved,', ''))
  // ... and a conjunct, or a factor, put before a moved start or its count, each read whole (CodeRabbit #321)
  && refused(swapped(MONITOR_CODE, 'found AND s0_live IS NOT NULL AND s0_live != s0_stored AS moved',
    '0 AND found AND s0_live IS NOT NULL AND s0_live != s0_stored AS moved'))
  && refused(swapped(MONITOR_CODE, 'countIf(moved) AS start_moved', '0 * countIf(moved) AS start_moved'))
  // ... and at taken from the second asked for, gen3_t, or b's at from s's t, the cutoff as it is (CodeRabbit #321,
  // round 48)
  && refused(swapped(MONITOR_CODE, 'toFloat(properties.gen3_at) AS at', 'toFloat(properties.gen3_t) AS at'))
  && refused(swapped(MONITOR_CODE, 's.at AS at', 's.t AS at'))
  && refused(swapped(MONITOR_CODE, 's.at AS at', '0 + s.at AS at'))
  && refused(swapped(MONITOR_CODE, 'toInt(properties.gen3_start) AS s0_live',
    'NULL + toInt(properties.gen3_start) AS s0_live'))
  // ... and the strict filter in a comment above a live filter with "+ 1" is refused (CodeRabbit #321), in a "/* */"
  // block beside it, and after "#" or "//" too; a block comment that holds nothing of the rule passes, and an unclosed
  // block or one inside another is refused (CodeRabbit #321)
  && swapped(MONITOR_CODE, ...LATE_BY_ONE) !== null
  && refused(`-- ${RULE_TEXT}\n${swapped(MONITOR_CODE, ...LATE_BY_ONE)}`)
  && ['/* ', '# ', '// '].every((open) => refused(`${swapped(MONITOR_CODE, ...LATE_BY_ONE)}\n${open}${RULE_TEXT}`
    + (open === '/* ' ? ' */' : '')))
  && kept('/* the monitor */\n' + MONITOR_CODE)
  && refused(MONITOR_CODE + '\n/* not closed') && refused('/* a /* b */ c */\n' + MONITOR_CODE);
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
// every code rounding to t, gen3_at aside: the monitor's seq_stored, which the code of 15.010 s these reads leave out
// is in, so that a monitor comparing with it would tell these reads apart from the ones it compares with seq_at
// (CodeRabbit #321)
const storedSeq = (evs, t) => G.tokensToString(G.tokensFromEvents(allCodes(evs), T0).filter((x) => x[1] <= t));
const raceOk = races.length > 0
  && races.every((x) => x.snap.sid === 'snap' && x.snap.seq === 'V:0 s:5 s:14 q:15' && x.snap.at === 15
    && x.snap.start === T0
    && monitorSeq(x.evs, 15, x.snap.at, x.snap.start) === x.snap.seq && storedSeq(x.evs, 15) !== x.snap.seq
    && x.snap.eligible === !x.yContact)
  && both(false, true) && both(true, true) && both(true, false) && both(false, false)
  // the read's first look at B's row could lack the contact: the contact's own row still ended eligibility
  && races.some((x) => x.yContact && !x.sawYRow) && races.some((x) => x.yContact && x.sawYRow)
  && races[0].snap.static.start_unix === Math.floor(T0 / 1000) && races[0].snap.static.site === 'main';
// the millisecond the read began: its codes are left out by both, the one captured before the read (n = 0) and the
// one captured after it (n = 1); the code of the millisecond before is in both. In both copies of the tracker: the
// scoring copy's cutoff was checked by nothing CI runs but the comparison of their exports' names (CodeRabbit #321,
// round 43)
const tieEvs = [onSite('$pageview', T0), onSite('search_submitted', T0 + 14000), onSite('search_submitted', T0 + 15009),
  onSite('quote_form_opened', T0 + 15010, 0), onSite('quote_window_opened', T0 + 15010, 1)];
const tieRun = (M) => {
  const tie = M.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: () => T0 + 15010 });
  tieEvs.slice(0, 4).forEach((e) => feed(tie, { visit_key: 'tie' }, e, 'tab-a'));
  const snap = tie.snapshotAt(15);
  feed(tie, { visit_key: 'tie' }, tieEvs[4], 'tab-a');   // after the read, the same millisecond
  return { seq: snap.seq, at: snap.at, start: snap.start, after: tie.sequenceAt(15) };
};
const tieSnap = tieRun(G);
const msTieOk = tieSnap.seq === 'V:0 s:14 s:15' && tieSnap.at === 15.01 && tieSnap.start === T0
  && monitorSeq(tieEvs, 15, tieSnap.at, tieSnap.start) === tieSnap.seq
  && tieSnap.after === 'V:0 s:14 s:15 q:15 w:15'
  && JSON.stringify(tieRun(require(path.join(__dirname, '..', 'scoring', 'gen3_tracker.js'))))
    === JSON.stringify(tieSnap);
// a contact the read holds ends eligibility, even one made since t (15.06 s, rounding to 15.1) that seq leaves out,
// where eligibleAt(t) would still say eligible
const contact = G.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: () => T0 + 15100 });
[onSite('$pageview', T0), onSite('quote_form_submitted', T0 + 15060)].forEach((e) => feed(contact, { visit_key: 'c' }, e, 'tab-a'));
const contactSnap = contact.snapshotAt(15);
// The start a read found, logged as gen3_start: a visit whose earliest event on a businessclass host, one with no code,
// is stored after the score (another tab's, its write after the read, or delivered late) starts a second earlier in
// the stored data than in the read. From the start the read found, as the query reads each score, the stored codes
// give the score's sequence; from the stored start, gen3_at counted from it, every code comes a second later and the
// cutoff a second early, a mismatch the read never had. The next read, which holds that event, starts there, and the
// stored codes from it give its sequence too (CodeRabbit #321)
const DRIFT = onSite('$web_vitals', T0);   // no code
const driftEvs = [onSite('$pageview', T0 + 1000), onSite('search_submitted', T0 + 14500),
  onSite('search_submitted', T0 + 15900)];
const driftTab = G.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: () => T0 + 16100 });
driftEvs.forEach((e) => feed(driftTab, { visit_key: 'drift' }, e, 'tab-a'));
const driftSnap = driftTab.snapshotAt(15);
feed(driftTab, { visit_key: 'drift' }, DRIFT, 'tab-a');
const driftNext = driftTab.snapshotAt(15);
const driftStored = [DRIFT].concat(driftEvs);
const driftOk = driftSnap.start === T0 + 1000 && driftSnap.at === 15.1 && driftSnap.seq === 'V:0 s:13.5 s:14.9'
  && monitorSeq(driftStored, 15, driftSnap.at, driftSnap.start) === driftSnap.seq
  && monitorSeq(driftStored, 15, driftSnap.at, T0) === 'V:1 s:14.5'
  && driftNext.start === T0 && driftNext.at === 16.1 && driftNext.seq === 'V:1 s:14.5'
  && monitorSeq(driftStored, 15, driftNext.at, driftNext.start) === driftNext.seq;
// ... and quoted text is no code (CodeRabbit #321, round 51): a column whose text is a URL, before a select item the
// rule checks, passes, where "//" read as a comment to the line's end took its closing quote and the line after it; a
// column whose text is a control's target leaves the control the code's one match, refused as before. Controls: the
// same marks outside the quotes are comments still, the select item put out by one refused
const NOTE_AT = 'countIf(moved) AS start_moved,';
// (the item found in the SQL's code whatever its layout, by sqlPattern, once, outside its comments and quoted text: a
// layout that wrapped it after "AS" left the exact text unfound, and the control failed a query that had not changed
// (CodeRabbit #321, round 52))
const metOnce = (sql, text) => {
  const skip = Array.from(sql.matchAll(SQL_COMMENT_OR_QUOTED), (m) => [m.index, m.index + m[0].length]);
  const met = Array.from(sql.matchAll(new RegExp(sqlPattern(text).source, 'g')))
    .filter((m) => !skip.some(([a, b]) => m.index >= a && m.index < b));
  return met.length === 1 ? met[0].index : null;
};
const withNote = (note, sql = MONITOR_SQL) => {
  const at = metOnce(sql, NOTE_AT);
  return at === null ? null : `${sql.slice(0, at)}${note} AS note,\n       ${sql.slice(at)}`;
};
const commentedNote = (sql) => {
  const at = metOnce(sql, NOTE_AT);
  return at === null ? null : `${sql.slice(0, at)}// ${sql.slice(at)}`;
};
const urlNote = withNote("'https://example.org/'");
const targetNote = withNote("'seq_live = seq_at,'");
const WRAPPED_NOTE_AT = MONITOR_SQL.replace(/countIf\(moved\)\s+AS\s+start_moved,/,
  'countIf(moved) AS\n         start_moved,');
const quotedOk = urlNote !== null && ruleHolds(urlNote) && targetNote !== null && ruleHolds(targetNote)
  && refused(swapped(sqlCode(targetNote), 'seq_live = seq_at,', 'seq_live = seq_stored,'))
  && swapped(sqlCode(targetNote), "'seq_live = seq_at,'", "'x'") === null
  && !ruleHolds(commentedNote(MONITOR_SQL).replace("'D', 'U', 'H', 'O'", "'D', 'U', 'H'"))
  // ... the item wrapped after "AS" is met still, and the note put before it (CodeRabbit #321, round 52)
  && WRAPPED_NOTE_AT !== MONITOR_SQL && ruleHolds(WRAPPED_NOTE_AT)
  && withNote("'x'", WRAPPED_NOTE_AT) !== null && ruleHolds(withNote("'x'", WRAPPED_NOTE_AT))
  && !ruleHolds(commentedNote(WRAPPED_NOTE_AT))
  // ... the strict filter's "<=" in a quoted note is no code, where the check of a live "<=" found it there and
  // refused a sound query; a live "<=" is refused still (CodeRabbit #321, round 52)
  && ruleHolds(withNote("'x.1 <= round(b.at * 1000)'"))
  && refused(swapped(sqlCode(withNote("'x.1 <= round(b.at * 1000)'")), 'x.1 < round(b.at * 1000)',
    'x.1 <= round(b.at * 1000)'))
  // ... a select item's text in a double-quoted or backticked name is no item, the live one another (CodeRabbit #321,
  // round 52)
  && ['"', '`'].every((q) => refused(swapped(MONITOR_CODE, 'countIf(same) AS identical',
    `countIf(0) AS identical, ${q}, countIf(same) AS identical${q} AS note`)))
  && kept(swapped(MONITOR_CODE, 'countIf(same) AS identical', 'countIf(same) AS identical, "x" AS note'))
  // ... and the verdict's text in a quoted note before it leaves the code's verdict the one read: the note's was read,
  // and a sound query refused (CodeRabbit #321, round 52)
  && kept(swapped(MONITOR_CODE, 'if(b.at IS NOT NULL, seq_live = seq_at,',
    "', if(b.at IS NOT NULL, seq_live = seq_at, 1) AS matches' AS note0, if(b.at IS NOT NULL, seq_live = seq_at,"))
  && !ruleHolds(withNote("'https://example.org/' // ").replace(/AS note,\n\s*countIf\(moved\)/, 'AS note,'))
  && sqlCode("SELECT 'a--b' AS x, 1 -- c\n").includes("'a--b'") && !sqlCode("SELECT 1 -- c'd\n").includes("c'd");
const snapshotOk = raceOk && msTieOk && monitorRuleOk && driftOk && quotedOk
  && contactSnap.eligible === false && contactSnap.seq === 'V:0' && G.eligibleAt(contact.tokens(), 15) === true
  && G.createGen3Tracker(null, vocab, { storage: memoryStorage() }).snapshotAt(15) === null;
console.log(`snapshot and monitor: two codes other tabs captured during the read (${races.length} interleavings, `
  + `seen or not, a contact among them), the millisecond the read began, the start the read found against a stored `
  + `visit that starts earlier (${driftOk}), and the monitor query's rule as written (${monitorRuleOk}), quoted text `
  + `in it no code (${quotedOk}) ${snapshotOk}`);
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
  && !G.looksPersonal('Campaign 2026 (12)') && !G.looksPersonal('120253513391830723')
  // an address whose domain is not in ASCII, its last label escaped as UTF-8 or not, and no "@" is no address; a run of
  // escapes that is no UTF-8 leaves the value unread, taken as personal data (CodeRabbit #321)
  && G.looksPersonal('traveler%40example.%D1%80%D1%84') && G.looksPersonal('traveler@example.рф')
  && G.looksPersonal('traveler%2540example.%25D1%2580%25D1%2584') && G.looksPersonal('x%40y.%E0%A4')
  && !G.looksPersonal('%D1%80%D1%84 sale') && !G.looksPersonal('summer.%D1%80%D1%84')
  && G.looksPersonal('traveler%40example.%D1%80%D1%84%FF') && G.looksPersonal('caf%E9') && !G.looksPersonal('caf%C3%A9')
  // ... and a phone number whose digits a no-break space splits, escaped or not (CodeRabbit #321)
  && G.looksPersonal('202%C2%A0555-0123') && G.looksPersonal('202\u00a0555-0123')
  && !G.looksPersonal('120253513391830723%C2%A0');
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
// ... and a score's read of that visit, on a clock of the test's own: its static part is what the page may send, the
// models' fields alone, the link's values as stand-ins, the same as scoringStatic() of the visit as the link wrote it
// (CodeRabbit #321)
const personalSnap = G.createGen3Tracker(null, vocab, { storage: personalTab.st, now: LATE }).snapshotAt(15);
const keptPersonalOk = !/%40|@|jane|john|%28|\(202|555/i.test(personalTab.text)
  && keptSt.utm_source === '#unlisted' && keptSt.utm_campaign === '#unlisted' && keptSt.landing_path === '/lp/#unlisted'
  && keptSt.has_gclid === 1 && keptSt.site === 'main'
  && JSON.stringify(personalTab.t.featuresAt(15)) === JSON.stringify(G.featuresAt(personalTab.t.tokens(), 15, rawSt, null, vocab))
  && Number.isNaN(personalTab.t.featuresAt(15).src) && personalTab.t.featuresAt(15).landing === '/lp/*'
  && sameModelInput(rawSt, keptSt, personalTab.t.tokens())
  && JSON.stringify(personalTab.t.scoringStatic()) === JSON.stringify(G.scoringStatic(rawSt, vocab))
  && personalSnap !== null && JSON.stringify(personalSnap.static) === JSON.stringify(G.scoringStatic(rawSt, vocab))
  && onlyModelFields(personalSnap.static) && personalSnap.static.utm_campaign === '#unlisted'
  && personalSnap.static.landing_path === '/lp/#unlisted'
  && listedUrl.visitStatic().utm_campaign === vocab.campaign_top[0] && listedUrl.scoringStatic().utm_campaign === vocab.campaign_top[0]
  && listedUrl.visitStatic().has_msclkid === 1;
// ... and a campaign holding an address whose domain is not in ASCII is no more kept than another (CodeRabbit #321)
const idnTab = firstUrl('https://buybusinessclass.com/?utm_campaign=traveler%40example.%D1%80%D1%84&utm_source=google');
// ... nor one whose escapes the tab cannot read as UTF-8, a byte that is none beside the address's escaped domain: its
// stand-in is kept, as for any value that looks like personal data; the source beside it is kept (CodeRabbit #321)
const unreadTab = firstUrl('https://buybusinessclass.com/?utm_campaign=traveler%40example.%D1%80%D1%84%FF&utm_source=google');
// ... nor a phone number in a path whose digits a no-break space splits, escaped in the link (CodeRabbit #321)
const nbspTab = firstUrl('https://buybusinessclass.com/lp/call-202%C2%A0555-0123?utm_source=google');
const idnKeptOk = !/traveler|%40|@|%D1/i.test(idnTab.text) && idnTab.t.visitStatic().utm_campaign === '#unlisted'
  && idnTab.t.visitStatic().utm_source === 'google'
  && !/traveler|%40|@|%D1|%FF/i.test(unreadTab.text) && unreadTab.t.visitStatic().utm_campaign === '#unlisted'
  && unreadTab.t.visitStatic().utm_source === 'google'
  && !/555|0123|%C2%A0/i.test(nbspTab.text) && nbspTab.t.visitStatic().landing_path === '/lp/#unlisted'
  && nbspTab.t.visitStatic().utm_source === 'google';
// ... nor one whose own part ends in "?", "/", "=", "&" or "#", characters of an address escaped in the link, while an
// ordinary campaign is kept as it is (CodeRabbit #321)
const punctKept = ['%3F', '%2F', '%3D', '%26', '%23'].map((c) => firstUrl('https://buybusinessclass.com/?utm_campaign=ops'
  + c + '%40example.org&utm_source=google'));
const punctKeptOk = punctKept.every((x) => !/ops|%40|@/i.test(x.text) && x.t.visitStatic().utm_campaign === '#unlisted'
  && x.t.visitStatic().utm_source === 'google')
  && firstUrl('https://buybusinessclass.com/?utm_campaign=spring-sale').t.visitStatic().utm_campaign === 'spring-sale'
  && G.looksPersonal('ops?@example.org') && G.looksPersonal('ops%3F%40example.org') && !G.looksPersonal('?@x');
// ... nor a phone number with an extension after it, which the letter after its digits kept out of the rule, and the
// tab stored as it was; an ordinary campaign with an "x" and digits in it is kept as it is (CodeRabbit #321)
const extTab = firstUrl('https://buybusinessclass.com/?utm_campaign=202-555-0123x42&utm_source=google');
const extKeptOk = !/555|0123|x42/i.test(extTab.text) && extTab.t.visitStatic().utm_campaign === '#unlisted'
  && extTab.t.visitStatic().utm_source === 'google'
  && firstUrl('https://buybusinessclass.com/?utm_campaign=spring-sale-x42').t.visitStatic().utm_campaign
    === 'spring-sale-x42';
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
  && G.scoringStatic(longPlain, Object.assign({}, listsCut, { campaign_top: ['y'.repeat(80)] })).utm_campaign
    === '#unlisted'
  // ... and the cuts count characters, code points, as the export's substringUTF8 and Python do: a character past ASCII
  // at the boundary, one of two UTF-16 units among them, is kept whole or left out whole, and a campaign of 79 of them
  // is shorter than the cut (CodeRabbit #321, round 47: a slice of UTF-16 units split the last one). The same values
  // as test_encode_event.py's
  && G.entryFromUrl('https://a.com/?utm_campaign=' + 'y'.repeat(79) + 'é€', '').utm_campaign === 'y'.repeat(79) + 'é'
  && G.entryFromUrl('https://a.com/' + 'p'.repeat(118) + 'é€', '').landing_path === '/' + 'p'.repeat(118) + 'é'
  && Array.from(G.entryFromUrl('https://a.com/?utm_campaign=' + '😀'.repeat(81), '').utm_campaign).length === 80
  && G.staticFeatures(Object.assign({}, cutKept, { utm_campaign: '😀'.repeat(79) }),
    Object.assign({}, listsCut, { campaign_top: ['😀'.repeat(79)] })).campaign_top === '😀'.repeat(79);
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
  + `an address whose domain is not in ASCII, not kept ${idnKeptOk}; `
  + `an address whose own part ends in '?', '/', '=', '&' or '#', not kept ${punctKeptOk}; `
  + `a phone number with an extension, not kept ${extKeptOk}; `
  + `personal data the cut ends in the middle of, and values as long as their cut ${cutOk}; `
  + `a vocabulary that lists the old stand-ins ${standInOk}; `
  + `a vocabulary that lists personal data ${listedPersonalOk}; site_sources and models.json vocabulary ${vocabOk}`);
if (!(sentSame === visits.length && visits.length && leakyOk && keptPersonalOk && idnKeptOk && punctKeptOk
  && extKeptOk && cutOk && standInOk
  && listedPersonalOk
  && vocabOk)) failed = true;

// 7) The scoring service's copies load in Node as these do, under the package.json of their folder: as ES modules (a
// package of "type": "module") they would set no module.exports and give nothing to require (CodeRabbit #321)
const apiOf = (file) => { try { return Object.keys(require(file)).sort().join(); } catch (e) { return 'fails: ' + e.message; } };
const copiesOk = apiOf(path.join(__dirname, '..', 'scoring', 'gen3_tracker.js')) === Object.keys(G).sort().join()
  && apiOf(path.join(__dirname, '..', 'scoring', 'gen3_onnx.js')) === Object.keys(O).sort().join() && Object.keys(O).length > 0;
console.log(`the scoring service's copies of the tracker and gen3_onnx.js load in Node ${copiesOk}`);
if (!copiesOk) failed = true;

// 8) The README's example, run as written, with posthog-js, fetch, the timers and the tracker stubbed. A request that
// fails, by no answer, an HTTP status other than 2xx or an answer that is no score, is logged as gen3_score_failed; a
// visit the service finds not eligible logs nothing, and a score logs gen3_scored, each with the props of the event
// contract; a failure once the session changed is not logged in the new one; the timer catches a fault of the page's
// own (CodeRabbit #321)
// The README's lines read as ended by '\n': a checkout with core.autocrlf (Windows, say) ends them with '\r\n', where
// the fence and the script tags were not found, and runExample() stopped before it tested the example; the same text
// with '\r\n' gives the same one script, a control (CodeRabbit #321), as gen3/onnx/tests/test_js.js reads its files
const scriptsOf = (text) => {
  const lf = text.replace(/\r\n/g, '\n');
  const start = lf.indexOf('```html\n');
  const block = start < 0 ? '' : lf.slice(start, lf.indexOf('\n```\n', start));
  return [...block.matchAll(/<script>\n([\s\S]*?)<\/script>/g)].map((m) => m[1]);
};
const README_SCRIPTS = scriptsOf(README_TEXT);
const crlfScriptsOk = README_SCRIPTS.length === 1
  && JSON.stringify(scriptsOf(README_TEXT.replace(/\r?\n/g, '\r\n'))) === JSON.stringify(README_SCRIPTS);
// ... and the script parses as the classic <script> it is in the page, before runExample() runs it in a function: a
// top-level `return` there, or an `await`, is legal in the function and changes no case, while the browser refuses the
// whole script and no score is ever asked for (CodeRabbit #321, round 42). Control: the script with a top-level
// `if (false) return;` does not parse
const parsesClassic = (src) => {
  try {
    new vm.Script(src);   // eslint-disable-line no-new
    return true;
  } catch (e) {
    return false;
  }
};
const classicOk = README_SCRIPTS.length === 1 && parsesClassic(README_SCRIPTS[0])
  && !parsesClassic(`if (false) return;\n${README_SCRIPTS[0]}`);
const CONTRACT = JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', 'contracts', 'events', 'registry.json'), 'utf8'));
// the props of a captured event against the contract: the same names, each of its type
const ofContract = ([name, props]) => {
  const spec = CONTRACT.events[name];
  if (!spec || spec.from.indexOf('site') < 0) return false;
  const own = Object.keys(props).filter((k) => k !== '$session_id').sort();
  return own.join() === Object.keys(spec.props).sort().join() && own.every((k) => {
    const type = spec.props[k];
    const x = props[k];
    if (Array.isArray(type)) return type.indexOf(x) >= 0;
    if (type.endsWith('?') && x === null) return true;
    const base = type.replace(/\?$/, '');
    return base === 'int' ? Number.isInteger(x) : base === 'number' ? Number.isFinite(x) : base === 'string' ? typeof x === 'string' : false;
  });
};
// the visit the example reads unless a case names another
const EXAMPLE_SNAP = { sid: S1, eligible: true, seq: 'V:0 s:1', static: { device: 'Desktop' }, at: 30.25, start: T0 };
// The tracker's reads, in order: the timer's (scoreWhenDue, its session and age) and the score's (scoreAt). In a timer
// case the first is the visit `age` seconds old (none for an age of null), the next `later` when given (a session
// another tab started since, read by a timer that ran late), else the visit; `readFails` makes every read past the
// first throw (CodeRabbit #321). The page's timers run only while they stand, as a browser's do: one it cleared never
// runs, so a deadline cleared before the request settled cuts nothing, and the request is left waiting, its run
// unsettled; the harness ran every deadline, cleared or not, and an example that cleared it as the headers came passed
// (CodeRabbit #321). `script`: the page's script, the README's when none. `integrated`: events posthog-js sends, each
// given to the hook the page gave posthog.init (before_send), the page's tracker a real one, in memory, at LATE; then
// the timer of opts.t (30 when none) is set and run: the stub's ready snapshot read no event of the page, and an
// example that forwarded none to the tracker passed (CodeRabbit #321, round 51).
async function runExample(answer, opts = {}) {
  const captured = [];
  const inits = [];
  const forwarded = [];
  const timers = [];
  const cleared = [];
  const warned = [];
  const requests = [];
  let named = opts.named || S1;
  let fetched = 0;
  let reads = 0;
  // the turns the page asked for (gen3.takeTurn), [session id, t] each; the stub's answer is opts.turn, true by default
  const turns = [];
  const snap = 'snap' in opts ? opts.snap : EXAMPLE_SNAP;
  const posthog = { init: (key, options) => { inits.push(options); }, get_session_id: () => named,
    capture: (name, props) => { captured.push([name, props]); } };
  // the page's tracker in an integrated run: the tracker itself, with the vocabulary the page gives it (the page is
  // given the runner's, GEN3_VOCAB, or opts.vocab), each event its onEvent gets noted. It took the runner's whatever
  // the page gave, and an example that gave it none, or another, passed (CodeRabbit #321, round 52)
  // ... its storage opts.storage when given, so that two page loads share it, and its turns taken without the wait
  const realTracker = (reader, given) => {
    const real = G.createGen3Tracker(reader, given, { storage: opts.storage || memoryStorage(), now: LATE,
      settle: () => Promise.resolve() });
    const own = real.onEvent;
    real.onEvent = (e) => { forwarded.push(e); return own(e); };
    return real;
  };
  const tracker = {
    onEvent: (e) => e,
    snapshotAt: () => {
      reads += 1;
      if (opts.readFails && reads > 1) throw new Error('storage');
      if (opts.timer && reads === 1) {
        const age = 'age' in opts ? opts.age : 20;
        return age === null ? null : Object.assign({}, snap, { at: age });
      }
      // a direct score's first read is the snapshot it asks with; any read after it gives `later` (CodeRabbit #321)
      if (!opts.timer && reads === 1) return snap;
      return opts.later || snap;
    },
    takeTurn: async (s, t) => { turns.push([s, t]); return 'turn' in opts ? opts.turn : true; },
  };
  const fetchStub = async (url, init) => {
    fetched += 1;
    requests.push([url, init]);
    if (opts.newSession) named = S2;   // another tab started a session while the request ran
    const res = await answer(init);
    if (!opts.newSessionInBody) return res;
    // ... or once the headers came, in S1, as the answer's body is read (CodeRabbit #321)
    return Object.assign({}, res, { json: () => { named = S2; return res.json(); } });
  };
  // eslint-disable-next-line no-new-func
  // the page's clock (performance.now()): each call gives the next of opts.clock, its last again once they are used;
  // 0 throughout by default
  const clock = opts.clock || [0];
  let ticks = 0;
  const performance = { now: () => clock[Math.min(ticks++, clock.length - 1)] };
  const page = new Function('Gen3', 'GEN3_VOCAB', 'posthog', 'fetch', 'setTimeout', 'clearTimeout', 'console',
    'performance', `${opts.script || README_SCRIPTS[0]}\nreturn { scoreAt, scoreWhenDue };`)(
    { createGen3Tracker: opts.integrated ? realTracker : () => tracker, sameSession: G.sameSession },
    'vocab' in opts ? opts.vocab : vocab, posthog,
    fetchStub,
    (f, ms) => { timers.push([f, ms]); return timers.length; },
    (id) => { cleared.push(id); }, { warn: (...a) => { warned.push(a); } }, performance);
  // the timers of the deadline the request is given (10 s), by their ids, and whether each was cleared once it settled
  const deadlines = () => timers.map(([, ms], i) => [ms, i + 1]).filter(([ms]) => ms === 10000).map(([, id]) => id);
  const standing = (id) => cleared.indexOf(id) < 0;
  let rejected = false;
  if (opts.integrated) {
    const hook = inits.length === 1 && inits[0] ? inits[0].before_send : undefined;
    const sent = opts.integrated.map((e) => ({ event: e.event, uuid: e.uuid,
      properties: Object.assign({ $session_id: S1, $window_id: 'tab-a', $elements_chain: e.chain }, e.props) }));
    const passed = typeof hook === 'function' && sent.every((ev) => hook(ev) === ev);
    const due = page.scoreWhenDue(opts.t ?? 30);
    timers.slice().forEach(([f], i) => { if (standing(i + 1)) f(); });
    await new Promise((r) => setImmediate(r));
    return { captured, fetched, due, requests, passed, forwarded: forwarded.length, turns };
  }
  if (opts.timer) {
    // the moment asked for, 0 among them: "|| 30" scored a visit at 30 s for a timer set at 0 (CodeRabbit #321,
    // round 51)
    const due = page.scoreWhenDue(opts.t ?? 30);
    timers.slice().forEach(([f], i) => { if (standing(i + 1)) f(); });
    await new Promise((r) => setImmediate(r));
    return { captured, fetched, warned, due, waits: timers.map(([, ms]) => ms), requests, cleared,
      deadlines: deadlines(), turns };
  }
  let settled = false;
  const pending = page.scoreAt(30, 'sid' in opts ? opts.sid : S1).catch(() => { rejected = true; })
    .then(() => { settled = true; });
  if (opts.cut) {   // the request left waiting until its deadline runs out, if it still stands
    await new Promise((r) => setImmediate(r));
    deadlines().filter(standing).forEach((id) => timers[id - 1][0]());
    // ... a request its cut never reached stays unsettled: the run is read after half a second
    let wait;
    await Promise.race([pending, new Promise((r) => { wait = setTimeout(r, 500); })]);
    clearTimeout(wait);
  } else await pending;
  return { captured, fetched, warned, rejected, settled, requests, cleared, deadlines: deadlines(), turns };
}
// the request a score is asked with: a POST to the service's /score, its body JSON of the read's t, seq and static
// alone, as gen3/scoring/index.ts reads it (a body without seq it refuses before inference) (CodeRabbit #321). At the
// deployment the scoring service runs as (SCORING_ORIGIN): the path alone passed a README that sent the request to
// another deployment, the stub giving its canned score all the same (CodeRabbit #321, round 49)
const SCORING_ORIGIN = 'https://gen3-scoring-production.up.railway.app';
const askedAs = (run, t, snap) => {
  if (run.requests.length !== 1) return false;
  const [url, init] = run.requests[0];
  let body;
  try { body = JSON.parse(init.body); } catch (e) { return false; }
  let to;
  try { to = new URL(url); } catch (e) { return false; }
  return to.origin === SCORING_ORIGIN && to.pathname === '/score' && init.method === 'POST' && init.redirect === 'error'
    && init.headers['content-type'] === 'application/json'
    && Object.keys(body).sort().join() === 'seq,static,t' && body.t === t && body.seq === snap.seq
    && JSON.stringify(body.static) === JSON.stringify(snap.static);
};
// ... and the sequence a score logs (gen3_seq) is the one its request sent, at the moment it asked for: the monitor
// compares that sequence with the stored visit, and an empty or other one passed the contract's types and askedAs
// alike, the monitor then comparing the visit with a sequence inference never read (CodeRabbit #321)
const loggedAsAsked = (run) => {
  if (run.requests.length !== 1 || run.captured.length !== 1 || run.captured[0][0] !== 'gen3_scored') return false;
  let body;
  try { body = JSON.parse(run.requests[0][1].body); } catch (e) { return false; }
  return run.captured[0][1].gen3_seq === body.seq && run.captured[0][1].gen3_t === body.t;
};
const answered = (body, status = 200) => () => Promise.resolve({ ok: status >= 200 && status < 300, status,
  json: () => (body instanceof Error ? Promise.reject(body) : Promise.resolve(body)) });
const SCORE = { model: 'live_safe_t30', eligible: true, p: 0.43, version: 'gen3-bc-2026-12-10' };
const failedAs = (run, reason, status) => run.captured.length === 1 && run.captured[0][0] === 'gen3_score_failed'
  && run.captured[0][1].$session_id === S1 && run.captured[0][1].gen3_t === 30
  && run.captured[0][1].gen3_reason === reason && run.captured[0][1].gen3_status === status
  && ofContract(run.captured[0]) && !run.rejected;
// A fixture of visits that is no list ({}) is read as none (visitsIn): the run says so, fails, and goes on to every
// check after the replay, which a TypeError of the loop stopped before (CodeRabbit #321). Checked in a child run of
// this file on a copy of the fixtures with {} there, which runs no child of its own (GEN3_JS_ONE_RUN)
let notListOk = JSON.stringify([visitsIn({}), visitsIn(null), visitsIn([]), visitsIn([1])]) === '[[],[],[],[1]]';
// ... the copy holds the files the child reads, those of them that are there: no folder beside them, which a copy of
// every name met threw at, nor the visits, which the child is given as {} (CodeRabbit #321)
const CHILD_FILES = ['features_synthetic.json', 'personal_values.json', 'features_sample.json'];
const stageFixtures = (from, to) => CHILD_FILES.filter((f) => fs.existsSync(path.join(from, f)))
  .forEach((f) => fs.copyFileSync(path.join(from, f), path.join(to, f)));
let stagedOk = false;
{
  const os = require('os');
  const from = fs.mkdtempSync(path.join(os.tmpdir(), 'gen3-js-stage-'));
  try {
    const to = path.join(from, 'to');
    const sampled = path.join(from, 'sampled');
    [to, sampled, path.join(from, 'archive')].forEach((d) => fs.mkdirSync(d));
    ['features_synthetic.json', 'personal_values.json', 'parity_browser_clock.json']
      .forEach((f) => fs.writeFileSync(path.join(from, f), '[1]'));
    stageFixtures(from, to);
    // ... and the export's cases when there are any (control)
    CHILD_FILES.forEach((f) => fs.writeFileSync(path.join(sampled, f), '[2]'));
    fs.mkdirSync(path.join(sampled, 'archive'));
    const into = path.join(sampled, 'to');
    fs.mkdirSync(into);
    stageFixtures(sampled, into);
    stagedOk = JSON.stringify(fs.readdirSync(to).sort()) === '["features_synthetic.json","personal_values.json"]'
      && JSON.stringify(fs.readdirSync(into).sort()) === JSON.stringify(CHILD_FILES.slice().sort())
      && fs.readFileSync(path.join(into, 'features_sample.json'), 'utf8') === '[2]';
  } catch (e) {
    stagedOk = false;
  } finally {
    fs.rmSync(from, { recursive: true, force: true });
  }
}
notListOk = notListOk && stagedOk;
// the child run's deadline: the whole of this test, once, takes a few minutes
const CHILD_DEADLINE_MS = 20 * 60 * 1000;
// a child run of Node: its output as text, killed past `deadlineMs` by a signal it cannot catch, spawnSync's error
// ETIMEDOUT then
const runChild = (spawnSync, args, env, deadlineMs) => spawnSync(process.execPath, args,
  { encoding: 'utf8', env, timeout: deadlineMs, killSignal: 'SIGKILL' });
if (!process.env.GEN3_JS_ONE_RUN) {
  const { spawnSync } = require('child_process');
  const os = require('os');
  const copy = fs.mkdtempSync(path.join(os.tmpdir(), 'gen3-js-fixtures-'));
  try {
    stageFixtures(dir, copy);
    fs.writeFileSync(path.join(copy, 'parity_browser_clock.json'), '{}');
    // ... with a deadline: a child that stalls with a handle open is killed, by a signal it cannot catch, and reported
    // as a failed run, where spawnSync waited for it and this run never ended (CodeRabbit #321, round 46)
    const child = runChild(spawnSync, [__filename, copy, process.argv[3]],
      Object.assign({}, process.env, { GEN3_JS_ONE_RUN: '1', GEN3_JS_PLANS_LEFT: '1' }), CHILD_DEADLINE_MS);
    if (child.error) console.log(`the child run given the fixtures' files alone: ${child.error.code || child.error}`);
    const out = `${child.stdout || ''}${child.stderr || ''}`;
    notListOk = notListOk && !child.error && child.status === 1
      && out.indexOf('no visits in parity_browser_clock.json: nothing compared') >= 0
      && /^tracker, round 36: .* true$/m.test(out) && /^the README's example: .* true$/m.test(out)
      && !/TypeError/.test(out)
      // ... with the plans of storage that reorders its keys left to this run (ONE_RUN) (CodeRabbit #321, round 44)
      && /; no \(left to the parent run\) listings another script's keys reorder, .* true; a key it puts /
        .test(out);
  } finally {
    fs.rmSync(copy, { recursive: true, force: true });
  }
}
console.log(`a fixture of visits that is no list read as none, reported, and every check after it run, in a child `
  + `run given the fixtures' files alone (${stagedOk}): ${notListOk}`);
if (!notListOk) failed = true;
// ... and a child past its deadline is killed, one that would catch a SIGTERM too, and reported (CodeRabbit #321,
// round 46). Control: one that ends in time is read as before
if (!process.env.GEN3_JS_ONE_RUN) {
  const { spawnSync } = require('child_process');
  const began = Date.now();
  const stalled = runChild(spawnSync, ['-e', "process.on('SIGTERM', () => {}); setInterval(() => {}, 1000);"],
    process.env, 1500);
  const quick = runChild(spawnSync, ['-e', 'process.exit(3)'], process.env, 60000);
  const deadlineOk = Boolean(stalled.error) && stalled.error.code === 'ETIMEDOUT' && stalled.signal === 'SIGKILL'
    && Date.now() - began < 30000 && !quick.error && quick.status === 3;
  console.log(`a child run past its deadline is killed and reported: ${deadlineOk}`);
  if (!deadlineOk) failed = true;
}

// Round 51 of CodeRabbit #321, both copies of the tracker. An $autocapture forwarded with no $elements_chain and an
// $elements entry that is no element ([null], a number, a list) or classes that are no list: the entry left out, the
// event returned whole, where el.tag_name threw and the event never reached PostHog. Control: the elements given whole
const forwardedChains = [G, GS].map((T) => {
  const tracker = T.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: LATE });
  const ev = { event: '$autocapture', uuid: uu(T0 + 500, 7),
    properties: { $session_id: S1, $window_id: 'tab-a',
      $elements: [null, 5, ['a'], { tag_name: 'a', classes: 'x' }] } };
  let returned;
  try { returned = tracker.onEvent(ev); } catch (e) { returned = e; }
  return { returned: returned === ev,
    left: T.elementsChainFromElements([null, { tag_name: 'a', classes: 'x' }, 7])
      === T.elementsChainFromElements([{ tag_name: 'a' }]),
    whole: T.elementsChainFromElements([{ tag_name: 'a', classes: ['y', 'x'] }, { tag_name: 'div' }])
      === 'a.x.y:nth-child="0"nth-of-type="0";div:nth-child="0"nth-of-type="0"' };
});
const forwardedChainOk = forwardedChains.every((x) => x.returned && x.left && x.whole);
// ... a window id given by hand that names a session's own row ("!session", "!born") files the tab's row under this
// tracker's own id: under "!session" it took the session's own row's place, and no read took that one for a head.
// Control: an ordinary window id keeps its key
const ownNamed = (T, tab) => {
  const st = memoryStorage();
  const tracker = T.createGen3Tracker(null, vocab, { storage: st, now: LATE });
  made(3, -1).events.forEach((e) => feed(tracker, { visit_key: S1 }, e, tab));
  const snap = sum(T.createGen3Tracker(namingS1, vocab, { storage: st, now: LATE }).snapshotAt(15));
  return { keys: tabKeys(st), snap, head: JSON.parse(st.getItem('gen3_bc|' + S1 + '|!session')) };
};
const ownNamedOk = [G, GS].every((T) => ['!session', '!born'].every((tab) => {
  const r = ownNamed(T, tab);
  return r.keys.length === 1 && /\|-[0-9a-f]{32}$/.test(r.keys[0]) && Array.isArray(r.head.tabs)
    && r.snap !== null && r.snap.eligible && r.snap.seq === 'V:0 s:1 s:2';
}) && (() => {
  const r = ownNamed(T, 'tab-o');
  return r.keys.join() === 'gen3_bc|' + S1 + '|tab-o' && r.snap !== null && r.snap.seq === 'V:0 s:1 s:2';
})());
// ... and the rows a snapshot took, read once more by their keys after its last listing: another tab that moved the
// session on removed them after the snapshot's looks at them, before that listing, which then met no key of the
// session, and the snapshot gave the visit of rows gone. Control: the same storage with nothing removed
const rotatedAway = (T, removeAt) => {
  const st = memoryStorage();
  made(3, -1).events.forEach((e) => feed(T.createGen3Tracker(null, vocab, { storage: st, now: LATE }),
    { visit_key: S1 }, e, 'tab-a'));
  let lists = 0;
  const methods = { getItem: (k) => st.getItem(k), setItem: (k, x) => st.setItem(k, x),
    removeItem: (k) => st.removeItem(k), key: (i) => st.key(i), get length() { return st.length; } };
  const view = new Proxy(Object.create(methods), {
    ownKeys: () => {
      lists += 1;
      if (lists === removeAt) {
        rowKeys(st).filter((k) => k.indexOf('gen3_bc|' + S1 + '|') === 0).forEach((k) => st.removeItem(k));
      }
      return Array.from({ length: st.length }, (_, i) => st.key(i));
    },
    getOwnPropertyDescriptor: (target, k) => (typeof k === 'string' && st.getItem(k) !== null
      ? { value: st.getItem(k), writable: true, enumerable: true, configurable: true } : undefined),
  });
  return { snap: sum(T.createGen3Tracker(namingS1, vocab, { storage: view, now: LATE }).snapshotAt(15)), lists };
};
const rotatedAwayOk = [G, GS].every((T) => {
  const whole = rotatedAway(T, 0);
  const moved = rotatedAway(T, whole.lists);   // the last listing of the snapshot
  return whole.lists >= 2 && whole.snap !== null && whole.snap.eligible && whole.snap.seq === 'V:0 s:1 s:2'
    && moved.snap === null;
});
console.log(`tracker, round 51: an $autocapture whose $elements hold no element returned whole ${forwardedChainOk}; a `
  + `window id that names a session's own row filed under the tracker's own ${ownNamedOk}; a snapshot whose rows were `
  + `removed before its last listing gives no visit ${rotatedAwayOk}`);
if (!(forwardedChainOk && ownNamedOk && rotatedAwayOk)) failed = true;
// The run fails until every case of the example has settled and passed: a case that never settles (the example
// awaiting a timer the stub never runs, say) leaves no task to keep Node running, and Node would end with the code set
// so far; it ends with 1, and says which part did not finish (CodeRabbit #321)
process.exitCode = 1;
let exampleSettled = false;
process.on('exit', () => {
  if (!exampleSettled) console.log("the README's example did not finish: a case never settled, so it was not checked");
});
(async () => {
  const noAnswer = await runExample(() => Promise.reject(new TypeError('Failed to fetch')));
  // ... a 503 whose body is never read: its json() counts the reads (CodeRabbit #321)
  let read503 = 0;
  const unavailable = await runExample(() => Promise.resolve({ ok: false, status: 503,
    json: () => { read503 += 1; return Promise.resolve({ error: 'down' }); } }));
  const notJson = await runExample(answered(new SyntaxError('Unexpected token <')));
  const noScore = await runExample(answered({ model: 'live_safe_t30', eligible: true, p: null, version: 'v' }));
  const notObject = await runExample(answered(null));
  // ... and an eligible answer without its model or its version, which the event's two strings need, is no score
  // (CodeRabbit #321)
  const noModel = await runExample(answered({ eligible: true, p: 0.43, version: 'v' }));
  const noVersion = await runExample(answered({ model: 'live_safe_t30', eligible: true, p: 0.43, version: 3 }));
  // ... the score keeps the read it asked with: a read after the request, later, is never its gen3_at, nor its
  // sequence (CodeRabbit #321)
  const readAgain = await runExample(answered(SCORE),
    { later: Object.assign({}, EXAMPLE_SNAP, { at: EXAMPLE_SNAP.at + 0.2, seq: 'V:0 s:1 s:2', start: T0 - 1000 }) });
  // controls: a visit the service finds not eligible logs nothing, a score logs gen3_scored
  const notEligible = await runExample(answered({ model: 'live_safe_t30', eligible: false, p: null, version: 'v' }));
  const scored = await runExample(answered(SCORE));
  // ... a redirect, refused as a browser refuses it for redirect: 'error', is logged as network, where a redirect to
  // another deployment that scores was followed and its answer logged as gen3_scored (CodeRabbit #321, round 46).
  // Control: the request asked to follow it is scored
  const redirectedTo = (init) => (init.redirect === 'error' ? Promise.reject(new TypeError('Failed to fetch'))
    : answered(SCORE)(init));
  const redirected = await runExample(redirectedTo);
  const followed = await runExample(redirectedTo,
    { script: README_SCRIPTS[0].replace("redirect: 'error',", "redirect: 'follow',") });
  // ... and one sent to another deployment, its path and body the same, is not the request asked for (askedAs)
  // (CodeRabbit #321, round 49)
  const elsewhere = await runExample(answered(SCORE),
    { script: README_SCRIPTS[0].replace(SCORING_ORIGIN, 'https://gen3-scoring-staging.up.railway.app') });
  // a failure once posthog-js names another session is logged in neither; a visit the page finds not eligible asks
  // nothing
  const movedOn = await runExample(() => Promise.reject(new TypeError('Failed to fetch')), { newSession: true });
  // ... and posthog-js naming the read's session in capitals is naming that session: the score is sent and logged, a
  // failure logged too, as the tracker keeps the id in small letters (Gen3.sameSession); a page that compared the two
  // texts dropped both (CodeRabbit #321, round 42). Control: another session named drops the score before it is sent
  const upperNamed = await runExample(answered(SCORE), { named: S1.toUpperCase() });
  const upperFailed = await runExample(() => Promise.reject(new TypeError('Failed to fetch')),
    { named: S1.toUpperCase() });
  const otherNamed = await runExample(answered(SCORE), { named: S2 });
  const noVisit = await runExample(answered(SCORE), { snap: { sid: S1, eligible: false, seq: 'V:0 O:1', static: {}, at: 30.2 } });
  // ... nor is a score once posthog-js names another session: the score is dropped (CodeRabbit #321)
  const movedOnScored = await runExample(answered(SCORE), { newSession: true });
  // ... also when posthog-js names another session only as the answer's body is read: the headers came in S1, and
  // json() resolves in S2 (CodeRabbit #321, round 41). Control: a page whose check came after fetch() alone, before the
  // body was read, logs that score, which the case catches
  const movedInBody = await runExample(answered(SCORE), { newSessionInBody: true });
  // the controls put a line after the README's `answered = true;`, found by its syntax, not one spelling of it:
  // `answered=true;` is the same statement, and the controls changed nothing then (CodeRabbit #321, round 42)
  const ANSWERED = /\banswered\s*=\s*true\s*;/;
  const afterAnswered = (script, line) => script.replace(ANSWERED, (m) => `${m}\n      ${line}`);
  const respelled = README_SCRIPTS[0].replace(ANSWERED, 'answered=true;');
  // ... and the late guard found across any white space, its line wrapped after `||` too, and seen removed: a literal
  // that missed a wrapped guard left it in place, and the control failed a README that behaves the same (CodeRabbit
  // #321, round 44)
  const LATE_GUARD = new RegExp(String.raw`if\s*\(\s*!r\.eligible\s*\|\|\s*!Gen3\.sameSession\(\s*`
    + String.raw`posthog\.get_session_id\(\s*\)\s*,\s*snap\.sid\s*\)\s*\)\s*return\s*;`);
  const withoutLateGuard = (script) => script.replace(LATE_GUARD, 'if (!r.eligible) return;');
  const checkedAtHeaders = afterAnswered(withoutLateGuard(README_SCRIPTS[0]),
    'if (!Gen3.sameSession(posthog.get_session_id(), snap.sid)) return;');
  const wrappedGuard = README_SCRIPTS[0].replace(LATE_GUARD,
    'if (!r.eligible ||\n        !Gen3.sameSession(posthog.get_session_id(), snap.sid)) return;');
  const lateGuardOk = LATE_GUARD.test(README_SCRIPTS[0]) && !LATE_GUARD.test(checkedAtHeaders)
    && wrappedGuard !== README_SCRIPTS[0] && LATE_GUARD.test(wrappedGuard)
    && !LATE_GUARD.test(withoutLateGuard(wrappedGuard))
    && withoutLateGuard(wrappedGuard) === withoutLateGuard(README_SCRIPTS[0]);
  const movedInBodyEarly = await runExample(answered(SCORE), { newSessionInBody: true, script: checkedAtHeaders });
  // the timer: once the visit is 30.1 s old; none before the visit's first event; a fault of the page's own is caught
  const timed = await runExample(answered(SCORE), { timer: true });
  const early = await runExample(answered(SCORE), { timer: true, age: null });
  const fault = await runExample(answered(SCORE), { timer: true, readFails: true });
  // ... a timer that runs late, once a session another tab started is 40 s old and posthog-js names it, scores
  // nothing: that session's own timers score it; the same session read late is scored (CodeRabbit #321)
  const lateOther = await runExample(answered(SCORE), { timer: true, named: S2,
    later: { sid: S2, eligible: true, seq: 'V:0 s:1', static: { device: 'Mobile' }, at: 40.2 } });
  // ... the score's read its own in every part, not the timer's: another sequence, static and start than the timer's
  // read, each sent or logged from the score's (CodeRabbit #321). Its sequence one a read at 30 s can give, its codes
  // by then: one with s:40 asked the service for a code the tracker leaves out at t = 30 (CodeRabbit #321, round 47)
  const LATE_SNAP = Object.assign({}, EXAMPLE_SNAP, { at: 40.2, seq: 'V:0 s:1 s:4', static: { device: 'Mobile' },
    start: T0 - 1000 });
  const lateSame = await runExample(answered(SCORE), { timer: true, later: LATE_SNAP });
  // ... its wait a whole number of milliseconds, never short of t + 0.1 s: a visit read 15 s old waits 100 ms for its
  // score at 15 s, where 99.9999 ms was cut to 99 by setTimeout and the score's read gave up (CodeRabbit #321)
  const timed15 = await runExample(answered(Object.assign({}, SCORE, { model: 'live_safe_t15' })),
    { timer: true, t: 15, age: 15 });
  // ... and its score's read on time, 15.1 s into the visit, not only one late (30.25 s, EXAMPLE_SNAP): the same
  // request and the same event, logged at 15.1 s; a page that refused a read so near its moment passed (CodeRabbit
  // #321, round 43)
  const ON_TIME = Object.assign({}, EXAMPLE_SNAP, { at: 15.1 });
  // a score of another moment's model is an answer that is no score: the 30-second model's at 15 s, the 15-second
  // one's at 30 s, each logged as a body that is no score; a page that took any string logged it as the moment's
  // score (CodeRabbit #321, round 50)
  const otherMoment15 = await runExample(answered(SCORE), { timer: true, t: 15, age: 15 });
  // ... and a timer at 0 s asks for 0 s, the moment of live_safe_t0: the harness asked for 30 s (CodeRabbit #321,
  // round 51)
  const timed0 = await runExample(answered(Object.assign({}, SCORE, { model: 'live_safe_t0' })),
    { timer: true, t: 0, age: 0.5 });
  // ... and the page's own hook feeds its tracker: three events posthog-js sends, given to before_send, come back
  // each as sent and reach the tracker, and the timer set then scores the visit they make. Control: an example whose
  // hook forwards nothing scores nothing, its timer never set (CodeRabbit #321, round 51)
  // (the hook found whatever its spacing, its parameter named once more in the call: a README that wrote "( event )"
  // left the exact text unfound, and the control ran the forwarding hook (CodeRabbit #321, round 52))
  const HOOK_RE = /before_send\s*:\s*\(\s*([A-Za-z_$][\w$]*)\s*\)\s*=>\s*gen3\.onEvent\(\s*\1\s*\)/g;
  const hooksIn = (script) => (script.match(HOOK_RE) || []).length;
  const unhooked = (script) => script.replace(HOOK_RE, 'before_send: ($1) => $1');
  const SPACED_HOOK = README_SCRIPTS[0].replace(HOOK_RE, 'before_send : ( $1 ) =>\n  gen3.onEvent( $1 )');
  const fed = await runExample(answered(SCORE), { integrated: made(3, -1).events });
  const unfed = await runExample(answered(SCORE), { integrated: made(3, -1).events,
    script: unhooked(README_SCRIPTS[0]) });
  const unfedSpaced = await runExample(answered(SCORE), { integrated: made(3, -1).events,
    script: unhooked(SPACED_HOOK) });
  // ... with the vocabulary the page gives it: a page given one whose campaigns leave out the empty one sends that
  // campaign as unlisted, where the runner's sends "" (CodeRabbit #321, round 52)
  const NO_EMPTY = Object.assign({}, vocab, { campaign_top: vocab.campaign_top.filter((c) => c !== '') });
  const fedOther = await runExample(answered(SCORE), { integrated: made(3, -1).events, vocab: NO_EMPTY });
  const campaignOf = (run) => (run.requests.length === 1 ? JSON.parse(run.requests[0][1].body).static.utm_campaign
    : null);
  const hookOk = hooksIn(README_SCRIPTS[0]) === 1 && fed.passed && fed.forwarded === 3 && fed.due === true
    && SPACED_HOOK !== README_SCRIPTS[0] && hooksIn(SPACED_HOOK) === 1 && hooksIn(unhooked(SPACED_HOOK)) === 0
    && unfedSpaced.passed && unfedSpaced.forwarded === 0 && unfedSpaced.fetched === 0
    && vocab.campaign_top.indexOf('') >= 0 && campaignOf(fed) === '' && typeof campaignOf(fedOther) === 'string'
    && campaignOf(fedOther) !== '' && fedOther.forwarded === 3
    && fed.fetched === 1 && JSON.parse(fed.requests[0][1].body).seq === 'V:0 s:1 s:2'
    && JSON.parse(fed.requests[0][1].body).t === 30 && fed.captured.length === 1
    && fed.captured[0][0] === 'gen3_scored' && fed.captured[0][1].gen3_seq === 'V:0 s:1 s:2'
    && unfed.passed && unfed.forwarded === 0 && unfed.due === false && unfed.fetched === 0
    && timed0.due === true && timed0.requests.length === 1 && JSON.parse(timed0.requests[0][1].body).t === 0
    && timed0.captured.length === 1 && timed0.captured[0][1].gen3_t === 0
    && timed0.captured[0][1].gen3_model === 'live_safe_t0';
  const otherMoment30 = await runExample(answered(Object.assign({}, SCORE, { model: 'live_safe_t15' })));
  const onTime15 = await runExample(answered(Object.assign({}, SCORE, { model: 'live_safe_t15' })),
    { timer: true, t: 15, age: 15, later: ON_TIME });
  // a probability outside 0 to 1 is an answer that is no score; 0 and 1 are scores (CodeRabbit #321)
  const overOne = await runExample(answered(Object.assign({}, SCORE, { p: 1.2 })));
  const belowZero = await runExample(answered(Object.assign({}, SCORE, { p: -0.1 })));
  const zero = await runExample(answered(Object.assign({}, SCORE, { p: 0 })));
  const one = await runExample(answered(Object.assign({}, SCORE, { p: 1 })));
  // ... and a score of another model version, which the event must name: one logged with a version written in the
  // page passed the event's types and named the wrong model after an update (CodeRabbit #321)
  const newer = await runExample(answered(Object.assign({}, SCORE, { version: 'gen3-bc-2026-12-24' })));
  // the request and its body have 10 s: one left with no answer, or with an answer whose body never ends, is cut then
  // and logged, as no answer and as a body that is no score; a request that settles clears its deadline
  // (CodeRabbit #321)
  const untilCut = (init, value) => new Promise((resolve, reject) => {
    init.signal.addEventListener('abort', () => reject(new Error('aborted')));
    if (value !== undefined) resolve(value);
  });
  const stalled = await runExample((init) => untilCut(init), { cut: true });
  const bodyStalled = await runExample((init) => untilCut(init, { ok: true, status: 200, json: () => untilCut(init) }),
    { cut: true });
  // ... a control: the example with its deadline cleared as the headers come leaves that body waiting, unsettled and
  // logged as nothing, as in a browser (CodeRabbit #321)
  const headersCleared = afterAnswered(README_SCRIPTS[0], 'clearTimeout(deadline);');
  const clearedAtHeaders = await runExample((init) => untilCut(init, { ok: true, status: 200,
    json: () => untilCut(init) }), { cut: true, script: headersCleared });
  const clearedOnce = (run) => run.deadlines.length === 1 && run.cleared.indexOf(run.deadlines[0]) >= 0;
  // ... and the 10 s read on the page's clock too: an answer whose headers come after them, or whose body is read whole
  // after them, its timer not run by then (a page that ran it late), is logged as network or body, not as a score; on
  // 2a16ea4 it was logged as gen3_scored (CodeRabbit #321, round 49). Controls: one read whole at 10 s exactly, and one
  // whose headers come at 5 s, are scores
  let bodyRead = false;
  const readBody = (init) => answered(SCORE)(init).then((res) => Object.assign({}, res,
    { json: () => { bodyRead = true; return res.json(); } }));
  const lateHeaders = await runExample(readBody, { clock: [0, 10001] });
  const headersBodyRead = bodyRead;
  const lateBody = await runExample(answered(SCORE), { clock: [0, 5000, 10001] });
  const atTen = await runExample(answered(SCORE), { clock: [0, 5000, 10000] });
  const lateOk = failedAs(lateHeaders, 'network', null) && !headersBodyRead && failedAs(lateBody, 'body', null)
    && atTen.captured.length === 1 && atTen.captured[0][0] === 'gen3_scored' && clearedOnce(lateHeaders)
    && clearedOnce(lateBody);
  const exampleOk = README_SCRIPTS.length === 1 && crlfScriptsOk && classicOk && lateOk && hookOk
    && failedAs(noAnswer, 'network', null) && failedAs(unavailable, 'status', 503) && failedAs(notJson, 'body', null)
    // an answer with a status other than 2xx is cut at once, its body never read, as its deadline is cleared once
    // the request settles; a score's request is not (CodeRabbit #321)
    && unavailable.requests.length === 1 && unavailable.requests[0][1].signal.aborted === true && read503 === 0
    && scored.requests[0][1].signal.aborted === false
    && failedAs(noScore, 'body', null) && failedAs(notObject, 'body', null)
    && failedAs(noModel, 'body', null) && failedAs(noVersion, 'body', null)
    && readAgain.captured.length === 1 && readAgain.captured[0][1].gen3_at === EXAMPLE_SNAP.at
    && readAgain.captured[0][1].gen3_start === EXAMPLE_SNAP.start
    && askedAs(readAgain, 30, EXAMPLE_SNAP) && loggedAsAsked(readAgain)
    && notEligible.captured.length === 0 && notEligible.fetched === 1 && !notEligible.rejected
    && scored.captured.length === 1 && scored.captured[0][0] === 'gen3_scored' && ofContract(scored.captured[0])
    && scored.captured[0][1].gen3_score === 0.43 && scored.captured[0][1].$session_id === S1
    // the second asked for and the second the read began, each its own: a gen3_at of t would pass the event's types
    // and move the monitor's boundary (CodeRabbit #321)
    && scored.captured[0][1].gen3_t === 30 && scored.captured[0][1].gen3_at === EXAMPLE_SNAP.at
    && EXAMPLE_SNAP.at !== 30
    // ... and the start that read found, which seq and gen3_at count from, for the monitor to read the stored codes
    // from: a start of the page's own would pass the event's types (CodeRabbit #321)
    && scored.captured[0][1].gen3_start === EXAMPLE_SNAP.start && timed.captured[0][1].gen3_start === EXAMPLE_SNAP.start
    // ... and the model the service named, on the 30-second events as on the 15-second one: a model logged as
    // written in the page, the t=15 one say, passed the events' types (CodeRabbit #321)
    && [scored, timed, zero, one, lateSame].every((x) => x.captured.length === 1
      && x.captured[0][1].gen3_model === SCORE.model && x.captured[0][1].gen3_version === SCORE.version)
    // ... and the version the service gave, each score its own (CodeRabbit #321)
    && newer.captured.length === 1 && newer.captured[0][0] === 'gen3_scored'
    && newer.captured[0][1].gen3_version === 'gen3-bc-2026-12-24' && ofContract(newer.captured[0])
    && askedAs(scored, 30, EXAMPLE_SNAP) && askedAs(notEligible, 30, EXAMPLE_SNAP) && askedAs(timed, 30, EXAMPLE_SNAP)
    && failedAs(redirected, 'network', null) && askedAs(redirected, 30, EXAMPLE_SNAP)
    && README_SCRIPTS[0].split(SCORING_ORIGIN + '/score').length === 2 && elsewhere.requests.length === 1
    && new URL(elsewhere.requests[0][0]).pathname === '/score' && !askedAs(elsewhere, 30, EXAMPLE_SNAP)
    && followed.captured.length === 1 && followed.captured[0][0] === 'gen3_scored'
    && movedOn.captured.length === 0 && movedOn.fetched === 1 && !movedOn.rejected
    && upperNamed.fetched === 1 && upperNamed.captured.length === 1 && upperNamed.captured[0][0] === 'gen3_scored'
    && upperNamed.captured[0][1].$session_id === S1 && failedAs(upperFailed, 'network', null)
    && otherNamed.fetched === 0 && otherNamed.captured.length === 0
    && movedOnScored.captured.length === 0 && movedOnScored.fetched === 1 && !movedOnScored.rejected
    && movedInBody.captured.length === 0 && movedInBody.fetched === 1 && !movedInBody.rejected
    && checkedAtHeaders !== README_SCRIPTS[0] && lateGuardOk && movedInBodyEarly.captured.length === 1
    && noVisit.captured.length === 0 && noVisit.fetched === 0
    && timed.due === true && timed.waits.length === 2 && Number.isInteger(timed.waits[0])
    && timed.waits[0] >= 10100 && timed.waits[0] <= 10101
    && timed15.due === true && timed15.waits[0] === 100 && timed15.captured.length === 1
    // ... and its request asks for t = 15, and the score is logged at 15, not the 30 every other case asks for
    // (CodeRabbit #321)
    && askedAs(timed15, 15, EXAMPLE_SNAP) && timed15.captured[0][0] === 'gen3_scored'
    && timed15.captured[0][1].gen3_t === 15 && timed15.captured[0][1].gen3_model === 'live_safe_t15'
    // ... each logged with its answer's probability: compared with each other alone, a page that logged 0 at 15 s
    // passed both (CodeRabbit #321, round 44)
    && timed15.captured[0][1].gen3_score === SCORE.p && onTime15.captured[0][1].gen3_score === SCORE.p
    && onTime15.due === true && onTime15.waits[0] === 100 && onTime15.captured.length === 1
    && askedAs(onTime15, 15, ON_TIME) && onTime15.captured[0][0] === 'gen3_scored'
    && JSON.stringify(Object.assign({}, onTime15.captured[0][1], { gen3_at: EXAMPLE_SNAP.at }))
      === JSON.stringify(timed15.captured[0][1]) && onTime15.captured[0][1].gen3_at === 15.1
    && failedAs(overOne, 'body', null) && failedAs(belowZero, 'body', null)
    && failedAs(otherMoment30, 'body', null) && otherMoment30.fetched === 1 && otherMoment15.fetched === 1
    && otherMoment15.captured.length === 1 && otherMoment15.captured[0][0] === 'gen3_score_failed'
    && otherMoment15.captured[0][1].gen3_t === 15 && otherMoment15.captured[0][1].gen3_reason === 'body'
    && otherMoment15.captured[0][1].gen3_status === null && ofContract(otherMoment15.captured[0])
    && [zero, one].every((x) => x.captured.length === 1 && x.captured[0][0] === 'gen3_scored')
    && zero.captured[0][1].gen3_score === 0 && one.captured[0][1].gen3_score === 1
    && timed.waits[1] === 10000 && clearedOnce(timed)
    && timed.captured.length === 1 && timed.captured[0][0] === 'gen3_scored' && timed.warned.length === 0
    // ... the second the score's read began, not the age the timer read (20 s): a timer that logged its own read's age
    // passed (CodeRabbit #321)
    && timed.captured[0][1].gen3_at === EXAMPLE_SNAP.at
    && early.due === false && early.waits.length === 0 && early.fetched === 0
    && fault.due === true && fault.captured.length === 0 && fault.fetched === 0 && fault.warned.length === 1
    && /storage/.test(String(fault.warned[0][2]))
    && lateOther.due === true && lateOther.fetched === 0 && lateOther.captured.length === 0 && lateOther.warned.length === 0
    && lateSame.due === true && lateSame.fetched === 1 && lateSame.captured.length === 1
    && lateSame.captured[0][0] === 'gen3_scored' && lateSame.captured[0][1].$session_id === S1
    // ... logged at the second its own score's read began, 40.2 s, where the monitor cuts the codes, not at one made
    // from t (CodeRabbit #321)
    && lateSame.captured[0][1].gen3_at === 40.2 && lateSame.captured[0][1].gen3_start === LATE_SNAP.start
    && askedAs(lateSame, 30, LATE_SNAP) && !askedAs(lateSame, 30, EXAMPLE_SNAP)
    && failedAs(stalled, 'network', null) && stalled.fetched === 1 && failedAs(bodyStalled, 'body', null)
    && stalled.settled && bodyStalled.settled
    && ANSWERED.test(README_SCRIPTS[0]) && headersCleared !== README_SCRIPTS[0] && !clearedAtHeaders.settled
    && respelled !== README_SCRIPTS[0] && afterAnswered(respelled, 'clearTimeout(deadline);') !== respelled
    && clearedAtHeaders.captured.length === 0 && clearedOnce(clearedAtHeaders)
    && [scored, notEligible, noAnswer, unavailable, notJson, stalled, bodyStalled].every(clearedOnce)
    && [scored, timed, timed15, onTime15, zero, one, lateSame].every(loggedAsAsked)
    // the check checked: a score that logs another sequence than it sent, an empty one or the next read's, fails it
    && ['', 'V:0 s:1 s:2'].every((seq) => !loggedAsAsked(Object.assign({}, scored, {
      captured: [['gen3_scored', Object.assign({}, scored.captured[0][1], { gen3_seq: seq })]] })));
  // The turn of a (session id, t) (gen3.takeTurn): taken once, across tabs and page loads sharing a storage, so a visit
  // is scored once at each t whichever tab or page load comes due first; two callers scored it twice (CodeRabbit
  // #321). Controls: another moment's turn is free, and so is the same moment of another session
  const now0 = () => Promise.resolve();
  const turnStore = memoryStorage();
  const tabA = G.createGen3Tracker(null, vocab, { storage: turnStore, now: LATE, settle: now0 });
  const tabB = G.createGen3Tracker(null, vocab, { storage: turnStore, now: LATE, settle: now0 });
  const turnsSeen = [await tabA.takeTurn(S1, 30), await tabA.takeTurn(S1, 30), await tabB.takeTurn(S1, 30),
    await tabB.takeTurn(S1, 60), await tabA.takeTurn(S1, 60), await tabB.takeTurn(S2, 30)];
  // ... a newer session's first turn removes the older sessions' turns, and an older session's turn leaves the newer's
  const turnKeys = (st) => Array.from({ length: st.length }, (_, i) => st.key(i))
    .filter((k) => k.indexOf('gen3_bc_turn|') === 0).sort();
  const keptAfterNewer = turnKeys(turnStore);
  await tabA.takeTurn(S1, 120);
  const keptAfterOlder = turnKeys(turnStore);
  // ... of two tabs that both read the turn free before either wrote it, the one whose token stayed (the last to write)
  // scores, read back after the wait, and the other does not: each read at once, both scored (CodeRabbit #321)
  const staleOnce = (st) => {
    let first = true;
    return { getItem: (k) => { if (first && k.indexOf('gen3_bc_turn|') === 0) { first = false; return null; }
      return st.getItem(k); }, setItem: (k, x) => st.setItem(k, x), removeItem: (k) => st.removeItem(k),
    key: (i) => st.key(i), get length() { return st.length; } };
  };
  const raceStore = memoryStorage();
  let open;
  const gate = new Promise((resolve) => { open = resolve; });
  const raceA = G.createGen3Tracker(null, vocab, { storage: staleOnce(raceStore), now: LATE, settle: () => gate });
  const raceB = G.createGen3Tracker(null, vocab, { storage: staleOnce(raceStore), now: LATE, settle: () => gate });
  const pendingA = raceA.takeTurn(S1, 15);
  const pendingB = raceB.takeTurn(S1, 15);
  open();
  const raced = [await pendingA, await pendingB];
  // ... a turn whose read, write or read back fails is not taken: not known to be free, it could be scored twice
  const failing = (which) => {
    let gets = 0;
    return {
      getItem: () => {
        gets += 1;
        if (which === 'get' || (which === 'back' && gets > 1)) throw new Error('storage');
        return null;
      },
      setItem: () => { if (which === 'set') throw new Error('quota'); },
      removeItem: () => {}, key: () => null, length: 0,
    };
  };
  const failedTurns = await Promise.all(['get', 'set', 'back'].map((which) => G.createGen3Tracker(null, vocab,
    { storage: failing(which), now: LATE, settle: now0 }).takeTurn(S1, 0)));
  // ... with no shared storage, the turns are the page load's own: taken once there, and free to another
  const alone = G.createGen3Tracker(null, vocab, { storage: null, now: LATE, settle: now0 });
  const aloneTurns = [await alone.takeTurn(S1, 0), await alone.takeTurn(S1, 0),
    await G.createGen3Tracker(null, vocab, { storage: null, now: LATE, settle: now0 }).takeTurn(S1, 0)];
  // ... and by default it waits before it reads the turn back
  const waitedFrom = Date.now();
  const waitedTurn = await G.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: LATE }).takeTurn(S1, 0);
  const waited = Date.now() - waitedFrom;
  // The example takes the turn once its session checks pass, before it asks: refused, it asks nothing and logs nothing;
  // a session posthog-js does not name takes no turn. And two page loads sharing a storage score the visit once
  const noTurn = await runExample(answered(SCORE), { turn: false });
  const sharedPages = memoryStorage();
  const firstPage = await runExample(answered(SCORE), { integrated: made(3, -1).events, storage: sharedPages });
  const secondPage = await runExample(answered(SCORE), { integrated: made(3, -1).events, storage: sharedPages });
  const turnOk = JSON.stringify(turnsSeen) === JSON.stringify([true, false, false, true, false, true])
    && keptAfterNewer.length === 1 && keptAfterNewer[0].indexOf(S2) > 0
    && keptAfterOlder.length === 2 && keptAfterOlder.some((k) => k.indexOf(S2) > 0)
    && JSON.stringify(raced) === JSON.stringify([false, true])
    && JSON.stringify(failedTurns) === JSON.stringify([false, false, false])
    && JSON.stringify(aloneTurns) === JSON.stringify([true, false, true])
    && waitedTurn === true && waited >= 95
    && noTurn.fetched === 0 && noTurn.captured.length === 0 && !noTurn.rejected
    && JSON.stringify(noTurn.turns) === JSON.stringify([[S1, 30]])
    && JSON.stringify(scored.turns) === JSON.stringify([[S1, 30]]) && otherNamed.turns.length === 0
    && noVisit.turns.length === 0 && notEligible.turns.length === 1
    && firstPage.fetched === 1 && firstPage.captured.length === 1 && secondPage.fetched === 0
    && secondPage.captured.length === 0 && secondPage.passed;
  console.log(`the README's example scores a visit once at each moment, whichever tab or page load comes due first `
    + `(gen3.takeTurn): ${turnOk}`);
  if (!turnOk) failed = true;
  console.log(`the README's example: a failed request (no answer, a status other than 2xx, an answer that is no score, `
    + `none within 10 s) logged as gen3_score_failed, apart from a visit not eligible, each event of the contract; a `
    + `score dropped once another session is named; the request it sends; its timer, bound to its session ${exampleOk}`);
  if (!exampleOk) failed = true;
})().catch((e) => { console.log('the README\'s example fails to run:', e && e.message); failed = true; })
  .finally(() => { exampleSettled = true; process.exitCode = failed ? 1 : 0; });   // not process.exit(): the lines above reach a pipe whole
