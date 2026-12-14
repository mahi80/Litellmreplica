"""OpenAI-compatible and Azure OpenAI. Messages, tools and images pass through unchanged."""
import httpx

from .common import Deployment, raise_for_status, sse_data


async def stream_openai(client: httpx.AsyncClient, d: Deployment, messages, max_tokens, params):
    if d.provider == "azure":
        url = f"{d.api_base}/chat/completions?api-version={d.api_version or '2024-10-21'}"
        headers = {"api-key": d.api_key}
    else:
        url = f"{d.api_base}/chat/completions"
        headers = {"Authorization": f"Bearer {d.api_key}"} if d.api_key else {}
    # reasoning models (o-series, gpt-5) want max_completion_tokens: set `max_tokens_param` in config
    body = {"model": d.model, "messages": messages, d.extra.get("max_tokens_param", "max_tokens"): max_tokens,
            "stream": True, "stream_options": {"include_usage": True}, **params}
    async with client.stream("POST", url, json=body, headers={**headers, **d.extra_headers}) as r:
        await raise_for_status(r)
        async for chunk in sse_data(r):
            if chunk.get("usage"):
                u = chunk["usage"]
                yield "usage", {"prompt_tokens": u.get("prompt_tokens", 0),
                                "completion_tokens": u.get("completion_tokens", 0)}
            for ch in chunk.get("choices") or []:
                delta = ch.get("delta") or {}
                if delta.get("content"):
                    yield "text", delta["content"]
                for tc in delta.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    yield "tool_call", {"index": tc.get("index", 0), "id": tc.get("id"), "name": fn.get("name"),
                                        "arguments": fn.get("arguments") or ""}
                if ch.get("finish_reason"):
                    yield "finish", ch["finish_reason"]


async def embed_openai(client: httpx.AsyncClient, d: Deployment, inputs: list[str], params: dict):
    """OpenAI-compatible /embeddings -> (vectors, prompt_tokens or None)."""
    if d.provider == "azure":
        url, headers = f"{d.api_base}/embeddings?api-version={d.api_version or '2024-10-21'}", {"api-key": d.api_key}
    else:
        url, headers = f"{d.api_base}/embeddings", ({"Authorization": f"Bearer {d.api_key}"} if d.api_key else {})
    body = {"model": d.model, "input": inputs}
    if params.get("dimensions"):
        body["dimensions"] = params["dimensions"]
    r = await client.post(url, json=body, headers={**headers, **d.extra_headers})
    await raise_for_status(r)
    data = r.json()
    vectors = [x["embedding"] for x in sorted(data["data"], key=lambda x: x["index"])]
    return vectors, (data.get("usage") or {}).get("prompt_tokens")


async def embed(client: httpx.AsyncClient, d: Deployment, texts: list[str]) -> list[list[float]]:
    """Vectors only (used by the semantic cache)."""
    from .router import EMBEDDERS
    return (await EMBEDDERS.get(d.provider, embed_openai)(client, d, texts, {}))[0]
