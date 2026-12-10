"""Tests for the split MCP grant model: identity scopes + local folder binding.

These cover the security-critical half of the split:

* the remote verifier maps identity introspection into the SDK ``AccessToken``
  and carries ``grant_id``/``sub`` in claims;
* a ``GrantContext`` fails closed (a ``FOLDER`` binding with no folder denies);
* the SQL folder-scope repository is idempotent and scoped by grant id.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

import jwt
import pytest
import pytest_asyncio

# The repository is importable as `src.…` only from the project root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from transform_identity_client import IntrospectionClient  # noqa: E402
from transform_identity_client.models import IntrospectionResult  # noqa: E402

from src.application.services.mcp.grant_context import GrantContext  # noqa: E402
from src.domain.security.value_object.agent_access_scope import (  # noqa: E402
    FolderAccess,
    HistoryScope,
    folder_scope_is_usable,
)
from src.infrastructure.adapters.repository.sql_mcp_grant_scope_repo import (  # noqa: E402
    SQLMCPGrantScopeRepository,
)
from src.infrastructure.adapters.security.identity_token_verifier import (  # noqa: E402
    IdentityTokenVerifier,
)
from src.infrastructure.database.session import Base  # noqa: E402


class _FakeIntrospection:
    def __init__(self, result: IntrospectionResult) -> None:
        self._result = result
        self.calls = 0

    async def introspect_token(self, token: str, token_type_hint: str = "access_token"):
        self.calls += 1
        return self._result


def _token(**claims) -> str:
    payload = {"sub": "42", "client_id": "claude", "aud": "transform-mcp", **claims}
    return jwt.encode(payload, "test-secret-" * 4, algorithm="HS256")


# ---------------------------------------------------------------------------
# GrantContext
# ---------------------------------------------------------------------------


def test_folder_binding_without_folder_is_unusable() -> None:
    context = GrantContext.from_binding(
        grant_id="g1",
        user_id=7,
        folder_access="FOLDER",
        folder_id=None,
    )
    assert context.folder_access is FolderAccess.FOLDER
    assert context.folder_scope_is_usable() is False
    assert folder_scope_is_usable(context.folder_access, context.folder_id) is False


def test_deny_all_fails_closed() -> None:
    context = GrantContext.deny_all(grant_id="g1", user_id=7)
    assert context.folder_access is FolderAccess.FOLDER
    assert context.folder_id is None
    assert context.folder_scope_is_usable() is False


def test_unknown_folder_access_value_coerces_to_restricted() -> None:
    context = GrantContext.from_binding(
        grant_id="g1",
        user_id=7,
        folder_access="SOMETHING_NEW",
        folder_id="folder-1",
        history_scope="SOMETHING_NEW",
    )
    assert context.folder_access is FolderAccess.FOLDER
    assert context.history_scope is HistoryScope.AGENT


def test_all_folder_access_is_usable_without_folder() -> None:
    context = GrantContext.from_binding(
        grant_id="g1", user_id=7, folder_access="ALL", folder_id=None
    )
    assert context.is_folder_restricted() is False
    assert context.folder_scope_is_usable() is True


# ---------------------------------------------------------------------------
# Repository
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db_session:
        yield db_session
    await engine.dispose()


@pytest.mark.asyncio
async def test_unknown_grant_has_no_context(session) -> None:
    repository = SQLMCPGrantScopeRepository(session=session)
    assert await repository.get("missing") is None


@pytest.mark.asyncio
async def test_upsert_is_idempotent_and_deletes(session) -> None:
    repository = SQLMCPGrantScopeRepository(session=session)

    await repository.upsert(
        grant_id="g1",
        user_id=7,
        folder_access=FolderAccess.FOLDER,
        folder_id="folder-a",
        history_scope=HistoryScope.AGENT,
    )
    stored = await repository.get("g1")
    assert stored is not None
    assert stored.user_id == 7
    assert stored.folder_access is FolderAccess.FOLDER
    assert stored.folder_id == "folder-a"

    # Re-consent replaces the binding (never merges): moving to ALL must clear
    # the folder, and a second identical call must not create a duplicate row.
    await repository.upsert(
        grant_id="g1",
        user_id=7,
        folder_access=FolderAccess.ALL,
        folder_id="folder-a",
        history_scope=HistoryScope.ALL,
    )
    stored = await repository.get("g1")
    assert stored is not None
    assert stored.folder_access is FolderAccess.ALL
    assert stored.folder_id is None
    assert stored.history_scope is HistoryScope.ALL

    await repository.upsert(
        grant_id="g1",
        user_id=7,
        folder_access=FolderAccess.ALL,
        folder_id=None,
        history_scope=HistoryScope.ALL,
    )
    assert len(await repository.list_for_user(7)) == 1

    assert await repository.delete("g1") is True
    assert await repository.get("g1") is None
    # Redundant delete is still a success (idempotent).
    assert await repository.delete("g1") is False


@pytest.mark.asyncio
async def test_list_for_user_is_scoped(session) -> None:
    repository = SQLMCPGrantScopeRepository(session=session)
    await repository.upsert(
        grant_id="a", user_id=1, folder_access=FolderAccess.ALL,
        folder_id=None, history_scope=HistoryScope.AGENT,
    )
    await repository.upsert(
        grant_id="b", user_id=2, folder_access=FolderAccess.ALL,
        folder_id=None, history_scope=HistoryScope.AGENT,
    )
    contexts = await repository.list_for_user(1)
    assert [context.grant_id for context in contexts] == ["a"]


# ---------------------------------------------------------------------------
# Identity token verifier
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verifier_maps_introspection_and_carries_grant_id() -> None:
    introspection = _FakeIntrospection(
        IntrospectionResult(
            active=True,
            subject="42",
            scopes=frozenset({"documents.read", "documents.convert"}),
            expires_at=1_900_000_000,
        )
    )
    verifier = IdentityTokenVerifier(
        introspection_client=cast(IntrospectionClient, introspection),
        resource_url="https://api.example/mcp",
        accepted_audiences=("transform-mcp",),
    )
    token = _token(grant_id="grant-123", aud="transform-mcp")

    access = await verifier.verify_token(token)
    assert access is not None
    assert access.subject == "42"
    assert access.client_id == "claude"
    assert set(access.scopes) == {"documents.read", "documents.convert"}
    assert access.expires_at == 1_900_000_000
    assert access.resource == "https://api.example/mcp"
    assert access.claims is not None
    assert access.claims["grant_id"] == "grant-123"
    assert access.claims["sub"] == "42"


@pytest.mark.asyncio
async def test_verifier_rejects_inactive_token() -> None:
    verifier = IdentityTokenVerifier(
        introspection_client=cast(
            IntrospectionClient, _FakeIntrospection(IntrospectionResult(active=False))
        ),
        resource_url="https://api.example/mcp",
        accepted_audiences=("transform-mcp",),
    )
    assert await verifier.verify_token(_token()) is None


@pytest.mark.asyncio
async def test_verifier_rejects_a_foreign_audience() -> None:
    verifier = IdentityTokenVerifier(
        introspection_client=cast(
            IntrospectionClient,
            _FakeIntrospection(
                IntrospectionResult(
                    active=True, subject="42", scopes=frozenset({"documents.read"})
                )
            ),
        ),
        resource_url="https://api.example/mcp",
        accepted_audiences=("transform-mcp",),
    )
    assert await verifier.verify_token(_token(aud="transform-api")) is None


@pytest.mark.asyncio
async def test_verifier_without_credentials_denies() -> None:
    verifier = IdentityTokenVerifier(
        introspection_client=None,
        resource_url="https://api.example/mcp",
        accepted_audiences=("transform-mcp",),
    )
    assert await verifier.verify_token(_token()) is None
