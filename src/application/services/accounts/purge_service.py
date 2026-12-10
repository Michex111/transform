"""Idempotent purge of the transform-owned rows for an identity account.

``transform-identity`` owns ``users``, ``api_keys`` and the OAuth tables. Before
it deletes a user it calls this service (through ``POST
/internal/accounts/{user_id}/purge``) to remove everything transform owns.

The purge is intentionally a set of scoped ``DELETE`` statements rather than a
row-at-a-time walk: an account can own thousands of jobs and files, and a loop
would hold the deletion transaction open for an unbounded time. Every statement
is idempotent, so a retry after a partial failure (or a second call) is safe.

Blob objects in bucket storage are **not** touched here. They are reclaimed by
the cleanup worker on its normal retention sweep; deleting an unbounded number
of objects synchronously would keep the user (and identity) waiting and leave
references half-removed if it failed.
"""

from __future__ import annotations

import importlib
import logging

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database.models import (
    ConversionJobModel,
    CreditTransactionModel,
    MonthlyCreditModel,
    UserFileModel,
    UserFolderModel,
    UserSubscriptionModel,
)
from src.infrastructure.database.models.user_quota import UserQuotaModel
from src.infrastructure.database.models.user_settings import UserSettingsModel

logger = logging.getLogger(__name__)

#: Attribute names a future ``mcp_grant_folder_scope`` model might use for the
#: owning user. The model is owned by the MCP workstream; this service only
#: includes it when present and scopable.
_GRANT_SCOPE_MODEL_NAMES = (
    "MCPGrantFolderScopeModel",
    "McpGrantFolderScopeModel",
    "GrantFolderScopeModel",
)
_GRANT_SCOPE_OWNER_COLUMNS = ("user_id", "owner_id")


def _mcp_folder_scope_model() -> type | None:
    """The MCP folder-scope model, when this deployment has it.

    Imported lazily (and tolerantly) because the table is created in a later
    migration by the MCP workstream. A purge that ran before that migration must
    still succeed rather than raising ``ImportError``.
    """
    try:
        module = importlib.import_module(
            "src.infrastructure.database.models.mcp_grant_scope"
        )
    except ImportError:
        return None
    for name in _GRANT_SCOPE_MODEL_NAMES:
        model = getattr(module, name, None)
        if model is not None:
            return model
    return None


def owned_row_deletes(user_id: int) -> list:
    """The scoped ``DELETE`` statements that remove transform-owned rows.

    Order is children-before-parents: ``user_files`` references
    ``user_folders`` and is removed first so the FK's ``SET NULL`` never has to
    run. ``monthly_credits`` is keyed by a string ``owner_id``
    (``str(user_id)``), the one table that is not a plain ``user_id`` column.

    ``api_keys`` is deliberately absent: identity owns it and deletes it after
    this purge succeeds.
    """
    statements: list = [
        delete(ConversionJobModel).where(ConversionJobModel.user_id == user_id),
        delete(UserFileModel).where(UserFileModel.user_id == user_id),
        delete(UserFolderModel).where(UserFolderModel.user_id == user_id),
        delete(CreditTransactionModel).where(CreditTransactionModel.user_id == user_id),
        delete(MonthlyCreditModel).where(MonthlyCreditModel.owner_id == str(user_id)),
        delete(UserSubscriptionModel).where(UserSubscriptionModel.user_id == user_id),
        delete(UserSettingsModel).where(UserSettingsModel.user_id == user_id),
        delete(UserQuotaModel).where(UserQuotaModel.user_id == user_id),
    ]

    scope_model = _mcp_folder_scope_model()
    if scope_model is not None:
        for column_name in _GRANT_SCOPE_OWNER_COLUMNS:
            column = getattr(scope_model, column_name, None)
            if column is not None:
                statements.append(delete(scope_model).where(column == user_id))
                break

    return statements


async def purge_account_rows(db: AsyncSession, user_id: int) -> None:
    """Delete every transform-owned row for ``user_id`` in one transaction.

    Idempotent: deleting rows that are already gone is a no-op. The caller
    commits through this function; a failure raises and leaves the transaction
    to the request's session cleanup, so identity can retry the whole purge.
    """
    for statement in owned_row_deletes(user_id):
        await db.execute(statement)
    await db.commit()
    logger.info("Purged transform-owned rows for identity user %s", user_id)
