from __future__ import annotations

from app.services.notifications.contracts import (  # noqa: F401
    DeliveryResult,
    EmailMessage,
    EventPayload,
    NotificationType,
    OutboxEventType,
    event_context,
)
from app.services.notifications.service import NotificationService

__all__ = ["NotificationService"]
