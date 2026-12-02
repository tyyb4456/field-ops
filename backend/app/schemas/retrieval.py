from __future__ import annotations

import uuid
from typing import Any

from pydantic import Field, field_validator

from app.models.enums import EquipmentDocumentType
from app.schemas.common import ORMModel, StrictRequest


class RetrievalSearchRequest(StrictRequest):
    query: str = Field(min_length=1, max_length=4_000)
    equipment_id: uuid.UUID | None = None
    document_type: EquipmentDocumentType | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)

    @field_validator("query")
    @classmethod
    def query_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("The retrieval query must not be blank.")
        return stripped


class RetrievedChunkResponse(ORMModel):
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    equipment_id: uuid.UUID
    chunk_index: int
    content: str
    page_start: int | None = None
    page_end: int | None = None
    similarity_score: float
    title: str
    original_filename: str | None = None
    document_type: EquipmentDocumentType
    manufacturer: str
    model: str
    version: str | None = None
    equipment_type: str
    metadata: dict[str, Any]


class RetrievalSearchResponse(StrictRequest):
    query: str
    items: list[RetrievedChunkResponse]
    total: int


__all__ = [
    "RetrievalSearchRequest",
    "RetrievalSearchResponse",
    "RetrievedChunkResponse",
]
