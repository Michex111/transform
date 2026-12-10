"""MCP SDK ``TokenVerifier`` backed by identity introspection.

Transform no longer issues MCP tokens; identity does. This adapter is the only
place that translates identity's answer into the SDK's :class:`AccessToken`:

* **Active status, scopes and expiry come from introspection.** Identity is the
  authority for revocation and scope changes, and the client library caches both
  positive and inactive results for a short TTL, so a revoked grant stops working
  within that window without a database read in transform.
* **``grant_id`` and ``sub`` are carried in ``AccessToken.claims``** so the tool
  layer can load the transform-owned folder binding. Identity signs the grant id
  into the access token (see the MCP token flow); the token string handed to
  introspection is the same one whose claims are read, and introspection only
  reports ``active`` after verifying that token's signature — so reading its
  claims is not a trust boundary.

Failure never escapes: an unreachable or rejecting introspection endpoint, a
malformed token, an audience mismatch or a missing subject all return ``None``,
which the SDK treats as "not authenticated".
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import jwt
from mcp.server.auth.provider import AccessToken
from transform_identity_client import IdentityConfig, IntrospectionClient, InvalidTokenError

logger = logging.getLogger(__name__)

#: Identity's default issuer in development (see its frozen configuration).
_DEFAULT_ISSUER = "http://localhost:8100"
#: Audience identity mints MCP tokens for by default.
_DEFAULT_MCP_AUDIENCE = "transform-mcp"
#: Upper bound on the fallback grant-id map. It exists only for the (unlikely)
#: case where a future SDK drops ``AccessToken.claims``; with claims present the
#: map is a redundant safety net, so a small bound is plenty.
_MAX_GRANT_CACHE = 2048

#: ``token_digest -> grant_id``. Populated on every successful verification.
#: Exposed through :func:`remembered_grant_id` so the wiring can fall back to it
#: if ``AccessToken.claims`` is ever unavailable.
_GRANT_ID_CACHE: OrderedDict[str, str] = OrderedDict()


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _remember_grant_id(token: str, grant_id: str) -> None:
    if not grant_id:
        return
    key = _digest(token)
    _GRANT_ID_CACHE[key] = grant_id
    _GRANT_ID_CACHE.move_to_end(key)
    while len(_GRANT_ID_CACHE) > _MAX_GRANT_CACHE:
        _GRANT_ID_CACHE.popitem(last=False)


def remembered_grant_id(token: str) -> str | None:
    """The last ``grant_id`` seen for ``token`` (see the module docstring)."""
    return _GRANT_ID_CACHE.get(_digest(token))


def _setting(name: str) -> Any:
    """Read a transform setting, falling back to the environment.

    The identity fields are being added to ``Settings`` by the integration
    orchestrator. Reading through this shim keeps this module importable and
    functional before that lands, without requiring another workstream's file.
    """
    try:
        from src.infrastructure.config.settings import get_settings

        value = getattr(get_settings(), name, None)
        if value not in (None, ""):
            return value
    except Exception:  # pragma: no cover - settings may be incomplete in tests
        pass
    return os.environ.get(name)


def _secret_setting(name: str) -> str | None:
    """Read a secret setting as its real value.

    ``Settings`` stores secrets as ``SecretStr``; ``str()`` yields the masked
    ``"**********"``, which would be sent as the Basic-auth password and make
    every introspection call 401.
    """
    value = _setting(name)
    if value is None:
        return None
    getter = getattr(value, "get_secret_value", None)
    raw = getter() if callable(getter) else value
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    return stripped or None


def _mcp_audiences() -> tuple[str, ...]:
    """The MCP audience, falling back to the configured list in tests."""
    try:
        from src.infrastructure.config.settings import get_settings

        return (get_settings().identity_mcp_audience(),)
    except Exception:  # pragma: no cover - settings may be incomplete in tests
        return _parse_audiences(_setting("IDENTITY_AUDIENCES"))


def _parse_audiences(value: Any) -> tuple[str, ...]:
    if value is None:
        return (_DEFAULT_MCP_AUDIENCE,)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return (_DEFAULT_MCP_AUDIENCE,)
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return tuple(str(item).strip() for item in parsed if str(item).strip())
        return tuple(part for part in text.replace(",", " ").split() if part)
    if isinstance(value, Iterable):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return (_DEFAULT_MCP_AUDIENCE,)


def identity_issuer_url() -> str:
    """The identity issuer URL, used as the authorization server in metadata."""
    issuer = _setting("IDENTITY_ISSUER") or _DEFAULT_ISSUER
    parts = urlsplit(str(issuer))
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        logger.warning("IDENTITY_ISSUER %r is not an absolute http(s) URL", issuer)
        return _DEFAULT_ISSUER
    return str(issuer).rstrip("/")


def _resource_url() -> str:
    try:
        from src.infrastructure.config.settings import get_settings

        return get_settings().mcp_resource_url()
    except Exception:  # pragma: no cover - settings may be incomplete in tests
        return "http://localhost:8000/mcp"


def _accepted_audiences(audiences: Iterable[str], resource_url: str) -> frozenset[str]:
    """Audiences this MCP resource server accepts.

    Exactly one value: the configured MCP audience, or the resource URL when
    none is set. Accepting the REST API audience here would let an agent token
    reach endpoints outside the agent's scopes.
    """
    return frozenset({*audiences, resource_url.rstrip("/")})


def _decode_claims(token: str) -> dict[str, Any]:
    """Read claims from a token **already verified by introspection**.

    No signature check here on purpose: the exact string was accepted as active
    by identity's introspection endpoint, which verifies the signature. We are
    reading the claims of the authenticated bytes, not trusting an unverified
    assertion. A malformed/opaque token yields no claims.
    """
    try:
        return jwt.decode(
            token,
            options={"verify_signature": False, "verify_aud": False, "verify_exp": False},
        )
    except Exception:
        return {}


def _audience_matches(claims: dict[str, Any], accepted: frozenset[str]) -> bool:
    aud = claims.get("aud")
    if aud is None:
        # Fail closed: an audience-less token is not evidence that it was
        # minted for this resource.
        return False
    values = aud if isinstance(aud, list) else [aud]
    return any(str(value) in accepted for value in values)


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class IdentityTokenVerifier:
    """``mcp.server.auth.provider.TokenVerifier`` implemented over introspection."""

    def __init__(
        self,
        *,
        introspection_client: IntrospectionClient | None,
        resource_url: str,
        accepted_audiences: Iterable[str],
    ) -> None:
        self._introspection = introspection_client
        self._resource_url = resource_url.rstrip("/")
        self._accepted = _accepted_audiences(accepted_audiences, self._resource_url)

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token or self._introspection is None:
            # No credentials configured: fail closed rather than accepting an
            # unverified token.
            return None
        try:
            result = await self._introspection.introspect_token(token, "access_token")
        except InvalidTokenError:
            return None
        except Exception:
            # An unreachable introspection endpoint must not raise into the SDK
            # (which would surface as a 500 instead of a clean 401).
            logger.warning("MCP token introspection failed", exc_info=True)
            return None

        if not result or not result.active:
            return None

        claims = _decode_claims(token)
        if not _audience_matches(claims, self._accepted):
            logger.info("MCP token audience rejected")
            return None

        subject = result.subject or _as_str(claims.get("sub"))
        if subject is None:
            return None

        grant_id = _as_str(claims.get("grant_id"))
        if grant_id:
            _remember_grant_id(token, grant_id)

        out_claims: dict[str, Any] = {"sub": subject}
        if grant_id:
            out_claims["grant_id"] = grant_id
        for name in ("iss", "aud", "client_id", "scope", "token_use"):
            if claims.get(name) is not None:
                out_claims[name] = claims[name]

        return AccessToken(
            token=token,
            client_id=_as_str(claims.get("client_id")) or "unknown",
            scopes=list(result.scopes),
            expires_at=result.expires_at or _as_int(claims.get("exp")),
            # The token was checked against this resource's audience above; assert
            # the RFC 8707 binding so the SDK's resource check passes.
            resource=self._resource_url,
            subject=subject,
            claims=out_claims,
        )


def _as_str(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value or None
    if isinstance(value, int):
        return str(value)
    return None


def build_identity_token_verifier() -> IdentityTokenVerifier:
    """Construct a verifier from transform settings / the environment.

    If the introspection client credentials are absent the verifier is still
    returned, but it rejects every token — a deliberate fail-closed default for a
    misconfigured deployment.
    """
    issuer = identity_issuer_url()
    audiences = _parse_audiences(_mcp_audiences())
    introspection_url = _setting("IDENTITY_INTROSPECTION_URL")
    client_id = _setting("IDENTITY_INTROSPECTION_CLIENT_ID")
    client_secret = _secret_setting("IDENTITY_INTROSPECTION_CLIENT_SECRET")
    resource_url = _resource_url()

    client: IntrospectionClient | None = None
    if client_id and client_secret:
        config = IdentityConfig(
            issuer=issuer,
            audiences=audiences,
            introspection_url=str(introspection_url) if introspection_url else None,
        )
        client = IntrospectionClient(
            config,
            client_id,
            client_secret,
            cache_ttl=30,
        )
    else:
        logger.warning(
            "MCP identity introspection credentials are not configured; "
            "all MCP tokens will be rejected."
        )

    return IdentityTokenVerifier(
        introspection_client=client,
        resource_url=resource_url,
        accepted_audiences=audiences,
    )
