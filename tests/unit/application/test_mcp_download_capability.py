"""MCP download capabilities are scoped, revocable and short-lived.

Transform issues these links, and after the identity split it authorizes them
against the **grant** rather than against a token record of its own: the grant's
status and scopes come from identity, the folder binding from transform. The
properties pinned here are the ones that make a bearer URL acceptable — tamper
and expiry are refused, and a revoked, paused, narrowed or re-bound grant stops
working on the very next redemption.
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from src.application.services.mcp.download_capability import (
    DownloadUnavailable,
    MCPDownloadCapabilities,
)
from src.domain.conversions.entities.conversion_job import ConversionJob
from src.domain.conversions.value_object.conversion_type import ConversionType
from src.domain.conversions.value_object.job_status import JobStatus
from src.domain.security.value_object.agent_access_scope import FolderAccess, HistoryScope
from src.domain.security.value_object.agent_scope import AgentScope
from src.infrastructure.adapters.repository.sql_mcp_grant_authority import GrantAuthority

NOW = 1_800_000_000
RESOURCE = "https://api.example.test/mcp"


class Fixture:
    def __init__(self) -> None:
        self.now = NOW
        self.grant = GrantAuthority(
            id="grant",
            user_id=7,
            client_id="client",
            scopes=(AgentScope.DOCUMENTS_READ,),
            status="ACTIVE",
            folder_access=FolderAccess.ALL,
            folder_id=None,
            history_scope=HistoryScope.AGENT,
        )
        self.job = ConversionJob(
            job_id="job", conversion=ConversionType("docx", "pdf"),
            input_file="input.docx", object_key="input/key", output_file="output/key.pdf",
            user_id=7, status=JobStatus.COMPLETED,
        )
        self.row: SimpleNamespace | None = SimpleNamespace(
            folder_id="child", data_key_wrapped="wrapped-file-key"
        )
        self.subtree = {"bound", "child"}
        self.service = MCPDownloadCapabilities(
            grants=self, conversions=self, files=self, folders=self,
            secret="test-secret", resource_url=RESOURCE, clock=lambda: self.now,
        )

    async def get_grant(self, grant_id):
        return self.grant if grant_id == self.grant.id else None

    async def get_conversion_job(self, job_id):
        return self.job if job_id == "job" else None

    async def find_by_key(self, user_id, file_key):
        assert user_id == 7 and file_key == "input/key"
        return self.row

    async def get_file(self, user_id, file_id):
        assert user_id == 7 and file_id == "file"
        return SimpleNamespace(
            id="file", user_id=7, file_key="file/key.pdf",
            file_name="report.pdf", folder_id="child",
            data_key_wrapped="wrapped-file-key",
        )

    async def resolve_folder_scope(self, user_id, folder_id):
        assert user_id == 7 and folder_id == "bound"
        return self.subtree

    async def issue(self):
        result = await self.service.create_link(self.grant.id, "job")
        assert result["expires_in_seconds"] == 300
        parsed = urlsplit(result["download_url"])
        assert parsed.scheme == "https"
        assert not parsed.query and parsed.path == "/api/v1/mcp/download"
        assert "grant" not in result["download_url"]
        return parsed.fragment


def test_link_authorizes_twice_and_expires() -> None:
    async def run():
        f = Fixture()
        token = await f.issue()
        target = await f.service.redeem(token)
        assert (target.user_id, target.output_key) == (7, "output/key.pdf")
        f.now += 301
        with pytest.raises(DownloadUnavailable):
            await f.service.redeem(token)
    asyncio.run(run())


def test_tampering_and_an_unknown_grant_are_denied() -> None:
    async def run():
        f = Fixture()
        token = await f.issue()
        with pytest.raises(DownloadUnavailable):
            await f.service.redeem(("A" if token[0] != "A" else "B") + token[1:])
        # A capability naming a grant that does not exist is refused outright,
        # exactly like a tampered one.
        with pytest.raises(DownloadUnavailable):
            await f.service.create_link("other-grant", "job")
    asyncio.run(run())


@pytest.mark.parametrize(
    "change", ["revoked", "paused", "scope", "deleted", "output", "owner"]
)
def test_capability_is_reauthorized_on_redeem(change: str) -> None:
    async def run():
        f = Fixture()
        token = await f.issue()
        if change == "revoked":
            f.grant = replace(f.grant, status="REVOKED")
        elif change == "paused":
            f.grant = replace(f.grant, status="PAUSED")
        elif change == "scope":
            f.grant = replace(f.grant, scopes=(AgentScope.DOCUMENTS_CONVERT,))
        elif change == "deleted":
            # Revocation also removes the transform-owned folder binding, which
            # is what an unknown grant looks like from here.
            f.grant = replace(f.grant, id="gone")
        elif change == "output":
            f.job.output_file = "output/replaced.pdf"
        else:
            f.job.user_id = 8
        with pytest.raises(DownloadUnavailable):
            await f.service.redeem(token)
    asyncio.run(run())


def test_restricted_folder_checked_at_issue_and_redemption() -> None:
    async def run():
        f = Fixture()
        f.grant = replace(f.grant, folder_access=FolderAccess.FOLDER, folder_id="bound")
        assert f.row is not None
        f.row.folder_id = "outside"
        with pytest.raises(DownloadUnavailable):
            await f.issue()
        f.row.folder_id = "child"
        token = await f.issue()
        f.row.folder_id = "outside"
        with pytest.raises(DownloadUnavailable):
            await f.service.redeem(token)
        f.row = None  # direct staging or deleted Drive source is not attributable
        with pytest.raises(DownloadUnavailable):
            await f.service.redeem(token)
        f.grant = replace(f.grant, folder_id=None)
        with pytest.raises(DownloadUnavailable):
            await f.service.create_link(f.grant.id, "job")
    asyncio.run(run())


@pytest.mark.parametrize("change", ["foreign", "missing", "pending", "no_output", "no_read"])
def test_cannot_issue_for_inaccessible_job(change: str) -> None:
    async def run():
        f = Fixture()
        if change == "foreign":
            f.job.user_id = 8
        elif change == "missing":
            f.job.job_id = "other"
            async def missing(job_id): return None
            f.service._conversions = SimpleNamespace(get_conversion_job=missing)
        elif change == "pending":
            f.job.status = JobStatus.PROCESSING
        elif change == "no_output":
            f.job.output_file = None
        else:
            # The GRANT's scopes are the authority, so "no read" means the
            # consent itself does not include documents.read.
            f.grant = replace(f.grant, scopes=(AgentScope.DOCUMENTS_CONVERT,))
        with pytest.raises(DownloadUnavailable):
            await f.service.create_link(f.grant.id, "job")
    asyncio.run(run())


def test_a_conversion_link_does_not_carry_the_input_fencr_key() -> None:
    async def run():
        f = Fixture()
        f.job.data_key_wrapped = "wrapped-input-key"
        target = await f.service.redeem(await f.issue())
        assert target.job_id == "job"
        assert target.data_key_wrapped is None

    asyncio.run(run())


def test_a_drive_file_link_authorizes_and_redeems() -> None:
    """C3: the same capability mechanism works for a Drive file, not just a job."""

    async def run():
        f = Fixture()
        link = await f.service.create_file_link(f.grant.id, "file")
        capability = link["download_url"].split("#", 1)[1]
        target = await f.service.redeem(capability)
        assert target.file_id == "file"
        assert target.output_key == "file/key.pdf"
        assert target.file_name == "report.pdf"
        assert target.job_id is None
        assert target.data_key_wrapped == "wrapped-file-key"

    asyncio.run(run())
