from __future__ import annotations

import asyncio
import uuid

import pytest

from app.services.notifications.contracts import DeliveryResult, EmailMessage
from app.services.notifications.delivery import (
    DeliveryChannel,
    DevelopmentEmailDelivery,
    EmailDeliveryService,
    PermanentDeliveryError,
    ProviderTimeoutError,
    RecordingEmailDelivery,
    TemporaryDeliveryError,
)


def message() -> EmailMessage:
    return EmailMessage(
        recipient="customer@example.com",
        subject="Work completed",
        body="Work order WO-1 has been completed.",
        idempotency_key=str(uuid.uuid4()),
    )


async def test_disabled_development_adapter_never_claims_delivery() -> None:
    adapter = DevelopmentEmailDelivery(enabled=False)
    with pytest.raises(PermanentDeliveryError):
        await adapter.deliver(message())

    enabled = DevelopmentEmailDelivery(enabled=True)
    result = await enabled.deliver(message())
    assert result.delivered is False
    assert result.detail == "development_adapter_did_not_send"


async def test_recording_adapter_suppresses_duplicate_keys() -> None:
    adapter = RecordingEmailDelivery()
    item = message()
    first = await adapter.deliver(item)
    second = await adapter.deliver(item)
    assert first.detail == "recorded_not_sent"
    assert second.detail == "duplicate_suppressed"
    assert adapter.messages == [item]


async def test_delivery_timeout_becomes_retryable_error() -> None:
    class SlowAdapter:
        async def deliver(self, item: EmailMessage) -> DeliveryResult:
            await asyncio.sleep(0.05)
            return DeliveryResult(delivered=True)

    service = EmailDeliveryService(adapter=SlowAdapter(), timeout_seconds=0.001)
    with pytest.raises(ProviderTimeoutError):
        await service.send(message())


async def test_provider_errors_are_preserved_and_unknown_errors_retry() -> None:
    class PermanentAdapter:
        async def deliver(self, item: EmailMessage) -> DeliveryResult:
            raise PermanentDeliveryError("rejected")

    class TemporaryAdapter:
        async def deliver(self, item: EmailMessage) -> DeliveryResult:
            raise TemporaryDeliveryError("unavailable")

    class UnknownAdapter:
        async def deliver(self, item: EmailMessage) -> DeliveryResult:
            raise RuntimeError("provider bug")

    with pytest.raises(PermanentDeliveryError):
        await EmailDeliveryService(adapter=PermanentAdapter()).send(message())
    with pytest.raises(TemporaryDeliveryError):
        await EmailDeliveryService(adapter=TemporaryAdapter()).send(message())
    with pytest.raises(TemporaryDeliveryError):
        await EmailDeliveryService(adapter=UnknownAdapter()).send(message())


def test_delivery_channel_protocol_is_structural() -> None:
    adapter: DeliveryChannel = RecordingEmailDelivery()
    assert hasattr(adapter, "deliver")
