"""Real MariaDB contract for usage rates and limits: additive counters, windows, ownership and one set of numbers."""
from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import test_chat_model_tiers as tiers
from sdk_fixtures import model_key_principal
from sqlalchemy import delete, func, select, text

from lumen.api import domain_pools
from lumen.auth import get_principal
from lumen.db import close_db, get_session_factory, init_db
from lumen.main import app
from lumen.models.billing import DomainCreditLedger, DomainCreditPool, Payer
from lumen.models.chat_db import ChatApiKey, ChatUsageLog, UserWallet
from lumen.models.chat_runs import ChatRun
from lumen.models.stateless_reservations import StatelessCallReservation
from lumen.models.usage_rates import ChatUsageRate
from lumen.services import (
    api_key_store,
    credit,
    domain_credit,
    limits_view,
    provider_client,
    stateless_credit,
    usage_rates,
)
from lumen.services.durable_runs import execution
from lumen.services.durable_runs.errors import DurableRunLeaseLost
from lumen.services.provider_errors import InternalServerError, RateLimitError
from lumen.services.provider_metadata import UsageCost

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("current_project_authority")]

catalog = tiers.catalog
_NOW = datetime(2026, 12, 25, 10, 30, 45, tzinfo=UTC)
_ZERO = {"requests": 0, "limited": 0, "errors": 0, "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
_KEY_HEADERS = {"X-API-Key": f"{api_key_store._KEY_PREFIX}fixture"}


def _this_minute() -> datetime:
    return datetime.now(UTC).replace(second=0, microsecond=0)


@pytest.fixture
async def scope(monkeypatch):
    init_db(os.environ["DATABASE_URL"], pool_size=8, max_overflow=0)
    factory, nonce = get_session_factory(), uuid4().hex[:12]
    owner = SimpleNamespace(factory=factory, me=f"rate-me-{nonce}", other=f"rate-other-{nonce}",
                            domain=f"rate-dom-{nonce}", project=f"rate-project-{nonce}")
    monkeypatch.setattr(credit.get_settings(), "chat_credit_per_usd", Decimal(1))
    usage_rates._pending.clear()
    async with factory() as session, session.begin():
        session.add(UserWallet(user_id=owner.me, project_id=owner.project, max_quota_monthly=Decimal(1000),
                               quota_period_start=credit._first_of_month(datetime.now(UTC).date())))
        personal = ChatApiKey(owner_user_id=owner.me, owner_project_id=owner.project, name="CLI", key_prefix="fixture",
                              key_hash=uuid4().hex * 2, scopes=["compat:completions:write"],
                              owner_monthly_credit_limit=Decimal(10))
        service = ChatApiKey(owner_domain_id=owner.domain, key_kind="service", created_by_user_id=owner.other,
                             name="private service name", key_prefix="fixture", key_hash=uuid4().hex * 2,
                             scopes=["compat:completions:write"], owner_monthly_credit_limit=Decimal(5))
        session.add_all([personal, service, DomainCreditPool(
            domain_id=owner.domain, balance_credits=Decimal(40), monthly_used_credits=Decimal(3),
            period_start=domain_credit.current_period(), manager_monthly_limit_credits=Decimal(30), is_active=True)])
        await session.flush()
        owner.key, owner.service = personal.id, service.id
    try:
        yield owner
    finally:
        await usage_rates.flush()
        async with factory() as session, session.begin():
            people, keys = [owner.me, owner.other], [owner.key, owner.service]
            for entity, predicate in (
                (ChatUsageRate, ChatUsageRate.user_id.in_(people) | ChatUsageRate.api_key_id.in_(keys)
                 | (ChatUsageRate.payer_domain_id == owner.domain)),
                (StatelessCallReservation, StatelessCallReservation.api_key_id.in_(keys)
                 | StatelessCallReservation.user_id.in_(people)),
                (ChatUsageLog, ChatUsageLog.user_id.in_(people) | ChatUsageLog.api_key_id.in_(keys)),
                (ChatApiKey, ChatApiKey.id.in_(keys)), (UserWallet, UserWallet.user_id.in_(people)),
                (DomainCreditLedger, DomainCreditLedger.domain_id == owner.domain),
                (DomainCreditPool, DomainCreditPool.domain_id == owner.domain),
            ):
                await session.execute(delete(entity).where(predicate))
        await close_db()


def _row(scope, at: datetime, outcome="success", *, grain="minute", requests=1, tokens=(0, 0, 0), **owner) -> dict:
    return {"grain": grain, "bucket_start": at.replace(tzinfo=None), "user_id": scope.me, "payer_domain_id": "",
            "project_id": scope.project, "api_key_id": 0, "model_name": "m", "source": "api", "outcome": outcome,
            "requests": requests, "input_tokens": tokens[0], "cached_input_tokens": tokens[1],
            "output_tokens": tokens[2], **owner}


async def _stored(scope, grain="minute") -> dict:
    """Flush, then sum this owner's rows per (model, outcome)."""
    await usage_rates.flush()
    table = ChatUsageRate
    async with scope.factory() as session:
        rows = (await session.execute(select(
            table.model_name, table.outcome, func.sum(table.requests), func.sum(table.input_tokens),
            func.sum(table.cached_input_tokens), func.sum(table.output_tokens),
        ).where(table.grain == grain, table.user_id == scope.me).group_by(table.model_name, table.outcome))).all()
    return {(model, outcome): tuple(int(value) for value in values) for model, outcome, *values in rows}


def _usage(scope, event_id: str, cost: str = "1") -> dict:
    return {"event_id": event_id, "payer": Payer("user", scope.me, None), "user_id": scope.me,
            "project_id": f"lumen:key:{scope.key}", "api_key_id": scope.key, "model_name": "m", "provider": "fixture",
            "prompt_tokens": 7, "completion_tokens": 3, "margin_multiplier": Decimal(1), "source": "api",
            "usage_cost": UsageCost(Decimal(cost), Decimal(cost), Decimal(0), "priced", {}), "credit_per_usd": Decimal(1)}


async def _hold(scope, bound: str) -> str:
    event_id = str(uuid4())
    await stateless_credit.reserve(event_id=event_id, user_id=scope.me, project_id=f"lumen:key:{scope.key}",
                                   api_key_id=scope.key, bound=Decimal(bound), payer=Payer("user", scope.me, None))
    return event_id


# ── Counting ─────────────────────────────────────────────────────────────────
async def test_concurrent_writers_add_to_one_row(scope):
    at = _NOW.replace(second=0)
    rows = [_row(scope, at, tokens=(5, 2, 1)), _row(scope, at, "error")]
    await asyncio.gather(*(usage_rates._write(list(rows)) for _ in range(16)))
    assert await _stored(scope) == {("m", "success"): (16, 80, 32, 16), ("m", "error"): (16, 0, 0, 0)}


async def test_one_record_reaches_the_minute_and_the_hour(scope):
    for _ in range(3):
        usage_rates.record("lumen_limited", user_id=scope.me, project_id=scope.project, api_key_id=None, payer=None,
                           model="m", source="web")
    # Lumen's own work is not somebody's usage.
    usage_rates.record("success", user_id=scope.me, project_id=scope.project, api_key_id=None, payer=None, model="m",
                       source="system", input_tokens=99)
    expected = {("m", "lumen_limited"): (3, 0, 0, 0)}
    assert await _stored(scope) == expected
    assert await _stored(scope, "hour") == expected


async def test_the_background_flush_writes_without_a_caller(scope, monkeypatch):
    monkeypatch.setattr(usage_rates, "_FLUSH_SECONDS", 0.01)
    usage_rates.record("error", user_id=scope.me, project_id=scope.project, api_key_id=None, payer=None, model="m",
                       source="api")
    await usage_rates._flusher
    assert usage_rates._pending == {}
    assert await _stored(scope) == {("m", "error"): (1, 0, 0, 0)}


async def test_a_settled_call_counts_once_and_a_rolled_back_one_never(scope):
    event_id = await _hold(scope, "2")
    await asyncio.gather(*(stateless_credit.settle(**_usage(scope, event_id)) for _ in range(3)))
    assert await _stored(scope) == {("m", "success"): (1, 7, 0, 3)}

    too_dear = await _hold(scope, "1")
    with pytest.raises(stateless_credit.ChargeExceedsReservation):
        await stateless_credit.settle(**_usage(scope, too_dear, "2"))
    with pytest.raises(RuntimeError, match="after the ledger row"):
        async with scope.factory() as session, session.begin():
            await credit.apply_usage_in_transaction(session, **_usage(scope, str(uuid4())))
            raise RuntimeError("after the ledger row")
    assert await _stored(scope) == {("m", "success"): (1, 7, 0, 3)}


async def test_a_metering_failure_never_reaches_the_call(scope, monkeypatch, caplog):
    write = usage_rates._write
    monkeypatch.setattr(usage_rates, "_write", AsyncMock(side_effect=ConnectionError("db down")))
    assert await stateless_credit.settle(**_usage(scope, await _hold(scope, "2"))) == 1
    assert await _stored(scope) == {}
    assert "usage rates dropped" in caplog.text
    # An uncertain write is dropped, never repeated; the next call is counted normally.
    monkeypatch.setattr(usage_rates, "_write", write)
    await stateless_credit.settle(**_usage(scope, await _hold(scope, "2")))
    assert await _stored(scope) == {("m", "success"): (1, 7, 0, 3)}


async def test_expired_rows_are_purged_by_their_own_retention(scope):
    now = _this_minute()
    await usage_rates._write([
        _row(scope, now - timedelta(hours=47)), _row(scope, now - timedelta(hours=49), requests=5),
        _row(scope, now - timedelta(days=89), grain="hour"), _row(scope, now - timedelta(days=91), grain="hour", requests=5),
    ])
    assert await usage_rates.purge_expired() >= 2
    assert await _stored(scope) == {("m", "success"): (1, 0, 0, 0)}
    assert await _stored(scope, "hour") == {("m", "success"): (1, 0, 0, 0)}


async def test_durable_chat_counts_each_provider_call_once(catalog, monkeypatch):
    owner, factory, _rows = catalog
    scope = SimpleNamespace(me=owner, factory=factory)
    run = await tiers._run(catalog, alternatives=("spare",))

    async def stream(**params):
        if params["model"] == "fixture-primary":
            raise RateLimitError()

        async def upstream():
            yield {"choices": [{"delta": {"content": "ok"}}]}
            yield {"usage": {"prompt_tokens": 2, "completion_tokens": 3}}

        return upstream()

    monkeypatch.setattr(provider_client, "acompletion_stream", stream)
    try:
        # The second pass replays the journal and calls nobody.
        for _ in range(2):
            await tiers._stream(catalog, run)
        expected = {("fixture-primary", "provider_limited"): (1, 0, 0, 0), ("fixture-spare", "success"): (1, 2, 0, 3)}
        assert await _stored(scope) == expected
        async with factory() as session:
            sources = (await session.scalars(select(ChatUsageRate.source).where(ChatUsageRate.user_id == owner))).all()
        assert set(sources) == {"web"}
        # The run then ends on a Lumen refusal: one more call, and a repeated end is refused uncounted.
        end = {"status": "failed", "message_id": None, "owner": "worker", "error_code": "user_monthly_limit",
               "safe_message": "refused"}
        await execution._finish(run[0], **end)
        with pytest.raises(DurableRunLeaseLost):
            await execution._finish(run[0], **end)
        assert await _stored(scope) == {**expected, ("fixture-primary", "lumen_limited"): (1, 0, 0, 0)}
        async with factory() as session:
            assert (await session.get(ChatRun, run[0])).status == "failed"
    finally:
        async with factory() as session, session.begin():
            await session.execute(delete(ChatUsageRate).where(ChatUsageRate.user_id == owner))


async def test_durable_provider_rate_limit_is_named_to_the_reader(catalog, monkeypatch):
    owner, factory, _rows = catalog
    try:
        for error, code in ((RateLimitError(), "provider_rate_limited"),
                            (InternalServerError(status_code=503), "provider_upstream_outcome_unknown")):
            run = await tiers._run(catalog, alternatives=())
            monkeypatch.setattr(provider_client, "acompletion_stream", AsyncMock(side_effect=error))
            events = await tiers._stream(catalog, run)
            assert [event["code"] for event in events if event["type"] == "error"] == [code]
        assert await _stored(SimpleNamespace(me=owner, factory=factory)) == {
            ("fixture-primary", "provider_limited"): (1, 0, 0, 0), ("fixture-primary", "error"): (1, 0, 0, 0)}
    finally:
        async with factory() as session, session.begin():
            await session.execute(delete(ChatUsageRate).where(ChatUsageRate.user_id == owner))


# ── Windows ──────────────────────────────────────────────────────────────────
async def test_current_windows_have_exact_edges(scope):
    at = _NOW.replace(second=0)
    ages = {0: 1, 1: 10, 2: 100, 59: 1_000, 60: 10_000, 24 * 60 - 1: 100_000, 24 * 60: 1_000_000}
    await usage_rates._write([_row(scope, at - timedelta(minutes=age), requests=count) for age, count in ages.items()])
    async with scope.factory() as session:
        current = await usage_rates.current(session, usage_rates.scope_filter(user_id=scope.me), now=_NOW)
    # The last full minute, then 60 and 1440 minutes including the one in progress.
    assert {name: values["requests"] for name, values in current.items()} == {
        "minute": 10, "hour": 1_111, "day": 111_111}


@pytest.mark.parametrize("window,grain,step,count,first,outside", [
    ("hour", "minute", timedelta(minutes=1), 60, datetime(2026, 12, 25, 9, 31), datetime(2026, 12, 25, 9, 30)),
    ("day", "hour", timedelta(hours=1), 24, datetime(2026, 12, 24, 11), datetime(2026, 12, 24, 10)),
    ("month", "hour", timedelta(days=1), 30, datetime(2026, 11, 26), datetime(2026, 11, 25, 23)),
])
async def test_series_is_zero_filled_between_exact_edges(scope, window, grain, step, count, first, outside):
    last = datetime(2026, 12, 25, 10, 30 if grain == "minute" else 0)
    await usage_rates._write([
        _row(scope, outside, requests=999, grain=grain), _row(scope, first, grain=grain, tokens=(4, 1, 2)),
        *(_row(scope, last, outcome, grain=grain, requests=index, model_name="n")
          for index, outcome in enumerate(("success", "lumen_limited", "provider_limited", "error"), 1)),
    ])
    async with scope.factory() as session:
        report = await usage_rates.report(session, usage_rates.scope_filter(user_id=scope.me), window, now=_NOW)
    series = report["series"]
    starts = [datetime.fromisoformat(item["start"]) for item in series]
    assert starts == [first.replace(tzinfo=UTC) + step * index for index in range(count)]
    zero = {"requests": 0, "success": 0, "lumen_limited": 0, "provider_limited": 0, "errors": 0,
            "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    values = [{key: value for key, value in item.items() if key != "start"} for item in series]
    assert values[0] == {**zero, "requests": 1, "success": 1, "input_tokens": 4, "cached_input_tokens": 1,
                         "output_tokens": 2}
    assert values[-1] == {**zero, "requests": 10, "success": 1, "lumen_limited": 2, "provider_limited": 3, "errors": 4}
    assert all(value == zero for value in values[1:-1])
    assert report["models"] == [
        {"model": "n", "requests": 10, "limited": 5, "errors": 4, "input_tokens": 0, "output_tokens": 0},
        {"model": "m", "requests": 1, "limited": 0, "errors": 0, "input_tokens": 4, "output_tokens": 2}]
    if grain == "minute":
        assert report["peak"] == {"rpm": 10, "tpm": 6, "at": "2026-12-25T10:30:00Z"}
        assert report["history_starts_at"] is None
    else:
        assert report["peak"] == {"rpm": 0, "tpm": 0, "at": None}
        assert report["history_starts_at"] == outside.isoformat() + "Z"


# ── Routes ───────────────────────────────────────────────────────────────────
@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture
def dashboard(scope, monkeypatch):
    authority = {"domain_id": scope.domain, "is_member": True, "can_manage": True}
    monkeypatch.setattr(domain_pools.mcp_domain_authority, "resolve_domain_authority", AsyncMock(return_value=authority))
    monkeypatch.setattr(limits_view.routing, "list_api_models", AsyncMock(return_value=[]))
    app.dependency_overrides[get_principal] = lambda: {
        "auth_type": "keystone", "credential_class": "keystone", "user_id": scope.me, "project_id": scope.project,
        "domain_id": scope.domain, "api_key_id": None, "roles": ["member"], "scopes": (), "is_system_admin": False}
    yield authority
    app.dependency_overrides.pop(get_principal, None)


async def test_rates_route_shows_only_what_the_caller_owns(scope, dashboard, http):
    at = _this_minute() - timedelta(minutes=1)
    await usage_rates._write([
        _row(scope, at, tokens=(10, 4, 2)), _row(scope, at, "lumen_limited", api_key_id=scope.key, model_name="n"),
        _row(scope, at, requests=70, user_id=scope.other),
        _row(scope, at, "provider_limited", requests=5, user_id="", payer_domain_id=scope.domain, api_key_id=scope.service),
    ])
    response = await http.get("/v1/usage/rates?window=hour")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"generated_at", "window", "bucket", "view", "current", "peak", "series", "models", "limits",
                         "request_limits", "provider_limits", "history_starts_at"}
    assert (body["window"], body["bucket"], body["view"]) == ("hour", "minute", "self")
    assert body["request_limits"] == {"rpm": None, "tpm": None, "enforced": False}
    assert body["provider_limits"] == []
    assert body["current"]["hour"] == {**_ZERO, "requests": 2, "limited": 1, "input_tokens": 10,
                                       "cached_input_tokens": 4, "output_tokens": 2}
    assert [model["model"] for model in body["models"]] == ["m", "n"]
    limits = {(item["kind"], item["api_key_id"], item["label"]) for item in body["limits"]}
    assert {("user_monthly", None, None), ("user_weekly", None, None), ("api_key_monthly", scope.key, "CLI")} <= limits
    assert all(kind != "domain_monthly" and key != scope.service for kind, key, _label in limits)
    assert set(body["limits"][0]) == {"kind", "api_key_id", "label", "used", "reserved", "limit", "unit", "resets_at",
                                      "blocked"}

    # Filters narrow the caller's rows; another owner's key id finds nothing.
    for query, requests in ((f"api_key_id={scope.key}", 1), (f"api_key_id={scope.service}", 0), ("model=m", 1)):
        filtered = (await http.get(f"/v1/usage/rates?window=hour&{query}")).json()
        assert filtered["current"]["hour"]["requests"] == requests
    for query in ("window=year", "api_key_id=0", "scope=all"):
        assert (await http.get(f"/v1/usage/rates?{query}")).status_code == 422


async def test_domain_scope_needs_a_manager_and_names_nobody(scope, dashboard, http):
    at = _this_minute() - timedelta(minutes=1)
    await usage_rates._write([
        _row(scope, at, requests=5, user_id="", payer_domain_id=scope.domain, api_key_id=scope.service),
        _row(scope, at, requests=2, user_id=scope.other, payer_domain_id=scope.domain), _row(scope, at, requests=70)])
    response = await http.get("/v1/usage/rates?window=hour&scope=domain")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["view"], body["current"]["hour"]["requests"]) == ("domain", 7)
    [pool] = [item for item in body["limits"] if item["kind"] == "domain_monthly"]
    assert (pool["used"], pool["reserved"], pool["limit"], pool["blocked"]) == (3, 0, 30, False)
    assert {item["label"] for item in body["limits"]} == {None}
    assert scope.other not in response.text and "private service name" not in response.text

    dashboard["can_manage"] = False
    denied = await http.get("/v1/usage/rates?window=hour&scope=domain")
    assert (denied.status_code, denied.json()["detail"]) == (403, "domain_manager_required")
    assert (await http.get("/v1/usage/rates?window=hour")).status_code == 200


@pytest.fixture
def key_auth(scope, monkeypatch):
    principal = {**model_key_principal(("compat:completions:write",)), "user_id": scope.me,
                 "payer": Payer("user", scope.me, None), "project_id": f"lumen:key:{scope.key}", "api_key_id": scope.key}
    monkeypatch.setattr(api_key_store, "verify_key", AsyncMock(return_value=principal))
    monkeypatch.setattr(limits_view.routing, "list_api_models", AsyncMock(return_value=[]))
    return principal


async def test_a_key_over_its_limit_can_still_read_why(scope, key_auth, http):
    await stateless_credit.settle(**_usage(scope, await _hold(scope, "9"), "8"))
    held = await _hold(scope, "2")  # 8 used and 2 reserved of 10
    with pytest.raises(credit.QuotaExceeded) as refused:
        await _hold(scope, "0.5")
    status = refused.value.status
    assert (refused.value.code, status.used, status.reserved, status.limit) == ("api_key_monthly_limit", 8, 2, 10)

    async def footprint():
        await usage_rates.flush()
        async with scope.factory() as session:
            return [await session.scalar(select(func.count()).select_from(table).where(table.api_key_id == scope.key))
                    for table in (ChatUsageRate, ChatUsageLog, StatelessCallReservation)]

    before = await footprint()
    response = await http.get("/v1/limits", headers=_KEY_HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"generated_at", "current", "limits", "request_limits", "provider_limits"}
    # The number shown is the number the refusal compared.
    [shown] = [item for item in body["limits"] if item["kind"] == "api_key_monthly"]
    assert shown == status.named("CLI").public()
    assert shown["blocked"] is True
    assert {item["kind"] for item in body["limits"]} == {"api_key_monthly", "user_monthly", "user_weekly"}
    assert body["current"]["day"]["requests"] == 1
    assert response.headers["cache-control"] == "no-store"
    assert await footprint() == before
    await stateless_credit.finish(held, uncertain=False)


async def test_a_service_key_never_sees_the_domain_pool(scope, key_auth, http):
    storage = f"lumen:key:{scope.service}"
    key_auth.update(credential_class="service_key", user_id=storage, project_id=storage, api_key_id=scope.service,
                    payer=Payer("domain", None, scope.domain))
    body = (await http.get("/v1/limits", headers=_KEY_HEADERS)).json()
    assert [(item["kind"], item["limit"]) for item in body["limits"]] == [("api_key_monthly", 5)]


async def test_limits_route_needs_an_inference_key(scope, key_auth, http):
    assert (await http.get("/v1/limits")).status_code == 401
    key_auth["scopes"] = ("models:read",)
    assert (await http.get("/v1/limits", headers=_KEY_HEADERS)).status_code == 403
    key_auth["scopes"] = ("embeddings:write",)
    assert (await http.get("/v1/limits", headers=_KEY_HEADERS)).status_code == 200
    assert (await http.get("/v1/usage/rates", headers=_KEY_HEADERS)).status_code == 403


# ── Holds nobody owns ────────────────────────────────────────────────────────
async def test_a_hold_whose_caller_vanished_before_dispatch_is_released(scope, monkeypatch):
    """The commit succeeded but its answer was lost: the row is stored and the provider was never called."""
    retry, calls = stateless_credit.retry_deadlocks, []

    async def lost_answer(operation, **options):
        calls.append(operation)
        result = await retry(operation, **options)
        if len(calls) == 1:
            raise asyncio.CancelledError
        return result

    monkeypatch.setattr(stateless_credit, "retry_deadlocks", lost_answer)
    with pytest.raises(asyncio.CancelledError):
        await _hold(scope, "4")
    async with scope.factory() as session:
        [row] = (await session.scalars(select(StatelessCallReservation).where(
            StatelessCallReservation.api_key_id == scope.key))).all()
    assert (row.status, row.bound_credits) == ("released", 4)


async def test_uncertain_holds_stay_counted_until_someone_decides(scope):
    event_id = await _hold(scope, "9")
    await stateless_credit.finish(event_id, uncertain=True)
    async with scope.factory() as session, session.begin():
        await session.execute(
            text("UPDATE chat_stateless_call_reservations SET created_at = :old WHERE event_id = :id"),
            {"old": _this_minute().replace(tzinfo=None) - timedelta(days=60), "id": event_id})
    with pytest.raises(credit.QuotaExceeded) as refused:
        await _hold(scope, "2")
    assert (refused.value.status.used, refused.value.status.reserved) == (0, 9)
    # Evidence of the real charge settles it and frees the rest.
    await stateless_credit.settle(**_usage(scope, event_id))
    await _hold(scope, "2")
