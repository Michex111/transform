"""create the transform-owned user_quota lock/aggregate row

The upload path used to serialise concurrent writes for one user by selecting
``users.id ... FOR UPDATE``. After the auth split, ``users`` belongs to
identity, so transform must not take a row lock on it. ``user_quota`` is the
transform-owned row the file repository locks instead; ``used_bytes`` mirrors
the aggregate the upload path enforces.

``user_id`` is identity's numeric id and is a plain primary key — **no foreign
key** to ``users``, for the same cross-service reasons as ``user_settings``.

Backfill: one zero-valued row per existing ``users.id``. The repository locks
this row on the next upload and inserts it lazily, but seeding it here means the
first upload after the cutover does not have to race to create it. The
``WHERE NOT EXISTS`` guard makes the statement idempotent and never overwrites a
``used_bytes`` value a previous run already populated.

Revision ID: 0030_user_quota
Revises: 0029_user_settings
Create Date: 2026-12-10
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0030_user_quota"
down_revision: Union[str, Sequence[str], None] = "0029_user_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "user_quota"
_USERS = "users"


def _table_exists(connection, table: str) -> bool:
    return sa.inspect(connection).has_table(table)


def upgrade() -> None:
    """Create the quota table and seed one zero row per existing user."""
    connection = op.get_bind()

    if not _table_exists(connection, _TABLE):
        op.create_table(
            _TABLE,
            sa.Column("user_id", sa.Integer(), primary_key=True),
            sa.Column(
                "used_bytes",
                sa.BigInteger(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )

    if _table_exists(connection, _USERS):
        op.execute(
            sa.text(
                f"""
                INSERT INTO {_TABLE} (user_id, used_bytes)
                SELECT u.id, 0
                FROM {_USERS} AS u
                WHERE NOT EXISTS (
                    SELECT 1 FROM {_TABLE} AS q WHERE q.user_id = u.id
                )
                """
            )
        )


def downgrade() -> None:
    """Drop the quota table."""
    connection = op.get_bind()
    if _table_exists(connection, _TABLE):
        op.drop_table(_TABLE)
