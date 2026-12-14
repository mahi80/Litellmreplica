"""Observability callbacks: Langfuse, OpenTelemetry, generic webhook.

Every chat / embedding request (ok, error, cancelled, blocked, cache_hit) emits one event.
Events are sent in the background; a slow or failing sink never slows or breaks a request.

config.yaml:
  callbacks:
    - type: langfuse
      host: https://cloud.langfuse.com
      public_key: os.environ/LANGFUSE_PUBLIC_KEY
      secret_key: os.environ/LANGFUSE_SECRET_KEY
      include_content: true          # send prompts/answers (default false: metadata + usage only)
    - type: otel                     # pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
      endpoint: http://localhost:4318/v1/traces   # omit to use your app's global OTel setup
      headers: {Authorization: "Bearer ..."}
    - type: webhook
      url: https://example.com/llm-events
      secret: os.environ/WEBHOOK_SECRET          # adds X-Quotagw-Signature: sha256=<hmac of body>
"""
import asyncio
import base64
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone

import httpx


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


class Sink:
    include_content = False

    async def send(self, event: dict):  # pragma: no cover
        raise NotImplementedError

    def view(self, event: dict) -> dict:
        if self.include_content:
            return event
        return {k: v for k, v in event.items() if k not in ("input", "output")}


class LangfuseSink(Sink):
    def __init__(self, cfg: dict, client: httpx.AsyncClient):
        self.host = (cfg.get("host") or "https://cloud.langfuse.com").rstrip("/")
        self.auth = base64.b64encode(f"{cfg['public_key']}:{cfg['secret_key']}".encode()).decode()
        self.include_content = bool(cfg.get("include_content", False))
        self.client = client

    def batch(self, ev: dict) -> list[dict]:
        ev = self.view(ev)
        trace_id = ev["id"]
        meta = {k: ev.get(k) for k in ("source", "team", "deployment", "status", "cached", "finish_reason", "cost_usd")}
        trace = {"id": trace_id, "name": f"quotagw.{ev['type']}", "userId": ev.get("username"),
                 "timestamp": iso(ev["start"]), "metadata": meta, "tags": [t for t in (ev.get("source"), ev.get("team")) if t]}
        gen = {"id": uuid.uuid4().hex, "traceId": trace_id, "name": ev["model"], "startTime": iso(ev["start"]),
               "endTime": iso(ev["end"]), "model": ev.get("provider_model") or ev["model"], "metadata": meta,
               "usage": {"input": ev.get("prompt_tokens", 0), "output": ev.get("completion_tokens", 0),
                         "total": ev.get("total_tokens", 0), "unit": "TOKENS", "totalCost": ev.get("cost_usd", 0)},
               "level": "ERROR" if ev["status"] == "error" else ("WARNING" if ev["status"] == "blocked" else "DEFAULT")}
        if ev.get("error"):
            gen["statusMessage"] = ev["error"]
        if "input" in ev:
            trace["input"] = gen["input"] = ev["input"]
            trace["output"] = gen["output"] = ev.get("output")
        now = iso(ev["end"])
        return [{"id": uuid.uuid4().hex, "type": "trace-create", "timestamp": now, "body": trace},
                {"id": uuid.uuid4().hex, "type": "generation-create", "timestamp": now, "body": gen}]

    async def send(self, ev):
        await self.client.post(f"{self.host}/api/public/ingestion", json={"batch": self.batch(ev)},
                               headers={"Authorization": f"Basic {self.auth}"})


class WebhookSink(Sink):
    def __init__(self, cfg: dict, client: httpx.AsyncClient):
        self.url, self.headers = cfg["url"], dict(cfg.get("headers") or {})
        self.secret = cfg.get("secret")
        self.include_content = bool(cfg.get("include_content", False))
        self.client = client

    async def send(self, ev):
        body = json.dumps(self.view(ev), default=str).encode()
        headers = {"Content-Type": "application/json", **self.headers}
        if self.secret:
            headers["X-Quotagw-Signature"] = "sha256=" + hmac.new(self.secret.encode(), body, hashlib.sha256).hexdigest()
        await self.client.post(self.url, content=body, headers=headers)


class OTelSink(Sink):
    """One span per request with OpenTelemetry GenAI semantic-convention attributes."""

    def __init__(self, cfg: dict, tracer_provider=None):
        from opentelemetry import trace
        self.include_content = bool(cfg.get("include_content", False))
        if tracer_provider is None and cfg.get("endpoint"):
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            tracer_provider = TracerProvider(resource=Resource.create({"service.name": cfg.get("service_name", "quotagw")}))
            tracer_provider.add_span_processor(BatchSpanProcessor(
                OTLPSpanExporter(endpoint=cfg["endpoint"], headers=cfg.get("headers") or {})))
        self.tracer = (tracer_provider or trace.get_tracer_provider()).get_tracer("quotagw")

    async def send(self, ev):
        from opentelemetry.trace import Status, StatusCode
        op = "embeddings" if ev["type"] == "embedding" else "chat"
        attrs = {"gen_ai.operation.name": op, "gen_ai.system": (ev.get("deployment") or "").split("/")[0] or "unknown",
                 "gen_ai.request.model": ev["model"], "gen_ai.response.model": ev.get("provider_model") or "",
                 "gen_ai.usage.input_tokens": ev.get("prompt_tokens", 0),
                 "gen_ai.usage.output_tokens": ev.get("completion_tokens", 0),
                 "quotagw.user": ev.get("username") or "", "quotagw.team": ev.get("team") or "",
                 "quotagw.cost_usd": float(ev.get("cost_usd") or 0), "quotagw.status": ev["status"],
                 "quotagw.cached": bool(ev.get("cached")), "quotagw.source": ev.get("source") or ""}
        if ev.get("finish_reason"):
            attrs["gen_ai.response.finish_reasons"] = [ev["finish_reason"]]
        if self.include_content and "input" in ev:
            attrs["quotagw.input"] = json.dumps(ev["input"], default=str)[:8000]
            attrs["quotagw.output"] = json.dumps(ev.get("output"), default=str)[:8000]
        span = self.tracer.start_span(f"{op} {ev['model']}", start_time=int(ev["start"] * 1e9), attributes=attrs)
        if ev["status"] == "error":
            span.set_status(Status(StatusCode.ERROR, ev.get("error") or ""))
        span.end(end_time=int(ev["end"] * 1e9))


SINKS = {"langfuse": LangfuseSink, "webhook": WebhookSink}


class Callbacks:
    def __init__(self, sinks: list[Sink] | None = None):
        self.sinks = sinks or []
        self._pending: set[asyncio.Task] = set()

    @classmethod
    def from_config(cls, cfg, client: httpx.AsyncClient):
        sinks = []
        for c in cfg or []:
            kind = c.get("type")
            if kind == "otel":
                sinks.append(OTelSink(c))
            elif kind in SINKS:
                sinks.append(SINKS[kind](c, client))
            else:
                raise ValueError(f"unknown callback type: {kind}")
        return cls(sinks)

    def emit(self, event: dict):
        if not self.sinks:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for sink in self.sinks:
            task = loop.create_task(self._safe(sink, event))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)

    @staticmethod
    async def _safe(sink, event):
        try:
            await sink.send(event)
        except Exception:
            pass  # observability must never break requests

    async def flush(self):
        if self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)
