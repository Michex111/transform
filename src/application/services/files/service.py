"""Application service for the user file system.

Orchestrates the file/folder repositories, object storage metadata
operations, and subscription-based size limits. Routers stay thin and the
business rules (ownership, size limits, recursive-delete coordination) are
unit-testable here.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

import asyncio

from sqlalchemy.exc import IntegrityError

from src.application.dtos.upload_dto import UploadSession
from src.application.exceptions.file_system_exceptions import (
    FileRecordNotFoundError,
    FileSizeLimitExceededError,
    FileTypeMismatchError,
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
from src.application.services.files.magic import validate_upload_signature
from src.application.services.files.mime_types import (
    FALLBACK_MIME_TYPE,
    GENERIC_MIME_TYPES,
    mime_type_for,
)
from src.application.services.files.upload_limits import default_size_limits
from src.domain.subscriptions.policies.storage_quota import evaluate_storage_quota
from src.domain.subscriptions.policies.tier_policy import TierPolicy
from src.domain.subscriptions.value_object.tier import SubscriptionTier
from src.infrastructure.adapters.storage.sanitize import (
    extension_from_filename,
    normalize_extension,
)
from src.infrastructure.database.models import UserFileModel, UserFolderModel


class FileRepositoryPort(Protocol):
    """Persists user file records."""

    async def save(
        self, *, user_id: int, file_key: str, file_name: str,
        file_size_bytes: int, mime_type: str, file_extension: str = "",
        folder_id: str | None = None, expires_at=None,
        data_key_wrapped: str | None = None,
    ) -> str: ...

    async def get_by_id(self, file_id: str) -> UserFileModel | None: ...

    async def list_by_ids(self, user_id: int, file_ids: list[str]) -> list[UserFileModel]:
        """Many of a user's files in one query, scoped to ``user_id``."""
        ...

    async def find_by_key(
        self, user_id: int, file_key: str,
    ) -> UserFileModel | None: ...

    async def list_by_user(
        self, user_id: int, *, folder_id: str | None = None,
        offset: int = 0, limit: int = 20,
        sort: FileSortKey = DEFAULT_FILE_SORT,
        order: FileSortOrder = DEFAULT_FILE_SORT_ORDER,
        extensions: Sequence[str] | None = None,
    ) -> tuple[list[UserFileModel], int]: ...

    async def list_all_by_user(
        self, user_id: int, *, offset: int = 0, limit: int = 20,
        sort: FileSortKey = DEFAULT_FILE_SORT,
        order: FileSortOrder = DEFAULT_FILE_SORT_ORDER,
        extensions: Sequence[str] | None = None,
    ) -> tuple[list[UserFileModel], int]:
        """Every file the user owns, in any folder, ordered by the database."""
        ...

    async def search_by_name(
        self, user_id: int, query: str, *, offset: int = 0, limit: int = 50,
        sort: FileSortKey = DEFAULT_FILE_SORT,
        order: FileSortOrder = DEFAULT_FILE_SORT_ORDER,
        extensions: Sequence[str] | None = None,
        folder_ids: Sequence[str] | None = None,
    ) -> tuple[list[UserFileModel], int]:
        """Name-substring search across every folder the user owns."""
        ...

    async def move(self, file_id: str, folder_id: str | None) -> bool: ...

    async def rename(self, file_id: str, file_name: str) -> bool: ...

    async def set_favorite(self, file_id: str, is_favorite: bool) -> bool: ...

    async def list_favorites(
        self, user_id: int, *, offset: int = 0, limit: int = 50,
    ) -> tuple[list[UserFileModel], int]: ...

    async def delete(self, file_id: str) -> bool: ...

    async def delete_many(
        self, user_id: int, file_ids: list[str],
    ) -> list[UserFileModel]: ...

    async def get_user_storage_used(self, user_id: int) -> int:
        """SUM(file_size_bytes) across the user's files.

        This is the number the dashboard shows; the quota checks must use the
        same source, because a limit check that disagrees with the figure in the
        UI is worse than no check at all. (Note: ``user_subscriptions
        .used_storage_bytes`` is NOT this — nothing maintains it, so it reads 0.)
        """
        ...

    async def lock_user_for_update(self, user_id: int) -> None:
        """Serialise concurrent storage commits for one user.

        Takes a row lock on the user so two finalizes cannot both read the same
        pre-insert usage, both decide they fit, and both commit — which would
        leave the account over quota. The lock is released when the enclosing
        transaction commits (the insert) or rolls back.
        """
        ...


class FolderRepositoryPort(Protocol):
    """Persists the user folder hierarchy."""

    async def create(
        self, *, user_id: int, name: str, parent_id: str | None = None,
    ) -> UserFolderModel: ...

    async def get_by_id(self, folder_id: str) -> UserFolderModel | None: ...

    async def list_by_parent(
        self, user_id: int, parent_id: str | None, *, offset: int = 0, limit: int = 20,
    ) -> tuple[list[UserFolderModel], int]: ...

    async def list_files_in_folder(
        self, user_id: int, folder_id: str | None, *, offset: int = 0, limit: int = 20,
    ) -> tuple[list[UserFileModel], int]: ...

    async def rename(self, folder_id: str, name: str) -> bool: ...

    async def move(self, folder_id: str, parent_id: str | None) -> bool: ...

    async def delete_with_descendants(
        self, folder_id: str,
    ) -> tuple[list[str], list[str]]: ...

    async def list_subtree_ids(self, folder_id: str) -> list[str]:
        """Every descendant folder id of ``folder_id`` (excluding itself)."""
        ...


class SubscriptionTierPort(Protocol):
    """Reads the actor's subscription tier."""

    async def get_tier_for_user(self, user_id: int) -> SubscriptionTier: ...


class FileStorageOperations(Protocol):
    """Minimal object-storage surface used by the file system."""

    async def stat_object(self, object_key: str) -> dict | None: ...

    async def read_object_head(self, object_key: str, max_bytes: int = 4096) -> bytes: ...

    async def remove_object(self, object_key: str) -> bool: ...


# Tier → max upload size (bytes). Single source of truth lives in
# ``application/services/files/upload_limits.py`` so the dashboard reports the same
# number this service enforces.


class FileService:
    """Owns the rules for folders, files and verified uploads."""

    def __init__(
        self,
        file_repository: FileRepositoryPort,
        folder_repository: FolderRepositoryPort,
        storage: FileStorageOperations,
        subscription_repository: SubscriptionTierPort,
        size_limits: dict[SubscriptionTier, int] | None = None,
    ):
        self._files = file_repository
        self._folders = folder_repository
        self._storage = storage
        self._subscriptions = subscription_repository
        self._size_limits = size_limits or default_size_limits()

    # ------------------------------------------------------------------
    # Folders
    # ------------------------------------------------------------------

    async def create_folder(
        self, user_id: int, name: str, parent_id: str | None = None,
    ) -> UserFolderModel:
        """Create a folder inside an owned parent (root when ``parent_id`` is None)."""
        if parent_id is not None:
            await self.get_folder(user_id, parent_id)
        try:
            return await self._folders.create(
                user_id=user_id, name=name.strip(), parent_id=parent_id,
            )
        except IntegrityError as exc:
            raise FolderNameConflictError() from exc

    async def get_folder(self, user_id: int, folder_id: str) -> UserFolderModel:
        """Fetch a folder owned by the user, else raise FolderNotFoundError."""
        folder = await self._folders.get_by_id(folder_id)
        if folder is None or folder.user_id != user_id:
            raise FolderNotFoundError()
        return folder

    async def resolve_folder_scope(self, user_id: int, folder_id: str) -> set[str] | None:
        """The ids in ``folder_id``'s subtree, including the folder itself.

        Returns the exact set of folder ids an agent confined to ``folder_id``
        may reach, or **None** when the folder does not exist or is not owned by
        ``user_id``. The two failure cases deliberately return the same value so
        a caller cannot use this to probe whether a folder id exists for another
        account — "not yours" and "not there" are indistinguishable.

        A caller must treat ``None`` as a denial, not as "unrestricted". It is
        the caller's job to decide what an unrestricted grant means; this method
        only ever answers for a concrete folder.
        """
        folder = await self._folders.get_by_id(folder_id)
        if folder is None or folder.user_id != user_id:
            return None
        descendants = await self._folders.list_subtree_ids(folder.id)
        return {folder.id, *descendants}

    async def list_root_folders(
        self, user_id: int, *, offset: int = 0, limit: int = 20,
    ) -> tuple[list[UserFolderModel], int]:
        return await self._folders.list_by_parent(user_id, parent_id=None, offset=offset, limit=limit)

    async def get_folder_contents(
        self, user_id: int, folder_id: str, *, offset: int = 0, limit: int = 50,
    ) -> tuple[UserFolderModel, list[UserFolderModel], int, list[UserFileModel], int]:
        """Return (folder, subfolders, total_folders, files, total_files)."""
        folder = await self.get_folder(user_id, folder_id)
        subfolders, total_folders = await self._folders.list_by_parent(
            user_id, parent_id=folder.id, offset=offset, limit=limit,
        )
        files, total_files = await self._folders.list_files_in_folder(
            user_id, folder_id=folder.id, offset=offset, limit=limit,
        )
        return folder, subfolders, total_folders, files, total_files

    async def rename_folder(self, user_id: int, folder_id: str, name: str) -> UserFolderModel:
        folder = await self.get_folder(user_id, folder_id)
        try:
            renamed = await self._folders.rename(folder.id, name.strip())
        except IntegrityError as exc:
            raise FolderNameConflictError() from exc
        if not renamed:
            raise FolderNotFoundError()
        updated = await self._folders.get_by_id(folder.id)
        assert updated is not None
        return updated

    async def move_folder(
        self, user_id: int, folder_id: str, parent_id: str | None,
    ) -> UserFolderModel:
        """Move a folder under a new parent (or to root when ``parent_id`` is
        None). Rejects moving a folder into itself or one of its descendants,
        which would create a cycle.
        """
        folder = await self.get_folder(user_id, folder_id)

        if parent_id is not None:
            # Validate target ownership.
            await self.get_folder(user_id, parent_id)
            # Reject self-move and moves that would introduce a cycle: the
            # target may not be the folder itself or one of its descendants.
            if parent_id == folder.id or await self._is_descendant(parent_id, folder.id):
                raise FolderNameConflictError()

        try:
            moved = await self._folders.move(folder.id, parent_id)
        except IntegrityError as exc:
            raise FolderNameConflictError() from exc
        if not moved:
            raise FolderNotFoundError()
        updated = await self._folders.get_by_id(folder.id)
        assert updated is not None
        return updated

    async def _is_descendant(self, folder_id: str, ancestor_id: str) -> bool:
        """Return True if ``folder_id`` is a descendant of ``ancestor_id``.

        Walks up the parent chain from ``folder_id``; if ``ancestor_id`` is
        reached (or a cycle is detected) before the root, returns True.
        """
        seen: set[str] = set()
        # Start from the folder itself.
        current = await self._folders.get_by_id(folder_id)
        while current is not None and current.parent_id is not None:
            if current.parent_id in seen:
                return True
            seen.add(current.parent_id)
            if current.parent_id == ancestor_id:
                return True
            current = await self._folders.get_by_id(current.parent_id)
        return False

    async def delete_folder(self, user_id: int, folder_id: str) -> None:
        """Delete a folder recursively — DB rows and object-storage keys."""
        folder = await self.get_folder(user_id, folder_id)
        file_keys, _ = await self._folders.delete_with_descendants(folder.id)
        for key in file_keys:
            await self._storage.remove_object(key)

    # ------------------------------------------------------------------
    # Files
    # ------------------------------------------------------------------

    async def get_file(self, user_id: int, file_id: str) -> UserFileModel:
        """Fetch a file owned by the user, else raise FileRecordNotFoundError."""
        row = await self._files.get_by_id(file_id)
        if row is None or row.user_id != user_id:
            raise FileRecordNotFoundError()
        return row

    async def find_by_key(self, user_id: int, file_key: str) -> UserFileModel | None:
        """The caller's file row for a stored object key, if any.

        Used where only an object key is known — a conversion job's input, or a
        workspace artifact — and ownership plus folder confinement must still be
        proved. Returns ``None`` rather than raising so the caller can answer
        "not found" without distinguishing "another user's" from "does not
        exist".
        """
        return await self._files.find_by_key(user_id, file_key)

    async def get_owned_files(
        self, user_id: int, file_ids: list[str]
    ) -> list[UserFileModel]:
        """Resolve a selection of ids to the caller's own files, in order.

        One query instead of one per id, which is what keeps a batch's fan-out
        bounded by its size rather than by the number of round trips.

        Two properties the batch and workflow paths depend on:

        * **Ownership is applied by the query**, not by the caller. An id that
          belongs to another account is simply absent from the result, so it
          cannot be converted and its existence is not confirmed.
        * **The caller's order is preserved** (and duplicates collapsed), so
          the items in a response line up with the files the user selected
          rather than with whatever order the database returned.

        Missing and not-owned ids are omitted rather than raising: a batch
        reports them per item, and a caller that needs an error should use
        :meth:`get_file`.
        """
        unique_ids = list(dict.fromkeys(file_ids))
        if not unique_ids:
            return []
        rows = await self._files.list_by_ids(user_id, unique_ids)
        by_id = {row.id: row for row in rows}
        return [by_id[file_id] for file_id in unique_ids if file_id in by_id]

    async def list_files(
        self, user_id: int, folder_id: str | None = None, *, offset: int = 0, limit: int = 20,
        sort: FileSortKey = DEFAULT_FILE_SORT,
        order: FileSortOrder = DEFAULT_FILE_SORT_ORDER,
        extensions: Sequence[str] | None = None,
    ) -> tuple[list[UserFileModel], int]:
        """List files inside a folder (or root). Validates folder ownership."""
        if folder_id is not None:
            await self.get_folder(user_id, folder_id)
        return await self._files.list_by_user(
            user_id, folder_id=folder_id, offset=offset, limit=limit,
            sort=sort, order=order, extensions=extensions,
        )

    async def list_all_files(
        self, user_id: int, *, offset: int = 0, limit: int = 20,
        sort: FileSortKey = DEFAULT_FILE_SORT,
        order: FileSortOrder = DEFAULT_FILE_SORT_ORDER,
        extensions: Sequence[str] | None = None,
    ) -> tuple[list[UserFileModel], int]:
        """List a user's files across EVERY folder, ordered by the database.

        Distinct from :meth:`list_files` with ``folder_id=None``, which lists the
        root only. "What is my largest file?" is a question about the whole
        drive, so it needs this one — a filed-away document is still in the
        drive, and answering from the root alone would be a confident wrong
        answer rather than an incomplete one.

        With ``extensions`` set this is also what makes "list my PDFs" correct:
        every PDF the user owns, wherever it has been filed.
        """
        return await self._files.list_all_by_user(
            user_id, offset=offset, limit=limit, sort=sort, order=order,
            extensions=extensions,
        )

    async def search_files(
        self, user_id: int, query: str, *, offset: int = 0, limit: int = 50,
        sort: FileSortKey = DEFAULT_FILE_SORT,
        order: FileSortOrder = DEFAULT_FILE_SORT_ORDER,
        extensions: Sequence[str] | None = None,
        folder_ids: Sequence[str] | None = None,
    ) -> tuple[list[UserFileModel], int]:
        """Find a user's files by name substring, across every folder.

        A thin pass-through to the repository, but it exists so callers (the
        assistant's toolbox in particular) stay on the service — which owns the
        ownership rule — instead of reaching into a repository and being free to
        forget the ``user_id`` scope. An empty ``query`` is answered with an
        empty result rather than "everything", because a search for nothing is
        not a listing.

        ``sort``/``order`` rank the matches, so "my biggest invoice" can be one
        call instead of a fetch-then-sort in the caller.

        ``folder_ids`` restricts the search to those folders (no-op when
        ``None``). The MCP toolbox passes an agent's folder subtree here so a
        name search can never surface a file outside the agent's confinement.
        """
        if not query.strip():
            return [], 0
        return await self._files.search_by_name(
            user_id, query, offset=offset, limit=limit, sort=sort, order=order,
            extensions=extensions, folder_ids=folder_ids,
        )

    async def move_file(
        self, user_id: int, file_id: str, folder_id: str | None,
    ) -> UserFileModel:
        """Move a file into a folder (or to root when ``folder_id`` is None)."""
        row = await self.get_file(user_id, file_id)
        if folder_id is not None:
            await self.get_folder(user_id, folder_id)
        if not await self._files.move(row.id, folder_id):
            raise FileRecordNotFoundError()
        updated = await self._files.get_by_id(row.id)
        assert updated is not None
        return updated

    async def rename_file(self, user_id: int, file_id: str, file_name: str) -> UserFileModel:
        """Rename a file's display name (the stored object key is unchanged)."""
        row = await self.get_file(user_id, file_id)
        cleaned = file_name.strip()
        if not cleaned:
            raise FileRecordNotFoundError()
        if not await self._files.rename(row.id, cleaned):
            raise FileRecordNotFoundError()
        updated = await self._files.get_by_id(row.id)
        assert updated is not None
        return updated

    async def set_file_favorite(self, user_id: int, file_id: str, is_favorite: bool) -> UserFileModel:
        """Set or clear the favorite flag on a file owned by the user."""
        row = await self.get_file(user_id, file_id)
        if not await self._files.set_favorite(row.id, is_favorite):
            raise FileRecordNotFoundError()
        updated = await self._files.get_by_id(row.id)
        assert updated is not None
        return updated

    async def list_favorite_files(
        self, user_id: int, *, offset: int = 0, limit: int = 50,
    ) -> tuple[list[UserFileModel], int]:
        """List the user's favorite files (newest first) plus total count."""
        return await self._files.list_favorites(user_id, offset=offset, limit=limit)

    async def delete_file(self, user_id: int, file_id: str) -> None:
        """Delete a file: object first, then the DB record."""
        row = await self.get_file(user_id, file_id)
        await self._storage.remove_object(row.file_key)
        await self._files.delete(row.id)

    async def delete_files(self, user_id: int, file_ids: list[str]) -> int:
        """Delete each owned file (object + DB record). Returns the number of
        files actually removed. Unknown/foreign ids are skipped.

        The owned rows are fetched and deleted in a single statement each
        (instead of 2 SELECTs + 1 COMMIT per id), then the object-storage
        deletes are fanned out concurrently.
        """
        rows = await self._files.delete_many(user_id, file_ids)
        if rows:
            await asyncio.gather(
                *(self._storage.remove_object(row.file_key) for row in rows)
            )
        return len(rows)

    async def delete_folders(self, user_id: int, folder_ids: list[str]) -> int:
        """Delete each owned folder recursively (DB subtree + object keys).
        Returns the number of folders actually removed. Unknown/foreign ids are
        skipped."""
        deleted = 0
        for folder_id in folder_ids:
            try:
                folder = await self.get_folder(user_id, folder_id)
            except FolderNotFoundError:
                continue
            file_keys, _ = await self._folders.delete_with_descendants(folder.id)
            for key in file_keys:
                await self._storage.remove_object(key)
            deleted += 1
        return deleted

    # ------------------------------------------------------------------
    # Uploads
    # ------------------------------------------------------------------

    async def authorize_upload_size(self, user_id: int, declared_size: int | None) -> int:
        """Pre-flight cap + quota check for a DECLARED upload size.

        Returns the caller's effective per-file cap in bytes (so the caller can
        report it to the client) and raises
        :class:`FileSizeLimitExceededError` / :class:`StorageQuotaExceededError`
        when the declared size cannot be accepted.

        This check is ADVISORY, not authoritative, and the distinction matters:
        it exists so a 5 GB transfer is refused before it starts, but it trusts a
        number the *client* supplied, so a client can declare one byte and then
        upload a terabyte. The check that establishes the invariant lives in
        :meth:`complete_upload`, which measures the object that actually landed
        in storage and runs inside a locked transaction. Both use the same
        arithmetic (:func:`evaluate_storage_quota`), so they cannot disagree
        about the boundary.

        ``declared_size=None`` (the client did not say) only returns the cap and
        performs no pre-check, preserving the historical behaviour for older
        clients and the guest flow.
        """
        tier = await self._subscriptions.get_tier_for_user(user_id)
        max_size = self._size_limits[tier]
        if declared_size is None:
            return max_size

        if declared_size > max_size:
            raise FileSizeLimitExceededError(
                f"File exceeds the maximum size for your tier "
                f"({max_size // (1024 * 1024)} MB).",
                max_file_size_bytes=max_size,
                file_size=declared_size,
            )

        limit_bytes = TierPolicy.for_tier(tier).storage_quota_bytes
        # Same source as the dashboard's ``used_bytes``. Using anything else
        # (notably the unmaintained ``user_subscriptions.used_storage_bytes``,
        # which is always 0) would let an upload pass a check that the UI
        # contradicts.
        used_bytes = await self._files.get_user_storage_used(user_id)
        decision = evaluate_storage_quota(
            limit_bytes=limit_bytes, used_bytes=used_bytes, file_size=declared_size,
        )
        if not decision.allowed:
            raise StorageQuotaExceededError(
                "Not enough storage left for this file.",
                limit_bytes=decision.limit_bytes,
                used_bytes=decision.used_bytes,
                available_bytes=decision.available_bytes,
                file_size=decision.file_size,
            )
        return max_size

    async def complete_upload(
        self,
        user_id: int,
        session: UploadSession,
        *,
        data_key_wrapped: str | None = None,
    ) -> str:
        """
        Finalize a verified upload: enforce the per-file cap and the account
        storage quota, validate the target folder, and persist the file record.
        Returns the new file id.

        ``data_key_wrapped`` is the at-rest wrapped FENCR data key when the
        uploaded object is a client-encrypted conversion input. It is stored
        with the file so its download paths can decrypt it without the job.
        """
        stats = await self._storage.stat_object(session.object_key) or {}
        # The size is MEASURED here, not taken from the session. This is what
        # makes the quota enforcement authoritative: the bytes now exist, and
        # whatever the client declared at session creation is irrelevant.
        size = int(stats.get("size", 0))

        tier = await self._subscriptions.get_tier_for_user(user_id)
        max_size = self._size_limits[tier]
        if size > max_size:
            # The object is already in the bucket, so a rejected upload must be
            # removed here or every failed attempt leaks a full copy.
            await self._storage.remove_object(session.object_key)
            raise FileSizeLimitExceededError(
                f"File exceeds the maximum size for your tier ({max_size // (1024 * 1024)} MB).",
                max_file_size_bytes=max_size,
                file_size=size,
            )

        # Reject extension-spoofed uploads (e.g. an executable named ".pdf")
        # before they reach a converter. Defense-in-depth on top of the size
        # and per-converter guards. Use the canonical parser so compound
        # archives (".tar.gz") resolve the same way everywhere.
        ext = extension_from_filename(session.file_name or session.object_key)
        try:
            head = await self._storage.read_object_head(session.object_key)
        except Exception:
            head = b""  # If we can't read the head, don't block the upload.
        if head and not validate_upload_signature(head, ext):
            # The object is already uploaded; clean it up so no orphan remains.
            await self._storage.remove_object(session.object_key)
            raise FileTypeMismatchError(
                f"Uploaded content does not match the claimed .{ext} type."
            )

        if session.folder_id is not None:
            try:
                await self.get_folder(user_id, session.folder_id)
            except FolderNotFoundError:
                # Same no-orphan rule as the other rejections: the object is
                # already in the bucket and, without a row referencing it, the
                # cleanup worker would never find it again.
                await self._storage.remove_object(session.object_key)
                raise

        file_name = session.file_name or Path(session.object_key).name
        # Prefer the extension the client declared at upload time; fall back to
        # deriving it from the file name (legacy sessions predate the field).
        file_extension = normalize_extension(session.file_extension) or extension_from_filename(
            file_name
        )

        # Idempotency: verifying the same upload session twice (double click or
        # client retry) must not create a second row for the same object key.
        # This MUST come before the quota check: on a retry the first commit
        # already counted these bytes, so charging them again would reject a
        # perfectly valid repeat of a successful upload.
        existing = await self._files.find_by_key(user_id, session.object_key)
        if existing is not None:
            return existing.id

        # Authoritative quota enforcement.
        #
        # The row lock on the user is what makes it correct under concurrency:
        # without it two finalizes could both read the same pre-insert usage,
        # both conclude they fit, and both commit — leaving the account over
        # quota with no error anywhere. The lock is held until ``save`` commits
        # (same session/transaction), so the second finalize re-reads the usage
        # *after* the first one landed. SQLite (used by the test suite) ignores
        # FOR UPDATE and serialises writes anyway, so behaviour is identical
        # there; PostgreSQL — production — gets real serialisation.
        await self._files.lock_user_for_update(user_id)
        used_bytes = await self._files.get_user_storage_used(user_id)
        decision = evaluate_storage_quota(
            limit_bytes=TierPolicy.for_tier(tier).storage_quota_bytes,
            used_bytes=used_bytes,
            file_size=size,
        )
        if not decision.allowed:
            # Same reasoning as the cap rejection: no orphan objects.
            await self._storage.remove_object(session.object_key)
            raise StorageQuotaExceededError(
                "Not enough storage left for this file.",
                limit_bytes=decision.limit_bytes,
                used_bytes=decision.used_bytes,
                available_bytes=decision.available_bytes,
                file_size=decision.file_size,
            )

        return await self._files.save(
            user_id=user_id,
            file_key=session.object_key,
            file_name=file_name,
            file_extension=file_extension,
            file_size_bytes=size,
            # Derived from the name, checked against what storage reported (see
            # `_resolve_mime_type`), never the raw stored value: the single-PUT
            # upload path deliberately signs its presigned URL without a
            # Content-Type, so what storage holds is the provider's own default
            # for a headerless PUT.
            mime_type=self._resolve_mime_type(
                file_name, file_extension, stats.get("content_type")
            ),
            folder_id=session.folder_id,
            data_key_wrapped=data_key_wrapped,
        )

    @staticmethod
    def _resolve_mime_type(
        file_name: str, file_extension: str, reported_type: str | None,
    ) -> str:
        """The content type to persist for a just-verified upload.

        The file's **name decides**, and the object store's value is only a
        tie-breaker, because `reported_type` is not a property of the file at
        all: it is whatever the upload left on the object. Measured against the
        live bucket, every single-PUT object came back as
        ``application/x-www-form-urlencoded`` (the presigned URL is signed
        without a ``Content-Type`` so the provider applies its own default) and
        every multipart object as ``application/octet-stream`` — i.e. the same
        song was described differently depending on whether it crossed the
        100 MiB multipart threshold, and neither value described a song.

        Order of preference:

        1. the extension (the one signal that survives every upload path);
        2. the reported type, if it is specific enough to mean something;
        3. ``application/octet-stream``.

        A caller-supplied ``reported_type`` is only trusted when it is not in
        :data:`GENERIC_MIME_TYPES`. That keeps a genuine type from some future
        upload path that does sign a content type, while refusing to record
        "form submission" as the type of an audio file.
        """
        by_extension = mime_type_for(file_extension) or mime_type_for(
            extension_from_filename(file_name)
        )
        if by_extension:
            return by_extension

        reported = (reported_type or "").split(";")[0].strip().lower()
        if reported and reported not in GENERIC_MIME_TYPES:
            return reported
        return FALLBACK_MIME_TYPE
