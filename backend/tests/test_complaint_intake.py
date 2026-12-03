from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.complaint import Complaint
from app.models.enums import ComplaintStatus, OutboxEventStatus
from app.models.outbox import OutboxEvent
from app.schemas.chat import ChatRequest
from app.schemas.complaint_intake import (
    ComplaintDraft,
    ComplaintDraftUpdate,
    ComplaintIntakeAnalysis,
    ComplaintIntakeState,
    ComplaintIntakeStatus,
)
from app.services.agent.chat import send_chat_message
from app.services.agent.intake_tools import build_intake_tools
from app.services.complaints.intake import (
    load_intake_state,
    submit_confirmed_intake,
)
from app.services.notifications.contracts import OutboxEventType
from app.services.shared.authorization import AccessDeniedError
from tests.agent_support import (
    ScriptedChatModel,
    invoke_tool,
    text_message,
    tool_call,
)
from tests.intake_support import (
    FakeIntakeAnalyzer,
    make_intake_state,
    seed_intake_state,
)
from tests.support import (
    actor_for,
    create_conversation,
    create_customer,
    create_equipment,
    create_technician,
)


def _complete_analysis(
    equipment_id: uuid.UUID,
    *,
    problem_description: str = "Inverter stopped producing power.",
    customer_confirmed: bool = False,
) -> ComplaintIntakeAnalysis:
    return ComplaintIntakeAnalysis(
        complaint_reported=True,
        customer_confirmed=customer_confirmed,
        draft=ComplaintDraftUpdate(
            equipment_id=equipment_id,
            problem_description=problem_description,
            symptoms=["no power output"],
            error_codes=["E02"],
            started_at_description="yesterday",
            operational_condition="not generating electricity",
            confirmed_fields=["equipment_id", "problem_description"],
        ),
    )


async def _count(session: AsyncSession, model: type) -> int:
    return int(
        await session.scalar(select(func.count()).select_from(model)) or 0
    )


def test_draft_rejects_unknown_field_names() -> None:
    with pytest.raises(ValidationError):
        ComplaintDraft(
            problem_description="Inverter fault",
            confirmed_fields=["approval_status"],
        )


def test_draft_rejects_conflicting_field_states() -> None:
    with pytest.raises(ValidationError):
        ComplaintDraft(
            problem_description="Inverter fault",
            confirmed_fields=["problem_description"],
            uncertain_fields=["problem_description"],
        )


def test_intake_state_rejects_confirmation_for_another_version() -> None:
    state = make_intake_state(equipment_id=uuid.uuid4(), version=1)
    payload = state.model_dump(mode="json")
    payload["confirmation"]["draft_version"] = 2
    with pytest.raises(ValidationError):
        ComplaintIntakeState.model_validate(payload)


def test_intake_state_requires_consistent_missing_fields() -> None:
    state = make_intake_state(
        equipment_id=None,
        status=ComplaintIntakeStatus.COLLECTING_INFORMATION,
        confirmed=False,
        version=1,
    )
    payload = state.model_dump(mode="json")
    payload["missing_fields"] = []
    with pytest.raises(ValidationError):
        ComplaintIntakeState.model_validate(payload)


def test_analysis_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        ComplaintIntakeAnalysis.model_validate(
            {
                "complaint_reported": True,
                "approval_status": "approved",
            }
        )


async def test_general_conversation_does_not_start_intake(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    conversation = await create_conversation(db_session, customer.customer)
    analyzer = FakeIntakeAnalyzer(
        [ComplaintIntakeAnalysis(complaint_reported=False)]
    )
    model = ScriptedChatModel(
        responses=[text_message("An inverter converts DC into AC power.")]
    )

    result = await send_chat_message(
        db_session,
        conversation.id,
        actor_for(customer),
        ChatRequest(content="What is a solar inverter?"),
        model=model,
        analyzer=analyzer,
    )

    assert load_intake_state(conversation) is None
    assert result.metadata["complaint_intake"] == {
        "status": "not_started",
        "missing_fields": [],
        "submitted_complaint_id": None,
    }
    assert await _count(db_session, Complaint) == 0


async def test_complaint_report_starts_intake_and_extracts_draft(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    analyzer = FakeIntakeAnalyzer([_complete_analysis(equipment.id)])
    model = ScriptedChatModel(
        responses=[
            text_message(
                "I've captured the inverter problem. Please confirm the "
                "summary before I submit it."
            )
        ]
    )

    result = await send_chat_message(
        db_session,
        conversation.id,
        actor_for(customer),
        ChatRequest(
            content=(
                "My SolarEdge inverter stopped producing power yesterday. "
                "It shows E02 and is not generating electricity."
            )
        ),
        model=model,
        analyzer=analyzer,
    )

    state = load_intake_state(conversation)
    assert state is not None
    assert state.status is ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION
    assert state.missing_fields == []
    assert state.draft.version == 1
    assert state.draft.equipment_id == equipment.id
    assert state.draft.problem_description == (
        "Inverter stopped producing power."
    )
    assert state.draft.symptoms == ["no power output"]
    assert state.draft.error_codes == ["E02"]
    assert state.confirmation is None
    assert "equipment_id" in state.draft.confirmed_fields
    assert "problem_description" in state.draft.confirmed_fields
    assert result.metadata["complaint_intake"]["status"] == (
        "awaiting_customer_confirmation"
    )
    assert await _count(db_session, Complaint) == 0


async def test_missing_information_keeps_collecting(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    analyzer = FakeIntakeAnalyzer(
        [
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                draft=ComplaintDraftUpdate(
                    problem_description="The inverter is not working.",
                ),
            ),
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                draft=ComplaintDraftUpdate(equipment_id=equipment.id),
            ),
        ]
    )
    model = ScriptedChatModel(
        responses=[
            text_message("Which equipment is affected?"),
            text_message("Thanks, please confirm the summary."),
        ]
    )
    actor = actor_for(customer)

    first = await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="My inverter is not working."),
        model=model,
        analyzer=analyzer,
    )
    first_state = load_intake_state(conversation)
    assert first_state is not None
    assert first_state.status is ComplaintIntakeStatus.COLLECTING_INFORMATION
    assert first_state.missing_fields == ["equipment_id"]
    assert first_state.draft.version == 1
    assert first.metadata["complaint_intake"]["missing_fields"] == [
        "equipment_id"
    ]

    second = await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="It is the SolarEdge inverter."),
        model=model,
        analyzer=analyzer,
    )
    second_state = load_intake_state(conversation)
    assert second_state is not None
    assert second_state.status is (
        ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION
    )
    assert second_state.missing_fields == []
    assert second_state.draft.version == 2
    assert second_state.draft.equipment_id == equipment.id
    assert second_state.draft.problem_description == (
        "The inverter is not working."
    )
    assert second.metadata["complaint_intake"]["status"] == (
        "awaiting_customer_confirmation"
    )


async def test_ambiguous_equipment_is_not_confirmed(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    other_customer = await create_customer(db_session)
    other_equipment = await create_equipment(
        db_session,
        other_customer.customer,
    )
    conversation = await create_conversation(db_session, customer.customer)
    analyzer = FakeIntakeAnalyzer(
        [
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                draft=ComplaintDraftUpdate(
                    equipment_id=other_equipment.id,
                    problem_description="The inverter is not working.",
                ),
            )
        ]
    )
    model = ScriptedChatModel(
        responses=[text_message("Which of your systems is affected?")]
    )

    await send_chat_message(
        db_session,
        conversation.id,
        actor_for(customer),
        ChatRequest(content="The inverter is not working."),
        model=model,
        analyzer=analyzer,
    )

    state = load_intake_state(conversation)
    assert state is not None
    assert state.draft.equipment_id is None
    assert state.status is ComplaintIntakeStatus.COLLECTING_INFORMATION
    assert state.missing_fields == ["equipment_id"]
    assert "equipment_id" in state.draft.uncertain_fields
    assert "equipment_id" not in state.draft.confirmed_fields


async def test_uncertain_required_field_keeps_intake_incomplete(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    analyzer = FakeIntakeAnalyzer(
        [
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                draft=ComplaintDraftUpdate(
                    equipment_id=equipment.id,
                    problem_description="The inverter is not working.",
                    uncertain_fields=["equipment_id"],
                ),
            )
        ]
    )
    model = ScriptedChatModel(
        responses=[text_message("Which equipment is affected?")]
    )

    await send_chat_message(
        db_session,
        conversation.id,
        actor_for(customer),
        ChatRequest(content="I think my inverter is not working."),
        model=model,
        analyzer=analyzer,
    )

    state = load_intake_state(conversation)
    assert state is not None
    assert state.status is ComplaintIntakeStatus.COLLECTING_INFORMATION
    assert state.missing_fields == ["equipment_id"]
    assert "equipment_id" in state.draft.uncertain_fields


async def test_explicit_confirmation_is_recorded(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    analyzer = FakeIntakeAnalyzer(
        [
            _complete_analysis(equipment.id),
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                customer_confirmed=True,
            ),
        ]
    )
    model = ScriptedChatModel(
        responses=[
            text_message("Please confirm the summary."),
            text_message("Confirmed. Would you like me to submit it?"),
        ]
    )
    actor = actor_for(customer)

    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="My inverter stopped working."),
        model=model,
        analyzer=analyzer,
    )
    first_state = load_intake_state(conversation)
    assert first_state is not None
    assert first_state.confirmation is None

    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="Yes, that is correct."),
        model=model,
        analyzer=analyzer,
    )
    state = load_intake_state(conversation)
    assert state is not None
    assert state.confirmation is not None
    assert state.confirmation.submission_id == state.submission_id
    assert state.confirmation.draft_version == state.draft.version
    assert await _count(db_session, Complaint) == 0


async def test_ambiguous_confirmation_does_not_record_confirmation(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    analyzer = FakeIntakeAnalyzer(
        [
            _complete_analysis(equipment.id),
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                customer_confirmed=False,
            ),
        ]
    )
    model = ScriptedChatModel(
        responses=[
            text_message("Please confirm the summary."),
            text_message("Take your time. Let me know what you decide."),
        ]
    )
    actor = actor_for(customer)

    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="My inverter stopped working."),
        model=model,
        analyzer=analyzer,
    )
    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="Maybe, let me think about it."),
        model=model,
        analyzer=analyzer,
    )

    state = load_intake_state(conversation)
    assert state is not None
    assert state.confirmation is None
    assert await _count(db_session, Complaint) == 0


async def test_correction_invalidates_confirmation_and_increments_version(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    analyzer = FakeIntakeAnalyzer(
        [
            _complete_analysis(equipment.id),
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                customer_confirmed=True,
            ),
            ComplaintIntakeAnalysis(
                complaint_reported=True,
                draft=ComplaintDraftUpdate(
                    problem_description="The inverter is overheating.",
                ),
            ),
        ]
    )
    model = ScriptedChatModel(
        responses=[
            text_message("Please confirm the summary."),
            text_message("Confirmed."),
            text_message("I've updated the summary. Please confirm again."),
        ]
    )
    actor = actor_for(customer)

    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="My inverter stopped working."),
        model=model,
        analyzer=analyzer,
    )
    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="Yes, that is correct."),
        model=model,
        analyzer=analyzer,
    )
    confirmed = load_intake_state(conversation)
    assert confirmed is not None
    assert confirmed.confirmation is not None

    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="Actually, it is overheating."),
        model=model,
        analyzer=analyzer,
    )

    state = load_intake_state(conversation)
    assert state is not None
    assert state.status is ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION
    assert state.draft.version == 2
    assert state.draft.problem_description == "The inverter is overheating."
    assert state.confirmation is None


async def test_cancellation_stops_intake(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    analyzer = FakeIntakeAnalyzer(
        [
            _complete_analysis(equipment.id),
            ComplaintIntakeAnalysis(cancellation_requested=True),
        ]
    )
    model = ScriptedChatModel(
        responses=[
            text_message("Please confirm the summary."),
            text_message("I've cancelled the complaint intake."),
        ]
    )
    actor = actor_for(customer)

    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="My inverter stopped working."),
        model=model,
        analyzer=analyzer,
    )
    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="Forget it, cancel that."),
        model=model,
        analyzer=analyzer,
    )

    state = load_intake_state(conversation)
    assert state is not None
    assert state.status is ComplaintIntakeStatus.CANCELLED
    assert state.confirmation is None
    assert await _count(db_session, Complaint) == 0


async def test_agent_submits_confirmed_intake_and_is_idempotent(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    actor = actor_for(customer)

    first_analyzer = FakeIntakeAnalyzer([_complete_analysis(equipment.id)])
    first_model = ScriptedChatModel(
        responses=[text_message("Please confirm the summary.")]
    )
    await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="My inverter stopped working."),
        model=first_model,
        analyzer=first_analyzer,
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
    result = await send_chat_message(
        db_session,
        conversation.id,
        actor,
        ChatRequest(content="Yes, submit it."),
        model=second_model,
        analyzer=second_analyzer,
    )

    state = load_intake_state(conversation)
    assert state is not None
    assert state.status is ComplaintIntakeStatus.SUBMITTED
    assert state.submitted_complaint_id is not None
    assert result.metadata["complaint_intake"]["status"] == "submitted"
    assert result.metadata["complaint_intake"]["submitted_complaint_id"] == (
        str(state.submitted_complaint_id)
    )

    complaints = (
        await db_session.scalars(select(Complaint))
    ).all()
    assert len(complaints) == 1
    complaint = complaints[0]
    assert complaint.status is ComplaintStatus.PENDING_APPROVAL
    assert complaint.equipment_id == equipment.id
    assert complaint.origin_conversation_id == conversation.id
    assert complaint.submission_key == str(pending.submission_id)
    assert complaint.reported_symptoms == ["no power output"]
    assert complaint.reported_error_code == "E02"
    assert "Inverter stopped producing power." in complaint.description

    events = (
        await db_session.scalars(
            select(OutboxEvent).where(
                OutboxEvent.aggregate_id == complaint.id,
            )
        )
    ).all()
    assert len(events) == 1
    assert events[0].event_type == OutboxEventType.COMPLAINT_SUBMITTED.value
    assert events[0].status is OutboxEventStatus.PENDING

    tools = build_intake_tools(db_session, actor, conversation.id)
    replay = await invoke_tool(
        tools,
        "submit_complaint",
        {
            "submission_id": str(pending.submission_id),
            "draft_version": pending.draft.version,
        },
    )
    assert replay["status"] == "submitted"
    assert replay["complaint_id"] == str(complaint.id)
    assert await _count(db_session, Complaint) == 1
    assert await _count(db_session, OutboxEvent) == 1


async def test_submission_without_confirmation_is_rejected(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    state = make_intake_state(equipment_id=equipment.id, confirmed=False)
    seed_intake_state(conversation, state)
    await db_session.flush()

    tools = build_intake_tools(db_session, actor_for(customer), conversation.id)
    result = await invoke_tool(
        tools,
        "submit_complaint",
        {
            "submission_id": str(state.submission_id),
            "draft_version": state.draft.version,
        },
    )

    assert result["error"]["code"] == "forbidden"
    assert await _count(db_session, Complaint) == 0
    assert await _count(db_session, OutboxEvent) == 0


async def test_submission_with_stale_version_is_rejected(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    state = make_intake_state(equipment_id=equipment.id, version=1)
    seed_intake_state(conversation, state)
    await db_session.flush()

    tools = build_intake_tools(db_session, actor_for(customer), conversation.id)
    result = await invoke_tool(
        tools,
        "submit_complaint",
        {
            "submission_id": str(state.submission_id),
            "draft_version": 2,
        },
    )

    assert result["error"]["code"] == "conflict"
    assert await _count(db_session, Complaint) == 0


async def test_submission_revalidates_equipment_ownership(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    other_customer = await create_customer(db_session)
    other_equipment = await create_equipment(
        db_session,
        other_customer.customer,
    )
    conversation = await create_conversation(db_session, customer.customer)
    state = make_intake_state(equipment_id=other_equipment.id)
    seed_intake_state(conversation, state)
    await db_session.flush()

    tools = build_intake_tools(db_session, actor_for(customer), conversation.id)
    result = await invoke_tool(
        tools,
        "submit_complaint",
        {
            "submission_id": str(state.submission_id),
            "draft_version": state.draft.version,
        },
    )

    assert result["error"]["code"] == "not_found"
    assert await _count(db_session, Complaint) == 0


async def test_submission_is_not_available_to_technicians(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    technician = await create_technician(db_session)
    state = make_intake_state(equipment_id=equipment.id)
    seed_intake_state(conversation, state)
    await db_session.flush()

    tools = build_intake_tools(
        db_session,
        actor_for(technician),
        conversation.id,
    )
    result = await invoke_tool(
        tools,
        "submit_complaint",
        {
            "submission_id": str(state.submission_id),
            "draft_version": state.draft.version,
        },
    )

    assert result["error"]["code"] == "not_available"
    assert await _count(db_session, Complaint) == 0


async def test_submit_confirmed_intake_rejects_other_customer(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    other_customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    conversation = await create_conversation(db_session, customer.customer)
    state = make_intake_state(equipment_id=equipment.id)
    seed_intake_state(conversation, state)
    await db_session.flush()

    with pytest.raises(AccessDeniedError):
        await submit_confirmed_intake(
            db_session,
            conversation,
            actor_for(other_customer),
            submission_id=state.submission_id,
            draft_version=state.draft.version,
        )
    assert await _count(db_session, Complaint) == 0
