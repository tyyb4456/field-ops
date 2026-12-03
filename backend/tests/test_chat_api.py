from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import get_actor_context
from app.core.config import settings
from app.db.session import get_db_session
from app.main import app
from app.models.enums import EquipmentDocumentType
from app.schemas.complaint_intake import (
    ComplaintDraftUpdate,
    ComplaintIntakeAnalysis,
)
from app.services.agent.intake_analyzer import (
    ComplaintIntakeAnalyzer,
    get_intake_analyzer,
)
from app.services.agent.llm import get_chat_model
from app.services.complaints.intake import load_intake_state
from app.services.rag import retrieval as retrieval_module
from tests.agent_support import (
    ScriptedChatModel,
    create_ready_document,
    fake_embeddings,
    text_message,
    tool_call,
)
from tests.intake_support import FakeIntakeAnalyzer
from tests.support import (
    actor_for,
    create_admin,
    create_conversation,
    create_customer,
    create_equipment,
)

PREFIX = settings.api_v1_prefix


@pytest.fixture(autouse=True)
def deterministic_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        retrieval_module,
        "get_embedding_service",
        fake_embeddings,
    )


@asynccontextmanager
async def chat_client(
    session: AsyncSession,
    actor,
    model: ScriptedChatModel,
    analyzer: ComplaintIntakeAnalyzer | None = None,
) -> AsyncIterator[AsyncClient]:
    async def override_db_session() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_db_session] = override_db_session
    app.dependency_overrides[get_actor_context] = lambda: actor
    app.dependency_overrides[get_chat_model] = lambda: model
    app.dependency_overrides[get_intake_analyzer] = lambda: analyzer
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def test_chat_endpoint_returns_grounded_answer_and_sources(
    db_session: AsyncSession,
) -> None:
    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    document, chunk = await create_ready_document(
        db_session,
        admin=admin,
        customer=customer,
        equipment=equipment,
        title="SolarMax service manual",
        content="Error E02 indicates a grid voltage fault.",
        document_type=EquipmentDocumentType.MANUAL,
        page_start=7,
        page_end=7,
    )
    conversation = await create_conversation(db_session, customer.customer)
    model = ScriptedChatModel(
        responses=[
            tool_call(
                "search_equipment_knowledge",
                {"query": "error E02", "equipment_id": str(equipment.id)},
            ),
            text_message(
                "The manual states E02 is a grid voltage fault "
                "(SolarMax service manual, page 7)."
            ),
        ]
    )

    async with chat_client(db_session, actor_for(customer), model) as client:
        response = await client.post(
            f"{PREFIX}/conversations/{conversation.id}/chat",
            json={"content": "What does error E02 mean?"},
        )
        messages_response = await client.get(
            f"{PREFIX}/conversations/{conversation.id}/messages"
        )

    assert response.status_code == 201
    body = response.json()
    assert body["conversation_id"] == str(conversation.id)
    assert body["answer"].startswith("The manual states")
    assert body["metadata"]["tool_calls"] == 1
    assert body["metadata"]["idempotent_replay"] is False
    assert body["sources"] == [
        {
            "document_id": str(document.id),
            "document_title": "SolarMax service manual",
            "equipment_id": str(equipment.id),
            "document_type": EquipmentDocumentType.MANUAL.value,
            "page_start": 7,
            "page_end": 7,
            "chunk_id": str(chunk.id),
            "chunk_index": 0,
            "similarity_score": body["sources"][0]["similarity_score"],
        }
    ]

    assert messages_response.status_code == 200
    messages_body = messages_response.json()
    assert messages_body["total"] == 2
    assert messages_body["items"][1]["sender_type"] == "ai_agent"


async def test_chat_endpoint_replays_idempotent_request(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    conversation = await create_conversation(db_session, customer.customer)
    model = ScriptedChatModel(responses=[text_message("Hello!")])

    async with chat_client(db_session, actor_for(customer), model) as client:
        first = await client.post(
            f"{PREFIX}/conversations/{conversation.id}/chat",
            json={"content": "Hi", "client_request_id": "req-1"},
        )
        second = await client.post(
            f"{PREFIX}/conversations/{conversation.id}/chat",
            json={"content": "Hi", "client_request_id": "req-1"},
        )
        messages_response = await client.get(
            f"{PREFIX}/conversations/{conversation.id}/messages"
        )

    assert first.status_code == 201
    assert second.status_code == 201
    first_body = first.json()
    second_body = second.json()
    assert first_body["user_message_id"] == second_body["user_message_id"]
    assert (
        first_body["assistant_message_id"]
        == second_body["assistant_message_id"]
    )
    assert second_body["metadata"]["idempotent_replay"] is True
    assert len(model.calls) == 1
    assert messages_response.json()["total"] == 2


async def test_chat_endpoint_hides_other_customers_conversation(
    db_session: AsyncSession,
) -> None:
    owner = await create_customer(db_session)
    intruder = await create_customer(db_session)
    conversation = await create_conversation(db_session, owner.customer)
    model = ScriptedChatModel(responses=[text_message("Should not run")])

    async with chat_client(db_session, actor_for(intruder), model) as client:
        response = await client.post(
            f"{PREFIX}/conversations/{conversation.id}/chat",
            json={"content": "Hello"},
        )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert model.calls == []


async def test_chat_endpoint_rejects_blank_content(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    conversation = await create_conversation(db_session, customer.customer)
    model = ScriptedChatModel(responses=[text_message("Should not run")])

    async with chat_client(db_session, actor_for(customer), model) as client:
        response = await client.post(
            f"{PREFIX}/conversations/{conversation.id}/chat",
            json={"content": "   "},
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert model.calls == []


async def test_chat_endpoint_maps_provider_failure_to_502(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    conversation = await create_conversation(db_session, customer.customer)
    model = ScriptedChatModel(
        responses=[text_message("unused")],
        error=RuntimeError("provider failure"),
    )

    async with chat_client(db_session, actor_for(customer), model) as client:
        response = await client.post(
            f"{PREFIX}/conversations/{conversation.id}/chat",
            json={"content": "Hello"},
        )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "agent_unavailable"


async def test_chat_endpoint_exposes_and_submits_complaint_intake(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    actor = actor_for(customer)

    first_analyzer = FakeIntakeAnalyzer(
        [
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                draft=ComplaintDraftUpdate(
                    equipment_id=equipment.id,
                    problem_description="The inverter stopped producing power.",
                    symptoms=["no power output"],
                    error_codes=["E02"],
                    confirmed_fields=["equipment_id", "problem_description"],
                ),
            )
        ]
    )
    first_model = ScriptedChatModel(
        responses=[text_message("Please confirm the complaint summary.")]
    )
    async with chat_client(
        db_session,
        actor,
        first_model,
        analyzer=first_analyzer,
    ) as client:
        first = await client.post(
            f"{PREFIX}/conversations/{conversation.id}/chat",
            json={"content": "My inverter stopped producing power."},
        )

    assert first.status_code == 201
    assert first.json()["metadata"]["complaint_intake"]["status"] == (
        "awaiting_customer_confirmation"
    )
    pending = load_intake_state(conversation)
    assert pending is not None

    second_analyzer = FakeIntakeAnalyzer(
        [
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                customer_confirmed=True,
            )
        ]
    )
    second_model = ScriptedChatModel(
        responses=[
            tool_call(
                "submit_complaint",
                {
                    "submission_id": str(pending.submission_id),
                    "draft_version": pending.draft.version,
                },
            ),
            text_message("Your complaint has been submitted for review."),
        ]
    )
    async with chat_client(
        db_session,
        actor,
        second_model,
        analyzer=second_analyzer,
    ) as client:
        second = await client.post(
            f"{PREFIX}/conversations/{conversation.id}/chat",
            json={"content": "Yes, submit it."},
        )

    assert second.status_code == 201
    body = second.json()
    assert body["metadata"]["complaint_intake"]["status"] == "submitted"
    submitted_id = body["metadata"]["complaint_intake"][
        "submitted_complaint_id"
    ]
    assert submitted_id is not None
    assert body["answer"] == (
        "Your complaint has been submitted for review."
    )
    state = load_intake_state(conversation)
    assert state is not None
    assert state.submitted_complaint_id is not None
    assert str(state.submitted_complaint_id) == submitted_id
