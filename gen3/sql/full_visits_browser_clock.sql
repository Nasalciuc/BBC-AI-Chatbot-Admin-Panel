-- bbc_gen3_full_visits, browser-clock query. In PostHog it would be endpoint version 3: versions 1 (to 8 Dec) and 2 (to 10 Dec)
-- both use the server-time query.
--
-- The same columns as the server-time query, with two changes that let the browser rebuild every live feature exactly:
--   1. Time comes from the event uuid. posthog-js makes each uuid a UUIDv7 at capture, so its first 48 bits are the
--      browser clock in ms, and PostHog stores the uuid unchanged. The server-time query uses `timestamp`, which PostHog shifts
--      per request by network delay; the browser cannot know that shift.
--      Events are ordered by the uuid string: by browser time, then, within one millisecond, by the rest of the uuid.
--      posthog-js counts up there within a page, so one tab's events keep the order they were captured in; between
--      two tabs the rest of the uuid only breaks the tie, the same way every time, not by capture order. That decides
--      which of two such events is the 200th code where a tie falls on the cap.
--   2. The first-event fields (device, entry URL, ...) come from the visit's first event (smallest uuid), the one that
--      starts it, and the entry fields are read from that event's $current_url with extractURLParameter and path, which
--      gen3_tracker.js mirrors. A field that event lacks stays empty, even when a later event has it: the page scores
--      from second 0 on, when it has only that event. (Until 10 Dec this query took each field from the earliest event
--      that had it; over the 56,362 visits of the 10 Dec export the two rules give the same value for every field.)
--      The server-time query reads them from the sessions table.
-- Events named gen3_* (the site's own scoring log) are left out, so logging scores never changes a visit.
-- Window: visits with an event on a businessclass host from 2026-11-13 00:00 to 2026-12-10 09:00 UTC (the same fixed
-- cutoff as the 10 Dec refresh, endpoint version 2), test cohort 326714 excluded; their events are read up to 2026-12-12.
-- Of those events, a visit is made of the ones its browser captured before the cutoff, by their uuid time (eu): one
-- captured at or after 09:00 is past the export, also when a visit picked by an earlier event goes on past it, and
-- counts in no label, code, start or t_exit_s; one captured before it whose server `timestamp` falls after it is read
-- (the reads up to 12 Dec) (CodeRabbit #321). None of the 56,362 visits of the 10 Dec export has an event captured at
-- or after the cutoff (counted on 11 Dec), so that export is the same.
-- PostHog can hold two rows of one event until its merges run: a visit is made of one row of each uuid (ev), the one
-- with the earliest timestamp, then the least event name, then the least session id, then the least of the fields the
-- encoder reads and the first-event fields, in sql/parity_sample.sql's order, the rule that query keeps too, among the
-- rows that are not gen3_* in both: two copies alike up to the session id, one with field "email" and one with
-- "phone", left either code to chance here, where the sample kept "email" (CodeRabbit #321); then the least country,
-- timezone, URL and person, the rest of what v reads of the row: two copies alike but for their $current_url left the
-- visit's campaign and path to chance, ClickHouse keeping either of two tied rows (CodeRabbit #321); copies alike in
-- every field give the same visit, whichever is kept; and starts at the
-- earliest of those on a businessclass host, by a person outside the test cohort (v). ev
-- chooses that row among the uuid's rows of every session in the reads, the uuids named by the visits' events (eu), and
-- the visits' sessions are kept only after it (v): a copy in a visit's session never stands in for the row the rule
-- keeps in another session, which would let the copy start the visit or move its times (CodeRabbit #321). ev carries
-- that row's host, person and first-event fields, and v reads ev alone, so a row ev does not keep neither starts a
-- visit, nor gives it a field, nor counts in it: not when it is in another session, and not when it alone of the two
-- names a businessclass host, which would put the visit's start after a contact the row kept has off the site and count
-- that contact at second 0 (CodeRabbit #321). Of the 774,260 event rows of the 10 Dec export's visits, 8 are a second
-- row of an event, each in its first's session and the same in every field the export reads, no event is in two
-- sessions, and none has a row in a session outside the visits (counted on 11 Dec): that export is the same. Run on 11
-- Dec, this query and the one before these changes gave the same 56,362 visits, with the same starts, sequences,
-- labels, times and first-event fields, and the same persons in each (counted, no row read out). A visit's person
-- (visitor_key) is its first event's: 2 of those visits have events of two persons, and until 11 Dec the query took
-- either (any()), by the order it read them, so their visitor_key could change from one run to the next.
-- A visit is picked by the window (s) but starts where the browser starts it: at its earliest businessclass event from
-- 2026-11-12 on (v), a day before the window, which a PostHog session (at most 24 h) cannot pass. So a session that
-- began before 13 Nov 00:00 keeps its real start and first-event fields, as gen3_tracker.js has them. v reads the
-- events ev keeps, so up to 2026-12-12 as ev does: an event the browser captured before the cutoff (its uuid time)
-- whose `timestamp`, the server's, falls after it still starts the visit, as in the browser, rather than leaving the
-- start to a later event and its own offset below zero (CodeRabbit #321). A visit's start changes only when such an
-- event is its earliest: none of the 56,362 visits of the 10 Dec export has one (counted on 10 Dec), so that export is
-- the same.
-- The four labels count only the contacts from the start on, as the sequence and t_first_contact_s do: a contact
-- before the start (on another host) is outside the visit the model scores.
-- Every date bound is an instant in UTC (toDateTime(..., 'UTC')): HogQL reads a bare date such as '2026-11-13' in the
-- project's timezone, so the window, the reads' bounds and the cutoff by uuid time (UTC) would part with any other
-- timezone set (CodeRabbit #321). Project 348558's is UTC (read on 12 Dec), so the 10 Dec export, taken with bare
-- dates, is the same.
-- Replace {SALT} (2 places) with the private salt before running. Never commit the real salt.
-- One read returns at most 50,000 rows, so read it in two parts: add one of these lines just before ORDER BY
--   WHERE substring(lower(hex(cityHash64(concat('{SALT}', toString(v.sid))))), 1, 1) < '8'    (part 0)
--   WHERE substring(lower(hex(cityHash64(concat('{SALT}', toString(v.sid))))), 1, 1) >= '8'   (part 1)
-- Two parts hold the export only while each has at most 50,000 rows: the line splits the visits, it limits no part
-- (100,001 visits put more than 50,000 in one). Count each part first (SELECT count() FROM (<the query with its
-- line, ORDER BY left out>)). A part over 50,000 is split again by the next hex digit, its line kept and one of
--   AND substring(lower(hex(cityHash64(concat('{SALT}', toString(v.sid))))), 2, 1) < '8'      (or >= '8')
-- added, and so on until each fits. Once saved, each file's rows are compared with its count; a file short of it is
-- read again (CodeRabbit #321, round 50).
-- The result has the same 27 columns as before; add bot_rule with bot_rules.py as for the other exports.
WITH s AS (
    SELECT DISTINCT $session_id AS sid
    FROM events
    WHERE timestamp >= toDateTime('2026-11-13 00:00:00', 'UTC') AND timestamp < toDateTime('2026-12-10 09:00:00', 'UTC')
      AND properties.$host LIKE '%businessclass%' AND person_id NOT IN COHORT 326714 AND notEmpty($session_id)
      AND substring(toString(uuid), 15, 1) = '7' AND NOT startsWith(event, 'gen3_')),
-- The uuids of the visits' events, of the events their browser captured before the cutoff (the header)
eu AS (
    SELECT uuid AS u
    FROM events
    WHERE timestamp >= toDateTime('2026-11-12 00:00:00', 'UTC') AND timestamp < toDateTime('2026-12-12 00:00:00', 'UTC') AND $session_id IN (SELECT sid FROM s)
      AND substring(toString(uuid), 15, 1) = '7' AND NOT startsWith(event, 'gen3_')
      -- captured before the cutoff, 2026-12-10 09:00 UTC, by the uuid's time (its first 48 bits, in ms)
      AND reinterpretAsUInt64(reverse(unhex(substring(replaceAll(toString(uuid), '-', ''), 1, 12)))) < 1796893200000
    GROUP BY uuid),
-- The events a visit is made of: one row of each of those uuids, chosen among its rows of every session, not only the
-- visits' (the header)
ev AS (
    SELECT $session_id AS sid, toString(uuid) AS us, event AS e,
           -- a proactive_shown with no trigger gives no code, as the tracker and gen3_features.py read it:
           -- HogQL's concat reads a missing value as '', and concat('P', ...) gave "P" for it (none of
           -- the 27,803 proactive_shown events of 1 Sep - 12 Dec 2026 lacks one) (CodeRabbit #321); one that does
           -- not begin with a letter or digit of ASCII gives P alone, as an empty one does: a code with a space
           -- is one the scoring service refuses, with the whole sequence (CodeRabbit #321, round 46)
           multiIf(event = 'quote_field_focus', concat('F', multiIf(properties.field = 'email', 'e', properties.field = 'phone', 'p', properties.field = 'name', 'n', properties.field = 'origin', 'o', properties.field = 'destination', 'd', properties.field = 'dates', 't', 'x')),
                   event = '$autocapture' AND properties.$event_type = 'change', if(position(elements_chain, 'form.qf') > 0, 'Cf', 'Co'),
                   event = '$autocapture' AND properties.$event_type = 'submit', 'B',
                   event = '$autocapture', if(position(elements_chain, 'bbc-widget') > 0, 'W', if(position(elements_chain, 'form.qf') > 0, 'K', 'Y')),
                   event = 'quote_form_invalid', concat('I', if(toString(properties.empty_press) = 'true', '0', ''), if(position(toString(properties.fields), 'email') > 0, 'e', ''), if(position(toString(properties.fields), 'phone') > 0, 'p', ''), if(position(toString(properties.fields), 'name') > 0, 'n', ''), if(position(toString(properties.fields), 'origin') > 0 OR position(toString(properties.fields), 'destination') > 0 OR position(toString(properties.fields), 'date') > 0, 't', '')),
                   event = 'quote_form_submitting', 'S', event = 'quote_form_submitted', 'D', event = 'quote_form_failed', 'Z',
                   event = 'quote_unfinished_sent', 'U',
                   event = 'proactive_shown', if(properties.trigger IS NULL, '', concat('P',
                       if(match(toString(properties.trigger), '^[A-Za-z0-9]'),
                          substring(toString(properties.trigger), 1, 1), ''))),
                   event = 'proactive_dismissed', 'Q', event = 'proactive_card_aside', 'A', event = 'proactive_engaged', 'E',
                   event = 'proactive_row_step', 'R', event = 'chat_channel_opened', 'h', event = 'chat_channel_given', 'H',
                   event = 'chat_message_sent', 'M', event = '$pageview', 'V', event = '$pageleave', 'L', event = 'contact_clicked', 'O',
                   event = 'quote_window_closed', 'G', event = 'offer_popup_shown', 'J', event = '$rageclick', 'X',
                   event IN ('quote_price_seen', 'quote_trip_price_shown'), 'N', event = 'trip_prefilled', 'T', event = 'search_submitted', 's',
                   event = 'quote_form_opened', 'q', event = 'quote_window_opened', 'w', '') AS tok,
           -- what v reads of the row kept: its host, its person, whether that person is outside the test cohort, and
           -- the first-event fields (the header)
           toString(properties.$host) AS e_host, person_id AS e_pid, person_id NOT IN COHORT 326714 AS e_open,
           toString(properties.$device_type) AS e_dev, toString(properties.$os) AS e_os,
           toString(properties.$browser) AS e_br, toFloat(properties.$viewport_width) AS e_vw,
           toString(properties.$geoip_country_code) AS e_cc, toString(properties.$timezone) AS e_tz,
           toString(properties.$current_url) AS e_url
    FROM events
    WHERE timestamp >= toDateTime('2026-11-12 00:00:00', 'UTC') AND timestamp < toDateTime('2026-12-12 00:00:00', 'UTC') AND uuid IN (SELECT u FROM eu)
      AND NOT startsWith(event, 'gen3_')
    ORDER BY us, timestamp, e, sid,
             -- then, as sql/parity_sample.sql orders its rows (c), the fields the encoder reads, the first-event
             -- fields, the entry URL among them, and the person, every field of the row v reads, so the two keep the
             -- same row of a uuid whose copies differ in one (the header)
             coalesce(toString(properties.field), ''), coalesce(toString(properties.$event_type), ''),
             coalesce(toString(properties.empty_press), ''), coalesce(toString(properties.fields), ''),
             coalesce(toString(properties.trigger), ''), if(properties.trigger IS NOT NULL, 1, 0),
             if(position(elements_chain, 'form.qf') > 0, 1, 0), if(position(elements_chain, 'bbc-widget') > 0, 1, 0),
             coalesce(toString(properties.$host), ''), coalesce(toString(properties.$device_type), ''),
             coalesce(toString(properties.$os), ''), coalesce(toString(properties.$browser), ''),
             coalesce(toString(properties.$viewport_width), ''),
             coalesce(toString(properties.$geoip_country_code), ''), coalesce(toString(properties.$timezone), ''),
             coalesce(toString(properties.$current_url), ''), toString(person_id)
    LIMIT 1 BY us),
-- The visit's start and first-event fields, from the rows ev keeps alone, in the visits' sessions: a row it does not
-- keep, one on a businessclass host too, starts no visit (the header)
v AS (
    -- the person of the first event: any() would take either person of a visit that has two, by the order it reads
    -- them (the header)
    SELECT sid, argMin(e_pid, us) AS pid, min(us) AS u0,
           -- the fields of the first event, the one at u0: argMin over a tuple keeps a NULL, where argMin of the bare
           -- value would skip to a later event that has one, which the browser does not have at second 0
           argMin(tuple(e_dev, e_os, e_br, e_vw, e_cc, e_tz, e_host, e_url), us) AS f0,
           tupleElement(f0, 1) AS dev, tupleElement(f0, 2) AS os, tupleElement(f0, 3) AS br, tupleElement(f0, 4) AS vw,
           tupleElement(f0, 5) AS cc, tupleElement(f0, 6) AS tz, tupleElement(f0, 7) AS host, tupleElement(f0, 8) AS url0
    FROM ev
    WHERE sid IN (SELECT sid FROM s) AND e_host LIKE '%businessclass%' AND e_open
    GROUP BY sid),
j AS (
    SELECT v.sid AS sid, ev.e AS e, ev.tok AS tok, ev.us AS us,
           toInt64(reinterpretAsUInt64(reverse(unhex(substring(replaceAll(ev.us, '-', ''), 1, 12)))))
             - toInt64(reinterpretAsUInt64(reverse(unhex(substring(replaceAll(v.u0, '-', ''), 1, 12))))) AS off
    FROM v JOIN ev ON ev.sid = v.sid),
-- The sequence keeps the first 200 codes, plus the contact codes (D, U, H, O) after them, so that a contact after the
-- 200th code still ends the visit's eligibility (gen3_features.tokens_from_events, gen3_tracker.js tokensFromEvents).
-- (HogQL resolves an alias only after it is defined: `coded` comes before `sq`.)
a AS (
    SELECT sid,
           arraySort(x -> x.3, groupArrayIf(tuple(off, tok, us), off >= 0 AND tok != '')) AS coded,
           arrayStringConcat(arrayMap(x -> concat(x.2, ':', toString(round(x.1 / 1000, 1))),
               arrayConcat(arraySlice(coded, 1, 200), arrayFilter(x -> has(['D', 'U', 'H', 'O'], x.2), arraySlice(coded, 201)))),
               ' ') AS sq,
           countIf(off >= 0 AND tok != '') AS n_tok,
           countIf(off >= 0 AND tok IN ('Fe', 'Fp', 'Fn')) AS n_contact_focus,
           minIf(off, off >= 0 AND tok IN ('Fe', 'Fp', 'Fn')) AS t_cs_ms,
           max(if(off >= 0 AND e = 'quote_form_submitted', 1, 0)) AS yf,
           max(if(off >= 0 AND e = 'quote_unfinished_sent', 1, 0)) AS yp,
           max(if(off >= 0 AND e = 'chat_channel_given', 1, 0)) AS yc,
           max(if(off >= 0 AND e = 'contact_clicked', 1, 0)) AS yo,
           countIf(off >= 0 AND e IN ('quote_form_submitted', 'quote_unfinished_sent', 'chat_channel_given', 'contact_clicked')) AS n_contact_events,
           minIf(off, off >= 0 AND e IN ('quote_form_submitted', 'quote_unfinished_sent', 'chat_channel_given', 'contact_clicked')) AS t_contact_ms,
           max(off) AS dur_ms
    FROM j
    GROUP BY sid)
SELECT substring(lower(hex(cityHash64(concat('{SALT}', toString(v.sid))))), 1, 12) AS visit_key,
       substring(lower(hex(cityHash64(concat('{SALT}', toString(v.pid))))), 1, 12) AS visitor_key,
       if(v.host LIKE '%tickets%', 'tickets', 'main') AS site,
       intDiv(reinterpretAsUInt64(reverse(unhex(substring(replaceAll(v.u0, '-', ''), 1, 12)))), 1000) AS start_unix,
       coalesce(v.dev, '') AS device, coalesce(v.os, '') AS os, coalesce(v.br, '') AS browser,
       -- the width as the event has it, NULL for one a float32 cannot hold (not finite, or beyond
       -- 3.4028234663852886e38), which the ONNX adapters read as missing: training reads the same value scoring does,
       -- in whole pixels, cut toward zero (export_width, gen3_tracker.js staticOf: "390.5" is 390 in both) (CodeRabbit
       -- #321); toInt() gave a whole number of 64 bits for a width beyond them, or one out of range, where scoring read
       -- none (CodeRabbit #321)
       if(isFinite(v.vw) AND abs(v.vw) <= 3.4028234663852886e38, v.vw, NULL) AS viewport_width,
       coalesce(v.cc, '') AS country, coalesce(v.tz, '') AS timezone,
       coalesce(toString(sessions.$channel_type), '') AS channel_type,
       lower(extractURLParameter(coalesce(v.url0, ''), 'utm_source')) AS utm_source,
       lower(extractURLParameter(coalesce(v.url0, ''), 'utm_medium')) AS utm_medium,
       -- the campaign's first 80 characters and the path's first 120, code points, as gen3_features.py and the tracker
       -- cut them: substring() cut bytes, in the middle of a character past ASCII (CodeRabbit #321, round 47);
       -- location.href writes a URL in ASCII, so a visit posthog-js captured gives the same values either way
       substringUTF8(extractURLParameter(coalesce(v.url0, ''), 'utm_campaign'), 1, 80) AS utm_campaign,
       if(notEmpty(extractURLParameter(coalesce(v.url0, ''), 'gclid')), 1, 0) AS has_gclid,
       if(notEmpty(extractURLParameter(coalesce(v.url0, ''), 'msclkid')), 1, 0) AS has_msclkid,
       replaceAll(coalesce(sessions.$entry_referring_domain, ''), 'www.', '') AS referring_domain,
       substringUTF8(path(coalesce(v.url0, '')), 1, 120) AS landing_path,
       a.n_tok AS seq_tokens_n, a.sq AS sequence_from_start,
       if(a.n_contact_focus > 0, toString(round(a.t_cs_ms / 1000, 1)), '') AS t_contact_step_s,
       a.yf AS y_form_sent, a.yp AS y_partial_email, a.yc AS y_chat_contact, a.yo AS y_contact_click,
       if(a.n_contact_events > 0, toString(round(a.t_contact_ms / 1000, 1)), '') AS t_first_contact_s,
       round(a.dur_ms / 1000, 1) AS t_exit_s
FROM v JOIN a ON a.sid = v.sid
LEFT JOIN sessions ON sessions.session_id = v.sid
ORDER BY visit_key
