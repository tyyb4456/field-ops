from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ToolCallLimitMiddleware,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    BaseMessage,
    ToolMessage,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.schemas.chat import SourceReference
from app.schemas.complaint_intake import ComplaintIntakeState
from app.services.agent.errors import (
    AgentError,
    AgentExecutionError,
    AgentTimeoutError,
)
from app.services.agent.intake_tools import build_intake_tools
from app.services.agent.prompts import build_system_prompt
from app.services.agent.sources import SourceCollector
from app.services.agent.tools import build_readonly_tools
from app.services.shared.actor import ActorContext

logger = logging.getLogger(__name__)

_FALLBACK_ANSWER = (
    "I'm sorry, I couldn't produce a response just now. Please try again."
)


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    answer: str
    sources: list[SourceReference]
    tool_calls: int
    model_calls: int
    history_messages: int


async def run_conversation_agent(
    session: AsyncSession,
    actor: ActorContext,
    history: list[AnyMessage | dict[str, Any]],
    *,
    model: BaseChatModel,
    conversation_id: uuid.UUID | None = None,
    intake_state: ComplaintIntakeState | None = None,
) -> AgentRunResult:
    """Execute the agent for one authorized conversation turn.

    The agent never receives database or network access beyond the tools
    created here. Tools are bound to the trusted ``actor`` and a frozen
    per-request source collector.
    """

    collector = SourceCollector()
    tools = build_readonly_tools(session, actor, collector)
    if conversation_id is not None and actor.is_customer:
        tools.extend(
            build_intake_tools(session, actor, conversation_id)
        )
    system_prompt = build_system_prompt(intake_state)
    middleware: list[AgentMiddleware[Any, Any, Any]] = [
        ToolCallLimitMiddleware(
            run_limit=settings.agent_max_tool_calls,
            exit_behavior="end",
        ),
        ModelCallLimitMiddleware(
            run_limit=settings.agent_max_model_calls,
            exit_behavior="end",
        ),
    ]

    try:
        agent = create_agent(
            model=model,
            tools=tools,
            system_prompt=system_prompt,
            middleware=middleware,
            name="fieldops_assistant",
        )
        result: dict[str, Any] = await asyncio.wait_for(
            agent.ainvoke({"messages": history}),
            timeout=settings.agent_execution_timeout_seconds,
        )
    except TimeoutError as exc:
        raise AgentTimeoutError(
            "The AI assistant timed out. Please try again."
        ) from exc
    except AgentError:
        raise
    except Exception as exc:  # provider boundary normalization
        logger.warning(
            "Agent execution failed",
            extra={
                "error_type": type(exc).__name__,
                "llm_provider": settings.llm_provider,
                "llm_model": settings.llm_model,
            },
        )
        raise AgentExecutionError(
            "The AI assistant is temporarily unavailable."
        ) from exc

    messages = result.get("messages", [])
    answer = _extract_answer(messages)
    tool_calls = sum(
        1 for message in messages if isinstance(message, ToolMessage)
    )
    model_calls = sum(
        1 for message in messages if isinstance(message, AIMessage)
    )

    return AgentRunResult(
        answer=answer,
        sources=collector.sources,
        tool_calls=tool_calls,
        model_calls=model_calls,
        history_messages=len(history),
    )


def _extract_answer(messages: list[BaseMessage]) -> str:
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            text = message.text.strip()
            if text:
                return text
    return _FALLBACK_ANSWER


__all__ = ["AgentRunResult", "run_conversation_agent"]
