"""End-to-end MCP attachment upload over the real transport.

This is the flow the feature exists for: an agent mints an upload link, the
client's sandbox PUTs the real bytes with the capability header, the server
stores them through the ordinary upload pipeline, and ``get_upload_status``
reports both the Drive file and the conversion job the link asked for.

Everything runs against the real app (real SQLite, real MCP SDK transport, real
grant/folder enforcement) with only storage and the job queue replaced. Identity
is represented by the two things transform actually reads from it: a verified
access token and the ``oauth_grants`` row behind it. The token verifier is
therefore stubbed — signing tokens is identity's job — while the grant status,
scopes and folder binding the tools enforce stay in the database.
"""

import asyncio
import json
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Generator

from mcp.server.auth.provider import AccessToken
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from starlette.testclient import TestClient

import src.presentation.api.main as api_main
import src.presentation.mcp.dependencies as mcp_deps
import src.presentation.mcp.server as mcp_server
from src.domain.security.value_object.agent_access_scope import FolderAccess, HistoryScope
from src.infrastructure.adapters.repository.sql_mcp_grant_scope_repo import (
    SQLMCPGrantScopeRepository,
)
from src.infrastructure.config.settings import get_settings
from src.infrastructure.database.models import ConversionJobModel, MCPUploadIntentModel, UserModel
from src.infrastructure.database.session import Base, get_db_session
from src.presentation.api.dependencies.service_dependencies import (
    get_minio_download_adapter,
    get_minio_url_storage,
    get_session_cache,
)
from src.presentation.api.middleware.rate_limit import RateLimitMiddleware

#: A minimal, real PDF. The magic-byte check only needs the header, but the file
#: is a genuine one so the test would still pass if a converter ran on it.
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\nstartxref\n0\n%%EOF\n"
UPLOAD_PATH = "/api/v1/mcp/upload"
HEADER = "X-Transform-Upload"
PROTOCOL_VERSION = "2025-06-18"


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Identity, as transform sees it: a verified access token
# ---------------------------------------------------------------------------

#: token -> the SDK AccessToken identity's introspection would have produced.
_TOKENS: dict[str, AccessToken] = {}


class FakeTokenVerifier:
    """Stands in for identity's introspection endpoint.

    The real verifier calls ``IntrospectionClient`` and copies ``sub`` and
    ``grant_id`` into the claims. Faking exactly that boundary keeps the SDK
    middleware, the tool layer and the grant/folder enforcement real.
    """

    async def verify_token(self, token: str) -> AccessToken | None:
        return _TOKENS.get(token)


def _register_token(user_id: int, grant_id: str, scopes: list[str]) -> str:
    token = f"test-token-{uuid.uuid4()}"
    _TOKENS[token] = AccessToken(
        token=token,
        client_id="test-agent",
        scopes=scopes,
        expires_at=int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
        resource=get_settings().mcp_resource_url(),
        subject=str(user_id),
        claims={"sub": str(user_id), "grant_id": grant_id},
    )
    return token


# ---------------------------------------------------------------------------
# The app, over SQLite, with the MCP sub-app bound to the same database
# ---------------------------------------------------------------------------


async def _insert(db_path: str, *rows: Any) -> list[int]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    try:
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as session:
            session.add_all(list(rows))
            await session.commit()
            for row in rows:
                await session.refresh(row)
            return [getattr(row, "id", 0) for row in rows]
    finally:
        await engine.dispose()


async def _insert_grant(
    db_path: str, *, grant_id: str, user_id: int, scopes: str
) -> None:
    """The identity-owned grant row (transform only ever reads it)."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO oauth_grants "
                    "(id, user_id, client_id, client_name, scopes, status) "
                    "VALUES (:id, :user_id, 'test-agent', 'Test Agent', :scopes, 'ACTIVE')"
                ),
                {"id": grant_id, "user_id": user_id, "scopes": scopes},
            )
    finally:
        await engine.dispose()


async def _upsert_binding(
    db_path: str,
    *,
    grant_id: str,
    user_id: int,
    folder_access: FolderAccess = FolderAccess.ALL,
    folder_id: str | None = None,
) -> None:
    """The transform-owned folder/history half of the grant."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    try:
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as session:
            await SQLMCPGrantScopeRepository(session=session).upsert(
                grant_id=grant_id,
                user_id=user_id,
                folder_access=folder_access,
                folder_id=folder_id,
                history_scope=HistoryScope.AGENT,
            )
    finally:
        await engine.dispose()


def _sse_json(response: Any) -> dict[str, Any]:
    """Parse a Streamable-HTTP response that may be a single SSE frame."""
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line.split("data:", 1)[1].strip())
    return json.loads(response.text)


@dataclass
class MCPEnv:
    """A test client plus the seeding helpers these tests need."""

    client: TestClient
    db_path: str

    def seed_user(self, **overrides: Any) -> int:
        values: dict[str, Any] = {
            "username": "ada",
            "email": "ada@example.com",
            "hashed_password": "not-used-identity-owns-sign-in",
            "is_active": True,
            "email_verified": True,
        }
        values.update(overrides)
        return int(_run(_insert(self.db_path, UserModel(**values)))[0])

    def connect(
        self,
        user_id: int,
        *,
        scopes: tuple[str, ...] = ("documents.read", "documents.convert"),
        folder_access: FolderAccess = FolderAccess.ALL,
        folder_id: str | None = None,
    ) -> str:
        """Authorize a grant for ``user_id`` and return an access token for it."""
        grant_id = f"grant-{uuid.uuid4()}"
        _run(
            _insert_grant(
                self.db_path,
                grant_id=grant_id,
                user_id=user_id,
                scopes=" ".join(scopes),
            )
        )
        _run(
            _upsert_binding(
                self.db_path,
                grant_id=grant_id,
                user_id=user_id,
                folder_access=folder_access,
                folder_id=folder_id,
            )
        )
        return _register_token(user_id, grant_id, list(scopes))

    # -- MCP JSON-RPC over the real transport --------------------------

    def mcp_post(
        self, payload: dict[str, Any], *, token: str | None = None, path: str = "/mcp/"
    ) -> Any:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.post(path, json=payload, headers=headers)

    def call_tool(self, token: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Run one MCP tool call, performing ``initialize`` first when needed.

        A stateless Streamable-HTTP server treats each POST independently, so the
        initialize handshake is repeated rather than relying on a session id.
        """
        self.mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "transform-tests", "version": "1.0"},
                },
            },
            token=token,
        )
        response = self.mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            token=token,
        )
        assert response.status_code == 200, response.text
        frame = _sse_json(response)
        assert "error" not in frame, frame
        result = frame["result"]
        return result.get("structuredContent") or json.loads(
            result["content"][0]["text"]
        )


@contextmanager
def mcp_env(db_path: str) -> Generator[MCPEnv, None, None]:
    """The real app, over SQLite, with the MCP sub-app bound to the same file."""

    async def prepare_schema() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # Identity owns this table; transform reads a projection of it.
            await conn.execute(
                text(
                    "CREATE TABLE oauth_grants ("
                    "id VARCHAR(64) PRIMARY KEY, user_id INTEGER, client_id VARCHAR(255), "
                    "client_name VARCHAR(255), scopes VARCHAR(255), status VARCHAR(16), "
                    "resource VARCHAR(255), created_at DATETIME, last_used_at DATETIME, "
                    "paused_at DATETIME, revoked_at DATETIME)"
                )
            )
        await engine.dispose()

    _run(prepare_schema())

    # The MCP sub-app is not reachable from FastAPI's dependency_overrides, so
    # its session factory is patched instead; `open_mcp_scope` resolves it from
    # this module at call time.
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    original_factory = mcp_deps.get_session_factory
    mcp_deps.get_session_factory = lambda: factory  # type: ignore[assignment]

    async def override_db() -> Any:
        async with factory() as session:
            yield session

    async def no_op_initialize_database() -> None:
        return None

    original_init = api_main.initialize_database
    original_cors = api_main.apply_bucket_cors
    # Saved and restored deliberately: patching the CLASS affects every
    # middleware instance in the process, so leaving it patched makes unrelated
    # rate-limit tests see "always allowed" and fail their 429 assertions.
    original_is_allowed = RateLimitMiddleware._is_allowed
    original_create_server = mcp_server.create_mcp_server

    def create_server_with_identity_stub(token_verifier: Any = None) -> Any:
        # Signing/verification is identity's job; binding the server to the stub
        # keeps the SDK auth middleware, the tool layer and the grant enforcement
        # under test while removing the network call.
        return original_create_server(token_verifier=FakeTokenVerifier())

    api_main.initialize_database = no_op_initialize_database  # type: ignore[assignment]
    api_main.apply_bucket_cors = lambda: None  # type: ignore[assignment]
    mcp_server.create_mcp_server = create_server_with_identity_stub  # type: ignore[assignment]
    api_main.app.dependency_overrides[get_db_session] = override_db
    RateLimitMiddleware._is_allowed = _always_allowed  # type: ignore[method-assign]
    try:
        with TestClient(api_main.app) as client:
            yield MCPEnv(client=client, db_path=db_path)
    finally:
        api_main.app.dependency_overrides.clear()
        api_main.initialize_database = original_init  # type: ignore[assignment]
        api_main.apply_bucket_cors = original_cors  # type: ignore[assignment]
        mcp_server.create_mcp_server = original_create_server  # type: ignore[assignment]
        RateLimitMiddleware._is_allowed = original_is_allowed  # type: ignore[method-assign]
        mcp_deps.get_session_factory = original_factory  # type: ignore[assignment]
        _TOKENS.clear()
        _run(engine.dispose())


async def _always_allowed(self: Any, key: str, limit: int) -> bool:
    return True


class MemoryStorage:
    """Stand-in for ``MinioUrlStorageAdapter``, shared with the object store."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.removed: list[str] = []
        self.multipart_started: list[str] = []

    def generate_put_url(self, object_key: str) -> str:
        return f"https://storage.test/put/{object_key}"

    def generate_get_url(self, object_key: str, expires_in_minutes: int = 60) -> str:
        del expires_in_minutes
        return f"https://storage.test/get/{object_key}"

    def create_multipart_upload(self, object_key: str) -> str:
        self.multipart_started.append(object_key)
        return "mp-1"

    def generate_part_upload_url(
        self, object_key: str, part_number: int, upload_id: str, expires_in_minutes: int
    ) -> str:
        del object_key, upload_id, expires_in_minutes
        return f"https://storage.test/part/{part_number}"

    async def complete_multipart_upload(self, object_key, upload_id, parts) -> None:
        del object_key, upload_id, parts

    async def abort_multipart_upload(self, object_key, upload_id) -> None:
        del object_key, upload_id

    async def object_exists(self, object_key: str) -> bool:
        return object_key in self.objects

    async def stat_object(self, object_key: str) -> dict | None:
        data = self.objects.get(object_key)
        if data is None:
            return None
        return {"size": len(data), "content_type": "application/pdf"}

    async def read_object_head(self, object_key: str, max_bytes: int = 4096) -> bytes:
        return (self.objects.get(object_key) or b"")[:max_bytes]

    async def remove_object(self, object_key: str) -> bool:
        self.removed.append(object_key)
        return self.objects.pop(object_key, None) is not None


class MemoryObjectStore:
    def __init__(self, storage: MemoryStorage) -> None:
        self.storage = storage

    async def put_object(self, object_key: str, data: bytes) -> None:
        self.storage.objects[object_key] = data


class MemoryCache:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key: str, value: str, ttl=None) -> None:
        del ttl
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)


class FakeQueue:
    def __init__(self) -> None:
        self.published: list[str] = []

    async def publish_job(self, job, stream: str | None = None) -> None:
        del stream
        self.published.append(job.job_id)


_original_queue: object | None = None


def _install_overrides(env: MCPEnv, storage: MemoryStorage, cache: MemoryCache):
    global _original_queue
    queue = FakeQueue()
    api_main.app.dependency_overrides[get_minio_url_storage] = lambda: storage
    api_main.app.dependency_overrides[get_session_cache] = lambda: cache
    api_main.app.dependency_overrides[get_minio_download_adapter] = lambda: MemoryObjectStore(
        storage
    )
    _original_queue = mcp_deps.get_job_queue_port
    mcp_deps.get_job_queue_port = lambda: queue  # type: ignore[assignment]
    return queue


def _restore_overrides(_env: MCPEnv | None = None) -> None:
    global _original_queue
    if _original_queue is not None:
        mcp_deps.get_job_queue_port = _original_queue  # type: ignore[assignment]
        _original_queue = None


WRITE_SCOPES = ("documents.read", "documents.convert", "documents.write")


def _write_scope(env: MCPEnv) -> str:
    """An active connection holding read, convert and write."""
    user_id = env.seed_user()
    return env.connect(user_id, scopes=WRITE_SCOPES)


def test_a_sandbox_put_lands_the_file_and_starts_the_conversion(tmp_path) -> None:
    storage = MemoryStorage()
    cache = MemoryCache()
    with mcp_env(str(tmp_path / "mcp.db")) as env:
        queue = _install_overrides(env, storage, cache)
        try:
            token = _write_scope(env)

            link = env.call_tool(
                token,
                "create_upload_link",
                {"file_name": "sample.pdf", "target_format": "docx"},
            )
            assert link["ok"] is True, link
            assert link["upload_header_name"] == HEADER
            assert link["curl_command"].startswith("curl --fail -sS -X PUT ")
            assert "#" in link["upload_page_url"]
            # The capability is never in the query string the tool returns.
            assert "?" not in link["upload_url"]
            # No OAuth token or storage location is leaked into the result.
            serialized = str(link)
            assert token not in serialized
            assert "upload/" not in serialized

            response = env.client.put(
                UPLOAD_PATH,
                content=PDF,
                headers={HEADER: link["upload_capability"]},
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["ok"] is True
            assert body["file_id"]
            assert body["job_id"]
            assert body["status"] == "COMPLETED"

            status = env.call_tool(
                token, "get_upload_status", {"upload_id": link["upload_id"]}
            )
            assert status["ok"] is True, status
            assert status["status"] == "COMPLETED"
            assert status["file"]["file_id"] == body["file_id"]
            assert status["job"]["job_id"] == body["job_id"]
            assert token not in str(status)
            assert "file_key" not in str(status)
            assert "object_key" not in str(status)

            async def read_job() -> ConversionJobModel | None:
                async with mcp_deps.get_session_factory()() as session:
                    return await session.get(ConversionJobModel, body["job_id"])

            row = _run(read_job())
            assert row is not None
            # The conversion is attributed to the agent and to this grant, which
            # is what makes the history scope and the audit trail exact.
            assert row.origin == "MCP"
            assert row.grant_id
            assert queue.published == [body["job_id"]]

            # Replaying the capability is the same generic 404 as a bad one.
            replay = env.client.put(
                UPLOAD_PATH,
                content=PDF,
                headers={HEADER: link["upload_capability"]},
            )
            assert replay.status_code == 404
            assert replay.json()["detail"] == "This upload link is unavailable or has expired."
        finally:
            _restore_overrides(env)


def test_a_browser_multipart_post_works(tmp_path) -> None:
    storage = MemoryStorage()
    cache = MemoryCache()
    with mcp_env(str(tmp_path / "mcp.db")) as env:
        _install_overrides(env, storage, cache)
        try:
            token = _write_scope(env)
            link = env.call_tool(
                token, "create_upload_link", {"file_name": "sample.pdf"}
            )
            assert link["ok"] is True, link

            response = env.client.post(
                UPLOAD_PATH,
                files={"file": ("sample.pdf", PDF, "application/pdf")},
                headers={HEADER: link["upload_capability"]},
            )
            assert response.status_code == 200, response.text
            assert response.json()["file_id"]
            assert response.json()["status"] == "COMPLETED"
        finally:
            _restore_overrides(env)


def test_an_expired_link_is_the_generic_404(tmp_path) -> None:
    storage = MemoryStorage()
    cache = MemoryCache()
    with mcp_env(str(tmp_path / "mcp.db")) as env:
        _install_overrides(env, storage, cache)
        try:
            token = _write_scope(env)
            link = env.call_tool(
                token, "create_upload_link", {"file_name": "sample.pdf"}
            )
            assert link["ok"] is True, link

            async def expire() -> None:
                async with mcp_deps.get_session_factory()() as session:
                    row = await session.get(MCPUploadIntentModel, link["upload_id"])
                    assert row is not None
                    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()

            _run(expire())
            response = env.client.put(
                UPLOAD_PATH,
                content=PDF,
                headers={HEADER: link["upload_capability"]},
            )
            assert response.status_code == 404
            assert response.json()["detail"] == "This upload link is unavailable or has expired."
            assert storage.objects == {}
        finally:
            _restore_overrides(env)


def test_a_link_needs_the_write_permission(tmp_path) -> None:
    storage = MemoryStorage()
    cache = MemoryCache()
    with mcp_env(str(tmp_path / "mcp.db")) as env:
        _install_overrides(env, storage, cache)
        try:
            # read + convert only
            token = env.connect(
                env.seed_user(), scopes=("documents.read", "documents.convert")
            )
            refused = env.call_tool(
                token, "create_upload_link", {"file_name": "sample.pdf"}
            )
            assert refused["ok"] is False
            assert refused["required_scope"] == "documents.write"
            assert storage.objects == {}
        finally:
            _restore_overrides(env)


def test_url_import_is_refused_when_disabled(tmp_path) -> None:
    storage = MemoryStorage()
    cache = MemoryCache()
    with mcp_env(str(tmp_path / "mcp.db")) as env:
        _install_overrides(env, storage, cache)
        try:
            token = _write_scope(env)
            refused = env.call_tool(
                token,
                "import_file_from_url",
                {"url": "https://example.com/report.pdf"},
            )
            assert refused["ok"] is False
            assert refused["error"] == "URL import is not enabled on this server."
        finally:
            _restore_overrides(env)


def test_upload_status_is_scoped_to_the_uploading_connection(tmp_path) -> None:
    storage = MemoryStorage()
    cache = MemoryCache()
    with mcp_env(str(tmp_path / "mcp.db")) as env:
        _install_overrides(env, storage, cache)
        try:
            ada_token = _write_scope(env)
            link = env.call_tool(
                ada_token, "create_upload_link", {"file_name": "sample.pdf"}
            )
            assert link["ok"] is True
            env.client.put(
                UPLOAD_PATH,
                content=PDF,
                headers={HEADER: link["upload_capability"]},
            )

            # Another user cannot see it, and the answer is indistinguishable
            # from a nonexistent upload.
            bob_token = env.connect(
                env.seed_user(username="bob", email="bob@example.com"),
                scopes=WRITE_SCOPES,
            )
            foreign = env.call_tool(
                bob_token, "get_upload_status", {"upload_id": link["upload_id"]}
            )
            missing = env.call_tool(
                bob_token, "get_upload_status", {"upload_id": "does-not-exist"}
            )
            assert foreign == missing
            assert foreign["ok"] is False
        finally:
            _restore_overrides(env)
