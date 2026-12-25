"""Fenced, non-secret Drover create journal; no function here performs network I/O.

Lock order is runtime pool -> environment -> generation. Pure DB transactions use
READ COMMITTED and bounded MariaDB conflict retries. SQL pool owner/fence/expiry
remain authoritative; the environment fence only records that authority.

A true ``mark_submitting`` result grants one initial attempt, not a replay. The
controller must separately check Redis assignment and hold the pool row lock
across an external effect, settling all I/O before releasing its SQL lease. A
crash after the claim is uncertain even if no request actually reached Drover.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import TypeVar
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lumen.models.chat_infrastructure import (
    ChatEnvironmentGeneration,
    ChatRuntimeEnvironment,
    ChatRuntimePool,
    ChatRuntimeResource,
)
from lumen.services import worker_routing
from lumen.services.durable_runs.budgets import retry_deadlocks
from lumen.services.infrastructure import store

T = TypeVar("T")


class GenerationJournalError(RuntimeError):
    """A fixed non-secret code, never a provider response or arbitrary message."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _generation(value: int) -> None:
    if type(value) is not int or not 1 <= value <= 2_147_483_647:
        raise ValueError("invalid environment generation")


def _identifier(value: str, *, maximum: int = 190) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", value) or len(value) > maximum:
        raise ValueError("invalid journal identifier")


def _key(value: str) -> str:
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise ValueError("invalid journal idempotency key") from None
    if str(parsed) != value:
        raise ValueError("invalid journal idempotency key")
    return value


async def _locked_environment(
    session: AsyncSession, pool_id: str, owner: str, fence: int, *, create: bool = False,
) -> tuple[ChatRuntimePool, ChatRuntimeEnvironment]:
    await worker_routing.use_read_committed(session)
    pool = await session.scalar(select(ChatRuntimePool).where(ChatRuntimePool.id == pool_id)
                                .with_for_update().execution_options(populate_existing=True))
    if not store._owns(pool, owner, fence):
        raise GenerationJournalError("pool_lease_lost")
    managed_names = store._managed_pool_names(store.get_settings().runtime_config)
    if (((not pool.enabled or pool.name in managed_names) and not store.managed_pool_pending(pool))
            or pool.role != "sandbox" or pool.backend != "kubernetes"):
        raise GenerationJournalError("pool_unavailable")
    if pool.name in managed_names:
        if pool.cluster_profile_id is not None or pool.namespace is not None:
            raise GenerationJournalError("static_pool_drain_required")
        # The pool lock serializes every sandbox insertion and lifecycle change.
        remaining = await session.scalar(select(ChatRuntimeResource.id).where(
            ChatRuntimeResource.pool_id == pool.id,
            ChatRuntimeResource.observed_state != "deleted",
        ).limit(1))
        if remaining is not None:
            raise GenerationJournalError("static_pool_drain_required")
    environment = await session.scalar(select(ChatRuntimeEnvironment).where(
        ChatRuntimeEnvironment.deployment_id == pool.deployment_id,
        ChatRuntimeEnvironment.pool_name == pool.name,
    ).with_for_update().execution_options(populate_existing=True))
    if environment is None:
        if not create:
            raise GenerationJournalError("generation_missing")
        environment = ChatRuntimeEnvironment(
            deployment_id=pool.deployment_id, pool_name=pool.name, pool_id=pool.id, owner_fence=fence,
        )
        session.add(environment)
        # Persist the composite FK parent before inserting a generation.
        await session.flush()
    if environment.pool_id != pool.id or environment.owner_fence > fence:
        raise GenerationJournalError("pool_lease_lost")
    environment.owner_fence = fence
    return pool, environment


async def _locked_generation(session: AsyncSession, pool: ChatRuntimePool, generation: int) -> ChatEnvironmentGeneration:
    row = await session.scalar(select(ChatEnvironmentGeneration).where(
        ChatEnvironmentGeneration.deployment_id == pool.deployment_id,
        ChatEnvironmentGeneration.pool_name == pool.name,
        ChatEnvironmentGeneration.generation == generation,
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise GenerationJournalError("generation_missing")
    return row


async def _change(  # noqa: UP047 -- Python 3.11 is supported.
    pool_id: str, generation: int, owner: str, fence: int,
    change: Callable[[ChatEnvironmentGeneration], T],
) -> T:
    _generation(generation)

    async def transaction() -> T:
        async with store._factory()() as session, session.begin():
            pool, _ = await _locked_environment(session, pool_id, owner, fence)
            row = await _locked_generation(session, pool, generation)
            result = change(row)
            await session.flush()
            return result

    return await retry_deadlocks(transaction)


async def prepare(
    pool_id: str, owner: str, fence: int, *, generation: int, intent_digest: str,
    owner_project_id: str, idempotency_key: str | None = None,
) -> ChatEnvironmentGeneration:
    """Commit identity before I/O; equal repeats return the same durable UUID.

    Only the digest is stored. The caller must retain/reconstruct the exact
    canonical non-secret request. An unresolved candidate blocks a newer one.
    A prior-fence submitting row becomes unknown on recovery, never prepared.
    """
    _generation(generation)
    if not isinstance(intent_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", intent_digest):
        raise ValueError("invalid canonical intent digest")
    _identifier(owner_project_id, maximum=64)
    requested_key = _key(idempotency_key) if idempotency_key is not None else None
    new_key = requested_key or str(uuid4())

    async def transaction() -> ChatEnvironmentGeneration:
        async with store._factory()() as session, session.begin():
            pool, _ = await _locked_environment(session, pool_id, owner, fence, create=True)
            rows = list((await session.scalars(select(ChatEnvironmentGeneration).where(
                ChatEnvironmentGeneration.deployment_id == pool.deployment_id,
                ChatEnvironmentGeneration.pool_name == pool.name,
            ).order_by(ChatEnvironmentGeneration.generation).with_for_update()
              .execution_options(populate_existing=True))).all())
            for row in rows:
                if row.generation == generation:
                    if (row.intent_digest != intent_digest or row.owner_project_id != owner_project_id
                            or requested_key is not None and row.idempotency_key != requested_key):
                        raise GenerationJournalError("identity_conflict")
                    if row.state == "submitting" and row.submitting_fence != fence:
                        row.state = "unknown"
                    await session.flush()
                    return row
            if any(row.idempotency_key == new_key for row in rows):
                raise GenerationJournalError("identity_conflict")
            if any(row.state not in {"active", "draining", "deleted"} for row in rows):
                raise GenerationJournalError("unresolved_generation")
            if rows and generation <= rows[-1].generation:
                raise GenerationJournalError("identity_conflict")
            row = ChatEnvironmentGeneration(
                deployment_id=pool.deployment_id, pool_name=pool.name, generation=generation,
                intent_digest=intent_digest, idempotency_key=new_key, owner_project_id=owner_project_id,
                state="prepared",
            )
            session.add(row)
            await session.flush()
            return row

    return await retry_deadlocks(transaction)


async def mark_submitting(pool_id: str, generation: int, owner: str, fence: int) -> bool:
    """Exactly one prepared -> submitting winner; every later call returns false."""
    def change(row: ChatEnvironmentGeneration) -> bool:
        if row.state == "submitting" and row.submitting_fence != fence:
            row.state = "unknown"
        if row.state != "prepared" or row.submitted_at is not None:
            return False
        row.state = "submitting"
        row.submitting_fence = fence
        row.submitted_at = store._now()
        return True

    return await _change(pool_id, generation, owner, fence, change)


async def defer_unsubmitted(pool_id: str, generation: int, owner: str, fence: int) -> bool:
    """Release an exact claim only when the caller proves no create POST started.

    This must never handle OutcomeUnknown, cancellation, transport errors after
    submission, or an arbitrary exception. The identity/key remain unchanged.
    """
    def change(row: ChatEnvironmentGeneration) -> bool:
        if (row.state != "submitting" or row.submitting_fence != fence
                or row.cluster_id is not None or row.operation_id is not None):
            return False
        row.state = "prepared"
        row.submitting_fence = None
        row.submitted_at = None
        return True

    return await _change(pool_id, generation, owner, fence, change)


def _attach(row: ChatEnvironmentGeneration, cluster_id: str | None, operation_id: str | None) -> None:
    for field, value in (("cluster_id", cluster_id), ("operation_id", operation_id)):
        if value is None:
            continue
        try:
            _key(value)
        except ValueError:
            raise ValueError("invalid journal identifier") from None
        existing = getattr(row, field)
        if existing is not None and existing != value:
            raise GenerationJournalError("identity_conflict")
        setattr(row, field, value)


async def attach_identifiers(
    pool_id: str, generation: int, owner: str, fence: int, *,
    cluster_id: str | None = None, operation_id: str | None = None,
) -> ChatEnvironmentGeneration:
    """Record IDs before progress; observing means known identity, not readiness."""
    if cluster_id is None and operation_id is None:
        raise ValueError("journal identifier required")

    def change(row: ChatEnvironmentGeneration) -> ChatEnvironmentGeneration:
        if row.state not in {"submitting", "unknown", "observing"}:
            raise GenerationJournalError("invalid_transition")
        _attach(row, cluster_id, operation_id)
        row.state = "observing"
        return row

    return await _change(pool_id, generation, owner, fence, change)


async def mark_unknown(pool_id: str, generation: int, owner: str, fence: int) -> ChatEnvironmentGeneration:
    """Quarantine uncertain I/O while retaining every identity and submission fence."""
    def change(row: ChatEnvironmentGeneration) -> ChatEnvironmentGeneration:
        if row.state not in {"submitting", "observing", "unknown"}:
            raise GenerationJournalError("invalid_transition")
        row.state = "unknown"
        return row

    return await _change(pool_id, generation, owner, fence, change)


async def observe(
    pool_id: str, generation: int, owner: str, fence: int, *, owner_project_id: str,
    cluster_id: str | None = None, operation_id: str | None = None, state: str = "observing",
) -> ChatEnvironmentGeneration:
    """Persist exact-project observations, never infer ownership from a cluster name.

    The caller verifies Drover provenance and maps provider ERROR to failed.
    Observation cannot qualify/activate a generation or authorize a new create.
    Missing operations and uncertain ownership remain unknown via mark_unknown.
    """
    _identifier(owner_project_id, maximum=64)
    if state not in {"observing", "failed"}:
        raise ValueError("invalid journal observation state")

    def change(row: ChatEnvironmentGeneration) -> ChatEnvironmentGeneration:
        if row.owner_project_id != owner_project_id:
            raise GenerationJournalError("identity_conflict")
        if row.state not in {"submitting", "observing", "unknown", "failed"}:
            raise GenerationJournalError("invalid_transition")
        if row.state == "failed" and state != "failed":
            raise GenerationJournalError("invalid_transition")
        _attach(row, cluster_id, operation_id)
        if row.cluster_id is None and row.operation_id is None:
            raise GenerationJournalError("identity_missing")
        row.state = state
        row.observed_at = store._now()
        return row

    return await _change(pool_id, generation, owner, fence, change)


async def get_generation(pool_id: str, generation: int) -> ChatEnvironmentGeneration | None:
    """Read identity without granting write or external-effect authority."""
    _generation(generation)
    async with store._factory()() as session:
        return await session.scalar(select(ChatEnvironmentGeneration).join(
            ChatRuntimeEnvironment,
            (ChatEnvironmentGeneration.deployment_id == ChatRuntimeEnvironment.deployment_id)
            & (ChatEnvironmentGeneration.pool_name == ChatRuntimeEnvironment.pool_name),
        ).where(ChatRuntimeEnvironment.pool_id == pool_id, ChatEnvironmentGeneration.generation == generation))
