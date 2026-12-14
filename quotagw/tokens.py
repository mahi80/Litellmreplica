"""Token counting: exact with tiktoken when available, else ~4 chars/token.

tiktoken downloads its BPE tables on first use. If that fails (offline/air-gapped),
we fall back to the estimate and never retry the download in this process.
"""
from functools import lru_cache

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


def count_messages(messages: list[dict], model: str = "gpt-4o-mini") -> int:
    """OpenAI-style overhead: ~4 tokens/message + 3 for the reply primer."""
    total = 3
    for m in messages:
        c = m.get("content") or ""
        if isinstance(c, list):  # multimodal parts: count text parts only
            c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
        total += 4 + count_text(c, model)
    return total


def exact() -> bool:
    return _encoder("gpt-4o-mini") is not None
