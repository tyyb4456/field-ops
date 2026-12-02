from __future__ import annotations

import codecs
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document_chunk import DocumentChunk
from app.models.enums import DocumentProcessingStatus
from app.models.equipment import Equipment
from app.models.equipment_document import EquipmentDocument
from app.schemas.equipment_document import (
    EquipmentDocumentCreate,
    EquipmentDocumentUpdate,
    EquipmentDocumentUpload,
)
from app.services.notifications.contracts import OutboxEventType
from app.services.outbox.repository import create_event
from app.services.rag.errors import IngestionError
from app.services.rag.formats import (
    DocumentFormat,
    FormatDefinition,
    resolve_document_format,
    safe_original_filename,
)
from app.services.shared.access import (
    get_equipment_or_404,
    require_admin,
    technician_has_equipment_access,
)
from app.services.shared.actor import ActorContext
from app.services.shared.authorization import AccessDeniedError
from app.services.shared.errors import (
    ConflictError,
    DependencyUnavailableError,
    DomainValidationError,
    DuplicateResourceError,
    ForbiddenError,
    NotFoundError,
)
from app.services.shared.transactions import flush
from app.services.storage.base import (
    DocumentStorage,
    StorageError,
    StorageFileTooLargeError,
)

logger = logging.getLogger(__name__)

_PROCESSING_TRANSITIONS: dict[
    DocumentProcessingStatus,
    set[DocumentProcessingStatus],
] = {
    DocumentProcessingStatus.PENDING: {
        DocumentProcessingStatus.PROCESSING,
        DocumentProcessingStatus.FAILED,
    },
    DocumentProcessingStatus.PROCESSING: {
        DocumentProcessingStatus.READY,
        DocumentProcessingStatus.FAILED,
    },
    DocumentProcessingStatus.FAILED: {
        DocumentProcessingStatus.PENDING,
    },
    DocumentProcessingStatus.READY: set(),
}


def _authorize_document_write(
    equipment: Equipment,
    actor: ActorContext,
) -> None:
    if actor.is_admin:
        return
    if actor.is_customer and equipment.customer_id == actor.customer_id:
        return
    raise ForbiddenError(
        "You do not have permission to manage equipment documents."
    )


async def _assert_unique_document(
    session: AsyncSession,
    *,
    manufacturer: str,
    model: str,
    title: str,
    version: str | None,
    exclude_id: uuid.UUID | None = None,
) -> None:
    conditions: list[Any] = [
        EquipmentDocument.manufacturer == manufacturer,
        EquipmentDocument.model == model,
        EquipmentDocument.title == title,
    ]
    if version is None:
        conditions.append(EquipmentDocument.version.is_(None))
    else:
        conditions.append(EquipmentDocument.version == version)

    stmt = select(EquipmentDocument.id).where(*conditions)
    if exclude_id is not None:
        stmt = stmt.where(EquipmentDocument.id != exclude_id)

    if await session.scalar(stmt.limit(1)) is not None:
        raise DuplicateResourceError(
            "A document with the same manufacturer, model, title and version "
            "already exists."
        )


async def create_document(
    session: AsyncSession,
    actor: ActorContext,
    equipment_id: uuid.UUID,
    data: EquipmentDocumentCreate,
) -> EquipmentDocument:
    equipment = await get_equipment_or_404(session, equipment_id)
    _authorize_document_write(equipment, actor)

    manufacturer = (data.manufacturer or equipment.manufacturer).strip()
    model = (data.model or equipment.model).strip()
    if not manufacturer or not model:
        raise ForbiddenError("Document manufacturer and model are required.")

    await _assert_unique_document(
        session,
        manufacturer=manufacturer,
        model=model,
        title=data.title,
        version=data.version,
    )

    document = EquipmentDocument(
        equipment_id=equipment.id,
        customer_id=equipment.customer_id,
        manufacturer=manufacturer,
        model=model,
        title=data.title,
        document_type=data.document_type,
        version=data.version,
        processing_status=DocumentProcessingStatus.PENDING,
        uploaded_by_id=actor.user_id,
    )
    session.add(document)
    await flush(session)
    return document


async def upload_document(
    session: AsyncSession,
    actor: ActorContext,
    equipment_id: uuid.UUID,
    metadata: EquipmentDocumentUpload,
    *,
    filename: str,
    declared_content_type: str | None,
    chunks: AsyncIterator[bytes],
    storage: DocumentStorage,
    max_file_size_bytes: int,
) -> EquipmentDocument:
    """Store a private original and atomically register its ingestion event."""

    equipment = await get_equipment_or_404(session, equipment_id)
    _authorize_document_write(equipment, actor)

    original_filename = safe_original_filename(filename)
    title = metadata.title.strip()
    if not title:
        raise DomainValidationError("Document title is required.")
    manufacturer = (metadata.manufacturer or equipment.manufacturer).strip()
    model = (metadata.model or equipment.model).strip()
    if not manufacturer or not model:
        raise DomainValidationError(
            "Document manufacturer and model are required."
        )

    await _assert_unique_document(
        session,
        manufacturer=manufacturer,
        model=model,
        title=title,
        version=metadata.version,
    )

    first_chunk = await _first_nonempty_chunk(chunks)
    definition = _validate_upload_format(
        original_filename,
        declared_content_type,
        first_chunk,
    )
    stream = _validated_stream(first_chunk, chunks, definition)
    try:
        stored = await storage.save(
            stream,
            suffix=definition.extension,
            max_bytes=max_file_size_bytes,
        )
    except StorageFileTooLargeError as exc:
        raise DomainValidationError(
            "The uploaded file exceeds the configured maximum size."
        ) from exc
    except StorageError as exc:
        logger.warning(
            "Document storage write failed",
            extra={"event": "document_storage_failed"},
        )
        raise DependencyUnavailableError(
            "Document storage is temporarily unavailable."
        ) from exc

    try:
        document = EquipmentDocument(
            equipment_id=equipment.id,
            customer_id=equipment.customer_id,
            manufacturer=manufacturer,
            model=model,
            title=title,
            document_type=metadata.document_type,
            storage_uri=stored.storage_key,
            mime_type=definition.mime_type,
            file_size=stored.size_bytes,
            original_filename=original_filename,
            checksum=stored.checksum_sha256,
            version=metadata.version,
            processing_status=DocumentProcessingStatus.PENDING,
            ingestion_revision=1,
            chunk_count=0,
            uploaded_by_id=actor.user_id,
        )
        session.add(document)
        await flush(session)
        await create_event(
            session,
            OutboxEventType.DOCUMENT_INGEST_REQUESTED,
            aggregate_type="equipment_document",
            aggregate_id=document.id,
            payload={
                "document_id": str(document.id),
                "equipment_id": str(equipment.id),
                "customer_id": str(equipment.customer_id),
                "ingestion_revision": document.ingestion_revision,
            },
            deduplication_key=(
                f"document.ingest:{document.id}:{document.ingestion_revision}"
            ),
        )
    except BaseException:
        try:
            await storage.delete(stored.storage_key)
        except StorageError:
            logger.warning(
                "Failed to clean up uncommitted document storage",
                extra={"event": "document_storage_cleanup_failed"},
            )
        raise
    return document


async def _first_nonempty_chunk(chunks: AsyncIterator[bytes]) -> bytes:
    async for chunk in chunks:
        if chunk:
            return chunk
    raise DomainValidationError("The uploaded file is empty.")


def _validate_upload_format(
    filename: str,
    declared_content_type: str | None,
    first_chunk: bytes,
) -> FormatDefinition:
    try:
        return resolve_document_format(
            filename,
            declared_content_type,
            first_chunk[:1024],
        )
    except IngestionError as exc:
        raise DomainValidationError(exc.public_message) from exc


async def _validated_stream(
    first_chunk: bytes,
    chunks: AsyncIterator[bytes],
    definition: FormatDefinition,
) -> AsyncIterator[bytes]:
    if definition.format is DocumentFormat.PDF:
        yield first_chunk
        async for chunk in chunks:
            if chunk:
                yield chunk
        return

    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    try:
        decoder.decode(first_chunk)
    except UnicodeDecodeError as exc:
        raise DomainValidationError(
            "Text documents must use UTF-8 encoding."
        ) from exc
    if b"\x00" in first_chunk:
        raise DomainValidationError(
            "Text documents must not contain binary data."
        )
    yield first_chunk
    async for chunk in chunks:
        if not chunk:
            continue
        if b"\x00" in chunk:
            raise DomainValidationError(
                "Text documents must not contain binary data."
            )
        try:
            decoder.decode(chunk)
        except UnicodeDecodeError as exc:
            raise DomainValidationError(
                "Text documents must use UTF-8 encoding."
            ) from exc
        yield chunk
    try:
        decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise DomainValidationError(
            "Text documents must use UTF-8 encoding."
        ) from exc


async def get_document_by_id_for_actor(
    session: AsyncSession,
    document_id: uuid.UUID,
    actor: ActorContext,
    *,
    for_update: bool = False,
) -> EquipmentDocument:
    statement = select(EquipmentDocument).where(
        EquipmentDocument.id == document_id
    )
    if for_update:
        statement = statement.with_for_update()
    document = (await session.execute(statement)).scalar_one_or_none()
    if document is None:
        raise NotFoundError("Equipment document not found.")

    if document.equipment_id is None:
        if actor.is_admin:
            return document
        raise AccessDeniedError("Equipment document not found")

    equipment = await get_equipment_or_404(session, document.equipment_id)
    if actor.is_admin:
        return document
    if actor.is_customer and equipment.customer_id == actor.customer_id:
        return document
    if (
        actor.is_technician
        and actor.technician_id is not None
        and await technician_has_equipment_access(
            session,
            actor.technician_id,
            equipment.id,
        )
    ):
        return document
    raise AccessDeniedError("Equipment document not found")


async def get_document_for_actor(
    session: AsyncSession,
    equipment_id: uuid.UUID,
    document_id: uuid.UUID,
    actor: ActorContext,
    *,
    for_update: bool = False,
) -> EquipmentDocument:
    equipment = await get_equipment_or_404(session, equipment_id)

    statement = select(EquipmentDocument).where(
        EquipmentDocument.id == document_id,
        EquipmentDocument.equipment_id == equipment.id,
    )
    if for_update:
        statement = statement.with_for_update()
    document = (await session.execute(statement)).scalar_one_or_none()
    if document is None:
        raise NotFoundError("Equipment document not found.")

    if actor.is_admin:
        return document
    if actor.is_customer and equipment.customer_id == actor.customer_id:
        return document
    if (
        actor.is_technician
        and actor.technician_id is not None
        and await technician_has_equipment_access(
            session,
            actor.technician_id,
            equipment.id,
        )
    ):
        return document

    raise AccessDeniedError("Equipment document not found")


async def list_documents(
    session: AsyncSession,
    equipment_id: uuid.UUID,
    actor: ActorContext,
    *,
    limit: int,
    offset: int,
) -> tuple[list[EquipmentDocument], int]:
    equipment = await get_equipment_or_404(session, equipment_id)

    if not actor.is_admin:
        is_owner = (
            actor.is_customer
            and equipment.customer_id == actor.customer_id
        )
        is_assigned_technician = (
            actor.is_technician
            and actor.technician_id is not None
            and await technician_has_equipment_access(
                session,
                actor.technician_id,
                equipment.id,
            )
        )
        if not (is_owner or is_assigned_technician):
            raise AccessDeniedError("Equipment not found")

    conditions: list[Any] = [EquipmentDocument.equipment_id == equipment.id]
    total = await session.scalar(
        select(func.count())
        .select_from(EquipmentDocument)
        .where(*conditions)
    )
    items = (
        await session.scalars(
            select(EquipmentDocument)
            .where(*conditions)
            .order_by(
                EquipmentDocument.uploaded_at.desc(),
                EquipmentDocument.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return list(items), int(total or 0)


async def update_document(
    session: AsyncSession,
    document: EquipmentDocument,
    actor: ActorContext,
    data: EquipmentDocumentUpdate,
) -> EquipmentDocument:
    if document.equipment_id is None:
        require_admin(actor)
    else:
        equipment = await get_equipment_or_404(
            session,
            document.equipment_id,
        )
        _authorize_document_write(equipment, actor)

    fields = data.model_fields_set
    title = data.title if "title" in fields and data.title else document.title
    version = data.version if "version" in fields else document.version

    if "title" in fields or "version" in fields:
        await _assert_unique_document(
            session,
            manufacturer=document.manufacturer,
            model=document.model,
            title=title,
            version=version,
            exclude_id=document.id,
        )

    if "title" in fields and data.title is not None:
        document.title = data.title
    if "document_type" in fields and data.document_type is not None:
        document.document_type = data.document_type
    if "version" in fields:
        document.version = data.version

    await flush(session)
    return document


async def change_processing_status(
    session: AsyncSession,
    document: EquipmentDocument,
    actor: ActorContext,
    *,
    processing_status: DocumentProcessingStatus,
    processing_error: str | None = None,
) -> EquipmentDocument:
    require_admin(actor)

    if processing_status is DocumentProcessingStatus.READY:
        raise ConflictError(
            "Only the ingestion worker can mark a document ready."
        )
    if processing_status is document.processing_status:
        return document

    allowed = _PROCESSING_TRANSITIONS[document.processing_status]
    if processing_status not in allowed:
        raise ConflictError(
            "Invalid document processing status transition."
        )

    document.processing_status = processing_status
    if processing_status is DocumentProcessingStatus.FAILED:
        document.processing_error = processing_error

    await flush(session)
    return document


async def request_reprocessing(
    session: AsyncSession,
    document: EquipmentDocument,
    actor: ActorContext,
) -> EquipmentDocument:
    if document.equipment_id is None:
        require_admin(actor)
    else:
        equipment = await get_equipment_or_404(
            session,
            document.equipment_id,
        )
        _authorize_document_write(equipment, actor)

    if document.processing_status in {
        DocumentProcessingStatus.PENDING,
        DocumentProcessingStatus.PROCESSING,
    }:
        raise ConflictError("Document processing is already in progress.")
    if not document.storage_uri:
        raise DomainValidationError(
            "The document has no stored file to reprocess."
        )
    if document.equipment_id is None or document.customer_id is None:
        raise DomainValidationError(
            "The document has no equipment ownership scope to reprocess."
        )

    document.ingestion_revision += 1
    document.processing_status = DocumentProcessingStatus.PENDING
    document.processing_error = None
    document.processed_at = None
    document.ready_revision = None
    document.chunk_count = 0
    await session.execute(
        update(DocumentChunk)
        .where(
            DocumentChunk.document_id == document.id,
            DocumentChunk.is_active.is_(True),
        )
        .values(is_active=False, superseded_at=datetime.now(UTC))
    )
    await flush(session)
    await create_event(
        session,
        OutboxEventType.DOCUMENT_INGEST_REQUESTED,
        aggregate_type="equipment_document",
        aggregate_id=document.id,
        payload={
            "document_id": str(document.id),
            "equipment_id": (
                str(document.equipment_id)
                if document.equipment_id is not None
                else None
            ),
            "customer_id": (
                str(document.customer_id)
                if document.customer_id is not None
                else None
            ),
            "ingestion_revision": document.ingestion_revision,
        },
        deduplication_key=(
            f"document.ingest:{document.id}:{document.ingestion_revision}"
        ),
    )
    return document


async def delete_document(
    session: AsyncSession,
    document: EquipmentDocument,
    actor: ActorContext,
) -> str | None:
    if document.equipment_id is None:
        require_admin(actor)
    else:
        equipment = await get_equipment_or_404(
            session,
            document.equipment_id,
        )
        _authorize_document_write(equipment, actor)

    storage_key = document.storage_uri
    await session.delete(document)
    await flush(session)
    return storage_key


__all__ = [
    "change_processing_status",
    "create_document",
    "delete_document",
    "get_document_by_id_for_actor",
    "get_document_for_actor",
    "list_documents",
    "request_reprocessing",
    "update_document",
    "upload_document",
]
