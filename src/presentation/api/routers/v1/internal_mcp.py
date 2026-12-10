"""Internal (identity -> transform) folder-scope endpoints.

These are called by the identity service, never by the gateway and never by a
browser. They are protected by a shared ``X-Internal-Token`` compared in constant
time; if the token is not configured, every request is denied.

Why the calls exist: identity owns the MCP grant and its consent screen, but only
transform knows what a ``folder_id`` is. During consent identity asks transform
for the user's root folders, then tells transform which folder (and history
scope) the approved grant should be bound to. On revocation it tells transform to
drop the binding. All three operations are **idempotent**, so identity can retry
safely.
"""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.services.files.service import FileService
from src.domain.security.value_object.agent_access_scope import (
    FolderAccess,
    HistoryScope,
    coerce_folder_access,
    coerce_history_scope,
)
from src.infrastructure.adapters.repository.sql_mcp_grant_scope_repo import (
    SQLMCPGrantScopeRepository,
)
from src.infrastructure.database.session import get_db_session
from src.presentation.api.dependencies.service_dependencies import get_file_service

router = APIRouter(prefix="/internal/mcp", tags=["internal"], include_in_schema=False)


def _configured_internal_token() -> str | None:
    """The real ``INTERNAL_TOKEN`` value.

    ``INTERNAL_TOKEN`` is a ``SecretStr``; ``str()`` on it yields the masked
    ``"**********"`` rather than the secret, which would both reject the genuine
    caller and accept that literal string from anyone. Unwrap it explicitly.
    """
    from src.infrastructure.config.settings import get_settings

    value = get_settings().INTERNAL_TOKEN
    if value is None:
        return None
    unwrapped = value.get_secret_value().strip()
    return unwrapped or None


def _require_internal_token(
    x_internal_token: Annotated[str | None, Header(alias="X-Internal-Token")] = None,
) -> None:
    """Deny unless the caller presents the configured internal token."""
    expected = _configured_internal_token()
    if not expected:
        # Unset is a misconfiguration, never a reason to allow access.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authorized",
        )
    if x_internal_token is None or not hmac.compare_digest(x_internal_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authorized",
        )


InternalAuth = Annotated[None, Depends(_require_internal_token)]
Db = Annotated[AsyncSession, Depends(get_db_session)]
Files = Annotated[FileService, Depends(get_file_service)]

#: Enough root folders to populate the consent picker without turning the call
#: into an unbounded scan of a very large Drive.
_MAX_ROOT_FOLDERS = 200


class FolderSummary(BaseModel):
    id: str
    name: str


class FolderListResponse(BaseModel):
    folders: list[FolderSummary] = Field(default_factory=list)


class FolderScopeResponse(BaseModel):
    grant_id: str
    user_id: int
    folder_access: str
    folder_id: str | None = None
    history_scope: str


class FolderScopeRequest(BaseModel):
    """The binding identity wants transform to store for a grant."""

    user_id: int
    folder_access: str = FolderAccess.ALL.value
    folder_id: str | None = Field(default=None, max_length=64)
    history_scope: str = HistoryScope.AGENT.value


@router.get("/folders", response_model=FolderListResponse)
async def list_user_folders(
    user_id: int,
    _auth: InternalAuth,
    files: Files,
) -> FolderListResponse:
    """The user's root folders, for the hosted consent picker."""
    rows, _total = await files.list_root_folders(
        user_id, offset=0, limit=_MAX_ROOT_FOLDERS
    )
    return FolderListResponse(
        folders=[FolderSummary(id=folder.id, name=folder.name) for folder in rows]
    )


@router.get("/grants/{grant_id}/folder-scope", response_model=FolderScopeResponse)
async def get_grant_folder_scope(
    grant_id: str,
    _auth: InternalAuth,
    db: Db,
) -> FolderScopeResponse:
    """The stored binding, for identity's connected-apps list."""
    binding = await SQLMCPGrantScopeRepository(session=db).get(grant_id)
    if binding is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return FolderScopeResponse(
        grant_id=binding.grant_id,
        user_id=binding.user_id,
        folder_access=(
            binding.folder_access.value
            if hasattr(binding.folder_access, "value")
            else str(binding.folder_access)
        ),
        folder_id=binding.folder_id,
        history_scope=(
            binding.history_scope.value
            if hasattr(binding.history_scope, "value")
            else str(binding.history_scope)
        ),
    )


@router.put("/grants/{grant_id}/folder-scope", status_code=status.HTTP_204_NO_CONTENT)
async def set_grant_folder_scope(
    grant_id: str,
    body: FolderScopeRequest,
    _auth: InternalAuth,
    db: Db,
) -> Response:
    """Upsert a grant's folder/history binding. Idempotent.

    A ``FOLDER`` binding must name a folder; storing one without would leave an
    unusable binding that denies every call. Rejecting it here surfaces the
    mistake to identity instead of silently confining the agent to nothing.
    """
    folder_access = coerce_folder_access(body.folder_access)
    history_scope = coerce_history_scope(body.history_scope)
    if folder_access is FolderAccess.FOLDER and not body.folder_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="folder_id is required for folder_access=FOLDER",
        )
    repository = SQLMCPGrantScopeRepository(session=db)
    await repository.upsert(
        grant_id=grant_id,
        user_id=body.user_id,
        folder_access=folder_access,
        folder_id=body.folder_id,
        history_scope=history_scope,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/grants/{grant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_grant_folder_scope(
    grant_id: str,
    _auth: InternalAuth,
    db: Db,
) -> Response:
    """Remove a grant's local binding on revocation. Idempotent."""
    await SQLMCPGrantScopeRepository(session=db).delete(grant_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
