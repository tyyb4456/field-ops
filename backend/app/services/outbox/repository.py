from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.correlation import get_correlation_id
from app.models.enums import OutboxEventStatus
from app.models.outbox import OutboxEvent
from app.services.notifications.contracts import EventPayload, OutboxEventType
from app.services.shared.transactions import flush

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(UTC)


def retry_delay(attempt: int) -> float:
    """Return bounded exponential backoff; ``attempt`` is one-based."""

    exponent = max(0, attempt - 1)
    return min(
        settings.outbox_retry_max_seconds,
        settings.outbox_retry_base_seconds * (2**exponent),
    )


async def create_event(
    session: AsyncSession,
    event_type: OutboxEventType,
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    payload: dict[str, Any],
    deduplication_key: str,
) -> OutboxEvent:
    """Persist an event using the caller's transaction, never a new commit."""

    EventPayload.model_validate(payload)
    existing = await session.scalar(
        select(OutboxEvent).where(OutboxEvent.deduplication_key == deduplication_key)
    )
    if existing is not None:
        return existing

    event = OutboxEvent(
        event_type=event_type.value,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=payload,
        deduplication_key=deduplication_key,
        correlation_id=get_correlation_id(),
    )
    session.add(event)
    await flush(session)
    logger.info(
        "Outbox event created",
        extra={
            "event": "outbox_event_created",
            "event_id": str(event.id),
            "event_type": event.event_type,
            "aggregate_id": str(aggregate_id),
            "correlation_id": event.correlation_id,
        },
    )
    return event


async def claim_events(
    session: AsyncSession,
    *,
    batch_size: int | None = None,
    now: datetime | None = None,
) -> list[OutboxEvent]:
    """Claim due and stale rows without blocking other dispatcher instances."""

    current = now or utcnow()
    limit = batch_size or settings.outbox_batch_size
    statement = (
        select(OutboxEvent)
        .where(
            or_(
                (
                    (OutboxEvent.status == OutboxEventStatus.PENDING)
                    & (OutboxEvent.next_attempt_at <= current)
                ),
                (
                    (OutboxEvent.status == OutboxEventStatus.PROCESSING)
                    & (OutboxEvent.lease_expires_at <= current)
                ),
            )
        )
        .order_by(OutboxEvent.next_attempt_at, OutboxEvent.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    events = list((await session.scalars(statement)).all())
    for event in events:
        event.status = OutboxEventStatus.PROCESSING
        event.claim_token = uuid.uuid4()
        event.claimed_at = current
        event.lease_expires_at = current + timedelta(
            seconds=settings.outbox_lease_seconds
        )
        logger.info(
            "Outbox event claimed",
            extra={
                "event": "outbox_event_claimed",
                "event_id": str(event.id),
                "event_type": event.event_type,
                "attempts": event.attempt_count + 1,
                "correlation_id": event.correlation_id,
            },
        )
    if events:
        await session.flush()
    return events


async def schedule_retry(
    session: AsyncSession,
    event: OutboxEvent,
    error: str,
    *,
    permanent: bool = False,
    now: datetime | None = None,
) -> None:
    """Record a failure and either schedule a retry or enter the dead state."""

    current = now or utcnow()
    event.attempt_count += 1
    event.last_error = error[:4000]
    event.claim_token = None
    event.claimed_at = None
    event.lease_expires_at = None
    terminal = permanent or event.attempt_count >= settings.outbox_max_attempts
    if terminal:
        event.status = OutboxEventStatus.DEAD
        event.next_attempt_at = current
        logger.error(
            "Outbox event permanently failed",
            extra={
                "event": "outbox_event_dead",
                "event_id": str(event.id),
                "event_type": event.event_type,
                "attempts": event.attempt_count,
                "error_type": "permanent" if permanent else "max_attempts",
                "correlation_id": event.correlation_id,
            },
        )
    else:
        delay = retry_delay(event.attempt_count)
        event.status = OutboxEventStatus.PENDING
        event.next_attempt_at = current + timedelta(seconds=delay)
        logger.warning(
            "Outbox event retry scheduled",
            extra={
                "event": "outbox_retry_scheduled",
                "event_id": str(event.id),
                "event_type": event.event_type,
                "attempts": event.attempt_count,
                "correlation_id": event.correlation_id,
            },
        )
    await session.flush()


__all__ = ["claim_events", "create_event", "retry_delay", "schedule_retry", "utcnow"]
