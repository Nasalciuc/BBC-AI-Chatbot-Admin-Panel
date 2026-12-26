-- evals/kb/snapshot.sql: the knowledge base as production has it today, in the shape of kb_snapshot.json.
--
-- Read-only. Run it in the Supabase SQL editor (or with psql) and save the one cell it returns as
-- evals/kb/kb_snapshot.json, unchanged. Then, from bbc-chatbot-api/:
--     python evals/kb/run.py --engine none
-- which checks the file's rules, its fingerprint among them (a snapshot edited by hand does not pass: an entry is
-- corrected in the knowledge base, never here), and says which entries still lack their two written questions
-- (questions.jsonl).
with kb as (
  select e.id::text as id, e.tunnel, e.title, e.content, coalesce(c.name, '') as category,
         to_char(e.updated_at at time zone 'utc', 'YYYY-MM-DD') as updated,
         to_char(e.created_at at time zone 'utc', 'YYYY-MM-DD') as created
  from public.kb_entries e
  left join public.kb_categories c on c.id = e.category_id
  where e.is_active
)
select jsonb_pretty(jsonb_build_object(
         'taken_at', to_char(now() at time zone 'utc', 'YYYY-MM-DD'),
         'source', 'public.kb_entries where is_active (production), with the category''s name',
         'fingerprint', md5(string_agg(concat_ws('|', id, tunnel, title, content, category, updated, created),
                                       E'\n' order by id collate "C")),
         'entries', jsonb_agg(jsonb_build_object('id', id, 'tunnel', tunnel, 'title', title, 'content', content,
                                                 'category', category, 'updated', updated, 'created', created)
                              order by tunnel, title)
       )) as kb_snapshot
from kb;
