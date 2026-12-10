"""record that auth tables are identity-owned; perform no schema changes

This revision exists so the split is visible in the transform migration history,
not to change the schema. Ownership after the cutover:

==========================  ==============================
Identity-owned              Transform-owned
==========================  ==============================
``users``                   ``user_settings``
``api_keys``                ``user_quota``
``oauth_clients``           ``mcp_grant_folder_scope``
``oauth_grants``
``oauth_authorization_codes``
``oauth_tokens``
=========================  ==============================

Future transform migrations must not alter, rename, or drop the identity-owned
tables. In particular there is no destructive drop here even though the
transform code no longer writes ``api_keys`` or the legacy MCP OAuth tables:
identity may still be adopting them, and transform's existing rows reference
``users.id``. Dropping those tables is identity's decision and must not be
replayed from this chain.

Revision ID: 0032_release_auth_tables
Revises: 0031_mcp_grant_folder_scope
Create Date: 2026-12-10
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0032_release_auth_tables"
down_revision: Union[str, Sequence[str], None] = "0031_mcp_grant_folder_scope"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Documents the ownership rule for humans and for future migration authors.
IDENTITY_OWNED_TABLES: tuple[str, ...] = (
    "users",
    "api_keys",
    "oauth_clients",
    "oauth_grants",
    "oauth_authorization_codes",
    "oauth_tokens",
)


def upgrade() -> None:
    """Intentionally empty: no DDL, no data movement, no drops.

    The pre-cutover transform tables (``api_keys`` and the ``mcp_oauth_*``
    family) are left exactly as they are. Identity's own migration chain owns
    their eventual removal or rename.
    """


def downgrade() -> None:
    """Intentionally empty: there is no schema state to undo."""
