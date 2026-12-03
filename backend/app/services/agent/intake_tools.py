from __future__ import annotations

import uuid

from langchain_core.tools import BaseTool, tool
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.common import StrictRequest
from app.services.agent.tools import _json, _tool_error, _tool_failure
from app.services.complaints.intake import submit_confirmed_intake
from app.services.conversations.conversations import get_conversation_for_actor
from app.services.shared.actor import ActorContext


class SubmitComplaintInput(StrictRequest):
    submission_id: uuid.UUID = Field(
        description="Stable intake submission reference from the backend state.",
    )
    draft_version: int = Field(
        ge=1,
        description="Exact complaint draft version the customer confirmed.",
    )


def build_intake_tools(
    session: AsyncSession,
    actor: ActorContext,
    conversation_id: uuid.UUID,
) -> list[BaseTool]:
    """Build the single write-capable complaint submission tool."""

    @tool(
        "submit_complaint",
        args_schema=SubmitComplaintInput,
        description=(
            "Submit the current confirmed complaint draft for administrator "
            "review. Call this only when the backend intake state says "
            "awaiting_customer_confirmation and customer_confirmation_recorded "
            "is yes for the same draft_version. The backend re-validates "
            "identity, conversation ownership, equipment ownership, draft "
            "version, explicit confirmation, and idempotency. Do not claim "
            "success unless this tool returns status 'submitted'."
        ),
    )
    async def submit_complaint(
        submission_id: uuid.UUID,
        draft_version: int,
    ) -> str:
        if not actor.is_customer:
            return _tool_error(
                "not_available",
                "Complaint submission is only available for customer accounts.",
            )
        try:
            conversation = await get_conversation_for_actor(
                session,
                conversation_id,
                actor,
                for_update=True,
            )
            complaint = await submit_confirmed_intake(
                session,
                conversation,
                actor,
                submission_id=submission_id,
                draft_version=draft_version,
            )
        except Exception as exc:  # noqa: BLE001 - normalized for the agent
            return _tool_failure("submit_complaint", exc)

        return _json(
            {
                "status": "submitted",
                "submission_id": str(submission_id),
                "draft_version": draft_version,
                "complaint_id": str(complaint.id),
                "complaint_status": complaint.status.value,
                "message": (
                    "The complaint has been registered and is awaiting "
                    "administrator review. The customer will be notified when "
                    "its status changes."
                ),
            }
        )

    return [submit_complaint]


__all__ = ["SubmitComplaintInput", "build_intake_tools"]
