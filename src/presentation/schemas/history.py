"""History bulk-delete response schemas.

These lived in the removed auth schema module. They describe transform-owned
history, so they belong here rather than in the identity service.
"""

from datetime import datetime

from pydantic import BaseModel


class DeleteHistoryPreviewResponse(BaseModel):
    """What a bulk history delete would remove, for the confirmation dialog."""

    range: str
    #: ISO timestamp of the lower bound actually used; null for ``all``.
    since: datetime | None = None
    count: int
    #: Jobs in the window that are still running and will therefore be KEPT.
    active_count: int


class DeleteHistoryRangeResponse(BaseModel):
    """Outcome of a bulk history delete."""

    deleted_count: int
    #: Jobs inside the window that were left alone because they are still running.
    skipped_active: int
    range: str
