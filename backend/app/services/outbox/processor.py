from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.enums import OutboxEventStatus
from app.models.outbox import OutboxEvent
from app.services.notifications.events import InvalidEventError, deliver_in_app_event
from app.services.outbox.repository import claim_events, schedule_retry, utcnow

logger = logging.getLogger(__name__)

SessionFactory = async_sessionmaker[AsyncSession]
Publisher = Callable[[uuid.UUID, uuid.UUID], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class DispatchSummary:
    claimed: int = 0
    published: int = 0
    publish_failed: int = 0


@dataclass(frozen=True, slots=True)
class ProcessingOutcome:
    status: str
    notification_count: int = 0


def _safe_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:4000]


async def dispatch_pending_batch(
    session_factory: SessionFactory,
    publisher: Publisher,
    *,
    batch_size: int | None = None,
) -> DispatchSummary:
    """Claim and publish one bounded batch; publish outside the claim lock."""

    async with session_factory() as session, session.begin():
        events = await claim_events(session, batch_size=batch_size)
        claims = [(event.id, event.claim_token) for event in events]
    if not claims:
        return DispatchSummary()

    published = 0
    failed = 0
    for event_id, claim_token in claims:
        assert claim_token is not None
        try:
            await publisher(event_id, claim_token)
        except Exception as exc:  # noqa: BLE001 - broker failures are recorded
            failed += 1
            logger.warning(
                "Outbox task publication failed",
                extra={
                    "event": "outbox_publish_failed",
                    "event_id": str(event_id),
                    "error_type": type(exc).__name__,
                },
            )
            await _release_publish_failure(
                session_factory,
                event_id,
                claim_token,
                _safe_error(exc),
            )
        else:
            published += 1
    return DispatchSummary(
        claimed=len(claims),
        published=published,
        publish_failed=failed,
    )


async def _release_publish_failure(
    session_factory: SessionFactory,
    event_id: uuid.UUID,
    claim_token: uuid.UUID,
    error: str,
) -> None:
    async with session_factory() as session, session.begin():
        event = await session.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.id == event_id,
                OutboxEvent.claim_token == claim_token,
                OutboxEvent.status == OutboxEventStatus.PROCESSING,
            )
            .with_for_update()
        )
        if event is None:
            return
        event.status = OutboxEventStatus.PENDING
        event.claim_token = None
        event.claimed_at = None
        event.lease_expires_at = None
        event.last_error = error
        event.next_attempt_at = utcnow() + timedelta(
            seconds=min(
                settings.outbox_retry_base_seconds,
                settings.outbox_poll_interval_seconds,
            )
        )


async def process_event(
    session_factory: SessionFactory,
    event_id: uuid.UUID,
    claim_token: uuid.UUID,
) -> ProcessingOutcome:
    """Process one claimed event atomically with its in-app notifications."""

    try:
        async with session_factory() as session, session.begin():
            event = await session.scalar(
                select(OutboxEvent)
                .where(
                    OutboxEvent.id == event_id,
                    OutboxEvent.claim_token == claim_token,
                    OutboxEvent.status == OutboxEventStatus.PROCESSING,
                )
                .with_for_update()
            )
            if event is None:
                logger.info(
                    "Outbox event ignored after stale or duplicate claim",
                    extra={
                        "event": "outbox_event_ignored",
                        "event_id": str(event_id),
                    },
                )
                return ProcessingOutcome(status="ignored")

            count = await deliver_in_app_event(session, event)
            event.attempt_count += 1
            event.status = OutboxEventStatus.PROCESSED
            event.processed_at = utcnow()
            event.last_error = None
            event.claim_token = None
            event.claimed_at = None
            event.lease_expires_at = None
            logger.info(
                "Outbox event processed",
                extra={
                    "event": "outbox_event_processed",
                    "event_id": str(event.id),
                    "event_type": event.event_type,
                    "attempts": event.attempt_count,
                    "correlation_id": event.correlation_id,
                },
            )
            return ProcessingOutcome(status="processed", notification_count=count)
    except InvalidEventError as exc:
        await _record_failure(
            session_factory, event_id, claim_token, exc, permanent=True
        )
        return ProcessingOutcome(status="dead")
    except Exception as exc:  # noqa: BLE001 - worker records all processing failures
        await _record_failure(
            session_factory,
            event_id,
            claim_token,
            exc,
            permanent=isinstance(exc, (ValueError, TypeError)),
        )
        return ProcessingOutcome(status="retry")


async def _record_failure(
    session_factory: SessionFactory,
    event_id: uuid.UUID,
    claim_token: uuid.UUID,
    exc: BaseException,
    *,
    permanent: bool,
) -> None:
    error = _safe_error(exc)
    logger.error(
        "Outbox event delivery failed",
        extra={
            "event": "outbox_delivery_failed",
            "event_id": str(event_id),
            "error_type": type(exc).__name__,
        },
    )
    async with session_factory() as session, session.begin():
        event = await session.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.id == event_id,
                OutboxEvent.claim_token == claim_token,
                OutboxEvent.status == OutboxEventStatus.PROCESSING,
            )
            .with_for_update()
        )
        if event is None:
            return
        await schedule_retry(
            session,
            event,
            error,
            permanent=permanent,
        )


async def outbox_status(session: AsyncSession) -> dict[str, int]:
    rows = await session.execute(
        select(OutboxEvent.status, func.count())
        .select_from(OutboxEvent)
        .group_by(OutboxEvent.status)
    )
    counts = {status.value: 0 for status in OutboxEventStatus}
    for status, count in rows:
        counts[status.value] = int(count)
    counts["total"] = sum(counts[status.value] for status in OutboxEventStatus)
    return counts


async def dispatch_once(
    session_factory: SessionFactory,
    publisher: Publisher,
) -> DispatchSummary:
    summary = await dispatch_pending_batch(session_factory, publisher)
    logger.debug(
        "Outbox dispatch cycle complete",
        extra={
            "event": "outbox_dispatch_cycle",
            "attempts": summary.claimed,
        },
    )
    return summary


__all__ = [
    "DispatchSummary",
    "ProcessingOutcome",
    "dispatch_once",
    "dispatch_pending_batch",
    "outbox_status",
    "process_event",
]
