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

Semantic matching only applies to requests with exactly one user message, no tools, no images:
reusing an answer across different conversation histories would be wrong.
"""
import hashlib
import json
import math
import time

from .providers import Deployment, embed
from .providers.common import text_of

SKIP_PARAMS = {"user", "stream", "stream_options"}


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
        best, best_key = 0.0, None
        for ck, emb in await t(self.store.cache_candidates, model, since):
            s = cosine(vec, json.loads(emb))
            if s > best:
                best, best_key = s, ck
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
        await t(self.store.cache_put, k, model, resp, result.prompt_tokens, result.completion_tokens,
                json.dumps(embedding) if embedding else None)
