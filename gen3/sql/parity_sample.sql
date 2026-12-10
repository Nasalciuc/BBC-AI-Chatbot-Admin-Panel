-- Read-only queries that produced parity/ (project 348558; visits that start 4-7 Dec 2026, visit_key starting '01').
-- Replace {SALT} with the private salt before running; never commit it.
-- tests/parity_data.py stops on a sample it cannot rebuild exactly: files that hold different visits, a row that is not
-- a UUIDv7 event (its uuid time is not near its timestamp; the uv column of a new raw sample says so, and the loader
-- leaves such a row out), rows of one visit that share (ts, ev) but encode differently, and two different codes in one
-- millisecond (the files keep no uuid order within one). The sample of 4-7 Dec has none of these. It has no device,
-- OS, browser or viewport per event: the loader fills them from the expected file.

-- parity/raw_events_sample.psv: every event of the sampled visits, only what the encoder reads
WITH v AS (
    SELECT $session_id AS sid, min(timestamp) AS s0
    FROM events
    WHERE timestamp >= '2026-12-04' AND timestamp < '2026-12-08'
      AND properties.$host LIKE '%businessclass%' AND person_id NOT IN COHORT 326714 AND notEmpty($session_id)
    GROUP BY sid
    HAVING substring(lower(hex(cityHash64(concat('{SALT}', toString(sid))))), 1, 2) = '01')
SELECT substring(lower(hex(cityHash64(concat('{SALT}', toString($session_id))))), 1, 12) AS k,
       toUnixTimestamp64Milli(timestamp) AS ts, event AS ev, coalesce(toString(properties.field), '') AS fld,
       coalesce(toString(properties.$event_type), '') AS et, coalesce(toString(properties.empty_press), '') AS ep,
       coalesce(toString(properties.fields), '') AS fls, coalesce(toString(properties.trigger), '') AS tr,
       if(position(elements_chain, 'form.qf') > 0, 1, 0) AS fq, if(position(elements_chain, 'bbc-widget') > 0, 1, 0) AS wg,
       substring(toString(uuid), 15, 1) AS uv   -- the uuid version ('7' from posthog-js); the files in parity/ predate it
FROM events
WHERE timestamp >= '2026-11-12' AND timestamp < '2026-12-10' AND $session_id IN (SELECT sid FROM v)
ORDER BY k, ts, ev, toString(uuid);
-- toString(uuid) breaks ties as the clock sample below does, so the two files pair row by row. The files in parity/ were
-- taken without it; in their two groups of rows that share (k, ts, ev), the rows encode the same, so their order
-- changes nothing.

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
    WHERE timestamp >= '2026-11-12' AND timestamp < '2026-12-10' AND $session_id IN (SELECT sid FROM v))
GROUP BY sid
ORDER BY k;

-- parity/entry_urls_sample.psv: the entry URL as full_visits_browser_clock.sql reads it (url0): argMin of
--   properties.$current_url by toString(uuid) over the visit's events on a businessclass host with a UUIDv7 id, with the
--   values of gclid, gbraid, wbraid, msclkid and fbclid replaced by 'redacted' before saving (only their presence is a
--   feature). The file in parity/ was taken with argMin by timestamp; for its 31 visits both give the same URL (the
--   entry fields of the Python and JS tests match the export on all 31).

-- parity/browser_clock_expected_sample.psv: sql/full_visits_browser_clock.sql with the s CTE limited to 4-7 Dec and to
--   AND substring(lower(hex(cityHash64(concat('{SALT}', toString($session_id))))), 1, 2) = '01',
--   plus the column v.u0, saved as s0_ms (its first 48 bits). The file in parity/ was taken when one CTE picked the
--   visits and started them inside the window; none of its 31 visits began before 4 Dec, so the two give the same.
