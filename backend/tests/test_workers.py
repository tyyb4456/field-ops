from __future__ import annotations

import asyncio
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.enums import OutboxEventStatus
from app.services.outbox.processor import dispatch_pending_batch
from app.workers.celery_app import celery_app
from app.workers.dispatcher import OutboxDispatcher
from tests.outbox_support import load_event, seed_outbox_event


async def test_dispatcher_runs_and_stops_gracefully(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        event = await seed_outbox_event(session)

    published = asyncio.Event()
    calls: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def publisher(event_id: uuid.UUID, token: uuid.UUID) -> None:
        calls.append((event_id, token))
        published.set()

    dispatcher = OutboxDispatcher(
        worker_session_factory,
        publisher,
        poll_interval_seconds=0.01,
    )
    task = asyncio.create_task(dispatcher.run())
    await asyncio.wait_for(published.wait(), timeout=5)
    assert dispatcher.started is True
    dispatcher.stop()
    await asyncio.wait_for(task, timeout=5)
    assert dispatcher.stopped is True
    assert dispatcher.started is False
    assert any(event_id == event.id for event_id, _ in calls)


async def test_stopped_dispatcher_does_not_publish(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        await seed_outbox_event(session)

    calls: list[uuid.UUID] = []

    async def publisher(event_id: uuid.UUID, token: uuid.UUID) -> None:
        calls.append(event_id)

    dispatcher = OutboxDispatcher(
        worker_session_factory,
        publisher,
        poll_interval_seconds=0.01,
    )
    dispatcher.stop()
    await dispatcher.run()
    assert calls == []


async def test_run_once_claims_a_bounded_batch(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        await seed_outbox_event(session)
        await seed_outbox_event(session)

    calls: list[uuid.UUID] = []

    async def publisher(event_id: uuid.UUID, token: uuid.UUID) -> None:
        calls.append(event_id)

    dispatcher = OutboxDispatcher(
        worker_session_factory,
        publisher,
        batch_size=1,
    )
    summary = await dispatcher.run_once()
    assert summary.claimed <= 1
    assert summary.published == len(calls)
    assert summary.claimed == summary.published + summary.publish_failed


async def test_broker_failure_releases_event_for_later_retry(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        event = await seed_outbox_event(session)

    async def failing_publisher(
        event_id: uuid.UUID,
        token: uuid.UUID,
    ) -> None:
        raise ConnectionError("redis unavailable")

    summary = await dispatch_pending_batch(
        worker_session_factory,
        failing_publisher,
    )
    assert summary.publish_failed >= 1

    released = await load_event(worker_session_factory, event.id)
    assert released is not None
    assert released.status is OutboxEventStatus.PENDING
    assert released.claim_token is None
    assert released.lease_expires_at is None
    assert "ConnectionError" in (released.last_error or "")
    assert released.next_attempt_at is not None


async def test_status_reports_durable_counts(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        await seed_outbox_event(session)

    dispatcher = OutboxDispatcher(
        worker_session_factory,
        lambda event_id, token: asyncio.sleep(0),
    )
    status = await dispatcher.status()
    assert status["total"] == sum(
        status[name] for name in ("pending", "processing", "processed", "dead")
    )
    assert status["pending"] >= 1


def test_celery_uses_durable_acknowledgement_settings() -> None:
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.task_reject_on_worker_lost is True
    assert celery_app.conf.worker_prefetch_multiplier == 1
    assert celery_app.conf.task_serializer == "json"
    queues = {queue.name: queue for queue in celery_app.conf.task_queues}
    assert queues["outbox"].routing_key == "outbox"
