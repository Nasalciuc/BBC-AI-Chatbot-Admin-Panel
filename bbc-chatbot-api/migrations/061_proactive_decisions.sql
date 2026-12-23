-- 061 (21 Dec 2026): what gen 3 plus Claude said at each moment of a visit, kept where it can be joined to what the
-- visitor did next (app/services/proactive_decisions.py writes the rows; "Plan: chat proactiv și formular, regândite
-- de la A la Z", part 3).
--
-- Until now the decider's word in shadow mode reached one log line and the counters of /health, which a deploy
-- resets: nothing tied a word to a visit, so nobody could check whether the visitors Claude said "now" for went on to
-- leave, to leave a contact or to send the form. In "on" the word reached PostHog only with the card's own events.
--
-- APPLIED: da (production, 22 Dec 2026, 11:13 UTC, right after the merge of #340, with the owner's OK; Supabase
-- records it as 061_proactive_decisions). Read back from the catalog the same day: the 29 columns, the three indexes,
-- the two CHECKs, RLS on and nothing granted to anon or authenticated are the ones this file builds.
--
-- What it adds, nothing it rewrites:
--   proactive_decisions   one row per moment the decider was asked about, in shadow and in "on" alike: the moment, the
--                         word, why, who decided, how long the model took and whether it would have come in time in
--                         "on", the value cell, the visit's gen 3 scores, and the PostHog session of the visit when
--                         the widget names it (with the visitor's analytics consent only).
--                         No name, e-mail, phone, address of a page or word the visitor typed: the visitor is the
--                         widget's own id, as in experiment_exposures.
-- The code writes only while PROACTIVE_DECISIONS_LOG is on (off at merge), and treats the table's absence as a normal
-- case: counted in /health (proactive_decider.log_no_table), never raised.
-- RLS on, nothing granted to anon or authenticated: the API (service role) is the only reader and writer.

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS public.proactive_decisions (
    id            bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at            timestamptz NOT NULL DEFAULT now(),
    visitor_id    text        NOT NULL,
    session_id    text,
    site          text,
    mode          text        NOT NULL CHECK (mode IN ('shadow', 'on')),
    moment        text        NOT NULL,
    card          text,
    rules_showed  boolean,
    action        text        CHECK (action IS NULL OR action IN ('now', 'wait', 'never')),
    reason        text,
    confidence    text,
    claude_action text,
    decided_by    text        NOT NULL,
    fail          text,
    model         text,
    ms            integer,
    budget_ms     integer,
    late          boolean,
    cell          text,
    value_now     double precision,
    value_wait    double precision,
    gen3          jsonb,
    source        text,
    device        text,
    page_type     text,
    visible_s     integer,
    age_s         integer,
    stream_n      integer
);

CREATE INDEX IF NOT EXISTS proactive_decisions_at_idx ON public.proactive_decisions (at);
CREATE INDEX IF NOT EXISTS proactive_decisions_session_idx ON public.proactive_decisions (session_id)
    WHERE session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS proactive_decisions_visitor_idx ON public.proactive_decisions (visitor_id, at);

ALTER TABLE public.proactive_decisions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.proactive_decisions FROM anon, authenticated;

COMMIT;
