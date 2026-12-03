-- 059 (3 Dec 2026): who was exposed to which arm of an A/B test, and the counts a test is read on
-- (app/ab/exposure.py writes the rows, app/ab/report.py reads ab_report).
--
-- Until now a test's arm was written only on a chat's metadata, so every test was read over the visitors who started
-- a chat. When the variant changes whether a visitor chats at all, that compares two different crowds. Now each unit
-- (a visitor, or a conversation for the tests that split conversations) is recorded where it meets its arm's variant,
-- every arm alike, and the report counts the whole arm.
--
-- APPLIED: nu. Until it runs, the API counts every exposure it could not write in /health (ab_exposures.table_missing,
-- dropped) and the report says the table is missing; nothing else changes.
--
-- What it adds, nothing it rewrites:
--   experiment_exposures   one row per (experiment, unit): the first exposure wins, so a later visit, or a visit after
--                          the split changed, never moves a unit to another arm or another period. `split` is the
--                          split the unit met ("50/50"): a report reads one split at a time, never two periods mixed.
--                          No name, e-mail or phone: the unit is a visitor id or a conversation id.
--   ab_report(...)         per arm: units exposed under a split, those whose outcome window has closed (mature), and
--                          how many of those reached the metric. Counts only.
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

-- A timestamp from a metadata string, or NULL when it is not one (a malformed value must not fail the report).
CREATE OR REPLACE FUNCTION public.ab_ts(p text) RETURNS timestamptz
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN p ~ '^\d{4}-\d{2}-\d{2}' THEN p::timestamptz END
$$;

-- Per arm, for one experiment under one split:
--   units      exposed under the split
--   mature     exposed at least p_days ago: their outcome window has closed
--   converted  mature units that reached the metric inside their window
-- p_unit: 'visitor' (the unit's chats are those of that visitor id started from an hour before the exposure to p_days
-- after it) or 'conversation' (the unit is the chat itself).
-- p_metric:
--   'contact'              one of the unit's chats holds an e-mail or a phone
--   'in_crm'               the lead of one of the unit's chats reached the CRM
--   'detail_before_agent'  after the contact, the client left a new detail (after_contact_answer or its follow-up)
--                          before any agent wrote
CREATE OR REPLACE FUNCTION public.ab_report(
    p_experiment text, p_split text, p_unit text, p_metric text, p_days integer DEFAULT 7
)
RETURNS TABLE (arm text, units bigint, mature bigint, converted bigint, first_at timestamptz, last_at timestamptz)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = public AS $$
    WITH e AS (
        SELECT x.arm, x.unit_id, x.exposed_at,
               x.exposed_at <= now() - make_interval(days => p_days) AS is_mature
        FROM experiment_exposures x
        WHERE x.experiment = p_experiment AND x.split = p_split
    ),
    chats AS (
        SELECT e.arm, e.unit_id, c.id, c.visitor_email, c.visitor_phone, c.metadata
        FROM e
        JOIN conversations c
          ON p_unit = 'visitor'
         AND c.visitor_id = e.unit_id
         AND c.created_at >= e.exposed_at - interval '1 hour'
         AND c.created_at < e.exposed_at + make_interval(days => p_days)
        WHERE e.is_mature AND coalesce(c.is_decoy, false) = false
        UNION ALL
        SELECT e.arm, e.unit_id, c.id, c.visitor_email, c.visitor_phone, c.metadata
        FROM e
        JOIN conversations c ON p_unit = 'conversation' AND c.id::text = e.unit_id
        WHERE e.is_mature AND coalesce(c.is_decoy, false) = false
    ),
    hit AS (
        SELECT DISTINCT ch.arm, ch.unit_id
        FROM chats ch
        WHERE (p_metric = 'contact' AND (ch.visitor_email IS NOT NULL OR ch.visitor_phone IS NOT NULL))
           OR (p_metric = 'in_crm'
               AND EXISTS (SELECT 1 FROM leads l WHERE l.conversation_id = ch.id AND l.created_in_crm))
           OR (p_metric = 'detail_before_agent'
               AND coalesce(ab_ts(ch.metadata->'after_contact_answer'->>'at'),
                            ab_ts(ch.metadata->'after_contact_followup_answer'->>'at')) IS NOT NULL
               AND NOT EXISTS (
                   SELECT 1 FROM messages m
                   WHERE m.conversation_id = ch.id AND m.role = 'agent'
                     AND m.created_at < coalesce(ab_ts(ch.metadata->'after_contact_answer'->>'at'),
                                                 ab_ts(ch.metadata->'after_contact_followup_answer'->>'at'))))
    )
    SELECT e.arm,
           count(*)::bigint,
           count(*) FILTER (WHERE e.is_mature)::bigint,
           count(*) FILTER (WHERE e.is_mature AND h.unit_id IS NOT NULL)::bigint,
           min(e.exposed_at),
           max(e.exposed_at)
    FROM e
    LEFT JOIN hit h ON h.arm = e.arm AND h.unit_id = e.unit_id
    GROUP BY e.arm
    ORDER BY e.arm
$$;

REVOKE ALL ON FUNCTION public.ab_report(text, text, text, text, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.ab_ts(text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.ab_report(text, text, text, text, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.ab_ts(text) TO service_role;

COMMIT;
