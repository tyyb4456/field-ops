from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Select, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.document_chunk import DocumentChunk
from app.models.enums import (
    DocumentProcessingStatus,
    EquipmentDocumentType,
)
from app.models.equipment import Equipment
from app.models.equipment_document import EquipmentDocument
from app.models.technician_assignment import TechnicianAssignment
from app.models.work_order import WorkOrder
from app.services.equipment.equipment import get_equipment_for_actor
from app.services.rag.embeddings import EmbeddingService, get_embedding_service
from app.services.shared.actor import ActorContext
from app.services.shared.authorization import AccessDeniedError
from app.services.shared.errors import ForbiddenError


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    equipment_id: uuid.UUID
    chunk_index: int
    content: str
    page_start: int | None
    page_end: int | None
    similarity_score: float
    title: str
    original_filename: str | None
    document_type: EquipmentDocumentType
    manufacturer: str
    model: str
    version: str | None
    equipment_type: str
    metadata: dict[str, Any] = field(default_factory=dict)


async def search_document_chunks(
    session: AsyncSession,
    actor: ActorContext,
    query: str,
    *,
    equipment_id: uuid.UUID | None = None,
    document_type: EquipmentDocumentType | None = None,
    top_k: int | None = None,
    embedding_service: EmbeddingService | None = None,
) -> list[RetrievedChunk]:
    """Return authorized evidence chunks without generating an answer."""

    normalized_query = query.strip()
    if not normalized_query:
        raise ValueError("The retrieval query must not be blank.")
    requested_top_k = (
        top_k if top_k is not None else settings.retrieval_default_top_k
    )
    limit = min(max(1, requested_top_k), settings.retrieval_max_top_k)

    if equipment_id is not None:
        await get_equipment_for_actor(session, equipment_id, actor)

    embedding_service = embedding_service or get_embedding_service()
    query_vector = await embedding_service.embed_query(normalized_query)
    distance = DocumentChunk.embedding.cosine_distance(query_vector).label(
        "distance"
    )

    statement = (
        select(DocumentChunk, EquipmentDocument, Equipment, distance)
        .join(
            EquipmentDocument,
            (DocumentChunk.document_id == EquipmentDocument.id)
            & (DocumentChunk.equipment_id == EquipmentDocument.equipment_id)
            & (DocumentChunk.customer_id == EquipmentDocument.customer_id),
        )
        .join(
            Equipment,
            (Equipment.id == DocumentChunk.equipment_id)
            & (Equipment.customer_id == DocumentChunk.customer_id),
        )
        .where(
            DocumentChunk.is_active.is_(True),
            DocumentChunk.embedding_model == embedding_service.model_name,
            EquipmentDocument.processing_status
            == DocumentProcessingStatus.READY,
            EquipmentDocument.ready_revision
            == DocumentChunk.ingestion_revision,
        )
    )
    statement = _apply_actor_scope(statement, actor)

    if equipment_id is not None:
        statement = statement.where(Equipment.id == equipment_id)
    if document_type is not None:
        statement = statement.where(
            EquipmentDocument.document_type == document_type
        )

    rows = (
        await session.execute(
            statement.order_by(distance.asc()).limit(limit)
        )
    ).all()
    return [
        RetrievedChunk(
            chunk_id=chunk.id,
            document_id=document.id,
            equipment_id=equipment.id,
            chunk_index=chunk.chunk_index,
            content=chunk.content,
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            similarity_score=max(-1.0, min(1.0, 1.0 - float(raw_distance))),
            title=document.title,
            original_filename=document.original_filename,
            document_type=document.document_type,
            manufacturer=document.manufacturer,
            model=document.model,
            version=document.version,
            equipment_type=equipment.equipment_type,
            metadata=dict(chunk.chunk_metadata or {}),
        )
        for chunk, document, equipment, raw_distance in rows
    ]


def _apply_actor_scope(
    statement: Select[Any],
    actor: ActorContext,
) -> Select[Any]:
    if actor.is_admin:
        return statement
    if actor.is_customer:
        if actor.customer_id is None:
            raise AccessDeniedError("Equipment not found")
        return statement.where(Equipment.customer_id == actor.customer_id)
    if actor.is_technician:
        if actor.technician_id is None:
            raise AccessDeniedError("Equipment not found")
        has_assignment = exists(
            select(TechnicianAssignment.id)
            .join(
                WorkOrder,
                WorkOrder.id == TechnicianAssignment.work_order_id,
            )
            .where(
                TechnicianAssignment.technician_id == actor.technician_id,
                WorkOrder.equipment_id == Equipment.id,
            )
        )
        return statement.where(has_assignment)
    raise ForbiddenError(
        "You do not have permission to search equipment documents."
    )


__all__ = ["RetrievedChunk", "search_document_chunks"]
