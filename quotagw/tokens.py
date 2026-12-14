"""Token counting: exact with tiktoken when available, else ~4 chars/token.

Used only for the *pre-call reservation*; final billing uses the provider's real usage.
tiktoken downloads its BPE tables on first use. If that fails (offline/air-gapped),
we fall back to the estimate and never retry the download in this process.
"""
import json
from functools import lru_cache

IMAGE_TOKENS = 800  # conservative per-image reservation (real usage is reconciled afterwards)
_TIKTOKEN_OK = True


@lru_cache(maxsize=32)
def _encoder(model: str):
    global _TIKTOKEN_OK
    if not _TIKTOKEN_OK:
        return None
    try:
        import tiktoken
        try:
            return tiktoken.encoding_for_model(model)
        except KeyError:
            return tiktoken.get_encoding("o200k_base")
    except Exception:
        _TIKTOKEN_OK = False
        return None


def count_text(text: str, model: str = "gpt-4o-mini") -> int:
    if not text:
        return 0
    enc = _encoder(model)
    if enc is not None:
        return len(enc.encode(text, disallowed_special=()))
    return len(text) // 4 + 1


def count_messages(messages: list[dict], model: str = "gpt-4o-mini", tools: list | None = None) -> int:
    """OpenAI-style overhead: ~4 tokens/message + 3 for the reply primer; images and tools included."""
    total = 3
    for m in messages:
        total += 4
        c = m.get("content")
        if isinstance(c, list):
            for p in c:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "text":
                    total += count_text(p.get("text", ""), model)
                elif p.get("type") in ("image_url", "input_image", "image"):
                    total += IMAGE_TOKENS
        elif c:
            total += count_text(str(c), model)
        if m.get("tool_calls"):
            total += count_text(json.dumps(m["tool_calls"]), model)
    if tools:
        total += count_text(json.dumps(tools), model)
    return total


def exact() -> bool:
    return _encoder("gpt-4o-mini") is not None
