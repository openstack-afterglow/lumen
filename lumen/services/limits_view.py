"""What ``GET /v1/usage/rates`` and ``GET /v1/limits`` report.

Every ceiling comes from the function the reservation check itself calls, so a displayed ``used``, ``reserved`` or
``limit`` always explains a refusal. Reading takes no lock, records no hold and changes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from lumen.models.billing import DomainCreditPool, Payer
from lumen.models.chat_db import ChatApiKey, UserWallet
from lumen.services import credit, domain_credit, limits, provider_limits, quota_policy, usage_rates
from lumen.services.inference_authority import principal_may_use
from lumen.services.limits import LimitStatus
from lumen.services.providers import routing
from lumen.services.usage import UsageView

MAX_KEYS = 100
# Lumen enforces no request or token rate today; the provider's own limits are reported separately.
REQUEST_LIMITS = {"rpm": None, "tpm": None, "enforced": False}
# Kinds the runtime calls; media and realtime transports do not report rate-limit headers.
_PROVIDER_LIMIT_KINDS = ("text", "embedding")


async def user_statuses(session, user_id: str) -> tuple[list[LimitStatus], quota_policy.SystemQuota]:
    """The person's own ceilings. An unlimited one keeps its real usage and ``limit=None``."""
    system = await quota_policy.get_system_quota(session, user_id)
    wallet = await session.get(UserWallet, user_id)
    if wallet is None:
        wallet = UserWallet(user_id=user_id, used_quota_this_month=Decimal(0), is_active=True)
    else:
        session.expunge(wallet)  # The lazy month reset below is for reading only and must never be written.
    credit._maybe_reset_month(wallet)
    # The checks skip the sums of an unlimited period; any finite value makes them count.
    monthly = await credit.actor_monthly_status(session, user_id, wallet, system.monthly or Decimal(1))
    weekly = await credit.actor_weekly_status(session, user_id, system.weekly or Decimal(1))
    return [
        replace(status, limit=limit or None, active=bool(wallet.is_active))
        for status, limit in ((monthly, system.monthly), (weekly, system.weekly))
    ], system


async def personal_key_statuses(session, key, system: quota_policy.SystemQuota) -> list[LimitStatus]:
    pending = await domain_credit.pending(session, None, actor_user_id=key.owner_user_id, api_key_id=key.id,
                                          user_funded=True)
    return await credit.key_limit_statuses(session, key, pending, monthly_default=system.monthly,
                                           weekly_default=system.weekly)


async def service_key_statuses(session, key) -> list[LimitStatus]:
    pending = await domain_credit.pending(session, key.owner_domain_id, api_key_id=key.id)
    return await credit.key_limit_statuses(session, key, pending)


async def pool_status(session, domain_id: str) -> LimitStatus | None:
    pool = await session.get(DomainCreditPool, domain_id)
    if pool is None:
        return None
    session.expunge(pool)
    if pool.period_start != domain_credit.current_period():
        pool.monthly_used_credits = Decimal(0)
    return credit.domain_limit_status(pool, await domain_credit.pending(session, domain_id))


async def _keys(session, owner, kind: str, api_key_id: int | None):
    where = [owner, ChatApiKey.key_kind == kind, ChatApiKey.credential_kind == "api_key",
             ChatApiKey.is_active.is_(True), ChatApiKey.revoked_at.is_(None)]
    if api_key_id is not None:
        where.append(ChatApiKey.id == api_key_id)
    return (await session.execute(
        select(ChatApiKey).where(*where).order_by(ChatApiKey.id.desc()).limit(MAX_KEYS)
    )).scalars().all()


async def _view_statuses(session, view: UsageView, api_key_id: int | None) -> list[LimitStatus]:
    if view.domain_id is None:
        statuses, system = await user_statuses(session, view.user_id)
        for key in await _keys(session, ChatApiKey.owner_user_id == view.user_id, "personal", api_key_id):
            statuses += [status.named(key.name or key.key_prefix)
                         for status in await personal_key_statuses(session, key, system)]
        return statuses
    statuses = []
    pool = await pool_status(session, view.domain_id)
    if pool is not None:
        statuses.append(pool)
    # As in the per-key usage of this view, a key is named by its id only.
    for key in await _keys(session, ChatApiKey.owner_domain_id == view.domain_id, "service", api_key_id):
        statuses += await service_key_statuses(session, key)
    return statuses


async def _caller_statuses(session, *, user_id: str, api_key_id: int, payer: Payer) -> list[LimitStatus]:
    """The calling key's ceilings and its owner's. A domain pool is only ever named by its refusal code."""
    key = await session.get(ChatApiKey, api_key_id)
    if key is None:
        raise credit.ChatStorageUnavailable("chat DB 오류")
    if payer.domain_id is not None:
        found = await service_key_statuses(session, key)
    else:
        found = await personal_key_statuses(session, key, await quota_policy.get_system_quota(session, user_id))
    statuses = [status.named(key.name or key.key_prefix) for status in found]
    return statuses if payer.domain_id is not None else statuses + (await user_statuses(session, user_id))[0]


async def _provider_limits(principal: Mapping) -> list[dict]:
    """Organization-wide provider numbers of the models this caller may use; empty when unknown."""
    try:
        models = [row for kind in _PROVIDER_LIMIT_KINDS for row in await routing.list_api_models(model_kind=kind)
                  if principal_may_use(principal, row["required_scopes"])]
    except Exception:
        return []
    return await provider_limits.visible(models)


async def usage_rates_view(view: UsageView, principal: Mapping, *, window: str, api_key_id: int | None = None,
                           model: str | None = None) -> dict:
    now = datetime.now(UTC)
    where = usage_rates.scope_filter(user_id=view.user_id, domain_id=view.domain_id, api_key_id=api_key_id, model=model)
    try:
        async with credit._require_db()() as session:
            current = await usage_rates.current(session, where, now=now)
            report = await usage_rates.report(session, where, window, now=now)
            statuses = await _view_statuses(session, view, api_key_id)
    except SQLAlchemyError as exc:
        raise credit.ChatStorageUnavailable("chat DB 오류") from exc
    return {
        "generated_at": limits.iso(now), "window": window, "bucket": usage_rates.WINDOWS[window].bucket,
        "view": view.scope, "current": current, **report,
        "limits": [status.public() for status in statuses],
        "request_limits": dict(REQUEST_LIMITS), "provider_limits": await _provider_limits(principal),
    }


async def key_limits_view(principal: Mapping) -> dict:
    now = datetime.now(UTC)
    api_key_id = principal["api_key_id"]
    try:
        async with credit._require_db()() as session:
            current = await usage_rates.current(session, usage_rates.scope_filter(api_key_id=api_key_id), now=now)
            statuses = await _caller_statuses(session, user_id=principal["user_id"], api_key_id=api_key_id,
                                              payer=credit.billing_payer(principal["user_id"], principal.get("payer")))
    except SQLAlchemyError as exc:
        raise credit.ChatStorageUnavailable("chat DB 오류") from exc
    return {
        "generated_at": limits.iso(now), "current": current, "limits": [status.public() for status in statuses],
        "request_limits": dict(REQUEST_LIMITS), "provider_limits": await _provider_limits(principal),
    }
