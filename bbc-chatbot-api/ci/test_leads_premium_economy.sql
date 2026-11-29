-- ci/test_leads_premium_economy.sql — leads.cabin_class takes premium_economy (migration 058), with the route and
-- the dates in the same write, the way update_lead_from_entities writes them.
--
-- Run by ci/replay_migrations.sh after the last migration. Every check is an ASSERT (ON_ERROR_STOP fails the job and
-- names it), and the whole of it is rolled back. Every id here is invented.

BEGIN;

INSERT INTO public.conversations (id, tunnel, status, visitor_id, metadata) VALUES
    ('58585858-5858-4858-8858-585858585858', 'sales', 'active', 'vid-pe', '{}');

-- One insert: route, dates and the cabin together.
INSERT INTO public.leads (conversation_id, origin_code, destination_code, departure_date, return_date, passengers,
                          cabin_class)
VALUES ('58585858-5858-4858-8858-585858585858', 'JFK', 'LHR', '2027-03-10', '2027-03-20', 2, 'premium_economy');

-- One update: the client changes the route, the dates and the cabin in one message.
UPDATE public.leads
   SET origin_code = 'EWR', destination_code = 'CDG', departure_date = '2027-04-02', return_date = '2027-04-12',
       cabin_class = 'premium_economy'
 WHERE conversation_id = '58585858-5858-4858-8858-585858585858';

DO $$
DECLARE
    r record;
    refused boolean := false;
BEGIN
    SELECT origin_code, destination_code, departure_date, return_date, cabin_class INTO r
      FROM public.leads WHERE conversation_id = '58585858-5858-4858-8858-585858585858';
    ASSERT r.cabin_class = 'premium_economy', 'the cabin is kept: ' || r.cabin_class;
    ASSERT r.origin_code = 'EWR' AND r.destination_code = 'CDG', 'the route went with the cabin';
    ASSERT r.departure_date = '2027-04-02' AND r.return_date = '2027-04-12', 'the dates went with the cabin';

    -- Every cabin the constraint took before, it still takes.
    UPDATE public.leads SET cabin_class = 'business' WHERE conversation_id = '58585858-5858-4858-8858-585858585858';
    UPDATE public.leads SET cabin_class = 'first' WHERE conversation_id = '58585858-5858-4858-8858-585858585858';
    UPDATE public.leads SET cabin_class = 'economy' WHERE conversation_id = '58585858-5858-4858-8858-585858585858';
    UPDATE public.leads SET cabin_class = 'mixed' WHERE conversation_id = '58585858-5858-4858-8858-585858585858';

    -- And it is still a constraint: a word the code never writes is refused.
    BEGIN
        UPDATE public.leads SET cabin_class = 'premium' WHERE conversation_id = '58585858-5858-4858-8858-585858585858';
    EXCEPTION WHEN check_violation THEN
        refused := true;
    END;
    ASSERT refused, '"premium" must be refused: the code writes premium_economy';
END $$;

ROLLBACK;
