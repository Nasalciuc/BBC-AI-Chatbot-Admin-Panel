-- The question after the contact (29 Nov 2026, AFTER_CONTACT_NEXT_DETAIL): does the new question make clients say
-- more, and does Skye keep what they say? Per site, per arm (the words shown), per kind of question (what the
-- request lacked): the funnel the audit asked for, in order, and the same before the first message of an agent.
-- Aggregates only: no message text, email, phone or name is selected.
--
--   asked     the answer to a channel tap was sent (metadata.after_contact_ask, both arms; the control's kind is what
--             the new words would have asked, so the arms compare like with like);
--   seen      approximate: the client wrote after it, or the page was in view at least 5 s after it
--             (metadata.pres_seen_at, the widget's last beat in view);
--   replied   the client wrote after it (any message; an "ok" or a smile is never stored as an answer there);
--   tapped    a button under the dates question (metadata.after_contact_tap, 30 Nov 2026: "Keep these dates", "Check
--             nearby dates", "Change trip");
--   typed     the client wrote words of their own after it (a message that is not a tap's);
--   saved     an answer filled the lead (metadata.after_contact_answer, or the answer to the one question a tap opens:
--             after_contact_followup_answer; the bot's reading, on any path, a tap included);
--   asked_now the detail the question asked is on the lead now (by the bot or the agent);
--   complete  the lead has the route and a time (dates, or a rough time: intent_signals.travel_when).
-- "_before_agent": the same, before the first message of an agent (an agent's own questions are not Skye's).
-- saved_per_100: the owner's measure (30 Nov): clients who left a new detail, saved on the lead, before the first
-- message of an agent, for each 100 contacts the channel tap captured.
-- The arms are compared where the question asks for something (kind <> 'extras'): the trip's missing part, or, with
-- the route and the dates known, whether the dates move ('flex').
-- /health card_buttons (after_contact_next, _same, _lead_unread, _unrecorded, keep_dates, near_dates, change_trip,
-- dates_not_kept) and after_contact_answers (by path, "tap" among them) count the same steps live.
with asks as (
  select c.id,
         coalesce(c.metadata->>'site', 'bbc') as site,
         c.metadata->'after_contact_ask'->>'shown' as shown,
         c.metadata->'after_contact_ask'->>'next' as kind,
         (c.metadata->'after_contact_ask'->>'at')::timestamptz as asked_at,
         (c.metadata->'after_contact_answer'->>'at')::timestamptz as answered_at,
         (c.metadata->'after_contact_followup_answer'->>'at')::timestamptz as followup_answered_at,
         (c.metadata->'after_contact_tap'->>'at')::timestamptz as tapped_at,
         nullif(c.metadata->'after_contact_tap'->>'user_message_id', '') as tap_message_id,
         case when c.metadata->>'pres_seen_at' ~ '^\d{4}-' then (c.metadata->>'pres_seen_at')::timestamptz end as seen_at
  from conversations c
  where c.metadata ? 'after_contact_ask'
    and coalesce(c.is_decoy, false) = false
    and (c.metadata->'after_contact_ask'->>'at')::timestamptz >= now() - interval '28 days'
),
first_agent as (
  select m.conversation_id, min(m.created_at) as at
  from messages m join asks on asks.id = m.conversation_id
  where m.role = 'agent'
  group by 1
),
replies as (
  select asks.id,
         bool_or(m.created_at > asks.asked_at) as replied,
         bool_or(m.created_at > asks.asked_at and (fa.at is null or m.created_at < fa.at)) as replied_before_agent,
         bool_or(m.created_at > asks.asked_at and (fa.at is null or m.created_at < fa.at)
                 and m.id::text is distinct from asks.tap_message_id) as typed_before_agent
  from asks
  left join first_agent fa on fa.conversation_id = asks.id
  left join messages m on m.conversation_id = asks.id and m.role = 'user'
  group by asks.id
),
leads_now as (
  select l.conversation_id,
         l.origin_code is not null as has_origin,
         l.destination_code is not null as has_destination,
         (l.departure_date is not null
           or (jsonb_typeof(l.intent_signals) = 'object' and l.intent_signals ? 'travel_when')) as has_time,
         (jsonb_typeof(l.intent_signals) = 'object' and l.intent_signals ? 'date_flexible') as has_dates_move
  from leads l join asks on asks.id = l.conversation_id
),
funnel as (
  select asks.site, asks.shown, asks.kind,
         true as asked,
         coalesce(r.replied, false) or (asks.seen_at >= asks.asked_at + interval '5 seconds') as seen,
         coalesce(r.replied, false) as replied,
         coalesce(r.replied_before_agent, false) as replied_before_agent,
         asks.tapped_at is not null and (fa.at is null or asks.tapped_at < fa.at) as tapped_before_agent,
         coalesce(r.typed_before_agent, false) as typed_before_agent,
         asks.answered_at is not null or asks.followup_answered_at is not null as saved,
         (asks.answered_at is not null and (fa.at is null or asks.answered_at < fa.at))
           or (asks.followup_answered_at is not null and (fa.at is null or asks.followup_answered_at < fa.at))
           as saved_before_agent,
         case asks.kind
           when 'origin' then coalesce(ln.has_origin, false)
           when 'dates' then coalesce(ln.has_time, false)
           when 'flex' then coalesce(ln.has_dates_move, false)
           when 'destination' then coalesce(ln.has_destination, false)
           when 'region_city' then coalesce(ln.has_destination, false)
           when 'confirm_only' then coalesce(ln.has_destination, false)
           when 'extras' then null
           else coalesce(ln.has_origin and ln.has_destination, false)
         end as asked_now,
         coalesce(ln.has_origin and ln.has_destination and ln.has_time, false) as complete
  from asks
  left join replies r on r.id = asks.id
  left join first_agent fa on fa.conversation_id = asks.id
  left join leads_now ln on ln.conversation_id = asks.id
)
select site, shown as arm, kind,
       -- A row with no kind sums its arm: where the question asks for something (the audit's comparison), or where
       -- the trip was known and the extras were asked.
       case when grouping(kind) = 1 then case when lacking then 'asks something' else 'trip known' end end
         as all_kinds,
       count(*) as asked,
       count(*) filter (where seen) as seen,
       count(*) filter (where replied) as replied,
       count(*) filter (where replied_before_agent) as replied_before_agent,
       count(*) filter (where tapped_before_agent) as tapped_before_agent,
       count(*) filter (where typed_before_agent) as typed_before_agent,
       count(*) filter (where saved) as saved,
       count(*) filter (where saved_before_agent) as saved_before_agent,
       count(*) filter (where asked_now) as asked_detail_now,
       count(*) filter (where complete) as route_and_time,
       round(100.0 * count(*) filter (where saved_before_agent) / nullif(count(*), 0), 1) as saved_per_100,
       round(100.0 * count(*) filter (where replied_before_agent) / nullif(count(*), 0), 1) as replied_before_agent_pct,
       round(100.0 * count(*) filter (where complete) / nullif(count(*), 0), 1) as route_and_time_pct
from (select *, kind <> 'extras' as lacking from funnel) f
group by grouping sets ((site, shown, lacking, kind), (site, shown, lacking))
order by site, arm, lacking desc, kind nulls first;
