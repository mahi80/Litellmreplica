import json
import os
import sys

import httpx
import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quotagw.config import Settings  # noqa: E402
from quotagw.gateway import Gateway  # noqa: E402
from quotagw.providers import Router  # noqa: E402

MODEL_LIST = [
    {"model_name": "default", "provider": "openai", "model": "gpt-4o-mini", "api_base": "https://down.example/v1"},
    {"model_name": "default", "provider": "openai", "model": "gpt-4o-mini", "api_base": "https://up.example/v1"},
    {"model_name": "claude", "provider": "anthropic", "model": "claude-haiku", "api_key": "k"},
    {"model_name": "gemini", "provider": "gemini", "model": "gemini-flash", "api_key": "g"},
    {"model_name": "bedrock", "provider": "bedrock", "model": "us.anthropic.claude-haiku", "aws_region": "us-east-1"},
    {"model_name": "embed", "mode": "embedding", "provider": "openai", "model": "text-embedding-3-small",
     "api_base": "https://down.example/v1"},
    {"model_name": "embed", "mode": "embedding", "provider": "openai", "model": "text-embedding-3-small",
     "api_base": "https://up.example/v1"},
    {"model_name": "gemini-embed", "mode": "embedding", "provider": "gemini", "model": "gemini-embedding-001", "api_key": "g"},
    {"model_name": "titan", "mode": "embedding", "provider": "bedrock", "model": "amazon.titan-embed-text-v2:0",
     "aws_region": "us-east-1"},
]
LAST: dict = {}          # last request body per upstream, for assertions
PNG = "data:image/png;base64,iVBORw0KGgo="


def sse(events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"


def _vec(text):  # toy embedding: letter histogram, so similar sentences are close
    v = [0.0] * 26
    for ch in text.lower():
        if "a" <= ch <= "z":
            v[ord(ch) - 97] += 1
    return v


def fake_upstream(req: httpx.Request):
    url = str(req.url)
    body = json.loads(req.content) if req.content and req.method in ("POST", "PUT") and req.content[:1] == b"{" else None
    if "down.example" in url:
        return httpx.Response(503, text="unavailable")
    if url.endswith("/embeddings"):
        LAST["embed"] = body
        return httpx.Response(200, json={"data": [{"index": i, "embedding": _vec(t)} for i, t in enumerate(body["input"])],
                                         "usage": {"prompt_tokens": 7 * len(body["input"]), "total_tokens": 7 * len(body["input"])}})
    if ":batchEmbedContents" in url:
        LAST["gemini_embed"] = body
        return httpx.Response(200, json={"embeddings": [{"values": _vec(r["content"]["parts"][0]["text"])} for r in body["requests"]]})
    if "idp.example" in url or "github.com" in url:
        return sso_upstream(req, url)
    if "qdrant.example" in url:
        return qdrant_upstream(req, url, body)
    if "hooks.example" in url or "langfuse.example" in url:
        LAST.setdefault("hooks", []).append({"url": url, "headers": dict(req.headers), "body": req.content})
        return httpx.Response(500 if "broken" in url else 200, json={})
    if "anthropic" in url:
        LAST["anthropic"] = body
        if body.get("tools"):
            evs = [{"type": "message_start", "message": {"usage": {"input_tokens": 50}}},
                   {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_weather"}},
                   {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"city": '}},
                   {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '"Noida"}'}},
                   {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 12}}]
        else:
            evs = [{"type": "message_start", "message": {"usage": {"input_tokens": 11}}},
                   {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi from claude"}},
                   {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}}]
        return httpx.Response(200, text="".join(f"event: e\ndata: {json.dumps(e)}\n\n" for e in evs))
    if "generativelanguage" in url:
        LAST["gemini"] = body
        if body.get("tools"):
            parts = [{"functionCall": {"name": "get_weather", "args": {"city": "Noida"}}}]
        else:
            parts = [{"text": "Hi from gemini"}]
        return httpx.Response(200, text=sse([
            {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
             "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 4, "totalTokenCount": 13}}]))
    LAST["openai"] = body
    if body.get("tools"):
        return httpx.Response(200, text=sse([
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                    "function": {"name": "get_weather", "arguments": ""}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"city":"Noida"}'}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 40, "completion_tokens": 10}}]))
    return httpx.Response(200, text=sse([
        {"choices": [{"delta": {"content": "Hello "}}]},
        {"choices": [{"delta": {"content": "world"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 30}},
    ]))


QDRANT: dict = {}


def qdrant_upstream(req, url, body):
    """Tiny in-memory Qdrant: collections, upsert, filtered cosine search."""
    import math
    import re
    from urllib.parse import urlparse
    path = urlparse(url).path
    m = re.match(r"/collections/([^/]+)(/points(/search)?)?$", path)
    name = m.group(1)
    col = QDRANT.get(name)
    if req.method == "GET":
        return httpx.Response(200 if col is not None else 404, json={"result": {}})
    if req.method == "PUT" and not m.group(2):
        QDRANT[name] = {"size": body["vectors"]["size"], "points": {}}
        return httpx.Response(200, json={"result": True})
    if req.method == "PUT":
        for p in body["points"]:
            col["points"][p["id"]] = p
        return httpx.Response(200, json={"result": {"status": "completed"}})
    must = {c["key"]: c for c in body["filter"]["must"]}

    def cos(a, b):
        return sum(x * y for x, y in zip(a, b)) / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)) or 1)
    hits = [{"id": p["id"], "score": cos(body["vector"], p["vector"]), "payload": p["payload"]}
            for p in col["points"].values()
            if p["payload"]["model"] == must["model"]["match"]["value"] and p["payload"]["created"] >= must["created"]["range"]["gte"]]
    hits.sort(key=lambda h: -h["score"])
    return httpx.Response(200, json={"result": hits[: body["limit"]]})


_IDP_KEY = None


def idp_key():
    global _IDP_KEY
    if _IDP_KEY is None:
        from cryptography.hazmat.primitives.asymmetric import rsa
        _IDP_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return _IDP_KEY


def make_id_token(sub, email, nonce, groups, aud="cid", iss="https://idp.example", exp_in=300, key=None, kid="k1"):
    import time as _t

    import jwt
    claims = {"iss": iss, "aud": aud, "sub": sub, "email": email, "email_verified": True, "nonce": nonce,
              "iat": int(_t.time()), "exp": int(_t.time()) + exp_in, "groups": groups}
    return jwt.encode(claims, key or idp_key(), algorithm="RS256", headers={"kid": kid})


def sso_upstream(req, url):
    """Fake OIDC IdP + GitHub. The auth code encodes the user: "alice|group-a,group-b"."""
    from urllib.parse import parse_qs

    import jwt
    if url.endswith("/.well-known/openid-configuration"):
        return httpx.Response(200, json={"issuer": "https://idp.example",
                                         "authorization_endpoint": "https://idp.example/authorize",
                                         "token_endpoint": "https://idp.example/token",
                                         "userinfo_endpoint": "https://idp.example/userinfo",
                                         "jwks_uri": "https://idp.example/jwks"})
    if url.endswith("/jwks"):
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(idp_key().public_key()))
        return httpx.Response(200, json={"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]})
    if url.endswith("/token") or url.endswith("/access_token"):
        form = parse_qs(req.content.decode())
        LAST["token_form"] = form
        code = form["code"][0]
        who, _, groups = code.partition("|")
        out = {"access_token": "at-" + code, "token_type": "Bearer"}
        if "idp.example" in url and not LAST.get("omit_id_token"):
            out["id_token"] = LAST.pop("forged_id_token", None) or make_id_token(
                who, f"{who}@acme.com", LAST.get("nonce", ""), [g for g in groups.split(",") if g])
        return httpx.Response(200, json=out)
    if url.endswith("/userinfo"):
        who = req.headers["authorization"].split("at-")[1].partition("|")[0]
        return httpx.Response(200, json={"sub": who, "email": f"{who}@acme.com", "email_verified": True, "name": who.title()})
    if url.endswith("/user/teams"):
        return httpx.Response(200, json=[{"slug": "platform", "organization": {"login": "acme-gh"}}])
    if url.endswith("/user"):
        return httpx.Response(200, json={"login": "octo", "name": "Octo", "email": None})
    if url.endswith("/user/emails"):
        return httpx.Response(200, json=[{"email": "octo@gh.example", "primary": True, "verified": True}])
    return httpx.Response(404)


class FakeBedrock:
    """Stands in for boto3's bedrock-runtime client."""
    def __init__(self):
        self.requests = []

    def invoke_model(self, modelId, body):
        import io
        b = json.loads(body)
        self.requests.append({"modelId": modelId, **b})
        return {"body": io.BytesIO(json.dumps({"embedding": _vec(b["inputText"]), "inputTextTokenCount": 5}).encode())}

    def converse_stream(self, **req):
        self.requests.append(req)
        if req.get("toolConfig"):
            evs = [{"messageStart": {"role": "assistant"}},
                   {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "tu_1", "name": "get_weather"}}}},
                   {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": '{"city":"Noida"}'}}}},
                   {"messageStop": {"stopReason": "tool_use"}},
                   {"metadata": {"usage": {"inputTokens": 30, "outputTokens": 8, "totalTokens": 38}}}]
        else:
            evs = [{"messageStart": {"role": "assistant"}},
                   {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "Hi from bedrock"}}},
                   {"messageStop": {"stopReason": "end_turn"}},
                   {"metadata": {"usage": {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}}}]
        return {"stream": iter(evs)}


@pytest.fixture
def fake_bedrock(monkeypatch):
    fb = FakeBedrock()
    import quotagw.providers.bedrock as b
    monkeypatch.setattr(b, "get_client", lambda d: fb)
    return fb


def backends():
    out = ["sqlite", "duckdb", "sqlite+redis"]
    if os.getenv("TEST_POSTGRES_URL"):
        out.append("postgres")
    return out


@pytest.fixture(params=backends())
def backend(request, tmp_path):
    kind = request.param
    redis = None
    if kind == "sqlite":
        url = f"sqlite:///{tmp_path}/t.db"
    elif kind == "duckdb":
        url = f"duckdb:///{tmp_path}/t.duckdb"
    elif kind == "sqlite+redis":
        import fakeredis
        url, redis = f"sqlite:///{tmp_path}/t.db", fakeredis.FakeRedis()
    else:
        import psycopg
        url = os.environ["TEST_POSTGRES_URL"]
        with psycopg.connect(url, autocommit=True) as c:  # clean slate per test
            c.execute("DROP TABLE IF EXISTS users, api_keys, token_usage, reservations, request_logs, conversations, "
                      "messages, teams, response_cache, cache_vectors")
    if kind == "redis" or os.getenv("TEST_REDIS_URL") and kind == "sqlite+redis":
        import redis as _r
        redis = _r.Redis.from_url(os.environ["TEST_REDIS_URL"])
        redis.flushdb()
    return url, redis


def fake_client():
    return httpx.AsyncClient(transport=httpx.MockTransport(fake_upstream))


def make_gateway(url, redis=None, daily=200, monthly=0, **kw):
    s = Settings(database_url=url, plans={"free": {"daily_tokens": daily, "monthly_tokens": monthly},
                                          "pro": {"daily_tokens": 0, "monthly_tokens": 0}},
                 model_list=MODEL_LIST, pricing={"gpt-4o-mini": {"input": 0.15, "output": 0.60}, **kw.pop("pricing", {})},
                 guardrails=kw.pop("guardrails", {}), **kw)
    client = fake_client()
    gw = Gateway(s, router=Router(MODEL_LIST, retries=0, client=client), redis=redis or "")
    return s, gw
