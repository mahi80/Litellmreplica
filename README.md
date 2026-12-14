# LiteLLM Replica: a lightweight per-user token quota gateway

A small, dependency-light alternative to the LiteLLM proxy for one specific job:

> **Users sign in → every LLM call is metered → once a user hits their daily token cap they are blocked → access comes back automatically the next day.**

It doesn't need LiteLLM, Postgres, Redis or Docker. It's about 400 lines of Python: FastAPI, httpx and SQLite.

---

## Features

| Area | What you get |
|---|---|
| **Auth** | Sign-up and login with PBKDF2-SHA256 password hashing and a signed, HttpOnly session cookie (7 days) |
| **Daily token quota** | Per-user cap, keyed by `(user, local date)`. Resets at midnight with no cron job |
| **Per-user limits** | Default limit from env; override per user with `quota.set_limit("alice", 200_000)` |
| **Race-safe** | Tokens are *reserved* before the call (SQLite `BEGIN IMMEDIATE`), so parallel tabs/requests can't overshoot |
| **Smart capping** | `max_tokens` is shrunk to what the user has left today; the request is refused if fewer than 32 tokens remain |
| **Accurate billing** | Charges the provider's real `usage.total_tokens` (streaming uses `stream_options.include_usage`) and falls back to an estimate |
| **Disconnect-safe** | If the user closes the tab mid-stream, tokens already generated are still charged |
| **Crash-safe** | Orphaned reservations expire after 10 min |
| **Streaming chat UI** | Mobile-friendly page with a live usage bar (green, amber, red), a "limit reached, unlocks at 12:00 AM" banner and automatic unlock |
| **Providers** | Any OpenAI-compatible `/chat/completions`: OpenAI, Azure OpenAI, Groq, Together, OpenRouter, vLLM, Ollama, LM Studio |

## How it works

```
Browser ──login──► FastAPI (session cookie)
   │
   └─POST /api/chat──► QuotaLLM.stream()
                         1. estimate prompt tokens
                         2. out = min(max_tokens, remaining - prompt)
                         3. quota.reserve(user, prompt+out)   ──► 429 if over cap
                         4. stream from provider (httpx, SSE)
                         5. quota.commit(rid, real_total_tokens)
```

**Reset logic:** usage rows are stored as `(user_id, '2026-12-14')`. A new day means a new row, so the counter starts at zero. The UI checks `/api/usage` every 60s and re-enables the input after midnight.

## Quick start

```bash
pip install -r requirements.txt

export LLM_BASE_URL=https://api.openai.com/v1
export LLM_API_KEY=sk-...
export LLM_MODEL=gpt-4o-mini
export DAILY_TOKEN_LIMIT=50000
export SECRET_KEY=$(python -c "import secrets;print(secrets.token_hex(32))")

uvicorn app:app --reload   # open http://localhost:8000
```

### Configuration

| Env var | Default | Notes |
|---|---|---|
| `LLM_BASE_URL` | `https://api.openai.com/v1` | Any OpenAI-compatible base URL |
| `LLM_API_KEY` | – | Provider key (stays server-side) |
| `LLM_MODEL` | `gpt-4o-mini` | Model / deployment name |
| `LLM_MAX_OUTPUT` | `1024` | Max output tokens per reply |
| `AZURE_API_VERSION` | – | Set this to switch to Azure auth (`api-key` header) |
| `DAILY_TOKEN_LIMIT` | `50000` | Default per-user daily cap |
| `QUOTA_TZ` | `Asia/Kolkata` | Timezone that defines "a day" |
| `SECRET_KEY` | `change-me` | **Must** change in production |
| `DB_PATH` | `app.db` | SQLite file |

**Provider examples**

```bash
# Azure OpenAI
LLM_BASE_URL=https://<resource>.openai.azure.com/openai/deployments/<deployment>
AZURE_API_VERSION=2024-10-21
# Ollama
LLM_BASE_URL=http://localhost:11434/v1  LLM_MODEL=llama3.1
# Groq
LLM_BASE_URL=https://api.groq.com/openai/v1
```

## API

| Method | Path | Description |
|---|---|---|
| `POST` | `/signup` | form: `username`, `password` |
| `POST` | `/login` | form: `username`, `password` |
| `GET` | `/logout` | Clears session |
| `GET` | `/api/usage` | `{used, reserved, limit, remaining, resets_at}` |
| `POST` | `/api/chat` | JSON `{messages:[...]}` streams text/plain. **429** when the quota is exhausted: `{error:"quota_exceeded", used, limit, resets_at}` |

### Use the adapter without the UI

```python
from quota import TokenQuota, QuotaExceeded
from adapter import QuotaLLM

quota = TokenQuota("app.db", default_limit=20_000)
llm = QuotaLLM(quota, base_url="https://api.openai.com/v1", api_key="sk-...", model="gpt-4o-mini")

try:
    text, usage = await llm.chat("alice", [{"role": "user", "content": "Hi"}])
except QuotaExceeded as e:
    print(f"Blocked until {e.resets_at}")
```

## Tests

```bash
pip install pytest
PYTHONPATH=. pytest -q tests          # quota logic: reserve, block, release, daily reset, per-user limit
uvicorn tests.mock_llm:app --port 9001  # fake OpenAI-compatible server for manual end-to-end runs
```

---

## Comparison with LiteLLM

[LiteLLM](https://github.com/BerriAI/litellm) is a full AI gateway: an SDK plus a proxy for 100+ providers, with virtual keys, budgets, rate limits, spend tracking, fallbacks, guardrails and an admin UI, backed by Postgres and Redis. This project does **one slice** of that and keeps it small enough to read in one sitting.

| Feature | LiteLLM (proxy) | This project |
|---|---|---|
| Providers | 100+ native (Bedrock, Vertex, Anthropic, Azure…) | OpenAI-compatible endpoints only |
| End-user sign-in + chat UI | ✗ (it issues API keys; you build the app) | ✓ built in |
| Limit unit | Mainly **$ budgets** + TPM/RPM rate limits | **Tokens per day**, which is easier to explain to end users |
| Budget reset | ✓ `budget_duration` (daily, monthly…) | ✓ daily, local-timezone midnight |
| Per-user / per-key limits | ✓ keys, users, teams, orgs, tags, models | ✓ per user only |
| Pre-call reservation (no overshoot under concurrency) | Tracks spend after the call | ✓ reserve, then reconcile |
| Auto-shrink `max_tokens` to remaining | ✗ | ✓ |
| Cost ($) tracking / model price map | ✓ | ✗ (tokens only) |
| Virtual API keys for apps | ✓ | ✗ (cookie sessions) |
| Teams / orgs / RBAC / SSO | ✓ (some features Enterprise-only) | ✗ |
| Fallbacks, retries, load balancing | ✓ | ✗ |
| Caching (incl. semantic) | ✓ | ✗ |
| Guardrails / PII masking | ✓ | ✗ |
| Observability (Langfuse, OTel, Prometheus) | ✓ | ✗ (add your own logging) |
| Admin UI | ✓ | ✗ (only the user chat UI) |
| Embeddings, images, audio | ✓ | ✗ (chat only) |
| Multi-instance scaling | ✓ Postgres + Redis | ✗ single process (SQLite) |
| Infra needed | Proxy + Postgres (+ Redis) | One Python process |
| Codebase size | Very large | About 400 LOC |

**Choose LiteLLM** when you need many providers, $ cost control across teams, fallbacks, or enterprise governance.
**Choose this** when you're building an end-user chatbot that needs "X tokens per user per day" with no extra infrastructure, or you want code you can fully audit and change.

---

## Limitations

- **Single instance only.** SQLite plus an in-process lock. Running several workers or replicas needs a Redis or Postgres backend (see roadmap).
- **Estimated pre-check.** The prompt is estimated at about 4 chars per token before the call. The final charge uses the provider's real count, but a reservation can be slightly off. Use `tiktoken` for exactness.
- **Small overshoot possible.** If a provider ignores `max_tokens` or omits `usage`, the final count can go a little past the cap. That day ends as soon as the cap is crossed.
- **Charged to the start day.** A request that starts at 23:59 is billed to that day.
- **History costs tokens.** The full chat history (last 20 messages) is resent every turn, so long chats drain the quota faster. Summarise or trim history if needed.
- **Basic auth.** No email verification, password reset, rate limiting on login, CSRF tokens, OAuth or SSO. Put it behind HTTPS and add these before going public.
- **No admin panel.** Limits are changed in code or SQL.
- **Chat completions only.** No tools/function-calling passthrough in the UI, no embeddings, images or audio.
- **Tokens, not money.** Different models cost different amounts; a token cap doesn't map 1:1 to spend.
- **Chat history isn't stored server-side.** It lives in the browser tab.

## Roadmap

- [ ] Redis backend (`INCRBY` + key TTL to midnight) for multi-instance deployments
- [ ] `tiktoken` / provider tokenizers for exact pre-counts
- [ ] Admin page: users, limits, usage history chart
- [ ] Plans/tiers (free, pro) and monthly quotas alongside daily ones
- [ ] $ cost tracking per model
- [ ] Provider fallbacks and retries
- [ ] OAuth / SSO login, API keys for programmatic access
- [ ] Server-side conversation storage

## Project layout

```
quota.py         TokenQuota: SQLite ledger, reserve/commit/release, daily reset
adapter.py       QuotaLLM: OpenAI-compatible client (chat + streaming) wrapped in the quota
app.py           FastAPI app: auth, /api/chat, /api/usage, chat UI
tests/           pytest suite + mock OpenAI-compatible server
```

## License

MIT, see [LICENSE](LICENSE).
