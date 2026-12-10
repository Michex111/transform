"""Database ORM models.

Split by concern into submodules; re-exported here so existing imports
(``from src.infrastructure.database.models import ...``) keep working.

Identity-owned tables (``users``, ``api_keys``, ``oauth_*``) are deliberately
absent: transform reads them only through ``transform-identity`` or a narrow
read-only projection, never through a writable ORM model.
"""

from src.infrastructure.database.models.assistant import (
    AiConversationModel,
    AiMessageModel,
)
from src.infrastructure.database.models.conversion_job import ConversionJobModel
from src.infrastructure.database.models.credit import (
    CreditTransactionModel,
    MonthlyCreditModel,
)
from src.infrastructure.database.models.file import UserFileModel, UserFolderModel
from src.infrastructure.database.models.mcp import MCPUploadIntentModel
from src.infrastructure.database.models.mcp_grant_scope import McpGrantFolderScopeModel
from src.infrastructure.database.models.subscription import UserSubscriptionModel
from src.infrastructure.database.models.telemetry import (
    ApiRequestEventModel,
    McpToolInvocationModel,
)
from src.infrastructure.database.models.user import UserModel
from src.infrastructure.database.models.user_quota import UserQuotaModel
from src.infrastructure.database.models.user_settings import UserSettingsModel
from src.infrastructure.database.models.webhook_event import StripeWebhookEventModel
from src.infrastructure.database.models.workflow import SavedWorkflowModel
from src.infrastructure.database.models.workspace import (
    ExecutionModel,
    RuntimeImageRevisionModel,
    WorkspaceModel,
    WorkspaceRuntimeModel,
)

__all__ = [
    "AiConversationModel",
    "AiMessageModel",
    "ApiRequestEventModel",
    "ConversionJobModel",
    "CreditTransactionModel",
    "ExecutionModel",
    "MCPUploadIntentModel",
    "McpGrantFolderScopeModel",
    "McpToolInvocationModel",
    "RuntimeImageRevisionModel",
    "SavedWorkflowModel",
    "MonthlyCreditModel",
    "StripeWebhookEventModel",
    "UserFileModel",
    "UserFolderModel",
    "UserModel",
    "UserQuotaModel",
    "UserSettingsModel",
    "UserSubscriptionModel",
    "WorkspaceModel",
    "WorkspaceRuntimeModel",
]
