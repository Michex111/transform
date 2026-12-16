from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import base64

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse

from src.domain.conversions.entities.conversion_job import ConversionJob
from src.domain.conversions.exceptions import InvalidConversion
from src.domain.conversions.value_object.conversion_type import ConversionType
from src.domain.conversions.value_object.job_status import JobStatus
from src.domain.subscriptions.value_object.tier import SubscriptionTier
from src.application.exceptions.conversion_job_exception import InvalidConversionJobError
from src.application.exceptions.file_system_exceptions import FileSystemError
from src.application.services.conversions.service import (
    BatchItemRequest,
    BatchOutcome,
    ConversionService,
)
from src.application.services.files.service import FileService
from src.application.services.files.transfer_service import TransferService
from src.infrastructure.adapters.repository.sql_conversion_job_repo import SQLConversionJobRepository
from src.infrastructure.adapters.repository.sql_subscription_repo import SQLSubscriptionRepository
from src.infrastructure.adapters.security.encryption import FileEncryptionService
from src.infrastructure.adapters.storage.minio_storage_adapter import MinioFileStorageAdapter
from src.infrastructure.adapters.storage.sanitize import (
    UnsafeObjectKeyError,
    extension_from_filename,
    sanitize_filename,
)
from src.infrastructure.logging.audit import log_data_access
from src.infrastructure.converters.conversion_map import build_conversion_map
from src.infrastructure.converters.converter_registry import get_registry
from src.presentation.api.dependencies.auth_dependencies import CurrentUser, RequestOrigin
from src.presentation.api.dependencies.download_stream import (
    DownloadDecryptionError,
    prepare_decrypted_object,
)
from src.presentation.api.dependencies.job_access import assert_job_owner
from src.presentation.api.http_headers import content_disposition_attachment
from src.presentation.api.dependencies.service_dependencies import (
    get_conversion_repository,
    get_conversion_service,
    get_encryption_service,
    get_file_service,
    get_minio_download_adapter,
    get_subscription_repository,
    get_transfer_service,
)
from src.presentation.schemas.conversion import (
    ConversionHistoryResponse,
    ConversionJobResponse,
    ConversionMapResponse,
    CreateConversionJobRequest,
    SupportedConversionResponse,
)
from src.presentation.schemas.workflow import (
    BatchConversionRequest,
    BatchConversionResponse,
    BatchItemResult,
    BatchStatusResponse,
)
from src.presentation.schemas.history import (
    DeleteHistoryPreviewResponse,
    DeleteHistoryRangeResponse,
)


router = APIRouter(prefix="/api/conversions", tags=["conversions"])

#: The **only** accepted values for the bulk-delete ``range`` query parameter.
#:
#: Modelled as a ``Literal`` so FastAPI rejects a missing or unknown value with
#: its own 422 before the handler runs. That is the whole point: a bulk delete
#: whose range defaults to "everything" is one dropped query parameter away from
#: destroying a user's entire history, so ``all`` has to be *asked for* by name.
#: The narrower GET /history filter stays permissive (it only hides rows).
HistoryDeleteRange = Literal["24h", "7d", "30d", "all"]


def _to_response(job: ConversionJob, download_url: str | None = None) -> ConversionJobResponse:
    return ConversionJobResponse(
        job_id=job.job_id or "",
        status=str(job.status),
        source_format=job.conversion.source_format,
        target_format=job.conversion.target_format,
        input_file=job.input_file,
        output_file=job.output_file,
        object_key=job.object_key or None,
        download_url=download_url,
        error_message=job.error_message,
        credits_used=job.credits_used,
        compute_duration_ms=job.compute_duration_ms,
        input_size_bytes=job.input_size_bytes,
        output_size_bytes=job.output_size_bytes,
        progress=job.progress,
        created_at=job.created_at,
        data_key_wrapped=job.data_key_wrapped,
        client_encrypted=job.client_encrypted,
        origin=str(job.origin),
    )


def _to_batch_response(
    outcome: BatchOutcome,
    *,
    extra_problems: list[BatchItemResult] | None = None,
) -> BatchConversionResponse:
    """Shape a batch outcome for the wire, with pre-flight problems first.

    Items that never became a job (an inaccessible file, an unknown source
    format) are placed before the ones that did, because they are the ones the
    user has to do something about.

    The status is recomputed here rather than taken from ``outcome.status``,
    because that property is derived from the items the *service* saw and knows
    nothing about these pre-flight problems. A batch where the only file was
    inaccessible has no service items at all, so the service calls it a success
    — which would report "nothing went wrong" for the one case where everything
    did.
    """
    problems = extra_problems or []
    items = [
        BatchItemResult(
            file_id=item.file_id,
            file_name=item.file_name,
            job=_to_response(item.job) if item.job is not None else None,
            error=item.error,
        )
        for item in outcome.outcomes
    ]
    created_count = outcome.created_count
    failed_count = outcome.failed_count + len(problems)

    if failed_count == 0:
        batch_status = "success"
    elif created_count == 0:
        batch_status = "failed"
    else:
        batch_status = "partial"

    return BatchConversionResponse(
        batch_id=outcome.batch_id,
        status=batch_status,
        created_count=created_count,
        failed_count=failed_count,
        items=[*problems, *items],
        workflow_id=outcome.workflow_id,
    )


def _to_batch_status(batch_id: str, jobs: list[ConversionJob]) -> BatchStatusResponse:
    """An aggregate computed from the batch's own jobs.

    Nothing here is stored: `completed_count` and friends are counted from the
    children on every read, so a batch's summary can never disagree with the
    jobs it summarises. Terminal states are counted the way the rest of the app
    counts them (`JobStatus`), not re-derived.
    """
    completed = sum(1 for job in jobs if job.status == JobStatus.COMPLETED)
    failed = sum(1 for job in jobs if job.status == JobStatus.FAILED)
    active = len(jobs) - completed - failed
    if not jobs:
        batch_status = "empty"
    elif active:
        batch_status = "running"
    elif failed == 0:
        batch_status = "success"
    elif completed == 0:
        batch_status = "failed"
    else:
        batch_status = "partial"

    return BatchStatusResponse(
        batch_id=batch_id,
        status=batch_status,
        total=len(jobs),
        completed_count=completed,
        failed_count=failed,
        active_count=active,
        items=[_to_response(job) for job in jobs],
        workflow_id=next((job.workflow_id for job in jobs if job.workflow_id), None),
    )


async def _tier_for(subscriptions, user_id: int) -> SubscriptionTier:
    """The caller's plan, for queue priority.

    Defaults to FREE when the tier cannot be resolved: an unreadable
    subscription must not fail the user's conversion, and FREE is the queue a
    plan-less account belongs on anyway.
    """
    try:
        return await subscriptions.get_tier_for_user(user_id)
    except Exception:  # noqa: BLE001 - a lookup failure is not the user's problem
        return SubscriptionTier.FREE


def _safe_display_name(value: str) -> str:
    """Reduce a client-supplied ``input_key`` to a safe display filename.

    WHY this is a security control and not cosmetic: ``input_key`` is persisted
    as ``ConversionJob.input_file``. For a job that is never verified its
    ``object_key`` stays NULL, and the cleanup worker resolves the object to
    delete with ``object_key or input_file`` — so a path-shaped ``input_key``
    became an arbitrary object-deletion target. Reducing it to a single leaf
    segment closes that: every object key this service writes is prefixed (it
    contains a "/"), which a bare leaf name can never match. It also keeps the
    stored display name, and the worker's local download path, free of traversal
    sequences. Legitimate clients send a plain file name, which is unchanged.
    """
    try:
        return sanitize_filename(value)
    except UnsafeObjectKeyError:
        # "." / ".." / empty: not a usable name. A generic label keeps the row
        # displayable without ever storing something that could address a key.
        return "file"


def _apply_client_encryption(
    job: ConversionJob,
    payload: CreateConversionJobRequest,
    encryption_service: FileEncryptionService | None,
    actor: str,
) -> None:
    """Register client-side (FENCR) encryption metadata on a job.

    The browser encrypts the file into a ``FENCR`` blob and uploads it; the
    raw per-file ``data_key`` is sent in the create-job request (base64). The
    server **immediately** wraps it with the per-user Fernet key derived from
    the master key (``encrypt_file(data_key_bytes, actor)``) and stores only
    the wrapped ciphertext — the raw key is never persisted. The worker unwraps
    it with ``decrypt_file(wrapped, actor)`` to decrypt the FENCR input.

    Args:
        job: The job being constructed (mutated in place).
        payload: The create-job request carrying ``data_key``/``client_encrypted``.
        encryption_service: At-rest encryption service (``None`` when the master
            key is unset — in which case client-side encryption is unsupported).
        actor: The per-user key-derivation actor (``str(user_id)`` or ``"guest"``).
    """
    if not payload.client_encrypted:
        # Plaintext upload — nothing to register.
        job.client_encrypted = False
        job.data_key_wrapped = None
        return

    if encryption_service is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Client-side encryption is not enabled on this deployment",
        )
    if not payload.data_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="data_key is required when client_encrypted is set",
        )

    # Decode the raw 32-byte key (base64) from the client and wrap it.
    try:
        raw_key = base64.b64decode(payload.data_key)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="data_key must be valid base64",
        ) from exc
    if len(raw_key) != 32:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="data_key must decode to exactly 32 bytes",
        )

    wrapped = encryption_service.encrypt_file(raw_key, actor)
    job.client_encrypted = True
    job.data_key_wrapped = wrapped.hex()  # hex so the worker can bytes.fromhex() it


@router.get("/supported", response_model=list[SupportedConversionResponse])
async def list_supported_conversions() -> list[SupportedConversionResponse]:
    conversions = sorted(
        get_registry().list_conversions(),
        key=lambda item: (item.source_format, item.target_format),
    )
    return [
        SupportedConversionResponse(
            source_format=item.source_format,
            target_format=item.target_format,
        )
        for item in conversions
    ]


@router.get("/supported/map", response_model=ConversionMapResponse)
async def list_conversion_map() -> ConversionMapResponse:
    """Return a map of every source format to its valid target formats."""
    return ConversionMapResponse(conversions=build_conversion_map())


@router.get("/history", response_model=ConversionHistoryResponse)
async def list_conversion_history(
    current_user: CurrentUser,
    conversion_service: Annotated[ConversionService, Depends(get_conversion_service)],
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    range: str | None = Query(default=None, description="Time filter: 24h | 7d | 30d; omitting returns all history"),
) -> ConversionHistoryResponse:
    """Return the current user's conversion history (newest first)."""
    offset = (page - 1) * page_size
    rows, total = await conversion_service.list_history(
        current_user.id, offset=offset, limit=page_size, since=_history_since(range),
    )
    return ConversionHistoryResponse(
        jobs=[_to_response(j) for j in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


def _history_since(range_value: str | None) -> datetime | None:
    """Map a ``range`` query param to a ``created_at`` lower bound (UTC)."""
    if not range_value:
        return None
    now = datetime.now(UTC)
    range_key = range_value.strip().lower()
    mapping = {
        "24h": timedelta(hours=24),
        "last_day": timedelta(hours=24),
        "7d": timedelta(days=7),
        "last_week": timedelta(days=7),
        "30d": timedelta(days=30),
        "last_month": timedelta(days=30),
    }
    delta = mapping.get(range_key)
    return now - delta if delta is not None else None


@router.get("/history/delete-preview", response_model=DeleteHistoryPreviewResponse)
async def preview_history_delete(
    current_user: CurrentUser,
    conversion_service: Annotated[ConversionService, Depends(get_conversion_service)],
    range: HistoryDeleteRange = Query(
        ...,
        description="Required window: 24h | 7d | 30d | all (there is no default).",
    ),
) -> DeleteHistoryPreviewResponse:
    """Report what ``DELETE /history?range=…`` would remove, for confirmation.

    Read-only, and evaluated with the same predicate as the delete, so the
    count the user agrees to and ``deleted_count`` cannot disagree. Like the
    delete, it never counts (or removes) a job that is still running; those are
    reported as ``active_count``.

    No stored objects are removed by the delete this previews — the cleanup
    worker owns bucket storage and reclaims it on its normal retention sweep.
    """
    since = _history_since(range)
    count, active = await conversion_service.preview_history_delete(
        current_user.id, since=since
    )
    log_data_access(
        user_id=str(current_user.id),
        action="read",
        resource="conversion_history_delete_preview",
        range=range,
    )
    return DeleteHistoryPreviewResponse(
        range=range,
        since=since,
        count=count,
        active_count=active,
    )


@router.delete("/history", response_model=DeleteHistoryRangeResponse)
async def delete_history_range(
    current_user: CurrentUser,
    conversion_service: Annotated[ConversionService, Depends(get_conversion_service)],
    range: HistoryDeleteRange = Query(
        ...,
        description="Required window: 24h | 7d | 30d | all (there is no default).",
    ),
) -> DeleteHistoryRangeResponse:
    """Delete the user's finished conversions inside a time window.

    ``range`` is required and validated against an allowlist, because a missing
    parameter must never be able to mean "delete everything".

    Jobs that are still running (PENDING/PROCESSING/AWAITING_UPLOAD) inside the
    window are **kept** and reported as ``skipped_active`` — deleting a row out
    from under a worker orphans the job. Stored objects are not deleted either:
    the cleanup worker owns bucket storage and reclaims it on its retention
    sweep, so this endpoint removes history records, not bytes.
    """
    since = _history_since(range)
    deleted, skipped = await conversion_service.delete_history_range(
        current_user.id, since=since
    )
    log_data_access(
        user_id=str(current_user.id),
        action="delete",
        resource="conversion_history",
        range=range,
        deleted_count=deleted,
        skipped_active=skipped,
    )
    return DeleteHistoryRangeResponse(
        deleted_count=deleted,
        skipped_active=skipped,
        range=range,
    )


@router.delete("/history/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversion_history(
    job_id: str,
    current_user: CurrentUser,
    conversion_service: Annotated[ConversionService, Depends(get_conversion_service)],
) -> Response:
    """Delete a single conversion-history record owned by the current user."""
    deleted = await conversion_service.delete_history_job(job_id, current_user.id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/batch",
    response_model=BatchConversionResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_batch_conversion(
    payload: BatchConversionRequest,
    current_user: CurrentUser,
    origin: RequestOrigin,
    conversion_service: Annotated[ConversionService, Depends(get_conversion_service)],
    file_service: Annotated[FileService, Depends(get_file_service)],
    subscriptions: Annotated[SQLSubscriptionRepository, Depends(get_subscription_repository)],
) -> BatchConversionResponse:
    """Convert several of the caller's library files into one target format.

    Returns ``202`` with a per-item outcome rather than all-or-nothing: an
    unsupported or inaccessible file fails *its own item* and the rest still
    start. That is what makes partial success a real result instead of a
    rollback, and it is the behaviour the batch UI is built on ("3 of 5
    started").

    Every job is created through the same service method a single conversion
    uses, so credits, tier routing, per-job SSE progress, retry and download are
    unchanged — a batch is a *grouping*, not a second conversion engine.

    ``workflow_id`` is accepted but is NOT trusted from the body: a workflow run
    goes through ``POST /workflows/{id}/runs``, which resolves the id against the
    caller's own workflows. A batch posted directly here always records no
    workflow, so a caller cannot attribute their jobs to someone else's saved
    workflow (or forge a run count).
    """
    target_format = payload.target_format.strip().lstrip(".").lower()

    # One query for the whole selection (see `get_owned_files`), which is also
    # what enforces ownership: ids belonging to another account never appear,
    # so they are reported as unavailable rather than converted.
    rows = await file_service.get_owned_files(current_user.id, payload.file_ids)
    resolved_ids = {row.id for row in rows}
    missing = [file_id for file_id in payload.file_ids if file_id not in resolved_ids]

    items: list[BatchItemRequest] = []
    problems: list[BatchItemResult] = []
    for file_id in payload.file_ids:
        if file_id in missing:
            problems.append(
                BatchItemResult(
                    file_id=file_id,
                    file_name="",
                    error="That file is no longer available.",
                )
            )

    for row in rows:
        source_format = extension_from_filename(row.file_name)
        if not source_format:
            problems.append(
                BatchItemResult(
                    file_id=row.id,
                    file_name=row.file_name,
                    error="Could not infer a source format from the file name.",
                )
            )
            continue
        items.append(
            BatchItemRequest(
                file_id=row.id,
                file_name=row.file_name,
                object_key=row.file_key,
                source_format=source_format,
                target_format=target_format,
            )
        )

    outcome = await conversion_service.create_batch(
        items=items,
        user_id=current_user.id,
        tier=await _tier_for(subscriptions, current_user.id),
        origin=origin,
    )

    return _to_batch_response(outcome, extra_problems=problems)


@router.get("/batches/{batch_id}", response_model=BatchStatusResponse)
async def get_batch(
    batch_id: str,
    current_user: CurrentUser,
    conversion_service: Annotated[ConversionService, Depends(get_conversion_service)],
) -> BatchStatusResponse:
    """Re-read a batch and its items from the jobs that carry its id.

    This is what lets a batch survive a reload or a closed tab: the client asks
    for the batch rather than having to have kept the job ids it was handed at
    creation. The aggregate counts are computed here, from the children, so they
    cannot drift from the jobs they describe.

    An unknown id, or one belonging to another account, is an empty batch rather
    than a 404 — the same non-disclosure the rest of this API keeps.
    """
    jobs = await conversion_service.list_batch(batch_id, current_user.id)
    return _to_batch_status(batch_id, jobs)


@router.post("/jobs", response_model=ConversionJobResponse, status_code=status.HTTP_202_ACCEPTED)
async def create_conversion_job(
    payload: CreateConversionJobRequest,
    current_user: CurrentUser,
    origin: RequestOrigin,
    conversion_service: Annotated[ConversionService, Depends(get_conversion_service)],
    file_service: Annotated[FileService, Depends(get_file_service)],
    encryption_service: Annotated[FileEncryptionService | None, Depends(get_encryption_service)],
) -> ConversionJobResponse:
    try:
        if payload.file_id:
            # Library path: convert a file the user already uploaded.
            try:
                file = await file_service.get_file(current_user.id, payload.file_id)
            except FileSystemError as exc:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

            source_format = extension_from_filename(file.file_name)
            target_format = payload.target_format.lower().strip()
            if not source_format:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Could not infer a source format from the file name",
                )
            job = await conversion_service.convert_library_file(
                file_name=file.file_name,
                source_format=source_format,
                target_format=target_format,
                object_key=file.file_key,
                user_id=current_user.id,
                origin=origin,
            )
            return _to_response(job)

        # Upload flow: source_format/input_key are required.
        if not payload.source_format or not payload.input_key:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="source_format and input_key are required when file_id is not provided",
            )

        job = ConversionJob(
            job_id="",
            conversion=ConversionType(
                source_format=payload.source_format.lower().strip(),
                target_format=payload.target_format.lower().strip(),
            ),
            # Reduced to a leaf display name — see ``_safe_display_name``.
            input_file=_safe_display_name(payload.input_key),
            user_id=current_user.id,
            origin=origin,
        )
        # Register client-side (FENCR) encryption: the browser-uploaded object
        # is a FENCR blob; wrap the raw data key for at-rest storage.
        _apply_client_encryption(job, payload, encryption_service, str(current_user.id))
        await conversion_service.create_conversion_job(job)

    except InvalidConversion as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except InvalidConversionJobError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    return _to_response(job)


@router.get("/jobs/{job_id}", response_model=ConversionJobResponse)
async def get_conversion_job(
    job_id: str,
    current_user: CurrentUser,
    repository: Annotated[SQLConversionJobRepository, Depends(get_conversion_repository)],
    transfer_service: Annotated[TransferService, Depends(get_transfer_service)],
    encryption_service: Annotated[FileEncryptionService | None, Depends(get_encryption_service)],
) -> ConversionJobResponse:
    job = await repository.get_conversion_job(job_id)
    # Authenticated users may only inspect their own jobs (guest jobs included).
    job = assert_job_owner(job, current_user.id)

    download_url = None
    if str(job.status).lower() == "completed" and job.output_file:
        if encryption_service is not None:
            # The stored object is ciphertext; serve it decrypted via the API.
            download_url = f"/api/conversions/jobs/{job_id}/download"
        else:
            # Pre-signed GET URL via the transfer service + storage URL gateway.
            download_url = await transfer_service.create_download_url(
                job.output_file, expires_in_minutes=15
            )

    return _to_response(job, download_url=download_url)


@router.post("/jobs/{job_id}/retry", response_model=ConversionJobResponse)
async def retry_conversion_job(
    job_id: str,
    current_user: CurrentUser,
    conversion_service: Annotated[ConversionService, Depends(get_conversion_service)],
) -> ConversionJobResponse:
    """Retry a failed job without re-uploading its input file.

    The input object is already in object storage at the job's ``object_key``,
    so retrying just resets the job to PENDING and re-enqueues it. The worker
    downloads the existing file and tries again.
    """
    try:
        job = await conversion_service.retry_conversion_job(job_id, current_user.id)
    except InvalidConversionJobError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    return _to_response(job)


@router.get("/jobs/{job_id}/download")
async def download_conversion_output(
    job_id: str,
    current_user: CurrentUser,
    repository: Annotated[SQLConversionJobRepository, Depends(get_conversion_repository)],
    storage: Annotated[MinioFileStorageAdapter, Depends(get_minio_download_adapter)],
    encryption_service: Annotated[FileEncryptionService, Depends(get_encryption_service)],
) -> StreamingResponse:
    """Stream the decrypted output of a completed job (encryption-enabled)."""
    if encryption_service is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Streaming is only available when encryption is enabled",
        )

    job = await repository.get_conversion_job(job_id)
    # Ownership check: authenticated users may only read their own outputs
    # (never an ownerless guest job's output).
    job = assert_job_owner(job, current_user.id)
    if str(job.status).lower() != "completed" or not job.output_file:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job output not found")

    actor_key = str(job.user_id)
    # The worker always writes TRENC outputs (the job's wrapped key belongs to
    # its FENCR input), so there is no FENCR key to unwrap for this download.
    # Eagerly unwrapping an old input key after master-key rotation would raise
    # InvalidToken even while the TRENC output remains decryptable.
    fencr_data_key = None
    # Forensics/evidence trail required by docs/security/backup-recovery.md
    # ("a data_access event on a test download").
    log_data_access(
        user_id=str(current_user.id),
        action="download",
        resource="conversion_output",
        job_id=job.job_id,
    )
    try:
        stream = await prepare_decrypted_object(
            storage,
            job.output_file,
            encryption_service,
            actor_key,
            fencr_data_key=fencr_data_key,
        )
    except DownloadDecryptionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return StreamingResponse(
        stream,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": content_disposition_attachment(
                job.output_file.split("/")[-1]
            ),
            "X-Content-Type-Options": "nosniff",
        },
    )
