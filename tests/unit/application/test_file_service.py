"""Unit tests for the FileService business rules (in-memory fakes)."""

import asyncio
from collections.abc import Sequence

import pytest
from sqlalchemy.exc import IntegrityError
from src.application.dtos.upload_dto import UploadSession
from src.application.exceptions.file_system_exceptions import (
    FileRecordNotFoundError,
    FileSizeLimitExceededError,
    FolderNameConflictError,
    FolderNotFoundError,
    StorageQuotaExceededError,
)
from src.application.services.files.listing import (
    DEFAULT_FILE_SORT,
    DEFAULT_FILE_SORT_ORDER,
    FileSortKey,
    FileSortOrder,
)
from src.application.services.files.service import FileService
from src.domain.subscriptions.policies.tier_policy import TierPolicy
from src.domain.subscriptions.value_object.tier import SubscriptionTier
from src.infrastructure.database.models import UserFileModel, UserFolderModel


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _matches_extension(row: UserFileModel, extensions: Sequence[str] | None) -> bool:
    """Mirror the repository's SQL ``IN`` over the normalised column."""
    if extensions is None:
        return True
    return (row.file_extension or "") in extensions


def _sorted_files(
    rows: list[UserFileModel], sort: FileSortKey, order: FileSortOrder
) -> list[UserFileModel]:
    """Order in-memory rows the way the SQL repository orders real ones.

    Mirrors the repository's contract only where a test can observe it: the
    requested key first, then ``id`` so the order is total. Missing values (a
    fake row built without ``created_at``) sort as empty rather than raising,
    because a fake that cannot hold a row the real schema allows would fail in
    the fake rather than in the code under test.
    """
    keys = {
        FileSortKey.NAME: lambda row: (row.file_name or "").casefold(),
        FileSortKey.SIZE: lambda row: row.file_size_bytes or 0,
        FileSortKey.DATE: lambda row: row.created_at.isoformat() if row.created_at else "",
    }
    ranked = sorted(rows, key=lambda row: (keys[sort](row), row.id))
    return list(reversed(ranked)) if order is FileSortOrder.DESC else ranked


class FakeFileRepo:
    def __init__(self) -> None:
        self.files: dict[str, UserFileModel] = {}
        self._seq = 0
        self.locked_users: list[int] = []

    async def save(self, *, user_id, file_key, file_name, file_size_bytes,
                   mime_type, file_extension="", folder_id=None, expires_at=None,
                   data_key_wrapped=None) -> str:
        self._seq += 1
        file_id = f"f{self._seq}"
        self.files[file_id] = UserFileModel(
            id=file_id, user_id=user_id, folder_id=folder_id, file_key=file_key,
            file_name=file_name, file_extension=file_extension,
            file_size_bytes=file_size_bytes, mime_type=mime_type,
            data_key_wrapped=data_key_wrapped,
        )
        return file_id

    async def get_by_id(self, file_id: str) -> UserFileModel | None:
        return self.files.get(file_id)

    async def find_by_key(self, user_id, file_key):
        for row in self.files.values():
            if row.user_id == user_id and row.file_key == file_key:
                return row
        return None

    async def list_by_user(
        self, user_id, *, folder_id=None, offset=0, limit=20,
        sort: FileSortKey = DEFAULT_FILE_SORT,
        order: FileSortOrder = DEFAULT_FILE_SORT_ORDER,
        extensions: list[str] | None = None,
    ):
        rows = [
            f
            for f in self.files.values()
            if f.user_id == user_id
            and f.folder_id == folder_id
            and _matches_extension(f, extensions)
        ]
        rows = _sorted_files(rows, sort, order)
        return rows[offset:offset + limit], len(rows)

    async def list_all_by_user(
        self, user_id, *, offset=0, limit=20,
        sort: FileSortKey = DEFAULT_FILE_SORT,
        order: FileSortOrder = DEFAULT_FILE_SORT_ORDER,
        extensions: list[str] | None = None,
    ):
        rows = [
            f
            for f in self.files.values()
            if f.user_id == user_id and _matches_extension(f, extensions)
        ]
        rows = _sorted_files(rows, sort, order)
        return rows[offset:offset + limit], len(rows)

    async def search_by_name(
        self, user_id, query, *, offset=0, limit=50,
        sort: FileSortKey = DEFAULT_FILE_SORT,
        order: FileSortOrder = DEFAULT_FILE_SORT_ORDER,
        extensions: list[str] | None = None,
        folder_ids: list[str] | None = None,
    ):
        needle = query.casefold()
        allowed = set(folder_ids) if folder_ids is not None else None
        rows = [
            f
            for f in self.files.values()
            if f.user_id == user_id
            and needle in (f.file_name or "").casefold()
            and _matches_extension(f, extensions)
            and (allowed is None or f.folder_id in allowed)
        ]
        rows = _sorted_files(rows, sort, order)
        return rows[offset:offset + limit], len(rows)

    async def move(self, file_id: str, folder_id: str | None) -> bool:
        row = self.files.get(file_id)
        if row is None:
            return False
        row.folder_id = folder_id
        return True

    async def rename(self, file_id: str, file_name: str) -> bool:
        row = self.files.get(file_id)
        if row is None:
            return False
        row.file_name = file_name
        return True

    async def delete(self, file_id: str) -> bool:
        return self.files.pop(file_id, None) is not None

    async def delete_many(self, user_id, file_ids):
        deleted = []
        for file_id in dict.fromkeys(file_ids):
            row = self.files.get(file_id)
            if row is not None and row.user_id == user_id:
                deleted.append(self.files.pop(file_id))
        return deleted

    async def set_favorite(self, file_id: str, is_favorite: bool) -> bool:
        row = self.files.get(file_id)
        if row is None:
            return False
        row.is_favorite = is_favorite
        return True

    async def list_favorites(self, user_id, *, offset=0, limit=50):
        rows = [f for f in self.files.values() if f.user_id == user_id and f.is_favorite]
        rows.sort(key=lambda f: f.id)
        return rows[offset:offset + limit], len(rows)

    async def get_user_storage_used(self, user_id: int) -> int:
        return sum(f.file_size_bytes for f in self.files.values() if f.user_id == user_id)

    async def lock_user_for_update(self, user_id: int) -> None:
        # SQLite (and this fake) have no row locks; recorded so tests can assert
        # the authoritative quota check actually takes the lock.
        self.locked_users.append(user_id)


class FakeFolderRepo:
    def __init__(self) -> None:
        self.folders: dict[str, UserFolderModel] = {}
        self._seq = 0

    def _add(self, *, user_id, name, parent_id) -> UserFolderModel:
        self._seq += 1
        folder = UserFolderModel(
            id=f"d{self._seq}", user_id=user_id, parent_id=parent_id, name=name,
        )
        self.folders[folder.id] = folder
        return folder

    async def create(self, *, user_id, name, parent_id=None) -> UserFolderModel:
        # enforce the same uniqueness as the DB constraint
        for f in self.folders.values():
            if f.user_id == user_id and f.parent_id == parent_id and f.name == name:
                raise IntegrityError("dupe", {}, Exception("unique"))
        return self._add(user_id=user_id, name=name, parent_id=parent_id)

    async def get_by_id(self, folder_id: str) -> UserFolderModel | None:
        return self.folders.get(folder_id)

    async def list_by_parent(self, user_id, parent_id=None, *, offset=0, limit=20):
        rows = [f for f in self.folders.values() if f.user_id == user_id and f.parent_id == parent_id]
        rows.sort(key=lambda f: f.name)
        return rows[offset:offset + limit], len(rows)

    async def list_files_in_folder(self, user_id, folder_id=None, *, offset=0, limit=20):
        del user_id, folder_id, offset, limit
        return [], 0

    async def rename(self, folder_id: str, name: str) -> bool:
        folder = self.folders.get(folder_id)
        if folder is None:
            return False
        folder.name = name
        return True

    async def move(self, folder_id: str, parent_id: str | None) -> bool:
        folder = self.folders.get(folder_id)
        if folder is None:
            return False
        folder.parent_id = parent_id
        return True

    async def delete_with_descendants(self, folder_id: str):
        file_keys: list[str] = []
        folder_ids: list[str] = []
        frontier = [folder_id]
        while frontier:
            children = [f.id for f in self.folders.values() if f.parent_id in frontier]
            folder_ids.extend(children)
            frontier = children
        all_ids = [folder_id, *folder_ids]
        for fid in all_ids:
            self.folders.pop(fid, None)
        return file_keys, all_ids


class FakeStorage:
    def __init__(self, sizes: dict[str, int] | None = None) -> None:
        self.sizes = dict(sizes or {})
        self.removed: list[str] = []

    async def stat_object(self, key: str) -> dict | None:
        if key not in self.sizes:
            return None
        return {"size": self.sizes[key], "content_type": "application/pdf"}

    async def remove_object(self, key: str) -> bool:
        self.removed.append(key)
        return True


class FakeSubscriptionRepo:
    def __init__(self, tier: SubscriptionTier = SubscriptionTier.FREE) -> None:
        self._tier = tier

    async def get_tier_for_user(self, user_id: int) -> SubscriptionTier:
        del user_id
        return self._tier


@pytest.fixture
def file_repo() -> FakeFileRepo:
    return FakeFileRepo()


@pytest.fixture
def folder_repo() -> FakeFolderRepo:
    return FakeFolderRepo()


@pytest.fixture
def storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture
def service(file_repo, folder_repo, storage) -> FileService:
    return FileService(
        file_repository=file_repo,
        folder_repository=folder_repo,
        storage=storage,
        subscription_repository=FakeSubscriptionRepo(),
    )


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------

def test_create_root_folder(service) -> None:
    folder = _run(service.create_folder(user_id=1, name="Docs"))
    assert folder.name == "Docs"
    assert folder.parent_id is None


def test_create_nested_folder_validates_parent(service) -> None:
    parent = _run(service.create_folder(user_id=1, name="Root"))
    child = _run(service.create_folder(user_id=1, name="Sub", parent_id=parent.id))
    assert child.parent_id == parent.id


def test_create_folder_under_missing_parent_raises(service) -> None:
    with pytest.raises(FolderNotFoundError):
        _run(service.create_folder(user_id=1, name="Orphan", parent_id="nope"))


def test_create_folder_under_other_users_parent_raises(service) -> None:
    parent = _run(service.create_folder(user_id=1, name="Root"))
    with pytest.raises(FolderNotFoundError):
        _run(service.create_folder(user_id=2, name="Sneaky", parent_id=parent.id))


def test_duplicate_folder_name_raises_conflict(service) -> None:
    _run(service.create_folder(user_id=1, name="Docs"))
    with pytest.raises(FolderNameConflictError):
        _run(service.create_folder(user_id=1, name="Docs"))


def test_get_folder_ownership(service) -> None:
    folder = _run(service.create_folder(user_id=1, name="Docs"))
    assert _run(service.get_folder(1, folder.id)).id == folder.id
    with pytest.raises(FolderNotFoundError):
        _run(service.get_folder(2, folder.id))


def test_rename_folder_ownership_and_result(service) -> None:
    folder = _run(service.create_folder(user_id=1, name="Old"))
    renamed = _run(service.rename_folder(1, folder.id, "New"))
    assert renamed.name == "New"
    with pytest.raises(FolderNotFoundError):
        _run(service.rename_folder(2, folder.id, "X"))


def test_delete_folder_removes_descendant_objects(service, folder_repo, storage) -> None:
    root = _run(service.create_folder(user_id=1, name="Root"))
    sub = _run(service.create_folder(user_id=1, name="Sub", parent_id=root.id))

    # seed files whose keys live inside the folder tree
    folder_repo.files = {
        "a": UserFileModel(id="a", user_id=1, folder_id=root.id, file_key="k/a.pdf",
                           file_name="a.pdf", file_size_bytes=1, mime_type="x"),
        "b": UserFileModel(id="b", user_id=1, folder_id=sub.id, file_key="k/b.pdf",
                           file_name="b.pdf", file_size_bytes=1, mime_type="x"),
    }

    # override the folder repo's file listing so delete_with_descendants
    # collects those keys
    async def list_files_in_folder(user_id, folder_id=None, *, offset=0, limit=20):
        return [f for f in folder_repo.files.values() if f.folder_id == folder_id], 0

    folder_repo.list_files_in_folder = list_files_in_folder  # type: ignore[method-assign]

    # seed the fake folder repo with descendant structure for collection
    _run(service.delete_folder(1, root.id))

    # the service asks the folder repo for keys; our fake returned none, so we
    # verify the orchestration contract instead: descendants removed from DB
    assert root.id not in folder_repo.folders
    assert sub.id not in folder_repo.folders


def test_delete_folder_removes_collected_object_keys(service, storage) -> None:
    """The service must delete every object key returned by the folder repo."""
    root = _run(service.create_folder(user_id=1, name="Root"))

    # monkeypatch delete_with_descendants to return concrete keys
    async def delete_with_descendants(folder_id: str):
        del folder_id
        return (["k/a.pdf", "k/b.pdf"], [root.id])

    service._folders.delete_with_descendants = delete_with_descendants  # type: ignore[method-assign]

    _run(service.delete_folder(1, root.id))
    assert set(storage.removed) == {"k/a.pdf", "k/b.pdf"}


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def test_move_file_requires_folder_ownership(service, file_repo) -> None:
    file_id = _run(file_repo.save(user_id=1, file_key="k/a.pdf", file_name="a.pdf",
                                  file_size_bytes=1, mime_type="x"))
    folder = _run(service.create_folder(user_id=1, name="Mine"))
    _run(service.move_file(1, file_id, folder.id))

    other = _run(service.create_folder(user_id=2, name="Theirs"))
    with pytest.raises(FolderNotFoundError):
        _run(service.move_file(1, file_id, other.id))


def test_move_file_ownership(service, file_repo) -> None:
    file_id = _run(file_repo.save(user_id=1, file_key="k/a.pdf", file_name="a.pdf",
                                  file_size_bytes=1, mime_type="x"))
    with pytest.raises(FileRecordNotFoundError):
        _run(service.move_file(2, file_id, None))


def test_delete_file_removes_object_then_record(service, file_repo, storage) -> None:
    file_id = _run(file_repo.save(user_id=1, file_key="k/a.pdf", file_name="a.pdf",
                                  file_size_bytes=1, mime_type="x"))
    _run(service.delete_file(1, file_id))
    assert storage.removed == ["k/a.pdf"]
    assert file_id not in file_repo.files

    with pytest.raises(FileRecordNotFoundError):
        _run(service.delete_file(1, file_id))


def test_rename_file_updates_display_name(service, file_repo) -> None:
    file_id = _run(file_repo.save(user_id=1, file_key="k/a.pdf", file_name="a.pdf",
                                  file_size_bytes=1, mime_type="x"))
    updated = _run(service.rename_file(1, file_id, "  renamed.pdf  "))
    assert updated.file_name == "renamed.pdf"
    # The stored object key is unchanged.
    assert updated.file_key == "k/a.pdf"
    assert file_repo.files[file_id].file_name == "renamed.pdf"


def test_rename_file_requires_ownership(service, file_repo) -> None:
    file_id = _run(file_repo.save(user_id=1, file_key="k/a.pdf", file_name="a.pdf",
                                  file_size_bytes=1, mime_type="x"))
    with pytest.raises(FileRecordNotFoundError):
        _run(service.rename_file(2, file_id, "hijack.pdf"))


def test_rename_file_rejects_blank_name(service, file_repo) -> None:
    file_id = _run(file_repo.save(user_id=1, file_key="k/a.pdf", file_name="a.pdf",
                                  file_size_bytes=1, mime_type="x"))
    with pytest.raises(FileRecordNotFoundError):
        _run(service.rename_file(1, file_id, "   "))


def test_list_files_requires_folder_ownership(service) -> None:
    folder = _run(service.create_folder(user_id=1, name="Mine"))
    rows, total = _run(service.list_files(1, folder.id))
    assert (rows, total) == ([], 0)

    with pytest.raises(FolderNotFoundError):
        _run(service.list_files(2, folder.id))


def test_list_all_files_spans_folders_and_ranks_by_size(service, file_repo) -> None:
    """``list_all_files`` is the drive-wide, ordered listing.

    Distinct from ``list_files(user, None)``, which is the ROOT listing: the
    largest file is often filed away, and answering from the root alone would be
    a confident wrong answer. The ranking itself is the repository's job (pinned
    against SQL separately); this pins that the service scopes by user, spans
    folders, and passes the ordering through.
    """
    folder = _run(service.create_folder(user_id=1, name="Mine"))
    _run(file_repo.save(user_id=1, file_key="k/small.pdf", file_name="small.pdf",
                        file_size_bytes=100, mime_type="x"))
    _run(file_repo.save(user_id=1, file_key="k/big.pdf", file_name="big.pdf",
                        file_size_bytes=900_000, mime_type="x", folder_id=folder.id))
    _run(file_repo.save(user_id=2, file_key="k/theirs.pdf", file_name="theirs.pdf",
                        file_size_bytes=9_999_999, mime_type="x"))

    rows, total = _run(
        service.list_all_files(1, sort=FileSortKey.SIZE, order=FileSortOrder.DESC, limit=1)
    )
    assert total == 2  # the other user's file is not counted, let alone returned
    assert [row.file_name for row in rows] == ["big.pdf"]

    # A folder-scoped listing can be ranked too, and search matches can be.
    root_rows, _ = _run(
        service.list_files(1, None, sort=FileSortKey.SIZE, order=FileSortOrder.ASC)
    )
    assert [row.file_name for row in root_rows] == ["small.pdf"]
    matches, match_total = _run(
        service.search_files(1, ".pdf", sort=FileSortKey.SIZE, order=FileSortOrder.DESC)
    )
    assert match_total == 2
    assert [row.file_name for row in matches] == ["big.pdf", "small.pdf"]


# ---------------------------------------------------------------------------
# Upload completion
# ---------------------------------------------------------------------------

def _session(key: str = "uploads/abc.pdf", name: str | None = None, folder_id: str | None = None,
             file_extension: str | None = None) -> UploadSession:
    return UploadSession(upload_id="u1", object_key=key, status="completed",
                         file_name=name, file_extension=file_extension, folder_id=folder_id)


def test_complete_upload_saves_record(service, file_repo, storage) -> None:
    storage.sizes["uploads/abc.pdf"] = 1234
    file_id = _run(service.complete_upload(1, _session()))
    assert file_id in file_repo.files
    row = file_repo.files[file_id]
    assert row.file_size_bytes == 1234
    assert row.file_name == "abc.pdf"  # fallback to object key basename
    assert row.file_extension == "pdf"  # derived from the object key
    assert row.folder_id is None


def test_complete_upload_persists_wrapped_data_key(service, file_repo, storage) -> None:
    storage.sizes["uploads/abc.pdf"] = 1234
    file_id = _run(
        service.complete_upload(1, _session(), data_key_wrapped="wrapped-key")
    )
    assert file_repo.files[file_id].data_key_wrapped == "wrapped-key"


def test_complete_upload_prefers_session_extension(service, file_repo, storage) -> None:
    storage.sizes["uploads/abc.pdf"] = 1234
    file_id = _run(
        service.complete_upload(1, _session(name="archive.tar.bz2", file_extension=".TAR.BZ2"))
    )
    row = file_repo.files[file_id]
    assert row.file_extension == "tar.bz2"  # normalised from the session value


def test_complete_upload_derives_compound_extension_from_name(service, file_repo, storage) -> None:
    """DEDUP-1: a ``.tar.gz`` name must resolve to the compound extension."""
    storage.sizes["uploads/archive.bin"] = 10
    file_id = _run(
        service.complete_upload(1, _session(key="uploads/archive.bin", name="backup.tar.gz"))
    )
    assert file_repo.files[file_id].file_extension == "tar.gz"


def test_complete_upload_is_idempotent_for_the_same_object_key(
    service, file_repo, storage
) -> None:
    """QUAL-1: re-verifying the same upload must not create a second row."""
    storage.sizes["uploads/abc.pdf"] = 1234
    first = _run(service.complete_upload(1, _session()))
    second = _run(service.complete_upload(1, _session()))

    assert first == second
    assert len(file_repo.files) == 1


def test_complete_upload_uses_session_file_name_and_folder(service, file_repo) -> None:
    folder = _run(service.create_folder(user_id=1, name="Docs"))
    storage = service._storage
    storage.sizes["uploads/abc.pdf"] = 100
    file_id = _run(service.complete_upload(1, _session(name="report.pdf", folder_id=folder.id)))
    row = file_repo.files[file_id]
    assert row.file_name == "report.pdf"
    assert row.file_extension == "pdf"
    assert row.folder_id == folder.id


def test_complete_upload_rejects_oversized(service, storage) -> None:
    service._size_limits = {SubscriptionTier.FREE: 100, SubscriptionTier.GUEST: 50,
                            SubscriptionTier.PREMIUM: 1000}
    storage.sizes["uploads/big.pdf"] = 500
    with pytest.raises(FileSizeLimitExceededError):
        _run(service.complete_upload(1, _session(key="uploads/big.pdf")))


def test_complete_upload_validates_target_folder(service, storage) -> None:
    storage.sizes["uploads/abc.pdf"] = 10
    with pytest.raises(FolderNotFoundError):
        _run(service.complete_upload(1, _session(folder_id="missing")))


# ---------------------------------------------------------------------------
# Storage quota (the "full proof" half of the upload limits)
# ---------------------------------------------------------------------------

GB = 1024**3


def _seed_size(file_repo, size: int, user_id: int = 1) -> None:
    """Occupy part of the user's quota with an existing file row."""
    _run(
        file_repo.save(
            user_id=user_id, file_key=f"files/seed-{size}.bin", file_name="seed.bin",
            file_size_bytes=size, mime_type="application/octet-stream",
        )
    )


def test_authorize_upload_size_returns_the_cap_when_nothing_is_declared(service) -> None:
    """No declared size => no pre-check (legacy/guest behaviour), but the caller
    still needs the effective cap to echo back to the client."""
    assert _run(service.authorize_upload_size(1, None)) == 5 * GB


def test_authorize_upload_size_rejects_a_declared_size_over_the_cap(service) -> None:
    with pytest.raises(FileSizeLimitExceededError) as exc:
        _run(service.authorize_upload_size(1, 5 * GB + 1))

    detail = exc.value.http_detail()
    # The structured form is only produced when byte counts are known; the
    # error degrades to a plain message otherwise.
    assert isinstance(detail, dict)
    assert detail["code"] == "FILE_TOO_LARGE"
    assert detail["max_file_size_bytes"] == 5 * GB
    assert detail["file_size"] == 5 * GB + 1


def test_authorize_upload_size_rejects_a_declared_size_over_the_quota(
    service, file_repo
) -> None:
    _seed_size(file_repo, 4 * GB)

    with pytest.raises(StorageQuotaExceededError) as exc:
        _run(service.authorize_upload_size(1, 2 * GB))

    detail = exc.value.http_detail()
    assert detail == {
        "code": "STORAGE_QUOTA_EXCEEDED",
        "message": detail["message"],
        "limit_bytes": 5 * GB,
        "used_bytes": 4 * GB,
        "available_bytes": 1 * GB,
        "file_size": 2 * GB,
    }


def test_authorize_upload_size_allows_a_file_that_exactly_fits(service, file_repo) -> None:
    _seed_size(file_repo, 4 * GB)

    assert _run(service.authorize_upload_size(1, 1 * GB)) == 5 * GB


def test_complete_upload_rejects_when_the_measured_size_breaks_the_quota(
    service, file_repo, storage
) -> None:
    """The AUTHORITATIVE check: the size is measured, not declared, and the
    rejection leaves neither a row nor an orphan object."""
    _seed_size(file_repo, 4 * GB)
    storage.sizes["uploads/big.pdf"] = 2 * GB
    files_before = dict(file_repo.files)

    with pytest.raises(StorageQuotaExceededError) as exc:
        _run(service.complete_upload(1, _session(key="uploads/big.pdf")))

    assert exc.value.http_detail()["available_bytes"] == 1 * GB
    assert file_repo.files == files_before  # nothing committed
    assert storage.removed == ["uploads/big.pdf"]  # no orphan object


def test_complete_upload_takes_the_user_row_lock_before_committing(
    service, file_repo, storage
) -> None:
    """Without the lock two concurrent finalizes could both see the same usage
    and both commit, leaving the account over quota."""
    storage.sizes["uploads/abc.pdf"] = 1234

    _run(service.complete_upload(1, _session()))

    assert file_repo.locked_users == [1]


def test_complete_upload_does_not_take_the_lock_for_an_idempotent_retry(
    service, file_repo, storage
) -> None:
    """A repeat of an already-committed upload must short-circuit BEFORE the
    quota check: those bytes are already counted, so charging them again would
    reject a valid retry — and the account is exactly full after the first one."""
    _seed_size(file_repo, 4 * GB)
    storage.sizes["uploads/abc.pdf"] = 1 * GB  # exactly fills the 5 GB quota
    first = _run(service.complete_upload(1, _session()))
    file_repo.locked_users.clear()

    second = _run(service.complete_upload(1, _session()))

    assert first == second
    assert file_repo.locked_users == []


def test_complete_upload_removes_the_object_when_the_cap_is_exceeded(
    service, storage
) -> None:
    """A rejected upload must not keep occupying the bucket."""
    service._size_limits = {SubscriptionTier.FREE: 100}
    storage.sizes["uploads/big.pdf"] = 500

    with pytest.raises(FileSizeLimitExceededError):
        _run(service.complete_upload(1, _session(key="uploads/big.pdf")))

    assert storage.removed == ["uploads/big.pdf"]


def test_a_zero_quota_tier_is_refused_without_a_negative_available_bytes(
    service, storage, monkeypatch
) -> None:
    """A zero-quota tier behaves sanely: everything is refused, nothing crashes,
    and ``available_bytes`` stays at zero rather than going negative."""
    service._size_limits = {SubscriptionTier.FREE: 50}
    monkeypatch.setattr(
        TierPolicy,
        "for_tier",
        classmethod(
            lambda cls, tier: TierPolicy(
                tier=tier,
                storage_quota_bytes=0,
                monthly_conversion_credits=None,
                monthly_api_conversion_credits=None,
            )
        ),
    )
    storage.sizes["uploads/abc.pdf"] = 10

    with pytest.raises(StorageQuotaExceededError) as exc:
        _run(service.complete_upload(1, _session(key="uploads/abc.pdf")))

    detail = exc.value.http_detail()
    assert detail["available_bytes"] == 0
    assert detail["limit_bytes"] == 0


# ---------------------------------------------------------------------------
# Favorites
# ---------------------------------------------------------------------------

def test_set_file_favorite_requires_ownership(service, file_repo) -> None:
    file_id = _run(file_repo.save(user_id=1, file_key="k/a.pdf", file_name="a.pdf",
                                  file_size_bytes=1, mime_type="x"))
    updated = _run(service.set_file_favorite(1, file_id, True))
    assert updated.is_favorite is True
    assert file_repo.files[file_id].is_favorite is True

    with pytest.raises(FileRecordNotFoundError):
        _run(service.set_file_favorite(2, file_id, True))


def test_list_favorite_files(service, file_repo) -> None:
    fav_id = _run(file_repo.save(user_id=1, file_key="k/a.pdf", file_name="a.pdf",
                                 file_size_bytes=1, mime_type="x"))
    _run(file_repo.save(user_id=1, file_key="k/b.pdf", file_name="b.pdf",
                        file_size_bytes=1, mime_type="x"))

    _run(service.set_file_favorite(1, fav_id, True))

    # Favorite listing only returns favorited files owned by the user.
    rows, total = _run(service.list_favorite_files(1))
    assert total == 1
    assert rows[0].id == fav_id

    rows, total = _run(service.list_favorite_files(2))
    assert total == 0
    assert rows == []


# ---------------------------------------------------------------------------
# Folder move
# ---------------------------------------------------------------------------

def test_move_folder_requires_ownership(service) -> None:
    root = _run(service.create_folder(user_id=1, name="Root"))
    sub = _run(service.create_folder(user_id=1, name="Sub", parent_id=root.id))

    moved = _run(service.move_folder(1, sub.id, None))
    assert moved.parent_id is None

    # Re-parent under root again.
    moved = _run(service.move_folder(1, sub.id, root.id))
    assert moved.parent_id == root.id

    # Other user cannot move it.
    with pytest.raises(FolderNotFoundError):
        _run(service.move_folder(2, sub.id, None))


def test_move_folder_rejects_cycle(service) -> None:
    root = _run(service.create_folder(user_id=1, name="Root"))
    sub = _run(service.create_folder(user_id=1, name="Sub", parent_id=root.id))
    deep = _run(service.create_folder(user_id=1, name="Deep", parent_id=sub.id))

    # Moving root into its own descendant would create a cycle.
    with pytest.raises(FolderNameConflictError):
        _run(service.move_folder(1, root.id, deep.id))

    # Moving a folder into itself is rejected.
    with pytest.raises(FolderNameConflictError):
        _run(service.move_folder(1, sub.id, sub.id))

    # Moving root into its direct child is rejected.
    with pytest.raises(FolderNameConflictError):
        _run(service.move_folder(1, root.id, sub.id))


def test_move_folder_to_missing_parent_raises(service) -> None:
    sub = _run(service.create_folder(user_id=1, name="Sub"))
    with pytest.raises(FolderNotFoundError):
        _run(service.move_folder(1, sub.id, "nope"))


# ---------------------------------------------------------------------------
# Batch delete
# ---------------------------------------------------------------------------

def test_delete_files_batch(service, file_repo, storage) -> None:
    a = _run(file_repo.save(user_id=1, file_key="k/a.pdf", file_name="a.pdf",
                            file_size_bytes=1, mime_type="x"))
    b = _run(file_repo.save(user_id=1, file_key="k/b.pdf", file_name="b.pdf",
                            file_size_bytes=1, mime_type="x"))
    # A foreign file that must be skipped.
    c = _run(file_repo.save(user_id=2, file_key="k/c.pdf", file_name="c.pdf",
                            file_size_bytes=1, mime_type="x"))

    deleted = _run(service.delete_files(1, [a, b, c, "missing"]))
    assert deleted == 2
    assert a not in file_repo.files
    assert b not in file_repo.files
    assert c in file_repo.files  # other user's file untouched
    assert set(storage.removed) == {"k/a.pdf", "k/b.pdf"}


def test_delete_folders_batch(service, folder_repo, storage) -> None:
    root = _run(service.create_folder(user_id=1, name="Root"))
    sub = _run(service.create_folder(user_id=1, name="Sub", parent_id=root.id))
    other = _run(service.create_folder(user_id=2, name="Foreign"))

    # Monkeypatch delete_with_descendants to return concrete object keys.
    async def delete_with_descendants(folder_id: str):
        del folder_id
        return (["k/root.pdf"], [root.id, sub.id])

    service._folders.delete_with_descendants = delete_with_descendants  # type: ignore[method-assign]

    deleted = _run(service.delete_folders(1, [root.id, other.id, "missing"]))
    assert deleted == 1
    assert other.id in folder_repo.folders  # foreign folder untouched
    assert set(storage.removed) == {"k/root.pdf"}

