"""Read-only view of identity-owned OAuth grants.

The developer activity dashboard needs the human-readable connection list, but
grants are written by transform-identity. This adapter therefore projects only
the columns it reads, using a lightweight SQLAlchemy table rather than the
identity ORM model: it can never write, and it survives the
``mcp_agent_grants`` -> ``oauth_grants`` rename.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import column, or_, select, table
from sqlalchemy.ext.asyncio import AsyncSession

_OAUTH_GRANTS = table(
    "oauth_grants",
    column("id"),
    column("user_id"),
    column("client_id"),
    column("client_name"),
    column("scopes"),
    column("status"),
    column("resource"),
    column("created_at"),
    column("last_used_at"),
    column("paused_at"),
    column("revoked_at"),
)


@dataclass(frozen=True)
class GrantView:
    id: str
    user_id: int
    client_id: str
    client_name: str
    scopes: tuple[str, ...]
    status: str
    resource: str | None
    created_at: datetime | None
    last_used_at: datetime | None
    paused_at: datetime | None
    revoked_at: datetime | None


class SQLOAuthGrantReadRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_grants(self, user_id: int) -> list[GrantView]:
        result = await self._session.execute(
            select(_OAUTH_GRANTS)
            .where(_OAUTH_GRANTS.c.user_id == user_id)
            .order_by(_OAUTH_GRANTS.c.created_at.desc())
        )
        return [self._to_view(row) for row in result.mappings()]

    async def get_grant(self, grant_id: str) -> GrantView | None:
        result = await self._session.execute(
            select(_OAUTH_GRANTS).where(_OAUTH_GRANTS.c.id == grant_id)
        )
        row = result.mappings().first()
        return self._to_view(row) if row is not None else None

    async def get_active_grant_for_user(self, user_id: int) -> GrantView | None:
        result = await self._session.execute(
            select(_OAUTH_GRANTS)
            .where(
                _OAUTH_GRANTS.c.user_id == user_id,
                _OAUTH_GRANTS.c.status == "ACTIVE",
            )
            .order_by(_OAUTH_GRANTS.c.created_at.desc())
            .limit(1)
        )
        row = result.mappings().first()
        return self._to_view(row) if row is not None else None

    @staticmethod
    def _to_view(row) -> GrantView:
        return GrantView(
            id=str(row["id"]),
            user_id=int(row["user_id"]),
            client_id=str(row["client_id"]),
            client_name=str(row["client_name"]),
            scopes=tuple(value for value in (row["scopes"] or "").split() if value),
            status=str(row["status"]),
            resource=row["resource"],
            created_at=row["created_at"],
            last_used_at=row["last_used_at"],
            paused_at=row["paused_at"],
            revoked_at=row["revoked_at"],
        )
