from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import uuid

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.logging import configure_logging
from app.services.outbox.processor import outbox_status
from app.workers.celery_app import celery_app
from app.workers.dispatcher import OutboxDispatcher
from app.workers.tasks import _publish

logger = logging.getLogger(__name__)


async def _publish_async(event_id: uuid.UUID, claim_token: uuid.UUID) -> None:
    await asyncio.to_thread(_publish, event_id, claim_token)


def _factory() -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        echo=settings.db_echo,
        connect_args={"timeout": settings.db_connect_timeout},
    )
    factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    return engine, factory


async def _run() -> None:
    engine, factory = _factory()
    dispatcher = OutboxDispatcher(factory, _publish_async)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, dispatcher.stop)
        except NotImplementedError:
            pass
    try:
        await dispatcher.run()
    finally:
        celery_app.close()
        await engine.dispose()


async def _once() -> int:
    engine, factory = _factory()
    try:
        summary = await OutboxDispatcher(factory, _publish_async).run_once()
        print(
            json.dumps(
                {
                    "claimed": summary.claimed,
                    "published": summary.published,
                    "publish_failed": summary.publish_failed,
                }
            )
        )
        return 0
    finally:
        celery_app.close()
        await engine.dispose()


async def _status() -> int:
    engine, factory = _factory()
    try:
        async with factory() as session:
            counts = await outbox_status(session)
        print(json.dumps(counts, sort_keys=True))
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    configure_logging(settings.log_level)
    parser = argparse.ArgumentParser(description="FieldOps outbox dispatcher")
    parser.add_argument(
        "command",
        choices=("run", "once", "status"),
        help="run continuously, dispatch one batch, or print event counts",
    )
    args = parser.parse_args()
    if args.command == "run":
        asyncio.run(_run())
        return 0
    if args.command == "once":
        return asyncio.run(_once())
    return asyncio.run(_status())


if __name__ == "__main__":
    raise SystemExit(main())
