"""Config: config.yaml (optional) + environment variables.

Any string value written as `os.environ/NAME` is read from the environment
(same convention as LiteLLM), so secrets never live in the YAML file.
"""
import os
from dataclasses import dataclass, field
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


def _resolve(v: Any) -> Any:
    if isinstance(v, str) and v.startswith("os.environ/"):
        return os.getenv(v.split("/", 1)[1], "")
    if isinstance(v, dict):
        return {k: _resolve(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_resolve(x) for x in v]
    return v


@dataclass
class Settings:
    database_url: str = "sqlite:///app.db"
    redis_url: str | None = None
    secret_key: str = "change-me"
    timezone: str = "Asia/Kolkata"
    default_plan: str = "free"
    plans: dict = field(default_factory=dict)
    model_list: list = field(default_factory=list)
    router: dict = field(default_factory=dict)
    pricing: dict = field(default_factory=dict)
    guardrails: dict = field(default_factory=dict)
    history: dict = field(default_factory=dict)
    allow_signup: bool = True
    admin_users: list = field(default_factory=list)
    metrics_token: str | None = None
    cache: dict = field(default_factory=dict)
    sso: dict = field(default_factory=dict)
    public_url: str | None = None
    callbacks: list = field(default_factory=list)


def load_settings(path: str | None = None) -> Settings:
    path = path or os.getenv("CONFIG_PATH", "config.yaml")
    raw: dict = {}
    if os.path.exists(path):
        if yaml is None:
            raise RuntimeError("pip install pyyaml to use config.yaml")
        with open(path) as f:
            raw = _resolve(yaml.safe_load(f) or {})

    gs = raw.get("general_settings", {})
    quota = raw.get("quota", {})
    s = Settings(
        database_url=os.getenv("DATABASE_URL") or gs.get("database_url") or f"sqlite:///{os.getenv('DB_PATH', 'app.db')}",
        redis_url=os.getenv("REDIS_URL") or gs.get("redis_url"),
        secret_key=os.getenv("SECRET_KEY") or gs.get("secret_key") or "change-me",
        timezone=os.getenv("QUOTA_TZ") or quota.get("timezone", "Asia/Kolkata"),
        default_plan=quota.get("default_plan", "free"),
        plans=raw.get("plans") or {},
        model_list=raw.get("model_list") or [],
        router=raw.get("router") or {},
        pricing=raw.get("pricing") or {},
        guardrails=raw.get("guardrails") or {},
        history=raw.get("history") or {},
        allow_signup=str(os.getenv("ALLOW_SIGNUP", gs.get("allow_signup", True))).lower() not in ("0", "false", "no"),
        admin_users=[u for u in (os.getenv("ADMIN_USERS") or ",".join(gs.get("admin_users", []))).split(",") if u],
        metrics_token=os.getenv("METRICS_TOKEN") or gs.get("metrics_token"),
        cache=raw.get("cache") or {},
        sso=raw.get("sso") or {},
        public_url=os.getenv("PUBLIC_URL") or gs.get("public_url"),
        callbacks=raw.get("callbacks") or [],
    )
    # ---- env-only fallbacks (v0.1 compatible) ----
    if not s.plans:
        s.plans = {"free": {"daily_tokens": int(os.getenv("DAILY_TOKEN_LIMIT", "50000")),
                            "monthly_tokens": int(os.getenv("MONTHLY_TOKEN_LIMIT", "0"))}}
        s.default_plan = "free"
    if not s.model_list:
        s.model_list = [{
            "model_name": os.getenv("LLM_MODEL_ALIAS", "default"),
            "provider": "azure" if os.getenv("AZURE_API_VERSION") else os.getenv("LLM_PROVIDER", "openai"),
            "model": os.getenv("LLM_MODEL", "gpt-4o-mini"),
            "api_base": os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"),
            "api_key": os.getenv("LLM_API_KEY", ""),
            "api_version": os.getenv("AZURE_API_VERSION"),
            "max_output_tokens": int(os.getenv("LLM_MAX_OUTPUT", "1024")),
        }]
    return s
