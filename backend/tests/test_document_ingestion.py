from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.models.document_chunk import DocumentChunk
from app.models.enums import (
    DocumentProcessingStatus,
    OutboxEventStatus,
    UserRole,
)
from app.models.equipment_document import EquipmentDocument
from app.models.outbox import OutboxEvent
from app.schemas.equipment_document import EquipmentDocumentUpload
from app.services.equipment_documents import (
    equipment_documents as document_service,
)
from app.services.notifications.contracts import OutboxEventType
from app.services.outbox.processor import process_event
from app.services.rag import ingestion as ingestion_module
from app.services.rag.embeddings import (
    DeterministicEmbeddingProvider,
    EmbeddingService,
)
from app.services.shared.actor import ActorContext
from app.services.storage.local import LocalFileStorage
from tests.outbox_support import claim_all
from tests.rag_support import minimal_pdf
from tests.support import actor_for, create_admin, create_customer, create_equipment


def fake_embedding_service() -> EmbeddingService:
    return EmbeddingService(
        DeterministicEmbeddingProvider(dimensions=768),
        batch_size=4,
        timeout_seconds=5,
        max_retries=0,
    )


async def _stream(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), 7):
        yield data[start : start + 7]


async def _seed_uploaded_document(
    session_factory: async_sessionmaker[AsyncSession],
    storage: LocalFileStorage,
    *,
    title: str | None = None,
    content: bytes = b"Battery reset procedure for the SolarEdge inverter.",
    filename: str = "manual.txt",
    content_type: str = "text/plain",
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    async with session_factory() as session:
        admin = await create_admin(session)
        customer = await create_customer(session)
        equipment = await create_equipment(session, customer.customer)
        document = await document_service.upload_document(
            session,
            actor_for(admin),
            equipment.id,
            EquipmentDocumentUpload(
                title=title or f"Inverter Manual {uuid.uuid4().hex[:8]}"
            ),
            filename=filename,
            declared_content_type=content_type,
            chunks=_stream(content),
            storage=storage,
            max_file_size_bytes=1024 * 1024,
        )
        await session.commit()
        event = await session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.aggregate_id == document.id,
                OutboxEvent.event_type
                == OutboxEventType.DOCUMENT_INGEST_REQUESTED.value,
            )
        )
        assert event is not None
        return admin.id, customer.customer.id, equipment.id, event.id


async def _process(
    session_factory: async_sessionmaker[AsyncSession],
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    event_id: uuid.UUID,
    *,
    embeddings: EmbeddingService | None = None,
) -> str:
    monkeypatch.setattr(
        ingestion_module,
        "get_document_storage",
        lambda: storage,
    )
    monkeypatch.setattr(
        ingestion_module,
        "get_embedding_service",
        lambda: embeddings or fake_embedding_service(),
    )
    claims = await claim_all(session_factory)
    claimed_id, token = next(item for item in claims if item[0] == event_id)
    outcome = await process_event(session_factory, claimed_id, token)
    return outcome.status


@pytest.fixture()
async def ingestion_session_factory(
    fresh_migrated_database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        fresh_migrated_database_url,
        poolclass=NullPool,
    )
    factory = async_sessionmaker(
        engine,
        expire_on_commit=False,
        autoflush=False,
    )
    try:
        yield factory
    finally:
        await engine.dispose()


async def test_txt_upload_is_stored_and_ingested(
    ingestion_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    _, customer_id, equipment_id, event_id = await _seed_uploaded_document(
        ingestion_session_factory,
        storage,
    )

    outcome = await _process(
        ingestion_session_factory,
        storage,
        monkeypatch,
        event_id,
    )
    assert outcome == "processed"

    async with ingestion_session_factory() as session:
        document = await session.scalar(
            select(EquipmentDocument).where(
                EquipmentDocument.customer_id == customer_id,
                EquipmentDocument.equipment_id == equipment_id,
            )
        )
        assert document is not None
        assert document.processing_status is DocumentProcessingStatus.READY
        assert document.ready_revision == 1
        assert document.chunk_count > 0
        assert document.processed_at is not None
        assert document.processing_attempts == 1
        chunks = (
            await session.scalars(
                select(DocumentChunk)
                .where(DocumentChunk.document_id == document.id)
                .order_by(DocumentChunk.chunk_index)
            )
        ).all()
        assert len(chunks) == document.chunk_count
        assert all(chunk.ingestion_revision == 1 for chunk in chunks)
        assert all(chunk.is_active for chunk in chunks)
        assert all(len(chunk.embedding) == 768 for chunk in chunks)
        assert all(
            "battery reset" in chunk.content.lower() for chunk in chunks
        )
        event = await session.get(OutboxEvent, event_id)
        assert event is not None
        assert event.status is OutboxEventStatus.PROCESSED
        assert event.attempt_count == 1


async def test_pdf_upload_is_ingested_with_page_references(
    ingestion_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    _, customer_id, equipment_id, event_id = await _seed_uploaded_document(
        ingestion_session_factory,
        storage,
        content=minimal_pdf("Battery reset procedure for the PDF inverter."),
        filename="manual.pdf",
        content_type="application/pdf",
    )

    assert (
        await _process(ingestion_session_factory, storage, monkeypatch, event_id)
        == "processed"
    )

    async with ingestion_session_factory() as session:
        document = await session.scalar(
            select(EquipmentDocument).where(
                EquipmentDocument.customer_id == customer_id,
                EquipmentDocument.equipment_id == equipment_id,
            )
        )
        assert document is not None
        chunks = (
            await session.scalars(
                select(DocumentChunk).where(
                    DocumentChunk.document_id == document.id
                )
            )
        ).all()
        assert chunks
        assert all(chunk.page_start == 1 for chunk in chunks)
        assert all(chunk.page_end == 1 for chunk in chunks)
        assert "battery reset" in chunks[0].content.lower()


async def test_duplicate_ingestion_claim_does_not_duplicate_chunks(
    ingestion_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    _, _, _, event_id = await _seed_uploaded_document(
        ingestion_session_factory,
        storage,
    )

    assert (
        await _process(ingestion_session_factory, storage, monkeypatch, event_id)
        == "processed"
    )

    async with ingestion_session_factory() as session:
        event = await session.get(OutboxEvent, event_id)
        assert event is not None
        assert event.claim_token is None
        document_id = event.aggregate_id
        chunks = (
            await session.scalars(
                select(DocumentChunk).where(
                    DocumentChunk.document_id == document_id
                )
            )
        ).all()
        assert len(chunks) == 1


async def test_checksum_failure_marks_document_failed(
    ingestion_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    _, _, _, event_id = await _seed_uploaded_document(
        ingestion_session_factory,
        storage,
    )

    async with ingestion_session_factory() as session:
        event = await session.get(OutboxEvent, event_id)
        assert event is not None
        document = await session.get(EquipmentDocument, event.aggregate_id)
        assert document is not None
        storage_key = document.storage_uri
        assert storage_key is not None
        storage_path = storage.root.joinpath(*storage_key.split("/"))
        storage_path.write_bytes(b"tampered")

    outcome = await _process(
        ingestion_session_factory,
        storage,
        monkeypatch,
        event_id,
    )
    assert outcome == "dead"

    async with ingestion_session_factory() as session:
        event = await session.get(OutboxEvent, event_id)
        assert event is not None
        assert event.status is OutboxEventStatus.DEAD
        document = await session.get(EquipmentDocument, event.aggregate_id)
        assert document is not None
        assert document.processing_status is DocumentProcessingStatus.FAILED
        assert "integrity check" in (document.processing_error or "").lower()
        assert str(storage.root) not in (document.processing_error or "")


async def test_reprocessing_replaces_chunks(
    ingestion_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = LocalFileStorage(tmp_path / "documents")
    admin_id, _, _, first_event_id = await _seed_uploaded_document(
        ingestion_session_factory,
        storage,
    )
    assert (
        await _process(
            ingestion_session_factory,
            storage,
            monkeypatch,
            first_event_id,
        )
        == "processed"
    )

    async with ingestion_session_factory() as session:
        document = await session.scalar(
            select(EquipmentDocument).where(
                EquipmentDocument.uploaded_by_id == admin_id
            )
        )
        assert document is not None
        assert document.ready_revision == 1
        old_chunk_ids = set(
            (
                await session.scalars(
                    select(DocumentChunk.id).where(
                        DocumentChunk.document_id == document.id
                    )
                )
            ).all()
        )
        admin = ActorContext(user_id=admin_id, role=UserRole.ADMIN)
        await document_service.request_reprocessing(
            session,
            document,
            admin,
        )
        await session.commit()
        second_event_id = await session.scalar(
            select(OutboxEvent.id).where(
                OutboxEvent.aggregate_id == document.id,
                OutboxEvent.event_type
                == OutboxEventType.DOCUMENT_INGEST_REQUESTED.value,
                OutboxEvent.id != first_event_id,
            )
        )
        assert second_event_id is not None

    assert (
        await _process(
            ingestion_session_factory,
            storage,
            monkeypatch,
            second_event_id,
        )
        == "processed"
    )

    async with ingestion_session_factory() as session:
        document = await session.scalar(
            select(EquipmentDocument).where(
                EquipmentDocument.uploaded_by_id == admin_id
            )
        )
        assert document is not None
        assert document.ready_revision == 2
        chunks = (
            await session.scalars(
                select(DocumentChunk).where(
                    DocumentChunk.document_id == document.id
                )
            )
        ).all()
        assert len(chunks) == document.chunk_count
        assert {chunk.ingestion_revision for chunk in chunks} == {2}
        assert {chunk.id for chunk in chunks}.isdisjoint(old_chunk_ids)
