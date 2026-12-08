-- bbc-engine: an hourly rollup of events, kept up to date by a materialized view (design, measured in module4.py).
--
-- NOT a migration: it is not in ../schema/, so no server applies it. Part 4 of ../README.md measured it and
-- decided it is not needed yet; the numbers there say when it will be. To apply it, copy it into ../schema/
-- under the next number and add the backfill to the same file, right after the view: INSERT INTO events_hourly
-- with the view's SELECT (part 4.3: a view only sees rows inserted after it exists). Migrations run at start,
-- while the server listens only on localhost, so no insert can land between the view and the backfill and be
-- counted twice. Applied by hand on a running server, the engine's inserts have to be paused first.
--
-- Why hours and not days: the panel cuts days in a time zone (UTC, New York, Chisinau). Hour rows regroup into
-- the days of any zone whose offset is whole hours; day rows would fix one zone forever.
-- Why uniqExact states: they merge exactly (part 3.1), so a day, a week or 90 days read from hours give the same
-- answer as the raw table. Plain counts use SimpleAggregateFunction(sum).
-- Erasing a visitor: the states keep the visitor's hash after the raw rows are gone. Rebuild the visitor's hours
-- (part 4.3) in the same job that erases the raw rows.

CREATE TABLE IF NOT EXISTS events_hourly
(
    site                   LowCardinality(String),
    hour                   DateTime('UTC'),
    visitors               AggregateFunction(uniqExact, UUID),
    sessions               AggregateFunction(uniqExact, UUID),
    events                 SimpleAggregateFunction(sum, UInt64),
    money_events           SimpleAggregateFunction(sum, UInt64),
    sessions_with_quote    AggregateFunction(uniqExact, UUID),
    sessions_with_contact  AggregateFunction(uniqExact, UUID)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (site, hour)
TTL hour + INTERVAL 13 MONTH DELETE
SETTINGS ttl_only_drop_parts = 1;

CREATE MATERIALIZED VIEW IF NOT EXISTS events_hourly_mv TO events_hourly AS
SELECT
    site,
    toStartOfHour(toDateTime(ts)) AS hour,
    uniqExactState(visitor_id) AS visitors,
    uniqExactState(session_id) AS sessions,
    count() AS events,
    countIf(category = 'money') AS money_events,
    uniqExactStateIf(session_id, event = 'quote_form_submitted') AS sessions_with_quote,
    uniqExactStateIf(session_id, event = 'chat_channel_given') AS sessions_with_contact
FROM events
GROUP BY site, hour;
