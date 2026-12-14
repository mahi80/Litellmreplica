"""Router: model aliases -> deployments, with fallbacks, retries, cooldowns and load balancing.

Deployments have a mode: "chat" (default) or "embedding" (`mode: embedding` in model_list).
Cooldowns are per process by default; with Redis they are shared by every app instance.
"""
import asyncio
import json
import random
import time

import httpx

from .anthropic import stream_anthropic
from .bedrock import embed_bedrock, stream_bedrock
from .common import FATAL_STATUS, RETRYABLE_STATUS, Deployment, ProviderError
from .gemini import embed_gemini, stream_gemini
from .openai import embed_openai, stream_openai

PROVIDERS = {"openai": stream_openai, "azure": stream_openai, "anthropic": stream_anthropic,
             "gemini": stream_gemini, "bedrock": stream_bedrock}
EMBEDDERS = {"openai": embed_openai, "azure": embed_openai, "gemini": embed_gemini, "bedrock": embed_bedrock}


class LocalCooldowns:
    def __init__(self):
        self.until: dict[str, float] = {}

    def cooling(self, uids) -> set:
        now = time.time()
        return {u for u in uids if self.until.get(u, 0) > now}

    def cool(self, uid, secs):
        self.until[uid] = time.time() + secs


class RedisCooldowns:
    """Shared across instances: one instance seeing a provider fail spares the others the retries."""

    def __init__(self, redis_client):
        self.r = redis_client

    def cooling(self, uids) -> set:
        uids = list(uids)
        if not uids:
            return set()
        try:
            vals = self.r.mget([f"qgw:cool:{u}" for u in uids])
        except Exception:
            return set()  # Redis down: don't block traffic
        return {u for u, v in zip(uids, vals) if v}

    def cool(self, uid, secs):
        try:
            self.r.set(f"qgw:cool:{uid}", 1, ex=max(1, int(secs)))
        except Exception:
            pass


def _retry_loop_error(e):
    status = getattr(e, "status", None)
    if status in FATAL_STATUS:
        return "raise"
    if status is not None and status not in RETRYABLE_STATUS:
        return "next"  # auth/404 etc: this deployment is misconfigured, go to the next one
    return "retry"


class Router:
    def __init__(self, model_list: list[dict], retries: int = 1, timeout: float = 120,
                 cooldown_secs: float = 60, strategy: str = "fallback", client: httpx.AsyncClient | None = None,
                 fallbacks: dict | None = None, cooldowns=None):
        self.all = [Deployment.from_dict(d) for d in model_list]
        self.deployments = [d for d in self.all if d.mode == "chat"]
        self.embedders = [d for d in self.all if d.mode == "embedding"]
        self.retries, self.cooldown_secs, self.strategy = retries, cooldown_secs, strategy
        self.fallbacks = fallbacks or {}  # {"gpt-4o": ["claude", "default"]}: other aliases to try after a group fails
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10))
        self.cooldowns = cooldowns or LocalCooldowns()

    @classmethod
    def from_settings(cls, s, client=None, cooldowns=None):
        r = s.router
        return cls(s.model_list, retries=int(r.get("retries", 1)), timeout=float(r.get("timeout", 120)),
                   cooldown_secs=float(r.get("cooldown_secs", 60)), strategy=r.get("strategy", "fallback"),
                   fallbacks=r.get("fallbacks"), client=client, cooldowns=cooldowns)

    def _pool(self, mode):
        return self.embedders if mode == "embedding" else self.deployments

    def model_names(self, mode: str = "chat") -> list[str]:
        return list(dict.fromkeys(d.model_name for d in self._pool(mode)))

    def default_model(self, mode: str = "chat") -> str:
        pool = self._pool(mode)
        if not pool:
            raise ProviderError(f"no {mode} models configured", 404)
        return pool[0].model_name

    def has_model(self, name: str, mode: str = "chat") -> bool:
        return any(d.model_name == name for d in self._pool(mode))

    def is_cooling(self, d: Deployment) -> bool:
        return d.uid in self.cooldowns.cooling([d.uid])

    def candidates(self, model_name: str, mode: str = "chat") -> list[Deployment]:
        order, pool = [], self._pool(mode)
        for name in [model_name, *self.fallbacks.get(model_name, [])]:
            group = [d for d in pool if d.model_name == name]
            if self.strategy == "shuffle":
                random.shuffle(group)
            order += group
        cooling = self.cooldowns.cooling([d.uid for d in order])
        healthy = [d for d in order if d.uid not in cooling]
        return healthy or order  # if everything is cooling down, try anyway

    def _cool(self, d: Deployment):
        d.cooldown_until = time.time() + self.cooldown_secs
        self.cooldowns.cool(d.uid, self.cooldown_secs)

    def max_output(self, model_name: str) -> int:
        c = self.candidates(model_name)
        return min(d.max_output_tokens for d in c) if c else 1024

    async def stream(self, model_name: str, messages, max_tokens: int, params: dict):
        last = None
        for d in self.candidates(model_name):
            fn = PROVIDERS.get(d.provider)
            if not fn:
                last = ProviderError(f"unknown provider {d.provider}")
                continue
            for attempt in range(self.retries + 1):
                started = False
                try:
                    async for ev in fn(self.client, d, messages, min(max_tokens, d.max_output_tokens), params):
                        if not started:
                            started = True
                            yield "deployment", d
                        yield ev
                    if not started:  # empty but successful response
                        yield "deployment", d
                    return
                except (httpx.TransportError, ProviderError, json.JSONDecodeError) as e:
                    if started:
                        raise  # can't switch provider mid-answer
                    last = e
                    action = _retry_loop_error(e)
                    if action == "raise":
                        raise
                    if action == "next":
                        break
                    if attempt < self.retries:
                        await asyncio.sleep(min(0.25 * 2 ** attempt, 4))
            self._cool(d)
        raise last or ProviderError(f"no deployment for model '{model_name}'", 404)

    async def embed(self, model_name: str, inputs: list[str], params: dict):
        """-> (vectors, prompt_tokens or None, deployment). Same fallback/retry/cooldown rules as chat."""
        last = None
        for d in self.candidates(model_name, "embedding"):
            fn = EMBEDDERS.get(d.provider)
            if not fn:
                last = ProviderError(f"provider {d.provider} has no embeddings")
                continue
            for attempt in range(self.retries + 1):
                try:
                    vectors, tokens = await fn(self.client, d, inputs, params)
                    return vectors, tokens, d
                except (httpx.TransportError, ProviderError, json.JSONDecodeError, KeyError) as e:
                    last = e
                    action = _retry_loop_error(e)
                    if action == "raise":
                        raise
                    if action == "next":
                        break
                    if attempt < self.retries:
                        await asyncio.sleep(min(0.25 * 2 ** attempt, 4))
            self._cool(d)
        raise last or ProviderError(f"no embedding deployment for model '{model_name}'", 404)
