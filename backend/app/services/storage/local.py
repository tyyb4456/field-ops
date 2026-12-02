from __future__ import annotations

import asyncio
import hashlib
import os
import re
import uuid
from collections.abc import AsyncIterator
from functools import lru_cache
from pathlib import Path, PurePosixPath

from app.core.config import settings
from app.services.storage.base import (
    DocumentStorage,
    InvalidStorageKeyError,
    StorageError,
    StorageFileTooLargeError,
    StorageObjectNotFoundError,
    StoredFile,
)

_SUFFIX_PATTERN = re.compile(r"^\.[a-z0-9]{1,10}$")


class LocalFileStorage(DocumentStorage):
    """Private filesystem storage rooted outside public static assets."""

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    @property
    def root(self) -> Path:
        return self._root

    def _resolve(self, storage_key: str) -> Path:
        if "\\" in storage_key or "\x00" in storage_key:
            raise InvalidStorageKeyError("Invalid storage key.")
        relative = PurePosixPath(storage_key)
        if (
            relative.is_absolute()
            or not relative.parts
            or any(part in {"", ".", ".."} for part in relative.parts)
        ):
            raise InvalidStorageKeyError("Invalid storage key.")
        candidate = (self._root / Path(*relative.parts)).resolve()
        try:
            candidate.relative_to(self._root)
        except ValueError as exc:
            raise InvalidStorageKeyError("Invalid storage key.") from exc
        return candidate

    async def save(
        self,
        chunks: AsyncIterator[bytes],
        *,
        suffix: str,
        max_bytes: int,
    ) -> StoredFile:
        if not _SUFFIX_PATTERN.fullmatch(suffix):
            raise InvalidStorageKeyError("Unsupported storage suffix.")

        storage_key = (
            f"documents/{uuid.uuid4()}/{uuid.uuid4().hex}{suffix}"
        )
        target = self._resolve(storage_key)
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")

        try:
            await asyncio.to_thread(
                target.parent.mkdir,
                parents=True,
                exist_ok=True,
            )
        except OSError as exc:
            raise StorageError("Document storage is unavailable.") from exc
        digest = hashlib.sha256()
        size = 0
        try:
            handle = await asyncio.to_thread(
                open,
                temporary,
                "xb",
            )
        except OSError as exc:
            raise StorageError("Document storage is unavailable.") from exc
        try:
            async for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise StorageFileTooLargeError(
                        "The uploaded file exceeds the configured maximum size."
                    )
                digest.update(chunk)
                await asyncio.to_thread(handle.write, chunk)
            await asyncio.to_thread(handle.flush)
            await asyncio.to_thread(os.fsync, handle.fileno())
            await asyncio.to_thread(handle.close)
            await asyncio.to_thread(os.replace, temporary, target)
        except BaseException as exc:
            try:
                await asyncio.to_thread(handle.close)
            except OSError:
                pass
            try:
                await asyncio.to_thread(_unlink_if_present, temporary)
            except OSError:
                pass
            if isinstance(exc, OSError):
                raise StorageError(
                    "Document storage is unavailable."
                ) from exc
            raise

        return StoredFile(
            storage_key=storage_key,
            size_bytes=size,
            checksum_sha256=digest.hexdigest(),
        )

    async def read(self, storage_key: str, *, max_bytes: int) -> bytes:
        path = self._resolve(storage_key)
        try:
            if not await asyncio.to_thread(path.is_file):
                raise StorageObjectNotFoundError(
                    "Stored document was not found."
                )
            size = await asyncio.to_thread(path.stat)
            if size.st_size > max_bytes:
                raise StorageFileTooLargeError(
                    "Stored document exceeds the configured maximum size."
                )
            return await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError as exc:
            raise StorageObjectNotFoundError(
                "Stored document was not found."
            ) from exc
        except OSError as exc:
            raise StorageError("Document storage is unavailable.") from exc

    async def delete(self, storage_key: str) -> None:
        path = self._resolve(storage_key)
        try:
            await asyncio.to_thread(_unlink_if_present, path)
        except OSError as exc:
            raise StorageError("Document storage is unavailable.") from exc
        parent = path.parent
        if parent != self._root:
            try:
                await asyncio.to_thread(parent.rmdir)
            except OSError:
                pass


def _unlink_if_present(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return


@lru_cache(maxsize=4)
def _storage_for_root(root: Path) -> LocalFileStorage:
    return LocalFileStorage(root)


def get_document_storage() -> DocumentStorage:
    return _storage_for_root(settings.document_storage_root)


__all__ = ["LocalFileStorage", "get_document_storage"]
