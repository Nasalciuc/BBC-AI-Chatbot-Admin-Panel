-- How far sessions get through up to four steps, in order, each within the window counted from the first step.
-- One row per level, from 1 to the number of steps, also for a level where nobody stopped and for a period with no
-- sessions at all: the sessions that stopped there, and the sessions that got at least that far.
-- A step left empty never matches, so the same file serves a 3-step and a 4-step funnel.
-- windowFunnel takes a number or a DateTime, not our DateTime64, so the time goes in as milliseconds. With
-- toDateTime(ts), 6.5% of the form's submit pairs share a second: the default mode then takes them in either
-- order, and 'strict_increase' drops them (README, part 3.3).
-- param site = bbc
-- param from = 2026-12-01
-- param to = 2026-12-08
-- param tz = UTC
-- param window_minutes = 30
-- param step1 = quote_form_opened
-- param step2 = quote_form_submitting
-- param step3 = quote_form_submitted
-- param step4 =
SELECT
    level,
    stopped[level] AS sessions_stopped_here,
    at_least[level] AS sessions_at_least
FROM
(
    -- No GROUP BY here, so this gives one row even when no session matches.
    SELECT
        [countIf(reached = 1), countIf(reached = 2), countIf(reached = 3), countIf(reached = 4)] AS stopped,
        [countIf(reached >= 1), countIf(reached >= 2), countIf(reached >= 3), countIf(reached >= 4)] AS at_least
    FROM
    (
        SELECT
            session_id,
            windowFunnel({window_minutes:UInt32} * 60000)(
                toUInt64(toUnixTimestamp64Milli(ts)),
                event = {step1:String}, event = {step2:String}, event = {step3:String}, event = {step4:String}) AS reached
        FROM bbc.events
        WHERE site = {site:String}
          AND event IN ({step1:String}, {step2:String}, {step3:String}, {step4:String})
          AND ts >= toDateTime({from:Date}, {tz:String})
          AND ts < toDateTime({to:Date} + 1, {tz:String})
        GROUP BY session_id
    )
)
ARRAY JOIN range(1, if({step4:String} = '', 4, 5)) AS level
ORDER BY level
