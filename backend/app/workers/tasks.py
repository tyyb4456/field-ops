from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from celery.signals import worker_ready, worker_shutdown

from app.core.config import settings
from app.core.logging import configure_logging
from app.services.outbox.processor import dispatch_pending_batch, process_event
from app.workers.celery_app import celery_app
from app.workers.runtime import worker_session_factory

logger = logging.getLogger(__name__)


def _publish(event_id: uuid.UUID, claim_token: uuid.UUID) -> None:
    celery_app.send_task(
        "fieldops.outbox.process",
        args=[str(event_id), str(claim_token)],
        queue="outbox",
        task_id=f"outbox:{event_id}:{claim_token}",
        retry=True,
        retry_policy={
            "max_retries": 3,
            "interval_start": 0,
            "interval_step": 1,
            "interval_max": 3,
        },
    )


@celery_app.task(
    name="fieldops.outbox.process",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    ignore_result=True,
    soft_time_limit=settings.document_task_soft_time_limit_seconds,
    time_limit=settings.document_task_time_limit_seconds,
)
def process_outbox_event(
    self: Any,
    event_id: str,
    claim_token: str,
) -> dict[str, object]:
    async def run() -> dict[str, object]:
        async with worker_session_factory() as factory:
            outcome = await process_event(
                factory,
                uuid.UUID(event_id),
                uuid.UUID(claim_token),
            )
        return {
            "status": outcome.status,
            "notifications": outcome.notification_count,
            "chunks": outcome.chunk_count,
        }

    return asyncio.run(run())


@celery_app.task(
    name="fieldops.outbox.dispatch",
    bind=True,
    acks_late=True,
    ignore_result=True,
)
def dispatch_outbox_batch(self: Any, batch_size: int | None = None) -> dict[str, int]:
    async def publish(event_id: uuid.UUID, claim_token: uuid.UUID) -> None:
        await asyncio.to_thread(_publish, event_id, claim_token)

    async def run() -> dict[str, int]:
        async with worker_session_factory() as factory:
            summary = await dispatch_pending_batch(
                factory,
                publish,
                batch_size=batch_size,
            )
        return {
            "claimed": summary.claimed,
            "published": summary.published,
            "publish_failed": summary.publish_failed,
        }

    return asyncio.run(run())


@worker_ready.connect
def _worker_ready(**_: object) -> None:
    configure_logging(settings.log_level)
    logger.info(
        "Background worker ready",
        extra={"event": "worker_ready"},
    )


@worker_shutdown.connect
def _worker_shutdown(**_: object) -> None:
    logger.info(
        "Background worker shutting down",
        extra={"event": "worker_shutdown"},
    )
    celery_app.close()


__all__ = ["dispatch_outbox_batch", "process_outbox_event"]
