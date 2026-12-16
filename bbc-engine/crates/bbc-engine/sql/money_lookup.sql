-- Whether bbc.events holds this money event already (src/sink.rs, Sink::exists): a write ClickHouse took whose
-- answer was lost comes back as the page's retry, maybe days later and with another time, since the checks give an
-- event older than 7 days its arrival's (bbc-core check.rs, MAX_PAST_MS). So no time bounds it (CodeRabbit #321): the
-- sort key's first two columns find the event's granules in every month the table keeps, and the id picks it out.
-- The engine sends it as it is (bbc.events replaced by ENGINE_TABLE); the CI job clickhouse runs it against the
-- server, with force_primary_key (tests/check_server.py, check_engine_rows).
SELECT count() > 0
FROM bbc.events
WHERE site = {site:String} AND event = {event:String} AND event_id = {id:UUID}
FORMAT TSV
