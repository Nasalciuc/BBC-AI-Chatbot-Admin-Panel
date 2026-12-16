-- How sessions begin: the first events of each session, in time order, and how many sessions began that way.
-- Clicks, field changes and tech events are left out, so the path shows pages, cards, the form and the chat.
-- The order comes from sorting each session's (ts, event) pairs. A groupArray over an ORDER BY subquery kept the
-- order in every test, but ClickHouse does not promise it, and it was slower; groupArraySorted was three times
-- slower (README, part 3.6).
-- param site = bbc
-- param from = 2026-12-01
-- param to = 2026-12-08
-- param tz = UTC
-- param steps = 4
-- param top = 20
SELECT path, count() AS sessions
FROM
(
    SELECT session_id, arrayMap(x -> x.2, arraySlice(arraySort(groupArray((ts, event))), 1, {steps:UInt8})) AS path
    FROM bbc.events
    WHERE site = {site:String}
      AND category != 'tech'
      AND event NOT IN ('element_clicked', 'field_changed')
      AND ts >= toDateTime({from:Date}, {tz:String})
      AND ts < toDateTime({to:Date} + 1, {tz:String})
    GROUP BY session_id
)
GROUP BY path
ORDER BY sessions DESC, path
LIMIT {top:UInt16}
