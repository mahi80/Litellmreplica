"""Daily + monthly token quotas with plans, per-user overrides and team (shared) budgets.

A request must fit BOTH the user's limits and, if the user is in a team, the team's shared limits.

Enforcement counter:
- default:   the SQL store (SQLite / DuckDB / Postgres)
- REDIS_URL: Redis + Lua (atomic, fast, shared by many app instances); SQL still keeps
             the history for reports and re-seeds Redis on startup.
"""
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .store.sql import TEAM_PREFIX

STALE_SECS = 600  # reservations from crashed requests expire after 10 min


class QuotaExceeded(Exception):
    def __init__(self, scope: str, used: int, limit: int, resets_at: str):
        self.scope, self.used, self.limit, self.resets_at = scope, used, limit, resets_at
        label = {"daily": "Daily", "monthly": "Monthly", "team_daily": "Team daily",
                 "team_monthly": "Team monthly"}.get(scope, scope)
        super().__init__(f"{label} token limit reached ({used}/{limit}). Resets at {resets_at}.")


@dataclass
class Reservation:
    id: str
    username: str
    day: str
    month: str
    tokens: int
    team: str | None = None


# KEYS: per principal (day key, month key, reservations hash); ARGV: rid, tokens, now, stale, then (dlim, mlim) per principal
_RESERVE_LUA = """
local rid, tok, now, stale = ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])
local n = #KEYS / 3
for p = 0, n - 1 do
  local kd, km, kr = KEYS[p*3+1], KEYS[p*3+2], KEYS[p*3+3]
  local dlim, mlim = tonumber(ARGV[5+p*2]), tonumber(ARGV[6+p*2])
  local h = redis.call('HGETALL', kr); local res = 0
  for i = 1, #h, 2 do
    local t, ts = string.match(h[i+1], '(%d+)|([%d%.]+)')
    if tonumber(ts) < now - stale then redis.call('HDEL', kr, h[i]) else res = res + tonumber(t) end
  end
  local ud = tonumber(redis.call('GET', kd) or '0'); local um = tonumber(redis.call('GET', km) or '0')
  if dlim > 0 and ud + res + tok > dlim then return {p*2+1, ud + res} end
  if mlim > 0 and um + res + tok > mlim then return {p*2+2, um + res} end
end
for p = 0, n - 1 do
  redis.call('HSET', KEYS[p*3+3], rid, tok .. '|' .. now); redis.call('EXPIRE', KEYS[p*3+3], 86400)
end
return {0, 0}
"""
_COMMIT_LUA = """
for p = 0, #KEYS / 3 - 1 do
  redis.call('HDEL', KEYS[p*3+3], ARGV[1])
  redis.call('INCRBY', KEYS[p*3+1], ARGV[2]); redis.call('EXPIRE', KEYS[p*3+1], 172800)
  redis.call('INCRBY', KEYS[p*3+2], ARGV[2]); redis.call('EXPIRE', KEYS[p*3+2], 3024000)
end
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
_SCOPES = {1: "daily", 2: "monthly", 3: "team_daily", 4: "team_monthly"}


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
    def keys(principal, day, month):
        return [f"qgw:d:{principal}:{day}", f"qgw:m:{principal}:{month}", f"qgw:r:{principal}"]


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
        if scope.endswith("monthly"):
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

    def team_of(self, user: dict | None) -> dict | None:
        return self.store.get_team((user or {}).get("team"))

    # ---------------- reads ----------------
    def _counts(self, principal, day, month):
        if self.redis:
            return tuple(int(x) for x in self.redis._usage(keys=RedisCounter.keys(principal, day, month),
                                                           args=[time.time(), STALE_SECS]))
        return self.store.usage_counts(principal, day, month, STALE_SECS)

    def usage(self, username: str, user: dict | None = None) -> dict:
        user = user if user is not None else self.store.get_user(username)
        day, month = self.today(), self.month()
        used_d, used_m, reserved = self._counts(username, day, month)
        dlim, mlim = self.limits(user)
        rem, blocking = [], None
        if dlim:
            rem.append(dlim - used_d - reserved)
            if used_d + reserved >= dlim:
                blocking = "daily"
        if mlim:
            rem.append(mlim - used_m - reserved)
            if not blocking and used_m + reserved >= mlim:
                blocking = "monthly"
        out = {"day": day, "month": month, "plan": (user or {}).get("plan") or self.default_plan,
               "used": used_d, "used_month": used_m, "reserved": reserved, "limit": dlim, "limit_month": mlim}
        team = self.team_of(user)
        if team:
            td, tm, tr = self._counts(TEAM_PREFIX + team["name"], day, month)
            tdl, tml = int(team["daily_limit"] or 0), int(team["monthly_limit"] or 0)
            if tdl:
                rem.append(tdl - td - tr)
                if not blocking and td + tr >= tdl:
                    blocking = "team_daily"
            if tml:
                rem.append(tml - tm - tr)
                if not blocking and tm + tr >= tml:
                    blocking = "team_monthly"
            out["team"] = {"name": team["name"], "used": td, "used_month": tm, "reserved": tr,
                           "limit": tdl, "limit_month": tml}
        out.update({"remaining": max(0, min(rem)) if rem else None, "blocked_by": blocking,
                    "resets_at": self.resets_at(blocking or "daily"),
                    "cost_month_usd": round(self.store.month_cost(username, month), 6)})
        return out

    # ---------------- writes ----------------
    def reserve(self, username: str, user: dict | None, tokens: int) -> Reservation:
        day, month = self.today(), self.month()
        dlim, mlim = self.limits(user)
        team = self.team_of(user)
        tname = team["name"] if team else None
        tdl, tml = (int(team["daily_limit"] or 0), int(team["monthly_limit"] or 0)) if team else (0, 0)
        if self.redis:
            rid = uuid.uuid4().hex
            keys, args = RedisCounter.keys(username, day, month), [rid, int(tokens), time.time(), STALE_SECS, dlim, mlim]
            if team:
                keys += RedisCounter.keys(TEAM_PREFIX + tname, day, month)
                args += [tdl, tml]
            code, used = (int(x) for x in self.redis._reserve(keys=keys, args=args))
            if code:
                scope = _SCOPES[code]
                limit = {"daily": dlim, "monthly": mlim, "team_daily": tdl, "team_monthly": tml}[scope]
                raise QuotaExceeded(scope, used, limit, self.resets_at(scope))
        else:
            r = self.store.reserve(username, day, month, int(tokens), dlim, mlim, STALE_SECS, tname, tdl, tml)
            if not r["ok"]:
                raise QuotaExceeded(r["scope"], r["used"], r["limit"], self.resets_at(r["scope"]))
            rid = r["id"]
        return Reservation(rid, username, day, month, int(tokens), tname)

    def _keys(self, res: Reservation):
        keys = RedisCounter.keys(res.username, res.day, res.month)
        if res.team:
            keys += RedisCounter.keys(TEAM_PREFIX + res.team, res.day, res.month)
        return keys

    def commit(self, res: Reservation, prompt: int, completion: int, total: int, cost: float = 0.0):
        if self.redis:
            self.redis._commit(keys=self._keys(res), args=[res.id, int(total)])
            self.store.add_usage(res.username, res.day, prompt, completion, total, cost, team=res.team)
        else:
            self.store.add_usage(res.username, res.day, prompt, completion, total, cost, rid=res.id, team=res.team)

    def release(self, res: Reservation):
        if self.redis:
            self.redis.r.hdel(f"qgw:r:{res.username}", res.id)
            if res.team:
                self.redis.r.hdel(f"qgw:r:{TEAM_PREFIX}{res.team}", res.id)
        else:
            self.store.release(res.id)

    def reset_today(self, principal: str):
        """Admin action: forgive today's usage for a user, or a team as 'team:<name>'."""
        day, month = self.today(), self.month()
        if self.redis:
            kd, km, kr = RedisCounter.keys(principal, day, month)
            used = int(self.redis.r.get(kd) or 0)
            self.redis.r.delete(kd, kr)
            self.redis.r.decrby(km, used)
        self.store.reset_usage(principal, day)

    def seed_redis(self):
        """After a Redis restart, rebuild today's/this month's counters from SQL (SET NX: never overwrites)."""
        day, month = self.today(), self.month()
        for u, (used, _, _) in self.store.user_usage_on(day).items():
            self.redis.r.set(f"qgw:d:{u}:{day}", used, nx=True, ex=172800)
        for u, (used, _) in self.store.user_usage_month(month).items():
            self.redis.r.set(f"qgw:m:{u}:{month}", used, nx=True, ex=3024000)
