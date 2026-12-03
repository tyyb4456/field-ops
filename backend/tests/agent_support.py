from __future__ import annotations

import json
import time
import uuid
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document_chunk import DocumentChunk
from app.models.enums import (
    DocumentProcessingStatus,
    EquipmentDocumentType,
)
from app.models.equipment import Equipment
from app.models.equipment_document import EquipmentDocument
from app.models.user import User
from app.services.rag.embeddings import (
    DeterministicEmbeddingProvider,
    EmbeddingService,
)


class ScriptedChatModel(BaseChatModel):
    """Deterministic chat model that replays scripted messages."""

    responses: list[BaseMessage]
    i: int = 0
    loop_last: bool = False
    sleep: float | None = None
    error: Any = None
    calls: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted-chat-model"

    def bind_tools(
        self,
        tools: Any,
        *,
        tool_choice: Any = None,
        **kwargs: Any,
    ) -> ScriptedChatModel:
        del tools, tool_choice, kwargs
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        self.calls.append(list(messages))
        if self.sleep is not None:
            time.sleep(self.sleep)
        if self.error is not None:
            raise self.error
        if not self.responses:
            raise RuntimeError("ScriptedChatModel has no responses")
        if self.i < len(self.responses):
            response = self.responses[self.i]
        else:
            response = self.responses[-1]
        if self.i < len(self.responses) - 1 or self.loop_last:
            self.i += 1
        generation = ChatGeneration(message=response)
        return ChatResult(generations=[generation])


def tool_call(
    name: str,
    args: dict[str, Any],
    *,
    call_id: str = "call_1",
) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": name,
                "args": args,
                "id": call_id,
                "type": "tool_call",
            }
        ],
    )


def text_message(text: str) -> AIMessage:
    return AIMessage(content=text)


def fake_embeddings() -> EmbeddingService:
    return EmbeddingService(
        DeterministicEmbeddingProvider(dimensions=768),
        batch_size=8,
        timeout_seconds=5,
        max_retries=0,
    )


async def create_ready_document(
    session: AsyncSession,
    *,
    admin: User,
    customer: User,
    equipment: Equipment,
    title: str,
    content: str,
    document_type: EquipmentDocumentType = EquipmentDocumentType.MANUAL,
    page_start: int | None = 1,
    page_end: int | None = 1,
    chunk_metadata: dict[str, Any] | None = None,
) -> tuple[EquipmentDocument, DocumentChunk]:
    embeddings = fake_embeddings()
    customer_id = customer.customer.id
    document = EquipmentDocument(
        equipment_id=equipment.id,
        customer_id=customer_id,
        manufacturer=equipment.manufacturer,
        model=equipment.model,
        title=title,
        document_type=document_type,
        storage_uri=f"documents/{uuid.uuid4()}/{uuid.uuid4().hex}.txt",
        mime_type="text/plain",
        file_size=len(content),
        original_filename=f"{uuid.uuid4().hex}.txt",
        checksum="a" * 64,
        ingestion_revision=1,
        ready_revision=1,
        chunk_count=1,
        processing_status=DocumentProcessingStatus.READY,
        uploaded_by_id=admin.id,
    )
    session.add(document)
    await session.flush()

    vector = (await embeddings.embed_documents([content]))[0]
    chunk = DocumentChunk(
        document_id=document.id,
        equipment_id=equipment.id,
        customer_id=customer_id,
        ingestion_revision=1,
        chunk_index=0,
        content=content,
        page_start=page_start,
        page_end=page_end,
        chunk_metadata=chunk_metadata or {"title": title},
        embedding=vector,
        embedding_model=embeddings.model_name,
        is_active=True,
    )
    session.add(chunk)
    await session.flush()
    return document, chunk


def tool_by_name(tools: list[BaseTool], name: str) -> BaseTool:
    for tool in tools:
        if tool.name == name:
            return tool
    raise AssertionError(f"Tool not found: {name}")


async def invoke_tool(
    tools: list[BaseTool],
    name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    result = await tool_by_name(tools, name).ainvoke(args)
    return json.loads(result)


__all__ = [
    "ScriptedChatModel",
    "create_ready_document",
    "fake_embeddings",
    "invoke_tool",
    "text_message",
    "tool_by_name",
    "tool_call",
]
