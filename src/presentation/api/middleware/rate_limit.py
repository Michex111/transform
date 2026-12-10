"""Rate limiting middleware for FastAPI.

Uses a Redis-backed sliding-window rate limiter when Redis is available,
and falls back to an in-memory sliding window otherwise.
"""

import hashlib
import logging
import time
from typing import Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from src.infrastructure.adapters.security.rate_limiter import RedisRateLimiter
from src.application.services.mcp.upload_capability import UPLOAD_PATH as _MCP_UPLOAD_PATH
from src.infrastructure.config.settings import get_settings
from src.infrastructure.logging.audit import log_rate_limited
from src.infrastructure.redis.client import create_redis_client

logger = logging.getLogger(__name__)

# Auth endpoints get the stricter bucket. `verify-email` and
# `resend-verification` belong here because both are unauthenticated and act on
# a secret (a token) or trigger a send to a third party's inbox: leaving them on
# the looser per-IP default would make the resend endpoint a cheap mail-bomb and
# leave the token endpoint open to high-rate guessing.
#
# The profile-overhaul additions:
# * `me/password` re-verifies a password, so it is a credential-guessing target
#   like `/token` — and it is authenticated, so the default key would otherwise
#   be the (much looser) per-token bucket.
# * `me/phone` / `me/phone/resend` cost real money per message. At the
#   authenticated limit (600/min) a single account could burn an SMS budget in
#   seconds, and the strict 10/min cap is the control that makes that
#   impossible.
# * `me/phone/verify` is a 6-digit guess target: ~20 bits of entropy, which the
#   per-code attempt ceiling also throttles, but the request rate must be capped
#   too or an attacker can rotate through many numbers.
#
# The recovery-flow additions:
# * `forgot-password` is unauthenticated *and* sends mail to a third party, so
#   on the loose per-IP default it is a cheap mail-bomb: one client can aim
#   unlimited reset messages at any address. The strict bucket is the only thing
#   making that expensive.
# * `reset-password` is unauthenticated and acts on a secret (the token), so it
#   is a guessing surface exactly like `/verify-email`. A high request rate here
#   is a high-rate attempt to brute-force a 256-bit token; the cap does not make
#   that feasible, but it does keep the attempt rate bounded and auditable.
#
# Matching is an exact-path set lookup (see `_resolve_limit`), so these are the
# literal request paths — a trailing slash or a sub-path is not covered and must
# be added explicitly.
#: Empty on purpose after the identity split. Every credential-guessing path
#: (`/api/users/token`, `/register`, `/verify-email`, `/forgot-password`,
#: `/me/password`, phone verification, …) is now served by
#: `transform-identity`, which applies its own strict bucket. Keeping them here
#: would describe routes this service no longer owns. Add a path only if a
#: credential endpoint is ever reintroduced locally.
_AUTH_PATHS: set[str] = set()

#: MCP OAuth endpoints that carry no bearer token and therefore used to fall to
#: the anonymous per-IP bucket.
#:
#: Hosted MCP clients (Claude.ai, ChatGPT, Gemini) call from a small pool of
#: shared egress addresses, so one IP-keyed bucket throttled unrelated users
#: together — and a 429 on a token refresh disconnects the client outright. They
#: get their own, higher bucket keyed by (client_id, IP). ``client_id`` is read
#: from the QUERY string only: consuming a form body in middleware would break
#: the endpoint that is about to read it.
_MCP_OAUTH_PATHS = {
    "/mcp/token",
    "/mcp/register",
    "/mcp/revoke",
    "/mcp/authorize",
}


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

    - Authenticated requests are keyed per API key (when ``X-API-Key`` is
      present) so per-key limits are enforced cluster-wide.
    - Everything else is keyed per client IP.
    - Auth endpoints (login/register/refresh) get a stricter limit to slow
      brute-force attempts.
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

        # The attachment upload endpoint is keyed by the CAPABILITY, not the
        # client IP. Hosted code sandboxes (Claude, ChatGPT and similar) share a
        # small pool of egress addresses, so an IP-keyed bucket would throttle
        # unrelated users together — and a 429 in the middle of a legitimate
        # upload is indistinguishable from a broken link. The capability is the
        # right unit: one link, one uploader. Without a capability (a probe, or
        # the page itself) the fallback still gets its OWN bucket rather than
        # the anonymous per-IP one, so a burst of link-less requests cannot
        # consume the budget of ordinary anonymous API traffic.
        if request.url.path == _MCP_UPLOAD_PATH:
            capability = request.headers.get("x-transform-upload") or ""
            if capability:
                digest = hashlib.sha256(capability.encode("utf-8")).hexdigest()[:32]
                return f"mcp-upload:{digest}", self._settings.MCP_UPLOAD_RATE_LIMIT
            return f"ip:{client_ip}:mcp-upload", self._settings.MCP_UPLOAD_RATE_LIMIT

        # Credential-guessing endpoints are always keyed by client IP at the
        # strict auth limit, even when the caller sends an X-API-Key or bearer
        # header. Otherwise an attacker could send a throwaway header to obtain
        # the (much higher) API-key/token bucket and brute-force unlimited
        # passwords. The SPA's own /users/token and /users/refresh calls send
        # neither header, so legitimate traffic is unaffected.
        if request.url.path in _AUTH_PATHS:
            return f"ip:{client_ip}:auth", self._settings.RATE_LIMIT_AUTH

        # MCP OAuth endpoints: own bucket, keyed by (client_id, IP). Ahead of the
        # API-key/bearer branches because these requests are unauthenticated by
        # design, and ahead of the generic IP bucket so a shared hosted-client
        # egress address cannot throttle unrelated users' token refreshes.
        if request.url.path in _MCP_OAUTH_PATHS:
            client_id = (request.query_params.get("client_id") or "")[:128]
            digest = hashlib.sha256(f"{client_id}|{client_ip}".encode("utf-8")).hexdigest()
            return f"mcp-oauth:{digest}", self._settings.MCP_OAUTH_RATE_LIMIT

        # Per-API-key limits take priority over everything else.
        api_key = request.headers.get("x-api-key")
        if api_key:
            key = "apikey:" + hashlib.sha256(api_key.encode("utf-8")).hexdigest()
            return key, self._settings.RATE_LIMIT_API_KEY_DEFAULT

        # Authenticated users are keyed by their access token (stable for the
        # token lifetime) and get a much higher limit than anonymous IPs, so
        # legitimate SPA usage is not throttled by the shared-IP free limit.
        authorization = request.headers.get("authorization")
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:]
            key = "user:" + hashlib.sha256(token.encode("utf-8")).hexdigest()
            return key, self._settings.RATE_LIMIT_AUTHENTICATED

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
