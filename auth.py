"""Authentication, password hashing, rate limiting, and middleware."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque
from typing import Callable

from aiohttp import web

import config

PUBLIC_EXACT_PATHS = {"/login", "/api/login", "/api/health", "/static/app.css", "/favicon.ico"}


def hash_password(password: str) -> str:
    """Hash a password with scrypt and a random 16-byte salt."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Verify a plaintext password against a stored scrypt$salt$hash string."""
    try:
        scheme, salt_hex, hash_hex = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


class LoginRateLimiter:
    """Sliding-window rate limiter for failed login attempts per client IP."""

    def __init__(self, max_attempts: int = 10, window_seconds: int = 300) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._attempts: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, ip: str, now: float) -> deque[float]:
        q = self._attempts[ip]
        cutoff = now - self.window_seconds
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def is_blocked(self, ip: str) -> tuple[bool, int]:
        now = time.monotonic()
        q = self._prune(ip, now)
        if len(q) >= self.max_attempts:
            retry_after = max(1, int(self.window_seconds - (now - q[0])))
            return True, retry_after
        return False, 0

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        q = self._prune(ip, now)
        q.append(now)

    def reset(self, ip: str) -> None:
        self._attempts.pop(ip, None)


def get_client_ip(request: web.Request) -> str:
    """Resolve client IP from X-Forwarded-For or peer transport."""
    forwarded = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.remote or "unknown"


@web.middleware
async def auth_middleware(request: web.Request, handler: Callable) -> web.StreamResponse:
    """Enforce session cookie authentication on all non-public routes."""
    path = request.path
    if path in PUBLIC_EXACT_PATHS:
        return await handler(request)

    db = request.app["db"]
    token = request.cookies.get(config.COOKIE_NAME, "")
    is_authed = bool(token and db.validate_session(token))

    if is_authed:
        request["session_token"] = token
        return await handler(request)

    if path.startswith("/api/"):
        return web.json_response(
            {"error": "Oturum gerekli. Lütfen giriş yapın.", "code": "unauthorized"},
            status=401,
        )

    raise web.HTTPFound("/login")
