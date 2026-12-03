-- One working channel is enough (CONTACT_ONE_CHANNEL, 2 Dec 2026): after the contact a client left with a channel
-- button (a card, the row beside the quote form), is the other contact still asked for, and what comes of the chat?
-- Per day and per first channel. Aggregates only: no message text, email, phone or name is selected.
--
--   chats        the client's first contact came from a channel button ("Email: ..." or "Text message: ...");
--   went_on      the client wrote again after it;
--   other_asked  Skye then asked for the other contact (a number after the email, an email after the number): read
--                from her own words, so it counts the question, not the answer;
--   both_now     both contacts are on the conversation now (given after the ask, or by an agent);
--   quotable     the lead holds the route, a departure date and the travellers;
--   in_crm       the lead reached the CRM.
-- Before the switch (26 Nov - 2 Dec 2026): of 125 email chats that went on, 58 were asked for a number; of 19 number
-- chats that went on, 16 were asked for an email. With it on, other_asked should fall to the chats where the client
-- asked for that channel themselves, and quotable per 100 chats should not fall.
with first_contact as (
  select c.id, c.created_at::date as day,
         min(m.created_at) filter (where m.role = 'user' and m.content ~* '^\s*email:') as email_at,
         min(m.created_at) filter (where m.role = 'user' and m.content ~* '^\s*text message:') as sms_at
  from conversations c join messages m on m.conversation_id = c.id
  where c.created_at >= now() - interval '28 days' and coalesce(c.is_decoy, false) = false
  group by c.id, c.created_at
), chats as (
  select f.id, f.day,
         case when f.sms_at is null or f.email_at <= f.sms_at then 'email' else 'sms' end as first_channel,
         least(f.email_at, f.sms_at) as contact_at
  from first_contact f
  where f.email_at is not null or f.sms_at is not null
), read as (
  select ch.id, ch.day, ch.first_channel,
         bool_or(m.role = 'user' and m.created_at > ch.contact_at) as went_on,
         bool_or(m.role = 'ai' and m.created_at > ch.contact_at and m.content ~ '\?' and case ch.first_channel
           when 'email' then m.content ~* '(phone|number|a text or|quick call|text or a call|call or a text|would a text)'
           else m.content ~* 'e-?mail' and m.content !~* 'text or email' end) as other_asked
  from chats ch join messages m on m.conversation_id = ch.id
  group by ch.id, ch.day, ch.first_channel
)
select r.day, r.first_channel,
       count(*) as chats,
       count(*) filter (where r.went_on) as went_on,
       count(*) filter (where r.other_asked) as other_asked,
       round(100.0 * count(*) filter (where r.other_asked) / nullif(count(*) filter (where r.went_on), 0), 1)
         as other_asked_per_100_that_went_on,
       count(*) filter (where c.visitor_email is not null and c.visitor_phone is not null) as both_now,
       count(*) filter (where l.origin_code is not null and l.destination_code is not null
                              and l.departure_date is not null and l.passengers is not null) as quotable,
       count(*) filter (where l.crm_lead_id is not null) as in_crm
from read r
join conversations c on c.id = r.id
left join leads l on l.conversation_id = r.id
group by grouping sets ((r.day, r.first_channel), (r.first_channel))
order by r.day nulls first, r.first_channel;
