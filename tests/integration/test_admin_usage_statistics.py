"""Real MariaDB contract for the administrator user and domain usage views."""
from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete

from lumen.db import close_db, get_session_factory, init_db
from lumen.models.billing import DomainCreditPool
from lumen.models.chat_db import ChatApiKey, ChatUsageLog, UserWallet
from lumen.services import admin_usage, api_key_store, credit, domain_credit

pytestmark = pytest.mark.integration

# Far above anything another test seeds, so these rows lead the unfiltered ranking.
BIG = Decimal("9000000000")


@pytest.fixture
async def ledger():
    init_db(os.environ["DATABASE_URL"], pool_size=4, max_overflow=0)
    factory = get_session_factory()
    nonce = uuid.uuid4().hex[:12]
    dom_a, dom_b = f"stat-a-{nonce}", f"stat-b-{nonce}"
    heavy, light, outsider = f"heavy-{nonce}", f"light-{nonce}", f"out-{nonce}"

    key, _raw = api_key_store._new_key(
        f"batch-{nonce}", ("compat:completions:write",), expires_at=None, key_kind="service",
        credential_kind="api_key", created_by_user_id=heavy, owner_domain_id=dom_a,
    )
    personal, _raw2 = api_key_store._new_key(
        f"john-{nonce}", ("compat:completions:write",), expires_at=None, key_kind="personal",
        credential_kind="api_key", created_by_user_id=outsider, owner_user_id=outsider,
    )
    async with factory() as session, session.begin():
        session.add_all([key, personal])
    service_user = f"lumen:key:{key.id}"

    def row(name, user_id, domain, credits, *, prompt=100, completion=50, **fields):
        return ChatUsageLog(
            event_id=f"{name}-{nonce}", project_id="stat-project", user_id=user_id, domain_id=domain,
            model_name="stat-model", provider="fixture", prompt_tokens=prompt, completion_tokens=completion,
            credited_cost=Decimal(credits), raw_cost=Decimal("0.5"), pricing_status="priced",
            conversation_id=fields.pop("conversation_id", str(uuid.uuid4())), **fields,
        )

    old = datetime.now(UTC) - timedelta(days=45)
    shared_conversation = str(uuid.uuid4())
    rows = [
        row("h1", heavy, dom_a, BIG, prompt=1000, completion=500, conversation_id=shared_conversation),
        row("h2", heavy, dom_a, "10", conversation_id=shared_conversation),
        row("h-pool", heavy, dom_a, "5", billing_scope="domain", payer_domain_id=dom_a),
        row("h-system", heavy, dom_a, "777", source="system"),
        row("l1", light, dom_a, "20"),
        row("l-old", light, dom_a, "300", created_at=old),
        row("svc", service_user, dom_a, "40", source="api", api_key_id=key.id,
            billing_scope="domain", payer_domain_id=dom_a),
        row("o1", outsider, dom_b, "30"),
        row("o-legacy", outsider, None, "3"),
        # A personal API key has no domain: its usage is the owner's, paid from the owner's wallet.
        row("o-key", outsider, None, "7", source="api", api_key_id=personal.id, billing_scope="user"),
    ]
    async with factory() as session, session.begin():
        session.add_all(rows)
        session.add(DomainCreditPool(domain_id=dom_a, balance_credits=Decimal(100), period_start=domain_credit.current_period()))
    await credit.set_user_quota(light, monthly_credit_limit=Decimal(500), weekly_credit_limit=Decimal(200))
    try:
        yield {"a": dom_a, "b": dom_b, "heavy": heavy, "light": light, "outsider": outsider,
               "service": service_user, "key": key.id, "personal": personal.id, "personal_name": f"john-{nonce}", "key_name": f"batch-{nonce}", "key_prefix": key.key_prefix}
    finally:
        async with factory() as session, session.begin():
            await session.execute(delete(ChatUsageLog).where(ChatUsageLog.event_id.like(f"%-{nonce}")))
            await session.execute(delete(ChatApiKey).where(ChatApiKey.id.in_((key.id, personal.id))))
            await session.execute(delete(UserWallet).where(UserWallet.user_id == light))
            await session.execute(delete(DomainCreditPool).where(DomainCreditPool.domain_id.in_((dom_a, dom_b))))
        await close_db()


async def test_default_view_ranks_users_and_service_keys_without_any_filter(ledger):
    result = await admin_usage.user_usage()

    assert result["period"] == "month"
    assert result["domain_id"] is None
    assert result["items"][0]["user_id"] == ledger["heavy"]
    by_id = {item["user_id"]: item for item in result["items"]}
    heavy = by_id[ledger["heavy"]]
    # Month window, system rows excluded: h1 + h2 + h-pool.
    assert heavy["request_count"] == 3
    assert heavy["prompt_tokens"] == 1000 + 100 + 100
    assert heavy["completion_tokens"] == 500 + 50 + 50
    assert heavy["total_tokens"] == heavy["prompt_tokens"] + heavy["completion_tokens"]
    assert heavy["conversation_count"] == 2
    assert heavy["credited_cost"] == pytest.approx(float(BIG + 15))
    assert heavy["domain_credited_cost"] == pytest.approx(5.0)
    assert heavy["domain_ids"] == [ledger["a"]]
    assert heavy["kind"] == "user" and heavy["service_key"] is None
    assert heavy["quota"]["user_id"] == ledger["heavy"]
    assert heavy["quota"]["monthly_limit_source"] == "default"


async def test_service_key_is_a_user_row_without_a_personal_quota(ledger):
    result = await admin_usage.user_usage(domain_id=ledger["a"])

    service = {item["user_id"]: item for item in result["items"]}[ledger["service"]]
    assert service["kind"] == "service_key"
    assert service["service_key"] == {
        "api_key_id": ledger["key"], "name": ledger["key_name"], "key_prefix": ledger["key_prefix"],
        "owner_domain_id": ledger["a"], "is_active": True,
    }
    assert service["quota"] is None
    assert service["domain_credited_cost"] == pytest.approx(40.0)


async def test_domain_filter_period_and_quota_overrides(ledger):
    month = await admin_usage.user_usage(domain_id=ledger["a"])
    assert [item["user_id"] for item in month["items"]] == [ledger["heavy"], ledger["service"], ledger["light"]]
    assert month["totals"]["active_users"] == 3
    assert month["totals"]["request_count"] == 3 + 1 + 1

    light = {item["user_id"]: item for item in month["items"]}[ledger["light"]]
    assert light["credited_cost"] == pytest.approx(20.0)
    assert light["quota"]["monthly_limit_source"] == "user"
    assert light["quota"]["configured_monthly_credit_limit"] == "500.00000000"
    assert light["quota"]["weekly_credit_limit"] == "200.00000000"

    ninety = await admin_usage.user_usage(domain_id=ledger["a"], period="90d")
    assert {item["user_id"]: item for item in ninety["items"]}[ledger["light"]]["credited_cost"] == pytest.approx(320.0)

    other = await admin_usage.user_usage(domain_id=ledger["b"])
    assert [item["user_id"] for item in other["items"]] == [ledger["outsider"]]
    assert other["items"][0]["credited_cost"] == pytest.approx(30.0)


async def test_user_row_tells_personal_api_key_use_from_web_use(ledger):
    result = await admin_usage.user_usage()

    by_id = {item["user_id"]: item for item in result["items"]}
    outsider = by_id[ledger["outsider"]]
    # Three requests: web in domain b, one legacy web row, and one personal-key request with no domain.
    assert (outsider["web_request_count"], outsider["api_request_count"]) == (2, 1)
    assert outsider["api_keys"] == [{
        "api_key_id": ledger["personal"], "name": ledger["personal_name"], "key_kind": "personal", "request_count": 1,
    }]
    assert by_id[ledger["heavy"]]["api_keys"] == [] and by_id[ledger["heavy"]]["api_request_count"] == 0
    service = by_id[ledger["service"]]
    assert service["api_request_count"] == 1 and service["api_keys"][0]["key_kind"] == "service"


async def test_sort_and_pagination(ledger):
    by_requests = await admin_usage.user_usage(domain_id=ledger["a"], sort="requests", limit=1)
    assert [item["user_id"] for item in by_requests["items"]] == [ledger["heavy"]]
    assert by_requests["has_more"] is True

    second = await admin_usage.user_usage(domain_id=ledger["a"], sort="requests", limit=1, offset=1)
    assert len(second["items"]) == 1 and second["items"][0]["user_id"] != ledger["heavy"]
    last = await admin_usage.user_usage(domain_id=ledger["a"], limit=5, offset=2)
    assert last["has_more"] is False


async def test_domain_usage_lists_usage_legacy_rows_and_idle_pools(ledger):
    result = await admin_usage.domain_usage()

    by_domain = {item["domain_id"]: item for item in result["items"]}
    dom_a = by_domain[ledger["a"]]
    assert dom_a["active_users"] == 2 and dom_a["active_service_keys"] == 1
    assert dom_a["request_count"] == 5
    assert dom_a["credited_cost"] == pytest.approx(float(BIG + 75))
    assert dom_a["domain_credited_cost"] == pytest.approx(45.0)
    assert dom_a["pool"]["balance_credits"] == "100.00000000"
    dom_b = by_domain[ledger["b"]]
    assert dom_b["pool"] is None and dom_b["active_users"] == 1
    assert by_domain[ledger["a"]]["unattributed"] is None
    assert result["items"][0]["domain_id"] == ledger["a"]
    # No-domain rows are two groups: personal API key usage and rows from before domains were recorded.
    loose = {item["unattributed"]: item for item in result["items"] if item["domain_id"] is None}
    assert set(loose) == {"personal_key", "legacy"}
    assert loose["personal_key"]["credited_cost"] >= 7 and loose["personal_key"]["pool"] is None
    assert loose["legacy"]["credited_cost"] >= 3
