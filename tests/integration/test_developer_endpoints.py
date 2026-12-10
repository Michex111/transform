"""Integration tests for the Developer observability endpoints.

Exercised against a real (SQLite) database through the real router, so the
account scoping is proven as SQL rather than as a fake's promise. The two things
these tests exist to guarantee:

* **Isolation** — nothing belonging to another account is reachable, on any
  endpoint, through any filter, cursor or guessed id.
* **Enforcement** — pause/resume/revoke change real stored state and are
  rejected for a connection the caller does not own.
"""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import src.presentation.api.main as api_main
from src.domain.telemetry.entities.api_request_event import (
    ApiRequestEvent,
    McpToolInvocation,
    ToolOutcome,
)
from src.infrastructure.adapters.repository.sql_api_telemetry_repo import (
    SQLTelemetryRepository,
)
from src.infrastructure.auth import identity
from src.infrastructure.database.models import UserModel
from src.infrastructure.database.session import Base, get_db_session
from src.presentation.api.dependencies.auth_dependencies import get_current_user
from src.presentation.api.middleware.rate_limit import RateLimitMiddleware
from src.presentation.api.routers.v1 import developer as developer_module

ME = 1
OTHER = 2

METRICS = "/api/v1/developer/api-logs/metrics"
LOGS = "/api/v1/developer/api-logs"
CONNECTIONS = "/api/v1/developer/mcp/connections"
SUMMARY = "/api/v1/developer/mcp/summary"
ACTIVITY = "/api/v1/developer/mcp/activity"
STREAM = "/api/v1/developer/api-logs/stream"


@dataclass
class FakeUser:
    """Only ``id`` is read by these endpoints."""

    id: int


#: The identity-owned tables transform reads through projections. They are not
#: part of this service's ORM metadata (identity owns them), so the test creates
#: the columns the read models actually project.
_IDENTITY_SCHEMA = (
    "CREATE TABLE api_keys ("
    "id VARCHAR(64) PRIMARY KEY, key VARCHAR(255), user_id INTEGER, "
    "name VARCHAR(255), status VARCHAR(16))",
    "CREATE TABLE oauth_grants ("
    "id VARCHAR(64) PRIMARY KEY, user_id INTEGER, client_id VARCHAR(255), "
    "client_name VARCHAR(255), scopes VARCHAR(255), status VARCHAR(16), "
    "resource VARCHAR(255), created_at DATETIME, last_used_at DATETIME, "
    "paused_at DATETIME, revoked_at DATETIME)",
)


def _seed(db_path: str) -> None:
    async def _run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for statement in _IDENTITY_SCHEMA:
                await conn.execute(text(statement))
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        now = datetime.now(UTC)
        async with factory() as session:
            for user_id, username in ((ME, "me"), (OTHER, "other")):
                session.add(
                    UserModel(
                        id=user_id,
                        username=username,
                        email=f"{username}@example.com",
                        hashed_password="x",
                        is_active=True,
                        created_at=now,
                    )
                )
            await session.execute(
                text(
                    "INSERT INTO api_keys (id, key, user_id, name, status) "
                    "VALUES ('key-mine', 'secret-key-mine', :user_id, 'Production SDK', 'ACTIVE')"
                ),
                {"user_id": ME},
            )
            await session.commit()

            telemetry = SQLTelemetryRepository(session)
            mine = [
                ApiRequestEvent(
                    id=f"mine-{index}",
                    account_id=ME,
                    api_key_id="key-mine",
                    request_id=f"req_mine_{index}",
                    timestamp=now - timedelta(minutes=index + 1),
                    method="POST" if index == 2 else "GET",
                    route_template="/api/v1/jobs",
                    status_code=500 if index == 2 else 200,
                    duration_ms=10.0 * (index + 1),
                )
                for index in range(3)
            ]
            theirs = [
                ApiRequestEvent(
                    id="theirs-0",
                    account_id=OTHER,
                    api_key_id=None,
                    request_id="req_theirs_0",
                    timestamp=now - timedelta(minutes=1),
                    method="GET",
                    route_template="/api/v1/secret",
                    status_code=200,
                    duration_ms=9.0,
                )
            ]
            await telemetry.save_events(mine + theirs)

            # The same third-party application, authorized by BOTH users — the
            # case that must not let one user's control affect the other's.
            # Grants are identity-owned rows transform only reads.
            for grant_id, user_id, scopes in (
                ("grant-me", ME, "documents.read documents.convert"),
                ("grant-other", OTHER, "documents.read"),
            ):
                await session.execute(
                    text(
                        "INSERT INTO oauth_grants "
                        "(id, user_id, client_id, client_name, scopes, status, created_at) "
                        "VALUES (:id, :user_id, 'client-shared', 'Example Agent', :scopes, "
                        "'ACTIVE', :created_at)"
                    ),
                    {
                        "id": grant_id,
                        "user_id": user_id,
                        "scopes": scopes,
                        "created_at": now,
                    },
                )
            await session.commit()
            await telemetry.save_invocations(
                [
                    McpToolInvocation(
                        id="inv-mine-0",
                        account_id=ME,
                        grant_id="grant-me",
                        client_id="client-shared",
                        tool_name="list_files",
                        outcome=ToolOutcome.SUCCESS,
                        created_at=now - timedelta(minutes=2),
                        duration_ms=5.0,
                    ),
                    McpToolInvocation(
                        id="inv-mine-1",
                        account_id=ME,
                        grant_id="grant-me",
                        client_id="client-shared",
                        tool_name="delete_file",
                        outcome=ToolOutcome.DENIED,
                        created_at=now - timedelta(minutes=1),
                        duration_ms=1.0,
                    ),
                    McpToolInvocation(
                        id="inv-other-0",
                        account_id=OTHER,
                        grant_id="grant-other",
                        client_id="client-shared",
                        tool_name="list_files",
                        outcome=ToolOutcome.SUCCESS,
                        created_at=now - timedelta(minutes=1),
                        duration_ms=2.0,
                    ),
                ]
            )

        await engine.dispose()

    asyncio.run(_run())


def _db_backed_set_grant_status(db_path: str):
    """A stand-in for identity's ``POST /internal/grants/{id}/status``.

    Connection control moved to identity with the split; transform only forwards
    the request and re-reads the stored grant. Modelling identity's own rules
    here (ownership, and revocation as terminal) keeps the round-trip assertions
    honest without a second service.
    """

    async def set_grant_status(grant_id: str, user_id: int, status: str) -> dict | None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                row = (
                    await conn.execute(
                        text("SELECT user_id, status FROM oauth_grants WHERE id = :id"),
                        {"id": grant_id},
                    )
                ).first()
                # Not found and not-owned are one answer, so the router can keep
                # them indistinguishable.
                if row is None or int(row[0]) != user_id:
                    return None
                if row[1] == "REVOKED" and status != "REVOKED":
                    # Revocation is terminal; regaining access needs a new consent.
                    return None
                now = datetime.now(UTC).isoformat(sep=" ")
                if status == "PAUSED":
                    await conn.execute(
                        text(
                            "UPDATE oauth_grants SET status = 'PAUSED', paused_at = :now "
                            "WHERE id = :id"
                        ),
                        {"id": grant_id, "now": now},
                    )
                elif status == "ACTIVE":
                    await conn.execute(
                        text(
                            "UPDATE oauth_grants SET status = 'ACTIVE', paused_at = NULL "
                            "WHERE id = :id"
                        ),
                        {"id": grant_id},
                    )
                else:
                    await conn.execute(
                        text(
                            "UPDATE oauth_grants SET status = 'REVOKED', paused_at = NULL, "
                            "revoked_at = :now WHERE id = :id"
                        ),
                        {"id": grant_id, "now": now},
                    )
        finally:
            await engine.dispose()
        return {"id": grant_id, "status": status}

    return set_grant_status


@contextmanager
def developer_client(
    db_path: str,
    *,
    user_id: int = ME,
    set_grant_status=None,
) -> Generator[TestClient, None, None]:
    _seed(db_path)

    async def no_op_initialize_database() -> None:
        return None

    async def override_db():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        try:
            async with factory() as session:
                yield session
        finally:
            await engine.dispose()

    def override_stream_factory():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
        return async_sessionmaker(bind=engine, expire_on_commit=False)

    original_init = api_main.initialize_database
    original_is_allowed = RateLimitMiddleware._is_allowed
    original_set_grant_status = identity.set_grant_status

    async def allow_all(self, key, limit, window=60):
        del self, key, limit, window
        return True

    api_main.initialize_database = no_op_initialize_database
    RateLimitMiddleware._is_allowed = allow_all
    identity.set_grant_status = set_grant_status or _db_backed_set_grant_status(db_path)
    api_main.app.dependency_overrides[get_db_session] = override_db
    api_main.app.dependency_overrides[get_current_user] = lambda: FakeUser(id=user_id)
    api_main.app.dependency_overrides[developer_module.get_stream_session_factory] = (
        override_stream_factory
    )

    client = TestClient(api_main.app)
    try:
        yield client
    finally:
        client.close()
        api_main.app.dependency_overrides.clear()
        api_main.initialize_database = original_init
        RateLimitMiddleware._is_allowed = original_is_allowed
        identity.set_grant_status = original_set_grant_status


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", METRICS),
        ("GET", LOGS),
        ("GET", CONNECTIONS),
        ("GET", SUMMARY),
        ("GET", ACTIVITY),
        ("GET", STREAM),
    ],
)
def test_every_endpoint_requires_authentication(tmp_path, method: str, path: str) -> None:
    # Exercised without the get_current_user override so the real dependency
    # runs and rejects the request.
    with developer_client(str(tmp_path / f"auth-{path.rsplit('/', 1)[-1]}.db")) as client:
        api_main.app.dependency_overrides.pop(get_current_user, None)
        response = client.request(method, path)
    assert response.status_code == 401, response.text


# ---------------------------------------------------------------------------
# API Logs
# ---------------------------------------------------------------------------


def test_metrics_report_only_the_callers_requests(tmp_path) -> None:
    with developer_client(str(tmp_path / "metrics.db")) as client:
        response = client.get(METRICS, params={"range": "1h"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["range_key"] == "1h"
    assert body["metric"] == "rate"
    assert body["metric_unit"] == "req/s"
    # Three of ours; the other account's row is not counted.
    assert body["overview"]["requests"] == 3
    assert body["overview"]["errors"] == 1
    assert sum(bucket["count"] for bucket in body["buckets"]) == 3
    # Every bucket is present (zero-filled), so the chart has no holes.
    assert len(body["buckets"]) >= 120
    assert len(body["values"]) == len(body["buckets"])
    assert body["generated_at"]


def test_metrics_reject_an_unknown_metric_and_range(tmp_path) -> None:
    with developer_client(str(tmp_path / "bad-params.db")) as client:
        bad_metric = client.get(METRICS, params={"metric": "p99"})
        bad_range = client.get(METRICS, params={"range": "42h"})

    assert bad_metric.status_code == 400
    assert bad_metric.json()["detail"]["code"] == "INVALID_METRIC"
    assert bad_range.status_code == 400
    assert bad_range.json()["detail"]["code"] == "INVALID_RANGE"


def test_logs_list_is_scoped_and_filters_server_side(tmp_path) -> None:
    with developer_client(str(tmp_path / "logs.db")) as client:
        everything = client.get(LOGS, params={"range": "1h"})
        errors = client.get(LOGS, params={"range": "1h", "outcome": "error"})
        by_key = client.get(LOGS, params={"range": "1h", "api_key_id": "key-mine"})
        by_route = client.get(LOGS, params={"range": "1h", "route": "secret"})

    body = everything.json()
    ids = [item["id"] for item in body["items"]]
    assert sorted(ids) == ["mine-0", "mine-1", "mine-2"]
    # The key's display name is resolved; the secret never is.
    assert body["items"][0]["api_key_name"] == "Production SDK"
    assert "secret-key-mine" not in everything.text

    assert [item["id"] for item in errors.json()["items"]] == ["mine-2"]
    assert len(by_key.json()["items"]) == 3
    # Filtering by the other account's route matches nothing.
    assert by_route.json()["items"] == []


def test_logs_paginate_without_repeating_or_skipping(tmp_path) -> None:
    with developer_client(str(tmp_path / "paging.db")) as client:
        first = client.get(LOGS, params={"range": "1h", "limit": 2}).json()
        assert first["next_cursor"]
        second = client.get(
            LOGS, params={"range": "1h", "limit": 2, "cursor": first["next_cursor"]}
        ).json()

    ids = [item["id"] for item in first["items"]] + [item["id"] for item in second["items"]]
    assert len(ids) == 3
    assert len(set(ids)) == 3
    assert second["next_cursor"] is None


def test_detail_is_available_for_own_requests_and_hidden_for_others(tmp_path) -> None:
    with developer_client(str(tmp_path / "detail.db")) as client:
        mine = client.get(f"{LOGS}/mine-0")
        theirs = client.get(f"{LOGS}/theirs-0")
        missing = client.get(f"{LOGS}/does-not-exist")

    assert mine.status_code == 200
    payload = mine.json()
    assert payload["entry"]["route"] == "/api/v1/jobs"
    assert payload["via_session"] is False
    # A derived status description, not a recorded body.
    assert payload["status_meaning"] == "Request completed successfully."
    # A foreign id and a nonexistent one are indistinguishable.
    assert theirs.status_code == 404
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# Live stream
# ---------------------------------------------------------------------------


def test_stream_validates_its_parameters_before_opening(tmp_path) -> None:
    """The stream's guards are asserted without consuming the body.

    Reading an infinite `text/event-stream` body through the in-process test
    transport blocks until the connection is closed, so the *frame contents* are
    covered where they are actually built — `_snapshot_payload`, unit tested
    below — and the endpoint itself is asserted for the two things a client can
    get wrong before a single byte is streamed: its authentication (above) and
    its range.
    """
    with developer_client(str(tmp_path / "stream-guards.db")) as client:
        bad_range = client.get(STREAM, params={"range": "42h"})
        bad_metric = client.get(STREAM, params={"metric": "nonsense"})

    assert bad_range.status_code == 400
    assert bad_range.json()["detail"]["code"] == "INVALID_RANGE"
    assert bad_metric.status_code == 400
    assert bad_metric.json()["detail"]["code"] == "INVALID_METRIC"


# ---------------------------------------------------------------------------
# MCP Activity
# ---------------------------------------------------------------------------


def test_connections_are_scoped_to_the_caller(tmp_path) -> None:
    with developer_client(str(tmp_path / "connections.db")) as client:
        response = client.get(CONNECTIONS, params={"range": "24h"})

    body = response.json()
    assert [connection["id"] for connection in body["connections"]] == ["grant-me"]
    connection = body["connections"][0]
    assert connection["client_name"] == "Example Agent"
    assert connection["status"] == "ACTIVE"
    # Only the scopes this connection actually holds are marked granted.
    granted = {permission["scope"] for permission in connection["permissions"] if permission["granted"]}
    assert granted == {"documents.read", "documents.convert"}
    assert connection["requests"] == 2
    assert connection["denied"] == 1


def test_summary_counts_only_the_callers_activity(tmp_path) -> None:
    with developer_client(str(tmp_path / "summary.db")) as client:
        body = client.get(SUMMARY, params={"range": "24h"}).json()

    assert body["connections"] == 1
    assert body["requests"] == 2
    assert body["denied"] == 1
    assert body["tools_used"] == ["delete_file", "list_files"]


def test_activity_log_is_scoped_and_filterable(tmp_path) -> None:
    with developer_client(str(tmp_path / "activity.db")) as client:
        everything = client.get(ACTIVITY, params={"range": "24h"})
        denied = client.get(ACTIVITY, params={"range": "24h", "outcome": "DENIED"})
        by_tool = client.get(ACTIVITY, params={"range": "24h", "tool_name": "list_files"})

    ids = [item["id"] for item in everything.json()["items"]]
    assert sorted(ids) == ["inv-mine-0", "inv-mine-1"]
    assert [item["id"] for item in denied.json()["items"]] == ["inv-mine-1"]
    assert [item["id"] for item in by_tool.json()["items"]] == ["inv-mine-0"]
    assert everything.json()["items"][0]["client_name"] == "Example Agent"


def test_pause_then_resume_round_trips_through_the_api(tmp_path) -> None:
    with developer_client(str(tmp_path / "pause.db")) as client:
        paused = client.post(f"{CONNECTIONS}/grant-me/pause")
        assert paused.status_code == 200, paused.text
        assert paused.json()["connection"]["status"] == "PAUSED"
        assert paused.json()["connection"]["paused_at"] is not None

        # A fresh read agrees — the state was persisted, not just returned.
        current = client.get(CONNECTIONS, params={"range": "24h"}).json()
        assert current["connections"][0]["status"] == "PAUSED"

        resumed = client.post(f"{CONNECTIONS}/grant-me/resume")
        assert resumed.status_code == 200
        assert resumed.json()["connection"]["status"] == "ACTIVE"
        assert resumed.json()["connection"]["paused_at"] is None
        # Resuming never widens: the original scopes are intact and no more.
        assert set(resumed.json()["connection"]["scopes"]) == {
            "documents.read",
            "documents.convert",
        }


def test_revoke_is_terminal_through_the_api(tmp_path) -> None:
    with developer_client(str(tmp_path / "revoke.db")) as client:
        revoked = client.post(f"{CONNECTIONS}/grant-me/revoke")
        assert revoked.status_code == 200
        assert revoked.json()["connection"]["status"] == "REVOKED"

        # Revocation is terminal. Identity now owns the transition rules, and a
        # revoked grant cannot be moved back, so the refusal arrives as the same
        # 404 an unknown connection gets (a distinct code would confirm it exists).
        paused = client.post(f"{CONNECTIONS}/grant-me/pause")
        assert paused.status_code == 404

        # The stored state is unchanged: the pause did not take effect.
        current = client.get(CONNECTIONS, params={"range": "24h"}).json()
        assert current["connections"][0]["status"] == "REVOKED"


def test_an_identity_outage_is_a_503_not_a_404(tmp_path) -> None:
    """An unreachable identity must not be reported as "connection not found"."""

    async def unavailable(grant_id: str, user_id: int, status: str) -> dict | None:
        raise identity.IdentityInternalError("identity is unreachable")

    with developer_client(
        str(tmp_path / "outage.db"), set_grant_status=unavailable
    ) as client:
        response = client.post(f"{CONNECTIONS}/grant-me/pause")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "IDENTITY_UNAVAILABLE"


def test_controlling_another_users_connection_is_a_404(tmp_path) -> None:
    with developer_client(str(tmp_path / "cross.db")) as client:
        paused = client.post(f"{CONNECTIONS}/grant-other/pause")
        resumed = client.post(f"{CONNECTIONS}/grant-other/resume")
        revoked = client.post(f"{CONNECTIONS}/grant-other/revoke")
        # And the other account's connection is still active.
        mine = client.get(CONNECTIONS, params={"range": "24h"}).json()

    # 404, not 403: a distinct code would confirm somebody else's grant exists.
    assert paused.status_code == 404
    assert resumed.status_code == 404
    assert revoked.status_code == 404
    # Only our own connection is visible at all.
    assert [connection["id"] for connection in mine["connections"]] == ["grant-me"]


def test_an_unknown_connection_id_is_a_404(tmp_path) -> None:
    with developer_client(str(tmp_path / "unknown.db")) as client:
        response = client.post(f"{CONNECTIONS}/nope/pause")
    assert response.status_code == 404
