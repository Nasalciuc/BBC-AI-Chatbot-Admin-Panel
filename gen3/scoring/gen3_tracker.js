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
    // no trigger, no code, as the export's tok writes it (if(properties.trigger IS NULL, '', ...)): HogQL's concat
    // reads a missing value as '', so concat('P', ...) alone said "P" (CodeRabbit #321). A trigger that does not begin
    // with a letter or digit of ASCII gives P alone, as an empty one does: its first character, a space or a dash,
    // made a code the service's token pattern refuses, and the whole sequence with it, 400 "bad seq"; the export's tok
    // reads it so too (CodeRabbit #321, round 46)
    if (event === 'proactive_shown') {
      if (props.trigger === null || props.trigger === undefined) return '';
      const trigger = asText(props.trigger);
      return 'P' + (/^[A-Za-z0-9]/.test(trigger) ? trigger.slice(0, 1) : '');
    }
    return Object.prototype.hasOwnProperty.call(SIMPLE_CODES, event) ? SIMPLE_CODES[event] : '';
  }

  // PostHog's elements_chain from the $elements array, for posthog-js setups that do not send
  // $elements_chain: tag, sorted classes, then sorted attributes, elements joined by ';'. An entry that is no element
  // (null, a number) is left out, and classes that are no list are none: "$elements": [null] threw, and the event
  // forwarded through onEvent() never reached PostHog (CodeRabbit #321, round 51).
  function elementsChainFromElements(elements) {
    if (!Array.isArray(elements)) return '';
    const esc = (s) => String(s).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
    return elements.filter((el) => el !== null && typeof el === 'object' && !Array.isArray(el)).map((el) => {
      let s = el.tag_name || '';
      const classes = Array.isArray(el.attr__class) ? el.attr__class.slice()
        : (typeof el.attr__class === 'string' ? el.attr__class.split(/\s+/).filter(Boolean)
          : (Array.isArray(el.classes) ? el.classes.slice() : []));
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
  // ClickHouse round(off_ms / 1000, 1) as the export saw it: tenths of a second, ties to even. An odd tenth is one
  // whose remainder by 2 is not 0: JavaScript gives -1 % 2 as -1, so a negative odd tenth was taken for even, and
  // -50 ms gave -0.1 where gen3_features.offset_seconds gives 0 (CodeRabbit #321, round 47)
  function offsetSeconds(offMs) {
    const ms = Math.trunc(offMs);
    let tenths = Math.floor(ms / 100);
    const rest = ms - tenths * 100;
    if (rest > 50 || (rest === 50 && tenths % 2 !== 0)) tenths += 1;
    return tenths / 10;
  }
  function formatSeconds(t) { return String(t); }

  // Browser clock in ms from a UUIDv7 event id (posthog-js makes one per event at capture), else null: the whole id
  // is checked, five groups of hex digits with the version 7 first in the third, not only the time read from it, so
  // "00000000-0000-7000-8000-zzzzzzzzzzzz" starts no visit and gives no code; the variant is not, as the export does
  // not check it (gen3_features.py uuid_ms: the same rule) (CodeRabbit #321)
  const UUID7 = /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  function uuidMs(u) {
    if (typeof u !== 'string' || !UUID7.test(u)) return null;
    return parseInt(u.slice(0, 8) + u.slice(9, 13), 16);
  }
  // Whether two session ids name one session: the same text, or the same UUIDv7 in either case. The tracker keeps a
  // UUIDv7 session id in small letters (onEvent, and the session posthog-js names, sessionOf), as it keeps the events'
  // uuids, so an event forwarded with the capitals of a stored session's id joins that session; under keys of its own,
  // it took that session for an older one, and its rows, a contact among them, went (CodeRabbit #321, round 42). Any
  // other id is kept as given. A page compares the session posthog-js names with a read's `sid` by it (gen3/README.md).
  function sameSession(a, b) {
    if (typeof a !== 'string' || typeof b !== 'string') return false;
    return a === b || (uuidMs(a) !== null && a.toLowerCase() === b.toLowerCase());
  }

  // Version 2 sequence: [uuid, code] pairs ordered by uuid, codes at or after startMs, seconds rounded: the first 200,
  // then only the contact codes (D, U, H, O) that come later, so that a contact after the 200th code still ends the
  // visit's eligibility. The codes a visit has before its contact are the first 200 either way.
  // Ordering by the uuid string is ordering by browser time, then, within a millisecond, by capture order in one tab
  // and by a fixed tie-break between tabs, as the export orders them (sql/full_visits_browser_clock.sql). An id is
  // read in small letters, as gen3_features.tokens_from_events reads it: one event given by both cases of its id is one
  // code, and ids in capitals are ordered as the same ids in small letters (CodeRabbit #321); onEvent gives them so.
  // Two codes given for one uuid, by two tabs' rows that disagree, give one, whatever order the storage lists the rows
  // in: a contact (D, U, H, O) over any other, so that no contact is lost, else the code that sorts first. The first
  // row listed gave it, and Web Storage lists its keys in no order it promises: one visit could give two sequences
  // (CodeRabbit #321, round 46). One event has one code, so the export never meets such a pair; codes are letters and
  // digits of ASCII, which sort alike here and in Python (gen3_features.kept_code: the same rule).
  function keptCode(a, b) {
    const ca = OUTCOME_CODES.indexOf(a) >= 0;
    const cb = OUTCOME_CODES.indexOf(b) >= 0;
    if (ca !== cb) return ca ? a : b;
    return a <= b ? a : b;
  }
  function tokensFromEvents(events, startMs) {
    const codes = new Map();
    events.forEach((e) => {
      const u = typeof e[0] === 'string' ? e[0].toLowerCase() : e[0];
      if (e[1]) codes.set(u, codes.has(u) ? keptCode(codes.get(u), e[1]) : e[1]);
    });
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

  // ClickHouse path() (src/Functions/URL/path.h, ExtractPath<false>), step by step, as the export's landing_path is
  // made of it: the first '/', or when a second follows it ('scheme://'), the next '/' after those two, wherever it is,
  // a query's or a fragment's too; from there up to the first '?' or '#'. '' when there is none. So
  // "https://a.com?next=/lp/europe" has the path "/lp/europe", as the export gave the models, and "a.com/p" has "/p"
  // (CodeRabbit #321). gen3_features.py url_path is the same.
  function urlPath(url) {
    let i = url.indexOf('/');
    if (i < 0) return '';
    if (url.charAt(i + 1) === '/') {
      i = url.indexOf('/', i + 2);
      if (i < 0) return '';
    }
    let k = i;
    while (k < url.length && url.charAt(k) !== '?' && url.charAt(k) !== '#') k += 1;
    return url.slice(i, k);
  }

  const asciiLower = (x) => x.replace(/[A-Z]/g, (c) => String.fromCharCode(c.charCodeAt(0) + 32));
  // The export keeps a campaign's first 80 characters and a landing path's first 120. What the cut leaves out is not
  // known, and it can be what made the value personal data (the end of an email address), so a value as long as its
  // cut is never a level (listed) nor sent, and keptEntry checks the whole value before its cut (gen3_features.py
  // CAMPAIGN_CUT and PATH_CUT are the same) (CodeRabbit #321).
  const CAMPAIGN_CUT = 80;
  const PATH_CUT = 120;

  // Values stay URL-encoded, as in the export; location.href is ASCII, so ClickHouse's lower() matches asciiLower. The
  // cuts count characters, code points, as the export's substringUTF8 and Python's slices do: a URL of characters past
  // ASCII, from a page that sends one raw, was cut by bytes in the export and in the middle of a character, and by
  // UTF-16 units here (CodeRabbit #321, round 47)
  const codePoints = (x) => Array.from(x).length;
  const cutTo = (x, n) => (x.length <= n ? x : Array.from(x).slice(0, n).join(''));
  function entryFromUrl(url, host) {
    url = url || '';
    return {
      utm_source: asciiLower(extractURLParameter(url, 'utm_source')),
      utm_campaign: cutTo(extractURLParameter(url, 'utm_campaign'), CAMPAIGN_CUT),
      landing_path: cutTo(urlPath(url), PATH_CUT),
      has_gclid: extractURLParameter(url, 'gclid') !== '' ? 1 : 0,
      has_msclkid: extractURLParameter(url, 'msclkid') !== '' ? 1 : 0,
      site: (host || '').indexOf('tickets') >= 0 ? 'tickets' : 'main',
    };
  }

  // ------------------------------------------------------------------ features
  // A value a link carries that looks like personal data: an email address, or a phone number of 10 to 15 digits with up
  // to two of " ().-" between two digits ("(202) 555-0123", "+1 (202) 555-0123"), also percent-encoded, once or more
  // (the escapes are decoded until none is left). It is never a feature's level (the source missing, a landing path or
  // campaign 'other' even when a list names it), never kept in localStorage (keptEntry) and never sent (scoringStatic).
  // gen3_features.py looks_personal() is the same rule (CodeRabbit #321). An address whose domain is not in ASCII is one
  // too ("traveler@example.рф", its last label percent-encoded as UTF-8 in a link): the escapes of bytes past ASCII are
  // read as UTF-8, a run of them at a time, and the last label of the domain is two or more ASCII letters or characters
  // past ASCII, counted by code point as Python does (CodeRabbit #321). A run that is no UTF-8 leaves the value unread,
  // and it is taken as personal data, kept as its stand-in (keptEntry): such a run kept the valid escapes of an
  // address's domain beside it escaped too, and the address passed (CodeRabbit #321). The address's own part before the
  // '@' takes any character but a space and '@': '?', '/', '=', '&' and '#' are characters of an address (RFC 5322), not
  // a link's separators, in a value read out of its link already, so "ops?@example.org" is one (CodeRabbit #321). A
  // phone number's digits can be split by a no-break space, a figure space, a thin space or a narrow no-break space as
  // by a space, which a link can carry escaped ("202%C2%A0555-0123") (CodeRabbit #321). A number with an extension
  // after it, "x42", "ext. 42" or "extension 42" in any case, is one too, where the letter after its digits kept it out
  // and keptEntry stored it (CodeRabbit #321); a run of digits a word goes on from is still none. An address whose
  // domain is an IP address in brackets ("traveler@[192.0.2.1]", "ops@[IPv6:2001:db8::1]", RFC 5321) is one too,
  // where its domain had no letters to end it and keptEntry stored it (CodeRabbit #321).
  const ASCII_ESCAPE = /%([0-7][0-9A-Fa-f])/g;
  const UTF8_ESCAPES = /(?:%[89A-Fa-f][0-9A-Fa-f])+/g;
  const EMAIL = new RegExp('[^ \\t\\r\\n@]+@(?:[^ \\t\\r\\n@/?&=#]+\\.(?:[A-Za-z]|[^\\x00-\\x7F]){2,}'
    + '|\\[(?:[0-9]{1,3}(?:\\.[0-9]{1,3}){3}|[Ii][Pp][Vv]6:[0-9A-Fa-f:.]+)\\])', 'u');
  const PHONE = new RegExp('(?:^|[^0-9A-Za-z])\\+?[0-9](?:[ ().-]{0,3}[0-9]){9,14}'
    + '(?=(?:[ .]{0,2}(?:[xX]|[eE][xX][tT](?:[eE][nN][sS][iI][oO][nN])?)[ .:]{0,2}[0-9]{1,6})?(?![0-9A-Za-z]))');
  const SPACES_OF_DIGITS = /[\u00a0\u2007\u2009\u202f]/g;
  function looksPersonal(value) {
    let text = String(value || '');
    for (;;) {   // each pass that decodes an escape shortens the text, so this ends (CodeRabbit #321)
      const decoded = text.replace(ASCII_ESCAPE, (_, h) => String.fromCharCode(parseInt(h, 16)));
      if (decoded === text) break;
      text = decoded;
    }
    let unread = false;
    text = text.replace(UTF8_ESCAPES, (run) => {
      try { return decodeURIComponent(run); } catch (e) { unread = true; return run; }   // no UTF-8
    });
    if (unread) return true;   // the value cannot be screened (CodeRabbit #321)
    // an email address is looked for as decoded, since it can hold a '+' ("ops+@example.org"); a phone number with
    // each '+' read as the space a link writes ("(202)+555-0123") (CodeRabbit #321), and each space of digits as a space
    return EMAIL.test(text) || PHONE.test(text.replace(/\+/g, ' ').replace(SPACES_OF_DIGITS, ' '));
  }
  // whether a landing path or campaign is the level a list names: listed, no personal data and shorter than its cut
  // (gen3_features.py listed() is the same)
  const listed = (x, list, cut) => list.indexOf(x) >= 0 && !looksPersonal(x) && codePoints(x) < cut;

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

  // A source is missing when it looks like personal data, and when it is '#unlisted', what the page keeps and sends in
  // place of such a source (keptEntry, scoringStatic): no URL holds a '#' there, so the reference never meets it
  // (gen3_features.py static_features is the same) (CodeRabbit #321).
  // The one grammar a string is read as a number by, in the static fields here and in the ONNX adapters (gen3_onnx.js
  // DECIMAL, gen3_features.py DECIMAL_RE): a decimal number in ASCII digits, with ASCII spaces, tabs and line ends
  // around it. The viewport width of the static fields is a number as it is (a Boolean as 0 or 1), a string only in
  // that grammar, anything else NaN, as gen3_features.py width_number reads it: Number() alone reads "0x186" as 390,
  // float() "3_90" (CodeRabbit #321).
  const DECIMAL = /^[ \t\n\r\f\v]*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[ \t\n\r\f\v]*$/;
  function widthNumber(v) {
    if (typeof v === 'number') return v;
    if (typeof v === 'boolean') return v ? 1 : 0;
    return typeof v === 'string' && DECIMAL.test(v) ? Number(v) : NaN;
  }
  function staticFeatures(s, vocab) {
    const src = (s.utm_source || '').trim().toLowerCase() || '(none)';
    const lp = s.landing_path || '';
    const camp = s.utm_campaign || '';
    const et = easternHourAndDay(s.start_unix);
    return {
      src: looksPersonal(src) || src === UNLISTED ? NaN : src,
      device: s.device || '', os: s.os || '', browser: s.browser || '', site: s.site || 'main',
      landing: landingGroup(lp),
      landing_top: listed(lp, vocab.landing_top, PATH_CUT) ? lp : 'other',
      campaign_top: listed(camp, vocab.campaign_top, CAMPAIGN_CUT) ? camp : 'other',
      channel_type: s.channel_type || '',
      viewport_width: widthNumber(s.viewport_width),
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

  // Counts of each frozen code and activity measures over the codes seen by second t, the contact codes left out: they
  // are the labels, never features (event_codes.md). A visit is scored only while it has none by t (eligibleAt), so
  // this changes no model's input; a direct call with one no longer counts it as activity either (gen3_features.py
  // dynamic_features, the same) (CodeRabbit #321)
  function dynamicFeatures(tokens, t, vocab) {
    const seen = tokens.filter((x) => x[1] <= t && OUTCOME_CODES.indexOf(x[0]) < 0);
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
    // a value that looks like personal data, or one its cut reached, is never sent, even when a list names it (listed)
    sent.utm_source = src === '' || ((vocab.site_sources || []).indexOf(src) >= 0 && !looksPersonal(src)) ? src : UNLISTED;
    sent.utm_campaign = listed(camp, vocab.campaign_top, CAMPAIGN_CUT) ? camp : UNLISTED;
    sent.landing_path = listed(lp, vocab.landing_top, PATH_CUT) ? lp : GROUP_PATH[landingGroup(lp)];
    return sent;
  }

  // What a tab keeps of its first event's URL: the entry fields entryFromUrl reads from it, once, as values, so nothing
  // is parsed again and no other parameter a link carried (an email, say) reaches localStorage. A field that looks like
  // personal data is kept as the stand-in scoringStatic() sends for it: '#unlisted' for the source or the campaign, its
  // group's stand-in for the path (GROUP_PATH), which the features read as they read the value itself (the source
  // missing, the campaign and path 'other', the path's group the same) (CodeRabbit #321). The site comes from $host.
  // The campaign and path are checked whole, before entryFromUrl's cut: an email address the cut ends in the middle of
  // is personal data still, and its part before the cut is never kept (CodeRabbit #321).
  function keptEntry(url) {
    url = url || '';
    const e = entryFromUrl(url, '');
    return {
      utm_source: looksPersonal(e.utm_source) ? UNLISTED : e.utm_source,
      utm_campaign: looksPersonal(extractURLParameter(url, 'utm_campaign')) ? UNLISTED : e.utm_campaign,
      landing_path: looksPersonal(urlPath(url)) ? GROUP_PATH[landingGroup(e.landing_path)] : e.landing_path,
      has_gclid: e.has_gclid,
      has_msclkid: e.has_msclkid,
    };
  }

  // a parsed sequence as the tracker keeps one: its first MAX_TOKENS codes, then only the contact codes (the scoring
  // service applies it to the seq it gets; gen3_features.py kept_tokens() is the same) (CodeRabbit #321)
  function keptTokens(tokens) {
    return tokens.filter((x, i) => i < MAX_TOKENS || OUTCOME_CODES.indexOf(x[0]) >= 0);
  }

  function eligibleAt(tokens, t) {
    return !tokens.some((x) => OUTCOME_CODES.indexOf(x[0]) >= 0 && x[1] <= t);
  }

  // ------------------------------------------------------------------ live tracker
  // 32 hex digits at random: from Web Crypto where the runtime has it, else from Math.random, which tells two tabs apart
  // as well (createGen3Tracker, ownWriter)
  function randomId() {
    const b = new Uint8Array(16);
    if (typeof crypto !== 'undefined' && crypto && typeof crypto.getRandomValues === 'function') crypto.getRandomValues(b);
    else for (let i = 0; i < b.length; i += 1) b[i] = Math.floor(Math.random() * 256);
    return Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('');
  }
  // properties the export reads from the visit's first event, the one that starts it: a property that event lacks stays
  // empty, even when a later event has it, since the page scores from second 0 on and has only that event then
  const FIRST_EVENT_PROPS = ['$device_type', '$os', '$browser', '$viewport_width', '$timezone', '$host', '$current_url'];

  /*
   * vocab: frozen_vocab.json. posthog: optional; when given and it has .on(), the tracker subscribes to
   * 'eventCaptured'. The safer hook is posthog-js `before_send`, set in posthog.init, so the tracker sees
   * the first pageview too: before_send: (event) => tracker.onEvent(event)   (onEvent returns the event).
   * A read takes the session posthog.get_session_id() names, when posthog has that: give
   * { get_session_id: () => posthog.get_session_id() } for it alone, with no second capture hook (gen3/README.md)
   * (CodeRabbit #321).
   * Options:
   *   storage - shared by the site's tabs; defaults to window.localStorage, in memory when unavailable (null) or
   *             when a write fails (that tab's rows only, counted in diagnostics().storageErrors). Beside one row per
   *             tab and session (gen3_bc|<session>|<window>: the event's $window_id, or, for events forwarded without
   *             one, an id of the tracker's own, '-' and 32 hex digits), the tracker keeps there each session's own row, which
   *             names the session's tabs (gen3_bc|<session>|!session), a row for each contact code the session has
   *             (gen3_bc|<session>|!D, !U, !H, !O), one per tab for a contact it made before every start it knew
   *             (gen3_bc|<session>|!early:<window>), and 4,096 characters of room for a row that must be written when
   *             the storage is full (gen3_bc_room). A Web Storage object (localStorage, sessionStorage): the tracker
   *             lists its keys in one step (Object.keys), which a storage that keeps its keys elsewhere cannot give.
   *             takeTurn keeps there one key per session and moment scored (gen3_bc_turn|<session>|<t>)
   *   now     - clock in ms, defaults to Date.now
   *   settle  - how takeTurn waits before it reads its turn back: (ms) => a promise; defaults to setTimeout
   * The visit starts at its earliest event on a businessclass host, of any kind, over all tabs.
   */
  function createGen3Tracker(posthog, vocab, options) {
    options = options || {};
    const storage = options.storage !== undefined ? options.storage : defaultStorage();
    const now = options.now || Date.now;
    const PREFIX = 'gen3_bc|';
    // A session's id as one part of a key: '%' and '|' in it written as %25 and %7C, so an id that holds '|', one given
    // by hand ("manual|visit"), is read back whole (idOf), not as "manual", whose own row a read then looked for; any
    // other id, a UUIDv7's among them, as it is, so the keys of the rows already written stay theirs (CodeRabbit #321,
    // round 43)
    const keyPart = (s) => (typeof s === 'string' && /[%|]/.test(s)
      ? s.replace(/[%|]/g, (c) => (c === '%' ? '%25' : '%7C')) : s);
    const fromKeyPart = (p) => (p.indexOf('%') >= 0 ? p.replace(/%(25|7C)/g, (m, x) => (x === '25' ? '%' : '|')) : p);
    // the key of session s's row of tab (or own row) w
    const keyOf = (s, w) => PREFIX + keyPart(s) + '|' + w;
    // The turn to score a session at a moment (takeTurn): one key per session and moment, outside PREFIX, as the room
    // is, so no read takes it for a row; written by the first tab or page load whose timer comes due, read back after
    // TURN_SETTLE_MS, so that of two tabs that wrote it at once only the one whose token stayed scores. One tab
    // owning a session's scores, the tab that started it, was not one tab: on the site, in 3 days to 16 Dec 2026, 76%
    // of the sessions of two page views had a $window_id for each, and in 313 of 560 sessions with two, the first left
    // its page as the second began, a page load in the same tab with a new id; such a session went unscored after its
    // first page. A turn is the session's and the moment's, whichever tab or page load takes it.
    const TURN = 'gen3_bc_turn|';
    const turnKey = (s, t) => TURN + keyPart(s) + '|' + t;
    const TURN_SETTLE_MS = 100;
    const settle = typeof options.settle === 'function' ? options.settle
      : (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });
    // the turns this page load took where there is no shared storage (takeTurn)
    const turnsHere = new Set();
    // the room kept for a row that must be written when the storage is full, a new session's first row, a session's
    // own row or the mark written before it (BORN), or the mark of its publication (PUB), whichever needs it first
    // (keepRoom): a key outside PREFIX, so no read takes it for a row, and more than a first row takes, with its
    // first-event fields and an entry URL's source of a few thousand characters
    const ROOM = 'gen3_bc_room';
    const ROOM_SIZE = 4096;
    // the tab of a session's own row (onEvent), and of its contact rows ('!' and the code, publishContact): no window
    // id posthog-js makes (a UUID) starts with '!', nor does '-'
    const SESSION_TAB = '!session';
    // The row that marks a session's own row as written once (storeSessionRow), under a key of the session's own: written
    // before that row's first write, and removed only with the session's other rows (retire), never by invalidate(). A
    // session whose own row is gone while this row is there had it removed when a contact could not be written: no tab
    // writes a first own row of it anew, and a read gives no visit, as the removal stands for a contact written nowhere,
    // however soon after the session began (CodeRabbit #321). A row with no start and no code, so a read takes it for a
    // row (collect).
    const BORN = '!born';
    const BORN_ROW = JSON.stringify({ start: null, first: {}, ev: [] });
    const bornKey = (s) => keyOf(s, BORN);
    // The row that marks a session as published: written once a tab's row of it is stored in full, before the older
    // sessions' rows go (onEvent), and removed only with the session's other rows (retire). A read counts the session
    // among the sessions it chooses from by this mark when every tab's row of it gave way to the value invalidate()
    // writes (sessionOf), so an ended session is not read again in place of a newer one that was published (CodeRabbit
    // #321); a session whose own row and BORN were written while no tab's row of it could be stored was never
    // published, and leaves the older session readable, whatever value a contact that could not be written left there
    // (on 27b6a7f BORN stood for publication, and the older session gave no visit) (CodeRabbit #321). BORN keeps its
    // own role, no first own row written anew. A row with no start and no code, as BORN's.
    const PUB = '!pub';
    const pubKey = (s) => keyOf(s, PUB);
    // The claim of a session's first own row (storeSessionRow): written by the tab that writes that row, before the mark
    // (BORN) and the row, a token of the tab's own beside no start and no code (a row, as BORN's); removed by
    // invalidate(), last, whenever a contact of the session could not be written, and with the session's marks
    // (retire). A tab whose first own row was left unfinished (unfinished) writes it at a later event only while
    // the claim still holds its token: a contact's removal of the session's own row always shows as the claim gone,
    // also in a storage that takes no write but still takes a removal, where the value invalidate() writes cannot be
    // written and the row is removed. On 4f6c718 such a tab wrote the row anew over that removal, and a fresh reader
    // took the visit without the contact (CodeRabbit #321).
    const CLAIM = '!claim';
    const claimKey = (s) => keyOf(s, CLAIM);
    // the token of the claim this tab wrote, by session (storeSessionRow)
    const claims = new Map();
    const isOwn = (w) => w.charAt(0) === '!';
    const contactKey = (s, code) => keyOf(s, '!' + code);
    // a session's contact rows, [key, code]: one per contact code (publishContact)
    const contactRows = (s) => OUTCOME_CODES.map((code) => [contactKey(s, code), code]);
    // a tab's early row: a contact it made before every start it knew, of any code, under a key of that tab's own, so
    // that no other tab writes it (publishContact) (CodeRabbit #321)
    const EARLY = '!early:';
    // the contacts a tab's early row keeps (publishContact): its latest, far more than a visit makes
    const EARLY_MAX = 50;
    const earlyKey = (s, w) => keyOf(s, EARLY + w);
    const isEarly = (w) => w.indexOf(EARLY) === 0;
    // this tab's own rows when there is no storage, when writing them failed (quota full, private mode), or while the
    // session's own row could not name the tab (onEvent): reads and the key list see them first, and a later write that
    // succeeds moves the row back to the shared storage
    const memory = Object.create(null);
    const diag = { events: 0, notUuidV7: 0, chainFallbacks: 0, storageErrors: 0 };
    let sid = null;
    // The value that is no row, written under a tab's key when a contact of its session could not be written
    // (invalidate): a read of that session that meets it gives no visit (view), and a read of another session leaves it
    // aside (collect) (CodeRabbit #321).
    const UNREADABLE = '0';
    // ... and the same value written over a row of the session that was stored in full: the session was published,
    // whether its mark (PUB) could be written or not, so a read counts it among the sessions it chooses from as its
    // mark makes it (sessionOf). A tab that stored its row while the mark could not be written, then had a contact it
    // could not write, left no evidence of the publication with '0' over that row, and an older session was read again
    // in place of the newer one (CodeRabbit #321).
    const UNREADABLE_PUBLISHED = '1';
    // the keys this tab gave that value (conceal): under its own key it writes its row over the value, which it never
    // does over the value another tab wrote there (onEvent) (CodeRabbit #321)
    const concealedHere = new Set();
    // the sessions whose own row this tab saw name it (storeSessionRow): a session whose own row is gone since, removed
    // by another tab (invalidate), gives this tab no visit from its memory either (view) (CodeRabbit #321)
    const namedHere = new Set();
    // the sessions this tab gave the value that is no row, or whose own row it removed, when a contact of its own could
    // not be written (invalidate): its memory holds that contact, so its reads take its memory beside the session's mark
    // (BORN), as no other tab's do (view) (CodeRabbit #321)
    const invalidatedHere = new Set();
    // ... and the sessions whose mark (BORN) this tab wrote for a first own row it could not write, the mark left
    // there because the look at the session's own row, or the mark's removal, failed (storeSessionRow): the mark is
    // this tab's alone, an unfinished first publication, not a row a contact removed, so this tab writes the first row
    // at a later event; a value a contact left, or another tab's row of the session, still keeps it from that. Until
    // then no tab reads a visit of the session (view): another tab writes no row of it while the mark is there, and a
    // visit from this tab's memory would lack that tab's codes (CodeRabbit #321)
    const unfinished = new Set();
    // ... and the writer ids it named, by session: a session whose own row named this tab, written anew since by a tab
    // new to it and naming this one no more, while this tab's row is in its memory alone, was removed by a tab whose
    // contact could not be written (invalidate), a contact this tab's rows lack; the session is given up (view,
    // storeSessionRow) (CodeRabbit #321)
    const namedAs = new Map();
    // ... and the mark (`gen`) of the session's own row that named it, by session: a first row gets a new one, which
    // every later write of the row keeps (storeSessionRow), so a row written anew is told from a copy (replaced)
    // (CodeRabbit #321)
    const namedGen = new Map();
    // How long after its session began (the session id's time: posthog-js makes the id, a UUIDv7, with the event that
    // starts the session) the first event a tab sees of the session may come for the tab to write the session's first
    // own row (storeSessionRow). Later, with no row of the session stored at all and no mark of it (BORN, which a row
    // removed when a contact could not be written leaves behind), an earlier tab may have stored nothing, its every write
    // failed, and hold a contact: a first row written then would give a visit without it (CodeRabbit #321). In PostHog
    // (11 Dec 2026), of 31,184 sessions of 27 Nov - 9 Dec on the site, 99% had their first event within 88 ms of the id,
    // and 0.54% more than 5 s after it: those give no visit when nothing of them is stored.
    const FRESH_MS = 5000;
    // the earliest event uuid this tab has seen of each session (onEvent), for FRESH_MS
    const firstSeen = new Map();
    // The writer id of this tab's events that carry no window id (forwarded by hand): one of this tracker's own, made at
    // random, so that two such tabs never share a key, where one tab's row in its memory (its write failed) would later
    // be written over the other's stored row (onEvent) (CodeRabbit #321). '-' first, which no window id posthog-js makes
    // (a UUID) starts with, nor any key of a session's own rows ('!').
    const ownWriter = '-' + randomId();
    // the sessions this tab gave up: those it waited to record events of past PENDING_MAX (onEvent), each given no
    // visit, once, and those whose own row named it and was written again without it (replaced) (CodeRabbit #321)
    const abandoned = new Set();
    // Whether the session's own row `head` (a session's row) was written anew since it named this tab, a first row with
    // another mark (namedGen), by a tab that does not name this one, while this tab's row of the session is in its
    // memory alone (namedAs) (CodeRabbit #321). A row with the same mark that no longer names this tab is a copy another
    // tab read before this tab named itself there and wrote after (two tabs wrote it at once): no contact was lost, and
    // this tab names itself there again at its next event, its row stored then (storeSessionRow). On 20bf490 a name
    // missing alone gave the session up (CodeRabbit #321).
    function replaced(s, head) {
      const mine = namedAs.get(s);
      return mine !== undefined && namedGen.get(s) !== head.gen
        && Array.from(mine).some((w) => head.tabs.indexOf(w) < 0 && keyOf(s, w) in memory);
    }
    // Whether the first event this tab saw of session `s` came as the session began (FRESH_MS). A session id that is no
    // UUIDv7 tells no time, and its session is taken as before.
    function fresh(s) {
      const began = uuidMs(s);
      const first = firstSeen.get(s);
      return began === null || first === undefined || uuidMs(first) - began <= FRESH_MS;
    }

    function defaultStorage() {
      try { return typeof window !== 'undefined' ? window.localStorage : null; } catch (e) { return null; }
    }
    // A row as this tab reads it: from its memory when a write of that row failed (only this tab's own rows are there),
    // else from the shared storage. null when there is none; { row: null } for a value that is no row (counted),
    // { row: null, failed: true } when the read itself failed (getItem threw: whether a row is there is not known,
    // counted), and { row: null, concealed: true } for the value invalidate() writes (UNREADABLE, and `published` too
    // for UNREADABLE_PUBLISHED).
    function read(key) {
      let x = null;
      if (key in memory) x = memory[key];
      else if (storage) {
        try { x = storage.getItem(key); } catch (e) { diag.storageErrors += 1; return { row: null, failed: true }; }
      }
      if (x === null) return null;
      if (x === UNREADABLE) return { row: null, concealed: true };
      if (x === UNREADABLE_PUBLISHED) return { row: null, concealed: true, published: true };
      try { return { row: JSON.parse(x) }; } catch (e) { diag.storageErrors += 1; return { row: null }; }
    }
    function get(key) { const r = read(key); return r === null ? null : r.row; }
    // A row as the tracker writes one: start a uuid or null, each code a [uuid, code] pair, each first-event field a
    // [uuid, value] pair, lost a uuid when there, and the tabs a session's own row names, window ids. Each uuid is a
    // UUIDv7 in lower case, as onEvent stores them, so that a code's time can be read from it and uuids compare by
    // time: a code with any other id would be left out of the visit as if it came before the start. Anything else is
    // no row, so a read that meets it is not whole (collect), and nothing reads a field of it that is not there
    // (CodeRabbit #321).
    const isId = (x) => typeof x === 'string' && uuidMs(x) !== null && x === x.toLowerCase();
    const isPair = (e) => Array.isArray(e) && isId(e[0]) && typeof e[1] === 'string';
    const isTab = (w) => typeof w === 'string' && !isOwn(w);
    // the entry fields a row keeps (keptEntry): text, and the two click flags 0 or 1; a row with no entry field is a
    // row, its fields then empty (staticOf). Any other value would reach scoringStatic() and stop it (CodeRabbit #321)
    const ENTRY_TYPES = { utm_source: (v) => typeof v === 'string', utm_campaign: (v) => typeof v === 'string',
      landing_path: (v) => typeof v === 'string', has_gclid: (v) => v === 0 || v === 1, has_msclkid: (v) => v === 0 || v === 1 };
    const isEntry = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)
      && Object.keys(v).every((k) => Object.prototype.hasOwnProperty.call(ENTRY_TYPES, k) && ENTRY_TYPES[k](v[k]));
    const isRow = (x) => x !== null && typeof x === 'object' && !Array.isArray(x)
      && (x.start === null || isId(x.start)) && (x.lost === undefined || isId(x.lost))
      && Array.isArray(x.ev) && x.ev.every(isPair)
      && x.first !== null && typeof x.first === 'object' && !Array.isArray(x.first)
      && Object.keys(x.first).every((p) => Array.isArray(x.first[p]) && isId(x.first[p][0])
        && (p !== 'entry' || isEntry(x.first[p][1])))
      && (x.tabs === undefined || (Array.isArray(x.tabs) && x.tabs.every(isTab)));
    // a session's own row: the tabs it names, and its mark (`gen`, storeSessionRow), text, or none in a row an older
    // tracker wrote (CodeRabbit #321)
    const isSessionRow = (x) => isRow(x) && Array.isArray(x.tabs)
      && (x.gen === undefined || (typeof x.gen === 'string' && x.gen.length > 0));
    // a contact row: one contact, of its code; or an early row (code null, publishContact): up to EARLY_MAX contacts
    // of any contact code, each once, in uuid order, and, once it left out older ones, the latest of those as `lost`,
    // before every contact it keeps (CodeRabbit #321)
    const isContactRow = (x, code) => isRow(x) && x.tabs === undefined && (code === null
      ? x.ev.length >= 1 && x.ev.length <= EARLY_MAX
        && x.ev.every((e, i) => OUTCOME_CODES.indexOf(e[1]) >= 0 && (i === 0 || x.ev[i - 1][0] < e[0]))
        && (x.lost === undefined || x.lost < x.ev[0][0])
      : x.ev.length === 1 && x.ev[0][1] === code && x.lost === undefined);
    // true once the row is in the shared storage, false when only this tab's memory holds it. A row written in full
    // takes the place of the value this tab gave its key (conceal), so the key is no longer counted as given it here: a
    // value another tab writes there later is that tab's, which this tab never writes over (onEvent) and which its
    // reads take over its memory (markedElsewhere); while the write fails, the tab's own value stays its own
    // (CodeRabbit #321)
    function put(key, value) {
      let x;
      try { x = JSON.stringify(value); } catch (e) { diag.storageErrors += 1; return false; }
      if (storage) {
        try {
          storage.setItem(key, x);
          delete memory[key];
          concealedHere.delete(key);
          return true;
        } catch (e) { diag.storageErrors += 1; }
      }
      memory[key] = x;
      return false;
    }
    // the row in this tab's memory alone, not written to the shared storage: false, as put() gives for it
    function hold(key, value) {
      try { memory[key] = JSON.stringify(value); } catch (e) { diag.storageErrors += 1; }
      return false;
    }
    // this tab's rows in memory, then the shared storage's keys, each once: those Object.keys gives in one step
    // (keysAtOnce), then those key(i) gives, which gives null for an index another tab's removal has just put past the
    // end, and that is no key
    function keys() {
      const out = Object.keys(memory);
      if (!storage) return out;
      const seen = new Set(out);
      const add = (k) => { if (typeof k === 'string' && !seen.has(k)) { seen.add(k); out.push(k); } };
      (keysAtOnce() || []).forEach(add);
      try {
        for (let i = 0; i < storage.length; i += 1) add(storage.key(i));
      } catch (e) { diag.storageErrors += 1; }
      return out;
    }
    // The turns (takeTurn) of sessions that began before session `s`, removed: a session's turns are of no use once a
    // newer one is taken, as a timer of an older session scores nothing (gen3/README.md, scoreAt). A turn of a session
    // with no time (no UUIDv7), or of a newer session, stays.
    function dropOlderTurns(s) {
      const began = uuidMs(s);
      if (began === null) return;
      keys().forEach((k) => {
        if (k.indexOf(TURN) !== 0) return;
        const rest = k.slice(TURN.length);
        const other = fromKeyPart(rest.slice(0, rest.lastIndexOf('|')));
        const otherBegan = uuidMs(other);
        if (otherBegan === null || otherBegan >= began) return;
        try { storage.removeItem(k); } catch (e) { diag.storageErrors += 1; }
      });
    }
    // The tracker's keys in the shared storage, every one taken in one step: Object.keys reads a Web Storage object's
    // supported property names, which are the keys of its map taken at once ("get the keys", HTML Living Standard, Web
    // storage; [[OwnPropertyKeys]] of a legacy platform object, WebIDL), so a key there throughout the call is in the
    // result, whatever other tabs add, remove or reorder meanwhile, which key(i), one index a call, cannot promise
    // (CodeRabbit #321). Object.keys then looks each key up, so one removed meanwhile is left out: no transaction
    // across tabs, and how another tab's write reaches this one is the browser's, which the HTML standard leaves
    // unspecified between agent clusters (CodeRabbit #321). Every key the tracker writes starts with PREFIX, which no
    // property of Storage.prototype or of Object.prototype does, so each is an own property of the storage. A storage
    // given that keeps its keys elsewhere (a test's) gives none here, and is listed by key(i) alone. null when the call
    // failed.
    function keysAtOnce() {
      try {
        return Object.keys(storage).filter((k) => k.indexOf(PREFIX) === 0);
      } catch (e) { diag.storageErrors += 1; return null; }
    }
    function drop(key) {
      delete memory[key];
      try { if (storage) storage.removeItem(key); } catch (e) { diag.storageErrors += 1; }
    }
    // Whether the shared storage holds a value under this key. Under this tab's own key that is a row this tab wrote,
    // in full, or the value conceal() wrote there, which is no row (rowStored tells the two apart).
    function inStorage(key) {
      try { return storage.getItem(key) !== null; } catch (e) { diag.storageErrors += 1; return false; }
    }
    // The row the shared storage holds under this key, read whole from the storage, not this tab's memory; null for
    // none there, the value conceal() writes, or one that cannot be decoded (CodeRabbit #321).
    function storedRow(key) {
      let x;
      try { x = storage.getItem(key); } catch (e) { diag.storageErrors += 1; return null; }
      if (x === null) return null;
      try { x = JSON.parse(x); } catch (e) { diag.storageErrors += 1; return null; }
      return isRow(x) ? x : null;
    }
    // Whether the shared storage holds a row under this key (storedRow).
    function rowStored(key) { return storedRow(key) !== null; }
    // The value invalidate() writes (UNREADABLE or UNREADABLE_PUBLISHED) that the shared storage holds under this key;
    // null for anything else, undefined when the read failed (getItem threw).
    function concealmentAt(key) {
      let x;
      try { x = storage.getItem(key); } catch (e) { diag.storageErrors += 1; return undefined; }
      return x === UNREADABLE || x === UNREADABLE_PUBLISHED ? x : null;
    }
    // Whether the shared storage holds that value under this key; false when the read failed.
    function concealedAt(key) {
      const x = concealmentAt(key);
      return x !== null && x !== undefined;
    }
    // Whether the shared copy of a key this tab keeps in memory (its row, whose write failed) holds the value another
    // tab wrote there (invalidate, over a row of this tab, when its own key had no room): that value withholds the
    // session's visit from every reader, so this tab's reads take it over the row its memory holds (collect, view),
    // as a fresh reader does; with no such value there, the row in memory is read (CodeRabbit #321).
    // The value it found there, which is true as a test, or null (CodeRabbit #321).
    function markedElsewhere(key) {
      if (!(key in memory) || !storage || concealedHere.has(key)) return null;
      const x = concealmentAt(key);
      return x === undefined ? null : x;
    }
    // The room kept for a row that must be written when the storage is full: ROOM_SIZE characters under a key of its
    // own, which holds no row. Once a row is written, the room is written too while the storage has space for it
    // (keepRoom). A storage too full for a new session's row beside the older sessions' rows frees it, and the row is
    // written into the space it leaves (onEvent): the older rows go only once that row is written, so no row another
    // tab may be writing at that moment goes before the new session can be read, and none ever comes back from an older
    // copy (CodeRabbit #321). A session's own row that does not fit is written there as well (onEvent).
    function keepRoom() {
      try { if (storage.getItem(ROOM) === null) storage.setItem(ROOM, '0'.repeat(ROOM_SIZE)); } catch (e) {
        /* no space for it now, in a storage that is nearly full: not a failed write of a row, so not counted; a later
           write tries again */
      }
    }
    // true once the room was there and is freed
    function freeRoom() {
      try {
        if (storage.getItem(ROOM) === null) return false;
        storage.removeItem(ROOM);
        return true;
      } catch (e) { diag.storageErrors += 1; return false; }
    }
    // The session and the tab a row is of: those of its key. Each tab writes only its own key (onEvent), and the
    // session's own row, which no tab keeps in memory, so the row under a key and this tab's copy of it in memory are
    // always that one tab's row, the copy the newer (CodeRabbit #321).
    function idOf(k) {
      const parts = k.slice(PREFIX.length).split('|');
      return { sid: fromKeyPart(parts[0]), w: parts.slice(1).join('|') };   // the id as keyPart wrote it
    }
    function rowOf(k) {   // k: a key keys() gave, always a string
      if (k.indexOf(PREFIX) !== 0) return null;
      return Object.assign({ key: k, row: get(k) }, idOf(k));
    }
    // Every key of the shared storage, each once: the tracker's keys as Object.keys gives them in one step (keysAtOnce),
    // so that a row there throughout the read is never missed (CodeRabbit #321), and every key key(i) gives, one at a
    // time; null when either failed. The order key(i) gives the keys in can change whenever a key is added or removed
    // (Web Storage), so a listing by key(i) alone can miss a key and meet another twice, the same way in two listings in
    // a row, or meet a key added during it in place of the one it missed: the read counts as whole only when the storage
    // then holds the keys listed and no other (stillThere), whatever the order (CodeRabbit #321).
    function listing() {
      if (!storage) return [];
      const atOnce = keysAtOnce();
      if (atOnce === null) return null;
      try {
        const out = new Set(atOnce);
        for (let i = 0, n = storage.length; i < n; i += 1) {
          const k = storage.key(i);
          if (typeof k === 'string') out.add(k);   // null: an index another tab's removal put past the end
        }
        return Array.from(out);
      } catch (e) { diag.storageErrors += 1; return null; }
    }
    // Whether the storage holds every key listed and no other: each is still there, and `length`, read before they are
    // looked up and again after, is the number listed. A key added or removed during the read makes them differ, and so
    // does a key there all along that a listing by key(i) missed: a read without it is not taken as whole. A row of the
    // tracker there throughout the read is in the listing anyway (keysAtOnce); should other tabs remove a key before each
    // read of `length` and put it back before it is looked up, `length` says fewer keys than were listed, and the read is
    // not taken as whole either (CodeRabbit #321).
    function stillThere(listedKeys) {
      if (!storage) return true;
      try {
        const n = storage.length;
        return n === listedKeys.length && listedKeys.every((k) => storage.getItem(k) !== null) && storage.length === n;
      } catch (e) { diag.storageErrors += 1; return false; }
    }
    // The tracker's rows as one read gives them, each key listed read once: [{ key, sid, w, row }]. null when the read
    // may not hold every row: the listing missed a key (listing), the storage gained or lost a key during the read
    // (stillThere: another tab moved the visit to a new session, say, and the rows read could hold part of the old
    // session without the rest, its contact left out, or miss the new session's row), or a row listed could not be read
    // or decoded, or was gone by then: a visit made without it could lack its contact (CodeRabbit #321). A tab removes
    // another's rows only once its own row of a newer session is stored in full (onEvent), so in a whole read the session
    // chosen has every row it had stored. The listing holds every row of the tracker there throughout the read
    // (keysAtOnce); the session chosen is read from the rows its own row names as well, each by its key, and its contacts
    // from their own rows (view), for a storage listed by key(i) alone. The value invalidate() writes (UNREADABLE) is
    // no row, and no reason to leave every session unread: its session is kept in `concealed`, a read of that session
    // gives no visit (view), and a read of another session goes on: a new session whose first event was a contact that
    // could not be written leaves the older session readable, as no row of the new one is stored (CodeRabbit #321).
    // The value written over a stored row (UNREADABLE_PUBLISHED) keeps its session in `published` as well (sessionOf).
    function collect() {
      const all = listing();
      if (all === null) return null;
      const own = Object.keys(memory);
      const rows = [];
      const concealed = new Set();
      const published = new Set();
      for (const k of own.concat(all.filter((x) => !(x in memory)))) {
        if (k.indexOf(PREFIX) !== 0) continue;
        const elsewhere = markedElsewhere(k);
        const got = elsewhere ? { row: null, concealed: true, published: elsewhere === UNREADABLE_PUBLISHED } : read(k);
        if (got !== null && got.concealed) {
          concealed.add(idOf(k).sid);
          if (got.published) published.add(idOf(k).sid);
          continue;
        }
        if (got === null || !isRow(got.row)) return null;
        rows.push(Object.assign({ key: k, row: got.row }, idOf(k)));
      }
      if (!stillThere(all)) return null;
      rows.concealed = concealed;
      rows.published = published;
      return rows;
    }
    // a whole read (collect), made up to three times; null when none was
    function readRows() {
      for (let i = 0; i < 3; i += 1) {
        const rows = collect();
        if (rows !== null) return rows;
      }
      return null;
    }
    // Which of two sessions is the newer. posthog-js makes each session id a UUIDv7 as the session starts (every visit
    // of 1-9 Dec had one), so the ids order the sessions by their start, whatever the time of an event stamped with
    // one: a tab whose posthog-js has not seen a new session yet can capture an event of the old one after the new
    // one's last row. Ids that are not UUIDv7 order nothing, in the events a tab keeps (onEvent) as in the session a
    // read chooses (sessionOf), which then takes the one posthog-js names: no event of a session is left out for a row
    // of a session whose id is not a UUIDv7, whatever the time of its events, nor the other way round, and neither
    // retires the other's rows. A read of a tab whose posthog-js names a UUIDv7 session takes it beside such a row, so
    // its contact must be kept there too (CodeRabbit #321).
    const isUuid7 = (x) => typeof x === 'string' && uuidMs(x.toLowerCase()) !== null;
    // the id a session is kept under: a UUIDv7 in small letters, any other id as given (sameSession)
    const sessionKey = (x) => (isUuid7(x) ? x.toLowerCase() : x);
    // is session a newer than session b? Only between UUIDv7 ids
    const newerSession = (a, b) => isUuid7(a) && isUuid7(b) && a.toLowerCase() > b.toLowerCase();
    // the latest uuid a tab's row holds (its start, its codes, its first-event fields); '' for none, and for what is no
    // row (isRow), whose parts are not read. Its one caller, a read's choice of session (sessionOf), gives it the rows of
    // a whole read (collect), which are rows; onEvent, which meets every stored value under the prefix, rows or not,
    // orders sessions by their ids alone (newerSession). UUIDv7 strings sort by time, as the rest of the tracker
    // compares them
    function latestUuid(row) {
      if (!isRow(row)) return '';
      let last = typeof row.start === 'string' ? row.start : '';
      row.ev.forEach((e) => { if (e[0] > last) last = e[0]; });
      Object.keys(row.first).forEach((p) => { if (row.first[p][0] > last) last = row.first[p][0]; });
      return last;
    }
    // the uuids a row holds as codes: its codes, and the latest code its tab left out (lost); [] for what is no row
    // (isRow). Not its start nor its first-event fields, which hold the start's uuid: a uuid a read took as a start
    // alone is no code it took, and a start or fields changed since are told apart by comparing them (view, sameFirst)
    function codesOf(row) {
      if (!isRow(row)) return [];
      return [row.lost].filter((u) => typeof u === 'string').concat(row.ev.map((e) => e[0]));
    }
    // two rows' first-event fields alike: the same fields, each the same [uuid, value], in whatever order they were
    // written (rows, isRow)
    function sameFirst(a, b) {
      const ka = Object.keys(a).sort();
      const kb = Object.keys(b).sort();
      return ka.length === kb.length
        && ka.every((p, i) => p === kb[i] && JSON.stringify(a[p]) === JSON.stringify(b[p]));
    }

    // true once the shared storage holds the value under the key
    function setRow(key, text) {
      try { storage.setItem(key, text); return true; } catch (e) { diag.storageErrors += 1; return false; }
    }
    // A value under a tab's key that is no row (UNREADABLE), when a contact of its session could not be written: a read
    // of the session that meets it gives no visit (view), so no tab reads the tab's older row there, without the
    // contact. Only this tab writes its own key, and a tab never writes its row over the value another tab wrote under
    // its key (onEvent), so no other tab's write brings that row back, whatever copy of the session's own row it writes;
    // and the value is shorter than any row, so the write over a stored row always fits, the storage full or not. With
    // no row stored the write needs space of its own (invalidate) (CodeRabbit #321). The tab's row, with the contact,
    // takes its place once written (onEvent). true once the storage holds the value.
    // Over a row stored in full, or over the value given a stored row before, the value is UNREADABLE_PUBLISHED: the
    // row's session was published, which the value keeps when the row goes (CodeRabbit #321).
    function conceal(key) {
      const value = rowStored(key) || concealmentAt(key) === UNREADABLE_PUBLISHED ? UNREADABLE_PUBLISHED : UNREADABLE;
      if (!setRow(key, value)) return false;
      concealedHere.add(key);
      return true;
    }
    // Session `s` marked as published (PUB), once a row of this tab's of it is stored in full (onEvent): in the space
    // the storage has, else in the room kept (keepRoom). true once the mark is there; a mark that cannot be written is
    // tried again in the space the older sessions' rows leave, and at the next row stored.
    function markPublished(s) {
      const k = pubKey(s);
      return inStorage(k) || setRow(k, BORN_ROW) || (freeRoom() && setRow(k, BORN_ROW));
    }
    // A contact this tab could not write in its own row (publishContact): the tab's key is given the value that is no
    // row (conceal), in the space the storage has, else in the room kept (keepRoom); then the session's own row goes.
    // A read that meets the value gives no visit, whatever copy of the session's own row another tab read before and
    // writes after, also when this tab has no row stored yet, its first event the contact (CodeRabbit #321). With no
    // space for it, the session's own row is given the value first, in place, which it always fits over a stored row,
    // so the session's own row is never gone without the value for a tab to write a new one (no tab writes it over the
    // value, storeSessionRow); then the tab's key takes the value in the space that leaves, else another tab's stored
    // row of the session does (`rows`, those of this event's read), which it always fits, and which that tab never
    // writes its row over (onEvent). Once a tab's key holds it, the session's own row goes; else that row keeps the
    // value, written once more at the end, over a copy another tab wrote meanwhile; in a storage where no write can be
    // made at all, the row goes, as it can (CodeRabbit #321). On facc9bf the row was removed first: a write that took
    // its space before the value, then a tab's new copy of the row, left the session readable without the contact
    // (CodeRabbit #321).
    // Web Storage has no step that reads one key and writes another as one, across tabs, and so two windows stay
    // open, each between a look and a write of one tab: between its look at its own key for the value another tab
    // wrote there (onEvent, concealedAt) and the write of its row over that key, another tab can write the value,
    // which the row then covers; and between a read of the session's own row and the write of a copy of it
    // (storeSessionRow), another tab can remove the row or give it the value, which the copy then covers, unless a
    // tab's key holds the value too. A read then takes the session without the contact that value or that removal
    // stood for. Closing them takes a lock across tabs: the Web Locks API, whose lock is granted to a callback later,
    // while onEvent runs as posthog-js's before_send, which returns the event at once. An owner's decision
    // (gen3/README.md) (CodeRabbit #321).
    // With `own` false the tab's own key is not written: its value could not be read, or is no row (aside, and the
    // oldest event waiting given up, onEvent), and the value written over it would take the place of the start and
    // codes it may hold. The session's own row takes the
    // value in place, else another tab's stored row does, as above, and with neither the session's own row goes: the
    // tab's key keeps what it holds, a row stored beside no row of the session's own, which gives no visit
    // (storeSessionRow) (CodeRabbit #321).
    function invalidate(s, key, rows, own = true) {
      const headKey = keyOf(s, SESSION_TAB);
      invalidatedHere.add(s);
      // the session's claim (CLAIM) goes last, as it can, whatever the rest could write: no tab finishes an unfinished
      // first own row of the session after this, and the space it leaves is no value's above (CodeRabbit #321)
      if (!own || (!conceal(key) && !(freeRoom() && conceal(key)))) {
        setRow(headKey, UNREADABLE);
        const held = (own && conceal(key)) || rows.some((r) => r.sid === s && !isOwn(r.w) && r.key !== key
          && !(r.key in memory) && isRow(r.row) && conceal(r.key));   // a tab's key holds the value
        if (!held && setRow(headKey, UNREADABLE)) {
          namedHere.delete(s);   // the session's own row holds the value: no read of the session gives a visit
          drop(claimKey(s));
          return;
        }
      }
      // a tab's key holds the value, or no write at all could be made (a storage whose every write fails): the
      // session's own row goes, as it can
      drop(headKey);
      namedHere.delete(s);   // its own row gone by this tab's hand: the contact is in this tab's row (view)
      drop(claimKey(s));
    }
    // The session's own row (SESSION_TAB), under a key any tab can name and none keeps in memory: the tabs that have a
    // row of the session. A tab names itself there before its own row is stored (onEvent), so that a read finds every
    // stored row of the session by its key, whatever its listing of the keys missed (view) (CodeRabbit #321). It names
    // as well every stored row of the session its listing met that the row does not name: a name another tab's write
    // left out (two tabs wrote the row at once) is put back at the next event of any tab, the one left out closed or
    // not (CodeRabbit #321). When the row cannot be written, even in the room kept (keepRoom), it stays as it was and
    // the tab's row stays in its memory, so the tabs it names are read as before (CodeRabbit #321); a contact does not
    // depend on it (publishContact). While the session has a row stored and none of its own (it was removed when a
    // contact could not be written), no tab writes it again, this tab's own stored row counting as well, whatever copy
    // of it its memory holds, a newer one with the contact the shared storage lacks: a read of such a session gives no
    // visit (CodeRabbit #321). Nor does any tab write it over the value invalidate() gave it in place, which stands for
    // a contact written nowhere else (CodeRabbit #321). Nor does a tab it once named (namedHere) write it again once it
    // is gone, with only this tab's memory left of the session: another tab removed it when a contact could not be
    // written (invalidate), and a row written again would give a visit from that memory, without the contact
    // (CodeRabbit #321). true once the row names the tab, its row then to be stored; false when the tab's row is to
    // stay in its memory.
    function storeSessionRow(s, w, rows) {
      const headKey = keyOf(s, SESSION_TAB);
      const got = read(headKey);
      // Nothing there but a session's own row is written over: the value invalidate() writes, or a read that failed
      // (getItem threw), where what is there is not known, the value a contact left among what it can be; the tab is
      // named at a later event (CodeRabbit #321). Nor any other value that is no session's own row: a row an older
      // tracker wrote with codes in it, a contact among them, which a first row written over it, its codes empty, would
      // take the place of; such a value gives no visit (view), and none is given anew. On 4f6c718 it was written over as
      // if no row were there (CodeRabbit #321)
      if (got !== null && !isSessionRow(got.row)) return false;
      const stored = rows.filter((r) => r.sid === s && !isOwn(r.w) && !(r.key in memory)).map((r) => r.w);
      if (got === null && (namedHere.has(s) || stored.length > 0 || inStorage(keyOf(s, w)))) return false;
      // No own row of the session, but its mark (BORN): the row was written once and is gone since, removed when a
      // contact could not be written (invalidate), and it is not written anew, however soon after the session began; nor
      // while the mark cannot be read. The tab's rows stay in its memory, and its reads give no visit (view). The tab
      // that wrote the mark may yet be about to write the row (below): this tab names itself at a later event, once the
      // row is there. On 3ad367a a tab whose first event came within 5 s wrote a first row anew, and a fresh reader took
      // the visit from it, without the contact (CodeRabbit #321). Save the mark this tab left of its own first row
      // (unfinished): no other tab's row of the session is stored (above), and the tab writes that row now (CodeRabbit
      // #321), while the session's claim still holds its token: a contact's removal of the row removes the claim too
      // (CLAIM), and the tab writes no row then (CodeRabbit #321).
      if (got === null && !(unfinished.has(s) && claimedHere(s)) && read(bornKey(s)) !== null) return false;
      // No row of the session stored at all, never marked, and none ever named this tab: the session's first own row,
      // which only a tab whose first event of the session came as it began writes (fresh); a tab whose first event came
      // later writes none, its rows kept in its memory, and reads no visit of it (view): the session's earlier rows may
      // never have been stored, by a tab whose every write failed, and a contact could be among them (FRESH_MS)
      // (CodeRabbit #321). The first event is the earliest this tab has seen (firstSeen), whatever order the events
      // came in: an earlier one that comes later makes the tab fresh, and the checks above are made again at each
      // event. On 4f6c718 the first late event gave the session up for good, and the session's first event, delivered
      // after it, gave no visit (CodeRabbit #321).
      if (got === null && !fresh(s)) return false;
      const was = got !== null ? got.row : null;
      // written anew since it named this tab, without it (replaced): the session is given up, never named in again
      if (abandoned.has(s) || (was !== null && replaced(s, was))) { abandoned.add(s); return false; }
      const head = was || { start: null, first: {}, ev: [], tabs: [] };
      const add = [w].concat(stored).filter((x, i, all) => head.tabs.indexOf(x) < 0 && all.indexOf(x) === i);
      // the row's mark: the one it has, kept, or a new one for a first row (replaced)
      const gen = was !== null ? was.gen : randomId();
      const named = () => {
        namedHere.add(s);
        namedGen.set(s, gen);
        if (!namedAs.has(s)) namedAs.set(s, new Set());
        namedAs.get(s).add(w);
      };
      if (was !== null && add.length === 0) { named(); return true; }
      const text = JSON.stringify({ start: null, first: {}, ev: head.ev, tabs: head.tabs.concat(add), gen });
      // a first row: its claim first (CLAIM), then its mark (BORN), then the row, so the row is never there without
      // them, and a first publication left unfinished always has the claim its tab checks to finish it (claimedHere):
      // written after the mark, a claim that could not be written, beside a mark that could not be removed, left a
      // mark no tab finished, and the session was never published (CodeRabbit #321). A claim that cannot be written
      // leaves nothing; a mark that cannot be written takes the claim away again, as it can; either way the tab tries
      // again at a later event. A tab finishing its unfinished first row writes no claim anew: its own was checked
      // above, and one a contact's removal has taken away since stays away (CodeRabbit #321). When the row then cannot
      // be written, the mark and the claim stay, and the tab finishes the row at a later event, while the claim still
      // holds its token (unfinished, checked above); no other tab writes that row meanwhile, the mark standing. The
      // mark is never taken away here: a contact's removal (invalidate) takes the claim and the row and leaves the
      // mark, the one sign left that the row may not be written anew, and a removal of the mark around it, whatever
      // was looked at first, let a fresh tab publish the session without the contact; a mark put back could not be
      // written where writes failed. Kept, the session gives no visit until this tab finishes its row, and none at
      // all once the claim is gone: a visit lost, never one scored past a contact (CodeRabbit #321, rounds 42 and 43).
      // Unless the session's own row is there by then: another tab that started the session at the same time wrote
      // it after this tab's look, and the mark is that row's too (CodeRabbit #321).
      const mark = bornKey(s);
      if (was === null && !unfinished.has(s) && !writeClaim(s)) return false;
      if (was === null && !(setRow(mark, BORN_ROW) || (freeRoom() && setRow(mark, BORN_ROW)))) {
        if (!unfinished.has(s)) drop(claimKey(s));
        return false;
      }
      const written = setRow(headKey, text) || (freeRoom() && setRow(headKey, text));
      if (written) { named(); unfinished.delete(s); } else if (got === null) {
        const now = read(headKey);
        if (now === null || now.failed) unfinished.add(s);   // the mark and the claim kept: this tab's to finish
        else unfinished.delete(s);   // another tab's row of the session, or a contact's value: the mark is theirs
      }
      return written;
    }
    // The claim of session `s`'s first own row, this tab's token in it (CLAIM): true once the storage holds it.
    function writeClaim(s) {
      if (!claims.has(s)) claims.set(s, randomId());
      const text = JSON.stringify({ start: null, first: {}, ev: [], claim: claims.get(s) });
      return setRow(claimKey(s), text) || (freeRoom() && setRow(claimKey(s), text));
    }
    // Whether the claim of session `s`'s first own row still holds this tab's token (CLAIM); false when it is gone,
    // another tab's, or cannot be read.
    function claimedHere(s) {
      const got = read(claimKey(s));
      return got !== null && isRow(got.row) && claims.has(s) && got.row.claim === claims.get(s);
    }
    // A contact's own row, one per contact code (gen3_bc|<session>|!D, !U, !H, !O): the earliest contact of that code
    // any tab kept at or after a start it knew, its own businessclass event among them, so a contact of the visit
    // whatever start a read finds (`sure`), and the first of its code: eligibleAt(t) finds the contact a tab made at
    // 5 s when another tab's contact of the code comes at 20 s, also when the first tab's own row is only in its memory
    // (CodeRabbit #321). Two tabs that each read a code's row before the other writes it can leave there the later of
    // their two contacts: a contact of the visit all the same, which ends its eligibility (snapshotAt), though
    // eligibleAt(t) then places the first contact of the code later, unless the earlier tab's own row holds it; Web
    // Storage has no lock across tabs. A contact made before every start its tab knew (on another host) goes in that
    // tab's early row (gen3_bc|<session>|!early:<window>), with the tab's other such contacts of any code, each once, in
    // uuid order (its latest EARLY_MAX): a contact there ends the visit's eligibility only when a read finds it at or
    // after the start, which the latest does whenever any does, and eligibleAt(t) finds the first one at or after the
    // start the read finds, a contact at 5 s before one at 20 s, whatever start the tab knew (CodeRabbit #321). The
    // latest contact the row leaves out stays there as `lost`: a read that finds it at or after the start gives no
    // visit, as the ones left out may hold the visit's first contact, which eligibleAt(t) would then miss (view)
    // (CodeRabbit #321). Such a
    // contact never goes in its code's row, so that row holds a contact of the visit, whichever tab writes last
    // (CodeRabbit #321). Only its tab writes an early row, so no other tab's contact can take the place of one there
    // either, whatever the order the tabs write in (CodeRabbit #321). A tab writes
    // its contact before it names itself or stores its row (onEvent), and only a contact it has just captured, so no
    // later write puts an older copy back over it; and no tab writes another tab's contact. A read takes the code rows
    // by their keys, and the early rows of the tabs it knows by theirs, after every tab's row (view): a contact is read
    // whatever the session's own row names and whatever the listing met, also when another tab wrote an older copy of
    // the session's own row over the one that named this tab, or when the tab's own row was never stored (CodeRabbit
    // #321). It does not take the room kept for a new session's row (keepRoom): a contact row that cannot be written
    // leaves the session with no visit (onEvent), which a contact ends anyway, and the room for the next session; nor
    // does a row whose read failed (getItem threw), which a row written from this contact alone would replace, an
    // earlier contact there with a later one (CodeRabbit #321). true once the row holds this contact, or for a code's
    // row an earlier one; for an early row, once it holds this contact among its latest EARLY_MAX, or as the latest it
    // left out.
    function publishContact(s, w, e, sure) {
      const [key, code] = sure ? [contactKey(s, e[1]), e[1]] : [earlyKey(s, w), null];
      const got = read(key);
      // a read that failed, or a value there that is no row of its kind: not written over, as a row of this contact
      // alone would take the place of what it holds (CodeRabbit #321)
      if (got !== null && (got.failed || !isContactRow(got.row, code))) return false;
      const row = got !== null ? got.row : null;
      const held = row !== null ? row.ev : [];
      if (sure ? held.length > 0 && held[0][0] <= e[0] : held.some((x) => x[0] === e[0])) return true;
      if (sure) return setRow(key, JSON.stringify({ start: null, first: {}, ev: [e] }));
      const all = held.concat([e]).sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
      const early = { start: null, first: {}, ev: all.slice(-EARLY_MAX) };
      // the latest contact left out, now or before
      const lost = all.slice(0, -EARLY_MAX).map((x) => x[0]).concat(row !== null && row.lost !== undefined ? [row.lost] : [])
        .reduce((a, b) => (a === null || b > a ? b : a), null);
      if (lost !== null) early.lost = lost;
      return setRow(key, JSON.stringify(early));
    }
    // The rows of older sessions go, each session's own row first, by its key, then its contact rows, by theirs (the
    // early rows of the tabs that row named, read before it goes, and those the listing gave), then every row the
    // listing gave: a read looks at a session's own row after its tabs' rows and its contact rows (view), so a read that
    // met any of them gone meets that row gone too, and gives no visit, never one without a row or a contact it had
    // (CodeRabbit #321). The session's marks (PUB, its first own row's claim, then BORN) go last, with the rest of it.
    function retire(older) {
      const sids = Array.from(new Set(older.map((k) => idOf(k).sid)));
      const named = [].concat(...sids.map((x) => {
        const head = get(keyOf(x, SESSION_TAB));
        return isSessionRow(head) ? head.tabs.map((w) => earlyKey(x, w)) : [];
      }));
      sids.forEach((x) => drop(keyOf(x, SESSION_TAB)));
      sids.forEach((x) => contactRows(x).forEach(([key]) => drop(key)));
      named.concat(older.filter((k) => isEarly(idOf(k).w))).forEach(drop);
      older.filter((k) => idOf(k).w !== BORN && idOf(k).w !== PUB && idOf(k).w !== CLAIM).forEach(drop);
      sids.forEach((x) => { drop(pubKey(x)); drop(claimKey(x)); drop(bornKey(x)); });
    }

    // The parts of an event the tracker keeps (record): its session, its tab's writer id, its uuid, its code, and, on a
    // businessclass host, the first-event fields it was captured with. An event whose tab's row cannot be read (the
    // storage's getItem threw for it: whether a row is there is not known) waits in `pending`: a row made from it alone
    // would be written over the one stored, its start and codes, as if there were none (CodeRabbit #321). The events
    // waiting are tried again, oldest first, at this tab's next event, before it, and at a score's read (snapshotAt),
    // before it begins, so a timer that fires with no event since scores them too (CodeRabbit #321); each is recorded
    // once its row reads, as it would have been then: a row is the same whatever order its events come in (its start
    // the earliest, its codes in uuid order). Until then this tab's reads of their session give no visit (view), and a
    // contact among them is written in its own row as it comes (aside). Past PENDING_MAX waiting, the oldest is given
    // up, and its session gives no visit (invalidate): its tab's row would lack it (CodeRabbit #321). Its tab's key,
    // whose row could not be read at this event, is not written over: the start and codes stored there stay, as when a
    // contact set aside cannot be written (CodeRabbit #321).
    const pending = [];
    const PENDING_MAX = 1000;
    // The events waiting tried again (retryPending), each once, so a call is bounded by PENDING_MAX: the oldest of each
    // key first, in order within the key; one whose row still cannot be read keeps its key's later ones waiting, never
    // another key's (CodeRabbit #321). The keys still waiting are given back.
    function retryPending() {
      const blocked = new Set();
      for (let i = 0; i < pending.length;) {
        const k = keyOf(pending[i].s, pending[i].w);
        if (!blocked.has(k) && record(pending[i])) { pending.splice(i, 1); continue; }
        blocked.add(k);
        i += 1;
      }
      return blocked;
    }
    function onEvent(ev) {
      if (!ev || !ev.event || String(ev.event).indexOf('gen3_') === 0) return ev;   // the export leaves gen3_* out
      const props = ev.properties || {};
      const s = sessionKey(props.$session_id);   // one session whatever the case of its UUIDv7 id (sameSession)
      if (!s) return ev;
      diag.events += 1;
      const u = typeof ev.uuid === 'string' ? ev.uuid.toLowerCase() : '';
      if (uuidMs(u) === null) { diag.notUuidV7 += 1; return ev; }   // the export drops these too
      let chain = props.$elements_chain;
      if (ev.event === '$autocapture' && typeof chain !== 'string') {
        chain = elementsChainFromElements(props.$elements);
        diag.chainFallbacks += 1;
      }
      const site = asText(props.$host).indexOf(SITE_HOST_MARK) >= 0;
      const first = {};
      if (site) FIRST_EVENT_PROPS.forEach((p) => { first[p] = props[p]; });
      // one key per tab: its window id, which posthog-js gives every event, else this tracker's own (ownWriter); and
      // this tracker's own too for a window id that names a session's own row ('!', isOwn): "!session" given by hand
      // put the tab's row in the session's own row's place, which no read then took for one (CodeRabbit #321, round 51)
      const given = props.$window_id ? String(props.$window_id) : '';
      const w = given && !isOwn(given) ? given : ownWriter;
      const x = { s, w, u, code: encodeEvent(ev.event, props, chain || ''), site, first };
      if (!firstSeen.has(s) || u < firstSeen.get(s)) firstSeen.set(s, u);   // FRESH_MS
      // the events waiting tried again (retryPending). This event waits behind its key's, its contact written aside at
      // once, as record() writes one whose row cannot be read
      const blocked = retryPending();
      if (blocked.has(keyOf(s, w))) {
        aside(x, keys().map(rowOf).filter((r) => r !== null));
        pending.push(x);
      } else if (!record(x)) pending.push(x);
      if (pending.length > PENDING_MAX) {
        const gone = pending.shift();
        if (!abandoned.has(gone.s)) {
          abandoned.add(gone.s);
          invalidate(gone.s, keyOf(gone.s, gone.w), keys().map(rowOf).filter((r) => r !== null), false);
        }
      }
      return ev;
    }

    // One event recorded in its tab's row (onEvent): false when it is to wait, its tab's row not read (getItem threw),
    // its contact written aside (CodeRabbit #321).
    function record(x) {
      const { s, w, u, code } = x;
      // An event of a session another tab has already moved the visit on from is left out, even one of this tab's own
      // session: that tab removed the session's rows, and storing the event would bring them back, for a tab whose
      // posthog-js still names that session to read and score (CodeRabbit #321). A newer session's rows stay
      // (newerSession); the older sessions' rows go once this session has a row stored (below), only between UUIDv7
      // ids. A session's own row and its contact rows move no visit on: they are written before its tabs' rows (below),
      // and a tab's row can fail to be written after them, so a newer session is one with a tab's row stored, a row,
      // not the value invalidate() writes when a contact cannot be written (CodeRabbit #321). Between ids that are not
      // both UUIDv7 no session is the newer (newerSession), as in the session a read chooses (sessionOf): a row of a
      // session whose id is not a UUIDv7 with a later event leaves out no contact of the UUIDv7 session posthog-js
      // names, which a read in its tabs takes (CodeRabbit #321).
      // one key per tab: each tab writes only its own, so tabs never overwrite each other
      const key = keyOf(s, w);
      const rows = keys().map(rowOf).filter((r) => r !== null);
      const older = [];
      let newer = false;
      // A newer session's tab row leaves the event out only once the shared storage holds it: a row in this tab's
      // memory alone (its write failed) is one no other tab reads, and a fresh tab reads this session still, which
      // must then hold the event, a contact above all; this tab, which reads its memory first, reads the newer one
      // (sessionOf) (CodeRabbit #321). With no shared storage there is no other tab, and its memory decides.
      rows.forEach((r) => {
        if (r.sid === s) return;
        if (newerSession(r.sid, s)) {
          if (!isOwn(r.w) && isRow(r.row) && (!storage || !(r.key in memory) || rowStored(r.key))) newer = true;
        } else if (isUuid7(r.sid) && isUuid7(s)) older.push(r.key);
      });
      if (newer) return true;
      sid = s;
      // the tab's row as stored, or none; a read that failed, or a value there that is no row (not the one another tab
      // wrote in its place, invalidate, below), leaves the event waiting, its contact written aside: a row made from it
      // would be written over what that value held, the tab's start and codes among what it can be (CodeRabbit #321)
      const got = read(key);
      if (got !== null && (got.failed || (!got.concealed && !isRow(got.row)))) { aside(x, rows); return false; }
      const tab = got !== null && isRow(got.row) ? got.row : { start: null, first: {}, ev: [] };
      if (x.site && (tab.start === null || u < tab.start)) {
        // this tab's first businessclass event, and its fields: the visit's, if no tab has an earlier one (view()). Of
        // its URL only the entry fields are kept, as values (keptEntry).
        tab.start = u;
        tab.first = {};
        FIRST_EVENT_PROPS.forEach((p) => {
          const v = x.first[p];
          if (v === null || v === undefined) return;
          if (p === '$current_url') tab.first.entry = [u, keptEntry(asText(v))];
          else tab.first[p] = [u, v];
        });
      }
      // an event seen twice (before_send and eventCaptured both wired) is kept once; keptCodes bounds what a tab stores,
      // counted from the visit's start as far as the storage knows it: the earliest start any tab of the session has
      // stored, this one's included, since a tab with no businessclass event of its own can hold codes of the visit.
      // Stored: a start another row holds in this tab's memory alone (its write failed) is none a fresh reader sees,
      // and a row cut to 200 codes from it lost the code of the start that reader finds, the visit read with none;
      // cut from the starts the storage holds, the codes before them are kept, or the latest left out is in `lost`,
      // which a read from the earlier start then refuses (CodeRabbit #321). A row of this tab's memory whose earlier
      // version is stored counts with that version's start, the one a fresh reader sees: none, or a later one, when the
      // start came with a write that failed
      let contact = null;
      let sure = false;
      // ... and a uuid this tab holds already with another code gives the code kept of the two (keptCode), as a read
      // of the rows does: a contact delivered after a code of its uuid replaces it, and is published as a contact; one
      // that loses, and the same code again, change nothing. Before, the second delivery was skipped whole, its contact
      // never published, and the visit read as eligible (CodeRabbit #321, round 47)
      const prior = code ? tab.ev.find((e) => e[0] === u) : undefined;
      if (code && (prior === undefined || keptCode(prior[1], code) !== prior[1])) {
        let start = tab.start;
        rows.forEach((r) => {
          if (r.sid !== s || r.key === key || !isRow(r.row)) return;
          const seen = storage && r.key in memory ? storedRow(r.key) : r.row;
          if (seen !== null && typeof seen.start === 'string' && (start === null || seen.start < start)) {
            start = seen.start;
          }
        });
        // a contact at or after a start the tab knows (this event's own, on a businessclass host) is the visit's
        if (OUTCOME_CODES.indexOf(code) >= 0) { contact = [u, code]; sure = start !== null && start <= u; }
        const all = (prior === undefined ? tab.ev : tab.ev.filter((e) => e[0] !== u)).concat([[u, code]]);
        const kept = keptCodes(all, start);
        // A code left out from before the start as far as it is known, the latest one kept in `lost`: should a start
        // stored later turn out to be earlier than it, the visit has lost one of its first codes, and view() gives no
        // visit to score (CodeRabbit #321). Events reach the tracker as they are captured (before_send, eventCaptured),
        // so a start that comes after a thousand later codes is no case a browser makes.
        if (kept.length < all.length) {
          const left = new Set(kept.map((e) => e[0]));
          all.forEach((e) => {
            if (!left.has(e[0]) && (start === null || e[0] < start) && (typeof tab.lost !== 'string' || e[0] > tab.lost)) {
              tab.lost = e[0];
            }
          });
        }
        tab.ev = kept;
      }
      // A contact just captured is written in its own row first (publishContact). The tab's row is stored only once the
      // session's own row names this tab (storeSessionRow): until then it stays in memory, where this tab reads it, so
      // a new session moves no visit on, and no row is stored that a read of the session would not find by its key
      // (CodeRabbit #321). When the contact's row cannot be written, the session's own row is removed, and the tab's
      // row, with the contact, stored all the same: the session, with a row stored and none of its own, gives no visit,
      // which a contact ends anyway (CodeRabbit #321). Another tab can write the session's own row back from a copy it
      // read before, so before that the tab's own key is given a value that is no row (invalidate): no read takes the
      // tab's older row, without the contact, nor the visit without the tab, whatever the session's own row says
      // (CodeRabbit #321). With no space for that value under a tab's key, the session's own row keeps the value in its
      // place instead of going (invalidate) (CodeRabbit #321). A tab whose key holds that value, written by another tab
      // (conceal), leaves it there and keeps its row in its memory: the value stands for a contact of the session that
      // is nowhere else, and the session gives no visit while it is there (CodeRabbit #321). A contact before every start
      // the tab knew whose early row cannot be written is in the tab's row as well: that row, named and stored, is
      // written as for any event, and the session given no visit only when it is not stored (below) (CodeRabbit #321).
      // A look at the tab's key that fails holds the row in memory too: whether another tab's value is there is not
      // known, and a write that went through would go over it, the contact it stands for lost; the row is written once
      // a look finds no such value (concealmentAt) (CodeRabbit #321).
      let named = true;
      const written = !storage || contact === null || publishContact(s, w, contact, sure);
      if (!written && sure) invalidate(s, key, rows);
      else if (storage) named = storeSessionRow(s, w, rows);
      if (storage && !concealedHere.has(key) && concealmentAt(key) !== null) named = false;
      // The older sessions' rows go, in every tab, once the shared storage holds this tab's row of this session in
      // full, never before: until then every tab reads the older session whole, and one still on it goes on with its
      // rows, not from nothing (CodeRabbit #321). With no shared storage at all, there is no other tab. In a storage
      // too full for this row beside them: when this tab's row of this session is stored already (written in full, it
      // has grown since: a row, not the value invalidate() wrote, rowStored) (CodeRabbit #321), this session is the one
      // every tab reads and the older ones no tab reads again, so their rows go and the row is written again into the
      // space they leave; when it is not, the room kept for this (keepRoom) is freed and the row written again, and the
      // older rows go only if it is written then. Until it fits, the row stays in memory, where this tab reads it, and
      // the older rows stay as they are: none goes while its session can still be read, and none is ever put back from
      // a copy, which could be older than its tab's last write (CodeRabbit #321). Each tab writes only its own key, the
      // session's own row and its contact rows (above). Each older session's own row goes first (retire).
      let stored = named ? put(key, tab) : hold(key, tab);
      if (!stored && named && storage && older.length > 0) {
        if (rowStored(key)) { retire(older); stored = put(key, tab); }
        else if (freeRoom()) stored = put(key, tab);
      }
      // the session published, by its mark (PUB), before the older sessions' rows go; written in the space they leave
      // when it does not fit now (CodeRabbit #321)
      const marked = stored && !!storage && markPublished(s);
      // A contact before every start the tab knew, whose early row could not be written: the tab's row, named and stored
      // in full, holds it, for a read to place against the start it finds, before it or, once a still earlier start is
      // stored, after it; with that row not stored either, no read finds the contact, and the session gives no visit
      // (invalidate) (CodeRabbit #321)
      if (!written && !sure && !stored) invalidate(s, key, rows);
      if (stored || !storage) retire(older);
      if (stored && storage && !marked) markPublished(s);
      if (stored) keepRoom();
      return true;
    }
    // The contact of an event that waits (record), written in its own row as record() writes one: in its code's row
    // when it comes at or after the earliest start the read knows (this event's own on a businessclass host, or another
    // tab's stored one), else in the tab's early row; one that cannot be written gives the session no visit
    // (invalidate), as the tab's row cannot hold it yet (CodeRabbit #321), without a write over the tab's own key,
    // whose value could not be read or is no row: the start and codes stored there stay, for the events waiting to be
    // recorded once it reads again (CodeRabbit #321).
    function aside(x, rows) {
      if (!storage || OUTCOME_CODES.indexOf(x.code) < 0) return;
      const key = keyOf(x.s, x.w);
      let start = x.site ? x.u : null;
      rows.forEach((r) => {
        if (r.sid !== x.s || r.key === key || !isRow(r.row)) return;
        if (typeof r.row.start === 'string' && (start === null || r.row.start < start)) start = r.row.start;
      });
      if (!publishContact(x.s, x.w, [x.u, x.code], start !== null && start <= x.u)) invalidate(x.s, key, rows, false);
    }

    // this tab's session, among the rows of one read: the newest they hold, by its id when every id is a UUIDv7
    // (posthog-js makes them so), even when posthog-js names an older one. A tab whose rows of an ended session stayed in
    // its memory (a write failed, so the tab that moved the visit to a new session could not remove them) reads the new
    // session once another tab has stored a row of it, while its posthog-js may still name the ended one: the page then
    // skips the score, as the session read is not the one posthog-js names (gen3/README.md), and never sends the old
    // session's codes (CodeRabbit #321). With no newer session stored, it reads its own rows. Between ids that are not
    // all UUIDv7, the session posthog-js names while the storage has its rows, unless it is a UUIDv7 and a newer UUIDv7
    // one is stored; else the one whose rows hold the latest uuid. The session is chosen from the very rows the visit is
    // then made of (view), so a row stored for a new session during the read cannot leave the old one chosen and read
    // in part (CodeRabbit #321).
    function sessionOf(rows) {
      let named = null;
      try {
        const s = posthog && typeof posthog.get_session_id === 'function' ? posthog.get_session_id() : null;
        if (s) named = sessionKey(s);   // as onEvent keeps it (sameSession)
      } catch (e) { /* fall through */ }
      const latest = new Map();   // session -> the latest uuid of its rows
      rows.forEach((r) => {
        // A session's publication mark (PUB) beside the value invalidate() writes (rows.concealed): a tab's row of it
        // was stored in full, and a contact of it could not be written; it counts beside the sessions with a tab's row,
        // its time its id's (for one that is a UUIDv7), so when every tab's row of it gave way to that value, an older
        // session read from a tab's memory is not chosen in its place. On 3ad367a the older one was read again
        // (CodeRabbit #321). A session never published leaves the older one readable: one whose first event was a
        // contact that could not be written, one whose own row alone is there (collect, onEvent), and one whose own
        // row and BORN were written while no tab's row of it could be stored, whatever value a contact left there; on
        // 27b6a7f BORN counted for it, and the older session, whole in the storage, gave no visit (CodeRabbit #321).
        if (r.w === PUB) {
          if (rows.concealed && rows.concealed.has(r.sid) && !latest.has(r.sid)) {
            latest.set(r.sid, isUuid7(r.sid) ? r.sid.toLowerCase() : '');
          }
          return;
        }
        if (isOwn(r.w)) return;   // a session's own row and contact rows move no visit on (onEvent) (CodeRabbit #321)
        const u = latestUuid(r.row);
        if (!latest.has(r.sid) || u > latest.get(r.sid)) latest.set(r.sid, u);
      });
      // ... and so does the value written over a stored row (UNREADABLE_PUBLISHED, conceal), for a session whose mark
      // could not be written: its row was stored in full, so it was published (CodeRabbit #321)
      (rows.published || new Set()).forEach((s) => {
        if (!latest.has(s)) latest.set(s, isUuid7(s) ? s.toLowerCase() : '');
      });
      const ids = Array.from(latest.keys());
      const v7 = ids.filter(isUuid7);
      const newestV7 = v7.length ? v7.reduce((a, b) => (b.toLowerCase() > a.toLowerCase() ? b : a)) : null;
      if (ids.length > 0 && v7.length === ids.length) return newestV7;
      // a row whose id is not a UUIDv7 orders nothing, so it does not keep a named UUIDv7 session from giving way to a
      // newer UUIDv7 one stored (CodeRabbit #321)
      if (named !== null && latest.has(named)) {
        return isUuid7(named) && newestV7 !== null && newestV7.toLowerCase() > named.toLowerCase() ? newestV7 : named;
      }
      // the time of the events decides between the newest UUIDv7 session and those whose ids are not UUIDv7, never for
      // an older UUIDv7 one, which a newer one stored has left behind, whatever the time of its last event. On 3ad367a a
      // row whose id is not a UUIDv7 put every session to that test, and an ended one with a later event was read
      // (CodeRabbit #321)
      let newest = null;
      ids.filter((s) => !isUuid7(s) || s === newestV7).forEach((s) => {
        if (newest === null || latest.get(s) > latest.get(newest)) newest = s;
      });
      if (newest !== null) return newest;
      return named !== null ? named : sid;
    }

    // The visit over all tabs of this session; its first-event fields are those of the tab with the earliest start.
    // None while no tab has a start, and none when a tab left out a code it held before the start it knew that comes on
    // or after the visit's start: the visit then lacks one of its first codes, and a score from the rest would be wrong
    // (`lost`, onEvent) (CodeRabbit #321); nor when a tab's early row left out a contact that does, which could be the
    // visit's first (`lost`, publishContact) (CodeRabbit #321), or this tab has events of the session it could not
    // record yet (pending) (CodeRabbit #321). The rows are those of one read the storage did not change under (readRows):
    // a read it keeps changing under gives no visit, rather than one without a row it had (CodeRabbit #321). Then the
    // session's own row is read by its key, and every row it names that the listing did not give, each by its key, so a
    // listing that missed a tab's row, which no check made one call at a time can rule out, still has it; a row it
    // names that is not there was never stored (the tab's write failed, and the tab may be closed), and holds nothing
    // to read (CodeRabbit #321). Then the session's contact rows, each by its key, so every contact a tab kept is read,
    // whatever the session's own row names and whatever the listing met (publishContact): the code rows, and the early
    // rows of the tabs the read knows and of those the listing gave (CodeRabbit #321); then the
    // session's own row again: a session another tab moved the visit on from loses that row before any other (retire),
    // so a read that met one of its rows gone gives no visit; and the contact rows again, last, for a contact made
    // during the read (CodeRabbit #321). No visit either when the session has a row stored but no row of its own (it
    // was removed when a contact could not be written, onEvent), when a key of it holds the value written then
    // (UNREADABLE, invalidate), also a key whose row this tab holds in memory (markedElsewhere), or when a row it names,
    // or a contact row, is there but cannot be read: a visit made
    // without it could lack codes or its contact (CodeRabbit #321). Last, the session's own row and its tabs' rows are
    // read once more, after the contact rows: a tab whose contact cannot be written during the read gives its key, or
    // else the session's own row, the value that is no row, and removes the session's own row once a tab's key holds
    // it (invalidate), so a read that meets any of these changes gives no visit. A contact whose write fails after
    // this last look the next read meets, as one written then (CodeRabbit #321). That last look gives no visit either
    // when the session's own row appeared during the read, or names a tab it did not name at the first look, or when
    // a row it names is stored by then though the read did not take it: the read may lack that tab's rows, its early
    // contact row among them, which the next read holds (CodeRabbit #321); nor, for a score (snapshotAt), when a row it
    // took holds by then a code, a start or a field from before the score's read began that the visit lacks, written
    // during the read: the monitor, which reads the stored codes up to that time, would hold it (CodeRabbit #321).
    // Last of all the storage's keys are listed once more: a key of the session that holds the value invalidate()
    // writes by then gives no visit, a tab's key the read did not know among them (CodeRabbit #321), and so does an
    // early row of the session the contact reads did not take, written during the read (CodeRabbit #321), a contact row
    // or early row neither contact read found a row under, and a tab's row of the session the read did not take, stored
    // during it (CodeRabbit #321).
    // With no own row of the session at all, a tab reads its memory only while that row never named it (namedHere):
    // one that named it and is gone was removed by a tab whose contact could not be written (invalidate)
    // (CodeRabbit #321).
    function view(began) {
      const rows = readRows();
      if (rows === null) return null;
      const s = sessionOf(rows);
      if (s === null || rows.concealed.has(s)) return null;
      // events of the session this tab has yet to record (pending), or gave up (abandoned): its row, as stored and as
      // in its memory, lacks them (CodeRabbit #321)
      if (pending.some((x) => x.s === s) || abandoned.has(s)) return null;
      const tabs = rows.filter((r) => r.sid === s && !isOwn(r.w));
      const headKey = keyOf(s, SESSION_TAB);
      const head = storage ? read(headKey) : null;
      if (head === null) {
        // With no own row, a read takes this tab's memory alone: no row another tab stored, which that row would
        // name, and no session whose own row named this tab once and is gone since, as invalidate() removes it when a
        // contact cannot be written, also in a storage where no write can be made at all: another tab's contact, whose
        // row and value could not be written either, would be missing from the visit (CodeRabbit #321); nor a session
        // whose mark is there (BORN): its own row was written once, by any tab, and is gone, or a tab is about to write
        // it, and a read waits for it, save in the tab that removed it, whose memory holds the contact (invalidatedHere)
        // (CodeRabbit #321); nor a session whose first event this tab saw late (fresh), which it writes no row of
        // (storeSessionRow) (CodeRabbit #321). A tab whose session's own row was never written (no space for it from
        // the start) reads its memory, as before.
        if (tabs.some((r) => !(r.key in memory)) || namedHere.has(s) || (storage && !fresh(s))
          || (storage && !invalidatedHere.has(s) && read(bornKey(s)) !== null)) return null;
      } else {
        if (!isSessionRow(head.row)) return null;
        // written again since it named this tab, without it, this tab's row in its memory alone: the row that named it
        // was removed when a contact could not be written (invalidate), and the session is given up (CodeRabbit #321)
        if (replaced(s, head.row)) { abandoned.add(s); return null; }
        for (const w of head.row.tabs) {
          const k = keyOf(s, w);
          if (tabs.some((r) => r.key === k)) continue;
          const got = read(k);
          if (got === null) continue;
          if (!isRow(got.row)) return null;
          tabs.push(Object.assign({ key: k, row: got.row }, idOf(k)));
        }
      }
      const contacts = [];
      let sure = false;   // a contact read from its code's row: the visit's, whatever start this read finds
      let sureAt = null;   // the earliest of those (eligibleAt) (CodeRabbit #321)
      // the latest code or contact a row left out (a tab's row, onEvent; an early row, publishContact): none may come at
      // or after the visit's start (CodeRabbit #321)
      let lost = null;
      // the code rows, and the early rows of the tabs this read knows: those it has a row of, those S's own row names,
      // and every early row of the session the listing gave (publishContact) (CodeRabbit #321)
      const early = rows.filter((r) => r.sid === s && isEarly(r.w)).map((r) => r.key)
        .concat(tabs.map((r) => earlyKey(s, r.w)), head !== null ? head.row.tabs.map((w) => earlyKey(s, w)) : []);
      const contactKeys = contactRows(s).concat(Array.from(new Set(early)).map((key) => [key, null]));
      const found = new Set();   // the contact keys a contact read found a row under (the last listing, below)
      const readContacts = () => !storage || contactKeys.every(([key, code]) => {
        const got = read(key);
        const ok = got === null || isContactRow(got.row, code);
        if (got !== null && ok) {
          found.add(key);
          got.row.ev.forEach((x) => contacts.push(x));
          if (code !== null) {
            sure = true;
            if (sureAt === null || got.row.ev[0][0] < sureAt) sureAt = got.row.ev[0][0];
          }
          if (got.row.lost !== undefined && (lost === null || got.row.lost > lost)) lost = got.row.lost;
        }
        return ok;
      });
      if (!readContacts()) return null;
      if (head !== null) {
        const last = read(headKey);
        if (last === null || !isSessionRow(last.row)) return null;
        last.row.ev.forEach((e) => contacts.push(e));   // none a tracker writes now; an older one's
      }
      if (!readContacts()) return null;   // and once more, last: a contact made during the read, up to its end
      // and the session's own row and its tabs' rows once more, after the contact rows: a contact that could not be
      // written during the read changed one of them (invalidate). A session's own row that appeared during the read,
      // or names a tab it did not name at the first look, names a tab whose rows, its early row among them, the read
      // may lack, and a tab's row stored during the read is one it did not take: no visit, which the next read holds
      // whole (CodeRabbit #321)
      const again = storage ? read(headKey) : null;
      if (head === null ? again !== null : (again === null || !isSessionRow(again.row)
        || again.row.tabs.some((w) => head.row.tabs.indexOf(w) < 0))) return null;
      const named = head !== null ? head.row.tabs.map((w) => keyOf(s, w)) : [];
      const held = new Set(contacts.map((e) => e[0]).concat(...tabs.map((r) => codesOf(r.row))));
      // ... and each code at its uuid: a late copy of an event another tab's row holds, delivered with another code,
      // adds no uuid, and a fresh read can take that code in place of the one the read took (CodeRabbit #321)
      const pairOf = (e) => e[0] + ' ' + e[1];
      const heldPairs = new Set(contacts.map(pairOf).concat(...tabs.map((r) => (isRow(r.row) ? r.row.ev.map(pairOf)
        : []))));
      const rowsNow = new Map();   // each row the read took, as it is by now (for a score)
      if (storage && tabs.concat(named.map((key) => ({ key }))).some((r) => {
        // its row read from memory, unless another tab's value is there; a look that failed gives no visit, as the
        // value may be there: concealedAt() reads a failed look as no value, which its other callers rely on, and the
        // cached row passed here (CodeRabbit #321)
        if (r.key in memory) return !concealedHere.has(r.key) && concealmentAt(r.key) !== null;
        const got = read(r.key);
        const taken = tabs.some((x) => x.key === r.key);
        if (got === null ? taken : !isRow(got.row) || !taken) return true;
        // the latest code its tab left out by now (`lost`, onEvent), read as the first look's: a code left out during
        // the read can be one the read took, its uuid held, and the visit as stored by then lacks it, which a fresh
        // read gives no visit for (below); before, a `lost` written during the read passed (CodeRabbit #321)
        if (got !== null && typeof got.row.lost === 'string' && (lost === null || got.row.lost > lost)) {
          lost = got.row.lost;
        }
        // for a score (snapshotAt, `began`): a row the read took that holds by now a code, a start or a field from
        // before the read began that the visit lacks (its tab wrote it during the read): the visit made without it
        // would not be the one the monitor reads up to `at` (CodeRabbit #321)
        if (got === null || began === undefined) return false;
        rowsNow.set(r.key, got.row.ev);
        // ... and one whose start or first-event fields are no longer those the read took, the start it holds by now
        // from before the read began: an event the read held as a code, captured with no businessclass host and
        // delivered again with one, became that tab's start during the read, its uuid held all the same, and the
        // visit the read made starts later than the one the storage holds, its fields another event's. A row written
        // again as it was passes, and so does a start from after the read began, which the read's cutoff leaves out
        // (CodeRabbit #321)
        const took = tabs.find((x) => x.key === r.key).row;
        const startMs = uuidMs(got.row.start);
        if (startMs !== null && startMs < began
          && (got.row.start !== took.start || !sameFirst(got.row.first, took.first))) return true;
        // and its codes: one from before the read began that the read held as no code, one at the uuid of the start it
        // took among them (an event delivered again with the code its first delivery lacked), is one the visit lacks;
        // and so is one at a uuid it held with another code (heldPairs), while the same code there again passes
        return codesOf(got.row).some((u) => {
          const ms = uuidMs(u);
          return ms !== null && ms < began && !held.has(u);
        }) || got.row.ev.some((e) => {
          const ms = uuidMs(e[0]);
          return ms !== null && ms < began && !heldPairs.has(pairOf(e));
        });
      })) return null;
      // ... and the code each uuid from before the read began gives (keptCode, as tokensFromEvents keeps it), as the
      // rows are by now: a code at a uuid another row holds, written during the read, passes the pairs' check
      // (heldPairs); while the first code given was kept, it changed the code a fresh read took there (CodeRabbit #321,
      // round 45). The code kept is the same whatever the order of the rows now (CodeRabbit #321, round 46), and a code
      // a row no longer holds can change it still
      if (began !== undefined && rowsNow.size > 0) {
        const keptCodes = (rows) => {
          const codes = new Map();
          rows.forEach((ev) => ev.forEach((e) => {
            const u = typeof e[0] === 'string' ? e[0].toLowerCase() : e[0];
            if (e[1]) codes.set(u, codes.has(u) ? keptCode(codes.get(u), e[1]) : e[1]);
          }));
          return codes;
        };
        const took = keptCodes([contacts].concat(tabs.map((r) => r.row.ev || [])));
        const now = keptCodes([contacts].concat(tabs.map((r) => (rowsNow.has(r.key) ? rowsNow.get(r.key)
          : r.row.ev || []))));
        for (const [u, code] of now) {
          const ms = uuidMs(u);
          if (ms !== null && ms < began && took.get(u) !== code) return null;
        }
      }
      // ... and the contact rows and early rows a contact read found, read once more: a contact captured before the
      // read began and written there after the reads' last look at them (a tab's late capture, its early row's write
      // landing, its own row's not), or a later mark of a contact left out (`lost`), is one the visit lacks; the key
      // found passed the check below, and the visit was eligible without that contact (CodeRabbit #321, round 49). A
      // row written again as it was passes, and so does a contact from after the read began, which the next read has.
      // Each contact is read as its pair, the code at its uuid, as the tab rows are (heldPairs): a forwarded event the
      // read took as another code, its uuid held, passed as D written there since (CodeRabbit #321, round 50)
      const codeOfKey = new Map(contactKeys);
      if (storage && began !== undefined && Array.from(found).some((key) => {
        const got = read(key);
        if (got === null || !isContactRow(got.row, codeOfKey.get(key))) return true;
        if (got.row.lost !== undefined && (lost === null || got.row.lost > lost)) return true;
        return got.row.ev.some((e) => {
          const ms = uuidMs(e[0]);
          return ms !== null && ms < began && !heldPairs.has(pairOf(e));
        });
      })) return null;
      // and the storage's keys listed once more, last: a key of the session that holds by now the value invalidate()
      // writes gives no visit, as one the first listing met does (rows.concealed), also under a tab's key the read did
      // not know. A tab whose first event is a contact it cannot write, its own row and the session's never stored,
      // gives its key that value and changes no row the read took, nor the session's own row, which was not there: a
      // read from memory alone (no own row of the session) took the visit without that contact (CodeRabbit #321). A
      // listing that fails gives no visit either; the value this tab wrote itself (concealedHere) is its own contact's,
      // which its memory holds (invalidatedHere). Nor does an early row of the session the contact reads did not take
      // (contactKeys): a tab the read knew nothing of, whose first contact, before every start it knew, was written to
      // its early row during the read, after the first listing, gave the visit without it, eligible (CodeRabbit #321).
      // Nor does a contact row or an early row of the session that neither contact read found a row under, the reads
      // planned or not: written after them, it may hold a contact made before the read, captured earlier and stored
      // late, which the visit lacks; on 79e910e a key the reads planned passed, and the visit was eligible without that
      // contact (CodeRabbit #321). Nor a tab's row of the session the read did not take, stored during the read by a
      // tab that wrote the session's own row after the read's last look at it: its codes may come before the read's
      // cutoff (CodeRabbit #321). Each time the next read takes them.
      const lastKeys = storage ? listing() : [];
      const ofSession = keyOf(s, '');
      const taken = new Set(tabs.map((r) => r.key));
      const contactKeySet = new Set(contactRows(s).map(([key]) => key));
      if (lastKeys === null || lastKeys.some((k) => {
        if (k.indexOf(ofSession) !== 0) return false;
        if (!concealedHere.has(k) && concealmentAt(k) !== null) return true;
        const w = k.slice(ofSession.length);
        if (!isOwn(w)) return !taken.has(k);
        return (isEarly(w) || contactKeySet.has(k)) && !found.has(k);
      })) return null;
      // ... and every stored row the read took still there once that listing is made, read by its key: a tab's, the
      // session's own and the contact rows found. Another tab that moved the session on, its rows removed after the
      // looks above, left no key of it to meet, and the visit was made of rows gone; a row this tab holds in its memory
      // alone is none of them (CodeRabbit #321, round 51)
      const used = storage ? tabs.filter((r) => !(r.key in memory)).map((r) => r.key)
        .concat(head !== null ? [headKey] : [], Array.from(found)) : [];
      if (used.some((k) => !inStorage(k))) return null;
      let start = null;
      let first = {};
      // a start two rows hold, the same uuid, with other first-event fields (two copies of the start event, forwarded
      // to two tabs with other props): no visit, as no order of the rows makes one of them the visit's; the read took
      // the fields of the row the storage listed first, and the same visit gave Desktop or Mobile by that order
      // (CodeRabbit #321, round 48). Rows that agree give the visit as before
      let tied = false;
      const events = contacts.slice();
      tabs.forEach((r) => {
        const tab = r.row;
        if (typeof tab.start === 'string' && (start === null || tab.start < start)) {
          start = tab.start;
          first = tab.first || {};
          tied = false;
        } else if (typeof tab.start === 'string' && tab.start === start && !sameFirst(tab.first || {}, first)) {
          tied = true;
        }
        if (typeof tab.lost === 'string' && (lost === null || tab.lost > lost)) lost = tab.lost;
        (tab.ev || []).forEach((e) => events.push(e));
      });
      if (start === null || tied || (lost !== null && uuidMs(lost) >= uuidMs(start))) return null;
      return { sid: s, startMs: uuidMs(start), first, events, sure, sureAt };
    }

    function staticOf(v) {
      const val = (p) => (v.first[p] ? v.first[p][1] : null);
      const width = val('$viewport_width');
      // the width read by the one grammar of the static fields (widthNumber), then cut to whole pixels: an empty or
      // blank width is none, as the export reads it (HogQL's toFloat gives NULL), where Number() gives 0, and so is a
      // string out of the grammar ("0x186", "3_90") or a number that is not finite, which Number() read as 390 or
      // NaN; gen3_features.py Visit.static() the same (CodeRabbit #321). Training reads the export's width so too, in
      // whole pixels (gen3_features.export_width): "390.5" is 390 in both (CodeRabbit #321)
      const vw = width === null ? NaN : widthNumber(width);
      const e = Object.assign(keptEntry(''), val('entry') || {});
      return {
        utm_source: e.utm_source, utm_campaign: e.utm_campaign, landing_path: e.landing_path,
        has_gclid: e.has_gclid, has_msclkid: e.has_msclkid,
        site: asText(val('$host')).indexOf('tickets') >= 0 ? 'tickets' : 'main',
        start_unix: Math.floor(v.startMs / 1000),
        device: asText(val('$device_type')), os: asText(val('$os')), browser: asText(val('$browser')),
        viewport_width: Number.isFinite(vw) ? Math.trunc(vw) : null,
        timezone: asText(val('$timezone')),
      };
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
      // read is of (score only while posthog-js names the same one, and log the score in it); seq, the codes by second
      // t, and static, scoringStatic() (send both, and log seq as gen3_seq); at, the second the read began, on the
      // clock posthog-js makes its uuids with (log it as gen3_at); start, the visit's start the read found, in ms on
      // that clock (log it as gen3_start): `at` and every time in seq count from it, and the monitor reads the stored
      // codes from it, a stored visit that starts elsewhere counted apart (CodeRabbit #321); eligible, false once the
      // read holds a contact of the visit, made by t or since (a timer can run late): one at or after the start the
      // read finds, or one from its code's contact row, a contact of the visit whatever start the read finds
      // (publishContact) (CodeRabbit #321). A contact made before the visit's start (on another host) ends nothing, as
      // in the export. The read is no snapshot of the storage at one instant: a contact is written in its own row
      // before its tab's, and the read looks at the contact rows last, so it holds every contact written before its
      // last look at that contact's row. One written later, during the read's last moments, the next read holds. The
      // cutoff is that of the writes: a tab writes a contact in the call that captures it (onEvent, from before_send),
      // so such a contact was made after the read began, past t + 0.1 s, and the score at t stands as the models were
      // trained (a visit whose contact comes after t is one of their rows at t), unless that tab's capture itself ran
      // late, which a page in the background can make it (CodeRabbit #321). null while there is no visit, or none that
      // started before the read: another tab can store a visit's first event while the read goes on, and such a visit
      // has nothing yet to score at t (CodeRabbit #321).
      // seq keeps only the codes whose uuid time is before `at`. Reading the tabs' rows one after another takes a
      // while, and another tab can capture a code before or after the read meets that tab's row, so what the read
      // happens to see of codes captured during it is no boundary: the clock is, the same for every tab, and
      // sql/live_parity_monitor.sql cuts the stored codes before `at` as well. A code in the millisecond the read began
      // is left out by both, captured before the read or after it. Call it once the visit is t + 0.1 s old: every code
      // that rounds to t (up to t + 0.05 s) is then before the read (gen3/README.md).
      snapshotAt(t) {
        // the events waiting recorded first, those whose row reads by now: a timer that fires with no event since they
        // had to wait scores them, as the tab's next event would record them; with a row still unread, no score
        // (CodeRabbit #321)
        if (pending.length) retryPending();
        const began = Math.floor(now());
        const v = view(began);
        if (!v || v.startMs >= began) return null;
        const before = v.events.filter((e) => { const ms = uuidMs(e[0]); return ms !== null && ms < began; });
        const seq = tokensToString(tokensFromEvents(before, v.startMs).filter((x) => x[1] <= t));
        return { sid: v.sid, seq, static: scoringStatic(staticOf(v), vocab), at: (began - v.startMs) / 1000,
          start: v.startMs, eligible: !v.sure && eligibleAt(tokensFromEvents(v.events, v.startMs), Infinity) };
      },
      visitStatic() { const v = view(); return v ? staticOf(v) : null; },
      // the entry fields to send to the scoring service: see scoringStatic above
      scoringStatic() { const v = view(); return v ? scoringStatic(staticOf(v), vocab) : null; },
      // history defaults to a first visit; pass the visitor's history if the model uses it
      featuresAt(t, history) {
        const v = view();
        return v ? featuresAt(tokensFromEvents(v.events, v.startMs), t, staticOf(v), history, vocab) : null;
      },
      // whether the visit had no contact by second t; false when there is no visit to read, a read that is not whole
      // among them, which tokens() gives as no codes at all, as snapshotAt() gives no score then (CodeRabbit #321); false
      // too when a contact read from its code's row comes before the start the read found: that contact is the visit's
      // (publishContact), so the visit started earlier, in a row the read does not have, and the contact may come by t
      // (CodeRabbit #321)
      eligibleAt(t) {
        const v = view();
        if (v === null || (v.sureAt !== null && uuidMs(v.sureAt) < v.startMs)) return false;
        return eligibleAt(tokensFromEvents(v.events, v.startMs), t);
      },
      diagnostics() { return Object.assign({ session: sessionOf(readRows() || []) }, diag); },
      // Whether this tab scores session `s` at moment `t` (gen3/README.md, scoreAt): true for the first tab or page
      // load to take the turn, once per session and moment across tabs and page loads, and false for every one after
      // it; false too when the turn cannot be read or written (a turn not known to be free is never taken, so a moment
      // is scored at most once), or when another tab wrote it at the same time and its token stayed. The turn is taken
      // before the request, whatever its outcome: a request that fails is logged as such (gen3_score_failed) and the
      // moment is not asked again. The turns of older sessions go as a newer session's first is taken. With no shared
      // storage, the turns are this page load's alone.
      async takeTurn(s, t) {
        const key = turnKey(s, t);
        if (!storage) {
          if (turnsHere.has(key)) return false;
          turnsHere.add(key);
          return true;
        }
        const token = randomId();
        try {
          if (storage.getItem(key) !== null) return false;
          storage.setItem(key, token);
        } catch (e) {
          diag.storageErrors += 1;
          return false;
        }
        dropOlderTurns(s);
        await settle(TURN_SETTLE_MS);
        try {
          return storage.getItem(key) === token;
        } catch (e) {
          diag.storageErrors += 1;
          return false;
        }
      },
    };
  }

  return {
    MAX_TOKENS, encodeEvent, elementsChainFromElements, offsetSeconds, formatSeconds, uuidMs, tokensFromEvents,
    tokensToString, parseSequence, extractURLParameter, urlPath, entryFromUrl, keptEntry, landingGroup, staticFeatures, looksPersonal, keptTokens,
    historyFeatures, dynamicFeatures, featuresAt, eligibleAt, scoringStatic, createGen3Tracker, sameSession,
  };
});
