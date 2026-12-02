from __future__ import annotations

import uuid
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictStr


class OutboxEventType(str, Enum):
    COMPLAINT_SUBMITTED = "complaint.submitted"
    COMPLAINT_APPROVED = "complaint.approved"
    COMPLAINT_REJECTED = "complaint.rejected"
    WORK_ORDER_CREATED = "work_order.created"
    WORK_ORDER_APPROVED = "work_order.approved"
    ASSIGNMENT_OFFERED = "assignment.offered"
    ASSIGNMENT_REASSIGNED = "assignment.reassigned"
    ASSIGNMENT_ACCEPTED = "assignment.accepted"
    ASSIGNMENT_REJECTED = "assignment.rejected"
    WORK_ORDER_COMPLETED = "work_order.completed"
    DOCUMENT_INGEST_REQUESTED = "document.ingest.requested"


class EventPayload(BaseModel):
    """Shared minimal event envelope validated by both producers and workers."""

    model_config = ConfigDict(extra="forbid")

    customer_id: uuid.UUID | None = None
    technician_id: uuid.UUID | None = None
    work_order_id: uuid.UUID | None = None
    assignment_id: uuid.UUID | None = None
    actor_user_id: uuid.UUID | None = None
    assigned_by_id: uuid.UUID | None = None
    work_order_number: StrictStr | None = Field(default=None, max_length=50)
    reference: StrictStr | None = Field(default=None, max_length=255)
    document_id: uuid.UUID | None = None
    equipment_id: uuid.UUID | None = None
    ingestion_revision: int | None = Field(default=None, ge=1)


class NotificationType(str, Enum):
    COMPLAINT_AWAITING_REVIEW = "complaint.awaiting_review"
    COMPLAINT_APPROVED = "complaint.approved"
    COMPLAINT_REJECTED = "complaint.rejected"
    WORK_ORDER_CREATED = "work_order.created"
    WORK_ORDER_APPROVED = "work_order.approved"
    WORK_ORDER_ASSIGNED = "work_order.assigned"
    TECHNICIAN_ACCEPTED_ASSIGNMENT = "assignment.accepted"
    TECHNICIAN_REJECTED_ASSIGNMENT = "assignment.rejected"
    WORK_ORDER_COMPLETED = "work_order.completed"


class EmailMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recipient: StrictStr
    subject: StrictStr = Field(min_length=1, max_length=255)
    body: StrictStr = Field(min_length=1, max_length=20_000)
    idempotency_key: StrictStr = Field(min_length=1, max_length=255)


class DeliveryResult(BaseModel):
    delivered: bool
    detail: str
    provider_message_id: str | None = None


def event_context(**values: Any) -> dict[str, Any]:
    """Serialize only defined envelope fields, omitting unknown business data."""

    return EventPayload(**values).model_dump(mode="json", exclude_none=True)


__all__ = [
    "DeliveryResult",
    "EmailMessage",
    "EventPayload",
    "NotificationType",
    "OutboxEventType",
    "event_context",
]
