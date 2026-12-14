"""Provider adapters + router (fallbacks, retries, cooldowns, load balancing).

Every provider is called in streaming mode and normalised to events:
    ("text", "...")                                   text delta
    ("usage", {"prompt_tokens", "completion_tokens"}) real usage, if the provider sends it
The router adds ("deployment", Deployment) before the first event.

Providers
- openai    : any OpenAI-compatible /chat/completions (OpenAI, Groq, Together, OpenRouter,
              vLLM, Ollama /v1, LM Studio, Gemini's OpenAI endpoint, DeepSeek...)
- azure     : Azure OpenAI (api-key header + api-version)
- anthropic : Anthropic Messages API (native)
"""
import asyncio
import json
import random
import time
from dataclasses import dataclass, field

import httpx

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
FATAL_STATUS = {400, 413, 422}  # the request itself is bad: don't try other deployments


class ProviderError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


@dataclass
class Deployment:
    model_name: str            # public alias users call, e.g. "default", "gpt-4o-mini", "fast"
    provider: str              # openai | azure | anthropic
    model: str                 # provider model / Azure deployment name
    api_base: str = ""
    api_key: str = ""
    api_version: str | None = None
    max_output_tokens: int = 1024
    extra_headers: dict = field(default_factory=dict)
    cooldown_until: float = 0.0

    @property
    def label(self):
        return f"{self.provider}/{self.model}"

    @classmethod
    def from_dict(cls, d: dict) -> "Deployment":
        p = d.get("provider", "openai")
        base = d.get("api_base") or {"openai": "https://api.openai.com/v1",
                                     "anthropic": "https://api.anthropic.com"}.get(p, "")
        return cls(model_name=d["model_name"], provider=p, model=d["model"], api_base=base.rstrip("/"),
                   api_key=d.get("api_key", ""), api_version=d.get("api_version"),
                   max_output_tokens=int(d.get("max_output_tokens", 1024)), extra_headers=d.get("headers", {}))


async def _raise_for_status(r: httpx.Response):
    if r.status_code >= 400:
        body = (await r.aread()).decode(errors="replace")[:500]
        raise ProviderError(f"{r.status_code}: {body}", r.status_code)


async def _sse_data(r: httpx.Response):
    async for line in r.aiter_lines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                yield json.loads(payload)


# ------------------------------------------------------------------ OpenAI / Azure
async def stream_openai(client: httpx.AsyncClient, d: Deployment, messages, max_tokens, params):
    if d.provider == "azure":
        url = f"{d.api_base}/chat/completions?api-version={d.api_version or '2024-10-21'}"
        headers = {"api-key": d.api_key}
    else:
        url = f"{d.api_base}/chat/completions"
        headers = {"Authorization": f"Bearer {d.api_key}"} if d.api_key else {}
    body = {"model": d.model, "messages": messages, "max_tokens": max_tokens, "stream": True,
            "stream_options": {"include_usage": True}, **params}
    async with client.stream("POST", url, json=body, headers={**headers, **d.extra_headers}) as r:
        await _raise_for_status(r)
        async for chunk in _sse_data(r):
            if chunk.get("usage"):
                u = chunk["usage"]
                yield "usage", {"prompt_tokens": u.get("prompt_tokens", 0),
                                "completion_tokens": u.get("completion_tokens", 0)}
            for ch in chunk.get("choices") or []:
                piece = (ch.get("delta") or {}).get("content")
                if piece:
                    yield "text", piece


# ------------------------------------------------------------------ Anthropic
def to_anthropic(messages):
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system" and isinstance(m["content"], str))
    msgs = []
    for m in messages:
        if m["role"] not in ("user", "assistant"):
            continue
        if msgs and msgs[-1]["role"] == m["role"]:  # Anthropic needs alternating roles
            msgs[-1]["content"] += "\n\n" + (m["content"] or "")
        else:
            msgs.append({"role": m["role"], "content": m["content"] or ""})
    if msgs and msgs[0]["role"] != "user":
        msgs.insert(0, {"role": "user", "content": "(continue)"})
    return system, msgs


async def stream_anthropic(client: httpx.AsyncClient, d: Deployment, messages, max_tokens, params):
    system, msgs = to_anthropic(messages)
    body = {"model": d.model, "messages": msgs, "max_tokens": max_tokens, "stream": True}
    if system:
        body["system"] = system
    for k in ("temperature", "top_p", "stop_sequences"):
        if k in params:
            body[k] = params[k]
    if "stop" in params:
        body["stop_sequences"] = params["stop"] if isinstance(params["stop"], list) else [params["stop"]]
    headers = {"x-api-key": d.api_key, "anthropic-version": "2023-06-01", **d.extra_headers}
    prompt = completion = 0
    async with client.stream("POST", f"{d.api_base}/v1/messages", json=body, headers=headers) as r:
        await _raise_for_status(r)
        async for ev in _sse_data(r):
            t = ev.get("type")
            if t == "message_start":
                u = (ev.get("message") or {}).get("usage") or {}
                prompt = u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
            elif t == "content_block_delta" and (ev.get("delta") or {}).get("type") == "text_delta":
                yield "text", ev["delta"]["text"]
            elif t == "message_delta":
                completion = (ev.get("usage") or {}).get("output_tokens", completion)
            elif t == "error":
                raise ProviderError(str(ev.get("error")), 529)
    yield "usage", {"prompt_tokens": prompt, "completion_tokens": completion}


PROVIDERS = {"openai": stream_openai, "azure": stream_openai, "anthropic": stream_anthropic}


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
