-- One row per session, for training and checking models: how the visit began, what it did and how it ended.
-- Read it as Parquet straight from the server (FORMAT Parquet at the end). Measured on 140,659 sessions (README,
-- part 5.4): Parquet is the smallest file (6.8 MB; CSV 30 MB, JSON 55 MB), pandas gets the types back (times with
-- their zone, UUIDs, lists, booleans), and a file cut short does not open, while a CSV or JSON file cut at the end
-- of a row opens without an error, with rows missing.
-- device goes out as text and the flags as Bool, so pandas gets neither bytes nor 0/1.
-- The landing fields come together from the session's first event, in one argMin. Two events in the same
-- millisecond are told apart by event_id, so exporting the same events again always picks the same row.
-- A session that crosses the edge of the period keeps only the events inside it.
-- The session's visitor is the cookie's only when every event of the session carries it. In a session where consent
-- was given or withdrawn, some events have no visitor (their visitor_id is the session's id): it goes as the
-- session's alone, so no event given without consent is tied to the visitor, and the same events always give the
-- same visitor.
-- param site = bbc
-- param from = 2026-12-01
-- param to = 2026-12-08
-- param tz = UTC
SELECT
    session_id,
    visitor AS visitor_id,
    started,
    landing.1 AS landing_page,
    landing.2 AS source,
    landing.3 AS medium,
    landing.4 AS device,
    landing.5 AS country,
    landing.6 AS ab,
    events,
    pages,
    duration_ms,
    card_shown,
    card_engaged,
    quote_level,
    gave_contact
FROM
(
    SELECT
        session_id,
        if(min(visitor_id) = max(visitor_id), min(visitor_id), session_id) AS visitor,
        min(ts) AS started,
        argMin((page, source, medium, toString(device), country, ab), (toUnixTimestamp64Milli(ts), event_id)) AS landing,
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
)
ORDER BY started, session_id
