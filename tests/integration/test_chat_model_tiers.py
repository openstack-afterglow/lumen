"""Model tier REST, durable provider boundaries, and prepaid accounting."""

import json
import os
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from lumen.crypto import encrypt_chat_content
from lumen.db import close_db, get_session_factory, init_db
from lumen.models.billing import DomainCreditLedger, DomainCreditPool
from lumen.models.chat_contracts import ChatFeatureOptions
from lumen.models.chat_db import ChatConversation, ChatMessage, ChatMessageGraph, LlmProvider, UserWallet
from lumen.models.chat_infrastructure import ChatProjectAgentQuota
from lumen.models.chat_runs import ChatModelCallReservation, ChatRun, ChatRunSegment
from lumen.services import chat_admission, conversation_store, graph, inference_authority, provider_client
from lumen.services.domain_credit import current_period
from lumen.services.durable_runs import execution
from lumen.services.provider_errors import AuthenticationError, InternalServerError, RateLimitError
from lumen.services.providers import repository, routing
from lumen.services.run_store import replay_events
from lumen.services.usage_breakdown import UsageBreakdown

pytestmark = pytest.mark.integration
_URL = "/v1/admin/model-tiers"
_MESSAGES = [{"role": "user", "content": "Synthetic input."}]


@pytest.fixture
async def catalog(monkeypatch):
    init_db(os.environ["DATABASE_URL"], pool_size=4, max_overflow=0)
    factory = get_session_factory()
    monkeypatch.setattr(inference_authority, "authorize_api_key_in_transaction", AsyncMock())
    scope = uuid4().hex
    providers = []
    rows = {}
    for name, margin in (("primary", 1), ("spare", 2)):
        providers.append((await repository.create_provider(
            name=f"fixture-{name}-{scope}", api_base="https://provider.example/v1", api_key="fixture-key",
            margin_multiplier=margin,
        ))["id"])
    for index, name in enumerate(("primary", "spare", "later", "foreign", "inactive", "embedding"), 1):
        rows[name] = (await repository.create_model(
            provider_id=providers[int(name != "primary")], model_name=f"fixture-{name}",
            input_price_per_million=index, output_price_per_million=None if name == "embedding" else index,
            capabilities={"context_limit": 8192}, is_active=name != "inactive",
            model_kind="embedding" if name == "embedding" else "text",
        ))["id"]
    try:
        yield scope, factory, rows
    finally:
        async with factory() as session, session.begin():
            runs = select(ChatRun.id).where(ChatRun.project_id == scope)
            await session.execute(delete(ChatModelCallReservation).where(ChatModelCallReservation.run_id.in_(runs)))
            for entity, predicate in (
                (ChatRun, ChatRun.project_id == scope), (ChatConversation, ChatConversation.project_id == scope),
                (ChatMessageGraph, ChatMessageGraph.project_id == scope),
                (DomainCreditLedger, DomainCreditLedger.domain_id == scope),
                (DomainCreditPool, DomainCreditPool.domain_id == scope),
                (ChatProjectAgentQuota, ChatProjectAgentQuota.project_id == scope),
                (UserWallet, UserWallet.user_id == scope), (LlmProvider, LlmProvider.id.in_(providers)),
            ):
                await session.execute(delete(entity).where(predicate))
        await close_db()


def _tiers(*, exp=(), slow=(), default=(), smol=(), **roles):
    return {
        "tiers": {"exp": list(exp), "slow": list(slow), "default": list(default), "smol": list(smol)},
        "role_defaults": {role: roles.get(role) for role in
                          ("search", "image", "tts", "stt", "realtime", "embedding", "decision")},
    }


async def test_model_tier_endpoints_require_admin(non_admin_client):
    assert (await non_admin_client.get(_URL)).status_code == 403
    assert (await non_admin_client.put(_URL, json=_tiers())).status_code == 403


async def test_admin_tiers_replace_clear_and_project_catalog(catalog, admin_client):
    _, factory, rows = catalog
    primary, spare, later = rows["primary"], rows["spare"], rows["later"]
    selected = _tiers(default=[spare, primary], exp=[primary, later], embedding=rows["embedding"])
    write = await admin_client.put(_URL, json=selected)
    assert (write.status_code, write.headers["cache-control"], write.content) == (204, "no-store", b"")
    read = await admin_client.get(_URL)
    assert read.headers["cache-control"] == "no-store"
    assert read.json() == selected
    for path in ("/v1/admin/models", "/v1/chat/models?model_kind=text"):
        response = await admin_client.get(path)
        models = {row["id"]: row for row in response.json()}
        assert models[primary]["tiers"] == [{"tier": "default", "position": 2}, {"tier": "exp", "position": 1}]
        assert models[spare]["tiers"] == [{"tier": "default", "position": 1}]
    embedding = {row["id"]: row for row in (await admin_client.get("/v1/admin/models")).json()}[rows["embedding"]]
    assert embedding["role_defaults"] == ["embedding"] and embedding["tiers"] == []
    for invalid in (
        _tiers(default=[primary, primary]),
        _tiers(default=[rows["inactive"]]),
        _tiers(default=[rows["embedding"]]),
        _tiers(default=[2**63 - 1]),
        _tiers(default=list(range(1, 18))),
        _tiers(image=primary),
        _tiers(embedding=primary),
        _tiers(search=primary),
        {"tiers": {"default": [primary]}, "role_defaults": {}},
        {**_tiers(), "extra": 1},
    ):
        rejected = await admin_client.put(_URL, json=invalid)
        assert (rejected.status_code, rejected.headers["cache-control"]) == (400, "no-store")
        assert (await admin_client.get(_URL)).json() == read.json()
    assert (await admin_client.put(_URL, json=_tiers(default=[primary]))).status_code == 204
    assert (await admin_client.get(_URL)).json() == _tiers(default=[primary])
    # Deleting a model removes it from every chain and default.
    assert (await admin_client.put(_URL, json=_tiers(default=[primary, spare], smol=[spare]))).status_code == 204
    await repository.delete_model(spare)
    assert (await admin_client.get(_URL)).json() == _tiers(default=[primary])
    assert (await admin_client.put(_URL, json=_tiers())).status_code == 204
    assert (await admin_client.get(_URL)).json() == _tiers()


async def _run(catalog, *, alternatives=("spare", "later"), paid=False):
    scope, factory, rows = catalog
    await repository.set_model_tiers(_tiers(
        exp=[rows["foreign"]], default=[rows["primary"], *(rows[name] for name in alternatives)],
    ))
    route = {**await routing.resolve_model_by_id(rows["primary"]), "fallback_tier": "default"}
    features = ChatFeatureOptions().model_dump(mode="json", by_alias=True)
    payload = {"features": features, "max_tokens": 128, "reasoning_effort": "auto"}
    capability, pricing = chat_admission._run_snapshots(route, features)
    conversation = await conversation_store.create_conversation(
        user_id=scope, project_id=scope, title="fixture", model_name=route["model_name"],
    )
    run_id = str(uuid4())
    async with factory() as session, session.begin():
        if paid:
            session.add(DomainCreditPool(domain_id=scope, balance_credits=Decimal(100), period_start=current_period()))
        session.add(ChatRun(
            id=run_id, run_scope="conversation", run_kind="completion", conversation_id=conversation["id"],
            user_id=scope, project_id=scope, payer_domain_id=scope if paid else None,
            model_name=route["model_name"], capability_snapshot=capability, pricing_snapshot=pricing,
            request_payload=encrypt_chat_content(json.dumps(payload)), client_request_id=run_id,
            request_fingerprint=run_id, fingerprint_version=1, execution_protocol_version=1,
            status="running", lease_owner="worker", lease_expires_at=execution._now() + timedelta(minutes=1),
        ))
    return run_id, route, pricing


async def _stream(catalog, run, *, paid=False):
    scope, _, _ = catalog
    run_id, route, _ = run
    hooks = execution._DurableExecutionHooks(run_id=run_id, owner="worker", credit_bounded=paid)
    return [event async for event in graph.stream(
        model=route["model_name"], messages=_MESSAGES, project_id=scope, user_id=scope,
        api_base=route["api_base"], custom_llm_provider=route["provider_type"],
        execution_hooks=hooks, max_tokens=128, reasoning_effort="auto", tools_enabled=False,
    )]


async def _events(factory, run_id):
    async with factory() as session:
        return await replay_events(session, await session.get(ChatRun, run_id), after_seq=0)


async def test_fallback_is_ranked_committed_billed_and_replayed(catalog, monkeypatch):
    scope, factory, rows = catalog
    run = await _run(catalog, paid=True)
    run_id, route, pricing = run
    calls = []

    async def stream(**params):
        calls.append(params["model"])
        if params["model"] == "fixture-primary":
            raise InternalServerError(status_code=503)

        async def upstream():
            yield {"choices": [{"delta": {"content": "replacement"}}]}
            yield {"usage": {"prompt_tokens": 2, "completion_tokens": 3}}

        return upstream()

    monkeypatch.setattr(provider_client, "acompletion_stream", stream)
    assert any(e.get("text") == "replacement" for e in await _stream(catalog, run, paid=True))
    assert calls == ["fixture-primary", "fixture-spare"]
    events = [event for event in await _events(factory, run_id) if event.type == "model_fallback"]
    assert [event.payload.model_dump() for event in events] == [{
        "kind": "model_fallback", "from_model_row_id": rows["primary"], "to_model_row_id": rows["spare"],
        "reason_code": "provider_unavailable",
    }]
    async with factory() as session:
        locked = await session.get(ChatRun, run_id)
        assert (await session.get(ChatMessage, locked.assistant_message_id)).model_name == "fixture-spare"
        failed = await session.get(ChatModelCallReservation, (run_id, "provider:0:1"))
        paid_spare = await session.get(ChatModelCallReservation, (run_id, "provider:0:2"))
        assert (failed.status, failed.actual_credits) == ("unknown", None)
        assert paid_spare.status == "settled"
        assert paid_spare.actual_credits == Decimal(str(pricing["chat_credit_per_usd"])) * Decimal("0.000020")
        assert (await session.get(DomainCreditPool, scope)).balance_credits == 100 - paid_spare.actual_credits
    receipts = await execution._completed_provider_usage(run_id)
    cost, components = execution._provider_usage_cost_from_receipts(
        receipts, pricing_snapshot=pricing, expected_usage=UsageBreakdown.from_totals(2, 3),
        model_name=route["model_name"], metadata={"provider_id": route["provider_id"]},
    )
    assert cost.raw_cost == Decimal("0.000010")
    assert {item["model_name"] for item in components} == {"fixture-spare"}
    assert {item["metadata"]["model_id"] for item in components} == {rows["spare"]}

    await repository.set_model_tiers(_tiers(default=[rows["later"], rows["primary"]]))
    assert any(e.get("text") == "replacement" for e in await _stream(catalog, run, paid=True))
    assert calls == ["fixture-primary", "fixture-spare"]
    assert len([event for event in await _events(factory, run_id) if event.type == "model_fallback"]) == 1


@pytest.mark.parametrize("scenario,expected_models,expected_code", [
    ("authentication", ["primary"], "provider_result_unknown"),
    ("partial_text", ["primary"], "provider_result_unknown"),
    ("partial_tool", ["primary"], "provider_result_unknown"),
    ("replacement_partial_text", ["primary", "spare"], "provider_upstream_outcome_unknown"),
    ("exhausted", ["primary", "spare", "later"], "provider_upstream_outcome_unknown"),
    ("cross_tier", ["primary"], "provider_upstream_outcome_unknown"),
])
async def test_fallback_only_before_output_and_never_across_tiers(
    catalog, monkeypatch, scenario, expected_models, expected_code,
):
    _, factory, _ = catalog
    run = await _run(catalog, alternatives=() if scenario == "cross_tier" else ("spare", "later"))
    calls = []

    async def stream(**params):
        calls.append(params["model"].removeprefix("fixture-"))
        if scenario == "authentication":
            raise AuthenticationError()
        if scenario.startswith("partial_") or (scenario == "replacement_partial_text" and calls[-1] == "spare"):
            async def upstream():
                delta = {"content": "partial"} if scenario.endswith("text") else {
                    "tool_calls": [{"index": 0, "id": "tool-1", "function": {"name": "lookup"}}],
                }
                yield {"choices": [{"delta": delta}]}
                raise InternalServerError(status_code=503)

            return upstream()
        if calls[-1] == "primary":
            raise InternalServerError(status_code=503)
        raise RateLimitError()

    monkeypatch.setattr(provider_client, "acompletion_stream", stream)
    events = await _stream(catalog, run)
    assert calls == expected_models
    assert [e.get("code") for e in events if e["type"] == "error"] == [expected_code]
    async with factory() as session:
        statuses = (await session.execute(select(ChatRunSegment.status).where(ChatRunSegment.run_id == run[0]))).scalars()
        assert list(statuses) == ["failed"] * len(calls)
    assert len([event for event in await _events(factory, run[0]) if event.type == "model_fallback"]) == len(calls) - 1


async def test_fallback_skips_inactive_and_uses_next_eligible_row(catalog, monkeypatch):
    _, factory, rows = catalog
    run = await _run(catalog)
    await repository.update_model(rows["spare"], {"is_active": False})
    calls = []

    async def stream(**kwargs):
        calls.append(kwargs["model"])
        if len(calls) == 1:
            raise InternalServerError(status_code=503)

        async def upstream():
            yield {"choices": [{"delta": {"content": "still available"}}]}

        return upstream()

    monkeypatch.setattr(provider_client, "acompletion_stream", stream)
    result = await _stream(catalog, run)
    assert any(e.get("text") == "still available" for e in result)
    assert calls == ["fixture-primary", "fixture-later"]
    events = [event for event in await _events(factory, run[0]) if event.type == "model_fallback"]
    assert [e.payload.to_model_row_id for e in events] == [rows["later"]]


async def test_restart_cannot_dispatch_started_replacement_again(catalog, monkeypatch):
    _, factory, rows = catalog
    run = await _run(catalog)
    run_id = run[0]
    hooks = execution._DurableExecutionHooks(run_id=run_id, owner="worker")
    await hooks.provider_started(round_index=0, attempt=1)
    decision = await hooks.replace_failed_provider(
        round_index=0, attempt=1, error=InternalServerError(status_code=503), replacement=None,
        messages=_MESSAGES, tool_schemas=[],
    )
    await hooks.provider_started(round_index=0, attempt=2, replacement=decision["_fallback_next"])
    await repository.set_model_tiers(_tiers(default=[rows["primary"], rows["later"], rows["spare"]]))

    async def never_send(**kwargs):
        pytest.fail(f"restart dispatched {kwargs['model']} after losing a started attempt")

    monkeypatch.setattr(provider_client, "acompletion_stream", never_send)
    result = await _stream(catalog, run)
    assert [e.get("code") for e in result if e["type"] == "error"] == ["provider_result_unknown"]
    events = [event for event in await _events(factory, run_id) if event.type == "model_fallback"]
    assert [e.payload.to_model_row_id for e in events] == [rows["spare"]]
