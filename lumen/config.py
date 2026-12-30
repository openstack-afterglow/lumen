"""Lumen configuration loaded from environment or ``lumen.conf``."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, StrictInt, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from redis.asyncio.connection import SSLConnection, parse_url

from lumen.plugins.config import PluginRuntimeConfig
from lumen.services.infrastructure.config import RuntimeConfig, WorkloadClass

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def is_development_loopback_http_url(value: str) -> bool:
    """Return whether a URL is a valid development-only HTTP loopback endpoint."""
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return False
    return (
        os.environ.get("AFTERGLOW_ENV", "development").strip().lower() == "development"
        and parsed.scheme.lower() == "http"
        and bool(parsed.netloc)
        and (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
    )


def _config_candidates() -> list[Path]:
    configured = os.environ.get("LUMEN_CONFIG_FILE", "").strip()
    if configured:
        return [Path(configured)]
    candidates = [Path("/etc/lumen/lumen.conf"), Path("lumen.conf")]
    return candidates


@lru_cache
def load_raw_toml() -> dict:
    configured = os.environ.get("LUMEN_CONFIG_FILE", "").strip()
    if configured:
        # An explicit mount/path must never silently select another deployment's
        # credentials or defaults when it is missing, empty, or unreadable.
        with Path(configured).open("rb") as handle:
            data = tomllib.load(handle)
        if not data:
            raise ValueError("LUMEN_CONFIG_FILE must contain a nonempty TOML configuration")
        return data
    for path in _config_candidates():
        if path.is_file() and path.stat().st_size > 0:
            with path.open("rb") as handle:
                return tomllib.load(handle)
    return {}


def _load_toml() -> dict[str, Any]:
    data = load_raw_toml()
    if not data:
        return {}
    keystone = data.get("keystone", {})
    if not keystone:
        openstack = data.get("openstack", {})
        keystone = {
            "keystone_auth_url": openstack.get("auth_url", ""),
            "keystone_admin_username": openstack.get("username", ""),
            "keystone_admin_password": openstack.get("password", ""),
            "keystone_admin_project": openstack.get("project_name", ""),
            "keystone_domain": openstack.get("user_domain_name", "Default"),
            "keystone_region_name": openstack.get("region_name", "RegionOne"),
            "keystone_interface": openstack.get("interface", "internal"),
            "insecure": openstack.get("insecure", False),
            "os_cacert": openstack.get("cacert", ""),
        }
    database = data.get("database", {})
    cache = data.get("cache", {})
    lumen = data.get("lumen", {})
    chat = data.get("chat", {})
    mcp = data.get("mcp", {})
    merged: dict[str, Any] = {}
    for section in (keystone, database, cache, lumen, chat, mcp):
        for k, v in section.items():
            merged[k] = v
    for key in ("policy_file", "policy_dirs"):
        if key in data.get("oslo_policy", {}):
            merged["oslo_policy_" + key] = data["oslo_policy"][key]
    return merged


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False, hide_input_in_errors=True)

    oslo_policy_policy_file: str = "/etc/lumen/policy.yaml"
    oslo_policy_policy_dirs: list[str] = Field(default_factory=list)

    plugin_config: PluginRuntimeConfig = Field(default_factory=PluginRuntimeConfig)
    runtime_config: RuntimeConfig = Field(default_factory=RuntimeConfig)
    worker_workload_classes: list[WorkloadClass] = Field(
        default_factory=lambda: ["online_text", "online_media"], min_length=1, max_length=3,
    )
    worker_concurrency: int = Field(default=4, ge=1, le=64)
    worker_heartbeat_seconds: int = Field(default=5, ge=1, le=30)
    worker_drain_seconds: int = Field(default=300, ge=0, le=3600)
    bifrost_executable: str = Field(default="lumen-bifrost", min_length=1)
    bifrost_startup_seconds: float = Field(default=30.0, gt=0, le=300)
    bifrost_shutdown_seconds: float = Field(default=30.0, gt=0, le=600)
    api_max_active_requests: int = Field(default=256, ge=1, le=100000)
    api_max_sse_connections: int = Field(default=256, ge=1, le=100000)
    api_max_websocket_connections: int = Field(default=64, ge=1, le=100000)
    api_max_body_bytes: int = Field(default=210 * 1024 * 1024, ge=1, le=1024 * 1024 * 1024)

    batch_enabled: bool = False
    batch_dispatch_window: int = Field(default=8, ge=1, le=1000)
    batch_project_dispatch_window: int = Field(default=32, ge=1, le=10000)
    batch_native_max_items: int = Field(default=1000, ge=1, le=1000)
    batch_native_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1, le=10 * 1024 * 1024)
    batch_jsonl_max_rows: int = Field(default=50000, ge=1, le=50000)
    batch_jsonl_max_bytes: int = Field(default=200000000, ge=1, le=200000000)
    batch_jsonl_max_line_bytes: int = Field(default=4 * 1024 * 1024, ge=1, le=4 * 1024 * 1024)
    batch_validation_chunk_rows: int = Field(default=100, ge=1, le=100)
    batch_validation_chunk_bytes: int = Field(default=1024 * 1024, ge=1, le=1024 * 1024)
    batch_upload_slots: int = Field(default=4, ge=1, le=64)
    batch_result_ttl_days: int = Field(default=7, ge=1, le=30)
    batch_input_ttl_days: int = Field(default=30, ge=1, le=365)
    batch_cancel_grace_seconds: int = Field(default=600, ge=1, le=600)

    # Infrastructure & Auth
    keystone_auth_url: str = "http://localhost:5000/v3"
    keystone_admin_username: str = "admin"
    keystone_admin_password: str = "secret"
    keystone_admin_project: str = "admin"
    keystone_domain: str = "Default"
    keystone_region_name: str = "RegionOne"
    keystone_interface: str = "internal"
    afterglow_ingress_secret: SecretStr = Field(
        default=SecretStr(""), validation_alias="LUMEN_AFTERGLOW_INGRESS_SECRET",
    )
    frontend_base_url: str = ""
    public_api_base: str = ""
    cors_origins: str = ""

    database_url: str = ""
    database_pool_size: int = 20
    database_max_overflow: int = 10
    database_connect_timeout: int = 10
    database_pool_timeout: int = 30
    database_unhealthy_seconds: int = 15
    database_auto_create_tables: bool = True

    redis_url: str = "redis://localhost:6379/8"
    redis_db_index: int = 8
    redis_sentinel_addresses: tuple[tuple[str, StrictInt], ...] = ()
    redis_sentinel_master: str = ""
    redis_sentinel_username: str = ""
    redis_sentinel_password: SecretStr = SecretStr("")

    lumen_encryption_key: str = ""

    # Service flags
    service_chat_enabled: bool = True

    # Chat Settings
    chat_execution_protocol_version: int = 1
    chat_default_model: str = ""
    chat_default_image_model_id: int | None = Field(default=None, gt=0)
    chat_compat_run_timeout_seconds: int = 300
    chat_credit_per_usd: float = 1000.0
    # skills.sh search and one-SKILL.md import into Lumen skills (instructions only; see services/skill_directory.py).
    skill_directory_enabled: bool = True
    chat_default_monthly_quota: float = 100000.0
    chat_stream_enabled: bool = True
    chat_api_hosts: str = ""
    chat_reasoning_effort: str = "auto"
    # Provider-native server-side compaction, armed only on transports whose
    # pinned LiteLLM chat config actually forwards `context_management`.
    # Turning this off leaves Lumen's own durable compaction untouched.
    chat_native_compaction_enabled: bool = True
    # The same feature on the stateless compatibility proxies, which have a
    # different blast radius: they carry no durable run, so a caller that does
    # not replay the compaction block pays for a fresh compaction each turn.
    # A caller that sends its own `context_management` is never overridden.
    chat_native_compaction_passthrough_enabled: bool = True
    chat_mcp_oauth_callback_url: str = ""
    chat_checkpointer_postgres_url: str = ""
    claude_gateway_base_url: str = ""
    claude_gateway_model: str = ""
    claude_gateway_provider: str = ""
    chat_run_event_retention_hours: int = 24
    chat_checkpoint_retention_days: int = 7
    chat_semantic_memory_enabled: bool = False
    chat_memory_pgvector_url: str = ""
    chat_memory_embedding_model: str = ""
    chat_memory_embedding_dimensions: int = 0
    chat_memory_candidate_limit: int = 20
    chat_memory_retrieval_token_budget: int = 1200
    chat_memory_retention_days: int = 365
    chat_asset_s3_endpoint: str = ""
    chat_asset_s3_bucket: str = ""
    chat_asset_s3_access_key: str = ""
    chat_asset_s3_secret_key: str = ""
    chat_asset_s3_region: str = "default"
    chat_asset_s3_server_side_encryption: str = ""
    chat_asset_s3_kms_key_id: str = ""
    chat_asset_signed_url_ttl_seconds: int = 300
    chat_clamav_host: str = ""
    chat_clamav_port: int = 3310
    chat_sandbox_workspace_url: str = ""
    chat_sandbox_url: str = ""
    chat_sandbox_api_key: str = ""
    chat_sandbox_image_digest: str = ""
    chat_sandbox_policy_version: str = ""
    chat_sandbox_egress_allowlist: list[str] = []
    chat_mcp_public_url: str = ""
    mcp_public_url: str = ""
    mcp_control_plane_url: str = ""
    lumen_mcp_service_token: str = ""

    os_cacert: str = ""
    insecure: bool = False

    @field_validator("redis_sentinel_addresses")
    @classmethod
    def bounded_sentinel_addresses(cls, value: tuple[tuple[str, int], ...]) -> tuple[tuple[str, int], ...]:
        if len(value) > 16 or len(set(value)) != len(value):
            raise ValueError("Valkey Sentinel requires at most 16 distinct addresses")
        for host, port in value:
            if (
                not host or len(host) > 253
                or any(character.isspace() or ord(character) < 32 for character in host)
                or any(character in host for character in "/@?#[]")
                or not 1 <= port <= 65535
            ):
                raise ValueError("Valkey Sentinel addresses require a hostname/IP and port 1..65535")
            if ":" in host:
                try:
                    ipaddress.IPv6Address(host)
                except ValueError:
                    raise ValueError("Valkey Sentinel IPv6 addresses must be bare IP literals") from None
        return value

    @model_validator(mode="after")
    def coherent_redis_sentinel(self) -> Settings:
        if not (
            self.redis_sentinel_addresses or self.redis_sentinel_master
            or self.redis_sentinel_username or self.redis_sentinel_password.get_secret_value()
        ):
            return self
        if not self.redis_sentinel_addresses or not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", self.redis_sentinel_master):
            raise ValueError("Valkey Sentinel requires addresses and a bounded ASCII master name")
        if len(self.redis_sentinel_username) > 256 or any(
            ord(character) < 33 or ord(character) == 127 for character in self.redis_sentinel_username
        ):
            raise ValueError("Valkey Sentinel username must be bounded and contain no whitespace/control characters")
        try:
            scheme = urlsplit(self.redis_url).scheme
            options = parse_url(self.redis_url)
        except (TypeError, ValueError):
            raise ValueError("Valkey Sentinel requires a valid redis:// or rediss:// data URL") from None
        if scheme not in {"redis", "rediss"}:
            raise ValueError("Valkey Sentinel requires a redis:// or rediss:// data URL")
        if options.get("connection_class") not in (None, SSLConnection):
            raise ValueError("Valkey Sentinel cannot override its managed connection class")
        for name, default in (("socket_connect_timeout", 3.0), ("socket_timeout", 5.0)):
            timeout = options.get(name, default)
            if not math.isfinite(timeout) or not 0 < timeout <= 30:
                raise ValueError("Valkey Sentinel socket timeouts must be finite and in (0, 30] seconds")
        return self

    @model_validator(mode="after")
    def coherent_execution_policy(self) -> Settings:
        classes = self.worker_workload_classes
        if len(set(classes)) != len(classes):
            raise ValueError("worker_workload_classes must be unique")
        if "batch" in classes and len(classes) != 1:
            raise ValueError("batch workers cannot share online workload classes")
        if self.batch_dispatch_window > self.batch_project_dispatch_window:
            raise ValueError("batch dispatch window cannot exceed project dispatch window")
        if self.batch_jsonl_max_line_bytes > self.batch_jsonl_max_bytes:
            raise ValueError("batch line limit cannot exceed input file limit")
        if self.batch_enabled:
            if self.api_max_body_bytes < max(self.batch_native_max_bytes, self.batch_jsonl_max_bytes):
                raise ValueError("public body limit cannot be smaller than enabled batch input limits")
            if self.runtime_config.enabled and not {"online_text", "batch"}.issubset(
                self.runtime_config.workload_pools
            ):
                raise ValueError("managed batch requires online_text coordinator and batch pools")
        return self

    @field_validator("chat_execution_protocol_version")
    @classmethod
    def validate_chat_execution_protocol_version(cls, value: int) -> int:
        if value not in {1, 2}:
            raise ValueError("chat_execution_protocol_version must be 1 or 2")
        return value

    @field_validator("chat_mcp_oauth_callback_url")
    @classmethod
    def validate_chat_mcp_oauth_callback_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        if not (value.startswith("http://") or value.startswith("https://")):
            raise ValueError("chat_mcp_oauth_callback_url must start with http:// or https://")
        return value

    @field_validator("claude_gateway_base_url")
    @classmethod
    def validate_claude_gateway_base_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        try:
            parsed = urlsplit(value)
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("claude_gateway_base_url must be a valid URL") from exc
        if (
            parsed.path != "/v1/claude-gateway"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or not parsed.netloc
        ):
            raise ValueError("claude_gateway_base_url must be an origin plus /v1/claude-gateway")
        if parsed.scheme != "https" and not is_development_loopback_http_url(value):
            raise ValueError("claude_gateway_base_url must use HTTPS outside development loopback")
        return value

    @field_validator("claude_gateway_provider")
    @classmethod
    def validate_claude_gateway_provider(cls, value: str) -> str:
        value = value.strip()
        if value and (
            len(value) > 40
            or not value[0].isalnum()
            or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for character in value)
        ):
            raise ValueError("claude_gateway_provider is invalid")
        return value

    @field_validator("chat_compat_run_timeout_seconds")
    @classmethod
    def validate_chat_compat_run_timeout_seconds(cls, value: int) -> int:
        if not (1 <= value <= 3600):
            raise ValueError("chat_compat_run_timeout_seconds must be between 1 and 3600")
        return value

    @property
    def get_lumen_encryption_key(self) -> str:
        key = self.lumen_encryption_key.strip()
        if not key:
            raise ValueError("Lumen encryption key is not set (lumen_encryption_key)")
        if len(key) != 64 or any(c not in "0123456789abcdefABCDEF" for c in key):
            raise ValueError("Lumen encryption key must be exactly 64 hex characters")
        return key

    @property
    def verify(self) -> bool | str:
        if self.insecure:
            return False
        return self.os_cacert or True

    @property
    def cors_origin_list(self) -> list[str]:
        if not self.cors_origins:
            return []
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    for key, value in _load_toml().items():
        if not os.environ.get(key.upper()):
            os.environ[key.upper()] = json.dumps(value) if isinstance(value, (dict, list)) else str(value)
    return Settings()
