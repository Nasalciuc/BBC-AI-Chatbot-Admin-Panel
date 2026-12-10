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
const canon = (s) => G.parseSequence(s).sort((a, b) => a[1] - b[1] || (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
const FIELDS = ['site', 'start_unix', 'device', 'os', 'browser', 'viewport_width', 'utm_source', 'utm_campaign', 'has_gclid', 'has_msclkid', 'landing_path'];

function feed(tracker, v, e, tab) {
  tracker.onEvent({ event: e.event, uuid: e.uuid, properties: Object.assign({ $session_id: v.visit_key, $window_id: tab, $elements_chain: e.chain }, e.props) });
}

// 1) real PostHog events of 31 visits -> the browser-clock export, through the tracker as a browser runs it
const visits = JSON.parse(fs.readFileSync(path.join(dir, 'parity_browser_clock.json'), 'utf8'));
let seqExport = 0; let seqPython = 0; let startSame = 0; let staticSame = 0; let tabsSame = 0;
for (const v of visits) {
  let clock = 0;   // a clock the test sets: the time since the start must be the one from Python's start
  const one = G.createGen3Tracker(null, vocab, { storage: memoryStorage(), now: () => clock });
  v.events.forEach((e) => feed(one, v, e, 'tab-a'));
  const seq = one.sequence();
  if (JSON.stringify(canon(seq)) === JSON.stringify(canon(v.expected.sequence_from_start))) seqExport += 1;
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
const cases = fs.existsSync(casesFile) ? JSON.parse(fs.readFileSync(casesFile, 'utf8')) : null;
if (!cases) console.log('feature vectors: skipped, no features_sample.json (make_fixtures.py with the export writes it)');
if (cases) {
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
// n coded events one second apart, from a pageview; the one at index `contactAt` is a sent quote form (D)
const made = (n, contactAt) => ({
  visit_key: 'made-up',
  events: Array.from({ length: n }, (_, i) => ({
    event: i === contactAt ? 'quote_form_submitted' : (i === 0 ? '$pageview' : 'search_submitted'), uuid: uu(T0 + i * 1000),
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
  && late.sequence() === ['V:0', ...Array.from({ length: 199 }, (_, i) => `s:${i + 1}`), 'D:219'].join(' ');   // as in Python
// every event seen twice (before_send and eventCaptured both wired) still gives the first 200 distinct codes
const twice = run(made(250, -1), memoryStorage(), true).tokens();
const dedupeOk = twice.length === 200 && twice[199][1] === 199;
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
console.log(`tracker edges: inherited field names are Fx ${fieldOk}; a contact after the 200th code ${capOk}; `
  + `events seen twice ${dedupeOk}; failed storage writes ${storageOk}`);
if (!(fieldOk && capOk && dedupeOk && storageOk)) failed = true;

process.exit(failed ? 1 : 0);
