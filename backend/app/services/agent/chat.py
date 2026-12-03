from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.enums import MessageSenderType
from app.models.message import Message
from app.schemas.chat import ChatRequest, SourceReference
from app.schemas.complaint_intake import ComplaintIntakeState
from app.schemas.message import MessageCreate
from app.services.agent.intake_analyzer import ComplaintIntakeAnalyzer
from app.services.agent.prompts import PROMPT_VERSION
from app.services.agent.runner import run_conversation_agent
from app.services.complaints.intake import (
    apply_intake_analysis,
    load_intake_state,
)
from app.services.conversations import conversations as conversation_service
from app.services.equipment.equipment import list_customer_equipment
from app.services.shared.actor import ActorContext
from app.services.shared.errors import ConflictError

logger = logging.getLogger(__name__)

_HUMAN_SENDERS = {
    MessageSenderType.CUSTOMER,
    MessageSenderType.ADMIN,
    MessageSenderType.TECHNICIAN,
}


@dataclass(frozen=True, slots=True)
class ChatResult:
    conversation_id: uuid.UUID
    user_message: Message
    assistant_message: Message
    sources: list[SourceReference]
    metadata: dict[str, Any]


def _sender_type_for_actor(actor: ActorContext) -> MessageSenderType:
    if actor.is_customer:
        return MessageSenderType.CUSTOMER
    if actor.is_technician:
        return MessageSenderType.TECHNICIAN
    return MessageSenderType.ADMIN


def _idempotency_key(
    conversation_id: uuid.UUID,
    client_request_id: str | None,
) -> str | None:
    if client_request_id is None:
        return None
    return f"chat:{conversation_id}:{client_request_id}"


def _message_to_history(message: Message) -> AnyMessage | None:
    content = (message.content or "").strip()
    if not content:
        return None
    if message.sender_type is MessageSenderType.AI_AGENT:
        return AIMessage(content=content)
    if message.sender_type in _HUMAN_SENDERS:
        return HumanMessage(content=content)
    return None


async def load_conversation_history(
    session: AsyncSession,
    conversation_id: uuid.UUID,
    *,
    limit: int | None = None,
) -> list[AnyMessage | dict[str, Any]]:
    """Load a bounded, chronological history window for the agent."""

    selected_limit = limit or settings.conversation_history_limit
    messages = await conversation_service.list_recent_messages(
        session,
        conversation_id,
        limit=selected_limit,
    )
    history: list[AnyMessage | dict[str, Any]] = []
    for message in messages:
        converted = _message_to_history(message)
        if converted is not None:
            history.append(converted)
    return history


def _parse_sources(metadata: dict[str, Any]) -> list[SourceReference]:
    raw_sources = metadata.get("sources")
    if not isinstance(raw_sources, list):
        return []
    sources: list[SourceReference] = []
    for raw in raw_sources:
        try:
            sources.append(SourceReference.model_validate(raw))
        except (ValidationError, TypeError):
            logger.warning("Ignoring malformed stored agent source metadata")
    return sources


def _model_name(model: BaseChatModel) -> str:
    for attribute in ("model_name", "model"):
        value = getattr(model, attribute, None)
        if isinstance(value, str) and value:
            return value
    if settings.llm_provider == "xkiro":
        return settings.xkiro_model
    return settings.llm_model


def _intake_metadata(
    state: ComplaintIntakeState | None,
) -> dict[str, Any]:
    if state is None:
        return {
            "status": "not_started",
            "missing_fields": [],
            "submitted_complaint_id": None,
        }
    return {
        "status": state.status.value,
        "missing_fields": state.missing_fields,
        "submitted_complaint_id": (
            str(state.submitted_complaint_id)
            if state.submitted_complaint_id is not None
            else None
        ),
    }


async def _find_replay(
    session: AsyncSession,
    conversation_id: uuid.UUID,
    idempotency_key: str,
) -> ChatResult | None:
    user_message = await conversation_service.find_message_by_external_id(
        session,
        conversation_id,
        idempotency_key,
    )
    if user_message is None:
        return None

    assistant_message = await conversation_service.find_agent_reply(
        session,
        conversation_id,
        user_message.id,
    )
    if assistant_message is None:
        raise ConflictError(
            "The original chat request is still being processed."
        )

    metadata = assistant_message.message_metadata or {}
    agent_metadata = metadata.get("agent")
    response_metadata: dict[str, Any] = (
        dict(agent_metadata) if isinstance(agent_metadata, dict) else {}
    )
    response_metadata["idempotent_replay"] = True

    return ChatResult(
        conversation_id=conversation_id,
        user_message=user_message,
        assistant_message=assistant_message,
        sources=_parse_sources(metadata),
        metadata=response_metadata,
    )


async def send_chat_message(
    session: AsyncSession,
    conversation_id: uuid.UUID,
    actor: ActorContext,
    payload: ChatRequest,
    *,
    model: BaseChatModel,
    analyzer: ComplaintIntakeAnalyzer | None = None,
) -> ChatResult:
    """Persist a user turn, run the agent, and persist the assistant reply.

    Services only flush. The route owns the commit boundary, so any provider
    or tool failure rolls the whole turn back instead of leaving a user
    message without a reply.
    """

    conversation = await conversation_service.get_conversation_for_actor(
        session,
        conversation_id,
        actor,
        for_update=True,
    )

    idempotency_key = _idempotency_key(
        conversation.id,
        payload.client_request_id,
    )
    if idempotency_key is not None:
        replay = await _find_replay(
            session,
            conversation.id,
            idempotency_key,
        )
        if replay is not None:
            return replay

    user_metadata: dict[str, Any] = {}
    if payload.client_request_id is not None:
        user_metadata["chat_client_request_id"] = payload.client_request_id

    user_message = await conversation_service.add_message(
        session,
        conversation,
        actor,
        MessageCreate(
            sender_type=_sender_type_for_actor(actor),
            content=payload.content,
            external_message_id=idempotency_key,
            message_metadata=user_metadata,
        ),
    )

    history = await load_conversation_history(session, conversation.id)
    intake_state = load_intake_state(conversation)

    if (
        analyzer is not None
        and actor.is_customer
        and actor.customer_id is not None
    ):
        equipment_candidates, _ = await list_customer_equipment(
            session,
            actor.customer_id,
            limit=50,
            offset=0,
        )
        try:
            analysis = await analyzer.analyze(
                history=history,
                state=intake_state,
                equipment_candidates=equipment_candidates,
            )
            intake_state = await apply_intake_analysis(
                session,
                conversation,
                actor,
                analysis,
                source_message_id=user_message.id,
            )
        except Exception:  # noqa: BLE001 - extraction must not break chat
            logger.warning(
                "Complaint intake analysis failed",
                extra={
                    "conversation_id": str(conversation.id),
                    "error_type": "analysis_failure",
                },
            )
            intake_state = load_intake_state(conversation)

    run = await run_conversation_agent(
        session,
        actor,
        history,
        model=model,
        conversation_id=conversation.id,
        intake_state=intake_state,
    )
    intake_state = load_intake_state(conversation)

    agent_metadata: dict[str, Any] = {
        "provider": settings.llm_provider,
        "model": _model_name(model),
        "prompt_version": PROMPT_VERSION,
        "tool_calls": run.tool_calls,
        "model_calls": run.model_calls,
        "history_messages": run.history_messages,
        "complaint_intake": _intake_metadata(intake_state),
    }
    assistant_metadata: dict[str, Any] = {
        "agent": agent_metadata,
        "sources": [
            source.model_dump(mode="json") for source in run.sources
        ],
        "in_reply_to_message_id": str(user_message.id),
    }

    assistant_message = await conversation_service.add_agent_message(
        session,
        conversation,
        content=run.answer,
        metadata=assistant_metadata,
    )

    logger.info(
        "Agent conversation turn completed",
        extra={
            "conversation_id": str(conversation.id),
            "message_id": str(assistant_message.id),
            "tool_calls": run.tool_calls,
            "llm_provider": settings.llm_provider,
            "llm_model": agent_metadata["model"],
            "prompt_version": PROMPT_VERSION,
        },
    )

    return ChatResult(
        conversation_id=conversation.id,
        user_message=user_message,
        assistant_message=assistant_message,
        sources=run.sources,
        metadata={**agent_metadata, "idempotent_replay": False},
    )


__all__ = ["ChatResult", "load_conversation_history", "send_chat_message"]
