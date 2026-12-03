from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from app.models.conversation import Conversation
from app.models.equipment import Equipment
from app.schemas.complaint_intake import (
    ComplaintConfirmation,
    ComplaintDraft,
    ComplaintIntakeAnalysis,
    ComplaintIntakeState,
    ComplaintIntakeStatus,
)
from app.services.complaints.intake import save_intake_state


class FakeIntakeAnalyzer:
    """Deterministic analyzer that replays scripted structured analyses."""

    def __init__(
        self,
        analyses: Sequence[ComplaintIntakeAnalysis],
    ) -> None:
        self._analyses = list(analyses)
        self.calls: list[dict[str, Any]] = []

    async def analyze(
        self,
        *,
        history: list[Any],
        state: ComplaintIntakeState | None,
        equipment_candidates: Sequence[Equipment],
    ) -> ComplaintIntakeAnalysis:
        self.calls.append(
            {
                "history": history,
                "state": state,
                "equipment_candidates": list(equipment_candidates),
            }
        )
        index = min(len(self.calls) - 1, len(self._analyses) - 1)
        return self._analyses[index]


def make_intake_state(
    *,
    equipment_id: uuid.UUID | None,
    problem_description: str = "Inverter stopped producing power.",
    status: ComplaintIntakeStatus = (
        ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION
    ),
    version: int = 1,
    confirmed: bool = True,
    submission_id: uuid.UUID | None = None,
    submitted_complaint_id: uuid.UUID | None = None,
    symptoms: list[str] | None = None,
    error_codes: list[str] | None = None,
    started_at_description: str | None = "yesterday",
    operational_condition: str | None = "not generating electricity",
    additional_details: str | None = None,
) -> ComplaintIntakeState:
    draft = ComplaintDraft(
        equipment_id=equipment_id,
        problem_description=problem_description,
        symptoms=symptoms or ["no power output"],
        error_codes=error_codes or ["E02"],
        started_at_description=started_at_description,
        operational_condition=operational_condition,
        additional_details=additional_details,
        confirmed_fields=["equipment_id", "problem_description"],
        version=version,
    )
    intake_id = submission_id or uuid.uuid4()
    confirmation = None
    if confirmed and status is ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION:
        confirmation = ComplaintConfirmation(
            submission_id=intake_id,
            draft_version=draft.version,
            confirmed_at=datetime.now(UTC),
            source_message_id=uuid.uuid4(),
        )
    return ComplaintIntakeState(
        status=status,
        submission_id=intake_id,
        draft=draft,
        missing_fields=draft.missing_required_fields,
        confirmation=confirmation,
        submitted_complaint_id=submitted_complaint_id,
        last_updated_at=datetime.now(UTC),
    )


def seed_intake_state(
    conversation: Conversation,
    state: ComplaintIntakeState,
) -> None:
    save_intake_state(conversation, state)


__all__ = [
    "FakeIntakeAnalyzer",
    "make_intake_state",
    "seed_intake_state",
]
