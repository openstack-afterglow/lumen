"""Controller-only client for Drover's committed durable-create contract.

Contract: Drover dc8dbe57359989f686da9db39343c3b1bf676ea4. Closing the
progress stream never cancels the durable operation. No-ID recovery cannot use
POST replay: admission is not an atomic create-or-get of the cluster itself.
This client deliberately does not download an unqualified/admin kubeconfig.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import re
import ssl
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

import httpx

_MAX_BODY = 262_144
_MAX_EVENT = 16_384
_MAX_REQUEST = 16_384
_STATUSES = frozenset({"QUEUED", "RUNNING", "WAITING_CALLBACK", "SUCCEEDED", "FAILED", "CANCELLED"})
_SELECTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_DEFAULT_INTENT = {
    "name": "", "agent_count": 1, "agent_flavor_id": None, "network_id": None,
    "key_name": None, "os_type": "ubuntu", "allowed_cidrs": None,
    "template_id": None, "master_count": 1, "stampede_enabled": True,
}


class DroverError(RuntimeError):
    """Only a local code and HTTP status escape, never upstream text or credentials."""

    def __init__(self, code: str, *, status: int | None = None):
        self.code, self.status = code, status
        super().__init__(code + (f" (HTTP {status})" if status is not None else ""))


class DroverNotSubmitted(DroverError):
    """Authentication failed before the cluster POST started; no create was sent."""


@dataclass(frozen=True)
class DroverCreateReceipt:
    cluster_id: str
    operation_id: str


class DroverOutcomeUnknown(DroverError):
    """The caller must quarantine this intent, retaining any validated receipt."""

    def __init__(self, receipt: DroverCreateReceipt | None = None, *, status: int | None = None):
        self.receipt = receipt
        super().__init__("drover_create_outcome_unknown", status=status)


@dataclass(frozen=True)
class DroverOperation:
    id: str
    project_id: str
    cluster_id: str
    kind: str
    status: str
    idempotency_key: str
    request_hash: str

    @property
    def terminal(self) -> bool:
        return self.status in {"SUCCEEDED", "FAILED", "CANCELLED"}


@dataclass(frozen=True)
class _Token:
    value: str = field(repr=False)
    expires_at: datetime


def _selector(value: object) -> str:
    if not isinstance(value, str) or not _SELECTOR.fullmatch(value):
        raise DroverError("drover_invalid_identity")
    return value


def _uuid(value: object) -> str:
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise DroverError("drover_invalid_response") from None
    return value


def _key(value: object) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise DroverError("drover_invalid_idempotency_key")
    return value


def _origin(value: str, paths: set[str]) -> str:
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment or parsed.port == 0
                or parsed.path.rstrip("/") not in paths or "\\" in value
                or any(char.isspace() or ord(char) < 32 for char in value)):
            raise ValueError
    except (ValueError, TypeError):
        raise DroverError("drover_invalid_endpoint") from None
    return value.rstrip("/")


def canonical_cluster_intent(intent: dict) -> dict:
    """Match Drover defaults; upstream authorizes any operator-selected SSH key."""
    if not isinstance(intent, dict) or set(intent) - _DEFAULT_INTENT.keys():
        raise DroverError("drover_invalid_intent")
    result = _DEFAULT_INTENT | intent
    name = result["name"]
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", name):
        raise DroverError("drover_invalid_intent")
    if (type(result["agent_count"]) is not int or not 0 <= result["agent_count"] <= 10
            or type(result["master_count"]) is not int or result["master_count"] not in {1, 3}
            or type(result["stampede_enabled"]) is not bool
            or result["os_type"] not in ("ubuntu", "fcos")):
        raise DroverError("drover_invalid_intent")
    key_name = result["key_name"]
    # Key names are opaque cloud selectors, not credentials or filesystem paths.
    # Drover enforces drover:access:admin before resolving the selected keypair.
    if key_name is not None and (
        not isinstance(key_name, str) or not 0 < len(key_name) <= 255
        or key_name != key_name.strip() or not key_name.isprintable()
    ):
        raise DroverError("drover_invalid_intent")
    for name in ("agent_flavor_id", "network_id", "template_id"):
        if result[name] is not None:
            try:
                _selector(result[name])
            except DroverError:
                raise DroverError("drover_invalid_intent") from None
    cidrs = result["allowed_cidrs"]
    if cidrs is not None:
        if (not isinstance(cidrs, list) or len(cidrs) > 20
                or any(not isinstance(cidr, str) or len(cidr) > 128 for cidr in cidrs)):
            raise DroverError("drover_invalid_intent")
        try:
            result["allowed_cidrs"] = [str(ipaddress.ip_network(cidr, strict=False)) for cidr in cidrs]
        except ValueError:
            raise DroverError("drover_invalid_intent") from None
    return result


def cluster_request_hash(intent: dict) -> str:
    """Use the exact json.dumps(sort_keys=True) form in Drover compute_request_hash."""
    return hashlib.sha256(json.dumps(canonical_cluster_intent(intent), sort_keys=True).encode("utf-8")).hexdigest()


def _reject_constant(_value: str) -> None:
    raise ValueError


def _json_object(raw: bytes | bytearray) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=unique, parse_constant=_reject_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise DroverError("drover_invalid_response") from None
    if not isinstance(value, dict):
        raise DroverError("drover_invalid_response")
    return value


def _response_headers(response: httpx.Response, content_type: str) -> None:
    if (response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != content_type
            or response.headers.get("content-encoding", "identity").lower() != "identity"):
        raise DroverError("drover_invalid_response")


async def _body(response: httpx.Response) -> bytearray:
    raw = bytearray()
    async for chunk in response.aiter_bytes():
        if len(raw) + len(chunk) > _MAX_BODY:
            raise DroverError("drover_response_too_large")
        raw.extend(chunk)
    return raw


async def _receipt(response: httpx.Response) -> DroverCreateReceipt:
    """Read bounded SSE frames; ignore only comments and standard SSE metadata."""
    pending, data, total, event_size = bytearray(), [], 0, 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > _MAX_BODY:
            raise DroverError("drover_response_too_large")
        pending.extend(chunk)
        while b"\n" in pending:
            line, _, rest = pending.partition(b"\n")
            pending = bytearray(rest)
            line = line.removesuffix(b"\r")
            event_size += len(line) + 1
            if event_size > _MAX_EVENT:
                raise DroverError("drover_response_too_large")
            if not line:
                if data:
                    value = _json_object(b"\n".join(data))
                    return DroverCreateReceipt(_uuid(value.get("cluster_id")), _uuid(value.get("operation_id")))
                event_size = 0
            elif line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line.startswith((b":", b"event:", b"id:", b"retry:")):
                raise DroverError("drover_invalid_response")
        if len(pending) + event_size > _MAX_EVENT:
            raise DroverError("drover_response_too_large")
    # An unterminated event is not a durable receipt.
    raise DroverError("drover_missing_receipt")


class DroverClient:
    """One controller identity, explicit TLS roots, bounded requests, no retries.

    Persist the canonical intent and key before create_cluster. Persist its
    receipt before observing. Callers own fencing, scheduling and qualification.
    Transport injection is for deterministic tests, not a TLS bypass setting.
    """

    def __init__(self, endpoint: str, *, auth_url: str, password: str, project_id: str,
                 ca_file: str, username: str | None = None, user_id: str | None = None,
                 user_domain_name: str = "Default", timeout: float = 10, create_timeout: float = 120,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.endpoint = _origin(endpoint, {"", "/v1"})
        if not self.endpoint.endswith("/v1"):
            self.endpoint += "/v1"
        self.auth_url = _origin(auth_url, {"/v3"}) + "/auth/tokens"
        self.project_id = _selector(project_id)
        if ((username is None) == (user_id is None) or not isinstance(password, str)
                or not 0 < len(password) <= 16_384 or not ca_file
                or type(timeout) not in {int, float} or not math.isfinite(timeout) or not 0 < timeout <= 300
                or type(create_timeout) not in {int, float} or not math.isfinite(create_timeout)
                or not 0 < create_timeout <= 600):
            raise DroverError("drover_invalid_credentials")
        self._user = {"id": _selector(user_id)} if user_id is not None else {
            "name": _selector(username), "domain": {"name": _selector(user_domain_name)},
        }
        self._password, self.timeout = password, timeout
        self.create_timeout = create_timeout
        try:
            context = ssl.create_default_context(cafile=ca_file)
        except (OSError, TypeError, ValueError, ssl.SSLError):
            raise DroverError("drover_invalid_tls_material") from None
        self._http = httpx.AsyncClient(
            verify=context, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(timeout, connect=min(timeout, 5), pool=min(timeout, 5)),
            transport=transport or httpx.AsyncHTTPTransport(
                verify=context, trust_env=False, retries=0,
                limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            ),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )
        self._token: _Token | None = None
        self._auth_lock = asyncio.Lock()

    async def __aenter__(self) -> DroverClient:
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        self._token = None
        self._password = ""
        try:
            await self._http.aclose()
        except httpx.HTTPError:
            raise DroverError("drover_transport_unavailable") from None

    async def ensure_authenticated(self) -> None:
        """Warm the controller identity before claiming an external create, without exposing its token."""
        await self._authenticate()

    async def _authenticate(self) -> str:
        async with self._auth_lock:
            if self._token and self._token.expires_at > datetime.now(UTC) + timedelta(seconds=60):
                return self._token.value
            self._token = None
            request = {"auth": {"identity": {"methods": ["password"], "password": {
                "user": self._user | {"password": self._password},
            }}, "scope": {"project": {"id": self.project_id}}}}
            try:
                async with asyncio.timeout(self.timeout):
                    async with self._http.stream("POST", self.auth_url, json=request,
                                                 headers={"Accept": "application/json", "Accept-Encoding": "identity"}) as response:
                        if response.status_code != 201:
                            raise DroverError("drover_authentication_rejected", status=response.status_code)
                        _response_headers(response, "application/json")
                        value = response.headers.get("X-Subject-Token", "")
                        data = _json_object(await _body(response))
                token = data["token"]
                expiry = datetime.fromisoformat(token["expires_at"].replace("Z", "+00:00"))
                user = token["user"]
                _selector(user["id"])
                if (not value or len(value) > 16_384 or any(ord(char) < 33 or ord(char) > 126 for char in value)
                        or expiry.tzinfo is None or expiry <= datetime.now(UTC) + timedelta(seconds=60)
                        or token["project"]["id"] != self.project_id or token.get("system") is not None
                        or token.get("domain") is not None or token.get("methods") != ["password"]
                        or ("id" in self._user and user["id"] != self._user["id"])
                        or ("name" in self._user and (user["name"] != self._user["name"]
                            or user["domain"]["name"] != self._user["domain"]["name"]))):
                    raise ValueError
            except (httpx.HTTPError, TimeoutError):
                raise DroverError("drover_authentication_unavailable") from None
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                raise DroverError("drover_invalid_authentication_response") from None
            self._token = _Token(value, expiry)
            return value

    async def create_cluster(self, intent: dict, *, idempotency_key: str) -> DroverCreateReceipt:
        """Submit exactly once and detach on the first complete receipt, not completion."""
        key = _key(idempotency_key)
        encoded = json.dumps(canonical_cluster_intent(intent), sort_keys=True, allow_nan=False).encode("utf-8")
        if len(encoded) > _MAX_REQUEST:
            raise DroverError("drover_invalid_intent")
        try:
            token = await self._authenticate()
        except DroverError as exc:
            raise DroverNotSubmitted(exc.code, status=exc.status) from None
        receipt, status = None, None
        try:
            async with asyncio.timeout(self.create_timeout):
                async with self._http.stream("POST", self.endpoint + "/clusters/async", content=encoded, headers={
                    "X-Auth-Token": token, "Idempotency-Key": key, "Accept": "text/event-stream",
                    "Accept-Encoding": "identity", "Content-Type": "application/json",
                }, timeout=httpx.Timeout(self.create_timeout, connect=min(self.timeout, 5),
                                         pool=min(self.timeout, 5))) as response:
                    status = response.status_code
                    if status != 200:
                        if status == 401:
                            self._token = None
                        raise DroverError("drover_create_rejected", status=status)
                    _response_headers(response, "text/event-stream")
                    receipt = await _receipt(response)
        except (DroverError, httpx.HTTPError, TimeoutError):
            # Even rejection can coincide with another request's admission of this
            # key. Neither error bodies nor network exceptions prove absence.
            raise DroverOutcomeUnknown(receipt, status=status) from None
        return receipt

    async def observe_operation(self, operation_id: str, *, idempotency_key: str,
                                cluster_id: str | None = None, request_hash: str | None = None) -> DroverOperation:
        operation_id, key = _uuid(operation_id), _key(idempotency_key)
        if cluster_id is not None:
            _uuid(cluster_id)
        if request_hash is not None and (not isinstance(request_hash, str) or not _HASH.fullmatch(request_hash)):
            raise DroverError("drover_invalid_request_hash")
        token = await self._authenticate()
        try:
            async with asyncio.timeout(self.timeout):
                async with self._http.stream("GET", self.endpoint + "/operations/" + operation_id, headers={
                    "X-Auth-Token": token, "Accept": "application/json", "Accept-Encoding": "identity",
                }) as response:
                    if response.status_code != 200:
                        if response.status_code == 401:
                            self._token = None
                        raise DroverError("drover_operation_unavailable", status=response.status_code)
                    _response_headers(response, "application/json")
                    data = _json_object(await _body(response))
            operation = DroverOperation(
                _uuid(data.get("id")), _selector(data.get("project_id")), _uuid(data.get("cluster_id")),
                data.get("kind"), data.get("status"), data.get("idempotency_key"), data.get("request_hash"),
            )
            if (operation.id != operation_id or operation.project_id != self.project_id
                    or operation.idempotency_key != key or operation.kind != "create"
                    or not isinstance(operation.status, str) or operation.status not in _STATUSES
                    or not isinstance(operation.request_hash, str) or not _HASH.fullmatch(operation.request_hash)
                    or (cluster_id is not None and operation.cluster_id != cluster_id)
                    or (request_hash is not None and operation.request_hash != request_hash)):
                raise DroverError("drover_operation_identity_mismatch")
            return operation
        except (httpx.HTTPError, TimeoutError):
            raise DroverError("drover_transport_unavailable") from None

    async def recover_create(self, *, operation_id: str | None, idempotency_key: str,
                             cluster_id: str | None = None, request_hash: str | None = None) -> DroverOperation:
        """Only a known operation ID is recoverable through the committed API."""
        _key(idempotency_key)
        if operation_id is None:
            raise DroverOutcomeUnknown()
        return await self.observe_operation(operation_id, idempotency_key=idempotency_key,
                                            cluster_id=cluster_id, request_hash=request_hash)
