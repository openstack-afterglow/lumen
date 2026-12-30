"""Synthetic controller create/recovery tests; no external service or qualification."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from lumen import controller as entrypoint
from lumen.services.infrastructure import drover_controller as module
from lumen.services.infrastructure.config import RuntimeConfig
from lumen.services.infrastructure.controller import PoolLeaseLost, ResourceController
from lumen.services.infrastructure.drover import (
    DroverCreateReceipt,
    DroverError,
    DroverNotSubmitted,
    DroverOperation,
    DroverOutcomeUnknown,
)

CLUSTER = "00000000-0000-4000-8000-000000000001"
OPERATION = "00000000-0000-4000-8000-000000000002"
KEY = "00000000-0000-4000-8000-000000000003"


def runtime_config(deployment="drover-controller-test", pool_name="mcp"):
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


def test_drover_cluster_can_use_policy_defaults_without_a_template():
    from lumen.services.infrastructure.config import DroverClusterIntent

    payload = runtime_config().drover.clusters[0].model_dump(mode="json")
    payload.pop("template_id")
    intent = DroverClusterIntent.model_validate_json(json.dumps(payload), strict=True)
    assert intent.template_id is None


@pytest.fixture
async def lifecycle(monkeypatch):
    config = runtime_config()
    client = SimpleNamespace(
        create_cluster=AsyncMock(return_value=DroverCreateReceipt(CLUSTER, OPERATION)),
        observe_operation=AsyncMock(), ensure_authenticated=AsyncMock(), aclose=AsyncMock(),
    )
    lifecycle = module.DroverLifecycle(config, client)
    controller = ResourceController(config, {}, owner="controller-a", drover=lifecycle)
    pool = SimpleNamespace(id="sql-pool", name="mcp", cluster_profile_id=None, namespace=None)
    row = SimpleNamespace(state="prepared", cluster_id=None, operation_id=None, idempotency_key=KEY)
    events = []

    async def submitting(*args):
        if row.state != "prepared":
            return False
        row.state = "submitting"
        events.append("submitting")
        return True

    async def attach(*args, cluster_id=None, operation_id=None):
        row.cluster_id, row.operation_id = cluster_id, operation_id
        row.state = "observing"
        events.append("receipt")
        return row

    async def unknown(*args):
        row.state = "unknown"
        return row

    async def observe(*args, state, **kwargs):
        row.state = state
        return row

    async def deferred(*args):
        row.state = "prepared"
        return True

    async def effect(*args):
        await controller._check_assignment()
        return await args[-1]()

    monkeypatch.setattr(controller, "_fenced_environment", effect)
    monkeypatch.setattr(controller, "_resources", AsyncMock(return_value=[]))
    monkeypatch.setattr(module.store, "pool_lease_owned", AsyncMock(return_value=True))
    monkeypatch.setattr(module.journal, "prepare", AsyncMock(return_value=row))
    monkeypatch.setattr(module.journal, "get_generation", AsyncMock(return_value=row))
    monkeypatch.setattr(module.journal, "mark_submitting", AsyncMock(side_effect=submitting))
    monkeypatch.setattr(module.journal, "attach_identifiers", AsyncMock(side_effect=attach))
    monkeypatch.setattr(module.journal, "mark_unknown", AsyncMock(side_effect=unknown))
    monkeypatch.setattr(module.journal, "observe", AsyncMock(side_effect=observe))
    monkeypatch.setattr(module.journal, "defer_unsubmitted", AsyncMock(side_effect=deferred))
    yield SimpleNamespace(config=config, controller=controller, lifecycle=lifecycle,
                          client=client, row=row, pool=pool, events=events)
    controller.executor.shutdown(wait=True)


async def reconcile(fixture):
    return await fixture.lifecycle.reconcile(
        fixture.controller, fixture.pool, 1, fixture.config.pool("mcp"),
    )


def test_build_skips_managed_provider_without_kubernetes_connection(tmp_path, monkeypatch):
    config = runtime_config()
    ca = tmp_path / "controller-ca.pem"
    ca.write_text("controller-ca", encoding="ascii")
    config = config.model_copy(update={"tls": SimpleNamespace(ca_file=str(ca))})
    monkeypatch.delenv("LUMEN_CONTROLLER_PROVIDER_FACTORY", raising=False)
    monkeypatch.setattr(entrypoint, "KubernetesProvider", lambda *_args, **_kwargs: pytest.fail("not qualified"))
    assert entrypoint.build_providers(config) == {}
    assert config.kubernetes_clusters == ()


async def test_create_commits_claim_then_retains_receipt(lifecycle):
    async def create(*args, **kwargs):
        assert lifecycle.events == ["submitting"]
        return DroverCreateReceipt(CLUSTER, OPERATION)
    lifecycle.client.create_cluster.side_effect = create
    assert await reconcile(lifecycle) == "drover_create_pending"
    assert lifecycle.events == ["submitting", "receipt"]
    assert lifecycle.row.operation_id == OPERATION
    lifecycle.client.create_cluster.assert_awaited_once()


async def test_unknown_without_ids_never_submits_again(lifecycle):
    lifecycle.client.create_cluster.side_effect = DroverOutcomeUnknown()
    assert await reconcile(lifecycle) == "drover_create_unknown"
    assert await reconcile(lifecycle) == "drover_create_unknown"
    lifecycle.client.create_cluster.assert_awaited_once()
    lifecycle.client.observe_operation.assert_not_awaited()


async def test_unknown_receipt_recovers_by_operation_without_create(lifecycle):
    lifecycle.client.create_cluster.side_effect = DroverOutcomeUnknown(DroverCreateReceipt(CLUSTER, OPERATION))
    assert await reconcile(lifecycle) == "drover_create_unknown"
    lifecycle.client.observe_operation.return_value = DroverOperation(
        OPERATION, "service-project", CLUSTER, "create", "SUCCEEDED", KEY, "a" * 64,
    )
    assert await reconcile(lifecycle) == "drover_qualification_required"
    lifecycle.client.create_cluster.assert_awaited_once()
    lifecycle.client.observe_operation.assert_awaited_once()
    assert lifecycle.row.state == "observing"
    assert lifecycle.controller.providers == {}


@pytest.mark.parametrize("status", ["FAILED", "CANCELLED"])
async def test_terminal_failure_never_creates_successor(lifecycle, status):
    await reconcile(lifecycle)
    lifecycle.client.observe_operation.return_value = DroverOperation(
        OPERATION, "service-project", CLUSTER, "create", status, KEY, "a" * 64,
    )
    assert await reconcile(lifecycle) == "drover_create_failed"
    assert await reconcile(lifecycle) == "drover_create_failed"
    lifecycle.client.create_cluster.assert_awaited_once()


async def test_auth_failure_does_not_burn_claim(lifecycle):
    lifecycle.client.ensure_authenticated.side_effect = DroverError("drover_auth_unavailable")
    assert await reconcile(lifecycle) == "drover_auth_unavailable"
    module.journal.mark_submitting.assert_not_awaited()
    assert lifecycle.row.state == "prepared"


async def test_auth_expiry_after_claim_releases_only_proven_unsent(lifecycle):
    lifecycle.client.create_cluster.side_effect = DroverNotSubmitted("drover_auth_unavailable")
    assert await reconcile(lifecycle) == "drover_auth_unavailable"
    module.journal.defer_unsubmitted.assert_awaited_once()
    assert lifecycle.row.state == "prepared"
    lifecycle.client.create_cluster.side_effect = None
    assert await reconcile(lifecycle) == "drover_create_pending"
    assert lifecycle.client.create_cluster.await_args.kwargs["idempotency_key"] == KEY


async def test_cancel_and_stop_wait_for_receipt_persistence(lifecycle):
    entered, release = asyncio.Event(), asyncio.Event()
    async def create(*args, **kwargs):
        entered.set()
        await release.wait()
        return DroverCreateReceipt(CLUSTER, OPERATION)
    lifecycle.client.create_cluster.side_effect = create
    task = asyncio.create_task(reconcile(lifecycle))
    await asyncio.wait_for(entered.wait(), 1)
    lifecycle.controller.stop()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert lifecycle.row.operation_id == OPERATION
    assert lifecycle.events == ["submitting", "receipt"]


async def test_lost_assignment_before_submit_does_not_create(lifecycle, monkeypatch):
    monkeypatch.setattr(lifecycle.controller, "_check_assignment", AsyncMock(side_effect=PoolLeaseLost))
    with pytest.raises(PoolLeaseLost):
        await reconcile(lifecycle)
    lifecycle.client.create_cluster.assert_not_awaited()
    module.journal.mark_submitting.assert_not_awaited()


async def test_run_controller_starts_pending_lifecycle_without_kubernetes_preflight(tmp_path, monkeypatch):
    paths = {}
    for name in ("ca", "cert", "key"):
        path = tmp_path / name
        path.write_bytes(b"controller-tls-fixture")
        paths[name] = str(path)
    config = runtime_config().model_copy(update={"tls": SimpleNamespace(
        ca_file=paths["ca"], cert_file=paths["cert"], key_file=paths["key"],
        operator_client_cert_file=None,
    )})
    public = SimpleNamespace(public_bytes=lambda *_args: b"same-public-key")
    certificate = SimpleNamespace(issuer="controller-ca", subject="controller-ca", public_key=lambda: public)
    monkeypatch.setattr(entrypoint, "_ca", lambda *_args: None)
    monkeypatch.setattr(entrypoint.x509, "load_pem_x509_certificate", lambda *_args: certificate)
    monkeypatch.setattr(entrypoint.serialization, "load_pem_private_key",
                        lambda *_args, **_kwargs: SimpleNamespace(public_key=lambda: public))
    managed = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(entrypoint.DroverLifecycle, "from_config", lambda _config: managed)
    started, stopped = asyncio.Event(), asyncio.Event()

    class PendingController:
        def __init__(self, _config, providers, *, owner, drover):
            assert providers == {} and drover is managed

        async def run(self):
            started.set()
            await stopped.wait()

        def stop(self):
            stopped.set()

    class Listener:
        started = True
        should_exit = False

        async def serve(self):
            while not self.should_exit:
                await asyncio.sleep(0.001)

    monkeypatch.setattr(entrypoint, "ResourceController", PendingController)
    monkeypatch.setattr(entrypoint, "internal_server", lambda _config: Listener())
    stop = asyncio.Event()
    task = asyncio.create_task(entrypoint.run_controller(config, {}, stop=stop))
    try:
        await asyncio.wait_for(started.wait(), 1)
        stop.set()
        await asyncio.wait_for(task, 1)
    finally:
        stop.set()
        if not task.done():
            await task
    managed.aclose.assert_awaited_once()


async def test_operation_identity_or_missing_operation_quarantines_without_recreate(lifecycle):
    await reconcile(lifecycle)
    lifecycle.client.observe_operation.side_effect = DroverError("drover_operation_identity_mismatch")
    assert await reconcile(lifecycle) == "drover_create_unknown"
    assert lifecycle.row.operation_id == OPERATION
    assert await reconcile(lifecycle) == "drover_create_unknown"
    lifecycle.client.create_cluster.assert_awaited_once()


@pytest.mark.parametrize("stopping", [False, True])
async def test_assignment_loss_after_claim_releases_proven_unsubmitted_intent(lifecycle, monkeypatch, stopping):
    async def lose_before_submit(*args):
        assert lifecycle.row.state == "submitting"
        if stopping:
            lifecycle.controller.stop()
        raise PoolLeaseLost()

    monkeypatch.setattr(lifecycle.controller, "_fenced_environment", lose_before_submit)
    with pytest.raises(PoolLeaseLost):
        await reconcile(lifecycle)
    lifecycle.client.create_cluster.assert_not_awaited()
    module.journal.defer_unsubmitted.assert_awaited_once()
    module.journal.mark_unknown.assert_not_awaited()
    assert lifecycle.row.state == "prepared"


@pytest.mark.parametrize("code", ["identity_conflict", "unresolved_generation", "pool_unavailable"])
async def test_journal_conflict_replaces_stale_pending_projection(lifecycle, monkeypatch, code):
    monkeypatch.setattr(lifecycle.lifecycle, "reconcile", AsyncMock(
        side_effect=module.journal.GenerationJournalError(code),
    ))
    projection = AsyncMock(return_value=True)
    monkeypatch.setattr(module.store, "write_projection", projection)
    await lifecycle.controller.reconcile_pool(
        lifecycle.pool, 1, lifecycle.config.pool("mcp"),
    )
    assert projection.await_args.kwargs["reason"] == code
    assert projection.await_args.kwargs["ready"] == 0
