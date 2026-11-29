from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification
from app.services.shared.actor import ActorContext
from app.services.shared.errors import NotFoundError


@dataclass(frozen=True, slots=True)
class NotificationContent:
    notification_type: str
    title: str
    message: str
    related_entity_type: str | None = None
    related_entity_id: uuid.UUID | None = None
    metadata: dict[str, Any] | None = None


async def create_notification(
    session: AsyncSession,
    *,
    recipient_id: uuid.UUID,
    content: NotificationContent,
    deduplication_key: str,
) -> tuple[Notification, bool]:
    """Create one idempotent in-app notification without committing."""

    statement = (
        insert(Notification)
        .values(
            recipient_id=recipient_id,
            notification_type=content.notification_type,
            title=content.title,
            message=content.message,
            related_entity_type=content.related_entity_type,
            related_entity_id=content.related_entity_id,
            notification_metadata=content.metadata or {},
            deduplication_key=deduplication_key,
        )
        .on_conflict_do_nothing(index_elements=[Notification.deduplication_key])
        .returning(Notification)
    )
    try:
        created = (await session.execute(statement)).scalar_one_or_none()
    except IntegrityError as exc:
        # Domain-owned aggregate deletion is intentionally retained by the
        # recipient FK; surface it as a terminal event processing error.
        raise ValueError("Notification recipient does not exist.") from exc
    if created is not None:
        return created, True
    existing = await session.scalar(
        select(Notification).where(Notification.deduplication_key == deduplication_key)
    )
    if existing is None:
        raise RuntimeError("Idempotent notification insert returned no row.")
    return existing, False


async def get_notification_for_actor(
    session: AsyncSession,
    notification_id: uuid.UUID,
    actor: ActorContext,
    *,
    for_update: bool = False,
) -> Notification:
    statement = select(Notification).where(
        Notification.id == notification_id,
        Notification.recipient_id == actor.user_id,
    )
    if for_update:
        statement = statement.with_for_update()
    notification = (await session.execute(statement)).scalar_one_or_none()
    if notification is None:
        # Do not reveal whether another user's notification exists.
        raise NotFoundError("Notification not found.")
    return notification


async def list_notifications(
    session: AsyncSession,
    actor: ActorContext,
    *,
    limit: int,
    offset: int,
    unread_only: bool = False,
) -> tuple[list[Notification], int]:
    conditions = [Notification.recipient_id == actor.user_id]
    if unread_only:
        conditions.append(Notification.is_read.is_(False))
    total = await session.scalar(
        select(func.count()).select_from(Notification).where(*conditions)
    )
    items = await session.scalars(
        select(Notification)
        .where(*conditions)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(items), int(total or 0)


async def unread_count(session: AsyncSession, actor: ActorContext) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.recipient_id == actor.user_id,
                Notification.is_read.is_(False),
            )
        )
        or 0
    )


async def mark_read(notification: Notification) -> Notification:
    if not notification.is_read:
        notification.is_read = True
        notification.read_at = datetime.now(UTC)
    return notification


async def mark_all_read(session: AsyncSession, actor: ActorContext) -> int:
    notifications = await session.scalars(
        select(Notification)
        .where(
            Notification.recipient_id == actor.user_id,
            Notification.is_read.is_(False),
        )
        .with_for_update()
    )
    now = datetime.now(UTC)
    count = 0
    for notification in notifications:
        notification.is_read = True
        notification.read_at = now
        count += 1
    return count


class NotificationService:
    create = staticmethod(create_notification)
    get_for_actor = staticmethod(get_notification_for_actor)
    list = staticmethod(list_notifications)
    unread_count = staticmethod(unread_count)
    mark_read = staticmethod(mark_read)
    mark_all_read = staticmethod(mark_all_read)


__all__ = [
    "NotificationContent",
    "NotificationService",
    "create_notification",
    "get_notification_for_actor",
    "list_notifications",
    "mark_all_read",
    "mark_read",
    "unread_count",
]
