"""Daily + monthly token quotas with plans and per-user overrides.

Enforcement counter:
- default:  the SQL store (SQLite / DuckDB / Postgres)
- REDIS_URL: Redis + Lua (atomic, fast, shared by many app instances); SQL still
            keeps the history for reports and is used to re-seed Redis on startup.
"""
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

STALE_SECS = 600  # reservations from crashed requests expire after 10 min


class QuotaExceeded(Exception):
    def __init__(self, scope: str, used: int, limit: int, resets_at: str):
        self.scope, self.used, self.limit, self.resets_at = scope, used, limit, resets_at
        super().__init__(f"{scope.capitalize()} token limit reached ({used}/{limit}). Resets at {resets_at}.")


@dataclass
class Reservation:
    id: str
    username: str
    day: str
    month: str
    tokens: int


_RESERVE_LUA = """
local now, stale = tonumber(ARGV[3]), tonumber(ARGV[4])
local tok, dlim, mlim = tonumber(ARGV[2]), tonumber(ARGV[5]), tonumber(ARGV[6])
local h = redis.call('HGETALL', KEYS[3]); local res = 0
for i = 1, #h, 2 do
  local t, ts = string.match(h[i+1], '(%d+)|([%d%.]+)')
  if tonumber(ts) < now - stale then redis.call('HDEL', KEYS[3], h[i]) else res = res + tonumber(t) end
end
local ud = tonumber(redis.call('GET', KEYS[1]) or '0'); local um = tonumber(redis.call('GET', KEYS[2]) or '0')
if dlim > 0 and ud + res + tok > dlim then return {0, ud + res} end
if mlim > 0 and um + res + tok > mlim then return {-1, um + res} end
redis.call('HSET', KEYS[3], ARGV[1], tok .. '|' .. now); redis.call('EXPIRE', KEYS[3], 86400)
return {1, 0}
"""
_COMMIT_LUA = """
redis.call('HDEL', KEYS[3], ARGV[1])
redis.call('INCRBY', KEYS[1], ARGV[2]); redis.call('EXPIRE', KEYS[1], 172800)
redis.call('INCRBY', KEYS[2], ARGV[2]); redis.call('EXPIRE', KEYS[2], 3024000)
return 1
"""
_USAGE_LUA = """
local now, stale = tonumber(ARGV[1]), tonumber(ARGV[2])
local h = redis.call('HGETALL', KEYS[3]); local res = 0
for i = 1, #h, 2 do
  local t, ts = string.match(h[i+1], '(%d+)|([%d%.]+)')
  if tonumber(ts) >= now - stale then res = res + tonumber(t) end
end
return {tonumber(redis.call('GET', KEYS[1]) or '0'), tonumber(redis.call('GET', KEYS[2]) or '0'), res}
"""


class RedisCounter:
    def __init__(self, url_or_client):
        if isinstance(url_or_client, str):
            import redis
            self.r = redis.Redis.from_url(url_or_client)
        else:
            self.r = url_or_client
        self._reserve = self.r.register_script(_RESERVE_LUA)
        self._commit = self.r.register_script(_COMMIT_LUA)
        self._usage = self.r.register_script(_USAGE_LUA)

    @staticmethod
    def keys(user, day, month):
        return [f"qgw:d:{user}:{day}", f"qgw:m:{user}:{month}", f"qgw:r:{user}"]


class Quota:
    def __init__(self, store, plans: dict, default_plan: str = "free", tz: str = "Asia/Kolkata", redis=None):
        self.store, self.plans, self.default_plan = store, plans, default_plan
        self.tz = ZoneInfo(tz)
        self.redis = RedisCounter(redis) if redis else None
        if self.redis:
            self.seed_redis()

    # ---------------- time ----------------
    def now(self):
        return datetime.now(self.tz)

    def today(self) -> str:
        return self.now().date().isoformat()

    def month(self) -> str:
        return self.today()[:7]

    def resets_at(self, scope="daily") -> str:
        n = self.now().replace(hour=0, minute=0, second=0, microsecond=0)
        if scope == "monthly":
            n = (n.replace(day=1) + timedelta(days=32)).replace(day=1)
        else:
            n = n + timedelta(days=1)
        return n.isoformat()

    # ---------------- limits ----------------
    def limits(self, user: dict | None) -> tuple[int, int]:
        user = user or {}
        plan = self.plans.get(user.get("plan") or self.default_plan) or self.plans.get(self.default_plan, {})
        daily = user.get("daily_limit") if user.get("daily_limit") is not None else plan.get("daily_tokens", 0)
        monthly = user.get("monthly_limit") if user.get("monthly_limit") is not None else plan.get("monthly_tokens", 0)
        return int(daily or 0), int(monthly or 0)

    # ---------------- reads ----------------
    def usage(self, username: str, user: dict | None = None) -> dict:
        user = user if user is not None else self.store.get_user(username)
        day, month = self.today(), self.month()
        if self.redis:
            used_d, used_m, reserved = (int(x) for x in self.redis._usage(
                keys=RedisCounter.keys(username, day, month), args=[time.time(), STALE_SECS]))
        else:
            used_d, used_m, reserved = self.store.usage_counts(username, day, month, STALE_SECS)
        dlim, mlim = self.limits(user)
        rem = []
        if dlim:
            rem.append(dlim - used_d - reserved)
        if mlim:
            rem.append(mlim - used_m - reserved)
        remaining = max(0, min(rem)) if rem else None  # None = unlimited
        blocking = None
        if dlim and used_d + reserved >= dlim:
            blocking = "daily"
        elif mlim and used_m + reserved >= mlim:
            blocking = "monthly"
        return {"day": day, "month": month, "plan": (user or {}).get("plan") or self.default_plan,
                "used": used_d, "used_month": used_m, "reserved": reserved,
                "limit": dlim, "limit_month": mlim, "remaining": remaining,
                "resets_at": self.resets_at(blocking or "daily"), "blocked_by": blocking,
                "cost_month_usd": round(self.store.month_cost(username, month), 6)}

    # ---------------- writes ----------------
    def reserve(self, username: str, user: dict | None, tokens: int) -> Reservation:
        day, month = self.today(), self.month()
        dlim, mlim = self.limits(user)
        if self.redis:
            import uuid
            rid = uuid.uuid4().hex
            ok, used = self.redis._reserve(keys=RedisCounter.keys(username, day, month),
                                           args=[rid, int(tokens), time.time(), STALE_SECS, dlim, mlim])
            if int(ok) != 1:
                scope = "daily" if int(ok) == 0 else "monthly"
                raise QuotaExceeded(scope, int(used), dlim if scope == "daily" else mlim, self.resets_at(scope))
        else:
            r = self.store.reserve(username, day, month, int(tokens), dlim, mlim, STALE_SECS)
            if not r["ok"]:
                raise QuotaExceeded(r["scope"], r["used"], r["limit"], self.resets_at(r["scope"]))
            rid = r["id"]
        return Reservation(rid, username, day, month, int(tokens))

    def commit(self, res: Reservation, prompt: int, completion: int, total: int, cost: float = 0.0):
        if self.redis:
            self.redis._commit(keys=RedisCounter.keys(res.username, res.day, res.month), args=[res.id, int(total)])
            self.store.add_usage(res.username, res.day, prompt, completion, total, cost)
        else:
            self.store.add_usage(res.username, res.day, prompt, completion, total, cost, rid=res.id)

    def release(self, res: Reservation):
        if self.redis:
            self.redis.r.hdel(f"qgw:r:{res.username}", res.id)
        else:
            self.store.release(res.id)

    def reset_today(self, username: str):
        """Admin action: forgive today's usage."""
        day, month = self.today(), self.month()
        if self.redis:
            kd, km, kr = RedisCounter.keys(username, day, month)
            used = int(self.redis.r.get(kd) or 0)
            self.redis.r.delete(kd, kr)
            self.redis.r.decrby(km, used)
        self.store.reset_usage(username, day)

    def seed_redis(self):
        """After a Redis restart, rebuild today's/this month's counters from SQL (SET NX: never overwrites)."""
        day, month = self.today(), self.month()
        for u, (used, _, _) in self.store.user_usage_on(day).items():
            self.redis.r.set(f"qgw:d:{u}:{day}", used, nx=True, ex=172800)
        for u, (used, _) in self.store.user_usage_month(month).items():
            self.redis.r.set(f"qgw:m:{u}:{month}", used, nx=True, ex=3024000)
