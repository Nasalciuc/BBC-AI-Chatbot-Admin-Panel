"""SCRATCH BRANCH ONLY (never merged): which way of embedding reproduces what production's search delivered?

For the messages production's own count is known for (Question.prod_delivered), each hypothesis about how the index
was built is scored by how often it delivers exactly as many entries as production did.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
for _k, _v in (("SUPABASE_URL", "https://eval.invalid"), ("SUPABASE_KEY", "x"), ("ANTHROPIC_API_KEY", "")):
    os.environ.setdefault(_k, _v)

from fastembed import TextEmbedding  # noqa: E402
from fastembed.common.model_description import ModelSource, PoolingType  # noqa: E402

from app.db import qdrant  # noqa: E402
from evals.kb import dataset, engine  # noqa: E402

snapshot, questions = dataset.load_snapshot(), dataset.load_questions()
known = [q for q in questions if q.prod_delivered is not None]
HF = "Qdrant/all-MiniLM-L6-v2-onnx"


class E:
    def __init__(self, name, model):
        self.name, self._m = name, model

    def embed(self, texts):
        return [[float(x) for x in v] for v in self._m.embed(list(texts))]


embedders = [E("mean", TextEmbedding("sentence-transformers/all-MiniLM-L6-v2"))]
for label, pooling, norm in (("cls", PoolingType.CLS, True), ("mean2", PoolingType.MEAN, True)):
    name = f"probe/all-MiniLM-L6-v2-{label}"
    TextEmbedding.add_custom_model(model=name, pooling=pooling, normalization=norm, sources=ModelSource(hf=HF),
                                   dim=384, model_file="model.onnx")
    embedders.append(E(label, TextEmbedding(name)))

TEXTS = {
    "title - content (prod code)": lambda e: qdrant.embedded_text(e.title, e.content),
    "title only": lambda e: e.title,
    "content only": lambda e: e.content,
    "title. content": lambda e: f"{e.title}. {e.content}",
    "title: content": lambda e: f"{e.title}: {e.content}",
    "title newline content": lambda e: f"{e.title}\n{e.content}",
}
best = None
for emb in embedders:
    qv = [engine._unit(v) for v in emb.embed([q.text for q in known])]
    for tname, tf in TEXTS.items():
        docs = [engine._unit(v) for v in emb.embed([tf(e) for e in snapshot.entries])]
        for filt in (True, False):
            same = side = 0
            rows = []
            for q, v in zip(known, qv):
                pool = sorted((engine._dot(v, d) for e, d in zip(snapshot.entries, docs)
                               if not filt or e.tunnel == q.tunnel), reverse=True)[:3]
                n = sum(1 for s in pool if s >= qdrant.SCORE_THRESHOLD) if qdrant.worth_searching(q.text) else 0
                same += n == q.prod_delivered
                side += (n > 0) == (q.prod_delivered > 0)
                rows.append((q.text[:60], q.prod_delivered, n, [round(s, 2) for s in pool]))
            print(f"PROBE {emb.name:5} | {tname:28} | tunnel filter={filt!s:5} | same count {same}/{len(known)} "
                  f"| same side {side}/{len(known)}")
            if best is None or same > best[0]:
                best = (same, emb.name, tname, filt, rows)
print(f"PROBE BEST: {best[1]} | {best[2]} | tunnel filter={best[3]} | {best[0]}/{len(known)}")
for text, prod, n, pool in best[4]:
    if prod != n:
        print(f"PROBE   differs: prod {prod} vs {n} {pool} | {text}")
# The distribution of the best scores under the best hypothesis, to see how far from the threshold things sit.
print("PROBE best-hypothesis rows (prod, engine, top3):")
for text, prod, n, pool in best[4]:
    print(f"PROBE   {prod} {n} {pool} | {text}")
