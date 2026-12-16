-- One A/B test read from the `ab` array: per arm, the visitors who saw the exposure event and, of them, those
-- who also did the conversion event, with the 95% Wilson interval of the rate.
-- A visitor counts once per arm. Only arms of the one experiment are kept (ab values starting with the
-- experiment's prefix): summed across experiments, visitors would count once per experiment (README, part 3.4).
-- The significance test belongs to the API's A/B module; this is the readout it starts from.
-- param site = bbc
-- param from = 2026-12-01
-- param to = 2026-12-08
-- param tz = UTC
-- param experiment = card_
-- param exposure = proactive_shown
-- param conversion = proactive_engaged
WITH 1.959964 AS z
SELECT
    arm,
    count() AS exposed,
    countIf(did_convert) AS converted,
    converted / exposed AS rate,
    (rate + z * z / (2 * exposed) - z * sqrt(rate * (1 - rate) / exposed + z * z / (4 * exposed * exposed)))
        / (1 + z * z / exposed) AS rate_low,
    (rate + z * z / (2 * exposed) + z * sqrt(rate * (1 - rate) / exposed + z * z / (4 * exposed * exposed)))
        / (1 + z * z / exposed) AS rate_high
FROM
(
    SELECT arm, visitor_id, max(event = {conversion:String}) AS did_convert
    FROM bbc.events
    ARRAY JOIN ab AS arm
    WHERE site = {site:String}
      AND event IN ({exposure:String}, {conversion:String})
      AND startsWith(arm, {experiment:String})
      AND ts >= toDateTime({from:Date}, {tz:String})
      AND ts < toDateTime({to:Date} + 1, {tz:String})
    GROUP BY arm, visitor_id
    HAVING max(event = {exposure:String})
)
GROUP BY arm
ORDER BY arm
