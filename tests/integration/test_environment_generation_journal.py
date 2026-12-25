"""Real MariaDB create identity, one-shot claims and stale-fence recovery."""
from __future__ import annotations

import asyncio
import os
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from lumen.db import close_db, get_session_factory, init_db
from lumen.models.chat_infrastructure import ChatEnvironmentGeneration, ChatRuntimeEnvironment, ChatRuntimePool
from lumen.scripts.migrate import MIGRATIONS, _statements, load_manifest
from lumen.services.infrastructure import generation_journal as journal
from lumen.services.infrastructure import store

pytestmark = pytest.mark.integration

CLUSTER_ID = "00000000-0000-4000-8000-000000000001"
OPERATION_ID = "00000000-0000-4000-8000-000000000002"
OTHER_ID = "00000000-0000-4000-8000-000000000003"


@pytest.fixture(params=["ON", "OFF"])
async def environment_pool(request):
    init_db(os.environ["DATABASE_URL"], pool_size=4, max_overflow=1)
    factory = get_session_factory()
    engine = factory.kw["bind"]

    def snapshot_mode(connection, _record):
        cursor = connection.cursor()
        cursor.execute(f"SET SESSION innodb_snapshot_isolation={request.param}")
        cursor.close()

    event.listen(engine.sync_engine, "connect", snapshot_mode)
    pool = ChatRuntimePool(
        id=str(uuid4()), deployment_id="journal-" + uuid4().hex, name="sandboxes",
        role="sandbox", backend="kubernetes", enabled=True, cluster_profile_id="cluster",
        namespace="sandbox", image_ref="image", profile_digest="a" * 64,
        min_replicas=0, max_replicas=4,
    )
    async with factory() as session, session.begin():
        assert bool(await session.scalar(text("SELECT @@SESSION.innodb_snapshot_isolation"))) == (request.param == "ON")
        session.add(pool)
    try:
        yield pool
    finally:
        async with factory() as session, session.begin():
            await session.execute(delete(ChatEnvironmentGeneration).where(
                ChatEnvironmentGeneration.deployment_id == pool.deployment_id,
            ))
            await session.execute(delete(ChatRuntimeEnvironment).where(ChatRuntimeEnvironment.pool_id == pool.id))
            await session.execute(delete(ChatRuntimePool).where(ChatRuntimePool.id == pool.id))
        await close_db()
        event.remove(engine.sync_engine, "connect", snapshot_mode)


async def _prepare(pool, *, owner="controller-a", fence=None, **overrides):
    if fence is None:
        claim = await store.claim_pool_lease(pool.id, owner, 30)
        assert claim is not None
        _, fence = claim
    row = await journal.prepare(
        pool.id, owner, fence,
        **({"generation": 1, "intent_digest": "b" * 64, "owner_project_id": "service-project"} | overrides),
    )
    return row, fence


async def _expire(pool):
    async with get_session_factory()() as session, session.begin():
        row = await session.get(ChatRuntimePool, pool.id)
        row.reconcile_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)


async def test_duplicate_prepare_and_submit_have_one_identity_and_one_winner(environment_pool):
    pool = environment_pool
    _, fence = await store.claim_pool_lease(pool.id, "controller-a", 30)
    rows = await asyncio.gather(*[_prepare(pool, fence=fence) for _ in range(4)])
    keys = {row.idempotency_key for row, _ in rows}
    assert len(keys) == 1
    key = keys.pop()
    assert all(row.state == "prepared" and row.submitted_at is None for row, _ in rows)
    claims = await asyncio.gather(*[
        journal.mark_submitting(pool.id, 1, "controller-a", fence) for _ in range(4)
    ])
    assert claims.count(True) == 1
    row = await journal.get_generation(pool.id, 1)
    assert (row.state, row.idempotency_key, row.submitting_fence) == ("submitting", key, fence)
    assert row.submitted_at is not None
    async with get_session_factory()() as session:
        rows = list((await session.scalars(select(ChatEnvironmentGeneration).where(
            ChatEnvironmentGeneration.deployment_id == pool.deployment_id,
        ))).all())
        assert len(rows) == 1


async def test_takeover_recovers_submitting_as_unknown_without_duplicate_create(environment_pool):
    pool = environment_pool
    prepared, old_fence = await _prepare(pool)
    assert await journal.mark_submitting(pool.id, 1, "controller-a", old_fence)
    await _expire(pool)
    _, new_fence = await store.claim_pool_lease(pool.id, "controller-b", 30)
    assert new_fence > old_fence
    recovered, _ = await _prepare(pool, owner="controller-b", fence=new_fence)
    assert (recovered.state, recovered.idempotency_key, recovered.submitting_fence) == (
        "unknown", prepared.idempotency_key, old_fence,
    )
    assert not await journal.mark_submitting(pool.id, 1, "controller-b", new_fence)
    with pytest.raises(journal.GenerationJournalError, match="unresolved_generation"):
        await _prepare(pool, owner="controller-b", fence=new_fence, generation=2)
    async with get_session_factory()() as session:
        environment = await session.get(ChatRuntimeEnvironment, (pool.deployment_id, pool.name))
        assert environment.owner_fence == new_fence
        assert environment.active_generation is None


async def test_takeover_claim_itself_quarantines_submitting(environment_pool):
    pool = environment_pool
    prepared, fence = await _prepare(pool)
    assert await journal.mark_submitting(pool.id, 1, "controller-a", fence)
    await _expire(pool)
    _, next_fence = await store.claim_pool_lease(pool.id, "controller-b", 30)
    assert not await journal.mark_submitting(pool.id, 1, "controller-b", next_fence)
    recovered = await journal.get_generation(pool.id, 1)
    assert (recovered.state, recovered.idempotency_key) == ("unknown", prepared.idempotency_key)


async def test_stale_fences_cannot_prepare_claim_attach_quarantine_or_observe(environment_pool):
    pool = environment_pool
    prepared, fence = await _prepare(pool)
    assert await journal.mark_submitting(pool.id, 1, "controller-a", fence)
    await _expire(pool)
    calls = [
        lambda: _prepare(pool, fence=fence),
        lambda: journal.mark_submitting(pool.id, 1, "controller-a", fence),
        lambda: journal.attach_identifiers(pool.id, 1, "controller-a", fence, operation_id=OPERATION_ID),
        lambda: journal.mark_unknown(pool.id, 1, "controller-a", fence),
        lambda: journal.observe(pool.id, 1, "controller-a", fence,
                                owner_project_id="service-project", cluster_id=CLUSTER_ID),
    ]
    for call in calls:
        with pytest.raises(journal.GenerationJournalError, match="pool_lease_lost"):
            await call()
    _, next_fence = await store.claim_pool_lease(pool.id, "controller-b", 30)
    for call in calls:
        with pytest.raises(journal.GenerationJournalError, match="pool_lease_lost"):
            await call()
    row = await journal.get_generation(pool.id, 1)
    assert (row.idempotency_key, row.operation_id, row.cluster_id) == (prepared.idempotency_key, None, None)
    assert row.submitting_fence == fence
    assert next_fence > fence


async def test_unknown_known_operation_recovers_without_reset_or_false_activation(environment_pool):
    pool = environment_pool
    prepared, fence = await _prepare(pool)
    assert await journal.mark_submitting(pool.id, 1, "controller-a", fence)
    attached = await journal.attach_identifiers(pool.id, 1, "controller-a", fence, operation_id=OPERATION_ID)
    assert (attached.state, attached.cluster_id) == ("observing", None)
    unknown = await journal.mark_unknown(pool.id, 1, "controller-a", fence)
    assert unknown.operation_id == OPERATION_ID
    row = await journal.observe(pool.id, 1, "controller-a", fence,
                                owner_project_id="service-project", operation_id=OPERATION_ID, cluster_id=CLUSTER_ID)
    assert (row.state, row.idempotency_key, row.cluster_id) == ("observing", prepared.idempotency_key, CLUSTER_ID)
    assert row.observed_at is not None
    assert not await journal.mark_submitting(pool.id, 1, "controller-a", fence)
    with pytest.raises(ValueError, match="invalid journal observation state"):
        await journal.observe(pool.id, 1, "controller-a", fence, owner_project_id="service-project", state="active")
    async with get_session_factory()() as session:
        environment = await session.get(ChatRuntimeEnvironment, (pool.deployment_id, pool.name))
        assert environment.active_generation is None


async def test_unknown_without_ids_stays_quarantined_and_failed_observation_is_terminal(environment_pool):
    pool = environment_pool
    _, fence = await _prepare(pool)
    assert await journal.mark_submitting(pool.id, 1, "controller-a", fence)
    await journal.mark_unknown(pool.id, 1, "controller-a", fence)
    with pytest.raises(journal.GenerationJournalError, match="identity_missing"):
        await journal.observe(pool.id, 1, "controller-a", fence, owner_project_id="service-project")
    assert (await journal.get_generation(pool.id, 1)).state == "unknown"
    failed = await journal.observe(pool.id, 1, "controller-a", fence, owner_project_id="service-project",
                                   operation_id=OPERATION_ID, state="failed")
    assert failed.state == "failed"
    with pytest.raises(journal.GenerationJournalError, match="invalid_transition"):
        await journal.observe(pool.id, 1, "controller-a", fence, owner_project_id="service-project")
    with pytest.raises(journal.GenerationJournalError, match="unresolved_generation"):
        await _prepare(pool, fence=fence, generation=2)


async def test_conflicting_intent_key_project_and_ids_roll_back(environment_pool):
    pool = environment_pool
    prepared, fence = await _prepare(pool)
    for overrides in ({"intent_digest": "c" * 64}, {"owner_project_id": "other-project"},
                      {"idempotency_key": str(uuid4())},
                      {"generation": 2, "idempotency_key": prepared.idempotency_key}):
        with pytest.raises(journal.GenerationJournalError, match="identity_conflict"):
            await _prepare(pool, fence=fence, **overrides)
    assert await journal.mark_submitting(pool.id, 1, "controller-a", fence)
    await journal.attach_identifiers(pool.id, 1, "controller-a", fence, cluster_id=CLUSTER_ID, operation_id=OPERATION_ID)
    for identifiers in ({"cluster_id": OTHER_ID}, {"operation_id": OTHER_ID},
                        {"owner_project_id": "other-project"}):
        with pytest.raises(journal.GenerationJournalError, match="identity_conflict"):
            await journal.observe(pool.id, 1, "controller-a", fence,
                                   **({"owner_project_id": "service-project"} | identifiers))
    row = await journal.get_generation(pool.id, 1)
    assert (row.cluster_id, row.operation_id, row.owner_project_id) == (CLUSTER_ID, OPERATION_ID, "service-project")
    assert row.observed_at is None


async def test_prepared_has_no_observation_authority_and_raw_payloads_are_rejected(environment_pool):
    pool = environment_pool
    _, fence = await _prepare(pool)
    with pytest.raises(journal.GenerationJournalError, match="invalid_transition"):
        await journal.attach_identifiers(pool.id, 1, "controller-a", fence, cluster_id=CLUSTER_ID)
    for overrides in ({"intent_digest": '{"password":"do-not-store"}'},
                      {"owner_project_id": "Bearer do-not-store"}, {"idempotency_key": "do-not-store"}):
        with pytest.raises(ValueError):
            await _prepare(pool, fence=fence, **overrides)
    assert await journal.mark_submitting(pool.id, 1, "controller-a", fence)
    with pytest.raises(ValueError, match="invalid journal identifier"):
        await journal.attach_identifiers(pool.id, 1, "controller-a", fence, cluster_id="https://user:password@host")
    row = await journal.get_generation(pool.id, 1)
    assert row.cluster_id is None and row.operation_id is None
    assert set(ChatEnvironmentGeneration.__table__.columns.keys()) == {
        "deployment_id", "pool_name", "generation", "intent_digest", "idempotency_key", "owner_project_id",
        "state", "cluster_id", "operation_id", "submitting_fence", "submitted_at", "observed_at", "created_at", "updated_at",
    }


async def test_generation_migration_is_repeatable_and_enforces_identity_constraints():
    engine = create_async_engine(os.environ["DATABASE_URL"], pool_size=1, max_overflow=0)
    prefix = "gj_" + uuid4().hex[:10] + "_"

    def namespace(statement):
        statement = re.sub(r"\bchat_", prefix + "chat_", statement)
        return re.sub(r"\b(fk_|ck_)", lambda match: prefix + match.group(0), statement)

    migrations = load_manifest()
    baseline = next(item for item in migrations if item.logical_id == "016-agent-infrastructure")
    journal_migration = next(item for item in migrations if item.logical_id == "042-environment-generation-journal")
    pool_table = prefix + "chat_runtime_pools"
    environment_table = prefix + "chat_runtime_environments"
    generation_table = prefix + "chat_environment_generations"
    pool_id, key = str(uuid4()), str(uuid4())
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(namespace(_statements(MIGRATIONS / baseline.relative_path)[0]))
            for _ in range(2):
                for statement in _statements(MIGRATIONS / journal_migration.relative_path):
                    await connection.exec_driver_sql(namespace(statement))
            await connection.exec_driver_sql(f"""
                INSERT INTO {pool_table} (id,deployment_id,name,role,backend,cloud_profile_id,project_id,
                                          region_name,image_ref,profile_digest)
                VALUES (%s,'deployment','sandboxes','sandbox','nova','cloud','project','region','image',%s)
            """, (pool_id, "a" * 64))
            await connection.exec_driver_sql(f"""
                INSERT INTO {environment_table} (deployment_id,pool_name,pool_id)
                VALUES ('deployment','sandboxes',%s)
            """, (pool_id,))
            await connection.exec_driver_sql(f"""
                INSERT INTO {generation_table}
                    (deployment_id,pool_name,generation,intent_digest,idempotency_key,owner_project_id)
                VALUES ('deployment','sandboxes',1,%s,%s,'project')
            """, ("b" * 64, key))
        for number, duplicate_key, state in ((2, key, "prepared"), (1, str(uuid4()), "prepared"),
                                             (0, str(uuid4()), "prepared"), (2, str(uuid4()), "ready")):
            with pytest.raises(DBAPIError):
                async with engine.begin() as connection:
                    await connection.exec_driver_sql(f"""
                        INSERT INTO {generation_table}
                            (deployment_id,pool_name,generation,intent_digest,idempotency_key,owner_project_id,state)
                        VALUES ('deployment','sandboxes',%s,%s,%s,'project',%s)
                    """, (number, "b" * 64, duplicate_key, state))
    finally:
        async with engine.begin() as connection:
            for table in (generation_table, environment_table, pool_table):
                await connection.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
        await engine.dispose()


async def test_only_proven_unsent_exact_claim_can_be_deferred(environment_pool):
    pool = environment_pool
    prepared, fence = await _prepare(pool)
    assert not await journal.defer_unsubmitted(pool.id, 1, "controller-a", fence)
    assert await journal.mark_submitting(pool.id, 1, "controller-a", fence)
    assert await journal.defer_unsubmitted(pool.id, 1, "controller-a", fence)
    row = await journal.get_generation(pool.id, 1)
    assert (row.state, row.idempotency_key, row.submitted_at, row.submitting_fence) == (
        "prepared", prepared.idempotency_key, None, None,
    )
    assert await journal.mark_submitting(pool.id, 1, "controller-a", fence)
    await journal.mark_unknown(pool.id, 1, "controller-a", fence)
    assert not await journal.defer_unsubmitted(pool.id, 1, "controller-a", fence)
    await _expire(pool)
    _, next_fence = await store.claim_pool_lease(pool.id, "controller-b", 30)
    with pytest.raises(journal.GenerationJournalError, match="pool_lease_lost"):
        await journal.defer_unsubmitted(pool.id, 1, "controller-a", fence)
    assert not await journal.defer_unsubmitted(pool.id, 1, "controller-b", next_fence)
    assert (await journal.get_generation(pool.id, 1)).state == "unknown"
