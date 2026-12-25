"""Centralized configuration module using Pydantic Settings.

Provides a singleton `settings` instance that loads and validates
all environment variables required by the backend application.

The `settings` proxy is lazy: it instantiates `Settings()` on first
attribute access, which ensures environment variables patched by tests
(via `patch.dict(os.environ, ...)`) are read at access time, not at
import time.
"""

import os
from typing import Annotated, Any, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from backend.app.context_budget_config import ContextBudgetConfig
from backend.app.model_capabilities import get_model_capabilities


LOCAL_CORS_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5173",
]


def _env_flag_enabled(name: str) -> bool:
    """Return whether a boolean-like environment flag is enabled."""
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _settings_env_file() -> Optional[str]:
    """Return the dotenv path unless tests explicitly disable dotenv loading."""
    if _env_flag_enabled("ARTE_CHATBOT_DISABLE_DOTENV"):
        return None
    return ".env"


class Settings(BaseSettings):
    """Application settings loaded from environment variables.

    Pydantic Settings automatically reads from:
    1. Environment variables (highest priority)
    2. .env file (if configured)

    Sensitive fields default to None. Clients that require them
    validate at runtime and raise descriptive errors if missing.
    """

    model_config = SettingsConfigDict(
        env_file=_settings_env_file(),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # OpenAI
    openai_api_key: Optional[str] = Field(default=None, description="OpenAI API key")
    llm_model: str = Field(default="gpt-5.4-nano", description="LLM model identifier")
    llm_max_output_tokens: int = Field(
        default=2000,
        ge=1,
        description="Maximum output tokens requested from the LLM",
    )
    context_budget_ratio: float = Field(
        default=0.10,
        gt=0.0,
        le=1.0,
        description="Preliminary share of model context considered for requests",
    )
    context_hard_cap_tokens: int = Field(
        default=32_000,
        ge=1,
        description="Preliminary absolute cap for each LLM request",
    )
    context_output_reserve_tokens: int = Field(
        default=2_000,
        ge=1,
        description="Tokens reserved for the configured LLM response limit",
    )
    context_non_history_reserve_tokens: int = Field(
        default=12_000,
        ge=0,
        description="Reserve for system, tools, current input, and agent iterations",
    )
    context_file_input_max_bytes: int = Field(
        default=5 * 1024 * 1024,
        ge=1024,
        description="Guaranteed byte cap for PDFs sent in File Input requests",
    )
    context_max_turns: int = Field(
        default=20,
        ge=1,
        description="Secondary ceiling on complete history turns",
    )
    openai_timeout_seconds: float = Field(
        default=30.0,
        ge=1.0,
        le=120.0,
        description="Timeout for OpenAI API calls in seconds",
    )

    # AWS
    aws_access_key_id: Optional[str] = Field(
        default=None, description="AWS access key ID"
    )
    aws_secret_access_key: Optional[str] = Field(
        default=None, description="AWS secret access key"
    )
    aws_bucket_name: str = Field(
        default="arte-chatbot-fichas-tecnicas",
        description="S3 bucket name for technical datasheets",
    )
    aws_region: str = Field(default="us-east-1", description="AWS region")
    s3_connect_timeout_seconds: int = Field(
        default=5,
        ge=1,
        le=30,
        description="S3 connection timeout in seconds",
    )
    s3_read_timeout_seconds: int = Field(
        default=30,
        ge=1,
        le=120,
        description="S3 read timeout in seconds",
    )

    # Lambda/serverless state
    state_backend: str = Field(
        default="memory",
        description="State backend to use: memory or dynamodb",
    )
    dynamodb_state_table_name: Optional[str] = Field(
        default=None,
        description="DynamoDB table name for durable chatbot state",
    )
    dynamodb_state_key_prefix: str = Field(
        default="",
        description="Optional key prefix for staging/prod state isolation",
    )
    session_ttl_seconds: int = Field(
        default=30 * 24 * 60 * 60,
        ge=60,
        description="TTL for persisted session items in seconds",
    )
    buffer_ttl_seconds: int = Field(
        default=24 * 60 * 60,
        ge=60,
        description="TTL for persisted buffer items in seconds",
    )
    buffer_processing_lease_seconds: int = Field(
        default=60,
        ge=1,
        description="Exclusive buffer processing lease duration in seconds",
    )
    rate_limit_ttl_seconds: int = Field(
        default=24 * 60 * 60,
        ge=60,
        description="TTL for shared rate-limit counter items in seconds",
    )
    lambda_timeout_seconds: int = Field(
        default=25,
        ge=1,
        le=900,
        description="Configured Lambda timeout budget in seconds",
    )
    request_response_safety_seconds: float = Field(default=2.0, gt=0.0)
    request_cleanup_reserve_seconds: float = Field(default=3.0, gt=0.0)
    request_min_operation_margin_seconds: float = Field(default=1.0, gt=0.0)

    # Threads for blocking calls, started on demand. Together they cap the OpenAI
    # calls one process can have open at once (160). Sized in the lab for 50 users:
    # with 32 chat threads they queued (p50 2.3 s, not 1.2 s); with 32 datasheet
    # threads, 18 of 40 questions about 4 datasheets timed out; with 16 cleanup
    # threads, 9 of 64 files outlived the cleanup reserve when deletes took 1 s.
    chat_max_threads: int = Field(
        default=64,
        ge=1,
        le=256,
        description="Maximum simultaneous chat LLM calls and catalog lookups",
    )
    datasheet_max_threads: int = Field(
        default=64,
        ge=1,
        le=256,
        description="Maximum simultaneous datasheet downloads, uploads and answers",
    )
    cleanup_max_threads: int = Field(
        default=32,
        ge=1,
        le=256,
        description="Maximum simultaneous deletions of uploaded files",
    )

    # Runtime secret references for Lambda/Terraform wiring.
    openai_api_key_secret_ref: Optional[str] = Field(
        default=None,
        description="SSM/Secrets Manager reference for OPENAI_API_KEY",
    )
    chat_api_key_secret_ref: Optional[str] = Field(
        default=None,
        description="SSM/Secrets Manager reference for CHAT_API_KEY",
    )

    # Auth
    chat_api_key: Optional[str] = Field(
        default=None, description="API key for authenticating /chat endpoint clients"
    )

    # App
    app_env: str = Field(default="local", description="Runtime environment name")
    public_api_url: Optional[str] = Field(
        default=None, description="Public API URL published for deployed clients"
    )
    public_frontend_url: Optional[str] = Field(
        default=None, description="Public frontend URL allowed to call the API"
    )
    public_admin_url: Optional[str] = Field(
        default=None, description="Public admin URL allowed to call the API"
    )
    allowed_cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: LOCAL_CORS_ORIGINS.copy(),
        description="Comma-separated browser origins allowed by CORS",
    )
    log_level: str = Field(default="INFO", description="Logging level")
    max_chat_message_chars: int = Field(
        default=4000,
        ge=1,
        le=20000,
        description="Maximum accepted characters in a chat message",
    )
    max_session_id_chars: int = Field(
        default=128,
        ge=36,
        le=256,
        description="Maximum accepted characters in a session identifier",
    )
    rate_limit_requests: int = Field(
        default=120,
        ge=1,
        le=10000,
        description="Maximum requests per principal in the rate limit window",
    )
    rate_limit_window_seconds: int = Field(
        default=60,
        ge=1,
        le=3600,
        description="Rate limit sliding window in seconds",
    )
    max_pdf_bytes: int = Field(
        default=10 * 1024 * 1024,
        ge=1024,
        description="Maximum allowed PDF size before File Inputs processing",
    )

    # Escalation thresholds
    escalation_confidence_threshold: float = Field(
        default=0.4,
        description="Minimum confidence to trust LLM intent classification",
    )
    false_positive_limit: float = Field(
        default=0.15,
        description="Maximum acceptable false positive rate (15%)",
    )
    false_negative_limit: float = Field(
        default=0.10,
        description="Maximum acceptable false negative rate (10%)",
    )

    # WhatsApp — Formatting (P1)
    whatsapp_formatter_enabled: bool = Field(
        default=False,
        description="Enable WhatsApp markdown-to-native formatting filter",
    )

    # WhatsApp — Conversational Splitting (P2)
    split_messages_enabled: bool = Field(
        default=False,
        description="Enable enviar_mensajes tool for conversational splitting",
    )
    msg_delay_min_ms: int = Field(
        default=3000,
        ge=1000,
        le=10000,
        description="Minimum delay between split messages in milliseconds",
    )
    msg_delay_max_ms: int = Field(
        default=5000,
        ge=1000,
        le=15000,
        description="Maximum delay between split messages in milliseconds",
    )

    # WhatsApp — Greeting (P3)
    greeting_enabled: bool = Field(
        default=False,
        description="Enable first-contact greeting",
    )
    greeting_timezone: str = Field(
        default="America/Bogota",
        description="IANA timezone for time-of-day greeting",
    )

    # WhatsApp — Multi-Message Buffer (P4)
    multi_message_buffer_enabled: bool = Field(
        default=False,
        description="Enable multi-message input buffering",
    )
    buffer_window_seconds: int = Field(
        default=5,
        ge=1,
        description="Buffer window in seconds for multi-message accumulation",
    )

    # Conversation Logging
    conversation_logging_enabled: bool = Field(
        default=False,
        description="Enable async conversation logging to S3",
    )
    conversation_log_prefix: str = Field(
        default="conversations",
        description="S3 key prefix for conversation log files",
    )
    conversation_log_redaction_enabled: bool = Field(
        default=True,
        description="Redact sensitive values before persisting conversation logs",
    )
    git_commit_hash: str = Field(
        default="",
        description="Git commit hash for traceability in conversation logs",
    )

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalize_app_env(cls, value: str) -> str:
        """Normalize app_env for simple production checks."""
        return str(value).strip().lower()

    @field_validator("state_backend", mode="before")
    @classmethod
    def _normalize_state_backend(cls, value: str) -> str:
        """Normalize the state backend selector."""
        return str(value).strip().lower()

    @field_validator("dynamodb_state_key_prefix", mode="before")
    @classmethod
    def _normalize_state_key_prefix(cls, value: str) -> str:
        """Avoid accidental duplicate separators in DynamoDB partition keys."""
        return str(value or "").strip().strip("#")

    @field_validator("allowed_cors_origins", mode="before")
    @classmethod
    def _parse_allowed_cors_origins(cls, value: Any) -> list[str]:
        """Parse comma-separated CORS origins from environment."""
        if value is None:
            return LOCAL_CORS_ORIGINS.copy()
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        if isinstance(value, list):
            return [str(origin).strip() for origin in value if str(origin).strip()]
        return value

    @model_validator(mode="after")
    def _validate_delay_bounds(self) -> "Settings":
        """Ensure msg_delay_min_ms <= msg_delay_max_ms."""
        if self.msg_delay_min_ms > self.msg_delay_max_ms:
            raise ValueError(
                f"msg_delay_min_ms ({self.msg_delay_min_ms}) must be <= "
                f"msg_delay_max_ms ({self.msg_delay_max_ms})"
            )
        return self

    @model_validator(mode="after")
    def _validate_context_reserves(self) -> "Settings":
        """Keep output generation within model and request budget limits."""
        if self.context_output_reserve_tokens >= self.context_hard_cap_tokens:
            raise ValueError(
                "CONTEXT_OUTPUT_RESERVE_TOKENS must be less than "
                "CONTEXT_HARD_CAP_TOKENS"
            )
        if self.llm_max_output_tokens > self.context_output_reserve_tokens:
            raise ValueError(
                "LLM_MAX_OUTPUT_TOKENS must not exceed CONTEXT_OUTPUT_RESERVE_TOKENS"
            )
        capabilities = get_model_capabilities(self.llm_model)
        if (
            capabilities is not None
            and self.llm_max_output_tokens > capabilities.max_output_tokens
        ):
            raise ValueError(
                "LLM_MAX_OUTPUT_TOKENS exceeds the registered model output limit"
            )
        if self.context_file_input_max_bytes > self.max_pdf_bytes:
            raise ValueError(
                "CONTEXT_FILE_INPUT_MAX_BYTES must not exceed MAX_PDF_BYTES"
            )
        return self

    def context_budget_config(self) -> ContextBudgetConfig:
        """Build the shared immutable context budget configuration."""
        return ContextBudgetConfig(
            ratio=self.context_budget_ratio,
            hard_cap_tokens=self.context_hard_cap_tokens,
            output_reserve_tokens=self.context_output_reserve_tokens,
            non_history_reserve_tokens=self.context_non_history_reserve_tokens,
            max_turns=self.context_max_turns,
        )

    @model_validator(mode="after")
    def _validate_state_backend(self) -> "Settings":
        """Validate state backend specific configuration."""
        if self.state_backend not in {"memory", "dynamodb"}:
            raise ValueError("STATE_BACKEND must be 'memory' or 'dynamodb'")
        if self.state_backend == "dynamodb" and not self.dynamodb_state_table_name:
            raise ValueError(
                "DYNAMODB_STATE_TABLE_NAME is required when STATE_BACKEND=dynamodb"
            )
        return self

    @model_validator(mode="after")
    def _validate_request_deadline_budget(self) -> "Settings":
        """Keep response, cleanup, and admission reserves inside total budget."""
        reserves = (
            self.request_response_safety_seconds
            + self.request_cleanup_reserve_seconds
            + self.request_min_operation_margin_seconds
        )
        if self.lambda_timeout_seconds <= reserves:
            raise ValueError(
                "LAMBDA_TIMEOUT_SECONDS must exceed all request deadline reserves"
            )
        return self

    @model_validator(mode="after")
    def _validate_greeting_timezone(self) -> "Settings":
        """Ensure greeting_timezone is a valid IANA timezone."""
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(self.greeting_timezone)
        except (KeyError, ZoneInfoNotFoundError):
            raise ValueError(f"Invalid IANA timezone: {self.greeting_timezone}")
        return self

    @model_validator(mode="after")
    def _validate_production_cors_origins(self) -> "Settings":
        """Require explicit non-wildcard CORS origins in production."""
        is_production = self.app_env in {"prod", "production"}
        if not is_production:
            return self

        has_default_origins = self.allowed_cors_origins == LOCAL_CORS_ORIGINS
        if not self.allowed_cors_origins or has_default_origins:
            raise ValueError(
                "ALLOWED_CORS_ORIGINS must be explicitly configured in production"
            )

        if "*" in self.allowed_cors_origins:
            raise ValueError("CORS wildcard origins are forbidden in production")

        return self


class _SettingsProxy:
    """Lazy proxy that defers Settings() instantiation to first attribute access.

    This ensures that environment variables set via patch.dict(os.environ, ...)
    in tests are available when Settings() is instantiated, since the
    instantiation happens at access time rather than at import time.
    """

    _instance: Optional[Settings] = None

    def reset(self) -> None:
        """Invalidate the cached Settings instance.

        Call this in test fixtures when environment variables have been
        patched (e.g., via monkeypatch.setenv) so that the next attribute
        access creates a fresh Settings() that reads the updated env.
        """
        self._instance = None

    def _ensure_instance(self) -> Settings:
        if self._instance is None:
            self._instance = Settings()
        return self._instance

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ensure_instance(), name)

    def __dir__(self) -> list[str]:
        return dir(self._ensure_instance())

    def __repr__(self) -> str:
        return repr(self._ensure_instance())


settings = _SettingsProxy()
