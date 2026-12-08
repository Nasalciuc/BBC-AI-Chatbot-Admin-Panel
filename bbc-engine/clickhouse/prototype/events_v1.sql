-- FROZEN: events v1 exactly as part 1 measured it (module1.py and module2.py read this file).
-- The live design is ../schema/001_events.sql. Do not edit this copy.
--
-- bbc-engine: the raw events, one row per event the engine accepted (version 1).
--
-- Why this shape (measured in prototype/module1.py, numbers in ../README.md):
--   * MergeTree, PARTITION BY month: about 1M rows a month today, so a month is a few parts, not thousands,
--     and a whole month can be dropped at once when its TTL is over.
--   * ORDER BY (site, event, toDate(ts), visitor_id, ts): almost every question we ask names the site and one
--     or a few events over a period (funnels, daily counts, A/B reads). That order lets the sparse index skip
--     everything else. A visitor's timeline (the features the models need) goes through the projection
--     by_visitor, which keeps a narrow copy sorted by visitor.
--   * Repeated text (site, event, pos, source, build) is LowCardinality; closed lists are Enum8; ids are UUID
--     (16 bytes, not 36 characters of text). Whatever is not a column stays in props, compressed with ZSTD.
--   * Duplicates are stopped before the insert (the engine remembers event_id for a day) and on a retried
--     batch (insert_deduplication_token), not by a Replacing engine: the table stays append-only.
--
-- Not applied anywhere yet: this file is the design, not a migration that has run (APPLIED: nu).

CREATE TABLE IF NOT EXISTS events
(
    event_id     UUID                                  COMMENT 'set by the SDK (UUIDv7); the key that stops duplicates',
    ts           DateTime64(3, 'UTC')                  COMMENT 'when it happened (browser clock, corrected by the engine)',
    received_at  DateTime64(3, 'UTC') DEFAULT now64(3) COMMENT 'when the engine accepted it',
    site         LowCardinality(String)                COMMENT 'bbc | bct',
    event        LowCardinality(String)                COMMENT 'name from the event contract (registry)',
    category     Enum8('product' = 1, 'money' = 2, 'tech' = 3),
    visitor_id   UUID                                  COMMENT 'first-party cookie set by the engine',
    session_id   UUID,
    page         String                                COMMENT 'path only, never the query string',
    pos          LowCardinality(String)                COMMENT 'data-bbc-pos: page.section.component',
    source       LowCardinality(String)                COMMENT 'utm_source, trimmed and lower-cased by the engine',
    medium       LowCardinality(String),
    campaign     String,
    device       Enum8('other' = 0, 'mobile' = 1, 'desktop' = 2, 'tablet' = 3),
    country      LowCardinality(String)                COMMENT 'ISO 3166-1 alpha-2, from the host''s geo headers',
    consent      Enum8('unknown' = 0, 'granted' = 1, 'denied' = 2, 'essential' = 3),
    ab           Array(LowCardinality(String))         COMMENT 'variant ids active when it happened, stamped by the SDK',
    build        LowCardinality(String)                COMMENT 'build of the site or widget that sent it',
    props        String COMMENT 'everything else, JSON, after the personal-data scrub' CODEC(ZSTD(3)),

    PROJECTION by_visitor
    (
        SELECT visitor_id, ts, session_id, event, category, page, pos
        ORDER BY visitor_id, ts
    )
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (site, event, toDate(ts), visitor_id, ts)
TTL toDateTime(ts) + INTERVAL 13 MONTH DELETE
SETTINGS index_granularity = 8192;
