"""create transform-owned user_settings and copy the legacy save-folder preference

``user_settings`` is the transform half of the auth split: identity owns
``users`` and the credentials on it, while this table holds the preferences
transform actually reads. ``user_id`` is identity's numeric id stored as a plain
primary key — deliberately **no foreign key** to ``users``. A cross-service FK
would make these two independently deployed migrations depend on each other and
would let identity's account deletion cascade into a table transform is supposed
to clean up through its own purge endpoint.

The upgrade is additive and guarded, so a database that already has the table
(e.g. one whose ``alembic_version`` was reset) converges instead of aborting
startup with a duplicate-table error.

Backfill: every existing ``users`` row becomes a settings row carrying the
``default_save_folder_id`` it already had. NULL is preserved as NULL ("save to
root"), and the ``WHERE NOT EXISTS`` guard makes re-running harmless. The source
column was added in ``0018_user_default_save_folder``; both the table and the
column are inspected first so this revision also runs against a database where
identity has already reshaped ``users``.

Revision ID: 0029_user_settings
Revises: 0028_cloud_workspaces
Create Date: 2026-12-10
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0029_user_settings"
down_revision: Union[str, Sequence[str], None] = "0028_cloud_workspaces"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "user_settings"
_USERS = "users"
_SOURCE_COLUMN = "default_save_folder_id"


def _table_exists(connection, table: str) -> bool:
    return sa.inspect(connection).has_table(table)


def _column_exists(connection, table: str, column: str) -> bool:
    """True when ``table.column`` exists (False when the table is absent)."""
    inspector = sa.inspect(connection)
    if not inspector.has_table(table):
        return False
    return column in {col["name"] for col in inspector.get_columns(table)}


def upgrade() -> None:
    """Create the table, then copy any existing save-folder preference."""
    connection = op.get_bind()

    if not _table_exists(connection, _TABLE):
        op.create_table(
            _TABLE,
            sa.Column("user_id", sa.Integer(), primary_key=True),
            sa.Column("default_save_folder_id", sa.String(length=64), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )

    if _table_exists(connection, _USERS) and _column_exists(
        connection, _USERS, _SOURCE_COLUMN
    ):
        # ``user_id`` is the primary key, so ``NOT EXISTS`` is the idempotent
        # equivalent of ``ON CONFLICT DO NOTHING`` and works on SQLite too.
        op.execute(
            sa.text(
                f"""
                INSERT INTO {_TABLE} (user_id, default_save_folder_id)
                SELECT u.id, u.{_SOURCE_COLUMN}
                FROM {_USERS} AS u
                WHERE NOT EXISTS (
                    SELECT 1 FROM {_TABLE} AS s WHERE s.user_id = u.id
                )
                """
            )
        )


def downgrade() -> None:
    """Drop the table.

    The preference is still present on ``users`` until identity removes that
    column, so a downgrade to 0028 does not lose the value.
    """
    connection = op.get_bind()
    if _table_exists(connection, _TABLE):
        op.drop_table(_TABLE)
