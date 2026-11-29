-- Skye's tone after launch (SKYE_TONE_V2, the reviewer's plan, point 5): per day, the sales chats, how many
-- clients repeat themselves, how many requests reach the agent's card with a wish or a note, and how many chats
-- leave a contact. Aggregates only: no message text, email, phone or name is selected.
--
-- "Repeated themselves" is a proxy: a client message with "as I said", "I already told you" and the like. It
-- undercounts (a client who simply types the detail again is not seen), so read it as a trend, before and after.
-- The replies after the contact are counted in /health too: post_sale (acks, noted, card_failed) and
-- after_contact (acks, resends, unsaved).
with chats as (
  select c.id, date_trunc('day', c.created_at) as day,
         (c.visitor_email is not null or c.visitor_phone is not null) as contact
  from conversations c
  where c.tunnel = 'sales' and coalesce(c.is_decoy, false) = false
    and c.created_at >= now() - interval '28 days'
),
repeats as (
  select m.conversation_id
  from messages m join chats on chats.id = m.conversation_id
  where m.role = 'user'
    and m.content ~* '\m(as i (said|mentioned)|i (already|just) (said|told|gave|wrote|mentioned)|i told you|like i said)\M'
  group by m.conversation_id
),
card as (
  select l.conversation_id,
         (l.intent_signals ? 'must_haves') as wishes,
         (l.notes ~ '(^|\n)(Cruise sails|Cruise ends|Return from) ') as said_notes
  from leads l join chats on chats.id = l.conversation_id
  where jsonb_typeof(l.intent_signals) = 'object'
)
select chats.day::date as day,
       count(*) as chats,
       count(repeats.conversation_id) as repeated_themselves,
       count(*) filter (where card.wishes) as wishes_on_card,
       count(*) filter (where card.said_notes) as cruise_or_way_back_notes,
       count(*) filter (where chats.contact) as with_contact,
       round(100.0 * count(*) filter (where chats.contact) / nullif(count(*), 0), 1) as contact_pct
from chats
left join repeats on repeats.conversation_id = chats.id
left join card on card.conversation_id = chats.id
group by 1 order by 1;
