-- Is every event still arriving as it usually does? One row per site and event seen in the 28 days up to {day}, with
-- a verdict; the rows that need a look come first. For the morning digest (0.9 of the tracking list).
-- It counts sessions, not events: a session counts once, so one busy session cannot move the day, and the count then
-- varies by chance by about √count (Poisson). A gap of more than 4 × √ the larger count is beyond chance. On a clean
-- day, each day's sessions drawn at a steady rate, under 1 in 10,000 rows is flagged by each verdict at every volume
-- tried (README, part 6.4: whole 29-day histories drawn from Poisson and judged by this file; for `repeated`, each
-- session's events drawn from the real ones and from heavy tails, the history's as the day's). Not a proof for every
-- distribution: `silent` holds at any steady rate (below), the others where they were measured.
--   duplicates: an event_id stored twice on {day} (the engine's memory and the insert token keep it at 0);
--   silent:     none since the last one, and a quiet stretch this long comes by chance under 1 in 10,000 times: the
--               window's sessions, each as likely on any of its 29 days, all fell before it (quiet_by_chance). Exact at
--               any steady rate, however long the stretch (CodeRabbit #321: the sessions of the active days alone
--               promised a rare event far more than it sends, and flagged one seen once in 20 days on 4% of days).
--               What decides is the sessions seen in the 28 days before, not a rate. With 263 or more, the first quiet
--               day is flagged. With fewer, only a longer stretch is: 129 for two days, 34 for a week, 14 for two
--               weeks, 3 when all of them came 28 days before. With 1 or 2, none is. So how soon a silence shows is a
--               matter of odds, not a promise: every simulated first quiet day at 20 sessions a day or more, 85% of
--               them at 10 a day, none at 5 a day or under, where it takes a longer stretch (README, part 6.4).
--               chat_channel_given was silent from 26 Nov 2026, unseen;
--   low / high: under half or over twice the sessions of the usual day, and beyond chance. The usual day is the
--               median of the same weekday in the 4 weeks before (a weekday without one counts 0);
--   repeated:   a session sent it at least 1.75 times as often as on the 28 days before (a handler bound twice sends
--               it 2 times), and beyond chance, from 20 sessions up. "As often" is the geometric mean of the events per
--               session, each of the day's sessions counted at most twice the most one sent on the 28 days before. So
--               one busy session on {day} cannot widen the bound nor hide a repeat of every other (CodeRabbit #321:
--               one sending 1,000 widened the bound and hid a doubling). It still moves the mean, as far as a session
--               at the cap does and no further: a day just under the 1.75 can tip over with it (README, part 6.4). A
--               doubling passes the cap whole wherever the session's count before it was no more than the history's
--               most.
--               "Beyond chance" is Bernstein's bound at 1 in 10,000, with that cap as the range and the 28 days'
--               variance; it holds for a known mean and variance, and the query estimates both from the 28 days, so the
--               history must hold 10 times the day's sessions (with 100 sessions before and 50 on the day, 10% of them
--               sending 1,000, it flagged 0.016% of a million clean days; CodeRabbit #321);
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
        -- Each session's own count, on {day} only: the cap below is set by the 28 days before, then applied to them.
        groupArrayIf(log(sent), d = {day:Date}) AS day_logs,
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
        sumIf(log_sum, d < {day:Date}) / greatest(sessions_before, 1) AS log_before,
        -- One pass (E[x²] − E[x]²): rounding can leave a hair under 0 when every session sent the same, so 0 is the floor.
        greatest(0, sumIf(log_sq, d < {day:Date}) / greatest(sessions_before, 1) - log_before * log_before) AS log_var_before,
        -- How far one session may count above the usual: up to twice the most any session sent on the 28 days before
        -- (a handler bound twice doubles the heaviest session too). Set by the history alone: a heavy session on {day}
        -- cannot widen it. No history, no cap.
        if(sessions_before = 0, inf, log(2 * maxIf(max_sent, d < {day:Date})) - log_before) AS log_range,
        -- The day's sessions, each counted at most up to that cap.
        arraySum(x -> least(x, log_before + log_range), arrayFlatten(groupArrayIf(day_logs, d = {day:Date})))
            / greatest(on_day, 1) AS log_day,
        sumIf(dup, d = {day:Date}) AS duplicates,
        max(last_ts) AS last_seen,
        dateDiff('day', toDate(last_seen), {day:Date}) AS quiet_days,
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
    -- The chance of a quiet stretch this long if every day of the 29 were alike (1 when it was seen on {day}).
    pow((29 - quiet_days) / 29, sessions_before) AS quiet_by_chance,
    round(lag99_day / 1000, 1) AS lag_p99_s,
    multiIf(duplicates > 0, 'duplicates',
            on_day = 0 AND sessions_before * log(29 / (29 - quiet_days)) > log(10000), 'silent',
            on_day < usual / 2 AND usual - on_day > 4 * sqrt(usual), 'low',
            on_day > usual * 2 AND on_day - usual > 4 * sqrt(on_day), 'high',
            on_day >= 20 AND sessions_before >= 10 * on_day AND log_day - log_before >= log(1.75)
                AND log_day - log_before > (log_range * log(10000) / 3 + sqrt(pow(log_range * log(10000) / 3, 2)
                    + 2 * on_day * log_var_before * log(10000))) / on_day, 'repeated',
            'ok') AS verdict
FROM judged
ORDER BY verdict = 'ok', site, event
