from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from conftest import LAST, fake_client, make_gateway, make_id_token
from quotagw.web import create_app

SSO = {"acme": {"label": "Acme SSO", "issuer": "https://idp.example", "client_id": "cid", "client_secret": "sec",
                "allowed_domains": ["acme.com"], "default_team": "acme-staff"},
       "github": {"type": "github", "client_id": "gh", "client_secret": "ghs"}}


@pytest.fixture(autouse=True)
def _clean():
    for k in ("omit_id_token", "forged_id_token", "nonce"):
        LAST.pop(k, None)


def app(tmp_path, sso=SSO):
    s, gw = make_gateway(f"sqlite:///{tmp_path}/s.db", daily=10_000, sso=sso)
    return TestClient(create_app(s, gw, fake_client())), gw


def login_via(c, name, code):
    r = c.get(f"/auth/sso/{name}", follow_redirects=False)
    assert r.status_code == 303
    q = parse_qs(urlparse(r.headers["location"]).query)
    if "nonce" in q:
        LAST["nonce"] = q["nonce"][0]  # the fake IdP puts it in the ID token, like a real one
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
    assert TestClient(c.app).post("/login", data={"username": "alice@acme.com", "password": ""}).status_code in (401, 422)


@pytest.mark.parametrize("bad", ["wrong_nonce", "wrong_aud", "expired", "wrong_key", "missing"])
def test_id_token_is_verified(tmp_path, bad):
    from cryptography.hazmat.primitives.asymmetric import rsa
    c, gw = app(tmp_path)
    r = c.get("/auth/sso/acme", follow_redirects=False)
    q = parse_qs(urlparse(r.headers["location"]).query)
    nonce = q["nonce"][0]
    if bad == "missing":
        LAST["omit_id_token"] = True
    else:
        kw = {"wrong_nonce": {"nonce": "evil"}, "wrong_aud": {"aud": "someone-else"}, "expired": {"exp_in": -3600},
              "wrong_key": {"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)}}[bad]
        args = {"sub": "mallory", "email": "mallory@acme.com", "nonce": nonce, "groups": [], **kw}
        LAST["forged_id_token"] = make_id_token(**args)
    r = c.get("/auth/sso/acme/callback", params={"code": "mallory", "state": q["state"][0]}, follow_redirects=False)
    assert r.status_code == 401 and gw.store.get_user("mallory@acme.com") is None


def test_groups_map_to_team_and_admin_and_sync(tmp_path):
    cfg = {"acme": {**SSO["acme"], "group_teams": {"g-eng": "eng", "g-sales": "sales"},
                    "admin_groups": ["g-admins"], "allowed_groups": ["g-eng", "g-sales"]}}
    c, gw = app(tmp_path, cfg)
    login_via(c, "acme", "first|g-sales")  # first user is admin anyway
    _, r = login_via(TestClient(c.app), "acme", "bob|g-eng,g-admins")
    u = gw.store.get_user("bob@acme.com")
    assert r.status_code == 303 and u["team"] == "eng" and u["is_admin"] == 1
    assert gw.store.get_team("eng") is not None  # created on demand
    _, r = login_via(TestClient(c.app), "acme", "bob|g-sales")  # moved team in the IdP -> synced at next login
    assert gw.store.get_user("bob@acme.com")["team"] == "sales"
    _, r = login_via(TestClient(c.app), "acme", "eve|g-other")
    assert r.status_code == 401 and "group" in r.text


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


def test_github_login_and_team_mapping(tmp_path):
    c, gw = app(tmp_path, {"github": {**SSO["github"], "group_teams": {"acme-gh/platform": "platform"}}})
    q, r = login_via(c, "github", "octo")
    assert q["scope"] == ["read:user user:email read:org"]
    u = gw.store.get_user("octo@gh.example")
    assert r.status_code == 303 and u["auth"] == "sso:github" and u["team"] == "platform"


def test_auto_create_off(tmp_path):
    c, gw = app(tmp_path, {"acme": {**SSO["acme"], "auto_create": False}})
    _, r = login_via(c, "acme", "carol")
    assert r.status_code == 403
