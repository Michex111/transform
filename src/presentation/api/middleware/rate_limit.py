"""Rate limiting middleware for FastAPI.

Uses a Redis-backed sliding-window rate limiter when Redis is available,
and falls back to an in-memory sliding window otherwise.
"""

import hashlib
import logging
import time
from typing import Callable

import jwt as pyjwt

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from src.infrastructure.adapters.security.rate_limiter import RedisRateLimiter
from src.infrastructure.config.settings import get_settings
from src.infrastructure.logging.audit import log_rate_limited
from src.infrastructure.redis.client import create_redis_client

logger = logging.getLogger(__name__)

#: The attachment upload endpoint. Keyed by its capability rather than the
#: client IP: hosted code sandboxes share a small pool of egress addresses, so an
#: IP bucket throttles unrelated users together, and a 429 mid-upload looks
#: exactly like a broken link.
_MCP_UPLOAD_PATH = "/api/v1/mcp/upload"


def _jwt_bucket(token: str) -> str:
    """Rate-limit key for a bearer token.

    The subject is read from the unverified payload purely to choose a bucket;
    nothing here authenticates the caller (``get_current_user`` does that
    afterwards). Using the subject rather than the raw token means a refresh
    cannot reset an account's budget, and a forged/random token that has no
    usable subject still falls back to a bounded token-hash bucket.
    """
    subject: str | None = None
    try:
        claims = pyjwt.decode(
            token,
            options={"verify_signature": False, "verify_aud": False, "verify_exp": False},
        )
        raw_subject = claims.get("sub")
        if raw_subject is not None and not isinstance(raw_subject, bool):
            subject = str(raw_subject)
    except pyjwt.PyJWTError:
        subject = None

    material = subject if subject else token
    return "user:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def _truncate_rate_limit_key(key: str) -> str:
    """Shorten a limiter key for the audit trail (``scope:prefix`` only).

    Keeps the bucket type visible (``ip:``/``user:``/``apikey:``) while
    dropping the identifying hash, so the event is useful for triage without
    storing a full client IP or token digest in the audit log.
    """
    prefix, separator, _ = key.partition(":")
    return f"{prefix}:…" if separator else key

# Every constructed middleware instance. Tests use this to reset the in-memory
# fallback state so per-IP counters do not accumulate across test cases.
_INSTANCES: list["RateLimitMiddleware"] = []

#: Hard ceiling on the number of keys the in-memory fallback tracks. The key is
#: derived from a client-supplied credential (bearer token / API key) or the
#: client IP, so without a cap an attacker can add one dictionary entry per
#: request and never revisit it — unbounded memory growth on the one code path
#: that is only ever reached when Redis is already down.
_IN_MEMORY_MAX_KEYS = 10_000

# Set once a Redis flush fails, so repeated ``reset_all`` calls become a no-op.
# ``reset_all`` is a test helper and Redis is usually absent in local/CI runs;
# without this, every test would pay the connect timeout twice (setup and
# teardown) for a Redis that is never going to answer.
_redis_flush_unavailable = False


def _flush_redis_rate_limits() -> None:
    """Best-effort flush of Redis rate-limit keys.

    Used by ``reset_all`` so tests running against a reachable local Redis
    start from a fresh budget. Falls back to a no-op when Redis is unreachable
    or the sync client is unavailable, and remembers that failure so later
    resets skip the connect attempt entirely.
    """
    global _redis_flush_unavailable
    if _redis_flush_unavailable:
        return
    try:
        from redis import Redis as SyncRedis

        settings = get_settings()
        # ``socket_timeout`` only bounds reads on an established connection; a
        # dead or firewalled host still blocks in connect until the OS gives up
        # (observed ~5s). ``socket_connect_timeout`` keeps this truly best-effort.
        redis = SyncRedis.from_url(
            settings.REDIS_URL.get_secret_value(),
            socket_timeout=3,
            socket_connect_timeout=1,
        )
        for key in redis.scan_iter(match="ratelimit:*", count=500):
            redis.delete(key)
        redis.close()
    except Exception:  # pragma: no cover - Redis may not be present in tests
        _redis_flush_unavailable = True


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    Sliding-window rate limiting middleware.

    - Authenticated API-key traffic is keyed per key id (``X-Auth-Key-Id``,
      injected by the gateway) or, before the gateway rewrite, per
      ``X-API-Key`` hash.
    - Bearer (JWT) traffic is keyed by the token subject, so refreshing a
      token does not mint a fresh rate-limit bucket.
    - Everything else is keyed per client IP.
    - When Redis is reachable limits are cluster-wide; otherwise an in-memory
      fallback keeps the service functional (per-process only).
    """

    def __init__(self, app, redis_client=None):
        super().__init__(app)
        self._redis = redis_client
        self._redis_limiter = (
            RedisRateLimiter(redis_client) if redis_client is not None else None
        )
        self._store: dict[str, list[float]] = {}  # In-memory fallback
        self._redis_unavailable = False
        self._settings = get_settings()
        _INSTANCES.append(self)

    @classmethod
    def reset_all(cls) -> None:
        """Clear all in-memory rate-limit state (used by tests).

        Also clears Redis-backed rate-limit keys so tests that run against a
        reachable local Redis start from a fresh budget (otherwise counters
        accumulate across test runs and cause spurious 429s).
        """
        for instance in _INSTANCES:
            instance._store.clear()
            instance._redis_unavailable = False
        _flush_redis_rate_limits()

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        # Only rate-limit API routes. The SPA (index.html, /assets/*) is served
        # by this app and must not consume the client's API budget.
        #
        # The MCP transport is included: it is entirely machine-facing, so
        # without a limit a single agent (or a runaway retry loop) could drive
        # unbounded conversion work. Requests there carry a Bearer token, so
        # `_resolve_limit` keys them by token hash under the authenticated
        # budget rather than the anonymous per-IP one.
        path = request.url.path
        if not (path.startswith("/api/") or path == "/mcp" or path.startswith("/mcp/")):
            return await call_next(request)

        key, limit = self._resolve_limit(request)

        allowed = await self._is_allowed(key, limit)
        if not allowed:
            # Audit event required by the security pack (docs/security/
            # access-control-policy.md, incident-response-plan.md): a 429 is
            # the abuse/DoS/misbehaving-client signal. The key is truncated so
            # the event carries the *scope* of the limiter without writing a
            # full client IP or token hash into the audit trail.
            log_rate_limited(
                scope=request.url.path,
                key=_truncate_rate_limit_key(key),
                limit=limit,
                method=request.method,
            )
            return JSONResponse(
                status_code=429,
                content={
                    "detail": "Rate limit exceeded. Please try again later.",
                    "retry_after_seconds": 60,
                },
                headers={"Retry-After": "60"},
            )

        return await call_next(request)

    def _resolve_limit(self, request: Request) -> tuple[str, int]:
        """Determine the rate-limit key and window limit for a request."""
        client_ip = request.client.host if request.client else "unknown"

        # The attachment upload endpoint is keyed by the CAPABILITY. Without one
        # (a probe, or the page itself) it still gets its OWN bucket rather than
        # the anonymous per-IP one, so a burst of link-less requests cannot
        # consume the budget of ordinary anonymous API traffic.
        if request.url.path == _MCP_UPLOAD_PATH:
            capability = request.headers.get("x-transform-upload") or ""
            if capability:
                digest = hashlib.sha256(capability.encode("utf-8")).hexdigest()[:32]
                return f"mcp-upload:{digest}", self._settings.MCP_UPLOAD_RATE_LIMIT
            return f"ip:{client_ip}:mcp-upload", self._settings.MCP_UPLOAD_RATE_LIMIT

        # Per-API-key limits take priority over everything else. The gateway
        # introspects ``X-API-Key`` and injects the key id, so keying by id
        # avoids hashing the credential and keeps the bucket stable across
        # requests. The raw header is the fallback for a pre-gateway caller.
        key_id = request.headers.get("x-auth-key-id")
        if key_id:
            return f"apikey:{key_id.strip()}", self._settings.RATE_LIMIT_API_KEY_DEFAULT

        api_key = request.headers.get("x-api-key")
        if api_key:
            key = "apikey:" + hashlib.sha256(api_key.encode("utf-8")).hexdigest()
            return key, self._settings.RATE_LIMIT_API_KEY_DEFAULT

        # Authenticated users get a much higher limit than anonymous IPs, so
        # legitimate SPA usage is not throttled by the shared-IP free limit.
        # Bucketing by the token subject (not the token itself) means a token
        # refresh cannot reset the budget; a malformed token falls back to its
        # hash so random-token floods still land in bounded buckets.
        authorization = request.headers.get("authorization")
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
            return _jwt_bucket(token), self._settings.RATE_LIMIT_AUTHENTICATED

        # Guest endpoints get the guest limit.
        if "/guest" in request.url.path:
            return f"ip:{client_ip}", self._settings.RATE_LIMIT_GUEST

        return f"ip:{client_ip}", self._settings.RATE_LIMIT_FREE

    async def _is_allowed(self, key: str, limit: int, window: int = 60) -> bool:
        """Check if request is allowed under the rate limit."""
        if self._redis_limiter is not None and not self._redis_unavailable:
            try:
                return await self._redis_limiter.is_allowed(key, limit, window)
            except Exception as e:  # Redis down — fall back to in-memory
                self._redis_unavailable = True
                # Fail-open but alert loudly: with multiple replicas the
                # per-instance in-memory counters drift, so an attacker can
                # work around the limit by hitting different instances. Signal
                # this as an ERROR (not a warning) for operator visibility.
                logger.error(
                    "Rate limiter DEGRADED to per-instance in-memory fallback "
                    "(cluster-wide limits DISABLED). Redis unreachable: %s",
                    e,
                )

        # In-memory fallback (single-process only)
        now = time.time()
        if key not in self._store:
            # A brand-new key must not be able to grow ``_store`` without bound.
            # The key space is attacker-addressable: a client can mint a fresh
            # bucket per request by sending a random bearer token or API key (or
            # by hitting a fresh ``/api/`` 404), and a key that is used once and
            # never revisited would otherwise stay in the dict forever — a slow
            # memory-exhaustion DoS in exactly the degraded mode (Redis down)
            # where the limiter is already the only control left.
            self._prune_store(now, window)
            self._store[key] = []

        # Remove expired entries for this key.
        self._store[key] = [t for t in self._store[key] if now - t < window]

        if len(self._store[key]) >= limit:
            return False

        self._store[key].append(now)
        return True

    def _prune_store(self, now: float, window: int) -> None:
        """Bound the in-memory fallback's key count.

        First drops every key whose window has fully elapsed (the common case:
        one-shot keys from earlier traffic). If the dict is still at the cap —
        an active flood of distinct keys, all still inside the window — the
        least-recently-used keys are evicted down to half the cap.

        Evicting a live key resets that key's budget, which is a deliberate
        trade-off: the alternative is unbounded memory growth, and this whole
        path exists only because Redis is already unavailable. The eviction is
        from a *bounded* working set, so the relaxation is not unbounded either.
        """
        if len(self._store) < _IN_MEMORY_MAX_KEYS:
            return

        for stale_key in [
            k for k, timestamps in self._store.items()
            if not timestamps or now - timestamps[-1] >= window
        ]:
            del self._store[stale_key]

        if len(self._store) >= _IN_MEMORY_MAX_KEYS:
            by_recency = sorted(
                self._store.items(),
                key=lambda item: item[1][-1] if item[1] else 0.0,
            )
            for stale_key, _ in by_recency[: len(by_recency) - _IN_MEMORY_MAX_KEYS // 2]:
                del self._store[stale_key]



def build_rate_limit_middleware(app) -> RateLimitMiddleware:
    """
    Create a rate-limit middleware wired to Redis when configured.

    Uses a short connect timeout so an unreachable Redis degrades to the
    in-memory fallback instead of stalling requests.
    """
    try:
        settings = get_settings()
        redis_client = create_redis_client(settings.REDIS_URL.get_secret_value())
    except Exception as e:
        logger.warning("Rate limiter started without Redis: %s", e)
        redis_client = None

    return RateLimitMiddleware(app, redis_client=redis_client)
