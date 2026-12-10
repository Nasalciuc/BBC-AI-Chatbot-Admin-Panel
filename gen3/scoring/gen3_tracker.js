/*
 * Gen-3 visit features in the browser: the same codes, timing and features as gen3_features.py.
 *
 * Pure functions (encodeEvent, offsetSeconds, featuresAt, ...) are a line-by-line port of the Python
 * reference and are checked against it by tests/test_js_vs_python.js. createGen3Tracker() sees every event
 * posthog-js sends, keeps the visit's codes in localStorage (one key per tab, merged on read, so a visit
 * spread over several tabs counts all of them; in memory when a write fails), and returns the feature vector at
 * any second of the visit.
 *
 * Time is the event uuid's UUIDv7 time, the browser clock that PostHog stores unchanged. That is the
 * definition of the browser-clock export (sql/full_visits_browser_clock.sql); the server-time export uses
 * PostHog's `timestamp`, which the browser cannot know.
 *
 * Works as a plain <script> (window.Gen3) and in Node (module.exports).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.Gen3 = api;
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const MAX_TOKENS = 200;
  const SITE_HOST_MARK = 'businessclass';
  const CONTACT_FIELD_CODES = ['Fe', 'Fp', 'Fn'];
  const OUTCOME_CODES = ['D', 'U', 'H', 'O'];
  const FIELD_LETTER = { email: 'e', phone: 'p', name: 'n', origin: 'o', destination: 'd', dates: 't' };
  const SIMPLE_CODES = {
    quote_form_submitting: 'S', quote_form_submitted: 'D', quote_form_failed: 'Z',
    quote_unfinished_sent: 'U', proactive_dismissed: 'Q', proactive_card_aside: 'A',
    proactive_engaged: 'E', proactive_row_step: 'R', chat_channel_opened: 'h',
    chat_channel_given: 'H', chat_message_sent: 'M', $pageview: 'V', $pageleave: 'L',
    contact_clicked: 'O', quote_window_closed: 'G', offer_popup_shown: 'J', $rageclick: 'X',
    quote_price_seen: 'N', quote_trip_price_shown: 'N', trip_prefilled: 'T',
    search_submitted: 's', quote_form_opened: 'q', quote_window_opened: 'w',
  };

  // ------------------------------------------------------------------ event -> code
  function asText(v) {
    if (v === null || v === undefined) return '';
    if (typeof v === 'boolean') return v ? 'true' : 'false';
    if (typeof v === 'object') return JSON.stringify(v);
    return String(v);
  }

  function encodeEvent(event, props, elementsChain) {
    props = props || {};
    const chain = elementsChain || '';
    if (event === 'quote_field_focus') {
      // own keys only: a field named "constructor" or "toString" is 'Fx', as in Python
      const field = asText(props.field);
      return 'F' + (Object.prototype.hasOwnProperty.call(FIELD_LETTER, field) ? FIELD_LETTER[field] : 'x');
    }
    if (event === '$autocapture') {
      const et = asText(props.$event_type);
      if (et === 'change') return chain.includes('form.qf') ? 'Cf' : 'Co';
      if (et === 'submit') return 'B';
      if (chain.includes('bbc-widget')) return 'W';
      return chain.includes('form.qf') ? 'K' : 'Y';
    }
    if (event === 'quote_form_invalid') {
      const f = asText(props.fields);
      return 'I'
        + (asText(props.empty_press) === 'true' ? '0' : '')
        + (f.includes('email') ? 'e' : '')
        + (f.includes('phone') ? 'p' : '')
        + (f.includes('name') ? 'n' : '')
        + (f.includes('origin') || f.includes('destination') || f.includes('date') ? 't' : '');
    }
    // concat('P', NULL) is NULL in the export, and the token is dropped
    if (event === 'proactive_shown') return props.trigger === null || props.trigger === undefined ? '' : 'P' + asText(props.trigger).slice(0, 1);
    return Object.prototype.hasOwnProperty.call(SIMPLE_CODES, event) ? SIMPLE_CODES[event] : '';
  }

  // PostHog's elements_chain from the $elements array, for posthog-js setups that do not send
  // $elements_chain: tag, sorted classes, then sorted attributes, elements joined by ';'.
  function elementsChainFromElements(elements) {
    if (!Array.isArray(elements)) return '';
    const esc = (s) => String(s).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
    return elements.map((el) => {
      let s = el.tag_name || '';
      const classes = Array.isArray(el.attr__class) ? el.attr__class.slice()
        : (typeof el.attr__class === 'string' ? el.attr__class.split(/\s+/).filter(Boolean) : (el.classes || []).slice());
      classes.sort().forEach((c) => { s += '.' + String(c).replace(/"/g, ''); });
      const attrs = {};
      if (el.$el_text || el.text) attrs.text = el.$el_text || el.text;
      attrs['nth-child'] = el.nth_child || 0;
      attrs['nth-of-type'] = el.nth_of_type || 0;
      if (el.attr__href || el.href) attrs.href = el.attr__href || el.href;
      if (el.attr__id || el.attr_id) attrs.attr_id = el.attr__id || el.attr_id;
      Object.keys(el).filter((k) => k.indexOf('attr__') === 0).forEach((k) => { attrs[k] = el[k]; });
      s += ':' + Object.keys(attrs).sort().map((k) => esc(k) + '="' + esc(attrs[k]) + '"').join('');
      return s;
    }).join(';');
  }

  // ------------------------------------------------------------------ timing
  // ClickHouse round(off_ms / 1000, 1) as the export saw it: tenths of a second, ties to even.
  function offsetSeconds(offMs) {
    const ms = Math.trunc(offMs);
    let tenths = Math.floor(ms / 100);
    const rest = ms - tenths * 100;
    if (rest > 50 || (rest === 50 && tenths % 2 === 1)) tenths += 1;
    return tenths / 10;
  }
  function formatSeconds(t) { return String(t); }

  // Browser clock in ms from a UUIDv7 event id (posthog-js makes one per event at capture), else null
  function uuidMs(u) {
    if (typeof u !== 'string' || u.length !== 36 || u.charAt(14) !== '7') return null;
    const hex = u.slice(0, 8) + u.slice(9, 13);
    return /^[0-9a-fA-F]{12}$/.test(hex) ? parseInt(hex, 16) : null;
  }

  // Version 2 sequence: [uuid, code] pairs ordered by uuid, codes at or after startMs, seconds rounded: the first 200,
  // then only the contact codes (D, U, H, O) that come later, so that a contact after the 200th code still ends the
  // visit's eligibility. The codes a visit has before its contact are the first 200 either way.
  // Ordering by the uuid string is ordering by browser time, then by capture order within a millisecond.
  function tokensFromEvents(events, startMs) {
    const codes = new Map();
    events.forEach((e) => { if (e[1] && !codes.has(e[0])) codes.set(e[0], e[1]); });
    const out = [];
    const uuids = Array.from(codes.keys()).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    for (const u of uuids) {
      const off = uuidMs(u) - startMs;
      const code = codes.get(u);
      if (off >= 0 && (out.length < MAX_TOKENS || OUTCOME_CODES.indexOf(code) >= 0)) out.push([code, offsetSeconds(off)]);
    }
    return out;
  }
  // The [uuid, code] pairs a tab stores, in uuid order whatever order they were delivered in: every contact code
  // (D, U, H, O); of the others, the first MAX_TOKENS at or after `start`, the visit's start as far as the tracker knows
  // it (the visit starts there or earlier, so its first 200 codes can hold no later one of this tab), and the last
  // MAX_PRE_START before it, or the last MAX_PRE_START of all while no tab has stored a start: codes on another host
  // that a businessclass event stored later, with an earlier uuid, can still bring into the visit. Such an event is
  // stored as it is captured, so its uuid is recent, and the codes it can bring in are the latest ones, those nearest
  // the start. tokensFromEvents makes the sequence from what every tab kept.
  const MAX_PRE_START = 1000;
  function keptCodes(events, start) {
    const sorted = events.slice().sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
    const contact = (e) => OUTCOME_CODES.indexOf(e[1]) >= 0;
    const afterStart = (e) => start !== null && e[0] >= start;
    let before = sorted.filter((e) => !contact(e) && !afterStart(e)).length;   // codes before the start not yet passed
    let after = 0;
    return sorted.filter((e) => {
      if (contact(e)) return true;
      if (afterStart(e)) { after += 1; return after <= MAX_TOKENS; }
      before -= 1;
      return before < MAX_PRE_START;
    });
  }
  function tokensToString(tokens) { return tokens.map((t) => t[0] + ':' + formatSeconds(t[1])).join(' '); }
  function parseSequence(s) {
    if (!s) return [];
    return s.split(' ').map((tok) => { const i = tok.lastIndexOf(':'); return [tok.slice(0, i), parseFloat(tok.slice(i + 1))]; });
  }

  // ------------------------------------------------------------------ entry fields (browser-clock export)
  // ClickHouse extractURLParameter: the first name=value after the first '?' or '#', not decoded
  function extractURLParameter(url, name) {
    const marks = [url.indexOf('?'), url.indexOf('#')].filter((i) => i >= 0);
    if (!marks.length || Math.min(...marks) + 1 >= url.length) return '';
    const needle = name + '=';
    let pos = Math.min(...marks) + 1;
    for (;;) {
      const i = url.indexOf(needle, pos);
      if (i < 0) return '';
      if ('?#&'.indexOf(url.charAt(i - 1)) >= 0) {
        const j = i + needle.length;
        let k = j;
        while (k < url.length && url.charAt(k) !== '&' && url.charAt(k) !== '#') k += 1;
        return url.slice(j, k);
      }
      pos = i + needle.length;
    }
  }

  // ClickHouse path(): from the first '/' after 'scheme://' up to '?' or '#'; '' when there is none
  function urlPath(url) {
    const i = url.indexOf('/');
    if (i < 0 || url.charAt(i + 1) !== '/') return '';
    const j = url.indexOf('/', i + 2);
    if (j < 0) return '';
    let k = j;
    while (k < url.length && url.charAt(k) !== '?' && url.charAt(k) !== '#') k += 1;
    return url.slice(j, k);
  }

  const asciiLower = (x) => x.replace(/[A-Z]/g, (c) => String.fromCharCode(c.charCodeAt(0) + 32));

  // Values stay URL-encoded, as in the export. location.href is ASCII, so ClickHouse's byte-based
  // substring and lower() match these.
  function entryFromUrl(url, host) {
    url = url || '';
    return {
      utm_source: asciiLower(extractURLParameter(url, 'utm_source')),
      utm_campaign: extractURLParameter(url, 'utm_campaign').slice(0, 80),
      landing_path: urlPath(url).slice(0, 120),
      has_gclid: extractURLParameter(url, 'gclid') !== '' ? 1 : 0,
      has_msclkid: extractURLParameter(url, 'msclkid') !== '' ? 1 : 0,
      site: (host || '').indexOf('tickets') >= 0 ? 'tickets' : 'main',
    };
  }

  // ------------------------------------------------------------------ features
  function landingGroup(p) {
    if (p === '/compare/kayak') return '/compare/kayak';
    if (p.indexOf('/business-class-flights/') === 0) return 'city pages';
    if (p.indexOf('/lp/') === 0) return '/lp/*';
    if (p.indexOf('/flight/') === 0) return '/flight/*';
    if (p === '/') return 'home /';
    return 'other';
  }

  const ET_PARTS = typeof Intl !== 'undefined'
    ? new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: 'numeric', hourCycle: 'h23', weekday: 'short' })
    : null;
  const WEEKDAY = { Mon: 0, Tue: 1, Wed: 2, Thu: 3, Fri: 4, Sat: 5, Sun: 6 };
  function easternHourAndDay(startUnix) {
    const parts = ET_PARTS.formatToParts(new Date(startUnix * 1000));
    const get = (type) => parts.find((p) => p.type === type).value;
    return { hour: Number(get('hour')) % 24, dow: WEEKDAY[get('weekday')] };
  }

  function staticFeatures(s, vocab) {
    const src = (s.utm_source || '').trim().toLowerCase() || '(none)';
    const lp = s.landing_path || '';
    const camp = s.utm_campaign || '';
    const et = easternHourAndDay(s.start_unix);
    return {
      src,
      device: s.device || '', os: s.os || '', browser: s.browser || '', site: s.site || 'main',
      landing: landingGroup(lp),
      landing_top: vocab.landing_top.indexOf(lp) >= 0 ? lp : 'other',
      campaign_top: vocab.campaign_top.indexOf(camp) >= 0 ? camp : 'other',
      channel_type: s.channel_type || '',
      viewport_width: s.viewport_width === null || s.viewport_width === undefined || s.viewport_width === '' ? NaN : Number(s.viewport_width),
      is_us: s.country === 'US' ? 1 : 0,
      hour_et: et.hour,
      dow: et.dow,
      has_gclid: s.has_gclid ? 1 : 0, has_msclkid: s.has_msclkid ? 1 : 0,
    };
  }

  function historyFeatures(h) {
    h = h || {};
    return { visit_no: h.visit_no || 1, prior_contact: h.prior_contact ? 1 : 0,
      prev_gap_h: h.prev_gap_h === null || h.prev_gap_h === undefined ? NaN : h.prev_gap_h };
  }

  function dynamicFeatures(tokens, t, vocab) {
    const seen = tokens.filter((x) => x[1] <= t);
    const f = {};
    vocab.dyn_codes.forEach((c) => { f['n_' + c] = 0; });
    seen.forEach((x) => { const k = 'n_' + x[0]; if (k in f) f[k] += 1; });
    f.n_tok = seen.length;
    f.n_distinct = new Set(seen.map((x) => x[0])).size;
    f.t_since_last = seen.length ? t - Math.max(...seen.map((x) => x[1])) : t;   // the latest code, whatever the order given
    f.n_last10 = seen.filter((x) => x[1] > t - 10).length;
    f.reached_cs = seen.some((x) => CONTACT_FIELD_CODES.indexOf(x[0]) >= 0) ? 1 : 0;
    f.any_F = seen.some((x) => x[0].charAt(0) === 'F') ? 1 : 0;
    f.any_card = seen.some((x) => x[0].charAt(0) === 'P') ? 1 : 0;
    return f;
  }

  function featuresAt(tokens, t, s, history, vocab) {
    return Object.assign({}, staticFeatures(s, vocab), historyFeatures(history), dynamicFeatures(tokens, t, vocab));
  }

  // What the page sends to the scoring service: only the entry fields the five site models read (SCORING_FIELDS and
  // the three a link writes), so the timezone and whatever else visitStatic() holds stay in the page. The three a link
  // writes (UTM source, campaign, landing path) are cut down to values the models know, so whatever else a link carries
  // (an email in a campaign, say) stays in the page too. A source outside vocab.site_sources, or a campaign outside
  // campaign_top, becomes '#unlisted', which the models read as they read any unknown value; a path outside landing_top
  // becomes a stand-in of its group ('/lp/#unlisted', '/flight/#unlisted', ...; '/' and '/compare/kayak', groups of one
  // path, stay themselves). A stand-in holds '#', which no value read from a URL holds (extractURLParameter and path()
  // stop at it), so no vocabulary build_vocab.py counts can list one: the service reads it as the same group and as
  // 'other' in landing_top and campaign_top, as training reads the real value. The models' input is the same as from
  // visitStatic() (tests/test_js_vs_python.js, also with a vocabulary that lists '/lp/' or a campaign 'unlisted').
  const UNLISTED = '#unlisted';
  const GROUP_PATH = { '/compare/kayak': '/compare/kayak', 'city pages': '/business-class-flights/#unlisted',
    '/lp/*': '/lp/#unlisted', '/flight/*': '/flight/#unlisted', 'home /': '/', other: '/#unlisted' };
  const SCORING_FIELDS = ['start_unix', 'site', 'device', 'os', 'browser', 'viewport_width', 'has_gclid', 'has_msclkid'];
  function scoringStatic(s, vocab) {
    const sent = {};
    SCORING_FIELDS.forEach((k) => { if (s[k] !== undefined) sent[k] = s[k]; });
    const src = (s.utm_source || '').trim().toLowerCase();
    const camp = s.utm_campaign || '';
    const lp = s.landing_path || '';
    sent.utm_source = src === '' || (vocab.site_sources || []).indexOf(src) >= 0 ? src : UNLISTED;
    sent.utm_campaign = vocab.campaign_top.indexOf(camp) >= 0 ? camp : UNLISTED;
    sent.landing_path = vocab.landing_top.indexOf(lp) >= 0 ? lp : GROUP_PATH[landingGroup(lp)];
    return sent;
  }

  function eligibleAt(tokens, t) {
    return !tokens.some((x) => OUTCOME_CODES.indexOf(x[0]) >= 0 && x[1] <= t);
  }

  // ------------------------------------------------------------------ live tracker
  // properties the export reads from the visit's first event, the one that starts it: a property that event lacks stays
  // empty, even when a later event has it, since the page scores from second 0 on and has only that event then
  const FIRST_EVENT_PROPS = ['$device_type', '$os', '$browser', '$viewport_width', '$timezone', '$host', '$current_url'];

  /*
   * vocab: frozen_vocab.json. posthog: optional; when given and it has .on(), the tracker subscribes to
   * 'eventCaptured'. The safer hook is posthog-js `before_send`, set in posthog.init, so the tracker sees
   * the first pageview too: before_send: (event) => tracker.onEvent(event)   (onEvent returns the event).
   * Options:
   *   storage - shared by the site's tabs; defaults to window.localStorage, in memory when unavailable (null) or
   *             when a write fails (that tab's rows only, counted in diagnostics().storageErrors)
   *   now     - clock in ms, defaults to Date.now
   * The visit starts at its earliest event on a businessclass host, of any kind, over all tabs.
   */
  function createGen3Tracker(posthog, vocab, options) {
    options = options || {};
    const storage = options.storage !== undefined ? options.storage : defaultStorage();
    const now = options.now || Date.now;
    const PREFIX = 'gen3_bc|';
    // this tab's own rows when there is no storage, or when writing them failed (quota full, private mode): reads and
    // the key list see them first, and a later write that succeeds moves the row back to the shared storage
    const memory = Object.create(null);
    const diag = { events: 0, notUuidV7: 0, chainFallbacks: 0, storageErrors: 0 };
    let sid = null;

    function defaultStorage() {
      try { return typeof window !== 'undefined' ? window.localStorage : null; } catch (e) { return null; }
    }
    function get(key) {
      try { return JSON.parse((key in memory ? memory[key] : (storage ? storage.getItem(key) : null)) || 'null'); } catch (e) { diag.storageErrors += 1; return null; }
    }
    function put(key, value) {
      let x;
      try { x = JSON.stringify(value); } catch (e) { diag.storageErrors += 1; return; }
      if (storage) {
        try { storage.setItem(key, x); delete memory[key]; return; } catch (e) { diag.storageErrors += 1; }
      }
      memory[key] = x;
    }
    function keys() {
      const out = Object.keys(memory);
      if (!storage) return out;
      try {
        for (let i = 0; i < storage.length; i += 1) { const k = storage.key(i); if (!(k in memory)) out.push(k); }
      } catch (e) { diag.storageErrors += 1; }
      return out;
    }
    function drop(key) {
      delete memory[key];
      try { if (storage) storage.removeItem(key); } catch (e) { diag.storageErrors += 1; }
    }
    // the latest uuid a tab's row holds (its start, its codes, its first-event fields); '' for none. UUIDv7 strings
    // sort by time, as the rest of the tracker compares them
    function latestUuid(row) {
      let last = row && typeof row.start === 'string' ? row.start : '';
      ((row && row.ev) || []).forEach((e) => { if (typeof e[0] === 'string' && e[0] > last) last = e[0]; });
      Object.keys((row && row.first) || {}).forEach((p) => {
        const x = row.first[p];
        if (x && typeof x[0] === 'string' && x[0] > last) last = x[0];
      });
      return last;
    }

    function onEvent(ev) {
      if (!ev || !ev.event || String(ev.event).indexOf('gen3_') === 0) return ev;   // the export leaves gen3_* out
      const props = ev.properties || {};
      const s = props.$session_id;
      if (!s) return ev;
      diag.events += 1;
      const u = typeof ev.uuid === 'string' ? ev.uuid.toLowerCase() : '';
      if (uuidMs(u) === null) { diag.notUuidV7 += 1; return ev; }   // the export drops these too
      if (s !== sid) {
        // a new session for this tab: forget the older sessions' codes, in every tab. A session whose rows hold a uuid
        // later than this event's is newer, not older: its rows stay, and this event, of a session another tab has
        // already moved on from, is left out
        const older = [];
        let newer = false;
        keys().forEach((k) => {
          if (!k || k.indexOf(PREFIX) !== 0 || k.indexOf(PREFIX + s + '|') === 0) return;
          if (latestUuid(get(k)) > u) newer = true; else older.push(k);
        });
        if (newer) return ev;
        older.forEach(drop);
        sid = s;
      }
      // one key per tab: each tab writes only its own, so tabs never overwrite each other
      const key = PREFIX + s + '|' + (props.$window_id || '-');
      const tab = get(key) || { start: null, first: {}, ev: [] };
      if (asText(props.$host).indexOf(SITE_HOST_MARK) >= 0 && (tab.start === null || u < tab.start)) {
        // this tab's first businessclass event, and its fields: the visit's, if no tab has an earlier one (view())
        tab.start = u;
        tab.first = {};
        FIRST_EVENT_PROPS.forEach((p) => { const v = props[p]; if (v !== null && v !== undefined) tab.first[p] = [u, v]; });
      }
      let chain = props.$elements_chain;
      if (ev.event === '$autocapture' && typeof chain !== 'string') {
        chain = elementsChainFromElements(props.$elements);
        diag.chainFallbacks += 1;
      }
      const code = encodeEvent(ev.event, props, chain || '');
      // an event seen twice (before_send and eventCaptured both wired) is kept once; keptCodes bounds what a tab stores,
      // counted from the visit's start as far as the storage knows it: the earliest start any tab of the session has
      // stored, this one's included, since a tab with no businessclass event of its own can hold codes of the visit
      if (code && !tab.ev.some((e) => e[0] === u)) {
        let start = tab.start;
        const pre = PREFIX + s + '|';
        keys().forEach((k) => {
          if (!k || k === key || k.indexOf(pre) !== 0) return;
          const other = get(k);
          if (other && typeof other.start === 'string' && (start === null || other.start < start)) start = other.start;
        });
        tab.ev = keptCodes(tab.ev.concat([[u, code]]), start);
      }
      put(key, tab);
      return ev;
    }

    // this tab's session: the one posthog-js names (when it is given) while the storage has its rows; else the newest
    // session the storage holds, the one whose rows hold the latest uuid (sessions follow one another, and a uuid is its
    // event's capture time). A tab whose rows of an ended session stayed in its memory (a write failed, so the tab that
    // moved the visit to a new session could not remove them) reads the new session once that tab has stored it, and
    // never sends the old one's codes; with no newer session stored, it reads its own rows
    function currentSid() {
      let named = null;
      try {
        const s = posthog && typeof posthog.get_session_id === 'function' ? posthog.get_session_id() : null;
        if (s) named = s;
      } catch (e) { /* fall through */ }
      const latest = new Map();   // session -> the latest uuid of its rows
      keys().forEach((k) => {
        if (!k || k.indexOf(PREFIX) !== 0) return;
        const s = k.slice(PREFIX.length).split('|')[0];
        const u = latestUuid(get(k));
        if (!latest.has(s) || u > latest.get(s)) latest.set(s, u);
      });
      if (named !== null && latest.has(named)) return named;
      let newest = null;
      latest.forEach((u, s) => { if (newest === null || u > latest.get(newest)) newest = s; });
      if (newest !== null) return newest;
      return named !== null ? named : sid;
    }

    // the visit over all tabs of this session; its first-event fields are those of the tab with the earliest start
    function view() {
      const s = currentSid();
      if (s === null) return null;
      const pre = PREFIX + s + '|';
      let start = null;
      let first = {};
      const events = [];
      keys().forEach((k) => {
        if (!k || k.indexOf(pre) !== 0) return;
        const tab = get(k);
        if (!tab) return;
        if (tab.start !== null && (start === null || tab.start < start)) { start = tab.start; first = tab.first || {}; }
        (tab.ev || []).forEach((e) => events.push(e));
      });
      return start === null ? null : { sid: s, startMs: uuidMs(start), first, events };
    }

    function staticOf(v) {
      const val = (p) => (v.first[p] ? v.first[p][1] : null);
      const vw = val('$viewport_width');
      return Object.assign(entryFromUrl(asText(val('$current_url')), asText(val('$host'))), {
        start_unix: Math.floor(v.startMs / 1000),
        device: asText(val('$device_type')), os: asText(val('$os')), browser: asText(val('$browser')),
        viewport_width: vw === null ? null : Math.trunc(Number(vw)),
        timezone: asText(val('$timezone')),
      });
    }

    if (posthog && typeof posthog.on === 'function') posthog.on('eventCaptured', onEvent);

    return {
      onEvent, // use as posthog-js before_send, or forward events by hand
      secondsSinceStart() { const v = view(); return v ? (now() - v.startMs) / 1000 : null; },
      tokens() { const v = view(); return v ? tokensFromEvents(v.events, v.startMs) : []; },
      sequence() { return tokensToString(this.tokens()); },
      // the codes seen by second t (snapshotAt gives them with the boundary the monitor needs)
      sequenceAt(t) { return tokensToString(this.tokens().filter((x) => x[1] <= t)); },
      // One read of the visit, for a score at second t, so that every part is of the same visit: sid, the session the
      // read is of (score only while posthog-js names the same one, and log the score in it); seq, the codes by
      // second t, and static, scoringStatic() (send both, and log seq as gen3_seq); at, the second of the latest code
      // that read saw, over all tabs (log it as gen3_at): every code of seq is at or before it, and a code captured
      // after the read began is after it, so sql/live_parity_monitor.sql rebuilds seq from the stored codes rounding to
      // t or less and at or before `at`; eligible, false once the read holds a contact, made by t or since (a timer
      // can run late). null while there is no visit.
      snapshotAt(t) {
        const v = view();
        if (!v) return null;
        const tokens = tokensFromEvents(v.events, v.startMs);
        const at = v.events.reduce((m, e) => Math.max(m, (uuidMs(e[0]) - v.startMs) / 1000), 0);
        return { sid: v.sid, seq: tokensToString(tokens.filter((x) => x[1] <= t)), static: scoringStatic(staticOf(v), vocab),
          at, eligible: eligibleAt(tokens, Infinity) };
      },
      visitStatic() { const v = view(); return v ? staticOf(v) : null; },
      // the entry fields to send to the scoring service: see scoringStatic above
      scoringStatic() { const v = view(); return v ? scoringStatic(staticOf(v), vocab) : null; },
      // history defaults to a first visit; pass the visitor's history if the model uses it
      featuresAt(t, history) {
        const v = view();
        return v ? featuresAt(tokensFromEvents(v.events, v.startMs), t, staticOf(v), history, vocab) : null;
      },
      eligibleAt(t) { return eligibleAt(this.tokens(), t); },
      diagnostics() { return Object.assign({ session: currentSid() }, diag); },
    };
  }

  return {
    MAX_TOKENS, encodeEvent, elementsChainFromElements, offsetSeconds, formatSeconds, uuidMs, tokensFromEvents,
    tokensToString, parseSequence, extractURLParameter, urlPath, entryFromUrl, landingGroup, staticFeatures,
    historyFeatures, dynamicFeatures, featuresAt, eligibleAt, scoringStatic, createGen3Tracker,
  };
});
