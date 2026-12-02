from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest

from app.services.rag.chunking import chunk_document, normalize_text
from app.services.rag.embeddings import (
    DeterministicEmbeddingProvider,
    EmbeddingProvider,
    EmbeddingService,
    EmbeddingTask,
)
from app.services.rag.errors import (
    CorruptDocumentError,
    EmbeddingConfigurationError,
    EmbeddingProviderError,
    EmptyDocumentError,
    UnsupportedDocumentError,
)
from app.services.rag.extraction import (
    DefaultDocumentExtractor,
    ExtractedDocument,
    ExtractedPage,
)
from app.services.rag.formats import (
    FORMATS,
    DocumentFormat,
    resolve_document_format,
    safe_original_filename,
)
from app.services.storage.base import (
    InvalidStorageKeyError,
    StorageFileTooLargeError,
    StorageObjectNotFoundError,
)
from app.services.storage.local import LocalFileStorage
from tests.rag_support import minimal_pdf


def _text_document(*pages: str) -> ExtractedDocument:
    return ExtractedDocument(
        pages=tuple(
            ExtractedPage(page_number=index, text=text)
            for index, text in enumerate(pages, start=1)
        ),
        page_count=len(pages),
        format=DocumentFormat.TEXT,
    )


async def _stream(data: bytes, size: int = 3) -> AsyncIterator[bytes]:
    for start in range(0, len(data), size):
        yield data[start : start + size]


def test_text_extraction_and_normalization() -> None:
    extractor = DefaultDocumentExtractor()
    extracted = extractor.extract(
        b"\xef\xbb\xbfLine one\r\n\r\n\r\nLine two  \x00",
        definition=FORMATS[DocumentFormat.TEXT],
    )
    assert extracted.page_count is None
    assert extracted.pages[0].page_number is None
    assert extracted.pages[0].text.startswith("Line one")
    assert normalize_text(extracted.pages[0].text) == "Line one\n\nLine two"


def test_pdf_extraction_preserves_page_numbers() -> None:
    data = minimal_pdf("Battery reset procedure")
    extracted = DefaultDocumentExtractor().extract(
        data,
        definition=FORMATS[DocumentFormat.PDF],
    )
    assert extracted.page_count == 1
    assert extracted.pages[0].page_number == 1
    assert "Battery reset procedure" in extracted.pages[0].text


def test_empty_pdf_is_rejected() -> None:
    data = minimal_pdf("")
    with pytest.raises(EmptyDocumentError):
        DefaultDocumentExtractor().extract(
            data,
            definition=FORMATS[DocumentFormat.PDF],
        )


def test_format_validation_is_content_aware() -> None:
    with pytest.raises(CorruptDocumentError):
        resolve_document_format("manual.pdf", "application/pdf", b"not a pdf")
    with pytest.raises(CorruptDocumentError):
        resolve_document_format("manual.txt", "text/plain", b"text\x00")
    with pytest.raises(UnsupportedDocumentError):
        resolve_document_format("manual.exe", "application/octet-stream", b"MZ")
    with pytest.raises(UnsupportedDocumentError):
        resolve_document_format("manual.txt", "application/pdf", b"text")
    assert safe_original_filename("../../secret/manual.txt") == "manual.txt"


def test_chunking_preserves_page_ranges_and_bounds() -> None:
    document = _text_document(
        "alpha " * 120,
        "beta " * 120,
    )
    chunks = chunk_document(document, chunk_size=200, overlap=20)
    assert len(chunks) > 1
    assert [chunk.chunk_index for chunk in chunks] == list(range(len(chunks)))
    assert all(len(chunk.content) <= 200 for chunk in chunks)
    assert all(chunk.page_start is not None for chunk in chunks)
    assert all(
        chunk.page_start is not None
        and chunk.page_end is not None
        and chunk.page_start <= chunk.page_end
        for chunk in chunks
    )
    assert any(chunk.page_start == 1 for chunk in chunks)
    assert any(chunk.page_end == 2 for chunk in chunks)


def test_chunking_rejects_invalid_overlap() -> None:
    with pytest.raises(ValueError):
        chunk_document(_text_document("text"), chunk_size=100, overlap=100)


def test_recursive_splitter_combines_short_pages_with_page_range() -> None:
    chunks = chunk_document(
        _text_document("alpha", "beta"),
        chunk_size=100,
        overlap=0,
    )
    assert len(chunks) == 1
    assert chunks[0].content == "alpha\n\nbeta"
    assert chunks[0].page_start == 1
    assert chunks[0].page_end == 2


async def test_local_storage_round_trip_and_traversal_rejection(
    tmp_path: Path,
) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    stored = await storage.save(
        _stream(b"private document"),
        suffix=".txt",
        max_bytes=100,
    )
    assert stored.size_bytes == len(b"private document")
    assert await storage.read(stored.storage_key, max_bytes=100) == (
        b"private document"
    )
    with pytest.raises(InvalidStorageKeyError):
        await storage.read("../escape.txt", max_bytes=100)
    with pytest.raises(StorageObjectNotFoundError):
        await storage.read("documents/missing/file.txt", max_bytes=100)
    await storage.delete(stored.storage_key)
    with pytest.raises(StorageObjectNotFoundError):
        await storage.read(stored.storage_key, max_bytes=100)


async def test_local_storage_size_limit_leaves_no_file(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    with pytest.raises(StorageFileTooLargeError):
        await storage.save(
            _stream(b"too large"),
            suffix=".txt",
            max_bytes=3,
        )
    assert not any(path.is_file() for path in storage.root.rglob("*"))


async def test_deterministic_embeddings_are_normalized() -> None:
    provider = DeterministicEmbeddingProvider(dimensions=8)
    service = EmbeddingService(
        provider,
        batch_size=2,
        timeout_seconds=2,
        max_retries=0,
    )
    vectors = await service.embed_documents(["battery reset", "torque"])
    assert len(vectors) == 2
    assert all(len(vector) == 8 for vector in vectors)
    assert all(
        abs(sum(value * value for value in vector) - 1.0) < 1e-6
        for vector in vectors
    )
    query = await service.embed_query("battery reset")
    assert len(query) == 8


class _WrongDimensionProvider:
    model_name = "wrong"
    dimensions = 8

    async def embed(
        self,
        texts: Sequence[str],
        *,
        task: EmbeddingTask,
    ) -> list[list[float]]:
        del task
        return [[0.0, 1.0] for _ in texts]


async def test_embedding_dimension_mismatch_is_configuration_error() -> None:
    service = EmbeddingService(
        _WrongDimensionProvider(),
        batch_size=1,
        timeout_seconds=2,
        max_retries=0,
    )
    with pytest.raises(EmbeddingConfigurationError):
        await service.embed_documents(["battery"])


class _FlakyProvider:
    model_name = "flaky"
    dimensions = 8

    def __init__(self) -> None:
        self.calls = 0

    async def embed(
        self,
        texts: Sequence[str],
        *,
        task: EmbeddingTask,
    ) -> list[list[float]]:
        del task
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("temporary provider outage")
        return [[1.0] + [0.0] * 7 for _ in texts]


async def test_embedding_service_retries_transient_failures() -> None:
    provider: EmbeddingProvider = _FlakyProvider()
    service = EmbeddingService(
        provider,
        batch_size=1,
        timeout_seconds=2,
        max_retries=1,
    )
    vectors = await service.embed_documents(["battery"])
    assert len(vectors) == 1
    assert provider.calls == 2


async def test_embedding_service_raises_after_retries() -> None:
    provider = _FlakyProvider()
    service = EmbeddingService(
        provider,
        batch_size=1,
        timeout_seconds=2,
        max_retries=0,
    )
    with pytest.raises(EmbeddingProviderError):
        await service.embed_documents(["battery"])
