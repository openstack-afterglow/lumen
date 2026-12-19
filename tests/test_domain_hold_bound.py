"""A domain payer's hold for a route without a bounded catalog entry is sized from the request when provable."""

from decimal import Decimal

import pytest

from lumen.models.billing import Payer
from lumen.services import completion_api as core

CONTEXT = 1_000_000
OWNER = {"user_id": "svc-user", "project_id": "svc-project", "api_key_id": 7}
DOMAIN = Payer("domain", None, "domain-a")


def _route():
    return {
        "model_name": "claude-fixture",
        "margin_multiplier": Decimal("1"),
        "capabilities": {"context_limit": CONTEXT, "output_budget_enforced": True, "max_output_tokens": 64_000},
    }


@pytest.fixture
def held(monkeypatch):
    seen: list[Decimal] = []

    async def reserve(**kwargs):
        seen.append(kwargs["bound"])

    monkeypatch.setattr(core, "_bounded_openai_model", lambda route: None)
    monkeypatch.setattr(core, "frozen_token_pricing", lambda route: {
        "input_price_per_token": Decimal("0.000003"), "output_price_per_token": Decimal("0.000015"),
        "long_context_threshold_tokens": 200_000,
    })
    monkeypatch.setattr(core.get_settings(), "chat_credit_per_usd", 1.0)
    monkeypatch.setattr(core.stateless_credit, "reserve", reserve)
    return seen


async def _hold(messages, *, tools=None, options=None):
    return await core._reserve_online(
        _route(), messages=messages, tools=tools, max_output=1024, payer=DOMAIN,
        prompt_options=options or {}, **OWNER,
    )


async def test_plain_text_request_holds_its_own_size_not_the_whole_context(held):
    hold = await _hold([{"role": "user", "content": "x" * 2000}], options={"system": [
        {"type": "text", "text": "be brief", "cache_control": {"type": "ephemeral"}}]})
    assert hold.input_bound < 10_000 < CONTEXT
    assert held[0] < Decimal("0.1")


async def test_bound_never_drops_below_the_serialized_request_size(held):
    # Every token is at least one UTF-8 byte, so multi-byte text must not shrink the byte-based bound.
    text = "한" * 3000
    hold = await _hold([{"role": "user", "content": text}])
    assert hold.input_bound >= len(text.encode("utf-8"))


@pytest.mark.parametrize("block", [
    {"type": "image", "source": {"type": "base64", "data": "AAAA"}},
    {"type": "document", "source": {"type": "base64", "data": "AAAA"}},
    {"type": "input_audio", "input_audio": {"data": "AAAA"}},
    {"type": "some_future_block", "payload": "x"},
])
async def test_provider_measured_content_keeps_the_whole_context(held, block):
    hold = await _hold([{"role": "user", "content": [{"type": "text", "text": "hi"}, block]}])
    assert hold.input_bound == CONTEXT


async def test_schema_subtrees_do_not_look_like_content_blocks(held):
    tool = {"name": "run", "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}}}}
    hold = await _hold([{"role": "user", "content": "hi"}], tools=[tool])
    assert hold.input_bound < 10_000


async def test_oversized_request_is_still_capped_by_the_context(held):
    hold = await _hold([{"role": "user", "content": "x" * (CONTEXT + 10)}])
    assert hold.input_bound == CONTEXT
