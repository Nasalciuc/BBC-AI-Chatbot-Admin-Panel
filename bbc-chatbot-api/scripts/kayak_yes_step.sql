-- The yes-step test on the Kayak card (30 Nov 2026, app.services.yes_step_test): after "Yes, email me the fares", one
-- line that ties the address to the trip ("Where should we email your Toronto–Budapest quote?") and a "Send my request"
-- button (trip), against the words as they were (now). Per site and side, the chats the card opened, in order:
--
--   chats        the Kayak card was answered (any button but "Not now": /chat/init wrote the side on the chat);
--   yes          the yes was answered at once with the field open (a second proactive_template message);
--   contact      the field's contact the server kept: the client's "Email: …" or "Text message: …" that the
--                question after the contact answers (metadata.after_contact_ask, which card_buttons._channel records
--                only once the contact is on the conversation). One the server could not read is asked again and
--                records nothing, so it is no contact, however it begins (CodeRabbit #302);
--   unconfirmed  the chats with those words after the yes but no question recorded: nothing says the server kept
--                the contact, so they are shown apart and never counted as one (CodeRabbit #302). Nothing recorded
--                the question before 30 Nov 2026 16:00 UTC, so every older contact is here; since then, words the
--                server could not read, or a record that failed (/health: card_buttons.after_contact_unrecorded);
--   kept         the conversation row holds an email or a phone now (by the field, typed in the chat, or the agent);
--   secs         median seconds from the yes's answer to that contact (in a chat that kept two, the later);
--   contact_per_100_yes  the test's measure: contacts the server kept from the field for each 100 yeses.
--
-- The side is written only when the widget named the one the server gave this visitor (yes_step_test.tag); chats
-- without it are out of the test (Spanish, French, the BEAT sentence, a widget from before, the switch at 0), shown
-- as "out" for scale. Aggregates only: no message text, email, phone or name is selected. The widget's events read the
-- field itself in PostHog (chat_channel_opened, _typed, _refused, _left, _given, each with yes_step).
with chats as (
  select c.id,
         coalesce(c.metadata->>'site', 'bbc') as site,
         coalesce(c.metadata->>'yes_step', 'out') as side,
         (c.visitor_email is not null or c.visitor_phone is not null) as kept,
         (c.metadata->'after_contact_ask'->>'at')::timestamptz as asked_at
  from conversations c
  where c.metadata->>'proactive_trigger' = 'kayak'
    and coalesce(c.is_decoy, false) = false
    and c.created_at >= now() - interval '28 days'
),
steps as (
  select ch.id, ch.site, ch.side, ch.kept,
         -- The opening, then the yes's answer: both written as the card's own words.
         (array_agg(m.created_at order by m.created_at) filter (where m.role = 'ai' and m.model_used = 'proactive_template'))[2]
           as yes_at,
         -- The contact the question after it answers: the latest "Email: …" or "Text message: …" before it was asked
         -- (the question is recorded under a second after the contact it follows).
         max(m.created_at) filter (
           where m.role = 'user' and m.content ~ '^(Email|Text message|Correo|SMS|E-mail) ?: '
             and m.created_at <= ch.asked_at) as contact_at,
         -- The same words with no question recorded: nothing says the server kept them.
         max(m.created_at) filter (
           where m.role = 'user' and m.content ~ '^(Email|Text message|Correo|SMS|E-mail) ?: '
             and ch.asked_at is null) as unconfirmed_at
  from chats ch
  left join messages m on m.conversation_id = ch.id
  group by ch.id, ch.site, ch.side, ch.kept, ch.asked_at
)
select site, side,
       count(*) as chats,
       count(*) filter (where yes_at is not null) as yes,
       count(*) filter (where yes_at is not null and contact_at > yes_at) as contact,
       count(*) filter (where yes_at is not null and unconfirmed_at > yes_at) as unconfirmed,
       count(*) filter (where yes_at is not null and kept) as kept,
       percentile_cont(0.5) within group (order by extract(epoch from contact_at - yes_at))
         filter (where yes_at is not null and contact_at > yes_at) as secs,
       round(100.0 * count(*) filter (where yes_at is not null and contact_at > yes_at)
             / nullif(count(*) filter (where yes_at is not null), 0), 1) as contact_per_100_yes
from steps
group by site, side
order by site, side;
