"""Per-user daily token quota (SQLite). Resets automatically at local midnight.

Flow per request:
    rid = quota.reserve(user, estimated_tokens)   # blocks if over limit
    ... call LLM ...
    quota.commit(rid, actual_tokens)              # or quota.release(rid) on error
Reservations stop parallel requests from overshooting the limit.
"""
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

STALE_RESERVATION_SECS = 600  # crashed requests stop holding tokens after 10 min


class QuotaExceeded(Exception):
    def __init__(self, used: int, limit: int, resets_at: str):
        self.used, self.limit, self.resets_at = used, limit, resets_at
        super().__init__(f"Daily token limit reached ({used}/{limit}). Resets at {resets_at}.")


class TokenQuota:
    def __init__(self, db_path: str = "app.db", default_limit: int = 50_000, tz: str = "Asia/Kolkata"):
        self.db_path, self.default_limit, self.tz = db_path, default_limit, ZoneInfo(tz)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS token_usage(
                user_id TEXT, day TEXT, used INTEGER DEFAULT 0, requests INTEGER DEFAULT 0,
                PRIMARY KEY(user_id, day));
            CREATE TABLE IF NOT EXISTS reservations(
                id TEXT PRIMARY KEY, user_id TEXT, day TEXT, tokens INTEGER, created REAL);
            CREATE TABLE IF NOT EXISTS user_limits(user_id TEXT PRIMARY KEY, daily_limit INTEGER);
            """)

    # ---------- helpers ----------
    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def today(self) -> str:
        return datetime.now(self.tz).date().isoformat()

    def resets_at(self) -> str:
        now = datetime.now(self.tz)
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return nxt.isoformat()

    def limit_for(self, c, user_id: str) -> int:
        row = c.execute("SELECT daily_limit FROM user_limits WHERE user_id=?", (user_id,)).fetchone()
        return row[0] if row else self.default_limit

    def set_limit(self, user_id: str, daily_limit: int):
        with self._conn() as c:
            c.execute("INSERT INTO user_limits VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET daily_limit=excluded.daily_limit",
                      (user_id, daily_limit))

    def _state(self, c, user_id: str, day: str):
        used = (c.execute("SELECT used FROM token_usage WHERE user_id=? AND day=?", (user_id, day)).fetchone() or [0])[0]
        reserved = c.execute("SELECT COALESCE(SUM(tokens),0) FROM reservations WHERE user_id=? AND day=? AND created>?",
                             (user_id, day, time.time() - STALE_RESERVATION_SECS)).fetchone()[0]
        return used, reserved

    # ---------- public API ----------
    def usage(self, user_id: str) -> dict:
        with self._conn() as c:
            day = self.today()
            used, reserved = self._state(c, user_id, day)
            limit = self.limit_for(c, user_id)
        return {"day": day, "used": used, "reserved": reserved, "limit": limit,
                "remaining": max(0, limit - used - reserved), "resets_at": self.resets_at()}

    def reserve(self, user_id: str, tokens: int) -> str:
        """Atomically hold `tokens`. Raises QuotaExceeded if it would cross the limit."""
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                day = self.today()
                c.execute("DELETE FROM reservations WHERE created<?", (time.time() - STALE_RESERVATION_SECS,))
                used, reserved = self._state(c, user_id, day)
                limit = self.limit_for(c, user_id)
                if used + reserved + tokens > limit:
                    raise QuotaExceeded(used, limit, self.resets_at())
                rid = uuid.uuid4().hex
                c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)", (rid, user_id, day, tokens, time.time()))
                c.execute("COMMIT")
                return rid
            except Exception:
                c.execute("ROLLBACK")
                raise

    def commit(self, rid: str, actual_tokens: int):
        """Swap the reservation for the real token count (charged to the day it started)."""
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT user_id, day FROM reservations WHERE id=?", (rid,)).fetchone()
            if row:
                c.execute("DELETE FROM reservations WHERE id=?", (rid,))
                c.execute("""INSERT INTO token_usage(user_id, day, used, requests) VALUES(?,?,?,1)
                             ON CONFLICT(user_id, day) DO UPDATE SET used=used+excluded.used, requests=requests+1""",
                          (row[0], row[1], int(actual_tokens)))
            c.execute("COMMIT")

    def release(self, rid: str):
        with self._conn() as c:
            c.execute("DELETE FROM reservations WHERE id=?", (rid,))
