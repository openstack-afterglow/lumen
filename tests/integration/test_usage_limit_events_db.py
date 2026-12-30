"""Real MariaDB contract for usage limit notices: once per limit, threshold and period, and pool numbers stay private."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from lumen.db import close_db, get_session_factory, init_db
from lumen.models.billing import DomainCreditPool
from lumen.models.chat_db import ChatApiKey, UserWallet
from lumen.models.usage_limits import UsageLimitEvent, UsageLimitScan
from lumen.models.usage_rates import ChatUsageRate
from lumen.services import credit, domain_credit, usage_limit_events, usage_rates

pytestmark = pytest.mark.integration


@pytest.fixture
async def scope():
    init_db(os.environ["DATABASE_URL"], pool_size=8, max_overflow=0)
    factory, nonce = get_session_factory(), uuid4().hex[:12]
    owner = SimpleNamespace(factory=factory, me=f"tarsus-me-{nonce}", member=f"tarsus-member-{nonce}",
                            domain=f"tarsus-dom-{nonce}")
    async with factory() as session, session.begin():
        await session.execute(delete(UsageLimitScan))
        session.add(UserWallet(user_id=owner.me, max_quota_monthly=Decimal(100),
                               quota_period_start=domain_credit.current_period()))
        session.add(DomainCreditPool(domain_id=owner.domain, balance_credits=Decimal(1000),
                                     manager_monthly_limit_credits=Decimal(50), is_active=True,
                                     period_start=domain_credit.current_period()))
        personal = ChatApiKey(owner_user_id=owner.me, owner_project_id="p", name="CLI", key_prefix="fixture",
                              key_hash=uuid4().hex * 2, scopes=["models:read"], owner_monthly_credit_limit=Decimal(10))
        service = ChatApiKey(owner_domain_id=owner.domain, key_kind="service", created_by_user_id=owner.me,
                             name="batch", key_prefix="fixture", key_hash=uuid4().hex * 2, scopes=["models:read"],
                             owner_weekly_credit_limit=Decimal(5))
        session.add_all([personal, service])
        await session.flush()
        owner.key, owner.service = personal.id, service.id
    try:
        yield owner
    finally:
        async with factory() as session, session.begin():
            people, keys = [owner.me, owner.member], [owner.key, owner.service]
            subjects = [*people, owner.domain, *map(str, keys)]
            for entity, predicate in (
                (UsageLimitEvent, UsageLimitEvent.subject_id.in_(subjects)), (UsageLimitScan, UsageLimitScan.id == 1),
                (ChatUsageRate, ChatUsageRate.user_id.in_(people) | ChatUsageRate.api_key_id.in_(keys)),
                (ChatApiKey, ChatApiKey.id.in_(keys)), (UserWallet, UserWallet.user_id.in_(people)),
                (DomainCreditPool, DomainCreditPool.domain_id == owner.domain),
            ):
                await session.execute(delete(entity).where(predicate))
        await close_db()


async def _called(scope, *, user=None, domain="", key=0, outcome="success", requests=1, ago=0) -> None:
    now = usage_limit_events._now() - timedelta(minutes=ago)
    await usage_rates._write([{
        "grain": "minute", "bucket_start": datetime(now.year, now.month, now.day, now.hour, now.minute),
        "user_id": scope.me if user is None else user, "payer_domain_id": domain, "project_id": "", "api_key_id": key,
        "model_name": "m", "source": "api", "outcome": outcome, "requests": requests, "input_tokens": 0,
        "cached_input_tokens": 0, "output_tokens": 0}])


async def _spend(scope, used, *, limit=None) -> None:
    values = {"used_quota_this_month": Decimal(used)}
    if limit is not None:
        values["max_quota_monthly"] = Decimal(limit)
    async with scope.factory() as session, session.begin():
        await session.execute(update(UserWallet).where(UserWallet.user_id == scope.me).values(**values))


async def _use_pool(scope, used) -> None:
    async with scope.factory() as session, session.begin():
        await session.execute(update(DomainCreditPool).where(DomainCreditPool.domain_id == scope.domain)
                              .values(monthly_used_credits=Decimal(used)))


async def _scan(scope) -> int:
    """Scan now, as if the interval had passed."""
    async with scope.factory() as session, session.begin():
        await session.execute(update(UsageLimitScan).values(lease_until=datetime(2000, 1, 1)))
    return await usage_limit_events.scan()


async def _events(scope) -> list[tuple]:
    ours = {scope.me, scope.domain, str(scope.key), str(scope.service)}
    async with scope.factory() as session:
        rows = (await session.scalars(select(UsageLimitEvent).order_by(UsageLimitEvent.id))).all()
    return [(row.kind, row.threshold, row.recipient_user_id, row.used_credits, row.limit_credits)
            for row in rows if row.subject_id in ours]


async def test_each_threshold_is_noticed_once_however_many_calls_are_refused(scope):
    await _called(scope)
    await _spend(scope, 79)
    assert await _scan(scope) == 0
    await _spend(scope, 85)
    assert [await _scan(scope), await _scan(scope)] == [1, 0]
    await _called(scope, outcome="lumen_limited", requests=8_000)
    assert [await _scan(scope), await _scan(scope)] == [1, 0]
    await _spend(scope, 120)
    assert await _scan(scope) == 0
    assert await _events(scope) == [("user_monthly", 80, scope.me, Decimal(85), Decimal(100)),
                                    ("user_monthly", 100, scope.me, Decimal(85), Decimal(100))]


async def test_a_jump_past_both_thresholds_is_one_notice(scope):
    await _called(scope)
    await _spend(scope, 100)
    assert await _scan(scope) == 1
    await _spend(scope, 90)
    assert await _scan(scope) == 0
    assert [event[1] for event in await _events(scope)] == [100]


async def test_concurrent_workers_create_one_notice(scope):
    await _called(scope)
    await _spend(scope, 85)
    assert sum(await asyncio.gather(*(usage_limit_events.scan() for _ in range(6)))) == 1
    # Even two evaluations at once, as after a lost lease, end in one row.
    await _spend(scope, 100)
    since = usage_limit_events._now() - timedelta(minutes=2)
    await asyncio.gather(*(usage_limit_events._evaluate(scope.factory, since) for _ in range(4)))
    assert [event[1] for event in await _events(scope)] == [80, 100]


async def test_a_failed_scan_is_repeated_from_its_position(scope, monkeypatch):
    assert await usage_limit_events.scan() == 0
    async with scope.factory() as session, session.begin():
        old = usage_limit_events._now() - timedelta(hours=3)
        await session.execute(update(UsageLimitScan).values(scanned_until=old))
    await _called(scope, ago=90)
    await _spend(scope, 85)
    evaluate = usage_limit_events._evaluate

    async def broken(*_arguments):
        raise ConnectionError("db down")

    monkeypatch.setattr(usage_limit_events, "_evaluate", broken)
    with pytest.raises(ConnectionError):
        await _scan(scope)
    assert await usage_limit_events.scan() == 0  # The lease of the failed scan still holds.
    monkeypatch.setattr(usage_limit_events, "_evaluate", evaluate)
    assert await _scan(scope) == 1


async def test_an_inherited_key_limit_is_not_noticed_twice(scope):
    async with scope.factory() as session, session.begin():
        await session.execute(update(ChatApiKey).where(ChatApiKey.id == scope.key)
                              .values(owner_monthly_credit_limit=None))
    await _called(scope, key=scope.key)
    await _spend(scope, 85)
    assert await _scan(scope) == 1
    assert [event[0] for event in await _events(scope)] == ["user_monthly"]


async def test_key_limits_reach_the_owner_or_the_managers(scope, monkeypatch):
    spent = {scope.key: Decimal(9), scope.service: Decimal(5)}

    async def ledger(_session, *, api_key_id=None, **_filters):
        return spent.get(api_key_id, Decimal(0))

    monkeypatch.setattr(credit, "_ledger_credited_since", ledger)
    await _called(scope, key=scope.key)
    await _called(scope, user="", domain=scope.domain, key=scope.service)
    assert await _scan(scope) == 2
    assert sorted(await _events(scope)) == [("api_key_monthly", 80, scope.me, Decimal(9), Decimal(10)),
                                            ("api_key_weekly", 100, "", Decimal(5), Decimal(5))]
    listed = {event["kind"]: event for event in await usage_limit_events.pending()}
    assert (listed["api_key_weekly"]["audience"], listed["api_key_weekly"]["domain_id"]) == ("domain_managers",
                                                                                            scope.domain)
    assert listed["api_key_weekly"]["label"] == "batch"


async def test_pool_numbers_go_to_managers_only(scope):
    await _use_pool(scope, 45)
    await _called(scope, user=scope.member, domain=scope.domain)
    assert await _scan(scope) == 2
    assert await _events(scope) == [("domain_monthly", 80, "", Decimal(45), Decimal(50)),
                                    ("domain_monthly", 80, scope.member, None, None)]
    # A member who first uses the pool later is told then; nobody is told twice.
    await _called(scope, user=scope.me, domain=scope.domain)
    assert await _scan(scope) == 1
    listed = [event for event in await usage_limit_events.pending() if event["domain_id"] == scope.domain]
    assert len({event["dedupe_key"] for event in listed}) == 1
    for event in listed:
        assert (event["used"] is None and event["limit"] is None) == (event["audience"] == "user")


async def test_confirmed_ended_and_old_events_are_not_listed(scope):
    await _called(scope)
    await _spend(scope, 85)
    await _scan(scope)

    async def mine():
        return [event["id"] for event in await usage_limit_events.pending() if event["user_id"] == scope.me]

    async def change(**values):
        async with scope.factory() as session, session.begin():
            await session.execute(update(UsageLimitEvent).where(UsageLimitEvent.id == ident).values(**values))

    [ident] = await mine()
    now = usage_limit_events._now()
    for hidden, visible in (({"resets_at": now - timedelta(minutes=1)}, {"resets_at": None}),
                            ({"created_at": now - timedelta(days=8)}, {"created_at": now})):
        await change(**hidden)
        assert await mine() == []
        await change(**visible)
        assert await mine() == [ident]
    await usage_limit_events.acknowledge([ident])
    await usage_limit_events.acknowledge([ident])
    assert await mine() == []
    assert await _scan(scope) == 0
    await change(created_at=now - timedelta(days=91))
    assert await usage_limit_events.purge_expired() >= 1
