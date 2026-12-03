from __future__ import annotations

from enum import Enum
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from app.services.rag import EMBEDDING_DIMENSIONS, EMBEDDING_MODEL

BACKEND_DIR = Path(__file__).resolve().parents[2]

DEFAULT_DATABASE_URL = "postgresql+asyncpg://fieldops:fieldops@localhost:5432/fieldops"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"

DEFAULT_CORS_ORIGINS = "http://localhost:5173,http://127.0.0.1:5173"

DEFAULT_XKIRO_BASE_URL = "https://api.xkiro.com/v1"
DEFAULT_XKIRO_MODEL = "mistralai/mistral-large-2512"

VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
SAFE_TLS_MODES = frozenset({"require", "verify-ca", "verify-full"})
WEAK_DATABASE_PASSWORDS = frozenset(
    {
        "fieldops",
        "changeme",
        "password",
        "postgres",
        "admin",
        "root",
        "test",
        "secret",
        "123456",
        "letmein",
        "qwerty",
    }
)
WEAK_DATABASE_CREDENTIAL_PAIRS = frozenset(
    {
        "fieldops:fieldops",
        "postgres:postgres",
        "admin:admin",
        "root:root",
        "test:test",
        "user:password",
        "user:pass",
    }
)

class Environment(str, Enum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "FieldOps AI"
    app_version: str = "0.1.0"
    environment: Environment = Environment.DEVELOPMENT
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    database_url: str = DEFAULT_DATABASE_URL
    redis_url: str = DEFAULT_REDIS_URL
    cors_origins: str = DEFAULT_CORS_ORIGINS
    cors_allow_credentials: bool = True
    log_level: str = "INFO"
    max_request_body_bytes: int = Field(default=1_048_576, ge=1)

    document_storage_backend: str = "local"
    document_storage_root: Path = BACKEND_DIR / "var" / "document_storage"
    document_max_file_size_bytes: int = Field(
        default=20 * 1024 * 1024,
        ge=1,
        le=100 * 1024 * 1024,
    )
    document_multipart_overhead_bytes: int = Field(
        default=1024 * 1024,
        ge=1024,
    )
    document_chunk_size_chars: int = Field(default=1_000, ge=200, le=8_000)
    document_chunk_overlap_chars: int = Field(default=150, ge=0, le=2_000)
    document_task_soft_time_limit_seconds: int = Field(default=90, ge=1)
    document_task_time_limit_seconds: int = Field(default=110, ge=1)

    embedding_provider: str = "google"
    embedding_model: str = EMBEDDING_MODEL
    embedding_dimensions: int = Field(default=EMBEDDING_DIMENSIONS, ge=1)
    embedding_batch_size: int = Field(default=16, ge=1, le=128)
    embedding_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    embedding_max_retries: int = Field(default=2, ge=0, le=5)

    retrieval_default_top_k: int = Field(default=5, ge=1, le=50)
    retrieval_max_top_k: int = Field(default=50, ge=1, le=100)

    # Conversational agent. The provider factory keeps business services
    # decoupled from any single vendor SDK.
    llm_provider: str = "google"
    llm_model: str = "gemini-2.5-flash"
    llm_temperature: float = Field(default=0.2, ge=0, le=2)
    llm_max_output_tokens: int = Field(default=1_024, ge=1, le=32_768)
    llm_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    llm_max_retries: int = Field(default=2, ge=0, le=5)

    agent_max_tool_calls: int = Field(default=8, ge=1, le=50)
    agent_max_model_calls: int = Field(default=6, ge=1, le=50)
    agent_execution_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        le=300,
    )
    conversation_history_limit: int = Field(default=20, ge=1, le=200)

    clerk_secret_key: str | None = None
    clerk_jwt_key: str | None = None
    clerk_authorized_parties: str = DEFAULT_CORS_ORIGINS

    auth_bootstrap_rate_limit_per_ip: int = Field(default=30, ge=1)
    auth_bootstrap_rate_limit_per_subject: int = Field(default=10, ge=1)
    auth_bootstrap_rate_limit_window_seconds: int = Field(default=60, ge=1)

    celery_task_always_eager: bool = False
    outbox_poll_interval_seconds: float = Field(default=5.0, gt=0)
    outbox_batch_size: int = Field(default=50, ge=1, le=500)
    outbox_max_attempts: int = Field(default=5, ge=1, le=100)
    outbox_retry_base_seconds: float = Field(default=5.0, gt=0)
    outbox_retry_max_seconds: float = Field(default=300.0, ge=1)
    outbox_lease_seconds: float = Field(default=120.0, gt=0)
    outbox_concurrency: int = Field(default=4, ge=1, le=100)
    outbox_task_soft_time_limit_seconds: int = Field(default=45, ge=1)
    outbox_task_time_limit_seconds: int = Field(default=60, ge=1)
    redis_socket_connect_timeout_seconds: float = Field(default=3.0, gt=0)
    redis_socket_timeout_seconds: float = Field(default=5.0, gt=0)
    email_delivery_enabled: bool = False

    @model_validator(mode="after")
    def validate_outbox_timeouts(self) -> Settings:
        if self.outbox_lease_seconds <= self.outbox_task_time_limit_seconds:
            raise ValueError(
                "OUTBOX_LEASE_SECONDS must exceed OUTBOX_TASK_TIME_LIMIT_SECONDS"
            )
        if (
            self.outbox_task_time_limit_seconds
            <= self.outbox_task_soft_time_limit_seconds
        ):
            raise ValueError(
                "OUTBOX_TASK_TIME_LIMIT_SECONDS must exceed "
                "OUTBOX_TASK_SOFT_TIME_LIMIT_SECONDS"
            )
        if self.outbox_retry_max_seconds < self.outbox_retry_base_seconds:
            raise ValueError(
                "OUTBOX_RETRY_MAX_SECONDS must be at least "
                "OUTBOX_RETRY_BASE_SECONDS"
            )
        if (
            self.document_task_time_limit_seconds
            <= self.document_task_soft_time_limit_seconds
        ):
            raise ValueError(
                "DOCUMENT_TASK_TIME_LIMIT_SECONDS must exceed "
                "DOCUMENT_TASK_SOFT_TIME_LIMIT_SECONDS"
            )
        if self.outbox_lease_seconds <= self.document_task_time_limit_seconds:
            raise ValueError(
                "OUTBOX_LEASE_SECONDS must exceed "
                "DOCUMENT_TASK_TIME_LIMIT_SECONDS"
            )
        return self

    @field_validator("document_storage_backend")
    @classmethod
    def validate_document_storage_backend(cls, value: str) -> str:
        backend = value.strip().lower()
        if backend != "local":
            raise ValueError(
                "DOCUMENT_STORAGE_BACKEND must be 'local'; object storage "
                "requires a new storage adapter"
            )
        return backend

    @field_validator("document_storage_root")
    @classmethod
    def validate_document_storage_root(cls, value: Path) -> Path:
        root = value if value.is_absolute() else BACKEND_DIR / value
        root = root.resolve()
        if root == Path("/"):
            raise ValueError("DOCUMENT_STORAGE_ROOT must not be the filesystem root")
        return root

    @field_validator("document_chunk_overlap_chars")
    @classmethod
    def validate_chunk_overlap(cls, value: int, info: ValidationInfo) -> int:
        size = info.data.get("document_chunk_size_chars")
        if size is not None and value >= size:
            raise ValueError(
                "DOCUMENT_CHUNK_OVERLAP_CHARS must be smaller than "
                "DOCUMENT_CHUNK_SIZE_CHARS"
            )
        return value

    @field_validator("embedding_provider")
    @classmethod
    def validate_embedding_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        if provider not in {"google", "fake"}:
            raise ValueError("EMBEDDING_PROVIDER must be 'google' or 'fake'")
        return provider

    @field_validator("embedding_model")
    @classmethod
    def validate_embedding_model(cls, value: str) -> str:
        model = value.strip()
        if not model:
            raise ValueError("EMBEDDING_MODEL must not be blank")
        return model

    @field_validator("llm_provider")
    @classmethod
    def validate_llm_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        if provider not in {"google", "xkiro"}:
            raise ValueError("LLM_PROVIDER must be 'google' or 'xkiro'")
        return provider

    @field_validator("llm_model")
    @classmethod
    def validate_llm_model(cls, value: str) -> str:
        model = value.strip()
        if not model:
            raise ValueError("LLM_MODEL must not be blank")
        return model

    @field_validator("embedding_dimensions")
    @classmethod
    def validate_embedding_dimensions(cls, value: int) -> int:
        if value != EMBEDDING_DIMENSIONS:
            raise ValueError(
                f"EMBEDDING_DIMENSIONS must be {EMBEDDING_DIMENSIONS} to match "
                "the document_chunks vector column; changing dimensions "
                "requires a migration and re-embedding"
            )
        return value

    @model_validator(mode="after")
    def validate_retrieval_limits(self) -> Settings:
        if self.retrieval_default_top_k > self.retrieval_max_top_k:
            raise ValueError(
                "RETRIEVAL_DEFAULT_TOP_K must not exceed RETRIEVAL_MAX_TOP_K"
            )
        return self

    google_api_key: str | None = None

    xkiro_api_key: str | None = None
    xkiro_base_url: str = DEFAULT_XKIRO_BASE_URL
    xkiro_model: str = DEFAULT_XKIRO_MODEL

    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout: float = Field(default=30.0, gt=0)
    db_connect_timeout: float = Field(default=5.0, gt=0)
    db_echo: bool = False
    db_require_tls: bool = True

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if value.startswith("postgres://"):
            return value.replace("postgres://", "postgresql+asyncpg://", 1)
        if value.startswith("postgresql://"):
            return value.replace("postgresql://", "postgresql+asyncpg://", 1)
        return value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str) -> str:
        try:
            url = make_url(value)
        except (ArgumentError, ValueError) as exc:
            raise ValueError("DATABASE_URL must be a valid PostgreSQL URL") from exc

        if url.drivername != "postgresql+asyncpg":
            raise ValueError(
                "DATABASE_URL must use the asyncpg driver (postgresql+asyncpg://...)"
            )

        if not url.host:
            raise ValueError("DATABASE_URL must include a hostname")

        if not url.database:
            raise ValueError("DATABASE_URL must include a database name")

        if url.port is not None:
            try:
                port = int(url.port)
            except (TypeError, ValueError) as exc:
                raise ValueError("DATABASE_URL must include a valid port") from exc
            if not 1 <= port <= 65535:
                raise ValueError("DATABASE_URL port must be between 1 and 65535")

        return value

    @field_validator("api_v1_prefix")
    @classmethod
    def validate_api_v1_prefix(cls, value: str) -> str:
        prefix = value.strip()
        if not prefix.startswith("/"):
            prefix = f"/{prefix}"
        return prefix.rstrip("/") or "/"

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        if level not in VALID_LOG_LEVELS:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(VALID_LOG_LEVELS)}")
        return level

    @field_validator("clerk_secret_key", "clerk_jwt_key", mode="before")
    @classmethod
    def normalize_optional_secret(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("clerk_authorized_parties")
    @classmethod
    def validate_clerk_authorized_parties(cls, value: str) -> str:
        parties = [party.strip() for party in value.split(",") if party.strip()]
        if not parties:
            raise ValueError(
                "CLERK_AUTHORIZED_PARTIES must contain at least one origin"
            )
        if "*" in parties:
            raise ValueError("CLERK_AUTHORIZED_PARTIES must not use a wildcard origin")
        return ",".join(parties)

    @field_validator("clerk_jwt_key")
    @classmethod
    def normalize_clerk_jwt_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.replace("\\n", "\n")

    @field_validator("google_api_key", mode="before")
    @classmethod
    def normalize_google_api_key(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("xkiro_api_key", mode="before")
    @classmethod
    def normalize_xkiro_api_key(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("xkiro_model")
    @classmethod
    def validate_xkiro_model(cls, value: str) -> str:
        model = value.strip()
        if not model:
            raise ValueError("XKIRO_MODEL must not be blank")
        return model

    @field_validator("xkiro_base_url")
    @classmethod
    def validate_xkiro_base_url(cls, value: str) -> str:
        base_url = value.strip().rstrip("/")
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(
                "XKIRO_BASE_URL must be an http(s) URL, for example "
                f"{DEFAULT_XKIRO_BASE_URL}"
            )
        return base_url

    @property
    def allowed_origins(self) -> list[str]:
        return [
            origin.strip()
            for origin in self.cors_origins.split(",")
            if origin.strip()
        ]

    @property
    def clerk_authorized_parties_list(self) -> list[str]:
        return [
            party.strip()
            for party in self.clerk_authorized_parties.split(",")
            if party.strip()
        ]

    @property
    def document_upload_request_limit_bytes(self) -> int:
        return max(
            self.max_request_body_bytes,
            self.document_max_file_size_bytes
            + self.document_multipart_overhead_bytes,
        )

    @model_validator(mode="after")
    def validate_production_settings(self) -> Settings:
        if self.environment is not Environment.PRODUCTION:
            return self

        if self.debug:
            raise ValueError("DEBUG must be disabled in production")

        if self.database_url == DEFAULT_DATABASE_URL:
            raise ValueError("DATABASE_URL must be configured for production")

        url = make_url(self.database_url)
        username = (url.username or "").strip()
        password = (url.password or "").strip()
        if not username or not password:
            raise ValueError(
                "DATABASE_URL must include a non-empty username and password "
                "in production"
            )

        credential_pair = f"{username}:{password}".lower()
        if (
            credential_pair in WEAK_DATABASE_CREDENTIAL_PAIRS
            or password.lower() in WEAK_DATABASE_PASSWORDS
        ):
            raise ValueError(
                "DATABASE_URL must not use weak placeholder credentials in production"
            )

        if not self.allowed_origins:
            raise ValueError("CORS_ORIGINS must be configured in production")

        if self.cors_allow_credentials and "*" in self.allowed_origins:
            raise ValueError(
                "CORS_ORIGINS must not use a wildcard origin while "
                "credentials are enabled in production"
            )

        if not self.clerk_secret_key and not self.clerk_jwt_key:
            raise ValueError(
                "CLERK_SECRET_KEY or CLERK_JWT_KEY must be configured in production"
            )

        if not self.clerk_authorized_parties_list:
            raise ValueError(
                "CLERK_AUTHORIZED_PARTIES must be configured in production"
            )

        if not self.google_api_key:
            raise ValueError(
                "GOOGLE_API_KEY must be configured in production for "
                "document embeddings"
            )

        if not self.xkiro_api_key:
            raise ValueError(
                "XKIRO_API_KEY must be configured in production for "
                "grounded answer generation"
            )

        if self.db_echo:
            raise ValueError("DB_ECHO must be disabled in production")

        if self.embedding_provider == "fake":
            raise ValueError("EMBEDDING_PROVIDER must not be 'fake' in production")

        if self.celery_task_always_eager:
            raise ValueError(
                "CELERY_TASK_ALWAYS_EAGER must be disabled in production"
            )

        if self.db_require_tls:
            ssl_mode = str(url.query.get("ssl", "")).strip().lower()
            if ssl_mode not in SAFE_TLS_MODES:
                raise ValueError(
                    "DATABASE_URL must enable TLS in production "
                    "(ssl=require, ssl=verify-ca or ssl=verify-full); "
                    "set DB_REQUIRE_TLS=false only when TLS is terminated "
                    "elsewhere"
                )

        return self

@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
