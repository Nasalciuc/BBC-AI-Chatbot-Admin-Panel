"""SCRATCH BRANCH ONLY (never merged): does adding the FAQ seeded straight into the index (scripts/seed_faq.py)
explain what production's search delivered?"""
import os
import sys
from pathlib import Path

API = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(API))
sys.path.insert(0, str(API / "scripts"))
for _k, _v in (("SUPABASE_URL", "https://eval.invalid"), ("SUPABASE_KEY", "x"), ("ANTHROPIC_API_KEY", "")):
    os.environ.setdefault(_k, _v)

from fastembed import TextEmbedding  # noqa: E402

import seed_faq  # noqa: E402
from app.db import qdrant  # noqa: E402
from evals.kb import dataset, engine  # noqa: E402
from evals.kb.dataset import Entry  # noqa: E402

snapshot, questions = dataset.load_snapshot(), dataset.load_questions()
known = [q for q in questions if q.prod_delivered is not None]
faq = [Entry(seed_faq.generate_id(e["title"]), e["tunnel"], e["title"], e["content"], e["category_id"])
       for e in seed_faq.FAQ_ENTRIES]
print(f"PROBE corpus: {len(snapshot.entries)} db entries, {len(faq)} seeded faq entries")


class E:
    name = "mean"

    def __init__(self):
        self._m = TextEmbedding("sentence-transformers/all-MiniLM-L6-v2")

    def embed(self, texts):
        return [[float(x) for x in v] for v in self._m.embed(list(texts))]


emb = E()
qv = [engine._unit(v) for v in emb.embed([q.text for q in known])]
for name, corpus in (("db only", list(snapshot.entries)), ("db + faq", list(snapshot.entries) + faq)):
    docs = engine.entry_vectors(corpus, emb)
    same = side = 0
    rows = []
    for q, v in zip(known, qv):
        pool = sorted(((engine._dot(v, d), e.title) for e, d in zip(corpus, docs) if e.tunnel == q.tunnel),
                      reverse=True)[:3]
        n = sum(1 for s, _ in pool if s >= qdrant.SCORE_THRESHOLD) if qdrant.worth_searching(q.text) else 0
        same += n == q.prod_delivered
        side += (n > 0) == (q.prod_delivered > 0)
        rows.append((q.text[:58], q.prod_delivered, n, [(round(s, 2), t[:34]) for s, t in pool]))
    print(f"PROBE {name:9} | same count {same}/{len(known)} | same side {side}/{len(known)}")
    for text, prod, n, pool in rows:
        if prod != n or prod:
            print(f"PROBE   [{name}] prod {prod} engine {n} | {text} | {pool}")
