from __future__ import annotations

from celery import Celery
from kombu import Queue

from app.core.config import settings

celery_app = Celery(
    "fieldops",
    broker=settings.redis_url,
    include=["app.workers.tasks"],
)

celery_app.conf.update(
    accept_content=["json"],
    task_serializer="json",
    result_serializer="json",
    enable_utc=True,
    timezone="UTC",
    task_ignore_result=True,
    task_track_started=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    worker_concurrency=settings.outbox_concurrency,
    task_soft_time_limit=settings.outbox_task_soft_time_limit_seconds,
    task_time_limit=settings.outbox_task_time_limit_seconds,
    broker_connection_retry_on_startup=True,
    broker_transport_options={
        "socket_connect_timeout": settings.redis_socket_connect_timeout_seconds,
        "socket_timeout": settings.redis_socket_timeout_seconds,
        "retry_on_timeout": True,
        "max_retries": 3,
        "visibility_timeout": max(
            int(settings.outbox_lease_seconds * 2),
            settings.outbox_task_time_limit_seconds * 2,
        ),
    },
    task_routes={
        "fieldops.outbox.process": {"queue": "outbox"},
        "fieldops.outbox.dispatch": {"queue": "outbox"},
    },
    task_queues=(
        Queue("outbox", routing_key="outbox"),
        Queue("celery", routing_key="celery"),
    ),
    task_default_queue="celery",
    task_default_routing_key="celery",
)

__all__ = ["celery_app"]
