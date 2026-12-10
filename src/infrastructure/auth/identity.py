"""Process-wide wiring for the ``transform-identity`` client.

Transform no longer signs or stores credentials. This module owns the two
process-wide objects the rest of the API uses:

* :class:`~transform_identity_client.TokenVerifier` — verifies RS256 access
  tokens locally against the identity service's cached JWKS. It performs no
  network I/O unless the cache is empty or an unknown ``kid`` needs one
  refresh.
* :class:`~transform_identity_client.IntrospectionClient` — optional. It is
  built only when both ``IDENTITY_INTROSPECTION_CLIENT_ID`` and
  ``IDENTITY_INTROSPECTION_CLIENT_SECRET`` are configured, because a missing
  secret must not turn every API-key request into a failed network call. The
  primary API-key path is gateway attestation; introspection is for direct
  callers and the MCP token flow.

``configure_identity`` is called once from the FastAPI lifespan. The getters
lazily configure on first use so unit tests and helpers that import this module
without booting the app still work.

Nothing here reads or logs a token, an API key, or a client secret.
"""

from __future__ import annotations

import logging
import time

import httpx

from transform_identity_client import (
    IdentityConfig,
    IntrospectionClient,
    TokenVerifier,
)
from transform_identity_client import Principal  # re-exported for callers

from src.infrastructure.config.settings import Settings, get_settings

logger = logging.getLogger(__name__)

#: Tolerance for clock drift between the identity process and this one. 30 s is
#: the value the identity service itself uses (``JWT_CLOCK_SKEW_SECONDS``); a
#: larger window widens the replay surface of a stolen token.
DEFAULT_CLOCK_SKEW_SECONDS = 30

#: Bound on the JWKS/introspection HTTP calls so a stalled identity service
#: cannot pin request workers indefinitely.
DEFAULT_HTTP_TIMEOUT_SECONDS = 5.0


def _identity_internal_base(settings: Settings) -> str:
    """Base URL for identity's ``/internal/*`` endpoints.

    ``IDENTITY_ISSUER`` is the public origin, and the gateway deliberately
    returns 404 for ``/internal/``. Use the explicit internal URL when set,
    otherwise fall back to the issuer (correct in a single-host development
    setup, and the only sane default when no gateway is deployed).
    """
    configured = _secret(settings.IDENTITY_INTERNAL_BASE_URL)
    return (configured or settings.IDENTITY_ISSUER).rstrip("/")

_config: IdentityConfig | None = None
_verifier: TokenVerifier | None = None
_introspection: IntrospectionClient | None = None
_active_key_cache: dict[int, tuple[float, int]] = {}
_ACTIVE_KEY_CACHE_TTL_SECONDS = 30.0


def _secret(value: object) -> str | None:
    """Return a stripped secret string from a ``SecretStr`` or plain value."""
    if value is None:
        return None
    getter = getattr(value, "get_secret_value", None)
    raw = getter() if callable(getter) else value
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    return trimmed or None


def build_identity_config(settings: Settings) -> IdentityConfig:
    """Build the frozen client configuration from application settings.

    ``IdentityConfig`` validates the issuer/JWKS URLs and normalises the
    audience list, so a malformed issuer fails here rather than on the first
    authenticated request.
    """
    return IdentityConfig(
        issuer=settings.IDENTITY_ISSUER,
        audiences=(settings.IDENTITY_API_AUDIENCE,),
        jwks_url=_secret(settings.IDENTITY_JWKS_URL),
        introspection_url=_secret(settings.IDENTITY_INTROSPECTION_URL),
        clock_skew_seconds=DEFAULT_CLOCK_SKEW_SECONDS,
        http_timeout_seconds=DEFAULT_HTTP_TIMEOUT_SECONDS,
    )


def configure_identity(settings: Settings | None = None) -> IdentityConfig:
    """Install the process-wide verifier (and optional introspection client).

    Idempotent: calling it again rebuilds the objects from the current settings.
    The previous introspection client (if any) is deliberately not closed here;
    configuration happens during startup, before the client is used, and closing
    an async HTTP client from a sync context would require an event loop.
    """
    global _config, _verifier, _introspection

    settings = settings or get_settings()
    config = build_identity_config(settings)

    client_id = _secret(settings.IDENTITY_INTROSPECTION_CLIENT_ID)
    client_secret = _secret(settings.IDENTITY_INTROSPECTION_CLIENT_SECRET)
    introspection: IntrospectionClient | None = None
    if client_id and client_secret:
        introspection = IntrospectionClient(config, client_id, client_secret)

    _config = config
    _verifier = TokenVerifier(config)
    _introspection = introspection

    logger.debug(
        "Configured transform-identity client: issuer=%s audiences=%s introspection=%s",
        config.issuer,
        ",".join(config.audiences),
        "enabled" if introspection is not None else "disabled",
    )
    return config


def reset_identity() -> None:
    """Drop the process-wide objects (primarily for tests)."""
    global _config, _verifier, _introspection
    _config = None
    _verifier = None
    _introspection = None
    _active_key_cache.clear()


def get_identity_config() -> IdentityConfig:
    """The configured client config, building it on first use if necessary."""
    global _config
    if _config is None:
        return configure_identity()
    return _config


def get_identity_verifier() -> TokenVerifier:
    """The shared JWT verifier.

    Lazily built so an import-only context (tests, a helper) still gets a
    working verifier without running the API lifespan.
    """
    global _verifier
    if _verifier is None:
        configure_identity()
    assert _verifier is not None  # configure_identity always installs one
    return _verifier


def get_identity_introspection() -> IntrospectionClient | None:
    """The shared introspection client, or ``None`` when not configured."""
    if _introspection is None and _config is None:
        configure_identity()
    return _introspection


class IdentityInternalError(RuntimeError):
    """Identity's internal API was unreachable (as opposed to a 404)."""


async def set_grant_status(grant_id: str, user_id: int, status: str) -> dict | None:
    """Ask identity to pause/resume/revoke a grant.

    Returns the updated grant, or ``None`` when identity answered 404 (unknown
    or not-owned). Raises :class:`IdentityInternalError` when the call could not
    be made or identity failed, so the router can answer 503 instead of
    misreporting an outage as "connection not found".
    """
    settings = get_settings()
    token = _secret(settings.INTERNAL_TOKEN)
    if token is None:
        raise IdentityInternalError("INTERNAL_TOKEN is not configured")
    url = f"{_identity_internal_base(settings)}/internal/grants/{grant_id}/status"
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS) as client:
            response = await client.post(
                url,
                json={"user_id": user_id, "status": status},
                headers={"X-Internal-Token": token},
            )
    except httpx.HTTPError as exc:
        raise IdentityInternalError("identity internal API is unreachable") from exc
    if response.status_code == 404:
        return None
    if response.status_code not in (200, 204):
        raise IdentityInternalError(f"identity returned {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise IdentityInternalError("identity returned a malformed response") from exc
    return payload if isinstance(payload, dict) else None


async def get_active_api_key_count(user_id: int) -> int:
    """Active API keys for a user, from the identity-owned table.

    Dashboard telemetry only; a failure returns 0 rather than failing the
    dashboard. The 30 s cache keeps the dashboard from turning into a stream of
    internal HTTP calls.
    """
    now = time.monotonic()
    cached = _active_key_cache.get(user_id)
    if cached is not None and cached[0] > now:
        return cached[1]

    settings = get_settings()
    token = _secret(settings.INTERNAL_TOKEN)
    if token is None:
        return 0
    url = f"{_identity_internal_base(settings)}/internal/users/{user_id}/api-key-count"
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers={"X-Internal-Token": token})
        if response.status_code != 200:
            return 0
        payload = response.json()
        count = int(payload.get("active", 0))
    except (httpx.HTTPError, TypeError, ValueError):
        return 0
    _active_key_cache[user_id] = (now + _ACTIVE_KEY_CACHE_TTL_SECONDS, count)
    return count


__all__ = [
    "Principal",
    "get_active_api_key_count",
    "IdentityInternalError",
    "set_grant_status",
    "build_identity_config",
    "configure_identity",
    "get_identity_config",
    "get_identity_introspection",
    "get_identity_verifier",
    "reset_identity",
]
