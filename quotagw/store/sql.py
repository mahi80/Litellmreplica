"""One SQL store, three engines: SQLite, DuckDB, Postgres.

Only portable SQL is used (ON CONFLICT upserts, `?` params rewritten to `%s` for Postgres),
so every engine runs the same queries.

Concurrency model
- SQLite:   process lock + BEGIN IMMEDIATE (safe across processes on one machine)
- DuckDB:   process lock + one shared connection (DuckDB allows ONE writer process)
- Postgres: per-thread connections + pg_advisory_xact_lock per user for reservations
            (safe across many app instances)
"""
import threading
import time
import uuid
from contextlib import contextmanager

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users(
        username TEXT PRIMARY KEY, salt TEXT, pw_hash TEXT, plan TEXT,
        daily_limit BIGINT, monthly_limit BIGINT,
        is_admin INTEGER DEFAULT 0, disabled INTEGER DEFAULT 0, created_at DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS api_keys(
        key_hash TEXT PRIMARY KEY, prefix TEXT, username TEXT, name TEXT,
        created_at DOUBLE PRECISION, revoked INTEGER DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS token_usage(
        username TEXT, day TEXT, used BIGINT DEFAULT 0, prompt_tokens BIGINT DEFAULT 0,
        completion_tokens BIGINT DEFAULT 0, requests BIGINT DEFAULT 0, cost_usd DOUBLE PRECISION DEFAULT 0,
        PRIMARY KEY(username, day))""",
    """CREATE TABLE IF NOT EXISTS reservations(
        id TEXT PRIMARY KEY, username TEXT, day TEXT, tokens BIGINT, created DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS request_logs(
        id TEXT PRIMARY KEY, username TEXT, ts DOUBLE PRECISION, day TEXT, model TEXT, deployment TEXT,
        prompt_tokens BIGINT, completion_tokens BIGINT, total_tokens BIGINT, cost_usd DOUBLE PRECISION,
        latency_ms BIGINT, status TEXT, source TEXT, error TEXT)""",
    """CREATE TABLE IF NOT EXISTS conversations(
        id TEXT PRIMARY KEY, username TEXT, title TEXT, created_at DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS messages(
        id TEXT PRIMARY KEY, conversation_id TEXT, role TEXT, content TEXT, ts DOUBLE PRECISION)""",
]
USER_FIELDS = ("username", "salt", "pw_hash", "plan", "daily_limit", "monthly_limit", "is_admin", "disabled", "created_at")


class _Ex:
    def __init__(self, cur, kind):
        self.cur, self.kind = cur, kind

    def x(self, sql, params=()):
        if self.kind == "postgres":
            sql = sql.replace("?", "%s")
        self.cur.execute(sql, tuple(params))
        return self

    def all(self):
        return self.cur.fetchall()

    def one(self):
        return self.cur.fetchone()

    def scalar(self, default=0):
        row = self.cur.fetchone()
        return default if not row or row[0] is None else row[0]


class SQLStore:
    def __init__(self, url: str):
        self.url = url
        scheme, _, rest = url.partition("://")
        scheme = scheme.split("+")[0]
        kinds = {"sqlite": "sqlite", "duckdb": "duckdb", "postgres": "postgres", "postgresql": "postgres"}
        if scheme not in kinds:
            raise ValueError(f"Unsupported DATABASE_URL scheme: {scheme}")
        self.kind = kinds[scheme]
        self._lock = threading.RLock()
        self._local = threading.local()

        if self.kind == "sqlite":
            import sqlite3
            self._sqlite = sqlite3
            path = rest[1:] if rest.startswith("/") else rest
            if path in ("", ":memory:"):
                self._sqlite_target, self._sqlite_uri = f"file:mem{uuid.uuid4().hex}?mode=memory&cache=shared", True
                self._anchor = sqlite3.connect(self._sqlite_target, uri=True)  # keeps the memory DB alive
            else:
                self._sqlite_target, self._sqlite_uri = path, False
                c = sqlite3.connect(path)
                c.execute("PRAGMA journal_mode=WAL")
                c.close()
        elif self.kind == "duckdb":
            import duckdb
            path = rest[1:] if rest.startswith("/") else rest
            self._duck = duckdb.connect(path or ":memory:")
        else:
            import psycopg  # noqa: F401  (pip install "psycopg[binary]")
            self._pg_url = url.replace("postgresql+psycopg://", "postgresql://")

        with self.tx() as t:
            for stmt in SCHEMA:
                t.x(stmt)

    # ------------------------------------------------------------------ plumbing
    def _pg_conn(self):
        import psycopg
        con = getattr(self._local, "pg", None)
        if con is None or con.closed:
            con = psycopg.connect(self._pg_url)
            self._local.pg = con
        return con

    @contextmanager
    def tx(self):
        if self.kind == "sqlite":
            with self._lock:
                con = self._sqlite.connect(self._sqlite_target, uri=self._sqlite_uri, timeout=30, isolation_level=None)
                try:
                    con.execute("BEGIN IMMEDIATE")
                    yield _Ex(con.cursor(), "sqlite")
                    con.execute("COMMIT")
                except BaseException:
                    con.execute("ROLLBACK")
                    raise
                finally:
                    con.close()
        elif self.kind == "duckdb":
            with self._lock:
                cur = self._duck.cursor()
                try:
                    cur.execute("BEGIN TRANSACTION")
                    yield _Ex(cur, "duckdb")
                    cur.execute("COMMIT")
                except BaseException:
                    cur.execute("ROLLBACK")
                    raise
                finally:
                    cur.close()
        else:
            con = self._pg_conn()
            try:
                with con.cursor() as cur:
                    yield _Ex(cur, "postgres")
                con.commit()
            except BaseException:
                con.rollback()
                raise

    # ------------------------------------------------------------------ users
    def create_user(self, username, salt, pw_hash, plan, is_admin=False):
        with self.tx() as t:
            if t.x("SELECT 1 FROM users WHERE username=?", (username,)).one():
                raise ValueError("username taken")
            t.x("INSERT INTO users(username,salt,pw_hash,plan,is_admin,disabled,created_at) VALUES(?,?,?,?,?,0,?)",
                (username, salt, pw_hash, plan, int(is_admin), time.time()))

    def count_users(self) -> int:
        with self.tx() as t:
            return int(t.x("SELECT COUNT(*) FROM users").scalar())

    def get_user(self, username):
        with self.tx() as t:
            row = t.x(f"SELECT {','.join(USER_FIELDS)} FROM users WHERE username=?", (username,)).one()
        return dict(zip(USER_FIELDS, row)) if row else None

    def list_users(self):
        with self.tx() as t:
            rows = t.x(f"SELECT {','.join(USER_FIELDS)} FROM users ORDER BY created_at").all()
        return [dict(zip(USER_FIELDS, r)) for r in rows]

    def update_user(self, username, **fields):
        allowed = {"plan", "daily_limit", "monthly_limit", "is_admin", "disabled", "salt", "pw_hash"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return
        sets = ",".join(f"{k}=?" for k in fields)
        with self.tx() as t:
            t.x(f"UPDATE users SET {sets} WHERE username=?", (*fields.values(), username))

    # ------------------------------------------------------------------ api keys
    def add_api_key(self, key_hash, prefix, username, name):
        with self.tx() as t:
            t.x("INSERT INTO api_keys VALUES(?,?,?,?,?,0)", (key_hash, prefix, username, name, time.time()))

    def get_api_key(self, key_hash):
        with self.tx() as t:
            r = t.x("SELECT prefix, username, name, revoked FROM api_keys WHERE key_hash=?", (key_hash,)).one()
        return dict(zip(("prefix", "username", "name", "revoked"), r)) if r else None

    def list_api_keys(self, username):
        with self.tx() as t:
            rows = t.x("SELECT prefix, name, created_at, revoked FROM api_keys WHERE username=? ORDER BY created_at DESC",
                       (username,)).all()
        return [dict(zip(("prefix", "name", "created_at", "revoked"), r)) for r in rows]

    def revoke_api_key(self, prefix, username):
        with self.tx() as t:
            t.x("UPDATE api_keys SET revoked=1 WHERE prefix=? AND username=?", (prefix, username))

    # ------------------------------------------------------------------ quota ledger
    def _counts(self, t, username, day, month, stale_before):
        used_d = int(t.x("SELECT used FROM token_usage WHERE username=? AND day=?", (username, day)).scalar())
        used_m = int(t.x("SELECT SUM(used) FROM token_usage WHERE username=? AND day LIKE ?",
                         (username, month + "%")).scalar())
        reserved = int(t.x("SELECT SUM(tokens) FROM reservations WHERE username=? AND created>?",
                           (username, stale_before)).scalar())
        return used_d, used_m, reserved

    def usage_counts(self, username, day, month, stale_secs):
        with self.tx() as t:
            return self._counts(t, username, day, month, time.time() - stale_secs)

    def reserve(self, username, day, month, tokens, daily_limit, monthly_limit, stale_secs) -> dict:
        """Atomic check-and-hold. Limits of 0/None mean unlimited."""
        with self.tx() as t:
            if self.kind == "postgres":
                t.x("SELECT pg_advisory_xact_lock(hashtext(?))", (username,))
            now = time.time()
            t.x("DELETE FROM reservations WHERE created<?", (now - stale_secs,))
            used_d, used_m, reserved = self._counts(t, username, day, month, now - stale_secs)
            if daily_limit and used_d + reserved + tokens > daily_limit:
                return {"ok": False, "scope": "daily", "used": used_d + reserved, "limit": daily_limit}
            if monthly_limit and used_m + reserved + tokens > monthly_limit:
                return {"ok": False, "scope": "monthly", "used": used_m + reserved, "limit": monthly_limit}
            rid = uuid.uuid4().hex
            t.x("INSERT INTO reservations VALUES(?,?,?,?,?)", (rid, username, day, tokens, now))
            return {"ok": True, "id": rid}

    def add_usage(self, username, day, prompt, completion, total, cost, rid=None):
        """Record real usage (and drop the reservation, if any) in one transaction."""
        with self.tx() as t:
            if rid:
                t.x("DELETE FROM reservations WHERE id=?", (rid,))
            t.x("""INSERT INTO token_usage(username, day, used, prompt_tokens, completion_tokens, requests, cost_usd)
                   VALUES(?,?,?,?,?,1,?)
                   ON CONFLICT(username, day) DO UPDATE SET used=token_usage.used+excluded.used,
                     prompt_tokens=token_usage.prompt_tokens+excluded.prompt_tokens,
                     completion_tokens=token_usage.completion_tokens+excluded.completion_tokens,
                     requests=token_usage.requests+1, cost_usd=token_usage.cost_usd+excluded.cost_usd""",
                (username, day, int(total), int(prompt), int(completion), float(cost)))

    def release(self, rid):
        with self.tx() as t:
            t.x("DELETE FROM reservations WHERE id=?", (rid,))

    def reset_usage(self, username, day):
        with self.tx() as t:
            t.x("DELETE FROM token_usage WHERE username=? AND day=?", (username, day))
            t.x("DELETE FROM reservations WHERE username=?", (username,))

    def month_cost(self, username, month) -> float:
        with self.tx() as t:
            return float(t.x("SELECT SUM(cost_usd) FROM token_usage WHERE username=? AND day LIKE ?",
                             (username, month + "%")).scalar(0.0))

    # ------------------------------------------------------------------ request logs & stats
    def log_request(self, **r):
        cols = ("id", "username", "ts", "day", "model", "deployment", "prompt_tokens", "completion_tokens",
                "total_tokens", "cost_usd", "latency_ms", "status", "source", "error")
        r.setdefault("id", uuid.uuid4().hex)
        r.setdefault("ts", time.time())
        with self.tx() as t:
            t.x(f"INSERT INTO request_logs({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                tuple(r.get(c) for c in cols))

    def daily_totals(self, since_day):
        with self.tx() as t:
            rows = t.x("""SELECT day, SUM(used), SUM(requests), SUM(cost_usd) FROM token_usage
                          WHERE day>=? GROUP BY day ORDER BY day""", (since_day,)).all()
        return [(d, int(u or 0), int(n or 0), float(c or 0)) for d, u, n, c in rows]

    def user_usage_on(self, day):
        with self.tx() as t:
            rows = t.x("SELECT username, used, requests, cost_usd FROM token_usage WHERE day=?", (day,)).all()
        return {u: (int(x or 0), int(n or 0), float(c or 0)) for u, x, n, c in rows}

    def user_usage_month(self, month):
        with self.tx() as t:
            rows = t.x("""SELECT username, SUM(used), SUM(cost_usd) FROM token_usage WHERE day LIKE ?
                          GROUP BY username""", (month + "%",)).all()
        return {u: (int(x or 0), float(c or 0)) for u, x, c in rows}

    def model_stats(self, since_day):
        with self.tx() as t:
            rows = t.x("""SELECT model, COUNT(*), SUM(total_tokens), SUM(cost_usd), AVG(latency_ms),
                                 SUM(CASE WHEN status='ok' THEN 0 ELSE 1 END)
                          FROM request_logs WHERE day>=? GROUP BY model ORDER BY 3 DESC""", (since_day,)).all()
        return [(m, int(n), int(tk or 0), float(c or 0), float(l or 0), int(e or 0)) for m, n, tk, c, l, e in rows]

    def metrics(self):
        with self.tx() as t:
            rows = t.x("""SELECT model, status, COUNT(*), SUM(prompt_tokens), SUM(completion_tokens), SUM(cost_usd)
                          FROM request_logs GROUP BY model, status""").all()
        return [(m, s, int(n), int(p or 0), int(c or 0), float(x or 0)) for m, s, n, p, c, x in rows]

    # ------------------------------------------------------------------ conversations
    def create_conversation(self, username, title):
        cid = uuid.uuid4().hex
        with self.tx() as t:
            t.x("INSERT INTO conversations VALUES(?,?,?,?)", (cid, username, title[:80], time.time()))
        return cid

    def get_conversation(self, cid):
        with self.tx() as t:
            r = t.x("SELECT id, username, title, created_at FROM conversations WHERE id=?", (cid,)).one()
        return dict(zip(("id", "username", "title", "created_at"), r)) if r else None

    def list_conversations(self, username, limit=50):
        with self.tx() as t:
            rows = t.x("SELECT id, title, created_at FROM conversations WHERE username=? ORDER BY created_at DESC LIMIT ?",
                       (username, limit)).all()
        return [dict(zip(("id", "title", "created_at"), r)) for r in rows]

    def add_message(self, cid, role, content):
        with self.tx() as t:
            t.x("INSERT INTO messages VALUES(?,?,?,?,?)", (uuid.uuid4().hex, cid, role, content, time.time()))

    def get_messages(self, cid):
        with self.tx() as t:
            rows = t.x("SELECT role, content FROM messages WHERE conversation_id=? ORDER BY ts", (cid,)).all()
        return [{"role": r, "content": c} for r, c in rows]

    def delete_conversation(self, cid, username):
        with self.tx() as t:
            if t.x("SELECT 1 FROM conversations WHERE id=? AND username=?", (cid, username)).one():
                t.x("DELETE FROM messages WHERE conversation_id=?", (cid,))
                t.x("DELETE FROM conversations WHERE id=?", (cid,))
