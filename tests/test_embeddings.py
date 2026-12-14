import base64
import struct

import pytest
from fastapi.testclient import TestClient

from conftest import LAST, fake_client, make_gateway
from quotagw.gateway import BadRequest, UnknownModel
from quotagw.quota import QuotaExceeded
from quotagw.web import create_app


@pytest.mark.anyio
async def test_embed_quota_fallback_and_providers(tmp_path, fake_bedrock):
    _, gw = make_gateway(f"sqlite:///{tmp_path}/e.db", daily=1000,
                         pricing={"text-embedding-3-small": {"input": 0.02}})
    r = await gw.embed("u", ["hello", "world"], model="embed")
    assert r.deployment == "openai/text-embedding-3-small" and len(r.vectors) == 2  # skipped the 503 deployment
    assert r.prompt_tokens == 14 and r.usage_exact and r.cost_usd == pytest.approx(14 * 0.02 / 1e6)
    assert gw.quota.usage("u")["used"] == 14
    g = await gw.embed("u", "hello", model="gemini-embed", params={"dimensions": 8})
    assert len(g.vectors) == 1 and not g.usage_exact and LAST["gemini_embed"]["requests"][0]["outputDimensionality"] == 8
    b = await gw.embed("u", ["a b c"], model="titan")
    assert b.prompt_tokens == 5 and fake_bedrock.requests[-1]["modelId"] == "amazon.titan-embed-text-v2:0"
    with pytest.raises(UnknownModel):
        await gw.embed("u", "x", model="default")  # chat model isn't an embedding model
    with pytest.raises(BadRequest):
        await gw.embed("u", [1, 2, 3], model="embed")


@pytest.mark.anyio
async def test_embed_blocked_when_out_of_tokens(tmp_path):
    _, gw = make_gateway(f"sqlite:///{tmp_path}/e.db", daily=20)
    with pytest.raises(QuotaExceeded):  # 7 real tokens per call; blocked once the estimate no longer fits
        for _ in range(5):
            await gw.embed("u", ["one"], model="embed")
    assert gw.quota.usage("u")["used"] <= 21
    assert gw.store.model_stats("2000-01-01")  # logged


def test_v1_embeddings_endpoint(tmp_path):
    s, gw = make_gateway(f"sqlite:///{tmp_path}/w.db", daily=10_000)
    c = TestClient(create_app(s, gw, fake_client()))
    c.post("/signup", data={"username": "mahi", "password": "password1"})
    key = c.post("/account/keys", data={"name": "k"}).text.split("<code>")[1].split("</code>")[0]
    api = TestClient(c.app)
    h = {"Authorization": f"Bearer {key}"}
    r = api.post("/v1/embeddings", headers=h, json={"model": "embed", "input": ["abc", "xyz"]})
    j = r.json()
    assert r.status_code == 200 and j["usage"]["prompt_tokens"] == 14 and len(j["data"]) == 2
    assert j["data"][1]["index"] == 1 and len(j["data"][0]["embedding"]) == 26
    r = api.post("/v1/embeddings", headers=h, json={"model": "embed", "input": "abc", "encoding_format": "base64"})
    raw = base64.b64decode(r.json()["data"][0]["embedding"])
    assert list(struct.unpack(f"<{len(raw)//4}f", raw))[:3] == [1.0, 1.0, 1.0]
    assert api.post("/v1/embeddings", headers=h, json={"model": "embed", "input": []}).status_code == 400
    models = api.get("/v1/models", headers=h).json()["data"]
    assert {"id": "embed", "mode": "embedding"}.items() <= next(m for m in models if m["id"] == "embed").items()
