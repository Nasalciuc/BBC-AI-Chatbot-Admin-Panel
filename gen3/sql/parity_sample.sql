-- Read-only queries that produced parity/ (project 348558; visits that start 4-7 Dec 2026, visit_key starting '01').
-- Replace {SALT} with the private salt before running; never commit it.
-- Every date bound is an instant in UTC, as in full_visits_browser_clock.sql, which says why (CodeRabbit #321).
-- tests/parity_data.py stops on a sample it cannot rebuild exactly: files that hold different visits, a row that is not
-- a UUIDv7 event (its uuid time is not near its timestamp; the uv column of a new raw sample says so, and the loader
-- leaves such a row out), rows of one visit that share (ts, ev) but encode differently (unless the raw file numbers
-- its rows, rn, below), and two different codes in one millisecond at or after the visit's start (the files keep no
-- uuid order within one; before the start the export counts no code). The
-- sample of 4-7 Dec has none of these. It has no device, OS, browser or viewport per event: the loader copies them
-- from the expected file into every event, and test_browser_clock_parity.py reports them as copied, not compared; a
-- new raw sample has them per event (dev, os, br, vw), and the loader reads each event's own (CodeRabbit #321). It has
-- no host per event either: the loader gives every event its entry URL's host, which gives all 31 starts the export
-- has; a new raw sample has the host column, and the loader uses each event's own.

-- parity/raw_events_sample.psv: every event of the sampled visits, only what the encoder reads
-- The events are read once (c), one row of each uuid by the rule below, chosen among the uuid's rows of every session
-- (pu names the uuids, by the sampled sessions' events), and the visits picked from those rows (v) as
-- the expected export picks them (full_visits_browser_clock.sql, s): by a businessclass event with a UUIDv7 id that is
-- not gen3_*, so the files hold the same visits; s0 stays the earliest businessclass event of any kind but gen3_*, and
-- the reads keep every event that is not gen3_*, a UUIDv4 one too, which the uv column marks (CodeRabbit #321). The
-- gen3_* rows are left out before one row of each uuid is chosen, as the export leaves them out (ev): a gen3_scored
-- row sharing a uuid with a later quote_field_focus row was kept here, and the replay, which drops gen3_* events, lost
-- the focus code the export keeps (CodeRabbit #321). The files are written from c alone,
-- the visits too: a session whose copy of an event is not the row kept is no visit for that event, so no visit is
-- listed without the rows that make it, as two sessions holding copies of one event would else be, one of them with
-- none (CodeRabbit #321). Of the 10,841 sessions with a businessclass event of 4-7 Dec, none lacks such an event
-- (counted on 10 Dec), no event of the 10 Dec export's visits is in two sessions, and no event of the 4-7 Dec sessions
-- has a row in another session (counted on 11 Dec), so the sample in parity/ is the same: run on 11 Dec with a
-- stand-in for the salt, these two reads and the ones before gave the same rows (a checksum over each file, no row
-- read out). The test cohort is left out by session (p): a session with an event of a person in it, in the reads, is
-- no sample session, even with a businessclass event of another person. The export starts a visit only at an event
-- of a person outside the cohort (full_visits_browser_clock.sql, e_open), and the files carry no cohort per event, so
-- the replay could start such a session at the cohort's event, before the export's start, and every later event the
-- export counts would be counted from the wrong start; leaving the session out of every file keeps the files the same
-- visits, and removes no later event of a session the sample keeps (CodeRabbit #321). The expected export is taken
-- on the same sessions (below). Of the 10,841 sessions with a businessclass event of 4-7 Dec by a person outside the
-- cohort, none has an event of a person in it in the reads (counted on 12 Dec, no row read out), so the sample in
-- parity/ is the same.
-- The visits are those of the expected export, by its own rules (full_visits_browser_clock.sql), so the files hold
-- the same visit keys (tests/parity_data.py refuses others) (CodeRabbit #321): a session is picked by a raw row of
-- 4-7 Dec, any copy, on a businessclass host, by a person outside the cohort, a UUIDv7 event that is not gen3_* (the
-- export's s, p below), and is a visit once one of its kept rows (c), of any date the reads hold, is on a
-- businessclass host, a UUIDv7 event that is not gen3_*, captured before the export's cutoff (the export's eu and v,
-- v below). A session whose only qualifying row of 4-7 Dec is a copy kept in another session, with a kept start of
-- 3 Dec, is a visit of the export, and of the sample; before, the sample asked for a kept row of 4-7 Dec, and left it
-- out. s0 is the earliest kept businessclass row of the session, of any kind and of any date the reads hold, as the
-- export's start can come before 4 Dec. The files in parity/ were taken with the window's kept rows: none of their 31
-- visits has a businessclass event before 4 Dec, so the two give the same. The cutoff in v is the export's own figure
-- (eu, ms): change the two together. tests/test_browser_clock_parity.py stops when they differ, as a visit whose only
-- such row falls between them is in one file and not the other, and the loader refuses the files (CodeRabbit #321,
-- round 48).
WITH p AS (
    SELECT $session_id AS sid
    FROM events
    WHERE timestamp >= toDateTime('2026-11-12 00:00:00', 'UTC') AND timestamp < toDateTime('2026-12-12 00:00:00', 'UTC') AND notEmpty($session_id)
      AND substring(lower(hex(cityHash64(concat('{SALT}', toString($session_id))))), 1, 2) = '01'
    GROUP BY sid
    HAVING countIf(timestamp >= toDateTime('2026-12-04 00:00:00', 'UTC') AND timestamp < toDateTime('2026-12-08 00:00:00', 'UTC')
                   AND properties.$host LIKE '%businessclass%' AND person_id NOT IN COHORT 326714
                   AND substring(toString(uuid), 15, 1) = '7' AND NOT startsWith(event, 'gen3_')) > 0
       AND countIf(person_id IN COHORT 326714) = 0),
pu AS (
    SELECT DISTINCT uuid AS u
    FROM events
    WHERE timestamp >= toDateTime('2026-11-12 00:00:00', 'UTC') AND timestamp < toDateTime('2026-12-12 00:00:00', 'UTC') AND $session_id IN (SELECT sid FROM p)),
c AS (
    SELECT substring(lower(hex(cityHash64(concat('{SALT}', toString($session_id))))), 1, 12) AS k,
           toUnixTimestamp64Milli(timestamp) AS ts, event AS ev, coalesce(toString(properties.field), '') AS fld,
           coalesce(toString(properties.$event_type), '') AS et, coalesce(toString(properties.empty_press), '') AS ep,
           coalesce(toString(properties.fields), '') AS fls, coalesce(toString(properties.trigger), '') AS tr,
           -- whether the event has a trigger, an empty one too: proactive_shown with trigger "" is "P", with none no
           -- code, and `tr` holds "" for both (parity_data.trigger_of); the files in parity/ predate it (CodeRabbit #321)
           if(properties.trigger IS NOT NULL, 1, 0) AS trp,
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
           -- the rest of what the export reads of the row it keeps, its country, timezone, URL and person, only to keep
           -- the row it keeps: no file below holds them (CodeRabbit #321)
           coalesce(toString(properties.$geoip_country_code), '') AS cc,
           coalesce(toString(properties.$timezone), '') AS tz, coalesce(toString(properties.$current_url), '') AS cur,
           toString(person_id) AS pid,
           toString(uuid) AS us, $session_id AS sid, timestamp AS t
    FROM events
    WHERE timestamp >= toDateTime('2026-11-12 00:00:00', 'UTC') AND timestamp < toDateTime('2026-12-12 00:00:00', 'UTC') AND uuid IN (SELECT u FROM pu)
      AND NOT startsWith(event, 'gen3_')
    ORDER BY us, t, ev, sid, fld, et, ep, fls, tr, trp, fq, wg, host, dev, os, br, vw, cc, tz, cur, pid
    LIMIT 1 BY us),   -- one row of each uuid: the rule in the comment below
v AS (
    SELECT sid, minIf(t, host LIKE '%businessclass%') AS s0
    FROM c
    WHERE sid IN (SELECT sid FROM p)
    GROUP BY sid
    HAVING countIf(host LIKE '%businessclass%' AND uv = '7' AND NOT startsWith(ev, 'gen3_')
                   AND reinterpretAsUInt64(reverse(unhex(substring(replaceAll(us, '-', ''), 1, 12)))) < 1796893200000)
           > 0)
SELECT k, ts, ev, fld, et, ep, fls, tr, trp, fq, wg, uv, host, dev, os, br, vw,
       -- the row's number in its visit, in the clock file's order (timestamp, event, uuid): tests/parity_data.py pairs
       -- each row with its offset by it, rows that share a timestamp and an event too, which it refuses in files
       -- without it, as their order could be the other one's; the files in parity/ predate it (CodeRabbit #321)
       row_number() OVER (PARTITION BY sid ORDER BY ts, ev, us) AS rn,
       -- the row's uuid time minus its timestamp, read with the row: parity/raw_events_clock_sample.psv is written
       -- from this column (below), not from a second read, which a copy of an event arrived between the two could
       -- make keep another row of its uuid, with another offset, and no fewer rows (CodeRabbit #321); the files in
       -- parity/ predate it
       toInt64(reinterpretAsUInt64(reverse(unhex(substring(replaceAll(us, '-', ''), 1, 12))))) - ts AS d
FROM c
WHERE sid IN (SELECT sid FROM v)
ORDER BY k, ts, ev, us;
-- One row of each uuid, as the expected export keeps one (full_visits_browser_clock.sql, ev): PostHog can hold two rows
-- of one event until its merges run, and the loader would rebuild two events of them. Both keep the same row, among the
-- rows that are not gen3_*, by one rule: the earliest timestamp, then the least event name, then the least session id,
-- then the least of the other fields the file holds, compared in that order, the export ordering by the same fields
-- (CodeRabbit #321), then the least country, timezone, URL and person, which the export reads of the row and no file
-- here holds (CodeRabbit #321); rows equal in all of them give the same line, whichever is kept.
-- The timestamp is compared whole (t), as the export compares it, not as the milliseconds the file holds (ts): two
-- rows of one uuid in the same millisecond, the earlier in its microseconds in session z, the later in session a,
-- kept a's here and z's in the export (CodeRabbit #321).
-- The session id comes before the other fields: two copies of one event in two sessions would else leave the event in
-- one session's line and its clock in the other's (CodeRabbit #321). The row is chosen among the uuid's rows of every
-- session, the sampled sessions kept only after it (v), as the export chooses it (full_visits_browser_clock.sql, eu,
-- ev): a copy in a sampled session never stands in for a row the rule keeps in another (CodeRabbit #321). Two copies
-- alike up to the session id that differ in a field the encoder reads can still give the sample and the export
-- different codes, and the parity check then shows that visit (CodeRabbit #321): of the 774,260 event rows of the 10
-- Dec export's visits, 8 are a second copy of an event, none different in a field the export reads (counted on 11 Dec).
-- The files in parity/ were taken before this rule; every visit in them rebuilds as the export has it, so no coded
-- event is in them twice. us (toString(uuid)) breaks ties as rn and the clock file's order do (below), so the two
-- files pair row by row. The files in parity/ were taken without it; in their two groups of rows that share (k, ts,
-- ev), the rows encode the same, so their order changes nothing. The raw read, and the clock file written from it,
-- stop where the expected export's do
-- (full_visits_browser_clock.sql reads events up to 12 Dec), so a regenerated sample holds every event the export holds
-- (CodeRabbit #321). The files in parity/ were read up to 10 Dec: their latest event is of 7 Dec 22:15 UTC, so the two
-- bounds give the same rows. Of those, the export leaves out each event captured at or after its cutoff by uuid time
-- (10 Dec 09:00 UTC, eu), though its `timestamp` is before it: the raw and clock files keep such an event, for the
-- server-time replay, and tests/parity_data.py leaves it out of the browser-clock replay once it has paired each row
-- with its offset, by the cutoff it reads from full_visits_browser_clock.sql; one captured a millisecond before the
-- cutoff stays (CodeRabbit #321).

-- parity/visit_starts_sample.psv: s0 of the server-time export (PostHog timestamp):
--   the p, pu, c and v CTEs above, selecting visit_key (the salted key of v.sid, as k) and
--   toUnixTimestamp64Milli(s0) AS s0_ms from v

-- parity/raw_events_clock_sample.psv: uuid time minus timestamp for each event, in (timestamp, event, uuid) order,
--   one line per visit (k|uuid_minus_timestamp_ms, the offsets joined by single spaces): not read again, but written
--   from the raw file's d column, each visit's rows in their rn order, so the two files are of one read
--   (python -I tests/parity_data.py clock <the sample's folder>; tests/parity_data.py refuses a clock file that is
--   not that column where the raw file has it) (CodeRabbit #321). The files in parity/ predate the column: their clock
--   file was a second read of the same CTEs, grouped by visit, and all 31 of their visits rebuild as the export has
--   them (tests/test_browser_clock_parity.py).

-- parity/entry_urls_sample.psv: the entry URL as full_visits_browser_clock.sql reads it (url0), for each visit v keeps
--   (above): the $current_url of the visit's first event on a businessclass host with a UUIDv7 id that is not gen3_*
--   (smallest toString(uuid); argMin over a tuple, so an event without one gives an empty URL), the export's own
--   predicate: a gen3_scored event before the first pageview gives no URL (CodeRabbit #321). It is taken from the
--   expected export's own read (below), its column v.url0, never from a query of its own: two queries over live data
--   could each find another start row, a copy of the start event with an earlier timestamp arriving between them, and
--   the replay's entry fields, built from this URL, then differed from the expected file's, a sound replay refused
--   (CodeRabbit #321, round 49). Before saving, each nonempty value of gclid, gbraid, wbraid,
--   msclkid and fbclid is replaced by 'redacted' (only its presence is a feature; an empty one stays empty, as
--   has_gclid reads it: CodeRabbit #321), then every parameter but utm_source, utm_campaign, gclid and msclkid
--   removed, those kept in their order and as written: the entry fields read no other, and the search form's
--   parameters hold the visitor's itinerary (CodeRabbit #321). Check that the entry fields of each URL are the same
--   before and after (gen3_features.entry_from_url). A visit whose entry URL, whole or in any part (a second
--   utm_campaign, a fragment with no '=' too), or whose expected entry fields (its path, utm_source or utm_campaign)
--   hold a value that looks like personal data (an email address, a phone number: gen3_features.looks_personal), is
--   left out of every file of the sample, the four others too, before any is saved: such values are never committed,
--   and tests/parity_data.py refuses files that hold one, naming the field (first_url for the URL), not the value
--   (CodeRabbit #321). Ordinary campaigns and the replaced click ids stay as they are. The file in parity/
--   was taken with argMin of the bare value by timestamp; for its 31 visits both give the same URL (the entry fields of
--   the Python and JS tests match the export on all 31).

-- The raw file (and the clock file, written from it) and the expected file below are two reads, each keeping one row of
-- a uuid by the same rule. A copy of an event that arrives between them, with an earlier timestamp and another field
-- (field phone where the raw read kept email, say), is kept by the later read alone: the visit keys still match, the
-- replay encodes its input right (Fe), and the sequences differ (Fp). PostHog offers no shared snapshot to the two
-- reads, so take them one after the other, and on a sequence difference make every file of the sample again, from
-- reads taken together, before reading it as a fault of the encoder (CodeRabbit #321, round 50).
-- parity/browser_clock_expected_sample.psv: sql/full_visits_browser_clock.sql with the s CTE limited to 4-7 Dec and to
--   the sessions p keeps: the p CTE above put first, and s given
--   AND $session_id IN (SELECT sid FROM p),
--   which holds the salt's '01' and leaves out a session with an event of a person in the test cohort, as every file
--   of the sample does (CodeRabbit #321), plus the column v.u0, saved as s0_ms (its first 48 bits), and the column
--   v.url0, saved apart as the entry URL file (above), from this same read, then left out of this file. Save only the
--   columns the file in parity/ has (visit_key, s0_ms, site, start_unix, device, os, browser, viewport_width,
--   utm_source, utm_campaign, has_gclid, has_msclkid, landing_path, seq_tokens_n, sequence_from_start, t_exit_s):
--   utm_medium, which the export selects and no reader of the sample needs, is left out, as the entry URL leaves it
--   out; tests/parity_data.py refuses a utm_ field that looks like personal data, utm_medium too (CodeRabbit #321).
--   The file in parity/ was taken when one CTE picked the visits and started them inside the window; none of its 31
--   visits began before 4 Dec, so the two give the same.
