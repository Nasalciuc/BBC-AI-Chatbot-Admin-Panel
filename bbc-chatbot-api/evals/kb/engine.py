"""Who says how close each entry is to a message.

local    the model production names (app.db.qdrant._EMBEDDING_MODEL), run on this machine through fastembed. No
         secret, no call to production: what CI runs. It measures the search as it would be with today's KB texts.
qdrant   production's own index, asked with the request production sends (app.db.qdrant.query_body). It measures
         the search as it is, entries that were never indexed included. Needs QDRANT_URL and QDRANT_API_KEY, reads
         only, and one request a question.

Both answer with the same thing, a ranking: every entry with its cosine similarity to the message, best first. The
tunnel filter, the threshold and the top 3 are applied afterwards (metrics.py), so one ranking serves every setting.

That the two agree is an assumption until someone runs both: Qdrant embeds on its side, with the model of the same
name. `run.py --engine qdrant` and a look at the two reports settles it.
"""

from __future__ import annotations

import math
from typing import Optional, Protocol, Sequence

from app.db import qdrant

from evals.kb.dataset import Entry

MODEL = qdrant._EMBEDDING_MODEL
Ranking = list[tuple[str, float]]            # (entry id, similarity), best first
# What a point's payload says of where it came from, by the entry's origin (dataset.ORIGINS). The database's
# entries carry no source (app.db.qdrant._upsert_sync); scripts/seed_faq.py writes "jivo_faq".
PAYLOAD_SOURCE = {"seed_faq": "jivo_faq"}


class EngineUnavailable(RuntimeError):
    """The engine cannot run here (no package, no model, no credentials): said in words, exit code 2."""


class Embedder(Protocol):
    name: str

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class FastEmbedder:
    """The production model as an ONNX file on this CPU. The first run downloads it (about 90 MB) into `cache_dir`;
    `local_files_only` refuses the download, for a machine that must stay offline."""

    def __init__(self, cache_dir: Optional[str] = None, local_files_only: bool = False) -> None:
        try:
            from fastembed import TextEmbedding
        except ImportError as e:
            raise EngineUnavailable("fastembed is not installed: pip install -r evals/kb/requirements.txt") from e
        try:
            self._model = TextEmbedding(model_name=MODEL, cache_dir=cache_dir, local_files_only=local_files_only)
        except Exception as e:
            raise EngineUnavailable(f"the embedding model {MODEL} could not be loaded ({type(e).__name__}: "
                                    f"{str(e)[:300]})") from e
        self.name = f"fastembed:{MODEL}"

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [[float(x) for x in vector] for vector in self._model.embed(list(texts))]


def _unit(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm else [0.0 for _ in vector]


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _ranked(scored: list[tuple[str, float]]) -> Ranking:
    # Ties are broken by id, so the same input always gives the same ranking.
    return sorted(scored, key=lambda pair: (-pair[1], pair[0]))


def entry_vectors(entries: Sequence[Entry], embedder: Embedder) -> list[list[float]]:
    """Each entry as production embeds it: its title, a dash and its content (app.db.qdrant.embedded_text)."""
    return [_unit(v) for v in embedder.embed([qdrant.embedded_text(e.title, e.content) for e in entries])]


def local_rankings(entries: Sequence[Entry], texts: Sequence[str], embedder: Embedder,
                   vectors: Optional[list[list[float]]] = None) -> list[Ranking]:
    """For each text, every entry with its cosine similarity. The message is embedded as it was written: production
    sends Qdrant the client's words unchanged."""
    docs = vectors if vectors is not None else entry_vectors(entries, embedder)
    out = []
    for query in embedder.embed(list(texts)):
        q = _unit(query)
        out.append(_ranked([(e.id, _dot(q, d)) for e, d in zip(entries, docs)]))
    return out


def near_duplicates(entries: Sequence[Entry], vectors: list[list[float]], at_least: float = 0.80) -> list[dict]:
    """Pairs of entries that say nearly the same thing: the search cannot tell them apart, and one of them is the
    version nobody remembers to update."""
    pairs = []
    for i, a in enumerate(entries):
        for j in range(i + 1, len(entries)):
            similarity = _dot(vectors[i], vectors[j])
            if similarity >= at_least:
                pairs.append({"a": a.title, "b": entries[j].title, "similarity": round(similarity, 3)})
    return sorted(pairs, key=lambda p: -p["similarity"])


class _Answer:
    """What the stand-in gives back: the two things the search code reads of an HTTP answer."""

    status_code = 200

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class LocalQdrant:
    """Stands where the Qdrant address would be, for a run that must not leave the machine (Skye's conversation
    suite): it answers production's own search request (/points/query) from the snapshot, with the model run here.

    Production's search code runs unchanged on top of it (app.db.qdrant._search_sync: its request, its threshold,
    its trace and its counters); only the far end is replaced, where Qdrant would embed the text and rank the
    entries. Any other request (the index check at start-up) is answered with nothing, as an empty collection would.
    """

    def __init__(self, entries: Sequence[Entry], embedder: Embedder) -> None:
        self._entries = list(entries)
        self._by_id = {e.id: e for e in self._entries}
        self._embedder = embedder
        self._vectors = entry_vectors(self._entries, embedder)
        self.searches = 0

    def post(self, url: str, json: Optional[dict] = None, **_kwargs) -> _Answer:
        if not str(url).endswith("/points/query"):
            return _Answer({"result": {}})
        body = json or {}
        tunnel = None
        for condition in (body.get("filter") or {}).get("must") or []:
            if condition.get("key") == "tunnel":
                tunnel = (condition.get("match") or {}).get("value")
        query = _unit(self._embedder.embed([str((body.get("query") or {}).get("text", ""))])[0])
        ranked = _ranked([(e.id, _dot(query, v)) for e, v in zip(self._entries, self._vectors)
                          if tunnel is None or e.tunnel == tunnel])
        floor = body.get("score_threshold")
        points = [{"id": entry_id, "score": score, "payload": self._payload(self._by_id[entry_id])}
                  for entry_id, score in ranked[:int(body.get("limit", 10))]
                  if floor is None or score >= floor]
        self.searches += 1
        return _Answer({"result": {"points": points}})

    @staticmethod
    def _payload(entry: Entry) -> dict:
        """The payload production's index holds for this entry: a point a script wrote says so, as it does there."""
        payload = {"title": entry.title, "content": entry.content, "tunnel": entry.tunnel, "category_id": None}
        if entry.origin in PAYLOAD_SOURCE:
            payload["source"] = PAYLOAD_SOURCE[entry.origin]
        return payload

    def entry(self, entry_id: str) -> Optional[Entry]:
        """The entry behind an id the search returned (the answers suite shows a judge what the model was shown)."""
        return self._by_id.get(str(entry_id))

    def put(self, *_args, **_kwargs) -> _Answer:
        return _Answer({"result": {}})

    get = delete = put


class QdrantEngine:
    """Production's index, read-only. `client` is an httpx.Client on the Qdrant address (the API's own, by default)."""

    name = f"qdrant:{MODEL}"

    def __init__(self, client=None) -> None:
        self._client = client if client is not None else qdrant._get_client()
        if self._client is None:
            raise EngineUnavailable("QDRANT_URL and QDRANT_API_KEY are not set: the live index cannot be asked")
        self._point_count: Optional[int] = None

    def point_count(self) -> int:
        """How many points the collection holds, asked once."""
        if self._point_count is None:
            resp = self._client.get(qdrant._collection_url())
            resp.raise_for_status()
            self._point_count = int((resp.json().get("result") or {}).get("points_count") or 0)
        return self._point_count

    def indexed(self) -> dict[str, dict]:
        """Every point the collection holds: id -> payload. What is here and not in the snapshot (or the reverse) is
        drift between the database and the index."""
        points: dict[str, dict] = {}
        offset = None
        while True:
            body: dict = {"limit": 256, "with_payload": True, "with_vector": False}
            if offset is not None:
                body["offset"] = offset
            resp = self._client.post(qdrant._collection_url("/points/scroll"), json=body)
            resp.raise_for_status()
            result = resp.json().get("result") or {}
            for point in result.get("points") or []:
                points[str(point.get("id"))] = point.get("payload") or {}
            offset = result.get("next_page_offset")
            if offset is None:
                return points

    def rankings(self, entries: Sequence[Entry], texts: Sequence[str]) -> list[Ranking]:
        """One search a text, without the tunnel filter and with every point of the collection asked for. An entry
        the index does not hold gets no score: it cannot be found, which is what -1.0 says in the ranking.

        Every point, not as many as the entries known here: the index holds more than those (pages of the site a
        script crawled), and with a shorter list enough of them ahead would push a known entry off it, to be
        read here as "not indexed" whatever its score (CodeRabbit #343). The request is production's own
        (query_body) but for the points' words, which are not needed: an id and a score for each."""
        known = {e.id for e in entries}
        limit = max(len(entries), self.point_count(), 64)
        out = []
        for text in texts:
            body = {**qdrant.query_body(text, None, limit), "with_payload": False}
            resp = self._client.post(qdrant._collection_url("/points/query"), json=body)
            resp.raise_for_status()
            scores = {str(p.get("id")): float(p.get("score", 0.0))
                      for p in (resp.json().get("result") or {}).get("points") or []}
            out.append(_ranked([(entry_id, scores.get(entry_id, -1.0)) for entry_id in known]))
        return out
