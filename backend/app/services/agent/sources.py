from __future__ import annotations

import uuid
from collections.abc import Iterable

from app.schemas.chat import SourceReference
from app.services.rag.retrieval import RetrievedChunk


class SourceCollector:
    """Preserve evidence metadata independently of the LLM's wording.

    Sources are recorded only when the authorized retrieval tool actually
    returns chunks. The model cannot add, remove, or fabricate entries.
    """

    def __init__(self) -> None:
        self._sources: dict[uuid.UUID, SourceReference] = {}

    def add_chunks(self, chunks: Iterable[RetrievedChunk]) -> None:
        for chunk in chunks:
            reference = SourceReference(
                document_id=chunk.document_id,
                document_title=chunk.title,
                equipment_id=chunk.equipment_id,
                document_type=chunk.document_type,
                page_start=chunk.page_start,
                page_end=chunk.page_end,
                chunk_id=chunk.chunk_id,
                chunk_index=chunk.chunk_index,
                similarity_score=chunk.similarity_score,
            )
            existing = self._sources.get(chunk.chunk_id)
            if (
                existing is None
                or reference.similarity_score > existing.similarity_score
            ):
                self._sources[chunk.chunk_id] = reference

    @property
    def sources(self) -> list[SourceReference]:
        return list(self._sources.values())


__all__ = ["SourceCollector"]
