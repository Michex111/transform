"""Resource-local MCP endpoints.

Identity now owns the OAuth surface: authorization, consent, tokens, connected
applications and the authorization-server metadata. Transform keeps only the two
things that require its own data:

1. **Protected-resource metadata** (RFC 9728) at the canonical origin-root path,
   which advertises **identity** as the authorization server and this server's
   advertised scopes. A ``401`` challenge points here, so it has to be reachable
   from the origin root rather than only inside the mounted MCP sub-app.
2. **Folder access** — the folders a user's active agents are currently confined
   to, read from the transform-owned ``mcp_grant_folder_scope`` table. The Files
   page uses it to badge which folders an agent may work in.

Security notes:

* Every folder scope is read for the *authenticated user only*; there is no
  endpoint that accepts another account's id.
* A binding is only reported when it is usable — a ``FOLDER`` grant whose folder
  has gone missing grants nothing, so it is not advertised as access.
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from src.application.services.mcp.access_service import MCPAccessService
from src.domain.security.value_object.agent_access_scope import (
    FolderAccess,
    folder_scope_is_usable,
)
from src.presentation.api.dependencies.auth_dependencies import CurrentUser
from src.presentation.api.dependencies.service_dependencies import get_mcp_access_service
from src.presentation.mcp.server import build_protected_resource_metadata
from src.presentation.schemas.mcp import FolderAccessEntry, FolderAccessResponse

#: Discovery endpoints are unauthenticated by necessity (a client must be able
#: to read them before it has any credential) and are excluded from the OpenAPI
#: schema, which documents the product API rather than the OAuth surface.
well_known_router = APIRouter(tags=["mcp"], include_in_schema=False)

router = APIRouter(prefix="/api/v1/mcp", tags=["mcp"])

MCPService = Annotated[MCPAccessService, Depends(get_mcp_access_service)]


# ---------------------------------------------------------------------------
# Discovery (RFC 9728)
# ---------------------------------------------------------------------------


@well_known_router.get("/.well-known/oauth-protected-resource", response_model=None)
@well_known_router.get("/.well-known/oauth-protected-resource/mcp", response_model=None)
async def protected_resource_metadata() -> dict:
    """RFC 9728 protected resource metadata for the MCP endpoint.

    Both the bare path and the resource-suffixed path are served: RFC 9728
    defines the suffixed form, and clients that normalise the well-known segment
    to the origin root request the bare one. The payload is identical, so either
    request answers correctly.
    """
    return build_protected_resource_metadata()


# ---------------------------------------------------------------------------
# Folder access
# ---------------------------------------------------------------------------


@router.get("/folder-access", response_model=FolderAccessResponse)
async def list_active_folder_access(
    current_user: CurrentUser, access: MCPService
) -> FolderAccessResponse:
    """Folders currently bound by one of the authenticated user's agents.

    Every binding is read for the *authenticated user only*. Only a usable
    ``FOLDER`` binding is reported — the same condition the toolbox enforces — so
    the badge can never advertise a binding that grants nothing.

    ``client_name`` is empty: connected-application identity is identity-owned, so
    transform has no client display name to attach to a local folder binding.
    """
    contexts = await access.list_grant_contexts(int(current_user.id))
    folders: list[FolderAccessEntry] = []
    for context in contexts:
        if not context.is_active:
            continue
        if context.folder_access is not FolderAccess.FOLDER:
            continue
        if not context.folder_id or not folder_scope_is_usable(
            context.folder_access, context.folder_id
        ):
            continue
        folders.append(
            FolderAccessEntry(
                folder_id=context.folder_id,
                client_name="",
                grant_id=context.grant_id,
            )
        )
    return FolderAccessResponse(folders=folders)
