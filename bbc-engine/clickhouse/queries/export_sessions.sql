-- One row per session, for training and checking models: how the visit began, what it did and how it ended.
-- Read it as Parquet straight from the server (FORMAT Parquet at the end). Measured on 140,659 sessions (README,
-- part 5.4): Parquet is the smallest file (6.8 MB; CSV 30 MB, JSON 55 MB), pandas gets the types back (times with
-- their zone, UUIDs, lists, booleans), and a file cut short does not open, while a CSV or JSON file cut at the end
-- of a row opens without an error, with rows missing.
-- device goes out as text and the flags as Bool, so pandas gets neither bytes nor 0/1.
-- A session that crosses the edge of the period keeps only the events inside it.
-- param site = bbc
-- param from = 2026-12-01
-- param to = 2026-12-08
-- param tz = UTC
SELECT
    session_id,
    any(visitor_id) AS visitor_id,
    min(ts) AS started,
    argMin(page, ts) AS landing_page,
    argMin(source, ts) AS source,
    argMin(medium, ts) AS medium,
    toString(argMin(device, ts)) AS device,
    argMin(country, ts) AS country,
    argMin(ab, ts) AS ab,
    count() AS events,
    countIf(event = 'page_viewed') AS pages,
    dateDiff('millisecond', min(ts), max(ts)) AS duration_ms,
    toBool(countIf(event = 'proactive_shown') > 0) AS card_shown,
    toBool(countIf(event = 'proactive_engaged') > 0) AS card_engaged,
    windowFunnel(1800000)(toUInt64(toUnixTimestamp64Milli(ts)),
        event = 'quote_form_opened', event = 'quote_form_submitting', event = 'quote_form_submitted') AS quote_level,
    toBool(countIf(event = 'chat_channel_given') > 0) AS gave_contact
FROM bbc.events
WHERE site = {site:String}
  AND ts >= toDateTime({from:Date}, {tz:String})
  AND ts < toDateTime({to:Date} + 1, {tz:String})
GROUP BY session_id
ORDER BY started, session_id
