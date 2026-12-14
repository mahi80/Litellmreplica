"""Callbacks (Langfuse, webhook, OTel), Redis-shared login limiter and cooldowns, vector stores."""
import hashlib
import hmac
import json
import os

import fakeredis
import pytest
from fastapi.testclient import TestClient

from conftest import LAST, MODEL_LIST, QDRANT, fake_client, make_gateway
from quotagw.callbacks import Callbacks, OTelSink
from quotagw.providers import Router
from quotagw.providers.router import RedisCooldowns
from quotagw.quota import QuotaExceeded
from quotagw.web import create_app

Q = [{"role": "user", "content": "What is the capital of France?"}]


@pytest.fixture(autouse=True)
def _clean():
    LAST.pop("hooks", None)
    QDRANT.clear()


@pytest.mark.anyio
async def test_langfuse_and_webhook_events(tmp_path):
    cbs = [{"type": "langfuse", "host": "https://langfuse.example", "public_key": "pk", "secret_key": "sk"},
           {"type": "webhook", "url": "https://hooks.example/llm", "secret": "s3cret", "include_content": True},
           {"type": "webhook", "url": "https://hooks.example/broken"}]  # failing sink must not break requests
    _, gw = make_gateway(f"sqlite:///{tmp_path}/c.db", daily=60, callbacks=cbs)
    r = await gw.chat("mahi", Q)
    assert r.text == "Hello world"
    with pytest.raises(QuotaExceeded):
        for _ in range(3):
            await gw.chat("mahi", Q)
    await gw.callbacks.flush()
    hooks = LAST["hooks"]
    lf = [h for h in hooks if "langfuse" in h["url"]]
    batch = json.loads(lf[0]["body"])["batch"]
    assert lf[0]["headers"]["authorization"].startswith("Basic ")
    assert [b["type"] for b in batch] == ["trace-create", "generation-create"]
    gen = batch[1]["body"]
    assert gen["usage"]["input"] == 20 and gen["usage"]["output"] == 30 and gen["model"] == "gpt-4o-mini"
    assert "input" not in gen  # include_content defaults to false
    wh = [h for h in hooks if h["url"].endswith("/llm")]
    sig = "sha256=" + hmac.new(b"s3cret", wh[0]["body"], hashlib.sha256).hexdigest()
    assert wh[0]["headers"]["x-quotagw-signature"] == sig
    events = [json.loads(h["body"]) for h in wh]
    assert events[0]["status"] == "ok" and events[0]["input"][0]["content"] == Q[0]["content"]
    assert events[0]["output"]["text"] == "Hello world" and events[0]["cost_usd"] > 0
    assert "blocked" in [e["status"] for e in events]


@pytest.mark.anyio
async def test_otel_spans(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exp = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exp))
    _, gw = make_gateway(f"sqlite:///{tmp_path}/o.db", daily=10_000)
    gw.callbacks = Callbacks([OTelSink({}, tracer_provider=tp)])
    await gw.chat("mahi", Q)
    await gw.embed("mahi", ["abc"], model="embed")
    await gw.callbacks.flush()
    spans = {s.name: s for s in exp.get_finished_spans()}
    chat = spans["chat default"]
    assert chat.attributes["gen_ai.usage.input_tokens"] == 20 and chat.attributes["gen_ai.system"] == "openai"
    assert chat.attributes["quotagw.user"] == "mahi" and chat.attributes["gen_ai.response.finish_reasons"] == ("stop",)
    assert spans["embeddings embed"].attributes["gen_ai.usage.input_tokens"] == 7


def test_login_limiter_shared_through_redis(tmp_path):
    r = fakeredis.FakeRedis()
    s1, gw1 = make_gateway(f"sqlite:///{tmp_path}/l.db", r)
    s2, gw2 = make_gateway(f"sqlite:///{tmp_path}/l.db", r)  # second "instance", same DB + Redis
    a, b = TestClient(create_app(s1, gw1, fake_client())), TestClient(create_app(s2, gw2, fake_client()))
    a.post("/signup", data={"username": "bob", "password": "password1"})
    for i in range(5):
        (a if i % 2 else b).post("/login", data={"username": "bob", "password": "wrongpass"})
    assert a.post("/login", data={"username": "bob", "password": "password1"}).status_code == 429
    assert b.post("/login", data={"username": "bob", "password": "password1"}).status_code == 429


@pytest.mark.anyio
async def test_cooldowns_shared_through_redis():
    r = fakeredis.FakeRedis()
    r1 = Router(MODEL_LIST, retries=0, client=fake_client(), cooldowns=RedisCooldowns(r))
    r2 = Router(MODEL_LIST, retries=0, client=fake_client(), cooldowns=RedisCooldowns(r))
    async for _ in r1.stream("default", Q, 50, {}):
        pass  # hits the 503 deployment once, then cools it down
    assert [d.api_base for d in r2.candidates("default")] == ["https://up.example/v1"]  # instance 2 skips it too
    assert r.ttl(f"qgw:cool:{r1.deployments[0].uid}") > 0


def test_redis_gateway_wires_shared_cooldowns(tmp_path):
    _, gw = make_gateway(f"sqlite:///{tmp_path}/r.db", fakeredis.FakeRedis())
    assert isinstance(gw.router.cooldowns, RedisCooldowns)


SEM = {"threshold": 0.97, "embedding_model": {"provider": "openai", "model": "emb", "api_base": "https://up.example/v1"}}


@pytest.mark.anyio
async def test_semantic_cache_on_qdrant(tmp_path):
    cache = {"enabled": True, "semantic": {**SEM, "vector_store": {"type": "qdrant", "url": "https://qdrant.example",
                                                                    "collection": "c1"}}}
    _, gw = make_gateway(f"sqlite:///{tmp_path}/q.db", daily=10_000, cache=cache)
    await gw.chat("u", Q)
    assert QDRANT["c1"]["size"] == 26 and len(QDRANT["c1"]["points"]) == 1
    assert (await gw.chat("u", [{"role": "user", "content": "what is the capital of france"}])).cached
    assert not (await gw.chat("u", [{"role": "user", "content": "Explain quantum tunnelling simply"}])).cached
    assert gw.store.cache_candidates("default", 0) == []  # vectors live in Qdrant, not in SQL


@pytest.mark.anyio
@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="needs Postgres with pgvector (CI)")
async def test_semantic_cache_on_pgvector():
    import psycopg
    url = os.environ["TEST_POSTGRES_URL"]
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS cache_vectors, response_cache")
    cache = {"enabled": True, "semantic": {**SEM, "vector_store": {"type": "pgvector"}}}
    _, gw = make_gateway(url, daily=0, cache=cache)
    await gw.chat("u", Q)
    assert (await gw.chat("u", [{"role": "user", "content": "what is the capital of france"}])).cached
    assert not (await gw.chat("u", [{"role": "user", "content": "Explain quantum tunnelling simply"}])).cached
