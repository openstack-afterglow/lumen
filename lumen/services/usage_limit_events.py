"""Usage limit notices: who came close to a credit limit, and who reached it.

Nothing here runs in a model request. A worker looks at the owners, keys and paying domains that
``chat_usage_rates`` saw since the last scan, compares the same ``LimitStatus`` numbers the reservation check
uses, and stores one event per limit, period, threshold and recipient. However many calls were refused, they
are one group in the scan. A lease in ``usage_limit_scan`` lets one worker scan at a time; the unique key
decides even if two ever did.

Reserving a call needs headroom for its upper bound, so ``used`` often stops just short of the limit while every
call is refused. A refusal therefore counts as reaching the limit once 80% is used. The limit with the least
room left is the one that refused.

Afterglow collects the events, finds the person's address and language, and delivers them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import case, delete, func, or_, select, text, update
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.exc import SQLAlchemyError

from lumen.db import get_session_factory, is_db_available
from lumen.models.chat_db import ChatApiKey
from lumen.models.usage_limits import UsageLimitEvent, UsageLimitScan
from lumen.models.usage_rates import ChatUsageRate
from lumen.services import credit, limits_view, quota_policy, usage_rates
from lumen.services.durable_runs.budgets import retry_deadlocks
from lumen.services.limits import LimitStatus, iso
from lumen.services.quota_periods import month_start

NEAR, REACHED = 80, 100
MAX_PAGE = 100
RETENTION = timedelta(days=90)

_SCAN_ID = 1
_INTERVAL = timedelta(seconds=30)
_LEASE = timedelta(minutes=5)
_TIMEOUT_SECONDS = 240
# Rates are written about a second after a call; the overlap also covers a slow or retried write.
_OVERLAP = timedelta(minutes=2)
# An event Afterglow could not collect for this long is old news.
_DELIVERY_WINDOW = timedelta(days=7)


@dataclass(frozen=True)
class Limit:
    """One ceiling with the owner its notices are about."""

    subject_id: str
    status: LimitStatus
    user_id: str | None = None
    domain_id: str | None = None

    @property
    def ref(self) -> tuple[str, str]:
        return self.status.kind, self.subject_id


@dataclass(frozen=True)
class Caller:
    user_id: str | None
    domain_id: str | None
    api_key_id: int | None
    refused: bool


def _naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


def _now() -> datetime:
    return _naive(datetime.now(UTC))


def _share(status: LimitStatus) -> Decimal | None:
    """Used part of the limit; ``None`` when there is no limit to reach."""
    if status.limit is None or not status.active:
        return None
    return status.used / status.limit if status.limit > 0 else Decimal(1)


def threshold(status: LimitStatus, *, refused: bool) -> int | None:
    share = _share(status)
    if share is None or share * 100 < NEAR:
        return None
    return REACHED if refused or share >= 1 else NEAR


def refusing(limits: Iterable[Limit]) -> tuple[str, str] | None:
    """The limit that turned a call away: the one with the least room left."""
    finite = [item for item in limits if _share(item.status) is not None]
    if not finite:
        return None
    return min(finite, key=lambda item: item.status.limit - item.status.used - item.status.reserved).ref


def period_start(status: LimitStatus) -> date:
    if status.resets_at is None:
        return month_start().date()  # A prepaid balance has no reset; its use is counted per month.
    if status.kind.endswith("_weekly"):
        return (status.resets_at - timedelta(days=7)).date()
    return month_start(status.resets_at - timedelta(days=1)).date()


# ── Scanning ─────────────────────────────────────────────────────────────────
async def _write(factory, change):
    """One short transaction that sees what another worker has just committed, repeated on a lock conflict."""
    async def transaction():
        async with factory() as session, session.begin():
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            return await change(session)

    return await retry_deadlocks(transaction)


async def _claim(factory, now: datetime) -> tuple[datetime, datetime] | None:
    """Take the scan lease; returns it with the position to continue from."""
    lease = now + _LEASE
    scan_row = UsageLimitScan

    async def take(session):
        row = (await session.execute(
            select(scan_row.lease_until, scan_row.scanned_until).where(scan_row.id == _SCAN_ID)
        )).one_or_none()
        if row is not None and row.lease_until > now:
            return None
        if row is None:
            await session.execute(insert(scan_row).values(
                id=_SCAN_ID, lease_until=now, scanned_until=now,
            ).on_duplicate_key_update(id=scan_row.id))
        taken = await session.execute(
            update(scan_row).where(scan_row.id == _SCAN_ID, scan_row.lease_until <= now).values(lease_until=lease)
        )
        if taken.rowcount != 1:
            return None
        return lease, row.scanned_until if row is not None else now

    return await _write(factory, take)


async def _callers(session, since: datetime) -> list[Caller]:
    rate = ChatUsageRate
    refused = func.max(case((rate.outcome == usage_rates.LUMEN_LIMITED, 1), else_=0))
    first = datetime(since.year, since.month, since.day, since.hour, since.minute)
    rows = await session.execute(
        select(rate.user_id, rate.payer_domain_id, rate.api_key_id, refused)
        .where(rate.grain == "minute", rate.bucket_start >= first)
        .group_by(rate.user_id, rate.payer_domain_id, rate.api_key_id)
    )
    return [Caller(user or None, domain or None, key or None, bool(limited)) for user, domain, key, limited in rows]


class _Limits:
    """Each owner, key and pool is read once per scan."""

    def __init__(self, factory) -> None:
        self._factory = factory
        self._seen: dict[tuple, list[Limit]] = {}

    async def _once(self, key: tuple, read) -> list[Limit]:
        if key not in self._seen:
            async with self._factory() as session:
                self._seen[key] = await read(session)
        return self._seen[key]

    async def user(self, user_id: str) -> list[Limit]:
        async def read(session):
            statuses, _ = await limits_view.user_statuses(session, user_id)
            return [Limit(user_id, status, user_id=user_id) for status in statuses]

        return await self._once(("user", user_id), read)

    async def pool(self, domain_id: str) -> list[Limit]:
        async def read(session):
            status = await limits_view.pool_status(session, domain_id)
            return [Limit(domain_id, status, domain_id=domain_id)] if status is not None else []

        return await self._once(("pool", domain_id), read)

    async def key(self, api_key_id: int) -> list[Limit]:
        async def read(session):
            key = await session.get(ChatApiKey, api_key_id)
            if key is None or not key.is_active or key.revoked_at is not None:
                return []
            if key.owner_domain_id is not None:
                statuses = await limits_view.service_key_statuses(session, key)
            else:
                # A limit the key only inherits is its owner's limit, which has its own notice.
                own = {"api_key_monthly": (key.owner_monthly_credit_limit, key.admin_monthly_credit_limit),
                       "api_key_weekly": (key.owner_weekly_credit_limit,)}
                system = await quota_policy.get_system_quota(session, key.owner_user_id)
                statuses = [status for status in await limits_view.personal_key_statuses(session, key, system)
                            if any(value is not None for value in own[status.kind])]
            return [Limit(str(key.id), status.named(key.name or key.key_prefix), user_id=key.owner_user_id,
                          domain_id=key.owner_domain_id) for status in statuses]

        return await self._once(("key", api_key_id), read)

    async def of(self, caller: Caller) -> list[Limit]:
        """Every ceiling the reservation check applies to this caller."""
        found: list[Limit] = []
        if caller.domain_id is not None:
            found += await self.pool(caller.domain_id)
        if caller.user_id is not None:
            found += [item for item in await self.user(caller.user_id)
                      if caller.domain_id is None or item.status.kind != "user_weekly"]
        if caller.api_key_id is not None:
            found += await self.key(caller.api_key_id)
        return found

    def all(self) -> list[Limit]:
        return [item for found in self._seen.values() for item in found]


def _event(limit: Limit, level: int, *, recipient: str, numbers: bool) -> dict:
    status = limit.status
    return {
        "kind": status.kind, "subject_id": limit.subject_id, "period_start": period_start(status),
        "threshold": level, "recipient_user_id": recipient, "domain_id": limit.domain_id,
        "label": (status.label or "")[:100] or None,
        "used_credits": status.used if numbers else None, "limit_credits": status.limit if numbers else None,
        "resets_at": _naive(status.resets_at) if status.resets_at is not None else None, "created_at": _now(),
    }


async def _store(factory, event: dict) -> bool:
    """Store an event unless this period already has it, or already has the stronger one."""
    row = UsageLimitEvent
    same_limit = [getattr(row, name) == event[name]
                  for name in ("kind", "subject_id", "period_start", "recipient_user_id")]

    async def add(session):
        known = await session.scalar(select(func.max(row.threshold)).where(*same_limit))
        if known is not None and known >= event["threshold"]:
            return False
        await session.execute(insert(row).values(event).on_duplicate_key_update(kind=row.kind))
        return True

    return await _write(factory, add)


async def _evaluate(factory, since: datetime) -> int:
    async with factory() as session:
        callers = await _callers(session, since)
    limits, refused = _Limits(factory), set()
    for caller in callers:
        found = await limits.of(caller)
        if caller.refused and (ref := refusing(found)) is not None:
            refused.add(ref)
    created = 0
    for limit in limits.all():
        level = threshold(limit.status, refused=limit.ref in refused)
        if level is None:
            continue
        events = [_event(limit, level, recipient=limit.user_id or "", numbers=True)]
        if limit.status.kind == "domain_monthly":
            # Members who used the pool are told as well, without its numbers.
            members = {caller.user_id for caller in callers if caller.domain_id == limit.domain_id and caller.user_id}
            events += [_event(limit, level, recipient=user_id, numbers=False) for user_id in sorted(members)]
        for event in events:
            created += await _store(factory, event)
    return created


async def scan() -> int:
    """Evaluate recent callers if no other worker did so in the last interval; returns the new events."""
    factory = get_session_factory()
    if factory is None or not is_db_available():
        return 0
    now = _now()
    claimed = await _claim(factory, now)
    if claimed is None:
        return 0
    lease, position = claimed
    async with asyncio.timeout(_TIMEOUT_SECONDS):
        created = await _evaluate(factory, max(position - _OVERLAP, now - usage_rates.MINUTE_RETENTION))
    # A failed scan keeps its position; the next one starts there once the lease has run out.
    async with factory() as session, session.begin():
        await session.execute(update(UsageLimitScan).where(
            UsageLimitScan.id == _SCAN_ID, UsageLimitScan.lease_until == lease,
        ).values(lease_until=now + _INTERVAL, scanned_until=now))
    return created


async def purge_expired() -> int:
    factory = get_session_factory()
    if factory is None or not is_db_available():
        return 0
    async with factory() as session, session.begin():
        return (await session.execute(
            delete(UsageLimitEvent).where(UsageLimitEvent.created_at < _now() - RETENTION)
        )).rowcount


# ── Delivery to Afterglow ────────────────────────────────────────────────────
def _public(row: UsageLimitEvent) -> dict:
    def number(value: Decimal | None) -> str | None:
        return format(value, "f") if value is not None else None

    return {
        "id": row.id, "kind": row.kind, "threshold": row.threshold,
        # The same for managers and members, so a manager who also used the pool is told once.
        "dedupe_key": f"{row.kind}:{row.subject_id}:{row.period_start.isoformat()}:{row.threshold}",
        "audience": "user" if row.recipient_user_id else "domain_managers",
        "user_id": row.recipient_user_id or None, "domain_id": row.domain_id, "label": row.label,
        "used": number(row.used_credits), "limit": number(row.limit_credits),
        "resets_at": iso(row.resets_at), "created_at": iso(row.created_at),
    }


async def pending(limit: int = MAX_PAGE) -> list[dict]:
    """Unconfirmed events whose period has not ended, oldest first."""
    now, row = _now(), UsageLimitEvent
    try:
        async with credit._require_db()() as session:
            rows = (await session.execute(select(row).where(
                row.acknowledged_at.is_(None), row.created_at >= now - _DELIVERY_WINDOW,
                or_(row.resets_at.is_(None), row.resets_at > now),
            ).order_by(row.id).limit(limit))).scalars().all()
            return [_public(item) for item in rows]
    except SQLAlchemyError as exc:
        raise credit.ChatStorageUnavailable("chat DB 오류") from exc


async def acknowledge(ids: Sequence[int]) -> None:
    row = UsageLimitEvent
    try:
        async with credit._require_db()() as session, session.begin():
            await session.execute(update(row).where(row.id.in_(ids), row.acknowledged_at.is_(None))
                                  .values(acknowledged_at=_now()))
    except SQLAlchemyError as exc:
        raise credit.ChatStorageUnavailable("chat DB 오류") from exc
