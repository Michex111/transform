"""Transform-owned folder binding for an identity-owned MCP grant.

Identity owns the OAuth grant — its client, subject, scope set and lifecycle
(active/paused/revoked). Transform keeps only the *resource-level* policy it is
uniquely able to enforce: which folder of the user's Drive an agent may touch,
and how much of the conversion history it may read.

The two halves are joined by ``grant_id``, an opaque identifier identity mints
in its consent flow and stamps into every access token. There is deliberately
**no foreign key** to ``users`` (or to any identity table): identity and
transform are separately owned databases/tables, and a cross-service FK would
couple their migrations and make an identity-side delete either fail or cascade
into data transform must decide about itself. Account deletion reaches this row
through the internal purge/folder endpoints instead.

``folder_access``/``history_scope`` are plain strings read through the domain
coercion helpers, so an unrecognised value fails closed to the restricted
reading rather than to full-Drive access.
"""

from datetime import UTC, datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.database.session import Base


class McpGrantFolderScopeModel(Base):
    """The folder/history binding for one MCP grant (one row per ``grant_id``)."""

    __tablename__ = "mcp_grant_folder_scope"

    #: Identity's opaque grant identifier and the join key for every lookup.
    grant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: The subject the grant belongs to. Indexed so the folder-access badge and
    #: the internal purge can scan one account's bindings without a full table
    #: read. Not a FK; see the module docstring.
    user_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    #: ``ALL`` or ``FOLDER``. Defaults to ``ALL`` to match the pre-scoping
    #: behaviour when identity omits the choice.
    folder_access: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ALL", server_default="ALL"
    )
    #: The bound folder for a ``FOLDER`` grant. ``NULL`` on a ``FOLDER`` row is
    #: a denial, never "unrestricted" — see ``folder_scope_is_usable``.
    folder_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: ``AGENT`` or ``ALL`` — how much conversion history the agent may read.
    history_scope: Mapped[str] = mapped_column(
        String(16), nullable=False, default="AGENT", server_default="AGENT"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
