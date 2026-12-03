from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.complaint import Complaint
from app.models.conversation import Conversation
from app.models.enums import ComplaintStatus, Priority
from app.schemas.complaint import ComplaintCreate
from app.schemas.complaint_intake import (
    ComplaintConfirmation,
    ComplaintDraft,
    ComplaintDraftUpdate,
    ComplaintIntakeAnalysis,
    ComplaintIntakeState,
    ComplaintIntakeStatus,
)
from app.services.complaints import complaints as complaint_service
from app.services.shared.access import (
    ensure_equipment_owned_by,
    require_customer,
)
from app.services.shared.actor import ActorContext
from app.services.shared.authorization import AccessDeniedError
from app.services.shared.errors import (
    ConflictError,
    DomainValidationError,
    ForbiddenError,
    NotFoundError,
)
from app.services.shared.transactions import flush

INTAKE_METADATA_KEY = "complaint_intake"

_TERMINAL_STATUSES = {
    ComplaintIntakeStatus.SUBMITTED,
    ComplaintIntakeStatus.CANCELLED,
}

_TEXT_FIELDS = (
    "problem_description",
    "started_at_description",
    "operational_condition",
    "additional_details",
)
_LIST_FIELDS = ("symptoms", "error_codes")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def load_intake_state(
    conversation: Conversation,
) -> ComplaintIntakeState | None:
    """Load and validate intake state from the conversation metadata JSONB."""

    raw = (conversation.conversation_metadata or {}).get(INTAKE_METADATA_KEY)
    if raw is None:
        return None
    try:
        return ComplaintIntakeState.model_validate(raw)
    except ValidationError as exc:
        raise DomainValidationError(
            "The complaint intake state is invalid."
        ) from exc


def save_intake_state(
    conversation: Conversation,
    state: ComplaintIntakeState,
) -> None:
    """Persist validated state without committing the transaction."""

    metadata = dict(conversation.conversation_metadata or {})
    metadata[INTAKE_METADATA_KEY] = state.model_dump(mode="json")
    conversation.conversation_metadata = metadata


def _field_has_value(draft: ComplaintDraft, field: str) -> bool:
    value = getattr(draft, field)
    if field == "equipment_id":
        return value is not None
    if field in _LIST_FIELDS:
        return bool(value)
    return bool(value)


def _mark_confirmed_or_uncertain(
    draft: ComplaintDraft,
    field: str,
    update: ComplaintDraftUpdate,
) -> None:
    if field in update.uncertain_fields:
        if field not in draft.uncertain_fields:
            draft.uncertain_fields.append(field)
        if field in draft.confirmed_fields:
            draft.confirmed_fields.remove(field)
        return

    if field not in draft.confirmed_fields:
        draft.confirmed_fields.append(field)
    if field in draft.uncertain_fields:
        draft.uncertain_fields.remove(field)


async def _merge_draft(
    session: AsyncSession,
    customer_id: uuid.UUID,
    draft: ComplaintDraft,
    update: ComplaintDraftUpdate,
) -> tuple[ComplaintDraft, bool]:
    merged = draft.model_copy(deep=True)
    changed = False

    if update.equipment_id is not None:
        try:
            await ensure_equipment_owned_by(
                session,
                update.equipment_id,
                customer_id,
            )
        except (AccessDeniedError, NotFoundError):
            if "equipment_id" not in merged.uncertain_fields:
                merged.uncertain_fields.append("equipment_id")
            if "equipment_id" in merged.confirmed_fields:
                merged.confirmed_fields.remove("equipment_id")
        else:
            if merged.equipment_id != update.equipment_id:
                merged.equipment_id = update.equipment_id
                changed = True
            _mark_confirmed_or_uncertain(
                merged,
                "equipment_id",
                update,
            )

    for field in _TEXT_FIELDS:
        value = getattr(update, field)
        if value is None:
            continue
        if getattr(merged, field) != value:
            setattr(merged, field, value)
            changed = True
        _mark_confirmed_or_uncertain(merged, field, update)

    for field in _LIST_FIELDS:
        value = getattr(update, field)
        if not value:
            continue
        if getattr(merged, field) != value:
            setattr(merged, field, value)
            changed = True
        _mark_confirmed_or_uncertain(merged, field, update)

    # Explicit uncertainty applies even when no new value was supplied.
    for field in update.uncertain_fields:
        if field not in merged.uncertain_fields:
            merged.uncertain_fields.append(field)
        if field in merged.confirmed_fields:
            merged.confirmed_fields.remove(field)

    # Confirmations are only meaningful for fields that now have a value.
    for field in update.confirmed_fields:
        if field in update.uncertain_fields:
            continue
        if not _field_has_value(merged, field):
            continue
        if field not in merged.confirmed_fields:
            merged.confirmed_fields.append(field)
        if field in merged.uncertain_fields:
            merged.uncertain_fields.remove(field)

    if changed:
        merged.version += 1
    return merged, changed


def _new_state(
    draft: ComplaintDraft,
    *,
    status: ComplaintIntakeStatus,
    now: datetime,
    submission_id: uuid.UUID | None = None,
) -> ComplaintIntakeState:
    return ComplaintIntakeState(
        status=status,
        submission_id=submission_id or uuid.uuid4(),
        draft=draft,
        missing_fields=draft.missing_required_fields,
        confirmation=None,
        submitted_complaint_id=None,
        last_updated_at=now,
    )


async def apply_intake_analysis(
    session: AsyncSession,
    conversation: Conversation,
    actor: ActorContext,
    analysis: ComplaintIntakeAnalysis,
    *,
    source_message_id: uuid.UUID,
    now: datetime | None = None,
) -> ComplaintIntakeState | None:
    """Merge validated extraction into persisted intake state.

    The backend, not the LLM, owns all transitions. A confirmation is only
    recorded for the exact draft version presented in the current turn.
    """

    customer_id = require_customer(actor)
    if conversation.customer_id != customer_id:
        raise AccessDeniedError("Conversation not found")

    timestamp = now or _utcnow()
    current = load_intake_state(conversation)

    if current is not None and current.status in _TERMINAL_STATUSES:
        return current

    if current is None:
        if not analysis.complaint_reported:
            return None
        draft, _ = await _merge_draft(
            session,
            customer_id,
            ComplaintDraft(),
            analysis.draft,
        )
        # The first persisted draft is always version 1 regardless of how many
        # fields the opening message supplied.
        draft.version = 1
        status = (
            ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION
            if draft.is_complete
            else ComplaintIntakeStatus.COLLECTING_INFORMATION
        )
        state = _new_state(draft, status=status, now=timestamp)
        save_intake_state(conversation, state)
        await flush(session)
        return state

    if analysis.cancellation_requested:
        cancelled = current.model_copy(deep=True)
        cancelled.status = ComplaintIntakeStatus.CANCELLED
        cancelled.confirmation = None
        cancelled.last_updated_at = timestamp
        save_intake_state(conversation, cancelled)
        await flush(session)
        return cancelled

    draft, changed = await _merge_draft(
        session,
        customer_id,
        current.draft,
        analysis.draft,
    )
    status = current.status
    confirmation = current.confirmation

    if changed:
        confirmation = None
        status = (
            ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION
            if draft.is_complete
            else ComplaintIntakeStatus.COLLECTING_INFORMATION
        )
    else:
        if (
            status is ComplaintIntakeStatus.COLLECTING_INFORMATION
            and draft.is_complete
        ):
            status = ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION

        if (
            analysis.customer_confirmed
            and status is ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION
            and draft.is_complete
        ):
            confirmation = ComplaintConfirmation(
                submission_id=current.submission_id,
                draft_version=draft.version,
                confirmed_at=timestamp,
                source_message_id=source_message_id,
            )
        elif status is ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION:
            # A later turn that is not an explicit confirmation invalidates the
            # previous confirmation so it cannot be replayed out of context.
            confirmation = None

    state = ComplaintIntakeState(
        status=status,
        submission_id=current.submission_id,
        draft=draft,
        missing_fields=draft.missing_required_fields,
        confirmation=confirmation,
        submitted_complaint_id=None,
        last_updated_at=timestamp,
    )
    save_intake_state(conversation, state)
    await flush(session)
    return state


def _compose_description(draft: ComplaintDraft) -> str:
    parts = [draft.problem_description or ""]
    if draft.operational_condition:
        parts.append(f"Current condition: {draft.operational_condition}")
    if draft.started_at_description:
        parts.append(f"Started: {draft.started_at_description}")
    if draft.additional_details:
        parts.append(f"Additional details: {draft.additional_details}")
    description = "\n\n".join(part for part in parts if part).strip()
    return description[:10_000]


def build_complaint_data(
    conversation: Conversation,
    state: ComplaintIntakeState,
) -> ComplaintCreate:
    draft = state.draft
    if draft.equipment_id is None or not draft.problem_description:
        raise DomainValidationError(
            "The complaint draft is missing required information."
        )
    return ComplaintCreate(
        equipment_id=draft.equipment_id,
        origin_conversation_id=conversation.id,
        description=_compose_description(draft),
        reported_symptoms=list(draft.symptoms),
        reported_error_code=(
            draft.error_codes[0][:100] if draft.error_codes else None
        ),
        channel=conversation.channel,
        priority=Priority.NORMAL,
    )


def _mark_submitted(
    conversation: Conversation,
    state: ComplaintIntakeState,
    complaint_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> ComplaintIntakeState:
    submitted = state.model_copy(deep=True)
    submitted.status = ComplaintIntakeStatus.SUBMITTED
    submitted.submitted_complaint_id = complaint_id
    submitted.last_updated_at = now or _utcnow()
    save_intake_state(conversation, submitted)
    return submitted


async def submit_confirmed_intake(
    session: AsyncSession,
    conversation: Conversation,
    actor: ActorContext,
    *,
    submission_id: uuid.UUID,
    draft_version: int,
) -> Complaint:
    """Enforce every preconditions then create+submit via the domain service."""

    customer_id = require_customer(actor)
    if conversation.customer_id != customer_id:
        raise AccessDeniedError("Conversation not found")

    state = load_intake_state(conversation)
    if state is None:
        raise DomainValidationError("No complaint intake is active.")
    if state.submission_id != submission_id:
        raise ConflictError("The complaint intake reference is not current.")

    if state.status is ComplaintIntakeStatus.SUBMITTED:
        if state.submitted_complaint_id is None:
            raise ConflictError("The complaint submission is incomplete.")
        existing = await session.get(
            Complaint,
            state.submitted_complaint_id,
        )
        if existing is None:
            raise ConflictError("The submitted complaint is no longer available.")
        return existing

    if state.status is not (
        ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION
    ):
        raise ConflictError(
            "The complaint is not awaiting customer confirmation."
        )
    if state.draft.version != draft_version:
        raise ConflictError(
            "The complaint draft changed. Confirm the updated summary again."
        )
    if state.draft.missing_required_fields:
        raise DomainValidationError(
            "The complaint draft is missing required information."
        )

    confirmation = state.confirmation
    if (
        confirmation is None
        or confirmation.submission_id != submission_id
        or confirmation.draft_version != draft_version
    ):
        raise ForbiddenError(
            "The customer must explicitly confirm this complaint draft."
        )

    equipment_id = state.draft.equipment_id
    if equipment_id is None:
        raise DomainValidationError("A registered equipment item is required.")
    await ensure_equipment_owned_by(session, equipment_id, customer_id)

    key = str(submission_id)
    complaint = await complaint_service.find_complaint_by_submission_key(
        session,
        key,
    )
    if complaint is not None:
        if (
            complaint.customer_id != customer_id
            or complaint.origin_conversation_id != conversation.id
        ):
            raise ConflictError(
                "The complaint submission reference is already in use."
            )
        if complaint.status is ComplaintStatus.DRAFT:
            complaint = await complaint_service.submit_complaint(
                session,
                complaint,
                actor,
            )
    else:
        complaint = await complaint_service.create_complaint(
            session,
            actor,
            build_complaint_data(conversation, state),
            submission_key=key,
        )
        complaint = await complaint_service.submit_complaint(
            session,
            complaint,
            actor,
        )

    _mark_submitted(conversation, state, complaint.id)
    await flush(session)
    return complaint


def describe_intake_state(state: ComplaintIntakeState | None) -> str:
    if state is None:
        return "No complaint intake is active."
    draft = state.draft
    equipment = (
        str(draft.equipment_id) if draft.equipment_id is not None else "missing"
    )
    lines = [
        f"status: {state.status.value}",
        f"submission_id: {state.submission_id}",
        f"draft_version: {draft.version}",
        f"equipment_id: {equipment}",
        f"problem_description: {draft.problem_description or 'missing'}",
        f"symptoms: {', '.join(draft.symptoms) or 'none'}",
        f"error_codes: {', '.join(draft.error_codes) or 'none'}",
        (
            "started_at_description: "
            f"{draft.started_at_description or 'unknown'}"
        ),
        (
            "operational_condition: "
            f"{draft.operational_condition or 'unknown'}"
        ),
        f"additional_details: {draft.additional_details or 'none'}",
        f"missing_fields: {', '.join(state.missing_fields) or 'none'}",
        f"confirmed_fields: {', '.join(draft.confirmed_fields) or 'none'}",
        f"uncertain_fields: {', '.join(draft.uncertain_fields) or 'none'}",
        (
            "customer_confirmation_recorded: "
            f"{'yes' if state.confirmation is not None else 'no'}"
        ),
        (
            "submitted_complaint_id: "
            f"{state.submitted_complaint_id or 'none'}"
        ),
    ]
    return "\n".join(lines)


__all__ = [
    "INTAKE_METADATA_KEY",
    "apply_intake_analysis",
    "build_complaint_data",
    "describe_intake_state",
    "load_intake_state",
    "save_intake_state",
    "submit_confirmed_intake",
]
