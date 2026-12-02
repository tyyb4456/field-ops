"""document ingestion and retrieval foundation

Revision ID: 0003_document_rag
Revises: 0002_background_notifications
Create Date: 2026-11-29 00:00:00+00:00

Extends equipment documents with ingestion metadata and adds source-traceable
chunks with 768-dimensional Gemini embeddings. The vector dimension is fixed
because changing embedding models requires an explicit re-embedding migration.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0003_document_rag"
down_revision: str | None = "0002_background_notifications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EMBEDDING_DIMENSIONS = 768


def upgrade() -> None:
    op.add_column(
        "equipment_documents",
        sa.Column("customer_id", sa.UUID(), nullable=True),
    )
    op.add_column(
        "equipment_documents",
        sa.Column("original_filename", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "equipment_documents",
        sa.Column("checksum", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "equipment_documents",
        sa.Column(
            "ingestion_revision",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
    )
    op.add_column(
        "equipment_documents",
        sa.Column("ready_revision", sa.Integer(), nullable=True),
    )
    op.add_column(
        "equipment_documents",
        sa.Column(
            "chunk_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "equipment_documents",
        sa.Column(
            "processing_attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "equipment_documents",
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.execute(
        """
        UPDATE equipment_documents
        SET customer_id = equipment.customer_id
        FROM equipment
        WHERE equipment_documents.equipment_id = equipment.id
          AND equipment_documents.customer_id IS NULL
        """
    )
    op.create_foreign_key(
        op.f("fk_equipment_documents_customer_id_customers"),
        "equipment_documents",
        "customers",
        ["customer_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "uq_equipment_documents_document_scope",
        "equipment_documents",
        ["id", "equipment_id", "customer_id"],
    )
    op.create_check_constraint(
        op.f("ck_equipment_documents_ingestion_revision_non_negative"),
        "equipment_documents",
        "ingestion_revision >= 0",
    )
    op.create_check_constraint(
        op.f("ck_equipment_documents_chunk_count_non_negative"),
        "equipment_documents",
        "chunk_count >= 0",
    )
    op.create_check_constraint(
        op.f("ck_equipment_documents_checksum_sha256_format"),
        "equipment_documents",
        "checksum IS NULL OR checksum ~ '^[0-9a-f]{64}$'",
    )
    op.create_index(
        "ix_equipment_documents_customer_id",
        "equipment_documents",
        ["customer_id"],
        unique=False,
    )

    op.create_table(
        "document_chunks",
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("equipment_id", sa.UUID(), nullable=False),
        sa.Column("customer_id", sa.UUID(), nullable=False),
        sa.Column("ingestion_revision", sa.Integer(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("page_start", sa.Integer(), nullable=True),
        sa.Column("page_end", sa.Integer(), nullable=True),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "embedding",
            Vector(EMBEDDING_DIMENSIONS),
            nullable=False,
        ),
        sa.Column("embedding_model", sa.String(length=150), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "chunk_index >= 0",
            name=op.f("ck_document_chunks_chunk_index_non_negative"),
        ),
        sa.CheckConstraint(
            "btrim(content) <> ''",
            name=op.f("ck_document_chunks_content_not_empty"),
        ),
        sa.CheckConstraint(
            "page_start IS NULL OR page_start > 0",
            name=op.f("ck_document_chunks_page_start_positive"),
        ),
        sa.CheckConstraint(
            "page_end IS NULL OR (page_start IS NOT NULL AND page_end >= page_start)",
            name=op.f("ck_document_chunks_page_range_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["document_id", "equipment_id", "customer_id"],
            [
                "equipment_documents.id",
                "equipment_documents.equipment_id",
                "equipment_documents.customer_id",
            ],
            name="fk_document_chunks_document_scope",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["equipment_id", "customer_id"],
            ["equipment.id", "equipment.customer_id"],
            name="fk_document_chunks_equipment_scope",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_document_chunks")),
        sa.UniqueConstraint(
            "document_id",
            "chunk_index",
            name="uq_document_chunks_document_chunk_index",
        ),
    )
    op.create_index(
        "ix_document_chunks_scope",
        "document_chunks",
        ["customer_id", "equipment_id", "document_id"],
        unique=False,
    )
    op.create_index(
        "ix_document_chunks_active",
        "document_chunks",
        ["document_id", "is_active"],
        unique=False,
    )
    op.create_index(
        "ix_document_chunks_embedding_hnsw",
        "document_chunks",
        ["embedding"],
        unique=False,
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
        postgresql_where=sa.text("is_active = true"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_document_chunks_embedding_hnsw",
        table_name="document_chunks",
        postgresql_using="hnsw",
    )
    op.drop_index("ix_document_chunks_active", table_name="document_chunks")
    op.drop_index("ix_document_chunks_scope", table_name="document_chunks")
    op.drop_table("document_chunks")

    op.drop_index(
        "ix_equipment_documents_customer_id",
        table_name="equipment_documents",
    )
    op.drop_constraint(
        op.f("ck_equipment_documents_checksum_sha256_format"),
        "equipment_documents",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_equipment_documents_chunk_count_non_negative"),
        "equipment_documents",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_equipment_documents_ingestion_revision_non_negative"),
        "equipment_documents",
        type_="check",
    )
    op.drop_constraint(
        "uq_equipment_documents_document_scope",
        "equipment_documents",
        type_="unique",
    )
    op.drop_constraint(
        op.f("fk_equipment_documents_customer_id_customers"),
        "equipment_documents",
        type_="foreignkey",
    )
    op.drop_column("equipment_documents", "processed_at")
    op.drop_column("equipment_documents", "processing_attempts")
    op.drop_column("equipment_documents", "chunk_count")
    op.drop_column("equipment_documents", "ready_revision")
    op.drop_column("equipment_documents", "ingestion_revision")
    op.drop_column("equipment_documents", "checksum")
    op.drop_column("equipment_documents", "original_filename")
    op.drop_column("equipment_documents", "customer_id")
