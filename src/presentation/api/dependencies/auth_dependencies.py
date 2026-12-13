"""Request authentication against ``transform-identity``.

The API no longer owns users, passwords, tokens or API keys. A request is
authenticated in this order:

1. **Gateway attestation** — ``X-Auth-*`` headers are trusted only when
   ``X-Gateway-Auth`` matches ``GATEWAY_SHARED_SECRET`` in constant time. A
   gateway, when one is deployed, introspects API keys and injects the subject,
   key id and scopes.
2. **API key introspection** — ``X-API-Key`` is introspected directly against
   identity (RFC 7662) when ``IDENTITY_INTROSPECTION_CLIENT_ID`` and
   ``IDENTITY_INTROSPECTION_CLIENT_SECRET`` are configured. This is what makes
   API keys work on a deployment with no perimeter gateway, which is the case
   for the single-service Render deployment.
3. **Bearer JWT** — verified locally against the identity JWKS (RS256). No
   database read: ``sub`` is the user id and identity remains the authority on
   whether the account exists.
4. **Legacy HS256** — optional, only while ``LEGACY_HS256_SECRET`` is set for
   the cutover window. Accepts the old ``type == "access"`` tokens so live
   sessions drain without a hard sign-out.
5. Otherwise **401**.

An ``X-API-Key`` header is always an authentication attempt: it never falls
through to a bearer token, so presenting both cannot produce a caller the key
does not represent.

The dependency returns the client library's
:class:`~transform_identity_client.Principal`, which exposes ``.id`` — the
numeric identity user id every route already used as ``current_user.id``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated

import jwt as pyjwt
from fastapi import Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from transform_identity_client import (
    InvalidTokenError,
    Principal,
    gateway_principal,
    normalize_scopes,
)

from src.domain.conversions.value_object.job_origin import JobOrigin
from src.infrastructure.auth.identity import (
    get_identity_introspection,
    get_identity_verifier,
)
from src.infrastructure.config.settings import get_settings
from src.infrastructure.database.session import get_db_session
from src.infrastructure.logging.audit import (
    log_auth_failure,
    log_auth_success,
    set_audit_context,
)
from src.presentation.api.middleware.api_telemetry import (
    STATE_ACCOUNT_ID,
    STATE_API_KEY_ID,
)

logger = logging.getLogger(__name__)

#: Request-state key recording *how* the caller authenticated. The origin
#: dependency reads it so job origin and authentication can never disagree.
_STATE_AUTH_METHOD = "auth_method"


def _secret(value: object) -> str | None:
    """Return a stripped secret from a ``SecretStr`` or a plain value."""
    if value is None:
        return None
    getter = getattr(value, "get_secret_value", None)
    raw = getter() if callable(getter) else value
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    return trimmed or None


def _unauthorized(detail: str, challenge: str = "Bearer") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": challenge},
    )


def _legacy_cutoff_expired(settings) -> bool:
    """Whether the configured legacy-token window has closed."""
    raw = (getattr(settings, "LEGACY_HS256_EXPIRES_AT", None) or "").strip()
    if not raw:
        return False
    try:
        cutoff = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        # An unparseable cutoff is a configuration error; fail closed.
        logger.error("LEGACY_HS256_EXPIRES_AT is not a valid ISO timestamp: %r", raw)
        return True
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=UTC)
    return datetime.now(UTC) >= cutoff


def _legacy_principal(
    token: str, secret: str | None, *, settings
) -> Principal | None:
    """Verify an old HS256 access token, or return ``None``.

    Only ``HS256`` and only the explicit ``type == "access"`` marker are
    accepted, mirroring the deleted ``jwt_provider`` exactly. A refresh token
    signed with the same key must not authenticate an API request. The
    compatibility window is hard-bounded by ``LEGACY_HS256_EXPIRES_AT``.
    """
    if not secret or _legacy_cutoff_expired(settings):
        return None
    try:
        claims = pyjwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            options={"require": ["exp", "sub"]},
        )
    except pyjwt.InvalidTokenError:
        return None
    if claims.get("type") != "access":
        return None
    raw_subject = claims.get("sub")
    if isinstance(raw_subject, bool) or not isinstance(raw_subject, (str, int)):
        return None
    try:
        subject = int(raw_subject)
    except (TypeError, ValueError):
        return None
    if subject <= 0:
        return None

    raw_scope = claims.get("scope", claims.get("scopes"))
    return Principal(
        id=subject,
        username=claims.get("username") if isinstance(claims.get("username"), str) else None,
        email=claims.get("email") if isinstance(claims.get("email"), str) else None,
        scopes=frozenset(normalize_scopes(raw_scope)),
        method="jwt",
        raw_claims=dict(claims),
    )


def _publish_attribution(request: Request, principal: Principal) -> Principal:
    """Record the verified caller for telemetry, audit and job-origin tracking.

    Written from inside the authentication dependency, so the value is by
    construction the identity that was actually verified; nothing the caller
    sent can influence it.
    """
    key_id = principal.raw_claims.get("key_id")
    api_key_id = str(key_id) if key_id is not None and str(key_id) else None

    set_audit_context(correlation_id=str(principal.id), actor=str(principal.id))
    log_auth_success(user_id=str(principal.id), method=principal.method)

    setattr(request.state, STATE_ACCOUNT_ID, principal.id)
    setattr(request.state, STATE_API_KEY_ID, api_key_id)
    setattr(request.state, _STATE_AUTH_METHOD, principal.method)
    return principal


async def _introspect_api_key(api_key: str) -> Principal | None:
    """Resolve an ``X-API-Key`` through identity, or return ``None``.

    Returns ``None`` for an inactive/unknown key *and* when introspection is not
    configured, because both cases must produce the same 401: a deployment
    without the credentials is not a reason to accept the key, and a caller must
    not be able to tell an unconfigured deployment from a wrong key.
    """
    client = get_identity_introspection()
    if client is None:
        logger.warning(
            "An API key was presented but IDENTITY_INTROSPECTION_CLIENT_ID/SECRET "
            "are not configured; refusing it."
        )
        return None

    try:
        result = await client.introspect_api_key(api_key)
    except InvalidTokenError:
        return None

    if not result.active or result.user_id is None or result.user_id <= 0:
        return None

    return Principal(
        id=result.user_id,
        scopes=result.scopes,
        # The caller authenticated with a key, not a browser session. ``method``
        # drives job-origin labels and telemetry; ``key_id`` is what the audit
        # log and per-key rate limiting attribute the request to.
        method="api_key",
        raw_claims={"key_id": result.key_id} if result.key_id else {},
    )


async def get_current_user(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> Principal:
    """Resolve the request's identity, or raise 401.

    ``db`` is injected for parity with the rest of the request graph (and so a
    future identity-side freshness check has a session); no query is made here —
    the identity service is the authority on accounts.
    """
    settings = get_settings()

    # 1. Gateway-attested API key. Any present gateway header is an
    #    authentication attempt: a bad assertion is a 401 and never falls
    #    through to a bearer token.
    try:
        # pyrefly resolves two starlette Request copies in this venv; the
        # runtime object is the same class fastapi injects.
        attested = gateway_principal(
            request,  # pyrefly: ignore[bad-argument-type]
            _secret(settings.GATEWAY_SHARED_SECRET),
        )
    except InvalidTokenError as exc:
        log_auth_failure("invalid_gateway_assertion")
        raise _unauthorized("Invalid or expired API key", "ApiKey") from exc
    if attested is not None:
        return _publish_attribution(request, attested)

    # 2. API key, introspected directly against identity. Without a perimeter
    #    gateway this is the only path an API key has; with one, gateway
    #    attestation has already answered above.
    api_key = request.headers.get("X-API-Key", "").strip()
    if api_key:
        principal = await _introspect_api_key(api_key)
        if principal is None:
            log_auth_failure("invalid_api_key")
            raise _unauthorized("Invalid or expired API key", "ApiKey")
        return _publish_attribution(request, principal)

    # 3. Bearer JWT.
    scheme, _, credentials = request.headers.get("Authorization", "").partition(" ")
    token = credentials.strip()
    if scheme.lower() != "bearer" or not token:
        log_auth_failure("missing_token")
        raise _unauthorized("Not authenticated")

    try:
        principal = await get_identity_verifier().verify(token)
    except InvalidTokenError as exc:
        # 4. Legacy cutover token.
        principal = _legacy_principal(
            token, _secret(settings.LEGACY_HS256_SECRET), settings=settings
        )
        if principal is None:
            log_auth_failure("invalid_or_expired_token")
            raise _unauthorized("Invalid or expired token") from exc

    return _publish_attribution(request, principal)


CurrentUser = Annotated[Principal, Depends(get_current_user)]


def get_request_origin(request: Request) -> JobOrigin:
    """Report **how** the request authenticated, for job-origin tracking.

    The resolved method is read from request state, written by
    :func:`get_current_user`; that is the credential the API actually used, so
    a request presenting both a bearer token and gateway headers is classified
    by whichever one authenticated it.

    The ``X-API-Key`` fallback preserves behaviour for a caller that has not yet
    moved behind the gateway. It performs no authentication and cannot reject
    anyone; invalid credentials are rejected by ``get_current_user``, which every
    endpoint using this dependency also depends on.
    """
    method = getattr(request.state, _STATE_AUTH_METHOD, None)
    if method is None:
        method = "api_key" if request.headers.get("X-API-Key") else None
    return JobOrigin.API if method == "api_key" else JobOrigin.WEB


RequestOrigin = Annotated[JobOrigin, Depends(get_request_origin)]

__all__ = [
    "CurrentUser",
    "RequestOrigin",
    "get_current_user",
    "get_request_origin",
]
