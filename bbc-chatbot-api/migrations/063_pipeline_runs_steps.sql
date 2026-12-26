-- 063 (26 Dec 2026): pipeline_runs.steps, where one reply's time went and what the knowledge search saw.
--
-- APPLIED: nu
-- The code of this PR runs without it: the row is stored as before, without the column, and the column is tried
-- again every minute (app.db.supabase.create_pipeline_run; /health/detail -> reply_trace says "missing").
--
-- Why. A reply took 5.4 s at the median (pipeline_runs.latency_ms, 12-26 Dec 2026) and the model's own call 2.1 s;
-- where the rest went was written only as [PERF] lines in a log kept 30 days. And the knowledge search kept nothing
-- but how many entries passed its threshold: Qdrant refused every search from 29 May to 16 Nov 2026 (0 of 9,785
-- replies had a KB entry) and no number showed it; since then 1 reply in 100 gets an entry, and nothing says whether
-- the right entry was just under the threshold or does not exist.
--
-- What it adds: one nullable jsonb column, written once per reply by app.pipeline.orchestrator from the turn's trace
-- (app/pipeline/turn_trace.py):
--   {"ms":    {"setup": 120, "intent": 740, "extraction": 310, "crm": 2, "kb_search": 15, "generate": 4100,
--              "validate": 3, "deliver": 180},
--    "model": {"calls": 2, "ms": 4300},
--    "kb":    {"state": "ok", "threshold": 0.6, "used": 0, "ms": 240,
--              "top": [{"id": "<point id>", "score": 0.52, "title": "FAQ: Service fee?", "source": "jivo_faq"}]}}
-- kb.state: ok | failed | off | not_worth | skipped_intent; kb.ms: the search's own time (it runs beside other
-- steps, so ms.kb_search is only the wait left). kb.top: the best candidates, with the title and the source the
-- index holds for each (the index has more than public.kb_entries: FAQ answers and pages of the site that scripts
-- wrote straight into it, so an id alone cannot be looked up). No name, e-mail, phone or word a client wrote.
-- Scores are kept as the search gave them, not rounded: 0.59999 is under a threshold of 0.6.
--
-- Which turns have one: those that reach the pipeline's end, the only ones that ever wrote a row here. A turn that
-- answers and leaves early (a "no" to the summary, a callback reply, a goodbye) writes no row, and neither does one
-- that times out or crashes: its trace goes to the log (app.pipeline.orchestrator._log_unfinished_trace). The times
-- read from this column are those of turns that finished.
--
-- No row is rewritten (a nullable column without a default is metadata only); lock_timeout: gives up after 5 s
-- instead of queueing every reply's insert behind a long transaction that holds the table.

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE public.pipeline_runs ADD COLUMN IF NOT EXISTS steps jsonb;

COMMENT ON COLUMN public.pipeline_runs.steps IS
  'The turn''s trace (app/pipeline/turn_trace.py): ms per pipeline step, model calls and their ms, and what the KB '
  'search saw (state, its own ms, threshold, best candidates with scores). No client text.';

COMMIT;
