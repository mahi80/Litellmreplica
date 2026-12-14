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
    github:
      type: github
      client_id: ...
      client_secret: ...
Callback URL to register with the provider:  {PUBLIC_URL}/auth/sso/<name>/callback
"""
import base64
import hashlib
import re
import secrets
from urllib.parse import urlencode

import httpx
from itsdangerous import BadSignature, URLSafeTimedSerializer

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
        q["scope"] = c.get("scope") or ("read:user user:email" if c.get("type") == "github" else "openid email profile")
        if c.get("type") != "github":
            q["nonce"] = nonce
        return f"{ep['authorization_endpoint']}?{urlencode(q)}", nonce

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
        token = tr.json()["access_token"]
        auth = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        ur = await self.client.get(ep["userinfo_endpoint"], headers=auth)
        if ur.status_code != 200:
            raise SSOError("could not read user profile")
        info = ur.json()

        if c.get("type") == "github":
            email = info.get("email")
            er = await self.client.get("https://api.github.com/user/emails", headers=auth)
            if er.status_code == 200:
                primary = [e for e in er.json() if e.get("primary") and e.get("verified")]
                email = primary[0]["email"] if primary else email
            if not email:
                raise SSOError("GitHub account has no verified email")
            display = info.get("name") or info.get("login")
        else:
            email = info.get("email")
            if not email:
                raise SSOError("provider returned no email")
            if info.get("email_verified") is False:
                raise SSOError("email not verified")
            display = info.get("name") or email

        email = email.strip().lower()
        domains = [d.lower() for d in c.get("allowed_domains") or []]
        if domains and email.rsplit("@", 1)[-1] not in domains:
            raise SSOError("your email domain is not allowed")
        return {"email": email, "username": re.sub(r"[^a-z0-9@._-]", "", email), "name": display}
