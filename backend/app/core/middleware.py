from __future__ import annotations

import json
import logging
import re
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.core.correlation import reset_correlation_id, set_correlation_id
from app.core.exceptions import AppError

logger = logging.getLogger("app.request")

REQUEST_ID_HEADER = "X-Request-ID"
MAX_REQUEST_ID_LENGTH = 128
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")

REQUEST_TOO_LARGE_CODE = "request_too_large"
REQUEST_TOO_LARGE_MESSAGE = "Request body exceeds the configured maximum allowed size."


def _header_value(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def resolve_request_id(value: str | None) -> str:
    if (
        value
        and len(value) <= MAX_REQUEST_ID_LENGTH
        and REQUEST_ID_PATTERN.fullmatch(value)
    ):
        return value
    return uuid.uuid4().hex


def _log_request(
    request: Request,
    request_id: str,
    status_code: int,
    duration_ms: float,
) -> None:
    logger.info(
        "%s %s %s %.2fms",
        request.method,
        request.url.path,
        status_code,
        duration_ms,
        extra={
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status_code": status_code,
            "duration_ms": duration_ms,
        },
    )


class RequestBodyLimitMiddleware:
    """Enforce a request-body bound without buffering the entire body.

    Multipart uploads receive a larger configured limit than ordinary JSON
    requests. Starlette spools uploaded files to disk rather than retaining
    them in memory. The middleware counts streamed bytes and rejects oversized
    bodies even when ``Content-Length`` is absent or incorrect.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_type = _header_value(scope, b"content-type") or ""
        limit = (
            settings.document_upload_request_limit_bytes
            if content_type.lower().startswith("multipart/form-data")
            else settings.max_request_body_bytes
        )
        content_length = _header_value(scope, b"content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError:
                declared_length = None
            if declared_length is not None and declared_length > limit:
                await self._send_too_large(scope, send)
                return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] != "http.request":
                return message
            received += len(message.get("body", b""))
            if received > limit:
                raise AppError(
                    REQUEST_TOO_LARGE_MESSAGE,
                    status_code=413,
                    code=REQUEST_TOO_LARGE_CODE,
                )
            return message

        await self.app(scope, limited_receive, send)

    async def _send_too_large(self, scope: Scope, send: Send) -> None:
        payload = json.dumps(
            {
                "error": {
                    "code": REQUEST_TOO_LARGE_CODE,
                    "message": REQUEST_TOO_LARGE_MESSAGE,
                }
            }
        ).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode("ascii")),
        ]
        request_id = scope.get("state", {}).get("request_id")
        if request_id:
            headers.append(
                (
                    REQUEST_ID_HEADER.lower().encode("ascii"),
                    str(request_id).encode("ascii"),
                )
            )
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": headers,
            }
        )
        await send({"type": "http.response.body", "body": payload})


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        request_id = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
        request.state.request_id = request_id
        correlation_token = set_correlation_id(request_id)

        started_at = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
            _log_request(request, request_id, 500, duration_ms)
            raise
        finally:
            reset_correlation_id(correlation_token)

        duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
        response.headers[REQUEST_ID_HEADER] = request_id
        _log_request(request, request_id, response.status_code, duration_ms)

        return response
