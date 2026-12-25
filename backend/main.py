"""
ARTE Chatbot Backend
FastAPI server with /health and /chat endpoints.
"""

# ruff: noqa: E402

import asyncio
import json
import logging
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Annotated, Any, Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

# Load environment variables from .env file
from dotenv import load_dotenv

if os.getenv("ARTE_CHATBOT_DISABLE_DOTENV", "").strip().lower() not in {
    "1",
    "true",
    "yes",
    "on",
}:
    load_dotenv()

from backend.app.logging_config import setup_logging

# Configure logging before anything else (reads LOG_LEVEL from centralized settings)
setup_logging()

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mangum import Mangum
from openai import APITimeoutError
from pydantic import BaseModel, Field

from backend.app.auth import api_key_principal, verify_api_key
from backend.app.catalog import CatalogError, get_catalog
from backend.app.config import settings
from backend.app.conversation_logger import (
    ConversationLogEntry,
    ConversationLogger,
    redact_text,
)
from backend.app.dynamodb_state_repository import DynamoDBStateRepository
from backend.app.file_input_budget import validate_file_input_size
from backend.app.file_inputs import FileInputsClient, FileUploadError
from backend.app.file_registry import (
    DynamoDBFileRegistry,
    FileRecord,
    FileRegistry,
    InMemoryFileRegistry,
    UploadedPdf,
    UploadFlights,
    record_expiry,
    registry_scope,
)
from backend.app.greeting import maybe_prepend_greeting
from backend.app.llm_client import (
    _WHATSAPP_SPLIT_INSTRUCTIONS,
    ARTE_SYSTEM_PROMPT,
    DATASHEET_SYSTEM_PROMPT,
    LLMClient,
    LLMServiceError,
    expand_query_with_context,
    is_file_rejected_error,
)
from backend.app.message_buffer import (
    acquire_and_flush_buffer,
    add_to_buffer,
    clear_pending_chat_response,
    complete_processing,
    get_processing_generation,
    get_buffer_count,
    has_active_processing_lease,
    has_processing_payload,
    is_buffer_ready_to_flush,
    is_buffering,
    pop_pending_chat_response_if_unowned,
    schedule_flush,
    set_state_repository as set_buffer_state_repository,
)

from backend.app.message_splitter import process_split_messages
from backend.app.request_deadline import RequestDeadline, RequestDeadlineExceeded
from backend.app.s3_client import S3Client, S3DownloadError
from backend.app.schemas import LLMResponse, SourceDocument
from backend.app.security import (
    bind_or_validate_session,
    check_rate_limit,
    validate_session_id,
)
from backend.app.session import session_manager
from backend.app.state_repository import (
    ChatbotStateRepository,
    ProcessingCompletionResult,
    ProcessingLease,
)
from backend.app.tools import get_tool_definitions, validate_s3_path
from backend.app.user_profiler import (
    PROFILE_INSTRUCTIONS,
    infer_user_profile,
    should_recalibrate_user_profile,
)
from backend.app.whatsapp_formatter import format_for_whatsapp
from rag import (
    DEFAULT_ESCALATION_MESSAGE,
    default_detector,
)

logger = logging.getLogger(__name__)

INTENT_TYPES = [
    "FAQ",
    "product_info",
    "escalate_quote",
    "escalate_technical",
    "escalate_order",
    "fuera_de_dominio",
]

OUT_OF_DOMAIN_MESSAGE = (
    "Lo siento, no puedo responder preguntas sobre ese tema. "
    "Estoy especializado en ayudarte con información sobre energía solar, "
    "como paneles, inversores, controladores, baterías, fichas técnicas "
    "de productos y consultas generales sobre sistemas de energía solar. "
    "¿Hay algo relacionado con energía solar en lo que pueda ayudarte?"
)


INTENT_MARKER_RE = re.compile(r"\[INTENT:\s*(\w+)\]")
CONFIDENCE_MARKER_RE = re.compile(r"\[CONFIDENCE:\s*([0-9]+(?:\.[0-9]+)?)\]")


def _extract_intent_type(text: str) -> tuple[Optional[str], Optional[float], str]:
    """Extract intent_type and confidence from LLM output text.

    The LLM is instructed to prefix responses with [INTENT: <type>] and
    [CONFIDENCE: <score>]. This function parses both markers and returns
    the cleaned response.

    Args:
        text: Raw LLM output text.

    Returns:
        Tuple of (intent_type, confidence, cleaned_response_text). intent_type is
        None when the LLM does not provide a valid [INTENT] marker.
    """
    intent_type: Optional[str] = None
    intent_match = INTENT_MARKER_RE.search(text)
    if intent_match:
        intent = intent_match.group(1)
        if intent in INTENT_TYPES:
            intent_type = intent

    confidence: Optional[float] = None
    confidence_match = CONFIDENCE_MARKER_RE.search(text)
    if confidence_match:
        confidence_value = float(confidence_match.group(1))
        if 0.0 <= confidence_value <= 1.0:
            confidence = confidence_value

    cleaned = INTENT_MARKER_RE.sub("", text)
    cleaned = CONFIDENCE_MARKER_RE.sub("", cleaned).strip()
    return intent_type, confidence, cleaned


ESCALATE_INTENTS = {"escalate_quote", "escalate_technical", "escalate_order"}
QUOTE_ESCALATION_KEYWORDS = {"cotización", "presupuesto"}


def _intent_type_for_escalation_keyword(matched_keyword: Optional[str]) -> str:
    """Map rule-based escalation keywords to public intent types."""
    if matched_keyword is None:
        return "escalate_technical"
    if matched_keyword.lower() in QUOTE_ESCALATION_KEYWORDS:
        return "escalate_quote"
    if matched_keyword.lower() == "pedido":
        return "escalate_order"
    return "escalate_technical"


app = FastAPI(title="ARTE Chatbot Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Diagnostic logging for environment configuration
def _log_environment_configuration() -> None:
    required_env_vars = [
        "CHAT_API_KEY",
        "OPENAI_API_KEY",
        "AWS_BUCKET_NAME",
    ]
    optional_env_vars = [
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "APP_ENV",
        "PUBLIC_API_URL",
        "PUBLIC_FRONTEND_URL",
        "PUBLIC_ADMIN_URL",
        "ALLOWED_CORS_ORIGINS",
    ]
    for env_var in required_env_vars:
        status = "set" if os.getenv(env_var) else "missing"
        logger.info("Environment check: %s is %s", env_var, status)
    for env_var in optional_env_vars:
        status = "set" if os.getenv(env_var) else "not set"
        logger.info("Optional environment check: %s is %s", env_var, status)


_log_environment_configuration()


def _log_tool_definitions() -> None:
    tools = get_tool_definitions()
    for tool in tools:
        name = tool.get("name")
        tool_type = tool.get("type")
        has_parameters = isinstance(tool.get("parameters"), dict)
        logger.info(
            "Tool configuration: name=%s, type=%s, has_parameters=%s",
            name,
            tool_type,
            has_parameters,
        )


_log_tool_definitions()


def _build_state_repository() -> Optional[ChatbotStateRepository]:
    """Create the configured durable state repository for Lambda runtimes."""
    if settings.state_backend != "dynamodb":
        return None
    return DynamoDBStateRepository(
        table_name=settings.dynamodb_state_table_name,
        region_name=settings.aws_region,
        key_prefix=settings.dynamodb_state_key_prefix,
        session_ttl_seconds=settings.session_ttl_seconds,
        buffer_ttl_seconds=settings.buffer_ttl_seconds,
        rate_ttl_seconds=settings.rate_limit_ttl_seconds,
    )


state_repository = _build_state_repository()
if state_repository is not None:
    session_manager.set_state_repository(state_repository)
    set_buffer_state_repository(state_repository)
    from backend.app.rate_limit import rate_limiter

    rate_limiter.set_state_repository(state_repository)


# Module-level clients maintained for backward compatibility with existing tests.
# New code should prefer dependency injection via FastAPI Depends().
llm_client = LLMClient()
s3_client = S3Client()
file_inputs_client = FileInputsClient()


def _build_file_registry() -> FileRegistry:
    """Create the registry of reusable OpenAI files for the state backend."""
    if isinstance(state_repository, DynamoDBStateRepository):
        return DynamoDBFileRegistry(
            state_repository.table,
            scope=registry_scope(file_inputs_client.api_key, s3_client.bucket_name),
            key_prefix=settings.dynamodb_state_key_prefix,
        )
    return InMemoryFileRegistry()


file_registry = _build_file_registry()
upload_flights = UploadFlights()
FILE_REGISTRY_TIMEOUT_SECONDS = 0.5
# A timed-out call keeps its thread until boto3 gives up. Separate threads keep a
# stalled registry from using up the ones that S3 and OpenAI calls need.
file_registry_executor = ThreadPoolExecutor(4, thread_name_prefix="file-registry")

# Conversation logger (lazy, gated by settings flag)
conversation_logger: Optional[ConversationLogger] = None
if settings.conversation_logging_enabled:
    conversation_logger = ConversationLogger(
        s3_client=s3_client,
        bucket=settings.aws_bucket_name,
        prefix=settings.conversation_log_prefix,
    )


def get_llm_client() -> LLMClient:
    """Dependency that provides a LLMClient instance."""
    return llm_client


def get_s3_client() -> S3Client:
    """Dependency that provides a S3Client instance."""
    return s3_client


def get_file_inputs_client() -> FileInputsClient:
    """Dependency that provides a FileInputsClient instance."""
    return file_inputs_client


# Lazy-load catalog to allow /health to work without AWS credentials in CI
_catalog_search: Optional[Any] = None


def get_catalog_search() -> Any:
    """Lazy loader for catalog to enable CI testing without AWS credentials."""
    global _catalog_search
    if _catalog_search is None:
        _catalog_search = get_catalog()
    return _catalog_search


MAX_AGENTIC_ITERATIONS = int(os.getenv("MAX_AGENTIC_ITERATIONS", "5"))


def _request_deadline(scope: Optional[Any] = None) -> RequestDeadline:
    context = (scope or {}).get("aws.context")
    get_remaining = getattr(context, "get_remaining_time_in_millis", None)
    try:
        lambda_remaining_ms = get_remaining() if callable(get_remaining) else None
    except Exception:
        lambda_remaining_ms = None
    return RequestDeadline.from_budget(
        configured_total_seconds=settings.lambda_timeout_seconds,
        response_safety_seconds=settings.request_response_safety_seconds,
        cleanup_reserve_seconds=settings.request_cleanup_reserve_seconds,
        minimum_operation_margin_seconds=settings.request_min_operation_margin_seconds,
        lambda_remaining_ms=lambda_remaining_ms,
    )


def _is_timeout_error(error: BaseException) -> bool:
    while error:
        if isinstance(error, (TimeoutError, APITimeoutError)):
            return True
        error = error.__cause__  # type: ignore[assignment]
    return False


async def _bounded(
    deadline: RequestDeadline,
    operation: str,
    function: Any,
    *args: Any,
    iteration: Optional[int] = None,
    pass_timeout: bool = False,
    **kwargs: Any,
) -> Any:
    allocation = deadline.require_work(operation, iteration)
    if pass_timeout:
        kwargs["timeout_seconds"] = allocation
    try:
        async with asyncio.timeout(allocation):
            return await asyncio.to_thread(function, *args, **kwargs)
    except Exception as error:
        if not _is_timeout_error(error):
            raise
        raise RequestDeadlineExceeded(
            operation, "operation_timeout", iteration
        ) from None


async def _download_pdf(deadline: RequestDeadline, client: S3Client, key: str) -> bytes:
    return await _bounded(deadline, "s3_download", client.download_pdf, key, pass_timeout=True)  # fmt: skip


async def _cleanup_file(
    client: FileInputsClient,
    file_id: str,
    deadline: RequestDeadline,
    request_id: str,
) -> None:
    timeout = deadline.remaining_cleanup_seconds()
    outcome = "timeout"
    try:
        if timeout <= 0:
            raise TimeoutError
        async with asyncio.timeout(timeout):
            await asyncio.to_thread(
                client.delete_file, file_id, timeout_seconds=timeout
            )
        outcome = "success"
    except TimeoutError:
        pass
    except Exception:
        outcome = "failure"
    logger.info(
        "Request cleanup: request_id=%s operation=file_delete outcome=%s",
        request_id,
        outcome,
    )


async def _registry_call(
    deadline: RequestDeadline, function: Any, *args: Any
) -> tuple[bool, Any]:
    """Run a registry operation; its failure must never fail the question.

    Returns:
        Whether the registry answered, and its result.
    """
    timeout = min(FILE_REGISTRY_TIMEOUT_SECONDS, deadline.remaining_work_seconds())
    try:
        async with asyncio.timeout(timeout):
            loop = asyncio.get_running_loop()
            return True, await loop.run_in_executor(
                file_registry_executor, function, *args
            )
    except Exception as error:
        logger.warning(
            "File Input registry unavailable: error_type=%s", type(error).__name__
        )
        return False, None


async def _upload_datasheet(
    deadline: RequestDeadline,
    client: FileInputsClient,
    ruta_s3: str,
    pdf_bytes: bytes,
    is_registry_available: bool,
    rejected_file_id: Optional[str] = None,
) -> UploadedPdf:
    """Upload a PDF once per version, sharing it with other questions.

    Args:
        deadline: Request deadline that bounds every step.
        client: OpenAI Files client.
        ruta_s3: S3 key the bytes were downloaded from.
        pdf_bytes: Validated PDF bytes, with their ETag when S3 reported it.
        is_registry_available: False to upload a file only this question uses.
        rejected_file_id: File that OpenAI no longer accepts, never returned.

    Returns:
        The file to use in the File Input request.
    """
    filename = ruta_s3.split("/")[-1] if "/" in ruta_s3 else ruta_s3
    etag = getattr(pdf_bytes, "etag", None)
    if not etag or not is_registry_available:
        file_id = await _bounded(deadline, "file_upload", client.upload_pdf, pdf_bytes, filename, pass_timeout=True)  # fmt: skip
        return UploadedPdf(file_id, is_shared=False, is_reused=False)

    flight_key = (ruta_s3, etag)
    uploaded: Optional[UploadedPdf] = None
    while True:
        flight, is_leader = upload_flights.join(flight_key)
        if is_leader:
            break
        # Keep half of the time for our own upload in case the shared one stalls.
        try:
            async with asyncio.timeout(deadline.remaining_work_seconds() / 2):
                shared = await asyncio.wrap_future(flight)
        except TimeoutError:
            break
        if shared is not None and shared.file_id != rejected_file_id:
            return shared
        # That upload failed or was cancelled: agree on a single new one.

    try:
        # Another question may have uploaded this version during our download.
        _, record = await _registry_call(deadline, file_registry.get, ruta_s3)
        if (
            record is not None
            and record.etag == etag
            and record.file_id != rejected_file_id
        ):
            uploaded = UploadedPdf(record.file_id, is_shared=True, is_reused=True)
            return uploaded

        uploaded_at = time.time()
        file_id = await _bounded(deadline, "file_upload", client.upload_pdf, pdf_bytes, filename, pass_timeout=True)  # fmt: skip
        uploaded = UploadedPdf(file_id, is_shared=True, is_reused=False)
        await _registry_call(
            deadline,
            file_registry.put,
            ruta_s3,
            FileRecord(
                etag=etag,
                file_id=file_id,
                size_bytes=len(pdf_bytes),
                expires_at=record_expiry(uploaded_at, settings.openai_file_ttl_seconds),
            ),
        )
        return uploaded
    finally:
        if is_leader:
            upload_flights.finish(flight_key, uploaded)


def _fire_conversation_log(
    session_id: str,
    user_message: str,
    bot_response: str,
    intent_type: str,
    escalate: bool,
    source_documents: list[str],
    input_tokens: int,
    output_tokens: int,
    total_tokens: int,
    response_time_ms: float,
    user_profile: Optional[str] = None,
) -> None:
    """Fire-and-forget conversation log. Never blocks or raises."""
    if conversation_logger is None:
        return
    turn_number = len(session_manager.get_history(session_id))
    entry = ConversationLogEntry(
        session_id=session_id,
        turn_number=turn_number,
        timestamp=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        user_message=user_message,
        bot_response=bot_response,
        intent_type=intent_type,
        escalate=escalate,
        source_documents=source_documents,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        response_time_ms=response_time_ms,
        model=llm_client.model,
        git_commit_hash=settings.git_commit_hash,
        user_profile=user_profile,
    )
    asyncio.create_task(conversation_logger.log_turn(entry))


class ChatRequest(BaseModel):
    """Request model for /chat endpoint."""

    message: str = Field(..., min_length=1, max_length=4000)
    session_id: Optional[str] = Field(
        default=None,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )
    is_final: Optional[bool] = Field(
        default=None,
        description="Hint to flush multi-message buffer immediately",
    )


class ChatResponse(BaseModel):
    """Response model for /chat endpoint."""

    response: str
    escalate: bool = False
    intent_type: Optional[str] = None
    confidence: Optional[float] = None
    reason: Optional[str] = None
    session_id: str
    source_documents: list[SourceDocument] = Field(default_factory=list)
    num_sources: int = 0
    user_profile: Optional[str] = None
    messages: list[str] = Field(default_factory=list)
    delays_ms: list[int] = Field(default_factory=list)
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    total_tokens: Optional[int] = None


class BufferingResponse(BaseModel):
    """Response returned while multi-message buffer is active."""

    status: str = "buffering"
    session_id: str
    poll_url: Optional[str] = Field(
        default=None,
        description="URL to poll for the processed result after window expires",
    )


class BufferResultResponse(BaseModel):
    """Response returned when polling a buffered result."""

    status: str = Field(
        default="pending",
        description="One of: pending, ready, not_found",
    )
    session_id: str
    result: Optional[str] = Field(
        default=None,
        description="The joined message when status is ready",
    )


@app.get("/health")
async def health_check() -> JSONResponse:
    """Health check endpoint for CI/CD pipeline."""
    return JSONResponse(
        status_code=200,
        content={
            "status": "healthy",
            "service": "arte-chatbot-backend",
            "version": "1.0.0",
        },
    )


@app.get("/")
async def root() -> dict[str, str]:
    """Root endpoint."""
    return {"message": "ARTE Chatbot Backend API", "docs": "/docs"}


def _parse_tool_arguments(tool_call: dict[str, Any]) -> dict[str, Any]:
    """Parse and validate tool arguments from a tool call.

    Args:
        tool_call: The tool call dict from LLM response.

    Returns:
        Dictionary of parsed arguments.

    Raises:
        ValueError: If arguments cannot be parsed.
    """
    try:
        arguments_str = tool_call.get("function", {}).get("arguments", "{}")
        return json.loads(arguments_str)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid tool arguments JSON: {e}") from e


def _public_value_error_message(error: ValueError) -> str:
    """Return a user-safe message for expected tool validation failures."""
    message = str(error)
    safe_messages = {
        "No pude validar la ficha técnica en el catálogo": (
            "No pude validar la ficha técnica en el catálogo. "
            "Por favor, intenta más tarde o contacta al equipo de ventas."
        ),
        "Requested datasheet is not declared in the catalog": (
            "La ficha técnica solicitada no está disponible en el catálogo."
        ),
        "Missing ruta_s3 in tool arguments. When ruta_s3 is not provided, "
        "categoria is required to search the catalog.": (
            "Necesito la categoría del producto para buscar la ficha técnica "
            "en el catálogo."
        ),
        "No se encontraron productos en el catálogo con los criterios especificados. "
        "El archivo solicitado no está disponible.": (
            "No se encontraron productos en el catálogo con los criterios "
            "especificados. El archivo solicitado no está disponible."
        ),
    }

    if message in safe_messages:
        return safe_messages[message]

    if message.startswith("No products found in catalog for"):
        return "No se encontraron productos en el catálogo con esos criterios."

    return (
        "No pude procesar esa herramienta con los datos recibidos. "
        "Probá reformular la consulta."
    )


def _safe_float(value: Any) -> Optional[float]:
    """Safely convert a value to float.

    Args:
        value: The value to convert.

    Returns:
        The float value or None if conversion fails.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _handle_buscar_producto_tool(
    tool_call: dict[str, Any],
) -> tuple[str, bool]:
    """Handle a buscar_producto tool call (for testing compatibility).

    Args:
        tool_call: The tool call dict from OpenAI response.

    Returns:
        Tuple of (output_text, is_terminal).
        is_terminal is always False for buscar_producto as it's not a final tool.
    """
    arguments = _parse_tool_arguments(tool_call)

    categoria = arguments.get("categoria")
    fabricante = arguments.get("fabricante")
    capacidad_min = _safe_float(arguments.get("capacidad_min"))
    capacidad_max = _safe_float(arguments.get("capacidad_max"))
    tipo = arguments.get("tipo")
    modelo_contiene = arguments.get("modelo_contiene")

    if not categoria:
        return (
            "Error: Se requiere especificar una categoría (paneles, inversores, controladores, baterias).",
            False,
        )

    try:
        # Use catalog_search.search() which can be mocked in tests
        results = get_catalog_search().search(
            categoria=categoria,
            fabricante=fabricante,
            capacidad_min=capacidad_min,
            capacidad_max=capacidad_max,
            tipo=tipo,
            modelo_contiene=modelo_contiene,
        )

        if not results:
            return (
                "No encontré productos que coincidan con los criterios de búsqueda especificados. "
                "Prueba con otros filtros o contacta al equipo de ventas de Arte Soluciones Energéticas.",
                False,
            )

        # Format results for the LLM
        lines = [
            f"Se encontraron {len(results)} producto(s) en la categoría '{categoria}':\n"
        ]

        for product in results:
            lines.append(f"\n## {product.nombre_comercial} ({product.fabricante})")
            if product.descripcion:
                lines.append(f"Descripción: {product.descripcion}")
            lines.append("Modelos disponibles:")
            for variante in product.variantes:
                modelo = getattr(variante, "modelo", None) or "Sin nombre"
                params = getattr(variante, "parametros_clave", None) or {}
                params_str = ", ".join(f"{k}: {v}" for k, v in params.items())
                lines.append(f"  - {modelo} ({params_str})")
            lines.append(
                f"  → Para ver más detalles, usa leer_ficha_tecnica con ruta_s3: {product.ruta_s3}"
            )

        return ("\n".join(lines), False)

    except CatalogError as e:
        logger.error("Catalog error in buscar_producto: error=%s", e)
        return (
            "Lo siento, no pude consultar el catálogo de productos. "
            "Por favor, intenta más tarde o contacta al equipo de ventas.",
            False,
        )


def _process_buscar_producto(
    arguments: dict[str, Any],
    session_id: str,
    timeout_seconds: Optional[float] = None,
) -> str:
    """Process a buscar_producto tool call.

    Args:
        arguments: The tool arguments containing search criteria.
        session_id: The session identifier.

    Returns:
        A formatted string with search results.
    """
    categoria = arguments.get("categoria")
    fabricante = arguments.get("fabricante")
    capacidad_min = _safe_float(arguments.get("capacidad_min"))
    capacidad_max = _safe_float(arguments.get("capacidad_max"))
    tipo = arguments.get("tipo")
    modelo_contiene = arguments.get("modelo_contiene")

    logger.debug(
        "buscar_producto call: categoria=%s, fabricante=%s, capacidad_min=%s, "
        "capacidad_max=%s, tipo=%s, modelo_contiene=%s, session_id=%s",
        categoria,
        fabricante,
        capacidad_min,
        capacidad_max,
        tipo,
        modelo_contiene,
        session_id,
    )

    if not categoria:
        return "Error: Se requiere especificar una categoría (paneles, inversores, controladores, baterias)."

    try:
        catalog = get_catalog(timeout_seconds=timeout_seconds)
        results = catalog.search(
            categoria=categoria,
            fabricante=fabricante,
            capacidad_min=capacidad_min,
            capacidad_max=capacidad_max,
            tipo=tipo,
            modelo_contiene=modelo_contiene,
        )

        if not results:
            return (
                "No se encontraron productos que coincidan con los criterios "
                "de búsqueda especificados. Prueba con otros filtros o contacta "
                "al equipo de ventas de Arte Soluciones Energéticas."
            )

        # Format results for the LLM
        lines = [
            f"Se encontraron {len(results)} producto(s) en la categoría '{categoria}':\n"
        ]

        for product in results:
            lines.append(f"\n## {product.nombre_comercial} ({product.fabricante})")
            if product.descripcion:
                lines.append(f"Descripción: {product.descripcion}")
            lines.append("Modelos disponibles:")
            for variante in product.variantes:
                modelo = getattr(variante, "modelo", None) or "Sin nombre"
                params = getattr(variante, "parametros_clave", None) or {}
                params_str = ", ".join(f"{k}: {v}" for k, v in params.items())
                lines.append(f"  - {modelo} ({params_str})")
            lines.append(
                f"  → Para ver más detalles, usa leer_ficha_tecnica con ruta_s3: {product.ruta_s3}"
            )

        return "\n".join(lines)

    except CatalogError as e:
        logger.error(
            "Catalog error in buscar_producto: session_id=%s, error=%s",
            session_id,
            e,
        )
        return (
            "Lo siento, no pude consultar el catálogo de productos. "
            "Por favor, intenta más tarde o contacta al equipo de ventas."
        )


async def _process_leer_ficha_tecnica(
    tool_call: dict[str, Any],
    user_message: str,
    session_id: str,
    llm_client: LLMClient,
    s3_client: S3Client,
    file_inputs_client: FileInputsClient,
    system_prompt: Optional[str] = None,
    deadline: Optional[RequestDeadline] = None,
    request_id: Optional[str] = None,
) -> tuple[LLMResponse, list[str]]:
    """Process a tool call for reading a technical datasheet.

    Args:
        tool_call: The tool call dict from OpenAI response.
        user_message: The original user message.
        session_id: The session identifier.
        system_prompt: Optional system prompt override for the File Input call.

    Returns:
        Tuple of (LLMResponse, list_of_s3_paths_used).

    Raises:
        S3DownloadError: If the PDF cannot be downloaded from S3.
        FileUploadError: If the PDF cannot be uploaded to OpenAI.
        LLMServiceError: If the LLM call fails.
        ValueError: If ruta_s3 is missing and no products found in catalog.
    """
    function_name = tool_call.get("function", {}).get("name")
    if function_name != "leer_ficha_tecnica":
        raise ValueError(f"Unknown tool: {function_name}")

    deadline = deadline or _request_deadline()
    request_id = request_id or str(uuid.uuid4())

    # Parse tool arguments
    arguments = _parse_tool_arguments(tool_call)
    ruta_s3 = arguments.get("ruta_s3")
    categoria = arguments.get("categoria")
    fabricante = arguments.get("fabricante")
    modelo = arguments.get("modelo")

    # Validate ruta_s3 for path traversal attacks (OWASP LLM07)
    if ruta_s3:
        validate_s3_path(ruta_s3)
        try:
            catalog = await _bounded(
                deadline, "catalog", get_catalog, pass_timeout=True
            )
        except CatalogError as e:
            logger.error(
                "File Input catalog validation failed: "
                "reason=catalog_unavailable error_type=%s",
                type(e).__name__,
            )
            raise ValueError("No pude validar la ficha técnica en el catálogo") from e

        if not catalog.contains_ruta_s3(ruta_s3):
            raise ValueError("Requested datasheet is not declared in the catalog")

    logger.debug(
        "File Input tool parameters: has_route=%s has_category=%s "
        "has_manufacturer=%s has_model=%s",
        bool(ruta_s3),
        bool(categoria),
        bool(fabricante),
        bool(modelo),
    )

    # If ruta_s3 is not provided, try to find it via catalog search
    if not ruta_s3:
        logger.info(
            "File Input catalog lookup started: reason=route_missing "
            "has_category=%s has_manufacturer=%s has_model=%s",
            bool(categoria),
            bool(fabricante),
            bool(modelo),
        )

        if not categoria:
            raise ValueError(
                "Missing ruta_s3 in tool arguments. When ruta_s3 is not "
                "provided, categoria is required to search the catalog."
            )

        try:
            catalog = await _bounded(
                deadline, "catalog", get_catalog, pass_timeout=True
            )
            # Search by categoria and optionally fabricante/modelo
            modelo_contiene = modelo if modelo else None
            results = await _bounded(
                deadline,
                "catalog",
                catalog.search,
                categoria=categoria,
                fabricante=fabricante,
                modelo_contiene=modelo_contiene,
            )

            if not results:
                raise ValueError(
                    f"No products found in catalog for categoria='{categoria}'"
                    + (f", fabricante='{fabricante}'" if fabricante else "")
                    + (f", modelo containing '{modelo}'" if modelo else "")
                )

            if len(results) == 1:
                # Single product found, use its ruta_s3
                ruta_s3 = results[0].ruta_s3
                validate_s3_path(ruta_s3)
                logger.info(
                    "File Input catalog lookup resolved: matches=1 selection=single"
                )
            else:
                # Multiple products found - select first one deterministically
                ruta_s3 = results[0].ruta_s3
                validate_s3_path(ruta_s3)
                logger.warning(
                    "File Input catalog lookup resolved: matches=%d selection=first",
                    len(results),
                )
        except CatalogError as e:
            logger.error(
                "File Input catalog lookup failed: reason=search_failed error_type=%s",
                type(e).__name__,
            )
            raise ValueError("Failed to search catalog") from e

    # Reuse the file of an earlier question only if S3 still has that version
    is_registry_available, record = await _registry_call(
        deadline, file_registry.get, ruta_s3
    )

    # Download PDF from S3
    try:
        if record is None:
            pdf_bytes = await _download_pdf(deadline, s3_client, ruta_s3)
        else:
            pdf_bytes = await _bounded(
                deadline,
                "s3_download",
                s3_client.download_pdf_if_changed,
                ruta_s3,
                record.etag,
                pass_timeout=True,
            )
    except S3DownloadError:
        # Fallback: if direct download fails, search catalog using other parameters
        logger.info(
            "File Input download retry: reason=direct_download_failed "
            "has_category=%s has_manufacturer=%s has_model=%s",
            bool(categoria),
            bool(fabricante),
            bool(modelo),
        )

        if categoria:
            catalog = await _bounded(
                deadline, "catalog", get_catalog, pass_timeout=True
            )
            modelo_contiene = modelo if modelo else None
            results = await _bounded(
                deadline,
                "catalog",
                catalog.search,
                categoria=categoria,
                fabricante=fabricante,
                modelo_contiene=modelo_contiene,
            )

            if len(results) == 1:
                # Single product found, use its ruta_s3 and retry
                ruta_s3 = results[0].ruta_s3
                validate_s3_path(ruta_s3)
                logger.info(
                    "File Input download fallback resolved: matches=1 selection=single"
                )
                pdf_bytes = await _download_pdf(deadline, s3_client, ruta_s3)
            elif len(results) > 1:
                # Multiple products found - pick first one as fallback (deterministic)
                ruta_s3 = results[0].ruta_s3
                validate_s3_path(ruta_s3)
                logger.warning(
                    "File Input download fallback resolved: matches=%d selection=first",
                    len(results),
                )
                pdf_bytes = await _download_pdf(deadline, s3_client, ruta_s3)
            else:
                # No results found in catalog fallback
                raise ValueError(
                    "No se encontraron productos en el catálogo con los criterios "
                    "especificados. El archivo solicitado no está disponible."
                )
        else:
            # No categoria to search with, re-raise original error
            raise

    # No bytes means that S3 confirmed the version already uploaded to OpenAI
    is_unchanged = pdf_bytes is None
    validate_file_input_size(
        file_size_bytes=record.size_bytes if is_unchanged else len(pdf_bytes),
        max_file_size_bytes=settings.context_file_input_max_bytes,
    )

    if is_unchanged:
        uploaded = UploadedPdf(record.file_id, is_shared=True, is_reused=True)
    else:
        uploaded = await _upload_datasheet(
            deadline, file_inputs_client, ruta_s3, pdf_bytes, is_registry_available
        )

    async def answer() -> LLMResponse:
        """Run the second LLM call, which counts tokens before answering."""
        return await _bounded(
            deadline,
            "file_llm",
            llm_client.get_llm_response_with_file,
            message=user_message,
            file_id=uploaded.file_id,
            session_id=session_id,
            system_prompt=system_prompt,
            pass_timeout=True,
        )

    try:
        try:
            llm_response = await answer()
        except Exception as error:
            if not uploaded.is_reused or not is_file_rejected_error(error):
                raise
            # OpenAI no longer has the reused file: upload it again, once
            logger.info("File Input reused file rejected: action=upload_again")
            rejected_file_id = uploaded.file_id
            await _registry_call(
                deadline, file_registry.forget, ruta_s3, rejected_file_id
            )
            pdf_bytes = await _download_pdf(deadline, s3_client, ruta_s3)
            validate_file_input_size(
                file_size_bytes=len(pdf_bytes),
                max_file_size_bytes=settings.context_file_input_max_bytes,
            )
            uploaded = await _upload_datasheet(
                deadline,
                file_inputs_client,
                ruta_s3,
                pdf_bytes,
                is_registry_available,
                rejected_file_id,
            )
            llm_response = await answer()
        return llm_response, [ruta_s3]
    finally:
        if not uploaded.is_shared:
            await _cleanup_file(
                file_inputs_client, uploaded.file_id, deadline, request_id
            )


# Alias for backward compatibility with tests
_process_tool_call = _process_leer_ficha_tecnica


async def _process_chat_message(
    session_id: str,
    message: str,
    llm_client: LLMClient,
    s3_client: S3Client,
    file_inputs_client: FileInputsClient,
    request_id: Optional[str] = None,
    deadline: Optional[RequestDeadline] = None,
    processing_generation: Optional[str] = None,
    processing_token: Optional[str] = None,
) -> ChatResponse:
    """Core chat processing logic shared between endpoint and buffer callback."""
    request_id = request_id or str(uuid.uuid4())
    deadline = deadline or _request_deadline()
    request_start = time.time()
    fence = {"generation_id": processing_generation, "lease_token": processing_token}

    logger.debug(
        "Incoming request: request_id=%s, session_id=%s, message_preview=%s",
        request_id,
        session_id,
        redact_text(message)[:100],
    )

    # Infer from the first turn and recalibrate once on the second user message.
    existing_profile = session_manager.get_user_profile(session_id)
    history = session_manager.get_history(session_id)
    if should_recalibrate_user_profile(existing_profile, len(history)):
        history_dicts = [{"role": "user", "content": turn.question} for turn in history]
        inferred_profile = infer_user_profile(history_dicts, current_message=message)
        session_manager.set_user_profile(session_id, inferred_profile)
        logger.info(
            "User profile inferred: session_id=%s, profile=%s, turn_count=%d",
            session_id,
            inferred_profile,
            len(history),
        )
    else:
        inferred_profile = existing_profile

    # Build system prompt with profile instructions
    profile_instructions = PROFILE_INSTRUCTIONS.get(
        inferred_profile, PROFILE_INSTRUCTIONS["intermedio"]
    )
    system_prompt_with_profile = f"{ARTE_SYSTEM_PROMPT}\n\n## Adaptación al perfil del usuario\n{profile_instructions}"
    datasheet_system_prompt = (
        f"{ARTE_SYSTEM_PROMPT}\n\n"
        "## Lectura de ficha técnica adjunta\n"
        f"{DATASHEET_SYSTEM_PROMPT}\n\n"
        "## Adaptación al perfil del usuario\n"
        f"{profile_instructions}"
    )

    # P2: Append WhatsApp split instructions if enabled
    if settings.split_messages_enabled:
        system_prompt_with_profile += _WHATSAPP_SPLIT_INSTRUCTIONS
        datasheet_system_prompt += _WHATSAPP_SPLIT_INSTRUCTIONS

    # Detect escalation
    escalation_result = default_detector.detect(message)

    if escalation_result.escalate:
        intent_type = _intent_type_for_escalation_keyword(
            escalation_result.matched_keyword
        )
        response_text = maybe_prepend_greeting(
            session_id=session_id,
            response_text=DEFAULT_ESCALATION_MESSAGE,
            intent_type=intent_type,
            escalate=True,
        )
        logger.info(
            "Escalation detected: request_id=%s, session_id=%s, reason=%s",
            request_id,
            session_id,
            escalation_result.reason,
        )
        session_manager.add_turn(
            session_id=session_id,
            question=message,
            answer=response_text,
            source_documents=[],
            **fence,
        )
        response_time_ms = (time.time() - request_start) * 1000
        _fire_conversation_log(
            session_id=session_id,
            user_message=message,
            bot_response=response_text,
            intent_type=intent_type,
            escalate=True,
            source_documents=[],
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
            response_time_ms=response_time_ms,
            user_profile=inferred_profile,
        )
        return ChatResponse(
            response=response_text,
            escalate=True,
            intent_type=intent_type,
            reason=escalation_result.reason,
            session_id=session_id,
            source_documents=[],
            num_sources=0,
            user_profile=inferred_profile,
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
        )

    # Expandir query con contexto anafórico
    history = session_manager.get_history(session_id)
    expanded_query = expand_query_with_context(message, history)

    logger.debug(
        "Query expandida: original='%s', expandida='%s', session_id=%s",
        redact_text(message)[:100],
        redact_text(expanded_query)[:100],
        session_id,
    )

    source_docs: list[SourceDocument] = []

    context_selection = session_manager.get_budgeted_context(
        session_id=session_id,
        model=llm_client.model,
        config=settings.context_budget_config(),
        system_prompt=system_prompt_with_profile,
        tools=get_tool_definitions(),
        current_message=expanded_query,
    )
    context_string = context_selection.context
    decision = context_selection.decision
    logger.info(
        "Chat history selected: model=%s selected_turns=%d "
        "selected_history_tokens=%d was_truncated=%s stop_reason=%s",
        decision.model,
        decision.selected_turns,
        decision.selected_history_tokens,
        decision.was_truncated,
        decision.stop_reason,
    )

    try:
        iteration = 0
        tool_results_summary = ""
        last_output_text = ""
        acc_input_tokens = 0
        acc_output_tokens = 0
        acc_total_tokens = 0

        while iteration < MAX_AGENTIC_ITERATIONS:
            iteration += 1
            logger.debug(
                "Agentic loop iteration %d: request_id=%s, session_id=%s",
                iteration,
                request_id,
                session_id,
            )

            if iteration == 1:
                user_input = expanded_query
                request_context = context_string
            else:
                user_input = (
                    f"Resultados de las herramientas invocadas anteriormente:\n"
                    f"{tool_results_summary}\n\n"
                    f"Pregunta original: {expanded_query}\n"
                    f"Considera los resultados anteriores y proporciona una respuesta final."
                )
                request_context = ""

            logger.debug(
                "Calling LLM with tools: request_id=%s, session_id=%s, "
                "model=%s, iteration=%d",
                request_id,
                session_id,
                llm_client.model,
                iteration,
            )
            llm_response = await _bounded(
                deadline,
                "llm",
                llm_client.get_llm_response_with_tools,
                message=user_input,
                session_id=session_id,
                system_prompt=system_prompt_with_profile,
                context=request_context,
                iteration=iteration,
                pass_timeout=True,
            )

            last_output_text = llm_response.text
            tool_calls = llm_response.tool_calls

            acc_input_tokens += llm_response.input_tokens
            acc_output_tokens += llm_response.output_tokens
            acc_total_tokens += llm_response.total_tokens

            if not tool_calls:
                content = llm_response.text
                intent_type, confidence, cleaned_content = _extract_intent_type(content)
                intent_for_behavior = intent_type or "FAQ"

                if intent_for_behavior in ESCALATE_INTENTS:
                    response_text = maybe_prepend_greeting(
                        session_id=session_id,
                        response_text=DEFAULT_ESCALATION_MESSAGE,
                        intent_type=intent_for_behavior,
                        escalate=True,
                    )
                    session_manager.add_turn(
                        session_id=session_id,
                        question=message,
                        answer=response_text,
                        source_documents=[],
                        **fence,
                    )
                    session_manager.add_token_usage(
                        session_id,
                        acc_input_tokens,
                        acc_output_tokens,
                        acc_total_tokens,
                        **fence,
                    )
                    response_time_ms = (time.time() - request_start) * 1000
                    _fire_conversation_log(
                        session_id=session_id,
                        user_message=message,
                        bot_response=response_text,
                        intent_type=intent_for_behavior,
                        escalate=True,
                        source_documents=[s.ruta for s in source_docs],
                        input_tokens=acc_input_tokens,
                        output_tokens=acc_output_tokens,
                        total_tokens=acc_total_tokens,
                        response_time_ms=response_time_ms,
                        user_profile=inferred_profile,
                    )
                    return ChatResponse(
                        response=response_text,
                        escalate=True,
                        intent_type=intent_type,
                        confidence=confidence,
                        reason=f"Intent classified as {intent_for_behavior}",
                        session_id=session_id,
                        source_documents=source_docs,
                        num_sources=len(source_docs),
                        input_tokens=acc_input_tokens,
                        output_tokens=acc_output_tokens,
                        total_tokens=acc_total_tokens,
                    )

                if intent_for_behavior == "fuera_de_dominio":
                    session_manager.add_turn(
                        session_id=session_id,
                        question=message,
                        answer=OUT_OF_DOMAIN_MESSAGE,
                        source_documents=[],
                        **fence,
                    )
                    session_manager.add_token_usage(
                        session_id,
                        acc_input_tokens,
                        acc_output_tokens,
                        acc_total_tokens,
                        **fence,
                    )
                    response_time_ms = (time.time() - request_start) * 1000
                    _fire_conversation_log(
                        session_id=session_id,
                        user_message=message,
                        bot_response=OUT_OF_DOMAIN_MESSAGE,
                        intent_type=intent_for_behavior,
                        escalate=False,
                        source_documents=[],
                        input_tokens=acc_input_tokens,
                        output_tokens=acc_output_tokens,
                        total_tokens=acc_total_tokens,
                        response_time_ms=response_time_ms,
                        user_profile=inferred_profile,
                    )
                    return ChatResponse(
                        response=OUT_OF_DOMAIN_MESSAGE,
                        escalate=False,
                        intent_type=intent_type,
                        confidence=confidence,
                        session_id=session_id,
                        source_documents=source_docs,
                        num_sources=len(source_docs),
                        user_profile=inferred_profile,
                        input_tokens=acc_input_tokens,
                        output_tokens=acc_output_tokens,
                        total_tokens=acc_total_tokens,
                    )

                response_text = cleaned_content
                if settings.whatsapp_formatter_enabled:
                    response_text = format_for_whatsapp(cleaned_content)

                split_messages, split_delays = process_split_messages(
                    text=response_text,
                    intent_type=intent_for_behavior,
                    llm_regenerate_fn=None,
                )

                escalate = intent_for_behavior in ESCALATE_INTENTS
                if split_messages:
                    split_messages[0] = maybe_prepend_greeting(
                        session_id=session_id,
                        response_text=split_messages[0],
                        intent_type=intent_for_behavior,
                        escalate=escalate,
                    )
                    response_text = "\n\n".join(split_messages)
                else:
                    response_text = maybe_prepend_greeting(
                        session_id=session_id,
                        response_text=response_text,
                        intent_type=intent_for_behavior,
                        escalate=escalate,
                    )

                session_manager.add_turn(
                    session_id=session_id,
                    question=message,
                    answer=response_text,
                    source_documents=[],
                    **fence,
                )
                session_manager.add_token_usage(
                    session_id,
                    acc_input_tokens,
                    acc_output_tokens,
                    acc_total_tokens,
                    **fence,
                )
                response_time_ms = (time.time() - request_start) * 1000
                _fire_conversation_log(
                    session_id=session_id,
                    user_message=message,
                    bot_response=response_text,
                    intent_type=intent_for_behavior,
                    escalate=False,
                    source_documents=[s.ruta for s in source_docs],
                    input_tokens=acc_input_tokens,
                    output_tokens=acc_output_tokens,
                    total_tokens=acc_total_tokens,
                    response_time_ms=response_time_ms,
                    user_profile=inferred_profile,
                )
                return ChatResponse(
                    response=response_text,
                    escalate=False,
                    intent_type=intent_type,
                    confidence=confidence,
                    session_id=session_id,
                    source_documents=source_docs,
                    num_sources=len(source_docs),
                    user_profile=inferred_profile,
                    messages=split_messages,
                    delays_ms=split_delays,
                    input_tokens=acc_input_tokens,
                    output_tokens=acc_output_tokens,
                    total_tokens=acc_total_tokens,
                )

            tool_results: list[dict[str, Any]] = []
            direct_file_response_texts: list[str] = []

            for tool_call in tool_calls:
                function_name = tool_call.get("function", {}).get("name")
                tool_call_id = tool_call.get("id", "")
                arguments = _parse_tool_arguments(tool_call)

                logger.info(
                    "Processing tool call: request_id=%s, session_id=%s, "
                    "function=%s, iteration=%d",
                    request_id,
                    session_id,
                    function_name,
                    iteration,
                )

                try:
                    if function_name == "buscar_producto":
                        result_content = await _bounded(
                            deadline,
                            "catalog",
                            _process_buscar_producto,
                            arguments=arguments,
                            session_id=session_id,
                            iteration=iteration,
                            pass_timeout=True,
                        )
                        tool_results.append(
                            {
                                "tool_call_id": tool_call_id,
                                "function_name": function_name,
                                "content": result_content,
                                "success": True,
                            }
                        )

                    elif function_name == "leer_ficha_tecnica":
                        (
                            ficha_response,
                            new_source_docs,
                        ) = await _process_leer_ficha_tecnica(
                            tool_call=tool_call,
                            user_message=expanded_query,
                            session_id=session_id,
                            llm_client=llm_client,
                            s3_client=s3_client,
                            file_inputs_client=file_inputs_client,
                            system_prompt=datasheet_system_prompt,
                            deadline=deadline,
                            request_id=request_id,
                        )
                        acc_input_tokens += ficha_response.input_tokens
                        acc_output_tokens += ficha_response.output_tokens
                        acc_total_tokens += ficha_response.total_tokens

                        source_docs.extend(
                            [SourceDocument(ruta=ruta) for ruta in new_source_docs]
                        )
                        direct_file_response_texts.append(ficha_response.text)

                        tool_results.append(
                            {
                                "tool_call_id": tool_call_id,
                                "function_name": function_name,
                                "content": ficha_response.text,
                                "success": True,
                            }
                        )

                    else:
                        logger.warning(
                            "Unknown tool called: %s, request_id=%s, session_id=%s",
                            function_name,
                            request_id,
                            session_id,
                        )
                        tool_results.append(
                            {
                                "tool_call_id": tool_call_id,
                                "function_name": function_name,
                                "content": f"Error: Herramienta desconocida '{function_name}'",
                                "success": False,
                            }
                        )
                except RequestDeadlineExceeded:
                    raise
                except S3DownloadError as e:
                    logger.error(
                        "Tool call failed: function=%s reason=s3_download_error "
                        "error_type=%s",
                        function_name,
                        type(e).__name__,
                    )
                    tool_results.append(
                        {
                            "tool_call_id": tool_call_id,
                            "function_name": function_name,
                            "content": (
                                "Lo siento, no pude acceder a la ficha técnica del "
                                "producto solicitado. El archivo no está disponible "
                                "en nuestro catálogo. Por favor, contacta al equipo "
                                "de ventas para más información."
                            ),
                            "success": False,
                        }
                    )
                except FileUploadError as e:
                    logger.error(
                        "Tool call failed: function=%s reason=file_upload_error "
                        "error_type=%s",
                        function_name,
                        type(e).__name__,
                    )
                    tool_results.append(
                        {
                            "tool_call_id": tool_call_id,
                            "function_name": function_name,
                            "content": (
                                "Lo siento, tuve problemas al procesar la ficha técnica. "
                                "Por favor, intenta novamente o contacta al equipo de ventas."
                            ),
                            "success": False,
                        }
                    )
                except ValueError as e:
                    logger.warning(
                        "Tool call failed: function=%s reason=validation_error "
                        "error_type=%s",
                        function_name,
                        type(e).__name__,
                    )
                    tool_results.append(
                        {
                            "tool_call_id": tool_call_id,
                            "function_name": function_name,
                            "content": _public_value_error_message(e),
                            "success": False,
                        }
                    )
                except Exception as e:
                    logger.error(
                        "Tool call failed: function=%s reason=unexpected_error "
                        "error_type=%s",
                        function_name,
                        type(e).__name__,
                    )
                    tool_results.append(
                        {
                            "tool_call_id": tool_call_id,
                            "function_name": function_name,
                            "content": (
                                "Ocurrió un error al procesar tu solicitud. "
                                "Por favor, intenta más tarde."
                            ),
                            "success": False,
                        }
                    )

            direct_file_response_text = "\n\n".join(
                text.strip() for text in direct_file_response_texts if text.strip()
            )
            if direct_file_response_text:
                intent_type, confidence, cleaned_content = _extract_intent_type(
                    direct_file_response_text
                )
                intent_for_behavior = intent_type or "FAQ"
                escalate = intent_for_behavior in ESCALATE_INTENTS
                is_out_of_domain = intent_for_behavior == "fuera_de_dominio"
                if escalate:
                    response_text = DEFAULT_ESCALATION_MESSAGE
                elif is_out_of_domain:
                    response_text = OUT_OF_DOMAIN_MESSAGE
                else:
                    response_text = cleaned_content

                if (
                    not escalate
                    and not is_out_of_domain
                    and settings.whatsapp_formatter_enabled
                ):
                    response_text = format_for_whatsapp(cleaned_content)

                split_messages: list[str] = []
                split_delays: list[int] = []
                if not escalate and not is_out_of_domain:
                    split_messages, split_delays = process_split_messages(
                        text=response_text,
                        intent_type=intent_for_behavior,
                        llm_regenerate_fn=None,
                    )
                if split_messages:
                    split_messages[0] = maybe_prepend_greeting(
                        session_id=session_id,
                        response_text=split_messages[0],
                        intent_type=intent_for_behavior,
                        escalate=escalate,
                    )
                    response_text = "\n\n".join(split_messages)
                else:
                    response_text = maybe_prepend_greeting(
                        session_id=session_id,
                        response_text=response_text,
                        intent_type=intent_for_behavior,
                        escalate=escalate,
                    )

                session_manager.add_turn(
                    session_id=session_id,
                    question=message,
                    answer=response_text,
                    source_documents=[s.ruta for s in source_docs],
                    **fence,
                )
                session_manager.add_token_usage(
                    session_id,
                    acc_input_tokens,
                    acc_output_tokens,
                    acc_total_tokens,
                    **fence,
                )
                response_time_ms = (time.time() - request_start) * 1000
                _fire_conversation_log(
                    session_id=session_id,
                    user_message=message,
                    bot_response=response_text,
                    intent_type=intent_for_behavior,
                    escalate=escalate,
                    source_documents=[s.ruta for s in source_docs],
                    input_tokens=acc_input_tokens,
                    output_tokens=acc_output_tokens,
                    total_tokens=acc_total_tokens,
                    response_time_ms=response_time_ms,
                    user_profile=inferred_profile,
                )
                return ChatResponse(
                    response=response_text,
                    escalate=escalate,
                    intent_type=intent_type,
                    confidence=confidence,
                    session_id=session_id,
                    source_documents=source_docs,
                    num_sources=len(source_docs),
                    user_profile=inferred_profile,
                    messages=split_messages,
                    delays_ms=split_delays,
                    input_tokens=acc_input_tokens,
                    output_tokens=acc_output_tokens,
                    total_tokens=acc_total_tokens,
                )

            if all(not r["success"] for r in tool_results):
                error_content = "\n".join(
                    f"- {r['function_name']}: {r['content']}" for r in tool_results
                )
                session_manager.add_turn(
                    session_id=session_id,
                    question=message,
                    answer=error_content,
                    source_documents=[],
                    **fence,
                )
                session_manager.add_token_usage(
                    session_id,
                    acc_input_tokens,
                    acc_output_tokens,
                    acc_total_tokens,
                    **fence,
                )
                response_time_ms = (time.time() - request_start) * 1000
                _fire_conversation_log(
                    session_id=session_id,
                    user_message=message,
                    bot_response=error_content,
                    intent_type="error_tool_failure",
                    escalate=False,
                    source_documents=[s.ruta for s in source_docs],
                    input_tokens=acc_input_tokens,
                    output_tokens=acc_output_tokens,
                    total_tokens=acc_total_tokens,
                    response_time_ms=response_time_ms,
                    user_profile=inferred_profile,
                )
                return ChatResponse(
                    response=error_content,
                    escalate=False,
                    session_id=session_id,
                    source_documents=source_docs,
                    num_sources=len(source_docs),
                    user_profile=inferred_profile,
                    input_tokens=acc_input_tokens,
                    output_tokens=acc_output_tokens,
                    total_tokens=acc_total_tokens,
                )

            tool_results_summary = "\n\n".join(
                f"## Resultado de {r['function_name']}:\n{r['content']}"
                for r in tool_results
            )
            logger.debug(
                "Tool results collected: num_results=%d, iteration=%d",
                len(tool_results),
                iteration,
            )

        logger.warning(
            "Max agentic iterations reached: request_id=%s, session_id=%s, "
            "iterations=%d",
            request_id,
            session_id,
            iteration,
        )
        intent_type, confidence, cleaned_text = _extract_intent_type(last_output_text)
        intent_for_behavior = intent_type or "FAQ"

        if intent_for_behavior in ESCALATE_INTENTS:
            response_text = maybe_prepend_greeting(
                session_id=session_id,
                response_text=DEFAULT_ESCALATION_MESSAGE,
                intent_type=intent_for_behavior,
                escalate=True,
            )
            session_manager.add_turn(
                session_id=session_id,
                question=message,
                answer=response_text,
                source_documents=[],
                **fence,
            )
            session_manager.add_token_usage(
                session_id,
                acc_input_tokens,
                acc_output_tokens,
                acc_total_tokens,
                **fence,
            )
            response_time_ms = (time.time() - request_start) * 1000
            _fire_conversation_log(
                session_id=session_id,
                user_message=message,
                bot_response=response_text,
                intent_type=intent_for_behavior,
                escalate=True,
                source_documents=[s.ruta for s in source_docs],
                input_tokens=acc_input_tokens,
                output_tokens=acc_output_tokens,
                total_tokens=acc_total_tokens,
                response_time_ms=response_time_ms,
                user_profile=inferred_profile,
            )
            return ChatResponse(
                response=response_text,
                escalate=True,
                intent_type=intent_type,
                confidence=confidence,
                reason=f"Intent classified as {intent_for_behavior}",
                session_id=session_id,
                source_documents=source_docs,
                num_sources=len(source_docs),
                input_tokens=acc_input_tokens,
                output_tokens=acc_output_tokens,
                total_tokens=acc_total_tokens,
            )

        session_manager.add_token_usage(
            session_id,
            acc_input_tokens,
            acc_output_tokens,
            acc_total_tokens,
            **fence,
        )
        response_time_ms = (time.time() - request_start) * 1000
        _fire_conversation_log(
            session_id=session_id,
            user_message=message,
            bot_response=(
                "Se alcanzó el límite de iteraciones. Por favor, reformula "
                "tu pregunta o contacta al equipo de ventas."
            ),
            intent_type=intent_for_behavior,
            escalate=False,
            source_documents=[s.ruta for s in source_docs],
            input_tokens=acc_input_tokens,
            output_tokens=acc_output_tokens,
            total_tokens=acc_total_tokens,
            response_time_ms=response_time_ms,
            user_profile=inferred_profile,
        )
        return ChatResponse(
            response=(
                "Se alcanzó el límite de iteraciones. Por favor, reformula "
                "tu pregunta o contacta al equipo de ventas."
            ),
            escalate=False,
            intent_type=intent_type,
            confidence=confidence,
            session_id=session_id,
            source_documents=source_docs,
            num_sources=len(source_docs),
            user_profile=inferred_profile,
            input_tokens=acc_input_tokens,
            output_tokens=acc_output_tokens,
            total_tokens=acc_total_tokens,
        )

    except RequestDeadlineExceeded as error:
        response_text = (
            "No pude completar la consulta dentro del tiempo disponible. "
            "Por favor, intentá nuevamente o contactá a un agente."
        )
        logger.warning(
            "Request deadline: request_id=%s operation=%s timeout_class=%s "
            "iteration=%s elapsed_ms=%d",
            request_id,
            error.operation,
            error.timeout_class,
            error.iteration,
            int(deadline.elapsed_seconds() * 1000),
        )
        session_manager.add_turn(session_id, message, response_text, [], **fence)
        session_manager.add_token_usage(
            session_id,
            acc_input_tokens,
            acc_output_tokens,
            acc_total_tokens,
            **fence,
        )
        return ChatResponse(
            response=response_text,
            escalate=True,
            intent_type="request_timeout",
            reason="request_timeout",
            session_id=session_id,
            source_documents=[],
            num_sources=0,
            input_tokens=acc_input_tokens,
            output_tokens=acc_output_tokens,
            total_tokens=acc_total_tokens,
        )

    except LLMServiceError as e:
        logger.error(
            "LLM service error: request_id=%s, session_id=%s, error=%s",
            request_id,
            session_id,
            e,
        )
        raise
    except Exception as e:
        logger.exception(
            "Unexpected error in chat processing: request_id=%s, session_id=%s, error=%s",
            request_id,
            session_id,
            e,
        )
        raise


async def _on_buffer_window_expired(
    session_id: str, joined_message: str, lease: ProcessingLease
) -> ProcessingCompletionResult:
    """Callback when buffer window expires.

    Processes the joined message with the chatbot in the background
    and stores the response for polling by the client.
    """
    generation_id = get_processing_generation(session_id)
    logger.info(
        "Buffer window expired for session %s: %d chars accumulated, "
        "processing in background",
        session_id,
        len(joined_message),
    )
    try:
        response = await _process_chat_message(
            session_id=session_id,
            message=joined_message,
            llm_client=llm_client,
            s3_client=s3_client,
            file_inputs_client=file_inputs_client,
            processing_generation=generation_id,
            processing_token=lease.token if generation_id is not None else None,
        )
        response_json = response.model_dump_json()
        logger.info(
            "Buffered message processed for session %s, response stored for polling",
            session_id,
        )
    except Exception as e:
        logger.exception(
            "Error processing buffered message for session %s: %s",
            session_id,
            e,
        )
        # Store a lightweight error response so the frontend does not hang
        # until the 60-second timeout; the user sees an error immediately.
        error_response = ChatResponse(
            response=(
                "Lo siento, ocurrió un error al procesar tu mensaje. "
                "Por favor, intenta de nuevo o contacta al equipo de ventas."
            ),
            escalate=False,
            intent_type="error_tool_failure",
            session_id=session_id,
            source_documents=[],
            num_sources=0,
            user_profile=None,
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
        )
        response_json = error_response.model_dump_json()
    return complete_processing(session_id, lease.token, response_json)


@app.post("/chat", response_model=ChatResponse)
async def chat_endpoint(
    request: ChatRequest,
    http_request: Request,
    api_key: Annotated[str, Depends(verify_api_key)],
    llm_client: Annotated[LLMClient, Depends(get_llm_client)],
    s3_client: Annotated[S3Client, Depends(get_s3_client)],
    file_inputs_client: Annotated[FileInputsClient, Depends(get_file_inputs_client)],
):
    """
    Chat endpoint that handles user messages.

    Implements an agentic loop pattern with tool calling:
    1. LLM call checks if tools need to be invoked
    2. Process tool calls (buscar_producto or leer_ficha_tecnica)
    3. Loop back to LLM with tool results until no more tools called
    4. Return final response
    """
    principal = api_key_principal(api_key)
    check_rate_limit(principal)

    is_new_session = request.session_id is None
    session_id = request.session_id or str(uuid.uuid4())
    validate_session_id(session_id)
    bind_or_validate_session(session_id, principal, is_new=is_new_session)
    deadline = _request_deadline(http_request.scope)
    request_id = str(uuid.uuid4())
    processing_lease: Optional[ProcessingLease] = None
    processing_generation: Optional[str] = None

    # P4: Multi-message buffer — intercept before normal processing
    if settings.multi_message_buffer_enabled:
        current_count = get_buffer_count(session_id)
        should_flush = request.is_final or current_count >= 4
        if not should_flush:
            clear_pending_chat_response(session_id)
        owned_message = await add_to_buffer(
            session_id,
            request.message,
            max_messages=1 if request.is_final else 5,
        )
        if owned_message is not None:
            processing_lease = owned_message.lease
            processing_generation = owned_message.generation_id
            if len(owned_message.message) > settings.max_chat_message_chars:
                complete_processing(session_id, processing_lease.token, None)
                processing_lease = None
                raise HTTPException(
                    status_code=413, detail="Buffered message too large"
                )
            request = ChatRequest(
                message=owned_message.message,
                session_id=session_id,
                is_final=request.is_final,
            )
        else:
            if not should_flush:
                schedule_flush(
                    session_id,
                    settings.buffer_window_seconds,
                    _on_buffer_window_expired,
                )
            return JSONResponse(
                status_code=202,
                content=BufferingResponse(
                    session_id=session_id,
                    poll_url=f"/buffer-result/{session_id}",
                ).model_dump(),
            )

    try:
        response = await _process_chat_message(
            session_id=session_id,
            message=request.message,
            llm_client=llm_client,
            s3_client=s3_client,
            file_inputs_client=file_inputs_client,
            request_id=request_id,
            deadline=deadline,
            processing_generation=processing_generation,
            processing_token=(
                processing_lease.token if processing_lease is not None else None
            ),
        )
        if processing_lease is not None:
            completion = complete_processing(
                session_id, processing_lease.token, response_json=None
            )
            processing_lease = None
            if not completion.completed:
                return JSONResponse(
                    status_code=202,
                    content=BufferingResponse(
                        session_id=session_id,
                        poll_url=f"/buffer-result/{session_id}",
                    ).model_dump(),
                )
        return response
    except LLMServiceError as e:
        logger.error(
            "LLM service error: request_id=%s, session_id=%s, error=%s",
            request_id,
            session_id,
            e,
        )
        raise HTTPException(status_code=503, detail="LLM service unavailable")
    except Exception as e:
        logger.exception(
            "Unexpected error in chat endpoint: request_id=%s, session_id=%s, error=%s",
            request_id,
            session_id,
            e,
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/buffer-result/{session_id}", response_model=BufferResultResponse)
async def get_buffer_result(
    session_id: str,
    api_key: Annotated[str, Depends(verify_api_key)],
) -> BufferResultResponse:
    """Poll for buffered message processing result.

    After a 202 response from /chat, the client should poll this endpoint.
    When the buffer window expires, the backend processes the joined message
    with the chatbot and stores the response for pickup.
    """
    validate_session_id(session_id)

    principal = api_key_principal(api_key)
    check_rate_limit(principal)
    bind_or_validate_session(session_id, principal, is_new=False)

    chat_response_json = pop_pending_chat_response_if_unowned(session_id)
    if chat_response_json is not None:
        return BufferResultResponse(
            status="ready",
            session_id=session_id,
            result=chat_response_json,
        )

    if has_processing_payload(session_id):
        owned_message = await acquire_and_flush_buffer(session_id, resume=True)
        if owned_message is not None:
            await _on_buffer_window_expired(
                session_id, owned_message.message, owned_message.lease
            )
        chat_response_json = pop_pending_chat_response_if_unowned(session_id)
        status = "ready" if chat_response_json is not None else "pending"
        return BufferResultResponse(
            status=status, session_id=session_id, result=chat_response_json
        )

    if is_buffering(session_id):
        if is_buffer_ready_to_flush(
            session_id,
            settings.buffer_window_seconds,
        ):
            owned_message = await acquire_and_flush_buffer(session_id)
            if owned_message is not None:
                await _on_buffer_window_expired(
                    session_id, owned_message.message, owned_message.lease
                )
                chat_response_json = pop_pending_chat_response_if_unowned(session_id)
                if chat_response_json is not None:
                    return BufferResultResponse(
                        status="ready",
                        session_id=session_id,
                        result=chat_response_json,
                    )
        return BufferResultResponse(
            status="pending",
            session_id=session_id,
        )

    if has_active_processing_lease(session_id):
        return BufferResultResponse(
            status="pending",
            session_id=session_id,
        )

    chat_response_json = pop_pending_chat_response_if_unowned(session_id)
    if chat_response_json is not None:
        return BufferResultResponse(
            status="ready",
            session_id=session_id,
            result=chat_response_json,
        )

    return BufferResultResponse(
        status="not_found",
        session_id=session_id,
    )


def _ensure_current_event_loop() -> None:
    """Ensure sync Lambda adapter calls have a current event loop."""
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


class _EventLoopSafeMangum:
    """Mangum adapter wrapper resilient to tests that clear the event loop."""

    def __init__(self, application: FastAPI) -> None:
        self._adapter = Mangum(application)

    def __call__(self, event: dict[str, Any], context: Any) -> dict[str, Any]:
        _ensure_current_event_loop()
        return self._adapter(event, context)


handler = _EventLoopSafeMangum(app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
