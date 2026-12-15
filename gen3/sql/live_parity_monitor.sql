-- Live parity monitor: is the sequence the browser scored on the one PostHog stored for the same visit?
--
-- At each scoring moment the site captures an event `gen3_scored` with
--   gen3_t      the second of the visit it scored at
--   gen3_seq    tracker.snapshotAt(gen3_t).seq: the codes the model saw, as in sequence_from_start
--   gen3_at     tracker.snapshotAt(gen3_t).at: the second the read of gen3_seq began (gen3/README.md)
--   gen3_start  tracker.snapshotAt(gen3_t).start: the visit's start that read found, in ms on the clock below
--   gen3_model  the model file it used
-- This query rebuilds each scored visit with the browser-clock definition, keeps the codes up to gen3_t, and compares.
-- Each score is read from the start its read found (gen3_start): the stored codes from it, their times from it, the
-- first 200 counted from it, as the browser counts them. gen3_at is a second from that start, and a stored visit that
-- starts elsewhere, an earlier event on a businessclass host stored after the score say, would move the cutoff and
-- every time with it. Such a score is compared from its own start and counted in start_moved besides: the export, and
-- so training, reads that visit from the stored start, so its features there differ from the live ones, identical or
-- not (CodeRabbit #321). A score logged without gen3_start is read from the stored start.
-- The browser holds, when it reads the sequence, every code up to second t, and those that round to t (up to 50 ms
-- later) only if it captured them by then. snapshotAt keeps, of the codes rounding to t or less, those whose uuid time
-- is before gen3_at, on the clock posthog-js makes the uuids with: whatever the read saw of the codes other tabs
-- captured while it went over their rows, and whatever their order, it leaves them out, and so does this query, which
-- cuts the stored codes before gen3_at's millisecond (whole milliseconds; a code in that millisecond is out of both).
-- The one exception, with the visit open in several tabs: a code another tab captured just before the read whose
-- write had not reached the reading tab yet (gen3/README.md, Monitor). A score logged without gen3_at counts as
-- identical when it equals the stored codes up to t exactly followed by the first k of the codes that round to t, for
-- some k, since the browser captures those in order.
-- A scored visit this query cannot rebuild is never identical; not_rebuilt counts them.
-- identical_pct: the share of all scores whose live sequence equals the stored one. A score this query cannot rebuild
-- (not_rebuilt) counts as not identical without saying its features differ: below 100, look at not_rebuilt first, then
-- at the examples, the sequences that differ, before trusting scores (CodeRabbit #321).
-- Read-only. Replace {DAY} with the day to check, e.g. 2026-12-14: a day in UTC, its bounds written as instants in UTC,
-- as the export's are, so the project's timezone moves none of them (CodeRabbit #321).
-- One row of each score, by its uuid: PostHog can hold two rows of one event until its merges run (ev below), and a
-- score's second row counted it twice, in scored and in identical; scores with different uuids stay apart, the same
-- seq at the same t included (CodeRabbit #321). Of a score's rows that tie on their time and session but differ, a copy
-- with another seq say, the same one is kept on every run: the order goes on over the score's own fields, where
-- ClickHouse kept either, and identical could change from one run to the next (CodeRabbit #321). The row kept is
-- chosen among the score's rows of the day before to the day after, and the score counted on the day of that row
-- alone: two rows of one score either side of midnight, each the day's only one, counted it on both days (CodeRabbit
-- #321, round 46)
WITH s AS (
    SELECT sid, t, seq_live, at, s0_live, model, su
    FROM (
        SELECT $session_id AS sid, toFloat(properties.gen3_t) AS t, toString(properties.gen3_seq) AS seq_live,
               toFloat(properties.gen3_at) AS at, toInt(properties.gen3_start) AS s0_live,
               toString(properties.gen3_model) AS model, toString(uuid) AS su, timestamp
        FROM events
        WHERE event = 'gen3_scored' AND timestamp >= toDateTime('{DAY} 00:00:00', 'UTC') - INTERVAL 1 DAY AND timestamp < toDateTime('{DAY} 00:00:00', 'UTC') + INTERVAL 2 DAY
          AND person_id NOT IN COHORT 326714 AND notEmpty($session_id)   -- the test cohort, which v leaves out too
        ORDER BY su, timestamp, sid, t, seq_live, at, s0_live, model
        LIMIT 1 BY su)
    WHERE timestamp >= toDateTime('{DAY} 00:00:00', 'UTC') AND timestamp < toDateTime('{DAY} 00:00:00', 'UTC') + INTERVAL 1 DAY),
-- The uuids of the scored visits' events, as the export names them (full_visits_browser_clock.sql, eu; no cutoff here,
-- the monitor reads live days)
eu AS (
    SELECT uuid AS u
    FROM events
    WHERE timestamp >= toDateTime('{DAY} 00:00:00', 'UTC') - INTERVAL 1 DAY AND timestamp < toDateTime('{DAY} 00:00:00', 'UTC') + INTERVAL 2 DAY
      AND $session_id IN (SELECT sid FROM s)
      AND substring(toString(uuid), 15, 1) = '7' AND NOT startsWith(event, 'gen3_')
    GROUP BY uuid),
-- One row of each of those uuids, chosen as the export chooses it (full_visits_browser_clock.sql, ev): the earliest
-- timestamp, then the least event name, then the least session id, then the least of the export's other fields, in its
-- order, among the uuid's rows of every session in the reads. The visit's start (v) and its codes (a) read that row
-- alone: a second row of an event, which PostHog can hold until its merges run, on a businessclass host too, neither
-- starts the visit nor counts in it, as in the export. An event with one row is read as before (CodeRabbit #321)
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
           toString(properties.$host) AS e_host, person_id NOT IN COHORT 326714 AS e_open
    FROM events
    WHERE timestamp >= toDateTime('{DAY} 00:00:00', 'UTC') - INTERVAL 1 DAY AND timestamp < toDateTime('{DAY} 00:00:00', 'UTC') + INTERVAL 2 DAY
      AND uuid IN (SELECT u FROM eu) AND NOT startsWith(event, 'gen3_')
    ORDER BY us, timestamp, e, sid,
             -- then the export's own fields, in its order (full_visits_browser_clock.sql, ev), so the two
             -- keep the same row of a uuid whose copies differ in one: two quote_field_focus copies alike
             -- up to the session id, one of the email field and one of the phone, gave the export Fe and the
             -- monitor either (CodeRabbit #321)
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
-- The visit's start: its earliest kept row on a businessclass host, by a person outside the test cohort (the export's v)
v AS (
    SELECT sid, min(us) AS u0
    FROM ev
    WHERE sid IN (SELECT sid FROM s) AND e_host LIKE '%businessclass%' AND e_open
    GROUP BY sid),
-- Each kept row of a scored visit and the visit's stored start (v), with their uuid times in ms, on the clock
-- posthog-js makes the uuids with
j AS (
    SELECT v.sid AS sid, ev.tok AS tok, ev.us AS us,
           toInt64(reinterpretAsUInt64(reverse(unhex(substring(replaceAll(ev.us, '-', ''), 1, 12))))) AS ms,
           toInt64(reinterpretAsUInt64(reverse(unhex(substring(replaceAll(v.u0, '-', ''), 1, 12))))) AS ms0
    FROM v JOIN ev ON ev.sid = v.sid),
a AS (   -- the visit's codes in uuid order, each with its uuid time, and its stored start
    SELECT sid, 1 AS rebuilt, any(ms0) AS s0_stored,
           arraySort(x -> x.3, groupArrayIf(tuple(ms, tok, us), tok != '')) AS coded
    FROM j
    GROUP BY sid),
-- Each score beside its visit, and the start it is read from: the one its read found (gen3_start), from which the
-- browser counts the codes; for a score logged without it, the stored visit's (CodeRabbit #321)
b AS (
    SELECT s.sid AS sid, s.t AS t, s.at AS at, s.model AS model, s.seq_live AS seq_live, s.s0_live AS s0_live,
           coalesce(a.rebuilt, 0) = 1 AS found, a.s0_stored AS s0_stored, a.coded AS coded,
           if(s.s0_live IS NOT NULL, s.s0_live, a.s0_stored) AS s0
    FROM s LEFT JOIN a ON a.sid = s.sid),
c AS (
    SELECT sid, t, at, model, seq_live, found, s0_live, s0_stored,
           -- a read that found another start than the stored visit's (CodeRabbit #321)
           found AND s0_live IS NOT NULL AND s0_live != s0_stored AS moved,
           -- the codes from that start, each at its time from it: the first 200 and the contact codes after them, as
           -- in full_visits_browser_clock.sql
           arrayMap(x -> tuple(x.1 - b.s0, x.2, x.3), arrayFilter(x -> x.1 >= b.s0, b.coded)) AS from_s0,
           arrayConcat(arraySlice(from_s0, 1, 200),
               arrayFilter(x -> has(['D', 'U', 'H', 'O'], x.2), arraySlice(from_s0, 201))) AS toks,
           arrayFilter(x -> x.1 <= b.t * 1000, toks) AS by_t,                                  -- up to t exactly
           arrayFilter(x -> x.1 > b.t * 1000 AND round(x.1 / 1000, 1) <= b.t, toks) AS late,   -- rounding to t
           arrayStringConcat(arrayMap(x -> concat(x.2, ':', toString(round(x.1 / 1000, 1))), arrayConcat(by_t, late)),
               ' ') AS seq_stored,
           -- with gen3_at: the codes rounding to t or less from before the read began, as snapshotAt keeps them
           arrayStringConcat(arrayMap(x -> concat(x.2, ':', toString(round(x.1 / 1000, 1))),
               arrayFilter(x -> round(x.1 / 1000, 1) <= b.t AND x.1 < round(b.at * 1000), toks)), ' ') AS seq_at,
           if(b.at IS NOT NULL, seq_live = seq_at,
              arrayExists(k -> seq_live = arrayStringConcat(arrayMap(x -> concat(x.2, ':', toString(round(x.1 / 1000, 1))),
                  arrayConcat(by_t, arraySlice(late, 1, k))), ' '), range(length(late) + 1))) AS matches,
           found AND matches AS same
    FROM b)
SELECT model, count() AS scored, countIf(same) AS identical, countIf(NOT found) AS not_rebuilt,
       round(100 * countIf(same) / count(), 2) AS identical_pct,
       -- read from a start other than the stored visit's: each compared from its own (above), and read by training's
       -- export from the stored one, so its features there differ from the live ones (CodeRabbit #321)
       countIf(moved) AS start_moved,
       -- read before every code rounding to t could be in (at or before t + 0.05 s): identical or not, the model may
       -- have missed codes training counts at t; the site reads at t + 0.1 s (gen3/README.md)
       countIf(at IS NOT NULL AND round(at * 1000) <= t * 1000 + 50) AS read_early,
       -- the stored side of an example: before gen3_at when the score logged it, else every code rounding to t
       groupArrayIf(10)(tuple(toString(sid), t, seq_live, if(at IS NOT NULL, seq_at, seq_stored)), NOT same)
           AS examples,
       -- the session, t and the stored start's distance from the read's, in ms, of scores read from another start
       groupArrayIf(10)(tuple(toString(sid), t, s0_stored - s0_live), moved) AS moved_examples
FROM c
GROUP BY model
ORDER BY scored DESC
