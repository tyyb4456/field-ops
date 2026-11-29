from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from app.schemas.common import ORMModel, Page


class NotificationResponse(ORMModel):
    id: uuid.UUID
    notification_type: str
    title: str
    message: str
    related_entity_type: str | None = None
    related_entity_id: uuid.UUID | None = None
    is_read: bool
    read_at: datetime | None = None
    metadata: dict[str, object] = Field(default_factory=dict)
    created_at: datetime

    @classmethod
    def from_notification(cls, notification) -> NotificationResponse:
        return cls.model_validate(
            {
                "id": notification.id,
                "notification_type": notification.notification_type,
                "title": notification.title,
                "message": notification.message,
                "related_entity_type": notification.related_entity_type,
                "related_entity_id": notification.related_entity_id,
                "is_read": notification.is_read,
                "read_at": notification.read_at,
                "metadata": notification.notification_metadata,
                "created_at": notification.created_at,
            }
        )


class NotificationListResponse(Page[NotificationResponse]):
    pass


class UnreadCountResponse(ORMModel):
    unread_count: int


class MarkAllReadResponse(ORMModel):
    marked_read: int


__all__ = [
    "MarkAllReadResponse",
    "NotificationListResponse",
    "NotificationResponse",
    "UnreadCountResponse",
]
