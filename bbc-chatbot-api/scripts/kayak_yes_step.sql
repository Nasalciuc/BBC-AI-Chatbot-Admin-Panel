-- The yes-step test on the Kayak card (30 Nov 2026, app.services.yes_step_test): after "Yes, email me the fares", one
-- line that ties the address to the trip ("Where should we email your Toronto–Budapest quote?") and a "Send my request"
-- button (trip), against the words as they were (now). Per site and side, the chats the card opened, in order:
--
--   chats        the Kayak card was answered (any button but "Not now": /chat/init wrote the side on the chat);
--   yes          the yes was answered at once with the field open (a second proactive_template message);
--   contact      the field's contact the server kept: the client's "Email: …" or "Text message: …" message that the
--                question after the contact names (metadata.after_contact_ask.user_message_id, which
--                card_buttons._channel records once the contact is on the conversation and the message saved). Words
--                alone never count: one the server could not read is asked again and named nowhere (CodeRabbit #302);
--   unconfirmed  the chats with those words after the yes but no message named: nothing says the server kept the
--                contact, so they are shown apart and never counted as one. Nothing named the message before #302
--                went live, so every older contact is here; since then, words the server could not read, a message
--                not saved or a question not recorded (/health: card_buttons.save_failures, after_contact_unrecorded);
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
         nullif(c.metadata->'after_contact_ask'->>'user_message_id', '') as contact_id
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
         -- The message the question after the contact names: the contact the server kept.
         max(m.created_at) filter (where m.role = 'user' and m.id::text = ch.contact_id) as contact_at,
         -- The same words with no message named: nothing says the server kept them.
         max(m.created_at) filter (
           where m.role = 'user' and m.content ~ '^(Email|Text message|Correo|SMS|E-mail) ?: '
             and ch.contact_id is null) as unconfirmed_at
  from chats ch
  left join messages m on m.conversation_id = ch.id
  group by ch.id, ch.site, ch.side, ch.kept, ch.contact_id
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
