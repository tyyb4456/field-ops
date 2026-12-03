from __future__ import annotations

from functools import lru_cache
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from app.core.config import settings
from app.services.agent.errors import AgentConfigurationError


def build_chat_model() -> BaseChatModel:
    """Construct the configured chat model without leaking vendor details.

    The rest of the agent code only depends on LangChain's ``BaseChatModel``.
    Provider selection and model naming come from configuration so the runtime
    can be changed without editing business services.
    """

    provider = settings.llm_provider

    if provider == "google":
        if not settings.google_api_key:
            raise AgentConfigurationError(
                "The AI provider is not configured. Set GOOGLE_API_KEY."
            )
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(
            model=settings.llm_model,
            google_api_key=settings.google_api_key,
            temperature=settings.llm_temperature,
            max_output_tokens=settings.llm_max_output_tokens,
            timeout=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
        )

    if provider == "xkiro":
        if not settings.xkiro_api_key:
            raise AgentConfigurationError(
                "The AI provider is not configured. Set XKIRO_API_KEY."
            )
        from langchain_openai import ChatOpenAI

        # ``ChatOpenAI`` is pydantic-based and its generated signature is not
        # visible to static type checkers, so the provider boundary is typed
        # through a plain mapping.
        params: dict[str, Any] = {
            "model": settings.xkiro_model,
            "api_key": settings.xkiro_api_key,
            "base_url": settings.xkiro_base_url,
            "temperature": settings.llm_temperature,
            "max_tokens": settings.llm_max_output_tokens,
            "timeout": settings.llm_timeout_seconds,
            "max_retries": settings.llm_max_retries,
        }
        return ChatOpenAI(**params)

    raise AgentConfigurationError(
        f"Unsupported LLM provider: {provider!r}."
    )


@lru_cache(maxsize=4)
def get_chat_model() -> BaseChatModel:
    """FastAPI dependency returning a cached, configured chat model."""

    return build_chat_model()


__all__ = ["build_chat_model", "get_chat_model"]
