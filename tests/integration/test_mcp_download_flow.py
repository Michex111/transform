"""Real SQLite repositories and HTTP redemption for MCP download links.

The capability is issued against a grant, and both halves of that grant are
exercised here through the real adapters: the identity-owned ``oauth_grants``
row (status and scopes, read through a projection) and the transform-owned
folder binding. A folder that moves outside the binding, or a grant identity
revokes, must stop a link that is already in the user's hands.
"""

import asyncio
import io
from urllib.parse import urlsplit

from fastapi import FastAPI
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.testclient import TestClient

from src.application.services.mcp.download_capability import DownloadUnavailable
from src.domain.conversions.value_object.job_status import JobStatus
from src.domain.security.value_object.agent_access_scope import FolderAccess, HistoryScope
from src.infrastructure.adapters.repository.sql_mcp_grant_scope_repo import (
    SQLMCPGrantScopeRepository,
)
from src.infrastructure.database.models import (
    ConversionJobModel,
    UserFileModel,
    UserFolderModel,
)
from src.infrastructure.database.session import Base, get_db_session
from src.presentation.api.dependencies.mcp_download import build_mcp_download_capabilities
from src.presentation.api.dependencies.service_dependencies import get_encryption_service, get_minio_download_adapter
from src.presentation.api.routers.v1.mcp_download import router

GRANT = "grant"


class Storage:
    def get_object_stream(self, key):
        assert key == "output/document.pdf"
        return io.BytesIO(b"converted")


def test_real_repositories_enforce_folder_changes_and_revocation(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'download.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def seed():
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
            await conn.execute(
                text(
                    "INSERT INTO oauth_grants (id, user_id, client_id, client_name, scopes, status) "
                    "VALUES (:id, 7, 'client', 'client', 'documents.read', 'ACTIVE')"
                ),
                {"id": GRANT},
            )
        async with factory() as db:
            db.add_all([
                UserFolderModel(id="bound", user_id=7, name="bound"),
                UserFolderModel(id="child", user_id=7, parent_id="bound", name="child"),
                UserFolderModel(id="outside", user_id=7, name="outside"),
                UserFileModel(id="file", user_id=7, folder_id="child", file_key="input/key",
                              file_name="doc.docx", file_extension="docx", file_size_bytes=8,
                              mime_type="application/octet-stream"),
                ConversionJobModel(job_id="job", user_id=7, status=JobStatus.COMPLETED,
                                   source_format="docx", target_format="pdf", input_file="doc.docx",
                                   object_key="input/key", output_file="output/document.pdf"),
            ])
            await db.commit()
            await SQLMCPGrantScopeRepository(session=db).upsert(
                grant_id=GRANT,
                user_id=7,
                folder_access=FolderAccess.FOLDER,
                folder_id="bound",
                history_scope=HistoryScope.AGENT,
            )

    async def issue():
        async with factory() as db:
            return await build_mcp_download_capabilities(db).create_link(GRANT, "job")

    async def set_folder(folder):
        async with factory() as db:
            row = await db.get(UserFileModel, "file")
            assert row is not None
            row.folder_id = folder
            await db.commit()

    async def revoke():
        async with factory() as db:
            await db.execute(
                text("UPDATE oauth_grants SET status = 'REVOKED' WHERE id = :id"),
                {"id": GRANT},
            )
            await db.commit()

    async def override_db():
        async with factory() as db:
            yield db

    asyncio.run(seed())
    capability = urlsplit(asyncio.run(issue())["download_url"]).fragment
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db_session] = override_db
    app.dependency_overrides[get_minio_download_adapter] = lambda: Storage()
    app.dependency_overrides[get_encryption_service] = lambda: None
    try:
        with TestClient(app) as c:
            assert c.post("/api/v1/mcp/download/redeem", data={"capability": capability}).content == b"converted"
            asyncio.run(set_folder("outside"))
            assert c.post("/api/v1/mcp/download/redeem", data={"capability": capability}).status_code == 404
            with pytest.raises(DownloadUnavailable):
                asyncio.run(issue())
            asyncio.run(set_folder("child"))
            asyncio.run(revoke())
            assert c.post("/api/v1/mcp/download/redeem", data={"capability": capability}).status_code == 404
            with pytest.raises(DownloadUnavailable):
                asyncio.run(issue())
    finally:
        asyncio.run(engine.dispose())
