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

from .callbacks import Callbacks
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


class BadRequest(Exception):
    pass


@dataclass
class EmbedResult:
    vectors: list
    model: str
    deployment: str
    prompt_tokens: int
    cost_usd: float
    usage_exact: bool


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
        if self.quota.redis:  # share provider cooldowns across instances
            from .providers.router import RedisCooldowns
            self.router.cooldowns = RedisCooldowns(self.quota.redis.r)
        self.pricing = Pricing(settings.pricing)
        self.guard = Guardrails(settings.guardrails)
        self.cache = ResponseCache(self.store, getattr(settings, "cache", None), self.router.client)
        self.callbacks = Callbacks.from_config(getattr(settings, "callbacks", None), self.router.client)

    def _emit(self, kind, username, user, model, status, start, *, result=None, deployment=None, prompt=0,
              completion=0, cost=0.0, error=None, source="", inputs=None, output=None, cached=False, finish=None):
        """Hand one event to the callbacks (Langfuse / OTel / webhook). Never raises."""
        if not self.callbacks.sinks:
            return
        try:
            dep = deployment or (result.deployment if result else None)
            ev = {"id": uuid.uuid4().hex, "type": kind, "status": status, "username": username,
                  "team": (user or {}).get("team"), "model": model, "deployment": dep,
                  "provider_model": dep.split("/", 1)[1] if dep and "/" in dep else None,
                  "start": start, "end": time.time(), "latency_ms": int((time.time() - start) * 1000),
                  "prompt_tokens": result.prompt_tokens if result else prompt,
                  "completion_tokens": result.completion_tokens if result else completion,
                  "total_tokens": (result.total_tokens if result else prompt + completion),
                  "cost_usd": result.cost_usd if result else cost, "cached": cached,
                  "finish_reason": (result.finish_reason if result else finish), "error": error, "source": source}
            if inputs is not None:
                ev["input"] = inputs
                ev["output"] = output
            self.callbacks.emit(ev)
        except Exception:
            pass

    async def _t(self, fn, *a, **kw):
        return await anyio.to_thread.run_sync(lambda: fn(*a, **kw))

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
        try:
            out, est_cost = await self._fit(username, usage, model, tk_model, prompt_est, out, source)
        except QuotaExceeded as qe:
            self._emit("chat", username, user, model, "blocked", time.time(), error=str(qe), source=source)
            raise

        # ---------------- cache ----------------
        cache_key = cache_vec = None
        if self.cache.applies(params):
            hit, cache_key, cache_vec = await self.cache.lookup(self._t, model, messages, params, max_tokens)
            if hit:
                t_hit = time.time()
                async for ev in self._serve_hit(username, user, model, hit, source, usage["day"]):
                    if ev[0] == "done":
                        self._emit("chat", username, user, model, "cache_hit", t_hit, result=ev[1], cached=True,
                                   source=source, inputs=messages,
                                   output={"text": ev[1].text, "tool_calls": ev[1].tool_calls})
                    yield ev
                return

        res = await self._t(self.quota.reserve, username, user, prompt_est + out, est_cost)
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
                status = "ok" if err is None else ("cancelled" if isinstance(err, (GeneratorExit, asyncio.CancelledError))
                                                   else "error")
                self._emit("chat", username, user, model, status, t0, result=result,
                           deployment=dep.label if dep else None, source=source,
                           error=None if err is None else str(err)[:300], inputs=messages,
                           output={"text": text, "tool_calls": calls.list()} if (text or calls.calls) else None)
        if finished and result:
            if cache_key:
                try:
                    await self.cache.save(self._t, cache_key, model, result, cache_vec)
                except Exception:
                    pass
            yield "done", result

    async def _fit(self, username, usage, model, provider_model, prompt_est, out, source):
        """Shrink max_tokens to what's left in tokens AND $; raise QuotaExceeded if < MIN_OUTPUT fits."""
        pin, pout = self.pricing.rates(provider_model, model)
        prompt_cost = prompt_est * pin
        if usage["remaining"] is not None:
            out = min(out, usage["remaining"] - prompt_est)
        if usage["remaining_usd"] is not None and pout > 0:
            out = min(out, int((usage["remaining_usd"] - prompt_cost) / pout))
        broke = usage["remaining_usd"] is not None and usage["remaining_usd"] <= 0  # $ cap fully used
        if out < MIN_OUTPUT or broke:
            err = (self.quota.exceeded(usage, prompt_est + MIN_OUTPUT, max(prompt_cost + MIN_OUTPUT * pout, 1e-9))
                   or QuotaExceeded(usage["blocked_by"] or "daily", usage["used"], usage["limit"],
                                    self.quota.resets_at(usage["blocked_by"] or "daily")))
            await self._t(self._log, username, usage["day"], model, None, 0, 0, 0, 0.0, 0, "blocked", source, err.scope)
            raise err
        return out, prompt_cost + out * pout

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

    async def embed(self, username: str, inputs, model: str | None = None, params: dict | None = None,
                    source: str = "api", user: dict | None = None) -> EmbedResult:
        """Embeddings with the same quota, $ limits, fallbacks, logging and callbacks as chat."""
        params = params or {}
        if isinstance(inputs, str):
            inputs = [inputs]
        if not isinstance(inputs, list) or not inputs or not all(isinstance(x, str) for x in inputs):
            raise BadRequest("'input' must be a string or a non-empty list of strings")
        if len(inputs) > 2048:
            raise BadRequest("at most 2048 inputs per request")
        model = model or self.router.default_model("embedding")
        if not self.router.has_model(model, "embedding"):
            raise UnknownModel(model)
        user = user if user is not None else await self._t(self.store.get_user, username)
        if user and user.get("disabled"):
            raise UserDisabled(username)
        if self.guard.blocked or self.guard.mask:
            inputs = [m["content"] for m in self.guard.apply([{"role": "user", "content": x} for x in inputs])]

        tk_model = self.router.candidates(model, "embedding")[0].model
        est = sum(count_text(x, tk_model) for x in inputs)
        pin, _ = self.pricing.rates(tk_model, model)
        usage = await self._t(self.quota.usage, username, user)
        err = self.quota.exceeded(usage, est, max(est * pin, 1e-9) if usage["remaining_usd"] is not None else 0)
        if err:
            await self._t(self._log, username, usage["day"], model, None, 0, 0, 0, 0.0, 0, "blocked", source, err.scope)
            self._emit("embedding", username, user, model, "blocked", time.time(), error=str(err), source=source)
            raise err
        res = await self._t(self.quota.reserve, username, user, est, est * pin)
        t0, out = time.time(), None
        try:
            vectors, tokens, dep = await self.router.embed(model, inputs, params)
            exact = bool(tokens)
            tokens = int(tokens or est)
            cost = self.pricing.cost(tokens, 0, dep.model, model)
            out = EmbedResult(vectors, model, dep.label, tokens, cost, exact)
            return out
        finally:
            with anyio.CancelScope(shield=True):
                latency = int((time.time() - t0) * 1000)
                if out:
                    await self._t(self.quota.commit, res, out.prompt_tokens, 0, out.prompt_tokens, out.cost_usd)
                    await self._t(self._log, username, res.day, model, out.deployment, out.prompt_tokens, 0,
                                  out.prompt_tokens, out.cost_usd, latency, "ok", source + ":embed", None)
                    self._emit("embedding", username, user, model, "ok", t0, deployment=out.deployment,
                               prompt=out.prompt_tokens, cost=out.cost_usd, source=source, inputs=inputs,
                               output={"count": len(out.vectors), "dims": len(out.vectors[0]) if out.vectors else 0})
                else:
                    await self._t(self.quota.release, res)
                    await self._t(self._log, username, res.day, model, None, 0, 0, 0, 0.0, latency, "error",
                                  source + ":embed", None)
                    self._emit("embedding", username, user, model, "error", t0, source=source, inputs=inputs)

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
