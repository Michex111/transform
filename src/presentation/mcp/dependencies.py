"""Process wiring for the MCP server.

An MCP request does **not** arrive through FastAPI, so the ``Depends``-based
composition in ``presentation/api/dependencies/service_dependencies.py`` cannot
build its services. This module provides the equivalent for that path.

Two deliberate properties:

* **The same adapters and the same services.** Nothing here is MCP-specific at
  the storage, repository or queue level — it composes the identical
  ``FileService`` / ``ConversionService`` / ``TransferService`` the REST API
  uses. That is what makes "MCP cannot do anything the API could not" true by
  construction rather than by discipline.
* **Session lifetime equals request lifetime.** ``open_mcp_scope`` opens one
  ``AsyncSession`` for the duration of a tool call and closes it, exactly like a
  FastAPI request. A cached session would pin a pooled connection open forever
  and leak one user's uncommitted state into the next call.

Everything is exposed through module-level callables that tests can monkeypatch,
because an ASGI sub-application is not reachable from FastAPI's
``dependency_overrides``.
"""

import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from src.application.services.conversions.service import ConversionService
from src.application.services.billing.credit_service import CreditService
from src.application.services.files.service import FileService
from src.application.services.files.transfer_service import TransferService
from src.application.services.mcp.toolbox import MCPToolBox, MCPToolContext
from src.application.services.mcp.upload_capability import MCPUploadCapabilities
from src.application.services.mcp.workspace_tools import MCPWorkspaceTools
from src.application.services.conversions.priority_queue_dispatcher import PriorityQueueDispatcher
from src.application.services.conversions.queue_priority_router import QueuePriorityRouter
from src.domain.security.enitities.mcp_upload_intent import MCPUploadIntent
from src.domain.security.value_object.agent_access_scope import FolderAccess, HistoryScope
from src.domain.security.value_object.agent_scope import AgentScope
from src.domain.subscriptions.value_object.tier import SubscriptionTier
from src.infrastructure.adapters.repository.sql_conversion_job_repo import (
    SQLConversionJobRepository,
)
from src.infrastructure.adapters.repository.sql_credit_repo import SQLCreditRepository
from src.infrastructure.adapters.repository.sql_mcp_grant_authority import (
    SQLMcpGrantAuthorityRepository,
)
from src.infrastructure.adapters.repository.sql_mcp_upload_intent_repo import (
    SQLMCPUploadIntentRepository,
)
from src.infrastructure.adapters.repository.sql_subscription_repo import SQLSubscriptionRepository
from src.infrastructure.adapters.repository.sql_user_file_repo import SQLUserFileRepository
from src.infrastructure.adapters.repository.sql_user_folder_repo import SQLUserFolderRepository
from src.infrastructure.adapters.storage.decrypting_object_reader import (
    DecryptingObjectReader,
)
from src.infrastructure.adapters.storage.object_copier import MinioObjectCopier
from src.infrastructure.config.settings import get_settings
from src.infrastructure.database.session import get_session_factory
from src.presentation.api.dependencies.service_dependencies import (
    get_encryption_service,
    get_job_queue_port,
    get_minio_download_adapter,
    get_minio_url_storage,
    get_session_cache,
    get_transfer_service,
)
from src.presentation.api.dependencies.workspace_dependencies import (
    build_execution_service,
    build_workspace_service,
)


#: What a caller is told when the grant behind a call cannot be trusted. Every
#: tool returns this instead of running with defaults; ``reconnect_required``
#: marks it as actionable rather than a bare error.
GRANT_UNAVAILABLE_MESSAGE = (
    "This connection's authorization could not be verified. "
    "Reconnect the application in Transform to continue."
)


@dataclass
class MCPServiceScope:
    """The services one MCP tool call runs against, plus the caller's binding."""

    file_service: FileService
    conversion_service: ConversionService
    transfer_service: TransferService
    credit_service: CreditService
    toolbox: MCPToolBox
    #: The caller's plan as it was when the scope opened. The resolver below is
    #: what tools use, so a plan changed mid-call is still read once, correctly.
    tier: SubscriptionTier
    #: Resolves the caller's plan on demand: only ``convert_file`` needs it, and
    #: making every tool pay for the query would add a round trip to the 20-odd
    #: calls that never touch credits.
    resolve_tier: Callable[[], Awaitable[SubscriptionTier]] | None = None
    #: Workspace and code-execution tools. Composed from the same application
    #: services the REST API uses, over the same request-scoped session, so an
    #: agent cannot reach a capability the web UI cannot or bypass a rule those
    #: services enforce.
    workspace_tools: MCPWorkspaceTools | None = None
    #: The grant's folder confinement and history scope, threaded from the
    #: transform-owned ``mcp_grant_folder_scope`` binding for this token's
    #: ``grant_id``. Carried here (not read again in the toolbox) so one call has
    #: one consistent view of the binding.
    folder_access: FolderAccess = FolderAccess.FOLDER
    folder_id: str | None = None
    history_scope: HistoryScope = HistoryScope.AGENT
    #: The grant's **current** scopes, from identity's grant record. Read on each
    #: call rather than frozen into the token, so an edit on the Connected-apps
    #: screen takes effect on the agent's next request in both directions.
    scopes: tuple[AgentScope, ...] = ()
    #: Set when the grant could not be loaded or is no longer active. Every tool
    #: must refuse with :data:`GRANT_UNAVAILABLE_MESSAGE` rather than run with
    #: defaults — a missing binding must never be read as "unrestricted".
    authorization_error: str | None = None
    #: The single-use upload capabilities (``create_upload_link`` /
    #: ``get_upload_status``). Composed here so the tool path and the browser
    #: endpoint share one implementation of redemption and completion.
    uploads: MCPUploadCapabilities | None = None


@contextlib.asynccontextmanager
async def open_mcp_scope(
    user_id: int, grant_id: str | None = None
) -> AsyncGenerator[MCPServiceScope]:
    """Build the per-call service bundle for ``user_id`` and dispose of it.

    ``grant_id`` is the identity-owned grant the access token was issued from,
    carrying the transform-owned folder/history binding. Its authority is loaded
    here — on the same session the services use — so the scopes, status and
    confinement the tools enforce come from the stored grant rather than from
    anything the model can influence.

    Failure is toward **less** access: a missing ``grant_id``, an unknown grant,
    a grant with no local binding, or a binding that belongs to another account
    all keep the fail-closed default (``FOLDER`` with no folder), which
    ``folder_scope_is_usable`` refuses outright in the toolbox, and set
    ``authorization_error`` so every tool answers with the reconnect sentence. A
    token can therefore never inherit authority from a grant it cannot prove it
    owns.
    """
    session_factory = get_session_factory()
    async with session_factory() as session:
        file_service = FileService(
            file_repository=SQLUserFileRepository(session=session),
            folder_repository=SQLUserFolderRepository(session=session),
            storage=get_minio_url_storage(),
            subscription_repository=SQLSubscriptionRepository(session=session),
        )
        queue_port = get_job_queue_port()
        conversion_service = ConversionService(
            queue_port=queue_port,
            db_repository=SQLConversionJobRepository(session=session),
            queue_dispatcher=PriorityQueueDispatcher(
                queue_port=queue_port,
                router=QueuePriorityRouter(),
            ),
        )
        subscription_repository = SQLSubscriptionRepository(session=session)
        transfer_service = get_transfer_service(
            storage_port=get_minio_url_storage(),
            cache_port=get_session_cache(),
        )
        credit_service = CreditService(
            credit_repository=SQLCreditRepository(session=session),
            subscription_repository=subscription_repository,
        )
        # The caller's plan decides the per-file cap and which credits are
        # spent, so it must be read from the database rather than defaulted:
        # defaulting a PRO user to FREE would silently cap their uploads. Read
        # eagerly for the scope's ``tier`` and lazily (once, memoised) for the
        # tools, so the calls that never touch credits do not pay for the query.
        tier = await subscription_repository.get_tier_for_user(user_id)
        resolved_tier: SubscriptionTier | None = None

        async def resolve_tier() -> SubscriptionTier:
            nonlocal resolved_tier
            if resolved_tier is None:
                resolved_tier = await subscription_repository.get_tier_for_user(user_id)
            return resolved_tier

        # The authority is identity's grant (status and scopes) joined with the
        # transform-owned folder binding; see ``SQLMcpGrantAuthorityRepository``.
        authority = (
            await SQLMcpGrantAuthorityRepository(session).get_grant(grant_id)
            if grant_id
            else None
        )
        folder_access = FolderAccess.FOLDER
        folder_id: str | None = None
        history_scope = HistoryScope.AGENT
        scopes: tuple[AgentScope, ...] = ()
        authorization_error: str | None = None
        # ``user_id`` is re-checked here even though the token's subject was
        # already validated: a call must never inherit authority from a grant
        # belonging to another account, however it was presented.
        if (
            authority is None
            or authority.user_id != user_id
            or not authority.is_active()
        ):
            authorization_error = GRANT_UNAVAILABLE_MESSAGE
        else:
            folder_access = authority.folder_access
            folder_id = authority.folder_id
            history_scope = authority.history_scope
            scopes = authority.scopes

        # Read-side storage is wrapped so a download returns the file's real
        # bytes: anything the worker stored is at-rest ciphertext, and reading it
        # raw (as this used to) handed agents binary noise instead of their
        # document. Writes pass through unchanged, as uploads are plaintext.
        # See ``DecryptingObjectReader``.
        object_store = DecryptingObjectReader(
            storage=get_minio_download_adapter(),
            encryption_service=get_encryption_service(),
        )
        settings = get_settings()
        toolbox = MCPToolBox(
            file_service=file_service,
            conversion_service=conversion_service,
            transfer_service=transfer_service,
            copier=MinioObjectCopier(storage=get_minio_download_adapter()),
            credits=credit_service,
            object_store=object_store,
            text_page_chars=settings.MCP_TEXT_PAGE_CHARS,
            text_extraction_max_bytes=settings.MCP_TEXT_EXTRACTION_MAX_BYTES,
            attachment_max_bytes=settings.MCP_ATTACHMENT_MAX_BYTES,
        )

        async def start_upload_conversion(intent: MCPUploadIntent) -> dict[str, Any]:
            """Start the conversion a completed upload asked for.

            Uses ``toolbox.convert_file`` — the exact code path the
            ``convert_file`` tool uses — so the origin, ``grant_id``, tier and
            credit spend are identical to an explicit conversion call.
            """
            context = MCPToolContext(
                user_id=intent.user_id,
                scopes=scopes,
                tier_resolver=resolve_tier,
                client_id=intent.client_id,
                grant_id=intent.grant_id,
                folder_access=folder_access,
                folder_id=folder_id,
                history_scope=history_scope,
                authorization_error=authorization_error,
            )
            return await toolbox.convert_file(
                context, intent.file_id or "", intent.target_format or ""
            )

        uploads = MCPUploadCapabilities(
            intents=SQLMCPUploadIntentRepository(session=session),
            # The same authority the tools read: a revoked or narrowed grant
            # also kills a link that is already in the user's hands.
            grants=SQLMcpGrantAuthorityRepository(session),
            files=file_service,
            conversions=conversion_service,
            documents=toolbox,
            secret=settings.SECRET_KEY.get_secret_value(),
            resource_url=settings.mcp_resource_url(),
            max_attachment_bytes=settings.MCP_ATTACHMENT_MAX_BYTES,
            ttl_seconds=settings.MCP_UPLOAD_LINK_TTL_SECONDS,
            start_conversion=start_upload_conversion,
        )
        yield MCPServiceScope(
            file_service=file_service,
            conversion_service=conversion_service,
            transfer_service=transfer_service,
            credit_service=credit_service,
            toolbox=toolbox,
            # Built from the same session and the same builders the REST router
            # uses; see ``workspace_dependencies``. ``documents`` is injected so
            # the Drive<->workspace bridge reuses the folder gate and the normal
            # upload pipeline instead of re-implementing either.
            workspace_tools=MCPWorkspaceTools(
                workspaces=build_workspace_service(session),
                executions=build_execution_service(session),
                default_timeout_seconds=settings.WORKSPACE_EXECUTION_TIMEOUT_SECONDS,
                documents=toolbox,
            ),
            tier=tier,
            resolve_tier=resolve_tier,
            folder_access=folder_access,
            folder_id=folder_id,
            history_scope=history_scope,
            scopes=scopes,
            authorization_error=authorization_error,
            uploads=uploads,
        )

