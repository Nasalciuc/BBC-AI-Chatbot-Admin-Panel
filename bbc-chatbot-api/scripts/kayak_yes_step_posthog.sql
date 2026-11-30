-- The yes-step test on the Kayak card (30 Nov 2026, app.services.yes_step_test), read in PostHog (HogQL, execute-sql):
-- per side (`yes_step` on the card's proactive_shown; "out" for a card out of the test) and device, one row per visit
-- (session) that saw the Kayak card, counted once whatever happened after it:
--
--   cards          the Kayak card was shown;
--   n_answered     the visitor answered it (proactive_engaged);
--   n_field_opened the contact field opened by itself after the yes;
--   n_typed        something was typed or brought into the field (chat_channel_typed, bbc-widget fieldMeasure.ts);
--   n_refused      the field refused a send (chat_channel_refused);
--   n_given        a contact went out from a field (chat_channel_given);
--   n_contact_or_form  a contact from a field, or the site's own quote form sent (quote_form_submitted): the request,
--                  whichever way it came;
--   per_100_cards  that, for each 100 cards: the measure the test is judged on (Codex, 30 Nov: each visit once).
--
-- How the field ended in each visit, and why: chat_channel_left (`how`: back, switch, replaced, chat_closed,
-- page_hidden) with `typed`, `refused`, `secs`, and `send_in_view` / `keyboard` on every field event. The contact the
-- server kept is in Supabase: scripts/kayak_yes_step.sql. Read-only, aggregates only.
-- On 23-30 Nov, before the test (all "out"): phones 3,931 cards, 131 answered, 107 fields, 211 with a contact or the
-- form (5.37 per 100); computers 820 cards, 77 (9.39 per 100).
SELECT coalesce(nullIf(toString(s.ys), ''), 'out') AS arm, s.dev AS device,
       count() AS cards,
       countIf(s.a) AS n_answered,
       countIf(s.f) AS n_field_opened,
       countIf(s.t) AS n_typed,
       countIf(s.r) AS n_refused,
       countIf(s.g) AS n_given,
       countIf(s.g OR s.q) AS n_contact_or_form,
       round(100 * countIf(s.g OR s.q) / count(), 2) AS per_100_cards
FROM (
  SELECT $session_id AS sid,
         argMinIf(properties.yes_step, timestamp, event = 'proactive_shown' AND properties.trigger = 'kayak') AS ys,
         argMinIf(properties.$device_type, timestamp, event = 'proactive_shown' AND properties.trigger = 'kayak') AS dev,
         minIf(timestamp, event = 'proactive_shown' AND properties.trigger = 'kayak') AS shown_at,
         countIf(event = 'proactive_engaged') > 0 AS a,
         countIf(event = 'chat_channel_opened' AND properties.auto = true) > 0 AS f,
         countIf(event = 'chat_channel_typed') > 0 AS t,
         countIf(event = 'chat_channel_refused') > 0 AS r,
         countIf(event = 'chat_channel_given') > 0 AS g,
         countIf(event = 'quote_form_submitted') > 0 AS q
  FROM events
  WHERE timestamp >= now() - INTERVAL 14 DAY
    AND properties.$host LIKE '%buybusinessclass%'
    AND event IN ('proactive_shown', 'proactive_engaged', 'chat_channel_opened', 'chat_channel_typed',
                  'chat_channel_refused', 'chat_channel_given', 'quote_form_submitted')
  GROUP BY sid
  HAVING shown_at > toDateTime('2000-01-01')
) AS s
GROUP BY arm, device
ORDER BY arm, cards DESC
