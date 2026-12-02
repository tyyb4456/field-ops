from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, UUIDPrimaryKeyMixin
from app.services.rag import EMBEDDING_DIMENSIONS

if TYPE_CHECKING:
    from app.models.equipment_document import EquipmentDocument


class DocumentChunk(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A source-traceable segment and its single active embedding.

    Tenant identifiers are duplicated deliberately so retrieval can apply the
    same ownership predicate used for ranking. Composite foreign keys keep
    these values consistent with the parent document and equipment.
    """

    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "chunk_index",
            name="uq_document_chunks_document_chunk_index",
        ),
        ForeignKeyConstraint(
            ["document_id", "equipment_id", "customer_id"],
            [
                "equipment_documents.id",
                "equipment_documents.equipment_id",
                "equipment_documents.customer_id",
            ],
            name="fk_document_chunks_document_scope",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["equipment_id", "customer_id"],
            ["equipment.id", "equipment.customer_id"],
            name="fk_document_chunks_equipment_scope",
            ondelete="CASCADE",
        ),
        CheckConstraint("chunk_index >= 0", name="chunk_index_non_negative"),
        CheckConstraint("btrim(content) <> ''", name="content_not_empty"),
        CheckConstraint(
            "page_start IS NULL OR page_start > 0",
            name="page_start_positive",
        ),
        CheckConstraint(
            "page_end IS NULL OR (page_start IS NOT NULL AND page_end >= page_start)",
            name="page_range_valid",
        ),
        Index(
            "ix_document_chunks_scope",
            "customer_id",
            "equipment_id",
            "document_id",
        ),
        Index(
            "ix_document_chunks_active",
            "document_id",
            "is_active",
        ),
        Index(
            "ix_document_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
            postgresql_where=text("is_active = true"),
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    equipment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    ingestion_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    page_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chunk_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    embedding: Mapped[list[float]] = mapped_column(
        Vector(EMBEDDING_DIMENSIONS),
        nullable=False,
    )
    embedding_model: Mapped[str] = mapped_column(String(150), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    superseded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    document: Mapped[EquipmentDocument] = relationship(
        back_populates="chunks",
        foreign_keys=[document_id],
    )

    def __repr__(self) -> str:
        return (
            f"DocumentChunk(id={self.id!r}, document_id={self.document_id!r}, "
            f"chunk_index={self.chunk_index!r})"
        )


__all__ = ["DocumentChunk"]
