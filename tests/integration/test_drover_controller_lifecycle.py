"""Real MariaDB pending-pool dispatch, durable create and takeover boundaries."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import test_environment_generation_journal
from sqlalchemy import delete, select

from lumen.db import get_session_factory
from lumen.models.chat_infrastructure import (
    ChatResourceOperation,
    ChatRuntimeEnvironment,
    ChatRuntimePool,
    ChatRuntimeResource,
)
from lumen.services.infrastructure import controller as controller_module
from lumen.services.infrastructure import generation_journal as journal
from lumen.services.infrastructure import store
from lumen.services.infrastructure._coordination import Snapshot
from lumen.services.infrastructure.config import KubernetesClusterProfile, RuntimeConfig
from lumen.services.infrastructure.controller import ResourceController
from lumen.services.infrastructure.drover import DroverCreateReceipt, DroverOperation, DroverOutcomeUnknown
from lumen.services.infrastructure.drover_controller import DroverLifecycle, validate_static_cutovers
from lumen.services.infrastructure.providers import DeleteResult, Observation

pytestmark = pytest.mark.integration
environment_pool = test_environment_generation_journal.environment_pool
CLUSTER = "00000000-0000-4000-8000-000000000001"
OPERATION = "00000000-0000-4000-8000-000000000002"


def runtime_config(deployment, pool_name):
    return RuntimeConfig.model_validate_json(json.dumps({
        "deployment_id": deployment, "drover_managed_pools": [pool_name],
        "drover": {
            "endpoint": "https://drover.example/v1", "auth_url": "https://identity.example/v3",
            "user_id": "service-user", "project_id": "service-project",
            "password": {"file": "/etc/lumen/controller/drover/password"},
            "ca_file": "/etc/lumen/controller/drover/ca.pem",
            "clusters": [{
                "pool_name": pool_name, "generation": 1, "name": "lumen-sandboxes",
                "network_id": "network", "template_id": "template", "agent_flavor_id": "flavor",
                "agent_count": 1, "master_count": 1, "os_type": "ubuntu",
                "allowed_cidrs": ["192.0.2.0/24"], "stampede_enabled": True,
            }],
        },
        "pools": [{
            "name": pool_name, "role": "sandbox", "backend": "kubernetes", "enabled": True,
            "image": "registry.example/sandbox@sha256:" + "a" * 64, "architecture": "x86_64",
            "min_replicas": 0, "max_replicas": 4,
            "profile": {
                "backend": "kubernetes", "cluster_profile_id": "future-cluster",
                "tool_manifest_file": "/private/manifest.json", "tool_manifest_sha256": "b" * 64,
                "controller_ingress_cidrs": ["192.0.2.10/32"],
                "bootstrap_egress_cidrs": ["192.0.2.11/32"],
            },
            "sandbox": {"workspace_bytes": 16777216, "memory_bytes": 268435456,
                        "cpu_millis": 1000, "pids_limit": 128},
        }],
    }), strict=True)


class Coordinator:
    def __init__(self, deployment, owner, eligible):
        self.owner, self.eligible = owner, eligible
        self.registry = {}

    async def current(self):
        return Snapshot(self.owner, self.registry, dict.fromkeys(self.registry, self.owner))

    heartbeat = current

    async def publish_registry(self, registry):
        self.registry = registry
        return True

    async def leave(self):
        return None


@pytest.fixture
async def native_controller(environment_pool, monkeypatch):
    pool = environment_pool
    config = runtime_config(pool.deployment_id, pool.name)
    monkeypatch.setattr(store, "get_settings", lambda: SimpleNamespace(runtime_config=config))
    monkeypatch.setattr(controller_module, "PoolCoordinator", Coordinator)
    client = SimpleNamespace(
        ensure_authenticated=AsyncMock(),
        create_cluster=AsyncMock(return_value=DroverCreateReceipt(CLUSTER, OPERATION)),
        observe_operation=AsyncMock(), aclose=AsyncMock(),
    )
    lifecycle = DroverLifecycle(config, client)
    controller = ResourceController(config, {}, owner="controller-a", drover=lifecycle)
    try:
        yield SimpleNamespace(controller=controller, client=client, config=config, pool=pool)
    finally:
        controller.stop()
        await asyncio.gather(*controller._pool_tasks.values(), *(
            [controller._registry_task] if controller._registry_task is not None else []),
            return_exceptions=True)
        controller.executor.shutdown(wait=True)
        async with get_session_factory()() as session, session.begin():
            resource_ids = select(ChatRuntimeResource.id).where(ChatRuntimeResource.pool_id == pool.id)
            await session.execute(delete(ChatResourceOperation).where(
                ChatResourceOperation.resource_id.in_(resource_ids),
            ))
            await session.execute(delete(ChatRuntimeResource).where(ChatRuntimeResource.pool_id == pool.id))


async def dispatch(fixture):
    controller = fixture.controller
    if controller._coordinator is None:
        await controller.tick()
        await controller._registry_task
        controller._registry_due = float("inf")
    controller._pool_due.clear()
    await controller.tick()
    await controller._joined(*controller._pool_tasks.values())


async def test_tick_dispatches_disabled_managed_pool_without_kubernetes_provider(native_controller):
    f = native_controller
    await dispatch(f)
    assert set(f.controller._coordinator.eligible) == {f.pool.name}
    assert f.pool.name in f.controller._coordinator.registry
    assert f.controller.providers == {}
    row = await journal.get_generation(f.pool.id, 1)
    assert (row.state, row.cluster_id, row.operation_id) == ("observing", CLUSTER, OPERATION)
    f.client.create_cluster.assert_awaited_once()
    async with get_session_factory()() as session:
        persisted = await session.get(ChatRuntimePool, f.pool.id)
        environment = await session.scalar(select(ChatRuntimeEnvironment).where(
            ChatRuntimeEnvironment.pool_id == f.pool.id,
        ))
        assert not persisted.enabled
        assert persisted.cluster_profile_id is None and persisted.namespace is None
        assert persisted.last_scale_reason == "drover_create_pending"
        assert environment.active_generation is None
    with pytest.raises(store.ResourceUnavailable):
        await store.request_resource(
            persisted, role="sandbox", request_fingerprint="a" * 64,
            image_ref=persisted.image_ref, policy_digest=persisted.profile_digest, deadline=None,
        )
    f.client.observe_operation.return_value = DroverOperation(
        OPERATION, "service-project", CLUSTER, "create", "SUCCEEDED", row.idempotency_key, row.intent_digest,
    )
    await dispatch(f)
    f.client.create_cluster.assert_awaited_once()
    async with get_session_factory()() as session:
        persisted = await session.get(ChatRuntimePool, f.pool.id)
        assert not persisted.enabled
        assert persisted.last_scale_reason == "drover_qualification_required"
        assert persisted.ready_replicas == 0


async def test_unknown_create_survives_new_fences_without_resubmission(native_controller):
    f = native_controller
    f.client.create_cluster.side_effect = DroverOutcomeUnknown()
    await dispatch(f)
    before = await journal.get_generation(f.pool.id, 1)
    assert before.state == "unknown" and before.operation_id is None
    await dispatch(f)
    after = await journal.get_generation(f.pool.id, 1)
    assert after.state == "unknown" and after.idempotency_key == before.idempotency_key
    f.client.create_cluster.assert_awaited_once()
    f.client.observe_operation.assert_not_awaited()
    async with get_session_factory()() as session:
        persisted = await session.get(ChatRuntimePool, f.pool.id)
        assert not persisted.enabled and persisted.last_scale_reason == "drover_create_unknown"


async def test_stop_and_cancel_settle_external_create_before_sql_release(native_controller):
    f = native_controller
    entered, release = asyncio.Event(), asyncio.Event()

    async def create(*args, **kwargs):
        entered.set()
        await release.wait()
        return DroverCreateReceipt(CLUSTER, OPERATION)

    f.client.create_cluster.side_effect = create
    controller = f.controller
    await controller.tick()
    await controller._registry_task
    controller._registry_due = float("inf")
    await controller.tick()
    await asyncio.wait_for(entered.wait(), 2)
    pool_task = controller._pool_tasks[f.pool.name]
    takeover = asyncio.create_task(store.claim_pool_lease(
        f.pool.id, "controller-b", 30, managed_pending=True,
    ))
    controller.stop()
    pool_task.cancel()
    await asyncio.sleep(0)
    assert not pool_task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pool_task
    await takeover
    row = await journal.get_generation(f.pool.id, 1)
    assert row.operation_id == OPERATION and row.cluster_id == CLUSTER
    async with get_session_factory()() as session:
        persisted = await session.get(ChatRuntimePool, f.pool.id)
        assert persisted.reconcile_lease_owner != "controller-a"
        assert not persisted.enabled


async def test_live_static_cutover_reconciles_real_deletion_before_drover_create(native_controller, monkeypatch):
    f = native_controller
    cluster = KubernetesClusterProfile.model_validate_json(json.dumps({
        "id": "future-cluster", "server": "https://static-kubernetes.example:6443",
        "ca_file": "/private/static-ca.pem", "bearer_token": {"env": "STATIC_TEST_TOKEN"},
        "namespace": "old-sandboxes", "runtime_class_name": "sandbox",
        "runtime_class_handler": "runsc", "cluster_cidrs": ["10.42.0.0/16"],
        "qualification_file": "/private/static-qualification.json", "qualification_sha256": "c" * 64,
    }), strict=True)
    managed = f.config.model_copy(update={"kubernetes_clusters": (cluster,)})
    static = managed.model_copy(update={"drover": None, "drover_managed_pools": ()})
    current = static
    monkeypatch.setattr(store, "get_settings", lambda: SimpleNamespace(runtime_config=current))
    [old_pool] = await store.sync_pools(static, leader_check=AsyncMock())
    resource = await store.request_resource(
        old_pool, role="sandbox", request_fingerprint="f" * 64,
        image_ref=old_pool.image_ref, policy_digest=old_pool.profile_digest, deadline=None,
    )

    class RetainedProvider:
        requires_delivery = True

        def __init__(self):
            self.creates = self.deletes = self.preflights = 0
            self.absent = False

        def preflight(self, *_args):
            self.preflights += 1

        def create(self, intent):
            self.creates += 1
            return Observation("old-owned-pod", "active", None, None, {
                "lumen_deployment": static.deployment_id, "lumen_pool": old_pool.name,
                "lumen_resource": intent.resource_id, "lumen_generation": str(intent.generation),
                "lumen_fingerprint": intent.request_fingerprint, "lumen_policy": intent.policy_digest,
            })

        def delete(self, ref):
            assert ref.provider_id == "old-owned-pod"
            self.deletes += 1
            self.absent = True
            # The first delete is asynchronous; once the Pod is observed absent the controller repeats
            # the delete to remove its UID-bound Secret, policy and Service, which now completes.
            return DeleteResult(absent=self.deletes > 1)

        def observe(self, ref):
            assert self.absent
            return Observation(ref.provider_id, "absent", None, None, {})

    provider = RetainedProvider()
    _, old_fence = await store.claim_pool_lease(old_pool.id, f.controller.owner, 30)
    await f.controller._reconcile_resource(
        resource, old_pool, static.pool(old_pool.name), old_fence, provider, None,
    )
    assert provider.creates == 1
    assert await store.request_delete(resource.id, f.controller.owner, old_fence) is not None
    await store.release_pool_lease(old_pool.id, f.controller.owner, old_fence)
    # A missing old profile is rejected before startup, not silently orphaned.
    with pytest.raises(ValueError, match="unchanged qualified static profile"):
        await validate_static_cutovers(f.config)
    await validate_static_cutovers(managed)
    current = managed
    f.controller.config = managed
    f.controller.providers[old_pool.name] = provider
    await dispatch(f)
    f.client.create_cluster.assert_not_awaited()
    assert provider.deletes == 1 and provider.preflights == 1
    async with get_session_factory()() as session:
        draining = await session.get(ChatRuntimeResource, resource.id)
        persisted = await session.get(ChatRuntimePool, old_pool.id)
        assert draining.observed_state != "deleted"
        assert not persisted.enabled and persisted.namespace == cluster.namespace
        assert persisted.last_scale_reason == "drover_static_draining"
    assert await journal.get_generation(old_pool.id, 1) is None
    await dispatch(f)
    async with get_session_factory()() as session:
        deleted = await session.get(ChatRuntimeResource, resource.id)
        assert deleted.observed_state == "deleted" and deleted.deleted_at is not None
    f.client.create_cluster.assert_not_awaited()
    await f.controller._sync_registry()
    await dispatch(f)
    f.client.create_cluster.assert_awaited_once()
    assert provider.creates == 1
