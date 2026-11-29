from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import get_actor_context
from app.core.config import settings
from app.db.session import get_db_session
from app.main import app
from app.models.notification import Notification
from app.services.notifications.service import (
    NotificationContent,
    create_notification,
)
from app.services.shared.actor import ActorContext
from tests.support import actor_for, create_customer

PREFIX = settings.api_v1_prefix


@asynccontextmanager
async def api_client(
    session: AsyncSession,
    actor: ActorContext,
) -> AsyncIterator[AsyncClient]:
    async def override_db_session() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_db_session] = override_db_session
    app.dependency_overrides[get_actor_context] = lambda: actor
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def content(title: str = "Work completed") -> NotificationContent:
    return NotificationContent(
        notification_type="work_order_completed",
        title=title,
        message="Work order WO-1 has been completed.",
        related_entity_type="work_order",
    )


async def make_notification(
    session: AsyncSession,
    recipient_id: uuid.UUID,
    *,
    title: str = "Work completed",
    key: str | None = None,
    is_read: bool = False,
) -> Notification:
    notification, _ = await create_notification(
        session,
        recipient_id=recipient_id,
        content=content(title),
        deduplication_key=key or f"notification:{title}:{recipient_id}",
    )
    if is_read:
        notification.is_read = True
        notification.read_at = datetime.now(UTC)
    await session.flush()
    return notification


async def test_notification_creation_is_idempotent(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    first = await make_notification(
        db_session,
        customer.id,
        key="stable-notification",
    )
    second, created = await create_notification(
        db_session,
        recipient_id=customer.id,
        content=content(),
        deduplication_key="stable-notification",
    )
    assert created is False
    assert second.id == first.id

    count = await db_session.scalar(
        select(func.count())
        .select_from(Notification)
        .where(Notification.recipient_id == customer.id)
    )
    assert count == 1


async def test_list_and_unread_count_are_recipient_scoped(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    other = await create_customer(db_session)
    first = await make_notification(db_session, customer.id, title="First")
    second = await make_notification(
        db_session,
        customer.id,
        title="Second",
        is_read=True,
    )
    await make_notification(db_session, other.id, title="Other")

    async with api_client(db_session, actor_for(customer)) as client:
        response = await client.get(f"{PREFIX}/notifications")
        unread = await client.get(f"{PREFIX}/notifications/unread-count")
        filtered = await client.get(
            f"{PREFIX}/notifications",
            params={"unread_only": True},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert {item["id"] for item in body["items"]} == {
        str(first.id),
        str(second.id),
    }
    assert unread.json() == {"unread_count": 1}
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["title"] == "First"


async def test_pagination_limits_own_notifications(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    for index in range(3):
        await make_notification(
            db_session,
            customer.id,
            title=f"Notification {index}",
        )

    async with api_client(db_session, actor_for(customer)) as client:
        response = await client.get(
            f"{PREFIX}/notifications",
            params={"limit": 2, "offset": 1},
        )

    assert response.status_code == 200
    assert response.json()["total"] == 3
    assert response.json()["limit"] == 2
    assert response.json()["offset"] == 1
    assert len(response.json()["items"]) == 2


async def test_other_users_notification_is_not_found(
    db_session: AsyncSession,
) -> None:
    owner = await create_customer(db_session)
    attacker = await create_customer(db_session)
    notification = await make_notification(db_session, owner.id)

    async with api_client(db_session, actor_for(attacker)) as client:
        detail = await client.get(f"{PREFIX}/notifications/{notification.id}")
        mark_read = await client.patch(f"{PREFIX}/notifications/{notification.id}/read")

    assert detail.status_code == 404
    assert mark_read.status_code == 404


async def test_mark_read_and_read_all_update_only_own_rows(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    other = await create_customer(db_session)
    own_first = await make_notification(db_session, customer.id, title="Own 1")
    await make_notification(db_session, customer.id, title="Own 2")
    other_notification = await make_notification(
        db_session,
        other.id,
        title="Other",
    )

    async with api_client(db_session, actor_for(customer)) as client:
        marked = await client.patch(f"{PREFIX}/notifications/{own_first.id}/read")
        read_all = await client.post(f"{PREFIX}/notifications/read-all")
        unread = await client.get(f"{PREFIX}/notifications/unread-count")

    assert marked.status_code == 200
    assert marked.json()["is_read"] is True
    assert marked.json()["read_at"] is not None
    assert read_all.json() == {"marked_read": 1}
    assert unread.json() == {"unread_count": 0}

    await db_session.refresh(other_notification)
    assert other_notification.is_read is False
    assert other_notification.read_at is None
