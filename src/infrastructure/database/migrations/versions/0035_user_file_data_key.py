"""store the wrapped FENCR data key on user_files

An authenticated upload that is a FENCR conversion input is also registered as
a library file. The originating job holds the wrapped per-file data key, but a
job can be deleted while the library file remains; without its own copy the
file's preview and download paths can never decrypt the FENCR blob. Persist
the wrapped key alongside the file row (the raw key is still never stored).

Revision ID: 0035_user_file_data_key
Revises: 0034_drop_cross_service_user_fks
Create Date: 2026-12-16
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0035_user_file_data_key"
down_revision: Union[str, Sequence[str], None] = "0034_drop_cross_service_user_fks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "user_files"
_COLUMN = "data_key_wrapped"


def _column_exists(connection, table: str, column: str) -> bool:
    inspector = sa.inspect(connection)
    if not inspector.has_table(table):
        return False
    return column in {col["name"] for col in inspector.get_columns(table)}


def upgrade() -> None:
    connection = op.get_bind()
    if not _column_exists(connection, _TABLE, _COLUMN):
        op.add_column(
            _TABLE,
            sa.Column(_COLUMN, sa.String(), nullable=True),
        )


def downgrade() -> None:
    connection = op.get_bind()
    if _column_exists(connection, _TABLE, _COLUMN):
        op.drop_column(_TABLE, _COLUMN)
