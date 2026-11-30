-- 058 (29 Nov 2026): leads.cabin_class accepts 'premium_economy'.
--
-- APPLIED: nu. Run it BEFORE the release of the code in this PR, which lets the proactive seed write a page's
-- Premium Economy search on the lead. The chat already writes premium_economy today, and until this runs every such
-- write is refused whole: the route and the dates go down with the cabin.
--
-- Why: the chat reads "premium economy" as premium_economy (the message reader, the extraction tool and the CRM all
-- take it), but leads_cabin_class_check takes only business, first, economy and mixed. 22-29 Nov 2026: 5 lead
-- writes in 4 conversations were refused (23514). The route, the dates, the travellers and the notes reached those
-- leads by other writes, but all 4 kept the cabin "business" while the client had asked for premium economy.
--
-- Live before (checked 29 Nov 2026): leads.cabin_class varchar(20) NOT NULL DEFAULT 'business'; CHECK
-- leads_cabin_class_check (business, first, economy, mixed). route_segments has the same CHECK, and nothing in the
-- API writes that table: it stays as it is.
--
-- What it changes: the CHECK is replaced by one that also accepts 'premium_economy' (15 characters; the column holds
-- 20). Every value it accepted it still accepts, so no stored row can fail it. One transaction: the constraint is
-- never missing for another writer. lock_timeout: if a long transaction holds the table, this gives up after 5 s
-- instead of queueing every lead write behind it.
--
-- Afterwards, apart from this file and after the owner's OK: the cabin of those 4 leads, put right from each
-- client's last explicit choice in the chat, and only that field.

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE public.leads DROP CONSTRAINT IF EXISTS leads_cabin_class_check;
ALTER TABLE public.leads ADD CONSTRAINT leads_cabin_class_check
    CHECK (cabin_class IN ('business', 'first', 'economy', 'mixed', 'premium_economy'));

COMMIT;
