-- 062 (21 Dec 2026): the Facebook Page's automatic replies, stored as agents' messages on Messenger chats.
--
-- APPLIED: da (production, 22 Dec 2026, after the merge: the 4 rows named below). A data fix, not a schema
-- change: the code of this PR runs the same with or without it. It only corrects what the panel shows for chats
-- older than the PR.
--
-- Why: Meta's automatic replies (Business Suite, Inbox, Automations) come back to the webhook as echoes, and until
-- this PR an echo was stored as an agent's message. The panel showed "Agent" where nobody had written, and the
-- message moved the agents' clocks. From this PR on an echo is a system line tagged page_inbox
-- (app.services.messenger_channel.PAGE_LINE); this file gives the rows stored before it the same shape.
--
-- What it changes: only the agent rows of Messenger chats whose text is one of Meta's two automatic texts seen in
-- production (4 rows on 21 Dec 2026: chats #3804, #3810, #4719, #4907). A message a person wrote, from the panel or
-- from the Page's inbox, starts differently and is left alone. conversations.last_agent_message_at of those chats
-- is NOT recomputed here (an UPDATE on conversations moves updated_at, which the chat list and the thread's age
-- read): it stays a little wrong on those four chats and nothing reads it for a decision once they are closed.
--
-- Check first (run alone, expect the rows above and nothing else):
--   SELECT c.chat_number, m.created_at, left(m.content, 40)
--   FROM public.messages m JOIN public.conversations c ON c.id = m.conversation_id
--   WHERE c.metadata->>'chat_channel' = 'messenger' AND m.role = 'agent'
--     AND (regexp_replace(m.content, '\s+', ' ', 'g')
--          LIKE 'Hi, thanks for contacting us. We''ve received your message%'
--       OR regexp_replace(m.content, '\s+', ' ', 'g')
--          LIKE 'Hello, Thank you for reaching out to BuyBusinessClass! Your message is important to us%');

BEGIN;
SET LOCAL lock_timeout = '5s';

UPDATE public.messages m
SET role = 'system',
    model_used = 'page_inbox',
    content = 'Sent from the Facebook Page, not by an agent here (an automatic reply or the Page inbox): "'
              || m.content || '"'
FROM public.conversations c
WHERE c.id = m.conversation_id
  AND c.metadata->>'chat_channel' = 'messenger'
  AND m.role = 'agent'
  AND (regexp_replace(m.content, '\s+', ' ', 'g')
       LIKE 'Hi, thanks for contacting us. We''ve received your message%'
    OR regexp_replace(m.content, '\s+', ' ', 'g')
       LIKE 'Hello, Thank you for reaching out to BuyBusinessClass! Your message is important to us%');

COMMIT;
