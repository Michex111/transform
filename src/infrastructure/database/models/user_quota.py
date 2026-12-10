"""Transform-owned storage quota row, used as the per-user write lock.

There is no foreign key to ``users``: that table is owned by
``transform-identity`` and lives in the shared database.

``used_bytes`` mirrors the aggregate the upload path enforces. The authoritative
number is still ``SUM(user_files.file_size_bytes)`` (see
``SQLUserFileRepository.get_user_storage_used``); this row exists so concurrent
uploads for one user can serialise on a transform-owned row instead of locking
the identity-owned ``users`` row.
"""

from datetime import UTC, datetime

from sqlalchemy import BigInteger, DateTime, Integer
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.database.session import Base


class UserQuotaModel(Base):
    """The transform-owned lock/aggregate row for one identity user."""

    __tablename__ = "user_quota"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    used_bytes: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default="0",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
