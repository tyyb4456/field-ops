from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import get_actor_context
from app.core.config import settings
from app.db.session import get_db_session
from app.models.enums import EquipmentDocumentType
from app.models.equipment_document import EquipmentDocument
from app.schemas.equipment_document import (
    EquipmentDocumentListResponse,
    EquipmentDocumentProcessingUpdate,
    EquipmentDocumentResponse,
    EquipmentDocumentUpdate,
    EquipmentDocumentUpload,
)
from app.services.equipment_documents import (
    equipment_documents as document_service,
)
from app.services.shared.actor import ActorContext
from app.services.shared.pagination import Pagination, pagination_params
from app.services.shared.transactions import commit
from app.services.storage import DocumentStorage, get_document_storage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/equipment", tags=["Equipment Documents"])
documents_router = APIRouter(prefix="/documents", tags=["Equipment Documents"])

_FILE_READ_CHUNK_BYTES = 64 * 1024


async def upload_metadata(
    title: Annotated[str, Form(min_length=1, max_length=255)],
    document_type: Annotated[
        EquipmentDocumentType,
        Form(),
    ] = EquipmentDocumentType.OTHER,
    manufacturer: Annotated[str | None, Form(max_length=150)] = None,
    model: Annotated[str | None, Form(max_length=150)] = None,
    version: Annotated[str | None, Form(max_length=50)] = None,
) -> EquipmentDocumentUpload:
    return EquipmentDocumentUpload(
        title=title,
        document_type=document_type,
        manufacturer=manufacturer,
        model=model,
        version=version,
    )


async def _upload_chunks(file: UploadFile) -> AsyncIterator[bytes]:
    while True:
        chunk = await file.read(_FILE_READ_CHUNK_BYTES)
        if not chunk:
            break
        yield chunk


@router.post(
    "/{equipment_id}/documents",
    response_model=EquipmentDocumentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload an equipment document",
)
async def upload_equipment_document(
    equipment_id: uuid.UUID,
    file: Annotated[UploadFile, File()],
    metadata: Annotated[EquipmentDocumentUpload, Depends(upload_metadata)],
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
    storage: DocumentStorage = Depends(get_document_storage),
) -> EquipmentDocumentResponse:
    document: EquipmentDocument | None = None
    try:
        document = await document_service.upload_document(
            session,
            actor,
            equipment_id,
            metadata,
            filename=file.filename or "",
            declared_content_type=file.content_type,
            chunks=_upload_chunks(file),
            storage=storage,
            max_file_size_bytes=settings.document_max_file_size_bytes,
        )
        await commit(session)
    except BaseException:
        if document is not None and document.storage_uri:
            await _delete_quietly(storage, document.storage_uri)
        raise
    finally:
        await file.close()

    await session.refresh(document)
    return EquipmentDocumentResponse.model_validate(document)


async def _delete_quietly(storage: DocumentStorage, storage_key: str) -> None:
    try:
        await storage.delete(storage_key)
    except Exception:  # noqa: BLE001 - original API error takes precedence
        logger.warning(
            "Failed to clean up an uncommitted document upload",
            extra={"event": "document_upload_cleanup_failed"},
        )


@router.get(
    "/{equipment_id}/documents",
    response_model=EquipmentDocumentListResponse,
    summary="List equipment documents",
)
async def list_equipment_documents(
    equipment_id: uuid.UUID,
    pagination: Pagination = Depends(pagination_params),
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    items, total = await document_service.list_documents(
        session,
        equipment_id,
        actor,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return {
        "items": items,
        "total": total,
        "limit": pagination.limit,
        "offset": pagination.offset,
    }


@router.get(
    "/{equipment_id}/documents/{document_id}",
    response_model=EquipmentDocumentResponse,
    summary="Retrieve equipment document metadata",
)
async def read_equipment_document(
    equipment_id: uuid.UUID,
    document_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> EquipmentDocumentResponse:
    document = await document_service.get_document_for_actor(
        session,
        equipment_id,
        document_id,
        actor,
    )
    return EquipmentDocumentResponse.model_validate(document)


@router.patch(
    "/{equipment_id}/documents/{document_id}",
    response_model=EquipmentDocumentResponse,
    summary="Update equipment document metadata",
)
async def update_equipment_document(
    equipment_id: uuid.UUID,
    document_id: uuid.UUID,
    payload: EquipmentDocumentUpdate,
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> EquipmentDocumentResponse:
    document = await document_service.get_document_for_actor(
        session,
        equipment_id,
        document_id,
        actor,
    )
    updated = await document_service.update_document(
        session,
        document,
        actor,
        payload,
    )
    await commit(session)
    await session.refresh(updated)
    return EquipmentDocumentResponse.model_validate(updated)


@router.patch(
    "/{equipment_id}/documents/{document_id}/processing-status",
    response_model=EquipmentDocumentResponse,
    summary="Change document processing status",
)
async def change_equipment_document_processing_status(
    equipment_id: uuid.UUID,
    document_id: uuid.UUID,
    payload: EquipmentDocumentProcessingUpdate,
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> EquipmentDocumentResponse:
    document = await document_service.get_document_for_actor(
        session,
        equipment_id,
        document_id,
        actor,
    )
    updated = await document_service.change_processing_status(
        session,
        document,
        actor,
        processing_status=payload.processing_status,
        processing_error=payload.processing_error,
    )
    await commit(session)
    await session.refresh(updated)
    return EquipmentDocumentResponse.model_validate(updated)


@documents_router.get(
    "/{document_id}",
    response_model=EquipmentDocumentResponse,
    summary="Retrieve document metadata and processing status",
)
async def read_document(
    document_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> EquipmentDocumentResponse:
    document = await document_service.get_document_by_id_for_actor(
        session,
        document_id,
        actor,
    )
    return EquipmentDocumentResponse.model_validate(document)


@documents_router.post(
    "/{document_id}/reprocess",
    response_model=EquipmentDocumentResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Request safe document reprocessing",
)
async def reprocess_document(
    document_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> EquipmentDocumentResponse:
    document = await document_service.get_document_by_id_for_actor(
        session,
        document_id,
        actor,
        for_update=True,
    )
    updated = await document_service.request_reprocessing(
        session,
        document,
        actor,
    )
    await commit(session)
    await session.refresh(updated)
    return EquipmentDocumentResponse.model_validate(updated)


@documents_router.delete(
    "/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a document and its retrieval chunks",
)
async def delete_document(
    document_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
    storage: DocumentStorage = Depends(get_document_storage),
) -> Response:
    document = await document_service.get_document_by_id_for_actor(
        session,
        document_id,
        actor,
        for_update=True,
    )
    storage_key = await document_service.delete_document(
        session,
        document,
        actor,
    )
    await commit(session)
    if storage_key:
        await _delete_quietly(storage, storage_key)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
