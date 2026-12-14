# LiteLLM Replica (`quotagw`)

A lightweight, LiteLLM-style LLM gateway built around one job that LiteLLM doesn't do out of the box:

> **Users sign in (password or SSO) → every LLM call is metered in tokens and dollars → users and teams are blocked when they hit a daily or monthly limit → access comes back automatically when the next day or month starts.**

It's a chat UI and an OpenAI-compatible API in one small FastAPI app. Pick the storage with one URL: **SQLite, DuckDB or Postgres**, plus optional **Redis**.

![tests](https://github.com/mahi80/Litellmreplica/actions/workflows/ci.yml/badge.svg)
![python](https://img.shields.io/badge/python-3.11%2B-blue)
![license](https://img.shields.io/badge/license-MIT-green)

## What it is

**quotagw** sits between your users and your LLM providers. Every request, whether from the built-in chat UI or any OpenAI SDK client, goes through one gateway that:

| | |
|---|---|
| **Knows who is asking** | Password login, SSO (Google, Microsoft, Okta, Keycloak, GitHub) or per-user API keys |
| **Meters it** | Exact tokens and dollar cost per user and per team, from the provider's own usage |
| **Enforces budgets** | Daily and monthly token and $ limits per plan, user and team; blocked users see when access returns |
| **Resets itself** | A new day or month means a fresh budget, with nothing to schedule |
| **Routes it** | One model alias across OpenAI, Azure, Anthropic, Gemini, Bedrock or any OpenAI-compatible server, with fallbacks, retries and cooldowns |
| **Saves money** | Exact and semantic response caching |
| **Keeps it safe** | PII masking (PAN, Aadhaar, phone, email, cards), blocked terms, admin controls |
| **Shows what happened** | Admin dashboard, Prometheus metrics, Langfuse / OpenTelemetry / webhooks |

**Who it's for:** teams building an internal or customer-facing AI assistant that need fair usage per person or team, cost control, and an audit trail, without running the full LiteLLM stack. It starts as one Python process with a SQLite file and scales to Postgres + Redis behind a load balancer.

---

## Features

| Area | What you get |
|---|---|
| **Quotas** | **Daily + monthly** limits in **tokens and/or dollars**, **plans** (free/pro/…), per-user overrides, `0` = unlimited |
| **Teams** | **Shared team budgets** (tokens and $, daily/monthly): a request must fit the user's limits *and* the team's. Checked atomically on every backend |
| **$ limits** | The estimated cost is reserved with the tokens; `max_tokens` is shrunk to what the remaining money buys; real cost is charged afterwards |
| **Reset** | Counters keyed by local date and month (`QUOTA_TZ`, default Asia/Kolkata), so nothing needs to run at midnight |
| **No overshoot** | Tokens are *reserved* atomically before each call, so parallel tabs/scripts can't exceed the limit |
| **Smart capping** | `max_tokens` is shrunk to what's left; refused if fewer than 32 tokens remain |
| **Exact billing** | Charges the provider's real usage (`stream_options.include_usage` / Anthropic usage events); `tiktoken` for exact pre-counts if installed |
| **$ cost** | Per-request cost from a configurable price table; month-to-date cost per user |
| **Storage** | `sqlite:///` · `duckdb:///` · `postgresql://`, same code and the same SQL |
| **Scaling** | `REDIS_URL` moves the token and $ counters, the login rate limit and provider cooldowns into Redis, shared by every instance; counters are rebuilt from SQL after a Redis restart |
| **Providers** | `openai` (any OpenAI-compatible API: OpenAI, Groq, Together, OpenRouter, vLLM, Ollama, LM Studio…), `azure`, and native **`anthropic`**, **`gemini`**, **`bedrock`** (Converse API); Bedrock needs `pip install boto3` |
| **Tools + images** | OpenAI-format `tools` / `tool_choice` / tool results and `image_url` parts, translated to each provider's native format (streamed tool-call deltas included). Image upload in the chat UI |
| **Caching** | **Exact** response cache, plus optional **semantic** cache for single-turn prompts with vectors in SQL, **pgvector** or **Qdrant**; TTL, deterministic-only and free/charged hits |
| **SSO** | Sign in with any **OIDC** provider (Google, Microsoft Entra ID, Okta, Auth0, Keycloak) or **GitHub**: PKCE, **verified ID token** (signature, issuer, audience, expiry, nonce), allowed domains/groups, **group → team and admin mapping** synced at each login, auto-provisioning |
| **Callbacks** | **Langfuse**, **OpenTelemetry** (GenAI semantic conventions) and signed **webhooks**: one event per request, sent in the background; prompts/answers only if you opt in |
| **Router** | Model aliases, **fallbacks**, **retries** with backoff, **cooldown** of failing deployments, `fallback` or `shuffle` load balancing, cross-alias fallbacks |
| **OpenAI-compatible API** | `/v1/chat/completions` (stream and non-stream), **`/v1/embeddings`** and `/v1/models`, authenticated with **per-user API keys** (`sk-qgw-…`, stored hashed). Works with the OpenAI SDK |
| **Embeddings** | OpenAI/Azure, Gemini, Bedrock (Titan, Cohere) embedding models behind aliases, with the same quotas, $ limits, fallbacks and logs as chat; `dimensions` and base64 output supported |
| **Quota headers** | `x-quota-remaining-tokens`, `x-quota-used-day`, `x-quota-reset`… on API responses; OpenAI-style error body on 429 |
| **Guardrails** | PII masking (**email, phone, PAN, Aadhaar, card**) and blocked terms, applied before the provider sees the prompt |
| **Chat UI** | Mobile-friendly streaming chat, **server-side conversation history** (trimmed to a token budget), model picker, usage bar, banner when blocked, automatic unlock |
| **Admin** | Users (plan, team, limits, admin, disable), teams (create, limits, reset, delete), cache stats and clear, 14-day usage chart, per-model requests, tokens, cost, latency and errors |
| **Security** | PBKDF2-SHA256 passwords, signed HttpOnly SameSite cookies, **login rate limit** (5 per 15 min), first user = admin, sign-up can be disabled |
| **Ops** | Request log table, `/metrics` (Prometheus), `/healthz`, Dockerfile, docker-compose (single box or Postgres + Redis + 2 replicas), GitHub Actions CI (Postgres + pgvector, Redis) |

## Quick start

```bash
pip install -r requirements.txt
export LLM_API_KEY=sk-...                      # OpenAI by default
export SECRET_KEY=$(python -c "import secrets;print(secrets.token_hex(32))")
uvicorn app:app --reload                       # http://localhost:8000, first sign-up becomes admin
```

For more than one model, plans, fallbacks or pricing: `cp config.example.yaml config.yaml` and edit it.

### Docker

```bash
docker compose up app                          # SQLite in ./data
docker compose --profile scale up              # Postgres + Redis + 2 app replicas
```

## Choosing a backend

| `DATABASE_URL` | Install | Best for | Concurrency |
|---|---|---|---|
| `sqlite:///app.db` (default) | built in | One server, small teams | Many threads + processes on one machine (WAL + `BEGIN IMMEDIATE`) |
| `duckdb:///app.duckdb` | `pip install duckdb` | One server where you also want **fast analytics** on usage and request logs (SQL, Parquet export, BI tools) | **One process only** (DuckDB allows a single writer process); fine with one uvicorn worker |
| `postgresql://…` | `pip install "psycopg[binary]"` | Production, several app instances | Many instances (per-user `pg_advisory_xact_lock`) |
| + `REDIS_URL=redis://…` | `pip install redis` | High traffic, several instances | Quota checks become one atomic Lua call; SQL keeps the history |

DuckDB analytics example:

```python
import duckdb
con = duckdb.connect("app.duckdb", read_only=True)   # stop the app first, or copy the file
con.sql("SELECT model, SUM(total_tokens), SUM(cost_usd) FROM request_logs GROUP BY 1").show()
con.sql("COPY request_logs TO 'logs.parquet'")
```

## Configuration

Everything works from env vars alone. `config.yaml` adds plans, more than one model and pricing. See **[config.example.yaml](config.example.yaml)**.

| Env var | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `sqlite:///app.db` | See the backend table |
| `REDIS_URL` | – | Optional shared counter |
| `SECRET_KEY` | `change-me` | **Change it.** Signs session cookies |
| `CONFIG_PATH` | `config.yaml` | Optional YAML config |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | OpenAI / – / `gpt-4o-mini` | Single-model setup without YAML |
| `LLM_PROVIDER` | `openai` | `openai`, `azure` or `anthropic` |
| `AZURE_API_VERSION` | – | Setting it switches to Azure auth |
| `DAILY_TOKEN_LIMIT` / `MONTHLY_TOKEN_LIMIT` | `50000` / `0` | Default plan without YAML (`0` = unlimited) |
| `QUOTA_TZ` | `Asia/Kolkata` | When a day or month rolls over |
| `ALLOW_SIGNUP` | `true` | Set `false` for invite-only |
| `ADMIN_USERS` | – | Comma-separated usernames that become admins on sign-up |
| `METRICS_TOKEN` | – | Require `Authorization: Bearer …` on `/metrics` |
| `COOKIE_SECURE` | `0` | Set `1` behind HTTPS |
| `PUBLIC_URL` | request URL | External URL, used for SSO callbacks behind a proxy |

## Using the API

Create a key under **Account & API keys**, then:

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8000/v1", api_key="sk-qgw-...")
r = client.chat.completions.create(model="default", messages=[{"role": "user", "content": "hi"}])
```

When over quota:

```json
HTTP 429
{"error": {"message": "Daily token limit reached (50012/50000). Resets at 2026-12-15T00:00:00+05:30.",
           "type": "daily_token_limit_exceeded", "code": "daily_token_limit_exceeded",
           "scope": "daily", "used": 50012, "limit": 50000, "resets_at": "2026-12-15T00:00:00+05:30"}}
```

| Method | Path | Auth | Description |
|---|---|---|---|
| `POST` | `/v1/chat/completions` | key or session | OpenAI-compatible, `stream` + `stream_options.include_usage`, tools, images |
| `POST` | `/v1/embeddings` | key or session | OpenAI-compatible: `input` (string or list), `dimensions`, `encoding_format: base64` |
| `GET` | `/v1/models` | key or session | Chat and embedding aliases (each with `mode`) |
| `GET` | `/api/usage` | key or session | Day and month used, limits, remaining, reset time, cost |
| `POST` | `/api/chat` | session | UI chat: `{message, conversation_id?, model?}` → text stream, `X-Conversation-Id` header |
| `GET/DELETE` | `/api/conversations[/{id}]` | session | Saved chats |
| `GET` | `/admin`, `/account` | session | HTML pages |
| `GET` | `/metrics`, `/healthz` | optional token | Prometheus / health |

### Use the gateway from Python (no HTTP)

```python
from quotagw.config import load_settings
from quotagw.gateway import Gateway, QuotaExceeded

gw = Gateway(load_settings())
try:
    result = await gw.chat("alice", [{"role": "user", "content": "Hi"}], model="default")
    print(result.text, result.total_tokens, result.cost_usd)
except QuotaExceeded as e:
    print(f"{e.scope} limit hit, resets {e.resets_at}")
```

## Dollar limits

Add `daily_usd` / `monthly_usd` to a plan, set per-user $ limits on the admin page, or give a team a shared $ budget. Token and $ limits combine: a request must fit all of them.

```yaml
plans:
  free: {daily_tokens: 50000, daily_usd: 0.50, monthly_usd: 5}
pricing:                       # USD per 1M tokens
  gpt-4o-mini: {input: 0.15, output: 0.60}
```

Before each call the gateway reserves `prompt × input price + max_tokens × output price` and shrinks `max_tokens` so the reservation fits the money left. After the call it charges the real cost from the provider's usage. **Models without a price cost $0**, so $ limits don't stop them (token limits still do). Keep the price table complete if dollars are your main control.

## Embeddings

```yaml
model_list:
  - {model_name: embed, mode: embedding, provider: openai, model: text-embedding-3-small, api_key: os.environ/OPENAI_API_KEY}
```

```python
client.embeddings.create(model="embed", input=["first text", "second text"])
```

Embedding calls use the same quotas, $ limits, guardrails (PII masking), fallbacks, cooldowns, logs and callbacks as chat. Gemini doesn't report embedding token usage, so those calls are charged the gateway's own estimate.

## Observability callbacks

```yaml
callbacks:
  - {type: langfuse, host: https://cloud.langfuse.com, public_key: os.environ/LANGFUSE_PUBLIC_KEY, secret_key: os.environ/LANGFUSE_SECRET_KEY}
  - {type: otel, endpoint: http://localhost:4318/v1/traces}
  - {type: webhook, url: https://example.com/llm-events, secret: os.environ/WEBHOOK_SECRET}
```

| Sink | What is sent |
|---|---|
| Langfuse | A trace + generation per request (user, team, model, deployment, tokens, cost, status) via the ingestion API |
| OpenTelemetry | One span per request with `gen_ai.*` attributes (operation, system, models, token usage, finish reason) plus `quotagw.*` (user, team, cost, status, cached). Uses your global OTel setup if no `endpoint` is given |
| Webhook | The event as JSON, signed with `X-Quotagw-Signature: sha256=<HMAC>` when `secret` is set |

Events cover `ok`, `error`, `cancelled`, `blocked` and `cache_hit`. Prompts and answers are left out unless a sink sets `include_content: true`. Sinks run in the background, so a slow or failing sink never affects requests.

## Tools and images

Send OpenAI-format requests to any model alias; quotagw translates them for each provider.

| | OpenAI / Azure | Anthropic | Gemini | Bedrock |
|---|---|---|---|---|
| `tools`, `tool_choice` | pass-through | `tools` + `tool_choice` (`required`→`any`) | `functionDeclarations` + `functionCallingConfig` (schema cleaned) | `toolConfig` |
| Streamed tool-call deltas | ✓ | ✓ (`input_json_delta`) | ✓ (whole call per chunk) | ✓ (`toolUse` deltas) |
| Tool results (`role: tool`) | pass-through | `tool_result` blocks | `functionResponse` | `toolResult` |
| Images (`image_url`) | pass-through | base64 or URL source | `inlineData` (URLs downloaded) | image bytes (URLs downloaded) |
| `parallel_tool_calls: false` | pass-through | `disable_parallel_tool_use` | – | – |
| JSON mode (`response_format`) | pass-through | – | `responseMimeType` / `responseSchema` | – |

Images reserve about 800 tokens each before the call; the provider's real count is charged afterwards.

## Teams (shared budgets)

Create teams in **Admin → Teams**, give each a daily and/or monthly limit, and assign users. Every request must fit **both** the user's own limit and the team's remaining budget, so one heavy user can't drain the team without hitting the team cap. Team usage is stored under `team:<name>` and reset like a user's. The 429 says which limit was hit (`team_daily`, `team_monthly`). SSO providers can place new users in a team automatically (`default_team`).

## Response caching

```yaml
cache:
  enabled: true
  ttl: 3600
  only_deterministic: false   # true: only temperature=0 requests
  charge: false               # cache hits are free (logged as cache_hit)
  semantic:
    threshold: 0.95
    embedding_model: {provider: openai, model: text-embedding-3-small, api_key: os.environ/OPENAI_API_KEY}
```

- **Exact**: key = model + messages (after guardrails) + params + `max_tokens`. Works for text and tool-call answers.
- **Semantic**: only for requests with a single user message and no tools or images, so an answer is never reused across different conversation histories. Vector stores:

  | `vector_store` | Where vectors live | Scale |
  |---|---|---|
  | `{type: sql}` (default) | Next to the cached answer; brute-force cosine over the 500 newest per model | Thousands of entries |
  | `{type: pgvector}` | `cache_vectors` table in the same Postgres (`CREATE EXTENSION vector`) | Large; add an HNSW index for millions |
  | `{type: qdrant, url, api_key, collection}` | Qdrant over REST (collection created automatically) | Large |
- `/v1` responses served from cache carry `x-cache: HIT`.

## SSO

```yaml
general_settings:
  public_url: https://chat.acme.com     # callback = {public_url}/auth/sso/<name>/callback
sso:
  google:
    issuer: https://accounts.google.com
    client_id: os.environ/GOOGLE_CLIENT_ID
    client_secret: os.environ/GOOGLE_CLIENT_SECRET
    allowed_domains: [acme.com]
    default_team: acme
  github: {type: github, client_id: ..., client_secret: ...}
```

The login page shows a "Continue with …" button per provider. The flow is authorization code + PKCE, with a signed 10-minute state tied to a cookie nonce. For OIDC providers the **ID token is verified** against the provider's published keys (JWKS, refetched once on key rotation): signature, issuer, audience, expiry and nonce. The userinfo subject must match it. Users are created on first login (`auto_create: false` to require admins to create them) with their email as username. SSO accounts have no password, so password login is refused for them.

**Groups**: `group_teams` maps identity-provider groups to teams (created on demand), `admin_groups` grants admin, and `allowed_groups` restricts who may sign in. The team is re-synced at every login, so moving someone in your IdP moves their budget too. Groups come from the `groups` claim (`groups_claim` to change it; Entra ID sends group object IDs, Okta/Keycloak can send names). For GitHub they are `<org>` and `<org>/<team-slug>`.

## How a request flows

```
request ─► auth (cookie or API key) ─► guardrails (PII mask / blocked terms)
        ─► count prompt tokens ─► max_tokens = min(requested, model cap, remaining - prompt)
        ─► cache lookup (exact, then semantic) ─ hit → answer, no provider call
        ─► reserve(prompt + max_tokens) against user AND team limits   (SQL transaction or Redis Lua: atomic)
              └─ over a day or month limit → 429 with scope + resets_at
        ─► router: deployment 1 → retry → deployment 2 → fallback alias …  (cooldown on failure)
        ─► stream tokens to the client
        ─► settle: swap the reservation for real usage, add $ cost, write request log
              (runs even if the client disconnects mid-stream)
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q tests        # 74 tests: backends, token + $ quotas, teams, 5 providers, embeddings, cache + vector stores,
                       # SSO (forged-token cases), callbacks, Redis-shared state, web/API
TEST_POSTGRES_URL=postgresql://… TEST_REDIS_URL=redis://… pytest -q tests   # also real Postgres/Redis
```

Upstream LLMs, embeddings, Qdrant, Langfuse/webhooks and SSO identity providers (which sign real RS256 ID tokens) are mocked with `httpx.MockTransport`, and Bedrock with a fake boto3 client, so no API keys are needed. CI runs the suite against real Postgres 16 with pgvector, and Redis 7.

---

## Comparison with LiteLLM

[LiteLLM](https://github.com/BerriAI/litellm) is a full AI gateway (SDK + proxy, 100+ providers, Postgres + Redis, admin UI). `quotagw` reproduces the parts most chatbot builders need, adds token-based end-user quotas, and stays small enough to read in an afternoon.

| Feature | LiteLLM (proxy) | quotagw |
|---|---|---|
| Providers | 100+ native (Bedrock, Vertex, Gemini, Cohere…) | OpenAI-compatible (covers most), Azure, Anthropic, Gemini, Bedrock native |
| OpenAI-compatible endpoint | ✓ | ✓ `/v1/chat/completions`, `/v1/models` |
| Virtual / API keys | ✓ rich (expiry, model allowlists, metadata) | ✓ per-user, hashed, revocable |
| End-user sign-in + chat UI | ✗ (you build the app) | ✓ built in |
| Limit unit | Mainly **$ budgets** + TPM/RPM | **Tokens and $**, per day and per month |
| Budget reset | ✓ `budget_duration` | ✓ local-timezone day and month |
| Plans / tiers | ✓ budget tiers | ✓ plans + per-user overrides |
| Limits apply to | Key, user, team, org, tag, model | User + team (shared budget) |
| Pre-call reservation (no overshoot under concurrency) | Tracks spend after the call | ✓ tokens and $ reserved, then reconciled |
| Auto-shrink `max_tokens` to remaining tokens / $ | ✗ | ✓ |
| $ cost tracking | ✓ built-in price map | ✓ your price table |
| Fallbacks / retries / cooldowns | ✓ | ✓ |
| Load balancing | ✓ many strategies (latency, usage, cost) | ✓ fallback order or shuffle |
| Caching | ✓ exact + semantic (Redis, Qdrant…) | ✓ exact + semantic (SQL, pgvector, Qdrant) |
| Guardrails | ✓ many integrations | ✓ PII masking (India-focused) + blocked terms |
| Observability | ✓ Langfuse, OTel, Datadog, Prometheus and many more | ✓ Langfuse, OpenTelemetry, signed webhooks, Prometheus `/metrics`, request log table |
| Admin UI | ✓ full | ✓ users, limits, usage, models |
| Teams | ✓ teams, orgs, team members | ✓ teams with shared budgets |
| SSO | ✓ (beyond a few users: Enterprise) | ✓ any OIDC (verified ID tokens) + GitHub, group → team/admin mapping |
| RBAC / orgs / SCIM | ✓ | ✗ (admin and user roles only) |
| Tool calling | ✓ | ✓ translated for Anthropic, Gemini, Bedrock |
| Image input | ✓ | ✓ translated for Anthropic, Gemini, Bedrock |
| Embeddings endpoint | ✓ | ✓ `/v1/embeddings` with quota |
| Image generation / audio / Responses API | ✓ | ✗ |
| Storage | Postgres (+ Redis) | SQLite, DuckDB or Postgres (+ Redis) |
| Smallest deployment | Proxy + Postgres | One Python process + a SQLite file |
| Code size | Very large | About 3,500 lines |

**Choose LiteLLM** for 100+ providers, orgs/RBAC/SCIM, many observability integrations, or a $-budget-first setup.
**Choose quotagw** for an end-user chatbot or internal tool that needs "N tokens per user per day/month" with minimal infrastructure and code you can fully audit.

---

## Limitations

| Limitation | Detail / workaround |
|---|---|
| Chat + embeddings only | No image generation, audio, rerank or Responses API endpoints |
| $ limits need prices | Models missing from `pricing` cost $0, so only token limits apply to them |
| Image input only | Images in; no image/audio output. Non-OpenAI providers get images as base64 (URLs are downloaded, max 10 MB) |
| Tool translation covers functions | Built-in provider tools (web search, code execution) and Anthropic prompt-caching hints aren't mapped |
| Gemini tool-call streaming | Gemini sends each function call whole, so arguments arrive in one delta |
| Semantic cache with `sql` vectors | Brute-force over the newest 500 entries per model; use pgvector or Qdrant for large caches |
| No SAML / SCIM | OIDC and GitHub only. For SAML-only identity providers, put an OIDC bridge in front (Keycloak, Entra ID, Okta and Auth0 all speak both). Users are created at login, not pushed by SCIM |
| Admins aren't demoted by SSO | `admin_groups` grants admin at login but never removes it (avoids locking everyone out); demote on the admin page |
| Entra ID group overage | Users in more than about 200 groups get a link instead of a `groups` claim; map app roles or fewer groups |
| DuckDB is single-process | Use one uvicorn worker, or Postgres for more |
| Pre-count is an estimate without `tiktoken` | Final billing always uses the provider's real usage when sent |
| Small overshoot possible | Only if a provider ignores `max_tokens` or sends no usage; the user is then blocked for the rest of the day |
| Charged to the start day | A request at 23:59 counts for that day |
| Mid-stream failover isn't possible | Retries and fallbacks only happen before the first token |
| Login limiter and cooldowns without Redis | Kept per process; set `REDIS_URL` to share them across instances |
| Basic account management | No email verification, password reset UI, OAuth/SSO or 2FA |
| Tokens ≠ money across models | Use pricing + month cost for $ visibility; limits are in tokens |
| Postgres / real Redis | Tested in CI (Postgres 16, Redis 7); locally the suite uses SQLite, DuckDB and fakeredis |
| Prices are yours to maintain | No built-in price map |

## Roadmap

- [ ] SAML 2.0 login (needs `xmlsec` system libraries)
- [ ] SCIM user provisioning
- [ ] Rerank and Responses API endpoints
- [ ] Per-key limits and model allowlists on API keys

## Project layout

```
app.py                  uvicorn entry point
quotagw/
  config.py             config.yaml + env (os.environ/NAME secrets)
  store/sql.py          SQLite / DuckDB / Postgres store (users, teams, keys, usage, logs, cache, chats)
  quota.py              daily+monthly user and team quotas, plans, SQL or Redis-Lua counter
  providers/            openai.py (+Azure), anthropic.py, gemini.py, bedrock.py (chat + embeddings), router.py
  gateway.py            guardrails → cache → reserve (tokens + $) → route → settle → cost → log → callbacks
  cache.py              exact + semantic response cache (SQL / pgvector / Qdrant vectors)
  callbacks.py          Langfuse, OpenTelemetry, webhook
  sso.py                OIDC (verified ID tokens) + GitHub login, PKCE, group mapping
  guardrails.py         PII masking, blocked terms
  tokens.py, pricing.py tiktoken-or-estimate (text, images, tools), $ cost
  auth.py               passwords, sessions, API keys, login limiter
  web.py, templates.py  FastAPI routes + HTML
tests/                  pytest suite + mock OpenAI server
config.example.yaml, Dockerfile, docker-compose.yml, .github/workflows/ci.yml
```

## License

MIT, see [LICENSE](LICENSE).
