from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from pathlib import PurePosixPath

from app.services.rag.errors import CorruptDocumentError, UnsupportedDocumentError

_MAX_FILENAME_BYTES = 255
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class DocumentFormat(str, Enum):
    PDF = "pdf"
    TEXT = "text"
    MARKDOWN = "markdown"


@dataclass(frozen=True, slots=True)
class FormatDefinition:
    format: DocumentFormat
    extension: str
    mime_type: str
    accepted_content_types: frozenset[str]


FORMATS: dict[DocumentFormat, FormatDefinition] = {
    DocumentFormat.PDF: FormatDefinition(
        format=DocumentFormat.PDF,
        extension=".pdf",
        mime_type="application/pdf",
        accepted_content_types=frozenset(
            {"application/pdf", "application/octet-stream", ""}
        ),
    ),
    DocumentFormat.TEXT: FormatDefinition(
        format=DocumentFormat.TEXT,
        extension=".txt",
        mime_type="text/plain",
        accepted_content_types=frozenset(
            {"text/plain", "application/octet-stream", ""}
        ),
    ),
    DocumentFormat.MARKDOWN: FormatDefinition(
        format=DocumentFormat.MARKDOWN,
        extension=".md",
        mime_type="text/markdown",
        accepted_content_types=frozenset(
            {"text/markdown", "text/plain", "application/octet-stream", ""}
        ),
    ),
}

_EXTENSION_FORMATS = {
    definition.extension: definition for definition in FORMATS.values()
}


def safe_original_filename(filename: str | None) -> str:
    """Return a bounded display name with all client path components removed."""

    if not filename:
        raise UnsupportedDocumentError("A document filename is required.")
    normalized = filename.replace("\\", "/")
    basename = PurePosixPath(normalized).name.strip()
    basename = _CONTROL_CHARACTERS.sub("", basename)
    if not basename or basename in {".", ".."}:
        raise UnsupportedDocumentError("A valid document filename is required.")
    encoded = basename.encode("utf-8")
    if len(encoded) > _MAX_FILENAME_BYTES:
        raise UnsupportedDocumentError("The document filename is too long.")
    return basename


def resolve_document_format(
    filename: str,
    declared_content_type: str | None,
    head: bytes,
) -> FormatDefinition:
    basename = safe_original_filename(filename)
    suffix = PurePosixPath(basename).suffix.lower()
    definition = _EXTENSION_FORMATS.get(suffix)
    if definition is None:
        raise UnsupportedDocumentError(
            "Only PDF, TXT, and Markdown documents are supported."
        )

    content_type = (declared_content_type or "").split(";", 1)[0].strip().lower()
    if content_type not in definition.accepted_content_types:
        raise UnsupportedDocumentError(
            "The declared content type does not match the file extension."
        )

    if definition.format is DocumentFormat.PDF:
        if b"%PDF-" not in head[:1024]:
            raise CorruptDocumentError(
                "The uploaded file does not contain a valid PDF header."
            )
    elif b"\x00" in head:
        raise CorruptDocumentError(
            "The uploaded text document contains binary data."
        )
    return definition


__all__ = [
    "FORMATS",
    "DocumentFormat",
    "FormatDefinition",
    "resolve_document_format",
    "safe_original_filename",
]
