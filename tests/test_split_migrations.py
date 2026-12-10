"""Focus tests for the post-split transform migrations (0029-0032).

The full chain cannot run on SQLite: early revisions issue PostgreSQL enum DDL
(``ALTER TYPE jobstatus ADD VALUE ...``). These tests therefore build a
synthetic pre-split schema, stamp ``0028_cloud_workspaces``, and run only the
three data-bearing revisions plus the documentation-only one. That is the state
a real transform database is in when the split migrations land.

They assert the backfills (settings, quota, grant folder scopes), the defaults
used when legacy source columns are absent, that identity-owned tables are left
alone, and that re-running the new revisions is a no-op.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from alembic import command

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.infrastructure.database.initializer import build_alembic_config  # noqa: E402

BASE_REVISION = "0028_cloud_workspaces"
NEW_HEAD = "0032_release_auth_tables"


def _database_url(db_path: Path) -> str:
    # ``tmp_path`` is absolute, so the triple slash plus the path's own leading
    # slash gives SQLAlchemy's four-slash absolute SQLite form.
    return f"sqlite+aiosqlite:///{db_path}"


def _run_new_revisions(db_path: Path, monkeypatch) -> None:
    """Stamp the split base, then apply revisions 0029-0032."""
    monkeypatch.setenv("DATABASE_URL", _database_url(db_path))
    config = build_alembic_config()
    command.stamp(config, BASE_REVISION)
    command.upgrade(config, NEW_HEAD)


def _table_names(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    return {row[0] for row in rows}


def _index_names(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(f"PRAGMA index_list('{table}')")
    return {row[1] for row in rows}


def _foreign_keys(connection: sqlite3.Connection, table: str) -> list[tuple]:
    return list(connection.execute(f"PRAGMA foreign_key_list('{table}')"))


def test_fresh_sqlite_creates_empty_transform_tables(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "fresh.db"
    _run_new_revisions(db_path, monkeypatch)

    connection = sqlite3.connect(db_path)
    try:
        tables = _table_names(connection)
        assert {"user_settings", "user_quota", "mcp_grant_folder_scope"} <= tables

        # With no ``users``/``mcp_agent_grants`` there is nothing to backfill.
        assert connection.execute("SELECT count(*) FROM user_settings").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM user_quota").fetchone() == (0,)
        assert connection.execute(
            "SELECT count(*) FROM mcp_grant_folder_scope"
        ).fetchone() == (0,)

        # The folder-scope lookup is indexed by user, and neither new table
        # carries a cross-service FK.
        assert "ix_mcp_grant_folder_scope_user_id" in _index_names(
            connection, "mcp_grant_folder_scope"
        )
        assert _foreign_keys(connection, "user_settings") == []
        assert _foreign_keys(connection, "user_quota") == []
        assert _foreign_keys(connection, "mcp_grant_folder_scope") == []

        # The documentation revision must not have dropped the identity table.
        assert "users" not in tables
    finally:
        connection.close()


def test_backfills_existing_users_and_grants(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "existing.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                default_save_folder_id VARCHAR(64)
            );
            INSERT INTO users (id, default_save_folder_id) VALUES
                (1, 'folder-a'),
                (2, NULL),
                (3, 'folder-c');

            CREATE TABLE mcp_agent_grants (
                id VARCHAR(64) PRIMARY KEY,
                user_id INTEGER NOT NULL,
                folder_access VARCHAR(16),
                folder_id VARCHAR(64),
                history_scope VARCHAR(16)
            );
            INSERT INTO mcp_agent_grants
                (id, user_id, folder_access, folder_id, history_scope)
            VALUES
                ('grant-folder', 1, 'FOLDER', 'folder-a', 'ALL'),
                ('grant-null', 3, NULL, NULL, NULL);
            """
        )
        connection.commit()
    finally:
        connection.close()

    _run_new_revisions(db_path, monkeypatch)

    connection = sqlite3.connect(db_path)
    try:
        settings = connection.execute(
            "SELECT user_id, default_save_folder_id FROM user_settings ORDER BY user_id"
        ).fetchall()
        assert settings == [(1, "folder-a"), (2, None), (3, "folder-c")]

        quota = connection.execute(
            "SELECT user_id, used_bytes FROM user_quota ORDER BY user_id"
        ).fetchall()
        assert quota == [(1, 0), (2, 0), (3, 0)]

        scopes = connection.execute(
            "SELECT grant_id, user_id, folder_access, folder_id, history_scope "
            "FROM mcp_grant_folder_scope ORDER BY grant_id"
        ).fetchall()
        assert scopes == [
            ("grant-folder", 1, "FOLDER", "folder-a", "ALL"),
            ("grant-null", 3, "ALL", None, "AGENT"),
        ]

        # The legacy source is copied from, never dropped.
        assert "mcp_agent_grants" in _table_names(connection)
    finally:
        connection.close()

    # Re-apply the same revisions: the NOT EXISTS guards must keep rows stable.
    _run_new_revisions(db_path, monkeypatch)
    connection = sqlite3.connect(db_path)
    try:
        assert connection.execute(
            "SELECT count(*) FROM user_settings"
        ).fetchone() == (3,)
        assert connection.execute("SELECT count(*) FROM user_quota").fetchone() == (3,)
        assert connection.execute(
            "SELECT count(*) FROM mcp_grant_folder_scope"
        ).fetchone() == (2,)
    finally:
        connection.close()


def test_legacy_source_without_scope_columns_uses_defaults(
    tmp_path: Path, monkeypatch
) -> None:
    """A pre-0027 database has no folder_access/history_scope on the grant."""
    db_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY);
            INSERT INTO users (id) VALUES (10), (11);

            CREATE TABLE mcp_agent_grants (
                id VARCHAR(64) PRIMARY KEY,
                user_id INTEGER NOT NULL
            );
            INSERT INTO mcp_agent_grants (id, user_id) VALUES ('g1', 10), ('g2', 11);
            """
        )
        connection.commit()
    finally:
        connection.close()

    _run_new_revisions(db_path, monkeypatch)

    connection = sqlite3.connect(db_path)
    try:
        # No ``default_save_folder_id`` source column means no settings rows.
        assert connection.execute("SELECT count(*) FROM user_settings").fetchone() == (0,)
        assert connection.execute(
            "SELECT user_id, used_bytes FROM user_quota ORDER BY user_id"
        ).fetchall() == [(10, 0), (11, 0)]
        assert connection.execute(
            "SELECT grant_id, folder_access, folder_id, history_scope "
            "FROM mcp_grant_folder_scope ORDER BY grant_id"
        ).fetchall() == [
            ("g1", "ALL", None, "AGENT"),
            ("g2", "ALL", None, "AGENT"),
        ]
    finally:
        connection.close()


def test_identity_owned_grants_are_not_widened_to_all_folders(
    tmp_path: Path, monkeypatch
) -> None:
    """Identity's generic ``oauth_grants`` has no folder columns.

    Copying those rows with the legacy ``ALL`` default would promote a grant
    that was previously unbound (and therefore denied) to whole-Drive access.
    The correct outcome is to leave them unbound.
    """
    db_path = tmp_path / "identity_renamed.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY);
            INSERT INTO users (id) VALUES (7);

            CREATE TABLE oauth_grants (
                id VARCHAR(64) PRIMARY KEY,
                user_id INTEGER NOT NULL,
                client_name VARCHAR(200) NOT NULL,
                scopes TEXT NOT NULL,
                status VARCHAR(16) NOT NULL
            );
            INSERT INTO oauth_grants (id, user_id, client_name, scopes, status)
            VALUES ('g-identity', 7, 'Claude', 'documents.read', 'ACTIVE');
            """
        )
        connection.commit()
    finally:
        connection.close()

    _run_new_revisions(db_path, monkeypatch)

    connection = sqlite3.connect(db_path)
    try:
        assert connection.execute(
            "SELECT count(*) FROM mcp_grant_folder_scope"
        ).fetchone() == (0,)
    finally:
        connection.close()
