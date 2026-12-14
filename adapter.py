"""Quota-aware LLM adapter (no LiteLLM). Talks to any OpenAI-compatible /chat/completions
endpoint: OpenAI, Azure OpenAI, Groq, Together, vLLM, Ollama (/v1), LM Studio...

    llm = QuotaLLM(quota, base_url=..., api_key=..., model=...)
    text, usage = await llm.chat(user_id, messages)
    async for piece in llm.stream(user_id, messages): ...
"""
import json
import os
from typing import AsyncIterator

import httpx

from quota import TokenQuota, QuotaExceeded  # noqa: F401  (re-export)


def estimate_tokens(text: str) -> int:
    """Cheap estimate (~4 chars/token). Swap in tiktoken for exactness if you want."""
    return max(1, len(text) // 4 + 1)


def estimate_messages(messages: list[dict]) -> int:
    return sum(estimate_tokens(m.get("content") or "") + 4 for m in messages) + 3


class QuotaLLM:
    def __init__(self, quota: TokenQuota, base_url: str, api_key: str, model: str,
                 max_output_tokens: int = 1024, azure_api_version: str | None = None, timeout: float = 120):
        self.quota, self.model, self.max_out = quota, model, max_output_tokens
        self.base_url = base_url.rstrip("/")
        self.azure_api_version = azure_api_version
        headers = {"api-key": api_key} if azure_api_version else {"Authorization": f"Bearer {api_key}"}
        self.client = httpx.AsyncClient(headers=headers, timeout=timeout)

    # ---- internals ----
    def _url(self) -> str:
        if self.azure_api_version:  # base_url = https://<res>.openai.azure.com/openai/deployments/<deployment>
            return f"{self.base_url}/chat/completions?api-version={self.azure_api_version}"
        return f"{self.base_url}/chat/completions"

    def _plan(self, user_id: str, messages: list[dict], max_tokens: int | None):
        """Reserve prompt + output budget; shrink max_tokens to what's left today."""
        prompt_est = estimate_messages(messages)
        remaining = self.quota.usage(user_id)["remaining"]
        out = min(max_tokens or self.max_out, remaining - prompt_est)
        if out < 32:  # not enough left for a useful answer -> block now
            u = self.quota.usage(user_id)
            raise QuotaExceeded(u["used"], u["limit"], u["resets_at"])
        rid = self.quota.reserve(user_id, prompt_est + out)
        return rid, prompt_est, out

    # ---- public ----
    async def chat(self, user_id: str, messages: list[dict], max_tokens: int | None = None, **params):
        rid, prompt_est, out = self._plan(user_id, messages, max_tokens)
        try:
            r = await self.client.post(self._url(), json={"model": self.model, "messages": messages,
                                                          "max_tokens": out, **params})
            r.raise_for_status()
            data = r.json()
            text = data["choices"][0]["message"]["content"] or ""
            usage = data.get("usage") or {}
            total = usage.get("total_tokens") or prompt_est + estimate_tokens(text)
            self.quota.commit(rid, total)
            return text, {"total_tokens": total, **usage}
        except Exception:
            self.quota.release(rid)
            raise

    async def stream(self, user_id: str, messages: list[dict], max_tokens: int | None = None,
                     **params) -> AsyncIterator[str]:
        """Yields text deltas. Charges real usage at the end, even if the client disconnects."""
        rid, prompt_est, out = self._plan(user_id, messages, max_tokens)
        body = {"model": self.model, "messages": messages, "max_tokens": out, "stream": True,
                "stream_options": {"include_usage": True}, **params}
        text, real_total, started = "", None, False
        try:
            async with self.client.stream("POST", self._url(), json=body) as r:
                r.raise_for_status()
                started = True
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    chunk = json.loads(payload)
                    if chunk.get("usage"):
                        real_total = chunk["usage"].get("total_tokens")
                    for ch in chunk.get("choices") or []:
                        piece = (ch.get("delta") or {}).get("content")
                        if piece:
                            text += piece
                            yield piece
        finally:
            if started:  # charge what was actually consumed
                self.quota.commit(rid, real_total or prompt_est + estimate_tokens(text))
            else:
                self.quota.release(rid)


def from_env(quota: TokenQuota) -> QuotaLLM:
    return QuotaLLM(
        quota,
        base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"),
        api_key=os.getenv("LLM_API_KEY", ""),
        model=os.getenv("LLM_MODEL", "gpt-4o-mini"),
        max_output_tokens=int(os.getenv("LLM_MAX_OUTPUT", "1024")),
        azure_api_version=os.getenv("AZURE_API_VERSION") or None,
    )
