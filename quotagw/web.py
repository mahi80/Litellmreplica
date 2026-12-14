"""FastAPI app: chat UI, account/API keys, admin, OpenAI-compatible /v1, metrics."""
import json
import os
import time
from datetime import date, timedelta

import anyio
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse

from . import templates as T
from .auth import KEY_PREFIX, LoginLimiter, Sessions, hash_key, hash_password, new_api_key, verify_password
from .config import Settings, load_settings
from .gateway import Gateway, GuardrailViolation, ProviderError, QuotaExceeded, UnknownModel, UserDisabled, trim_history

PASSTHROUGH = ("temperature", "top_p", "stop", "presence_penalty", "frequency_penalty", "seed", "response_format", "user")


class HTTPError(Exception):
    def __init__(self, status, message, code="error"):
        self.status, self.message, self.code = status, message, code


def create_app(settings: Settings | None = None, gateway: Gateway | None = None) -> FastAPI:
    s = settings or load_settings()
    gw = gateway or Gateway(s)
    store = gw.store
    sessions = Sessions(s.secret_key)
    limiter = LoginLimiter()
    app = FastAPI(title="quotagw", version="0.2.0")
    app.state.gateway = gw

    async def t(fn, *a, **kw):
        return await anyio.to_thread.run_sync(lambda: fn(*a, **kw))

    # ------------------------------------------------------------ auth helpers
    async def session_user(req: Request) -> dict | None:
        name = sessions.load(req.cookies.get("session"))
        if not name:
            return None
        u = await t(store.get_user, name)
        return u if u and not u["disabled"] else None

    async def api_user(req: Request) -> dict:
        """Bearer API key (OpenAI SDK style) or a browser session."""
        auth = req.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
            rec = await t(store.get_api_key, hash_key(key)) if key.startswith(KEY_PREFIX) else None
            if not rec or rec["revoked"]:
                raise HTTPError(401, "Invalid API key", "invalid_api_key")
            u = await t(store.get_user, rec["username"])
        else:
            u = await session_user(req)
        if not u:
            raise HTTPError(401, "Sign in or send 'Authorization: Bearer sk-qgw-...'", "unauthorized")
        if u["disabled"]:
            raise HTTPError(403, "Account disabled", "account_disabled")
        return u

    def login_cookie(username):
        r = RedirectResponse("/", status_code=303)
        r.set_cookie("session", sessions.dump(username), httponly=True, samesite="lax", max_age=7 * 86400,
                     secure=os.getenv("COOKIE_SECURE", "0") == "1")  # set COOKIE_SECURE=1 behind HTTPS
        return r

    def map_error(ex: Exception) -> HTTPError:
        if isinstance(ex, HTTPError):
            return ex
        if isinstance(ex, QuotaExceeded):
            h = HTTPError(429, str(ex), f"{ex.scope}_token_limit_exceeded")
            h.extra = {"scope": ex.scope, "used": ex.used, "limit": ex.limit, "resets_at": ex.resets_at}
            return h
        if isinstance(ex, GuardrailViolation):
            return HTTPError(400, str(ex), "content_blocked")
        if isinstance(ex, UnknownModel):
            return HTTPError(404, f"Model '{ex}' not found", "model_not_found")
        if isinstance(ex, UserDisabled):
            return HTTPError(403, "Account disabled", "account_disabled")
        if isinstance(ex, ProviderError):
            return HTTPError(502, f"Upstream error: {ex}", "upstream_error")
        return HTTPError(500, "Internal error", "internal_error")

    @app.exception_handler(HTTPError)
    async def _http_error(req: Request, ex: HTTPError):
        body = {"error": {"message": ex.message, "type": ex.code, "code": ex.code, "param": None,
                          **getattr(ex, "extra", {})}}
        if not req.url.path.startswith("/v1"):  # simpler shape for the UI
            body = {"error": ex.code, "message": ex.message, **getattr(ex, "extra", {})}
        return JSONResponse(body, status_code=ex.status)

    async def primed(gen):
        """Pull the first event so quota/guardrail/upstream errors become proper HTTP errors."""
        try:
            first = await gen.__anext__()
        except StopAsyncIteration:
            first = None
        except Exception as ex:
            raise map_error(ex)

        async def rest():
            if first is not None:
                yield first
            async for ev in gen:
                yield ev
        return rest()

    # ------------------------------------------------------------ pages
    @app.get("/", response_class=HTMLResponse)
    async def home(req: Request):
        u = await session_user(req)
        return T.chat(u) if u else T.login("", s.allow_signup)

    @app.post("/signup")
    async def signup(req: Request, username: str = Form(...), password: str = Form(...)):
        if not s.allow_signup:
            return HTMLResponse(T.login("Sign-up is disabled", False), status_code=403)
        username = username.strip()
        if not (3 <= len(username) <= 40) or not username.replace("_", "").replace("-", "").replace(".", "").isalnum():
            return HTMLResponse(T.login("Username: 3-40 letters, digits, . _ -", True), status_code=400)
        if len(password) < 8:
            return HTMLResponse(T.login("Password must be at least 8 characters", True), status_code=400)
        salt, h = hash_password(password)
        first = await t(store.count_users) == 0
        try:
            await t(store.create_user, username, salt, h, s.default_plan, first or username in s.admin_users)
        except ValueError:
            return HTMLResponse(T.login("Username taken", True), status_code=400)
        return login_cookie(username)

    @app.post("/login")
    async def login(req: Request, username: str = Form(...), password: str = Form(...)):
        ip = req.client.host if req.client else "?"
        if limiter.blocked(ip, username):
            return HTMLResponse(T.login("Too many attempts. Try again in 15 minutes.", s.allow_signup), status_code=429)
        u = await t(store.get_user, username)
        if not u or not verify_password(password, u["salt"], u["pw_hash"]):
            limiter.fail(ip, username)
            return HTMLResponse(T.login("Wrong username or password", s.allow_signup), status_code=401)
        if u["disabled"]:
            return HTMLResponse(T.login("Account disabled", s.allow_signup), status_code=403)
        limiter.ok(ip, username)
        return login_cookie(username)

    @app.get("/logout")
    async def logout():
        r = RedirectResponse("/", status_code=303)
        r.delete_cookie("session")
        return r

    @app.get("/account", response_class=HTMLResponse)
    async def account(req: Request, new_key: str | None = None):
        u = await session_user(req)
        if not u:
            return RedirectResponse("/", status_code=303)
        usage = await t(gw.quota.usage, u["username"], u)
        keys = await t(store.list_api_keys, u["username"])
        return T.account(u, usage, keys, new_key, str(req.base_url))

    @app.post("/account/keys", response_class=HTMLResponse)
    async def create_key(req: Request, name: str = Form("")):
        u = await session_user(req)
        if not u:
            return RedirectResponse("/", status_code=303)
        key, h, prefix = new_api_key()
        await t(store.add_api_key, h, prefix, u["username"], name.strip()[:60])
        usage = await t(gw.quota.usage, u["username"], u)
        keys = await t(store.list_api_keys, u["username"])
        return T.account(u, usage, keys, key, str(req.base_url))  # shown once, never stored in plain text

    @app.post("/account/keys/{prefix}/revoke")
    async def revoke_key(req: Request, prefix: str):
        u = await session_user(req)
        if u:
            await t(store.revoke_api_key, prefix, u["username"])
        return RedirectResponse("/account", status_code=303)

    # ------------------------------------------------------------ admin
    async def admin_user(req):
        u = await session_user(req)
        if not u or not u["is_admin"]:
            raise HTTPError(403, "Admins only", "forbidden")
        return u

    @app.get("/admin", response_class=HTMLResponse)
    async def admin(req: Request):
        u = await admin_user(req)
        day, month = gw.quota.today(), gw.quota.month()
        since = (date.fromisoformat(day) - timedelta(days=13)).isoformat()
        return T.admin(u, await t(store.list_users), await t(store.user_usage_on, day),
                       await t(store.user_usage_month, month), s.plans, await t(store.daily_totals, since),
                       await t(store.model_stats, since), day)

    @app.post("/admin/users/{username}")
    async def admin_update(req: Request, username: str):
        me = await admin_user(req)
        f = await req.form()
        num = lambda k: int(f[k]) if str(f.get(k, "")).strip().lstrip("-").isdigit() else None  # noqa: E731
        fields = {"plan": f.get("plan") if f.get("plan") in s.plans else None,
                  "daily_limit": num("daily_limit"), "monthly_limit": num("monthly_limit"),
                  "is_admin": 1 if f.get("is_admin") else 0, "disabled": 1 if f.get("disabled") else 0}
        if username == me["username"]:  # don't lock yourself out
            fields["is_admin"], fields["disabled"] = 1, 0
        if fields["plan"] is None:
            fields.pop("plan")
        await t(store.update_user, username, **fields)
        return RedirectResponse("/admin", status_code=303)

    @app.post("/admin/users/{username}/reset")
    async def admin_reset(req: Request, username: str):
        await admin_user(req)
        await t(gw.quota.reset_today, username)
        return RedirectResponse("/admin", status_code=303)

    # ------------------------------------------------------------ UI JSON API
    @app.get("/api/usage")
    async def usage(req: Request):
        u = await api_user(req)
        return await t(gw.quota.usage, u["username"], u)

    @app.get("/api/models")
    async def models(req: Request):
        await api_user(req)
        return gw.router.model_names()

    @app.get("/api/conversations")
    async def convs(req: Request):
        u = await api_user(req)
        return await t(store.list_conversations, u["username"])

    async def own_conv(u, cid):
        c = await t(store.get_conversation, cid)
        if not c or c["username"] != u["username"]:
            raise HTTPError(404, "Conversation not found", "not_found")
        return c

    @app.get("/api/conversations/{cid}")
    async def conv(req: Request, cid: str):
        u = await api_user(req)
        await own_conv(u, cid)
        return await t(store.get_messages, cid)

    @app.delete("/api/conversations/{cid}")
    async def del_conv(req: Request, cid: str):
        u = await api_user(req)
        await t(store.delete_conversation, cid, u["username"])
        return {"ok": True}

    @app.post("/api/chat")
    async def ui_chat(req: Request):
        u = await api_user(req)
        body = await req.json()
        text = (body.get("message") or "").strip()
        if not text:
            raise HTTPError(400, "Empty message", "bad_request")
        cid = body.get("conversation_id")
        history = []
        if cid:
            await own_conv(u, cid)
            history = await t(store.get_messages, cid)
        h = s.history
        messages = trim_history(history + [{"role": "user", "content": text}],
                                int(h.get("token_budget", 6000)), int(h.get("max_messages", 20)))
        if h.get("system_prompt"):
            messages = [{"role": "system", "content": h["system_prompt"]}] + messages
        gen = await primed(gw.stream(u["username"], messages, model=body.get("model") or None, source="ui", user=u))
        if not cid:
            cid = await t(store.create_conversation, u["username"], text[:60])
        await t(store.add_message, cid, "user", text)

        async def out():
            answer = ""
            try:
                async for kind, val in gen:
                    if kind == "text":
                        answer += val
                        yield val
            finally:
                if answer:
                    with anyio.CancelScope(shield=True):
                        await t(store.add_message, cid, "assistant", answer)
        return StreamingResponse(out(), media_type="text/plain; charset=utf-8", headers={"X-Conversation-Id": cid})

    # ------------------------------------------------------------ OpenAI-compatible
    @app.get("/v1/models")
    async def v1_models(req: Request):
        await api_user(req)
        return {"object": "list", "data": [{"id": m, "object": "model", "created": 0, "owned_by": "quotagw"}
                                           for m in gw.router.model_names()]}

    def quota_headers(q: dict) -> dict:
        h = {"x-quota-limit-day": str(q["limit"] or "unlimited"), "x-quota-used-day": str(q["used"]),
             "x-quota-limit-month": str(q["limit_month"] or "unlimited"), "x-quota-used-month": str(q["used_month"]),
             "x-quota-reset": q["resets_at"]}
        if q["remaining"] is not None:
            h["x-quota-remaining-tokens"] = str(q["remaining"])
        return h

    @app.post("/v1/chat/completions")
    async def v1_chat(req: Request):
        u = await api_user(req)
        body = await req.json()
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise HTTPError(400, "'messages' must be a non-empty list", "invalid_request_error")
        model = body.get("model") or gw.router.default_model()
        params = {k: body[k] for k in PASSTHROUGH if k in body}
        max_tokens = body.get("max_completion_tokens") or body.get("max_tokens")
        gen = await primed(gw.stream(u["username"], messages, model=model, max_tokens=max_tokens,
                                     params=params, source="api", user=u))
        created = int(time.time())

        if not body.get("stream"):
            text, result = "", None
            async for kind, val in gen:
                if kind == "text":
                    text += val
                elif kind == "done":
                    result = val
            q = await t(gw.quota.usage, u["username"], u)
            return JSONResponse({
                "id": result.id if result else "chatcmpl-x", "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": result.prompt_tokens, "completion_tokens": result.completion_tokens,
                          "total_tokens": result.total_tokens} if result else None,
            }, headers=quota_headers(q))

        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        cid = f"chatcmpl-{int(time.time() * 1000)}"
        q = await t(gw.quota.usage, u["username"], u)

        async def sse():
            def chunk(delta, finish=None, **extra):
                return "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created,
                                              "model": model, "choices": [{"index": 0, "delta": delta,
                                                                           "finish_reason": finish}], **extra}) + "\n\n"
            yield chunk({"role": "assistant", "content": ""})
            result = None
            async for kind, val in gen:
                if kind == "text":
                    yield chunk({"content": val})
                elif kind == "done":
                    result = val
            yield chunk({}, "stop")
            if include_usage and result:
                yield "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created,
                                             "model": model, "choices": [],
                                             "usage": {"prompt_tokens": result.prompt_tokens,
                                                       "completion_tokens": result.completion_tokens,
                                                       "total_tokens": result.total_tokens}}) + "\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(sse(), media_type="text/event-stream", headers=quota_headers(q))

    # ------------------------------------------------------------ ops
    @app.get("/healthz")
    async def healthz():
        await t(store.count_users)
        return {"ok": True, "db": store.kind, "redis": bool(gw.quota.redis), "models": gw.router.model_names()}

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics(req: Request):
        if s.metrics_token and req.headers.get("authorization") != f"Bearer {s.metrics_token}":
            raise HTTPError(401, "metrics token required", "unauthorized")
        rows = await t(store.metrics)
        lines = []
        for name, idx, kind in (("qgw_requests_total", 2, "counter"), ("qgw_prompt_tokens_total", 3, "counter"),
                                ("qgw_completion_tokens_total", 4, "counter"), ("qgw_cost_usd_total", 5, "counter")):
            lines.append(f"# TYPE {name} {kind}")
            for r in rows:
                lines.append(f'{name}{{model="{r[0]}",status="{r[1]}"}} {r[idx]}')
        lines.append("# TYPE qgw_deployment_cooling gauge")
        now = time.time()
        for d in gw.router.deployments:
            lines.append(f'qgw_deployment_cooling{{deployment="{d.label}",model="{d.model_name}"}} {int(d.cooldown_until > now)}')
        return "\n".join(lines) + "\n"

    return app
