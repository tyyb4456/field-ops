from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Protocol

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.services.rag.errors import (
    CorruptDocumentError,
    EmptyDocumentError,
    UnsupportedDocumentError,
)
from app.services.rag.formats import DocumentFormat, FormatDefinition


@dataclass(frozen=True, slots=True)
class ExtractedPage:
    page_number: int | None
    text: str


@dataclass(frozen=True, slots=True)
class ExtractedDocument:
    pages: tuple[ExtractedPage, ...]
    page_count: int | None
    format: DocumentFormat


class DocumentExtractor(Protocol):
    def extract(
        self,
        data: bytes,
        *,
        definition: FormatDefinition,
    ) -> ExtractedDocument: ...


class DefaultDocumentExtractor:
    """Dispatch extraction by validated format without coupling callers to it."""

    def extract(
        self,
        data: bytes,
        *,
        definition: FormatDefinition,
    ) -> ExtractedDocument:
        if not data:
            raise EmptyDocumentError("The document is empty.")
        if definition.format is DocumentFormat.PDF:
            return self._extract_pdf(data)
        if definition.format in {DocumentFormat.TEXT, DocumentFormat.MARKDOWN}:
            return self._extract_text(data, definition.format)
        raise UnsupportedDocumentError("The document format is not supported.")

    def _extract_pdf(self, data: bytes) -> ExtractedDocument:
        try:
            reader = PdfReader(BytesIO(data), strict=False)
            if reader.is_encrypted:
                raise CorruptDocumentError(
                    "Encrypted PDF documents are not supported."
                )
            pages: list[ExtractedPage] = []
            for page_number, page in enumerate(reader.pages, start=1):
                text = page.extract_text() or ""
                if text.strip():
                    pages.append(
                        ExtractedPage(page_number=page_number, text=text)
                    )
        except CorruptDocumentError:
            raise
        except (PdfReadError, OSError, ValueError, KeyError) as exc:
            raise CorruptDocumentError(
                "The PDF document could not be parsed."
            ) from exc
        except Exception as exc:
            raise CorruptDocumentError(
                "The PDF document could not be parsed."
            ) from exc

        if not pages:
            raise EmptyDocumentError(
                "No extractable text was found in the PDF. "
                "Scanned documents and OCR are not supported."
            )
        return ExtractedDocument(
            pages=tuple(pages),
            page_count=len(reader.pages),
            format=DocumentFormat.PDF,
        )

    def _extract_text(
        self,
        data: bytes,
        document_format: DocumentFormat,
    ) -> ExtractedDocument:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise CorruptDocumentError(
                "The text document must use UTF-8 encoding."
            ) from exc
        if not text.strip():
            raise EmptyDocumentError("The document contains no text.")
        return ExtractedDocument(
            pages=(ExtractedPage(page_number=None, text=text),),
            page_count=None,
            format=document_format,
        )


__all__ = [
    "DefaultDocumentExtractor",
    "DocumentExtractor",
    "ExtractedDocument",
    "ExtractedPage",
]
