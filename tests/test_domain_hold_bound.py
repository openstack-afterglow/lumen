"""A domain payer's hold for a route without a bounded catalog entry is sized from the request when provable."""

import base64
import io
from decimal import Decimal

import pytest
from PIL import Image

from lumen.models.billing import Payer
from lumen.services import completion_api as core
from lumen.services import request_bounds

CONTEXT = 1_000_000
OWNER = {"user_id": "svc-user", "project_id": "svc-project", "api_key_id": 7}
DOMAIN = Payer("domain", None, "domain-a")


def _route(provider_type="openai_compatible"):
    return {
        "model_name": "claude-fixture", "provider_type": provider_type,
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


async def _hold(messages, *, tools=None, options=None, provider_type="openai_compatible"):
    return await core._reserve_online(
        _route(provider_type), messages=messages, tools=tools, max_output=1024, payer=DOMAIN,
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


# ── Native Claude and Gemini shapes ──────────────────────────────────────────
COMPACTION = {"edits": [{"type": "compact_20260112", "trigger": {"type": "input_tokens", "value": 850_000}}]}


def _png(width, height):
    out = io.BytesIO()
    Image.effect_noise((width, height), 100).save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


def _bound(content, *, tools=None, options=None, provider="anthropic", model="claude-sonnet-5-5"):
    messages = [{"role": "user", "content": content}]
    return request_bounds.input_token_bound(messages, tools, options, provider_type=provider, model_name=model)


async def test_the_compaction_lumen_arms_itself_no_longer_holds_the_whole_context(held):
    """Regression: every Claude Messages call carried this edit and held 1M tokens."""
    route = {**_route("anthropic"), "model_name": "claude-sonnet-5-5"}
    options = core._with_passthrough_compaction({"system": "be brief"}, resolved=route, protocol="anthropic")
    assert options["context_management"]["edits"][0]["type"] == "compact_20260112"
    hold = await core._reserve_online(
        route, messages=[{"role": "user", "content": "x" * 3000}], tools=None, max_output=1024, payer=DOMAIN,
        prompt_options=options, **OWNER)
    assert 3000 < hold.input_bound < 10_000


@pytest.mark.parametrize("content,tools,options", [
    ("hi", None, {"context_management": COMPACTION}),
    ("hi", None, {"context_management": {"edits": [{"type": "clear_tool_uses_20250919", "trigger": {
        "type": "tool_uses", "value": 3}}, {"type": "clear_thinking_20251015", "keep": {
            "type": "thinking_turns", "value": 1}}]}}),
    ("hi", None, {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high", "format": {
        "type": "json_schema", "schema": {"type": "object"}}, "task_budget": {"type": "tokens", "total": 20_000}}}),
    ("hi", [{"name": "run", "input_schema": {"type": "object"}, "cache_control": {"type": "ephemeral"}}], None),
    ("hi", [{"type": "bash_20250124", "name": "bash"}, {"type": "memory_20250818", "name": "memory"}], None),
    ([{"type": "tool_use", "id": "t", "name": "run", "input": {"type": "file", "nested": [{"type": "url"}]}}], None, None),
    ([{"type": "tool_result", "tool_use_id": "t", "content": [{"type": "text", "text": "ok"}]}], None, None),
    ([{"type": "thinking", "thinking": "a", "signature": "b"}, {"type": "redacted_thinking", "data": "c"}], None, None),
    ([{"type": "document", "title": "n", "source": {"type": "text", "media_type": "text/plain", "data": "x" * 900}}],
     None, None),
    ([{"type": "document", "source": {"type": "content", "content": [{"type": "text", "text": "x"}]}}], None, None),
    ([{"type": "image", "source": {"type": "url", "url": "https://example.test/a.png"}}], None, None),
    ([{"type": "image", "source": {"type": "file", "file_id": "file_1"}}], None, None),
])
def test_common_claude_shapes_are_bounded_by_the_request(content, tools, options):
    bound = _bound(content, tools=tools, options=options)
    assert bound is not None and bound < 12_000


@pytest.mark.parametrize("content,tools,options", [
    ([{"type": "document", "source": {"type": "url", "url": "https://example.test/a.pdf"}}], None, None),
    ([{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "AAAA"}}], None, None),
    ([{"type": "document", "source": {"type": "file", "file_id": "f"}}], None, None),
    ([{"type": "document", "citations": {"enabled": True}, "source": {"type": "text", "data": "a.b."}}], None, None),
    ([{"type": "document", "source": {"type": "content", "content": [{"type": "document", "source": {
        "type": "url", "url": "u"}}]}}], None, None),
    ([{"type": "tool_result", "content": [{"type": "tool_reference", "tool_name": "x"}]}], None, None),
    ("hi", [{"type": "web_search_20250305", "name": "web_search"}], None),
    ("hi", None, {"context_management": {"edits": [{"type": "future_edit"}]}}),
    ("hi", None, {"context_management": {"edits": [{"type": "compact_20260112", "trigger": {
        "type": "input_tokens", "value": "x"}}]}}),
    # Compaction could run, so the prompt may be billed more than once.
    ("x" * 60_000, None, {"context_management": {"edits": [{"type": "compact_20260112", "trigger": {
        "type": "input_tokens", "value": 50_000}}]}}),
    ("x" * 150_000, None, {"context_management": {"edits": [{"type": "compact_20260112"}]}}),
])
def test_unprovable_claude_shapes_keep_the_whole_context(content, tools, options):
    assert _bound(content, tools=tools, options=options) is None


@pytest.mark.parametrize("size,tokens", [((200, 200), 64), ((1000, 1000), 1296), ((3840, 2160), 4784)])
def test_claude_images_count_patches_up_to_the_documented_maximum(size, tokens):
    data = _png(*size)
    native = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}
    translated = {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}
    base = _bound([{"type": "text", "text": "hi"}])
    for block in (native, translated, {"type": "tool_result", "content": [native]}):
        bound = _bound([{"type": "text", "text": "hi"}, block])
        assert base + tokens < bound < base + tokens + 200
    # The proof is Claude's own; another vendor's image accounting is unknown.
    assert _bound([translated], provider="openai_compatible", model="llava") is None


@pytest.mark.parametrize("image_format", ["JPEG", "PNG"])
def test_image_size_is_read_from_the_leading_part_of_a_large_image(image_format):
    out = io.BytesIO()
    Image.effect_noise((500, 400), 100).convert("RGB").save(out, image_format)
    data = base64.b64encode(out.getvalue()).decode()
    assert len(data) > request_bounds._IMAGE_HEADER_CHARS
    assert request_bounds._dimensions(data) == (500, 400)


def test_unreadable_claude_image_uses_the_documented_maximum():
    bound = _bound([{"type": "image", "source": {"type": "base64", "data": "AAAA"}}])
    assert 4784 < bound < 10_000


def test_gemini_native_payload_counts_tools_schemas_and_images():
    declaration = {"functionDeclarations": [{"name": "f", "description": "d" * 5000, "parameters": {"type": "OBJECT"}}]}
    options = {"generationConfig": {"responseSchema": {"type": "STRING"}}}
    parts = [{"role": "user", "parts": [
        {"functionResponse": {"name": "f", "response": {"type": "file"}}},
        {"inlineData": {"mimeType": "image/png", "data": _png(1000, 1000)}}]}]
    bound = request_bounds.input_token_bound(parts, [declaration], options, provider_type="gemini", model_name="gemini-3")
    assert 4_096 + 5_000 + 16 * 258 < bound < 15_000
    parts[0]["parts"][1]["inlineData"]["data"] = "AAAA"
    assert request_bounds.input_token_bound(parts, None, None, provider_type="gemini", model_name="gemini-3") is None


@pytest.mark.parametrize("ttl,dear", [(None, False), ("5m", False), ("1h", True)])
async def test_long_cache_write_price_is_held_only_when_asked_for(held, monkeypatch, ttl, dear):
    prices = {"input_price_per_token": Decimal("0.000003"), "output_price_per_token": Decimal("0.000015"),
              "cache_write_price_per_token": Decimal("0.00000375"), "cache_write_1h_price_per_token": Decimal("0.000006"),
              "long_context_threshold_tokens": 200_000}
    monkeypatch.setattr(core, "frozen_token_pricing", lambda route: dict(prices))
    control = {"type": "ephemeral", **({"ttl": ttl} if ttl else {})}
    hold = await _hold([{"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": control}]}],
                       provider_type="anthropic")
    rate = Decimal("0.000006") if dear else Decimal("0.00000375")
    expected = rate * hold.input_bound + Decimal("0.000015") * 1024
    assert abs(held[0] - expected) < Decimal("0.0000001")


async def test_usage_above_the_smaller_hold_still_cannot_settle(held, monkeypatch):
    hold = await _hold([{"role": "user", "content": "hi"}], provider_type="anthropic")
    with pytest.raises(core.CompletionError) as error:
        await core._bill(
            {**_route("anthropic"), "token_rates": {}}, [], "", {"prompt_tokens": hold.input_bound + 1,
            "completion_tokens": 1}, event_id=hold.event_id, hold=hold, **OWNER)
    assert (error.value.message, error.value.code) == ("usage_exceeds_reservation", "provider_result_unknown")
