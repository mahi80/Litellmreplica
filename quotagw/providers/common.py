"""Shared types and helpers for provider adapters.

Internal message format = OpenAI Chat Completions format:
  {"role": "user", "content": "text" | [{"type": "text", "text": ...}, {"type": "image_url", "image_url": {"url": ...}}]}
  {"role": "assistant", "content": "...", "tool_calls": [{"id", "type": "function", "function": {"name", "arguments"}}]}
  {"role": "tool", "tool_call_id": "...", "content": "..."}

Every adapter is an async generator of normalised events:
  ("text", str)
  ("tool_call", {"index": int, "id": str|None, "name": str|None, "arguments": str})   # OpenAI-style deltas
  ("usage", {"prompt_tokens": int, "completion_tokens": int})
  ("finish", "stop" | "length" | "tool_calls" | "content_filter")
"""
import base64
import hashlib
import json
from dataclasses import dataclass, field

import httpx

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
FATAL_STATUS = {400, 413, 422}  # the request itself is bad: don't try other deployments
MAX_IMAGE_BYTES = 10 * 1024 * 1024

KNOWN_KEYS = {"model_name", "provider", "model", "api_base", "api_key", "api_version", "max_output_tokens", "headers"}


class ProviderError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


@dataclass
class Deployment:
    model_name: str            # public alias users call, e.g. "default", "fast", "claude"
    provider: str              # openai | azure | anthropic | gemini | bedrock
    model: str                 # provider model id / Azure deployment / Bedrock modelId
    api_base: str = ""
    api_key: str = ""
    api_version: str | None = None
    max_output_tokens: int = 1024
    extra_headers: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)  # provider-specific: aws_region, max_tokens_param, ...
    cooldown_until: float = 0.0

    @property
    def label(self):
        return f"{self.provider}/{self.model}"

    @property
    def mode(self) -> str:
        return self.extra.get("mode", "chat")

    @property
    def uid(self) -> str:
        """Stable id across instances (for shared cooldowns)."""
        raw = f"{self.model_name}|{self.provider}|{self.model}|{self.api_base}"
        return hashlib.sha1(raw.encode()).hexdigest()[:12]

    @classmethod
    def from_dict(cls, d: dict) -> "Deployment":
        p = d.get("provider", "openai")
        base = d.get("api_base") or {"openai": "https://api.openai.com/v1",
                                     "anthropic": "https://api.anthropic.com",
                                     "gemini": "https://generativelanguage.googleapis.com"}.get(p, "")
        return cls(model_name=d["model_name"], provider=p, model=d["model"], api_base=base.rstrip("/"),
                   api_key=d.get("api_key", ""), api_version=d.get("api_version"),
                   max_output_tokens=int(d.get("max_output_tokens", 1024)), extra_headers=d.get("headers", {}),
                   extra={k: v for k, v in d.items() if k not in KNOWN_KEYS})


async def raise_for_status(r: httpx.Response):
    if r.status_code >= 400:
        body = (await r.aread()).decode(errors="replace")[:500]
        raise ProviderError(f"{r.status_code}: {body}", r.status_code)


async def sse_data(r: httpx.Response):
    async for line in r.aiter_lines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                yield json.loads(payload)


def text_of(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")


def parts_of(content) -> list[dict]:
    """Normalise content to a list of {"type": "text"|"image_url", ...} parts."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    return [p for p in content if isinstance(p, dict)]


def image_url_of(part: dict) -> str:
    iu = part.get("image_url")
    return iu.get("url", "") if isinstance(iu, dict) else (iu or "")


def parse_data_url(url: str) -> tuple[str, str] | None:
    """data:image/png;base64,AAAA -> ("image/png", "AAAA")"""
    if not url.startswith("data:") or ";base64," not in url:
        return None
    head, b64 = url[5:].split(";base64,", 1)
    return head or "image/png", b64


async def image_bytes(client: httpx.AsyncClient, url: str) -> tuple[str, bytes]:
    """Return (media_type, raw bytes) for a data: URL or an http(s) URL (downloaded, max 10 MB)."""
    parsed = parse_data_url(url)
    if parsed:
        return parsed[0], base64.b64decode(parsed[1])
    if not url.startswith(("http://", "https://")):
        raise ProviderError("image_url must be a data: or http(s) URL", 400)
    r = await client.get(url, follow_redirects=True)
    if r.status_code >= 400 or len(r.content) > MAX_IMAGE_BYTES:
        raise ProviderError(f"could not fetch image ({r.status_code})", 400)
    return r.headers.get("content-type", "image/png").split(";")[0], r.content


def tool_defs(params: dict) -> list[dict]:
    """OpenAI `tools` -> [{"name", "description", "parameters"}] (functions only)."""
    out = []
    for t in params.get("tools") or []:
        f = t.get("function") if t.get("type", "function") == "function" else None
        if f and f.get("name"):
            out.append({"name": f["name"], "description": f.get("description", ""),
                        "parameters": f.get("parameters") or {"type": "object", "properties": {}}})
    return out


def tool_choice_of(params: dict) -> tuple[str, str | None]:
    """-> (mode, function_name): mode in auto | none | required | function"""
    tc = params.get("tool_choice")
    if isinstance(tc, dict):
        return "function", (tc.get("function") or {}).get("name")
    if tc in ("none", "required", "auto"):
        return tc, None
    return "auto", None


def tool_names_by_id(messages) -> dict:
    """tool_call_id -> function name, from earlier assistant messages (Gemini/Bedrock need names on results)."""
    out = {}
    for m in messages:
        for tc in m.get("tool_calls") or []:
            out[tc.get("id")] = (tc.get("function") or {}).get("name")
    return out


def json_args(s) -> dict:
    if isinstance(s, dict):
        return s
    try:
        v = json.loads(s or "{}")
        return v if isinstance(v, dict) else {"value": v}
    except json.JSONDecodeError:
        return {"_raw": s}
