from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Protocol

from app.core.config import settings
from app.services.notifications.contracts import DeliveryResult, EmailMessage

logger = logging.getLogger(__name__)


class PermanentDeliveryError(Exception):
    """Invalid input, missing configuration, or rejected provider request."""


class TemporaryDeliveryError(Exception):
    """Timeout, network, provider availability, or rate-limit failure."""


class ProviderTimeoutError(TemporaryDeliveryError):
    """The provider did not respond before the configured deadline."""


class DeliveryChannel(Protocol):
    async def deliver(self, message: EmailMessage) -> DeliveryResult: ...


@dataclass(slots=True)
class EmailDeliveryService:
    """Apply a bounded timeout and normalize provider errors for retries."""

    adapter: DeliveryChannel
    timeout_seconds: float = 5.0

    async def send(self, message: EmailMessage) -> DeliveryResult:
        try:
            return await asyncio.wait_for(
                self.adapter.deliver(message),
                timeout=self.timeout_seconds,
            )
        except TimeoutError as exc:
            raise ProviderTimeoutError("The email provider timed out.") from exc
        except (PermanentDeliveryError, TemporaryDeliveryError):
            raise
        except Exception as exc:
            raise TemporaryDeliveryError(
                "The email provider failed unexpectedly."
            ) from exc


@dataclass(slots=True)
class InAppDelivery:
    """The in-app channel is persisted by the outbox event handler.

    This marker avoids conflating a database insert with an external email.
    """

    async def deliver(self, message: EmailMessage) -> DeliveryResult:
        return DeliveryResult(delivered=True, detail="in_app_persisted")


@dataclass(slots=True)
class DevelopmentEmailDelivery:
    """Explicit non-sending development adapter; no SMTP/provider is implied."""

    enabled: bool = False

    async def deliver(self, message: EmailMessage) -> DeliveryResult:
        if not self.enabled:
            raise PermanentDeliveryError(
                "Email delivery is disabled; configure a real provider before enabling it."
            )
        # Deliberately does not claim to send. A future configured adapter
        # implements this same boundary and supplies a provider message ID.
        return DeliveryResult(
            delivered=False,
            detail="development_adapter_did_not_send",
        )


class RecordingEmailDelivery(DevelopmentEmailDelivery):
    """Test/development recording adapter, never an external integration."""

    def __init__(self, *, enabled: bool = True) -> None:
        super().__init__(enabled=enabled)
        self.messages: list[EmailMessage] = []
        self._keys: set[str] = set()

    async def deliver(self, message: EmailMessage) -> DeliveryResult:
        if not self.enabled:
            raise PermanentDeliveryError("Email delivery is disabled.")
        if message.idempotency_key in self._keys:
            return DeliveryResult(
                delivered=True,
                detail="duplicate_suppressed",
                provider_message_id=message.idempotency_key,
            )
        await asyncio.sleep(0)
        self.messages.append(message)
        self._keys.add(message.idempotency_key)
        logger.info(
            "Development email recorded, not sent",
            extra={"event": "development_email_recorded"},
        )
        return DeliveryResult(
            delivered=True,
            detail="recorded_not_sent",
            provider_message_id=message.idempotency_key,
        )


def default_email_delivery() -> DeliveryChannel:
    return DevelopmentEmailDelivery(enabled=settings.email_delivery_enabled)


__all__ = [
    "DeliveryChannel",
    "DevelopmentEmailDelivery",
    "EmailDeliveryService",
    "InAppDelivery",
    "PermanentDeliveryError",
    "ProviderTimeoutError",
    "RecordingEmailDelivery",
    "TemporaryDeliveryError",
    "default_email_delivery",
]
