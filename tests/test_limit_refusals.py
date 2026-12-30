"""Refused inference calls through the mounted app: codes, headers, holds, counting and provider snapshots.

Storage, settlement, upstream secrets and the private Bifrost runtime are doubles; auth, route resolution, the
completion core, error envelopes and the provider client are the real ones.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from sdk_fixtures import model_key_principal
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from test_gemini_sdk_compat import boundary, catalog  # noqa: F401 — pytest fixture registration

from lumen.api.refusals import LimitRefused, credit_refused, limit_refused_handler
from lumen.main import app
from lumen.services import (
    api_key_store,
    credit,
    embeddings,
    limits,
    limits_view,
    provider_limits,
    stateless_credit,
    usage_rates,
)
from lumen.services.limits import LimitStatus

# The prefix alone selects key authentication; the key store is a double.
_AUTH = {"Authorization": f"Bearer {api_key_store._KEY_PREFIX}fixture"}
_MESSAGES = [{"role": "user", "content": "hello"}]
_CONTENTS = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
_CALLS = {
    "chat": ("/v1/chat/completions", {"model": "sdk-chat", "messages": _MESSAGES, "max_tokens": 32}, "sdk-chat"),
    "responses": ("/v1/responses", {"model": "sdk-chat", "input": "hello", "max_output_tokens": 32}, "sdk-chat"),
    "messages": ("/v1/messages", {"model": "claude-sdk", "messages": _MESSAGES, "max_tokens": 32}, "claude-sdk"),
    "gemini": ("/v1beta/models/gemini-sdk", _CONTENTS, "gemini-sdk"),
    "gemini-translated": ("/v1beta/models/sdk-chat", _CONTENTS, "sdk-chat"),
}
_CASES = [(protocol, stream) for protocol in _CALLS for stream in (False, True)]
_CONTRACT = {"X-Lumen-Bifrost-Contract": "single-attempt-v1", "X-Lumen-Upstream-Status": "429"}
_SNAPSHOT = {"requests": {"limit": 50, "remaining": 0, "resets_at": "2026-12-25T00:01:00Z"},
             "input_tokens": {"limit": 2_000_000, "remaining": None, "resets_at": None}}


def _status(kind: str = "user_monthly", **fields) -> LimitStatus:
    return LimitStatus(kind, Decimal("17990.5"), Decimal("4"), Decimal("18000"), datetime(2027, 1, 1, tzinfo=UTC), **fields)


@pytest.fixture
def caller(monkeypatch, boundary):  # noqa: F811
    """The mounted app with a model key, and every call the rates would count."""
    counted: list[tuple] = []

    async def verify_key(_raw):
        return model_key_principal(("models:read", "compat:completions:write", "embeddings:write"))

    def record(outcome, **call):
        assert (call["user_id"], call["api_key_id"], call["source"]) == ("u1", 7, "api")
        counted.append((outcome, call["model"]))

    monkeypatch.setattr(api_key_store, "verify_key", verify_key)
    monkeypatch.setattr(usage_rates, "record", record)
    boundary.counted = counted
    boundary.finished = []

    async def finish(event_id, *, uncertain, payer=None):
        boundary.finished.append(uncertain)

    monkeypatch.setattr(stateless_credit, "finish", finish)
    return boundary


async def _call(protocol: str, stream: bool) -> httpx.Response:
    path, body, _model = _CALLS[protocol]
    if protocol.startswith("gemini"):
        path += ":streamGenerateContent?alt=sse" if stream else ":generateContent"
    elif stream:
        body = {**body, "stream": True}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://lumen.test") as client:
        return await client.post(path, json=body, headers=_AUTH)


def _upstream(monkeypatch, answer) -> list[dict]:
    seen: list[dict] = []

    async def execute(request: Request):
        seen.append(await request.json())
        return answer(seen[-1])

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_kwargs: httpx.ASGITransport(
        app=Starlette(routes=[Route("/v1/execute", execute, methods=["POST"])])))
    return seen


def _rate_limited(**headers):
    return lambda _envelope: JSONResponse(
        {"error": {"code": "upstream_rejected", "message": "org-secret https://api.upstream.example/v1"}},
        status_code=429, headers={**_CONTRACT, **headers},
    )


def _reason(protocol: str, body: dict) -> tuple[str, str]:
    """The code and text where each protocol's client looks for them."""
    error = body["error"]
    if protocol.startswith("gemini"):
        assert (error["code"], error["status"]) == (429, "RESOURCE_EXHAUSTED")
        return error["details"][0]["reason"], error["message"]
    if protocol == "messages":
        assert (body["type"], error["type"]) == ("error", "rate_limit_error")
    return error["code"], error["message"]


@pytest.mark.parametrize("protocol,stream", _CASES)
async def test_upstream_rate_limit_is_a_429_with_its_wait_and_no_charge(caller, monkeypatch, protocol, stream):
    seen = _upstream(monkeypatch, _rate_limited(**{
        "X-Lumen-Upstream-Retry-After": "7", "X-Lumen-Upstream-Rate-Limit": json.dumps(_SNAPSHOT),
    }))
    response = await _call(protocol, stream)

    assert response.status_code == 429, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["X-Lumen-Limit-Source"] == "provider" and response.headers["Retry-After"] == "7"
    code, message = _reason(protocol, response.json())
    assert code == "provider_rate_limited"
    assert "Retry after 7 seconds" in message and "not a Lumen usage limit" in message
    assert "org-secret" not in response.text and "upstream.example" not in response.text
    # A known rejection releases the hold, is never retried and is counted once.
    assert len(seen) == 1 and caller.finished == [False] and caller.settled == []
    assert caller.counted == [("provider_limited", _CALLS[protocol][2])]


@pytest.mark.parametrize("value", [None, "-1", "1e3", "86401", "soon", "9" * 5000])
async def test_an_unusable_wait_is_left_out(caller, monkeypatch, value):
    _upstream(monkeypatch, _rate_limited(**({"X-Lumen-Upstream-Retry-After": value} if value else {})))
    response = await _call("messages", False)
    assert response.status_code == 429 and "Retry-After" not in response.headers
    assert response.headers["X-Lumen-Limit-Source"] == "provider"
    assert "Retry after" not in response.text


@pytest.mark.parametrize("protocol,stream", _CASES)
@pytest.mark.parametrize("stage", ["precheck", "reserve"])
async def test_lumen_refusal_names_its_limit_and_numbers(caller, monkeypatch, protocol, stream, stage):
    async def refuse(*_args, **kwargs):
        raise credit.QuotaExceeded("한도 초과", status=_status(), requested=kwargs.get("bound") and Decimal("12.5"))

    monkeypatch.setattr(*((credit, "precheck", refuse) if stage == "precheck" else (stateless_credit, "reserve", refuse)))
    seen = _upstream(monkeypatch, _rate_limited())
    response = await _call(protocol, stream)

    assert response.status_code == 429, response.text
    assert response.headers["X-Lumen-Limit-Source"] == "lumen" and "Retry-After" not in response.headers
    code, message = _reason(protocol, response.json())
    assert code == "user_monthly_limit"
    assert "Lumen usage limit" in message and "Used 17990.5, reserved 4, limit 18000 credits" in message
    assert "Resets at 2027-01-01T00:00:00Z" in message
    assert ("holds up to 12.5" in message) is (stage == "reserve")
    assert seen == [] and caller.finished == [] and caller.settled == []
    assert caller.counted == [("lumen_limited", _CALLS[protocol][2])]


@pytest.mark.parametrize("protocol,stream", _CASES)
async def test_domain_pool_refusal_never_shows_the_pool(caller, monkeypatch, protocol, stream):
    async def refuse(**_kwargs):
        raise credit.DomainCreditInsufficient()

    monkeypatch.setattr(stateless_credit, "reserve", refuse)
    response = await _call(protocol, stream)
    code, message = _reason(protocol, response.json())
    assert (response.status_code, code) == (429, "domain_credit_insufficient")
    assert response.headers["X-Lumen-Limit-Source"] == "lumen"
    assert not any(character.isdigit() for character in message)
    assert caller.counted == [("lumen_limited", _CALLS[protocol][2])]


@pytest.mark.parametrize("refusal", ["provider", "lumen"])
async def test_embeddings_keep_their_error_shape_and_gain_the_code(caller, monkeypatch, refusal):
    if refusal == "provider":
        _upstream(monkeypatch, _rate_limited(**{"X-Lumen-Upstream-Retry-After": "3"}))
    else:
        async def refuse(**_kwargs):
            raise credit.QuotaExceeded("한도 초과", status=_status("api_key_weekly", api_key_id=7))

        monkeypatch.setattr(stateless_credit, "reserve", refuse)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://lumen.test") as client:
        response = await client.post("/v1/embeddings", json={"model": "gemini-embed", "input": "hello"},
                                     headers=_AUTH)
    assert response.status_code == 429, response.text
    assert response.headers["X-Lumen-Limit-Source"] == refusal
    assert response.headers.get("Retry-After") == ("3" if refusal == "provider" else None)
    assert response.json()["error"]["code"] == (
        "provider_rate_limited" if refusal == "provider" else "api_key_weekly_limit")
    assert caller.counted == [(f"{refusal}_limited", "gemini-embed")]


async def test_native_refusal_keeps_402_and_detail_and_adds_the_limit():
    refused = credit_refused(credit.QuotaExceeded("월 사용 한도를 초과했습니다", status=_status()))
    response = await limit_refused_handler(None, refused)
    body = json.loads(response.body)
    assert (response.status_code, body["detail"], body["code"]) == (402, "월 사용 한도를 초과했습니다", "user_monthly_limit")
    assert response.headers["X-Lumen-Limit-Source"] == "lumen" and "Retry-After" not in response.headers
    assert body["resets_at"] == body["limit"]["resets_at"] == "2027-01-01T00:00:00Z"
    assert (body["limit"]["used"], body["limit"]["reserved"], body["limit"]["limit"]) == (17990.5, 4.0, 18000.0)

    pool = json.loads((await limit_refused_handler(None, credit_refused(credit.DomainCreditInsufficient()))).body)
    assert (pool["detail"], pool["code"], pool["limit"]) == ("domain_credit_insufficient",) * 2 + (None,)

    # A refusal without a known limit (an inactive wallet) and unrelated errors keep the bare shape.
    for plain in (credit_refused(credit.QuotaExceeded("비활성 지갑입니다")), LimitRefused(400, "bad", code=None)):
        response = await limit_refused_handler(None, plain)
        assert list(json.loads(response.body)) == ["detail"] and "X-Lumen-Limit-Source" not in response.headers


async def test_a_successful_call_is_counted_by_its_settlement_only(caller, monkeypatch):
    for protocol, stream in (("gemini", False), ("gemini", True), ("chat", False), ("chat", True)):
        assert (await _call(protocol, stream)).status_code == 200
    assert len(caller.settled) == 4 and caller.counted == []


async def test_other_upstream_failures_stay_errors_and_are_counted_once(caller, monkeypatch):
    for status in (400, 422, 500):
        _upstream(monkeypatch, lambda _envelope, status=status: JSONResponse(
            {"error": {"code": "upstream_rejected", "message": "no"}}, status_code=status,
            headers={**_CONTRACT, "X-Lumen-Upstream-Status": str(status)}))
        response = await _call("messages", False)
        assert response.status_code == 502 and "X-Lumen-Limit-Source" not in response.headers
    assert caller.counted == [("error", "claude-sdk")] * 3
    assert caller.finished == [False, False, True]


async def test_a_stream_cut_after_its_first_byte_is_one_error(caller, monkeypatch):
    chunk = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "sdk-chat",
             "choices": [{"index": 0, "delta": {"content": "par"}, "finish_reason": None}]}
    _upstream(monkeypatch, lambda _envelope: Response(
        f"data: {json.dumps(chunk)}\n\n", media_type="text/event-stream",
        headers={"X-Lumen-Bifrost-Contract": "single-attempt-v1"}))
    response = await _call("chat", True)
    assert response.status_code == 200 and "par" in response.text and "[DONE]" not in response.text
    assert caller.counted == [("error", "sdk-chat")] and caller.finished == [True]


# ── Provider snapshots ───────────────────────────────────────────────────────
async def _observed() -> None:
    while provider_limits._tasks:
        await next(iter(provider_limits._tasks))


@pytest.fixture(autouse=True)
def _fresh_observations():
    provider_limits._written.clear()


_ROUTE = {"model_name": "claude-sdk", "provider_type": "anthropic", "api_provider": "anthropic", "provider_id": 2}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("limited", [False, True])
async def test_the_latest_provider_limits_are_kept_on_success_and_on_429(caller, monkeypatch, stream, limited):
    headers = {"X-Lumen-Upstream-Rate-Limit": json.dumps(_SNAPSHOT)}
    message = {"id": "m", "type": "message", "role": "assistant", "model": "claude-sdk", "stop_reason": "end_turn",
               "content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 6, "output_tokens": 2}}
    success = (lambda _envelope: Response("data: [DONE]\n\n", media_type="text/event-stream", headers={
        "X-Lumen-Bifrost-Contract": "single-attempt-v1", **headers})) if stream else (
        lambda _envelope: JSONResponse(message, headers={"X-Lumen-Bifrost-Contract": "single-attempt-v1", **headers}))
    _upstream(monkeypatch, _rate_limited(**headers) if limited else success)
    await _call("messages", stream)
    await _observed()

    [entry] = await provider_limits.visible([_ROUTE, {**_ROUTE, "model_name": "never-called"}])
    assert (entry["provider"], entry["model"]) == ("anthropic", "claude-sdk")
    assert entry["requests"] == _SNAPSHOT["requests"] and entry["input_tokens"] == _SNAPSHOT["input_tokens"]
    assert entry["output_tokens"] is None and entry["tokens"] is None
    assert set(entry) == {"provider", "model", "observed_at", "requests", "input_tokens", "output_tokens", "tokens"}
    # The routes read it through the catalog this caller can discover.
    principal = model_key_principal(("compat:completions:write",))
    assert await limits_view._provider_limits(principal) == [entry]
    hidden = {**_ROUTE, "required_scopes": ["native:tools:execute"]}
    with monkeypatch.context() as patch:
        patch.setattr(limits_view.routing, "list_api_models", AsyncMock(return_value=[hidden]))
        assert await limits_view._provider_limits(principal) == []
    # Not another connection's model of the same name, and not a day-old value.
    assert await provider_limits.visible([{**_ROUTE, "provider_id": 9}]) == []
    assert await provider_limits.visible([_ROUTE], now=datetime.now(UTC) + timedelta(hours=25)) == []


@pytest.mark.parametrize("raw", ["", "nope", "[]", "null", "{}", '{"requests": 5}', '{"requests": {"limit": -1}}',
                                 '{"requests": {"limit": "50"}}', '{"requests": {"limit": 1}' + " " * 5000 + "}"])
async def test_unusable_snapshots_are_ignored(raw):
    provider_limits.observe({provider_limits.HEADER: raw}, provider="anthropic", model="claude-sdk", account=None)
    assert not provider_limits._tasks


async def test_a_snapshot_store_failure_never_reaches_the_call(caller, monkeypatch):
    async def broken():
        raise ConnectionError("redis is down")

    monkeypatch.setattr(provider_limits, "_get_redis", broken)
    _upstream(monkeypatch, _rate_limited(**{"X-Lumen-Upstream-Rate-Limit": json.dumps(_SNAPSHOT)}))
    assert (await _call("messages", False)).status_code == 429
    await _observed()
    assert await provider_limits.visible([_ROUTE]) == []


def test_refusal_vocabulary_is_the_published_one():
    assert limits.REFUSAL_CODES == {"api_key_monthly_limit", "api_key_weekly_limit", "user_monthly_limit",
                                    "user_weekly_limit", "domain_credit_insufficient"}
    assert limits.refusal_headers("user_weekly_limit", 5) == {"X-Lumen-Limit-Source": "lumen"}
    assert limits.refusal_headers("provider_rate_limited", 5) == {"X-Lumen-Limit-Source": "provider", "Retry-After": "5"}
    assert limits.refusal_headers("embedding_error", 5) == limits.refusal_headers(None) == {}
    assert embeddings.EmbeddingError(502, "x").code is None
