from __future__ import annotations

from fastapi import status

from app.services.shared.errors import DomainError


class AgentError(DomainError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "agent_error"


class AgentConfigurationError(AgentError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "agent_not_configured"


class AgentExecutionError(AgentError):
    status_code = status.HTTP_502_BAD_GATEWAY
    code = "agent_unavailable"


class AgentTimeoutError(AgentError):
    status_code = status.HTTP_504_GATEWAY_TIMEOUT
    code = "agent_timeout"


__all__ = [
    "AgentConfigurationError",
    "AgentError",
    "AgentExecutionError",
    "AgentTimeoutError",
]
