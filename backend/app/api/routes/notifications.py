from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import get_actor_context
from app.db.session import get_db_session
from app.schemas.notification import (
    MarkAllReadResponse,
    NotificationListResponse,
    NotificationResponse,
    UnreadCountResponse,
)
from app.services.notifications import service as notification_service
from app.services.shared.actor import ActorContext
from app.services.shared.pagination import Pagination, pagination_params
from app.services.shared.transactions import commit

router = APIRouter(prefix="/notifications", tags=["Notifications"])


@router.get(
    "", response_model=NotificationListResponse, summary="List own notifications"
)
async def list_notifications(
    unread_only: bool = Query(default=False),
    pagination: Pagination = Depends(pagination_params),
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> NotificationListResponse:
    items, total = await notification_service.list_notifications(
        session,
        actor,
        limit=pagination.limit,
        offset=pagination.offset,
        unread_only=unread_only,
    )
    return NotificationListResponse(
        items=[NotificationResponse.from_notification(item) for item in items],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get(
    "/unread-count",
    response_model=UnreadCountResponse,
    summary="Count own unread notifications",
)
async def unread_notification_count(
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> UnreadCountResponse:
    count = await notification_service.unread_count(session, actor)
    return UnreadCountResponse(unread_count=count)


@router.post(
    "/read-all",
    response_model=MarkAllReadResponse,
    summary="Mark all own notifications as read",
)
async def read_all_notifications(
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> MarkAllReadResponse:
    count = await notification_service.mark_all_read(session, actor)
    await commit(session)
    return MarkAllReadResponse(marked_read=count)


@router.get(
    "/{notification_id}",
    response_model=NotificationResponse,
    summary="Retrieve an own notification",
)
async def read_notification(
    notification_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> NotificationResponse:
    notification = await notification_service.get_notification_for_actor(
        session,
        notification_id,
        actor,
    )
    return NotificationResponse.from_notification(notification)


@router.patch(
    "/{notification_id}/read",
    response_model=NotificationResponse,
    summary="Mark an own notification as read",
)
async def mark_notification_read(
    notification_id: uuid.UUID,
    actor: ActorContext = Depends(get_actor_context),
    session: AsyncSession = Depends(get_db_session),
) -> NotificationResponse:
    notification = await notification_service.get_notification_for_actor(
        session,
        notification_id,
        actor,
        for_update=True,
    )
    updated = await notification_service.mark_read(notification)
    await commit(session)
    return NotificationResponse.from_notification(updated)


__all__ = ["router"]
