from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.models.enums import EquipmentDocumentType
from app.schemas.common import StrictRequest


class ChatRequest(StrictRequest):
    content: str = Field(min_length=1, max_length=20_000)
    client_request_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
        description=(
            "Optional idempotency key. Repeating the same value in the same "
            "conversation returns the original assistant reply."
        ),
    )

    @field_validator("content")
    @classmethod
    def content_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Message content must not be blank.")
        return stripped


class SourceReference(BaseModel):
    """Structured evidence reference preserved from authorized retrieval."""

    document_id: uuid.UUID
    document_title: str
    equipment_id: uuid.UUID
    document_type: EquipmentDocumentType
    page_start: int | None = None
    page_end: int | None = None
    chunk_id: uuid.UUID
    chunk_index: int
    similarity_score: float


class ChatResponse(BaseModel):
    conversation_id: uuid.UUID
    user_message_id: uuid.UUID
    assistant_message_id: uuid.UUID
    answer: str
    sources: list[SourceReference]
    metadata: dict[str, Any]


__all__ = ["ChatRequest", "ChatResponse", "SourceReference"]
