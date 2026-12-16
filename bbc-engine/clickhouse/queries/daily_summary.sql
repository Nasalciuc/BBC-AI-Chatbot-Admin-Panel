-- One site, day by day: visitors, sessions, events, and the sessions that reached the money steps.
-- For the admin panel's daily table and the morning digest. The days are cut in the time zone given.
-- Exact distinct counts (uniqExact): over 90 days they took as long as uniq (26 ms against 27) and never drift.
-- uniq was exact on every day (its sample holds up to 65,536 hashes) but 0.65% off over 90 days; uniqHLL12 was up
-- to 3% off on a day (README, part 3.1).
-- param site = bbc
-- param from = 2026-12-01
-- param to = 2026-12-08
-- param tz = UTC
SELECT
    toDate(ts, {tz:String}) AS day,
    uniqExact(visitor_id) AS visitors,
    uniqExact(session_id) AS sessions,
    count() AS events,
    countIf(category = 'money') AS money_events,
    uniqExactIf(session_id, event = 'quote_form_submitted') AS sessions_with_quote,
    uniqExactIf(session_id, event = 'chat_channel_given') AS sessions_with_contact
FROM bbc.events
WHERE site = {site:String}
  AND ts >= toDateTime({from:Date}, {tz:String})
  AND ts < toDateTime({to:Date} + 1, {tz:String})
GROUP BY day
ORDER BY day
