"""Tests for the identity edge (single-origin routing).

The edge is the only thing standing between a browser and identity in the
single-service deployment, so these cover the properties a regression would
break silently: which paths are forwarded, that bodies stream intact, that
attestation headers cannot be smuggled through, and that an identity outage is a
5xx rather than a hang or a false success.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src.presentation.api.identity_edge import (
    DEFAULT_IDENTITY_EDGE_PREFIXES,
    IdentityEdgeConfig,
    IdentityEdgeMiddleware,
    close_identity_edge,
    configure_identity_edge,
    get_identity_edge,
)


def _streaming(
    status: int,
    body: bytes,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """A response the client must stream, mirroring a real upstream.

    ``httpx.Response(json=...)`` is pre-buffered, and ``aiter_raw`` deliberately
    refuses an already-consumed body. Real servers stream, so the mocks do too.
    """
    return httpx.Response(status, stream=httpx.ByteStream(body), headers=headers)


def _config(**overrides: Any) -> IdentityEdgeConfig:
    values: dict[str, Any] = {
        "issuer": "https://identity.example",
        "prefixes": DEFAULT_IDENTITY_EDGE_PREFIXES,
        "timeout_seconds": 5.0,
    }
    values.update(overrides)
    return IdentityEdgeConfig(**values)


@pytest.fixture(autouse=True)
def _reset_edge() -> Any:
    """Each test installs (and then drops) its own process-wide edge."""
    asyncio.run(close_identity_edge())
    yield
    asyncio.run(close_identity_edge())


def _local_app() -> Starlette:
    async def ok(_: Any) -> PlainTextResponse:
        return PlainTextResponse("local")

    return Starlette(routes=[Route("/{path:path}", ok)])


def _client_with(handler: Any) -> TestClient:
    app = _local_app()
    app.add_middleware(IdentityEdgeMiddleware)
    transport = httpx.MockTransport(handler)
    configured = configure_identity_edge(
        "https://identity.example",
        DEFAULT_IDENTITY_EDGE_PREFIXES,
        transport=transport,
    )
    assert configured is not None
    return TestClient(app)


# ---------------------------------------------------------------------------
# Prefix matching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/api/users",
        "/api/users/token",
        "/api/users/me/avatar",
        "/api/v1/api-keys",
        "/api/v1/api-keys/key-1",
        "/api/v1/user/profile",
        "/api/v1/oauth/connected-apps",
        "/api/v1/mcp/connected-apps",
        "/api/v1/mcp/authorize",
    ],
)
def test_identity_paths_match(path: str) -> None:
    assert _config().matches(path)


@pytest.mark.parametrize(
    "path",
    [
        # transform-owned
        "/api/v1/files",
        "/api/v1/user/dashboard",
        "/api/v1/mcp/folder-access",
        "/api/conversions/jobs",
        "/api/guest/conversions/jobs",
        # must never be proxied
        "/internal/accounts/1/purge",
        "/api/v1/internal/anything",
        # a shared prefix is not a match
        "/api/usersettings",
        "/api/v1/api-keys-backup",
        "/health",
        "/",
    ],
)
def test_non_identity_paths_do_not_match(path: str) -> None:
    assert not _config().matches(path)


# ---------------------------------------------------------------------------
# Forwarding
# ---------------------------------------------------------------------------


def test_identity_request_is_forwarded_verbatim() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = request.read()
        seen["content_type"] = request.headers.get("content-type")
        return _streaming(
            200,
            b'{"access_token": "abc", "token_type": "bearer"}',
            {"content-type": "application/json"},
        )

    client = _client_with(handler)
    response = client.post(
        "/api/users/token",
        content=b"username=ada&password=secret",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 200
    assert response.json() == {"access_token": "abc", "token_type": "bearer"}
    assert seen["method"] == "POST"
    assert seen["url"] == "https://identity.example/api/users/token"
    assert seen["body"] == b"username=ada&password=secret"
    assert seen["content_type"] == "application/x-www-form-urlencoded"


def test_query_string_is_preserved() -> None:
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return _streaming(200, b'{"apps": []}', {"content-type": "application/json"})

    client = _client_with(handler)
    client.get("/api/v1/mcp/authorize?client_id=x&scope=documents.read")

    assert urls == [
        "https://identity.example/api/v1/mcp/authorize?client_id=x&scope=documents.read"
    ]


def test_transform_paths_are_never_forwarded() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _streaming(500, b'{"detail": "should not be called"}')

    client = _client_with(handler)

    assert client.get("/api/v1/files").text == "local"
    assert calls == []


def test_attestation_headers_are_not_forwarded() -> None:
    received: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        received.update(dict(request.headers))
        return _streaming(200, b"{}")

    client = _client_with(handler)
    client.get(
        "/api/users/me",
        headers={
            "X-Gateway-Auth": "forged",
            "X-Auth-Subject": "1",
            "X-Auth-Method": "api_key",
            "Authorization": "Bearer real-token",
        },
    )

    assert "x-gateway-auth" not in received
    assert "x-auth-subject" not in received
    assert "x-auth-method" not in received
    # The caller's own credential must pass through untouched.
    assert received["authorization"] == "Bearer real-token"


def test_attestation_response_headers_are_stripped() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return _streaming(
            200,
            b"{}",
            {"X-Auth-Subject": "1", "X-Gateway-Auth": "secret"},
        )

    client = _client_with(handler)
    response = client.get("/api/users/me")

    assert "x-auth-subject" not in response.headers
    assert "x-gateway-auth" not in response.headers


def test_upstream_status_and_headers_pass_through() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return _streaming(
            403,
            b'{"detail": {"code": "EMAIL_NOT_VERIFIED", "message": "verify"}}',
            {"content-type": "application/json", "WWW-Authenticate": "Bearer"},
        )

    client = _client_with(handler)
    response = client.post("/api/users/token", content=b"")

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "EMAIL_NOT_VERIFIED"
    assert response.headers["www-authenticate"] == "Bearer"


def test_a_large_body_streams_through() -> None:
    """An avatar upload must not be truncated or buffered into a limit."""
    payload = b"x" * (2 * 1024 * 1024)
    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sizes.append(len(request.read()))
        return _streaming(200, b'{"ok": true}', {"content-type": "application/json"})

    client = _client_with(handler)
    response = client.post(
        "/api/users/me/avatar",
        content=payload,
        headers={"content-type": "multipart/form-data; boundary=x"},
    )

    assert response.status_code == 200
    assert sizes == [len(payload)]


# ---------------------------------------------------------------------------
# Failure modes
# ---------------------------------------------------------------------------


def test_an_unreachable_identity_is_a_502_with_the_identity_error_shape() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    client = _client_with(handler)
    response = client.post("/api/users/token", content=b"")

    assert response.status_code == 502
    body = response.json()
    assert body["detail"]["code"] == "IDENTITY_UNAVAILABLE"


def test_a_timeout_is_a_504() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    client = _client_with(handler)
    response = client.post("/api/users/token", content=b"")

    assert response.status_code == 504
    assert response.json()["detail"]["code"] == "IDENTITY_TIMEOUT"


def test_a_disabled_edge_serves_locally() -> None:
    app = _local_app()
    app.add_middleware(IdentityEdgeMiddleware)
    assert (
        configure_identity_edge(
            "https://identity.example",
            DEFAULT_IDENTITY_EDGE_PREFIXES,
            enabled=False,
        )
        is None
    )
    assert get_identity_edge() is None

    client = TestClient(app)
    # No identity app exists to forward to; a local answer proves it did not try.
    assert client.get("/api/users/me").text == "local"


def test_configuring_with_an_empty_prefix_list_disables_the_edge() -> None:
    assert configure_identity_edge("https://identity.example", []) is None
    assert get_identity_edge() is None


# ---------------------------------------------------------------------------
# CORS
#
# The edge is outside the API's CORSMiddleware, so it owns the policy for the
# paths it proxies. Without this, a browser preflight is forwarded to identity,
# which judges the SPA against its own allow-list and refuses it.
# ---------------------------------------------------------------------------

SPA_ORIGIN = "https://transform-to.com"


def _client_with_cors(handler: Any, origins: tuple[str, ...] = (SPA_ORIGIN,)) -> TestClient:
    app = _local_app()
    app.add_middleware(IdentityEdgeMiddleware)
    configured = configure_identity_edge(
        "https://identity.example",
        DEFAULT_IDENTITY_EDGE_PREFIXES,
        cors_origins=origins,
        transport=httpx.MockTransport(handler),
    )
    assert configured is not None
    return TestClient(app)


def test_preflight_is_answered_without_contacting_identity() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _streaming(400, b'{"detail": "Disallowed CORS origin"}')

    client = _client_with_cors(handler)
    response = client.options(
        "/api/users/token",
        headers={
            "Origin": SPA_ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == SPA_ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"
    assert response.headers["access-control-allow-methods"] == "POST"
    assert "content-type" in response.headers["access-control-allow-headers"]
    assert calls == [], "a preflight must never reach identity"


def test_preflight_from_an_unlisted_origin_is_refused() -> None:
    client = _client_with_cors(lambda request: _streaming(200, b"{}"))
    response = client.options(
        "/api/users/token",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_a_forwarded_response_carries_the_api_cors_policy() -> None:
    """The real request needs Allow-Origin too, and identity's own must not leak."""

    def handler(_: httpx.Request) -> httpx.Response:
        return _streaming(
            200,
            b'{"access_token": "abc"}',
            {
                "content-type": "application/json",
                # Identity's verdict for an origin it does not know.
                "Access-Control-Allow-Origin": "https://identity.example",
                "Access-Control-Allow-Credentials": "true",
            },
        )

    client = _client_with_cors(handler)
    response = client.post(
        "/api/users/token",
        headers={"Origin": SPA_ORIGIN},
        content=b"username=ada&password=secret",
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == SPA_ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"
    assert response.headers["vary"] == "Origin"


def test_a_response_to_an_unlisted_origin_gets_no_cors_headers() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return _streaming(200, b"{}", {"content-type": "application/json"})

    client = _client_with_cors(handler)
    response = client.get("/api/users/me", headers={"Origin": "https://evil.example"})

    assert "access-control-allow-origin" not in response.headers


def test_a_plain_request_without_an_origin_is_untouched() -> None:
    """Server-to-server calls (curl, health checks) must not gain CORS headers."""

    def handler(_: httpx.Request) -> httpx.Response:
        return _streaming(200, b"{}", {"content-type": "application/json"})

    client = _client_with_cors(handler)
    response = client.get("/api/users/me")

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
