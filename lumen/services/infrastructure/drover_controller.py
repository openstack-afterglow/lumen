"""Controller-only Drover create/recovery; qualification and activation stay closed."""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from sqlalchemy import select

from lumen.db import get_session_factory
from lumen.models.chat_infrastructure import ChatRuntimePool, ChatRuntimeResource
from lumen.services.infrastructure import generation_journal as journal
from lumen.services.infrastructure import store
from lumen.services.infrastructure.config import RuntimeConfig
from lumen.services.infrastructure.drover import (
    DroverClient,
    DroverError,
    DroverNotSubmitted,
    DroverOutcomeUnknown,
    canonical_cluster_intent,
    cluster_request_hash,
)
from lumen.services.infrastructure.kubernetes import KubernetesProvider


def managed_pool_names(config: RuntimeConfig) -> set[str]:
    """Shared markers deny activation; only controller intents authorize requests."""
    names = set(getattr(config, "drover_managed_pools", ()))
    drover = getattr(config, "drover", None)
    if drover is not None:
        names.update(intent.pool_name for intent in drover.clusters)
    return names


def static_drain_cluster(config: RuntimeConfig, pool: Any, definition: Any):
    """A cutover may retain only the exact qualified static cleanup identity."""
    cluster = next((item for item in config.kubernetes_clusters
                    if item.id == definition.profile.cluster_profile_id), None)
    if (cluster is None or pool.role != "sandbox" or pool.backend != "kubernetes"
            or pool.profile_digest != definition.digest()
            or pool.cluster_profile_id != cluster.id or pool.namespace != cluster.namespace):
        raise ValueError("managed cutover requires unchanged qualified static profile until drained")
    return cluster


async def validate_static_cutovers(config: RuntimeConfig) -> None:
    """Reject an unsafe live conversion before the controller starts cloud work."""
    managed = managed_pool_names(config)
    if not managed:
        return
    factory = get_session_factory()
    if factory is None:
        raise RuntimeError("database is not configured")
    async with factory() as session:
        pools = (await session.scalars(select(ChatRuntimePool).join(
            ChatRuntimeResource, ChatRuntimeResource.pool_id == ChatRuntimePool.id,
        ).where(
            ChatRuntimePool.deployment_id == config.deployment_id,
            ChatRuntimePool.name.in_(managed), ChatRuntimeResource.observed_state != "deleted",
        ))).unique().all()
    for pool in pools:
        static_drain_cluster(config, pool, config.pool(pool.name))


def build_static_drain_provider(config: RuntimeConfig, pool: Any, definition: Any):
    cluster = static_drain_cluster(config, pool, definition)
    if config.tls is None:
        raise ValueError("controller TLS material is required")
    return KubernetesProvider(
        cluster, definition, config.deployment_id, controller_url=config.controller_url,
        controller_ca_pem=Path(config.tls.ca_file).read_text(encoding="ascii"),
    )


def _password(path: str) -> str:
    """Read only a bounded root-owned private regular file, without following its link."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
                or not 0 < info.st_size <= 16_384):
            raise ValueError("invalid controller Drover password file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(16_385)
        if len(data) > 16_384:
            raise ValueError("invalid controller Drover password file")
        try:
            value = data.decode("utf-8").removesuffix("\n")
        except UnicodeDecodeError:
            raise ValueError("invalid controller Drover password file") from None
        if not value or "\x00" in value or "\n" in value or "\r" in value:
            raise ValueError("invalid controller Drover password file")
        return value
    finally:
        os.close(descriptor)


class DroverLifecycle:
    """Persist one submission, observe known IDs, never consume generic kubeconfig."""

    def __init__(self, config: RuntimeConfig, client: DroverClient):
        self.config = config
        self.client = client
        self.intents = {intent.pool_name: intent for intent in config.drover.clusters}

    @classmethod
    def from_config(cls, config: RuntimeConfig) -> DroverLifecycle | None:
        drover = getattr(config, "drover", None)
        if drover is None:
            return None
        client = DroverClient(
            drover.endpoint, auth_url=drover.auth_url, user_id=drover.user_id,
            project_id=drover.project_id, password=_password(drover.password.file),
            ca_file=drover.ca_file, timeout=drover.request_timeout_seconds,
        )
        return cls(config, client)

    async def aclose(self) -> None:
        await self.client.aclose()

    async def reconcile(self, controller: Any, pool: Any, fence: int, definition: Any) -> str:
        desired = self.intents[definition.name]
        identity = (pool.id, desired.generation, controller.owner, fence)
        request = canonical_cluster_intent(desired.model_dump(
            mode="json", exclude={"pool_name", "generation"},
        ))
        digest = cluster_request_hash(request)
        row = await journal.prepare(
            pool.id, controller.owner, fence, generation=desired.generation,
            intent_digest=digest, owner_project_id=self.config.drover.project_id,
        )
        if row.state == "prepared":
            try:
                await controller._settled_async(self.client.ensure_authenticated())
            except DroverError:
                return "drover_auth_unavailable"
            await controller._check_assignment(definition.name)
            if await journal.mark_submitting(*identity):
                # Cancellation drains both external I/O and receipt persistence before
                # the pool task may release its SQL lease or close the client.
                return await controller._settled_async(self._create(
                    controller, pool, fence, identity, request, row.idempotency_key,
                ))
            row = await journal.get_generation(pool.id, desired.generation)
        if row is None:
            raise journal.GenerationJournalError("generation_missing")
        if row.state == "failed":
            return "drover_create_failed"
        if not row.operation_id:
            if row.state in {"submitting", "unknown"}:
                await journal.mark_unknown(*identity)
            return "drover_create_unknown"
        await controller._check_assignment(definition.name)
        if not await store.pool_lease_owned(pool.id, controller.owner, fence):
            raise journal.GenerationJournalError("pool_lease_lost")
        try:
            operation = await controller._settled_async(self.client.observe_operation(
                row.operation_id, idempotency_key=row.idempotency_key,
                cluster_id=row.cluster_id, request_hash=digest,
            ))
        except DroverError:
            await journal.mark_unknown(*identity)
            return "drover_create_unknown"
        failed = operation.status in {"FAILED", "CANCELLED"}
        await journal.observe(
            *identity, owner_project_id=operation.project_id, cluster_id=operation.cluster_id,
            operation_id=operation.id, state="failed" if failed else "observing",
        )
        if failed:
            return "drover_create_failed"
        # Even SUCCEEDED proves only Drover operation completion. The missing
        # trusted connection/qualification contract must never activate sandboxes.
        return ("drover_qualification_required" if operation.status == "SUCCEEDED"
                else "drover_create_pending")

    async def _create(self, controller: Any, pool: Any, fence: int, identity: tuple,
                      request: dict, key: str) -> str:
        submitted = False

        async def submit():
            nonlocal submitted
            submitted = True
            return await self.client.create_cluster(request, idempotency_key=key)

        try:
            receipt = await controller._fenced_environment(pool, fence, submit)
        except DroverOutcomeUnknown as exc:
            if exc.receipt is not None:
                await journal.attach_identifiers(
                    *identity, cluster_id=exc.receipt.cluster_id,
                    operation_id=exc.receipt.operation_id,
                )
            await journal.mark_unknown(*identity)
            return "drover_create_unknown"
        except DroverNotSubmitted:
            if not await journal.defer_unsubmitted(*identity):
                raise journal.GenerationJournalError("pool_lease_lost")
            return "drover_auth_unavailable"
        except Exception:
            if not submitted:
                if not await journal.defer_unsubmitted(*identity):
                    raise journal.GenerationJournalError("pool_lease_lost")
                raise
            await journal.mark_unknown(*identity)
            return "drover_create_unknown"
        await journal.attach_identifiers(
            *identity, cluster_id=receipt.cluster_id, operation_id=receipt.operation_id,
        )
        return "drover_create_pending"
