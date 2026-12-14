"""Gateway = guardrails -> quota pre-check -> cache -> reservation -> router -> real usage -> cost -> log.

    gw = Gateway(load_settings())
    async for kind, val in gw.stream("alice", messages):   # ("text", str) / ("tool_call", delta) ... ("done", Result)
        ...
    result = await gw.chat("alice", messages)                # non-streaming
"""
import asyncio
import time
import uuid
from dataclasses import dataclass, field

import anyio

from .cache import ResponseCache
from .guardrails import GuardrailViolation, Guardrails  # noqa: F401  (re-exported)
from .pricing import Pricing
from .providers import ProviderError, Router  # noqa: F401  (re-exported)
from .quota import Quota, QuotaExceeded  # noqa: F401  (re-exported)
from .store import make_store
from .tokens import count_messages, count_text

MIN_OUTPUT = 32  # refuse if fewer tokens than this are left for the answer


class UnknownModel(Exception):
    pass


class UserDisabled(Exception):
    pass


@dataclass
class Result:
    id: str
    model: str
    deployment: str
    text: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    latency_ms: int
    usage_exact: bool
    tool_calls: list = field(default_factory=list)   # OpenAI format
    finish_reason: str = "stop"
    cached: bool = False


def trim_history(messages: list[dict], token_budget: int = 6000, max_messages: int = 20, model="gpt-4o-mini"):
    """Keep system messages + the newest turns that fit the budget (history costs quota)."""
    system = [m for m in messages if m["role"] == "system"]
    rest = [m for m in messages if m["role"] != "system"][-max_messages:]
    kept, used = [], count_messages(system, model)
    for m in reversed(rest):
        t = count_messages([m], model)
        if kept and used + t > token_budget:
            break
        kept.insert(0, m)
        used += t
    return system + kept


class _ToolCalls:
    """Assemble OpenAI-style tool_call deltas into complete calls."""

    def __init__(self):
        self.calls: dict[int, dict] = {}

    def add(self, d):
        c = self.calls.setdefault(d["index"], {"id": None, "type": "function", "function": {"name": "", "arguments": ""}})
        if d.get("id"):
            c["id"] = d["id"]
        if d.get("name"):
            c["function"]["name"] += d["name"]
        c["function"]["arguments"] += d.get("arguments") or ""

    def list(self):
        out = []
        for i in sorted(self.calls):
            c = self.calls[i]
            c["id"] = c["id"] or f"call_{uuid.uuid4().hex[:24]}"
            out.append(c)
        return out


class Gateway:
    def __init__(self, settings, store=None, router: Router | None = None, redis=None):
        self.settings = settings
        self.store = store or make_store(settings.database_url)
        self.quota = Quota(self.store, settings.plans, settings.default_plan, settings.timezone,
                           redis if redis is not None else settings.redis_url)
        self.router = router or Router.from_settings(settings)
        self.pricing = Pricing(settings.pricing)
        self.guard = Guardrails(settings.guardrails)
        self.cache = ResponseCache(self.store, getattr(settings, "cache", None), self.router.client)

    async def _t(self, fn, *a, **kw):
        return await anyio.to_thread.run_sync(lambda: fn(*a, **kw))

    def _blocked(self, usage, prompt_est):
        inf = float("inf")
        d_rem = usage["limit"] - usage["used"] - usage["reserved"] if usage["limit"] else inf
        m_rem = usage["limit_month"] - usage["used_month"] - usage["reserved"] if usage["limit_month"] else inf
        rems = {"daily": (d_rem, usage["used"], usage["limit"]), "monthly": (m_rem, usage["used_month"], usage["limit_month"])}
        team = usage.get("team")
        if team:
            if team["limit"]:
                rems["team_daily"] = (team["limit"] - team["used"] - team["reserved"], team["used"], team["limit"])
            if team["limit_month"]:
                rems["team_monthly"] = (team["limit_month"] - team["used_month"] - team["reserved"],
                                        team["used_month"], team["limit_month"])
        scope = min(rems, key=lambda k: rems[k][0])
        _, used, limit = rems[scope]
        return QuotaExceeded(scope, used, limit, self.quota.resets_at(scope))

    async def stream(self, username: str, messages: list[dict], model: str | None = None,
                     max_tokens: int | None = None, params: dict | None = None, source: str = "ui",
                     user: dict | None = None):
        params = params or {}
        model = model or self.router.default_model()
        if not self.router.has_model(model):
            raise UnknownModel(model)
        user = user if user is not None else await self._t(self.store.get_user, username)
        if user and user.get("disabled"):
            raise UserDisabled(username)
        messages = self.guard.apply(messages)

        tk_model = self.router.candidates(model)[0].model
        prompt_est = count_messages(messages, tk_model, params.get("tools"))
        cap = self.router.max_output(model)
        out = min(max_tokens or cap, cap)
        usage = await self._t(self.quota.usage, username, user)
        if usage["remaining"] is not None:
            out = min(out, usage["remaining"] - prompt_est)
            if out < MIN_OUTPUT:
                err = self._blocked(usage, prompt_est)
                await self._t(self._log, username, usage["day"], model, None, 0, 0, 0, 0.0, 0, "blocked", source, err.scope)
                raise err

        # ---------------- cache ----------------
        cache_key = cache_vec = None
        if self.cache.applies(params):
            hit, cache_key, cache_vec = await self.cache.lookup(self._t, model, messages, params, max_tokens)
            if hit:
                async for ev in self._serve_hit(username, user, model, hit, source, usage["day"]):
                    yield ev
                return

        res = await self._t(self.quota.reserve, username, user, prompt_est + out)
        t0, text, real, dep, finished, err = time.time(), "", None, None, False, None
        calls, finish = _ToolCalls(), None
        try:
            async for kind, val in self.router.stream(model, messages, out, params):
                if kind == "deployment":
                    dep = val
                elif kind == "text":
                    text += val
                    yield "text", val
                elif kind == "tool_call":
                    calls.add(val)
                    yield "tool_call", val
                elif kind == "usage":
                    real = val
                elif kind == "finish":
                    finish = val
            finished = True
        except BaseException as e:
            err = e
            raise
        finally:
            with anyio.CancelScope(shield=True):  # always settle, even if the client disconnected
                result = await self._t(self._settle, res, model, dep, text, real, prompt_est, t0, source, err,
                                       calls.list(), finish)
        if finished and result:
            if cache_key:
                try:
                    await self.cache.save(self._t, cache_key, model, result, cache_vec)
                except Exception:
                    pass
            yield "done", result

    async def _serve_hit(self, username, user, model, hit, source, day):
        p, c = hit["prompt_tokens"], hit["completion_tokens"]
        charged = 0
        if self.cache.charge:
            res = await self._t(self.quota.reserve, username, user, p + c)
            await self._t(self.quota.commit, res, p, c, p + c, 0.0)
            charged = p + c
        await self._t(self._log, username, day, model, "cache", p if charged else 0, c if charged else 0, charged,
                      0.0, 0, "cache_hit", source, None)
        if hit.get("text"):
            yield "text", hit["text"]
        for i, tc in enumerate(hit.get("tool_calls") or []):
            yield "tool_call", {"index": i, "id": tc.get("id"), "name": tc["function"]["name"],
                                "arguments": tc["function"]["arguments"]}
        yield "done", Result(f"chatcmpl-{uuid.uuid4().hex[:24]}", model, "cache", hit.get("text") or "",
                             p if charged else 0, c if charged else 0, charged, 0.0, 0, True,
                             hit.get("tool_calls") or [], hit.get("finish_reason") or "stop", True)

    async def chat(self, username, messages, **kw) -> Result:
        result = None
        async for kind, val in self.stream(username, messages, **kw):
            if kind == "done":
                result = val
        return result

    # ------------------------------------------------------------------ internals
    def _settle(self, res, model, dep, text, real, prompt_est, t0, source, err, tool_calls, finish):
        latency = int((time.time() - t0) * 1000)
        if dep is None and not text and not tool_calls:  # provider never answered: nothing consumed
            self.quota.release(res)
            self._log(res.username, res.day, model, None, 0, 0, 0, 0.0, latency, "error", source, str(err)[:300])
            return None
        exact = bool(real and (real.get("prompt_tokens") or real.get("completion_tokens")))
        prompt = int(real["prompt_tokens"]) if exact and real.get("prompt_tokens") else prompt_est
        completion = (int(real["completion_tokens"]) if exact and real.get("completion_tokens")
                      else count_text(text, dep.model if dep else "gpt-4o-mini")
                      + sum(count_text(c["function"]["arguments"]) + 4 for c in tool_calls))
        total = prompt + completion
        cost = self.pricing.cost(prompt, completion, dep.model if dep else "", model)
        self.quota.commit(res, prompt, completion, total, cost)
        status = "ok" if err is None else ("cancelled" if isinstance(err, (GeneratorExit, asyncio.CancelledError)) else "error")
        self._log(res.username, res.day, model, dep.label if dep else None, prompt, completion, total, cost, latency,
                  status, source, None if err is None else str(err)[:300])
        finish = finish or ("tool_calls" if tool_calls else "stop")
        return Result(f"chatcmpl-{uuid.uuid4().hex[:24]}", model, dep.label if dep else "", text,
                      prompt, completion, total, cost, latency, exact, tool_calls, finish)

    def _log(self, username, day, model, deployment, p, c, t, cost, latency, status, source, error):
        try:
            self.store.log_request(username=username, day=day, model=model, deployment=deployment,
                                   prompt_tokens=p, completion_tokens=c, total_tokens=t, cost_usd=cost,
                                   latency_ms=latency, status=status, source=source, error=error)
        except Exception:
            pass  # logging must never break a request
