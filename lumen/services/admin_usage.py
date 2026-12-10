"""Administrator user and domain usage statistics over the ``chat_usage_logs`` ledger.

Both views answer "who used how much in this period" without asking the administrator to pick a
domain first: the user view ranks every user (and every service key, which the ledger records as the
actor ``lumen:key:<id>``) and carries the quota that governs each user, the domain view ranks the
domains and carries their prepaid pool. ``source="system"`` rows (titles and other system-paid work)
are excluded: these are user-attributable usage views.

Unlike the dashboard aggregates in ``stats``, storage failures raise ``ChatStorageUnavailable``: the user
view is also where limits are edited, so an empty list must never mean "storage is down".
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import case, func, select
from sqlalchemy.exc import OperationalError

from lumen.db import mark_db_unhealthy
from lumen.models.billing import DomainCreditPool
from lumen.models.chat_db import ChatApiKey, ChatUsageLog
from lumen.services import credit, domain_credit, quota_policy
from lumen.services.quota_periods import month_start

PERIODS = ("month", "7d", "30d", "90d")
SORTS = ("cost", "tokens", "requests")
Period = Literal["month", "7d", "30d", "90d"]
Sort = Literal["cost", "tokens", "requests"]

_PERIOD_DAYS = {"7d": 7, "30d": 30, "90d": 90}
SERVICE_KEY_PREFIX = "lumen:key:"


def period_since(period: str, now: datetime | None = None) -> tuple[str, datetime]:
    """Normalize a period key and return its inclusive lower bound; ``month`` is the quota month."""
    now = now or datetime.now(UTC)
    if period in _PERIOD_DAYS:
        return period, now - timedelta(days=_PERIOD_DAYS[period])
    return "month", month_start(now)


def _service_key_id(user_id: str | None) -> int | None:
    if not user_id or not user_id.startswith(SERVICE_KEY_PREFIX):
        return None
    suffix = user_id[len(SERVICE_KEY_PREFIX) :]
    return int(suffix) if suffix.isascii() and suffix.isdecimal() else None


def _credited_by_domain_pool():
    return func.coalesce(
        func.sum(case((ChatUsageLog.payer_domain_id.is_not(None), ChatUsageLog.credited_cost), else_=Decimal("0"))),
        Decimal("0"),
    )


def _conditions(since: datetime, domain_id: str | None):
    conds = [ChatUsageLog.created_at >= since, ChatUsageLog.source != "system"]
    if domain_id is not None:
        conds.append(ChatUsageLog.domain_id == domain_id)
    return conds


def _volume(prompt, completion, requests, credited, raw, pool) -> dict:
    prompt_tokens = int(prompt or 0)
    completion_tokens = int(completion or 0)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "request_count": int(requests or 0),
        "credited_cost": float(credited or 0),
        "raw_cost": float(raw or 0),
        "domain_credited_cost": float(pool or 0),
    }


_SORT_COLUMN = {
    "cost": lambda: func.sum(ChatUsageLog.credited_cost),
    "tokens": lambda: func.sum(ChatUsageLog.prompt_tokens + ChatUsageLog.completion_tokens),
    "requests": lambda: func.count(ChatUsageLog.id),
}


async def user_usage(
    *,
    period: str = "month",
    domain_id: str | None = None,
    sort: str = "cost",
    limit: int = 25,
    offset: int = 0,
) -> dict:
    """Top users (and service keys) for the period with their quota; ``has_more`` pages by offset."""
    period, since = period_since(period)
    conds = _conditions(since, domain_id)
    order = _SORT_COLUMN.get(sort, _SORT_COLUMN["cost"])()
    factory = credit._require_db()
    try:
        async with factory() as session:
            totals = (
                await session.execute(
                    select(
                        func.coalesce(func.sum(ChatUsageLog.prompt_tokens), 0),
                        func.coalesce(func.sum(ChatUsageLog.completion_tokens), 0),
                        func.count(ChatUsageLog.id),
                        func.coalesce(func.sum(ChatUsageLog.credited_cost), 0),
                        func.coalesce(func.sum(ChatUsageLog.raw_cost), 0),
                        _credited_by_domain_pool(),
                        func.count(func.distinct(ChatUsageLog.user_id)),
                    ).where(*conds)
                )
            ).one()
            rows = (
                await session.execute(
                    select(
                        ChatUsageLog.user_id,
                        func.coalesce(func.sum(ChatUsageLog.prompt_tokens), 0),
                        func.coalesce(func.sum(ChatUsageLog.completion_tokens), 0),
                        func.count(ChatUsageLog.id),
                        func.coalesce(func.sum(ChatUsageLog.credited_cost), 0),
                        func.coalesce(func.sum(ChatUsageLog.raw_cost), 0),
                        _credited_by_domain_pool(),
                        func.count(func.distinct(ChatUsageLog.conversation_id)),
                        func.max(ChatUsageLog.created_at),
                    )
                    .where(*conds, ChatUsageLog.user_id.is_not(None))
                    .group_by(ChatUsageLog.user_id)
                    .order_by(order.desc(), ChatUsageLog.user_id)
                    .limit(limit + 1)
                    .offset(offset)
                )
            ).all()
            page = rows[:limit]
            user_ids = {row[0] for row in page}
            key_ids = {key_id for user_id in user_ids if (key_id := _service_key_id(user_id)) is not None}
            keys = {
                key.id: key
                for key in (await session.execute(select(ChatApiKey).where(ChatApiKey.id.in_(key_ids)))).scalars()
            } if key_ids else {}
            domains: dict[str, list[str]] = {}
            if user_ids:
                pairs = (
                    await session.execute(
                        select(ChatUsageLog.user_id, ChatUsageLog.domain_id)
                        .where(*conds, ChatUsageLog.user_id.in_(user_ids), ChatUsageLog.domain_id.is_not(None))
                        .group_by(ChatUsageLog.user_id, ChatUsageLog.domain_id)
                        .order_by(ChatUsageLog.user_id, ChatUsageLog.domain_id)
                    )
                ).all()
                for user_id, row_domain in pairs:
                    domains.setdefault(user_id, []).append(row_domain)
            by_source: dict[str, dict[str, int]] = {}
            used_keys: dict[str, dict[int, int]] = {}
            if user_ids:
                for user_id, source, api_key_id, count in (
                    await session.execute(
                        select(ChatUsageLog.user_id, ChatUsageLog.source, ChatUsageLog.api_key_id, func.count(ChatUsageLog.id))
                        .where(*conds, ChatUsageLog.user_id.in_(user_ids))
                        .group_by(ChatUsageLog.user_id, ChatUsageLog.source, ChatUsageLog.api_key_id)
                    )
                ).all():
                    by_source.setdefault(user_id, {}).setdefault(source, 0)
                    by_source[user_id][source] += int(count or 0)
                    if api_key_id is not None:
                        used_keys.setdefault(user_id, {})[api_key_id] = int(count or 0)
            key_rows = {}
            wanted = {key_id for counts in used_keys.values() for key_id in counts}
            if wanted:
                key_rows = {
                    key.id: key
                    for key in (await session.execute(select(ChatApiKey).where(ChatApiKey.id.in_(wanted)))).scalars()
                }
            default_monthly = await quota_policy.default_monthly_limit(session)
            human_ids = {user_id for user_id in user_ids if _service_key_id(user_id) is None}
            quotas = await credit.quota_summaries(session, human_ids, default_monthly=default_monthly)
    except OperationalError as exc:
        mark_db_unhealthy()
        raise credit.ChatStorageUnavailable("chat DB 오류") from exc

    items = []
    for user_id, prompt, completion, requests, credited, raw, pool, conversations, last_used in page:
        key_id = _service_key_id(user_id)
        key = keys.get(key_id) if key_id is not None else None
        items.append(
            {
                "user_id": user_id,
                "kind": "service_key" if key_id is not None else "user",
                "domain_ids": domains.get(user_id, []),
                "service_key": None
                if key_id is None
                else {
                    "api_key_id": key_id,
                    "name": key.name if key else None,
                    "key_prefix": key.key_prefix if key else None,
                    "owner_domain_id": key.owner_domain_id if key else None,
                    "is_active": bool(key.is_active) if key else False,
                },
                **_volume(prompt, completion, requests, credited, raw, pool),
                "conversation_count": int(conversations or 0),
                "web_request_count": by_source.get(user_id, {}).get("web", 0),
                "api_request_count": by_source.get(user_id, {}).get("api", 0),
                "api_keys": [
                    {
                        "api_key_id": key_id,
                        "name": key_rows[key_id].name if key_id in key_rows else None,
                        "key_kind": key_rows[key_id].key_kind if key_id in key_rows else None,
                        "request_count": count,
                    }
                    for key_id, count in sorted(used_keys.get(user_id, {}).items(), key=lambda pair: (-pair[1], pair[0]))[:5]
                ],
                "last_used_at": last_used.replace(tzinfo=last_used.tzinfo or UTC).isoformat() if last_used else None,
                "quota": quotas.get(user_id),
            }
        )
    prompt, completion, requests, credited, raw, pool, users = totals
    return {
        "period": period,
        "since": since.isoformat(),
        "domain_id": domain_id,
        "sort": sort if sort in SORTS else "cost",
        "default_monthly_credit_limit": credit._public_limit(default_monthly),
        "credit_policy": credit.credit_policy(),
        "totals": {**_volume(prompt, completion, requests, credited, raw, pool), "active_users": int(users or 0)},
        "items": items,
        "has_more": len(rows) > limit,
    }


async def domain_usage(*, period: str = "month") -> dict:
    """Every domain with usage or a prepaid pool: volume, active users, payer split and the pool."""
    period, since = period_since(period)
    conds = _conditions(since, None)
    factory = credit._require_db()
    try:
        async with factory() as session:
            rows = (
                await session.execute(
                    select(
                        ChatUsageLog.domain_id,
                        func.coalesce(func.sum(ChatUsageLog.prompt_tokens), 0),
                        func.coalesce(func.sum(ChatUsageLog.completion_tokens), 0),
                        func.count(ChatUsageLog.id),
                        func.coalesce(func.sum(ChatUsageLog.credited_cost), 0),
                        func.coalesce(func.sum(ChatUsageLog.raw_cost), 0),
                        _credited_by_domain_pool(),
                        func.count(func.distinct(ChatUsageLog.user_id)),
                        func.count(
                            func.distinct(case((ChatUsageLog.user_id.like(f"{SERVICE_KEY_PREFIX}%"), ChatUsageLog.user_id)))
                        ),
                    )
                    .where(*conds)
                    .group_by(ChatUsageLog.domain_id)
                )
            ).all()
            # Rows with no domain are two different things: usage through a personal API key (such a key
            # belongs to its owner, not to any domain, and is paid from the owner's wallet) and rows
            # written before Lumen stored a domain at all.
            loose = (
                await session.execute(
                    select(
                        ChatUsageLog.api_key_id.is_not(None),
                        func.coalesce(func.sum(ChatUsageLog.prompt_tokens), 0),
                        func.coalesce(func.sum(ChatUsageLog.completion_tokens), 0),
                        func.count(ChatUsageLog.id),
                        func.coalesce(func.sum(ChatUsageLog.credited_cost), 0),
                        func.coalesce(func.sum(ChatUsageLog.raw_cost), 0),
                        _credited_by_domain_pool(),
                        func.count(func.distinct(ChatUsageLog.user_id)),
                    )
                    .where(*conds, ChatUsageLog.domain_id.is_(None))
                    .group_by(ChatUsageLog.api_key_id.is_not(None))
                )
            ).all()
            pools = {
                pool.domain_id: pool
                for pool in (await session.scalars(select(DomainCreditPool).order_by(DomainCreditPool.domain_id)))
            }
    except OperationalError as exc:
        mark_db_unhealthy()
        raise credit.ChatStorageUnavailable("chat DB 오류") from exc

    unattributed = [
        {
            "domain_id": None,
            **_volume(prompt, completion, requests, credited, raw, pool_paid),
            "active_users": int(users or 0),
            "active_service_keys": 0,
            "unattributed": "personal_key" if has_key else "legacy",
            "pool": None,
        }
        for has_key, prompt, completion, requests, credited, raw, pool_paid, users in loose
    ]
    usage = {row[0]: row for row in rows if row[0] is not None}
    items = []
    for domain in usage.keys() | pools.keys():
        _, prompt, completion, requests, credited, raw, pool_paid, users, service_keys = usage.get(
            domain, (domain, 0, 0, 0, 0, 0, 0, 0, 0)
        )
        pool = pools.get(domain)
        items.append(
            {
                "domain_id": domain,
                **_volume(prompt, completion, requests, credited, raw, pool_paid),
                "active_users": int(users or 0) - int(service_keys or 0),
                "active_service_keys": int(service_keys or 0),
                "unattributed": None,
                "pool": domain_credit.public(pool, domain) if pool is not None else None,
            }
        )
    items.extend(unattributed)
    items.sort(key=lambda item: (-item["credited_cost"], item["domain_id"] is None, item["domain_id"] or ""))
    return {"period": period, "since": since.isoformat(), "items": items}
