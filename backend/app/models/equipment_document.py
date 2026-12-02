from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, UpdatedAtMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    DocumentProcessingStatus,
    EquipmentDocumentType,
    enum_type,
)

if TYPE_CHECKING:
    from app.models.document_chunk import DocumentChunk
    from app.models.equipment import Equipment
    from app.models.user import User


class EquipmentDocument(UUIDPrimaryKeyMixin, UpdatedAtMixin, Base):
    __tablename__ = "equipment_documents"
    __table_args__ = (
        UniqueConstraint(
            "manufacturer",
            "model",
            "title",
            "version",
            name="uq_equipment_documents_manufacturer_model_title_version",
            postgresql_nulls_not_distinct=True,
        ),
        UniqueConstraint(
            "id",
            "equipment_id",
            "customer_id",
            name="uq_equipment_documents_document_scope",
        ),
        CheckConstraint(
            "file_size IS NULL OR file_size >= 0",
            name="file_size_non_negative",
        ),
        CheckConstraint(
            "ingestion_revision >= 0",
            name="ingestion_revision_non_negative",
        ),
        CheckConstraint(
            "chunk_count >= 0",
            name="chunk_count_non_negative",
        ),
        CheckConstraint(
            "checksum IS NULL OR checksum ~ '^[0-9a-f]{64}$'",
            name="checksum_sha256_format",
        ),
        Index(
            "ix_equipment_documents_equipment_id",
            "equipment_id",
        ),
        Index(
            "ix_equipment_documents_customer_id",
            "customer_id",
        ),
        Index(
            "ix_equipment_documents_processing_status",
            "processing_status",
        ),
        Index(
            "ix_equipment_documents_manufacturer_model",
            "manufacturer",
            "model",
        ),
    )

    equipment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("equipment.id", ondelete="SET NULL"),
        nullable=True,
    )
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"),
        nullable=True,
    )
    manufacturer: Mapped[str] = mapped_column(String(150), nullable=False)
    model: Mapped[str] = mapped_column(String(150), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    document_type: Mapped[EquipmentDocumentType] = mapped_column(
        enum_type(
            EquipmentDocumentType,
            "equipment_document_type",
            length=30,
        ),
        nullable=False,
        default=EquipmentDocumentType.OTHER,
        server_default=EquipmentDocumentType.OTHER.value,
    )
    storage_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    mime_type: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )
    file_size: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )
    original_filename: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )
    checksum: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    ingestion_revision: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    ready_revision: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    chunk_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    processing_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    version: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )
    processing_status: Mapped[DocumentProcessingStatus] = mapped_column(
        enum_type(
            DocumentProcessingStatus,
            "document_processing_status",
            length=20,
        ),
        nullable=False,
        default=DocumentProcessingStatus.PENDING,
        server_default=DocumentProcessingStatus.PENDING.value,
    )
    processing_error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    uploaded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    equipment: Mapped[Equipment | None] = relationship(
        back_populates="documents",
    )
    chunks: Mapped[list[DocumentChunk]] = relationship(
        back_populates="document",
        passive_deletes="all",
    )
    uploaded_by: Mapped[User | None] = relationship(
        foreign_keys=[uploaded_by_id],
    )

    def __repr__(self) -> str:
        return f"EquipmentDocument(id={self.id!r}, title={self.title!r})"
