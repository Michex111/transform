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
from collections.abc import AsyncGenerator
from dataclasses import dataclass

from src.application.services.conversions.service import ConversionService
from src.application.services.billing.credit_service import CreditService
from src.application.services.files.service import FileService
from src.application.services.files.transfer_service import TransferService
from src.application.services.mcp.toolbox import MCPToolBox
from src.application.services.mcp.workspace_tools import MCPWorkspaceTools
from src.application.services.conversions.priority_queue_dispatcher import PriorityQueueDispatcher
from src.application.services.conversions.queue_priority_router import QueuePriorityRouter
from src.domain.security.value_object.agent_access_scope import FolderAccess, HistoryScope
from src.domain.subscriptions.value_object.tier import SubscriptionTier
from src.infrastructure.adapters.repository.sql_conversion_job_repo import (
    SQLConversionJobRepository,
)
from src.infrastructure.adapters.repository.sql_credit_repo import SQLCreditRepository
from src.infrastructure.adapters.repository.sql_mcp_grant_scope_repo import (
    SQLMCPGrantScopeRepository,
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


@dataclass
class MCPServiceScope:
    """The services one MCP tool call runs against, plus the caller's binding."""

    file_service: FileService
    conversion_service: ConversionService
    transfer_service: TransferService
    credit_service: CreditService
    toolbox: MCPToolBox
    tier: SubscriptionTier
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


@contextlib.asynccontextmanager
async def open_mcp_scope(
    user_id: int, grant_id: str | None = None
) -> AsyncGenerator[MCPServiceScope]:
    """Build the per-call service bundle for ``user_id`` and dispose of it.

    ``grant_id`` is the identity-owned grant the access token was issued from,
    carrying the transform-owned folder/history binding. It is loaded here — on
    the same session the services use — so the confinement the tools enforce
    comes from the stored binding rather than from anything the model can
    influence.

    Failure is toward **less** access: a missing ``grant_id``, an unknown grant,
    or a binding that belongs to another account all keep the fail-closed default
    (``FOLDER`` with no folder), which ``folder_scope_is_usable`` refuses outright
    in the toolbox. A token can therefore never inherit a folder from a grant it
    cannot prove it owns.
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
        # defaulting a PRO user to FREE would silently cap their uploads.
        tier = await subscription_repository.get_tier_for_user(user_id)

        folder_access = FolderAccess.FOLDER
        folder_id: str | None = None
        history_scope = HistoryScope.AGENT
        if grant_id:
            context = await SQLMCPGrantScopeRepository(session=session).get(grant_id)
            # ``user_id`` is re-checked here even though the token's subject was
            # already validated: a token must never inherit a binding from a
            # grant belonging to another account, however it was presented.
            if context is not None and context.user_id == user_id and context.is_active:
                folder_access = context.folder_access
                folder_id = context.folder_id
                history_scope = context.history_scope

        # Read-side storage is wrapped so a download returns the file's real
        # bytes: anything the worker stored is at-rest ciphertext, and reading it
        # raw (as this used to) handed agents binary noise instead of their
        # document. Writes pass through unchanged, as uploads are plaintext.
        # See ``DecryptingObjectReader``.
        object_store = DecryptingObjectReader(
            storage=get_minio_download_adapter(),
            encryption_service=get_encryption_service(),
        )
        yield MCPServiceScope(
            file_service=file_service,
            conversion_service=conversion_service,
            transfer_service=transfer_service,
            credit_service=credit_service,
            toolbox=MCPToolBox(
                file_service=file_service,
                conversion_service=conversion_service,
                transfer_service=transfer_service,
                copier=MinioObjectCopier(storage=get_minio_download_adapter()),
                credits=credit_service,
                object_store=object_store,
            ),
            # Built from the same session and the same builders the REST router
            # uses; see ``workspace_dependencies``.
            workspace_tools=MCPWorkspaceTools(
                workspaces=build_workspace_service(session),
                executions=build_execution_service(session),
                default_timeout_seconds=get_settings().WORKSPACE_EXECUTION_TIMEOUT_SECONDS,
            ),
            tier=tier,
            folder_access=folder_access,
            folder_id=folder_id,
            history_scope=history_scope,
        )

