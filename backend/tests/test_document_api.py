from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.main import app
from app.models.document_chunk import DocumentChunk
from app.models.enums import (
    DocumentProcessingStatus,
    EquipmentDocumentType,
    OutboxEventStatus,
    UserRole,
)
from app.models.equipment_document import EquipmentDocument
from app.models.outbox import OutboxEvent
from app.services.notifications.contracts import OutboxEventType
from app.services.shared.actor import ActorContext
from app.services.storage import get_document_storage
from app.services.storage.local import LocalFileStorage
from tests.support import (
    actor_for,
    create_admin,
    create_customer,
    create_equipment,
)
from tests.test_api_domain import api_client

PREFIX = settings.api_v1_prefix


async def test_upload_endpoint_stores_file_and_queues_ingestion(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)

    app.dependency_overrides[get_document_storage] = lambda: storage
    async with api_client(db_session, actor_for(admin)) as client:
        response = await client.post(
            f"{PREFIX}/equipment/{equipment.id}/documents",
            data={
                "title": "Battery Manual",
                "document_type": EquipmentDocumentType.MANUAL.value,
            },
            files={
                "file": (
                    "battery-manual.txt",
                    b"Battery reset procedure for the inverter.",
                    "text/plain",
                )
            },
        )

    assert response.status_code == 201
    body = response.json()
    assert body["title"] == "Battery Manual"
    assert body["original_filename"] == "battery-manual.txt"
    assert body["processing_status"] == DocumentProcessingStatus.PENDING.value
    assert body["customer_id"] == str(customer.customer.id)
    assert body["ingestion_revision"] == 1
    assert body["chunk_count"] == 0
    assert "storage_uri" not in body

    document = await db_session.scalar(
        select(EquipmentDocument).where(EquipmentDocument.id == body["id"])
    )
    assert document is not None
    assert document.storage_uri is not None
    stored_path = storage.root.joinpath(*document.storage_uri.split("/"))
    assert stored_path.read_bytes() == (
        b"Battery reset procedure for the inverter."
    )

    event = await db_session.scalar(
        select(OutboxEvent).where(
            OutboxEvent.aggregate_id == document.id,
            OutboxEvent.event_type
            == OutboxEventType.DOCUMENT_INGEST_REQUESTED.value,
        )
    )
    assert event is not None
    assert event.status is OutboxEventStatus.PENDING
    assert event.payload == {
        "document_id": str(document.id),
        "equipment_id": str(equipment.id),
        "customer_id": str(customer.customer.id),
        "ingestion_revision": 1,
    }


async def test_upload_endpoint_rejects_unsupported_and_binary_files(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)

    app.dependency_overrides[get_document_storage] = lambda: storage
    async with api_client(db_session, actor_for(admin)) as client:
        unsupported = await client.post(
            f"{PREFIX}/equipment/{equipment.id}/documents",
            data={"title": "Executable"},
            files={"file": ("setup.exe", b"MZ\x00\x00", "application/octet-stream")},
        )
        binary = await client.post(
            f"{PREFIX}/equipment/{equipment.id}/documents",
            data={"title": "Binary text"},
            files={"file": ("manual.txt", b"text\x00binary", "text/plain")},
        )

    assert unsupported.status_code == 422
    assert unsupported.json()["error"]["code"] == "domain_validation_error"
    assert binary.status_code == 422
    assert binary.json()["error"]["code"] == "domain_validation_error"
    assert not any(storage.root.rglob("*"))


async def test_document_endpoints_hide_storage_and_enforce_ownership(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    admin = await create_admin(db_session)
    owner = await create_customer(db_session)
    intruder = await create_customer(db_session)
    equipment = await create_equipment(db_session, owner.customer)
    document = EquipmentDocument(
        equipment_id=equipment.id,
        customer_id=owner.customer.id,
        manufacturer=equipment.manufacturer,
        model=equipment.model,
        title="Owner Guide",
        document_type=EquipmentDocumentType.MANUAL,
        storage_uri="documents/owner/guide.txt",
        mime_type="text/plain",
        file_size=4,
        original_filename="guide.txt",
        checksum="b" * 64,
        processing_status=DocumentProcessingStatus.READY,
        ready_revision=1,
        chunk_count=1,
        uploaded_by_id=admin.id,
    )
    db_session.add(document)
    await db_session.flush()
    chunk = DocumentChunk(
        document_id=document.id,
        equipment_id=equipment.id,
        customer_id=owner.customer.id,
        ingestion_revision=1,
        chunk_index=0,
        content="Owner guide content.",
        chunk_metadata={},
        embedding=[0.0] * 768,
        embedding_model="fake",
        is_active=True,
    )
    db_session.add(chunk)
    await db_session.flush()

    app.dependency_overrides[get_document_storage] = lambda: storage
    async with api_client(db_session, actor_for(owner)) as client:
        own_response = await client.get(f"{PREFIX}/documents/{document.id}")
    assert own_response.status_code == 200
    assert "storage_uri" not in own_response.json()

    async with api_client(db_session, actor_for(intruder)) as client:
        forbidden = await client.get(f"{PREFIX}/documents/{document.id}")
    assert forbidden.status_code == 404

    async with api_client(db_session, actor_for(owner)) as client:
        deleted = await client.delete(f"{PREFIX}/documents/{document.id}")
    assert deleted.status_code == 204
    remaining_chunks = (
        await db_session.scalars(
            select(DocumentChunk).where(
                DocumentChunk.document_id == document.id
            )
        )
    ).all()
    assert remaining_chunks == []
    assert await db_session.get(EquipmentDocument, document.id) is None


async def test_upload_rejects_oversized_http_body(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    monkeypatch.setattr(settings, "max_request_body_bytes", 512)
    monkeypatch.setattr(settings, "document_max_file_size_bytes", 128)
    monkeypatch.setattr(settings, "document_multipart_overhead_bytes", 1)

    async with api_client(db_session, actor_for(admin)) as client:
        response = await client.post(
            f"{PREFIX}/equipment/{equipment.id}/documents",
            data={"title": "Oversized"},
            files={
                "file": (
                    "manual.txt",
                    b"x" * 2_048,
                    "text/plain",
                )
            },
        )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"


async def test_reprocess_endpoint_requires_stored_file(
    db_session: AsyncSession,
) -> None:
    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    document = EquipmentDocument(
        equipment_id=equipment.id,
        customer_id=customer.customer.id,
        manufacturer=equipment.manufacturer,
        model=equipment.model,
        title="Metadata Only",
        processing_status=DocumentProcessingStatus.FAILED,
        uploaded_by_id=admin.id,
    )
    db_session.add(document)
    await db_session.flush()

    async with api_client(
        db_session,
        ActorContext(user_id=admin.id, role=UserRole.ADMIN),
    ) as client:
        response = await client.post(
            f"{PREFIX}/documents/{document.id}/reprocess"
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "domain_validation_error"
