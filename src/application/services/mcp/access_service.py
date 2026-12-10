"""MCP access policy for the split identity/transform topology.

Identity is now the OAuth authorization server: it owns clients, consent, codes,
tokens and scopes. Transform is a pure **resource server**. That removes the
authorization-server rules this module used to hold and leaves two jobs:

1. **Scope resolution helpers** — the single place that decides which scope
   strings this deployment recognises and that binds a request to this server's
   RFC 8707 resource. Kept here so the toolbox, the verifier and the discovery
   metadata cannot drift.
2. **Grant context** — the transform-owned half of a grant: the folder and
   history binding loaded from ``mcp_grant_folder_scope`` by ``grant_id``. The
   token's scopes and active status come from identity introspection; the folder
   binding comes from here.

Deliberately absent: clients, codes, tokens, consent and connected-app
management. Those moved to identity, and re-implementing any of them here would
reintroduce the two-source-of-truth problem the split exists to remove.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from typing import Protocol

from src.domain.security.value_object.agent_access_scope import FolderAccess, HistoryScope
from src.domain.security.value_object.agent_scope import (
    AgentScope,
    KNOWN_REQUEST_SCOPES,
    normalize_scopes,
)
from src.application.services.mcp.grant_context import GrantContext

#: Scope strings this resource server recognises in a request. Broader than
#: ``ALL_SCOPES`` by the request markers (``offline_access``); unknown values are
#: refused rather than silently narrowed.
_KNOWN_SCOPE_VALUES = frozenset(KNOWN_REQUEST_SCOPES)


def hash_secret(value: str) -> str:
    """SHA-256 hex digest of a credential, for storage.

    SHA-256 (not bcrypt) is correct here: these are 256-bit random values, not
    user-chosen passwords, so there is no dictionary to attack and the lookup
    must stay a fast unique-index hit. Shared with the download-capability
    module so both sides of a token hash agree.
    """
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class GrantScopeRepositoryPort(Protocol):
    """The transform-owned folder binding store (see its SQL adapter)."""

    async def get(self, grant_id: str) -> GrantContext | None: ...

    async def list_for_user(self, user_id: int) -> list[GrantContext]: ...


class MCPAccessService:
    """Resource-server policy: scope helpers plus the local grant binding."""

    def __init__(
        self,
        *,
        repository: GrantScopeRepositoryPort,
        resource_url: str = "",
        access_token_ttl_minutes: int = 60,
        refresh_token_ttl_days: int = 30,
        authorization_code_ttl_minutes: int = 5,
        grantable_scopes: Iterable[AgentScope] = (),
        clock: object | None = None,
    ) -> None:
        # The TTL/clock arguments are accepted for constructor compatibility with
        # the existing request-scoped dependency wiring; they are no longer used
        # because identity mints and expires tokens. Kept rather than removed so
        # `get_mcp_access_service` needs no change in this workstream.
        self._repository = repository
        self._resource = resource_url.rstrip("/")
        self._grantable = tuple(grantable_scopes)

    # ------------------------------------------------------------------
    # Local grant binding
    # ------------------------------------------------------------------

    async def load_grant_context(self, grant_id: str) -> GrantContext | None:
        """The folder/history binding for ``grant_id``, or ``None`` if unbound."""
        if not grant_id:
            return None
        return await self._repository.get(grant_id)

    async def list_grant_contexts(self, user_id: int) -> list[GrantContext]:
        """Every binding owned by ``user_id`` (for the Files-page badge)."""
        return await self._repository.list_for_user(user_id)

    # ------------------------------------------------------------------
    # Scope helpers
    # ------------------------------------------------------------------

    def resolve_scopes(
        self, requested: Iterable[str] | None, client_scope: str | None = None
    ) -> tuple[AgentScope, ...]:
        """Reduce raw request scopes to the capabilities this server grants.

        Fails closed on anything outside the recognised request vocabulary, and
        never yields a request marker (``offline_access``) as a capability.
        The result is intersected with ``client_scope`` when identity supplies
        the client's registered scope, so a client cannot exercise more than it
        registered for.
        """
        raw = [value.strip() for value in (requested or ()) if value and value.strip()]
        unknown = [value for value in raw if value not in _KNOWN_SCOPE_VALUES]
        if unknown:
            raise ValueError(f"Unknown scope(s): {', '.join(sorted(unknown))}")
        scopes = normalize_scopes(raw)
        if client_scope:
            allowed = {value for value in client_scope.split() if value}
            scopes = tuple(scope for scope in scopes if scope.value in allowed)
        if self._grantable:
            grantable = set(self._grantable)
            scopes = tuple(scope for scope in scopes if scope in grantable)
        return scopes

    def validate_resource(self, resource: str | None) -> str:
        """Bind a request to this server's RFC 8707 resource identifier.

        An omitted value is accepted and bound to ours; a different one is
        refused, so a token minted for another audience cannot be smuggled in.
        """
        if not resource or not resource.strip():
            return self._resource
        candidate = resource.strip().rstrip("/")
        if self._resource and candidate != self._resource:
            raise ValueError(f"Resource {resource!r} is not this server.")
        return self._resource or candidate


__all__ = [
    "FolderAccess",
    "GrantScopeRepositoryPort",
    "HistoryScope",
    "MCPAccessService",
]
