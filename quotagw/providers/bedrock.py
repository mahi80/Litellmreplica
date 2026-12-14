"""AWS Bedrock (native Converse API via boto3): any Bedrock chat model, text, images, tools.

config.yaml:
  - model_name: bedrock-claude
    provider: bedrock
    model: us.anthropic.claude-haiku-5-5-v1:0        # modelId or inference profile ARN/ID
    aws_region: us-east-1
    # aws_access_key_id / aws_secret_access_key / aws_session_token: optional, else the default AWS credential chain
"""
import asyncio
import json
import threading

import httpx

from .common import (Deployment, ProviderError, image_bytes, image_url_of, json_args, parts_of, text_of,
                     tool_choice_of, tool_defs)

STOP = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls",
        "guardrail_intervened": "content_filter", "content_filtered": "content_filter"}
STATUS = {"ThrottlingException": 429, "ServiceUnavailableException": 503, "InternalServerException": 500,
          "ModelTimeoutException": 408, "ModelNotReadyException": 503, "ValidationException": 400,
          "AccessDeniedException": 403, "ResourceNotFoundException": 404, "ModelErrorException": 502}
_clients, _lock = {}, threading.Lock()


def get_client(d: Deployment):
    """boto3 bedrock-runtime client per (region, key). Tests replace this function."""
    import boto3  # pip install boto3
    e = d.extra
    key = (e.get("aws_region"), e.get("aws_access_key_id"))
    with _lock:
        if key not in _clients:
            kw = {"region_name": e.get("aws_region")}
            for k in ("aws_access_key_id", "aws_secret_access_key", "aws_session_token"):
                if e.get(k):
                    kw[k] = e[k]
            _clients[key] = boto3.client("bedrock-runtime", **kw)
        return _clients[key]


def _error(e: Exception) -> ProviderError:
    resp = getattr(e, "response", None) or {}
    code = (resp.get("Error") or {}).get("Code", type(e).__name__)
    status = STATUS.get(code) or (resp.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 502
    return ProviderError(f"{code}: {e}", status)


async def build_request(client: httpx.AsyncClient, d: Deployment, messages, max_tokens, params) -> dict:
    system, msgs = [], []
    for m in messages:
        role = m["role"]
        if role in ("system", "developer"):
            t = text_of(m.get("content"))
            if t:
                system.append({"text": t})
            continue
        if role == "tool":
            role, blocks = "user", [{"toolResult": {"toolUseId": m.get("tool_call_id"),
                                                    "content": [{"text": text_of(m.get("content")) or "(empty)"}]}}]
        elif role == "assistant":
            blocks = [{"text": t} for t in [text_of(m.get("content"))] if t]
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                blocks.append({"toolUse": {"toolUseId": tc.get("id"), "name": fn.get("name"),
                                           "input": json_args(fn.get("arguments"))}})
        else:
            role, blocks = "user", []
            for p in parts_of(m.get("content")):
                if p.get("type") == "text" and p.get("text"):
                    blocks.append({"text": p["text"]})
                elif p.get("type") == "image_url":
                    mt, raw = await image_bytes(client, image_url_of(p))
                    fmt = mt.split("/")[-1].replace("jpg", "jpeg")
                    blocks.append({"image": {"format": fmt, "source": {"bytes": raw}}})
        if not blocks:
            continue
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += blocks
        else:
            msgs.append({"role": role, "content": blocks})
    if msgs and msgs[0]["role"] != "user":
        msgs.insert(0, {"role": "user", "content": [{"text": "(continue)"}]})

    inf = {"maxTokens": max_tokens}
    if "temperature" in params:
        inf["temperature"] = params["temperature"]
    if "top_p" in params:
        inf["topP"] = params["top_p"]
    if "stop" in params:
        inf["stopSequences"] = params["stop"] if isinstance(params["stop"], list) else [params["stop"]]
    req = {"modelId": d.model, "messages": msgs, "inferenceConfig": inf}
    if system:
        req["system"] = system
    tools = tool_defs(params)
    if tools:
        mode, name = tool_choice_of(params)
        req["toolConfig"] = {"tools": [{"toolSpec": {"name": t["name"], "description": t["description"] or t["name"],
                                                     "inputSchema": {"json": t["parameters"]}}} for t in tools]}
        if mode == "required":
            req["toolConfig"]["toolChoice"] = {"any": {}}
        elif mode == "function":
            req["toolConfig"]["toolChoice"] = {"tool": {"name": name}}
    if d.extra.get("guardrail_id"):
        req["guardrailConfig"] = {"guardrailIdentifier": d.extra["guardrail_id"],
                                  "guardrailVersion": str(d.extra.get("guardrail_version", "DRAFT"))}
    return req


async def stream_bedrock(client: httpx.AsyncClient, d: Deployment, messages, max_tokens, params):
    req = await build_request(client, d, messages, max_tokens, params)
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()

    def worker():  # boto3 is blocking: read the event stream in a thread, hand events to the loop
        try:
            resp = get_client(d).converse_stream(**req)
            for ev in resp["stream"]:
                loop.call_soon_threadsafe(q.put_nowait, ("ev", ev))
        except Exception as e:  # noqa: BLE001
            loop.call_soon_threadsafe(q.put_nowait, ("err", e))
        loop.call_soon_threadsafe(q.put_nowait, ("end", None))

    loop.run_in_executor(None, worker)
    tool_index = {}
    while True:
        kind, ev = await q.get()
        if kind == "end":
            break
        if kind == "err":
            raise _error(ev)
        for err_key in ("internalServerException", "modelStreamErrorException", "validationException",
                        "throttlingException", "serviceUnavailableException"):
            if err_key in ev:
                code = err_key[0].upper() + err_key[1:]
                raise ProviderError(f"{code}: {ev[err_key].get('message', '')}", STATUS.get(code, 502))
        if "contentBlockStart" in ev:
            start = ev["contentBlockStart"].get("start") or {}
            if "toolUse" in start:
                i = ev["contentBlockStart"].get("contentBlockIndex")
                tool_index[i] = len(tool_index)
                yield "tool_call", {"index": tool_index[i], "id": start["toolUse"].get("toolUseId"),
                                    "name": start["toolUse"].get("name"), "arguments": ""}
        elif "contentBlockDelta" in ev:
            delta = ev["contentBlockDelta"].get("delta") or {}
            i = ev["contentBlockDelta"].get("contentBlockIndex")
            if delta.get("text"):
                yield "text", delta["text"]
            elif "toolUse" in delta and i in tool_index:
                yield "tool_call", {"index": tool_index[i], "id": None, "name": None,
                                    "arguments": delta["toolUse"].get("input", "")}
        elif "messageStop" in ev:
            yield "finish", STOP.get(ev["messageStop"].get("stopReason"), "stop")
        elif "metadata" in ev:
            u = ev["metadata"].get("usage") or {}
            yield "usage", {"prompt_tokens": u.get("inputTokens", 0), "completion_tokens": u.get("outputTokens", 0)}


async def embed_bedrock(client: httpx.AsyncClient, d: Deployment, inputs: list[str], params: dict):
    """Titan Text Embeddings (one text per call) or Cohere Embed (batched) via invoke_model."""
    def run():
        bc = get_client(d)
        try:
            if "cohere" in d.model:
                body = {"texts": inputs, "input_type": d.extra.get("input_type", "search_document")}
                out = json.loads(bc.invoke_model(modelId=d.model, body=json.dumps(body))["body"].read())
                return out["embeddings"], None
            vecs, tokens = [], 0
            for t in inputs:
                body = {"inputText": t}
                if params.get("dimensions"):
                    body["dimensions"] = params["dimensions"]
                out = json.loads(bc.invoke_model(modelId=d.model, body=json.dumps(body))["body"].read())
                vecs.append(out["embedding"])
                tokens += int(out.get("inputTextTokenCount") or 0)
            return vecs, tokens or None
        except Exception as e:  # noqa: BLE001
            if isinstance(e, ProviderError):
                raise
            raise _error(e)
    return await asyncio.get_running_loop().run_in_executor(None, run)
