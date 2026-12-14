"""Google Gemini API (native, generativelanguage.googleapis.com): text, images, function calling."""
import base64
import json
import uuid

import httpx

from .common import (Deployment, image_bytes, image_url_of, json_args, parts_of, raise_for_status, sse_data,
                     text_of, tool_choice_of, tool_defs, tool_names_by_id)

FINISH = {"STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter", "RECITATION": "content_filter",
          "PROHIBITED_CONTENT": "content_filter", "BLOCKLIST": "content_filter", "SPII": "content_filter"}
_UNSUPPORTED_SCHEMA_KEYS = {"additionalProperties", "$schema", "strict", "$defs", "definitions", "default", "examples"}


def clean_schema(s):
    """Gemini accepts an OpenAPI subset of JSON Schema: drop keys it rejects."""
    if isinstance(s, dict):
        return {k: clean_schema(v) for k, v in s.items() if k not in _UNSUPPORTED_SCHEMA_KEYS}
    if isinstance(s, list):
        return [clean_schema(x) for x in s]
    return s


async def to_gemini(client, messages):
    system, contents = [], []
    names = tool_names_by_id(messages)
    for m in messages:
        role = m["role"]
        if role in ("system", "developer"):
            system.append(text_of(m.get("content")))
            continue
        if role == "tool":
            g_role = "user"
            raw = text_of(m.get("content"))
            try:
                resp = json.loads(raw)
                resp = resp if isinstance(resp, dict) else {"result": resp}
            except json.JSONDecodeError:
                resp = {"result": raw}
            parts = [{"functionResponse": {"name": names.get(m.get("tool_call_id")) or "tool", "response": resp}}]
        elif role == "assistant":
            g_role = "model"
            parts = [{"text": t} for t in [text_of(m.get("content"))] if t]
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                parts.append({"functionCall": {"name": fn.get("name"), "args": json_args(fn.get("arguments"))}})
        else:
            g_role, parts = "user", []
            for p in parts_of(m.get("content")):
                if p.get("type") == "text" and p.get("text"):
                    parts.append({"text": p["text"]})
                elif p.get("type") == "image_url":
                    mt, raw = await image_bytes(client, image_url_of(p))
                    parts.append({"inlineData": {"mimeType": mt, "data": base64.b64encode(raw).decode()}})
        if not parts:
            continue
        if contents and contents[-1]["role"] == g_role:
            contents[-1]["parts"] += parts
        else:
            contents.append({"role": g_role, "parts": parts})
    return "\n\n".join(s for s in system if s), contents


async def stream_gemini(client: httpx.AsyncClient, d: Deployment, messages, max_tokens, params):
    system, contents = await to_gemini(client, messages)
    gen = {"maxOutputTokens": max_tokens}
    for src, dst in (("temperature", "temperature"), ("top_p", "topP"), ("seed", "seed")):
        if src in params:
            gen[dst] = params[src]
    if "stop" in params:
        gen["stopSequences"] = params["stop"] if isinstance(params["stop"], list) else [params["stop"]]
    rf = params.get("response_format") or {}
    if rf.get("type") in ("json_object", "json_schema"):
        gen["responseMimeType"] = "application/json"
        schema = (rf.get("json_schema") or {}).get("schema")
        if schema:
            gen["responseSchema"] = clean_schema(schema)
    body = {"contents": contents, "generationConfig": gen}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    tools = tool_defs(params)
    if tools:
        body["tools"] = [{"functionDeclarations": [{"name": t["name"], "description": t["description"],
                                                    "parameters": clean_schema(t["parameters"])} for t in tools]}]
        mode, name = tool_choice_of(params)
        cfg = {"mode": {"auto": "AUTO", "none": "NONE", "required": "ANY", "function": "ANY"}[mode]}
        if name:
            cfg["allowedFunctionNames"] = [name]
        body["toolConfig"] = {"functionCallingConfig": cfg}

    url = f"{d.api_base}/v1beta/models/{d.model}:streamGenerateContent?alt=sse"
    headers = {"x-goog-api-key": d.api_key, **d.extra_headers}
    usage, n_tools, saw_tool = None, 0, False
    async with client.stream("POST", url, json=body, headers=headers) as r:
        await raise_for_status(r)
        async for chunk in sse_data(r):
            for cand in (chunk.get("candidates") or [])[:1]:
                for part in (cand.get("content") or {}).get("parts") or []:
                    if part.get("thought"):
                        continue  # thinking summaries are not part of the answer
                    if "text" in part and part["text"]:
                        yield "text", part["text"]
                    elif "functionCall" in part:
                        fc = part["functionCall"]
                        saw_tool = True
                        yield "tool_call", {"index": n_tools, "id": fc.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                                            "name": fc.get("name"), "arguments": json.dumps(fc.get("args") or {})}
                        n_tools += 1
                if cand.get("finishReason"):
                    yield "finish", "tool_calls" if saw_tool else FINISH.get(cand["finishReason"], "stop")
            if chunk.get("usageMetadata"):
                usage = chunk["usageMetadata"]  # cumulative: keep the last
    if usage:
        yield "usage", {"prompt_tokens": usage.get("promptTokenCount", 0),
                        "completion_tokens": usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)}


async def embed_gemini(client: httpx.AsyncClient, d: Deployment, inputs: list[str], params: dict):
    """batchEmbedContents -> (vectors, None): Gemini doesn't report embedding token usage."""
    req = []
    for t in inputs:
        item = {"model": f"models/{d.model}", "content": {"parts": [{"text": t}]}}
        if params.get("dimensions"):
            item["outputDimensionality"] = params["dimensions"]
        if d.extra.get("task_type"):
            item["taskType"] = d.extra["task_type"]
        req.append(item)
    r = await client.post(f"{d.api_base}/v1beta/models/{d.model}:batchEmbedContents", json={"requests": req},
                          headers={"x-goog-api-key": d.api_key, **d.extra_headers})
    await raise_for_status(r)
    return [e["values"] for e in r.json()["embeddings"]], None
