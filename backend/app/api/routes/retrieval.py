from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import get_actor_context
from app.db.session import get_db_session
from app.schemas.retrieval import (
    RetrievalSearchRequest,
    RetrievalSearchResponse,
    RetrievedChunkResponse,
)
from app.services.rag.retrieval import search_document_chunks
from app.services.shared.actor import ActorContext

router = APIRouter(prefix="/retrieval", tags=["Document Retrieval"])


@router.post(
    "/search",
    response_model=RetrievalSearchResponse,
    summary="Search authorized equipment document chunks",
)
async def search_retrieval(
    payload: RetrievalSearchRequest,
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> RetrievalSearchResponse:
    chunks = await search_document_chunks(
        session,
        actor,
        payload.query,
        equipment_id=payload.equipment_id,
        document_type=payload.document_type,
        top_k=payload.top_k,
    )
    items = [
        RetrievedChunkResponse.model_validate(chunk) for chunk in chunks
    ]
    return RetrievalSearchResponse(
        query=payload.query,
        items=items,
        total=len(items),
    )


__all__ = ["router"]
