-- One working channel is enough (CONTACT_ONE_CHANNEL, 2 Dec 2026): after the contact a client left with a channel
-- button (a card, the row beside the quote form), is the other contact still asked for, and what comes of the chat?
-- Per day and per first channel. Aggregates only: no message text, email, phone or name is selected.
--
--   chats             the client's first contact came from a channel button ("Email: ..." or "Text message: ...");
--   went_on           the client wrote again after it;
--   other_asked       of those that went on: Skye asked for the other contact (a number after the email, an email
--                     after the number), the contact named inside the question itself ("What's the best number to
--                     reach you?"). Read from her own words, so it counts the question, not the answer;
--   other_named       of those that went on, the wider reading: the contact is named anywhere in a message that holds
--                     a question. It also catches an ask spread over two sentences ("I'll need a number too. Could
--                     you share it?") and a few messages that are no ask ("No email is needed. When do you fly?").
--                     Neither column is exact: the strict one still counts a question that only names the contact
--                     in its own clause ("Your phone is saved, which dates work?") and misses an ask over two
--                     sentences. Read the two side by side; a gap between them is where to read the chats;
--   asked_and_silent  the client never wrote again after the contact, and Skye's reply named the other contact in a
--                     question (the wider reading). Kept apart, so the rate is a share of the chats that went on;
--   both_now          both contacts are on the conversation now (given after the ask, or by an agent);
--   quotable          the lead holds the route, a departure date and the travellers;
--   in_crm            the lead reached the CRM.
-- A "number" in Skye's words is not always a phone ("I'll get you real numbers"), so the phone is read as "phone",
-- "your number", "best number", "a number" (not "a number of"), "number to reach" and the call-or-text offers.
-- Before the switch (whole days, 26 Nov - 2 Dec 2026 UTC): of 128 email chats that went on, 55 were asked for a
-- number (57 by the wider reading); of 19 number chats that went on, 16 were asked for an email. With it on,
-- other_asked should fall to the chats where the client asked for that channel themselves, and quotable per 100
-- chats should not fall.
with terms as (
  select '(phone|(your|best|good|mobile|cell|contact)\s+number|a\s+number(?!\s+of)|(what|which)\s+number'
         || '|number\s+(to|for|where|so|should)|a text or|quick call|text or a call|call or a text|would a text)'
           as phone,
         'e-?mail' as email,
         -- From the contact's name to the question mark, inside one sentence (a semicolon ends one too).
         '[^.!?;\n]*\?' as to_the_question
), first_contact as (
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
         bool_or(m.role = 'ai' and m.created_at > ch.contact_at and case ch.first_channel
           when 'email' then m.content ~* (t.phone || t.to_the_question)
           else m.content ~* (t.email || t.to_the_question) and m.content !~* 'text or email' end) as other_asked,
         bool_or(m.role = 'ai' and m.created_at > ch.contact_at and m.content ~ '\?' and case ch.first_channel
           when 'email' then m.content ~* t.phone
           else m.content ~* t.email and m.content !~* 'text or email' end) as other_named
  from chats ch join messages m on m.conversation_id = ch.id cross join terms t
  group by ch.id, ch.day, ch.first_channel
)
select r.day, r.first_channel,
       count(*) as chats,
       count(*) filter (where r.went_on) as went_on,
       count(*) filter (where r.went_on and r.other_asked) as other_asked,
       count(*) filter (where r.went_on and r.other_named) as other_named,
       round(100.0 * count(*) filter (where r.went_on and r.other_asked)
             / nullif(count(*) filter (where r.went_on), 0), 1) as other_asked_per_100_that_went_on,
       count(*) filter (where not r.went_on and r.other_named) as asked_and_silent,
       count(*) filter (where c.visitor_email is not null and c.visitor_phone is not null) as both_now,
       count(*) filter (where l.origin_code is not null and l.destination_code is not null
                              and l.departure_date is not null and l.passengers is not null) as quotable,
       count(*) filter (where l.crm_lead_id is not null) as in_crm
from read r
join conversations c on c.id = r.id
left join leads l on l.conversation_id = r.id
group by grouping sets ((r.day, r.first_channel), (r.first_channel))
order by r.day nulls first, r.first_channel;
