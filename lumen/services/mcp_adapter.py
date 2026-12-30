"""Remote, fail-closed adapter for Afterglow's MCP control plane.

Only opaque delegated-grant snapshots cross the Lumen boundary.  The Afterglow
bridge revalidates owner, grant, credential epoch, and selection generation on
every list, preview, and execution request; Lumen never receives a personal
MCP token or a user's Keystone credential.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from lumen_plugin_api.contracts import PluginError

from lumen.config import get_settings

if TYPE_CHECKING:
    from lumen_plugin_api.contracts import Namespace
    from lumen_plugin_api.mcp import McpAuthorityAccess

REGISTRY_VERSION = "v1"
_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
_EMPTY_FINGERPRINT = "0" * 64


class McpLumenAuthorityError(RuntimeError):
    """The remote control plane cannot validate the selected grant.

    ``revoked`` distinguishes an authoritative rejection (bad grant, stale
    epoch/generation) from a transport-level outage, for callers that need to
    map onto ``PluginErrorCode`` without inspecting message text.
    """

    def __init__(self, message: str, *, revoked: bool = False) -> None:
        super().__init__(message)
        self.revoked = revoked


class McpInvocationError(RuntimeError):
    """The remote control plane rejected or could not complete an invocation."""


class McpToolRefused(RuntimeError):
    """The cloud tool itself refused the request; ``str()`` is Afterglow's fixed, non-secret reason."""


def _tool_refusal(response: httpx.Response) -> str | None:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    if isinstance(detail, dict) and detail.get("code") == "mcp_tool_refused":
        message = detail.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()[:500]
    return None


@dataclass(frozen=True)
class LumenSnapshot:
    user_id: str
    project_id: str
    grant_id: str
    credential_epoch: int
    selection_generation: int


@dataclass
class Principal:
    user_id: str
    project_id: str
    snapshot: LumenSnapshot
    entries: tuple[RegistryEntry, ...]
    service_fingerprint: str


@dataclass(frozen=True)
class RegistryEntry:
    name: str
    description: str
    effect: str
    schema: dict[str, Any]

    def input_schema(self) -> dict[str, Any]:
        return self.schema


@dataclass(frozen=True)
class ConsumerCloudContext:
    principal: Principal


@dataclass(frozen=True)
class ClaimResult:
    invocation_id: str = ""
    state: str = "failed"
    error: str | None = None
    result: dict[str, Any] | None = None


class _ParsedArguments(dict[str, Any]):
    def model_dump(self, mode: str = "json") -> dict[str, Any]:
        del mode
        return dict(self)


def snapshot_payload(snapshot: LumenSnapshot | None) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    return {
        "grant_id": snapshot.grant_id,
        "user_id": snapshot.user_id,
        "project_id": snapshot.project_id,
        "credential_epoch": snapshot.credential_epoch,
        "selection_generation": snapshot.selection_generation,
    }


def frozen_snapshot(value: object) -> LumenSnapshot | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {
        "grant_id",
        "user_id",
        "project_id",
        "credential_epoch",
        "selection_generation",
    }:
        raise McpLumenAuthorityError("Lumen delegated MCP snapshot is invalid")
    grant_id = value["grant_id"]
    user_id = value["user_id"]
    project_id = value["project_id"]
    credential_epoch = value["credential_epoch"]
    selection_generation = value["selection_generation"]
    if (
        not all(isinstance(item, str) and item for item in (grant_id, user_id, project_id))
        or type(credential_epoch) is not int
        or credential_epoch < 1
        or type(selection_generation) is not int
        or selection_generation < 0
    ):
        raise McpLumenAuthorityError("Lumen delegated MCP snapshot is invalid")
    return LumenSnapshot(
        grant_id=grant_id,
        user_id=user_id,
        project_id=project_id,
        credential_epoch=credential_epoch,
        selection_generation=selection_generation,
    )


def frozen_snapshots(value: object) -> list[LumenSnapshot]:
    """Parse a frozen list of grant snapshots. A legacy single-grant object is accepted as a list of one."""
    if value is None:
        return []
    if isinstance(value, dict):
        single = frozen_snapshot(value)
        return [single] if single is not None else []
    if not isinstance(value, list):
        raise McpLumenAuthorityError("Lumen delegated MCP snapshot is invalid")
    snapshots = [frozen_snapshot(item) for item in value]
    if any(snapshot is None for snapshot in snapshots):
        raise McpLumenAuthorityError("Lumen delegated MCP snapshot is invalid")
    return [snapshot for snapshot in snapshots if snapshot is not None]


def snapshot_payloads(snapshots: list[LumenSnapshot]) -> list[dict[str, Any]] | None:
    return [snapshot_payload(snapshot) for snapshot in snapshots] or None


def _bridge_base_url() -> str:
    configured = get_settings().mcp_control_plane_url.strip().rstrip("/")
    token = get_settings().lumen_mcp_service_token
    parsed = urlsplit(configured)
    if (
        not configured
        or not token
        or parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise McpLumenAuthorityError("Lumen MCP control plane is not configured")
    return f"{configured}/api/v1/mcp/lumen"


async def _bridge_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, verify=settings.verify) as client:
            response = await client.post(
                f"{_bridge_base_url()}{path}",
                json=payload,
                headers={"Authorization": f"Bearer {settings.lumen_mcp_service_token}"},
            )
    except (httpx.HTTPError, ValueError) as exc:
        raise McpLumenAuthorityError("Lumen MCP control plane is unavailable") from exc
    if response.status_code == 400 and (reason := _tool_refusal(response)) is not None:
        raise McpToolRefused(reason)
    if response.status_code in {401, 403, 404, 409, 422}:
        raise McpLumenAuthorityError("Lumen MCP authority rejected the request", revoked=True)
    if response.status_code >= 500:
        raise McpLumenAuthorityError("Lumen MCP control plane is unavailable")
    try:
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise McpLumenAuthorityError("Lumen MCP control plane returned an invalid response") from exc
    if not isinstance(data, dict):
        raise McpLumenAuthorityError("Lumen MCP control plane returned an invalid response")
    return data


def _entry(value: object) -> RegistryEntry:
    if not isinstance(value, dict) or set(value) != {"name", "description", "input_schema", "effect"}:
        raise McpLumenAuthorityError("Lumen MCP registry response is invalid")
    name = value["name"]
    description = value["description"]
    schema = value["input_schema"]
    effect = value["effect"]
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 128
        or not isinstance(description, str)
        or not isinstance(schema, dict)
        or effect not in {"read", "external_mutation"}
    ):
        raise McpLumenAuthorityError("Lumen MCP registry response is invalid")
    return RegistryEntry(name=name, description=description, effect=effect, schema=schema)


def _views(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-grant views from the bridge. A bridge that predates several grants sends only the top-level view."""
    views = response.get("snapshots")
    if isinstance(views, list):
        return [view for view in views if isinstance(view, dict)]
    if response.get("snapshot") is None:
        return []
    return [
        {
            "snapshot": response.get("snapshot"),
            "entries": response.get("entries"),
            "service_fingerprint": response.get("service_fingerprint"),
        }
    ]


async def _resolve(snapshot: LumenSnapshot) -> Principal:
    response = await _bridge_post("/snapshot", {"user_id": snapshot.user_id, "project_id": snapshot.project_id})
    for view in _views(response):
        if frozen_snapshot(view.get("snapshot")) != snapshot:
            continue
        entries_value = view.get("entries")
        fingerprint = view.get("service_fingerprint")
        if not isinstance(entries_value, list) or not isinstance(fingerprint, str) or len(fingerprint) != 64:
            raise McpLumenAuthorityError("Lumen MCP registry response is invalid")
        return Principal(
            user_id=snapshot.user_id,
            project_id=snapshot.project_id,
            snapshot=snapshot,
            entries=tuple(_entry(value) for value in entries_value),
            service_fingerprint=fingerprint,
        )
    raise McpLumenAuthorityError("Lumen delegated MCP selection changed")


async def selected_lumen_snapshots(*, user_id: str, project_id: str) -> list[LumenSnapshot]:
    """Every enabled grant the bridge can dispatch for this owner/project, in the bridge's order."""
    if not user_id or not project_id:
        return []
    response = await _bridge_post("/snapshot", {"user_id": user_id, "project_id": project_id})
    snapshots: list[LumenSnapshot] = []
    for view in _views(response):
        snapshot = frozen_snapshot(view.get("snapshot"))
        if snapshot is not None:
            snapshots.append(snapshot)
    return snapshots


async def resolve_lumen_principal(snapshot: LumenSnapshot) -> Principal:
    return await _resolve(snapshot)


def enabled_entries(principal: Principal) -> tuple[RegistryEntry, ...]:
    return principal.entries


def enabled_service_fingerprint(principal: Principal | None = None) -> str:
    """Return the authoritative remote catalog fingerprint for this binding."""
    return principal.service_fingerprint if principal is not None else _EMPTY_FINGERPRINT


def parse_entry_arguments(entry: RegistryEntry, arguments: dict[str, Any]) -> _ParsedArguments:
    if not isinstance(arguments, dict):
        raise McpInvocationError("MCP tool arguments are invalid")
    return _ParsedArguments(arguments)


async def dispatch(context: ConsumerCloudContext, entry: RegistryEntry, arguments: _ParsedArguments) -> dict[str, Any]:
    if entry.effect != "read":
        raise McpInvocationError("MCP mutation dispatch must use the durable ledger")
    try:
        return await _bridge_post(
            "/execute",
            {
                "snapshot": snapshot_payload(context.principal.snapshot),
                "name": entry.name,
                "arguments": arguments.model_dump(),
            },
        )
    except McpLumenAuthorityError as exc:
        raise McpInvocationError("Cloud control-plane call was denied or is unavailable") from exc


def output_payload(entry: RegistryEntry, result: Any) -> dict[str, Any]:
    del entry
    if not isinstance(result, dict):
        raise McpInvocationError("MCP tool result is invalid")
    return result


async def record_read_invocation(*args: Any, **kwargs: Any) -> None:
    # The bridge records the invocation atomically with its remote execution.
    del args, kwargs


async def claim_mutation(
    principal: Principal, *, entry: RegistryEntry, arguments: dict[str, Any], idempotency_key: str, **_: Any
) -> ClaimResult:
    try:
        result = await _bridge_post(
            "/execute",
            {
                "snapshot": snapshot_payload(principal.snapshot),
                "name": entry.name,
                "arguments": arguments,
                "idempotency_key": idempotency_key,
            },
        )
    except McpLumenAuthorityError as exc:
        raise McpInvocationError("Cloud control-plane call was denied or is unavailable") from exc
    # The bridge owns preview, authorization, dispatch, and completion under one
    # durable idempotency key.  Return replay so the caller never dispatches twice.
    return ClaimResult(state="replay", result=result)


async def fail_pre_dispatch(*args: Any, **kwargs: Any) -> None:
    del args, kwargs


async def authorize_mutation_dispatch(*args: Any, **kwargs: Any) -> None:
    del args, kwargs


async def complete_mutation(*args: Any, **kwargs: Any) -> None:
    del args, kwargs


async def build_mutation_preview(
    context: ConsumerCloudContext, entry: RegistryEntry, arguments: _ParsedArguments
) -> dict[str, Any]:
    try:
        return await _bridge_post(
            "/preview",
            {
                "snapshot": snapshot_payload(context.principal.snapshot),
                "name": entry.name,
                "arguments": arguments.model_dump(),
            },
        )
    except McpLumenAuthorityError as exc:
        raise McpInvocationError("Cloud mutation preview is unavailable") from exc


def _plugin_error(exc: McpLumenAuthorityError) -> PluginError:
    code = "plugin_authority_revoked" if exc.revoked else "plugin_unavailable"
    return PluginError(code, str(exc))


class _BridgeAuthority:
    """Transport-only ``McpAuthorityAccess`` view of the configured bridge.

    Every structural and business rule -- snapshot/epoch/generation equality,
    entry parsing, effect dispatch, idempotency semantics -- belongs to the
    Afterglow authority plugin that consumes this host capability. This class
    only posts to the bridge and classifies transport failures as
    ``PluginError`` so the plugin package never needs to import Lumen's
    internal exception types.
    """

    async def registry(self, namespace: Namespace) -> dict[str, Any]:
        try:
            return await _bridge_post(
                "/snapshot", {"user_id": namespace.user_id, "project_id": namespace.project_id or ""}
            )
        except McpLumenAuthorityError as exc:
            raise _plugin_error(exc) from exc

    async def read(self, snapshot: dict[str, Any], name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            return await _bridge_post("/execute", {"snapshot": snapshot, "name": name, "arguments": arguments})
        except McpLumenAuthorityError as exc:
            raise _plugin_error(exc) from exc

    async def preview(self, snapshot: dict[str, Any], name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            return await _bridge_post("/preview", {"snapshot": snapshot, "name": name, "arguments": arguments})
        except McpLumenAuthorityError as exc:
            raise _plugin_error(exc) from exc

    async def claim(
        self, snapshot: dict[str, Any], name: str, arguments: dict[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        try:
            return await _bridge_post(
                "/execute",
                {"snapshot": snapshot, "name": name, "arguments": arguments, "idempotency_key": idempotency_key},
            )
        except McpLumenAuthorityError as exc:
            raise _plugin_error(exc) from exc

    async def complete(self, invocation_id: str) -> dict[str, Any]:
        # The bridge finalizes preview/authorize/dispatch atomically under the
        # idempotency key passed to `claim`; there is no separate remote
        # completion call to make.
        del invocation_id
        return {}


def authority_access() -> McpAuthorityAccess:
    """Host factory: an ``McpAuthorityAccess`` backed by the configured Afterglow bridge."""
    return _BridgeAuthority()
