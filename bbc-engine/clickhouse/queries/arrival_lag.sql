-- How late events reach the engine (its arrival time minus the event's time), day by day, as exact quantiles.
-- quantileTiming would report every delay over 30 s as 30000 ms, and our tail runs to two days; quantile
-- samples and can answer differently on the same data (README, part 3.5).
-- param site = bbc
-- param from = 2026-12-01
-- param to = 2026-12-08
-- param tz = UTC
SELECT
    toDate(ts, {tz:String}) AS day,
    count() AS events,
    quantilesExact(0.5, 0.95, 0.99)(lag_ms) AS lag_ms_p50_p95_p99,
    countIf(lag_ms > 300000) AS later_than_5_min,
    max(lag_ms) AS latest_ms
FROM bbc.events
WHERE site = {site:String}
  AND ts >= toDateTime({from:Date}, {tz:String})
  AND ts < toDateTime({to:Date} + 1, {tz:String})
GROUP BY day
ORDER BY day
