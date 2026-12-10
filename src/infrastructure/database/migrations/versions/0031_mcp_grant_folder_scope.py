"""create transform-owned mcp_grant_folder_scope and copy legacy grant bindings

Identity now owns the OAuth grant (client, subject, scopes, lifecycle). Transform
owns the one piece of policy it is uniquely able to enforce: which Drive folder
an agent may touch, and how much conversion history it may read. The two halves
join on ``grant_id``, the opaque identifier identity mints and stamps into every
access token.

``grant_id`` is the primary key and there is deliberately **no foreign key** to
``users`` or to any identity-owned grants table. The identity baseline may have
renamed ``mcp_agent_grants`` to ``oauth_grants`` by the time this runs, and a
cross-service FK would couple the two migration chains and make an identity-side
delete cascade into data transform must decide about itself.

Backfill: when the legacy ``mcp_agent_grants`` table still exists, copy each
grant's id plus its folder binding. ``folder_access`` and ``history_scope`` were
added in ``0027_agent_folder_scope``; a synthetic or partially migrated database
may predate them, so the SELECT substitutes ``ALL`` / ``AGENT`` when a source
column is absent. The old table and columns are intentionally left in place —
identity drops or reshapes them on its own schedule. ``WHERE NOT EXISTS`` keeps
the copy idempotent and never overwrites a row the internal folder-scope endpoint
has since updated.

Revision ID: 0031_mcp_grant_folder_scope
Revises: 0030_user_quota
Create Date: 2026-12-10
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0031_mcp_grant_folder_scope"
down_revision: Union[str, Sequence[str], None] = "0030_user_quota"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "mcp_grant_folder_scope"
_LEGACY_TABLE = "mcp_agent_grants"
_IDENTITY_TABLE = "oauth_grants"
_USER_INDEX = "ix_mcp_grant_folder_scope_user_id"


def _table_exists(connection, table: str) -> bool:
    return sa.inspect(connection).has_table(table)


def _column_names(connection, table: str) -> set[str]:
    """Column names for ``table``, or an empty set when it does not exist."""
    inspector = sa.inspect(connection)
    if not inspector.has_table(table):
        return set()
    return {col["name"] for col in inspector.get_columns(table)}


def _index_exists(connection, table: str, index: str) -> bool:
    inspector = sa.inspect(connection)
    if not inspector.has_table(table):
        return False
    return index in {existing["name"] for existing in inspector.get_indexes(table)}


def upgrade() -> None:
    """Create the folder-scope table, index it, and copy legacy bindings."""
    connection = op.get_bind()

    if not _table_exists(connection, _TABLE):
        op.create_table(
            _TABLE,
            sa.Column("grant_id", sa.String(length=64), primary_key=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column(
                "folder_access",
                sa.String(length=16),
                nullable=False,
                server_default=sa.text("'ALL'"),
            ),
            sa.Column("folder_id", sa.String(length=64), nullable=True),
            sa.Column(
                "history_scope",
                sa.String(length=16),
                nullable=False,
                server_default=sa.text("'AGENT'"),
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )

    if not _index_exists(connection, _TABLE, _USER_INDEX):
        op.create_index(_USER_INDEX, _TABLE, ["user_id"])

    # Identity's 0002 migration may already have renamed the source table.
    # Prefer the legacy name, then the renamed identity-owned table. The copy
    # only proceeds when the source still carries the folder columns; see the
    # fail-closed guard below.
    source_table = None
    source_columns: set[str] = set()
    for candidate in (_LEGACY_TABLE, _IDENTITY_TABLE):
        columns = _column_names(connection, candidate)
        if {"id", "user_id"} <= columns:
            source_table, source_columns = candidate, columns
            break
    if source_table is None:
        # Nothing to copy: a fresh database. The empty new table is correct.
        return

    if "folder_access" not in source_columns:
        if source_table == _IDENTITY_TABLE:
            # Identity's generic ``oauth_grants`` never carried folder policy.
            # Copying them as ``ALL`` would *widen* a grant that was previously
            # unbound (and therefore denied) to the whole Drive. Leave them
            # unbound instead; the user re-consents to get a folder.
            return
        # A genuine pre-0027 ``mcp_agent_grants``: those grants were given under
        # whole-Drive rules, so ``ALL`` is the honest backfill.
        folder_access = "'ALL'"
    else:
        folder_access = "COALESCE(g.folder_access, 'ALL')"
    folder_id = "g.folder_id" if "folder_id" in source_columns else "NULL"
    history_scope = (
        "COALESCE(g.history_scope, 'AGENT')"
        if "history_scope" in source_columns
        else "'AGENT'"
    )

    op.execute(
        sa.text(
            f"""
            INSERT INTO {_TABLE}
                (grant_id, user_id, folder_access, folder_id, history_scope)
            SELECT
                g.id, g.user_id, {folder_access}, {folder_id}, {history_scope}
            FROM {source_table} AS g
            WHERE NOT EXISTS (
                SELECT 1 FROM {_TABLE} AS s WHERE s.grant_id = g.id
            )
            """
        )
    )


def downgrade() -> None:
    """Drop the index and table.

    Legacy ``mcp_agent_grants`` is untouched, so a downgrade restores the
    pre-split schema without losing the source data.
    """
    connection = op.get_bind()
    if _index_exists(connection, _TABLE, _USER_INDEX):
        op.drop_index(_USER_INDEX, table_name=_TABLE)
    if _table_exists(connection, _TABLE):
        op.drop_table(_TABLE)
