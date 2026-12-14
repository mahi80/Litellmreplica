"""Token AND $ quotas (daily + monthly) for users and teams, with plans and per-user overrides.

A request must fit every limit that applies: the user's token and $ limits and, if the user is
in a team, the team's shared token and $ limits. Limits of 0/None mean unlimited.

Enforcement counter:
- default:   the SQL store (SQLite / DuckDB / Postgres)
- REDIS_URL: Redis + Lua (atomic, fast, shared by many app instances); SQL still keeps the
             history for reports and re-seeds Redis on startup. $ are kept as integer micro-dollars.
"""
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .store.sql import TEAM_PREFIX

STALE_SECS = 600   # reservations from crashed requests expire after 10 min
MICRO = 1_000_000  # $ -> micro-dollars in Redis

LABELS = {"daily": "Daily token", "monthly": "Monthly token", "daily_usd": "Daily $", "monthly_usd": "Monthly $"}


class QuotaExceeded(Exception):
    def __init__(self, scope: str, used, limit, resets_at: str):
        self.scope, self.used, self.limit, self.resets_at = scope, used, limit, resets_at
        team = scope.startswith("team_")
        base = scope[5:] if team else scope
        label = ("Team " + LABELS.get(base, base).lower()) if team else LABELS.get(base, base)
        if base.endswith("usd"):
            amount = f"${used:.4f} of ${limit:.2f}"
        else:
            amount = f"{int(used)}/{int(limit)}"
        super().__init__(f"{label} limit reached ({amount}). Resets at {resets_at}.")


@dataclass
class Reservation:
    id: str
    username: str
    day: str
    month: str
    tokens: int
    team: str | None = None
    cost: float = 0.0


# Per principal: KEYS d, m, r, cd, cm ; ARGV: rid, tokens, now, stale, ucost, then per principal tdl, tml, udl, uml
_RESERVE_LUA = """
local rid, tok, now, stale, ucost = ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local n = #KEYS / 5
for p = 0, n - 1 do
  local kd, km, kr, kcd, kcm = KEYS[p*5+1], KEYS[p*5+2], KEYS[p*5+3], KEYS[p*5+4], KEYS[p*5+5]
  local h = redis.call('HGETALL', kr); local res, resc = 0, 0
  for i = 1, #h, 2 do
    local t, ts, c = string.match(h[i+1], '(%d+)|([%d%.]+)|(%d+)')
    if tonumber(ts) < now - stale then redis.call('HDEL', kr, h[i]) else res = res + tonumber(t); resc = resc + tonumber(c) end
  end
  local used = {tonumber(redis.call('GET', kd) or '0') + res, tonumber(redis.call('GET', km) or '0') + res,
                tonumber(redis.call('GET', kcd) or '0') + resc, tonumber(redis.call('GET', kcm) or '0') + resc}
  local need = {tok, tok, ucost, ucost}
  for j = 1, 4 do
    local lim = tonumber(ARGV[5 + p*4 + j])
    if lim > 0 and used[j] + need[j] > lim then return {p*4 + j, used[j]} end
  end
end
for p = 0, n - 1 do
  redis.call('HSET', KEYS[p*5+3], rid, tok .. '|' .. now .. '|' .. ucost); redis.call('EXPIRE', KEYS[p*5+3], 86400)
end
return {0, 0}
"""
_COMMIT_LUA = """
for p = 0, #KEYS / 5 - 1 do
  redis.call('HDEL', KEYS[p*5+3], ARGV[1])
  redis.call('INCRBY', KEYS[p*5+1], ARGV[2]); redis.call('EXPIRE', KEYS[p*5+1], 172800)
  redis.call('INCRBY', KEYS[p*5+2], ARGV[2]); redis.call('EXPIRE', KEYS[p*5+2], 3024000)
  redis.call('INCRBY', KEYS[p*5+4], ARGV[3]); redis.call('EXPIRE', KEYS[p*5+4], 172800)
  redis.call('INCRBY', KEYS[p*5+5], ARGV[3]); redis.call('EXPIRE', KEYS[p*5+5], 3024000)
end
return 1
"""
_USAGE_LUA = """
local now, stale = tonumber(ARGV[1]), tonumber(ARGV[2])
local h = redis.call('HGETALL', KEYS[3]); local res, resc = 0, 0
for i = 1, #h, 2 do
  local t, ts, c = string.match(h[i+1], '(%d+)|([%d%.]+)|(%d+)')
  if tonumber(ts) >= now - stale then res = res + tonumber(t); resc = resc + tonumber(c) end
end
return {tonumber(redis.call('GET', KEYS[1]) or '0'), tonumber(redis.call('GET', KEYS[2]) or '0'), res,
        tonumber(redis.call('GET', KEYS[4]) or '0'), tonumber(redis.call('GET', KEYS[5]) or '0'), resc}
"""
_SCOPES = ["daily", "monthly", "daily_usd", "monthly_usd"]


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
        return [f"qgw:d:{principal}:{day}", f"qgw:m:{principal}:{month}", f"qgw:r:{principal}",
                f"qgw:cd:{principal}:{day}", f"qgw:cm:{principal}:{month}"]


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
        if "monthly" in scope:
            n = (n.replace(day=1) + timedelta(days=32)).replace(day=1)
        else:
            n = n + timedelta(days=1)
        return n.isoformat()

    # ---------------- limits ----------------
    def user_limits(self, user: dict | None) -> dict:
        user = user or {}
        plan = self.plans.get(user.get("plan") or self.default_plan) or self.plans.get(self.default_plan, {})

        def pick(override, plan_key):
            v = user.get(override)
            return v if v is not None else plan.get(plan_key, 0)
        return {"tokens_day": int(pick("daily_limit", "daily_tokens") or 0),
                "tokens_month": int(pick("monthly_limit", "monthly_tokens") or 0),
                "usd_day": float(pick("daily_usd", "daily_usd") or 0),
                "usd_month": float(pick("monthly_usd", "monthly_usd") or 0)}

    def limits(self, user):  # v0.2/0.3 compatibility: (daily tokens, monthly tokens)
        lim = self.user_limits(user)
        return lim["tokens_day"], lim["tokens_month"]

    @staticmethod
    def team_limits(team: dict) -> dict:
        return {"tokens_day": int(team.get("daily_limit") or 0), "tokens_month": int(team.get("monthly_limit") or 0),
                "usd_day": float(team.get("daily_usd") or 0), "usd_month": float(team.get("monthly_usd") or 0)}

    def team_of(self, user: dict | None) -> dict | None:
        return self.store.get_team((user or {}).get("team"))

    def checks(self, username, user):
        out = [("", username, self.user_limits(user))]
        team = self.team_of(user)
        if team:
            out.append(("team_", TEAM_PREFIX + team["name"], self.team_limits(team)))
        return out, team

    # ---------------- reads ----------------
    def _counts(self, principal, day, month) -> dict:
        if self.redis:
            d, m, r, cd, cm, rc = (int(x) for x in self.redis._usage(
                keys=RedisCounter.keys(principal, day, month), args=[time.time(), STALE_SECS]))
            return {"used": d, "used_month": m, "reserved": r, "cost": cd / MICRO, "cost_month": cm / MICRO,
                    "reserved_cost": rc / MICRO}
        return self.store.usage_counts(principal, day, month, STALE_SECS)

    def usage(self, username: str, user: dict | None = None) -> dict:
        """Usage + limits + what's left. remaining = tokens left (None = no token cap);
        remaining_usd = $ left (None = no $ cap); blocked_by = first exhausted scope."""
        user = user if user is not None else self.store.get_user(username)
        day, month = self.today(), self.month()
        checks, team = self.checks(username, user)
        rem_tok, rem_usd, blocked = [], [], None
        per = {}
        for prefix, principal, lim in checks:
            c = self._counts(principal, day, month)
            per[prefix] = (c, lim)
            for scope, used, limit, bucket in (
                    ("daily", c["used"] + c["reserved"], lim["tokens_day"], rem_tok),
                    ("monthly", c["used_month"] + c["reserved"], lim["tokens_month"], rem_tok),
                    ("daily_usd", c["cost"] + c["reserved_cost"], lim["usd_day"], rem_usd),
                    ("monthly_usd", c["cost_month"] + c["reserved_cost"], lim["usd_month"], rem_usd)):
                if limit:
                    bucket.append(limit - used)
                    if blocked is None and used >= limit:
                        blocked = prefix + scope
        c, lim = per[""]
        out = {"day": day, "month": month, "plan": (user or {}).get("plan") or self.default_plan,
               "used": c["used"], "used_month": c["used_month"], "reserved": c["reserved"],
               "limit": lim["tokens_day"], "limit_month": lim["tokens_month"],
               "cost_today_usd": round(c["cost"], 6), "cost_month_usd": round(c["cost_month"], 6),
               "reserved_usd": round(c["reserved_cost"], 6),
               "limit_usd": lim["usd_day"], "limit_month_usd": lim["usd_month"]}
        if team:
            tc, tl = per["team_"]
            out["team"] = {"name": team["name"], "used": tc["used"], "used_month": tc["used_month"],
                           "reserved": tc["reserved"], "limit": tl["tokens_day"], "limit_month": tl["tokens_month"],
                           "cost_today_usd": round(tc["cost"], 6), "cost_month_usd": round(tc["cost_month"], 6),
                           "reserved_usd": round(tc["reserved_cost"], 6),
                           "limit_usd": tl["usd_day"], "limit_month_usd": tl["usd_month"]}
        out.update({"remaining": max(0, min(rem_tok)) if rem_tok else None,
                    "remaining_usd": round(max(0.0, min(rem_usd)), 6) if rem_usd else None,
                    "blocked_by": blocked, "resets_at": self.resets_at(blocked or "daily")})
        return out

    def exceeded(self, usage: dict, need_tokens: int, need_usd: float) -> QuotaExceeded | None:
        """Which limit would `need_*` break, given a usage() dict? (pre-check before reserving)"""
        rows = [("", usage)] + ([("team_", usage["team"])] if usage.get("team") else [])
        for prefix, u in rows:
            for scope, used, limit, need in (
                    ("daily", u["used"] + u["reserved"], u["limit"], need_tokens),
                    ("monthly", u["used_month"] + u["reserved"], u["limit_month"], need_tokens),
                    ("daily_usd", u["cost_today_usd"] + u["reserved_usd"], u["limit_usd"], need_usd),
                    ("monthly_usd", u["cost_month_usd"] + u["reserved_usd"], u["limit_month_usd"], need_usd)):
                if limit and used + need > limit:
                    s = prefix + scope
                    return QuotaExceeded(s, used, limit, self.resets_at(s))
        return None

    # ---------------- writes ----------------
    def reserve(self, username: str, user: dict | None, tokens: int, cost: float = 0.0) -> Reservation:
        day, month = self.today(), self.month()
        checks, team = self.checks(username, user)
        tname = team["name"] if team else None
        if self.redis:
            rid = uuid.uuid4().hex
            keys, args = [], [rid, int(tokens), time.time(), STALE_SECS, int(round(cost * MICRO))]
            for _, principal, lim in checks:
                keys += RedisCounter.keys(principal, day, month)
                args += [lim["tokens_day"], lim["tokens_month"], int(lim["usd_day"] * MICRO), int(lim["usd_month"] * MICRO)]
            code, used = (int(x) for x in self.redis._reserve(keys=keys, args=args))
            if code:
                p, j = divmod(code - 1, 4)
                prefix, _, lim = checks[p]
                base = _SCOPES[j]
                limit = lim[{"daily": "tokens_day", "monthly": "tokens_month", "daily_usd": "usd_day",
                             "monthly_usd": "usd_month"}[base]]
                used_v = used / MICRO if base.endswith("usd") else used
                raise QuotaExceeded(prefix + base, used_v, limit, self.resets_at(prefix + base))
        else:
            r = self.store.reserve(username, day, month, int(tokens), float(cost), STALE_SECS, checks, tname)
            if not r["ok"]:
                raise QuotaExceeded(r["scope"], r["used"], r["limit"], self.resets_at(r["scope"]))
            rid = r["id"]
        return Reservation(rid, username, day, month, int(tokens), tname, float(cost))

    def _keys(self, res: Reservation):
        keys = RedisCounter.keys(res.username, res.day, res.month)
        if res.team:
            keys += RedisCounter.keys(TEAM_PREFIX + res.team, res.day, res.month)
        return keys

    def commit(self, res: Reservation, prompt: int, completion: int, total: int, cost: float = 0.0):
        if self.redis:
            self.redis._commit(keys=self._keys(res), args=[res.id, int(total), int(round(cost * MICRO))])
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
            kd, km, kr, kcd, kcm = RedisCounter.keys(principal, day, month)
            used, cost = int(self.redis.r.get(kd) or 0), int(self.redis.r.get(kcd) or 0)
            self.redis.r.delete(kd, kr, kcd)
            self.redis.r.decrby(km, used)
            self.redis.r.decrby(kcm, cost)
        self.store.reset_usage(principal, day)

    def seed_redis(self):
        """After a Redis restart, rebuild today's/this month's counters from SQL (SET NX: never overwrites)."""
        day, month = self.today(), self.month()
        for u, (used, _, cost) in self.store.user_usage_on(day).items():
            self.redis.r.set(f"qgw:d:{u}:{day}", used, nx=True, ex=172800)
            self.redis.r.set(f"qgw:cd:{u}:{day}", int(round(cost * MICRO)), nx=True, ex=172800)
        for u, (used, cost) in self.store.user_usage_month(month).items():
            self.redis.r.set(f"qgw:m:{u}:{month}", used, nx=True, ex=3024000)
            self.redis.r.set(f"qgw:cm:{u}:{month}", int(round(cost * MICRO)), nx=True, ex=3024000)
