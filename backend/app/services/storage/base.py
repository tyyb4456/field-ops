from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol


class StorageError(Exception):
    """Base class for private document storage failures."""


class StorageObjectNotFoundError(StorageError):
    pass


class StorageFileTooLargeError(StorageError):
    pass


class InvalidStorageKeyError(StorageError):
    pass


@dataclass(frozen=True, slots=True)
class StoredFile:
    storage_key: str
    size_bytes: int
    checksum_sha256: str


class DocumentStorage(Protocol):
    """Provider-neutral interface for original document files."""

    async def save(
        self,
        chunks: AsyncIterator[bytes],
        *,
        suffix: str,
        max_bytes: int,
    ) -> StoredFile: ...

    async def read(self, storage_key: str, *, max_bytes: int) -> bytes: ...

    async def delete(self, storage_key: str) -> None: ...


__all__ = [
    "DocumentStorage",
    "InvalidStorageKeyError",
    "StorageError",
    "StorageFileTooLargeError",
    "StorageObjectNotFoundError",
    "StoredFile",
]
