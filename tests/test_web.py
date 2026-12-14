import json

from fastapi.testclient import TestClient

from conftest import make_gateway
from quotagw.web import create_app


def client(tmp_path, **kw):
    s, gw = make_gateway(f"sqlite:///{tmp_path}/w.db", **kw)
    return TestClient(create_app(s, gw)), gw


def signup(c, user="mahi", pw="password1"):
    return c.post("/signup", data={"username": user, "password": pw}, follow_redirects=False)


def test_signup_chat_history_and_admin(tmp_path):
    c, gw = client(tmp_path, daily=10_000)
    assert signup(c).status_code == 303
    assert gw.store.get_user("mahi")["is_admin"] == 1  # first user is admin
    r = c.post("/api/chat", json={"message": "hi"})
    assert r.status_code == 200 and r.text == "Hello world"
    cid = r.headers["x-conversation-id"]
    r2 = c.post("/api/chat", json={"message": "again", "conversation_id": cid})
    assert r2.status_code == 200
    msgs = c.get(f"/api/conversations/{cid}").json()
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
    assert c.get("/api/usage").json()["used"] == 100
    assert "Users" in c.get("/admin").text
    assert c.get("/api/models").json() == ["default", "claude", "gemini", "bedrock"]  # chat models only


def test_quota_429_and_admin_reset(tmp_path):
    c, gw = client(tmp_path, daily=150)
    signup(c)
    codes = [c.post("/api/chat", json={"message": "hi"}).status_code for _ in range(5)]
    assert 429 in codes
    r = c.post("/api/chat", json={"message": "hi"})
    j = r.json()
    assert r.status_code == 429 and j["scope"] == "daily" and "resets_at" in j
    assert c.post("/admin/users/mahi/reset", follow_redirects=False).status_code == 303
    assert c.post("/api/chat", json={"message": "hi"}).status_code == 200


def test_openai_compatible_api_with_keys(tmp_path):
    c, gw = client(tmp_path, daily=10_000)
    signup(c)
    page = c.post("/account/keys", data={"name": "script"}).text
    key = page.split("<code>")[1].split("</code>")[0]
    assert key.startswith("sk-qgw-")
    api = TestClient(c.app)  # no cookies
    h = {"Authorization": f"Bearer {key}"}
    r = api.post("/v1/chat/completions", headers=h, json={"model": "default", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "Hello world"
    assert r.json()["usage"]["total_tokens"] == 50 and "x-quota-remaining-tokens" in r.headers
    r = api.post("/v1/chat/completions", headers=h, json={"messages": [{"role": "user", "content": "hi"}],
                                                          "stream": True, "stream_options": {"include_usage": True}})
    events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: {")]
    assert "".join(e["choices"][0]["delta"].get("content", "") for e in events if e["choices"]) == "Hello world"
    assert events[-1]["usage"]["total_tokens"] == 50 and r.text.strip().endswith("[DONE]")
    assert api.get("/v1/models", headers=h).json()["data"][0]["id"] == "default"
    assert api.post("/v1/chat/completions", headers=h, json={"model": "nope", "messages": [{"role": "user", "content": "x"}]}).status_code == 404
    prefix = key[:15]
    c.post(f"/account/keys/{prefix}/revoke")
    r = api.post("/v1/chat/completions", headers=h, json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"


def test_openai_429_shape(tmp_path):
    c, gw = client(tmp_path, daily=60)
    signup(c)
    key = c.post("/account/keys", data={"name": "k"}).text.split("<code>")[1].split("</code>")[0]
    h = {"Authorization": f"Bearer {key}"}
    rs = [c.post("/v1/chat/completions", headers=h, json={"messages": [{"role": "user", "content": "hi"}]}) for _ in range(3)]
    last = rs[-1].json()
    assert rs[-1].status_code == 429 and last["error"]["code"] == "daily_token_limit_exceeded"


def test_login_rate_limit_disabled_users_metrics(tmp_path):
    c, gw = client(tmp_path)
    signup(c)
    signup(TestClient(c.app), "bob")
    other = TestClient(c.app)
    for _ in range(5):
        assert other.post("/login", data={"username": "bob", "password": "wrongpass"}).status_code == 401
    assert other.post("/login", data={"username": "bob", "password": "password1"}).status_code == 429
    c.post("/admin/users/bob", data={"plan": "free", "disabled": "on"})
    assert gw.store.get_user("bob")["disabled"] == 1
    assert TestClient(c.app).get("/admin").status_code == 403
    c.post("/api/chat", json={"message": "hi"})
    m = c.get("/metrics").text
    assert 'qgw_requests_total{model="default",status="ok"} 1' in m
    assert c.get("/healthz").json()["db"] == "sqlite"
