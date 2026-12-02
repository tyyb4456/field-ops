from __future__ import annotations


class IngestionError(Exception):
    """Base class for safe, user-visible ingestion failures."""

    public_message = "Document processing failed."


class PermanentIngestionError(IngestionError):
    """A retry cannot reasonably repair this failure."""


class TemporaryIngestionError(IngestionError):
    """A later attempt may succeed."""


class UnsupportedDocumentError(PermanentIngestionError):
    public_message = "The document format is not supported."


class CorruptDocumentError(PermanentIngestionError):
    public_message = "The document is corrupted or unreadable."


class EmptyDocumentError(PermanentIngestionError):
    public_message = (
        "No extractable text was found. Scanned PDFs and OCR are not supported."
    )


class MissingStoredFileError(PermanentIngestionError):
    public_message = "The stored document file is unavailable."


class DocumentChecksumError(PermanentIngestionError):
    public_message = "The stored document failed its integrity check."


class EmbeddingProviderError(TemporaryIngestionError):
    public_message = "Embedding generation failed; a retry will be scheduled."


class EmbeddingConfigurationError(PermanentIngestionError):
    public_message = "The embedding configuration is incompatible with the document index."


__all__ = [
    "CorruptDocumentError",
    "DocumentChecksumError",
    "EmbeddingConfigurationError",
    "EmbeddingProviderError",
    "EmptyDocumentError",
    "IngestionError",
    "MissingStoredFileError",
    "PermanentIngestionError",
    "TemporaryIngestionError",
    "UnsupportedDocumentError",
]
