from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.outbox import OutboxEvent
from app.services.notifications.contracts import (
    EventPayload,
    NotificationType,
    OutboxEventType,
)
from app.services.notifications.recipients import (
    RecipientResolutionError,
    administrator_user_ids,
    customer_user_id,
    technician_user_id,
)
from app.services.notifications.service import (
    NotificationContent,
    create_notification,
)

logger = logging.getLogger(__name__)


class InvalidEventError(Exception):
    """Malformed payload or unsupported event type; retries cannot repair it."""


@dataclass(frozen=True, slots=True)
class DeliveryPlan:
    recipients: list[uuid.UUID]
    content: NotificationContent


def _reference(event: OutboxEvent, payload: EventPayload) -> str:
    return payload.work_order_number or payload.reference or str(event.aggregate_id)


def _content(event: OutboxEvent, payload: EventPayload) -> NotificationContent:
    event_type = OutboxEventType(event.event_type)
    reference = _reference(event, payload)
    match event_type:
        case OutboxEventType.COMPLAINT_SUBMITTED:
            kind, title = (
                NotificationType.COMPLAINT_AWAITING_REVIEW,
                "Complaint awaiting review",
            )
            message = f"Complaint {reference} requires administrator review."
        case OutboxEventType.COMPLAINT_APPROVED:
            kind, title = NotificationType.COMPLAINT_APPROVED, "Complaint approved"
            message = f"Your complaint {reference} has been approved."
        case OutboxEventType.COMPLAINT_REJECTED:
            kind, title = NotificationType.COMPLAINT_REJECTED, "Complaint rejected"
            message = f"Your complaint {reference} has been rejected. Review the complaint for details."
        case OutboxEventType.WORK_ORDER_CREATED:
            kind, title = NotificationType.WORK_ORDER_CREATED, "Work order created"
            message = f"Work order {reference} has been created."
        case OutboxEventType.WORK_ORDER_APPROVED:
            kind, title = NotificationType.WORK_ORDER_APPROVED, "Work order approved"
            message = f"Work order {reference} is approved and ready for assignment."
        case OutboxEventType.ASSIGNMENT_OFFERED | OutboxEventType.ASSIGNMENT_REASSIGNED:
            kind, title = NotificationType.WORK_ORDER_ASSIGNED, "New work assignment"
            message = f"You have been offered work order {reference}."
        case OutboxEventType.ASSIGNMENT_ACCEPTED:
            kind, title = (
                NotificationType.TECHNICIAN_ACCEPTED_ASSIGNMENT,
                "Assignment accepted",
            )
            message = f"The technician accepted work order {reference}."
        case OutboxEventType.ASSIGNMENT_REJECTED:
            kind, title = (
                NotificationType.TECHNICIAN_REJECTED_ASSIGNMENT,
                "Assignment rejected",
            )
            message = f"The technician rejected work order {reference}."
        case OutboxEventType.WORK_ORDER_COMPLETED:
            kind, title = NotificationType.WORK_ORDER_COMPLETED, "Work completed"
            message = f"Work order {reference} has been completed."
    return NotificationContent(
        notification_type=kind.value,
        title=title,
        message=message,
        related_entity_type=event.aggregate_type,
        related_entity_id=event.aggregate_id,
        metadata={"event_id": str(event.id)},
    )


async def resolve_delivery_plan(
    session: AsyncSession,
    event: OutboxEvent,
) -> DeliveryPlan:
    """Resolve recipients centrally; never trust client-provided recipients."""

    try:
        payload = EventPayload.model_validate(event.payload)
        event_type = OutboxEventType(event.event_type)
    except (ValidationError, ValueError) as exc:
        raise InvalidEventError("The outbox event envelope is invalid.") from exc

    customer_events = {
        OutboxEventType.COMPLAINT_APPROVED,
        OutboxEventType.COMPLAINT_REJECTED,
    }
    technician_events = {
        OutboxEventType.ASSIGNMENT_OFFERED,
        OutboxEventType.ASSIGNMENT_REASSIGNED,
    }
    admin_events = {
        OutboxEventType.COMPLAINT_SUBMITTED,
        OutboxEventType.WORK_ORDER_CREATED,
        OutboxEventType.WORK_ORDER_APPROVED,
        OutboxEventType.ASSIGNMENT_ACCEPTED,
        OutboxEventType.ASSIGNMENT_REJECTED,
    }

    try:
        if event_type in customer_events:
            if payload.customer_id is None:
                raise InvalidEventError("The event has no customer reference.")
            recipients = [await customer_user_id(session, payload.customer_id)]
        elif event_type in technician_events:
            if payload.technician_id is None:
                raise InvalidEventError("The event has no technician reference.")
            recipients = [await technician_user_id(session, payload.technician_id)]
        elif event_type in admin_events:
            recipients = await administrator_user_ids(
                session,
                preferred_user_id=payload.assigned_by_id,
            )
        elif event_type is OutboxEventType.WORK_ORDER_COMPLETED:
            if payload.customer_id is None:
                raise InvalidEventError("The event has no customer reference.")
            recipients = [await customer_user_id(session, payload.customer_id)]
            recipients.extend(
                await administrator_user_ids(
                    session,
                    preferred_user_id=payload.assigned_by_id,
                )
            )
        else:
            raise InvalidEventError("Unsupported outbox event type.")
    except RecipientResolutionError as exc:
        raise InvalidEventError(str(exc)) from exc

    # Preserve order while avoiding duplicate delivery when the customer and
    # preferred administrator happen to reference the same account.
    recipients = list(dict.fromkeys(recipients))
    return DeliveryPlan(recipients=recipients, content=_content(event, payload))


async def deliver_in_app_event(session: AsyncSession, event: OutboxEvent) -> int:
    plan = await resolve_delivery_plan(session, event)
    created_count = 0
    for recipient_id in plan.recipients:
        notification, created = await create_notification(
            session,
            recipient_id=recipient_id,
            content=plan.content,
            deduplication_key=f"{event.id}:{recipient_id}:in_app",
        )
        created_count += int(created)
        if created:
            logger.info(
                "Notification created",
                extra={
                    "event": "notification_created",
                    "notification_id": str(notification.id),
                    "event_id": str(event.id),
                    "recipient_id": str(recipient_id),
                    "aggregate_id": str(event.aggregate_id),
                    "correlation_id": event.correlation_id,
                },
            )
    logger.info(
        "Event delivery succeeded",
        extra={
            "event": "outbox_delivery_succeeded",
            "event_id": str(event.id),
            "event_type": event.event_type,
            "correlation_id": event.correlation_id,
        },
    )
    return created_count


__all__ = [
    "DeliveryPlan",
    "InvalidEventError",
    "deliver_in_app_event",
    "resolve_delivery_plan",
]
