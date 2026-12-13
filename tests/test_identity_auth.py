"""Authentication dependency tests.

These exercise the resolution order in ``auth_dependencies`` without a database
or a network: the identity verifier is faked, and the gateway/legacy paths are
driven by headers and a locally signed HS256 token.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import jwt as pyjwt
import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from transform_identity_client import InvalidTokenError, Principal

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.domain.conversions.value_object.job_origin import JobOrigin  # noqa: E402
from src.presentation.api.dependencies import auth_dependencies as auth  # noqa: E402
from src.presentation.api.middleware.api_telemetry import (  # noqa: E402
    STATE_ACCOUNT_ID,
    STATE_API_KEY_ID,
)


def make_request(headers: dict[str, str] | None = None) -> Request:
    raw = [
        (name.lower().encode("latin-1"), value.encode("latin-1"))
        for name, value in (headers or {}).items()
    ]
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/v1/files",
            "raw_path": b"/api/v1/files",
            "query_string": b"",
            "headers": raw,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
    )


def settings_with(*, gateway: str | None = None, legacy: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        GATEWAY_SHARED_SECRET=SecretStr(gateway) if gateway else None,
        LEGACY_HS256_SECRET=SecretStr(legacy) if legacy else None,
    )


class FakeVerifier:
    def __init__(self, principal: Principal | None = None) -> None:
        self._principal = principal

    async def verify(self, token: str) -> Principal:
        if self._principal is None:
            raise InvalidTokenError("invalid token")
        return self._principal


def test_gateway_attestation_authenticates_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        auth, "get_settings", lambda: settings_with(gateway="gateway-secret")
    )
    request = make_request(
        {
            "X-Auth-Subject": "42",
            "X-Auth-Key-Id": "key-abc",
            "X-Auth-Method": "api_key",
            "X-Auth-Scopes": "documents.read",
            "X-Gateway-Auth": "gateway-secret",
        }
    )

    principal = asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert principal.id == 42
    assert principal.method == "api_key"
    assert getattr(request.state, STATE_ACCOUNT_ID) == 42
    assert getattr(request.state, STATE_API_KEY_ID) == "key-abc"
    assert auth.get_request_origin(request) is JobOrigin.API


def test_gateway_headers_without_valid_secret_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        auth, "get_settings", lambda: settings_with(gateway="gateway-secret")
    )
    request = make_request(
        {
            "X-Auth-Subject": "42",
            "X-Auth-Key-Id": "key-abc",
            "X-Auth-Method": "api_key",
            "X-Gateway-Auth": "wrong-secret",
        }
    )

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert excinfo.value.status_code == 401
    assert excinfo.value.headers is not None
    assert excinfo.value.headers["WWW-Authenticate"] == "ApiKey"


def test_bearer_jwt_is_verified_by_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "get_settings", lambda: settings_with())
    monkeypatch.setattr(
        auth,
        "get_identity_verifier",
        lambda: FakeVerifier(Principal(id=7, method="jwt", raw_claims={"sub": "7"})),
    )
    request = make_request({"Authorization": "Bearer signed.jwt.value"})

    principal = asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert principal.id == 7
    assert getattr(request.state, STATE_ACCOUNT_ID) == 7
    assert getattr(request.state, STATE_API_KEY_ID) is None
    assert auth.get_request_origin(request) is JobOrigin.WEB


def test_legacy_hs256_accepted_during_cutover(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        auth, "get_settings", lambda: settings_with(legacy="legacy-secret-that-is-at-least-32-bytes")
    )
    monkeypatch.setattr(auth, "get_identity_verifier", lambda: FakeVerifier(None))
    token = pyjwt.encode(
        {
            "sub": "9",
            "type": "access",
            "exp": datetime.now(UTC) + timedelta(minutes=5),
        },
        "legacy-secret-that-is-at-least-32-bytes",
        algorithm="HS256",
    )
    request = make_request({"Authorization": f"Bearer {token}"})

    principal = asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert principal.id == 9
    assert principal.method == "jwt"


def test_legacy_refresh_token_is_not_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        auth, "get_settings", lambda: settings_with(legacy="legacy-secret-that-is-at-least-32-bytes")
    )
    monkeypatch.setattr(auth, "get_identity_verifier", lambda: FakeVerifier(None))
    token = pyjwt.encode(
        {
            "sub": "9",
            "type": "refresh",
            "exp": datetime.now(UTC) + timedelta(minutes=5),
        },
        "legacy-secret-that-is-at-least-32-bytes",
        algorithm="HS256",
    )
    request = make_request({"Authorization": f"Bearer {token}"})

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert excinfo.value.status_code == 401
    assert excinfo.value.headers is not None
    assert excinfo.value.headers["WWW-Authenticate"] == "Bearer"


def test_missing_credentials_is_unauthorized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "get_settings", lambda: settings_with())
    request = make_request()

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert excinfo.value.status_code == 401
    assert excinfo.value.detail == "Not authenticated"


# ---------------------------------------------------------------------------
# Direct API-key introspection
#
# The single-service deployment has no perimeter gateway, so an ``X-API-Key``
# must be resolvable by the API itself. These pin the security-relevant
# behaviour: an inactive key is a 401, an unconfigured deployment refuses the
# key rather than accepting it, and a key never falls through to a bearer token.
# ---------------------------------------------------------------------------


class FakeIntrospection:
    def __init__(self, result: object) -> None:
        self._result = result
        self.seen: list[str] = []

    async def introspect_api_key(self, key: str) -> object:
        self.seen.append(key)
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def _active_result(*, user_id: int = 7, key_id: str = "key-1") -> object:
    from transform_identity_client.models import IntrospectionResult

    return IntrospectionResult(
        active=True,
        subject=str(user_id),
        user_id=user_id,
        key_id=key_id,
        scopes=frozenset({"api:full"}),
    )


def _inactive_result() -> object:
    from transform_identity_client.models import IntrospectionResult

    return IntrospectionResult(active=False)


def test_api_key_is_introspected_and_authenticates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "get_settings", lambda: settings_with())
    client = FakeIntrospection(_active_result())
    monkeypatch.setattr(auth, "get_identity_introspection", lambda: client)
    request = make_request({"X-API-Key": "tr_abcd_secret"})

    principal = asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert principal.id == 7
    assert principal.method == "api_key"
    assert principal.scopes == frozenset({"api:full"})
    assert principal.raw_claims["key_id"] == "key-1"
    assert client.seen == ["tr_abcd_secret"]
    assert getattr(request.state, STATE_ACCOUNT_ID) == 7
    assert getattr(request.state, STATE_API_KEY_ID) == "key-1"
    assert auth.get_request_origin(request) is JobOrigin.API


def test_inactive_api_key_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "get_settings", lambda: settings_with())
    monkeypatch.setattr(
        auth, "get_identity_introspection", lambda: FakeIntrospection(_inactive_result())
    )
    request = make_request({"X-API-Key": "tr_abcd_secret"})

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert excinfo.value.status_code == 401
    assert excinfo.value.headers is not None
    assert excinfo.value.headers["WWW-Authenticate"] == "ApiKey"


def test_api_key_that_identity_cannot_resolve_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth, "get_settings", lambda: settings_with())
    monkeypatch.setattr(
        auth,
        "get_identity_introspection",
        lambda: FakeIntrospection(InvalidTokenError("upstream down")),
    )
    request = make_request({"X-API-Key": "tr_abcd_secret"})

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert excinfo.value.status_code == 401


def test_an_unconfigured_deployment_refuses_a_key_rather_than_accepting_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth, "get_settings", lambda: settings_with())
    monkeypatch.setattr(auth, "get_identity_introspection", lambda: None)
    request = make_request({"X-API-Key": "tr_abcd_secret"})

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert excinfo.value.status_code == 401
    assert excinfo.value.headers is not None
    assert excinfo.value.headers["WWW-Authenticate"] == "ApiKey"


def test_an_api_key_never_falls_through_to_a_bearer_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Presenting both must not authenticate as the bearer's user.

    Falling through would let a revoked key ride an unrelated stolen token, and
    would report the wrong origin and attribution for the request.
    """
    monkeypatch.setattr(auth, "get_settings", lambda: settings_with())
    monkeypatch.setattr(
        auth, "get_identity_introspection", lambda: FakeIntrospection(_inactive_result())
    )
    verifier = FakeVerifier(Principal(id=99))
    monkeypatch.setattr(auth, "get_identity_verifier", lambda: verifier)
    request = make_request(
        {"X-API-Key": "tr_abcd_secret", "Authorization": "Bearer someone-elses-token"}
    )

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert excinfo.value.status_code == 401


def test_bearer_still_works_when_no_api_key_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth, "get_settings", lambda: settings_with())
    monkeypatch.setattr(
        auth, "get_identity_introspection", lambda: FakeIntrospection(_active_result())
    )
    monkeypatch.setattr(
        auth, "get_identity_verifier", lambda: FakeVerifier(Principal(id=42))
    )
    request = make_request({"Authorization": "Bearer token"})

    principal = asyncio.run(auth.get_current_user(request, cast(AsyncSession, None)))

    assert principal.id == 42
