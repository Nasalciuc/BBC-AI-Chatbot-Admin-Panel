-- ci/test_site_visits.sql — the visit registry's views and columns (migrations 056, 057) on the replayed database.
--
-- Run by ci/replay_migrations.sh after the last migration. Rows shaped like production's go in, every check is an
-- ASSERT (ON_ERROR_STOP fails the job and names it), and the whole of it is rolled back. Every id, address and
-- contact here is invented.

BEGIN;

INSERT INTO public.conversations (id, tunnel, status, visitor_id, created_at, metadata, visitor_email) VALUES
    -- A: a chat begun in the first visit, with a contact and a lead in the CRM; the visitor comes back the next day.
    ('11111111-1111-4111-8111-111111111111', 'sales', 'closed', 'vid-a', '2026-11-27 15:00:30+00',
     '{"client_ip": "198.51.100.9"}', 'a@example.test'),
    -- B: back with a chat from days before, a new one begun while the widget still named the old one.
    ('22222222-2222-4222-8222-222222222222', 'sales', 'closed', 'vid-b', '2026-11-22 15:00:00+00', '{}', NULL),
    ('33333333-3333-4333-8333-333333333333', 'sales', 'closed', 'vid-b', '2026-11-27 15:01:40+00', '{}', NULL),
    -- C: two chats begun in one visit; the widget named the first, which alone has the contact and the lead, and the
    -- second, later (named past the page limit), has neither.
    ('66666666-6666-4666-8666-666666666666', 'sales', 'closed', 'vid-c', '2026-11-27 15:01:00+00', '{}', 'c@example.test'),
    ('77777777-7777-4777-8777-777777777777', 'sales', 'closed', 'vid-c', '2026-11-27 15:05:00+00', '{}', NULL),
    -- D: begun 30 minutes after the first visit's end, within 2 minutes of the next visit's start: the next one's.
    ('44444444-4444-4444-8444-444444444444', 'sales', 'closed', 'vid-d', '2026-11-27 15:31:00+00', '{}', NULL);

INSERT INTO public.leads (conversation_id, created_in_crm) VALUES
    ('11111111-1111-4111-8111-111111111111', true),
    ('33333333-3333-4333-8333-333333333333', false),
    ('66666666-6666-4666-8666-666666666666', false);

INSERT INTO public.site_visits (id, visitor_id, started_at, ended_at, seconds_on_site, tz, country, user_agent,
                                has_chat, conversation_id) VALUES
    ('00000000-0000-4000-8000-000000000001', 'vid-a', '2026-11-27 15:00:00+00', '2026-11-27 15:10:00+00', 600,
     'America/New_York', NULL, 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) Safari/604.1',
     true, '11111111-1111-4111-8111-111111111111'),
    ('00000000-0000-4000-8000-000000000002', 'vid-a', '2026-11-28 15:00:00+00', '2026-11-28 15:05:00+00', 300,
     'America/New_York', NULL, 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) Safari/604.1',
     true, '11111111-1111-4111-8111-111111111111'),
    ('00000000-0000-4000-8000-000000000003', 'vid-b', '2026-11-27 15:00:00+00', '2026-11-27 15:06:40+00', 400,
     'Asia/Calcutta', NULL, 'Mozilla/5.0 (Linux; Android 10; K) Chrome/131.0 Mobile Safari/537.36',
     true, '22222222-2222-4222-8222-222222222222'),
    ('00000000-0000-4000-8000-000000000004', 'vid-c', '2026-11-27 15:00:00+00', '2026-11-27 15:20:00+00', 1200,
     'UTC', 'GB', 'Instagram 410.0.0 Android (37/17; 420dpi; 1080x2424; Google/google; Pixel 9a; en_US)',
     true, '66666666-6666-4666-8666-666666666666'),
    ('00000000-0000-4000-8000-000000000005', 'vid-d', '2026-11-27 15:00:00+00', '2026-11-27 15:01:00+00', 60,
     'America/Toronto', NULL, 'Mozilla/5.0 (Linux; Android 11; CUBOT X30) Chrome/120.0 Mobile Safari/537.36',
     false, NULL),
    ('00000000-0000-4000-8000-000000000006', 'vid-d', '2026-11-27 15:31:50+00', '2026-11-27 15:35:00+00', 190,
     'America/Toronto', NULL, 'Mozilla/5.0 (Linux; Android 11; CUBOT X30) Chrome/120.0 Mobile Safari/537.36',
     false, NULL),
    ('00000000-0000-4000-8000-000000000007', 'vid-bot', '2026-11-27 15:00:00+00', '2026-11-27 15:00:00+00', 0,
     'America/Los_Angeles', NULL,
     'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0 Safari/537.36 (compatible; meta-webindexer/1.1 (+https://developers.facebook.com/docs/sharing/webmasters/crawler))',
     false, NULL),
    ('00000000-0000-4000-8000-000000000008', 'vid-ads', '2026-11-27 15:00:00+00', '2026-11-27 15:00:00+00', 0,
     'America/Chicago', NULL,
     'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; Mozilla/5.0, Google-AdWords-Express) Chrome/131.0 Safari/537.36',
     false, NULL);

DO $$
DECLARE
    r record;
BEGIN
    SELECT * INTO r FROM public.site_visits_full WHERE id = '00000000-0000-4000-8000-000000000001';
    ASSERT r.chat_id = '11111111-1111-4111-8111-111111111111' AND r.any_contact AND r.any_lead AND r.any_in_crm
           AND NOT r.came_back_to_chat AND NOT r.returning, 'A1: the chat begun in the visit, its contact, lead and CRM';

    SELECT * INTO r FROM public.site_visits_full WHERE id = '00000000-0000-4000-8000-000000000002';
    ASSERT r.chat_id IS NULL AND r.lead_id IS NULL AND NOT r.any_lead AND NOT r.any_contact AND r.came_back_to_chat
           AND r.returning AND r.conversation_id = '11111111-1111-4111-8111-111111111111',
           'A2: back with the earlier chat, counted as none of this visit''s';

    SELECT * INTO r FROM public.site_visits_full WHERE id = '00000000-0000-4000-8000-000000000003';
    ASSERT r.chat_id = '33333333-3333-4333-8333-333333333333' AND r.any_lead AND r.chats_begun = 1
           AND NOT r.came_back_to_chat, 'B: the chat begun in the visit, not the earlier one the widget named';

    SELECT * INTO r FROM public.site_visits_full WHERE id = '00000000-0000-4000-8000-000000000004';
    ASSERT r.chat_id = '77777777-7777-4777-8777-777777777777' AND r.chats_begun = 2 AND r.any_contact AND r.any_lead
           AND r.visitor_email IS NULL AND r.lead_id IS NULL,
           'C: two chats begun in the visit: chat_id the latest, the outcomes counted from the earlier one that has them';

    ASSERT (SELECT chat_id FROM public.site_visits_full WHERE id = '00000000-0000-4000-8000-000000000005') IS NULL
       AND (SELECT chat_id FROM public.site_visits_full WHERE id = '00000000-0000-4000-8000-000000000006')
           = '44444444-4444-4444-8444-444444444444', 'D: a chat between two visits is the next one''s, never both';

    ASSERT (SELECT array_agg(is_bot ORDER BY id) FROM public.site_visits
            WHERE id IN ('00000000-0000-4000-8000-000000000004', '00000000-0000-4000-8000-000000000005',
                         '00000000-0000-4000-8000-000000000007', '00000000-0000-4000-8000-000000000008'))
           = ARRAY[false, false, true, true], 'bots: meta-webindexer and Google-AdWords-Express, not Instagram or Cubot';

    ASSERT (SELECT array_agg(coalesce(country, '-') ORDER BY id) FROM public.site_visits
            WHERE id IN ('00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000003',
                         '00000000-0000-4000-8000-000000000004', '00000000-0000-4000-8000-000000000005'))
           = ARRAY['US', 'IN', 'GB', 'CA'], 'country: from the time zone (old names too), the widget''s own kept';

    SELECT sum(visits) AS visits, sum(chats) AS chats, sum(contacts) AS contacts, sum(leads) AS leads,
           sum(in_crm) AS in_crm, sum(came_back_to_chat) AS back
      INTO r FROM public.site_visits_daily;
    ASSERT (r.visits, r.chats, r.contacts, r.leads, r.in_crm, r.back) = (6, 4, 2, 3, 1, 1),
           format('daily: people only, each chat in the visit it began in, got %s', r);
END
$$;

-- A row written as the API writes it (an upsert that ignores duplicates): the country from its time zone, a zone of
-- no country leaves none, and is_bot is worked out, never written.
INSERT INTO public.site_visits (visitor_id, started_at, ended_at, tz, user_agent) VALUES
    ('vid-new', '2026-11-29 10:00:00+00', '2026-11-29 10:00:00+00', 'Europe/Kiev', 'GoogleOther'),
    ('vid-utc', '2026-11-29 10:00:00+00', '2026-11-29 10:00:00+00', 'Etc/UTC', NULL)
ON CONFLICT (visitor_id, started_at) DO NOTHING;

DO $$
BEGIN
    ASSERT (SELECT (country, is_bot) FROM public.site_visits WHERE visitor_id = 'vid-new') = ('UA'::text, true),
           'a new row: UA from Europe/Kiev, GoogleOther a bot';
    ASSERT (SELECT (country IS NULL, is_bot) FROM public.site_visits WHERE visitor_id = 'vid-utc') = (true, false),
           'a zone of no country, no browser line: no country, no bot';
    BEGIN
        INSERT INTO public.site_visits (visitor_id, started_at, ended_at, is_bot)
        VALUES ('vid-x', '2026-11-29 10:00:00+00', '2026-11-29 10:00:00+00', false);
        RAISE EXCEPTION 'is_bot was written';
    EXCEPTION WHEN generated_always THEN
        NULL;
    END;
END
$$;

ROLLBACK;
