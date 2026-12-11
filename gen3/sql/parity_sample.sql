-- Read-only queries that produced parity/ (project 348558; visits that start 4-7 Dec 2026, visit_key starting '01').
-- Replace {SALT} with the private salt before running; never commit it.
-- tests/parity_data.py stops on a sample it cannot rebuild exactly: files that hold different visits, a row that is not
-- a UUIDv7 event (its uuid time is not near its timestamp; the uv column of a new raw sample says so, and the loader
-- leaves such a row out), rows of one visit that share (ts, ev) but encode differently, and two different codes in one
-- millisecond (the files keep no uuid order within one). The sample of 4-7 Dec has none of these. It has no device,
-- OS, browser or viewport per event: the loader copies them from the expected file into every event, and
-- test_browser_clock_parity.py reports them as copied, not compared; a new raw sample has them per event (dev, os, br,
-- vw), and the loader reads each event's own (CodeRabbit #321). It has no host per event either: the loader gives
-- every event its entry URL's host, which gives all 31 starts the export has; a new raw sample has the host column, and
-- the loader uses each event's own.

-- parity/raw_events_sample.psv: every event of the sampled visits, only what the encoder reads
-- The visits are picked as the expected export picks them (full_visits_browser_clock.sql, s): by a businessclass event
-- with a UUIDv7 id that is not gen3_*, so the files hold the same visits; s0 stays the earliest businessclass event of
-- any kind, and the reads below keep every event, a UUIDv4 one too, which the uv column marks (CodeRabbit #321). Of the
-- 10,841 sessions with a businessclass event of 4-7 Dec, none lacks such an event (counted on 10 Dec), so the sample in
-- parity/ is the same.
WITH v AS (
    SELECT $session_id AS sid, min(timestamp) AS s0
    FROM events
    WHERE timestamp >= '2026-12-04' AND timestamp < '2026-12-08'
      AND properties.$host LIKE '%businessclass%' AND person_id NOT IN COHORT 326714 AND notEmpty($session_id)
    GROUP BY sid
    HAVING substring(lower(hex(cityHash64(concat('{SALT}', toString(sid))))), 1, 2) = '01'
       AND countIf(substring(toString(uuid), 15, 1) = '7' AND NOT startsWith(event, 'gen3_')) > 0)
SELECT k, ts, ev, fld, et, ep, fls, tr, fq, wg, uv, host, dev, os, br, vw
FROM (
    SELECT substring(lower(hex(cityHash64(concat('{SALT}', toString($session_id))))), 1, 12) AS k,
           toUnixTimestamp64Milli(timestamp) AS ts, event AS ev, coalesce(toString(properties.field), '') AS fld,
           coalesce(toString(properties.$event_type), '') AS et, coalesce(toString(properties.empty_press), '') AS ep,
           coalesce(toString(properties.fields), '') AS fls, coalesce(toString(properties.trigger), '') AS tr,
           if(position(elements_chain, 'form.qf') > 0, 1, 0) AS fq,
           if(position(elements_chain, 'bbc-widget') > 0, 1, 0) AS wg,
           -- the uuid version ('7' from posthog-js); the files in parity/ predate it
           substring(toString(uuid), 15, 1) AS uv,
           -- the event's own host (an event on another host neither starts the visit nor gives its fields); the files
           -- predate it
           coalesce(toString(properties.$host), '') AS host,
           -- the event's own first-event fields, read from its start event as the export reads them; the files predate
           -- them
           coalesce(toString(properties.$device_type), '') AS dev, coalesce(toString(properties.$os), '') AS os,
           coalesce(toString(properties.$browser), '') AS br, coalesce(toString(properties.$viewport_width), '') AS vw,
           toString(uuid) AS us, $session_id AS sid
    FROM events
    WHERE timestamp >= '2026-11-12' AND timestamp < '2026-12-12' AND $session_id IN (SELECT sid FROM v)
    ORDER BY us, ts, ev, sid, fld, et, ep, fls, tr, fq, wg, host, dev, os, br, vw
    LIMIT 1 BY us)   -- one row of each uuid: the rule in the comment below
ORDER BY k, ts, ev, us;
-- One row of each uuid, as the expected export keeps (LIMIT 1 BY uuid, full_visits_browser_clock.sql): PostHog can
-- hold two rows of one event until its merges run, and the loader would rebuild two events of them. Both reads keep the
-- same row, by a rule of their own: the earliest timestamp, then the least event name, then the least session id, then
-- (here) the least of the other fields the file holds, compared in that order; rows equal in all of them give the same
-- line, whichever is kept. The session id comes before the other fields, as in the clock read: two copies of one event
-- in two sessions would else leave the event in one session's line and its clock in the other's (CodeRabbit #321).
-- The export keeps the first copy its query meets, which no rule fixes: an event whose copies differ in a field the
-- encoder reads can still differ between the sample and the export, and the parity check then shows that visit
-- (CodeRabbit #321). The files in parity/ were taken before this rule; every visit in them rebuilds as the export has
-- it, so no coded event is in them twice.
-- us (toString(uuid)) breaks ties as the clock sample below does, so the two files pair row by row. The files in
-- parity/ were taken without it; in their two groups of rows that share (k, ts, ev), the rows encode the same, so their
-- order changes nothing. Both reads stop where the expected export's do (full_visits_browser_clock.sql reads events up to
-- 12 Dec), so a regenerated sample holds every event the export holds (CodeRabbit #321). The files in parity/ were read
-- up to 10 Dec: their latest event is of 7 Dec 22:15 UTC, so the two bounds give the same rows.

-- parity/visit_starts_sample.psv: s0 of the server-time export (PostHog timestamp):
--   the v CTE above, selecting visit_key and toUnixTimestamp64Milli(s0) AS s0_ms

-- parity/raw_events_clock_sample.psv: uuid time minus timestamp for each event, in (timestamp, event, uuid) order
WITH v AS (<the v CTE above>)
SELECT substring(lower(hex(cityHash64(concat('{SALT}', toString(sid))))), 1, 12) AS k,
       arrayStringConcat(arrayMap(x -> toString(x.4), arraySort(x -> (x.1, x.2, x.3), groupArray(tuple(ts, e, us, d)))), ' ') AS uuid_minus_timestamp_ms
FROM (
    SELECT $session_id AS sid, toUnixTimestamp64Milli(timestamp) AS ts, event AS e, toString(uuid) AS us,
           toInt64(reinterpretAsUInt64(reverse(unhex(substring(replaceAll(toString(uuid), '-', ''), 1, 12))))) - toUnixTimestamp64Milli(timestamp) AS d
    FROM events
    WHERE timestamp >= '2026-11-12' AND timestamp < '2026-12-12' AND $session_id IN (SELECT sid FROM v)
    -- the row of each uuid the raw read keeps: the earliest timestamp, the least event name, the least session id
    ORDER BY us, ts, e, sid
    LIMIT 1 BY us)
GROUP BY sid
ORDER BY k;

-- parity/entry_urls_sample.psv: the entry URL as full_visits_browser_clock.sql reads it (url0): the $current_url of the
--   visit's first event on a businessclass host with a UUIDv7 id (smallest toString(uuid); argMin over a tuple, so an
--   event without one gives an empty URL), with the values of gclid, gbraid, wbraid, msclkid and fbclid replaced by
--   'redacted' before saving (only their presence is a feature), then every parameter but utm_source, utm_campaign,
--   gclid and msclkid removed, those kept in their order and as written: the entry fields read no other, and the
--   search form's parameters hold the visitor's itinerary (CodeRabbit #321). Check that the entry fields of each URL
--   are the same before and after (gen3_features.entry_from_url). The file in parity/ was taken with argMin of the bare
--   value by timestamp; for its 31 visits both give the same URL (the entry fields of the Python and JS tests match the
--   export on all 31).

-- parity/browser_clock_expected_sample.psv: sql/full_visits_browser_clock.sql with the s CTE limited to 4-7 Dec and to
--   AND substring(lower(hex(cityHash64(concat('{SALT}', toString($session_id))))), 1, 2) = '01',
--   plus the column v.u0, saved as s0_ms (its first 48 bits). The file in parity/ was taken when one CTE picked the
--   visits and started them inside the window; none of its 31 visits began before 4 Dec, so the two give the same.
