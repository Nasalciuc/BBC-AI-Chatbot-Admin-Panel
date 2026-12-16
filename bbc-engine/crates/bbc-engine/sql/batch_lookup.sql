-- Which rows of a batch tried before bbc.events holds already (src/sink.rs, Sink::existing), each by its own copy:
-- the id with the ts and lag_ms it came with, so the moment it reached the engine (received_at). A write ClickHouse
-- took whose answer was lost holds those copies. A copy of the same event that an earlier request brought does not:
-- the page sent the event again a day on, after the engine had forgotten its id, and that copy came at another time.
-- It is not this row, and it must not stand for the batch, whose other rows would then never go (CodeRabbit #321).
-- The ts bounds keep the read to the batch's days. The engine puts in place of COPIES one ('<event_id>', '<ts>',
-- <lag_ms>) a row, between commas, for at most LOOKUP_IDS rows, and sends the rest as it is (bbc.events replaced by
-- ENGINE_TABLE); the CI job clickhouse fills it the same way and runs it against the server (tests/check_server.py,
-- check_batch_lookup).
SELECT toString(event_id)
FROM bbc.events
WHERE ts >= {oldest:DateTime64(3, 'UTC')}
  AND ts <= {newest:DateTime64(3, 'UTC')}
  AND (event_id, ts, lag_ms) IN (COPIES)
FORMAT TSV
