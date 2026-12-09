"""Prompt-cache billing across direct provider and configured custom routes.

Provider token counts are authoritative; exact bundled cache prices fill only
unset direct-provider categories. Durable runs freeze their admission prices.
"""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from lumen.api.compat import openai as openai_api
from lumen.api.models import ModelCreateRequest, ModelResponse, ModelUpdateRequest
from lumen.models.api_requests import OpenAIChatResponse
from lumen.models.chat_contracts import UsageComponent, UsageUpdatedPayload
from lumen.models.chat_db import (
    ChatModelRoleDefault,
    ChatModelTierMember,
    ChatUsageLog,
    LlmModel,
    LlmProvider,
    LlmProviderAccount,
    LlmProviderCredential,
)
from lumen.scripts.migrate import MIGRATIONS, _sha256, _statements, load_manifest
from lumen.services import advisor, completion_api, credit, graph, provider_metadata
from lumen.services import stats as stats_service
from lumen.services.chat_admission import _run_snapshots
from lumen.services.completion_format import nonstream_response
from lumen.services.durable_runs import execution
from lumen.services.native_catalog import validate_catalog
from lumen.services.provider_client import ProviderObject
from lumen.services.providers import billing, pricing, repository, routing
from lumen.services.providers.errors import ActiveRunConfigurationConflict, ProviderValidationError
from lumen.services.tool_runtime import managed
from lumen.services.tools import ToolContext
from lumen.services.usage_breakdown import UsageBreakdown

pytestmark = pytest.mark.usefixtures("synthetic_inference_store")

_MODEL = "anthropic/claude-sonnet-5"

# One raw Anthropic Messages usage: a compaction iteration plus the message
# iteration, cache read in both, and a 5m/1h cache-creation split. Raw
# Anthropic ``input_tokens`` excludes cache; the top-level counters exclude the
# compaction iteration.
_RAW_ANTHROPIC_USAGE = {
    "input_tokens": 10,
    "output_tokens": 5,
    "cache_read_input_tokens": 100,
    "cache_creation_input_tokens": 30,
    "cache_creation": {"ephemeral_5m_input_tokens": 20, "ephemeral_1h_input_tokens": 10},
    "iterations": [
        {
            "type": "compaction",
            "input_tokens": 200,
            "output_tokens": 40,
            "cache_read_input_tokens": 50,
            "cache_creation_input_tokens": 0,
        },
        {
            "type": "message",
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 30,
        },
    ],
}
# Expected ledger: total input 210 uncached + 150 read + 20 (5m) + 10 (1h).
_EXPECTED_COLUMNS = {
    "prompt_tokens": 390,
    "completion_tokens": 45,
    "cache_read_input_tokens": 150,
    "cache_creation_5m_input_tokens": 20,
    "cache_creation_1h_input_tokens": 10,
}

_INPUT = Decimal("0.000003")
_OUTPUT = Decimal("0.000015")
_CACHE_PRICES = {
    "cache_read_price_per_token": Decimal("0.0000003"),
    "cache_write_price_per_token": Decimal("0.00000375"),
    "cache_write_1h_price_per_token": Decimal("0.000006"),
}
_NO_CACHE_PRICES = dict.fromkeys(_CACHE_PRICES)


def _install_native_catalog(monkeypatch, provider_type, model_name, token_pricing):
    source = {
        "anthropic": "https://platform.claude.com/docs/en/about-claude/pricing",
        "gemini": "https://ai.google.dev/gemini-api/docs/pricing",
        "openai": "https://developers.openai.com/api/docs/pricing",
    }[provider_type]
    catalog = validate_catalog({
        "schema_version": 1,
        "catalog_version": "test-cache-pricing",
        "providers": {provider_type: {
            "display_name": provider_type,
            "pricing_sources": [source],
            "models": [{
                "id": model_name.removeprefix(f"{provider_type}/"), "aliases": [], "kind": "text",
                "display_name": "Synthetic cache model", "status": "active",
                "context_window": 1_000_000, "max_output_tokens": 8192,
                "input_modalities": ["text"], "output_modalities": ["text"],
                "capabilities": {
                    "vision": False, "tool_call": True, "reasoning": False,
                    "prompt_caching": True, "structured_output": True, "web_search": False, "decisions": False,
                },
                "token_pricing": token_pricing, "media_pricing": None,
                "source_urls": [source], "verified_at": "2026-11-17", "notes": None,
            }],
        }},
    })
    monkeypatch.setattr(provider_metadata, "native_catalog", lambda: catalog)
    return catalog["providers"][provider_type]["models"][0]


class _LedgerSession:
    """Capture the ChatUsageLog row ``apply_usage_in_transaction`` appends."""

    def __init__(self):
        self.rows: list[ChatUsageLog] = []

    def add(self, row):
        self.rows.append(row)

    async def flush(self):
        return None


async def _ledger_row(usage_cost, breakdown: UsageBreakdown) -> ChatUsageLog:
    session = _LedgerSession()
    await credit.apply_usage_in_transaction(
        session,
        event_id="event-1",
        user_id="u1",
        project_id="p1",
        model_name=_MODEL,
        provider="anthropic",
        prompt_tokens=breakdown.input_tokens,
        completion_tokens=breakdown.output_tokens,
        usage_cost=usage_cost,
        margin_multiplier=Decimal("1"),
        credit_per_usd=Decimal("1"),
        charge_wallet=False,
        breakdown=breakdown,
    )
    return session.rows[0]


def _columns(row: ChatUsageLog) -> dict[str, int]:
    return {key: getattr(row, key) for key in _EXPECTED_COLUMNS}


def _frozen_snapshot(cache_prices: dict) -> dict:
    return {
        "input_price_per_token": str(_INPUT),
        "output_price_per_token": str(_OUTPUT),
        **{key: str(value) if value is not None else None for key, value in cache_prices.items()},
    }


class TestCrossEndpointLedger:
    """The chat path (normalized provider usage) and /v1/messages passthrough
    (raw Anthropic usage) must write the same ledger for the same provider report."""

    @pytest.fixture(autouse=True)
    def absent_catalog_rates(self, monkeypatch):
        # Exercise genuinely missing categories independently of bundled model defaults.
        monkeypatch.setattr(provider_metadata, "bundled_cache_rates", lambda *_args: {})
        monkeypatch.setattr(pricing, "bundled_cache_rates", lambda *_args: {})

    async def _chat_path(self, cache_prices: dict):
        # The private wire boundary supplies total-input chat usage; the raw
        # Anthropic report excludes cached input and includes compaction rounds.
        usage = ProviderObject(
            prompt_tokens=390, completion_tokens=45,
            cache_read_input_tokens=150, cache_creation_5m_input_tokens=20,
            cache_creation_1h_input_tokens=10,
        )
        # graph round → provider_completed journal → executor usage event.
        round_usage = graph._usage_breakdown(usage)
        replayed = graph._replayed_usage(round_usage.as_usage_dict())
        aggregate = execution._usage_payload_breakdown((graph._replayed_usage({}) + replayed).as_usage_dict())
        # New runs freeze resolved write fallbacks; legacy snapshots stay literal.
        model = LlmModel(model_name=_MODEL, **{
            column: cache_prices.get(key) for _, column, key in pricing.CACHE_PRICE_FIELDS
        })
        prices, sources = pricing._effective_cache_prices(
            model, pricing._resolved_cache_prices(model, "anthropic", None), _INPUT, "manual",
        )
        cost = credit.usage_cost_from_pricing_snapshot(
            {**_frozen_snapshot(prices), "cache_price_sources": sources},
            prompt_tokens=aggregate.input_tokens,
            completion_tokens=aggregate.output_tokens,
            breakdown=aggregate,
        )
        return aggregate, cost

    async def _passthrough_path(self, cache_prices: dict):
        runtime = completion_api._native_usage(
            {"usage": json.loads(json.dumps(_RAW_ANTHROPIC_USAGE))}, protocol="anthropic"
        )
        breakdown = provider_metadata.extract_usage_breakdown(_MODEL, [], "", runtime)
        cost = provider_metadata.cost_from_usage(
            _MODEL,
            breakdown.input_tokens,
            breakdown.output_tokens,
            input_price_per_token=_INPUT,
            output_price_per_token=_OUTPUT,
            price_source="manual",
            provider_type="anthropic",
            breakdown=breakdown,
            **cache_prices,
        )
        return breakdown, cost

    @pytest.mark.parametrize(
        ("cache_prices", "raw_cost", "status"),
        [
            # 210×3e-6 + 150×3e-7 + 20×3.75e-6 + 10×6e-6 + 45×1.5e-5
            (_CACHE_PRICES, Decimal("0.0014850000"), "priced"),
            # Missing read remains unpriced; new write rates inherit input.
            (_NO_CACHE_PRICES, Decimal("0.0013950000"), "partial"),
        ],
    )
    async def test_chat_and_passthrough_write_identical_ledgers(self, cache_prices, raw_cost, status):
        chat_breakdown, chat_cost = await self._chat_path(cache_prices)
        passthrough_breakdown, passthrough_cost = await self._passthrough_path(cache_prices)

        chat_row = await _ledger_row(chat_cost, chat_breakdown)
        passthrough_row = await _ledger_row(passthrough_cost, passthrough_breakdown)

        assert _columns(chat_row) == _columns(passthrough_row) == _EXPECTED_COLUMNS
        assert chat_cost.raw_cost == passthrough_cost.raw_cost == raw_cost
        assert chat_row.raw_cost == passthrough_row.raw_cost == raw_cost
        assert chat_cost.pricing_status == passthrough_cost.pricing_status == status
        for cost in (chat_cost, passthrough_cost):
            assert cost.raw_cost == (
                cost.input_cost
                + cost.output_cost
                + cost.cache_read_cost
                + cost.cache_creation_5m_cost
                + cost.cache_creation_1h_cost
            )

    @pytest.mark.parametrize("cache_prices", [_CACHE_PRICES, _NO_CACHE_PRICES], ids=["rates-set", "rates-unset"])
    async def test_streaming_passthrough_merges_start_and_delta_usage(self, monkeypatch, cache_prices):
        """message_start carries input/cache; the cumulative message_delta repeats
        them and adds output plus the iteration breakdown."""
        start_usage = {key: value for key, value in _RAW_ANTHROPIC_USAGE.items() if key != "iterations"}
        start_usage["output_tokens"] = 1
        events = [
            {"type": "message_start", "message": {"usage": start_usage}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "안녕"}},
            {"type": "message_delta", "usage": {"output_tokens": 5, "iterations": _RAW_ANTHROPIC_USAGE["iterations"]}},
            {"type": "message_stop"},
        ]

        async def stream():
            for event in events:
                yield event

        async def fake_messages(**_kwargs):
            return stream()

        captured: dict = {}

        async def apply_usage(**kwargs):
            captured.update(kwargs)
            return Decimal("0")

        monkeypatch.setattr(completion_api.provider_client, "aanthropic_messages", fake_messages)
        monkeypatch.setattr(completion_api, "_with_passthrough_compaction", lambda options, **_kwargs: options)
        monkeypatch.setattr(completion_api.credit, "apply_usage", apply_usage)

        iterator = await completion_api.complete_anthropic(
            resolved={
                "model_name": _MODEL,
                "provider_type": "anthropic",
                "provider_name": "anthropic",
                "margin_multiplier": Decimal("1"),
                "input_price_per_token": _INPUT,
                "output_price_per_token": _OUTPUT,
                "price_source": "manual",
                **cache_prices,
            },
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=1024,
            stream=True,
            user_id="u1",
            project_id="p1",
            api_key_id=None,
            options={},
        )
        assert [event["type"] async for event in iterator][-1] == "message_stop"

        breakdown = captured["breakdown"]
        assert {"prompt_tokens": captured["prompt_tokens"], "completion_tokens": captured["completion_tokens"]} == {
            "prompt_tokens": 390,
            "completion_tokens": 45,
        }
        assert breakdown.cache_fields() == {
            "cache_read_input_tokens": 150,
            "cache_creation_5m_input_tokens": 20,
            "cache_creation_1h_input_tokens": 10,
        }
        # The streamed passthrough bills exactly what the chat path bills.
        chat_breakdown, chat_cost = await self._chat_path(cache_prices)
        assert breakdown == chat_breakdown
        assert captured["usage_cost"].raw_cost == chat_cost.raw_cost
        assert captured["usage_cost"].pricing_status == chat_cost.pricing_status


class TestProviderShapes:
    def test_responses_cached_tokens_are_not_double_counted(self):
        usage = {"input_tokens": 1000, "output_tokens": 50, "input_tokens_details": {"cached_tokens": 800}}
        runtime = completion_api._native_usage({"usage": usage}, protocol="responses")

        assert runtime == {
            "prompt_tokens": 1000,
            "completion_tokens": 50,
            "cache_read_input_tokens": 800,
            "cache_creation_5m_input_tokens": 0,
            "cache_creation_1h_input_tokens": 0,
        }
        assert UsageBreakdown.from_runtime(runtime).uncached_input_tokens == 200

    def test_openai_chat_cached_tokens_split_from_provider_usage(self):
        usage = ProviderObject(prompt_tokens=1000, completion_tokens=10, prompt_tokens_details={"cached_tokens": 800})
        breakdown = provider_metadata.extract_usage_breakdown("gpt-5.6-sol", [], "", usage)

        assert (breakdown.input_tokens, breakdown.output_tokens) == (1000, 10)
        assert breakdown.cache_read_input_tokens == 800
        assert breakdown.cache_creation_input_tokens == 0
        assert breakdown.uncached_input_tokens == 200
        # The tuple API keeps prompt_tokens as total input for context accounting.
        assert provider_metadata.extract_usage("gpt-5.6-sol", [], "", usage) == (1000, 10)

    def test_creation_without_ttl_split_is_attributed_to_five_minutes(self):
        breakdown = UsageBreakdown.from_anthropic(
            {"input_tokens": 5, "output_tokens": 1, "cache_creation_input_tokens": 40}
        )
        assert (breakdown.cache_creation_5m_input_tokens, breakdown.cache_creation_1h_input_tokens) == (40, 0)
        assert breakdown.input_tokens == 45

    def test_reported_one_hour_share_is_clamped_to_creation_total(self):
        breakdown = UsageBreakdown.from_anthropic(
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_input_tokens": 10,
                "cache_creation": {"ephemeral_1h_input_tokens": 25, "ephemeral_5m_input_tokens": 0},
            }
        )
        assert (breakdown.cache_creation_5m_input_tokens, breakdown.cache_creation_1h_input_tokens) == (0, 10)

    def test_defensive_parsing_ignores_invalid_and_clamps_cache(self):
        breakdown = UsageBreakdown.from_runtime(
            {
                "prompt_tokens": 100,
                "completion_tokens": 1,
                "cache_read_input_tokens": True,
                "cache_creation_5m_input_tokens": -5,
                "cache_creation_1h_input_tokens": 500,
            }
        )
        assert breakdown.cache_read_input_tokens == 0
        assert breakdown.cache_creation_5m_input_tokens == 0
        assert breakdown.cache_creation_1h_input_tokens == 100
        assert breakdown.uncached_input_tokens == 0
        responses = UsageBreakdown.from_responses(
            {"input_tokens": 10, "output_tokens": 1, "input_tokens_details": {"cached_tokens": 99}}
        )
        assert responses.cache_read_input_tokens == 10


class TestCacheRates:
    _BREAKDOWN = UsageBreakdown(
        input_tokens=1000,
        output_tokens=100,
        cache_read_input_tokens=600,
        cache_creation_5m_input_tokens=200,
        cache_creation_1h_input_tokens=100,
    )

    def _cost(self, **cache_prices):
        return provider_metadata.cost_from_usage(
            _MODEL,
            1000,
            100,
            input_price_per_token=_INPUT,
            output_price_per_token=_OUTPUT,
            price_source="manual",
            breakdown=self._BREAKDOWN,
            **cache_prices,
        )

    def test_unset_read_is_partial_and_writes_inherit_input(self):
        cost = self._cost()
        assert cost.input_cost == Decimal("0.0003000000")  # uncached 100 tokens only
        assert cost.cache_read_cost == Decimal("0")
        assert cost.cache_creation_5m_cost == Decimal("0.0006000000")
        assert cost.cache_creation_1h_cost == Decimal("0.0003000000")
        assert cost.raw_cost == Decimal("0.0027000000")
        assert cost.pricing_snapshot["cache_creation_5m"]["source"] == "fallback_input:manual"
        assert cost.pricing_snapshot["cache_creation_1h"]["source"] == "fallback_5m:fallback_input:manual"
        assert cost.pricing_status == "partial"
        assert cost.pricing_snapshot["input"]["tokens"] == 100
        assert cost.pricing_snapshot["cache_read"] == {
            "tokens": 600,
            "effective_price_per_token": None,
            "effective_price_per_million": None,
            "cost": "0",
            "source": None,
        }

    def test_set_rates_bill_exactly(self):
        cost = self._cost(**_CACHE_PRICES)
        assert cost.cache_read_cost == Decimal("0.0001800000")
        assert cost.cache_creation_5m_cost == Decimal("0.0007500000")
        assert cost.cache_creation_1h_cost == Decimal("0.0006000000")
        assert cost.raw_cost == Decimal("0.0033300000")
        assert cost.pricing_status == "priced"
        assert cost.pricing_snapshot["cache_creation_1h"]["source"] == "manual"
        assert cost.pricing_snapshot["cache_creation_1h"]["effective_price_per_million"] == "6.000000"

    def test_missing_hour_rate_inherits_five_minute_rate(self):
        cost = self._cost(**{**_CACHE_PRICES, "cache_write_1h_price_per_token": None})
        assert cost.cache_creation_1h_cost == Decimal("0.0003750000")
        assert cost.raw_cost == Decimal("0.0031050000")
        assert cost.pricing_status == "priced"
        assert cost.pricing_snapshot["cache_creation_1h"]["source"] == "fallback_5m:manual"

    @pytest.mark.parametrize(
        ("rates", "five_minute", "one_hour"),
        [
            ({"cache_write_price_per_token": Decimal("0")}, Decimal("0"), Decimal("0")),
            ({"cache_write_1h_price_per_token": Decimal("0")}, Decimal("0.0006"), Decimal("0")),
        ],
    )
    def test_normal_write_cascade_preserves_explicit_zero(self, rates, five_minute, one_hour):
        cost = self._cost(**rates)
        assert cost.cache_creation_5m_cost == five_minute
        assert cost.cache_creation_1h_cost == one_hour

    def test_frozen_title_billing_does_not_apply_new_write_policy(self):
        cost = self._cost(allow_cache_write_fallback=False, allow_catalog_cache=False, allow_catalog_prices=False)
        assert cost.cache_creation_5m_cost == cost.cache_creation_1h_cost == Decimal("0")
        assert cost.raw_cost == Decimal("0.0018000000")
        assert cost.pricing_status == "partial"

    def test_zero_cache_tokens_without_rate_stays_priced(self):
        cost = provider_metadata.cost_from_usage(
            _MODEL,
            10,
            5,
            input_price_per_token=_INPUT,
            output_price_per_token=_OUTPUT,
            price_source="manual",
        )
        assert cost.pricing_status == "priced"


    def test_breakdown_totals_must_match(self):
        with pytest.raises(ValueError):
            provider_metadata.cost_from_usage(
                _MODEL,
                999,
                100,
                input_price_per_token=_INPUT,
                output_price_per_token=_OUTPUT,
                price_source="manual",
                breakdown=self._BREAKDOWN,
            )

    def test_frozen_snapshot_before_cache_rates_bills_zero_and_is_partial(self):
        legacy = {"input_price_per_token": str(_INPUT), "output_price_per_token": str(_OUTPUT)}
        cost = credit.usage_cost_from_pricing_snapshot(
            legacy, prompt_tokens=1000, completion_tokens=100, breakdown=self._BREAKDOWN
        )
        assert cost.raw_cost == Decimal("0.0018000000")
        assert cost.pricing_status == "partial"
        assert cost.pricing_snapshot["token_components"]["cache_read"]["source"] is None

    def test_frozen_snapshot_with_rates_matches_live_pricing(self):
        frozen = credit.usage_cost_from_pricing_snapshot(
            _frozen_snapshot(_CACHE_PRICES), prompt_tokens=1000, completion_tokens=100, breakdown=self._BREAKDOWN
        )
        assert frozen.raw_cost == self._cost(**_CACHE_PRICES).raw_cost
        assert frozen.pricing_status == "priced"

    def test_frozen_snapshot_without_cache_tokens_stays_priced(self):
        cost = credit.usage_cost_from_pricing_snapshot(
            {"input_price_per_token": "0.000001", "output_price_per_token": "0.000002"},
            prompt_tokens=3,
            completion_tokens=5,
        )
        assert cost.pricing_status == "priced"
        assert cost.raw_cost == Decimal("0.000013")

    def test_invalid_frozen_cache_rate_is_rejected(self):
        with pytest.raises(ValueError):
            credit.usage_cost_from_pricing_snapshot(
                {**_frozen_snapshot(_NO_CACHE_PRICES), "cache_read_price_per_token": "-1"},
                prompt_tokens=1,
                completion_tokens=1,
            )


class TestUsageComponents:
    def test_executor_components_price_each_category_and_contract_accepts_them(self):
        breakdown = TestCacheRates._BREAKDOWN
        cost = credit.usage_cost_from_pricing_snapshot(
            _frozen_snapshot(_CACHE_PRICES), prompt_tokens=1000, completion_tokens=100, breakdown=breakdown
        )
        components = credit.token_usage_components(
            cost, segment_id="executor:aggregate", source="executor", model_name=_MODEL, metadata={}
        )

        assert {item["kind"]: item["quantity"] for item in components} == {
            "input_tokens": "100",
            "output_tokens": "100",
            "cache_read_input_tokens": "600",
            "cache_creation_5m_input_tokens": "200",
            "cache_creation_1h_input_tokens": "100",
        }
        for item in components:
            assert Decimal(item["unit_price_usd"]) * Decimal(item["quantity"]) == Decimal(item["cost_usd"])
        assert sum(Decimal(item["cost_usd"]) for item in components) == cost.raw_cost
        UsageUpdatedPayload(
            components=components,
            prompt_tokens=1000,
            completion_tokens=100,
            raw_cost=format(cost.raw_cost, "f"),
            credited_cost="0",
        )

    def test_components_omit_cache_categories_without_tokens(self):
        cost = credit.usage_cost_from_pricing_snapshot(
            _frozen_snapshot(_NO_CACHE_PRICES), prompt_tokens=10, completion_tokens=5
        )
        components = credit.token_usage_components(
            cost, segment_id="s", source="executor", model_name=_MODEL, metadata={}
        )
        assert [item["kind"] for item in components] == ["input_tokens", "output_tokens"]

    @pytest.mark.parametrize(
        ("summary_snapshot", "raw_cost", "status"),
        [
            (_frozen_snapshot(_CACHE_PRICES), Decimal("0.0033300000"), "priced"),
            ({
                **_frozen_snapshot(_CACHE_PRICES),
                "long_context_threshold_tokens": 999,
                "input_price_per_token_above_200k": "0.000006",
                "output_price_per_token_above_200k": "0.000030",
                "cache_read_price_per_token_above_200k": "0.0000006",
                "cache_write_price_per_token_above_200k": "0.0000075",
                "cache_write_1h_price_per_token_above_200k": "0.000012",
                "cache_price_sources": {
                    "cache_read": "native_catalog",
                    "cache_creation_5m": "native_catalog",
                    "cache_creation_1h": "native_catalog",
                },
            }, Decimal("0.0066600000"), "priced"),
            # Frozen before cache rates existed: writes stay unpriced even though
            # the hash-matching live route now carries inherited write rates.
            ({"input_price_per_token": str(_INPUT), "output_price_per_token": str(_OUTPUT)},
             Decimal("0.0018000000"), "partial"),
        ],
        ids=["frozen-rates", "frozen-model-tier", "legacy-keyless"],
    )
    async def test_summary_route_bills_cache_from_frozen_summary_prices(
        self, monkeypatch, summary_snapshot, raw_cost, status
    ):
        run = SimpleNamespace(
            id="run-1",
            user_id="u1",
            project_id="p1",
            model_name="summary-model",
            conversation_id="c1",
            api_key_id=None,
            payer_domain_id=None,
            pricing_snapshot={
                "margin_multiplier": "1",
                "chat_credit_per_usd": "1",
                "summary_route": summary_snapshot,
            },
        )

        class _Result:
            def __init__(self, value):
                self.value = value

            def scalar_one(self):
                return self.value

            def scalar_one_or_none(self):
                return self.value

        class _Session:
            def __init__(self):
                self.results = iter((_Result(run), _Result(None)))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def begin(self):
                return self

            async def execute(self, *_args):
                return next(self.results)

        captured: list[dict] = []

        async def apply_usage(_session, **kwargs):
            captured.append(kwargs)

        monkeypatch.setattr(execution, "_factory", lambda: lambda: _Session())
        monkeypatch.setattr(execution, "_require_owned_running_lease", lambda *_args: None)
        monkeypatch.setattr(execution.credit, "apply_usage_in_transaction", apply_usage)

        await execution._DurableExecutionHooks(run_id="run-1", owner="worker-1")._record_summary_usage(
            segment_id="context:1:0:map",
            usage_payload=TestCacheRates._BREAKDOWN.as_usage_dict(),
            route={
                "model_name": "summary-model", "provider_name": "anthropic",
                "cache_write_price_per_token": _INPUT, "cache_write_1h_price_per_token": _INPUT,
                "cache_price_sources": {"cache_creation_5m": "fallback_input:manual",
                                        "cache_creation_1h": "fallback_5m:fallback_input:manual"},
            },
        )

        recorded = captured[0]
        assert recorded["prompt_tokens"] == 1000
        assert recorded["breakdown"] == TestCacheRates._BREAKDOWN
        assert recorded["usage_cost"].raw_cost == raw_cost
        assert recorded["usage_cost"].pricing_status == status
        assert {item["kind"] for item in recorded["usage_components"]} >= {"cache_creation_1h_input_tokens"}


class TestConfigFingerprint:
    @staticmethod
    def _rows(**cache_columns):
        provider = LlmProvider(
            id=1,
            name="anthropic-prod",
            provider_type="anthropic",
            auth_mode="api_key",
            api_base=None,
            is_active=True,
            margin_multiplier=Decimal("1.2"),
            selection_policy="priority",
            accounts=[LlmProviderAccount(
                id=2, provider_id=1, name="cache-account", is_active=True,
                priority=0, weight=1,
                credentials=[LlmProviderCredential(
                    id=3, account_id=2, name="cache-credential", auth_mode="api_key",
                    api_key_env="LUMEN_CACHE_TEST_KEY", generation=0, is_active=True,
                    priority=0, weight=1, subscription_status="disconnected",
                )],
            )],
        )
        model = LlmModel(
            id=10,
            provider_id=1,
            model_name=_MODEL,
            is_active=True,
            input_price=Decimal("0.0000030000"),
            output_price=Decimal("0.0000150000"),
            price_source="manual",
            price_metadata=None,
            **cache_columns,
        )
        return model, provider

    @pytest.fixture(autouse=True)
    def _routing(self, monkeypatch):
        _install_native_catalog(monkeypatch, "anthropic", _MODEL, {"input": "3", "output": "15"})
        monkeypatch.setenv("LUMEN_CACHE_TEST_KEY", "key-1")
        monkeypatch.setattr(routing, "derive_encryption_subkey", lambda _domain: b"test-routing-key")
        monkeypatch.setattr(routing, "_effective_capabilities", lambda *_args, **_kwargs: ({}, "test"))
        monkeypatch.setattr(
            routing, "_pricing_aware_capabilities", lambda _model, capabilities, **_kwargs: capabilities
        )
        monkeypatch.setattr(
            routing,
            "_resolved_base_prices",
            lambda model, _provider: (model.input_price, model.output_price, "manual", "v1"),
        )


    def test_setting_any_cache_rate_changes_the_hash(self):
        baseline = routing._resolved_model(*self._rows())["config_version_hash"]
        with_read = routing._resolved_model(*self._rows(cache_read_price=Decimal("0.0000003000")))
        with_other = routing._resolved_model(*self._rows(cache_read_price=Decimal("0.0000004000")))
        with_1h = routing._resolved_model(*self._rows(cache_write_1h_price=Decimal("0.0000060000")))

        assert len({baseline, with_read["config_version_hash"], with_other["config_version_hash"]}) == 3
        assert with_1h["config_version_hash"] != baseline
        assert with_read["cache_read_price_per_token"] == Decimal("0.0000003000")

    @pytest.mark.parametrize(
        ("manual_5m", "manual_1h", "five_minute", "one_hour"),
        [
            (None, None, Decimal("0.000003"), Decimal("0.000003")),
            (Decimal("0"), None, Decimal("0"), Decimal("0")),
            (None, Decimal("0"), Decimal("0.000003"), Decimal("0")),
            (Decimal("0.000004"), Decimal("0.000006"), Decimal("0.000004"), Decimal("0.000006")),
        ],
    )
    def test_new_admission_freezes_write_cascade_for_executor_and_advisor(
        self, monkeypatch, manual_5m, manual_1h, five_minute, one_hour
    ):
        monkeypatch.setattr(pricing, "bundled_cache_rates", lambda *_args: {})
        resolved = routing._resolved_model(*self._rows(
            cache_write_price=manual_5m, cache_write_1h_price=manual_1h,
        ))
        _, frozen = _run_snapshots(resolved, {}, feature_routes={"advisor": resolved})
        assert frozen["advisor_cache_price_sources"] == frozen["cache_price_sources"]
        assert frozen["cache_read_price_per_token"] is None
        observed = UsageBreakdown.from_totals(
            300, 0, cache_creation_5m_input_tokens=100, cache_creation_1h_input_tokens=100,
        )
        cost = credit.usage_cost_from_pricing_snapshot(
            frozen, prompt_tokens=300, completion_tokens=0, breakdown=observed,
        )
        assert cost.cache_creation_5m_cost == 100 * five_minute
        assert cost.cache_creation_1h_cost == 100 * one_hour
        assert cost.raw_cost == 100 * (_INPUT + five_minute + one_hour)
        assert cost.pricing_status == "priced"
        records = [
            {"kind": f"advisor_cache_creation_{ttl}_tokens", "price_key": key,
             "source": "advisor", "unit": "token", "quantity": "100", "prompt_tokens": 300}
            for ttl, key in (
                ("5m", "advisor_cache_write_price_per_token"),
                ("1h", "advisor_cache_write_1h_price_per_token"),
            )
        ]
        total, _ = execution._managed_usage_components(records, pricing_snapshot=frozen, model_name=_MODEL)
        assert total == 100 * (five_minute + one_hour)
        # Previously admitted missing categories remain unpriced, not backfilled at settlement.
        legacy_total, legacy_components = execution._managed_usage_components(
            records, pricing_snapshot={"component_prices": {}}, model_name=_MODEL,
        )
        assert legacy_total == 0
        assert all(item["metadata"].get("unpriced") for item in legacy_components)

    def test_inherited_write_provenance_names_its_source(self, monkeypatch):
        monkeypatch.setattr(pricing, "bundled_cache_rates", lambda *_args: {})
        resolved = routing._resolved_model(*self._rows())
        assert resolved["cache_price_sources"] == {
            "cache_read": None,
            "cache_creation_5m": "fallback_input:manual",
            "cache_creation_1h": "fallback_5m:fallback_input:manual",
        }
        # Inherited writes derive from the hashed input price/source, so persisted
        # pre-cascade route hashes stay valid instead of failing in-flight runs.
        monkeypatch.setattr(routing, "_effective_cache_prices", lambda _model, stated, *_args: stated)
        unfilled = routing._resolved_model(*self._rows())
        assert unfilled["cache_write_price_per_token"] is None
        assert unfilled["config_version_hash"] == resolved["config_version_hash"]

    @pytest.mark.parametrize(("manual_5m", "expected"), [(None, Decimal("0.8")), (Decimal("0"), Decimal("0"))])
    def test_missing_hour_inherits_only_actual_catalog_five_minute_tier(self, monkeypatch, manual_5m, expected):
        monkeypatch.setattr(pricing, "bundled_cache_rates", lambda *_args: {
            "cache_write_price_per_token": Decimal("0.000004"),
            "cache_write_price_per_token_above_200k": Decimal("0.000008"),
        })
        resolved = routing._resolved_model(*self._rows(cache_write_price=manual_5m))
        _, frozen = _run_snapshots(resolved, {})
        observed = UsageBreakdown.from_totals(200_001, 0, cache_creation_1h_input_tokens=100_000)
        result = credit.usage_cost_from_pricing_snapshot(
            frozen, prompt_tokens=200_001, completion_tokens=0, breakdown=observed,
        )
        assert result.cache_creation_1h_cost == expected

    @pytest.mark.parametrize(("prompt", "rate", "five_minute", "one_hour"), [
        (200_000, Decimal("0.000003"), "fallback_input:manual", "fallback_5m:fallback_input:manual"),
        (200_001, Decimal("0.000008"), "native_catalog", "fallback_5m:native_catalog"),
    ])
    def test_input_fallback_keeps_real_catalog_long_context_write_tier(
        self, monkeypatch, prompt, rate, five_minute, one_hour
    ):
        # e.g. Gemini 2.5 Pro publishes only a >200k cache-creation rate.
        monkeypatch.setattr(pricing, "bundled_cache_rates", lambda *_args: {
            "cache_write_price_per_token_above_200k": Decimal("0.000008"),
        })
        resolved = routing._resolved_model(*self._rows())
        assert resolved["cache_price_sources"]["cache_creation_5m"] == "fallback_input:manual"
        _, frozen = _run_snapshots(resolved, {})
        observed = UsageBreakdown.from_totals(
            prompt, 0, cache_creation_5m_input_tokens=1000, cache_creation_1h_input_tokens=1000,
        )
        durable = credit.usage_cost_from_pricing_snapshot(frozen, prompt_tokens=prompt, completion_tokens=0, breakdown=observed)
        live = provider_metadata.cost_from_usage(
            _MODEL, prompt, 0, input_price_per_token=resolved["input_price_per_token"],
            output_price_per_token=resolved["output_price_per_token"], price_source="manual",
            breakdown=observed, allow_catalog_cache=False,
            **{key: resolved[key] for _, _, base in pricing.CACHE_PRICE_FIELDS for key in (base, f"{base}_above_200k")},
            cache_price_sources=resolved["cache_price_sources"],
        )
        assert durable.cache_creation_5m_cost == live.cache_creation_5m_cost == 1000 * rate
        assert durable.cache_creation_1h_cost == live.cache_creation_1h_cost == 1000 * rate
        # Provenance names the rate actually billed: the catalog tier, not the input fallback base.
        for name, source in (("cache_creation_5m", five_minute), ("cache_creation_1h", one_hour)):
            assert durable.pricing_snapshot["token_components"][name]["source"] == source
            assert live.pricing_snapshot[name]["source"] == source

    def test_admission_snapshot_freezes_cache_rates(self, monkeypatch):
        monkeypatch.setattr(pricing, "bundled_cache_rates", lambda *_args: {})
        resolved = routing._resolved_model(*self._rows(cache_write_price=Decimal("0.0000037500")))
        summary = {**resolved, "cache_write_1h_price_per_token": Decimal("0.0000060000")}
        _capability, pricing_snapshot = _run_snapshots(resolved, {}, summary_route=summary)

        assert pricing_snapshot["cache_read_price_per_token"] is None
        assert Decimal(pricing_snapshot["cache_write_price_per_token"]) == Decimal("0.00000375")
        assert Decimal(pricing_snapshot["cache_write_1h_price_per_token"]) == Decimal("0.00000375")
        assert Decimal(pricing_snapshot["summary_route"]["cache_write_1h_price_per_token"]) == Decimal("0.000006")

    def test_media_models_never_inherit_text_cache_writes(self):
        model, provider = self._rows(cache_read_price=Decimal("0.0000001"))
        model.model_kind = "image"
        prices, sources = pricing._effective_cache_prices(
            model, pricing._resolved_cache_prices(model, provider.provider_type, provider.api_base),
            model.input_price, "manual",
        )
        assert prices["cache_read_price_per_token"] == Decimal("0.0000001000")
        assert prices["cache_write_price_per_token"] is prices["cache_write_1h_price_per_token"] is None
        assert sources == {"cache_read": "manual", "cache_creation_5m": None, "cache_creation_1h": None}
        snapshot = {**_frozen_snapshot(prices), "model_kind": "image", "cache_price_sources": sources}
        with pytest.raises(ValueError, match="cache_creation_5m"):
            credit.usage_cost_from_pricing_snapshot(
                snapshot, prompt_tokens=10, completion_tokens=0,
                breakdown=UsageBreakdown.from_totals(10, 0, cache_creation_5m_input_tokens=10),
            )


    async def test_direct_gemini_cache_hit_uses_frozen_catalog_rate_and_ledger(self, monkeypatch):
        _install_native_catalog(monkeypatch, "gemini", "gemini/gemini-cache-test", {
            "input": "0.1", "output": "0.4", "cache_read": "0.01",
        })
        model, provider = self._rows()
        model.model_name = "gemini/gemini-cache-test"
        model.input_price = Decimal("0.0000001000")
        model.output_price = Decimal("0.0000004000")
        provider.provider_type = "gemini"
        resolved = routing._resolved_model(model, provider)
        assert resolved["cache_read_price_per_token"] == Decimal("0.0000000100")
        assert resolved["cache_price_sources"]["cache_read"] == "native_catalog"

        _, snapshot = _run_snapshots(resolved, {})
        observed = UsageBreakdown.from_runtime(ProviderObject(
            prompt_tokens=2806, completion_tokens=2,
            prompt_tokens_details={"cached_tokens": 2038},
        ))
        direct = provider_metadata.cost_from_usage(
            model.model_name, observed.input_tokens, observed.output_tokens,
            input_price_per_token=resolved["input_price_per_token"],
            output_price_per_token=resolved["output_price_per_token"],
            price_source=resolved["price_source"], provider_type=resolved["provider_type"],
            breakdown=observed, cache_read_price_per_token=resolved["cache_read_price_per_token"],
            cache_price_sources=resolved["cache_price_sources"],
        )
        frozen = credit.usage_cost_from_pricing_snapshot(
            snapshot, prompt_tokens=2806, completion_tokens=2, breakdown=observed,
        )
        row = await _ledger_row(frozen, observed)
        assert direct.raw_cost == frozen.raw_cost == row.raw_cost == Decimal("0.0000979800")
        assert direct.pricing_status == frozen.pricing_status == "priced"
        assert row.cache_read_input_tokens == 2038
        assert direct.pricing_snapshot["cache_read"]["source"] == "native_catalog"
        assert frozen.pricing_snapshot["token_components"]["cache_read"]["source"] == "native_catalog"
        admin = stats_service._cache_price_projection(row.pricing_snapshot)
        assert admin["cache_costs_usd"]["cache_read"] == "0.0000203800"
        assert admin["cache_price_sources"]["cache_read"] == "native_catalog"

    @pytest.mark.parametrize("provider_type,model_name", [
        ("gemini", "gemini/gemini-pro-latest"),
        ("anthropic", "anthropic/claude-sonnet-5"),
    ])
    def test_catalog_long_context_tiers_freeze_at_admission(self, monkeypatch, provider_type, model_name):
        entry = _install_native_catalog(monkeypatch, provider_type, model_name, {
            "input": "3", "output": "15",
            "cache_read": "0.2", "cache_write": "0.5", "cache_write_long": "1",
            "long_context": {
                "threshold_tokens": 200_000,
                "cache_read": "0.4", "cache_write": "0.8", "cache_write_long": "1.5",
            },
        })
        model, provider = self._rows()
        model.model_name = model_name
        provider.provider_type = provider_type
        resolved = routing._resolved_model(model, provider)
        _, frozen = _run_snapshots(resolved, {})
        assert frozen["cache_price_sources"] == {
            "cache_read": "native_catalog", "cache_creation_5m": "native_catalog", "cache_creation_1h": "native_catalog",
        }
        assert Decimal(frozen["cache_read_price_per_token_above_200k"]) == Decimal("0.0000004")
        entry["token_pricing"]["long_context"]["cache_read"] = "9"

        for prompt in (200_000, 200_001):
            breakdown = UsageBreakdown.from_totals(
                prompt, 0, cache_read_input_tokens=prompt - 100_000,
                cache_creation_5m_input_tokens=50_000, cache_creation_1h_input_tokens=50_000,
            )
            direct = provider_metadata.cost_from_usage(
                model_name, prompt, 0, input_price_per_token=resolved["input_price_per_token"],
                output_price_per_token=resolved["output_price_per_token"],
                price_source=resolved["price_source"], provider_type=provider_type,
                breakdown=breakdown, allow_catalog_cache=False,
                **{key: resolved[key] for key in (
                    "cache_read_price_per_token", "cache_write_price_per_token", "cache_write_1h_price_per_token",
                    "cache_read_price_per_token_above_200k", "cache_write_price_per_token_above_200k",
                    "cache_write_1h_price_per_token_above_200k", "cache_price_sources",
                )},
            )
            durable = credit.usage_cost_from_pricing_snapshot(
                frozen, prompt_tokens=prompt, completion_tokens=0, breakdown=breakdown,
            )
            high = prompt > 200_000
            read_rate = Decimal("0.0000004" if high else "0.0000002")
            write_rate = Decimal("0.0000008" if high else "0.0000005")
            write_1h_rate = Decimal("0.0000015" if high else "0.000001")
            expected = read_rate * (prompt - 100_000) + write_rate * 50_000 + write_1h_rate * 50_000
            assert direct.raw_cost == durable.raw_cost == expected
            assert Decimal(direct.pricing_snapshot["cache_read"]["effective_price_per_token"]) == read_rate
            assert Decimal(durable.pricing_snapshot["token_components"]["cache_creation_1h"]["price_per_token"]) == write_1h_rate

        model.cache_read_price = Decimal("0.0000003")
        manual = routing._resolved_model(model, provider)
        assert manual["cache_price_sources"]["cache_read"] == "manual"
        assert manual["cache_read_price_per_token_above_200k"] is None
        manual_frozen = _run_snapshots(manual, {})[1]
        assert credit.usage_cost_from_pricing_snapshot(
            manual_frozen, prompt_tokens=200_001, completion_tokens=0,
            breakdown=UsageBreakdown.from_totals(200_001, 0, cache_read_input_tokens=200_001),
        ).cache_read_cost == Decimal("0.0600003000")

    def test_custom_base_uses_configured_prices_not_public_catalog(self):
        model, provider = self._rows(cache_read_price=Decimal("0.0000002500"))
        model.model_name = "compatible-cache-test"
        provider.provider_type = "openai"
        provider.api_base = "https://tenant.example/v1"
        resolved = routing._resolved_model(model, provider)
        assert resolved["cache_price_sources"]["cache_read"] == "manual"
        breakdown = UsageBreakdown.from_totals(2806, 2, cache_read_input_tokens=2038)
        cost = provider_metadata.cost_from_usage(
            model.model_name, breakdown.input_tokens, breakdown.output_tokens,
            input_price_per_token=resolved["input_price_per_token"],
            output_price_per_token=resolved["output_price_per_token"],
            price_source=resolved["price_source"], provider_type="openai",
            api_base=provider.api_base, breakdown=breakdown,
            cache_read_price_per_token=resolved["cache_read_price_per_token"],
            cache_price_sources=resolved["cache_price_sources"],
        )
        assert cost.cache_read_cost == Decimal("0.0005095000")
        assert cost.pricing_snapshot["cache_read"]["source"] == "manual"
        model.cache_read_price = None
        custom = routing._resolved_model(model, provider)
        assert custom["cache_read_price_per_token"] is None
        # Without a catalog, new writes inherit only the configured input rate, flat at every size.
        assert custom["cache_write_price_per_token"] == custom["cache_write_1h_price_per_token"] == model.input_price
        assert custom["cache_write_price_per_token_above_200k"] is custom["cache_write_1h_price_per_token_above_200k"] is None
        assert custom["cache_price_sources"] == {
            "cache_read": None,
            "cache_creation_5m": "fallback_input:manual",
            "cache_creation_1h": "fallback_5m:fallback_input:manual",
        }
        assert provider_metadata.effective_prices_per_million(
            model.model_name, "openai", api_base=provider.api_base
        ) == (None, None)


    async def test_compat_completion_uses_provider_hit_for_charge_and_openai_usage(self, monkeypatch):
        _install_native_catalog(monkeypatch, "gemini", "gemini/gemini-cache-test", {
            "input": "0.1", "output": "0.4", "cache_read": "0.01",
        })
        model, provider = self._rows()
        model.model_name = "gemini/gemini-cache-test"
        model.input_price = Decimal("0.0000001000")
        model.output_price = Decimal("0.0000004000")
        provider.provider_type = "gemini"
        resolved = routing._resolved_model(model, provider)
        usage = ProviderObject(
            prompt_tokens=2806, completion_tokens=2,
            prompt_tokens_details={"cached_tokens": 2038},
        )
        captured = []

        async def complete(*_args, **_kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK", tool_calls=None), finish_reason="stop")],
                usage=usage,
            )

        async def apply_usage(**kwargs):
            captured.append(kwargs)
            return Decimal("0.00009798")

        monkeypatch.setattr(completion_api.provider_client, "acompletion", complete)
        monkeypatch.setattr(completion_api.credit, "apply_usage", apply_usage)
        result = await completion_api.complete_once(
            resolved=resolved, messages=[{"role": "user", "content": "hello"}],
            user_id="u1", project_id="p1", api_key_id=7,
            max_tokens=16, temperature=None,
        )
        wire = OpenAIChatResponse.model_validate(
            nonstream_response(result, cmpl_id="chatcmpl-test", created=1)
        )
        assert wire.usage.prompt_tokens_details["cached_tokens"] == 2038
        assert wire.usage.prompt_tokens == 2806
        assert captured[0]["usage_cost"].raw_cost == Decimal("0.0000979800")
        assert captured[0]["breakdown"].uncached_input_tokens == 768

        async def complete_stream(*_args, **_kwargs):
            async def chunks():
                yield SimpleNamespace(usage=usage, choices=[])
            return chunks()

        monkeypatch.setattr(completion_api.provider_client, "acompletion_stream", complete_stream)
        events = [event async for event in await completion_api.complete_stream(
            resolved=resolved, messages=[{"role": "user", "content": "hello"}],
            user_id="u1", project_id="p1", api_key_id=7,
            max_tokens=16, temperature=None,
        )]
        wire_chunk = openai_api.usage_chunk(events[-1], cmpl_id="chatcmpl-test", created=1, model=model.model_name)
        assert wire_chunk["usage"]["prompt_tokens_details"]["cached_tokens"] == 2038
        assert len(captured) == 2
        assert captured[1]["usage_cost"].raw_cost == captured[0]["usage_cost"].raw_cost


class _Tx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, *_args):
        (self.session.sync.commit if exc_type is None else self.session.sync.rollback)()
        return False


class _AsyncSession:
    def __init__(self, sync, ids):
        self.sync = sync
        self.ids = ids

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.sync.close()
        return False

    def begin(self):
        return _Tx(self)

    async def execute(self, statement):
        return self.sync.execute(statement)

    async def get(self, entity, identity):
        return self.sync.get(entity, identity)

    async def scalar(self, statement):
        return self.sync.scalar(statement)

    def add(self, row):
        self.sync.add(row)

    async def flush(self):
        for row in self.sync.new:
            if isinstance(row, LlmModel) and row.id is None:
                row.id = self.ids["model"]
                self.ids["model"] += 1
        self.sync.flush()


@pytest.fixture
def model_db(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine("sqlite:///:memory:")
    LlmProvider.__table__.create(engine)
    LlmModel.__table__.create(engine)
    ChatModelTierMember.__table__.create(engine)
    ChatModelRoleDefault.__table__.create(engine)
    LlmProviderAccount.__table__.create(engine)
    LlmProviderCredential.__table__.create(engine)
    sync_factory = sessionmaker(engine, expire_on_commit=False)
    ids = {"model": 100}
    monkeypatch.setattr(repository, "_require_db", lambda: lambda: _AsyncSession(sync_factory(), ids))
    monkeypatch.setattr(pricing, "_effective_capabilities", lambda *_args, **_kwargs: ({}, "test"))
    monkeypatch.setattr(pricing, "_pricing_aware_capabilities", lambda _model, capabilities, **_kwargs: capabilities)

    async def lock(session, *, provider_id, model_ids=None):
        provider = await session.get(LlmProvider, provider_id)
        return provider, [await session.get(LlmModel, model_id) for model_id in sorted(model_ids or ())]

    monkeypatch.setattr(repository, "_lock_mutable_route", lock)
    with sync_factory.begin() as session:
        session.add(
            LlmProvider(
                id=1,
                name="anthropic-prod",
                provider_type="anthropic",
                auth_mode="api_key",
                is_active=True,
                margin_multiplier=Decimal("1"),
            )
        )

    def row(model_id):
        with sync_factory() as session:
            return session.get(LlmModel, model_id)

    yield row
    engine.dispose()


class TestAdminModelCachePrices:
    async def test_create_accepts_cache_rates_independently_and_projects_per_million(self, model_db):
        created = await repository.create_model(
            provider_id=1,
            model_name="claude-sonnet-5",
            cache_read_price_per_million="0.3",
        )

        stored = model_db(created["id"])
        assert stored.input_price is None and stored.output_price is None
        assert stored.cache_read_price == Decimal("0.0000003000")
        assert stored.cache_write_price is None and stored.cache_write_1h_price is None
        body = ModelResponse(**created).model_dump(mode="json")
        assert Decimal(body["cache_read_price_per_million"]) == Decimal("0.3")
        assert body["cache_write_price_per_million"] is None
        assert body["cache_write_1h_price_per_million"] is None

    async def test_patch_sets_clears_and_leaves_absent_keys_unchanged(self, model_db):
        created = await repository.create_model(
            provider_id=1,
            model_name="claude-sonnet-5",
            input_price_per_million="3",
            output_price_per_million="15",
            cache_read_price_per_million="0.3",
            cache_write_price_per_million="3.75",
        )
        model_id = created["id"]

        await repository.update_model(model_id, {"cache_write_1h_price_per_million": Decimal("6")})
        stored = model_db(model_id)
        assert stored.cache_read_price == Decimal("0.0000003000")
        assert stored.cache_write_price == Decimal("0.0000037500")
        assert stored.cache_write_1h_price == Decimal("0.0000060000")
        assert stored.input_price == Decimal("0.0000030000")

        await repository.update_model(model_id, {"cache_read_price_per_million": None})
        stored = model_db(model_id)
        assert stored.cache_read_price is None
        assert stored.cache_write_price == Decimal("0.0000037500")

    async def test_cache_price_patch_takes_the_active_run_lock(self, model_db, monkeypatch):
        created = await repository.create_model(provider_id=1, model_name="claude-sonnet-5")

        async def locked(*_args, **_kwargs):
            raise ActiveRunConfigurationConflict("active run")

        monkeypatch.setattr(repository, "_lock_mutable_route", locked)
        with pytest.raises(ActiveRunConfigurationConflict):
            await repository.update_model(created["id"], {"cache_read_price_per_million": Decimal("0.3")})
        assert model_db(created["id"]).cache_read_price is None

    async def test_repository_rejects_negative_and_underflowing_cache_rates(self, model_db):
        with pytest.raises(ProviderValidationError):
            await repository.create_model(provider_id=1, model_name="m", cache_write_price_per_million="-1")
        with pytest.raises(ProviderValidationError):
            await repository.update_model(1, {"cache_read_price_per_million": "0.00004"})

    def test_request_schema_validation(self):
        assert ModelCreateRequest(provider_id=1, model_name="m", cache_read_price_per_million="0.3")
        # Cache rates are independent of the input/output pair rule on PATCH.
        patch = ModelUpdateRequest(cache_write_1h_price_per_million=None)
        assert patch.model_dump(exclude_unset=True) == {"cache_write_1h_price_per_million": None}
        for value in ("-1", "NaN", "Infinity", "0.00004"):
            with pytest.raises(ValueError):
                ModelCreateRequest(provider_id=1, model_name="m", cache_read_price_per_million=value)
            with pytest.raises(ValueError):
                ModelUpdateRequest(cache_write_price_per_million=value)

    async def test_http_create_and_patch_carry_cache_rates(self, admin_client, monkeypatch):
        captured: dict = {}

        def public(**fields):
            return {
                "id": 5,
                "provider_id": 1,
                "model_name": "claude-sonnet-5",
                "api_model_name": "claude-sonnet-5",
                "api_provider": "anthropic",
                "display_name": None,
                "is_active": True,
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
                **fields,
            }

        async def fake_create(**kwargs):
            captured["create"] = kwargs
            return public(cache_read_price_per_million=kwargs["cache_read_price_per_million"])

        async def fake_update(model_id, patch):
            captured["patch"] = patch
            return public(cache_write_1h_price_per_million=Decimal("6"))

        monkeypatch.setattr(repository, "create_model", fake_create)
        monkeypatch.setattr(repository, "update_model", fake_update)

        created = await admin_client.post(
            "/api/v1/chat/admin/models",
            json={"provider_id": 1, "model_name": "claude-sonnet-5", "cache_read_price_per_million": "0.3"},
        )
        assert created.status_code == 201
        assert created.json()["cache_read_price_per_million"] == "0.3"
        assert created.json()["cache_write_price_per_million"] is None
        assert captured["create"]["cache_write_1h_price_per_million"] is None

        patched = await admin_client.patch(
            "/api/v1/chat/admin/models/5", json={"cache_write_1h_price_per_million": "6"}
        )
        assert patched.status_code == 200
        assert set(captured["patch"]) == {"cache_write_1h_price_per_million"}
        assert patched.json()["cache_write_1h_price_per_million"] == "6"

        rejected = await admin_client.patch("/api/v1/chat/admin/models/5", json={"cache_read_price_per_million": "-1"})
        assert rejected.status_code == 422


class TestBillingBreakdownRoute:
    async def test_provider_billing_route_keeps_token_breakdowns(self, admin_client, monkeypatch):
        periods = {"daily": "1", "weekly": "2", "monthly": "3", "total": "4"}
        provider_periods = {"daily": "1", "weekly": "2", "monthly": "3", "total": None}

        async def fake_snapshots():
            return [
                {
                    "provider_id": 2,
                    "provider_name": "anthropic-prod",
                    "provider_type": "anthropic",
                    "capability": "anthropic_admin_usage",
                    "status": "available",
                    "reason": None,
                    "fetched_at": "2026-09-11T00:00:00+00:00",
                    "billing_url": None,
                    "usage_url": None,
                    "has_billing_admin_key": True,
                    "local_usage": {
                        "currency": "USD",
                        "requests": periods,
                        "tokens": periods,
                        "raw_cost": periods,
                        "token_breakdown": dict.fromkeys(billing.TOKEN_CATEGORIES, periods),
                    },
                    "provider_usage": {
                        "source": "anthropic_admin_usage",
                        "currency": "USD",
                        "cost": provider_periods,
                        "requests": None,
                        "tokens": provider_periods,
                        "token_breakdown": dict.fromkeys(billing.TOKEN_CATEGORIES, provider_periods),
                    },
                    "is_available": None,
                    "is_free_tier": None,
                    "limit": None,
                    "remaining": None,
                    "usage_total": None,
                    "usage_daily": None,
                    "usage_weekly": None,
                    "usage_monthly": None,
                    "balances": [],
                }
            ]

        monkeypatch.setattr(billing, "list_provider_billing", fake_snapshots)
        response = await admin_client.get("/v1/admin/providers/billing")

        assert response.status_code == 200
        body = response.json()[0]
        assert set(body["local_usage"]["token_breakdown"]) == set(billing.TOKEN_CATEGORIES)
        assert body["local_usage"]["token_breakdown"]["cache_creation_1h"]["monthly"] == 3
        assert body["provider_usage"]["token_breakdown"]["cache_read"]["total"] is None


def test_prompt_cache_migration_is_registered_additive_and_checksummed():
    migration = next(item for item in load_manifest() if item.logical_id == "014-prompt-cache-pricing")
    assert migration.sha256 == _sha256(MIGRATIONS / migration.relative_path)
    statements = _statements(MIGRATIONS / migration.relative_path)

    assert len(statements) == 2
    models, usage_logs = statements
    assert models.startswith("ALTER TABLE llm_models")
    for column in ("cache_read_price", "cache_write_price", "cache_write_1h_price"):
        assert f"ADD COLUMN IF NOT EXISTS {column} NUMERIC(20, 10) NULL" in models
    assert usage_logs.startswith("ALTER TABLE chat_usage_logs")
    for column in ("cache_read_input_tokens", "cache_creation_5m_input_tokens", "cache_creation_1h_input_tokens"):
        assert f"ADD COLUMN IF NOT EXISTS {column} INT NOT NULL DEFAULT 0" in usage_logs
        assert column in ChatUsageLog.__table__.columns
    for column in ("cache_read_price", "cache_write_price", "cache_write_1h_price"):
        assert column in LlmModel.__table__.columns


async def _execute_with_usage_event(
    monkeypatch, usage_event: dict, *, component_prices: dict | None = None,
    frozen_prices: dict | None = None, provider_rounds: list[dict] | None = None,
):
    """Run the durable worker with one engine usage event and return its usage record."""
    import asyncio

    run = SimpleNamespace(
        id="run-1",
        model_name="model",
        project_id="project-1",
        user_id="user-1",
        api_key_id=None,
        payer_domain_id=None,
        source="web",
        run_scope="temp",
        conversation_id=None,
        user_message_id=None,
        assistant_message_id=None,
        current_ordinal=0,
        capability_snapshot={},
        pricing_snapshot={
            **_frozen_snapshot(_CACHE_PRICES),
            "component_prices": component_prices or {},
            "margin_multiplier": "1",
            "chat_credit_per_usd": "1",
            **(frozen_prices or {}),
        },
        execution_protocol_version=1,
        status="queued",
        lease_owner="worker-1#1",
        assigned_resource_id=None,
        parent_run_id=None,
        credit_ceiling=None,
        sandbox_seconds_ceiling=None,
        depth=0,
    )

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def begin(self):
            return self

        async def connection(self, **_kwargs):
            return None

    finished: list[dict] = []

    async def engine_stream(**_kwargs):
        yield {"type": "token", "text": "완료"}
        yield usage_event

    async def finish(_run_id, **kwargs):
        finished.append(kwargs)

    async def _return(value):
        return value

    monkeypatch.setattr(execution, "_factory", lambda: lambda: _Session())
    monkeypatch.setattr(execution, "claim_queued_run", lambda *_args, **_kwargs: _return(run))
    monkeypatch.setattr(
        execution,
        "_payload",
        lambda _run: {"input_messages": [{"role": "user", "content": "x"}], "features": {}},
    )
    monkeypatch.setattr(execution, "_validate_run_protocol_payload", lambda *_args: True)
    monkeypatch.setattr(
        execution.ps,
        "resolve_model_snapshot",
        lambda *_args, **_kwargs: _return({"model_name": "model", "provider_name": "provider"}),
    )
    monkeypatch.setattr(execution, "_managed_tool_configs", lambda *_args, **_kwargs: _return((None, None, None)))
    monkeypatch.setattr(execution.engine, "stream", engine_stream)
    monkeypatch.setattr(execution, "_append", lambda *_args, **_kwargs: _return(None))
    monkeypatch.setattr(execution, "_finish", finish)
    monkeypatch.setattr(execution, "_set_stage", lambda *_args, **_kwargs: _return(None))
    monkeypatch.setattr(execution, "_cancel_requested", lambda _run_id: _return(False))
    monkeypatch.setattr(execution, "_renew_lease", lambda *_args, **_kwargs: _return(True))
    monkeypatch.setattr(execution.credit, "precheck", lambda *_args, **_kwargs: _return(None))
    monkeypatch.setattr(execution, "_append_temp_history", lambda *_args, **_kwargs: _return(None))
    receipts = [
        (f"provider:{index}:0", usage)
        for index, usage in enumerate(provider_rounds if provider_rounds is not None else [usage_event["usage"]])
    ]
    monkeypatch.setattr(execution, "_completed_provider_usage", lambda _run_id: _return(receipts))

    assert await asyncio.wait_for(
        execution.execute_queued_run("run-1", owner="worker-1", registration_id="registration-1"), timeout=5
    ) is True
    return finished[-1]["usage_record"]


async def test_executor_bills_the_usage_event_cache_split(monkeypatch):
    """The worker's usage event → frozen-snapshot cost → ledger record hop keeps the split."""
    record = await _execute_with_usage_event(
        monkeypatch, {"type": "usage", "usage": TestCacheRates._BREAKDOWN.as_usage_dict()}
    )
    assert record["prompt_tokens"] == 1000
    assert record["breakdown"] == TestCacheRates._BREAKDOWN
    assert record["usage_cost"].raw_cost == Decimal("0.0033300000")
    assert record["usage_cost"].pricing_status == "priced"
    assert {item["kind"]: item["quantity"] for item in record["usage_components"]}["input_tokens"] == "100"


@pytest.mark.parametrize("threshold", [None, 272_000], ids=["legacy-default", "catalog-threshold"])
@pytest.mark.parametrize("round_prompts", [(150_000, 150_000), (150_000, 300_000)])
async def test_executor_selects_tiers_per_provider_receipt_not_aggregate(monkeypatch, round_prompts, threshold):
    frozen = {
        "input_price_per_token": "0.000001",
        "output_price_per_token": "0.000002",
        "input_price_per_token_above_200k": "0.000003",
        "output_price_per_token_above_200k": "0.000004",
        "cache_read_price_per_token": "0.000005",
        "cache_read_price_per_token_above_200k": "0.000006",
        "cache_price_sources": {"cache_read": "native_catalog"},
        **({"long_context_threshold_tokens": threshold} if threshold is not None else {}),
        "margin_multiplier": "1",
        "chat_credit_per_usd": "1",
    }
    rounds = [
        UsageBreakdown.from_totals(prompt, 2, cache_read_input_tokens=10)
        for prompt in round_prompts
    ]
    aggregate = rounds[0] + rounds[1]
    record = await _execute_with_usage_event(
        monkeypatch, {"type": "usage", "usage": aggregate.as_usage_dict()},
        frozen_prices=frozen, provider_rounds=[usage.as_usage_dict() for usage in rounds],
    )
    expected = sum((
        (prompt - 10) * Decimal("0.000003" if prompt > (threshold or 200_000) else "0.000001")
        + 2 * Decimal("0.000004" if prompt > (threshold or 200_000) else "0.000002")
        + 10 * Decimal("0.000006" if prompt > (threshold or 200_000) else "0.000005")
        for prompt in round_prompts
    ), Decimal("0"))
    assert record["prompt_tokens"] == sum(round_prompts)
    assert record["usage_cost"].raw_cost == expected
    components = record["usage_components"]
    assert {item["segment_id"] for item in components} == {"provider:0:0", "provider:1:0"}
    assert sum(Decimal(item["cost_usd"]) for item in components) == expected
    hooks = execution._DurableExecutionHooks(run_id="run", owner="worker")
    run = SimpleNamespace(pricing_snapshot=frozen)
    assert sum(
        hooks._actual_credit(run, "chat_completions", usage.as_usage_dict(), None)
        for usage in rounds
    ) == credit.credits_for_cost(expected, 1, 1)


async def test_provider_receipt_loader_keeps_completed_call_identity_and_legacy_result_usage(monkeypatch):
    usage = UsageBreakdown.from_totals(150_000, 2).as_usage_dict()
    queries = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, query):
            queries.append(query)
            return SimpleNamespace(all=lambda: [
                ("provider:0:0", usage, None),
                ("provider:1:0", None, {"usage": usage}),
            ])

    monkeypatch.setattr(execution, "_factory", lambda: Session)
    monkeypatch.setattr(execution, "load_segment_payload", lambda value: value)
    assert await execution._completed_provider_usage("run-1") == [
        ("provider:0:0", usage), ("provider:1:0", usage),
    ]
    assert set(queries[0].compile().params.values()) == {"run-1", "chat_completions", "completed"}


class TestInterruptedAnthropicStream:
    """A /v1/messages stream cut before message_stop still bills message_start's cache split."""

    _START_USAGE = {"input_tokens": 100, "cache_read_input_tokens": 90_000, "output_tokens": 1}

    async def _interrupted_bill(self, monkeypatch, cache_prices: dict, events: list[dict], count_tokens=None) -> dict:
        monkeypatch.setattr(provider_metadata, "bundled_cache_rates", lambda *_args: {})
        async def stream():
            for event in events:
                yield event
            raise ConnectionError("upstream stream reset")

        async def fake_messages(**_kwargs):
            return stream()

        captured: dict = {}

        async def apply_usage(**kwargs):
            captured.update(kwargs)
            return Decimal("0")

        def reported_input_only(_model, *, messages=None, text=None):
            # The prompt fallback would bill 90_100 uncached tokens; it must not run.
            assert messages is None
            return 2

        monkeypatch.setattr(completion_api.provider_client, "aanthropic_messages", fake_messages)
        monkeypatch.setattr(completion_api.provider_metadata, "count_tokens", count_tokens or reported_input_only)
        monkeypatch.setattr(completion_api, "_with_passthrough_compaction", lambda options, **_kwargs: options)
        monkeypatch.setattr(completion_api.credit, "apply_usage", apply_usage)

        iterator = await completion_api.complete_anthropic(
            resolved={
                "model_name": _MODEL,
                "provider_type": "anthropic",
                "provider_name": "anthropic",
                "margin_multiplier": Decimal("1"),
                "input_price_per_token": _INPUT,
                "output_price_per_token": _OUTPUT,
                "price_source": "manual",
                **cache_prices,
            },
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=1024,
            stream=True,
            user_id="u1",
            project_id="p1",
            api_key_id=None,
            options={},
        )
        with pytest.raises(ConnectionError):
            async for _event in iterator:
                pass
        return captured

    @pytest.mark.parametrize(
        ("cache_prices", "raw_cost", "status"),
        [
            # 100×3e-6 + 2×1.5e-5; the 90_000 cache-read tokens bill 0 until a rate is set.
            (_NO_CACHE_PRICES, Decimal("0.0003300000"), "partial"),
            # + 90_000×3e-7
            (_CACHE_PRICES, Decimal("0.0273300000"), "priced"),
        ],
        ids=["rates-unset", "rates-set"],
    )
    async def test_cut_stream_keeps_message_start_cache_split(self, monkeypatch, cache_prices, raw_cost, status):
        captured = await self._interrupted_bill(
            monkeypatch,
            cache_prices,
            [
                {"type": "message_start", "message": {"usage": dict(self._START_USAGE)}},
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "부분"}},
            ],
        )

        breakdown = captured["breakdown"]
        assert (captured["prompt_tokens"], captured["completion_tokens"]) == (90_100, 2)
        assert breakdown.cache_read_input_tokens == 90_000
        assert breakdown.uncached_input_tokens == 100
        assert captured["usage_cost"].input_cost == Decimal("0.0003000000")
        assert captured["usage_cost"].raw_cost == raw_cost
        assert captured["usage_cost"].pricing_status == status
        row = await _ledger_row(captured["usage_cost"], breakdown)
        assert (row.prompt_tokens, row.cache_read_input_tokens) == (90_100, 90_000)

    async def test_reported_output_wins_when_it_exceeds_the_local_count(self, monkeypatch):
        captured = await self._interrupted_bill(
            monkeypatch,
            _NO_CACHE_PRICES,
            [
                {"type": "message_start", "message": {"usage": dict(self._START_USAGE)}},
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "부분"}},
                {"type": "message_delta", "usage": {"output_tokens": 7}},
            ],
        )
        assert captured["completion_tokens"] == 7
        assert captured["breakdown"].cache_read_input_tokens == 90_000

    async def test_adapter_zero_start_usage_counts_the_prompt_locally(self, monkeypatch):
        # A provider adapter can start with all-zero provisional usage; trusting
        # it would bill the prompt as free when the stream is interrupted.
        counted: list[str] = []

        def count_tokens(_model, *, messages=None, text=None):
            counted.append("messages" if messages is not None else "text")
            return 4_321 if messages is not None else 2

        captured = await self._interrupted_bill(
            monkeypatch,
            _NO_CACHE_PRICES,
            [
                {
                    "type": "message_start",
                    "message": {
                        "usage": {
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                        }
                    },
                },
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "부분"}},
            ],
            count_tokens=count_tokens,
        )

        assert "messages" in counted
        assert (captured["prompt_tokens"], captured["completion_tokens"]) == (4_321, 2)
        assert captured["breakdown"].cache_read_input_tokens == 0
        assert captured["usage_cost"].input_cost == Decimal("0.0129630000")
        assert captured["usage_cost"].pricing_status == "priced"


class TestAdvisorCachePricing:
    """The managed advisor splits its prompt like every other billing path."""

    _ADVISOR_ROUTE = {
        "model_name": "gpt-5.6-sol",
        "provider_type": "openai",
        "input_price_per_token": _INPUT,
        "output_price_per_token": _OUTPUT,
        "cache_read_price_per_token": None,
        "cache_write_price_per_token": None,
        "cache_write_1h_price_per_token": None,
    }

    async def _advisor_usage(self, monkeypatch) -> tuple[advisor.AdvisorResult, tuple[dict, ...]]:
        async def acompletion(**_kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="advice"))],
                usage=ProviderObject(
                    prompt_tokens=1000, completion_tokens=10, prompt_tokens_details={"cached_tokens": 800}
                ),
            )

        async def use_allowed(*_args):
            return True

        monkeypatch.setattr(advisor.provider_client, "acompletion", acompletion)
        monkeypatch.setattr(managed, "_managed_use_allowed", use_allowed)
        result = await advisor.ask_with_route(route=self._ADVISOR_ROUTE, goal="review", visible_messages=[])
        executed = await managed._execute_managed_advisor(
            {"goal": "review"},
            ToolContext(
                project_id="p1",
                user_id="u1",
                managed_advisor={"route": self._ADVISOR_ROUTE, "options": {"max_uses": 2}},
            ),
        )
        return result, executed.usage

    async def test_advisor_result_keeps_total_input_and_cache_split(self, monkeypatch):
        result, usage = await self._advisor_usage(monkeypatch)

        assert (result.prompt_tokens, result.completion_tokens) == (1000, 10)
        assert result.breakdown.cache_read_input_tokens == 800
        assert [(item["kind"], item["price_key"], item["quantity"]) for item in usage] == [
            ("advisor_input_tokens", "advisor_input_price_per_token", "200"),
            ("advisor_output_tokens", "advisor_output_price_per_token", "10"),
            ("advisor_cache_read_tokens", "advisor_cache_read_price_per_token", "800"),
        ]
        assert all(item["prompt_tokens"] == 1000 for item in usage)

    def test_advisor_cache_tier_uses_each_call_prompt_size(self):
        def call(prompt):
            return [
                {"kind": "advisor_input_tokens", "price_key": "advisor_input_price_per_token",
                 "unit": "token", "source": "advisor", "quantity": str(prompt - 120_000), "prompt_tokens": prompt},
                {"kind": "advisor_output_tokens", "price_key": "advisor_output_price_per_token",
                 "unit": "token", "source": "advisor", "quantity": "0", "prompt_tokens": prompt},
                {"kind": "advisor_cache_read_tokens", "price_key": "advisor_cache_read_price_per_token",
                 "unit": "token", "source": "advisor", "quantity": "120000", "prompt_tokens": prompt},
            ]

        frozen = {"component_prices": {
            "advisor_input_price_per_token": "0", "advisor_output_price_per_token": "0",
            "advisor_cache_read_price_per_token": "0.0000002",
            "advisor_cache_read_price_per_token_above_200k": "0.0000004",
        }}
        separate = call(150_000) + call(150_000)
        total, rows = execution._managed_usage_components(separate, pricing_snapshot=frozen, model_name="gemini")
        assert total == Decimal("0.0480000000")
        assert [row["unit_price_usd"] for row in rows if row["kind"] == "advisor_cache_read_tokens"] == [
            "0.0000002", "0.0000002",
        ]

        total, rows = execution._managed_usage_components(call(200_001), pricing_snapshot=frozen, model_name="gemini")
        assert total == Decimal("0.0480000000")
        assert rows[-1]["unit_price_usd"] == "0.0000004"
        with pytest.raises(execution.DurableRunError, match="prompt size"):
            execution._managed_usage_components(
                [{key: value for key, value in row.items() if key != "prompt_tokens"} for row in call(200_001)],
                pricing_snapshot=frozen, model_name="gemini",
            )


    def test_admission_freezes_only_set_advisor_cache_rates(self):
        resolved = {
            "provider_id": 1,
            "model_id": 10,
            "provider_name": "anthropic",
            "model_name": _MODEL,
            "config_version_hash": "hash",
            "input_price_per_token": _INPUT,
            "output_price_per_token": _OUTPUT,
            **_NO_CACHE_PRICES,
        }
        advisor_route = {
            **self._ADVISOR_ROUTE,
            "provider_id": 2,
            "model_id": 20,
            "provider_name": "openai",
            "config_version_hash": "advisor-hash",
            "cache_read_price_per_token": Decimal("0.0000003"),
        }
        _capability, pricing_snapshot = _run_snapshots(resolved, {}, feature_routes={"advisor": advisor_route})
        prices = pricing_snapshot["component_prices"]

        assert Decimal(prices["advisor_cache_read_price_per_token"]) == Decimal("0.0000003")
        assert "advisor_cache_write_price_per_token" not in prices
        assert "advisor_cache_write_1h_price_per_token" not in prices

    @pytest.mark.parametrize(
        ("component_prices", "cost", "unpriced"),
        [
            # 200×3e-6 + 10×1.5e-5; the 800 cached tokens bill 0 without a rate.
            ({}, Decimal("0.0007500000"), True),
            # + 800×3e-7
            ({"advisor_cache_read_price_per_token": "0.0000003"}, Decimal("0.0009900000"), False),
        ],
        ids=["rate-unset", "rate-set"],
    )
    async def test_managed_pricing_bills_cache_at_its_rate_or_zero(self, monkeypatch, component_prices, cost, unpriced):
        _result, usage = await self._advisor_usage(monkeypatch)
        total, components = execution._managed_usage_components(
            list(usage),
            pricing_snapshot={
                "component_prices": {
                    "advisor_input_price_per_token": str(_INPUT),
                    "advisor_output_price_per_token": str(_OUTPUT),
                    **component_prices,
                }
            },
            model_name="executor",
        )

        assert total == cost
        cache = next(item for item in components if item["kind"] == "advisor_cache_read_tokens")
        assert cache["metadata"] == ({"unpriced": True} if unpriced else {})
        assert all(
            Decimal(item["quantity"]) * Decimal(item["unit_price_usd"]) == Decimal(item["cost_usd"])
            for item in components
        )
        for component in components:
            UsageComponent.model_validate(component)

    def test_missing_required_advisor_price_still_fails_closed(self):
        with pytest.raises(execution.DurableRunError):
            execution._managed_usage_components(
                [
                    {
                        "kind": "advisor_input_tokens",
                        "price_key": "advisor_input_price_per_token",
                        "quantity": "10",
                        "unit": "token",
                        "source": "advisor",
                    }
                ],
                pricing_snapshot={"component_prices": {}},
                model_name="executor",
            )

    @pytest.mark.parametrize(
        ("component_prices", "raw_cost", "status"),
        [
            # executor 0.00333 + advisor 0.00075 (cache read free)
            ({}, Decimal("0.0040800000"), "partial"),
            ({"advisor_cache_read_price_per_token": "0.0000003"}, Decimal("0.0043200000"), "priced"),
        ],
        ids=["rate-unset", "rate-set"],
    )
    async def test_executor_marks_unpriced_advisor_cache_partial(self, monkeypatch, component_prices, raw_cost, status):
        _result, usage = await self._advisor_usage(monkeypatch)
        record = await _execute_with_usage_event(
            monkeypatch,
            {"type": "usage", "usage": TestCacheRates._BREAKDOWN.as_usage_dict(), "tool_usage": list(usage)},
            component_prices={
                "advisor_input_price_per_token": str(_INPUT),
                "advisor_output_price_per_token": str(_OUTPUT),
                **component_prices,
            },
        )

        assert record["usage_cost"].raw_cost == raw_cost
        assert record["usage_cost"].pricing_status == status
        kinds = {item["kind"]: item["quantity"] for item in record["usage_components"]}
        assert (kinds["advisor_input_tokens"], kinds["advisor_cache_read_tokens"]) == ("200", "800")


class TestFrozenModelLongContext:
    @staticmethod
    def _route(**overrides):
        return {
            "provider_id": 1,
            "model_id": 10,
            "provider_name": "native",
            "provider_type": "openai",
            "model_name": "catalog-test-model",
            "api_model_name": "catalog-test-model",
            "config_version_hash": "frozen-hash",
            "input_price_per_token": Decimal("0.000001"),
            "output_price_per_token": Decimal("0.000002"),
            "input_price_per_token_above_200k": Decimal("0.000003"),
            "output_price_per_token_above_200k": Decimal("0.000004"),
            "cache_read_price_per_token": Decimal("0.000005"),
            "cache_read_price_per_token_above_200k": Decimal("0.000006"),
            "cache_price_sources": {"cache_read": "native_catalog"},
            "long_context_threshold_tokens": 272_000,
            "capabilities": {"prompt_caching": True, "context_limit": 300_000},
            "price_source": "native_catalog",
            **overrides,
        }

    def test_admission_freezes_main_advisor_and_summary_tiers(self):
        route = self._route()
        advisor_route = self._route(long_context_threshold_tokens=300_000)
        summary_route = self._route(long_context_threshold_tokens=250_000)
        _, frozen = _run_snapshots(
            route, {}, feature_routes={"advisor": advisor_route}, summary_route=summary_route,
        )
        assert frozen["long_context_threshold_tokens"] == 272_000
        assert frozen["advisor_long_context_threshold_tokens"] == 300_000
        assert frozen["summary_route"]["long_context_threshold_tokens"] == 250_000
        for key in ("input_price_per_token_above_200k", "output_price_per_token_above_200k"):
            assert Decimal(frozen[key]) == route[key]
            assert Decimal(frozen["summary_route"][key]) == summary_route[key]
            assert Decimal(frozen["component_prices"][f"advisor_{key}"]) == advisor_route[key]
        route["input_price_per_token_above_200k"] = Decimal("1")
        route["long_context_threshold_tokens"] = 1
        route["cache_price_sources"]["cache_read"] = "manual"
        assert frozen["long_context_threshold_tokens"] == 272_000
        assert Decimal(frozen["input_price_per_token_above_200k"]) == Decimal("0.000003")
        assert frozen["cache_price_sources"]["cache_read"] == "native_catalog"
        json.dumps(frozen)

    @pytest.mark.parametrize(("prompt", "tier"), [(200_001, False), (300_000, False), (300_001, True)])
    def test_advisor_uses_own_frozen_threshold_for_all_token_categories(self, prompt, tier):
        _, frozen = _run_snapshots(
            self._route(), {}, feature_routes={"advisor": self._route(long_context_threshold_tokens=300_000)},
        )
        records = [
            {"kind": kind, "price_key": price_key, "unit": "token", "source": "advisor",
             "quantity": str(quantity), "prompt_tokens": prompt}
            for kind, price_key, quantity in (
                ("advisor_input_tokens", "advisor_input_price_per_token", prompt - 10),
                ("advisor_output_tokens", "advisor_output_price_per_token", 2),
                ("advisor_cache_read_tokens", "advisor_cache_read_price_per_token", 10),
            )
        ]
        total, components = execution._managed_usage_components(
            records, pricing_snapshot=frozen, model_name="executor",
        )
        rates = [Decimal(rate) for rate in (
            ("0.000003", "0.000004", "0.000006") if tier else ("0.000001", "0.000002", "0.000005")
        )]
        assert total == (prompt - 10) * rates[0] + 2 * rates[1] + 10 * rates[2]
        assert [Decimal(component["unit_price_usd"]) for component in components] == rates

    def test_advisor_reservation_covers_frozen_base_tiers(self):
        _, frozen = _run_snapshots(
            self._route(), {}, feature_routes={"advisor": self._route()},
        )
        run = SimpleNamespace(
            pricing_snapshot=frozen,
            capability_snapshot={"feature_routes": {"advisor": {"context_limit": 300_000}}},
        )
        frozen["chat_credit_per_usd"] = "1"
        frozen["margin_multiplier"] = "1"
        frozen["component_prices"]["advisor_cache_read_price_per_token"] = "0"
        frozen["component_prices"].pop("advisor_cache_read_price_per_token_above_200k")
        expected = Decimal("0.000003") * 300_000 + Decimal("0.000004") * advisor._MAX_ADVISOR_TOKENS
        assert execution._tool_credit_bound(run, "managed_advisor") >= expected
        run.capability_snapshot["feature_routes"]["advisor"]["output_budget_enforced"] = False
        frozen["component_prices"]["advisor_output_price_per_token"] = "0"
        with pytest.raises(execution.DurableRunError, match="output budget"):
            execution._tool_credit_bound(run, "managed_advisor")

    async def test_completion_bills_admitted_tiers_without_reading_catalog(self, monkeypatch):
        route = self._route(token_rates={}, required_token_modalities=[], margin_multiplier=Decimal("1"))
        captured = {}

        def forbid_catalog(*_args, **_kwargs):
            raise AssertionError("settlement must not read the catalog")

        async def apply_usage(**kwargs):
            captured.update(kwargs)
            return Decimal("1")

        monkeypatch.setattr(provider_metadata, "native_catalog_entry", forbid_catalog)
        monkeypatch.setattr(provider_metadata, "bundled_cache_rates", forbid_catalog)
        monkeypatch.setattr(credit, "apply_usage", apply_usage)
        prompt_tokens, completion_tokens, _ = await completion_api._bill(
            route, [], "", ProviderObject(
                prompt_tokens=272_001, completion_tokens=2, prompt_tokens_details={"cached_tokens": 10},
            ),
            event_id="frozen-tier", user_id="u1", project_id="p1", api_key_id=None,
        )
        assert (prompt_tokens, completion_tokens) == (272_001, 2)
        cost = captured["usage_cost"]
        assert cost.input_cost == 271_991 * Decimal("0.000003")
        assert cost.output_cost == 2 * Decimal("0.000004")
        assert cost.cache_read_cost == 10 * Decimal("0.000006")

    async def test_completion_passes_effective_capabilities_to_transport(self, monkeypatch):
        route = self._route()
        captured = {}

        async def complete(*_args, **kwargs):
            captured.update(kwargs)
            return ProviderObject(choices=[{
                "message": {"content": "done", "tool_calls": None}, "finish_reason": "stop",
            }], usage={"prompt_tokens": 1, "completion_tokens": 1})

        monkeypatch.setattr(completion_api.provider_client, "acompletion", complete)
        await completion_api.invoke_chat_once(
            resolved=route, messages=[], max_tokens=1, temperature=None, tool_choice="auto",
        )
        assert captured["extra"] == {"capabilities_override": route["capabilities"], "tool_choice": "auto"}

    def test_admission_freezes_main_advisor_summary_modality_tier_maps(self):
        def route(model, threshold):
            return self._route(
                model_name=model, long_context_threshold_tokens=threshold,
                media_pricing={"token_rates": {"audio": {
                    "input_per_million": "10", "cache_read_per_million": "1", "output_per_million": "20",
                }}},
                token_rates_above_200k={"audio": {
                    "input_per_million": "30", "cache_read_per_million": "3", "output_per_million": "60",
                }},
            )

        main = route("main", 272_000)
        advisor_route = route("advisor", 300_000)
        summary = route("summary", 250_000)
        main["token_rates_follow_text"] = True
        advisor_route["token_rates_follow_text"] = False
        summary["token_rates_follow_text"] = True
        _, frozen = _run_snapshots(
            main, {}, feature_routes={"advisor": advisor_route}, summary_route=summary,
        )
        assert frozen["token_rates_follow_text"] is True
        assert frozen["advisor_token_rates_follow_text"] is False
        assert frozen["summary_route"]["token_rates_follow_text"] is True
        for snapshot, prefix in ((frozen, ""), (frozen, "advisor_"), (frozen["summary_route"], "")):
            assert snapshot[f"{prefix}token_rates"]["audio"]["input_per_million"] == "10"
            assert snapshot[f"{prefix}token_rates_above_200k"]["audio"]["input_per_million"] == "30"
        admitted = completion_api.billing_route(main, [], protocol="chat")
        assert admitted["token_rates_follow_text"] is True
        for resolved in (main, advisor_route, summary):
            resolved["media_pricing"]["token_rates"]["audio"]["input_per_million"] = "900"
            resolved["token_rates_above_200k"]["audio"]["input_per_million"] = "999"
        assert admitted["token_rates_above_200k"]["audio"]["input_per_million"] == "30"
        assert frozen["token_rates_above_200k"]["audio"]["input_per_million"] == "30"
        assert frozen["advisor_token_rates_above_200k"]["audio"]["input_per_million"] == "30"
        assert frozen["summary_route"]["token_rates_above_200k"]["audio"]["input_per_million"] == "30"
        json.dumps(frozen)

    async def test_completion_bills_distinct_frozen_modality_tier_without_catalog(self, monkeypatch):
        route = self._route(
            token_rates={"audio": {"input_per_million": "10", "cache_read_per_million": "1",
                                   "output_per_million": "20"}},
            token_rates_above_200k={"audio": {"input_per_million": "30", "cache_read_per_million": "3",
                                             "output_per_million": "60"}},
            required_token_modalities=["audio_input", "audio_output"], margin_multiplier=Decimal("1"),
        )
        captured = {}

        def forbid_catalog(*_args, **_kwargs):
            raise AssertionError("settlement must not read the catalog")

        async def apply_usage(**kwargs):
            captured.update(kwargs)
            return Decimal("1")

        monkeypatch.setattr(provider_metadata, "native_catalog_entry", forbid_catalog)
        monkeypatch.setattr(provider_metadata, "bundled_cache_rates", forbid_catalog)
        monkeypatch.setattr(credit, "apply_usage", apply_usage)
        await completion_api._bill(
            route, [], "", {
                "prompt_tokens": 272_001, "completion_tokens": 10, "cache_read_input_tokens": 125,
                "modality_tokens": {"audio": {
                    "input_tokens": 1000, "output_tokens": 4, "cache_read_input_tokens": 100,
                }},
            },
            event_id="frozen-modality-tier", user_id="u1", project_id="p1", api_key_id=None,
        )
        cost = captured["usage_cost"]
        assert cost.input_cost == 270_976 * Decimal("0.000003") + 900 * Decimal("0.000030")
        assert cost.output_cost == 6 * Decimal("0.000004") + 4 * Decimal("0.000060")
        assert cost.cache_read_cost == 25 * Decimal("0.000006") + 100 * Decimal("0.000003")
        assert cost.raw_cost == cost.input_cost + cost.output_cost + cost.cache_read_cost
