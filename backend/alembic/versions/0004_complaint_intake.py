"""complaint intake idempotency anchor

Revision ID: 0004_complaint_intake
Revises: 0003_document_rag
Create Date: 2026-12-03 00:00:00+00:00

Adds a nullable, unique submission key so AI-driven complaint intake can be
retried safely without creating duplicate complaints. Existing complaints keep
NULL and remain unaffected. Intake draft state lives in Conversation.metadata.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004_complaint_intake"
down_revision: str | None = "0003_document_rag"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "complaints",
        sa.Column("submission_key", sa.String(length=128), nullable=True),
    )
    op.create_unique_constraint(
        "uq_complaints_submission_key",
        "complaints",
        ["submission_key"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_complaints_submission_key",
        "complaints",
        type_="unique",
    )
    op.drop_column("complaints", "submission_key")
