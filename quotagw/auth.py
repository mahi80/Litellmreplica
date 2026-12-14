"""Passwords, sessions, API keys, login rate limiting."""
import hashlib
import hmac
import secrets
import threading
import time

from itsdangerous import BadSignature, URLSafeTimedSerializer

SESSION_AGE = 7 * 86400
KEY_PREFIX = "sk-qgw-"


def hash_password(pw: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    return salt, hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()


def verify_password(pw: str, salt: str, pw_hash: str) -> bool:
    return hmac.compare_digest(hash_password(pw, salt)[1], pw_hash)


class Sessions:
    def __init__(self, secret: str):
        self.s = URLSafeTimedSerializer(secret, salt="session")

    def dump(self, username: str) -> str:
        return self.s.dumps(username)

    def load(self, token: str | None) -> str | None:
        try:
            return self.s.loads(token or "", max_age=SESSION_AGE)
        except BadSignature:
            return None


def new_api_key() -> tuple[str, str, str]:
    """Returns (full_key shown once, sha256 hash stored, short prefix for display/revoke)."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    return key, hash_key(key), key[: len(KEY_PREFIX) + 8]


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class LoginLimiter:
    """5 failed logins per (ip, username) per 15 min. In memory, or in Redis (shared by all instances)."""

    def __init__(self, max_fails=5, window=900, redis=None):
        self.max_fails, self.window, self.r = max_fails, window, redis
        self.fails: dict[tuple, list[float]] = {}
        self.lock = threading.Lock()

    def _key(self, ip, user):
        return "qgw:login:" + hashlib.sha256(f"{ip}|{user}".encode()).hexdigest()[:32]

    def _recent(self, k):
        now = time.time()
        self.fails[k] = [t for t in self.fails.get(k, []) if t > now - self.window]
        return self.fails[k]

    def blocked(self, ip, user) -> bool:
        if self.r is not None:
            try:
                return int(self.r.get(self._key(ip, user)) or 0) >= self.max_fails
            except Exception:
                pass  # Redis down: fall back to in-memory
        with self.lock:
            return len(self._recent((ip, user))) >= self.max_fails

    def fail(self, ip, user):
        if self.r is not None:
            try:
                k = self._key(ip, user)
                if self.r.incr(k) == 1:
                    self.r.expire(k, self.window)
                return
            except Exception:
                pass
        with self.lock:
            self._recent((ip, user)).append(time.time())

    def ok(self, ip, user):
        if self.r is not None:
            try:
                self.r.delete(self._key(ip, user))
            except Exception:
                pass
        with self.lock:
            self.fails.pop((ip, user), None)
