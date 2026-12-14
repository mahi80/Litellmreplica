"""Response cache: exact match, plus optional semantic match on single-turn prompts.

config.yaml:
  cache:
    enabled: true
    ttl: 3600                    # seconds
    only_deterministic: false    # true = cache only requests with temperature 0
    charge: false                # false = cache hits are free (still logged as cache_hit)
    semantic:                    # optional: reuse answers to *similar* single-turn questions
      threshold: 0.95            # cosine similarity
      embedding_model: {provider: openai, model: text-embedding-3-small, api_key: os.environ/OPENAI_API_KEY}
      vector_store: {type: sql}  # sql (default, brute force) | pgvector (Postgres) | qdrant
      # vector_store: {type: qdrant, url: http://localhost:6333, api_key: ..., collection: quotagw_cache}

Semantic matching only applies to requests with exactly one user message, no tools, no images:
reusing an answer across different conversation histories would be wrong.
"""
import hashlib
import json
import math
import time
import uuid

from .providers import Deployment, embed
from .providers.common import text_of

SKIP_PARAMS = {"user", "stream", "stream_options"}


class SQLVectors:
    """Default: vectors stored next to the cached response; brute-force cosine over the newest 500."""
    stores_embedding = True

    def __init__(self, store):
        self.store = store

    async def add(self, t, key, model, vec):
        pass  # saved with the cache row itself

    async def search(self, t, model, vec, since):
        best, best_key = 0.0, None
        for ck, emb in await t(self.store.cache_candidates, model, since):
            s = cosine(vec, json.loads(emb))
            if s > best:
                best, best_key = s, ck
        return (best_key, best) if best_key else None


class PgVectors:
    """pgvector in the same Postgres database (DATABASE_URL=postgresql://..., needs the `vector` extension)."""
    stores_embedding = False

    def __init__(self, store):
        if store.kind != "postgres":
            raise ValueError("vector_store: pgvector needs DATABASE_URL=postgresql://")
        self.store = store
        with store.tx() as t:
            t.x("CREATE EXTENSION IF NOT EXISTS vector")
            t.x("""CREATE TABLE IF NOT EXISTS cache_vectors(
                   key TEXT PRIMARY KEY, model TEXT, created DOUBLE PRECISION, embedding vector)""")
            t.x("CREATE INDEX IF NOT EXISTS cache_vectors_model ON cache_vectors(model, created)")

    @staticmethod
    def lit(vec):
        return "[" + ",".join(f"{x:.7g}" for x in vec) + "]"

    def _add(self, key, model, vec):
        with self.store.tx() as t:
            t.x("""INSERT INTO cache_vectors VALUES(?,?,?,?::vector)
                   ON CONFLICT(key) DO UPDATE SET embedding=excluded.embedding, created=excluded.created""",
                (key, model, time.time(), self.lit(vec)))

    def _search(self, model, vec, since):
        v = self.lit(vec)
        with self.store.tx() as t:
            r = t.x("""SELECT key, 1 - (embedding <=> ?::vector) FROM cache_vectors
                       WHERE model=? AND created>=? AND vector_dims(embedding)=?
                       ORDER BY embedding <=> ?::vector LIMIT 1""", (v, model, since, len(vec), v)).one()
        return (r[0], float(r[1])) if r else None

    async def add(self, t, key, model, vec):
        await t(self._add, key, model, vec)

    async def search(self, t, model, vec, since):
        return await t(self._search, model, vec, since)


class QdrantVectors:
    """Qdrant over its REST API (no client library needed)."""
    stores_embedding = False

    def __init__(self, cfg: dict, client):
        self.url = cfg.get("url", "http://localhost:6333").rstrip("/")
        self.collection = cfg.get("collection", "quotagw_cache")
        self.headers = {"api-key": cfg["api_key"]} if cfg.get("api_key") else {}
        self.client, self.ready = client, False

    async def _ensure(self, dim):
        if self.ready:
            return
        r = await self.client.get(f"{self.url}/collections/{self.collection}", headers=self.headers)
        if r.status_code == 404:
            await self.client.put(f"{self.url}/collections/{self.collection}", headers=self.headers,
                                  json={"vectors": {"size": dim, "distance": "Cosine"}})
        self.ready = True

    async def add(self, t, key, model, vec):
        await self._ensure(len(vec))
        point = {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)), "vector": vec,
                 "payload": {"key": key, "model": model, "created": time.time()}}
        await self.client.put(f"{self.url}/collections/{self.collection}/points?wait=true",
                              json={"points": [point]}, headers=self.headers)

    async def search(self, t, model, vec, since):
        await self._ensure(len(vec))
        r = await self.client.post(f"{self.url}/collections/{self.collection}/points/search", headers=self.headers, json={
            "vector": vec, "limit": 1, "with_payload": True,
            "filter": {"must": [{"key": "model", "match": {"value": model}}, {"key": "created", "range": {"gte": since}}]}})
        hits = (r.json().get("result") or []) if r.status_code == 200 else []
        return (hits[0]["payload"]["key"], float(hits[0]["score"])) if hits else None


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class ResponseCache:
    def __init__(self, store, cfg: dict | None, http_client=None):
        cfg = cfg or {}
        self.store, self.client = store, http_client
        self.enabled = bool(cfg.get("enabled", False))
        self.ttl = float(cfg.get("ttl", 3600))
        self.only_deterministic = bool(cfg.get("only_deterministic", False))
        self.charge = bool(cfg.get("charge", False))
        sem = cfg.get("semantic") or {}
        self.threshold = float(sem.get("threshold", 0.95))
        em = sem.get("embedding_model")
        self.embedder = Deployment.from_dict({"model_name": "_embed", **em}) if em else None
        vs = sem.get("vector_store") or {"type": "sql"}
        if not self.embedder:
            self.vectors = None
        elif vs.get("type") == "pgvector":
            self.vectors = PgVectors(store)
        elif vs.get("type") == "qdrant":
            self.vectors = QdrantVectors(vs, http_client)
        else:
            self.vectors = SQLVectors(store)

    def applies(self, params: dict) -> bool:
        if not self.enabled:
            return False
        return not self.only_deterministic or params.get("temperature") == 0

    @staticmethod
    def key(model, messages, params, max_tokens) -> str:
        p = {k: v for k, v in params.items() if k not in SKIP_PARAMS}
        raw = json.dumps({"m": model, "msgs": messages, "p": p, "max": max_tokens}, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()

    def _semantic_text(self, messages, params) -> str | None:
        if not self.embedder or params.get("tools"):
            return None
        turns = [m for m in messages if m["role"] not in ("system", "developer")]
        if len(turns) != 1 or turns[0]["role"] != "user" or not isinstance(turns[0].get("content"), str):
            return None
        system = " ".join(text_of(m.get("content")) for m in messages if m["role"] in ("system", "developer"))
        return (system + "\n" + turns[0]["content"]).strip()

    async def _embed(self, text):
        return (await embed(self.client, self.embedder, [text]))[0]

    async def lookup(self, t, model, messages, params, max_tokens):
        """-> (hit dict or None, key, embedding-or-None to store on miss)."""
        k = self.key(model, messages, params, max_tokens)
        since = time.time() - self.ttl
        row = await t(self.store.cache_get, k, since)
        if row:
            return self._hit(row), k, None
        text = self._semantic_text(messages, params)
        if not text:
            return None, k, None
        try:
            vec = await self._embed(text)
        except Exception:
            return None, k, None  # embedding failure must never break the request
        try:
            found = await self.vectors.search(t, model, vec, since)
        except Exception:
            found = None  # vector store down: behave like a miss
        best_key, best = found if found else (None, 0.0)
        if best_key and best >= self.threshold:
            row = await t(self.store.cache_get, best_key, since)
            if row:
                hit = self._hit(row)
                hit["similarity"] = round(best, 4)
                return hit, k, None
        return None, k, vec

    @staticmethod
    def _hit(row):
        resp = json.loads(row[0])
        return {**resp, "prompt_tokens": int(row[1]), "completion_tokens": int(row[2])}

    async def save(self, t, k, model, result, embedding=None):
        if not (result.text or result.tool_calls):
            return
        resp = json.dumps({"text": result.text, "tool_calls": result.tool_calls, "finish_reason": result.finish_reason})
        keep_in_sql = embedding and self.vectors and self.vectors.stores_embedding
        await t(self.store.cache_put, k, model, resp, result.prompt_tokens, result.completion_tokens,
                json.dumps(embedding) if keep_in_sql else None)
        if embedding and self.vectors and not self.vectors.stores_embedding:
            await self.vectors.add(t, k, model, embedding)
