"""SQLAlchemy repository for the transform-owned MCP folder binding.

One row per ``grant_id`` in ``mcp_grant_folder_scope``. The operations are the
three the internal (identity -> transform) endpoints need, all **idempotent** so
a retried callback is harmless:

* :meth:`get` — load a binding for an MCP request (the hot path). Returns ``None``
  for an unknown grant, which the caller turns into the fail-closed default.
* :meth:`upsert` — persist the folder/history choice made on the consent screen.
  Re-consent replaces the binding outright; it never merges, so removing a
  restriction actually removes it.
* :meth:`delete` — drop the binding on revocation / account purge. Deleting a
  missing row is a no-op, so a repeated callback still succeeds.
"""

from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.services.mcp.grant_context import GrantContext
from src.domain.security.value_object.agent_access_scope import FolderAccess, HistoryScope
from src.infrastructure.database.models.mcp_grant_scope import McpGrantFolderScopeModel


class SQLMCPGrantScopeRepository:
    """Persists and reads ``mcp_grant_folder_scope`` rows."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def get(self, grant_id: str) -> GrantContext | None:
        """Load the binding for ``grant_id``, or ``None`` when there is none."""
        if not grant_id:
            return None
        row = await self._session.get(McpGrantFolderScopeModel, grant_id)
        return self._to_context(row)

    async def list_for_user(self, user_id: int) -> list[GrantContext]:
        """Every binding owned by ``user_id``, newest first."""
        result = await self._session.execute(
            select(McpGrantFolderScopeModel)
            .where(McpGrantFolderScopeModel.user_id == user_id)
            .order_by(McpGrantFolderScopeModel.updated_at.desc())
        )
        contexts = [self._to_context(row) for row in result.scalars().all()]
        return [context for context in contexts if context is not None]

    async def upsert(
        self,
        *,
        grant_id: str,
        user_id: int,
        folder_access: FolderAccess,
        folder_id: str | None,
        history_scope: HistoryScope,
    ) -> GrantContext:
        """Insert or replace the binding for ``grant_id``. Idempotent.

        ``folder_id`` is stored only for a ``FOLDER`` binding. A supplied folder
        id on an ``ALL`` binding is discarded so a caller cannot record a folder
        while claiming unrestricted access (the same rule the consent screen
        applies).
        """
        stored_folder_id = folder_id if folder_access is FolderAccess.FOLDER else None
        row = await self._session.get(McpGrantFolderScopeModel, grant_id)
        if row is None:
            row = McpGrantFolderScopeModel(
                grant_id=grant_id,
                user_id=user_id,
                folder_access=folder_access.value,
                folder_id=stored_folder_id,
                history_scope=history_scope.value,
                updated_at=datetime.now(UTC),
            )
            self._session.add(row)
        else:
            row.user_id = user_id
            row.folder_access = folder_access.value
            row.folder_id = stored_folder_id
            row.history_scope = history_scope.value
            row.updated_at = datetime.now(UTC)
        await self._session.commit()
        return self._to_context(row)  # type: ignore[return-value]

    async def delete(self, grant_id: str) -> bool:
        """Remove the binding for ``grant_id``. Idempotent.

        Returns whether a row was actually removed; the caller does not depend
        on it, because a repeated delete must still answer success.
        """
        if not grant_id:
            return False
        result = await self._session.execute(
            delete(McpGrantFolderScopeModel).where(
                McpGrantFolderScopeModel.grant_id == grant_id
            )
        )
        await self._session.commit()
        return bool(result.rowcount)  # type: ignore[attr-defined]

    @staticmethod
    def _to_context(row: McpGrantFolderScopeModel | None) -> GrantContext | None:
        if row is None:
            return None
        return GrantContext.from_binding(
            grant_id=row.grant_id,
            user_id=row.user_id,
            folder_access=row.folder_access,
            folder_id=row.folder_id,
            history_scope=row.history_scope,
        )
