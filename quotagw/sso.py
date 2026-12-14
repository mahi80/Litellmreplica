"""SSO login: any OpenID Connect provider (Google, Microsoft Entra ID, Okta, Auth0, Keycloak...) + GitHub.

Authorization-code flow with PKCE and a signed, short-lived state. Users are created on
first login (optional), restricted by email domain, and can be placed in a team automatically.

config.yaml:
  sso:
    google:
      label: Google
      issuer: https://accounts.google.com
      client_id: os.environ/GOOGLE_CLIENT_ID
      client_secret: os.environ/GOOGLE_CLIENT_SECRET
      allowed_domains: [acme.com]      # optional
      auto_create: true                # default true
      default_team: eng                # optional
      default_plan: free               # optional
      groups_claim: groups             # where group ids/names come from (ID token or userinfo)
      group_teams: {"eng-group-id": eng, "sales": sales}   # first matching group sets the user's team
      admin_groups: [platform-admins]  # members become admins
      allowed_groups: [staff]          # optional: only these groups may sign in
      require_id_token: true           # default: the signed ID token must be present and valid
    github:
      type: github
      client_id: ...
      client_secret: ...
Callback URL to register with the provider:  {PUBLIC_URL}/auth/sso/<name>/callback

OIDC: the ID token's signature (JWKS), issuer, audience, expiry and nonce are verified (PyJWT).
GitHub: groups are "<org>" and "<org>/<team-slug>" (read:org scope is requested when groups are mapped).
"""
import base64
import hashlib
import re
import secrets
from urllib.parse import urlencode

import httpx
from itsdangerous import BadSignature, URLSafeTimedSerializer

ID_TOKEN_ALGS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]
GITHUB = {"authorization_endpoint": "https://github.com/login/oauth/authorize",
          "token_endpoint": "https://github.com/login/oauth/access_token",
          "userinfo_endpoint": "https://api.github.com/user"}


class SSOError(Exception):
    pass


class SSO:
    def __init__(self, cfg: dict, secret: str, client: httpx.AsyncClient | None = None):
        self.providers = {k: v for k, v in (cfg or {}).items() if isinstance(v, dict) and v.get("client_id")}
        self.client = client or httpx.AsyncClient(timeout=20)
        self.signer = URLSafeTimedSerializer(secret, salt="sso-state")
        self._meta: dict[str, dict] = {}
        self._jwks: dict[str, dict] = {}

    def buttons(self) -> list[tuple[str, str]]:
        return [(n, c.get("label") or n.title()) for n, c in self.providers.items()]

    async def _endpoints(self, name) -> dict:
        c = self.providers[name]
        if c.get("type") == "github":
            return GITHUB
        if name not in self._meta:
            r = await self.client.get(c["issuer"].rstrip("/") + "/.well-known/openid-configuration")
            if r.status_code != 200:
                raise SSOError(f"OIDC discovery failed for {name}")
            self._meta[name] = r.json()
        return self._meta[name]

    async def start(self, name: str, redirect_uri: str) -> tuple[str, str]:
        """-> (provider URL to redirect to, nonce to store in a cookie)."""
        if name not in self.providers:
            raise SSOError("unknown SSO provider")
        c, ep = self.providers[name], await self._endpoints(name)
        verifier, nonce = secrets.token_urlsafe(48), secrets.token_urlsafe(16)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = self.signer.dumps({"p": name, "v": verifier, "n": nonce})
        q = {"client_id": c["client_id"], "redirect_uri": redirect_uri, "response_type": "code", "state": state,
             "code_challenge": challenge, "code_challenge_method": "S256"}
        if c.get("type") == "github":
            q["scope"] = c.get("scope") or ("read:user user:email" + (" read:org" if self.uses_groups(name) else ""))
        else:
            q["scope"] = c.get("scope") or "openid email profile"
        if c.get("type") != "github":
            q["nonce"] = nonce
        return f"{ep['authorization_endpoint']}?{urlencode(q)}", nonce

    def uses_groups(self, name) -> bool:
        c = self.providers[name]
        return bool(c.get("group_teams") or c.get("admin_groups") or c.get("allowed_groups"))

    async def _jwk_set(self, name, refresh=False):
        import jwt  # pip install "pyjwt[crypto]"
        if refresh or name not in self._jwks:
            uri = (await self._endpoints(name)).get("jwks_uri")
            if not uri:
                raise SSOError("provider has no jwks_uri")
            r = await self.client.get(uri)
            if r.status_code != 200:
                raise SSOError("could not fetch signing keys")
            self._jwks[name] = r.json()
        return jwt.PyJWKSet.from_dict(self._jwks[name])

    async def verify_id_token(self, name: str, id_token: str, nonce: str) -> dict:
        import jwt
        c, ep = self.providers[name], await self._endpoints(name)
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError:
            raise SSOError("malformed ID token")
        if header.get("alg") not in ID_TOKEN_ALGS:
            raise SSOError("ID token algorithm not allowed")
        key = None
        for refresh in (False, True):  # unknown kid -> keys may have rotated: refetch once
            keys = await self._jwk_set(name, refresh)
            key = next((k for k in keys.keys if k.key_id == header.get("kid") or header.get("kid") is None), None)
            if key:
                break
        if key is None:
            raise SSOError("ID token signed with an unknown key")
        try:
            claims = jwt.decode(id_token, key=key.key, algorithms=[header["alg"]], audience=c["client_id"],
                                issuer=ep.get("issuer") or c.get("issuer"), leeway=60,
                                options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except jwt.PyJWTError as e:
            raise SSOError(f"invalid ID token: {e}")
        if not claims.get("nonce") or not secrets.compare_digest(str(claims["nonce"]), nonce):
            raise SSOError("ID token nonce mismatch")
        return claims

    async def finish(self, name: str, code: str, state: str, cookie_nonce: str | None, redirect_uri: str) -> dict:
        """Validate state, exchange the code, return {"email", "username", "name"}."""
        try:
            st = self.signer.loads(state or "", max_age=600)
        except BadSignature:
            raise SSOError("invalid or expired login state")
        if st.get("p") != name or not cookie_nonce or not secrets.compare_digest(st.get("n", ""), cookie_nonce):
            raise SSOError("login state mismatch")
        c, ep = self.providers[name], await self._endpoints(name)
        tr = await self.client.post(ep["token_endpoint"], headers={"Accept": "application/json"}, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": c["client_id"], "client_secret": c.get("client_secret", ""), "code_verifier": st["v"]})
        if tr.status_code != 200 or "access_token" not in tr.json():
            raise SSOError("token exchange failed")
        tokens = tr.json()
        token = tokens["access_token"]
        claims = {}
        if c.get("type") != "github":
            if tokens.get("id_token"):
                claims = await self.verify_id_token(name, tokens["id_token"], st["n"])
            elif c.get("require_id_token", True):
                raise SSOError("provider returned no ID token")
        auth = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        info = dict(claims)
        if ep.get("userinfo_endpoint"):
            ur = await self.client.get(ep["userinfo_endpoint"], headers=auth)
            if ur.status_code != 200:
                raise SSOError("could not read user profile")
            ui = ur.json()
            if claims and ui.get("sub") and ui["sub"] != claims.get("sub"):
                raise SSOError("userinfo subject does not match the ID token")
            info.update(ui)

        if c.get("type") == "github":
            email = info.get("email")
            er = await self.client.get("https://api.github.com/user/emails", headers=auth)
            if er.status_code == 200:
                primary = [e for e in er.json() if e.get("primary") and e.get("verified")]
                email = primary[0]["email"] if primary else email
            if not email:
                raise SSOError("GitHub account has no verified email")
            display = info.get("name") or info.get("login")
            groups = []
            if self.uses_groups(name):
                gr = await self.client.get("https://api.github.com/user/teams", headers=auth)
                if gr.status_code == 200:
                    for tm in gr.json():
                        org = (tm.get("organization") or {}).get("login", "")
                        groups += [org, f"{org}/{tm.get('slug')}"]
                groups = list(dict.fromkeys(g for g in groups if g))
        else:
            email = info.get("email")
            if not email:
                raise SSOError("provider returned no email")
            if info.get("email_verified") is False:
                raise SSOError("email not verified")
            display = info.get("name") or email
            raw = info.get(c.get("groups_claim", "groups"))
            groups = [str(g) for g in (raw if isinstance(raw, list) else [raw] if raw else [])]

        allowed = c.get("allowed_groups")
        if allowed and not set(map(str, allowed)) & set(groups):
            raise SSOError("you are not in a group that may sign in")
        email = email.strip().lower()
        domains = [d.lower() for d in c.get("allowed_domains") or []]
        if domains and email.rsplit("@", 1)[-1] not in domains:
            raise SSOError("your email domain is not allowed")
        team = next((t for g, t in (c.get("group_teams") or {}).items() if str(g) in groups), None)
        admin = bool(set(map(str, c.get("admin_groups") or [])) & set(groups))
        return {"email": email, "username": re.sub(r"[^a-z0-9@._-]", "", email), "name": display,
                "groups": groups, "team": team, "admin": admin}
