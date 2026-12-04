-- 059 (3 Dec 2026): who was exposed to which arm of an A/B test, and the counts a test is read on
-- (app/ab/exposure.py writes the rows, app/ab/report.py reads ab_report).
--
-- Until now a test's arm was written only on a chat's metadata, so every test was read over the visitors who started
-- a chat. When the variant changes whether a visitor chats at all, that compares two different crowds. Now each unit
-- (a visitor, or a conversation for the tests that split conversations) is recorded where it meets its arm's variant,
-- every arm alike, and the report counts the whole arm.
--
-- APPLIED: nu — in part only (3 Dec 2026, production, with the owner's OK): experiment_exposures,
-- experiment_decisions, contact_at and its trigger, ab_ts and the earlier ab_report are applied (recorded as
-- 059_experiment_exposures and 059_experiment_exposures_search_path). NOT applied yet: experiment_periods,
-- experiment_decisions.read_at and .since, ab_mark_period, ab_decision, ab_save_decision, ab_report with period_from and
-- p_exclude, and ab_ts as written below (it now also returns NULL for an offset or a time zone Postgres rejects), to be
-- recorded as 059_experiment_exposures_stints.
-- Until they run, /health counts every period mark not written (ab_exposures.periods_missing) and report.py reads
-- period_from as absent: one stint per split.
--
-- What it adds, nothing it rewrites:
--   experiment_exposures   one row per (experiment, unit): the first exposure wins, so a later visit, or a visit after
--                          the split changed, never moves a unit to another arm or another period. `split` is the
--                          split the unit met ("50/50"): a report reads one split at a time, never two periods mixed.
--                          No name, e-mail or phone: the unit is a visitor id or a conversation id.
--   experiment_decisions   the verdict of a test under a split, saved once reached: later reads never move it.
--   experiment_periods     when each test's split changed (ab_mark_period): where a period ends even if no unit is
--                          exposed under the next split.
--   ab_report(...)         per arm: units exposed under a split, those whose outcome window has closed (mature), the
--                          ones analysed (the first p_limit mature units by exposure time: the test's fixed horizon,
--                          so units exposed later never move a verdict already reached), and how many of those
--                          reached the metric inside their window. Counts only.
--   conversations.contact_at  when a chat first held an e-mail or a phone, stamped by a trigger on whatever path
--                          writes them: the contact metric is counted by its event time, never by the chat's state
--                          today (a contact left on day 10 is not a conversion of a 7-day window). NULL on older rows.
-- RLS on, nothing granted to anon or authenticated: the API (service role) is the only reader and writer.

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS public.experiment_exposures (
    experiment  text        NOT NULL,
    unit_id     text        NOT NULL,
    arm         text        NOT NULL,
    split       text        NOT NULL,
    exposed_at  timestamptz NOT NULL DEFAULT now(),
    site        text,
    context     text,
    PRIMARY KEY (experiment, unit_id)
);

CREATE INDEX IF NOT EXISTS idx_experiment_exposures_split
    ON public.experiment_exposures (experiment, split, exposed_at);

ALTER TABLE public.experiment_exposures ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.experiment_exposures FROM anon, authenticated;

-- The verdict of a test under one split, saved the first time every comparison is decided (app/ab/report.py). Later
-- reads show it as saved: units exposed later, or an older exposure written late after a retry, never change it.
-- Counts and rates only, no unit id.
CREATE TABLE IF NOT EXISTS public.experiment_decisions (
    experiment  text        NOT NULL,
    split       text        NOT NULL,
    decided_at  timestamptz NOT NULL DEFAULT now(),
    report      jsonb       NOT NULL,
    PRIMARY KEY (experiment, split)
);

ALTER TABLE public.experiment_decisions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.experiment_decisions FROM anon, authenticated;

-- The split each test ran under, from when (app/ab/exposure.py marks it every few seconds, "off" while the test does
-- not run). A period ends when the switches change, whether or not anyone is exposed under the new split: a test
-- turned back to an earlier split never reads the units of its earlier stint, who may have met other words since.
CREATE TABLE IF NOT EXISTS public.experiment_periods (
    experiment  text        NOT NULL,
    split       text        NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (experiment, started_at)
);

ALTER TABLE public.experiment_periods ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.experiment_periods FROM anon, authenticated;

-- When the counts a verdict was decided on were read (ab_save_decision): a stint that ends after that moment, by a
-- period mark written even late, no longer shows that verdict (ab_decision). NULL on rows saved before it existed.
ALTER TABLE public.experiment_decisions ADD COLUMN IF NOT EXISTS read_at timestamptz;
-- Where the verdict's stint began as its read saw it (period_from; NULL: the first stint). A boundary found later
-- inside that stint (a mark written late) ends the verdict too (ab_decision).
ALTER TABLE public.experiment_decisions ADD COLUMN IF NOT EXISTS since timestamptz;

-- A new period for the experiment when its split is not the one marked last before p_at (the moment the API saw it;
-- a mark written late, after an outage, lands where it belongs); true when one was written. Every API process calls it
-- on its own, so one at a time per experiment, and a repeat writes nothing.
CREATE OR REPLACE FUNCTION public.ab_mark_period(p_experiment text, p_split text, p_at timestamptz DEFAULT now())
RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path = '' AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('ab_mark_period:' || p_experiment));
    IF p_split IS NOT DISTINCT FROM (SELECT p.split FROM public.experiment_periods p
                                     WHERE p.experiment = p_experiment AND p.started_at <= coalesce(p_at, now())
                                     ORDER BY p.started_at DESC LIMIT 1) THEN
        RETURN false;
    END IF;
    INSERT INTO public.experiment_periods (experiment, split, started_at)
    VALUES (p_experiment, p_split, coalesce(p_at, now()))
    ON CONFLICT (experiment, started_at) DO NOTHING;
    RETURN true;
END
$$;

-- When a chat first held a contact. Only the first time: a contact changed later keeps the moment it was first left.
ALTER TABLE public.conversations ADD COLUMN IF NOT EXISTS contact_at timestamptz;

CREATE OR REPLACE FUNCTION public.conversations_stamp_contact_at() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    -- Only a chat that had no contact before this write: an update that rewrites a contact left earlier (a row
    -- older than this migration, a callback number re-saved) is not a new contact.
    IF NEW.contact_at IS NULL
       AND coalesce(nullif(btrim(NEW.visitor_email), ''), nullif(btrim(NEW.visitor_phone), '')) IS NOT NULL
       AND (TG_OP = 'INSERT'
            OR coalesce(nullif(btrim(OLD.visitor_email), ''), nullif(btrim(OLD.visitor_phone), '')) IS NULL) THEN
        NEW.contact_at := now();
    END IF;
    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS trg_conversations_contact_at ON public.conversations;
CREATE TRIGGER trg_conversations_contact_at
    BEFORE INSERT OR UPDATE OF visitor_email, visitor_phone ON public.conversations
    FOR EACH ROW EXECUTE FUNCTION public.conversations_stamp_contact_at();

-- A timestamp from a metadata string, or NULL when it is not one (a malformed value must not fail the report:
-- "2026-13-40", an offset out of range like "+99:00", a time zone name Postgres does not know).
CREATE OR REPLACE FUNCTION public.ab_ts(p text) RETURNS timestamptz
LANGUAGE plpgsql IMMUTABLE SET search_path = '' AS $$
BEGIN
    IF p ~ '^\d{4}-\d{2}-\d{2}' THEN
        RETURN p::timestamptz;
    END IF;
    RETURN NULL;
EXCEPTION WHEN datetime_field_overflow OR invalid_datetime_format OR invalid_time_zone_displacement_value
          OR invalid_parameter_value THEN
    RETURN NULL;
END
$$;

-- The verdict saved for the current stint of a test's split, or no row. A verdict counts for the stint when it was
-- decided after the stint began (p_since) and its own stint (from its `since`) holds no boundary: no period mark or
-- exposure of another split after the split had already run in that stint. That catches a boundary however late its
-- mark is written: after the counts were read (the stint ended since), or before (the counts mixed two stints, the
-- mark still queued in an API process when they were read). A late row of an earlier split carries its own time,
-- before the split ran again, and ends nothing. The first verdict saved wins.
CREATE OR REPLACE FUNCTION public.ab_decision(p_experiment text, p_split text, p_since timestamptz)
RETURNS TABLE (split text, report jsonb, decided_at timestamptz)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = '' AS $$
    SELECT d.split, d.report, d.decided_at
    FROM public.experiment_decisions d
    WHERE d.experiment = p_experiment
      AND (d.split = p_split OR left(d.split, length(p_split) + 1) = p_split || '@')
      AND (p_since IS NULL OR d.decided_at > p_since)
      AND NOT EXISTS (
          SELECT 1
          FROM (SELECT m.started_at AS t FROM public.experiment_periods m
                WHERE m.experiment = p_experiment AND m.split <> p_split
                UNION ALL
                SELECT x.exposed_at FROM public.experiment_exposures x
                WHERE x.experiment = p_experiment AND x.split <> p_split) o
          WHERE o.t > coalesce(d.since, '-infinity'::timestamptz)
            AND (o.t > coalesce(d.read_at, d.decided_at)
                 OR EXISTS (SELECT 1 FROM public.experiment_periods c
                            WHERE c.experiment = p_experiment AND c.split = p_split
                              AND c.started_at > coalesce(d.since, '-infinity'::timestamptz) AND c.started_at < o.t)
                 OR EXISTS (SELECT 1 FROM public.experiment_exposures c
                            WHERE c.experiment = p_experiment AND c.split = p_split
                              AND c.exposed_at > coalesce(d.since, '-infinity'::timestamptz) AND c.exposed_at < o.t)))
    ORDER BY d.decided_at
    LIMIT 1
$$;

-- The verdict of a stint, saved once, through one saver at a time per experiment and split: two reads racing (period_from
-- moved between them by a late write) never save two; the second waits for the first to commit, finds it (ab_decision),
-- and returns it. p_read_at: when the caller read the counts (the API's clock, the one period marks and exposures
-- carry); it is kept with the verdict. When the test already ran under another split after it, the counts were of a
-- stint that has ended: nothing is saved and no row comes back. A mark of that kind written later still ends the
-- verdict's stint (ab_decision checks it on every read).
CREATE OR REPLACE FUNCTION public.ab_save_decision(p_experiment text, p_split text, p_key text, p_since timestamptz,
                                                   p_report jsonb, p_read_at timestamptz DEFAULT NULL)
RETURNS TABLE (split text, report jsonb, decided_at timestamptz)
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path = '' AS $$
#variable_conflict use_column
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('ab_save_decision:' || p_experiment || ':' || p_split));
    IF p_read_at IS NOT NULL AND (
           EXISTS (SELECT 1 FROM public.experiment_periods m
                   WHERE m.experiment = p_experiment AND m.split <> p_split AND m.started_at > p_read_at)
        OR EXISTS (SELECT 1 FROM public.experiment_exposures x
                   WHERE x.experiment = p_experiment AND x.split <> p_split AND x.exposed_at > p_read_at)) THEN
        RETURN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.ab_decision(p_experiment, p_split, p_since)) THEN
        INSERT INTO public.experiment_decisions (experiment, split, report, decided_at, read_at, since)
        VALUES (p_experiment, p_key, p_report, clock_timestamp(), p_read_at, p_since)
        ON CONFLICT (experiment, split) DO NOTHING;
    END IF;
    RETURN QUERY SELECT * FROM public.ab_decision(p_experiment, p_split, p_since);
END
$$;

-- Earlier drafts of this function (one without p_limit, one without period_from or p_exclude) are dropped if present.
DROP FUNCTION IF EXISTS public.ab_report(text, text, text, text, integer);
DROP FUNCTION IF EXISTS public.ab_report(text, text, text, text, integer, integer);
DROP FUNCTION IF EXISTS public.ab_report(text, text, text, text, integer, integer, text[]);

-- Per arm, for one experiment under one split, in its current stint only: the exposures after the experiment last ran
-- under another split, by its period marks or by its exposures, whichever is later (period_from). A split that comes
-- back ("50/50", then "50/50+layered" or "off", then "50/50" again) is a new period, never read together with its
-- earlier stint, whose units may have met other words since, even when nobody was exposed in between.
-- p_exclude: tests this one must never share a unit with (the Kayak layer). A unit exposed to any of them may have
-- read their words: it is left out whatever the period marks say, so a mark lost (an API process stopped before it
-- could write it) never lets such a unit back in.
--   units      exposed under the split
--   mature     exposed at least p_days ago: their outcome window has closed
--   analysed   the first p_limit mature units by exposure time (all of them when p_limit is NULL): one fixed analysis
--   converted  analysed units that reached the metric inside their window, by the event's own time
-- The window of a unit: from an hour before its exposure (clocks) to p_days after it.
-- p_unit: 'visitor' (the unit's chats are those of that visitor id started inside its window) or 'conversation' (the
-- unit is the chat itself).
-- p_metric:
--   'contact'              one of the unit's chats first held an e-mail or a phone inside the window (contact_at)
--   'in_crm'               the lead of one of the unit's chats reached the CRM inside the window (created_in_crm_at)
--   'detail_before_agent'  after the contact, the client left a new detail (after_contact_answer or its follow-up)
--                          inside the window, before any agent wrote
CREATE OR REPLACE FUNCTION public.ab_report(
    p_experiment text, p_split text, p_unit text, p_metric text, p_days integer DEFAULT 7,
    p_limit integer DEFAULT NULL, p_exclude text[] DEFAULT NULL
)
RETURNS TABLE (arm text, units bigint, mature bigint, analysed bigint, converted bigint,
               first_at timestamptz, last_at timestamptz, period_from timestamptz)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = public AS $$
    WITH stint AS (
        SELECT greatest(
            (SELECT max(o.exposed_at) FROM experiment_exposures o
             WHERE o.experiment = p_experiment AND o.split <> p_split),
            (SELECT max(m.started_at) FROM experiment_periods m
             WHERE m.experiment = p_experiment AND m.split <> p_split)
        ) AS period_from
    ),
    e AS (
        SELECT x.arm, x.unit_id, x.exposed_at,
               x.exposed_at - interval '1 hour' AS win_from,
               x.exposed_at + make_interval(days => p_days) AS win_to,
               x.exposed_at <= now() - make_interval(days => p_days) AS is_mature
        FROM experiment_exposures x
        WHERE x.experiment = p_experiment AND x.split = p_split
          AND x.exposed_at > coalesce((SELECT s.period_from FROM stint s), '-infinity'::timestamptz)
          AND NOT EXISTS (SELECT 1 FROM experiment_exposures z
                          WHERE z.experiment = ANY (coalesce(p_exclude, '{}'::text[])) AND z.unit_id = x.unit_id)
    ),
    ranked AS (
        SELECT e.*,
               e.is_mature AND (p_limit IS NULL OR row_number() OVER (
                   PARTITION BY e.arm, e.is_mature ORDER BY e.exposed_at, e.unit_id) <= p_limit) AS is_analysed
        FROM e
    ),
    chats AS (
        SELECT r.arm, r.unit_id, r.win_from, r.win_to, c.id, c.contact_at, c.metadata
        FROM ranked r
        JOIN conversations c
          ON p_unit = 'visitor'
         AND c.visitor_id = r.unit_id
         AND c.created_at >= r.win_from
         AND c.created_at < r.win_to
        WHERE r.is_analysed AND coalesce(c.is_decoy, false) = false
        UNION ALL
        SELECT r.arm, r.unit_id, r.win_from, r.win_to, c.id, c.contact_at, c.metadata
        FROM ranked r
        JOIN conversations c ON p_unit = 'conversation' AND c.id::text = r.unit_id
        WHERE r.is_analysed AND coalesce(c.is_decoy, false) = false
    ),
    answered AS (
        SELECT ch.*, coalesce(ab_ts(ch.metadata->'after_contact_answer'->>'at'),
                              ab_ts(ch.metadata->'after_contact_followup_answer'->>'at')) AS answer_at
        FROM chats ch
    ),
    hit AS (
        SELECT DISTINCT a.arm, a.unit_id
        FROM answered a
        WHERE (p_metric = 'contact' AND a.contact_at >= a.win_from AND a.contact_at < a.win_to)
           OR (p_metric = 'in_crm'
               AND EXISTS (SELECT 1 FROM leads l
                           WHERE l.conversation_id = a.id AND l.created_in_crm
                             AND l.created_in_crm_at >= a.win_from AND l.created_in_crm_at < a.win_to))
           OR (p_metric = 'detail_before_agent'
               AND a.answer_at >= a.win_from AND a.answer_at < a.win_to
               AND NOT EXISTS (
                   SELECT 1 FROM messages m
                   WHERE m.conversation_id = a.id AND m.role = 'agent' AND m.created_at < a.answer_at))
    )
    SELECT r.arm,
           count(*)::bigint,
           count(*) FILTER (WHERE r.is_mature)::bigint,
           count(*) FILTER (WHERE r.is_analysed)::bigint,
           count(*) FILTER (WHERE r.is_analysed AND h.unit_id IS NOT NULL)::bigint,
           min(r.exposed_at),
           max(r.exposed_at),
           (SELECT s.period_from FROM stint s)
    FROM ranked r
    LEFT JOIN hit h ON h.arm = r.arm AND h.unit_id = r.unit_id
    GROUP BY r.arm
    ORDER BY r.arm
$$;

REVOKE ALL ON FUNCTION public.ab_report(text, text, text, text, integer, integer, text[]) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.ab_ts(text) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.conversations_stamp_contact_at() FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.ab_mark_period(text, text, timestamptz) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.ab_mark_period(text, text, timestamptz) TO service_role;
REVOKE ALL ON FUNCTION public.ab_decision(text, text, timestamptz) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.ab_decision(text, text, timestamptz) TO service_role;
REVOKE ALL ON FUNCTION public.ab_save_decision(text, text, text, timestamptz, jsonb, timestamptz)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.ab_save_decision(text, text, text, timestamptz, jsonb, timestamptz) TO service_role;
GRANT EXECUTE ON FUNCTION public.ab_report(text, text, text, text, integer, integer, text[]) TO service_role;
GRANT EXECUTE ON FUNCTION public.ab_ts(text) TO service_role;

COMMIT;
