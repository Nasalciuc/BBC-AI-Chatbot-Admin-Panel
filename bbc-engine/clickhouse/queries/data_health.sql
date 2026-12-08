-- Is every event still arriving as it usually does? One row per site and event seen in the 28 days up to {day}, with
-- a verdict; the rows that need a look come first. For the morning digest (0.9 of the tracking list).
-- It counts sessions, not events: a session counts once, so one busy session cannot move the day, and the count then
-- varies by chance by about √count (Poisson). A gap of more than 4 × √ the larger count is beyond chance. On a clean
-- day, under 1 in 10,000 rows is flagged, at every volume, by each verdict (README, part 6.4: simulated days, the
-- sessions drawn from Poisson and, for `repeated`, each session's events from the real ones and from heavy tails, for
-- the day and for its history alike).
--   duplicates: an event_id stored twice on {day} (the engine's memory and the insert token keep it at 0);
--   silent:     none since the last one, while the days before promised more than 9 sessions in that time (none
--               when 9 are due: about 1 in 8,000). A busy event is flagged on its first quiet day, a rare one once its
--               quiet stretch is worth 9 sessions. chat_channel_given was silent from 26 Nov 2026, unseen;
--   low / high: under half or over twice the sessions of the usual day, and beyond chance. The usual day is the
--               median of the same weekday in the 4 weeks before (a weekday without one counts 0);
--   repeated:   a session sent it at least 1.75 times as often as on the 28 days before (a handler bound twice sends
--               it 2 times), and beyond chance, from 20 sessions up. "As often" is the geometric mean of the events per
--               session: one busy session cannot move it. "Beyond chance" is Bernstein's bound at 1 in 10,000: it holds
--               whatever a session's events look like, given the most one sent (a few heavy sessions fooled 4 standard
--               errors at 20–50 sessions a day: 0.1% of clean days, CodeRabbit #321). The bound takes the history's
--               mean as known, so the history must hold 10 times the day's sessions: with 100 sessions before and 50
--               on the day, 10% of them sending 1,000, it flagged 0.025% of a million clean days (CodeRabbit #321);
--   ok:         none of these.
-- Checked on planted faults and on 28 clean days (README, part 6.4): every planted fault found, no clean day flagged.
-- param day = 2026-12-07
WITH
per_session AS
(
    SELECT
        site,
        event,
        toDate(ts) AS d,
        session_id,
        uniqExact(event_id) AS sent,
        count() - sent AS dup,
        quantileExactState(0.99)(lag_ms) AS lag_state,
        max(ts) AS last_ts
    FROM bbc.events
    WHERE ts >= toDateTime64({day:Date} - 28, 3, 'UTC') AND ts < toDateTime64({day:Date} + 1, 3, 'UTC')
    GROUP BY site, event, d, session_id
),
per_day AS
(
    SELECT
        site,
        event,
        d,
        count() AS sessions,
        sum(sent) AS n,
        sum(log(sent)) AS log_sum,
        sum(log(sent) * log(sent)) AS log_sq,
        max(sent) AS max_sent,
        sum(dup) AS dup,
        quantileExactMerge(0.99)(lag_state) AS lag99,
        max(last_ts) AS last_ts
    FROM per_session
    GROUP BY site, event, d
),
judged AS
(
    SELECT
        site,
        event,
        sumIf(sessions, d = {day:Date}) AS on_day,
        arraySort(arrayResize(
            groupArrayIf(sessions, d IN ({day:Date} - 7, {day:Date} - 14, {day:Date} - 21, {day:Date} - 28)), 4, 0)) AS weekdays,
        (weekdays[2] + weekdays[3]) / 2 AS usual,
        sumIf(n, d = {day:Date}) AS events,
        sumIf(sessions, d < {day:Date}) AS sessions_before,
        sumIf(log_sum, d = {day:Date}) / greatest(on_day, 1) AS log_day,
        sumIf(log_sum, d < {day:Date}) / greatest(sessions_before, 1) AS log_before,
        -- One pass (E[x²] − E[x]²): rounding can leave a hair under 0 when every session sent the same, so 0 is the floor.
        greatest(0, sumIf(log_sq, d < {day:Date}) / greatest(sessions_before, 1) - log_before * log_before) AS log_var_before,
        -- How far one session can sit above the usual: the most any session sent, on the 28 days or on {day}.
        greatest(0, log(max(max_sent)) - log_before) AS log_range,
        sumIf(dup, d = {day:Date}) AS duplicates,
        max(last_ts) AS last_seen,
        dateDiff('day', toDate(last_seen), {day:Date}) AS quiet_days,
        -- What the active days of the 28 before promised for the quiet ones (0 when it was seen on {day}).
        quiet_days * sessions_before / (29 - quiet_days) AS expected,
        maxIf(lag99, d = {day:Date}) AS lag99_day
    FROM per_day
    GROUP BY site, event
)
SELECT
    site,
    event,
    on_day,
    weekdays,
    usual,
    events,
    if(on_day = 0, 0, round(exp(log_day), 2)) AS per_session,
    if(sessions_before = 0, 0, round(exp(log_before), 2)) AS usual_per_session,
    duplicates,
    last_seen,
    quiet_days,
    round(expected, 1) AS expected_meanwhile,
    round(lag99_day / 1000, 1) AS lag_p99_s,
    multiIf(duplicates > 0, 'duplicates',
            on_day = 0 AND expected > 9, 'silent',
            on_day < usual / 2 AND usual - on_day > 4 * sqrt(usual), 'low',
            on_day > usual * 2 AND on_day - usual > 4 * sqrt(on_day), 'high',
            on_day >= 20 AND sessions_before >= 10 * on_day AND log_day - log_before >= log(1.75)
                AND log_day - log_before > (log_range * log(10000) / 3 + sqrt(pow(log_range * log(10000) / 3, 2)
                    + 2 * on_day * log_var_before * log(10000))) / on_day, 'repeated',
            'ok') AS verdict
FROM judged
ORDER BY verdict = 'ok', site, event
