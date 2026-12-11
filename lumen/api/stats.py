"""빌트인 AI 채팅 관리자 통계 — 전 엔드포인트 require_admin, GET 전용(조회).

전체 시스템(+프로젝트 필터)의 사용량을 사용자별·모델별·월별·전체로 집계해 대시보드에 제공한다.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from lumen import auth
from lumen.auth import require_admin
from lumen.services import admin_usage, credit
from lumen.services import stats as stats_service

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_admin)])

_RANGES = ("7d", "30d", "90d", "1y", "all")
_BUCKETS = ("5m", "15m", "hour", "day", "month")


def _norm_range(value: str) -> str:
    return value if value in _RANGES else "all"



_IDENTITY_WORKERS = 8


async def _user_identities(user_ids: set[str]) -> dict[str, dict]:
    """Resolve people with Lumen's own Keystone service identity.

    The caller's token may not list users (``identity:list_users`` is 403 for a project-scoped
    administrator), so each id is read by itself. A Keystone 404 is a user that no longer exists;
    any other failure is only "unavailable" and must never be shown as a deleted user.
    """
    if not user_ids:
        return {}

    def lookup() -> dict[str, dict]:
        from concurrent.futures import ThreadPoolExecutor

        from keystoneauth1.exceptions import http as ks_http

        try:
            ks = auth._get_admin_ks_client()
        except Exception:
            logger.warning("chat statistics identity client unavailable", exc_info=True)
            return {user_id: {"identity_status": "unavailable"} for user_id in user_ids}
        domains: dict[str, str | None] = {}

        def domain_name(domain_id: str | None) -> str | None:
            if not domain_id:
                return None
            if domain_id not in domains:
                try:
                    domains[domain_id] = getattr(ks.domains.get(domain_id), "name", None)
                except Exception:
                    domains[domain_id] = None
            return domains[domain_id]

        def one(user_id: str) -> tuple[str, dict]:
            try:
                user = ks.users.get(user_id)
            except ks_http.NotFound:
                return user_id, {"identity_status": "not_found"}
            except Exception:
                logger.warning("chat statistics user lookup failed", exc_info=True)
                return user_id, {"identity_status": "unavailable"}
            return user_id, {
                "identity_status": "resolved",
                "user_name": getattr(user, "name", None) or None,
                "user_email": getattr(user, "email", None) or None,
                "user_domain_id": getattr(user, "domain_id", None),
                "user_enabled": getattr(user, "enabled", None),
            }

        with ThreadPoolExecutor(max_workers=_IDENTITY_WORKERS) as pool:
            found = dict(pool.map(one, sorted(user_ids)))
        for identity in found.values():
            if identity["identity_status"] == "resolved":
                identity["user_domain_name"] = domain_name(identity["user_domain_id"])
        return found

    return await asyncio.to_thread(lookup)


async def _project_names(project_ids: set[str]) -> dict[str, str]:
    """Project display names by id with the service identity (the caller token may not list projects)."""
    if not project_ids:
        return {}

    def lookup() -> dict[str, str]:
        from concurrent.futures import ThreadPoolExecutor

        try:
            ks = auth._get_admin_ks_client()
        except Exception:
            logger.warning("chat statistics identity client unavailable", exc_info=True)
            return {}

        def one(project_id: str) -> tuple[str, str | None]:
            try:
                return project_id, getattr(ks.projects.get(project_id), "name", None) or None
            except Exception:
                logger.warning("chat statistics project lookup failed", exc_info=True)
                return project_id, None

        with ThreadPoolExecutor(max_workers=_IDENTITY_WORKERS) as pool:
            return {pid: name for pid, name in pool.map(one, sorted(project_ids)) if name}

    return await asyncio.to_thread(lookup)


async def _identity_names(*, user_ids: set[str], project_ids: set[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Display names for aggregate identities; ids stay opaque when Keystone cannot name them."""
    users, projects = await asyncio.gather(_user_identities(user_ids), _project_names(project_ids))
    return {uid: item["user_name"] for uid, item in users.items() if item.get("user_name")}, projects


async def _no_rows() -> list:
    return []


@router.get("/admin/stats")
async def get_stats(
    range: str = Query(default="all"),
    project_id: str | None = Query(default=None),
    user_limit: int = Query(default=20, ge=0, le=200),
    bucket: str = Query(default="month"),
):
    """Dashboard aggregates enriched with the matching Keystone display names."""
    rng = _norm_range(range)
    pid = project_id or None
    b = bucket if bucket in _BUCKETS else "month"
    overview, by_model, monthly, series, users, api_keys, projects = await asyncio.gather(
        stats_service.overview(rng, pid),
        stats_service.by_model(rng, pid),
        stats_service.monthly(rng, pid),
        stats_service.timeseries(b, rng, pid),
        stats_service.by_user(rng, pid, limit=user_limit) if user_limit else _no_rows(),
        stats_service.by_api_key(rng, pid),
        stats_service.projects_with_usage(rng),
    )
    user_names, project_names = await _identity_names(
        user_ids={row["user_id"] for row in users if row.get("user_id")},
        project_ids=set(projects),
    )
    return {
        "range": rng,
        "project_id": pid,
        "bucket": b,
        "overview": overview,
        "by_model": by_model,
        "monthly": monthly,
        "timeseries": series,
        "by_user": [{**row, "user_name": user_names.get(row["user_id"])} for row in users],
        "by_api_key": api_keys,
        "projects": [{"id": project, "name": project_names.get(project)} for project in projects],
    }


@router.get("/admin/stats/timeseries")
async def get_stats_timeseries(
    bucket: str = Query(default="day"),
    range: str = Query(default="30d"),
    project_id: str | None = Query(default=None),
    model_name: str | None = Query(default=None),
):
    """버킷 전환용 시계열(버킷별 × source web/api/system)."""
    b = bucket if bucket in _BUCKETS else "day"
    return {
        "bucket": b,
        "series": await stats_service.timeseries(
            b, _norm_range(range), project_id or None, model_name=model_name or None
        ),
    }


@router.get("/admin/stats/users")
async def get_stats_users(
    range: str = Query(default="all"),
    project_id: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    """Paginated user aggregates enriched with display names."""
    rng = _norm_range(range)
    users = await stats_service.by_user(rng, project_id or None, limit=limit, offset=offset)
    user_names, _ = await _identity_names(
        user_ids={row["user_id"] for row in users if row.get("user_id")}, project_ids=set()
    )
    return {"users": [{**row, "user_name": user_names.get(row["user_id"])} for row in users]}


@router.get("/admin/stats/users/{user_id}")
async def get_user_stats_detail(
    user_id: str = Path(min_length=1, max_length=64),
    range: str = Query(default="30d"),
    source: Literal["web", "api"] | None = Query(default=None),
    before_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
):
    """Detailed, cursor-paged usage ledger and aggregates for one user."""
    return await stats_service.user_detail(
        user_id,
        range_key=_norm_range(range),
        source=source,
        before_id=before_id,
        limit=limit,
    )


def _usage_unavailable(exc: credit.ChatStorageUnavailable) -> HTTPException:
    return HTTPException(status_code=503, detail="chat DB 를 사용할 수 없습니다")


@router.get("/admin/stats/user-usage")
async def get_user_usage(
    period: Literal["month", "7d", "30d", "90d"] = Query(default="month"),
    domain_id: str | None = Query(default=None, min_length=1, max_length=64),
    sort: Literal["cost", "tokens", "requests"] = Query(default="cost"),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """Top users and service keys with tokens, cost and the quota that governs them; no filter required."""
    try:
        result = await admin_usage.user_usage(period=period, domain_id=domain_id, sort=sort, limit=limit, offset=offset)
    except credit.ChatStorageUnavailable as exc:
        raise _usage_unavailable(exc) from exc
    people = {item["user_id"] for item in result["items"] if item["kind"] == "user"}
    identities = await _user_identities(people)
    for item in result["items"]:
        key = item["service_key"]
        if key is not None:
            item["user_name"] = key["name"] or None
            continue
        identity = identities.get(item["user_id"], {"identity_status": "unavailable"})
        item.update({"user_name": None, "user_email": None, "user_domain_id": None, "user_domain_name": None, **identity})
    return result


@router.get("/admin/stats/domain-usage")
async def get_domain_usage(period: Literal["month", "7d", "30d", "90d"] = Query(default="month")):
    """Every domain's usage and prepaid pool for the period; its users come from ``user-usage?domain_id=``."""
    try:
        return await admin_usage.domain_usage(period=period)
    except credit.ChatStorageUnavailable as exc:
        raise _usage_unavailable(exc) from exc
