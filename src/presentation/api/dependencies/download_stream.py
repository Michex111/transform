"""Streaming download helpers for encrypted objects."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from typing import Any

from src.infrastructure.adapters.security.encryption import (
    _FENCR_MAGIC,
    FileEncryptionService,
    _STREAM_HEADER_LEN,
    _STREAM_MAGIC,
)
from src.infrastructure.adapters.storage.minio_storage_adapter import MinioFileStorageAdapter

logger = logging.getLogger(__name__)


class DownloadDecryptionError(RuntimeError):
    """The stored container cannot be decrypted with the supplied credentials."""


async def _close_response(response: Any, key: str) -> None:
    try:
        await asyncio.to_thread(response.close)
    except Exception as e:  # pragma: no cover - best-effort close
        logger.warning("Failed to close object stream for %s: %s", key, e)


async def prepare_decrypted_object(
    storage: MinioFileStorageAdapter,
    key: str,
    encryption_service: FileEncryptionService | None,
    user_id: str,
    fencr_data_key: bytes | None = None,
    *,
    fencr_data_key_wrapped: str | None = None,
) -> AsyncGenerator[bytes]:
    """
    Open and validate an object for decrypted streaming BEFORE any response starts.

    A ``StreamingResponse`` sends its 200 status before the body iterator is first
    pulled, so a missing key (or a container that cannot be decrypted) discovered
    inside the iterator arrived at the client as an aborted download / generic
    network failure. This function performs that validation up front and raises
    :class:`DownloadDecryptionError` so the route can answer with a non-2xx JSON
    error instead.

    Validation covers the container magic and the key required for it, plus the
    first chunk's authentication (so a wrong key or malformed header is rejected
    before streaming as well). The returned async generator streams the already
    opened response, and closes it on completion or error.

    Args:
        storage: File storage adapter that can open object streams.
        key: Object key in the bucket.
        encryption_service: Encryption service holding the master key.
        user_id: Owner id used to derive the per-user decryption key.
        fencr_data_key: Raw browser-upload key when the object can be a FENCR
            container. It is supplied by routes that can recover the wrapped
            key from file or job metadata.
        fencr_data_key_wrapped: Wrapped FENCR key (hex) to unwrap only if the
            object is actually a FENCR container. Deferring the unwrap avoids
            touching a job's old input key when serving a TRENC output.
    """
    response: Any = await asyncio.to_thread(storage.get_object_stream, key)
    try:
        def _read(n: int) -> bytes:
            chunk = response.read(n)
            return chunk if chunk is not None else b""

        # Peek the full ciphertext header to decide whether to decrypt. Direct
        # browser uploads are plaintext and must stream through untouched;
        # previously we always tried to decrypt them, which raised a bad-header
        # error and returned an empty body (0-byte downloads).
        head = await asyncio.to_thread(_read, _STREAM_HEADER_LEN)
        # Both decryptors need the header again. Serve the already-read bytes
        # through the first callback, then continue reading from object storage.
        deferred = head

        def _peeked_read(n: int) -> bytes:
            nonlocal deferred
            if deferred:
                out, deferred = deferred[:n], deferred[n:]
                return out
            chunk = _read(n)
            return chunk if chunk is not None else b""

        iterator = None
        if head[:len(_FENCR_MAGIC)] == _FENCR_MAGIC:
            if (
                fencr_data_key is None
                and fencr_data_key_wrapped is not None
                and encryption_service is not None
            ):
                try:
                    fencr_data_key = encryption_service.decrypt_file(
                        bytes.fromhex(fencr_data_key_wrapped), user_id
                    )
                except Exception as exc:
                    raise DownloadDecryptionError(
                        "Client-encrypted file could not be decrypted."
                    ) from exc
            if encryption_service is None or fencr_data_key is None:
                raise DownloadDecryptionError(
                    "Client-encrypted file cannot be downloaded without its data key."
                )
            iterator = encryption_service.iter_decrypt_fencr(
                _peeked_read, fencr_data_key
            )
        elif head[:len(_STREAM_MAGIC)] == _STREAM_MAGIC:
            if encryption_service is None:
                raise DownloadDecryptionError(
                    "Encrypted output cannot be downloaded without an encryption key."
                )
            iterator = encryption_service.iter_decrypt(_peeked_read, user_id)

        first_chunk: bytes | None = None
        if iterator is not None:
            # Pull the first chunk now: this parses the full header and verifies
            # the first GCM tag, turning a bad container/wrong key into an error
            # the route can map to a non-2xx response.
            try:
                first_chunk = await asyncio.to_thread(next, iterator, None)
            except Exception as exc:
                raise DownloadDecryptionError(
                    "The encrypted file could not be decrypted."
                ) from exc
    except BaseException:
        await _close_response(response, key)
        raise

    async def _stream() -> AsyncGenerator[bytes]:
        try:
            if iterator is None:
                # Plaintext object: yield the bytes we already read, then stream
                # the rest.
                if head:
                    yield head
                while True:
                    chunk = await asyncio.to_thread(_read, 1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
                return

            if first_chunk is not None:
                yield first_chunk
            # Drive the synchronous decrypt generator one chunk at a time inside
            # a worker thread so AES-GCM decryption never blocks the event loop.
            while True:
                chunk = await asyncio.to_thread(next, iterator, None)
                if chunk is None:
                    break
                yield chunk
        finally:
            await _close_response(response, key)

    return _stream()


async def iter_decrypted_object(
    storage: MinioFileStorageAdapter,
    key: str,
    encryption_service: FileEncryptionService | None,
    user_id: str,
    fencr_data_key: bytes | None = None,
    *,
    fencr_data_key_wrapped: str | None = None,
) -> AsyncGenerator[bytes]:
    """Stream a stored object while decrypting it chunk by chunk.

    Thin async-generator wrapper over :func:`prepare_decrypted_object` for
    callers that stream outside a route (and for tests). Routes should await
    ``prepare_decrypted_object`` before constructing ``StreamingResponse`` so a
    missing key/undecryptable container becomes a non-2xx response.
    """
    stream = await prepare_decrypted_object(
        storage,
        key,
        encryption_service,
        user_id,
        fencr_data_key=fencr_data_key,
        fencr_data_key_wrapped=fencr_data_key_wrapped,
    )
    async for chunk in stream:
        yield chunk
