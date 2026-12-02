from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import get_actor_context
from app.core.config import settings
from app.models.document_chunk import DocumentChunk
from app.models.enums import (
    ComplaintStatus,
    DocumentProcessingStatus,
    EquipmentDocumentType,
    TechnicianAssignmentStatus,
    WorkOrderStatus,
)
from app.models.equipment import Equipment
from app.models.equipment_document import EquipmentDocument
from app.models.user import User
from app.services.rag import retrieval as retrieval_module
from app.services.rag.embeddings import (
    DeterministicEmbeddingProvider,
    EmbeddingService,
)
from app.services.rag.retrieval import search_document_chunks
from app.services.shared.authorization import AccessDeniedError
from tests.support import (
    actor_for,
    create_admin,
    create_assignment,
    create_complaint,
    create_customer,
    create_equipment,
    create_technician,
    create_work_order,
)


def fake_embeddings() -> EmbeddingService:
    return EmbeddingService(
        DeterministicEmbeddingProvider(dimensions=768),
        batch_size=8,
        timeout_seconds=5,
        max_retries=0,
    )


async def _ready_document(
    session: AsyncSession,
    *,
    admin: User,
    customer: User,
    equipment: Equipment,
    title: str,
    content: str,
    document_type: EquipmentDocumentType = EquipmentDocumentType.MANUAL,
    active: bool = True,
    extra_chunks: list[tuple[str, bool, int]] | None = None,
) -> tuple[EquipmentDocument, list[DocumentChunk]]:
    embeddings = fake_embeddings()
    document = EquipmentDocument(
        equipment_id=equipment.id,
        customer_id=customer.customer.id,
        manufacturer=equipment.manufacturer,
        model=equipment.model,
        title=title,
        document_type=document_type,
        storage_uri=f"documents/{uuid.uuid4()}/{uuid.uuid4().hex}.txt",
        mime_type="text/plain",
        file_size=len(content),
        original_filename=f"{uuid.uuid4().hex}.txt",
        checksum="a" * 64,
        ingestion_revision=1,
        ready_revision=1,
        chunk_count=1 + len(extra_chunks or []),
        processing_status=DocumentProcessingStatus.READY,
        uploaded_by_id=admin.id,
    )
    session.add(document)
    await session.flush()

    chunk_specs = [(content, active, 1)]
    for index, (extra_content, extra_active, revision) in enumerate(
        extra_chunks or [],
        start=1,
    ):
        chunk_specs.append((extra_content, extra_active, revision))
    vectors = await embeddings.embed_documents(
        [spec[0] for spec in chunk_specs]
    )
    chunks: list[DocumentChunk] = []
    for index, ((chunk_content, is_active, revision), vector) in enumerate(
        zip(chunk_specs, vectors, strict=True)
    ):
        chunk = DocumentChunk(
            document_id=document.id,
            equipment_id=equipment.id,
            customer_id=customer.customer.id,
            ingestion_revision=revision,
            chunk_index=index,
            content=chunk_content,
            page_start=1,
            page_end=1,
            chunk_metadata={"title": title},
            embedding=vector,
            embedding_model=embeddings.model_name,
            is_active=is_active,
        )
        session.add(chunk)
        chunks.append(chunk)
    await session.flush()
    return document, chunks


async def test_retrieval_is_scoped_by_customer_and_equipment(
    db_session: AsyncSession,
) -> None:
    admin = await create_admin(db_session)
    customer_a = await create_customer(db_session)
    customer_b = await create_customer(db_session)
    equipment_a = await create_equipment(db_session, customer_a.customer)
    equipment_b = await create_equipment(
        db_session,
        customer_b.customer,
        manufacturer="Fronius",
        model="Symo",
    )
    document_a, chunks_a = await _ready_document(
        db_session,
        admin=admin,
        customer=customer_a,
        equipment=equipment_a,
        title="Battery reset guide",
        content="Battery reset procedure for the inverter.",
    )
    document_b, chunks_b = await _ready_document(
        db_session,
        admin=admin,
        customer=customer_b,
        equipment=equipment_b,
        title="Torque specification",
        content="Panel torque specification for mounting rails.",
    )
    embeddings = fake_embeddings()

    results_a = await search_document_chunks(
        db_session,
        actor_for(customer_a),
        "battery reset",
        embedding_service=embeddings,
    )
    assert [result.document_id for result in results_a] == [document_a.id]
    assert results_a[0].chunk_id == chunks_a[0].id

    results_b = await search_document_chunks(
        db_session,
        actor_for(customer_b),
        "battery reset",
        embedding_service=embeddings,
    )
    assert [result.document_id for result in results_b] == [document_b.id]
    assert results_b[0].chunk_id == chunks_b[0].id

    with pytest.raises(AccessDeniedError):
        await search_document_chunks(
            db_session,
            actor_for(customer_a),
            "torque",
            equipment_id=equipment_b.id,
            embedding_service=embeddings,
        )


async def test_retrieval_excludes_inactive_and_stale_chunks(
    db_session: AsyncSession,
) -> None:
    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    document, chunks = await _ready_document(
        db_session,
        admin=admin,
        customer=customer,
        equipment=equipment,
        title="Inverter guide",
        content="Active battery reset procedure.",
        extra_chunks=[
            ("Inactive battery reset procedure.", False, 1),
            ("Stale battery reset procedure.", True, 0),
        ],
    )

    results = await search_document_chunks(
        db_session,
        actor_for(customer),
        "battery reset",
        embedding_service=fake_embeddings(),
    )
    assert [result.chunk_id for result in results] == [chunks[0].id]
    assert results[0].document_id == document.id
    assert 0.0 <= results[0].similarity_score <= 1.0


async def test_technician_retrieval_is_limited_to_assigned_equipment(
    db_session: AsyncSession,
) -> None:
    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    technician = await create_technician(db_session)
    document, _ = await _ready_document(
        db_session,
        admin=admin,
        customer=customer,
        equipment=equipment,
        title="Assigned equipment guide",
        content="Battery reset procedure.",
    )
    complaint = await create_complaint(
        db_session,
        customer.customer,
        equipment=equipment,
        status=ComplaintStatus.APPROVED,
        admin=admin,
    )
    work_order = await create_work_order(
        db_session,
        complaint,
        status=WorkOrderStatus.ASSIGNED,
        admin=admin,
    )
    await create_assignment(
        db_session,
        work_order,
        technician.technician,
        status=TechnicianAssignmentStatus.ACCEPTED,
    )

    results = await search_document_chunks(
        db_session,
        actor_for(technician),
        "battery reset",
        embedding_service=fake_embeddings(),
    )
    assert [result.document_id for result in results] == [document.id]

    other = await create_technician(db_session)
    other_results = await search_document_chunks(
        db_session,
        actor_for(other),
        "battery reset",
        embedding_service=fake_embeddings(),
    )
    assert other_results == []


async def test_retrieval_api_returns_authorized_evidence(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    document, _ = await _ready_document(
        db_session,
        admin=admin,
        customer=customer,
        equipment=equipment,
        title="Retrieval API guide",
        content="Battery reset procedure for the API.",
    )
    monkeypatch.setattr(
        retrieval_module,
        "get_embedding_service",
        fake_embeddings,
    )

    async def override_session():
        yield db_session

    app.dependency_overrides[get_actor_context] = lambda: actor_for(customer)
    from app.db.session import get_db_session

    app.dependency_overrides[get_db_session] = override_session
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            response = await client.post(
                f"{settings.api_v1_prefix}/retrieval/search",
                json={"query": "battery reset"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["document_id"] == str(document.id)
    assert "storage_uri" not in body["items"][0]
    assert "storage_key" not in body["items"][0]
