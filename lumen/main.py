"""Lumen FastAPI service application entrypoint."""
# Router imports intentionally follow application construction to avoid import-time cycles.
# ruff: noqa: E402

from __future__ import annotations

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, get_args

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from lumen.api.refusals import LimitRefused, limit_refused_handler
from lumen.cache import close_cache
from lumen.config import get_settings
from lumen.db import close_db, init_db
from lumen.logging_config import configure_logging
from lumen.plugins.host import build_host
from lumen.plugins.registry import get_registry
from lumen.request_logging import RequestLoggingMiddleware
from lumen.services.infrastructure.api_load import (
    ApiAdmissionMiddleware,
    ApiLoadMeter,
    ApiLoadMiddleware,
    api_admission,
)

logger = logging.getLogger(__name__)


class LinkDescription(BaseModel):
    rel: str
    href: str


class VersionDescription(BaseModel):
    id: str = "v1.0"
    status: str = "CURRENT"
    min_version: str = "1.0"
    version: str = "1.0"
    links: list[LinkDescription]


class RootDiscoveryResponse(BaseModel):
    versions: list[VersionDescription]


class VersionDiscoveryResponse(BaseModel):
    version: VersionDescription


class HealthResponse(BaseModel):
    status: str = "ok"


@asynccontextmanager
async def lifespan(app: FastAPI):
    from lumen.services.bifrost_runtime import close_bifrost_runtime

    try:
        async with _service_lifespan(app):
            yield
    finally:
        # Uvicorn has drained HTTP/SSE before lifespan exit; service cleanup
        # below completes before the private provider child receives SIGTERM.
        await close_bifrost_runtime()


@asynccontextmanager
async def _service_lifespan(app: FastAPI):
    configure_logging("api")
    settings = get_settings()
    from lumen.services.afterglow_ingress import ingress_key

    if ingress_key() is None:
        logger.warning("Agent Vault disabled: LUMEN_AFTERGLOW_INGRESS_SECRET must contain at least 32 bytes")
    registry = get_registry()
    # Approved distributions/versions are checked before any entry point is imported;
    # an incompatible or missing required plugin stops the process instead of falling back.
    registry.load()
    if settings.database_url:
        init_db(
            settings.database_url,
            pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
            connect_timeout=settings.database_connect_timeout,
            pool_timeout=settings.database_pool_timeout,
            unhealthy_seconds=settings.database_unhealthy_seconds,
        )
    await registry.start(build_host())
    from lumen.services.bifrost_runtime import start_bifrost_runtime

    await start_bifrost_runtime()

    if settings.chat_checkpointer_postgres_url:
        from lumen.services.checkpointer import chat_checkpointer

        ok = await chat_checkpointer.start(settings.chat_checkpointer_postgres_url)
        if not ok:
            raise RuntimeError("configured chat checkpointer failed to initialize")

    if settings.chat_semantic_memory_enabled:
        from lumen.services.semantic_memory import setup_semantic_memory

        await setup_semantic_memory()

    scope_backfill = None
    if settings.database_url:
        from lumen.services.domain_scope_backfill import startup_domain_scope_backfill

        scope_backfill = asyncio.create_task(startup_domain_scope_backfill(), name="domain-scope-backfill")

    logger.info("api ready")
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "api state database_configured=%s checkpointer_configured=%s semantic_memory_enabled=%s",
            bool(settings.database_url), bool(settings.chat_checkpointer_postgres_url),
            settings.chat_semantic_memory_enabled,
        )

    try:
        yield
    finally:
        if scope_backfill is not None:
            scope_backfill.cancel()
            await asyncio.gather(scope_backfill, return_exceptions=True)

    try:
        from lumen.services.checkpointer import chat_checkpointer

        await chat_checkpointer.close()
    except Exception:
        pass
    try:
        await registry.close()
    except Exception:
        logger.error("plugin shutdown failed")
    from lumen.services import usage_rates

    await usage_rates.flush()
    await close_cache()
    await close_db()
    logger.info("api stopped")


def _initialize_guest_drain_state(state: Any) -> None:
    """Close admission before serving when the supervisor restores a drain fence."""
    token = os.environ.get("LUMEN_INTERNAL_DRAIN_TOKEN", "")
    raw_fence = os.environ.get("LUMEN_INTERNAL_DRAIN_FENCE")
    fence = None
    if raw_fence is not None:
        if not token or not raw_fence.isascii() or not raw_fence.isdecimal():
            raise RuntimeError("invalid guest boot drain advisory")
        fence = int(raw_fence)  # ASCII decimal digits only: no sign, whitespace or Unicode digits.
    # The secret is fixed for this child boot, not reloaded on later requests.
    state.internal_drain_token = token
    state.draining = fence is not None
    state.drain_fence = fence


app = FastAPI(
    title="Lumen",
    description="Lumen durable agent, LLM, and chat service API",
    version="1.0.0",
    lifespan=lifespan,
)
# Restore persisted supervisor intent before constructing any admission middleware.
_initialize_guest_drain_state(app.state)
api_load_meter = ApiLoadMeter()
app.add_middleware(ApiLoadMiddleware, meter=api_load_meter)


# Reservations share the guest drain flag. Keep admission outside measured load
# so rejected HTTP requests cannot be mistaken for serving capacity.
api_admission.state = app.state
app.state.api_admission = api_admission

settings = get_settings()
origins = settings.cors_origin_list
if origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(ApiAdmissionMiddleware, admission=api_admission)


# Anthropic Messages clients act only on Anthropic-shaped request errors. Claude Code auto mode
# adds a top-level `safeguards` field whose server-side review the LiteLLM transport cannot carry;
# a 400 naming the field makes the client retry without it and classify locally. FastAPI's 422
# envelope is not recognized and would echo the rejected input (local paths, permission rules).
_ANTHROPIC_MESSAGE_PATHS = frozenset(
    {
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/v1/claude-gateway/v1/messages",
        "/v1/claude-gateway/v1/messages/count_tokens",
    }
)


app.add_exception_handler(LimitRefused, limit_refused_handler)


@app.exception_handler(RequestValidationError)
async def request_validation_handler(request: Request, exc: RequestValidationError):
    if request.url.path == "/v1/admin/providers" or request.url.path.startswith("/v1/admin/providers/"):
        if any(error.get("type") == "unsupported_provider_type" for error in exc.errors()):
            return JSONResponse(
                status_code=422,
                content={"detail": {
                    "code": "unsupported_provider_type",
                    "message": (
                        "Supported inference provider_type values are openai, anthropic, gemini, perplexity "
                        "and existing chatgpt device authentication. Managed search provider types remain supported. "
                        "Register third-party inference APIs as openai or anthropic with a custom api_base."
                    ),
                }},
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            status_code=422,
            content={"detail": "프로바이더 요청 형식이 올바르지 않습니다"},
            headers={"Cache-Control": "no-store"},
        )
    if request.url.path in _ANTHROPIC_MESSAGE_PATHS:
        return compat_anthropic.anthropic_error_response(
            400, compat_anthropic.anthropic_validation_message(exc.errors())
        )
    return await request_validation_exception_handler(request, exc)


@app.get("/", tags=["Discovery"], response_model=RootDiscoveryResponse)
async def root_discovery(request: Request):
    base_url = (get_settings().public_api_base or str(request.base_url)).rstrip("/")
    return {
        "versions": [
            {
                "id": "v1.0",
                "status": "CURRENT",
                "min_version": "1.0",
                "version": "1.0",
                "links": [
                    {"rel": "self", "href": f"{base_url}/v1/"},
                    {"rel": "models", "href": f"{base_url}/v1/models"},
                ],
            }
        ]
    }


@app.get("/v1/", tags=["Discovery"], response_model=VersionDiscoveryResponse)
async def v1_discovery(request: Request):
    base_url = (get_settings().public_api_base or str(request.base_url)).rstrip("/")
    return {
        "version": {
            "id": "v1.0",
            "status": "CURRENT",
            "min_version": "1.0",
            "version": "1.0",
            "links": [
                {"rel": "self", "href": f"{base_url}/v1/"},
                {"rel": "models", "href": f"{base_url}/v1/models"},
            ],
        }
    }


@app.get("/v1/health", tags=["Health"], response_model=HealthResponse)
async def health():
    return {"status": "ok"}


class ReadyResponse(BaseModel):
    status: str
    database: bool
    plugins: bool
    checkpointer: bool | None = None


@app.post("/v1/internal/drain", include_in_schema=False)
async def internal_drain(request: Request):
    """Apply the supervisor's persisted fence to this boot's in-memory gate."""
    if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(status_code=403, detail="local drain only")
    token = request.headers.get("X-Lumen-Drain-Token", "")
    expected = request.app.state.internal_drain_token
    if not expected or not token or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="invalid drain token")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=422, detail="nonnegative integer fence required") from None
    fence = body.get("fence") if isinstance(body, dict) else None
    if type(fence) is not int or fence < 0:
        raise HTTPException(status_code=422, detail="nonnegative integer fence required")
    state = request.app.state
    if state.drain_fence is not None and fence < state.drain_fence:
        raise HTTPException(status_code=409, detail="stale drain fence")
    # No await between fence comparison and admission closure.
    state.drain_fence = fence
    state.draining = True
    return {"draining": True, "drain_fence": fence, "drain_acknowledged": True}


@app.get("/v1/ready", tags=["Health"], response_model=ReadyResponse)
async def ready(request: Request, include_load: bool = False):
    """Dependency readiness; guest-only load details require a loopback connection."""
    if include_load and (request.client is None or request.client.host not in {"127.0.0.1", "::1"}):
        raise HTTPException(status_code=403, detail="local readiness metrics only")
    from lumen.db import check_db
    from lumen.services.checkpointer import chat_checkpointer

    if include_load:
        # The supervisor gives the child 3 s; a stalled dependency must not hide live counters.
        try:
            database = await asyncio.wait_for(check_db(), timeout=1)
        except TimeoutError:
            database = False
    else:
        database = await check_db()
    draining = request.app.state.draining
    plugins = get_registry().ready
    checkpointer = chat_checkpointer.available if get_settings().chat_checkpointer_postgres_url else None
    ok = database and plugins and checkpointer is not False and not draining
    body = ReadyResponse(status="ok" if ok else "unavailable", database=database, plugins=plugins, checkpointer=checkpointer)
    content = body.model_dump(mode="json")
    if include_load:
        content.update(api_load_meter.snapshot())
        content.update(api_admission.snapshot())
        content.update(
            ready=ok,
            draining=draining,
            drain_fence=request.app.state.drain_fence,
            drain_acknowledged=draining,
        )
    # Local supervision needs fresh counters even when dependency readiness fails.
    return JSONResponse(status_code=200 if include_load or ok else 503, content=content)


from lumen.api import agent_runtime as agent_runtime_routes
from lumen.api import batches as batch_routes
from lumen.api import (
    chat_admin_router,
    chat_agents_router,
    chat_api_keys_router,
    chat_assets_router,
    chat_audio_router,
    chat_bootstrap_router,
    chat_code_workspaces_router,
    chat_completions_router,
    chat_conversations_router,
    chat_decisions_router,
    chat_embeddings_router,
    chat_extensions_admin_router,
    chat_extensions_user_router,
    chat_images_router,
    chat_mcp_oauth_router,
    chat_memory_router,
    chat_quotas_router,
    chat_realtime_router,
    chat_stats_router,
    chat_usage_router,
    chat_workspaces_router,
    claude_gateway,
    usage_limit_events_router,
)
from lumen.api import domain_pools as domain_pool_routes
from lumen.api import extension_archives as extension_archive_routes
from lumen.api import plugins as plugin_routes
from lumen.api import policy as policy_routes
from lumen.api import vault as vault_routes
from lumen.api.compat import anthropic as compat_anthropic
from lumen.api.compat import audio as compat_audio
from lumen.api.compat import batches as compat_batches
from lumen.api.compat import cli as compat_cli
from lumen.api.compat import decisions as compat_decisions
from lumen.api.compat import discovery as compat_discovery
from lumen.api.compat import embeddings as compat_embeddings
from lumen.api.compat import files as compat_files
from lumen.api.compat import gemini as compat_gemini
from lumen.api.compat import images as compat_images
from lumen.api.compat import limits as compat_limits
from lumen.api.compat import openai as compat_openai
from lumen.api.compat import realtime as compat_realtime
from lumen.api.compat import responses as compat_responses
from lumen.auth import require_chat_api_host

# Chat routers already declare their complete route paths. Mount once at `/v1`
# so the SDK and Afterglow BFF preserve the public contract exactly.
app.include_router(policy_routes.router, prefix="/v1", tags=["Policy"])
app.include_router(plugin_routes.admin_router, prefix="/v1", tags=["Plugin Administration"])
app.include_router(plugin_routes.router, prefix="/v1", tags=["Plugin Catalogue"])
app.include_router(vault_routes.router, prefix="/v1", tags=["Agent Vault"])
app.include_router(usage_limit_events_router, prefix="/v1", include_in_schema=False)
app.include_router(agent_runtime_routes.admin_router, prefix="/v1", tags=["Agent Runtime Administration"])
app.include_router(agent_runtime_routes.router, prefix="/v1", tags=["Agent Runtime"])
for router, tag in (
    (chat_conversations_router, "Chat Conversations"),
    (chat_completions_router, "Chat Completions"),
    (chat_agents_router, "Chat Agents"),
    (chat_workspaces_router, "Chat Workspaces"),
    (chat_code_workspaces_router, "Chat Code Workspaces"),
    (chat_memory_router, "Chat Memory"),
    (chat_assets_router, "Chat Assets"),
    (chat_images_router, "Images"),
    (chat_audio_router, "Audio"),
    (chat_embeddings_router, "Embeddings"),
    (chat_decisions_router, "Decisions"),
    (chat_realtime_router, "Realtime Voice"),
    (batch_routes.router, "Batches"),
    (chat_api_keys_router, "Chat API Keys"),
    (chat_mcp_oauth_router, "Chat MCP OAuth"),
    (chat_extensions_admin_router, "Chat Extensions Admin"),
    (chat_extensions_user_router, "Chat Extensions"),
    (extension_archive_routes.router, "Chat Extension Archives"),
    (chat_usage_router, "Chat Usage"),
    (chat_bootstrap_router, "Chat Bootstrap"),
    (domain_pool_routes.router, "Domain Credits"),
    (chat_stats_router, "Chat Stats"),
    (chat_quotas_router, "Chat Quotas"),
    (chat_admin_router, "Chat Administration"),
):
    app.include_router(router, prefix="/v1", tags=[tag])

# The external AI-compatible API is direct-to-Lumen and host-gated. Browser
# `/api/v1/chat/*` traffic remains an Afterglow proxy concern.
for router, tag in (
    (compat_discovery.router, "AI Compat Discovery"),
    (compat_images.router, "OpenAI Images Compat"),
    (compat_audio.router, "OpenAI Audio Compat"),
    (compat_embeddings.router, "OpenAI and Gemini Embeddings Compat"),
    (compat_decisions.router, "OpenAI Decisions Compat"),
    (compat_openai.router, "OpenAI Compat"),
    (compat_cli.router, "Coding CLI Model Catalog"),
    (compat_limits.router, "API Key Limits"),
    (compat_anthropic.router, "Anthropic Compat"),
    (compat_responses.router, "OpenAI Responses Compat"),
    (compat_files.router, "OpenAI Files Compat"),
    (compat_batches.router, "OpenAI Batch Compat"),
):
    app.include_router(router, prefix="/v1", tags=[tag], dependencies=[Depends(require_chat_api_host)])
app.include_router(compat_realtime.router, tags=["Realtime Voice Compat"])
compat_embeddings.google_router.include_router(compat_decisions.google_router, tags=["Gemini Decisions Compat"])
compat_embeddings.google_router.include_router(compat_gemini.router)
app.include_router(
    compat_embeddings.google_router, tags=["Gemini Compat"],
    dependencies=[Depends(require_chat_api_host)],
)

# Claude Code's public machine protocol is host-gated with the other direct
# compatibility APIs. The Keystone-only browser authorization handoff is
# intentionally mounted without that public-host dependency for the internal BFF.
app.include_router(
    claude_gateway.public_router,
    prefix="/v1/claude-gateway",
    tags=["Claude Gateway"],
    dependencies=[Depends(require_chat_api_host)],
)
app.include_router(
    claude_gateway.internal_router,
    prefix="/v1/claude-gateway",
    tags=["Claude Gateway Authorization"],
)


def _preserve_multipart_binary_schema(schema: dict) -> None:
    """Keep the binary upload hint expected by existing OpenAPI clients."""
    schemas = schema.get("components", {}).get("schemas", {})
    prefix = "#/components/schemas/"

    def visit(node: dict | list) -> None:
        if isinstance(node, dict):
            # FastAPI >=0.133 uses the OpenAPI 3.1 media-type hint instead.
            if node.get("type") == "string" and node.get("contentMediaType") == "application/octet-stream":
                node["format"] = "binary"
                del node["contentMediaType"]
            for value in node.values():
                if isinstance(value, (dict, list)):
                    visit(value)
        else:
            for value in node:
                if isinstance(value, (dict, list)):
                    visit(value)

    for path in schema["paths"].values():
        for operation in path.values():
            if not isinstance(operation, dict):
                continue
            multipart = operation.get("requestBody", {}).get("content", {}).get("multipart/form-data", {})
            body = multipart.get("schema", {})
            ref = body.get("$ref", "")
            if ref.startswith(prefix):
                body = schemas[ref.removeprefix(prefix)]
            visit(body)


def custom_openapi() -> dict:
    """Document API-key compatibility schemes without changing native route semantics."""
    if app.openapi_schema:
        return app.openapi_schema
    from lumen.models.batch_contracts import (
        BATCH_ENDPOINTS,
        BatchOperation,
        NativeBatchCreateRequest,
        OpenAIBatchCreateRequest,
        batch_item_scopes,
    )
    from lumen.models.chat_contracts import _CHAT_RUN_EVENT
    from lumen.models.decision_contracts import NativeDecisionRequest
    from lumen.models.gemini_decision_contracts import GeminiDecisionRequest
    from lumen.service_authority import MODEL_API_KEY_ROUTE_SCOPES

    schema = get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)
    _preserve_multipart_binary_schema(schema)
    schema["x-contract-version"] = "1.0.0"
    schema["x-profiles"] = {
        "openai_lumen": "OpenAI-compatible Lumen durable completion (/v1/chat/completions, model='lumen')",
        "openai_stateless": "OpenAI-compatible stateless provider completion (/v1/chat/completions, provider model IDs)",
        "openai_responses": "OpenAI Responses-compatible stateless completion (/v1/responses)",
        "openai_embeddings": "OpenAI-compatible stateless text embeddings (/v1/embeddings)",
        "openai_decisions": "OpenAI-compatible stateless typed decisions (/v1/decisions)",
        "gemini_embeddings": "Google Gemini-compatible text embeddings (/v1beta/models/{model}:embedContent, :batchEmbedContents)",
        "gemini_models": "Google Gemini API v1beta models list/get, generateContent and streamGenerateContent (?alt=sse)",
        "gemini_decisions": "Google Gemini-compatible stateless typed decisions (/v1beta/decisions)",
        "anthropic_stateless": "Anthropic-compatible stateless completion (/v1/messages)",
        "openai_images": "OpenAI-compatible durable image generation and edits (/v1/images/generations, /v1/images/edits)",
        "openai_realtime": "OpenAI-compatible durable realtime WebSockets (/v1/realtime, /v1/realtime?intent=transcription, /v1/realtime/translations, /v1/live/sessions)",
        "gemini_live": "Google Gemini Live-compatible WebSocket (/v1beta/realtime)",
        "lumen_native": "Lumen native durable runs (/v1/conversations/{conversation_id}/completions, /v1/temp-completions, /v1/runs/...)",
        "claude_gateway": "Claude Code device-authenticated Anthropic gateway (/v1/claude-gateway)",
        "openai_batch": "OpenAI-compatible Files/Batch (/v1/files, /v1/batches) executed by Lumen batch workers",
        "lumen_batch": "Lumen native mixed multimodal batches (/v1/chat/batches)",
    }

    security_schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
    for scheme_name, description in (
        ("KeystoneToken", "Project-scoped Keystone token in X-Auth-Token."),
        ("KeystoneBearer", "Project-scoped Keystone token in Authorization: Bearer."),
    ):
        if scheme_name in security_schemes:
            security_schemes[scheme_name]["description"] = description
    security_schemes["APIKeyBearer"] = {
        "type": "http",
        "scheme": "bearer",
        "description": "Bearer API key (Authorization: Bearer <key>)",
    }
    security_schemes["XApiKey"] = {
        "type": "apiKey",
        "in": "header",
        "name": "x-api-key",
        "description": "API key header (x-api-key: <key>)",
    }
    security_schemes["GoogleApiKey"] = {
        "type": "apiKey",
        "in": "header",
        "name": "x-goog-api-key",
        "description": "Gemini SDK API key header (x-goog-api-key: <key>)",
    }
    api_key_security = [{"APIKeyBearer": []}, {"XApiKey": []}]
    for path, method in (
        ("/v1/chat/completions", "post"),
        ("/v1/images/generations", "post"),
        ("/v1/images/edits", "post"),
        ("/v1/audio/speech", "post"),
        ("/v1/audio/transcriptions", "post"),
        ("/v1/embeddings", "post"),
        ("/v1/decisions", "post"),
        ("/v1beta/models/{model}:embedContent", "post"),
        ("/v1beta/models/{model}:batchEmbedContents", "post"),
        ("/v1/responses", "post"),
        ("/v1/messages", "post"),
        ("/v1/messages/count_tokens", "post"),
        ("/v1/models", "get"),
        ("/v1/cli/models", "get"),
        ("/v1/limits", "get"),
        ("/v1/claude-gateway/v1/messages", "post"),
        ("/v1/claude-gateway/v1/messages/count_tokens", "post"),
        ("/v1/claude-gateway/v1/models", "get"),
        ("/v1/claude-gateway/v1/managed-settings", "get"),
        ("/v1/files", "post"),
        ("/v1/files", "get"),
        ("/v1/files/{file_id}", "get"),
        ("/v1/files/{file_id}", "delete"),
        ("/v1/files/{file_id}/content", "get"),
        ("/v1/batches", "post"),
        ("/v1/batches", "get"),
        ("/v1/batches/{batch_id}", "get"),
        ("/v1/batches/{batch_id}/cancel", "post"),
    ):
        if path in schema.get("paths", {}) and method in schema["paths"][path]:
            schema["paths"][path][method]["security"] = api_key_security
    gemini_paths = (
        ("/v1beta/decisions", "post"), ("/v1beta/models/{model}:embedContent", "post"),
        ("/v1beta/models/{model}:batchEmbedContents", "post"), ("/v1beta/models", "get"),
        ("/v1beta/models/{model}", "get"), ("/v1beta/models/{model}:generateContent", "post"),
        ("/v1beta/models/{model}:streamGenerateContent", "post"), ("/v1beta/models/{model}:countTokens", "post"),
    )
    for path, method in gemini_paths:
        if path in schema.get("paths", {}) and method in schema["paths"][path]:
            schema["paths"][path][method]["security"] = [*api_key_security, {"GoogleApiKey": []}]

    route_scopes: dict[tuple[str, str], list[str]] = {
        ("/v1/claude-gateway/v1/messages", "post"): ["compat:completions:write"],
        ("/v1/claude-gateway/v1/messages/count_tokens", "post"): ["compat:completions:write"],
        ("/v1/claude-gateway/v1/models", "get"): ["models:read"],
        ("/v1/claude-gateway/v1/managed-settings", "get"): ["models:read"],
        ("/v1/capabilities", "get"): ["models:read"],
        ("/v1/conversations", "post"): ["native:conversations:write"],
        ("/v1/conversations", "get"): ["native:conversations:read"],
        ("/v1/conversations/search", "get"): ["native:conversations:read"],
        ("/v1/conversations/{conversation_id}", "get"): ["native:conversations:read"],
        ("/v1/conversations/{conversation_id}", "delete"): ["native:conversations:write"],
        ("/v1/conversations/{conversation_id}/workspace", "patch"): ["native:conversations:write"],
        ("/v1/conversations/{conversation_id}/messages", "get"): ["native:conversations:read"],
        ("/v1/conversations/{conversation_id}/active-leaf", "patch"): ["native:conversations:write"],
        ("/v1/conversations/{conversation_id}/fork", "post"): ["native:conversations:write"],
        ("/v1/conversations/{conversation_id}/completions", "post"): [
            "native:conversations:write",
            "native:runs:write",
        ],
        ("/v1/temp-completions", "post"): ["native:runs:write"],
        ("/v1/chat/images/generations", "post"): ["native:images:write"],
        ("/v1/chat/images/edits", "post"): ["native:images:write", "native:assets:read"],
        ("/v1/chat/images/gallery", "get"): ["native:runs:read"],
        ("/v1/chat/images/gallery/{run_id}/assets/{asset_id}", "get"): ["native:runs:read"],
        ("/v1/chat/images/runs/{run_id}/share", "put"): ["native:images:write"],
        ("/v1/chat/audio/transcriptions", "post"): ["native:audio:write", "native:assets:read"],
        ("/v1/chat/realtime/sessions", "post"): ["native:realtime:write"],
        ("/v1/conversations/{conversation_id}/messages/{message_id}/regenerate", "post"): [
            "native:conversations:write",
            "native:runs:write",
        ],
        ("/v1/conversations/{conversation_id}/runs/{run_id}/retry", "post"): [
            "native:conversations:write",
            "native:runs:write",
        ],
        ("/v1/runs/{run_id}", "get"): ["native:runs:read"],
        ("/v1/runs/{run_id}/events", "get"): ["native:runs:read"],
        ("/v1/conversations/{conversation_id}/runs", "get"): ["native:runs:read"],
        ("/v1/runs", "get"): ["native:runs:read"],
        ("/v1/temp-threads/{temp_thread_id}", "get"): ["native:runs:read"],
        ("/v1/runs/{run_id}/cancel", "post"): ["native:runs:write"],
        ("/v1/runs/{run_id}/approvals/{call_id}", "post"): ["native:runs:write"],
        ("/v1/assets", "post"): ["native:assets:write"],
        ("/v1/assets/{asset_id}", "get"): ["native:assets:read"],
        ("/v1/assets/{asset_id}/download", "get"): ["native:assets:read"],
        ("/v1/assets/{asset_id}", "delete"): ["native:assets:write"],
        ("/v1/runs/{run_id}/interactions/{interaction_id}", "post"): ["native:runs:write"],
        ("/v1/usage", "get"): ["usage:read"],
        ("/v1/usage/timeseries", "get"): ["usage:read"],
        ("/v1/usage/keys", "get"): ["usage:read"],
        ("/v1/usage/records", "get"): ["usage:read"],
        ("/v1/usage/rates", "get"): ["usage:read"],
        ("/v1/chat/batches", "post"): ["native:batches:write"],
        ("/v1/chat/batches", "get"): ["native:batches:read"],
        ("/v1/chat/batches/{batch_id}", "get"): ["native:batches:read"],
        ("/v1/chat/batches/{batch_id}/items", "get"): ["native:batches:read"],
        ("/v1/chat/batches/{batch_id}/cancel", "post"): ["native:batches:write"],
        ("/v1/files", "post"): ["compat:files:write"],
        ("/v1/files", "get"): ["compat:files:read"],
        ("/v1/files/{file_id}", "get"): ["compat:files:read"],
        ("/v1/files/{file_id}", "delete"): ["compat:files:write"],
        ("/v1/files/{file_id}/content", "get"): ["compat:files:read"],
        ("/v1/batches", "post"): ["compat:batches:write"],
        ("/v1/batches", "get"): ["compat:batches:read"],
        ("/v1/batches/{batch_id}", "get"): ["compat:batches:read"],
        ("/v1/batches/{batch_id}/cancel", "post"): ["compat:batches:write"],
    }
    model_key_scopes = {
        # Route templates may use converters (``{model:path}``); OpenAPI paths do not.
        (path.replace("{model:path}", "{model}"), method.lower()): [scope]
        for (method, path), scope in MODEL_API_KEY_ROUTE_SCOPES.items()
        if method != "WEBSOCKET"
    }
    route_scopes.update(model_key_scopes)
    admission_posts = {
        ("/v1/conversations/{conversation_id}/completions", "post"),
        ("/v1/conversations/{conversation_id}/messages/{message_id}/regenerate", "post"),
        ("/v1/conversations/{conversation_id}/runs/{run_id}/retry", "post"),
        ("/v1/temp-completions", "post"),
    }
    conditional_scopes = {
        "features.memory=true": ["native:memory:read", "native:memory:write"],
        "tool policy, web search/fetch, or advisor enabled": ["native:tools:execute"],
        "skill or selected custom/MCP extension": ["native:extensions:read"],
        "selected custom/MCP extension": ["native:tools:execute"],
        "agent_id selected": ["native:agents:use"],
    }
    for (path, method), scopes in route_scopes.items():
        if path in schema.get("paths", {}) and method in schema["paths"][path]:
            op = schema["paths"][path][method]
            op["x-required-api-key-scopes"] = scopes
            op["x-model-api-key-allowed"] = (path, method) in model_key_scopes
            if (path, method) in admission_posts:
                op["x-conditional-api-key-scopes"] = conditional_scopes
    batch_conditional_scopes = {
        ("/v1/chat/batches", "post"): {
            f"operation {operation}": list(batch_item_scopes(operation, contract="native"))
            for operation in get_args(BatchOperation)
        },
        ("/v1/batches", "post"): {
            f"endpoint {endpoint}": list(batch_item_scopes(operation, contract="openai"))
            for endpoint, operation in BATCH_ENDPOINTS.items()
        },
    }
    for (path, method), scopes in batch_conditional_scopes.items():
        if path in schema.get("paths", {}) and method in schema["paths"][path]:
            schema["paths"][path][method]["x-conditional-api-key-scopes"] = scopes
    sse_routes = [
        ("/v1/chat/completions", "post", "OpenAI SSE stream (data: JSON \\n\\n data: [DONE])"),
        ("/v1/responses", "post", "OpenAI Responses semantic SSE events"),
        ("/v1/messages", "post", "Anthropic SSE stream (event: <type> \\n data: JSON)"),
        ("/v1/claude-gateway/v1/messages", "post", "Anthropic SSE stream (event: <type> \\n data: JSON)"),
        ("/v1/runs/{run_id}/events", "get", "Native ChatRunEvent journal stream"),
    ]
    for path, method, stream_desc in sse_routes:
        if path in schema.get("paths", {}) and method in schema["paths"][path]:
            responses = schema["paths"][path][method].setdefault("responses", {})
            resp_200 = responses.setdefault("200", {"description": "Successful Response"})
            content = resp_200.setdefault("content", {})
            if path == "/v1/runs/{run_id}/events":
                content["text/event-stream"] = {
                    "schema": {"type": "string", "format": "event-stream"},
                    "x-event-data-schema": {"$ref": "#/components/schemas/ChatRunEvent"},
                    "description": stream_desc,
                }
            else:
                content.setdefault(
                    "text/event-stream",
                    {
                        "schema": {"type": "string", "format": "event-stream"},
                        "description": stream_desc,
                    },
                )

    event_schema = _CHAT_RUN_EVENT.json_schema(ref_template="#/components/schemas/{model}")
    defs = event_schema.pop("$defs", {})
    components_schemas = schema.setdefault("components", {}).setdefault("schemas", {})
    for def_name, def_schema in defs.items():
        components_schemas[def_name] = def_schema
    components_schemas["ChatRunEvent"] = event_schema
    # Batch create routes bound and parse their bodies before validation, so the
    # request schemas are published explicitly instead of through a body parameter.
    for model in (NativeBatchCreateRequest, OpenAIBatchCreateRequest):
        model_schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        for def_name, def_schema in model_schema.pop("$defs", {}).items():
            components_schemas.setdefault(def_name, def_schema)
        components_schemas[model.__name__] = model_schema
    # The Gemini route decodes its bounded body only after auth. Give nested
    # schemas distinct names from similarly named OpenAI Decisions types.
    gemini_schema = GeminiDecisionRequest.model_json_schema(ref_template="#/components/schemas/GeminiDecision_{model}")
    for def_name, def_schema in gemini_schema.pop("$defs", {}).items():
        components_schemas[f"GeminiDecision_{def_name}"] = def_schema
    components_schemas["GeminiDecisionRequest"] = gemini_schema
    decision_schema = NativeDecisionRequest.model_json_schema(
        ref_template="#/components/schemas/NativeDecision_{model}",
    )
    for def_name, def_schema in decision_schema.pop("$defs", {}).items():
        components_schemas[f"NativeDecision_{def_name}"] = def_schema
    components_schemas["NativeDecisionRequest"] = decision_schema

    def _fix_refs(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in list(obj.items()):
                if k == "$ref" and isinstance(v, str) and v.startswith("#/$defs/"):
                    obj[k] = v.replace("#/$defs/", "#/components/schemas/")
                else:
                    _fix_refs(v)
        elif isinstance(obj, list):
            for item in obj:
                _fix_refs(item)

    _fix_refs(schema)
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi


def run() -> None:
    import uvicorn
    configure_logging("api")

    uvicorn.run("lumen.main:app", host="0.0.0.0", port=8012, reload=False,
                log_config=None, access_log=False)


if __name__ == "__main__":
    run()
