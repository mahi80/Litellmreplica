"""Anthropic Messages API (native): text, images, tools, streaming usage."""
import json

import httpx

from .common import (Deployment, ProviderError, image_url_of, json_args, parse_data_url, parts_of,
                     raise_for_status, sse_data, text_of, tool_choice_of, tool_defs)

STOP = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls",
        "refusal": "content_filter", "pause_turn": "stop"}


def _content_blocks(content) -> list[dict]:
    blocks = []
    for p in parts_of(content):
        if p.get("type") == "text" and p.get("text"):
            blocks.append({"type": "text", "text": p["text"]})
        elif p.get("type") == "image_url":
            url = image_url_of(p)
            data = parse_data_url(url)
            src = ({"type": "base64", "media_type": data[0], "data": data[1]} if data
                   else {"type": "url", "url": url})
            blocks.append({"type": "image", "source": src})
    return blocks


def to_anthropic(messages):
    system, out = [], []
    for m in messages:
        role = m["role"]
        if role in ("system", "developer"):
            system.append(text_of(m.get("content")))
            continue
        if role == "tool":
            role, blocks = "user", [{"type": "tool_result", "tool_use_id": m.get("tool_call_id"),
                                     "content": text_of(m.get("content"))}]
        elif role == "assistant":
            blocks = [{"type": "text", "text": t} for t in [text_of(m.get("content"))] if t]
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                blocks.append({"type": "tool_use", "id": tc.get("id"), "name": fn.get("name"),
                               "input": json_args(fn.get("arguments"))})
        else:
            role, blocks = "user", _content_blocks(m.get("content"))
        if not blocks:
            continue
        if out and out[-1]["role"] == role:  # Anthropic needs alternating roles
            out[-1]["content"] += blocks
        else:
            out.append({"role": role, "content": blocks})
    if out and out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "(continue)"}]})
    return "\n\n".join(s for s in system if s), out


async def stream_anthropic(client: httpx.AsyncClient, d: Deployment, messages, max_tokens, params):
    system, msgs = to_anthropic(messages)
    body = {"model": d.model, "messages": msgs, "max_tokens": max_tokens, "stream": True}
    if system:
        body["system"] = system
    for k in ("temperature", "top_p"):
        if k in params:
            body[k] = params[k]
    if "stop" in params:
        body["stop_sequences"] = params["stop"] if isinstance(params["stop"], list) else [params["stop"]]
    tools = tool_defs(params)
    if tools:
        body["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                         for t in tools]
        mode, name = tool_choice_of(params)
        choice = {"auto": {"type": "auto"}, "required": {"type": "any"}, "none": {"type": "none"},
                  "function": {"type": "tool", "name": name}}[mode]
        if params.get("parallel_tool_calls") is False and mode != "none":
            choice["disable_parallel_tool_use"] = True
        body["tool_choice"] = choice
    headers = {"x-api-key": d.api_key, "anthropic-version": "2023-06-01", **d.extra_headers}

    prompt = completion = 0
    tool_index = {}  # anthropic content block index -> openai tool_calls index
    async with client.stream("POST", f"{d.api_base}/v1/messages", json=body, headers=headers) as r:
        await raise_for_status(r)
        async for ev in sse_data(r):
            t = ev.get("type")
            if t == "message_start":
                u = (ev.get("message") or {}).get("usage") or {}
                prompt = (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                          + u.get("cache_creation_input_tokens", 0))
            elif t == "content_block_start":
                cb = ev.get("content_block") or {}
                if cb.get("type") == "tool_use":
                    tool_index[ev.get("index")] = len(tool_index)
                    yield "tool_call", {"index": tool_index[ev.get("index")], "id": cb.get("id"),
                                        "name": cb.get("name"), "arguments": ""}
            elif t == "content_block_delta":
                delta = ev.get("delta") or {}
                if delta.get("type") == "text_delta":
                    yield "text", delta["text"]
                elif delta.get("type") == "input_json_delta" and ev.get("index") in tool_index:
                    yield "tool_call", {"index": tool_index[ev["index"]], "id": None, "name": None,
                                        "arguments": delta.get("partial_json", "")}
            elif t == "message_delta":
                completion = (ev.get("usage") or {}).get("output_tokens", completion)
                reason = (ev.get("delta") or {}).get("stop_reason")
                if reason:
                    yield "finish", STOP.get(reason, "stop")
            elif t == "error":
                raise ProviderError(json.dumps(ev.get("error")), 529)
    yield "usage", {"prompt_tokens": prompt, "completion_tokens": completion}
