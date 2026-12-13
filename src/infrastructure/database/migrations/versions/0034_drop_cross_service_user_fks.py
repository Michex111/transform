"""Drop the cross-service foreign keys to ``users``.

After the identity split, ``users`` belongs to ``transform-identity``. On a
deployment where the two services share one database the keys still work, but on
the supported split topology they do not: identity writes its user rows to its
own database, so a transform-owned table's ``user_id`` has no row to reference
and every insert fails with a foreign-key violation. A brand-new account could
not create a file, start a conversation or record telemetry.

The keys are also wrong by design. ``0029_user_settings`` states the rule for
the tables it introduced: "a cross-service FK would make these two independently
deployed migrations depend on each other and would let identity's account
deletion cascade into a table transform is supposed to clean up through its own
purge endpoint". This revision applies that same rule to the older tables.

Cleanup is not lost: ``POST /internal/accounts/{id}/purge`` deletes transform's
owned rows explicitly and idempotently, which is the mechanism identity already
calls before deleting an account. ``ON DELETE CASCADE`` never fired for a split
deployment anyway, because the row it would cascade from lives in another
database.

The columns are kept (they are the identity id, and every route reads them);
only the constraint is removed.

Revision ID: 0034_drop_cross_service_user_fks
Revises: 0033_merge_identity_and_mcp
Create Date: 2026-12-13
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0034_drop_cross_service_user_fks"
down_revision: Union[str, Sequence[str], None] = "0033_merge_identity_and_mcp"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Every foreign key in the current schema whose target is the identity-owned
#: ``users`` table. Read from the catalogue rather than hardcoded so a table
#: added since this revision was written does not keep a stale constraint.
_FOREIGN_KEYS_TO_USERS = sa.text(
    """
    SELECT rel.relname AS table_name, con.conname AS constraint_name
    FROM pg_constraint con
    JOIN pg_class rel ON rel.oid = con.conrelid
    JOIN pg_class ref ON ref.oid = con.confrelid
    WHERE con.contype = 'f'
      AND ref.relname = 'users'
      AND ref.relnamespace = 'public'::regnamespace
      AND rel.relnamespace = 'public'::regnamespace
    ORDER BY rel.relname, con.conname
    """
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite (the unit-test database) has no per-account identity service to
        # split from, and its constraints are rebuilt with the table. Nothing to
        # do, and ``drop_constraint`` there would need batch mode.
        return

    for table_name, constraint_name in bind.execute(_FOREIGN_KEYS_TO_USERS).all():
        op.drop_constraint(str(constraint_name), str(table_name), type_="foreignkey")


def downgrade() -> None:
    """Intentionally empty.

    Re-adding the constraints would fail on any split deployment whose rows were
    created after the keys were dropped, and would re-break new accounts. A
    downgrade that only works when the data happens to be compatible is worse
    than none: it turns "roll back" into a partial, data-dependent failure.
    """
