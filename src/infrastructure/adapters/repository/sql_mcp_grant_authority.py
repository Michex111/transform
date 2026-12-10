"""The combined authority behind one MCP grant: identity + transform.

An MCP call needs two facts that live in two places after the split:

* **identity** owns the grant — its client, subject, scope set and lifecycle.
  ``oauth_grants`` is read through the read-only projection in
  :mod:`sql_oauth_grant_read_repo` (transform never writes it).
* **transform** owns the folder/history binding in ``mcp_grant_folder_scope``.

This adapter joins them by ``grant_id`` into one object so the tool layer and the
upload/download capabilities do not each re-implement the join — which is exactly
how one of them would drift into reading a missing half as "unrestricted".

Failure is always toward **less** access: a grant that is missing from either
side, or whose binding belongs to a different user, yields ``None``. Callers turn
that into the fail-closed default (``FOLDER`` with no folder) plus a reconnect
sentence.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.security.value_object.agent_access_scope import FolderAccess, HistoryScope
from src.domain.security.value_object.agent_scope import AgentScope, covers, normalize_scopes
from src.infrastructure.adapters.repository.sql_mcp_grant_scope_repo import (
    SQLMCPGrantScopeRepository,
)
from src.infrastructure.adapters.repository.sql_oauth_grant_read_repo import (
    SQLOAuthGrantReadRepository,
)

#: The only status identity treats as usable. Anything else — PAUSED, REVOKED or
#: a value this build does not know — is refused.
ACTIVE_GRANT_STATUS = "ACTIVE"


@dataclass(frozen=True)
class GrantAuthority:
    """One grant as both services describe it right now."""

    id: str
    user_id: int
    client_id: str
    scopes: tuple[AgentScope, ...]
    status: str
    folder_access: FolderAccess = FolderAccess.FOLDER
    folder_id: str | None = None
    history_scope: HistoryScope = HistoryScope.AGENT

    def is_active(self) -> bool:
        return self.status == ACTIVE_GRANT_STATUS

    def covers(self, scope: AgentScope) -> bool:
        return covers(self.scopes, scope)


class SQLMcpGrantAuthorityRepository:
    """Read-only join of the identity grant and the transform folder binding."""

    def __init__(self, session: AsyncSession) -> None:
        self._grants = SQLOAuthGrantReadRepository(session)
        self._bindings = SQLMCPGrantScopeRepository(session=session)

    async def get_grant(self, grant_id: str) -> GrantAuthority | None:
        """The grant behind ``grant_id``, or ``None`` when it cannot be loaded."""
        if not grant_id:
            return None
        view = await self._grants.get_grant(grant_id)
        if view is None:
            # Revoked grants are deleted from identity's table, so an unknown id
            # is a denial rather than an unconstrained call.
            return None
        binding = await self._bindings.get(grant_id)
        if binding is None:
            # A grant with no local binding has no folder scope transform can
            # enforce; treating that as "no restriction" would widen access at
            # the moment the policy became unreadable.
            return None
        if binding.user_id != view.user_id:
            return None
        return GrantAuthority(
            id=view.id,
            user_id=view.user_id,
            client_id=view.client_id,
            scopes=normalize_scopes(view.scopes),
            status=view.status,
            folder_access=binding.folder_access,
            folder_id=binding.folder_id,
            history_scope=binding.history_scope,
        )


__all__ = ["ACTIVE_GRANT_STATUS", "GrantAuthority", "SQLMcpGrantAuthorityRepository"]
