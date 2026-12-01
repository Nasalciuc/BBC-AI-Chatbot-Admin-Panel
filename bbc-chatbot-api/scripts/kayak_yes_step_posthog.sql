-- The yes-step test on the Kayak card (30 Nov 2026, app.services.yes_step_test), read in PostHog (HogQL, execute-sql):
-- per side (`yes_step` on the card's proactive_shown; "out" for a card out of the test) and device, one row per visit
-- (session) that saw the Kayak card, each outcome counted once and only from the visit's first Kayak card on:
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
-- Before the test (all "out"), 23 Nov to 30 Nov 20:00 UTC, counted from the card on: phones 4,367 cards, 145 answered,
-- 116 fields, 235 with a contact or the form (5.38 per 100); computers 906 cards, 86 (9.49 per 100). Counted over the
-- whole visit instead, a form sent before the card counted too: 2 of 6,452 phone visits in 14 days.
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
  SELECT e.sid AS sid,
         argMinIf(e.ys_raw, e.timestamp, e.is_card) AS ys,
         argMinIf(e.dev_raw, e.timestamp, e.is_card) AS dev,
         -- What happened from the card on: a form sent before the card is not the card's (CodeRabbit #303).
         countIf(e.event = 'proactive_engaged' AND e.timestamp >= e.card_at) > 0 AS a,
         countIf(e.event = 'chat_channel_opened' AND e.auto AND e.timestamp >= e.card_at) > 0 AS f,
         countIf(e.event = 'chat_channel_typed' AND e.timestamp >= e.card_at) > 0 AS t,
         countIf(e.event = 'chat_channel_refused' AND e.timestamp >= e.card_at) > 0 AS r,
         countIf(e.event = 'chat_channel_given' AND e.timestamp >= e.card_at) > 0 AS g,
         countIf(e.event = 'quote_form_submitted' AND e.timestamp >= e.card_at) > 0 AS q
  FROM (
    SELECT $session_id AS sid,
           event,
           timestamp,
           properties.yes_step AS ys_raw,
           properties.$device_type AS dev_raw,
           properties.auto = true AS auto,
           event = 'proactive_shown' AND properties.trigger = 'kayak' AS is_card,
           -- The visit's first Kayak card, on every row of the visit (one scan, no join).
           minIf(timestamp, event = 'proactive_shown' AND properties.trigger = 'kayak')
             OVER (PARTITION BY $session_id) AS card_at
    FROM events
    WHERE timestamp >= now() - INTERVAL 14 DAY
      AND properties.$host LIKE '%buybusinessclass%'
      AND event IN ('proactive_shown', 'proactive_engaged', 'chat_channel_opened', 'chat_channel_typed',
                    'chat_channel_refused', 'chat_channel_given', 'quote_form_submitted')
  ) AS e
  WHERE e.card_at > toDateTime('2000-01-01')
  GROUP BY e.sid
) AS s
GROUP BY arm, device
ORDER BY arm, cards DESC
