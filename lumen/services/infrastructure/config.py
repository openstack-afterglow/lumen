"""Operator deployment values for autoscaling pools, cloud profiles and quotas.

Every enabled pool must carry finite positive maxima and a complete typed backend
profile; missing prerequisites fail startup/preflight with a stable reason instead of
disappearing through permissive parsing. Secrets are file/env references only.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import posixpath
import re
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

Role = Literal["api", "worker", "sandbox"]
WorkloadClass = Literal["online_text", "online_media", "batch"]
Backend = Literal["nova", "zun", "kubernetes"]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SecretRef(_Frozen):
    """Reference to operator secret material; never the material itself."""

    env: str | None = Field(default=None, min_length=1, max_length=190)
    file: str | None = Field(default=None, min_length=1, max_length=1024)

    @model_validator(mode="after")
    def exactly_one(self) -> SecretRef:
        if (self.env is None) == (self.file is None):
            raise ValueError("secret reference needs exactly one of env or file")
        return self



class ControllerSecretRef(_Frozen):
    """Dedicated Drover password file, never an environment or guest reference."""

    file: str = Field(pattern=r"^/etc/lumen/controller/drover/[A-Za-z0-9_./-]+$", max_length=1024)

    @model_validator(mode="after")
    def protected_path(self) -> ControllerSecretRef:
        if any(part in {"", ".", ".."} for part in self.file.removeprefix(
                "/etc/lumen/controller/drover/").split("/")):
            raise ValueError("Drover password requires a canonical controller-only file")
        return self


class DroverSandboxCredentialSource(_Frozen):
    """Renewable least-privilege credentials for one explicitly selected existing cluster."""

    endpoint: str = Field(max_length=2048)
    auth_url: str = Field(max_length=2048)
    user_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,189}$")
    project_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,189}$")
    password: ControllerSecretRef
    ca_file: str = Field(pattern=r"^/etc/lumen/controller/drover/[A-Za-z0-9_./-]+$", max_length=1024)
    cluster_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    namespace_uid: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
    service_account: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
    request_timeout_seconds: int = Field(default=30, ge=1, le=300)
    refresh_margin_seconds: int = Field(default=60, ge=30, le=120)

    @model_validator(mode="after")
    def scoped_identity(self) -> DroverSandboxCredentialSource:
        for value, paths in ((self.endpoint, {"", "/", "/v1", "/v1/"}),
                             (self.auth_url, {"/v3", "/v3/"})):
            url = urlsplit(value)
            if (url.scheme != "https" or not url.hostname or url.username or url.password
                    or url.path not in paths or url.query or url.fragment or "\\" in value
                    or any(char.isspace() or ord(char) < 32 for char in value)
                    or (url.port is not None and not 1 <= url.port <= 65535)):
                raise ValueError("Drover endpoints require explicit clean HTTPS URLs")
        if any(part in {"", ".", ".."} for part in self.ca_file.removeprefix(
                "/etc/lumen/controller/drover/").split("/")):
            raise ValueError("Drover CA requires a canonical controller-only file")
        if self.password.file == self.ca_file:
            raise ValueError("Drover password and CA must use separate files")
        return self


class DroverClusterIntent(_Frozen):
    """Explicit upstream cluster settings; Drover authorizes optional SSH access."""

    pool_name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    generation: int = Field(ge=1, le=2147483647)
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
    network_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,189}$")
    template_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,189}$")
    agent_flavor_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,189}$")
    # Drover requires access:admin for a non-null key_name; Lumen never grants it.
    key_name: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,254}$")
    agent_count: int = Field(ge=0, le=10)
    master_count: Literal[1, 3]
    os_type: Literal["ubuntu", "fcos"]
    allowed_cidrs: tuple[str, ...] = Field(min_length=1, max_length=20)
    stampede_enabled: bool

    @field_validator("master_count", mode="before")
    @classmethod
    def strict_master_count(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("Drover master_count must be an integer")
        return value

    @model_validator(mode="after")
    def explicit_network(self) -> DroverClusterIntent:
        _cidrs(self.allowed_cidrs)
        if len(set(self.allowed_cidrs)) != len(self.allowed_cidrs):
            raise ValueError("Drover allowed_cidrs must be unique")
        return self


class DroverConfig(_Frozen):
    """Controller-only project-scoped service identity and desired clusters."""

    endpoint: str = Field(max_length=2048)
    auth_url: str = Field(max_length=2048)
    user_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,189}$")
    project_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,189}$")
    password: ControllerSecretRef
    ca_file: str = Field(pattern=r"^/etc/lumen/controller/drover/[A-Za-z0-9_./-]+$", max_length=1024)
    request_timeout_seconds: int = Field(default=30, ge=1, le=300)
    clusters: tuple[DroverClusterIntent, ...] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def scoped_identity(self) -> DroverConfig:
        for value, paths in ((self.endpoint, {"", "/", "/v1", "/v1/"}),
                             (self.auth_url, {"/v3", "/v3/"})):
            url = urlsplit(value)
            if (url.scheme != "https" or not url.hostname or url.username or url.password
                    or url.path not in paths or url.query or url.fragment or "\\" in value
                    or any(char.isspace() or ord(char) < 32 for char in value)
                    or (url.port is not None and not 1 <= url.port <= 65535)):
                raise ValueError("Drover endpoints require explicit clean HTTPS URLs")
        if any(part in {"", ".", ".."} for part in self.ca_file.removeprefix(
                "/etc/lumen/controller/drover/").split("/")):
            raise ValueError("Drover CA requires a canonical controller-only file")
        if self.password.file == self.ca_file:
            raise ValueError("Drover password and CA must use separate files")
        if len({intent.pool_name for intent in self.clusters}) != len(self.clusters):
            raise ValueError("Drover requires one desired generation per pool")
        if len({intent.name for intent in self.clusters}) != len(self.clusters):
            raise ValueError("Drover cluster names must be unique")
        return self


class RenewalPolicy(_Frozen):
    """Trusted leaf rotation; resource lifetime is a separate drain trigger."""

    enabled: bool = True
    leaf_ttl_seconds: Literal[3600] = 3600
    renew_interval_seconds: int = Field(default=1200, ge=60, le=3000)
    overlap_seconds: int = Field(default=120, ge=1, le=600)

    @model_validator(mode="after")
    def bounded_rotation(self) -> RenewalPolicy:
        if self.overlap_seconds >= self.renew_interval_seconds:
            raise ValueError("identity overlap must be shorter than the renewal interval")
        if self.renew_interval_seconds + self.overlap_seconds >= self.leaf_ttl_seconds:
            raise ValueError("renewal and overlap must complete before leaf expiry")
        return self


class GuestProfile(_Frozen):
    """Controller-only config file and role-scoped references served over mTLS.

    Delivery must verify the root-owned 0600 file, hash and both allowlists;
    config bytes are never embedded in cloud-init or public inventory.
    """

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    role: Literal["api", "worker"]
    config_file: str = Field(pattern=r"^/", max_length=1024)
    config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    config_keys: tuple[str, ...] = Field(min_length=1)
    secret_env_names: tuple[str, ...] = ()
    secrets: dict[str, SecretRef] = Field(default_factory=dict)
    image: str = Field(pattern=r"^[^\s@]+@sha256:[0-9a-f]{64}$", max_length=255)
    plugin_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    schema_version: int = Field(ge=1, le=2147483647)
    protocol_version: Literal[1, 2]

    @model_validator(mode="after")
    def scoped_delivery(self) -> GuestProfile:
        if len(set(self.config_keys)) != len(self.config_keys):
            raise ValueError("guest config_keys must be unique")
        if len(set(self.secret_env_names)) != len(self.secret_env_names):
            raise ValueError("guest secret_env_names must be unique")
        if set(self.secrets) != set(self.secret_env_names):
            raise ValueError("guest secrets must exactly match secret_env_names")
        if not {"DATABASE_URL", "REDIS_URL", "LUMEN_ENCRYPTION_KEY"}.issubset(self.secrets):
            raise ValueError("trusted guest profile requires database, Redis and encryption secret references")
        forbidden = {"RUNTIME_CONFIG", "OS_APPLICATION_CREDENTIAL_ID",
                     "OS_APPLICATION_CREDENTIAL_SECRET", "OS_AUTH_URL"}
        for name in self.secret_env_names:
            if not name.isascii() or not name.replace("_", "").isalnum() or not name.isupper():
                raise ValueError("guest secret env names must be uppercase ASCII identifiers")
            if name[0].isdigit() or name in forbidden:
                raise ValueError("guest secret allowlist cannot expose controller credentials")
        if any(key.lower() == "runtime_config" for key in self.config_keys):
            raise ValueError("guest config allowlist cannot expose controller runtime_config")
        return self

    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


class TlsMaterial(_Frozen):
    """Controller listener certificate plus the internal CA that signs bootstrap CSRs."""

    ca_file: str = Field(min_length=1, max_length=1024)
    ca_key_file: str = Field(min_length=1, max_length=1024)
    cert_file: str = Field(min_length=1, max_length=1024)
    key_file: str = Field(min_length=1, max_length=1024)
    # Optional dedicated client identity for controller-to-guest readiness probes.
    # The HTTPS listener's server key must never be reused as a client credential.
    operator_client_cert_file: str | None = Field(default=None, min_length=1, max_length=1024)
    operator_client_key_file: str | None = Field(default=None, min_length=1, max_length=1024)
    worker_client_cert_file: str | None = Field(default=None, min_length=1, max_length=1024)
    worker_client_key_file: str | None = Field(default=None, min_length=1, max_length=1024)

    @model_validator(mode="after")
    def client_pair(self) -> TlsMaterial:
        if (self.operator_client_cert_file is None) != (self.operator_client_key_file is None):
            raise ValueError("operator probe client certificate and key must be configured together")
        if (self.operator_client_cert_file == self.cert_file
                or self.operator_client_key_file == self.key_file):
            raise ValueError("operator probe client material must differ from listener material")
        if (self.worker_client_cert_file is None) != (self.worker_client_key_file is None):
            raise ValueError("fixed worker client certificate and key must be configured together")
        if self.worker_client_cert_file is not None:
            reserved = {self.cert_file, self.key_file, self.ca_file, self.ca_key_file,
                        self.operator_client_cert_file, self.operator_client_key_file}
            if (self.worker_client_cert_file in reserved or self.worker_client_key_file in reserved
                    or self.worker_client_cert_file == self.worker_client_key_file):
                raise ValueError("fixed worker identity must be separate from listener, CA and operator probe material")
        return self


class CloudProfile(_Frozen):
    """One least-privilege application credential bound to a single OpenStack project."""

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    auth_url: str = Field(min_length=1, max_length=2048)
    project_id: str = Field(min_length=1, max_length=64)
    region_name: str = Field(min_length=1, max_length=190)
    interface: Literal["public", "internal", "admin"] = "internal"
    ca_file: str | None = Field(default=None, max_length=1024)
    application_credential_id: str = Field(min_length=1, max_length=190)
    application_credential_secret: SecretRef
    purpose: Literal["trusted", "sandbox"]

def _cidrs(values: tuple[str, ...], *, hosts: bool = False) -> None:
    for value in values:
        network = ipaddress.ip_network(value, strict=True)
        if hosts and network.prefixlen != network.max_prefixlen:
            raise ValueError("controller and DNS CIDRs must identify exact host addresses")


class KubernetesClusterProfile(_Frozen):
    """Explicit API endpoint and pinned operator qualification; no ambient kubeconfig."""

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    server: str = Field(max_length=2048)
    ca_file: str = Field(pattern=r"^/", max_length=1024)
    bearer_token: SecretRef | None = None
    drover: DroverSandboxCredentialSource | None = None
    namespace: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
    runtime_class_name: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
    runtime_class_handler: str = Field(pattern=r"^(?:runsc|kata(?:-[a-z0-9]+)*)$", max_length=63)
    cluster_cidrs: tuple[str, ...] = Field(min_length=1)
    qualification_file: str = Field(pattern=r"^/", max_length=1024)
    qualification_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def explicit_endpoint(self) -> KubernetesClusterProfile:
        if (self.bearer_token is None) == (self.drover is None):
            raise ValueError("Kubernetes cluster requires exactly one credential source")
        url = urlsplit(self.server)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.path not in {"", "/"} or url.query or url.fragment
                or any(char.isspace() for char in self.server)):
            raise ValueError("Kubernetes server must be an explicit clean HTTPS origin")
        _ = url.port
        _cidrs(self.cluster_cidrs)
        return self


class KubernetesProfile(_Frozen):
    backend: Literal["kubernetes"] = "kubernetes"
    cluster_profile_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    tool_manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    tool_manifest_file: str = Field(pattern=r"^/", max_length=1024)
    tool_manifest_path: str = Field(default="/opt/lumen-tools/manifest.json", pattern=r"^/", max_length=1024)
    controller_ingress_cidrs: tuple[str, ...] = Field(min_length=1, max_length=32)
    bootstrap_egress_cidrs: tuple[str, ...] = Field(min_length=1, max_length=32)
    dns_server_cidrs: tuple[str, ...] = Field(default=(), max_length=8)
    egress_deny_cidrs: tuple[str, ...] = Field(default=(), max_length=64)
    egress: Literal["none", "public"] = "none"

    @model_validator(mode="after")
    def bounded_network(self) -> KubernetesProfile:
        for values in (self.controller_ingress_cidrs, self.bootstrap_egress_cidrs, self.dns_server_cidrs):
            _cidrs(values, hosts=True)
        _cidrs(self.egress_deny_cidrs)
        if self.egress == "public" and not self.dns_server_cidrs:
            raise ValueError("public Kubernetes egress requires explicit DNS servers")
        if self.egress == "public" and len(self.dns_server_cidrs) > 3:
            raise ValueError("public Kubernetes egress supports at most three DNS servers")
        if self.egress == "none" and self.dns_server_cidrs:
            raise ValueError("offline Kubernetes profile cannot enable DNS egress")
        if any(part in {".", ".."} for part in self.tool_manifest_path.split("/")[1:]):
            raise ValueError("tool manifest image path must be canonical")
        return self



class NovaProfile(_Frozen):
    backend: Literal["nova"] = "nova"
    flavor_id: str = Field(min_length=1, max_length=190)
    guest_image_id: str = Field(min_length=1, max_length=190)
    guest_image_hash: str = Field(pattern=r"^(sha256:)?[0-9a-f]{64}$")
    registry_proxy: str | None = Field(default=None, max_length=2048)


class ZunProfile(_Frozen):
    backend: Literal["zun"] = "zun"
    cpu: float = Field(gt=0, le=64)
    memory_mib: int = Field(ge=256, le=262144)
    pids_limit: int = Field(ge=16, le=65536)
    registry_id: str | None = Field(default=None, max_length=190)
    image_driver: Literal["docker", "glance"] = "docker"


class SandboxPolicy(_Frozen):
    workspace_bytes: int = Field(ge=1024 * 1024, le=64 * 1024 * 1024 * 1024)
    memory_bytes: int = Field(ge=64 * 1024 * 1024)
    cpu_millis: int = Field(ge=100)
    pids_limit: int = Field(ge=16)
    required_capabilities: tuple[str, ...] = (
        "user_namespace",
        "pid_namespace",
        "mount_namespace",
        "network_namespace",
        "cgroup_v2",
        "no_new_privs",
    )

    @model_validator(mode="after")
    def bounded_workspace(self) -> SandboxPolicy:
        if self.workspace_bytes > self.memory_bytes // 4:
            raise ValueError("workspace_bytes must not exceed memory_bytes/4")
        return self


class IngressConfig(_Frozen):
    """Operator-created Octavia pool membership; never per-request load balancers."""

    ingress_pool_id: str = Field(min_length=1, max_length=190)
    ingress_vip: str = Field(min_length=1, max_length=190)
    ingress_subnet_id: str = Field(min_length=1, max_length=190)
    ingress_member_port: int = Field(ge=1, le=65535)
    # Guest-only mTLS probe; never the public Octavia member port.
    api_readiness_port: int = Field(default=8013, ge=1, le=65535)
    api_target_active_requests: int = Field(ge=1, le=100000)
    api_target_ttft_ms: int = Field(ge=1, le=3600000)
    @model_validator(mode="after")
    def distinct_readiness_port(self) -> IngressConfig:
        if self.api_readiness_port == self.ingress_member_port:
            raise ValueError("api_readiness_port must differ from public ingress_member_port")
        return self


class PoolConfig(_Frozen):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    role: Role
    backend: Backend
    enabled: bool = False
    cloud_profile_id: str | None = Field(default=None, min_length=1, max_length=64)
    image: str = Field(min_length=1, max_length=255)
    architecture: Literal["x86_64", "aarch64"]
    network_id: str | None = Field(default=None, min_length=1, max_length=190)
    security_group_ids: tuple[str, ...] | None = Field(default=None, min_length=1)
    min_replicas: int = Field(ge=0, le=10000)
    max_replicas: int = Field(ge=0, le=10000)
    max_surge: int = Field(default=1, ge=0, le=100)
    workload_class: WorkloadClass | None = None
    guest_profile_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    slots_per_worker: int = Field(default=4, ge=1, le=64)
    target_wait_seconds: int = Field(default=10, ge=1, le=86400)
    cold_service_time_ms: int | None = Field(default=None, ge=1, le=86400000)
    boot_timeout_seconds: int = Field(default=600, ge=30, le=3600)
    idle_seconds: int = Field(default=300, ge=1, le=86400)
    drain_seconds: int = Field(default=300, ge=1, le=86400)
    # Lifetime initiates replacement/drain; it must not terminate live work.
    max_lifetime_seconds: int = Field(default=86400, ge=60, le=2592000)
    db_connection_budget: int | None = Field(default=None, ge=1, le=1000000)
    pg_connection_budget: int | None = Field(default=None, ge=0, le=1000000)
    db_connections_per_process: int = Field(default=30, ge=1, le=10000)
    pg_connections_per_process: int = Field(default=0, ge=0, le=10000)
    profile: Annotated[NovaProfile | ZunProfile | KubernetesProfile, Field(discriminator="backend")]
    sandbox: SandboxPolicy | None = None
    ingress: IngressConfig | None = None

    @model_validator(mode="before")
    @classmethod
    def worker_policy(cls, values: Any, info: ValidationInfo) -> Any:
        if not isinstance(values, dict):
            return values
        values = dict(values)
        # A before-validator returns Python containers, losing JSON's tuple allowance.
        # Normalize only the JSON array; strict validation still checks every ID.
        if info.mode == "json" and isinstance(values.get("security_group_ids"), list):
            values["security_group_ids"] = tuple(values["security_group_ids"])
        if info.mode == "json" and isinstance(values.get("profile"), dict) and values["profile"].get("backend") == "kubernetes":
            values["profile"] = dict(values["profile"])
            for key in ("controller_ingress_cidrs", "bootstrap_egress_cidrs", "dns_server_cidrs", "egress_deny_cidrs"):
                if isinstance(values["profile"].get(key), list):
                    values["profile"][key] = tuple(values["profile"][key])
        if values.get("role") == "sandbox":
            values.setdefault("max_lifetime_seconds", 1800)
        if values.get("role") == "worker":
            values.setdefault("workload_class", "online_text")
            values.setdefault("cold_service_time_ms", {
                "online_text": 30000, "online_media": 120000, "batch": 60000,
            }.get(values.get("workload_class"), 30000))
        elif any(values.get(key) is not None for key in (
            "workload_class", "cold_service_time_ms",
        )):
            raise ValueError("only worker pools accept worker workload policy")
        return values

    @model_validator(mode="after")
    def enabled_pool_is_complete(self) -> PoolConfig:
        if self.profile.backend != self.backend:
            raise ValueError("pool backend must match its profile backend")
        if self.backend == "kubernetes":
            if self.role != "sandbox" or self.min_replicas != 0:
                raise ValueError("Kubernetes supports only on-demand sandbox pools with min_replicas=0")
            if any(value is not None for value in (self.cloud_profile_id, self.network_id, self.security_group_ids)):
                raise ValueError("Kubernetes pools forbid OpenStack-only fields")
            if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", self.image):
                raise ValueError("Kubernetes image must be immutable @sha256")
            if self.max_replicas < 1:
                raise ValueError("Kubernetes pool requires a finite positive max_replicas")
            if self.sandbox and (self.sandbox.cpu_millis > 64000
                    or self.sandbox.memory_bytes > 256 * 1024**3 or self.sandbox.pids_limit > 65536):
                raise ValueError("Kubernetes sandbox resource limits exceed supported finite bounds")
        elif any(value is None for value in (self.cloud_profile_id, self.network_id, self.security_group_ids)):
            raise ValueError("Nova/Zun pools require cloud_profile_id, network_id and security_group_ids")
        if self.backend == "zun":
            if self.role != "sandbox":
                raise ValueError("Zun supports only sandbox pools; trusted API/worker require Nova")
            raise ValueError("Zun sandbox isolation policy is not enforced by the provider; use Nova until Zun isolation is implemented")
        if self.role == "sandbox" and self.sandbox is None:
            raise ValueError("sandbox pools require an explicit sandbox policy")
        if self.role != "sandbox" and self.sandbox is not None:
            raise ValueError("only sandbox pools accept a sandbox policy")
        if self.role != "api" and self.ingress is not None:
            raise ValueError("only api pools accept ingress configuration")
        if self.role == "worker" and (self.workload_class is None or self.cold_service_time_ms is None):
            raise ValueError("worker pools require workload_class and cold_service_time_ms")
        if self.enabled:
            if self.max_replicas < 1 or self.max_replicas < self.min_replicas:
                raise ValueError("enabled pools require finite positive max_replicas >= min_replicas")
            if self.role in {"api", "worker"} and self.db_connection_budget is None:
                raise ValueError("enabled trusted pools require db_connection_budget")
            if self.role == "api" and self.ingress is None:
                raise ValueError("enabled api pools require operator ingress configuration")
            if self.role in {"api", "worker"} and self.guest_profile_id is None:
                raise ValueError("enabled trusted pools require guest_profile_id")
            if self.role == "api" and self.min_replicas == 0:
                raise ValueError("enabled api pools require min_replicas >= 1")
            if self.role == "worker" and self.workload_class != "batch" and self.min_replicas == 0:
                raise ValueError("online worker pools require min_replicas >= 1")
            if self.role in {"api", "worker"}:
                if self.pg_connection_budget is None:
                    raise ValueError("enabled trusted pools require pg_connection_budget")
                serving = self.min_replicas + self.max_surge
                if self.db_connection_budget < serving * self.db_connections_per_process:
                    raise ValueError("pool DB budget cannot cover minimum replicas and replacement surge")
                if self.pg_connection_budget < serving * self.pg_connections_per_process:
                    raise ValueError("pool PG budget cannot cover minimum replicas and replacement surge")
        if self.role == "sandbox" and self.guest_profile_id is not None:
            raise ValueError("sandbox pools cannot receive trusted guest profiles")
        if self.max_replicas < self.min_replicas:
            raise ValueError("max_replicas must be >= min_replicas")
        if self.role in {"api", "worker"} and self.max_lifetime_seconds <= (
            self.boot_timeout_seconds + self.drain_seconds
        ):
            raise ValueError("trusted lifetime must leave time for boot and replacement drain")
        return self

    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


class ProjectQuotaDefaults(_Frozen):
    max_active_children: int = Field(default=0, ge=0)
    max_active_sandboxes: int = Field(default=0, ge=0)
    max_sandbox_seconds: int = Field(default=0, ge=0)
    max_credit_reservation: str = Field(default="0", pattern=r"^\d+(\.\d{1,8})?$")

class FixedWorkerIdentity(_Frozen):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    certificate_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")



class RuntimeConfig(_Frozen):
    enabled: bool = False
    deployment_id: str = Field(default="lumen", pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    controller_url: str = Field(default="", max_length=2048)
    listen_host: str = "127.0.0.1"
    listen_port: int = Field(default=8013, ge=1, le=65535)
    tls: TlsMaterial | None = None
    reconcile_interval_seconds: int = Field(default=5, ge=1, le=300)
    pool_lease_seconds: int = Field(default=30, ge=5, le=300)
    dispatch_key: SecretRef | None = None
    # Operator-approved CIDRs the internal transport may reach; resource addresses outside
    # them are refused even when the controller observed them.
    managed_networks: tuple[str, ...] = ()
    max_parallel_cloud_operations: int = Field(default=4, ge=1, le=32)
    cloud_profiles: tuple[CloudProfile, ...] = ()
    kubernetes_clusters: tuple[KubernetesClusterProfile, ...] = ()
    drover: DroverConfig | None = None
    # Startup/routing marker only. Managed pools remain journal-disabled until
    # the controller verifies and activates a qualified generation.
    drover_managed_pools: tuple[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")], ...] = Field(
        default=(), max_length=64)
    pools: tuple[PoolConfig, ...] = ()
    project_quota_defaults: ProjectQuotaDefaults = Field(default_factory=ProjectQuotaDefaults)
    renewal: RenewalPolicy = Field(default_factory=RenewalPolicy)
    guest_profiles: tuple[GuestProfile, ...] = ()
    fixed_workers: tuple[FixedWorkerIdentity, ...] = ()
    workload_pools: dict[WorkloadClass, str] = Field(default_factory=dict)
    db_connection_budget: int | None = Field(default=None, ge=1, le=1000000)
    pg_connection_budget: int | None = Field(default=None, ge=1, le=1000000)
    fixed_db_connection_reserve: int = Field(default=0, ge=0, le=1000000)
    controller_db_connection_reserve: int = Field(default=0, ge=0, le=1000000)
    fixed_pg_connection_reserve: int = Field(default=0, ge=0, le=1000000)
    controller_pg_connection_reserve: int = Field(default=0, ge=0, le=1000000)

    @model_validator(mode="after")
    def coherent(self) -> RuntimeConfig:
        profiles = {profile.id: profile for profile in self.cloud_profiles}
        if len(profiles) != len(self.cloud_profiles):
            raise ValueError("duplicate cloud profile id")
        clusters = {profile.id: profile for profile in self.kubernetes_clusters}
        if len(clusters) != len(self.kubernetes_clusters):
            raise ValueError("duplicate Kubernetes cluster profile id")
        if len({worker.id for worker in self.fixed_workers}) != len(self.fixed_workers):
            raise ValueError("duplicate fixed worker identity id")
        if len({worker.certificate_fingerprint for worker in self.fixed_workers}) != len(self.fixed_workers):
            raise ValueError("duplicate fixed worker certificate fingerprint")
        names = [pool.name for pool in self.pools]
        if len(set(names)) != len(names):
            raise ValueError("duplicate pool name")
        guests = {profile.id: profile for profile in self.guest_profiles}
        if len(guests) != len(self.guest_profiles):
            raise ValueError("duplicate guest profile id")
        managed = set(self.drover_managed_pools)
        if len(managed) != len(self.drover_managed_pools):
            raise ValueError("Drover managed pool markers must be unique")
        if self.drover is not None:
            intended = {intent.pool_name for intent in self.drover.clusters}
            if managed and managed != intended:
                raise ValueError("Drover managed pool markers must exactly match controller intents")
            managed |= intended
        for name in managed:
            pool = next((pool for pool in self.pools if pool.name == name), None)
            if pool is None or pool.role != "sandbox" or pool.backend != "kubernetes":
                raise ValueError("Drover managed pools require a Kubernetes sandbox pool")
        if self.drover is not None:
            references = [profile.application_credential_secret.file for profile in self.cloud_profiles]
            references.extend(secret.file for guest in self.guest_profiles for secret in guest.secrets.values())
            references.extend(guest.config_file for guest in self.guest_profiles)
            references.extend(profile.bearer_token.file for profile in self.kubernetes_clusters
                              if profile.bearer_token is not None)
            references.extend(path for profile in self.kubernetes_clusters
                              for path in (profile.ca_file, profile.qualification_file))
            references.extend(pool.profile.tool_manifest_file for pool in self.pools
                              if isinstance(pool.profile, KubernetesProfile))
            if self.tls is not None:
                references.extend(self.tls.model_dump().values())
            if self.dispatch_key is not None:
                references.append(self.dispatch_key.file)
            if any(path is not None and (
                    posixpath.normpath(path) == "/etc/lumen/controller/drover"
                    or posixpath.normpath(path).startswith("/etc/lumen/controller/drover/"))
                   for path in references):
                raise ValueError("Drover material cannot alias other runtime or guest material")
        for pool in self.pools:
            if pool.guest_profile_id is not None:
                guest = guests.get(pool.guest_profile_id)
                if guest is None or guest.role != pool.role or guest.image != pool.image:
                    raise ValueError(f"pool {pool.name} requires a matching role/image guest profile")
        for workload, name in self.workload_pools.items():
            pool = next((pool for pool in self.pools if pool.name == name), None)
            if pool is None or pool.role != "worker" or pool.workload_class != workload:
                raise ValueError("workload_pools must map each class to its matching worker pool")
        for pool in self.pools:
            if isinstance(pool.profile, KubernetesProfile):
                if pool.profile.cluster_profile_id not in clusters and pool.name not in managed:
                    raise ValueError(f"pool {pool.name} references unknown Kubernetes cluster profile")
                continue
            profile = profiles.get(pool.cloud_profile_id)
            if profile is None:
                raise ValueError(f"pool {pool.name} references unknown cloud profile")
            expected = "sandbox" if pool.role == "sandbox" else "trusted"
            if profile.purpose != expected:
                raise ValueError(f"pool {pool.name} must use a {expected} cloud profile")
        trusted = {profile.project_id for profile in self.cloud_profiles if profile.purpose == "trusted"}
        sandbox = {profile.project_id for profile in self.cloud_profiles if profile.purpose == "sandbox"}
        if trusted & sandbox:
            raise ValueError("trusted and sandbox pools must use different OpenStack projects")
        if self.enabled:
            if not self.tls:
                raise ValueError("enabled runtime requires controller TLS material")
            if self.dispatch_key is None:
                raise ValueError("enabled runtime requires a dispatch_key secret reference")
            if not self.managed_networks:
                raise ValueError("enabled runtime requires explicit managed_networks CIDRs")
            if (any(pool.enabled for pool in self.pools)
                    and self.tls.operator_client_cert_file is None):
                raise ValueError("guest readiness/drain requires operator probe client certificate")
            for cidr in self.managed_networks:
                try:
                    ipaddress.ip_network(cidr, strict=True)
                except ValueError as exc:
                    raise ValueError(f"managed_networks entry {cidr!r} is not a valid CIDR") from exc
            if not self.controller_url.startswith("https://"):
                raise ValueError("enabled runtime requires an https controller_url")
            if not any(pool.enabled for pool in self.pools):
                raise ValueError("enabled runtime requires at least one enabled pool")
            workers = [pool for pool in self.pools if pool.enabled and pool.role == "worker"]
            classes = [pool.workload_class for pool in workers]
            if len(set(classes)) != len(classes):
                raise ValueError("each worker workload class must have exactly one enabled pool")
            for pool in workers:
                if self.workload_pools.get(pool.workload_class) != pool.name:
                    raise ValueError("enabled worker pools require explicit workload_pools mapping")
            if any(not self.pool(name).enabled for name in self.workload_pools.values()):
                raise ValueError("enabled runtime workload mappings must reference enabled pools")
            trusted_pools = [pool for pool in self.pools if pool.enabled and pool.role != "sandbox"]
            if trusted_pools:
                if not self.renewal.enabled:
                    raise ValueError("enabled trusted runtime requires identity renewal")
                if self.db_connection_budget is None or self.pg_connection_budget is None:
                    raise ValueError("enabled trusted runtime requires deployment DB and PG budgets")
                if self.controller_db_connection_reserve < 1:
                    raise ValueError("enabled trusted runtime requires controller DB reserve")
                db_reserved = sum(pool.db_connection_budget for pool in trusted_pools)
                pg_reserved = sum(pool.pg_connection_budget for pool in trusted_pools)
                if db_reserved + self.fixed_db_connection_reserve + self.controller_db_connection_reserve > self.db_connection_budget:
                    raise ValueError("pool and fixed/controller DB reservations exceed deployment budget")
                if pg_reserved + self.fixed_pg_connection_reserve + self.controller_pg_connection_reserve > self.pg_connection_budget:
                    raise ValueError("pool and fixed/controller PG reservations exceed deployment budget")
        return self

    def pool(self, name: str) -> PoolConfig:
        for candidate in self.pools:
            if candidate.name == name:
                return candidate
        raise KeyError(name)

    def profile(self, profile_id: str) -> CloudProfile:
        for candidate in self.cloud_profiles:
            if candidate.id == profile_id:
                return candidate
        raise KeyError(profile_id)
    def kubernetes_cluster(self, profile_id: str) -> KubernetesClusterProfile:
        for candidate in self.kubernetes_clusters:
            if candidate.id == profile_id:
                return candidate
        raise KeyError(profile_id)


    def public_view(self) -> dict[str, Any]:
        """Serialization for admin inventory; credential references are redacted."""
        return {
            "enabled": self.enabled,
            "deployment_id": self.deployment_id,
            "pools": [
                {
                    **pool.model_dump(mode="json", exclude={"profile"}),
                    "backend_profile": pool.profile.model_dump(mode="json", exclude={"registry_proxy", "tool_manifest_file"}),
                }
                for pool in self.pools
            ],
            "cloud_profiles": [
                profile.model_dump(mode="json", exclude={"application_credential_id", "application_credential_secret"})
                for profile in self.cloud_profiles
            ],
            "kubernetes_clusters": [
                profile.model_dump(mode="json", exclude={"bearer_token", "drover", "ca_file", "qualification_file"})
                for profile in self.kubernetes_clusters
            ],
        }
