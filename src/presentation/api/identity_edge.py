"""Forward identity-owned paths through the API origin.

Production runs one public web service (``transform-api``). The browser must
therefore reach *both* services on the same origin: transform for
files/conversions/billing, and ``transform-identity`` for sign-in, profile, API
keys and the MCP consent surface. Previously that split was performed by an
nginx perimeter gateway. That gateway is not deployed on Render — it is a
Compose-only component — so the SPA had no working sign-in path.

This module closes the gap inside the application: an ASGI middleware that
streams a small, explicit set of identity-owned path prefixes to
``IDENTITY_ISSUER`` and leaves every other request untouched. Mounting it in the
API (rather than adding another service) means:

* the SPA keeps its existing ``VITE_API_BASE_URL`` (no rebuild, no new origin);
* CORS is evaluated once, by the API, against the SPA origin the deployment
  already allow-lists — identity's own CORS list never sees the browser;
* no DNS entry, TLS certificate or extra Render service is required.

Why a hand-written proxy instead of ``httpx``'s convenience helpers or a
third-party ASGI proxy package: the only supported verbs are ordinary JSON/form
requests and JSON responses, but the endpoints include SSE-free streaming
uploads (avatars) and large-ish bodies. A pure ASGI middleware streams both
directions without buffering, so a 10 MB avatar cannot be materialised in RAM.
It also keeps the dependency surface unchanged.

Safety properties that are deliberate:

* **Explicit prefix allow-list.** Only the paths identity is contracted to own
  are forwarded (``docs/api-compatibility.md``). A new transform route can never
  be shadowed by accident, and identity's ``/internal/*`` is unreachable because
  it is not, and must never be, on the list.
* **Hop-by-hop headers are dropped, and so is inbound attestation.**
  ``X-Auth-*`` / ``X-Gateway-Auth`` are stripped in both directions so a client
  cannot smuggle a forged gateway assertion through the edge.
* **Bounded timeout.** A stalled identity process cannot pin API workers.
* **Failures are 502/504 with the identity error shape**, never a 200 with an
  error body and never an unhandled exception.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

#: Path prefixes identity owns, per its SPA compatibility contract. ``/api/users``
#: covers register/login/refresh/profile/avatar/phone and the password flows;
#: the rest are the identity-owned versioned surfaces. ``/api/v1/mcp/folder-access``
#: is deliberately absent — that one belongs to transform.
DEFAULT_IDENTITY_EDGE_PREFIXES: tuple[str, ...] = (
    "/api/users",
    "/api/v1/api-keys",
    "/api/v1/user/profile",
    "/api/v1/oauth",
    "/api/v1/mcp/connected-apps",
    "/api/v1/mcp/authorize",
)

#: RFC 7230 §6.1 hop-by-hop headers, plus the two framing headers that must be
#: recomputed for the forwarded body.
_HOP_BY_HOP: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)

#: Headers that assert a gateway-attested identity. Stripped on the way out so a
#: caller cannot present one to identity through the edge.
_ATTESTATION_HEADERS: frozenset[str] = frozenset(
    {"x-gateway-auth", "x-auth-subject", "x-auth-key-id", "x-auth-method", "x-auth-scopes"}
)


@dataclass(frozen=True, slots=True)
class IdentityEdgeConfig:
    """Where to forward, for which paths, and which browser origins to allow."""

    issuer: str
    prefixes: tuple[str, ...]
    timeout_seconds: float = 30.0
    #: The SPA origins this API already allows. The edge is OUTSIDE the API's
    #: ``CORSMiddleware`` (it must be, so identity traffic bypasses the API's
    #: body cap and rate limiter), which means the API's CORS middleware never
    #: sees these requests. Identity would then judge the browser by *its* own
    #: allow-list and reject the SPA with "Disallowed CORS origin". The edge
    #: therefore applies the API's policy itself.
    cors_origins: tuple[str, ...] = ()

    def allows_origin(self, origin: str) -> bool:
        return "*" in self.cors_origins or origin in self.cors_origins

    def matches(self, path: str) -> bool:
        """Whether ``path`` belongs to identity.

        A prefix matches the exact path or a path segment beneath it, so
        ``/api/users`` does not also capture a hypothetical ``/api/usersettings``.
        """
        for prefix in self.prefixes:
            if path == prefix or path.startswith(prefix + "/"):
                return True
        return False


class IdentityEdge:
    """The forwarding transport, independent of the ASGI plumbing.

    Kept separate so a test can drive it with an ``httpx.MockTransport`` and no
    network, and so the middleware stays a thin adapter.
    """

    def __init__(
        self,
        config: IdentityEdgeConfig,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=config.timeout_seconds,
            # The API is the only client identity sees from the browser's point
            # of view; following redirects here would rewrite Location headers
            # the SPA must see verbatim.
            follow_redirects=False,
        )
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _upstream_url(self, scope: Scope) -> str:
        path: str = scope["path"]
        query = scope.get("query_string", b"")
        url = f"{self.config.issuer.rstrip('/')}{path}"
        if query:
            url = f"{url}?{query.decode('latin-1')}"
        return url

    def _headers(self, scope: Scope) -> list[tuple[str, str]]:
        forwarded: list[tuple[str, str]] = []
        for raw_name, raw_value in scope.get("headers", []):
            name = raw_name.decode("latin-1").lower()
            if name in _HOP_BY_HOP or name in _ATTESTATION_HEADERS:
                continue
            forwarded.append((name, raw_value.decode("latin-1")))
        return forwarded

    def open(self, scope: Scope, receive: Receive) -> Any:
        """Open the upstream request, returning a streaming context manager."""
        return self._client.stream(
            scope["method"],
            self._upstream_url(scope),
            headers=self._headers(scope),
            content=self._body(scope, receive),
        )

    async def _body(self, scope: Scope, receive: Receive):
        """Yield the request body without buffering it."""
        if not _has_body(scope):
            return
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            chunk: bytes = message.get("body", b"")
            if chunk:
                yield chunk
            if not message.get("more_body", False):
                return


def _has_body(scope: Scope) -> bool:
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name.decode("latin-1").lower() == "content-length":
            try:
                return int(raw_value) > 0
            except ValueError:
                return True
    # A chunked request carries no length header but does carry a body.
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name.decode("latin-1").lower() == "transfer-encoding":
            return True
    return False


class IdentityEdgeMiddleware:
    """ASGI middleware that serves identity-owned paths from the API origin.

    Pure ASGI (not ``BaseHTTPMiddleware``) so the body streams in both
    directions and the middleware cannot change response semantics for the
    routes it does not handle.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Resolved per request rather than captured at construction: middleware
        # is registered at import time, while the edge is configured inside the
        # lifespan (once settings — and therefore the issuer — are validated).
        edge = get_identity_edge()
        if edge is None or scope["type"] != "http" or not edge.config.matches(scope["path"]):
            await self.app(scope, receive, send)
            return

        if scope["method"] == "OPTIONS" and _is_preflight(scope):
            await _preflight(edge.config, scope, send)
            return

        await self._proxy(edge, scope, receive, send)

    async def _proxy(
        self, edge: IdentityEdge, scope: Scope, receive: Receive, send: Send
    ) -> None:
        try:
            async with edge.open(scope, receive) as response:
                await send(
                    {
                        "type": "http.response.start",
                        "status": response.status_code,
                        "headers": _response_headers(
                            response, _cors_headers(edge.config, scope)
                        ),
                    }
                )
                async for chunk in response.aiter_raw():
                    if chunk:
                        await send(
                            {
                                "type": "http.response.body",
                                "body": chunk,
                                "more_body": True,
                            }
                        )
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        except httpx.TimeoutException:
            logger.warning("Identity edge timed out forwarding %s", scope["path"])
            await _error(send, 504, "IDENTITY_TIMEOUT", "The identity service did not answer in time.")
        except httpx.HTTPError as exc:
            logger.warning("Identity edge could not reach identity: %s", type(exc).__name__)
            await _error(send, 502, "IDENTITY_UNAVAILABLE", "The identity service is unreachable.")


#: CORS headers identity may emit. They are replaced with the API's policy,
#: because identity judges the origin against its own allow-list — which does
#: not contain the SPA — and a duplicate Allow-Origin is rejected by browsers.
_CORS_RESPONSE_HEADERS: frozenset[str] = frozenset(
    {
        "access-control-allow-origin",
        "access-control-allow-credentials",
        "access-control-allow-methods",
        "access-control-allow-headers",
        "access-control-expose-headers",
        "access-control-max-age",
    }
)


def _header(scope: Scope, name: str) -> str | None:
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name.decode("latin-1").lower() == name:
            return raw_value.decode("latin-1")
    return None


def _is_preflight(scope: Scope) -> bool:
    return (
        _header(scope, "access-control-request-method") is not None
        and _header(scope, "origin") is not None
    )


def _cors_headers(config: IdentityEdgeConfig, scope: Scope) -> list[tuple[bytes, bytes]]:
    """The API's CORS headers for this request, or none when the origin is refused."""
    origin = _header(scope, "origin")
    if not origin or not config.allows_origin(origin):
        return []
    return [
        (b"access-control-allow-origin", origin.encode("latin-1")),
        (b"access-control-allow-credentials", b"true"),
        # The response varies by origin, so a shared cache must not reuse one.
        (b"vary", b"Origin"),
    ]


def _response_headers(
    response: httpx.Response,
    extra: list[tuple[bytes, bytes]] | None = None,
) -> list[tuple[bytes, bytes]]:
    headers: list[tuple[bytes, bytes]] = []
    for name, value in response.headers.multi_items():
        lowered = name.lower()
        if (
            lowered in _HOP_BY_HOP
            or lowered in _ATTESTATION_HEADERS
            or lowered in _CORS_RESPONSE_HEADERS
        ):
            continue
        headers.append((name.encode("latin-1"), value.encode("latin-1")))
    return headers + list(extra or [])


async def _preflight(config: IdentityEdgeConfig, scope: Scope, send: Send) -> None:
    """Answer a CORS preflight without involving identity.

    Forwarding it would fail: identity evaluates the origin against its own
    allow-list, which does not contain the SPA. The answer the browser needs is
    the API's policy, which is what the edge is configured with.
    """
    origin = _header(scope, "origin") or ""
    if not config.allows_origin(origin):
        await _error(send, 400, "CORS_ORIGIN_NOT_ALLOWED", "Origin is not allowed.")
        return

    requested_method = _header(scope, "access-control-request-method") or "GET"
    requested_headers = _header(scope, "access-control-request-headers")
    headers = [
        (b"access-control-allow-origin", origin.encode("latin-1")),
        (b"access-control-allow-credentials", b"true"),
        (b"access-control-allow-methods", requested_method.encode("latin-1")),
        (
            b"access-control-allow-headers",
            (requested_headers or "authorization,content-type").encode("latin-1"),
        ),
        (b"access-control-max-age", b"600"),
        (b"vary", b"Origin"),
        (b"content-length", b"0"),
    ]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": b"", "more_body": False})


async def _error(send: Send, status: int, code: str, message: str) -> None:
    body = json.dumps({"detail": {"code": code, "message": message}}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


# ---------------------------------------------------------------------------
# Process-wide wiring
# ---------------------------------------------------------------------------

_edge: IdentityEdge | None = None
_enabled = False


def configure_identity_edge(
    issuer: str,
    prefixes: Iterable[str] | None = None,
    *,
    timeout_seconds: float = 30.0,
    enabled: bool = True,
    cors_origins: Iterable[str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> IdentityEdge | None:
    """Install the process-wide edge. Idempotent; returns ``None`` when disabled."""
    global _edge, _enabled

    cleaned = tuple(
        prefix.rstrip("/")
        for prefix in (prefixes if prefixes is not None else DEFAULT_IDENTITY_EDGE_PREFIXES)
        if prefix.strip()
    )
    if not enabled or not issuer.strip() or not cleaned:
        _edge = None
        _enabled = False
        return None

    _edge = IdentityEdge(
        IdentityEdgeConfig(
            issuer=issuer.strip(),
            prefixes=cleaned,
            timeout_seconds=timeout_seconds,
            cors_origins=tuple(origin for origin in (cors_origins or ()) if origin),
        ),
        transport=transport,
    )
    _enabled = True
    return _edge


def get_identity_edge() -> IdentityEdge | None:
    return _edge if _enabled else None


async def close_identity_edge() -> None:
    global _edge, _enabled
    if _edge is not None:
        await _edge.aclose()
    _edge = None
    _enabled = False
