-- 060 (21 Dec 2026): users.queue_alerts, who is e-mailed when a chat waits and nobody takes it.
--
-- APPLIED: da (production, 21 Dec 2026, before the merge). The code of this PR runs without it: the queue alert then goes to super@ alone, as before, and the
-- switch in Users & access answers "run migration 060 first". Run it before anyone is to get the alert by name.
--
-- Why: the queue alert (app.api.cron.run_queue_stall_alert) had one fixed address, super@. The Ticketing / CS team
-- (18 Dec 2026) asked for its Support Manager to get it, and nobody else of the team: an e-mail to every agent is
-- noise (ten people told is nine assuming somebody else takes it).
--
-- What it changes: one column, false for everybody. A person with it on is copied on the alert when a chat of a
-- tunnel they see (users.tunnel_scope) has waited past the alert's threshold. No row is rewritten (a constant
-- default is metadata only in PostgreSQL 11+); lock_timeout: gives up after 5 s instead of queueing every sign-in
-- behind a long transaction that holds the table.

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE public.users ADD COLUMN IF NOT EXISTS queue_alerts boolean NOT NULL DEFAULT false;

COMMENT ON COLUMN public.users.queue_alerts IS
    'Copied on the queue-stalled e-mail for the tunnels of tunnel_scope (060). Set in Users & access by owner/admin.';

COMMIT;
