"""The MCP service scope's binding resolution.

One property matters here: a grant that cannot be trusted must never be read as
"unrestricted". After the identity split the authority behind an MCP call is a
join of identity's grant (status and scopes) and transform's folder binding, and
``FolderAccess.ALL`` means the whole Drive — so an unresolved grant that quietly
kept the defaults would widen a confined agent instead of denying the call.

The resolution lives in ``SQLMcpGrantAuthorityRepository``; this module pins its
fail-closed behaviour against the real SQL adapters.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.domain.security.value_object.agent_access_scope import FolderAccess, HistoryScope
from src.domain.security.value_object.agent_scope import AgentScope
from src.infrastructure.adapters.repository.sql_mcp_grant_authority import (
    SQLMcpGrantAuthorityRepository,
)
from src.infrastructure.adapters.repository.sql_mcp_grant_scope_repo import (
    SQLMCPGrantScopeRepository,
)
from src.infrastructure.database.session import Base

USER = 7
GRANT = "grant-1"


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Identity owns ``oauth_grants``; transform reads a projection of it.
        await conn.execute(
            text(
                "CREATE TABLE oauth_grants ("
                "id VARCHAR(64) PRIMARY KEY, user_id INTEGER, client_id VARCHAR(255), "
                "client_name VARCHAR(255), scopes VARCHAR(255), status VARCHAR(16), "
                "resource VARCHAR(255), created_at DATETIME, last_used_at DATETIME, "
                "paused_at DATETIME, revoked_at DATETIME)"
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db_session:
        yield db_session
    await engine.dispose()


async def _grant_row(
    session,
    *,
    grant_id: str = GRANT,
    user_id: int = USER,
    scopes: str = "documents.read",
    status: str = "ACTIVE",
) -> None:
    await session.execute(
        text(
            "INSERT INTO oauth_grants (id, user_id, client_id, client_name, scopes, status) "
            "VALUES (:id, :user_id, 'client-1', 'Agent', :scopes, :status)"
        ),
        {"id": grant_id, "user_id": user_id, "scopes": scopes, "status": status},
    )
    await session.commit()


async def _binding(
    session,
    *,
    grant_id: str = GRANT,
    user_id: int = USER,
    folder_access: FolderAccess = FolderAccess.FOLDER,
    folder_id: str | None = "folder-1",
) -> None:
    await SQLMCPGrantScopeRepository(session=session).upsert(
        grant_id=grant_id,
        user_id=user_id,
        folder_access=folder_access,
        folder_id=folder_id,
        history_scope=HistoryScope.AGENT,
    )


@pytest.mark.asyncio
async def test_a_matching_grant_supplies_its_binding(session) -> None:
    await _grant_row(session)
    await _binding(session)

    authority = await SQLMcpGrantAuthorityRepository(session).get_grant(GRANT)

    assert authority is not None
    assert authority.user_id == USER
    assert authority.is_active() is True
    assert authority.folder_access is FolderAccess.FOLDER
    assert authority.folder_id == "folder-1"
    assert authority.history_scope is HistoryScope.AGENT
    assert authority.covers(AgentScope.DOCUMENTS_READ) is True
    assert authority.covers(AgentScope.DOCUMENTS_DELETE) is False


@pytest.mark.asyncio
async def test_a_missing_grant_is_refused_rather_than_widened(session) -> None:
    # No identity row and no binding: the caller must deny, never default to
    # whole-Drive.
    assert await SQLMcpGrantAuthorityRepository(session).get_grant(GRANT) is None


@pytest.mark.asyncio
async def test_a_grant_without_a_folder_binding_is_refused(session) -> None:
    """A grant whose folder policy cannot be read is not "unrestricted"."""

    await _grant_row(session)
    assert await SQLMcpGrantAuthorityRepository(session).get_grant(GRANT) is None


@pytest.mark.asyncio
async def test_a_binding_without_its_identity_grant_is_refused(session) -> None:
    await _binding(session)
    assert await SQLMcpGrantAuthorityRepository(session).get_grant(GRANT) is None


@pytest.mark.asyncio
async def test_another_users_binding_is_refused(session) -> None:
    """A token must never inherit a folder from an account it cannot prove."""

    await _grant_row(session)
    await _binding(session, user_id=USER + 1)
    assert await SQLMcpGrantAuthorityRepository(session).get_grant(GRANT) is None


@pytest.mark.asyncio
async def test_a_paused_grant_loads_but_is_not_active(session) -> None:
    """Pausing is identity's decision; the authority reports it and the tool denies."""

    await _grant_row(session, status="PAUSED")
    await _binding(session)
    authority = await SQLMcpGrantAuthorityRepository(session).get_grant(GRANT)
    assert authority is not None
    assert authority.is_active() is False


@pytest.mark.asyncio
async def test_a_narrowed_grant_no_longer_covers_the_old_scope(session) -> None:
    await _grant_row(session, scopes="documents.convert")
    await _binding(session, folder_access=FolderAccess.ALL, folder_id=None)
    authority = await SQLMcpGrantAuthorityRepository(session).get_grant(GRANT)
    assert authority is not None
    assert authority.covers(AgentScope.DOCUMENTS_READ) is False
    assert authority.covers(AgentScope.DOCUMENTS_CONVERT) is True
