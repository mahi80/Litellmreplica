"""Gateway = guardrails -> quota reservation -> router -> real usage -> cost -> log.

    gw = Gateway(load_settings())
    async for kind, val in gw.stream("alice", messages):   # ("text", str) ... ("done", Result)
        ...
    result = await gw.chat("alice", messages)                # non-streaming
"""
import asyncio
import time
import uuid
from dataclasses import dataclass

import anyio

from .guardrails import GuardrailViolation, Guardrails  # noqa: F401
from .pricing import Pricing
from .providers import ProviderError, Router  # noqa: F401
from .quota import Quota, QuotaExceeded  # noqa: F401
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


class Gateway:
    def __init__(self, settings, store=None, router: Router | None = None, redis=None):
        self.settings = settings
        self.store = store or make_store(settings.database_url)
        self.quota = Quota(self.store, settings.plans, settings.default_plan, settings.timezone,
                           redis if redis is not None else settings.redis_url)
        self.router = router or Router.from_settings(settings)
        self.pricing = Pricing(settings.pricing)
        self.guard = Guardrails(settings.guardrails)

    async def _t(self, fn, *a, **kw):
        return await anyio.to_thread.run_sync(lambda: fn(*a, **kw))

    async def stream(self, username: str, messages: list[dict], model: str | None = None,
                     max_tokens: int | None = None, params: dict | None = None, source: str = "ui",
                     user: dict | None = None):
        model = model or self.router.default_model()
        if not self.router.has_model(model):
            raise UnknownModel(model)
        user = user if user is not None else await self._t(self.store.get_user, username)
        if user and user.get("disabled"):
            raise UserDisabled(username)
        messages = self.guard.apply(messages)

        tk_model = self.router.candidates(model)[0].model
        prompt_est = count_messages(messages, tk_model)
        cap = self.router.max_output(model)
        out = min(max_tokens or cap, cap)
        usage = await self._t(self.quota.usage, username, user)
        if usage["remaining"] is not None:
            out = min(out, usage["remaining"] - prompt_est)
            if out < MIN_OUTPUT:
                inf = float("inf")
                d_rem = usage["limit"] - usage["used"] - usage["reserved"] if usage["limit"] else inf
                m_rem = usage["limit_month"] - usage["used_month"] - usage["reserved"] if usage["limit_month"] else inf
                scope = "daily" if d_rem <= m_rem else "monthly"
                await self._t(self._log, username, usage["day"], model, None, 0, 0, 0, 0.0, 0, "blocked", source, scope)
                raise QuotaExceeded(scope, usage["used"] if scope == "daily" else usage["used_month"],
                                    usage["limit"] if scope == "daily" else usage["limit_month"],
                                    self.quota.resets_at(scope))
        res = await self._t(self.quota.reserve, username, user, prompt_est + out)

        t0, text, real, dep, finished, err = time.time(), "", None, None, False, None
        try:
            async for kind, val in self.router.stream(model, messages, out, params or {}):
                if kind == "deployment":
                    dep = val
                elif kind == "text":
                    text += val
                    yield "text", val
                elif kind == "usage":
                    real = val
            finished = True
        except BaseException as e:
            err = e
            raise
        finally:
            with anyio.CancelScope(shield=True):  # always settle, even if the client disconnected
                result = await self._t(self._settle, res, model, dep, text, real, prompt_est, t0, source, err)
        if finished:
            yield "done", result

    async def chat(self, username, messages, **kw) -> Result:
        result = None
        async for kind, val in self.stream(username, messages, **kw):
            if kind == "done":
                result = val
        return result

    # ------------------------------------------------------------------ internals
    def _settle(self, res, model, dep, text, real, prompt_est, t0, source, err):
        latency = int((time.time() - t0) * 1000)
        if dep is None and not text:  # provider never answered: nothing consumed
            self.quota.release(res)
            self._log(res.username, res.day, model, None, 0, 0, 0, 0.0, latency, "error", source, str(err)[:300])
            return None
        exact = bool(real and (real.get("prompt_tokens") or real.get("completion_tokens")))
        prompt = int(real["prompt_tokens"]) if exact and real.get("prompt_tokens") else prompt_est
        completion = int(real["completion_tokens"]) if exact and real.get("completion_tokens") else count_text(text, dep.model if dep else "gpt-4o-mini")
        total = prompt + completion
        cost = self.pricing.cost(prompt, completion, dep.model if dep else "", model)
        self.quota.commit(res, prompt, completion, total, cost)
        status = "ok" if err is None else ("cancelled" if isinstance(err, (GeneratorExit, asyncio.CancelledError)) else "error")
        self._log(res.username, res.day, model, dep.label if dep else None, prompt, completion, total, cost, latency,
                  status, source, None if err is None else str(err)[:300])
        return Result(f"chatcmpl-{uuid.uuid4().hex[:24]}", model, dep.label if dep else "", text,
                      prompt, completion, total, cost, latency, exact)

    def _log(self, username, day, model, deployment, p, c, t, cost, latency, status, source, error):
        try:
            self.store.log_request(username=username, day=day, model=model, deployment=deployment,
                                   prompt_tokens=p, completion_tokens=c, total_tokens=t, cost_usd=cost,
                                   latency_ms=latency, status=status, source=source, error=error)
        except Exception:
            pass  # logging must never break a request
