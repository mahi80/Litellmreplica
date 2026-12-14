# LiteLLM Replica (`quotagw`)

A lightweight, LiteLLM-style LLM gateway built around one job that LiteLLM doesn't do out of the box:

> **Users sign in (password or SSO) → every LLM call is metered in tokens → users and teams are blocked when they hit their daily or monthly limit → access comes back automatically when the next day or month starts.**

It's a chat UI and an OpenAI-compatible API in one small FastAPI app. Pick the storage with one URL: **SQLite, DuckDB or Postgres**, plus optional **Redis**.

![tests](https://github.com/mahi80/Litellmreplica/actions/workflows/ci.yml/badge.svg)

---

## Features

| Area | What you get |
|---|---|
| **Quotas** | **Daily + monthly** token limits, **plans** (free/pro/…), per-user overrides, `0` = unlimited |
| **Teams** | **Shared team budgets** (daily/monthly): a request must fit the user's limit *and* the team's. Checked atomically on every backend |
| **Reset** | Counters keyed by local date and month (`QUOTA_TZ`, default Asia/Kolkata), so nothing needs to run at midnight |
| **No overshoot** | Tokens are *reserved* atomically before each call, so parallel tabs/scripts can't exceed the limit |
| **Smart capping** | `max_tokens` is shrunk to what's left; refused if fewer than 32 tokens remain |
| **Exact billing** | Charges the provider's real usage (`stream_options.include_usage` / Anthropic usage events); `tiktoken` for exact pre-counts if installed |
| **$ cost** | Per-request cost from a configurable price table; month-to-date cost per user |
| **Storage** | `sqlite:///` · `duckdb:///` · `postgresql://`, same code and the same SQL |
| **Scaling** | `REDIS_URL` switches the counter to an atomic Redis + Lua counter shared by many instances; it's rebuilt from SQL after a Redis restart |
| **Providers** | `openai` (any OpenAI-compatible API: OpenAI, Groq, Together, OpenRouter, vLLM, Ollama, LM Studio…), `azure`, and native **`anthropic`**, **`gemini`**, **`bedrock`** (Converse API); Bedrock needs `pip install boto3` |
| **Tools + images** | OpenAI-format `tools` / `tool_choice` / tool results and `image_url` parts, translated to each provider's native format (streamed tool-call deltas included). Image upload in the chat UI |
| **Caching** | **Exact** response cache, plus optional **semantic** cache (embeddings + cosine) for single-turn prompts; TTL, deterministic-only and free/charged hits |
| **SSO** | Sign in with any **OIDC** provider (Google, Microsoft Entra ID, Okta, Auth0, Keycloak) or **GitHub**: PKCE, allowed email domains, auto-provisioning, default team |
| **Router** | Model aliases, **fallbacks**, **retries** with backoff, **cooldown** of failing deployments, `fallback` or `shuffle` load balancing, cross-alias fallbacks |
| **OpenAI-compatible API** | `/v1/chat/completions` (stream and non-stream) + `/v1/models`, authenticated with **per-user API keys** (`sk-qgw-…`, stored hashed). Works with the OpenAI SDK |
| **Quota headers** | `x-quota-remaining-tokens`, `x-quota-used-day`, `x-quota-reset`… on API responses; OpenAI-style error body on 429 |
| **Guardrails** | PII masking (**email, phone, PAN, Aadhaar, card**) and blocked terms, applied before the provider sees the prompt |
| **Chat UI** | Mobile-friendly streaming chat, **server-side conversation history** (trimmed to a token budget), model picker, usage bar, banner when blocked, automatic unlock |
| **Admin** | Users (plan, team, limits, admin, disable), teams (create, limits, reset, delete), cache stats and clear, 14-day usage chart, per-model requests, tokens, cost, latency and errors |
| **Security** | PBKDF2-SHA256 passwords, signed HttpOnly SameSite cookies, **login rate limit** (5 per 15 min), first user = admin, sign-up can be disabled |
| **Ops** | Request log table, `/metrics` (Prometheus), `/healthz`, Dockerfile, docker-compose (single box or Postgres + Redis + 2 replicas), GitHub Actions CI |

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
| `POST` | `/v1/chat/completions` | key or session | OpenAI-compatible, `stream` + `stream_options.include_usage` |
| `GET` | `/v1/models` | key or session | Model aliases |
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
- **Semantic**: only for requests with a single user message and no tools or images, so an answer is never reused across different conversation histories. Candidates are the 500 newest entries for that model, compared in Python (fine for thousands of entries; use a vector DB beyond that).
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

The login page shows a "Continue with …" button per provider. The flow is authorization code + PKCE, with a signed 10-minute state tied to a cookie nonce. Users are created on first login (`auto_create: false` to require admins to create them) with their email as username. SSO accounts have no password, so password login is refused for them.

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
pytest -q tests        # 49 tests: backends, quotas, teams, 5 providers (tools, images), cache, SSO, web/API
TEST_POSTGRES_URL=postgresql://… TEST_REDIS_URL=redis://… pytest -q tests   # also real Postgres/Redis
```

Upstream LLMs, embeddings and SSO identity providers are mocked with `httpx.MockTransport`, and Bedrock with a fake boto3 client, so no API keys are needed. CI runs the suite against real Postgres 16 and Redis 7.

---

## Comparison with LiteLLM

[LiteLLM](https://github.com/BerriAI/litellm) is a full AI gateway (SDK + proxy, 100+ providers, Postgres + Redis, admin UI). `quotagw` reproduces the parts most chatbot builders need, adds token-based end-user quotas, and stays small enough to read in an afternoon.

| Feature | LiteLLM (proxy) | quotagw |
|---|---|---|
| Providers | 100+ native (Bedrock, Vertex, Gemini, Cohere…) | OpenAI-compatible (covers most), Azure, Anthropic, Gemini, Bedrock native |
| OpenAI-compatible endpoint | ✓ | ✓ `/v1/chat/completions`, `/v1/models` |
| Virtual / API keys | ✓ rich (expiry, model allowlists, metadata) | ✓ per-user, hashed, revocable |
| End-user sign-in + chat UI | ✗ (you build the app) | ✓ built in |
| Limit unit | Mainly **$ budgets** + TPM/RPM | **Tokens per day + per month** |
| Budget reset | ✓ `budget_duration` | ✓ local-timezone day and month |
| Plans / tiers | ✓ budget tiers | ✓ plans + per-user overrides |
| Limits apply to | Key, user, team, org, tag, model | User + team (shared budget) |
| Pre-call reservation (no overshoot under concurrency) | Tracks spend after the call | ✓ reserve, then reconcile |
| Auto-shrink `max_tokens` to remaining | ✗ | ✓ |
| $ cost tracking | ✓ built-in price map | ✓ your price table |
| Fallbacks / retries / cooldowns | ✓ | ✓ |
| Load balancing | ✓ many strategies (latency, usage, cost) | ✓ fallback order or shuffle |
| Caching | ✓ exact + semantic (Redis, Qdrant…) | ✓ exact + semantic (in your SQL DB) |
| Guardrails | ✓ many integrations | ✓ PII masking (India-focused) + blocked terms |
| Observability | ✓ Langfuse, OTel, Datadog, Prometheus… | ✓ request log table + Prometheus `/metrics` |
| Admin UI | ✓ full | ✓ users, limits, usage, models |
| Teams | ✓ teams, orgs, team members | ✓ teams with shared budgets |
| SSO | ✓ (beyond a few users: Enterprise) | ✓ any OIDC + GitHub, free |
| RBAC / orgs / SCIM | ✓ | ✗ (admin and user roles only) |
| Tool calling | ✓ | ✓ translated for Anthropic, Gemini, Bedrock |
| Image input | ✓ | ✓ translated for Anthropic, Gemini, Bedrock |
| Embeddings / image generation / audio endpoints | ✓ | ✗ (chat completions only) |
| Storage | Postgres (+ Redis) | SQLite, DuckDB or Postgres (+ Redis) |
| Smallest deployment | Proxy + Postgres | One Python process + a SQLite file |
| Code size | Very large | About 2,700 lines |

**Choose LiteLLM** for 100+ providers, orgs/RBAC/SCIM, many observability integrations, or a $-budget-first setup.
**Choose quotagw** for an end-user chatbot or internal tool that needs "N tokens per user per day/month" with minimal infrastructure and code you can fully audit.

---

## Limitations

| Limitation | Detail / workaround |
|---|---|
| Chat completions only | No `/v1/embeddings`, image generation, audio or Responses API endpoints |
| Image input only | Images in; no image/audio output. Non-OpenAI providers get images as base64 (URLs are downloaded, max 10 MB) |
| Tool translation covers functions | Built-in provider tools (web search, code execution) and Anthropic prompt-caching hints aren't mapped |
| Gemini tool-call streaming | Gemini sends each function call whole, so arguments arrive in one delta |
| Semantic cache scale | Brute-force cosine over the newest 500 entries per model; use a vector DB for large caches |
| SSO trusts the userinfo endpoint | The ID token signature isn't verified separately (the code+PKCE exchange is server-to-server over TLS); no SAML, no SCIM, no group-to-team mapping |
| DuckDB is single-process | Use one uvicorn worker, or Postgres for more |
| Pre-count is an estimate without `tiktoken` | Final billing always uses the provider's real usage when sent |
| Small overshoot possible | Only if a provider ignores `max_tokens` or sends no usage; the user is then blocked for the rest of the day |
| Charged to the start day | A request at 23:59 counts for that day |
| Mid-stream failover isn't possible | Retries and fallbacks only happen before the first token |
| In-memory login limiter and cooldowns | Per process; not shared across instances |
| Basic account management | No email verification, password reset UI, OAuth/SSO or 2FA |
| Tokens ≠ money across models | Use pricing + month cost for $ visibility; limits are in tokens |
| Postgres / real Redis | Tested in CI (Postgres 16, Redis 7); locally the suite uses SQLite, DuckDB and fakeredis |
| Prices are yours to maintain | No built-in price map |

## Roadmap

- [ ] $-based limits alongside token limits
- [ ] `/v1/embeddings` passthrough with quota
- [ ] SSO group → team mapping, SAML
- [ ] Redis-backed login limiter and cooldowns
- [ ] Vector-DB backend for the semantic cache
- [ ] OpenTelemetry / Langfuse callbacks

## Project layout

```
app.py                  uvicorn entry point
quotagw/
  config.py             config.yaml + env (os.environ/NAME secrets)
  store/sql.py          SQLite / DuckDB / Postgres store (users, teams, keys, usage, logs, cache, chats)
  quota.py              daily+monthly user and team quotas, plans, SQL or Redis-Lua counter
  providers/            openai.py (+Azure, embeddings), anthropic.py, gemini.py, bedrock.py, router.py
  gateway.py            guardrails → cache → reserve → route → settle → cost → log
  cache.py              exact + semantic response cache
  sso.py                OIDC + GitHub login (PKCE)
  guardrails.py         PII masking, blocked terms
  tokens.py, pricing.py tiktoken-or-estimate (text, images, tools), $ cost
  auth.py               passwords, sessions, API keys, login limiter
  web.py, templates.py  FastAPI routes + HTML
tests/                  pytest suite + mock OpenAI server
config.example.yaml, Dockerfile, docker-compose.yml, .github/workflows/ci.yml
```

## License

MIT, see [LICENSE](LICENSE).
