from __future__ import annotations

import pytest
from starlette.types import Message, Receive, Scope, Send

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.middleware import RequestBodyLimitMiddleware


def _scope(
    *,
    content_type: str,
    content_length: int | None = None,
) -> Scope:
    headers = [(b"content-type", content_type.encode("ascii"))]
    if content_length is not None:
        headers.append(
            (b"content-length", str(content_length).encode("ascii"))
        )
    return {
        "type": "http",
        "method": "POST",
        "path": "/upload",
        "headers": headers,
    }


async def test_declared_oversized_request_is_rejected_without_reading() -> None:
    sent: list[Message] = []
    read = False

    async def receive() -> Message:
        nonlocal read
        read = True
        return {"type": "http.request", "body": b"unused", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await receive()

    middleware = RequestBodyLimitMiddleware(app)
    await middleware(
        _scope(
            content_type="application/json",
            content_length=settings.max_request_body_bytes + 1,
        ),
        receive,
        send,
    )

    assert read is False
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413
    assert b"request_too_large" in sent[1]["body"]


async def test_streamed_body_limit_is_enforced_without_content_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "max_request_body_bytes", 4)
    body = b"too-large"
    delivered = False

    async def receive() -> Message:
        nonlocal delivered
        if delivered:
            return {"type": "http.request", "body": b"", "more_body": False}
        delivered = True
        return {
            "type": "http.request",
            "body": body,
            "more_body": False,
        }

    async def send(message: Message) -> None:
        del message

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await receive()

    middleware = RequestBodyLimitMiddleware(app)
    with pytest.raises(AppError) as exc_info:
        await middleware(
            _scope(content_type="application/json"),
            receive,
            send,
        )

    assert exc_info.value.status_code == 413
    assert exc_info.value.code == "request_too_large"
