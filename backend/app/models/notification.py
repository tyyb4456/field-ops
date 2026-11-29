from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.user import User


class Notification(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Persistent in-app notification owned by exactly one user."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(
            "(is_read AND read_at IS NOT NULL) OR (NOT is_read AND read_at IS NULL)",
            name="read_state_consistency",
        ),
        Index("ix_notifications_recipient_created_at", "recipient_id", "created_at"),
        Index(
            "ix_notifications_recipient_unread",
            "recipient_id",
            "is_read",
            postgresql_where=text("is_read = false"),
        ),
        Index(
            "ix_notifications_related_entity",
            "related_entity_type",
            "related_entity_id",
        ),
    )

    recipient_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    notification_type: Mapped[str] = mapped_column(String(100), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    related_entity_type: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )
    related_entity_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    is_read: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    read_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    notification_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    deduplication_key: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        unique=True,
    )

    recipient: Mapped[User] = relationship(foreign_keys=[recipient_id])

    def __repr__(self) -> str:
        return (
            f"Notification(id={self.id!r}, recipient_id={self.recipient_id!r}, "
            f"type={self.notification_type!r})"
        )


__all__ = ["Notification"]
