"""Router: model aliases -> deployments, with fallbacks, retries, cooldowns and load balancing."""
import asyncio
import json
import random
import time

import httpx

from .anthropic import stream_anthropic
from .bedrock import stream_bedrock
from .common import FATAL_STATUS, RETRYABLE_STATUS, Deployment, ProviderError
from .gemini import stream_gemini
from .openai import stream_openai

PROVIDERS = {"openai": stream_openai, "azure": stream_openai, "anthropic": stream_anthropic,
             "gemini": stream_gemini, "bedrock": stream_bedrock}


# ------------------------------------------------------------------ Router
class Router:
    def __init__(self, model_list: list[dict], retries: int = 1, timeout: float = 120,
                 cooldown_secs: float = 60, strategy: str = "fallback", client: httpx.AsyncClient | None = None,
                 fallbacks: dict | None = None):
        self.deployments = [Deployment.from_dict(d) for d in model_list]
        self.retries, self.cooldown_secs, self.strategy = retries, cooldown_secs, strategy
        self.fallbacks = fallbacks or {}  # {"gpt-4o": ["claude", "default"]}: other aliases to try after a group fails
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10))

    @classmethod
    def from_settings(cls, s, client=None):
        r = s.router
        return cls(s.model_list, retries=int(r.get("retries", 1)), timeout=float(r.get("timeout", 120)),
                   cooldown_secs=float(r.get("cooldown_secs", 60)), strategy=r.get("strategy", "fallback"),
                   fallbacks=r.get("fallbacks"), client=client)

    def model_names(self) -> list[str]:
        return list(dict.fromkeys(d.model_name for d in self.deployments))

    def default_model(self) -> str:
        return self.deployments[0].model_name

    def has_model(self, name: str) -> bool:
        return any(d.model_name == name for d in self.deployments)

    def candidates(self, model_name: str) -> list[Deployment]:
        order = []
        for name in [model_name, *self.fallbacks.get(model_name, [])]:
            group = [d for d in self.deployments if d.model_name == name]
            if self.strategy == "shuffle":
                random.shuffle(group)
            order += group
        now = time.time()
        healthy = [d for d in order if d.cooldown_until <= now]
        return healthy or order  # if everything is cooling down, try anyway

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
                    status = getattr(e, "status", None)
                    if status in FATAL_STATUS:
                        raise
                    if status is not None and status not in RETRYABLE_STATUS:
                        break  # auth/404 etc: this deployment is misconfigured, go to the next one
                    if attempt < self.retries:
                        await asyncio.sleep(min(0.25 * 2 ** attempt, 4))
            d.cooldown_until = time.time() + self.cooldown_secs
        raise last or ProviderError(f"no deployment for model '{model_name}'", 404)
