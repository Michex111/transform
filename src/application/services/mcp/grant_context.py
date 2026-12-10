"""The resource-local authority behind one MCP tool call.

A :class:`GrantContext` is the intersection of two authorities:

* **identity** owns the grant: who consented, which OAuth ``scopes`` it holds
  and whether it is still active. The verifier reads that from introspection and
  puts the grant id on the access token.
* **transform** owns the folder binding: how far into the user's Drive the agent
  reaches (``folder_access``/``folder_id``) and how much conversion history it
  may read (``history_scope``). That is what this dataclass carries, loaded from
  ``mcp_grant_folder_scope`` by ``grant_id``.

Keeping the two apart is the point of the split: identity can revoke a grant
without knowing what a "folder" is, and transform can enforce folder confinement
without owning consent, tokens or clients.

Failure is always toward *less* access. A ``FOLDER`` binding with no folder id
is unusable and denied by the toolbox; an unknown grant yields no context at all,
which the caller turns into the same denies-everything default.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.domain.security.value_object.agent_access_scope import (
    FolderAccess,
    HistoryScope,
    coerce_folder_access,
    coerce_history_scope,
    folder_scope_is_usable,
    is_folder_restricted,
)

#: The only grant status transform can enforce locally. Identity is the
#: authority for pause/revocation, surfaced through introspection; a locally
#: stored binding is considered active unless its row is removed.
GRANT_STATUS_ACTIVE = "ACTIVE"


@dataclass(frozen=True)
class GrantContext:
    """The verified grant id plus the folder/history binding transform enforces."""

    grant_id: str
    user_id: int
    #: Scope strings carried by the token (from introspection). Informational
    #: here — tool authorization reads the token's scopes directly — but present
    #: so a caller can render or audit the authority behind a call.
    scopes: tuple[str, ...] = ()
    folder_access: FolderAccess = FolderAccess.FOLDER
    folder_id: str | None = None
    history_scope: HistoryScope = HistoryScope.AGENT
    status: str = GRANT_STATUS_ACTIVE

    @classmethod
    def from_binding(
        cls,
        *,
        grant_id: str,
        user_id: int,
        folder_access: object = FolderAccess.FOLDER,
        folder_id: str | None = None,
        history_scope: object = HistoryScope.AGENT,
        scopes: tuple[str, ...] = (),
        status: str = GRANT_STATUS_ACTIVE,
    ) -> GrantContext:
        """Build a context, coercing stored values **toward** the safe reading.

        ``coerce_folder_access`` maps an unparseable value to ``FOLDER`` (which
        without a folder grants nothing) and ``coerce_history_scope`` maps one to
        ``AGENT`` (agent-only history). Neither can widen access.
        """
        return cls(
            grant_id=grant_id,
            user_id=user_id,
            scopes=scopes,
            folder_access=coerce_folder_access(folder_access),
            folder_id=folder_id,
            history_scope=coerce_history_scope(history_scope),
            status=status,
        )

    @classmethod
    def deny_all(cls, *, grant_id: str, user_id: int) -> GrantContext:
        """The fail-closed context used when no local binding can be trusted.

        A ``FOLDER`` binding with no folder is refused outright by
        ``folder_scope_is_usable``, so this denies every Drive-scoped tool while
        still carrying the (unverified) ids for logging.
        """
        return cls(
            grant_id=grant_id,
            user_id=user_id,
            folder_access=FolderAccess.FOLDER,
            folder_id=None,
            history_scope=HistoryScope.AGENT,
        )

    @property
    def is_active(self) -> bool:
        """Whether transform should honour this binding."""
        return self.status == GRANT_STATUS_ACTIVE

    def is_folder_restricted(self) -> bool:
        """Whether every operation must be proven to sit inside a folder."""
        return is_folder_restricted(self.folder_access, self.folder_id)

    def folder_scope_is_usable(self) -> bool:
        """Whether the folder binding can actually be enforced.

        ``False`` for a ``FOLDER`` grant whose folder is missing — the toolbox
        denies in that case rather than promoting the agent to full-Drive.
        """
        return folder_scope_is_usable(self.folder_access, self.folder_id)
