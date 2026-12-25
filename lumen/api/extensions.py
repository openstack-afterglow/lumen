"""빌트인 AI 채팅 확장 API — MCP 서버 / 커스텀 HTTP 툴 / skill 관리.

- 관리자 라우터(require_admin): scope='global' 확장 CRUD (전체 적용).
- 사용자 라우터(require_scopes): 본인 scope='user' 확장 CRUD (본인 적용) + 활성 global 열람.

MCP와 커스텀 HTTP 툴은 durable worker의 ``tool_runtime``에서 frozen selection을 재검증한 뒤 실행한다.
소유권은 ``extensions_store``가 강제하고 모든 사용자 경로는 서비스 역할 및 API-key scope를 검증한다.
"""

from __future__ import annotations

import secrets
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from lumen.auth import ensure_scopes, require_admin, require_scopes
from lumen.services import extensions_store as es
from lumen.services import (
    mcp_bundles,
    mcp_connections,
    mcp_oauth,
    mcp_registry_catalog,
    mcp_registry_model,
    mcp_settings,
    skill_directory,
)

admin_router = APIRouter(dependencies=[Depends(require_admin)])
user_router = APIRouter()


# --- 요청 모델 ---
class McpServerBody(BaseModel):
    """A user-owned public remote MCP source.

    User sources are HTTPS Streamable HTTP only. OAuth is detected after
    registration; arbitrary headers, commands, and secret variables are rejected.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=100)
    transport: str | None = Field(default=None, max_length=20)
    url: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None


class McpActivationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_active: bool = Field(strict=True)
    config_version: int = Field(strict=True, ge=1)


class AdminMcpServerBody(McpServerBody):
    """Administrator-approved OAuth or static-header MCP source."""

    headers: dict | None = None
    auth_mode: Literal["none", "oauth", "admin"] | None = None
    oauth_scopes: list[str] | None = None
    oauth_client_id: str | None = Field(default=None, max_length=512)
    oauth_client_secret: str | None = Field(default=None, max_length=4096)
    load_policy: Literal["preloaded", "on_demand"] | None = None


class AdminMcpRegistryInstallBody(BaseModel):
    """Administrator install of one GitHub MCP Registry entry. Supply only the values that entry needs."""

    variables: dict[str, str] | None = None
    auth_mode: Literal["none", "oauth", "admin"] | None = None
    headers: dict[str, str] | None = None
    label: str | None = Field(default=None, max_length=100)
    model_config = ConfigDict(extra="forbid", protected_namespaces=())


class AdminMcpConnectionBody(BaseModel):
    """A global connection: one authorized view of a service, with its own label, credentials and permissions."""

    name: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=1, max_length=500)
    transport: Literal["http", "sse"] = "http"
    auth_mode: Literal["none", "oauth", "admin"] = "none"
    template_key: str | None = Field(default=None, max_length=100)
    label: str | None = Field(default=None, max_length=100)
    headers: dict[str, str] | None = None
    model_config = ConfigDict(extra="forbid", protected_namespaces=())


class AdminMcpConnectionPatchBody(BaseModel):
    """Credential or availability change. Each one bumps config_version, as any authority change does."""

    headers: dict[str, str] | None = None
    is_active: bool | None = None
    model_config = ConfigDict(extra="forbid", protected_namespaces=())


class CustomToolBody(BaseModel):
    name: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=500)
    method: str | None = Field(default=None, max_length=10)
    url: str | None = Field(default=None, max_length=500)
    params_schema: dict | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=60)
    is_active: bool | None = None

    model_config = ConfigDict(extra="forbid", protected_namespaces=())


class AdminCustomToolBody(CustomToolBody):
    """Administrator-only global custom tool policy."""

    load_policy: Literal["preloaded", "on_demand"] | None = None


class SkillBody(BaseModel):
    """스킬 정의 — 선택 시 채팅 system 프리앰블에 주입되는 지침(SKILL.md 본문).

    instructions 는 시크릿/프로프라이어터리로 취급되어 AES-256-GCM 으로 암호화 저장된다.
    """

    name: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    instructions: str | None = Field(default=None, max_length=20000)
    is_active: bool | None = None


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, es.ExtensionNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, es.ExtensionForbidden):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, mcp_registry_model.McpRegistryNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, mcp_registry_model.McpRegistryError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, es.ExtensionValidationError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, mcp_oauth.McpOAuthError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=503, detail=str(exc))


_EXC = (
    es.ExtensionNotFound,
    es.ExtensionForbidden,
    es.ExtensionValidationError,
    es.ExtensionSecretUnavailable,
    es.ChatStorageUnavailable,
    mcp_registry_model.McpRegistryError,
    mcp_registry_model.McpRegistryNotFound,
)


class SkillDirectoryImportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=3, max_length=201)
    skill_id: str = Field(min_length=1, max_length=100)
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    is_active: bool = True


def _directory_http(exc: skill_directory.SkillDirectoryError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.code)


# ---------------------------------------------------------------------------
# 관리자 (global)
# ---------------------------------------------------------------------------
@admin_router.get("/admin/mcp-bundles")
async def admin_list_mcp_bundles():
    """List the built-in remote connector presets and whether each is installed."""
    try:
        return await mcp_bundles.catalog()
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/mcp-bundles/{slug}/install")
async def admin_install_mcp_bundle(slug: str, label: str | None = None):
    """Materialize one built-in bundle as a global MCP source.

    Idempotent by destination: a second call returns the existing row untouched
    rather than rewriting it, because rewriting bumps ``config_version`` and
    revokes every user's OAuth connection to that server.
    """
    try:
        return await mcp_bundles.install(slug, label=label)
    except mcp_bundles.McpBundleError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.get("/admin/mcp-registry")
async def admin_list_mcp_registry():
    """List every GitHub MCP Registry entry with its access state and install state."""
    try:
        return {"entries": await mcp_registry_catalog.catalog()}
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/mcp-registry/install-all")
async def admin_install_mcp_registry_all():
    """Install every entry that needs no administrator-supplied value.

    Idempotent by destination: rows that already exist are reported and left unchanged.
    """
    try:
        return await mcp_registry_catalog.install_all()
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/mcp-registry/install-featured")
async def admin_install_featured_mcp_registry():
    """Idempotently publish credential-free featured templates; never implicitly select them."""
    try:
        return await mcp_registry_catalog.install_featured()
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/mcp-registry/{entry_id}/install")
async def admin_install_mcp_registry_entry(entry_id: str, body: AdminMcpRegistryInstallBody):
    """Install one registry entry as a global MCP source.

    Idempotent by destination: a second call returns the existing row untouched rather than rewriting it.
    """
    try:
        return await mcp_registry_catalog.install(
            entry_id, variables=body.variables, auth_mode=body.auth_mode, label=body.label, headers=body.headers
        )
    except mcp_registry_model.McpRegistryNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except mcp_registry_model.McpRegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.get("/admin/mcp-connections")
async def admin_list_mcp_connections():
    """Every global connection with its transport, auth mode, label, tool catalog and refresh state."""
    try:
        return {"connections": await mcp_connections.list_connections()}
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/mcp-connections", status_code=201)
async def admin_create_mcp_connection(body: AdminMcpConnectionBody):
    """Create a connection, or return the one that already has this template and label, unchanged."""
    try:
        return await mcp_connections.create_connection(
            name=body.name,
            url=body.url,
            transport=body.transport,
            auth_mode=body.auth_mode,
            headers=body.headers,
            template_key=body.template_key,
            label=body.label,
        )
    except mcp_registry_model.McpRegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.patch("/admin/mcp-connections/{item_id}")
async def admin_update_mcp_connection(item_id: int, body: AdminMcpConnectionPatchBody):
    """Change credentials or availability. The patch is a full authority change, so config_version advances."""
    try:
        return await es.update("mcp", item_id, body.model_dump(exclude_unset=True), admin=True)
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/mcp-connections/{item_id}/catalog/refresh")
async def admin_refresh_mcp_connection_catalog(item_id: int, token_info: dict = Depends(require_admin)):
    """Re-discover one connection's tools. An OAuth connection is discovered with the caller's own token."""
    try:
        with mcp_settings.actor(token_info):
            return await mcp_connections.refresh_catalog(
                item_id, user_id=token_info.get("user_id"), project_id=token_info.get("project_id")
            )
    except mcp_registry_model.McpRegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.delete("/admin/mcp-connections/{item_id}", status_code=204)
async def admin_delete_mcp_connection(item_id: int):
    try:
        await es.delete("mcp", item_id, admin=True)
    except _EXC as exc:
        raise _http(exc) from exc
    return Response(status_code=204)


@admin_router.get("/admin/mcp-servers")
async def admin_list_mcp():
    try:
        return await es.list_global("mcp")
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/mcp-servers", status_code=201)
async def admin_create_mcp(body: AdminMcpServerBody):
    try:
        return await es.create("mcp", body.model_dump(exclude_unset=True), scope="global")
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.patch("/admin/mcp-servers/{item_id}")
async def admin_update_mcp(item_id: int, body: AdminMcpServerBody):
    try:
        return await es.update("mcp", item_id, body.model_dump(exclude_unset=True), admin=True)
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.delete("/admin/mcp-servers/{item_id}", status_code=204)
async def admin_delete_mcp(item_id: int):
    try:
        await es.delete("mcp", item_id, admin=True)
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.get("/admin/custom-tools")
async def admin_list_tools():
    try:
        return await es.list_global("tool")
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/custom-tools", status_code=201)
async def admin_create_tool(body: AdminCustomToolBody):
    try:
        return await es.create("tool", body.model_dump(exclude_unset=True), scope="global")
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.patch("/admin/custom-tools/{item_id}")
async def admin_update_tool(item_id: int, body: AdminCustomToolBody):
    try:
        return await es.update("tool", item_id, body.model_dump(exclude_unset=True), admin=True)
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.delete("/admin/custom-tools/{item_id}", status_code=204)
async def admin_delete_tool(item_id: int):
    try:
        await es.delete("tool", item_id, admin=True)
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.get("/admin/skills")
async def admin_list_skills():
    try:
        return await es.list_global("skill")
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/skills/directory/import", status_code=201)
async def admin_skill_directory_import(body: SkillDirectoryImportBody):
    try:
        skill_directory.require_enabled()
        created, _ = await _import_directory_skill(body, scope="global")
        return created
    except skill_directory.SkillDirectoryError as exc:
        raise _directory_http(exc) from exc
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.post("/admin/skills", status_code=201)
async def admin_create_skill(body: SkillBody):
    try:
        return await es.create("skill", body.model_dump(exclude_unset=True), scope="global")
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.patch("/admin/skills/{item_id}")
async def admin_update_skill(item_id: int, body: SkillBody):
    try:
        return await es.update("skill", item_id, body.model_dump(exclude_unset=True), admin=True)
    except _EXC as exc:
        raise _http(exc) from exc


@admin_router.delete("/admin/skills/{item_id}", status_code=204)
async def admin_delete_skill(item_id: int):
    try:
        await es.delete("skill", item_id, admin=True)
    except _EXC as exc:
        raise _http(exc) from exc


# ---------------------------------------------------------------------------
# 사용자 (본인 스코프 + 활성 global 열람)
# ---------------------------------------------------------------------------
def _owner(token_info: dict) -> tuple[str, str]:
    return token_info["user_id"], token_info["project_id"]


@user_router.get("/mcp-servers")
async def user_list_mcp(
    active_only: bool = False, token_info: dict = Depends(require_scopes("native:extensions:read"))
):
    uid, pid = _owner(token_info)
    # 선택적 기능 목록: 저장소 미가용/데이터 없음은 빈 목록으로 graceful 처리(503 아님).
    try:
        with mcp_settings.actor(token_info):
            return await es.list_for_user("mcp", user_id=uid, project_id=pid, active_only=active_only)
    except es.ChatStorageUnavailable:
        return []
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.post("/mcp-servers", status_code=201)
async def user_create_mcp(body: McpServerBody, token_info: dict = Depends(require_scopes("native:mcp:write"))):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            source = await es.create(
                "mcp", body.model_dump(exclude_unset=True), scope="user", owner_user_id=uid, owner_project_id=pid
            )
            return {**source, **(await mcp_oauth.detect(source["id"], user_id=uid, project_id=pid))}
    except _EXC + (mcp_oauth.McpOAuthError,) as exc:
        raise _http(exc) from exc


@user_router.patch("/mcp-servers/{item_id}/activation")
async def user_activate_mcp(
    item_id: int, body: McpActivationBody, token_info: dict = Depends(require_scopes("native:mcp:write"))
):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            return await es.set_mcp_activation(
                item_id, user_id=uid, project_id=pid,
                is_active=body.is_active, config_version=body.config_version,
            )
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.patch("/mcp-servers/{item_id}")
async def user_update_mcp(
    item_id: int, body: McpServerBody, token_info: dict = Depends(require_scopes("native:mcp:write"))
):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            source = await es.update(
                "mcp", item_id, body.model_dump(exclude_unset=True), requester_user_id=uid, requester_project_id=pid
            )
            if "url" in body.model_fields_set:
                return {**source, **(await mcp_oauth.detect(source["id"], user_id=uid, project_id=pid))}
            return source
    except _EXC + (mcp_oauth.McpOAuthError,) as exc:
        raise _http(exc) from exc


@user_router.delete("/mcp-servers/{item_id}", status_code=204)
async def user_delete_mcp(item_id: int, token_info: dict = Depends(require_scopes("native:extensions:delete"))):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            await es.delete("mcp", item_id, requester_user_id=uid, requester_project_id=pid)
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.get("/mcp-servers/{item_id}/oauth")
async def user_get_mcp_oauth_status(item_id: int, token_info: dict = Depends(require_scopes("native:extensions:read"))):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            return await mcp_oauth.status(item_id, user_id=uid, project_id=pid)
    except _EXC + (mcp_oauth.McpOAuthError,) as exc:
        raise _http(exc) from exc


@user_router.post("/mcp-servers/{item_id}/oauth/start")
async def user_start_mcp_oauth(
    item_id: int, request: Request, response: Response, token_info: dict = Depends(require_scopes("native:mcp:write"))
):
    if not mcp_settings.human(token_info):
        raise HTTPException(status_code=403, detail="MCP OAuth approval requires an unrestricted human session")
    uid, pid = _owner(token_info)
    initiator_nonce = secrets.token_urlsafe(32)
    try:
        await mcp_settings.check_oauth_management(token_info, item_id)
        with mcp_settings.actor(token_info):
            result = await mcp_oauth.begin(
                item_id,
                user_id=uid,
                project_id=pid,
                initiator_nonce=initiator_nonce,
                return_origin=request.headers.get("origin"),
            )
    except _EXC + (mcp_oauth.McpOAuthError,) as exc:
        raise _http(exc) from exc
    response.set_cookie(
        mcp_oauth.INITIATOR_COOKIE,
        initiator_nonce,
        max_age=600,
        path="/api/v1/chat/mcp-oauth/callback",
        secure=mcp_oauth.callback_cookie_secure(),
        httponly=True,
        samesite="lax",
    )
    return result


@user_router.delete("/mcp-servers/{item_id}/oauth", status_code=204)
async def user_disconnect_mcp_oauth(
    item_id: int, token_info: dict = Depends(require_scopes("native:extensions:delete"))
):
    uid, pid = _owner(token_info)
    try:
        await mcp_settings.check_oauth_management(token_info, item_id)
        with mcp_settings.actor(token_info):
            await mcp_oauth.disconnect(item_id, user_id=uid, project_id=pid)
    except _EXC + (mcp_oauth.McpOAuthError,) as exc:
        raise _http(exc) from exc
    return Response(status_code=204)


@user_router.get("/custom-tools")
async def user_list_tools(token_info: dict = Depends(require_scopes("native:extensions:read"))):
    uid, pid = _owner(token_info)
    # 선택적 기능 목록: 저장소 미가용/데이터 없음은 빈 목록으로 graceful 처리(503 아님).
    try:
        with mcp_settings.actor(token_info):
            return await es.list_for_user("tool", user_id=uid, project_id=pid)
    except es.ChatStorageUnavailable:
        return []
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.post("/custom-tools", status_code=201)
async def user_create_tool(body: CustomToolBody, token_info: dict = Depends(require_scopes("native:extensions:write"))):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            return await es.create(
                "tool", body.model_dump(exclude_unset=True), scope="user", owner_user_id=uid, owner_project_id=pid
            )
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.patch("/custom-tools/{item_id}")
async def user_update_tool(
    item_id: int, body: CustomToolBody, token_info: dict = Depends(require_scopes("native:extensions:write"))
):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            return await es.update(
                "tool", item_id, body.model_dump(exclude_unset=True), requester_user_id=uid, requester_project_id=pid
            )
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.delete("/custom-tools/{item_id}", status_code=204)
async def user_delete_tool(item_id: int, token_info: dict = Depends(require_scopes("native:extensions:delete"))):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            await es.delete("tool", item_id, requester_user_id=uid, requester_project_id=pid)
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.get("/domains/{domain_id}/custom-tools")
async def user_list_domain_tools(
    domain_id: str, token_info: dict = Depends(require_scopes("native:extensions:read")),
):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            return await es.list_domain_tools(domain_id, user_id=uid, project_id=pid)
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.post("/domains/{domain_id}/custom-tools", status_code=201)
async def user_create_domain_tool(
    domain_id: str, body: CustomToolBody, token_info: dict = Depends(require_scopes("native:extensions:write")),
):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            return await es.create(
                "tool", body.model_dump(exclude_unset=True), scope="domain",
                owner_user_id=uid, owner_project_id=pid, owner_domain_id=domain_id,
            )
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.patch("/domains/{domain_id}/custom-tools/{item_id}")
async def user_update_domain_tool(
    domain_id: str, item_id: int, body: CustomToolBody,
    token_info: dict = Depends(require_scopes("native:extensions:write")),
):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            return await es.update(
                "tool", item_id, body.model_dump(exclude_unset=True),
                requester_user_id=uid, requester_project_id=pid, domain_id=domain_id,
            )
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.delete("/domains/{domain_id}/custom-tools/{item_id}", status_code=204)
async def user_delete_domain_tool(
    domain_id: str, item_id: int, token_info: dict = Depends(require_scopes("native:extensions:delete")),
):
    uid, pid = _owner(token_info)
    try:
        with mcp_settings.actor(token_info):
            await es.delete("tool", item_id, requester_user_id=uid, requester_project_id=pid, domain_id=domain_id)
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.get("/skills")
async def user_list_skills(include_private: bool = False, token_info: dict = Depends(require_scopes("native:extensions:read"))):
    if include_private:
        ensure_scopes(token_info, "native:extensions:write")
    uid, pid = _owner(token_info)
    # 선택적 기능 목록: 저장소 미가용/데이터 없음은 빈 목록으로 graceful 처리(503 아님).
    try:
        return await es.list_for_user("skill", user_id=uid, project_id=pid, include_private=include_private)
    except es.ChatStorageUnavailable:
        return []
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.post("/skills", status_code=201)
async def user_create_skill(body: SkillBody, token_info: dict = Depends(require_scopes("native:extensions:write"))):
    uid, pid = _owner(token_info)
    try:
        return await es.create(
            "skill", body.model_dump(exclude_unset=True), scope="user", owner_user_id=uid, owner_project_id=pid
        )
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.patch("/skills/{item_id}")
async def user_update_skill(
    item_id: int, body: SkillBody, token_info: dict = Depends(require_scopes("native:extensions:write"))
):
    uid, pid = _owner(token_info)
    try:
        return await es.update(
            "skill", item_id, body.model_dump(exclude_unset=True), requester_user_id=uid, requester_project_id=pid
        )
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.get("/skills/directory/status")
async def skill_directory_status(token_info: dict = Depends(require_scopes("native:extensions:read"))):
    return {"enabled": skill_directory.enabled(), "sources": ["skills.sh", "github"] if skill_directory.enabled() else []}


@user_router.get("/skills/directory/search")
async def skill_directory_search(
    q: str = Query(min_length=2, max_length=skill_directory.MAX_QUERY),
    limit: int = Query(default=20, ge=1, le=50),
    token_info: dict = Depends(require_scopes("native:extensions:read")),
):
    try:
        return {"query": q.strip(), "items": await skill_directory.search(q, limit)}
    except skill_directory.SkillDirectoryError as exc:
        raise _directory_http(exc) from exc


@user_router.get("/skills/directory/resolve")
async def skill_directory_resolve(
    input: str = Query(min_length=1, max_length=400),
    token_info: dict = Depends(require_scopes("native:extensions:read")),
):
    try:
        return await skill_directory.resolve(input)
    except skill_directory.SkillDirectoryError as exc:
        raise _directory_http(exc) from exc


@user_router.get("/skills/directory/preview")
async def skill_directory_preview(
    source: str = Query(min_length=3, max_length=201),
    skill_id: str = Query(min_length=1, max_length=100),
    token_info: dict = Depends(require_scopes("native:extensions:read")),
):
    uid, pid = _owner(token_info)
    try:
        fetched = await skill_directory.fetch(source, skill_id)
        existing = await _existing_directory_skill(uid, pid, fetched)
        return skill_directory.preview_view(fetched, existing)
    except skill_directory.SkillDirectoryError as exc:
        raise _directory_http(exc) from exc
    except _EXC as exc:
        raise _http(exc) from exc


async def _existing_directory_skill(uid: str, pid: str, fetched: dict) -> int | None:
    ref = skill_directory.source_ref(fetched["source"], fetched["skill_id"])
    try:
        rows = await es.list_for_user("skill", user_id=uid, project_id=pid, include_private=False)
    except es.ChatStorageUnavailable:
        return None
    return next((row["id"] for row in rows if row.get("scope") == "user" and row.get("source_ref") == ref), None)


async def _import_directory_skill(body: SkillDirectoryImportBody, **owner) -> tuple[dict, dict]:
    """Import exactly the content the user previewed: same digest or nothing."""
    fetched = await skill_directory.fetch(body.source, body.skill_id)
    if fetched["digest"] != body.content_digest:
        fetched = await skill_directory.fetch(body.source, body.skill_id, fresh=True)
        if fetched["digest"] != body.content_digest:
            raise skill_directory.SkillDirectoryError("skill_changed", 409)
    blockers = skill_directory.blockers_for(fetched["parsed"])
    if blockers:
        raise skill_directory.SkillDirectoryError(blockers[0], 400)
    return await es.create("skill", skill_directory.skill_fields(fetched, is_active=body.is_active), **owner), fetched


@user_router.post("/skills/directory/import", status_code=201)
async def skill_directory_import(
    body: SkillDirectoryImportBody, token_info: dict = Depends(require_scopes("native:extensions:write")),
):
    uid, pid = _owner(token_info)
    try:
        skill_directory.require_enabled()
        fetched_for_dupe = await skill_directory.fetch(body.source, body.skill_id)
        if await _existing_directory_skill(uid, pid, fetched_for_dupe) is not None:
            raise skill_directory.SkillDirectoryError("already_imported", 409)
        created, _ = await _import_directory_skill(body, scope="user", owner_user_id=uid, owner_project_id=pid)
        return created
    except skill_directory.SkillDirectoryError as exc:
        raise _directory_http(exc) from exc
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.delete("/skills/{item_id}", status_code=204)
async def user_delete_skill(item_id: int, token_info: dict = Depends(require_scopes("native:extensions:delete"))):
    uid, pid = _owner(token_info)
    try:
        await es.delete("skill", item_id, requester_user_id=uid, requester_project_id=pid)
    except _EXC as exc:
        raise _http(exc) from exc


class McpTemplateConnectionBody(AdminMcpRegistryInstallBody):
    template_id: str = Field(min_length=1, max_length=100)


@user_router.get("/mcp-settings")
async def user_mcp_settings(
    offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100),
    q: str | None = Query(default=None, max_length=100), featured: bool | None = None,
    access: Literal["open", "oauth", "credentials", "configure", "unreachable", "unavailable", "managed"] | None = None,
    state: Literal[
        "not_connected", "needs_auth", "personal_connected", "org_connected", "global_connected",
        "managed_available", "managed_unavailable",
    ] | None = None,
    token_info: dict = Depends(require_scopes("native:extensions:read")),
):
    try:
        return await mcp_settings.view(
            token_info, offset=offset, limit=limit, q=q, featured=featured, access=access, state=state
        )
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.post("/mcp-connections", status_code=201)
async def user_create_template_connection(
    body: McpTemplateConnectionBody, token_info: dict = Depends(require_scopes("native:mcp:write")),
):
    try:
        return await mcp_settings.create(token_info, **body.model_dump())
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.patch("/mcp-connections/{item_id}")
async def user_patch_template_connection(
    item_id: int, body: AdminMcpConnectionPatchBody,
    token_info: dict = Depends(require_scopes("native:mcp:write")),
):
    try:
        return await mcp_settings.update(token_info, item_id, body.model_dump(exclude_unset=True))
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.delete("/mcp-connections/{item_id}", status_code=204)
async def user_delete_template_connection(
    item_id: int, token_info: dict = Depends(require_scopes("native:extensions:delete")),
):
    try:
        await mcp_settings.delete(token_info, item_id)
    except _EXC as exc:
        raise _http(exc) from exc
    return Response(status_code=204)


@user_router.get("/domains/{domain_id}/mcp-connections")
async def user_list_domain_connections(
    domain_id: str, offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100),
    token_info: dict = Depends(require_scopes("native:extensions:read")),
):
    try:
        rows = await mcp_settings.domain_connections(token_info, domain_id)
        return {"connections": rows[offset:offset + limit], "total": len(rows), "offset": offset, "limit": limit,
                "next_offset": offset + limit if offset + limit < len(rows) else None}
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.post("/domains/{domain_id}/mcp-connections", status_code=201)
async def user_create_domain_connection(
    domain_id: str, body: McpTemplateConnectionBody,
    token_info: dict = Depends(require_scopes("native:mcp:write")),
):
    try:
        return await mcp_settings.create(token_info, domain_id=domain_id, **body.model_dump())
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.patch("/domains/{domain_id}/mcp-connections/{item_id}")
async def user_update_domain_connection(
    domain_id: str, item_id: int, body: AdminMcpServerBody,
    token_info: dict = Depends(require_scopes("native:mcp:write")),
):
    try:
        patch = body.model_dump(exclude_unset=True)
        if "load_policy" in patch:
            raise es.ExtensionValidationError("Domain connections always use on_demand loading")
        return await mcp_settings.update(token_info, item_id, patch, domain_id=domain_id)
    except _EXC as exc:
        raise _http(exc) from exc


@user_router.delete("/domains/{domain_id}/mcp-connections/{item_id}", status_code=204)
async def user_delete_domain_connection(
    domain_id: str, item_id: int,
    token_info: dict = Depends(require_scopes("native:extensions:delete")),
):
    try:
        await mcp_settings.delete(token_info, item_id, domain_id=domain_id)
    except _EXC as exc:
        raise _http(exc) from exc
    return Response(status_code=204)


@user_router.patch("/domains/{domain_id}/mcp-connections/{item_id}/activation")
async def user_activate_domain_connection(
    domain_id: str, item_id: int, body: McpActivationBody,
    token_info: dict = Depends(require_scopes("native:mcp:write")),
):
    """Member's personal consent to an exact organization revision; not organization mutation."""
    try:
        await mcp_settings.scoped_connection(token_info, item_id, domain_id)
        with mcp_settings.actor(token_info):
            return await es.set_mcp_activation(
                item_id, user_id=token_info["user_id"], project_id=token_info["project_id"],
                is_active=body.is_active, config_version=body.config_version,
            )
    except _EXC as exc:
        raise _http(exc) from exc
