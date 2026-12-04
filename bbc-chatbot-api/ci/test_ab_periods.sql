-- ci/test_ab_periods.sql — the periods of an A/B test (migration 059) on the replayed database.
--
-- Run by ci/replay_migrations.sh after the last migration. Every check is an ASSERT (ON_ERROR_STOP fails the job and
-- names it), and the whole of it is rolled back. Every unit id here is invented.
--
-- The case (CodeRabbit #314): the beat test runs alone ("50/50"), then with the trip-ask test ("50/50+layered"), then
-- alone again ("50/50"), and nobody is exposed to the beat test while both run. The visitors met in the first stint may
-- have seen the trip-ask words since; the second "50/50" stint must not read them.

BEGIN;

-- ab_mark_period writes a period only when the split is not the last one marked.
DO $$
BEGIN
    ASSERT public.ab_mark_period('t_marks', '50/50', now() - interval '3 hours') IS TRUE, 'a first split is marked';
    ASSERT public.ab_mark_period('t_marks', '50/50', now() - interval '2 hours') IS FALSE, 'a repeat is not marked';
    ASSERT public.ab_mark_period('t_marks', 'off', now() - interval '1 hour') IS TRUE, 'a change is marked';
    ASSERT public.ab_mark_period('t_marks', '50/50') IS TRUE, 'a split that comes back is a new period';
    ASSERT (SELECT count(*) FROM public.experiment_periods WHERE experiment = 't_marks') = 3, 'three periods';
    -- A mark written late (an API process that could not reach the database) lands at the moment it was seen: it is
    -- compared with the mark before that moment, not with the newest one.
    ASSERT public.ab_mark_period('t_marks', 'off', now() - interval '150 minutes') IS TRUE, 'a late change is marked';
    ASSERT public.ab_mark_period('t_marks', 'off', now() - interval '140 minutes') IS FALSE, 'a late repeat is not';
END
$$;

INSERT INTO public.experiment_periods (experiment, split, started_at) VALUES
    ('t_beat', '50/50',         now() - interval '30 days'),
    ('t_beat', '50/50+layered', now() - interval '20 days'),
    ('t_beat', '50/50',         now() - interval '10 days');

-- First stint: ten visitors. Nobody in the layered period. Second stint: four visitors.
INSERT INTO public.experiment_exposures (experiment, unit_id, arm, split, exposed_at)
SELECT 't_beat', 'early-' || i, CASE WHEN i % 2 = 0 THEN 'control' ELSE 'beat' END, '50/50',
       now() - interval '25 days'
FROM generate_series(1, 10) AS i;
INSERT INTO public.experiment_exposures (experiment, unit_id, arm, split, exposed_at)
SELECT 't_beat', 'late-' || i, CASE WHEN i % 2 = 0 THEN 'control' ELSE 'beat' END, '50/50',
       now() - interval '9 days'
FROM generate_series(1, 4) AS i;

DO $$
DECLARE
    n bigint;
    since timestamptz;
BEGIN
    SELECT sum(r.units), max(r.period_from) INTO n, since
    FROM public.ab_report('t_beat', '50/50', 'visitor', 'contact', 7, NULL) r;
    ASSERT n = 4, format('the second "50/50" stint reads its own four visitors only, read %s', n);
    ASSERT since = (SELECT started_at FROM public.experiment_periods
                    WHERE experiment = 't_beat' AND split = '50/50+layered'),
           'the stint starts where the layered period started';
END
$$;

-- Without the marks, nothing would end the first stint: the same read would count all fourteen.
DELETE FROM public.experiment_periods WHERE experiment = 't_beat';
DO $$
BEGIN
    ASSERT (SELECT sum(r.units) FROM public.ab_report('t_beat', '50/50', 'visitor', 'contact', 7, NULL) r) = 14,
           'with no marks and no other split, one stint holds every exposure';
END
$$;

-- An exposure under another split still ends a stint on its own (no mark needed).
INSERT INTO public.experiment_exposures (experiment, unit_id, arm, split, exposed_at)
VALUES ('t_beat', 'layered-1', 'beat', '50/50+layered', now() - interval '15 days');
DO $$
BEGIN
    ASSERT (SELECT sum(r.units) FROM public.ab_report('t_beat', '50/50', 'visitor', 'contact', 7, NULL) r) = 4,
           'an exposure under another split ends the earlier stint too';
END
$$;

-- A mark lost: the layered period was never written (the API process stopped before it could), and nobody was exposed
-- to the beat test while both ran. Three of the first stint's visitors were moved by the layer to the trip-ask words:
-- they have a trip-ask exposure. With p_exclude they stay out of the beat counts whatever the marks say.
INSERT INTO public.experiment_exposures (experiment, unit_id, arm, split, exposed_at)
SELECT 't_beat2', 'early-' || i, CASE WHEN i % 2 = 0 THEN 'control' ELSE 'beat' END, '50/50', now() - interval '25 days'
FROM generate_series(1, 10) AS i;
INSERT INTO public.experiment_exposures (experiment, unit_id, arm, split, exposed_at)
SELECT 't_trip2', 'early-' || i, CASE WHEN i % 2 = 0 THEN 'none' ELSE 'trip_ask' END, '50/50+layered',
       now() - interval '15 days'
FROM generate_series(1, 3) AS i;
DO $$
BEGIN
    ASSERT (SELECT sum(r.units) FROM public.ab_report('t_beat2', '50/50', 'visitor', 'contact', 7, NULL) r) = 10,
           'without p_exclude and without marks, nothing tells the moved visitors apart';
    ASSERT (SELECT sum(r.units) FROM public.ab_report('t_beat2', '50/50', 'visitor', 'contact', 7, NULL,
                                                      ARRAY['t_trip2']) r) = 7,
           'p_exclude leaves out the three visitors who met the trip-ask words';
END
$$;

-- ab_save_decision: the first verdict saved in a stint is the stint's, whatever key a later read computes.
DO $$
DECLARE
    p1 timestamptz := now() - interval '2 days';   -- the stint's period_from as one read computes it
    p2 timestamptz := now() - interval '1 day';    -- moved later by a late write of the previous split
    a record;
    b record;
    c record;
BEGIN
    SELECT * INTO a FROM public.ab_save_decision('t_dec', '50/50', '50/50@' || p1, p1, '{"state": "better"}');
    SELECT * INTO b FROM public.ab_save_decision('t_dec', '50/50', '50/50@' || p2, p2, '{"state": "no_difference"}');
    ASSERT a.split = '50/50@' || p1 AND a.report->>'state' = 'better', 'the first save is the verdict';
    ASSERT b.split = a.split AND b.report->>'state' = 'better', 'a second save in the stint returns the first verdict';
    ASSERT (SELECT count(*) FROM public.experiment_decisions WHERE experiment = 't_dec') = 1, 'one verdict saved';
    -- A later stint (its period began after the verdict) gets its own.
    SELECT * INTO c FROM public.ab_save_decision('t_dec', '50/50', '50/50@later', clock_timestamp(),
                                                 '{"state": "worse"}');
    ASSERT c.split = '50/50@later' AND c.report->>'state' = 'worse', 'a new stint saves its own';
    -- Another split never shares a verdict: "50/50+layered" is not "50/50".
    ASSERT (SELECT r.split FROM public.ab_save_decision('t_dec', '50/50+layered', '50/50+layered', NULL,
                                                        '{"state": "worse"}') r) = '50/50+layered',
           'a split that only starts with the same text keeps its own verdict';
END
$$;

-- ab_save_decision with p_read_at: counts read under "50/50", then the test went "off" before the save. Nothing is
-- saved, no row comes back. A late exposure of an earlier split (an older time) does not stop the save.
DO $$
DECLARE
    read_at timestamptz := now() - interval '10 minutes';
    n int;
BEGIN
    INSERT INTO public.experiment_periods (experiment, split, started_at) VALUES
        ('t_stale', '50/50', now() - interval '3 days'),
        ('t_stale', 'off',   now() - interval '5 minutes');
    SELECT count(*) INTO n FROM public.ab_save_decision('t_stale', '50/50', '50/50', NULL, '{"state": "better"}',
                                                         read_at);
    ASSERT n = 0, 'a stint that ended after its counts were read saves nothing';
    ASSERT NOT EXISTS (SELECT 1 FROM public.experiment_decisions WHERE experiment = 't_stale'), 'no row written';

    INSERT INTO public.experiment_exposures (experiment, unit_id, arm, split, exposed_at)
    VALUES ('t_late', 'old-1', 'control', '30/70', now() - interval '2 days');   -- written late, its own old time
    SELECT count(*) INTO n FROM public.ab_save_decision('t_late', '50/50', '50/50', NULL, '{"state": "better"}',
                                                         read_at);
    ASSERT n = 1, 'a late row of an earlier split does not stop the save';
END
$$;

-- ab_decision: a verdict whose stint ended after its counts were read is never the next stint's, even when the mark
-- that ended it was written after the verdict (a mark queued in the API, written late with the time it was seen).
DO $$
DECLARE
    t0 timestamptz := now() - interval '3 hours';    -- the test starts under "50/50"
    r1 timestamptz := now() - interval '2 hours';    -- a read counts the first stint
    t_off timestamptz := now() - interval '90 minutes';  -- the test goes off (the mark is queued, not written yet)
    n int;
BEGIN
    INSERT INTO public.experiment_periods (experiment, split, started_at) VALUES ('t_latemark', '50/50', t0);
    SELECT count(*) INTO n FROM public.ab_save_decision('t_latemark', '50/50', '50/50', NULL, '{"state": "better"}', r1);
    ASSERT n = 1, 'saved: no other split known yet';
    -- The "off" mark lands late, with the moment it was seen; the test is back under "50/50" after it.
    INSERT INTO public.experiment_periods (experiment, split, started_at) VALUES
        ('t_latemark', 'off', t_off), ('t_latemark', '50/50', now() - interval '1 hour');
    ASSERT NOT EXISTS (SELECT 1 FROM public.ab_decision('t_latemark', '50/50', t_off)),
           'the first stint''s verdict is not the new stint''s';
    ASSERT NOT EXISTS (SELECT 1 FROM public.ab_decision('t_latemark', '50/50', NULL)),
           'nor under the plain key';
    -- The new stint saves its own.
    SELECT count(*) INTO n FROM public.ab_save_decision('t_latemark', '50/50', '50/50@' || t_off, t_off,
                                                         '{"state": "worse"}', now() - interval '1 minute');
    ASSERT n = 1 AND (SELECT r.report->>'state' FROM public.ab_decision('t_latemark', '50/50', t_off) r) = 'worse',
           'the new stint has its own verdict';

    -- A late exposure of an earlier split, with its own old time, ends nothing.
    INSERT INTO public.experiment_periods (experiment, split, started_at) VALUES ('t_lateexp', '50/50', t0);
    PERFORM public.ab_save_decision('t_lateexp', '50/50', '50/50', NULL, '{"state": "better"}', r1);
    INSERT INTO public.experiment_exposures (experiment, unit_id, arm, split, exposed_at)
    VALUES ('t_lateexp', 'old-1', 'control', '30/70', t0 - interval '1 day');
    ASSERT (SELECT r.report->>'state' FROM public.ab_decision('t_lateexp', '50/50', t0 - interval '1 day') r) = 'better',
           'a late row of an earlier split keeps the verdict';
END
$$;

-- A boundary whose marks were still queued when the counts were read: "50/50", "off", "50/50" again, the read counts
-- both stints together (it knows no boundary yet), the verdict is saved; the marks land later, with the moments they
-- were seen, all before read_at. The verdict decided on mixed stints is no stint's.
DO $$
DECLARE
    t0 timestamptz := now() - interval '5 hours';
    t1 timestamptz := now() - interval '4 hours';   -- first-stint exposure
    t2 timestamptz := now() - interval '3 hours';   -- "off" (mark queued)
    t3 timestamptz := now() - interval '2 hours';   -- "50/50" again (mark queued)
    t4 timestamptz := now() - interval '1 hour';    -- second-stint exposure
    r  timestamptz := now() - interval '30 minutes';
    n int;
BEGIN
    INSERT INTO public.experiment_periods (experiment, split, started_at) VALUES ('t_queued', '50/50', t0);
    INSERT INTO public.experiment_exposures (experiment, unit_id, arm, split, exposed_at) VALUES
        ('t_queued', 'a', 'control', '50/50', t1), ('t_queued', 'b', 'control', '50/50', t4);
    SELECT count(*) INTO n FROM public.ab_save_decision('t_queued', '50/50', '50/50', NULL, '{"state": "better"}', r);
    ASSERT n = 1, 'saved: the boundary is not known yet';
    INSERT INTO public.experiment_periods (experiment, split, started_at) VALUES
        ('t_queued', 'off', t2), ('t_queued', '50/50', t3);
    ASSERT NOT EXISTS (SELECT 1 FROM public.ab_decision('t_queued', '50/50', t2)), 'not the new stint''s verdict';
    ASSERT NOT EXISTS (SELECT 1 FROM public.ab_decision('t_queued', '50/50', NULL)), 'nor the plain key''s';
END
$$;

-- ab_ts: a malformed metadata time is NULL, never an error that fails the report; a valid one is read as written.
DO $$
BEGIN
    ASSERT public.ab_ts('2026-12-01T10:00:00+02:00') = '2026-12-01T08:00:00Z'::timestamptz, 'a valid time is read';
    ASSERT public.ab_ts('2026-13-40') IS NULL, 'a date out of range';
    ASSERT public.ab_ts('2026-12-01 25:00') IS NULL, 'an hour out of range';
    ASSERT public.ab_ts('2026-12-01T00:00:00Zfoo') IS NULL, 'trailing text';
    ASSERT public.ab_ts('2026-12-01T00:00:00+99:00') IS NULL, 'an offset out of range';
    ASSERT public.ab_ts('2026-12-01 00:00 Mars/Olympus') IS NULL, 'a time zone Postgres does not know';
    ASSERT public.ab_ts('yesterday') IS NULL, 'not a date';
    ASSERT public.ab_ts(NULL) IS NULL, 'nothing';
END
$$;

ROLLBACK;
