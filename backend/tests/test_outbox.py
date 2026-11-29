from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.complaint import Complaint
from app.models.enums import OutboxEventStatus
from app.models.outbox import OutboxEvent
from app.services.complaints import complaints as complaint_service
from app.services.notifications.contracts import OutboxEventType
from app.services.outbox import processor
from app.services.outbox.repository import (
    claim_events,
    create_event,
    retry_delay,
    schedule_retry,
)
from tests.outbox_support import claim_all, load_event, seed_outbox_event
from tests.support import (
    actor_for,
    create_complaint,
    create_customer,
    create_equipment,
)


async def test_business_change_and_event_commit_together(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        customer = await create_customer(session)
        equipment = await create_equipment(session, customer.customer)
        complaint = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
        )
        await complaint_service.submit_complaint(
            session,
            complaint,
            actor_for(customer),
        )
        await session.commit()
        complaint_id = complaint.id

    async with worker_session_factory() as session:
        event = await session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.deduplication_key == f"complaint.submitted:{complaint_id}"
            )
        )
        assert event is not None
        assert event.status is OutboxEventStatus.PENDING
        assert event.payload["customer_id"] == str(customer.customer.id)


async def test_event_rolls_back_with_failed_business_transaction(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        customer = await create_customer(session)
        equipment = await create_equipment(session, customer.customer)
        complaint = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
        )
        await session.commit()
        complaint_id = complaint.id

    async with worker_session_factory() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        await complaint_service.submit_complaint(
            session,
            complaint,
            actor_for(customer),
        )
        await session.rollback()

    async with worker_session_factory() as session:
        event_count = await session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(
                OutboxEvent.deduplication_key == f"complaint.submitted:{complaint_id}"
            )
        )
        complaint = await session.get(Complaint, complaint_id)
        assert event_count == 0
        assert complaint is not None
        assert complaint.status.value == "draft"


async def test_event_creation_is_idempotent_by_deduplication_key(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    aggregate_id = uuid.uuid4()
    async with worker_session_factory() as session:
        first = await seed_outbox_event(
            session,
            aggregate_id=aggregate_id,
            deduplication_key="stable-key",
        )
        second = await create_event(
            session,
            OutboxEventType.COMPLAINT_SUBMITTED,
            aggregate_type="test_aggregate",
            aggregate_id=aggregate_id,
            payload={},
            deduplication_key="stable-key",
        )
        await session.commit()
        assert first.id == second.id

    async with worker_session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.deduplication_key == "stable-key")
        )
        assert count == 1


async def test_concurrent_claimers_never_claim_the_same_event(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        await seed_outbox_event(session)
        await seed_outbox_event(session)
        await seed_outbox_event(session)

    async def claim_once() -> list[uuid.UUID]:
        async with worker_session_factory() as session, session.begin():
            events = await claim_events(session, batch_size=10)
            return [event.id for event in events]

    batches = await asyncio.gather(claim_once(), claim_once())
    claimed = [event_id for batch in batches for event_id in batch]
    assert len(claimed) == len(set(claimed))
    assert len(claimed) >= 1


async def test_stale_processing_claim_is_recovered(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        event = await seed_outbox_event(session)

    async with worker_session_factory() as session, session.begin():
        claimed = await claim_events(session, batch_size=10)
        token = next(item.claim_token for item in claimed if item.id == event.id)
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == event.id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )

    async with worker_session_factory() as session, session.begin():
        recovered = await claim_events(session, batch_size=10)
        recovered_event = next(item for item in recovered if item.id == event.id)
        assert recovered_event.claim_token != token
        assert recovered_event.status is OutboxEventStatus.PROCESSING


async def test_retry_schedules_backoff_and_max_attempts_enters_dead(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        event = await seed_outbox_event(session)

    async with worker_session_factory() as session, session.begin():
        claimed = await claim_events(session, batch_size=10)
        item = next(row for row in claimed if row.id == event.id)
        await schedule_retry(session, item, "temporary failure")

    retried = await load_event(worker_session_factory, event.id)
    assert retried is not None
    assert retried.status is OutboxEventStatus.PENDING
    assert retried.attempt_count == 1
    assert retried.next_attempt_at > datetime.now(UTC) - timedelta(seconds=1)

    async with worker_session_factory() as session, session.begin():
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == event.id)
            .values(
                attempt_count=settings.outbox_max_attempts - 1,
                next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )

    async with worker_session_factory() as session, session.begin():
        claimed = await claim_events(session, batch_size=10)
        item = next(row for row in claimed if row.id == event.id)
        await schedule_retry(session, item, "final failure")

    terminal = await load_event(worker_session_factory, event.id)
    assert terminal is not None
    assert terminal.status is OutboxEventStatus.DEAD
    assert terminal.attempt_count == settings.outbox_max_attempts


def test_retry_delay_is_exponential_and_bounded() -> None:
    assert retry_delay(1) == settings.outbox_retry_base_seconds
    assert retry_delay(2) == settings.outbox_retry_base_seconds * 2
    assert retry_delay(50) == settings.outbox_retry_max_seconds


async def test_processing_failure_records_retry(
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with worker_session_factory() as session:
        event = await seed_outbox_event(session)

    claims = await claim_all(worker_session_factory)
    event_id, token = next(item for item in claims if item[0] == event.id)

    async def fail_delivery(*_: object) -> int:
        raise RuntimeError("simulated delivery failure")

    monkeypatch.setattr(processor, "deliver_in_app_event", fail_delivery)
    outcome = await processor.process_event(worker_session_factory, event_id, token)
    assert outcome.status == "retry"

    failed = await load_event(worker_session_factory, event.id)
    assert failed is not None
    assert failed.status is OutboxEventStatus.PENDING
    assert failed.attempt_count == 1
    assert "RuntimeError" in (failed.last_error or "")


async def test_invalid_payload_is_permanent(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        event = await seed_outbox_event(
            session,
            event_type=OutboxEventType.COMPLAINT_APPROVED,
            payload={},
        )

    claims = await claim_all(worker_session_factory)
    event_id, token = next(item for item in claims if item[0] == event.id)
    outcome = await processor.process_event(worker_session_factory, event_id, token)
    assert outcome.status == "dead"

    dead = await load_event(worker_session_factory, event.id)
    assert dead is not None
    assert dead.status is OutboxEventStatus.DEAD
    assert dead.attempt_count == 1
