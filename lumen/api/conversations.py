"""빌트인 AI 채팅 대화/메시지 API (사용자 소유 리소스).

모든 경로는 서비스 scope 및 user/project 소유권을 검증한다.
서비스(conversation_store)가 소유권을 강제하고, 예외를 HTTP 상태로 매핑한다.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from lumen.auth import require_scopes
from lumen.config import get_settings
from lumen.services import capabilities
from lumen.services import conversation_store as cs
from lumen.services.domain_scope import history_domain_id
from lumen.services.provider_metadata import is_gemini_decision_model, provider_family
from lumen.services.providers import audio_transport, errors, image_transport, realtime_transport, repository, routing

router = APIRouter()


class AvailableModel(BaseModel):
    id: int
    model_name: str
    api_model_name: str
    api_provider: str
    provider_id: int
    provider_type: str
    provider_family: Literal["native", "compatible"]
    price_origin: Literal["manual", "native_catalog"] | None = None
    catalog_version: str | None = None
    catalog_entry: dict | None = None
    provider_sort_order: int = 0
    sort_order: int = 0
    display_order: int | None = None
    tiers: list[dict] = Field(default_factory=list)
    role_defaults: list[str] = Field(default_factory=list)
    model_kind: Literal["text", "image", "tts", "stt", "realtime", "embedding", "decision"] = "text"
    display_name: str
    provider: str | None = None
    provider_api_key_configured: bool
    # 유효 능력(vision/reasoning/tool_call/attachment/modalities/reasoning_options/context_limit).
    # 키·가격은 미포함이지만 능력은 배지·게이팅용으로 노출.
    capabilities: dict | None = None
    context_limit: int | None = None
    # Whether reasoning_effort="none" passes chat admission for this model (same rule).
    reasoning_none_supported: bool = False
    # Text models only: whether domain-paid chat can admit this model, with a reason code when not.
    domain_billing: dict | None = None
    effective_input_price_per_million: Decimal | None = None

    model_config = {"protected_namespaces": ()}


@router.get("/chat/models", response_model=list[AvailableModel], response_model_exclude_unset=True)
async def list_available_models(
    model_kind: Literal["text", "image", "tts", "stt", "realtime", "embedding", "decision"] = "text",
    token_info: dict = Depends(require_scopes("models:read")),
):
    """사용자용 활성 모델 카탈로그(키·가격 미포함, provider명·능력 포함). 저장소 장애 시 빈 목록(graceful)."""
    try:
        models = await repository.list_models(active_only=True)
        providers = {p["id"]: p for p in await repository.list_providers()}
    except errors.ChatStorageUnavailable:
        return []
    result = []
    for m in models:
        if m.get("model_kind", "text") != model_kind:
            continue
        caps = m.get("effective_capabilities") or {}
        provider = providers.get(m["provider_id"])
        provider_type = m.get("provider_type") or (provider.get("provider_type", "") if provider else "")
        if model_kind != "decision" and is_gemini_decision_model(m["model_name"], provider_type):
            continue
        result.append(
            {
                "id": m["id"],
                "model_name": m["model_name"],
                "api_model_name": m["api_model_name"],
                "model_kind": m.get("model_kind", "text"),
                "api_provider": m["api_provider"],
                "provider_id": m["provider_id"],
                "provider_type": provider_type,
                "provider_family": m.get("provider_family") or provider_family(
                    provider_type, (provider or {}).get("api_base"), (provider or {}).get("auth_mode", "api_key"),
                ),
                "price_origin": m.get("price_origin"),
                "catalog_version": m.get("catalog_version"),
                "catalog_entry": m.get("catalog_entry"),
                "provider_sort_order": m.get("provider_sort_order", 0),
                "sort_order": m.get("sort_order", 0),
                "display_order": m.get("display_order"),
                "tiers": m.get("tiers", []),
                "role_defaults": m.get("role_defaults", []),
                "display_name": m["display_name"],
                "provider": provider.get("name") if provider else None,
                "provider_api_key_configured": bool(provider and provider.get("has_api_key")),
                "capabilities": caps or None,
                "context_limit": caps.get("context_limit") if isinstance(caps, dict) else None,
                "reasoning_none_supported": capabilities.reasoning_can_be_disabled(
                    caps if isinstance(caps, dict) else None,
                    provider_type,
                ),
                **({"domain_billing": m.get("domain_billing")} if model_kind == "text" else {}),
                **({"effective_input_price_per_million": m.get("effective_input_price_per_million")}
                   if model_kind == "decision" else {}),
            }
        )
    return result


@router.get("/capabilities")
async def get_chat_capabilities(
    model_id: int = Query(..., ge=1),
    model_kind: Literal["text", "image", "tts", "stt", "realtime", "embedding", "decision"] = "text",
    token_info: dict = Depends(require_scopes("models:read")),
):
    """Expose selected-model and deployment runtime gates without secrets."""
    try:
        resolved = (
            await routing.resolve_model_by_id(model_id)
            if model_kind == "text" else await routing.resolve_model_by_id(model_id, model_kind=model_kind)
        )
    except errors.ChatStorageUnavailable as exc:
        raise HTTPException(status_code=503, detail="chat model configuration is unavailable") from exc
    if resolved is None:
        raise HTTPException(status_code=404, detail="chat model not found")
    runtime = capabilities.runtime_capabilities()
    effective = capabilities.effective_runtime_capabilities(resolved.get("capabilities"), runtime)
    result = {
        "model_id": model_id,
        "model_name": resolved["model_name"],
        "runtime": effective,
        "model_kind": model_kind,
        "model_capabilities": resolved.get("capabilities"),
    }
    if model_kind == "image":
        image_gate = ((resolved.get("capabilities") or {}).get("feature_gates") or {}).get("image_output") or {}
        routable = image_gate.get("available") is True
        result["available_image_variants"] = image_transport.available_image_variants(resolved) if routable else []
        result["max_image_count"] = image_transport.max_image_count(resolved) if routable else 0
        if routable:
            result.update(image_transport.available_image_options(resolved))
            if "svg" in result.get("image_output_formats", ()):
                from lumen.policy import authorize

                if authorize("native:runs:write", token_info):
                    try:
                        authors = await routing.resolve_image_svg_authors(resolved)
                    except errors.ChatStorageUnavailable as exc:
                        raise HTTPException(status_code=503, detail="chat model configuration is unavailable") from exc
                    result["image_svg_author_models"] = [
                        {"model": row["api_model_name"], "reasoning_efforts": list(row["svg_reasoning_efforts"])}
                        for row in authors
                    ]
    if model_kind == "tts":
        audio_gate = ((resolved.get("capabilities") or {}).get("feature_gates") or {}).get("audio_output") or {}
        if audio_gate.get("available") is True:
            voices, formats = audio_transport.available_speech_options(resolved)
        else:
            voices, formats = [], []
        result["available_voices"] = voices
        result["available_formats"] = formats
    if model_kind == "stt":
        audio_gate = ((resolved.get("capabilities") or {}).get("feature_gates") or {}).get("audio_input") or {}
        result["available_timestamp_granularities"] = (
            audio_transport.available_timestamp_granularities(resolved) if audio_gate.get("available") is True else []
        )
    if model_kind == "realtime":
        gates = (resolved.get("capabilities") or {}).get("feature_gates") or {}
        kind = realtime_transport.realtime_kind(resolved) if realtime_transport.realtime_route_ready(resolved) else None
        result["realtime_kind"] = kind
        # Native transcription needs input only; every other kind also speaks audio back.
        if ((gates.get("audio_input") or {}).get("available") is True and (
                kind == "transcription" or kind is not None
                and (gates.get("audio_output") or {}).get("available") is True)):
            result.update(realtime_transport.available_realtime_options(resolved))
        else:
            result.update(available_voices=[], default_voice=None, input_sample_rate_hz=0,
                          output_sample_rate_hz=0, max_duration_seconds=0, default_duration_seconds=0,
                          realtime_session_fields=[], available_reasoning_efforts=[],
                          default_reasoning_effort=None, realtime_image_input=False,
                          realtime_function_calling=False)
    if model_kind == "embedding":
        from lumen.services.embeddings import embedding_metadata

        result.update(embedding_metadata(resolved), max_inputs=16)
    return result


class ConversationCreateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=255)
    model_name: str | None = Field(default=None, max_length=190)
    workspace_id: int | None = Field(default=None)  # 소속 프로젝트(workspace)

    model_config = {"protected_namespaces": ()}


class WorkspaceAssignRequest(BaseModel):
    workspace_id: int | None = None  # None 이면 프로젝트에서 제외


class ConversationResponse(BaseModel):
    id: str
    project_id: str
    user_id: str
    title: str | None
    title_source: Literal["legacy", "auto", "explicit"]
    title_status: Literal["idle", "pending", "ready", "failed", "unavailable"]
    title_revision: int
    model_name: str | None
    workspace_id: int | None = None
    active_leaf_id: int | None = None
    history_revision: int = 0
    parent_conversation_id: str | None = None
    forked_from_message_id: int | None = None
    created_at: str | None
    updated_at: str | None

    model_config = {"protected_namespaces": ()}


class MessageResponse(BaseModel):
    id: int
    conversation_id: str
    role: str
    parent_id: int | None = None
    content: str | None
    tool_calls: list | None
    citations: list | None = None
    reasoning: str | None = None
    parts: list | None = None
    status: str | None = None
    execution: dict | None = None
    token_prompt: int
    token_completion: int
    model_name: str | None = None
    created_at: str | None
    created_at_local: str | None = None
    created_timezone: str | None = None
    position: int | None = None
    branch: dict[str, int | None] | None = None

    model_config = {"protected_namespaces": ()}


class MessagePageResponse(BaseModel):
    """Bounded bidirectional page from the selected conversation path."""

    messages: list[MessageResponse]
    active_leaf_id: int | None = None
    history_revision: int
    has_before: bool = False
    has_after: bool = False
    before_cursor: str | None = None
    after_cursor: str | None = None


class ActiveLeafRequest(BaseModel):
    message_id: int
    descend: bool = False


class ForkRequest(BaseModel):
    message_id: int


def _encode_history_cursor(
    *, conversation_id: str, revision: int, direction: Literal["before", "after"], position: int
) -> str:
    payload = json.dumps(
        {
            "v": 1,
            "conversation_id": conversation_id,
            "revision": revision,
            "direction": direction,
            "position": position,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    secret = bytes.fromhex(get_settings().get_lumen_encryption_key)
    signature = hmac.new(secret, payload, hashlib.sha256).digest()
    encoded_payload = base64.urlsafe_b64encode(payload).rstrip(b"=").decode()
    encoded_signature = base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
    return f"{encoded_payload}.{encoded_signature}"


def _decode_history_cursor(cursor: str, *, conversation_id: str) -> dict:
    if not cursor or len(cursor) > 512:
        raise ValueError("invalid cursor")
    try:
        encoded_payload, encoded_signature = cursor.split(".", 1)
        payload = base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4))
        signature = base64.urlsafe_b64decode(encoded_signature + "=" * (-len(encoded_signature) % 4))
        expected = hmac.new(bytes.fromhex(get_settings().get_lumen_encryption_key), payload, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid signature")
        decoded = json.loads(payload)
    except (UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid cursor") from exc
    if (
        not isinstance(decoded, dict)
        or set(decoded) != {"v", "conversation_id", "revision", "direction", "position"}
        or decoded.get("v") != 1
        or decoded.get("conversation_id") != conversation_id
        or decoded.get("direction") not in {"before", "after"}
        or not isinstance(decoded.get("revision"), int)
        or not isinstance(decoded.get("position"), int)
        or decoded["revision"] < 0
        or decoded["position"] < 0
    ):
        raise ValueError("invalid cursor")
    return decoded


_NEXT_CURSOR_HEADER = "X-Next-Cursor"


def _conversation_list_cursor_signature(
    payload: bytes, *, user_id: str, project_id: str, domain_id: str | None
) -> bytes:
    """Bind a list position to the caller's visibility scope; the query still re-checks access."""
    scope = json.dumps(["conversation-list-cursor", 1, user_id, project_id, domain_id], separators=(",", ":"))
    secret = bytes.fromhex(get_settings().get_lumen_encryption_key)
    return hmac.new(secret, scope.encode() + b"\n" + payload, hashlib.sha256).digest()


def _encode_conversation_list_cursor(
    *, updated_at: str, conversation_id: str, user_id: str, project_id: str, domain_id: str | None
) -> str:
    payload = json.dumps(
        {"v": 1, "updated_at": updated_at, "id": conversation_id}, sort_keys=True, separators=(",", ":")
    ).encode()
    signature = _conversation_list_cursor_signature(
        payload, user_id=user_id, project_id=project_id, domain_id=domain_id
    )
    encoded_payload = base64.urlsafe_b64encode(payload).rstrip(b"=").decode()
    encoded_signature = base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
    return f"{encoded_payload}.{encoded_signature}"


def _decode_conversation_list_cursor(
    cursor: str, *, user_id: str, project_id: str, domain_id: str | None
) -> tuple[datetime, str]:
    if not cursor or len(cursor) > 512:
        raise ValueError("invalid cursor")
    try:
        encoded_payload, encoded_signature = cursor.split(".", 1)
        payload = base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4))
        signature = base64.urlsafe_b64decode(encoded_signature + "=" * (-len(encoded_signature) % 4))
        expected = _conversation_list_cursor_signature(
            payload, user_id=user_id, project_id=project_id, domain_id=domain_id
        )
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid signature")
        decoded = json.loads(payload)
        if (
            not isinstance(decoded, dict)
            or set(decoded) != {"v", "updated_at", "id"}
            or decoded["v"] != 1
            or not isinstance(decoded["updated_at"], str)
            or not isinstance(decoded["id"], str)
            or not 0 < len(decoded["id"]) <= 64
        ):
            raise ValueError("invalid payload")
        updated_at = datetime.fromisoformat(decoded["updated_at"])
        if updated_at.tzinfo is None:
            raise ValueError("invalid timestamp")
    except (UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid cursor") from exc
    return updated_at, decoded["id"]


def _next_conversation_list_cursor(
    rows: list, *, limit: int, user_id: str, project_id: str, domain_id: str | None
) -> str | None:
    """A full page may have a successor; a short page is the end of the list."""
    if not rows or len(rows) < min(limit, 200):
        return None
    last = rows[-1]
    if not isinstance(last, dict):
        return None
    updated_at, conversation_id = last.get("updated_at"), last.get("id")
    if not isinstance(updated_at, str) or not isinstance(conversation_id, str):
        return None
    return _encode_conversation_list_cursor(
        updated_at=updated_at, conversation_id=conversation_id,
        user_id=user_id, project_id=project_id, domain_id=domain_id,
    )


def _map_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (cs.ConversationNotFound, cs.WorkspaceNotFound)):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (cs.ConversationForbidden, cs.WorkspaceForbidden)):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, (cs.ConversationRunActive, cs.HistoryRevisionChanged)):
        return HTTPException(status_code=409, detail=exc.code)
    if isinstance(exc, cs.HistoryIndexUnavailable):
        return HTTPException(status_code=503, detail=exc.code)
    return HTTPException(status_code=503, detail=str(exc))


@router.post("/conversations", response_model=ConversationResponse, status_code=201)
async def create_conversation(
    payload: ConversationCreateRequest, token_info: dict = Depends(require_scopes("native:conversations:write"))
):
    try:
        return await cs.create_conversation(
            project_id=token_info["project_id"],
            user_id=token_info["user_id"],
            domain_id=history_domain_id(token_info),
            title=payload.title,
            model_name=payload.model_name,
            workspace_id=payload.workspace_id,
        )
    except (cs.WorkspaceNotFound, cs.WorkspaceForbidden, cs.ChatStorageUnavailable) as exc:
        raise _map_error(exc) from exc


@router.patch("/conversations/{conversation_id}/workspace", response_model=ConversationResponse)
async def set_conversation_workspace(
    conversation_id: str,
    payload: WorkspaceAssignRequest,
    token_info: dict = Depends(require_scopes("native:conversations:write")),
):
    """대화를 프로젝트(workspace)에 배정하거나 해제(None)."""
    try:
        return await cs.set_workspace(
            conversation_id,
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
            domain_id=history_domain_id(token_info),
            workspace_id=payload.workspace_id,
        )
    except (
        cs.ConversationNotFound,
        cs.ConversationForbidden,
        cs.WorkspaceNotFound,
        cs.WorkspaceForbidden,
        cs.ChatStorageUnavailable,
    ) as exc:
        raise _map_error(exc) from exc


@router.get(
    "/conversations",
    response_model=list[ConversationResponse],
    responses={
        200: {
            "headers": {
                _NEXT_CURSOR_HEADER: {
                    "description": (
                        "Opaque cursor for the next page, sent when this page is full. "
                        "Pass it back as `cursor`; absent on the last page."
                    ),
                    "schema": {"type": "string"},
                }
            }
        }
    },
)
async def list_conversations(
    limit: int = 50,
    offset: int = 0,
    cursor: Annotated[
        str | None,
        Query(
            max_length=512,
            description=(
                "Opaque `X-Next-Cursor` value of the previous page (keyset pagination). "
                "Bound to the caller's user, project and domain; cannot be combined with a non-zero `offset`."
            ),
        ),
    ] = None,
    response: Response = None,  # type: ignore[assignment]  # in-process callers (bootstrap) pass none
    token_info: dict = Depends(require_scopes("native:conversations:read")),
):
    """List the caller's conversations, newest `updated_at` first (ties by `id` descending).

    The body is always a JSON array. `offset` paging stays supported; for deep lists pass the
    `X-Next-Cursor` response header back as `cursor` instead. A malformed, tampered or
    foreign-scope cursor, or a cursor with a non-zero `offset`, is rejected with 422.
    """
    scope = {
        "user_id": token_info["user_id"],
        "project_id": token_info["project_id"],
        "domain_id": history_domain_id(token_info),
    }
    page = {"limit": limit, "offset": offset}
    if cursor is not None:
        if offset:
            raise HTTPException(status_code=422, detail="cursor_and_offset_are_mutually_exclusive")
        try:
            # The cursor only positions the page; the store applies the same owner/scope filters.
            page["after"] = _decode_conversation_list_cursor(cursor, **scope)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="invalid_conversation_list_cursor") from exc
    try:
        rows = await cs.list_conversations(**scope, **page)
    except cs.ChatStorageUnavailable as exc:
        raise _map_error(exc) from exc
    if response is not None:
        next_cursor = _next_conversation_list_cursor(rows, limit=limit, **scope)
        if next_cursor is not None:
            response.headers[_NEXT_CURSOR_HEADER] = next_cursor
    return rows


@router.get("/conversations/search", response_model=list[ConversationResponse])
async def search_conversations(
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=20, ge=1, le=50),
    token_info: dict = Depends(require_scopes("native:conversations:read")),
):
    try:
        return await cs.search_conversations(
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
            domain_id=history_domain_id(token_info),
            query=q,
            limit=limit,
        )
    except cs.ChatStorageUnavailable as exc:
        raise _map_error(exc) from exc


@router.get("/conversations/{conversation_id}", response_model=ConversationResponse)
async def get_conversation(
    conversation_id: str, token_info: dict = Depends(require_scopes("native:conversations:read"))
):
    try:
        return await cs.get_conversation(
            conversation_id,
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
            domain_id=history_domain_id(token_info),
        )
    except (cs.ConversationNotFound, cs.ConversationForbidden, cs.ChatStorageUnavailable) as exc:
        raise _map_error(exc) from exc


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(
    conversation_id: str, token_info: dict = Depends(require_scopes("native:conversations:delete"))
):
    try:
        await cs.delete_conversation(
            conversation_id,
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
            domain_id=history_domain_id(token_info),
        )
    except (
        cs.ConversationNotFound,
        cs.ConversationForbidden,
        cs.ConversationRunActive,
        cs.ChatStorageUnavailable,
    ) as exc:
        raise _map_error(exc) from exc


@router.get("/conversations/{conversation_id}/messages", response_model=MessagePageResponse)
async def list_messages(
    conversation_id: str,
    anchor: Literal["latest", "first"] | None = Query(default=None),
    cursor: str | None = Query(default=None, max_length=512),
    limit: int = Query(default=40, ge=1, le=100),
    token_info: dict = Depends(require_scopes("native:conversations:read")),
):
    """Return an indexed page; cursor boundaries are exclusive and revision-fenced."""
    domain_id = history_domain_id(token_info)
    try:
        await cs.get_conversation(
            conversation_id,
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
            domain_id=domain_id,
        )
        if cursor is not None and anchor is not None:
            raise HTTPException(status_code=422, detail="anchor_and_cursor_are_mutually_exclusive")
        decoded = None
        if cursor is not None:
            try:
                decoded = _decode_history_cursor(cursor, conversation_id=conversation_id)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="invalid_history_cursor") from exc
        page = await cs.list_message_page(
            conversation_id,
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
            domain_id=domain_id,
            anchor=anchor or "latest",
            cursor_direction=decoded["direction"] if decoded else None,
            cursor_position=decoded["position"] if decoded else None,
            expected_revision=decoded["revision"] if decoded else None,
            limit=limit,
        )
        revision = page["history_revision"]
        before_position = page.pop("before_position")
        after_position = page.pop("after_position")
        page["before_cursor"] = (
            _encode_history_cursor(
                conversation_id=conversation_id,
                revision=revision,
                direction="before",
                position=before_position,
            )
            if before_position is not None
            else None
        )
        page["after_cursor"] = (
            _encode_history_cursor(
                conversation_id=conversation_id,
                revision=revision,
                direction="after",
                position=after_position,
            )
            if after_position is not None
            else None
        )
        return page
    except HTTPException:
        raise
    except (
        cs.ConversationNotFound,
        cs.ConversationForbidden,
        cs.HistoryIndexUnavailable,
        cs.HistoryRevisionChanged,
        cs.ChatStorageUnavailable,
    ) as exc:
        raise _map_error(exc) from exc


@router.patch("/conversations/{conversation_id}/active-leaf", response_model=ConversationResponse)
async def set_active_leaf(
    conversation_id: str,
    payload: ActiveLeafRequest,
    token_info: dict = Depends(require_scopes("native:conversations:write")),
):
    """형제 버전 전환 — 활성 리프를 지정 메시지로 이동."""
    try:
        return await cs.set_active_leaf(
            conversation_id,
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
            domain_id=history_domain_id(token_info),
            message_id=payload.message_id,
            descend=payload.descend,
        )
    except (
        cs.ConversationNotFound,
        cs.ConversationForbidden,
        cs.ConversationRunActive,
        cs.ChatStorageUnavailable,
    ) as exc:
        raise _map_error(exc) from exc


@router.post("/conversations/{conversation_id}/fork", response_model=ConversationResponse, status_code=201)
async def fork_conversation(
    conversation_id: str, payload: ForkRequest, token_info: dict = Depends(require_scopes("native:conversations:write"))
):
    """Create an independent conversation view sharing the selected immutable ancestry."""
    try:
        return await cs.fork_conversation(
            conversation_id,
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
            domain_id=history_domain_id(token_info),
            message_id=payload.message_id,
        )
    except (
        cs.ConversationNotFound,
        cs.ConversationForbidden,
        cs.ConversationRunActive,
        cs.HistoryIndexUnavailable,
        cs.ChatStorageUnavailable,
    ) as exc:
        raise _map_error(exc) from exc
