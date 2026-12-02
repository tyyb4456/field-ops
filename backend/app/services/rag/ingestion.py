from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.document_chunk import DocumentChunk
from app.models.enums import (
    DocumentProcessingStatus,
    OutboxEventStatus,
)
from app.models.equipment import Equipment
from app.models.equipment_document import EquipmentDocument
from app.models.outbox import OutboxEvent
from app.services.notifications.contracts import OutboxEventType
from app.services.notifications.events import InvalidEventError
from app.services.rag import EMBEDDING_DIMENSIONS
from app.services.rag.chunking import TextChunk, chunk_document
from app.services.rag.embeddings import (
    EmbeddingService,
    get_embedding_service,
)
from app.services.rag.errors import (
    DocumentChecksumError,
    EmbeddingConfigurationError,
    EmptyDocumentError,
    IngestionError,
    MissingStoredFileError,
    PermanentIngestionError,
    TemporaryIngestionError,
)
from app.services.rag.extraction import (
    DefaultDocumentExtractor,
    DocumentExtractor,
    ExtractedDocument,
)
from app.services.rag.formats import (
    FormatDefinition,
    resolve_document_format,
)
from app.services.storage import (
    DocumentStorage,
    StorageError,
    StorageFileTooLargeError,
    StorageObjectNotFoundError,
    get_document_storage,
)

logger = logging.getLogger(__name__)

SessionFactory = async_sessionmaker[AsyncSession]


class DocumentIngestionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: uuid.UUID
    equipment_id: uuid.UUID
    customer_id: uuid.UUID
    ingestion_revision: int = Field(ge=1)


class ChunkSourceMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    original_filename: str
    document_type: str
    manufacturer: str
    model: str
    version: str | None = None
    equipment_type: str


@dataclass(frozen=True, slots=True)
class IngestionResult:
    status: str
    chunk_count: int = 0


@dataclass(frozen=True, slots=True)
class _IngestionSnapshot:
    document_id: uuid.UUID
    equipment_id: uuid.UUID
    customer_id: uuid.UUID
    ingestion_revision: int
    storage_key: str
    checksum: str
    mime_type: str
    original_filename: str
    title: str
    document_type: str
    manufacturer: str
    model: str
    version: str | None
    equipment_type: str
    event_correlation_id: str | None
    attempt: int


async def process_document_ingestion(
    session_factory: SessionFactory,
    event_id: uuid.UUID,
    claim_token: uuid.UUID,
    *,
    storage: DocumentStorage | None = None,
    extractor: DocumentExtractor | None = None,
    embedding_service: EmbeddingService | None = None,
) -> IngestionResult:
    snapshot = await _prepare_ingestion(
        session_factory,
        event_id,
        claim_token,
    )
    if snapshot is None:
        return IngestionResult(status="ignored")

    storage = storage or get_document_storage()
    extractor = extractor or DefaultDocumentExtractor()
    embedding_service = embedding_service or get_embedding_service()
    log_context = {
        "document_id": str(snapshot.document_id),
        "equipment_id": str(snapshot.equipment_id),
        "event_id": str(event_id),
        "ingestion_revision": snapshot.ingestion_revision,
        "attempt": snapshot.attempt,
        "correlation_id": snapshot.event_correlation_id,
    }
    logger.info(
        "Document ingestion started",
        extra={"event": "document_ingestion_started", **log_context},
    )

    if embedding_service.dimensions != EMBEDDING_DIMENSIONS:
        raise EmbeddingConfigurationError(
            "Embedding provider dimensions do not match the vector column."
        )

    data = await _read_verified_file(storage, snapshot)
    logger.info(
        "Document file retrieved",
        extra={"event": "document_file_retrieved", **log_context},
    )

    extracted, chunks = await _extract_and_chunk(
        data,
        snapshot,
        extractor,
    )
    logger.info(
        "Document extraction and chunking completed",
        extra={
            "event": "document_chunking_completed",
            "page_count": extracted.page_count,
            "chunk_count": len(chunks),
            **log_context,
        },
    )

    vectors = await embedding_service.embed_documents(
        [chunk.content for chunk in chunks]
    )
    if len(vectors) != len(chunks):
        raise EmbeddingConfigurationError(
            "Embedding count does not match the generated chunks."
        )
    logger.info(
        "Document embeddings generated",
        extra={
            "event": "document_embeddings_generated",
            "chunk_count": len(chunks),
            **log_context,
        },
    )

    chunk_count = await _persist_ingestion(
        session_factory,
        event_id,
        claim_token,
        snapshot,
        chunks,
        vectors,
        embedding_model=embedding_service.model_name,
    )
    logger.info(
        "Document ingestion completed",
        extra={
            "event": "document_ingestion_completed",
            "chunk_count": chunk_count,
            **log_context,
        },
    )
    return IngestionResult(status="processed", chunk_count=chunk_count)


async def _prepare_ingestion(
    session_factory: SessionFactory,
    event_id: uuid.UUID,
    claim_token: uuid.UUID,
) -> _IngestionSnapshot | None:
    async with session_factory() as session, session.begin():
        event = await session.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.id == event_id,
                OutboxEvent.claim_token == claim_token,
                OutboxEvent.status == OutboxEventStatus.PROCESSING,
            )
            .with_for_update()
        )
        if event is None:
            return None
        if event.event_type != OutboxEventType.DOCUMENT_INGEST_REQUESTED.value:
            raise InvalidEventError("The event is not a document ingestion event.")

        payload = _parse_payload(event)
        document = await session.scalar(
            select(EquipmentDocument)
            .where(EquipmentDocument.id == payload.document_id)
            .with_for_update()
        )
        if document is None:
            _mark_event_processed(event)
            return None
        if document.ingestion_revision != payload.ingestion_revision:
            _mark_event_processed(event)
            return None
        if (
            document.equipment_id != payload.equipment_id
            or document.customer_id != payload.customer_id
        ):
            raise PermanentIngestionError(
                "The document equipment ownership is no longer valid."
            )
        if (
            document.processing_status is DocumentProcessingStatus.READY
            and document.ready_revision == document.ingestion_revision
        ):
            _mark_event_processed(event)
            return None

        equipment = await session.get(Equipment, document.equipment_id)
        if (
            equipment is None
            or equipment.customer_id != document.customer_id
        ):
            raise PermanentIngestionError(
                "The document equipment ownership is no longer valid."
            )
        if not document.storage_uri:
            raise MissingStoredFileError(
                "The document has no stored file to process."
            )
        if not document.checksum:
            raise DocumentChecksumError(
                "The document has no checksum for integrity verification."
            )
        if not document.original_filename or not document.mime_type:
            raise PermanentIngestionError(
                "The document is missing required file metadata."
            )

        document.processing_status = DocumentProcessingStatus.PROCESSING
        document.processing_error = None
        document.processed_at = None
        document.processing_attempts += 1
        await session.flush()

        return _IngestionSnapshot(
            document_id=document.id,
            equipment_id=document.equipment_id,
            customer_id=document.customer_id,
            ingestion_revision=document.ingestion_revision,
            storage_key=document.storage_uri,
            checksum=document.checksum,
            mime_type=document.mime_type,
            original_filename=document.original_filename,
            title=document.title,
            document_type=document.document_type.value,
            manufacturer=document.manufacturer,
            model=document.model,
            version=document.version,
            equipment_type=equipment.equipment_type,
            event_correlation_id=event.correlation_id,
            attempt=event.attempt_count + 1,
        )


def _parse_payload(event: OutboxEvent) -> DocumentIngestionPayload:
    try:
        payload = DocumentIngestionPayload.model_validate(event.payload)
    except ValidationError as exc:
        raise InvalidEventError(
            "The document ingestion event payload is invalid."
        ) from exc
    if payload.document_id != event.aggregate_id:
        raise InvalidEventError(
            "The document ingestion event aggregate does not match its payload."
        )
    return payload


def _mark_event_processed(event: OutboxEvent) -> None:
    event.attempt_count += 1
    event.status = OutboxEventStatus.PROCESSED
    event.processed_at = datetime.now(UTC)
    event.last_error = None
    event.claim_token = None
    event.claimed_at = None
    event.lease_expires_at = None


async def _read_verified_file(
    storage: DocumentStorage,
    snapshot: _IngestionSnapshot,
) -> bytes:
    try:
        data = await storage.read(
            snapshot.storage_key,
            max_bytes=settings.document_max_file_size_bytes,
        )
    except StorageObjectNotFoundError as exc:
        raise MissingStoredFileError(
            "The stored document file was not found."
        ) from exc
    except StorageFileTooLargeError as exc:
        raise PermanentIngestionError(
            "The stored document exceeds the configured maximum size."
        ) from exc
    except StorageError as exc:
        raise TemporaryIngestionError(
            "Document storage is temporarily unavailable."
        ) from exc

    checksum = hashlib.sha256(data).hexdigest()
    if not hmac.compare_digest(checksum, snapshot.checksum):
        raise DocumentChecksumError(
            "The stored document failed its integrity check."
        )
    return data


async def _extract_and_chunk(
    data: bytes,
    snapshot: _IngestionSnapshot,
    extractor: DocumentExtractor,
) -> tuple[ExtractedDocument, list[TextChunk]]:
    try:
        definition: FormatDefinition = resolve_document_format(
            snapshot.original_filename,
            snapshot.mime_type,
            data[:1024],
        )
        extracted = await asyncio.to_thread(
            extractor.extract,
            data,
            definition=definition,
        )
        chunks = await asyncio.to_thread(
            chunk_document,
            extracted,
            chunk_size=settings.document_chunk_size_chars,
            overlap=settings.document_chunk_overlap_chars,
        )
    except IngestionError:
        raise
    except Exception as exc:
        raise TemporaryIngestionError(
            "The document could not be parsed."
        ) from exc

    if not chunks:
        raise EmptyDocumentError("The document produced no usable chunks.")
    return extracted, chunks


async def _persist_ingestion(
    session_factory: SessionFactory,
    event_id: uuid.UUID,
    claim_token: uuid.UUID,
    snapshot: _IngestionSnapshot,
    chunks: list[TextChunk],
    vectors: list[list[float]],
    *,
    embedding_model: str,
) -> int:
    metadata = ChunkSourceMetadata(
        title=snapshot.title,
        original_filename=snapshot.original_filename,
        document_type=snapshot.document_type,
        manufacturer=snapshot.manufacturer,
        model=snapshot.model,
        version=snapshot.version,
        equipment_type=snapshot.equipment_type,
    ).model_dump(mode="json", exclude_none=True)

    async with session_factory() as session, session.begin():
        event = await session.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.id == event_id,
                OutboxEvent.claim_token == claim_token,
                OutboxEvent.status == OutboxEventStatus.PROCESSING,
            )
            .with_for_update()
        )
        if event is None:
            return 0

        document = await session.scalar(
            select(EquipmentDocument)
            .where(EquipmentDocument.id == snapshot.document_id)
            .with_for_update()
        )
        if document is None:
            _mark_event_processed(event)
            return 0
        if (
            document.ingestion_revision != snapshot.ingestion_revision
            or document.checksum != snapshot.checksum
            or document.equipment_id != snapshot.equipment_id
            or document.customer_id != snapshot.customer_id
        ):
            _mark_event_processed(event)
            return 0

        await session.execute(
            delete(DocumentChunk).where(
                DocumentChunk.document_id == document.id
            )
        )
        for chunk, vector in zip(chunks, vectors, strict=True):
            session.add(
                DocumentChunk(
                    document_id=document.id,
                    equipment_id=snapshot.equipment_id,
                    customer_id=snapshot.customer_id,
                    ingestion_revision=snapshot.ingestion_revision,
                    chunk_index=chunk.chunk_index,
                    content=chunk.content,
                    page_start=chunk.page_start,
                    page_end=chunk.page_end,
                    chunk_metadata=metadata,
                    embedding=vector,
                    embedding_model=embedding_model,
                    is_active=True,
                )
            )
        await session.flush()

        document.processing_status = DocumentProcessingStatus.READY
        document.ready_revision = snapshot.ingestion_revision
        document.chunk_count = len(chunks)
        document.processed_at = datetime.now(UTC)
        document.processing_error = None
        _mark_event_processed(event)
        return len(chunks)


async def mark_document_ingestion_failed(
    session: AsyncSession,
    event: OutboxEvent,
    *,
    public_error: str,
) -> None:
    try:
        payload = DocumentIngestionPayload.model_validate(event.payload)
    except ValidationError:
        return
    document = await session.scalar(
        select(EquipmentDocument)
        .where(EquipmentDocument.id == payload.document_id)
        .with_for_update()
    )
    if document is None:
        return
    if document.ingestion_revision != payload.ingestion_revision:
        return
    if document.processing_status not in {
        DocumentProcessingStatus.PENDING,
        DocumentProcessingStatus.PROCESSING,
    }:
        return
    document.processing_status = DocumentProcessingStatus.FAILED
    document.processing_error = public_error[:500]


__all__ = [
    "DocumentIngestionPayload",
    "IngestionResult",
    "mark_document_ingestion_failed",
    "process_document_ingestion",
]
