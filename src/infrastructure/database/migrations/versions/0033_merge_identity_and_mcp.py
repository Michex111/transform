"""Merge the identity-split and payment/MCP migration branches.

Revision ID: 0033_merge_identity_and_mcp
Revises: 0032_release_auth_tables, 0031_mcp_upload_intents
"""

from typing import Sequence, Union

revision: str = "0033_merge_identity_and_mcp"
down_revision: Union[str, Sequence[str], None] = (
    "0032_release_auth_tables",
    "0031_mcp_upload_intents",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
