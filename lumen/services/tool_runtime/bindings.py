"""Tool binding construction and deferred catalog loading."""

from __future__ import annotations

import json
import logging
import re

from lumen_plugin_api.contracts import PluginError
from lumen_plugin_api.tools import GeneratedToolFile, ToolBinding, ToolDefinition, ToolTextPart
from lumen_plugin_api.tools import ToolExecutionResult as V2ToolExecutionResult

from lumen.services import mcp_adapter as mcp_ledger
from lumen.services import mcp_adapter as mcp_lumen
from lumen.services import mcp_adapter as mcp_registry
from lumen.services import mcp_client
from lumen.services.tools import ToolContext
from lumen.services.vault_tools import bindings as vault_bindings

from .contracts import (
    ToolBindingSession,
    _lumen_idempotency_key,
    _v2_config_fingerprint,
    _v2_destination_origin,
    _v2_effect,
    _v2_provider_name,
    _v2_result,
    execution_context,
    v2_builtin_tool_bindings,
)
from .selection import _load_custom, _load_mcp, _mcp_config_fingerprint

logger = logging.getLogger(__name__)


def _v2_mcp_result(value: str | mcp_client.McpToolOutput) -> V2ToolExecutionResult:
    if isinstance(value, str):
        return _v2_result(value)
    return V2ToolExecutionResult(
        status="completed",
        model_content=value.text,
        display=[ToolTextPart(text=value.text)] if value.text else [],
        generated_files=[
            GeneratedToolFile(data=file.data, name=file.name, media_type=file.media_type) for file in value.files
        ],
    )


def _v2_mcp_failure(error: PluginError) -> V2ToolExecutionResult:
    """Consumer-safe text: the plugin's own message for remote-server codes, fixed text for everything else."""
    content = mcp_client.consumer_message(error) or {
        "plugin_authority_revoked": "The selected MCP authority is no longer available.",
        "plugin_configuration_changed": "The selected MCP configuration has changed.",
        "plugin_incompatible": "The selected MCP provider is incompatible.",
    }.get(error.code, "MCP tool execution is unavailable.")
    return V2ToolExecutionResult(
        status="failed",
        model_content=content,
        display=[ToolTextPart(text=content)],
        error_code=error.code,
    )


async def _lumen_registry_bindings(ctx: ToolContext) -> tuple[ToolBinding, ...]:
    """Expose the explicit consumer-cloud registry entries of every enabled grant."""
    try:
        if ctx.lumen_snapshot_frozen:
            snapshots = mcp_lumen.frozen_snapshots(ctx.lumen_snapshot)
        else:
            snapshots = await mcp_lumen.selected_lumen_snapshots(user_id=ctx.user_id, project_id=ctx.project_id)
    except mcp_lumen.McpLumenAuthorityError:
        return ()

    bindings: list[ToolBinding] = []
    for snapshot in snapshots:
        if snapshot.user_id != ctx.user_id or snapshot.project_id != ctx.project_id:
            continue
        try:
            principal = await mcp_lumen.resolve_lumen_principal(snapshot)
        except mcp_lumen.McpLumenAuthorityError:
            continue
        bindings.extend(_grant_bindings(snapshot, principal, multi=len(snapshots) > 1))
    return tuple(bindings)


def _public_tool_name(name: str, snapshot, *, multi: bool) -> str | None:
    """Name a grant's tool for the model. Several grants can expose the same registry name, so a grant suffix keeps them unique.
    A single grant keeps the plain name, so single-grant tool names do not change."""
    if not multi:
        return name
    public = f"{name}__{snapshot.grant_id.replace('-', '')[:8]}"
    return public if len(public) <= 128 else None


def _grant_bindings(snapshot, principal, *, multi: bool) -> list[ToolBinding]:
    bindings: list[ToolBinding] = []
    for entry in mcp_registry.enabled_entries(principal):
        public_name = _public_tool_name(entry.name, snapshot, multi=multi)
        if public_name is None:
            logger.warning("Lumen tool name too long with grant suffix; tool excluded")
            continue
        definition = ToolDefinition(
            name=public_name,
            description=entry.description,
            input_schema={**entry.input_schema(), "additionalProperties": False},
            effect=entry.effect,
            parallel_safe=entry.effect == "read",
            source="managed",
            activity_category="Lumen",
        )
        config_fingerprint = _v2_config_fingerprint(
            {
                "grant_id": snapshot.grant_id,
                "credential_epoch": snapshot.credential_epoch,
                "selection_generation": snapshot.selection_generation,
                "registry_version": mcp_registry.REGISTRY_VERSION,
                "service_fingerprint": mcp_registry.enabled_service_fingerprint(principal),
                "tool_name": entry.name,
            }
        )

        async def execute(
            arguments: dict[str, object],
            context: object,
            *,
            registry_entry=entry,
            frozen_snapshot=snapshot,
        ) -> V2ToolExecutionResult:
            if (
                not isinstance(context, ToolContext)
                or context.user_id != frozen_snapshot.user_id
                or context.project_id != frozen_snapshot.project_id
            ):
                return V2ToolExecutionResult(
                    status="failed",
                    model_content="Cloud tool execution context is invalid.",
                    error_code="invalid_tool_context",
                )
            try:
                current_principal = await mcp_lumen.resolve_lumen_principal(frozen_snapshot)
                parsed = mcp_registry.parse_entry_arguments(registry_entry, arguments)
                normalized = parsed.model_dump(mode="json")
                cloud_context = mcp_registry.ConsumerCloudContext(principal=current_principal)
                if registry_entry.effect == "read":
                    try:
                        result = await mcp_registry.dispatch(cloud_context, entry=registry_entry, arguments=parsed)
                        payload = mcp_registry.output_payload(registry_entry, result)
                    except Exception as exc:
                        await mcp_ledger.record_read_invocation(
                            current_principal,
                            entry=registry_entry,
                            arguments=normalized,
                            status="failed",
                            error=str(exc),
                            source="lumen",
                        )
                        raise
                    await mcp_ledger.record_read_invocation(
                        current_principal,
                        entry=registry_entry,
                        arguments=normalized,
                        status="succeeded",
                        source="lumen",
                    )
                else:
                    if not context.run_id or not context.tool_call_id:
                        raise mcp_ledger.McpInvocationError("Lumen mutation requires a durable tool call")
                    claim = await mcp_ledger.claim_mutation(
                        current_principal,
                        entry=registry_entry,
                        arguments=normalized,
                        idempotency_key=_lumen_idempotency_key(
                            run_id=context.run_id,
                            tool_call_id=context.tool_call_id,
                        ),
                        source="lumen",
                    )
                    if claim.state == "replay":
                        assert claim.result is not None
                        payload = claim.result
                    elif claim.state in {"in_progress", "unknown", "failed"}:
                        raise mcp_ledger.McpInvocationError(claim.error or "Cloud mutation is unavailable")
                    else:
                        try:
                            await mcp_registry.build_mutation_preview(
                                cloud_context, entry=registry_entry, arguments=parsed
                            )
                        except Exception:
                            await mcp_ledger.fail_pre_dispatch(
                                current_principal,
                                invocation_id=claim.invocation_id,
                                error="Lumen pre-dispatch validation failed",
                                source="lumen",
                            )
                            raise
                        try:
                            current_principal = await mcp_lumen.resolve_lumen_principal(frozen_snapshot)
                        except Exception:
                            await mcp_ledger.fail_pre_dispatch(
                                current_principal,
                                invocation_id=claim.invocation_id,
                                error="Lumen delegated MCP selection changed before dispatch",
                                source="lumen",
                            )
                            raise
                        cloud_context = mcp_registry.ConsumerCloudContext(principal=current_principal)
                        await mcp_ledger.authorize_mutation_dispatch(
                            current_principal, invocation_id=claim.invocation_id, source="lumen"
                        )
                        try:
                            result = await mcp_registry.dispatch(cloud_context, entry=registry_entry, arguments=parsed)
                            payload = mcp_registry.output_payload(registry_entry, result)
                            await mcp_ledger.complete_mutation(
                                current_principal,
                                invocation_id=claim.invocation_id,
                                result=payload,
                                source="lumen",
                            )
                        except Exception:
                            try:
                                await mcp_ledger.complete_mutation(
                                    current_principal,
                                    invocation_id=claim.invocation_id,
                                    error="Lumen mutation outcome is unknown after dispatch authorization",
                                    source="lumen",
                                )
                            except mcp_ledger.McpInvocationError:
                                pass
                            raise
                content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                return V2ToolExecutionResult(
                    status="completed",
                    model_content=content,
                    display=[ToolTextPart(text=content)],
                )
            except mcp_ledger.McpToolRefused as exc:
                return V2ToolExecutionResult(
                    status="failed",
                    model_content=f"The cloud tool refused the request: {exc}",
                    error_code="cloud_tool_refused",
                )
            except Exception:
                logger.warning("Lumen cloud registry call failed tool=%s", registry_entry.name, exc_info=True)
                return V2ToolExecutionResult(
                    status="failed",
                    model_content="Cloud control-plane call was denied or is unavailable.",
                    error_code="cloud_control_unavailable",
                )

        async def preview(
            arguments: dict[str, object],
            context: object,
            *,
            registry_entry=entry,
            frozen_snapshot=snapshot,
        ) -> dict[str, object]:
            if registry_entry.effect != "external_mutation":
                return {}
            if (
                not isinstance(context, ToolContext)
                or context.user_id != frozen_snapshot.user_id
                or context.project_id != frozen_snapshot.project_id
            ):
                raise ValueError("Cloud tool execution context is invalid")
            current_principal = await mcp_lumen.resolve_lumen_principal(frozen_snapshot)
            parsed = mcp_registry.parse_entry_arguments(registry_entry, arguments)
            plan = await mcp_registry.build_mutation_preview(
                mcp_registry.ConsumerCloudContext(principal=current_principal),
                entry=registry_entry,
                arguments=parsed,
            )
            transition = plan["intended_transition"]
            identity = plan["resource_identity"]
            if not isinstance(transition, str) or not isinstance(identity, str):
                raise ValueError("Cloud mutation preview is invalid")
            detail = f"{transition}: {identity}"
            if plan.get("current_state"):
                detail += f" (current state: {plan['current_state']})"
            if plan.get("estimated_effect"):
                detail += f"\n{plan['estimated_effect']}"
            for resource in plan.get("dependent_resources", []):
                detail += f"\n{resource}"
            return {
                "preview": [ToolTextPart(text=detail).model_dump(mode="json")],
                "expected_state_revision": None,
                "writer_fence": None,
            }

        bindings.append(
            ToolBinding(
                definition=definition,
                execute=execute,
                preview=preview if entry.effect == "external_mutation" else None,
                config_fingerprint=config_fingerprint,
            )
        )
    return bindings


def _binding_schema(binding: ToolBinding) -> dict:
    definition = binding.definition
    return {
        "type": "function",
        "function": {
            "name": definition.name,
            "description": definition.description,
            "parameters": definition.input_schema,
        },
    }


def _closed_mcp_input_schema(raw_schema: object) -> dict:
    """Close explicitly enumerated MCP object schemas without permitting dynamic maps."""
    source = raw_schema if isinstance(raw_schema, dict) else {"type": "object", "properties": {}}

    def normalize(value: object) -> object:
        if isinstance(value, dict):
            normalized = {key: normalize(child) for key, child in value.items()}
            if normalized.get("type") == "object" and isinstance(normalized.get("properties"), dict):
                normalized["additionalProperties"] = False
            return normalized
        if isinstance(value, list):
            return [normalize(child) for child in value]
        return value

    normalized = normalize(source)
    return normalized if isinstance(normalized, dict) else {"type": "object", "properties": {}}


_CATALOG_TERM_RE = re.compile(r"[a-z0-9_]{2,}|[가-힣]{2,}", re.IGNORECASE)
_CATALOG_CAPABILITY_ALIASES = (
    ("클라우드", ("cloud", "nova", "cinder", "neutron")),
    ("컴퓨트", ("compute", "nova", "vm", "server", "servers", "instance", "instances")),
    ("컴퓨팅", ("compute", "nova", "vm", "server", "servers", "instance", "instances")),
    ("가상머신", ("vm", "nova", "server", "servers", "instance", "instances")),
    ("인스턴스", ("vm", "nova", "server", "servers", "instance", "instances")),
    ("서버", ("vm", "nova", "server", "servers")),
    ("콘솔", ("console", "log")),
    ("리사이즈", ("resize",)),
    ("플레이버", ("flavor", "flavors")),
    ("키페어", ("keypair", "keypairs")),
    ("이미지", ("image", "images", "glance")),
    ("스토리지", ("storage", "cinder", "volume", "volumes", "swift", "manila")),
    ("볼륨", ("volume", "volumes", "cinder")),
    ("스냅샷", ("snapshot", "snapshots")),
    ("백업", ("backup", "backups")),
    ("네트워크", ("network", "networks", "neutron", "subnet", "subnets")),
    ("서브넷", ("subnet", "subnets", "neutron")),
    ("포트", ("port", "ports", "neutron")),
    ("라우터", ("router", "routers", "neutron")),
    ("플로팅", ("floating", "ip", "neutron")),
    ("유동", ("floating", "ip", "neutron")),
    ("공인", ("floating", "ip")),
    ("보안", ("security", "group", "rule")),
    ("규칙", ("rule", "rules")),
    ("오브젝트", ("object", "storage", "swift", "container")),
    ("버킷", ("object", "storage", "swift", "container")),
    ("파일", ("file", "storage", "manila", "share")),
    ("공유", ("share", "manila")),
    ("스택", ("stack", "orchestration", "heat")),
    ("오케스트레이션", ("stack", "orchestration", "heat")),
    ("로드밸런서", ("load", "balancer", "octavia", "listener", "pool")),
    ("로드 밸런서", ("load", "balancer", "octavia", "listener", "pool")),
    ("부하분산", ("load", "balancer", "octavia")),
    ("리스너", ("listener", "load", "balancer")),
    ("멤버", ("member",)),
    ("레코드", ("recordset", "dns", "designate")),
    ("도메인", ("dns", "zone", "designate")),
    ("프로젝트", ("identity", "project", "keystone")),
    ("사용자", ("identity", "user", "keystone")),
    ("구성원", ("identity", "member", "keystone")),
    ("역할", ("identity", "role", "keystone")),
    ("자격 증명", ("application", "credential")),
    ("쿼터", ("quota",)),
    ("할당량", ("quota",)),
    ("시크릿", ("key", "manager", "secret", "barbican")),
    ("데이터베이스", ("database", "trove")),
)
# Verbs only order results: "조회" alone must not make every list tool relevant.
_CATALOG_ACTION_ALIASES = (
    ("생성", ("create",)),
    ("만들", ("create",)),
    ("추가", ("create", "add")),
    ("삭제", ("delete", "remove")),
    ("지워", ("delete", "remove")),
    ("제거", ("delete", "remove")),
    ("수정", ("update",)),
    ("변경", ("update",)),
    ("조회", ("list", "get")),
    ("목록", ("list",)),
    ("상세", ("get",)),
    ("요약", ("list", "overview")),
    ("읽기", ("list", "get")),
    ("연결", ("attach", "associate", "interface")),
    ("해제", ("detach", "disassociate", "remove")),
    ("시작", ("action", "start")),
    ("중지", ("action", "stop")),
    ("재부팅", ("action", "reboot")),
)
_CATALOG_ACTION_TERMS = frozenset(
    {"list", "get", "create", "add", "delete", "remove", "update", "attach", "detach", "associate", "disassociate"}
    | {"action", "start", "stop", "reboot", "overview", "interface", "set"}
)


def _catalog_terms(value: str) -> set[str]:
    # Split provider names too; Korean capability stems tolerate grammatical particles.
    terms = set(_CATALOG_TERM_RE.findall(value.replace("_", " ")))
    for stem, aliases in (*_CATALOG_CAPABILITY_ALIASES, *_CATALOG_ACTION_ALIASES):
        if stem in value:
            terms.update(aliases)
    return terms


def _catalog_score(binding: ToolBinding, query: str) -> int:
    """Relevance of one tool to a capability query; 0 means unrelated.

    A tool's own name outweighs its description, so "인스턴스 조회" ranks the instance list
    above every tool that merely mentions servers, and results are not cut in registry order.
    """
    definition = binding.definition
    searchable = " ".join(
        (definition.name, definition.description, definition.source, definition.activity_category)
    ).casefold()
    query = query.casefold()
    if query in searchable:
        return 10 + 3 * len(_catalog_terms(query) & _catalog_terms(definition.name.casefold()))
    query_terms = _catalog_terms(query)
    searchable_terms = _catalog_terms(searchable)
    if not (query_terms - _CATALOG_ACTION_TERMS) & searchable_terms:
        return 0
    name_hits = len(query_terms & _catalog_terms(definition.name.casefold()))
    return 3 * name_hits + len(query_terms & searchable_terms)


async def _search_and_load_bindings(
    arguments: dict[str, object],
    context: ToolContext,
    target_bindings: dict[str, ToolBinding],
    *,
    include_managed: bool,
) -> V2ToolExecutionResult:
    session = context.binding_session
    if not isinstance(session, ToolBindingSession):
        return V2ToolExecutionResult(
            status="failed",
            model_content="Tool execution context is invalid.",
            error_code="invalid_tool_context",
        )
    query = arguments.get("query")
    category = arguments.get("category")
    maximum = arguments.get("max_results", 5)
    if not isinstance(query, str) or not (query := query.strip()) or len(query) > 160:
        return V2ToolExecutionResult(
            status="failed",
            model_content="Provide a concise tool capability query.",
            error_code="invalid_tool_catalog_query",
        )
    if category is not None and (not isinstance(category, str) or len(category.strip()) > 100):
        return V2ToolExecutionResult(
            status="failed",
            model_content="category must be a concise category filter.",
            error_code="invalid_tool_catalog_category",
        )
    if not isinstance(maximum, int) or not 1 <= maximum <= 8:
        return V2ToolExecutionResult(
            status="failed",
            model_content="max_results must be between 1 and 8.",
            error_code="invalid_tool_catalog_limit",
        )
    deferred = await v2_tool_bindings(
        context,
        extension_load_policy="on_demand",
        include_platform=False,
        include_managed=include_managed,
    )
    session.deferred_bindings = deferred
    category_needle = category.strip().casefold() if isinstance(category, str) and category.strip() else None
    scored = [
        (score, index, binding)
        for index, binding in enumerate(deferred.values())
        if (include_managed or binding.definition.source != "mcp" or binding.definition.effect == "read")
        and (
            category_needle is None
            or category_needle in binding.definition.activity_category.casefold()
            or category_needle in binding.definition.source.casefold()
        )
        and (score := _catalog_score(binding, query)) > 0
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    selected = [binding for _, _, binding in scored[:maximum]]
    for binding in selected:
        target_bindings[binding.definition.name] = binding
        session.loaded_names.add(binding.definition.name)
    catalog = [
        {
            "name": binding.definition.name,
            "description": binding.definition.description[:280],
            "source": binding.definition.source,
            "category": binding.definition.activity_category,
        }
        for binding in selected
    ]
    payload: dict[str, object] = {"loaded_tools": [item["name"] for item in catalog], "tools": catalog}
    if len(scored) > len(selected):
        payload["more_matches"] = len(scored) - len(selected)
        payload["hint"] = "More tools match. Search again with a narrower resource and action, e.g. 'router create'."
    if any(binding.definition.source == "managed" for binding in selected) or _catalog_terms(query.casefold()) & {
        "cloud",
        "nova",
        "vm",
        "instance",
        "instances",
        "cinder",
        "neutron",
    }:
        managed_mutation_eligible = any(
            binding.definition.source == "managed" and binding.definition.effect == "external_mutation"
            for binding in deferred.values()
        )
        instructions = "Cloud writes require protocol v2 and explicit owner/project write consent. "
        if not include_managed:
            instructions += (
                "An operator must qualify and enable protocol v2 on both API and workers first. "
                "Changing consent alone cannot enable writes; inspect tools again after activation "
                "to determine whether write consent is missing."
            )
        elif not managed_mutation_eligible:
            instructions += (
                "No managed cloud mutation is currently eligible. If access is read-only or disabled, "
                "open Afterglow chat settings → MCP → Afterglow MCP, deactivate read-only access if active, "
                "then activate, choose Read and manage, verify the current project and approve. "
                "Current native role ceilings and service availability still apply."
            )
        else:
            instructions += "Managed cloud mutations are already eligible; do not deactivate or re-consent."
        payload["cloud_access"] = {
            "mutation_protocol_version": 2,
            "runtime_supports_mutations": include_managed,
            "managed_mutation_eligible": managed_mutation_eligible,
            "write_consent_required": not managed_mutation_eligible if include_managed else None,
            "consent_url": "/dashboard/chat/settings?section=mcp",
            "instructions": instructions,
            "vm_creation": (
                "Use image, flavor, network, keypair, security group and quota read tools to gather choices. "
                "Ask the user for missing selections; never invent IDs or silently choose access settings. "
                "Propose afterglow_vm_create with explicit image_id, flavor_id, network_id, "
                "boot_volume_size_gb, user-owned key_name and project-owned security_group_ids. "
                "Review the server-validated public preview of VM selections, boot-volume deletion policy, "
                "availability zone and schedule before human approval. Raw argument values are redacted "
                "in public approval events. Acceptance is not guest readiness."
            ),
        }
    return V2ToolExecutionResult(
        status="completed",
        model_content=json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        display=[ToolTextPart(text=f"도구 후보 {len(catalog)}개를 확인하고 기술을 로드했습니다.")],
    )


def _catalog_binding(target_bindings: dict[str, ToolBinding], *, include_managed: bool) -> ToolBinding:
    async def list_available_tools(arguments: dict[str, object], context: object) -> V2ToolExecutionResult:
        if not isinstance(context, ToolContext):
            return V2ToolExecutionResult(
                status="failed",
                model_content="Tool execution context is invalid.",
                error_code="invalid_tool_context",
            )
        return await _search_and_load_bindings(
            arguments,
            context,
            target_bindings,
            include_managed=include_managed,
        )

    return ToolBinding(
        definition=ToolDefinition(
            name="list_available_tools",
            description="Search eligible on-demand tools by capability and load at most eight schemas for this run.",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 160},
                    "category": {"type": "string", "minLength": 1, "maxLength": 100},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 8},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            effect="read",
            parallel_safe=False,
            source="builtin",
            activity_category="도구 준비",
        ),
        execute=list_available_tools,
    )


async def v2_tool_bindings(
    ctx: ToolContext,
    *,
    extension_load_policy: str | None = None,
    include_platform: bool = True,
    include_managed: bool = False,
) -> dict[str, ToolBinding]:
    """Resolve tenant-scoped bindings, optionally restricted to one extension load policy."""
    if not ctx.tools_enabled:
        return {}
    frozen_credential_epochs = dict(ctx.expected_mcp_credential_versions or ())
    bindings = await v2_builtin_tool_bindings(ctx) if include_platform else {}

    def add(binding: ToolBinding) -> None:
        if binding.definition.name in bindings:
            raise ValueError(f"duplicate v2 tool name: {binding.definition.name}")
        bindings[binding.definition.name] = binding

    if include_platform:
        if ctx.image_tool_enabled:
            from . import image_tool

            add(image_tool.binding())
        for binding in vault_bindings(ctx).values():
            add(binding)

    if include_managed or extension_load_policy == "on_demand":
        for binding in await _lumen_registry_bindings(ctx):
            # Legacy chat has no managed mutation approval boundary. Delegated
            # reads are safe to discover lazily, but mutations remain v2-only.
            if include_managed or binding.definition.effect == "read":
                add(binding)

    for custom in await _load_custom(ctx):
        # Domain HTTP tools are explicit, on-demand and use the v2 approval boundary for mutations.
        if (
            custom.get("scope") == "domain"
            and extension_load_policy is not None
            and not include_managed
            and custom.get("effect") != "read"
        ):
            continue
        if extension_load_policy is not None and custom.get("load_policy") != extension_load_policy:
            continue
        identifier = custom.get("id")
        if not isinstance(identifier, int):
            continue
        destination_origin = _v2_destination_origin(custom.get("url"))
        if destination_origin is None:
            logger.warning("custom tool without a canonical destination excluded from v2 bindings id=%s", identifier)
            continue
        from lumen.plugins.tools_host import bind_default_tool

        try:
            bound = await bind_default_tool("custom_http", execution_context(ctx), custom)
        except (PluginError, TypeError, ValueError):
            logger.warning("invalid custom tool excluded from v2 bindings id=%s", identifier)
            continue

        async def execute(
            arguments: dict[str, object], context: object, *, tool_id=identifier, original=custom, binding=bound
        ) -> V2ToolExecutionResult:
            if not isinstance(context, ToolContext):
                return V2ToolExecutionResult(
                    status="failed",
                    model_content="Tool execution context is invalid.",
                    error_code="invalid_tool_context",
                )
            current = next((item for item in await _load_custom(context) if item.get("id") == tool_id), None)
            if current is None or current != original:
                return V2ToolExecutionResult(
                    status="failed",
                    model_content="The selected custom tool is no longer available.",
                    error_code="extension_unavailable",
                )
            return await binding.execute(arguments, execution_context(context))

        add(
            ToolBinding(
                definition=bound.definition,
                execute=execute,
                config_fingerprint=_v2_config_fingerprint(custom),
                destination_origin=destination_origin,
                load_policy=custom.get("load_policy")
                if custom.get("load_policy") in {"preloaded", "on_demand"}
                else None,
            )
        )

    for server in await _load_mcp(ctx):
        if extension_load_policy is not None and server.get("load_policy") != extension_load_policy:
            continue
        identifier = server.get("id")
        if not isinstance(identifier, int):
            continue
        frozen_oauth = server.get("auth_mode") == "oauth"
        frozen_epoch = frozen_credential_epochs.get(identifier) if frozen_oauth else None
        if frozen_oauth and (type(frozen_epoch) is not int or frozen_epoch < 1):
            continue
        destination_origin = _v2_destination_origin(server.get("url"))
        if destination_origin is None:
            logger.warning("MCP server without a canonical destination excluded from v2 bindings server=%s", identifier)
            continue
        try:
            discovered = await mcp_client.list_tools(server, context=execution_context(ctx))
        except Exception:
            logger.warning("MCP discovery failed for v2 bindings server=%s", identifier, exc_info=True)
            continue
        frozen_config = _mcp_config_fingerprint(server)
        frozen_owner = (ctx.user_id, ctx.project_id, ctx.run_id)
        for method in discovered:
            if not isinstance(method, dict) or not isinstance(method.get("name"), str):
                continue
            try:
                definition = ToolDefinition(
                    name=_v2_provider_name("mcp", identifier, method["name"]),
                    description=str(method.get("description") or method["name"]),
                    input_schema=_closed_mcp_input_schema(method.get("input_schema")),
                    effect=_v2_effect((server.get("effect_overrides") or {}).get(method["name"])),
                    source="mcp",
                    activity_category=f"MCP · {str(server.get('name') or '서버')[:80]}",
                )
            except (TypeError, ValueError) as exc:
                logger.warning(
                    "invalid MCP tool excluded from v2 bindings server=%s name=%r reason=%s",
                    identifier,
                    method.get("name"),
                    exc,
                )
                continue

            async def execute(
                arguments: dict[str, object],
                context: object,
                *,
                server_id=identifier,
                method_name=method["name"],
                expected_config=frozen_config,
                expected_owner=frozen_owner,
                expected_oauth=frozen_oauth,
                expected_credential_epoch=frozen_epoch,
            ) -> V2ToolExecutionResult:
                if not isinstance(context, ToolContext):
                    return V2ToolExecutionResult(
                        status="failed",
                        model_content="Tool execution context is invalid.",
                        error_code="invalid_tool_context",
                    )
                if expected_oauth and (type(expected_credential_epoch) is not int or expected_credential_epoch < 1):
                    return _v2_mcp_failure(PluginError("plugin_authority_revoked"))
                current = next((item for item in await _load_mcp(context) if item.get("id") == server_id), None)
                if (
                    (context.user_id, context.project_id, context.run_id) != expected_owner
                    or current is None
                    or _mcp_config_fingerprint(current) != expected_config
                ):
                    return V2ToolExecutionResult(
                        status="failed",
                        model_content="The selected MCP server is no longer available.",
                        error_code="extension_unavailable",
                    )
                try:
                    return _v2_mcp_result(
                        await mcp_client.call_tool(
                            current,
                            method_name,
                            arguments,
                            context=execution_context(context),
                            expected_credential_epoch=expected_credential_epoch,
                        )
                    )
                except PluginError as error:
                    return _v2_mcp_failure(error)
                except Exception:
                    return _v2_mcp_failure(PluginError("plugin_unavailable"))

            add(
                ToolBinding(
                    definition=definition,
                    execute=execute,
                    config_fingerprint=frozen_config,
                    destination_origin=destination_origin,
                    load_policy=server.get("load_policy")
                    if server.get("load_policy") in {"preloaded", "on_demand"}
                    else None,
                )
            )
    if include_platform and extension_load_policy in {None, "preloaded"}:
        from lumen.plugins.bindings import bind_tool

        for snapshot in ctx.plugin_tool_snapshots:
            # Admission owns freezing; bind_tool revalidates identity, schema and
            # owner scope before dispatch and again at each actual invocation.
            add(await bind_tool(snapshot, execution_context(ctx)))

    if (
        include_platform
        and extension_load_policy in {None, "preloaded"}
        and isinstance(ctx.binding_session, ToolBindingSession)
    ):
        add(_catalog_binding(bindings, include_managed=True))
    return bindings


async def _legacy_dynamic_bindings(ctx: ToolContext) -> dict[str, ToolBinding]:
    session = ctx.binding_session
    if not isinstance(session, ToolBindingSession):
        return {}
    if not session.legacy_preloaded:
        preloaded = await v2_tool_bindings(
            ctx,
            extension_load_policy="preloaded",
            include_platform=False,
        )
        preloaded.update(vault_bindings(ctx))
        if ctx.image_tool_enabled:
            from . import image_tool

            preloaded[image_tool.NAME] = image_tool.binding()
        session.legacy_bindings.update(
            (name, binding)
            for name, binding in preloaded.items()
            if binding.definition.source != "mcp" or binding.definition.effect == "read"
        )
        session.legacy_preloaded = True
    bindings = dict(session.legacy_bindings)
    bindings["list_available_tools"] = _catalog_binding(session.legacy_bindings, include_managed=False)
    return bindings


async def restore_v2_deferred_bindings(
    ctx: ToolContext,
    bindings: dict[str, ToolBinding],
    names: list[str],
    *,
    include_managed: bool,
) -> None:
    """Rebuild previously loaded bindings after durable graph replay."""
    if not isinstance(ctx.binding_session, ToolBindingSession) or not names:
        return
    deferred = await v2_tool_bindings(
        ctx,
        extension_load_policy="on_demand",
        include_platform=False,
        include_managed=include_managed,
    )
    if not include_managed:
        deferred = {
            name: binding
            for name, binding in deferred.items()
            if binding.definition.source != "mcp" or binding.definition.effect == "read"
        }
    ctx.binding_session.deferred_bindings = deferred
    unavailable = [name for name in names if name not in deferred]
    if unavailable:
        raise RuntimeError("a previously loaded tool is no longer eligible for this run")
    for name in names:
        bindings[name] = deferred[name]
        ctx.binding_session.loaded_names.add(name)
