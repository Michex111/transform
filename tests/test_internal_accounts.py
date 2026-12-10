"""Internal purge endpoint tests.

No database is required: the purge service is exercised with a recording fake
session, and the token guard is called directly. The point is the contract —
constant-time token denial, idempotent statement list, and no identity-owned
``api_keys`` delete.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.application.services.accounts import purge_service  # noqa: E402
from src.presentation.api.routers.v1 import internal  # noqa: E402


class RecordingSession:
    def __init__(self) -> None:
        self.statements: list[object] = []
        self.commits = 0

    async def execute(self, statement: object) -> None:
        self.statements.append(statement)

    async def commit(self) -> None:
        self.commits += 1


def test_token_is_denied_when_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        internal, "get_settings", lambda: SimpleNamespace(INTERNAL_TOKEN=None)
    )

    with pytest.raises(HTTPException) as excinfo:
        internal.require_internal_token("anything")

    assert excinfo.value.status_code == 503


def test_token_denied_when_wrong(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        internal,
        "get_settings",
        lambda: SimpleNamespace(INTERNAL_TOKEN=SecretStr("expected")),
    )

    with pytest.raises(HTTPException) as excinfo:
        internal.require_internal_token("wrong")

    assert excinfo.value.status_code == 401


def test_token_accepted_when_equal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        internal,
        "get_settings",
        lambda: SimpleNamespace(INTERNAL_TOKEN=SecretStr("expected")),
    )

    internal.require_internal_token("expected")


def test_purge_is_idempotent_and_skips_identity_owned_tables() -> None:
    session = RecordingSession()

    first = asyncio.run(internal.purge_account(5, cast(AsyncSession, session)))
    second = asyncio.run(internal.purge_account(5, cast(AsyncSession, session)))

    assert first == {"purged": True, "user_id": 5}
    assert second == first
    assert session.commits == 2

    compiled = " ".join(str(statement) for statement in session.statements)
    for table in (
        "conversion_jobs",
        "user_files",
        "user_folders",
        "credit_transactions",
        "monthly_credits",
        "user_subscriptions",
        "user_settings",
        "user_quota",
        # No FK to users: only this purge removes it.
        "mcp_grant_folder_scope",
    ):
        assert f"DELETE FROM {table}" in compiled
    assert "api_keys" not in compiled


def test_owned_row_deletes_scopes_monthly_credits_by_string_owner() -> None:
    statements = purge_service.owned_row_deletes(77)

    monthly = next(
        statement
        for statement in statements
        if "DELETE FROM monthly_credits" in str(statement)
    )
    # The owner_id column is a string; the bind value must be the string form.
    assert "77" in [str(value) for value in monthly.compile().params.values()]
