from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from conftest import LAST, fake_client, make_gateway
from quotagw.web import create_app

SSO = {"acme": {"label": "Acme SSO", "issuer": "https://idp.example", "client_id": "cid", "client_secret": "sec",
                "allowed_domains": ["acme.com"], "default_team": "acme-staff"},
       "github": {"type": "github", "client_id": "gh", "client_secret": "ghs"}}


def app(tmp_path, sso=SSO):
    s, gw = make_gateway(f"sqlite:///{tmp_path}/s.db", daily=10_000, sso=sso)
    return TestClient(create_app(s, gw, fake_client())), gw


def login_via(c, name, code):
    r = c.get(f"/auth/sso/{name}", follow_redirects=False)
    assert r.status_code == 303
    q = parse_qs(urlparse(r.headers["location"]).query)
    return q, c.get(f"/auth/sso/{name}/callback", params={"code": code, "state": q["state"][0]}, follow_redirects=False)


def test_oidc_login_creates_user_in_team(tmp_path):
    c, gw = app(tmp_path)
    assert "Continue with Acme SSO" in c.get("/").text
    q, r = login_via(c, "acme", "alice")
    assert q["code_challenge_method"] == ["S256"] and q["redirect_uri"][0].endswith("/auth/sso/acme/callback")
    assert r.status_code == 303 and "session" in r.cookies
    assert "code_verifier" in LAST["token_form"]  # PKCE
    u = gw.store.get_user("alice@acme.com")
    assert u["team"] == "acme-staff" and u["auth"] == "sso:acme" and u["is_admin"] == 1  # first user
    assert c.get("/api/usage").json()["team"]["name"] == "acme-staff"
    # SSO users can't log in with a password
    assert TestClient(c.app).post("/login", data={"username": "alice@acme.com", "password": ""}).status_code in (401, 422)


def test_wrong_domain_and_tampered_state(tmp_path):
    c, gw = app(tmp_path, {"acme": {**SSO["acme"], "allowed_domains": ["other.com"]}})
    _, r = login_via(c, "acme", "bob")
    assert r.status_code == 401 and "domain" in r.text and gw.store.get_user("bob@acme.com") is None
    c2, _ = app(tmp_path)
    c2.get("/auth/sso/acme", follow_redirects=False)
    r = c2.get("/auth/sso/acme/callback", params={"code": "x", "state": "forged"}, follow_redirects=False)
    assert r.status_code == 401
    fresh = TestClient(c2.app)  # no nonce cookie -> reject even with a valid-looking state
    q = parse_qs(urlparse(c2.get("/auth/sso/acme", follow_redirects=False).headers["location"]).query)
    assert fresh.get("/auth/sso/acme/callback", params={"code": "x", "state": q["state"][0]}, follow_redirects=False).status_code == 401


def test_github_login(tmp_path):
    c, gw = app(tmp_path)
    q, r = login_via(c, "github", "octo")
    assert q["scope"] == ["read:user user:email"]
    assert r.status_code == 303 and gw.store.get_user("octo@gh.example")["auth"] == "sso:github"


def test_auto_create_off(tmp_path):
    c, gw = app(tmp_path, {"acme": {**SSO["acme"], "auto_create": False}})
    _, r = login_via(c, "acme", "carol")
    assert r.status_code == 403
