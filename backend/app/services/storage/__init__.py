from __future__ import annotations

from app.services.storage.base import (
    DocumentStorage,
    InvalidStorageKeyError,
    StorageError,
    StorageFileTooLargeError,
    StorageObjectNotFoundError,
    StoredFile,
)
from app.services.storage.local import LocalFileStorage, get_document_storage

__all__ = [
    "DocumentStorage",
    "InvalidStorageKeyError",
    "LocalFileStorage",
    "StorageError",
    "StorageFileTooLargeError",
    "StorageObjectNotFoundError",
    "StoredFile",
    "get_document_storage",
]
