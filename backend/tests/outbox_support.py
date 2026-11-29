from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.outbox import OutboxEvent
from app.services.notifications.contracts import OutboxEventType
from app.services.outbox.processor import process_event
from app.services.outbox.repository import claim_events, create_event


async def seed_outbox_event(
    session: AsyncSession,
    *,
    event_type: OutboxEventType = OutboxEventType.COMPLAINT_SUBMITTED,
    aggregate_id: uuid.UUID | None = None,
    payload: dict[str, object] | None = None,
    deduplication_key: str | None = None,
) -> OutboxEvent:
    event = await create_event(
        session,
        event_type,
        aggregate_type="test_aggregate",
        aggregate_id=aggregate_id or uuid.uuid4(),
        payload=payload or {},
        deduplication_key=deduplication_key or f"test:{uuid.uuid4()}",
    )
    await session.commit()
    return event


async def claim_all(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    batch_size: int = 100,
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    async with session_factory() as session, session.begin():
        events = await claim_events(session, batch_size=batch_size)
        return [
            (event.id, event.claim_token)
            for event in events
            if event.claim_token is not None
        ]


async def process_due_events(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[str]:
    outcomes: list[str] = []
    while True:
        claims = await claim_all(session_factory)
        if not claims:
            break
        for event_id, claim_token in claims:
            outcome = await process_event(session_factory, event_id, claim_token)
            outcomes.append(outcome.status)
    return outcomes


async def load_event(
    session_factory: async_sessionmaker[AsyncSession],
    event_id: uuid.UUID,
) -> OutboxEvent | None:
    async with session_factory() as session:
        return await session.scalar(
            select(OutboxEvent).where(OutboxEvent.id == event_id)
        )


def expired_lease() -> datetime:
    return datetime.now(UTC) - timedelta(minutes=1)


__all__ = [
    "claim_all",
    "expired_lease",
    "load_event",
    "process_due_events",
    "seed_outbox_event",
]
