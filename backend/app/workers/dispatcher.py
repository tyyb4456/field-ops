from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.services.outbox.processor import (
    DispatchSummary,
    dispatch_pending_batch,
    outbox_status,
)

logger = logging.getLogger(__name__)

Publisher = Callable[[uuid.UUID, uuid.UUID], Awaitable[None]]


class OutboxDispatcher:
    """Independent, gracefully stoppable PostgreSQL outbox relay."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        publisher: Publisher,
        *,
        poll_interval_seconds: float | None = None,
        batch_size: int | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._publisher = publisher
        self._poll_interval = (
            poll_interval_seconds or settings.outbox_poll_interval_seconds
        )
        self._batch_size = batch_size or settings.outbox_batch_size
        self._stop_event = asyncio.Event()
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    @property
    def stopped(self) -> bool:
        return self._stop_event.is_set()

    def stop(self) -> None:
        self._stop_event.set()

    async def run_once(self) -> DispatchSummary:
        return await dispatch_pending_batch(
            self._session_factory,
            self._publisher,
            batch_size=self._batch_size,
        )

    async def run(self) -> None:
        self._started = True
        logger.info(
            "Outbox dispatcher started",
            extra={"event": "outbox_dispatcher_started"},
        )
        try:
            while not self._stop_event.is_set():
                try:
                    await self.run_once()
                except Exception as exc:
                    logger.exception(
                        "Outbox dispatcher cycle failed",
                        extra={
                            "event": "outbox_dispatcher_cycle_failed",
                            "error_type": type(exc).__name__,
                        },
                    )
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self._poll_interval,
                    )
                except TimeoutError:
                    continue
        finally:
            self._started = False
            logger.info(
                "Outbox dispatcher stopped",
                extra={"event": "outbox_dispatcher_stopped"},
            )

    async def status(self) -> dict[str, int]:
        async with self._session_factory() as session:
            return await outbox_status(session)


__all__ = ["OutboxDispatcher"]
