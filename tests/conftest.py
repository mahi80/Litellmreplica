import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quotagw.config import Settings  # noqa: E402
from quotagw.gateway import Gateway  # noqa: E402
from quotagw.providers import Router  # noqa: E402

MODEL_LIST = [
    {"model_name": "default", "provider": "openai", "model": "gpt-4o-mini", "api_base": "https://down.example/v1"},
    {"model_name": "default", "provider": "openai", "model": "gpt-4o-mini", "api_base": "https://up.example/v1"},
    {"model_name": "claude", "provider": "anthropic", "model": "claude-haiku", "api_key": "k"},
]


def sse(events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"


def fake_upstream(req: httpx.Request):
    url = str(req.url)
    if "down.example" in url:
        return httpx.Response(503, text="unavailable")
    if "anthropic" in url:
        return httpx.Response(200, text="".join(f"event: e\ndata: {json.dumps(e)}\n\n" for e in [
            {"type": "message_start", "message": {"usage": {"input_tokens": 11}}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hi from claude"}},
            {"type": "message_delta", "usage": {"output_tokens": 5}}]))
    body = json.loads(req.content)
    seen = " ".join(m["content"] for m in body["messages"])
    return httpx.Response(200, text=sse([
        {"choices": [{"delta": {"content": "Hello "}}]},
        {"choices": [{"delta": {"content": "world"}}]},
        {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 30}},
    ]), headers={"x-seen": seen[:200]})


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
            c.execute("DROP TABLE IF EXISTS users, api_keys, token_usage, reservations, request_logs, conversations, messages")
    if kind == "redis" or os.getenv("TEST_REDIS_URL") and kind == "sqlite+redis":
        import redis as _r
        redis = _r.Redis.from_url(os.environ["TEST_REDIS_URL"])
        redis.flushdb()
    return url, redis


def make_gateway(url, redis=None, daily=200, monthly=0, **kw):
    s = Settings(database_url=url, plans={"free": {"daily_tokens": daily, "monthly_tokens": monthly},
                                          "pro": {"daily_tokens": 0, "monthly_tokens": 0}},
                 model_list=MODEL_LIST, pricing={"gpt-4o-mini": {"input": 0.15, "output": 0.60}},
                 guardrails=kw.pop("guardrails", {}), **kw)
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake_upstream))
    gw = Gateway(s, router=Router(MODEL_LIST, retries=0, client=client), redis=redis or "")
    return s, gw
