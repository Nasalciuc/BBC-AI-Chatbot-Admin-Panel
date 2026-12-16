-- The server's health, one row per check: its value, the limit, and "ok" or "look". As bbc_admin: it reads system
-- tables. query_log and part_log are kept 30 days (server/config.d/bbc.xml), so {hours} reaches back 720 at most.
-- The data's own health (events silent, low, high, sent twice) is queries/data_health.sql. README, part 6.3.
-- Each branch names its columns: an alias of the first branch of a UNION is not seen by the others.
-- param hours = 24
SELECT name, value, limit_value, if(good, 'ok', 'look') AS verdict
FROM
(
    -- Parts in the fullest partition: inserts slow down from parts_to_delay_insert (system.merge_tree_settings) and
    -- fail at parts_to_throw_insert. A batch every 30 s makes 2,880 parts a day; merges keep them to a handful.
    SELECT 'parts_in_a_partition' AS name, toFloat64(max(c)) AS value, 300. AS limit_value, value < limit_value AS good
    FROM (SELECT count() AS c FROM system.parts WHERE active AND database = 'bbc' AND table = 'events'
          GROUP BY partition UNION ALL SELECT 0)

    UNION ALL
    -- A mutation still running an hour after it began: an erasure that has not happened.
    SELECT 'mutations_running_over_1h' AS name, toFloat64(count()) AS value, 0. AS limit_value, value <= limit_value AS good
    FROM system.mutations
    WHERE database = 'bbc' AND NOT is_done AND create_time < now() - INTERVAL 1 HOUR

    UNION ALL
    -- A mutation that failed: ClickHouse retries it, and its reason says why.
    SELECT 'mutations_failing' AS name, toFloat64(count()) AS value, 0. AS limit_value, value <= limit_value AS good
    FROM system.mutations
    WHERE database = 'bbc' AND NOT is_done AND latest_fail_reason != ''

    UNION ALL
    -- Free space on the data disk (the volume on Railway).
    SELECT 'disk_free_share' AS name, round(min(free_space / greatest(total_space, 1)), 3) AS value, 0.2 AS limit_value,
           value >= limit_value AS good
    FROM system.disks

    UNION ALL
    -- The engine's INSERTs that failed: rows that did not land (each also counted in the engine's /health).
    SELECT 'engine_inserts_failed' AS name, toFloat64(count()) AS value, 0. AS limit_value, value <= limit_value AS good
    FROM system.query_log
    WHERE event_time >= now() - toIntervalHour({hours:UInt32}) AND user = 'bbc_engine' AND query_kind = 'Insert'
      AND type IN ('ExceptionBeforeStart', 'ExceptionWhileProcessing')

    UNION ALL
    -- Questions slower than 10 s: the panel waits on them (part 4 says what to do with one).
    SELECT 'queries_over_10s' AS name, toFloat64(count()) AS value, 0. AS limit_value, value <= limit_value AS good
    FROM system.query_log
    WHERE event_time >= now() - toIntervalHour({hours:UInt32}) AND type = 'QueryFinish' AND query_kind = 'Select'
      AND user IN ('bbc_reader', 'bbc_engine') AND query_duration_ms > 10000

    UNION ALL
    -- The oldest row, in months: the TTL drops a month's part once its last row is 13 months old, so 14 at most.
    SELECT 'oldest_row_months' AS name, toFloat64(if(count() = 0, 0, dateDiff('month', min(ts), now()))) AS value,
           14. AS limit_value, value <= limit_value AS good
    FROM bbc.events
)
ORDER BY good, name
