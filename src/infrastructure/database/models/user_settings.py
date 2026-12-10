"""Transform-owned per-user preferences.

The ``users`` table is owned by ``transform-identity`` and lives in the shared
database, so nothing here has a foreign key to it. ``user_id`` is the identity
service's numeric user id, stored as a plain primary key: a FK would make this
table's migrations depend on an identity-owned table and would break the
identity service's account purge ordering.

The default save folder is a plain ``user_folders.id`` string for the same
reason the ``users`` model carried it: a back-reference would create a table
dependency cycle during ``Base.metadata.create_all`` on SQLite.
"""

from datetime import UTC, datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.database.session import Base


class UserSettingsModel(Base):
    """Preferences for one identity user."""

    __tablename__ = "user_settings"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    default_save_folder_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment="Target folder id for completed conversions; NULL = root",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
