from __future__ import annotations

import re
from dataclasses import dataclass

from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.services.rag.extraction import ExtractedDocument

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_EXCESS_BLANK_LINES = re.compile(r"\n{3,}")
_PAGE_SEPARATOR = "\n\n"


@dataclass(frozen=True, slots=True)
class TextChunk:
    chunk_index: int
    content: str
    page_start: int | None
    page_end: int | None


@dataclass(frozen=True, slots=True)
class _PageSpan:
    page_number: int | None
    start: int
    end: int


def normalize_text(text: str) -> str:
    """Conservatively normalize layout while retaining technical content."""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _CONTROL_CHARACTERS.sub("", normalized)
    normalized = "\n".join(line.rstrip() for line in normalized.split("\n"))
    normalized = _EXCESS_BLANK_LINES.sub("\n\n", normalized)
    return normalized.strip()


def chunk_document(
    document: ExtractedDocument,
    *,
    chunk_size: int,
    overlap: int,
) -> list[TextChunk]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap must be non-negative and smaller than chunk_size")

    page_texts: list[tuple[int | None, str]] = []
    for page in document.pages:
        normalized = normalize_text(page.text)
        if normalized:
            page_texts.append((page.page_number, normalized))
    if not page_texts:
        return []

    parts: list[str] = []
    spans: list[_PageSpan] = []
    cursor = 0
    for page_number, text in page_texts:
        if parts:
            parts.append(_PAGE_SEPARATOR)
            cursor += len(_PAGE_SEPARATOR)
        start = cursor
        parts.append(text)
        cursor += len(text)
        spans.append(_PageSpan(page_number=page_number, start=start, end=cursor))

    combined = "".join(parts)
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=overlap,
        length_function=len,
        keep_separator=True,
        add_start_index=True,
        strip_whitespace=True,
        is_separator_regex=False,
    )
    documents = splitter.create_documents([combined], metadatas=[{}])

    chunks: list[TextChunk] = []
    search_cursor = 0
    for document_chunk in documents:
        content = document_chunk.page_content.strip()
        if not content:
            continue

        start_index = document_chunk.metadata.get("start_index")
        if not isinstance(start_index, int) or start_index < 0:
            start_index = combined.find(content, search_cursor)
        if start_index < 0:
            start_index = combined.find(content)
        if start_index < 0:
            start_index = search_cursor
        end_index = start_index + len(content)
        search_cursor = start_index + 1

        pages = [
            span.page_number
            for span in spans
            if (
                span.start < end_index
                and span.end > start_index
                and span.page_number is not None
            )
        ]
        chunks.append(
            TextChunk(
                chunk_index=len(chunks),
                content=content,
                page_start=min(pages) if pages else None,
                page_end=max(pages) if pages else None,
            )
        )

    return chunks


__all__ = ["TextChunk", "chunk_document", "normalize_text"]
