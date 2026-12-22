"""Built-in image generation for ordinary chat, using a separate finite media run."""

from __future__ import annotations

import asyncio
from uuid import NAMESPACE_URL, uuid5

from lumen_plugin_api.tools import ToolBinding, ToolDefinition, ToolExecutionResult
from pydantic import Field
from sqlalchemy import select

from lumen.config import get_settings
from lumen.models.chat_assets import ChatAsset, ChatRunAsset
from lumen.models.chat_contracts import FilePart, ImagePart
from lumen.models.chat_runs import ChatRun
from lumen.services import credit, openai_compat
from lumen.services.durable_runs import queries
from lumen.services.durable_runs.common import _factory
from lumen.services.durable_runs.errors import DurableRunError, DurableRunInputError
from lumen.services.durable_runs.images import RESULT_STORAGE_FAILED, STORAGE_UNAVAILABLE, admit_image_run
from lumen.services.durable_runs.lifecycle import request_cancelled
from lumen.services.providers import image_transport, routing
from lumen.services.providers.errors import ProviderValidationError
from lumen.services.tools import ToolContext

NAME = "generate_image"
_SCOPES = ("native:images:write", "native:assets:read", "native:tools:execute")
# Fixed text for the child failures worth telling apart; a child's own message is never forwarded.
_CHILD_FAILURES = {
    STORAGE_UNAVAILABLE: ("Image storage is unavailable, so no image was generated. "
                          "An administrator must restore it. Do not repeat this call."),
    RESULT_STORAGE_FAILED: ("The image was generated but could not be stored, so it cannot be shown. "
                            "An administrator must check image storage. Do not repeat this call: "
                            "it would pay for another image."),
}
_DEFINITION = ToolDefinition(
    name=NAME,
    description=("Generate new images when the user asks you to draw, create, or generate an image. "
                 "This produces a real, privately owned image in the conversation. "
                 "Use this only for an explicit image request, not as a substitute for describing an image."),
    source="builtin",
    effect="external_mutation",
    input_schema={
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "minLength": 1, "maxLength": 32_000},
            "size": {"type": "string", "minLength": 1, "maxLength": 32,
                     "description": "WIDTHxHEIGHT such as 1024x1024 (square), 1536x1024 (landscape), 1024x1536 (portrait), or auto. Unsupported sizes are mapped to the closest offered size."},
            "quality": {"type": "string", "enum": ["auto", "low", "medium", "high"]},
            "n": {"type": "integer", "minimum": 1, "maximum": 4},
        },
        "required": ["prompt"],
        "additionalProperties": False,
    },
)


class ImageToolResult(ToolExecutionResult):
    image_parts: list[ImagePart | FilePart] = Field(default_factory=list)


def enabled_for(principal: dict) -> bool:
    from fastapi import HTTPException

    from lumen.auth import ensure_scopes

    try:
        ensure_scopes(principal, *_SCOPES)
    except HTTPException as exc:
        if exc.status_code == 403:
            return False
        raise
    return True


def binding() -> ToolBinding:
    return ToolBinding(definition=_DEFINITION, execute=_execute)


def _aspect(size: str) -> float | None:
    try:
        width, height = (int(value) for value in size.lower().split("x", 1))
    except ValueError:
        return None
    return width / height if width > 0 and height > 0 else None


def _closest_variant(route: dict, arguments: dict) -> tuple[str, str] | None:
    """The offered size/quality nearest to what the model asked for.

    Models freely invent sizes such as 256x256; the tool keeps the requested orientation and quality when it can
    instead of failing the whole call.
    """
    wanted_aspect = _aspect(arguments.get("size", "")) or 1.0
    wanted_quality = arguments.get("quality")
    candidates = []
    for variant in image_transport.available_image_variants(route):
        width_height, level = variant.rsplit(":", 1)
        try:
            image_transport.validate_image_request(route, size=width_height, quality=level,
                n=arguments.get("n", 1), edit=False, prompt=arguments["prompt"])
        except ProviderValidationError:
            continue
        aspect = _aspect(width_height)
        candidates.append((
            0 if level == wanted_quality else 1,
            abs((aspect or 1.0) - wanted_aspect) if aspect else 0.5,
            0 if width_height == "auto" else 1,
            width_height, level,
        ))
    if not candidates:
        return None
    best = min(candidates)
    return best[3], best[4]


async def _model_request(arguments: dict) -> dict:
    configured = get_settings().chat_default_image_model_id
    model_ids = (configured,) if configured is not None else (
        model["model_id"] for model in await routing.list_api_models(model_kind="image")
    )
    for model_id in model_ids:
        route = await routing.resolve_model_by_id(model_id, model_kind="image")
        if route is None:
            continue
        size, quality = arguments.get("size", "auto"), arguments.get("quality", "auto")
        try:
            image_transport.validate_image_request(route, size=size, quality=quality, n=arguments.get("n", 1),
                                                   edit=False, prompt=arguments["prompt"])
        except ProviderValidationError:
            chosen = _closest_variant(route, arguments)
            if chosen is None:
                continue
            size, quality = chosen
        return {**arguments, "model_row_id": model_id, "size": size, "quality": quality}
    raise DurableRunInputError("no image generation model can serve this request")


def _failed(code: str, description: str) -> ImageToolResult:
    return ImageToolResult(status="failed", model_content=description, error_code=code)


async def _outputs(run_id: str, ctx: ToolContext) -> list[ImagePart | FilePart] | None:
    async with _factory()() as session:
        status = await session.scalar(select(ChatRun.status).where(ChatRun.id == run_id))
        if status not in {"completed", "failed", "canceled"}:
            return None
        if status != "completed":
            return []
        rows = await session.scalars(select(ChatAsset)
            .join(ChatRunAsset, ChatRunAsset.asset_id == ChatAsset.id)
            .where(ChatRunAsset.run_id == run_id, ChatRunAsset.purpose == "output",
                   ChatAsset.user_id == ctx.user_id, ChatAsset.project_id == ctx.project_id,
                   ChatAsset.status == "clean")
            .order_by(ChatAsset.original_name, ChatAsset.id))
        output: list[ImagePart | FilePart] = []
        for asset in rows:
            metadata = asset.media_metadata or {}
            width, height = metadata.get("width"), metadata.get("height")
            fields = dict(asset_id=asset.id, name=asset.original_name, mime_type=asset.mime_type)
            if type(width) is int and width > 0 and type(height) is int and height > 0:
                output.append(ImagePart(type="image", width=width, height=height, **fields))
            else:
                output.append(FilePart(type="file", size_bytes=asset.size_bytes, **fields))
        return output


async def _child_failure(run_id: str, ownership: dict[str, str]) -> ImageToolResult:
    try:
        run = await queries.owned_run_response(run_id=run_id, **ownership)
        events, _ = await queries.owned_events(run_id=run_id, after_seq=max(0, run.last_seq - 8), **ownership)
    except DurableRunError:
        events = []
    code = next((event.payload.error_code for event in reversed(events) if event.type == "run.failed"), None)
    if code in _CHILD_FAILURES:
        return _failed(code, _CHILD_FAILURES[code])
    return _failed("image_tool_failed", "Image generation did not complete. Do not repeat this call automatically.")


async def _execute(arguments: dict, context: object) -> ImageToolResult:
    if not isinstance(context, ToolContext) or not context.image_tool_enabled or not context.run_id or not context.tool_call_id:
        return _failed("image_tool_unavailable", "Image generation is unavailable in this chat.")
    ctx = context
    async with _factory()() as session:
        parent = await session.get(ChatRun, ctx.run_id)
        if (parent is None or (parent.project_id, parent.user_id) != (ctx.project_id, ctx.user_id)
                or parent.status != "running" or parent.cancel_requested_at is not None
                or parent.execution_mode != "chat" or parent.parent_run_id is not None
                or parent.agent_id is not None or parent.credit_ceiling is not None
                or parent.descendant_credit_ceiling is not None):
            return _failed("image_tool_unavailable", "Image generation is unavailable in this chat.")
    request_id = str(uuid5(NAMESPACE_URL, f"lumen:generate_image:{ctx.run_id}:{ctx.tool_call_id}"))
    ownership = {"user_id": ctx.user_id, "project_id": ctx.project_id}
    try:
        request = await _model_request(arguments)
        request["origin_chat_run_id"] = ctx.run_id
        admitted = await admit_image_run(
            request, **ownership, client_request_id=request_id,
            source=parent.source, api_key_id=parent.api_key_id, payer=credit.run_payer(parent),
            required_scopes=_SCOPES, credential_authority=parent.capability_snapshot.get("credential_authority"),
        )
    except credit.QuotaExceeded:
        return _failed("image_tool_quota_exceeded", "Image generation would exceed available credits.")
    except (DurableRunInputError, ProviderValidationError):
        return _failed("image_tool_invalid_request", "The image request is unavailable with these settings or permissions.")
    try:
        async with asyncio.timeout(openai_compat.get_compat_timeout_seconds()):
            while (parts := await _outputs(admitted.run_id, ctx)) is None:
                await asyncio.sleep(1)
    except (TimeoutError, asyncio.CancelledError) as exc:
        await request_cancelled(run_id=admitted.run_id, **ownership)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return _failed("image_tool_timeout", "Image generation did not finish in time. Do not repeat this call.")
    if not parts:
        return await _child_failure(admitted.run_id, ownership)
    return ImageToolResult(status="completed", model_content=f"Generated {len(parts)} image(s) and displayed them in the conversation.",
                           image_parts=parts)
