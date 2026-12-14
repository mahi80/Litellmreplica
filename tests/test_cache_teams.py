import pytest
from fastapi.testclient import TestClient

from conftest import LAST, fake_client, make_gateway
from quotagw.quota import QuotaExceeded
from quotagw.web import create_app

Q = [{"role": "user", "content": "What is the capital of France?"}]


@pytest.mark.anyio
async def test_exact_cache_is_free_and_logged(tmp_path):
    _, gw = make_gateway(f"sqlite:///{tmp_path}/c.db", daily=10_000, cache={"enabled": True, "ttl": 60})
    r1 = await gw.chat("u", Q)
    r2 = await gw.chat("u", Q)
    assert not r1.cached and r2.cached and r2.text == r1.text and r2.total_tokens == 0
    assert gw.quota.usage("u")["used"] == 50  # only the first call was charged
    assert gw.store.cache_stats() == (1, 1)
    r3 = await gw.chat("u", Q, params={"temperature": 0.7})  # different params -> different key
    assert not r3.cached


@pytest.mark.anyio
async def test_cache_charge_and_deterministic_only(tmp_path):
    _, gw = make_gateway(f"sqlite:///{tmp_path}/c.db", daily=10_000,
                         cache={"enabled": True, "charge": True, "only_deterministic": True})
    await gw.chat("u", Q)
    assert not (await gw.chat("u", Q)).cached  # no temperature=0 -> not cacheable
    await gw.chat("u", Q, params={"temperature": 0})
    r = await gw.chat("u", Q, params={"temperature": 0})
    assert r.cached and r.total_tokens == 50  # charge: true bills cached tokens


@pytest.mark.anyio
async def test_semantic_cache(tmp_path):
    cfg = {"enabled": True, "semantic": {"threshold": 0.97,
                                         "embedding_model": {"provider": "openai", "model": "emb", "api_base": "https://up.example/v1"}}}
    _, gw = make_gateway(f"duckdb:///{tmp_path}/c.duckdb", daily=10_000, cache=cfg)
    await gw.chat("u", Q)
    near = await gw.chat("u", [{"role": "user", "content": "what is the capital of france"}])
    assert near.cached
    far = await gw.chat("u", [{"role": "user", "content": "Explain quantum tunnelling in simple words"}])
    assert not far.cached
    multi = await gw.chat("u", Q + [{"role": "assistant", "content": "Paris"}, {"role": "user", "content": "And Spain?"}])
    assert not multi.cached and LAST["embed"]["input"] != ["And Spain?"]  # multi-turn never uses semantic match


def test_v1_cache_header_and_tool_calls(tmp_path):
    s, gw = make_gateway(f"sqlite:///{tmp_path}/w.db", daily=10_000, cache={"enabled": True})
    c = TestClient(create_app(s, gw, fake_client()))
    c.post("/signup", data={"username": "mahi", "password": "password1"})
    body = {"messages": Q}
    assert "x-cache" not in c.post("/v1/chat/completions", json=body).headers
    assert c.post("/v1/chat/completions", json=body).headers["x-cache"] == "HIT"
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object", "properties": {}}}}]
    r = c.post("/v1/chat/completions", json={"model": "claude", "messages": Q, "tools": tools}).json()
    ch = r["choices"][0]
    assert ch["finish_reason"] == "tool_calls" and ch["message"]["content"] is None
    assert ch["message"]["tool_calls"][0]["function"]["name"] == "get_weather"
    r = c.post("/v1/chat/completions", json={"model": "default", "messages": Q, "tools": tools, "stream": True})
    import json as _j
    evs = [_j.loads(x[6:]) for x in r.text.splitlines() if x.startswith("data: {")]
    deltas = [e["choices"][0]["delta"]["tool_calls"][0] for e in evs if e["choices"] and e["choices"][0]["delta"].get("tool_calls")]
    assert deltas[0]["id"] == "call_1" and deltas[0]["function"]["name"] == "get_weather"
    assert "".join(d["function"]["arguments"] for d in deltas) == '{"city":"Noida"}'
    assert evs[-1]["choices"][0]["finish_reason"] == "tool_calls"


def test_teams_shared_budget(backend):
    _, gw = make_gateway(*backend, daily=0)
    q, s = gw.quota, gw.store
    s.create_team("eng", 1000, 0)
    for n in ("a", "b"):
        s.create_user(n, "s", "h", "free", team="eng")
    a, b = s.get_user("a"), s.get_user("b")
    q.commit(q.reserve("a", a, 600), 0, 600, 600)
    with pytest.raises(QuotaExceeded) as e:
        q.reserve("b", b, 500)
    assert e.value.scope == "team_daily"
    r = q.reserve("b", b, 300)
    assert q.usage("a")["team"]["reserved"] == 300
    q.commit(r, 0, 100, 100)
    u = q.usage("b")
    assert (u["team"]["used"], u["used"], u["remaining"]) == (700, 100, 300)
    q.reset_today("team:eng")
    assert q.usage("a")["team"]["used"] == 0
    s.update_user("b", team=None)
    q.reserve("b", s.get_user("b"), 5000)  # out of the team: no shared cap
    assert [t["members"] for t in s.list_teams()] == [1]


def test_team_admin_and_ui_block(tmp_path):
    s, gw = make_gateway(f"sqlite:///{tmp_path}/t.db", daily=0)
    c = TestClient(create_app(s, gw, fake_client()))
    c.post("/signup", data={"username": "mahi", "password": "password1"})
    c.post("/admin/teams", data={"name": "eng", "daily_limit": "120"})
    c.post("/admin/users/mahi", data={"plan": "free", "team": "eng", "is_admin": "on"})
    assert gw.store.get_user("mahi")["team"] == "eng"
    assert "eng" in c.get("/admin").text
    codes = [c.post("/api/chat", json={"message": "hi"}).status_code for _ in range(4)]
    assert codes[0] == 200 and 429 in codes
    j = c.post("/api/chat", json={"message": "hi"}).json()
    assert j["scope"] == "team_daily" and "Team daily" in j["message"]
    c.post("/admin/teams/eng/reset")
    assert c.post("/api/chat", json={"message": "hi"}).status_code == 200
    c.post("/admin/teams/eng/delete")
    assert gw.store.get_user("mahi")["team"] is None


def test_ui_image_upload(tmp_path):
    s, gw = make_gateway(f"sqlite:///{tmp_path}/i.db", daily=10_000)
    c = TestClient(create_app(s, gw, fake_client()))
    c.post("/signup", data={"username": "mahi", "password": "password1"})
    r = c.post("/api/chat", json={"message": "what is this", "image": "data:image/png;base64,iVBORw0KGgo=", "model": "claude"})
    assert r.status_code == 200
    assert LAST["anthropic"]["messages"][0]["content"][1]["type"] == "image"
    msgs = c.get(f"/api/conversations/{r.headers['x-conversation-id']}").json()
    assert msgs[0]["content"] == "what is this [image]"
    assert c.post("/api/chat", json={"message": "x", "image": "javascript:alert(1)"}).status_code == 400


def test_admin_forms_are_valid_html(tmp_path):
    """Browsers hoist a <form> out of a <tr>; inputs must point at their form with form="..."."""
    s, gw = make_gateway(f"sqlite:///{tmp_path}/h.db")
    c = TestClient(create_app(s, gw, fake_client()))
    c.post("/signup", data={"username": "mahi", "password": "password1"})
    c.post("/admin/teams", data={"name": "eng"})
    html = c.get("/admin").text
    assert "<tr><form" not in html
    assert 'form="uf0" name="team"' in html and '<button form="tf0">Save</button>' in html
