-- bbc-engine: the raw events, one row per event the engine accepted (version 2).
--
-- Why this shape (measured in prototype/module1.py and module2.py, numbers in ../README.md):
--   * MergeTree, PARTITION BY month: about 1M rows a month today, so a month is a few parts, and a whole
--     month leaves at once when its TTL is over (ttl_only_drop_parts: no rewriting of half-expired months).
--   * ORDER BY (site, event, toDate(ts), visitor_id, ts): almost every question names the site and one or a
--     few events over a period (funnels, daily counts, A/B reads). Without the site it still skips 95% of
--     granules, because site has two values.
--   * PROJECTION by_visitor: a visitor's timeline, sorted by visitor. It holds every small column the
--     timeline and the visit features use, so asking for one of them does not silently fall back to reading
--     the whole table. It leaves out props and event_id (props would triple the projection). Queries meant
--     for it run with SETTINGS force_optimize_projection_name = 'by_visitor', which fails instead of falling back.
--   * One codec for the table, ZSTD(1) (default_compression_codec): it also reaches the projection, which
--     ignores per-column codecs. Delta on ts saved 3% more and DoubleDelta cost 14% more, so ts has none.
--   * lag_ms instead of a second timestamp: received_at is computed from it.
--   * Repeated text is LowCardinality (page: 854 paths, campaign: 54); closed lists are Enum8; ids are UUID.
--   * The trip (route_from, route_to, cabin, passengers) has columns: top routes read 23 times less than
--     from JSON. Session context (landing URL, referrer, user agent, screen, language, time zone) goes once
--     per session, on the session_started event, not on every event: props are 61% smaller.
--   * Duplicates: the engine remembers event_id for a day; a retried INSERT carries an
--     insert_deduplication_token, which a plain MergeTree only honours with non_replicated_deduplication_window > 0.
--   * Erasing a visitor: ALTER TABLE events DELETE WHERE visitor_id = ... SETTINGS mutations_sync = 2
--     (removes the rows from disk). A lightweight DELETE works too (rebuild mode) but only hides them until a merge.
--
-- Needs ClickHouse 26.x (tested on 26.11): an older server that lacks a setting below refuses the CREATE.
-- Not applied anywhere yet: this file is the design, not a migration that has run (APPLIED: nu).

CREATE TABLE IF NOT EXISTS events
(
    event_id     UUID                                  COMMENT 'set by the SDK (UUIDv7); the key that stops duplicates',
    ts           DateTime64(3, 'UTC')                  COMMENT 'when it happened (browser clock, corrected and bounded by the engine)',
    lag_ms       Int32                                 COMMENT 'engine arrival minus ts, in ms',
    received_at  DateTime64(3, 'UTC') ALIAS ts + toIntervalMillisecond(lag_ms) COMMENT 'when the engine accepted it',
    site         LowCardinality(String)                COMMENT 'bbc | bct',
    event        LowCardinality(String)                COMMENT 'name from the event contract (registry)',
    category     Enum8('product' = 1, 'money' = 2, 'tech' = 3),
    visitor_id   UUID                                  COMMENT 'first-party cookie set by the engine',
    session_id   UUID                                  COMMENT 'set by the SDK at session start (UUIDv7)',
    page         LowCardinality(String)                COMMENT 'path only, never the query string',
    pos          LowCardinality(String)                COMMENT 'data-bbc-pos: page.section.component',
    source       LowCardinality(String)                COMMENT 'utm_source, trimmed and lower-cased by the engine',
    medium       LowCardinality(String),
    campaign     LowCardinality(String),
    device       Enum8('other' = 0, 'mobile' = 1, 'desktop' = 2, 'tablet' = 3),
    country      LowCardinality(String)                COMMENT 'ISO 3166-1 alpha-2 from the host''s geo headers; empty when unknown',
    consent      Enum8('unknown' = 0, 'granted' = 1, 'denied' = 2, 'essential' = 3),
    ab           Array(LowCardinality(String))         COMMENT 'variant ids active when it happened, stamped by the SDK',
    build        LowCardinality(String)                COMMENT 'build of the site or widget that sent it',
    route_from   LowCardinality(String)                COMMENT 'IATA code; only on trip events (search, quote), empty elsewhere',
    route_to     LowCardinality(String)                COMMENT 'IATA code; only on trip events (search, quote), empty elsewhere',
    cabin        Enum8('' = 0, 'economy' = 1, 'premium' = 2, 'business' = 3, 'first' = 4),
    passengers   UInt8,
    props        String                                COMMENT 'the rest, JSON, after the personal-data scrub',

    PROJECTION by_visitor
    (
        SELECT visitor_id, ts, session_id, event, category, page, pos, source, medium, campaign, device, country,
               consent, ab, route_from, route_to, cabin, passengers
        ORDER BY visitor_id, ts
    )
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (site, event, toDate(ts), visitor_id, ts)
TTL toDateTime(ts) + INTERVAL 13 MONTH DELETE
SETTINGS index_granularity = 8192,
         default_compression_codec = 'ZSTD(1)',
         ttl_only_drop_parts = 1,
         non_replicated_deduplication_window = 1000,
         lightweight_mutation_projection_mode = 'rebuild';
