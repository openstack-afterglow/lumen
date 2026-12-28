from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from lumen.models.chat_db import (
    ChatModelRoleDefault,
    ChatModelTierMember,
    ChatProviderUsage,
    ChatUsageLog,
    LlmModel,
    LlmProvider,
    LlmProviderAccount,
    LlmProviderCredential,
)
from lumen.services.providers import pricing, repository, routing, search_transport
from lumen.services.providers.errors import ProviderValidationError


class _Transaction(AbstractAsyncContextManager):
    def __init__(self, session: _AsyncSession):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.session.sync.commit()
        else:
            self.session.sync.rollback()
        return False


class _AsyncSession(AbstractAsyncContextManager):
    def __init__(self, sync: Session, ids: dict[str, int]):
        self.sync = sync
        self.ids = ids

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.sync.close()
        return False

    def begin(self):
        return _Transaction(self)

    async def execute(self, statement):
        return self.sync.execute(statement)

    async def get(self, entity, identity):
        return self.sync.get(entity, identity)

    async def scalar(self, statement):
        return self.sync.scalar(statement)

    def add(self, row):
        self.sync.add(row)

    async def delete(self, row):
        self.sync.delete(row)

    async def flush(self):
        for row in self.sync.new:
            if isinstance(row, LlmModel) and row.id is None:
                row.id = self.ids["model"]
                self.ids["model"] += 1
            if isinstance(row, LlmProvider) and row.id is None:
                row.id = self.ids["provider"]
                self.ids["provider"] += 1
            for entity, counter in ((LlmProviderAccount, "account"), (LlmProviderCredential, "credential"),
                                    (ChatUsageLog, "usage")):
                if isinstance(row, entity) and row.id is None:
                    row.id = self.ids[counter]
                    self.ids[counter] += 1
        self.sync.flush()

    async def refresh(self, row, *, attribute_names):
        self.sync.refresh(row, attribute_names=attribute_names)


@pytest.fixture
def provider_db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    LlmProvider.__table__.create(engine)
    LlmModel.__table__.create(engine)
    ChatModelTierMember.__table__.create(engine)
    ChatModelRoleDefault.__table__.create(engine)
    LlmProviderAccount.__table__.create(engine)
    LlmProviderCredential.__table__.create(engine)
    ChatUsageLog.__table__.create(engine)
    ChatProviderUsage.__table__.create(engine)
    # This routing fixture only needs the pending-run conflict query, not MySQL's MEDIUMTEXT run payload.
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE chat_runs (id TEXT PRIMARY KEY, status TEXT)")
        connection.exec_driver_sql("CREATE TABLE chat_run_providers (run_id TEXT, provider_id INTEGER, model_id INTEGER)")
    sync_factory = sessionmaker(engine, expire_on_commit=False)
    ids = {"model": 100, "provider": 100, "account": 100, "credential": 100, "usage": 1000}

    def factory():
        return _AsyncSession(sync_factory(), ids)

    monkeypatch.setattr(repository, "_require_db", lambda: factory)
    monkeypatch.setattr(routing, "_require_db", lambda: factory)
    from lumen.services.providers import credentials

    monkeypatch.setattr(credentials, "decrypt_llm_provider_key", lambda value: value.removeprefix("encrypted:"))
    monkeypatch.setattr(
        routing,
        "_resolved_base_prices",
        lambda _model, _provider: (Decimal("0"), Decimal("0"), "manual", "test"),
    )
    monkeypatch.setattr(routing, "_effective_capabilities", lambda *_args, **_kwargs: ({}, "test"))
    monkeypatch.setattr(
        routing,
        "_pricing_aware_capabilities",
        lambda _model, capabilities, **_kwargs: capabilities,
    )
    monkeypatch.setattr(routing, "derive_encryption_subkey", lambda _domain: b"test-routing-key")
    monkeypatch.setattr(
        repository,
        "_model_public",
        lambda row, *, provider_type, auth_mode="api_key", **_kwargs: {
            "id": row.id,
            "model_name": row.model_name,
            "provider_type": provider_type,
            "auth_mode": auth_mode,
        },
    )

    def add_provider(
        *,
        provider_id: int = 1,
        provider_type: str = "perplexity",
        api_provider: str | None = None,
        sort_order: int = 0,
        auth_mode: str = "api_key",
        is_active: bool = True,
    ):
        with sync_factory.begin() as session:
            session.add(
                LlmProvider(
                    id=provider_id,
                    name=f"{provider_type}-{provider_id}",
                    provider_type=provider_type,
                    **({"api_provider": api_provider} if api_provider is not None else {}),
                    sort_order=sort_order,
                    auth_mode=auth_mode,
                    is_active=is_active,
                    margin_multiplier=Decimal("1"),
                    selection_policy="priority",
                    accounts=[LlmProviderAccount(
                        id=provider_id, provider_id=provider_id, name="fixture-account", is_active=True,
                        priority=0, weight=1,
                        credentials=[LlmProviderCredential(
                            id=provider_id, account_id=provider_id, name="fixture-credential", auth_mode=auth_mode,
                            encrypted_api_key=f"encrypted:key-{provider_id}" if auth_mode == "api_key" else None,
                            subscription_status="configured" if auth_mode != "api_key" else "disconnected",
                            generation=0, is_active=True, priority=0, weight=1,
                        )],
                    )],
                )
            )

    def add_model(
        model_name: str,
        *,
        model_id: int = 10,
        provider_id: int = 1,
        is_active: bool = True,
        sort_order: int = 0,
        model_kind: str = "text",
    ):
        with sync_factory.begin() as session:
            session.add(
                LlmModel(
                    id=model_id,
                    provider_id=provider_id,
                    model_name=model_name,
                    model_kind=model_kind,
                    sort_order=sort_order,
                    input_price=Decimal("0"),
                    output_price=Decimal("0"),
                    price_source="manual",
                    is_active=is_active,
                )
            )

    def model_name(model_id: int) -> str:
        with sync_factory() as session:
            return session.scalar(select(LlmModel.model_name).where(LlmModel.id == model_id))

    yield add_provider, add_model, model_name
    engine.dispose()


@pytest.mark.parametrize("kind", ["text", "image", "tts", "stt", "realtime"])
@pytest.mark.parametrize("direction", ["input", "output"])
async def test_admin_prices_save_independently_and_preserve_null_zero_and_other_rates(
    provider_db, admin_client, monkeypatch, kind, direction
):
    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    monkeypatch.setattr(pricing, "effective_prices_per_million", lambda *_args, **_kwargs: (None, None))
    field = f"{direction}_price_per_million"
    other = f"{'output' if direction == 'input' else 'input'}_price_per_million"
    media = {"token_rates": {"image": {"input_per_million": "8", "output_per_million": "30"}}}
    created = await admin_client.post(
        "/v1/admin/models",
        json={
            "provider_id": 1,
            "model_name": f"opaque-{kind}-{direction}",
            "model_kind": kind,
            field: "5.0001",
            "media_pricing": media,
            # Image rows without an executable priced variant can only be saved inactive.
            **({"is_active": False} if kind == "image" else {}),
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert Decimal(body[field]) == Decimal("5.0001")
    assert body[other] is None
    assert body["media_pricing"] == media
    if kind == "text":
        assert body["price_source"] == "manual"
        assert body["effective_price_source"] == "partial"
        assert body["effective_capabilities"]["feature_gates"]["text"]["pricing_available"] is False
    model_id = body["id"]
    path = f"/v1/admin/models/{model_id}"

    free = await admin_client.patch(path, json={other: "0"})
    assert free.status_code == 200, free.text
    assert Decimal(free.json()[field]) == Decimal("5.0001")
    assert Decimal(free.json()[other]) == 0
    cleared = await admin_client.patch(path, json={"model_kind": kind, field: None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()[field] is None
    assert Decimal(cleared.json()[other]) == 0

    cached = await admin_client.patch(path, json={"cache_read_price_per_million": "1.25"})
    assert cached.status_code == 200, cached.text
    listed = await admin_client.get("/v1/admin/models")
    assert listed.status_code == 200, listed.text
    saved = next(row for row in listed.json() if row["id"] == model_id)
    assert saved[field] is None
    assert Decimal(saved[other]) == 0
    assert Decimal(saved["cache_read_price_per_million"]) == Decimal("1.25")
    assert saved["media_pricing"] == media
    if kind == "text":
        assert saved["price_source"] == "manual"
        assert saved["effective_capabilities"]["feature_gates"]["text"]["pricing_available"] is False

    reset = await admin_client.patch(path, json={other: None})
    assert reset.status_code == 200, reset.text
    assert reset.json()[field] is None and reset.json()[other] is None
    assert Decimal(reset.json()["cache_read_price_per_million"]) == Decimal("1.25")
    assert reset.json()["media_pricing"] == media
    if kind == "text":
        assert reset.json()["price_source"] is None


async def test_legacy_secret_snapshot_requires_coordinated_readmission(provider_db):
    add_provider, add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    add_model("legacy-text-contract")
    current = await routing.resolve_model("legacy-text-contract")
    assert current["api_key"] is None
    assert current["provider_auth"]["credential_id"] == 1
    restored = await routing.resolve_model_snapshot(
        {"provider_id": 1, "model_id": 10,
         "config_version_hash": "b1f4f048f540ce3bd822c4c35f66c5e2975962b725d5d3a172324727df62190c"}
    )
    assert restored is None


async def test_perplexity_create_stores_transport_route_and_rejects_public_duplicate(provider_db):
    add_provider, _add_model, model_name = provider_db
    add_provider()

    created = await repository.create_model(
        provider_id=1,
        model_name="perplexity/sonar",
        input_price_per_million="0",
        output_price_per_million="0",
    )

    assert created["model_name"] == "perplexity/perplexity/sonar"
    assert model_name(created["id"]) == "perplexity/perplexity/sonar"
    with pytest.raises(ProviderValidationError, match="공개 model_name"):
        await repository.create_model(
            provider_id=1,
            model_name="perplexity/perplexity/sonar",
            input_price_per_million="0",
            output_price_per_million="0",
        )


async def test_perplexity_same_public_name_patch_keeps_legacy_internal_key(provider_db, monkeypatch):
    add_provider, add_model, model_name = provider_db
    add_provider()
    add_model("perplexity/sonar")

    async def lock_model(session, *, provider_id, model_ids=None):
        provider = await session.get(LlmProvider, provider_id)
        models = [await session.get(LlmModel, model_id) for model_id in sorted(model_ids or ())]
        return provider, models

    monkeypatch.setattr(repository, "_lock_mutable_route", lock_model)

    updated = await repository.update_model(10, {"model_name": "perplexity/sonar"})

    assert updated["model_name"] == "perplexity/sonar"
    assert model_name(10) == "perplexity/sonar"


async def test_api_route_selects_explicit_provider_and_rejects_ambiguity(provider_db):
    add_provider, add_model, _model_name = provider_db
    canonical = "anthropic/claude-sonnet-4-6"
    add_provider(provider_id=1, provider_type="anthropic")
    add_provider(provider_id=2, provider_type="perplexity")
    add_model(canonical, model_id=11, provider_id=1)
    add_model(f"perplexity/{canonical}", model_id=12, provider_id=2)

    selected = await routing.resolve_api_model(canonical, provider="perplexity")

    assert selected["model_id"] == 12
    assert selected["provider_type"] == "perplexity"
    assert selected["api_key"] is None
    assert selected["provider_auth"]["credential_id"] == 2
    assert selected["api_model_name"] == canonical
    with pytest.raises(routing.AmbiguousModelRouteError):
        await routing.resolve_api_model(canonical)
    assert await routing.resolve_api_model(canonical, provider="openai") is None


async def test_api_route_ignores_inactive_models_and_providers(provider_db):
    add_provider, add_model, _model_name = provider_db
    canonical = "openai/gpt-5.6-luna"
    add_provider(provider_id=1, provider_type="perplexity", is_active=False)
    add_provider(provider_id=2, provider_type="perplexity")
    add_model(f"perplexity/{canonical}", model_id=11, provider_id=1)
    add_model(f"perplexity/{canonical}", model_id=12, provider_id=2, is_active=False)

    assert await routing.resolve_api_model(canonical, provider="perplexity") is None


async def test_api_route_rejects_multiple_connections_of_same_provider_type(provider_db):
    add_provider, add_model, _model_name = provider_db
    canonical = "perplexity/sonar"
    add_provider(provider_id=1, provider_type="perplexity")
    add_provider(provider_id=2, provider_type="perplexity")
    add_model(f"perplexity/{canonical}", model_id=11, provider_id=1)
    add_model(f"perplexity/{canonical}", model_id=12, provider_id=2)

    with pytest.raises(routing.AmbiguousModelRouteError):
        await routing.resolve_api_model(canonical, provider="perplexity")


async def test_api_model_listing_keeps_internal_keys_private_and_does_not_decrypt(provider_db, monkeypatch):
    add_provider, add_model, _model_name = provider_db
    add_provider(provider_id=1, provider_type="perplexity")
    add_model("perplexity/perplexity/sonar", model_id=11)
    monkeypatch.setattr(
        "lumen.services.providers.credentials.decrypt_llm_provider_key",
        lambda _provider: (_ for _ in ()).throw(AssertionError("listing must not decrypt credentials")),
    )

    listed = await routing.list_api_models()

    assert [(row["api_model_name"], row["api_provider"]) for row in listed] == [
        ("perplexity/sonar", "perplexity")
    ]
    assert not any("api_key" in row or "encrypted_api_key" in row for row in listed)


async def test_api_route_resolves_unique_model_without_provider_argument(provider_db):
    add_provider, add_model, _model_name = provider_db
    add_provider(provider_id=1, provider_type="perplexity")
    add_provider(provider_id=2, provider_type="openai")
    add_model("perplexity/perplexity/deepseek-v4-flash-0731", model_id=10, provider_id=1)
    add_model("perplexity/perplexity/sonar", model_id=11, provider_id=1)
    add_model("gpt-4o", model_id=20, provider_id=2)

    # Unique Perplexity model called by bare name without provider
    res1 = await routing.resolve_api_model("deepseek-v4-flash-0731")
    assert res1 is not None
    assert res1["model_id"] == 10
    assert res1["provider_type"] == "perplexity"

    # Unique Perplexity model called by prefixed name without provider
    res2 = await routing.resolve_api_model("perplexity/deepseek-v4-flash-0731")
    assert res2 is not None
    assert res2["model_id"] == 10

    # Unique Perplexity sonar called by bare name without provider
    res3 = await routing.resolve_api_model("sonar")
    assert res3 is not None
    assert res3["model_id"] == 11
    assert res3["provider_type"] == "perplexity"

    # Unique OpenAI model called without provider
    res4 = await routing.resolve_api_model("gpt-4o")
    assert res4 is not None
    assert res4["model_id"] == 20
    assert res4["provider_type"] == "openai"


@pytest.mark.asyncio
async def test_api_route_resolves_gemini_model_with_or_without_provider(provider_db):
    add_provider, add_model, _model_name = provider_db
    add_provider(provider_id=30, provider_type="gemini")
    add_model("gemini/gemini-3.1-flash-lite", model_id=301, provider_id=30)
    add_model("gemini/gemini-3.8-flash", model_id=302, provider_id=30)

    # Resolve by shortened bare name without provider
    res1 = await routing.resolve_api_model("gemini-3.1-flash-lite")
    assert res1 is not None
    assert res1["model_id"] == 301
    assert res1["model_name"] == "gemini/gemini-3.1-flash-lite"
    assert res1["api_model_name"] == "gemini-3.1-flash-lite"
    assert res1["provider_type"] == "gemini"

    # Resolve by stored routing name
    res2 = await routing.resolve_api_model("gemini/gemini-3.1-flash-lite")
    assert res2 is not None
    assert res2["model_id"] == 301

    # Resolve with explicit provider
    res3 = await routing.resolve_api_model("gemini-3.8-flash", provider="gemini")
    assert res3 is not None
    assert res3["model_id"] == 302
    assert res3["api_model_name"] == "gemini-3.8-flash"


def test_capabilities_detect_exact_native_search_support():
    from lumen.services.capabilities import provider_capabilities

    caps_sonar = provider_capabilities("sonar", "perplexity")
    assert caps_sonar["web_search"] is True
    assert caps_sonar["web_search_required"] is True
    assert caps_sonar["feature_gates"]["web_search"] == {
        "available": False,
        "mode": "none",
        "reason_code": "pricing_unavailable",
        "pricing_available": False,
    }

    caps_deepseek = provider_capabilities("perplexity/perplexity/deepseek-v4-flash-0731", "perplexity")
    assert caps_deepseek["web_search"] is False
    assert caps_deepseek["feature_gates"]["web_search"]["available"] is False


async def test_image_registration_persists_prices_without_becoming_a_chat_route(provider_db, monkeypatch):
    monkeypatch.setattr(routing, "_effective_capabilities", pricing._effective_capabilities)
    monkeypatch.setattr(routing, "_pricing_aware_capabilities", pricing._pricing_aware_capabilities)
    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    created = await repository.create_model(
        provider_id=1,
        model_name="gpt-image-2",
        model_kind="image",
        media_pricing={"image_per_unit": "0.04", "image_variants": {"1024x1024:high": "0.08"}},
    )

    assert await routing.resolve_model("gpt-image-2") is None
    assert await routing.resolve_api_model("gpt-image-2") is None
    assert all(row["api_model_name"] != "gpt-image-2" for row in await routing.list_api_models())

    image = await routing.resolve_api_model("gpt-image-2", model_kind="image")
    assert image["model_id"] == created["id"]
    assert image["model_kind"] == "image"
    assert image["media_pricing"] == {
        "image_per_unit": "0.04",
        "image_variants": {"1024x1024:high": "0.08"},
    }
    assert image["capabilities"]["feature_gates"]["text"]["available"] is False
    assert image["capabilities"]["feature_gates"]["image_output"]["available"] is False
    assert any(row["api_model_name"] == "gpt-image-2" for row in await routing.list_api_models(model_kind="image"))


async def test_catalog_image_registration_exposes_price_and_ready_options(provider_db, admin_client, monkeypatch):
    from lumen.api.conversations import get_chat_capabilities
    from lumen.services import assets

    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(assets, "asset_pipeline_available", lambda: True)
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    monkeypatch.setattr(routing, "_effective_capabilities", pricing._effective_capabilities)
    monkeypatch.setattr(routing, "_pricing_aware_capabilities", pricing._pricing_aware_capabilities)
    created = await admin_client.post("/api/v1/chat/admin/models", json={
        "provider_id": 1, "model_name": "gpt-image-2.6-sunburst", "model_kind": "image",
    })
    assert created.status_code == 201
    model = created.json()
    assert model["price_origin"] == "native_catalog"
    assert model["effective_capabilities"]["feature_gates"]["image_output"] == {
        "available": True, "mode": "native", "reason_code": None, "pricing_available": True,
    }
    capabilities = await get_chat_capabilities(model_id=model["id"], model_kind="image", token_info={})
    assert capabilities["max_image_count"] == 10
    assert "1024x1024:max" in capabilities["available_image_variants"]
    assert capabilities["image_output_price_per_million"] == "30"
    assert capabilities["image_output_formats"] == ["png", "jpeg", "webp", "gif", "svg"]
    assert capabilities["image_backgrounds"] == ["auto", "opaque", "transparent"]
    assert capabilities["image_complexities"] == ["low", "medium", "high"]
    assert capabilities["image_custom_size"] == {
        "min_pixels": 655360, "max_pixels": 8294400, "dimension_multiple": 16, "max_edge": 3840, "max_aspect_ratio": 3,
    }
    assert capabilities["image_gif"] == {
        "min_frame_count": 2, "max_frame_count": 16, "default_frame_count": 9,
        "min_frame_duration_ms": 20, "max_frame_duration_ms": 2000, "default_frame_duration_ms": 200,
        "max_total_pixels": 10485760, "size_auto_supported": False,
    }
    monkeypatch.setattr(assets, "asset_pipeline_available", lambda: False)
    unavailable = await get_chat_capabilities(model_id=model["id"], model_kind="image", token_info={})
    assert unavailable["available_image_variants"] == [] and "image_output_formats" not in unavailable


async def test_admin_image_leaf_override_merges_validates_and_clears(provider_db, admin_client, monkeypatch):
    add_provider, _, _ = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    monkeypatch.setattr("lumen.services.assets.asset_pipeline_available", lambda: True)
    path = "/v1/admin/models"
    manual = {"override_mode": "leaf", "token_rates": {"image": {"output_per_million": "31"}}}
    created = await admin_client.post(path, json={
        "provider_id": 1, "model_name": "gpt-image-2.6-sunburst", "model_kind": "image",
        "media_pricing": manual,
    })
    assert created.status_code == 201, created.text
    model_id = created.json()["id"]
    model_path = f"{path}/{model_id}"
    # A PATCH without any media key must validate the stored sparse object against the catalog.
    updated = await admin_client.patch(model_path, json={"input_price_per_million": "0"})
    assert updated.status_code == 200, updated.text
    listed = await admin_client.get(path)
    assert listed.status_code == 200, listed.text
    model = next(row for row in listed.json() if row["id"] == model_id)
    assert model["media_pricing"] == manual
    assert model["effective_media_pricing"] == {
        "billing_basis": "tokens", "token_rates": {"image": {"input_per_million": "8.00", "output_per_million": "31"}},
    }
    assert model["effective_media_price_sources"] == {
        "billing_basis": "catalog", "token_rates": {"image": {"input_per_million": "catalog", "output_per_million": "manual"}},
    }
    assert model["effective_text_price_sources"] == {
        "input_price_per_million": "manual", "cache_read_price_per_million": "catalog",
    }
    assert model["catalog_entry"]["kind"] == "image"
    assert model["catalog_entry"]["id"] == "gpt-image-2.6-sunburst"
    assert model["catalog_entry"]["token_pricing"] == {"input": "5.00", "cache_read": "1.25"}
    assert model["catalog_entry"]["media_pricing"] == {
        "billing_basis": "tokens", "token_rates": {"image": {"input_per_million": "8.00", "output_per_million": "30.00"}},
    }
    assert model["effective_capabilities"]["feature_gates"]["image_output"]["available"]

    # A manual image cache rate is valid because effective pricing has catalog image input.
    updated = await admin_client.patch(model_path, json={"media_pricing": {
        "reservation_usd": "0.25", "token_rates": {"image": {"cache_read_per_million": "2"}},
    }})
    assert updated.status_code == 200, updated.text
    assert updated.json()["media_pricing"] == {
        "override_mode": "leaf", "reservation_usd": "0.25",
        "token_rates": {"image": {"output_per_million": "31", "cache_read_per_million": "2"}},
    }
    assert updated.json()["effective_media_price_sources"]["reservation_usd"] == "manual"
    # The target model name determines which catalog satisfies the cache-input dependency.
    renamed = await admin_client.patch(model_path, json={"model_name": "no-matching-catalog"})
    assert renamed.status_code == 400, renamed.text
    rejected = await admin_client.patch(model_path, json={"media_pricing": {"billing_basis": "unit"}})
    assert rejected.status_code == 400, rejected.text

    cleared = await admin_client.patch(model_path, json={
        "input_price_per_million": None,
        "media_pricing": {"reservation_usd": None, "token_rates": {"image": {
            "output_per_million": None, "cache_read_per_million": None,
        }}},
    })
    assert cleared.status_code == 200, cleared.text
    listed = await admin_client.get(path)
    assert listed.status_code == 200, listed.text
    model = next(row for row in listed.json() if row["id"] == model_id)
    assert model["media_pricing"] == {"override_mode": "leaf"}
    assert model["price_origin"] == "native_catalog" and model["price_source"] is None
    assert model["catalog_entry"]["kind"] == "image"
    assert model["catalog_entry"]["token_pricing"] == {"input": "5.00", "cache_read": "1.25"}
    assert model["effective_media_pricing"] == model["catalog_entry"]["media_pricing"]
    assert model["effective_media_price_sources"] == {
        "billing_basis": "catalog", "token_rates": {"image": {"input_per_million": "catalog", "output_per_million": "catalog"}},
    }
    assert model["effective_text_price_sources"] == {
        "input_price_per_million": "catalog", "cache_read_price_per_million": "catalog",
    }
    assert Decimal(model["effective_input_price_per_million"]) == 5


@pytest.mark.parametrize("mode", [{}, {"override_mode": "replace"}])
async def test_admin_image_replace_mode_preserves_wholesale_prices(provider_db, admin_client, monkeypatch, mode):
    add_provider, _, _ = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    path = "/v1/admin/models"
    created = await admin_client.post(path, json={
        "provider_id": 1, "model_name": "gpt-image-2.6-sunburst", "model_kind": "image",
        "media_pricing": {**mode, "image_per_unit": "0.04"}, "is_active": False,
    })
    assert created.status_code == 201, created.text
    model = created.json()
    assert model["media_pricing"] == {**mode, "image_per_unit": "0.04"}
    assert model["effective_media_pricing"] == {"image_per_unit": "0.04"}
    assert model["effective_media_price_sources"] == {"image_per_unit": "manual"}
    model_path = f"{path}/{model['id']}"
    converted = await admin_client.patch(model_path, json={"media_pricing": {"override_mode": "leaf"}})
    assert converted.status_code == 200, converted.text
    assert converted.json()["media_pricing"] == {"override_mode": "leaf", "image_per_unit": "0.04"}
    assert converted.json()["effective_media_pricing"]["billing_basis"] == "tokens"
    replaced = await admin_client.patch(model_path, json={"media_pricing": {"override_mode": "replace", "image_per_unit": "0.08"}})
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["effective_media_pricing"] == {"image_per_unit": "0.08"}
    cleared = await admin_client.patch(model_path, json={"media_pricing": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["media_pricing"] is None
    assert cleared.json()["effective_media_pricing"]["billing_basis"] == "tokens"


async def test_admin_image_leaf_variants_overlay_exact_keys(provider_db, admin_client, monkeypatch):
    add_provider, _, _ = provider_db
    add_provider(provider_type="gemini")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    path = "/v1/admin/models"
    created = await admin_client.post(path, json={
        "provider_id": 1, "model_name": "gemini-2.5-flash-image", "model_kind": "image",
        "media_pricing": {"override_mode": "leaf", "image_variants": {"1024x1024:auto": "0", "1024x1024:high": "0.08"}},
    })
    assert created.status_code == 201, created.text
    model = created.json()
    expected = {**model["catalog_entry"]["media_pricing"]["image_variants"], "1024x1024:auto": "0", "1024x1024:high": "0.08"}
    assert model["effective_media_pricing"]["image_variants"] == expected
    assert model["effective_media_price_sources"]["image_variants"] == {
        **dict.fromkeys(expected, "catalog"), "1024x1024:auto": "manual", "1024x1024:high": "manual",
    }
    cleared = await admin_client.patch(f"{path}/{model['id']}", json={
        "media_pricing": {"image_variants": {"1024x1024:auto": None, "1024x1024:high": None}},
    })
    assert cleared.status_code == 200, cleared.text
    model = cleared.json()
    assert model["media_pricing"] == {"override_mode": "leaf"}
    assert model["effective_media_pricing"] == model["catalog_entry"]["media_pricing"]


async def test_admin_unit_image_readiness_requires_an_executable_variant(provider_db, admin_client, monkeypatch):
    add_provider, _, _ = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    monkeypatch.setattr("lumen.services.assets.asset_pipeline_available", lambda: True)
    path = "/v1/admin/models"

    def image_gate(body):
        return body["effective_capabilities"]["feature_gates"]["image_output"]

    replace = await admin_client.post(path, json={
        "provider_id": 1, "model_name": "gpt-image-2", "model_kind": "image",
        "media_pricing": {"billing_basis": "unit", "image_per_unit": "0.04"}, "is_active": False,
    })
    assert replace.status_code == 201, replace.text
    # The base rate stays stored, but no request can execute without an exact variant.
    assert replace.json()["media_pricing"]["image_per_unit"] == "0.04"
    assert image_gate(replace.json()) == {
        "available": False, "mode": "none", "reason_code": "pricing_unavailable", "pricing_available": False,
    }
    assert replace.json()["image_pricing_readiness"] == {
        "ready": False, "reason": "pricing_unavailable", "executable_variants": [], "unsupported_variants": [],
        "supported_variants": replace.json()["image_pricing_readiness"]["supported_variants"],
    }
    assert "1024x1024:high" in replace.json()["image_pricing_readiness"]["supported_variants"]
    with_variant = await admin_client.patch(f"{path}/{replace.json()['id']}", json={"media_pricing": {
        "billing_basis": "unit", "image_per_unit": "0.04", "image_variants": {"1024x1024:high": "0.08"},
    }})
    assert with_variant.status_code == 200, with_variant.text
    assert image_gate(with_variant.json())["available"] is True
    assert with_variant.json()["image_pricing_readiness"]["ready"] is True
    assert with_variant.json()["image_pricing_readiness"]["executable_variants"] == ["1024x1024:high"]

    # Leaf mode: unit basis over a token-basis catalog has no variants until one is overlaid.
    leaf = await admin_client.post(path, json={
        "provider_id": 1, "model_name": "gpt-image-2.6-sunburst", "model_kind": "image",
        "media_pricing": {"override_mode": "leaf", "billing_basis": "unit", "image_per_unit": "0.04"}, "is_active": False,
    })
    assert leaf.status_code == 201, leaf.text
    assert image_gate(leaf.json())["reason_code"] == "pricing_unavailable"
    overlaid = await admin_client.patch(f"{path}/{leaf.json()['id']}", json={"media_pricing": {
        "image_variants": {"1024x1024:high": "0.08"},
    }})
    assert overlaid.status_code == 200, overlaid.text
    assert overlaid.json()["effective_media_pricing"]["image_variants"] == {"1024x1024:high": "0.08"}
    assert image_gate(overlaid.json())["available"] is True


async def test_admin_unit_image_readiness_rejects_variants_the_model_cannot_execute(
    provider_db, admin_client, monkeypatch,
):
    add_provider, _, _ = provider_db
    add_provider(provider_type="gemini")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    monkeypatch.setattr("lumen.services.assets.asset_pipeline_available", lambda: True)
    path = "/v1/admin/models"
    # Gemini 2.5 accepts quality "auto" only; a syntactically valid high-quality key is not executable.
    body = {
        "provider_id": 1, "model_name": "gemini-2.5-flash-image", "model_kind": "image",
        "media_pricing": {"billing_basis": "unit", "image_variants": {"1024x1024:high": "0.08"}},
    }
    for active in ({}, {"is_active": True}):
        rejected = await admin_client.post(path, json={**body, **active})
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"] == {
            "code": "image_pricing_not_ready", "reason": "unsupported_image_variants",
            "unsupported_variants": ["1024x1024:high"], "message": rejected.json()["detail"]["message"],
        }
    assert (await admin_client.get(path)).json() == []
    created = await admin_client.post(path, json={**body, "is_active": False})
    assert created.status_code == 201, created.text
    model_path = f"{path}/{created.json()['id']}"
    activate = await admin_client.patch(model_path, json={"is_active": True})
    assert activate.status_code == 409, activate.text
    assert activate.json()["detail"]["code"] == "image_pricing_not_ready"
    assert (await admin_client.get(path)).json()[0]["is_active"] is False
    readiness = created.json()["image_pricing_readiness"]
    assert readiness["ready"] is False and readiness["reason"] == "unsupported_image_variants"
    assert readiness["unsupported_variants"] == ["1024x1024:high"] and readiness["executable_variants"] == []
    assert "1024x1024:high" not in readiness["supported_variants"]
    assert "1024x1024:auto" in readiness["supported_variants"]
    gate = created.json()["effective_capabilities"]["feature_gates"]["image_output"]
    assert gate["available"] is False and gate["reason_code"] == "unsupported_image_variants"
    assert created.json()["effective_price_source"] == "partial"
    assert created.json()["price_origin"] is None

    fixed = await admin_client.patch(model_path, json={"media_pricing": {
        "billing_basis": "unit", "image_variants": {"1024x1024:high": "0.08", "1024x1024:auto": "0.039"},
    }})
    assert fixed.status_code == 200, fixed.text
    readiness = fixed.json()["image_pricing_readiness"]
    assert readiness["ready"] is True and readiness["reason"] is None
    assert readiness["executable_variants"] == ["1024x1024:auto"]
    assert readiness["unsupported_variants"] == ["1024x1024:high"]
    assert fixed.json()["effective_capabilities"]["feature_gates"]["image_output"]["available"] is True
    assert fixed.json()["effective_price_source"] == "manual" and fixed.json()["price_origin"] == "manual"
    activated = await admin_client.patch(model_path, json={"is_active": True})
    assert activated.status_code == 200, activated.text
    assert activated.json()["is_active"] is True
    # An active ready row cannot be edited into an unexecutable state; it is never auto-deactivated.
    broken = await admin_client.patch(model_path, json={"media_pricing": {
        "billing_basis": "unit", "image_variants": {"1024x1024:high": "0.08"},
    }})
    assert broken.status_code == 409, broken.text
    assert broken.json()["detail"]["reason"] == "unsupported_image_variants"
    listed = (await admin_client.get(path)).json()[0]
    assert listed["is_active"] is True and listed["image_pricing_readiness"]["ready"] is True


async def test_legacy_active_unready_image_stays_editable_but_cannot_be_reactivated(provider_db, admin_client, monkeypatch):
    add_provider, _, _ = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    async with repository._require_db()() as session:
        with session.sync.begin():
            session.sync.add(LlmModel(id=20, provider_id=1, model_name="gpt-image-2", model_kind="image",
                                      media_pricing={"image_per_unit": "0.04"}, is_active=True))
    path = "/v1/admin/models/20"
    renamed = await admin_client.patch(path, json={"display_name": "Legacy image"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["is_active"] is True and renamed.json()["image_pricing_readiness"]["ready"] is False
    assert (await admin_client.patch(path, json={"is_active": False})).status_code == 200
    reactivated = await admin_client.patch(path, json={"is_active": True})
    assert reactivated.status_code == 409, reactivated.text
    assert reactivated.json()["detail"]["reason"] == "pricing_unavailable"


@pytest.mark.parametrize("model_name", ["no-matching-catalog", "gpt-4o"])
async def test_admin_image_leaf_mode_starts_empty_without_matching_catalog(provider_db, admin_client, monkeypatch, model_name):
    add_provider, _, _ = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    path = "/v1/admin/models"
    prices = {"image_per_unit": "0.07"}
    created = await admin_client.post(path, json={
        "provider_id": 1, "model_name": model_name, "model_kind": "image",
        "media_pricing": {"override_mode": "leaf", **prices}, "is_active": False,
    })
    assert created.status_code == 201, created.text
    assert created.json()["effective_media_pricing"] == prices
    assert "media_pricing" not in (created.json()["catalog_entry"] or {})
    model_path = f"{path}/{created.json()['id']}"
    for invalid in (
        {"override_mode": "invalid"}, {"unknown": None}, {"token_rates": {"image": {"bad": None}}},
        {"image_variants": {"bad": None}}, {"token_rates": None},
    ):
        rejected = await admin_client.patch(model_path, json={"media_pricing": invalid})
        assert rejected.status_code == 400, rejected.text


async def test_svg_author_requires_a_registered_unrestricted_route_on_the_image_credential(
    provider_db, admin_client, monkeypatch,
):
    from lumen.api.conversations import get_chat_capabilities
    from lumen.services import assets

    add_provider, add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    add_provider(provider_type="openai", provider_id=2, api_provider="other")
    add_model("gpt-5", model_id=11)
    add_model("gpt-4.1-mini", model_id=12, provider_id=2)
    add_model("gpt-6-cyber", model_id=13)
    add_model("gpt-5-mini", model_id=14, is_active=False)
    add_model("gpt-4o", model_id=15)
    monkeypatch.setattr(assets, "asset_pipeline_available", lambda: True)
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    monkeypatch.setattr(routing, "_effective_capabilities", pricing._effective_capabilities)
    monkeypatch.setattr(routing, "_pricing_aware_capabilities", pricing._pricing_aware_capabilities)
    created = await repository.create_model(provider_id=1, model_name="gpt-image-2.6-flare", model_kind="image")
    async with routing._require_db()() as session:
        with session.sync.begin():
            credential = session.sync.get(LlmProviderCredential, 1)
            credential.allowed_model_ids = [created["id"], 11, 13, 14]
    route = await routing.resolve_model_by_id(created["id"], model_kind="image")
    for rejected in ("gpt-6-cyber", "gpt-4.1-mini", "gpt-4.1", "gpt-5-mini", "gpt-4o", "openai/gpt-5"):
        assert await routing.resolve_image_svg_authors(route, model_name=rejected) == []
    assert [row["api_model_name"] for row in await routing.resolve_image_svg_authors(route, model_name="gpt-5")] == [
        "gpt-5",
    ]
    principal = {"user_id": "u", "project_id": "p", "auth_type": "api_key", "roles": ["member", "ai_inference_user"]}
    restricted = await get_chat_capabilities(model_id=created["id"], model_kind="image",
                                            token_info={**principal, "scopes": ("models:read",)})
    assert "image_svg_author_models" not in restricted
    allowed = await get_chat_capabilities(model_id=created["id"], model_kind="image",
                                         token_info={**principal, "scopes": ("models:read", "native:runs:write")})
    assert [author["model"] for author in allowed["image_svg_author_models"]] == ["gpt-5"]

    from fastapi import HTTPException

    from lumen.services.providers.errors import ChatStorageUnavailable

    async def unavailable(*_args, **_kwargs):
        raise ChatStorageUnavailable("storage unavailable")

    monkeypatch.setattr(routing, "resolve_image_svg_authors", unavailable)
    with pytest.raises(HTTPException) as error:
        await get_chat_capabilities(model_id=created["id"], model_kind="image",
                                    token_info={**principal, "scopes": ("models:read", "native:runs:write")})
    assert error.value.status_code == 503


async def test_media_registration_rejects_unsupported_transport_before_persistence(provider_db):
    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="anthropic")
    with pytest.raises(ProviderValidationError):
        await repository.create_model(
            provider_id=1, model_name="unsupported-image", model_kind="image",
            media_pricing={"image_per_unit": "0.04"},
        )
    assert await routing.list_api_models(model_kind="image") == []


async def test_media_registration_rejects_subscription_credentials(provider_db):
    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="anthropic", auth_mode="anthropic_subscription")
    with pytest.raises(ProviderValidationError):
        await repository.create_model(
            provider_id=1, model_name="claude-voice", model_kind="tts",
            media_pricing={"audio_per_character": "0.00002"},
        )
    assert await routing.list_api_models(model_kind="tts") == []


async def test_image_price_change_fences_existing_route_snapshot(provider_db):
    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    created = await repository.create_model(
        provider_id=1, model_name="gpt-image-2", model_kind="image",
        media_pricing={"image_variants": {"1024x1024:high": "0.08"}},
    )
    before = await routing.resolve_api_model("gpt-image-2", model_kind="image")

    await repository.update_model(created["id"], {
        "media_pricing": {"image_variants": {"1024x1024:high": "0.12"}},
    })
    after = await routing.resolve_api_model("gpt-image-2", model_kind="image")

    assert after["media_pricing"]["image_variants"]["1024x1024:high"] == "0.12"
    assert after["config_version_hash"] != before["config_version_hash"]


async def test_image_registration_rejects_invalid_price_without_persisting(provider_db):
    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    with pytest.raises(ProviderValidationError):
        await repository.create_model(
            provider_id=1, model_name="gpt-image-2", model_kind="image",
            media_pricing={"image_variants": {"1024x1024:high": "-0.08"}},
        )
    assert await routing.list_api_models(model_kind="image") == []


async def test_admin_media_registration_and_native_catalog_are_kind_scoped(provider_db, admin_client, monkeypatch):
    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    monkeypatch.setattr(routing, "_effective_capabilities", pricing._effective_capabilities)
    monkeypatch.setattr(routing, "_pricing_aware_capabilities", pricing._pricing_aware_capabilities)

    created = await admin_client.post("/api/v1/chat/admin/models", json={
        "provider_id": 1,
        "model_name": "gpt-image-2",
        "model_kind": "image",
        "media_pricing": {"image_variants": {"1024x1024:high": "0.08"}},
    })
    assert created.status_code == 201
    assert created.json()["model_kind"] == "image"
    assert created.json()["media_pricing"]["image_variants"]["1024x1024:high"] == "0.08"
    assert created.json()["effective_capabilities"]["feature_gates"]["image_output"]["available"] is False

    text = await admin_client.get("/api/v1/chat/models")
    image = await admin_client.get("/api/v1/chat/models?model_kind=image")
    assert text.status_code == image.status_code == 200
    assert all(row["model_name"] != "gpt-image-2" for row in text.json())
    assert any(row["model_name"] == "gpt-image-2" for row in image.json())

    invalid = await admin_client.post("/api/v1/chat/admin/models", json={
        "provider_id": 1,
        "model_name": "invalid-image",
        "model_kind": "image",
        "media_pricing": {"image_variants": {"1024x1024:high": "NaN"}},
    })
    assert invalid.status_code in {400, 422}
    assert all(row["model_name"] != "invalid-image" for row in (await admin_client.get("/api/v1/chat/admin/models")).json())


async def test_media_provider_cannot_switch_to_custom_base_or_subscription(provider_db):
    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    await repository.create_model(
        provider_id=1, model_name="gpt-image-2", model_kind="image",
        media_pricing={"image_variants": {"1024x1024:high": "0.04"}},
    )
    original = await routing.resolve_api_model("gpt-image-2", model_kind="image")

    for patch in ({"api_base": "https://proxy.example/v1"}, {"auth_mode": "chatgpt_device"}):
        with pytest.raises(ProviderValidationError):
            await repository.update_provider(1, patch)
    unchanged = await routing.resolve_api_model("gpt-image-2", model_kind="image")
    assert unchanged["config_version_hash"] == original["config_version_hash"]


async def test_media_token_prices_survive_admin_roundtrip_and_frozen_settlement(provider_db, admin_client, monkeypatch):
    from lumen.services import credit
    from lumen.services.usage_breakdown import UsageBreakdown

    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    monkeypatch.setattr(routing, "_resolved_base_prices", pricing._resolved_base_prices)
    monkeypatch.setattr(routing, "_effective_capabilities", pricing._effective_capabilities)
    monkeypatch.setattr(routing, "_pricing_aware_capabilities", pricing._pricing_aware_capabilities)
    token_rates = {"image": {"input_per_million": "8", "cache_read_per_million": "2", "output_per_million": "32"}}
    # Reference image pricing: text input and cached input, no text output rate.
    created = await admin_client.post("/api/v1/chat/admin/models", json={
        "provider_id": 1, "model_name": "gpt-image-2", "model_kind": "image",
        "input_price_per_million": "5", "cache_read_price_per_million": "1.25",
        "media_pricing": {"billing_basis": "tokens", "reservation_usd": "1", "token_rates": token_rates},
    })
    assert created.status_code == 201, created.text
    listed = next(row for row in (await admin_client.get("/api/v1/chat/admin/models")).json()
                  if row["model_name"] == "gpt-image-2")
    assert listed["media_pricing"]["token_rates"] == token_rates
    assert Decimal(listed["input_price_per_million"]) == 5
    assert listed["output_price_per_million"] is None
    assert Decimal(listed["cache_read_price_per_million"]) == Decimal("1.25")
    # Media never inherits text cache writes from its text input basis.
    assert Decimal(listed["effective_cache_read_price_per_million"]) == Decimal("1.25")
    assert listed["effective_cache_write_price_per_million"] is None
    assert listed["effective_cache_write_1h_price_per_million"] is None
    assert listed["effective_cache_price_sources"] == {
        "cache_read": "manual", "cache_creation_5m": None, "cache_creation_1h": None,
    }

    usage = UsageBreakdown.from_openai_media({
        "input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500,
        "input_tokens_details": {"text_tokens": 200, "image_tokens": 800, "cached_tokens": 300,
                                 "cached_tokens_details": {"text_tokens": 100, "image_tokens": 200}},
        "output_tokens_details": {"text_tokens": 0, "image_tokens": 500},
    })
    required = ("image_input", "image_output")

    def settle(snapshot):
        return credit.usage_cost_from_pricing_snapshot(
            snapshot, prompt_tokens=1000, completion_tokens=500, breakdown=usage, required_modalities=required
        )

    admitted = pricing.frozen_token_pricing(await routing.resolve_api_model("gpt-image-2", model_kind="image"))
    # text 100*5 + text cache 100*1.25 + image 600*8 + image cache 200*2 + image output 500*32 per million
    assert settle(admitted).raw_cost == Decimal("0.021825")

    # Changed-only PATCH without model_kind: media text input may change while output stays unpriced.
    patched = await admin_client.patch(f"/api/v1/chat/admin/models/{created.json()['id']}", json={
        "input_price_per_million": "6", "output_price_per_million": None,
        "media_pricing": {"billing_basis": "tokens", "reservation_usd": "1",
                          "token_rates": {"image": {**token_rates["image"], "output_per_million": "40"}}},
    })
    assert patched.status_code == 200, patched.text
    current = pricing.frozen_token_pricing(await routing.resolve_api_model("gpt-image-2", model_kind="image"))
    # text input now 100*6 and image output 500*40 per million
    assert settle(current).raw_cost == Decimal("0.025925")
    # The admission snapshot keeps settling at its frozen rates after the edit.
    assert settle(admitted).raw_cost == Decimal("0.021825")


def test_admin_projection_exposes_effective_cache_without_overwriting_manual_fields(monkeypatch):
    monkeypatch.setattr(pricing, "_effective_capabilities", lambda *_args, **_kwargs: ({}, "test"))
    monkeypatch.setattr(pricing, "_pricing_aware_capabilities", lambda _row, caps, **_kw: caps)
    monkeypatch.setattr(pricing, "bundled_cache_rates", lambda *_args: {
        "cache_write_1h_price_per_token": Decimal("0.000003"),
    })
    model = LlmModel(
        id=1, provider_id=2, model_name="claude", is_active=True,
        input_price=Decimal("0.000002"), output_price=Decimal("0.000004"),
        price_source="manual", cache_read_price=Decimal("0"),
    )
    projection = pricing._model_public(model, provider_type="anthropic", api_provider="anthropic")

    assert projection["cache_read_price_per_million"] == 0
    assert projection["cache_write_price_per_million"] is None
    assert projection["cache_write_1h_price_per_million"] is None
    assert projection["effective_cache_read_price_per_million"] == 0
    assert projection["effective_cache_write_price_per_million"] == 2
    assert projection["effective_cache_write_1h_price_per_million"] == 3
    assert projection["effective_cache_price_sources"] == {
        "cache_read": "manual", "cache_creation_5m": "fallback_input:manual", "cache_creation_1h": "native_catalog",
    }


async def test_compatible_transports_resolve_independent_selectors_and_not_catalog_rank(provider_db):
    add_provider, add_model, _ = provider_db
    add_provider(provider_id=1, provider_type="openai", api_provider="openai", sort_order=90)
    add_provider(provider_id=2, provider_type="openai", api_provider="nvidia", sort_order=0)
    add_model("shared-public-id", model_id=11, provider_id=1)
    add_model("shared-public-id", model_id=12, provider_id=2)

    for selector, expected in (("openai", 1), ("nvidia", 2)):
        route = await routing.resolve_api_model("shared-public-id", provider=selector)
        assert route["provider_id"] == expected
        assert route["api_provider"] == selector
        assert route["provider_type"] == "openai"
        assert route["api_key"] is None
        assert route["provider_auth"]["credential_id"] == expected
    assert [row["provider_id"] for row in await routing.list_api_models()] == [2, 1]
    with pytest.raises(routing.AmbiguousModelRouteError):
        await routing.resolve_api_model("shared-public-id")
    with pytest.raises(routing.AmbiguousModelRouteError):
        await routing.resolve_model("shared-public-id")

    await repository.update_provider(1, {"sort_order": 0})
    await repository.update_provider(2, {"sort_order": 90})
    assert [row["provider_id"] for row in await routing.list_api_models()] == [1, 2]
    assert (await routing.resolve_api_model("shared-public-id", provider="nvidia"))["model_id"] == 12
    with pytest.raises(routing.AmbiguousModelRouteError):
        await routing.resolve_api_model("shared-public-id")


async def test_duplicate_selector_is_ambiguous_even_when_one_connection_ranks_first(provider_db):
    add_provider, add_model, _ = provider_db
    for provider_id, rank in ((1, 0), (2, 100)):
        add_provider(provider_id=provider_id, provider_type="openai", api_provider="nvidia", sort_order=rank)
        add_model("same-id", model_id=provider_id + 10, provider_id=provider_id)
    with pytest.raises(routing.AmbiguousModelRouteError):
        await routing.resolve_api_model("same-id", provider="nvidia")
    assert (await routing.resolve_api_model("same-id", provider="nvidia", provider_id=2))["model_id"] == 12


async def test_admin_rename_and_order_persist_without_changing_transport_or_model_identity(
    provider_db, admin_client, monkeypatch,
):
    add_provider, add_model, _ = provider_db
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    add_provider(provider_id=1, provider_type="openai", sort_order=8)
    add_provider(provider_id=2, provider_type="openai", api_provider="nvidia", sort_order=2)
    add_model("opaque-shared-id", model_id=11, provider_id=1, sort_order=2)
    add_model("opaque-shared-id", model_id=12, provider_id=2, sort_order=2)
    add_model("another-id", model_id=13, provider_id=2, sort_order=2)
    initial = await routing.resolve_model_by_id(12)

    changed = await admin_client.patch("/api/v1/chat/admin/providers/2", json={
        "name": "NVIDIA", "api_provider": " NIM ", "sort_order": 0,
    })
    assert changed.status_code == 200, changed.text
    assert changed.json()["name"] == "NVIDIA"
    assert changed.json()["api_provider"] == "nim"
    assert changed.json()["provider_type"] == "openai"
    assert changed.json()["api_base"] is None
    reordered = await admin_client.patch("/api/v1/chat/admin/models/13", json={"sort_order": 0})
    assert reordered.status_code == 200, reordered.text
    assert reordered.json()["id"] == 13
    assert reordered.json()["api_provider"] == "nim"
    assert reordered.json()["sort_order"] == 0

    fresh = await routing.resolve_api_model("opaque-shared-id", provider="nim")
    assert fresh["model_id"] == initial["model_id"] == 12
    assert fresh["model_name"] == initial["model_name"] == "opaque-shared-id"
    assert fresh["provider_type"] == initial["provider_type"] == "openai"
    assert fresh["api_key"] == initial["api_key"]
    assert await routing.resolve_api_model("opaque-shared-id", provider="nvidia") is None
    public = await admin_client.get("/api/v1/chat/models")
    assert public.status_code == 200, public.text
    assert [row["id"] for row in public.json()] == [13, 12, 11]
    assert public.json()[0]["provider"] == "NVIDIA"
    assert public.json()[0]["provider_id"] == 2
    assert public.json()[0]["provider_type"] == "openai"
    assert public.json()[0]["provider_sort_order"] == 0
    assert public.json()[0]["sort_order"] == 0


async def test_catalog_ranks_and_selector_do_not_invalidate_frozen_execution(provider_db):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai")
    add_model("stable-execution")
    original = await routing.resolve_model_by_id(10)
    await repository.update_provider(1, {"api_provider": "nvidia", "sort_order": 2147483647})
    await repository.update_model(10, {"sort_order": 2147483647})
    restored = await routing.resolve_model_snapshot(original)
    assert restored["config_version_hash"] == original["config_version_hash"]
    assert restored["api_provider"] == "nvidia"
    assert restored["provider_type"] == "openai"


@pytest.mark.parametrize("value", [None, -1, 1.5, 1.0, "1", True, 2147483648])
async def test_repository_rejects_invalid_rank_without_changing_persisted_order(provider_db, value):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai", sort_order=3)
    add_model("stable", sort_order=4)
    with pytest.raises(ProviderValidationError):
        await repository.update_provider(1, {"sort_order": value})
    with pytest.raises(ProviderValidationError):
        await repository.update_model(10, {"sort_order": value})
    listed = await routing.list_api_models()
    assert listed[0]["provider_sort_order"] == 3
    assert listed[0]["sort_order"] == 4


async def test_omitted_provider_selector_defaults_to_transport_for_existing_create_calls(provider_db):
    provider = await repository.create_provider(name="Legacy caller", provider_type="gemini")
    assert provider["api_provider"] == "gemini"
    assert provider["provider_type"] == "gemini"
    assert provider["sort_order"] == 0


async def test_catalog_ties_use_provider_id_before_model_rank_and_model_id(provider_db, monkeypatch):
    add_provider, add_model, _ = provider_db
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    add_provider(provider_id=1, provider_type="openai")
    add_provider(provider_id=2, provider_type="openai", api_provider="nvidia")
    add_model("first-model", model_id=30, provider_id=1, sort_order=0)
    add_model("second-model", model_id=20, provider_id=1, sort_order=10)
    add_model("third-model", model_id=10, provider_id=2, sort_order=0)
    add_model("fourth-model", model_id=11, provider_id=2, sort_order=0)
    assert [row["id"] for row in await repository.list_models()] == [30, 20, 10, 11]
    assert [row["api_model_name"] for row in await routing.list_api_models()] == [
        "first-model", "second-model", "third-model", "fourth-model",
    ]


@pytest.mark.parametrize("value", [None, "", "   ", "1nvidia", "nvidia/v1", "a" * 41])
async def test_repository_refuses_invalid_selector_without_mutation(provider_db, value):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai", api_provider="nvidia")
    add_model("stable")
    with pytest.raises(ProviderValidationError):
        await repository.update_provider(1, {"api_provider": value})
    with pytest.raises(ProviderValidationError):
        await repository.create_provider(name="Invalid selector", api_provider=value)
    assert (await routing.resolve_api_model("stable", provider="nvidia"))["provider_id"] == 1
    assert [p["id"] for p in await repository.list_providers()] == [1]


async def test_catalog_identity_and_rank_edits_keep_active_run_mutation_fence(provider_db):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai")
    add_model("active-model")
    async with routing._require_db()() as session, session.begin():
        await session.execute(text("INSERT INTO chat_runs VALUES ('active-run', 'queued')"))
        await session.execute(text("INSERT INTO chat_run_providers VALUES ('active-run', 1, 10)"))
    for patch in ({"api_provider": "nvidia"}, {"name": "Renamed"}, {"sort_order": 1}):
        with pytest.raises(routing.ActiveRunConfigurationConflict):
            await repository.update_provider(1, patch)
    with pytest.raises(routing.ActiveRunConfigurationConflict):
        await repository.update_model(10, {"sort_order": 1})
    assert (await routing.resolve_api_model("active-model", provider="openai"))["model_id"] == 10


async def test_ambiguous_native_admission_and_completion_fail_with_conflict(provider_db):
    from fastapi import HTTPException

    from lumen.services import chat_admission, completion_api

    add_provider, add_model, _ = provider_db
    for provider_id in (1, 2):
        add_provider(provider_id=provider_id, provider_type="openai")
        add_model("ambiguous-native-model", provider_id=provider_id, model_id=10 + provider_id)
    with pytest.raises(HTTPException) as native:
        await chat_admission._resolve_model("ambiguous-native-model")
    assert native.value.status_code == 409
    assert native.value.detail == "model_route_ambiguous"
    with pytest.raises(completion_api.CompletionError) as compat:
        await completion_api.resolve("ambiguous-native-model")
    assert compat.value.status_code == 409
    assert compat.value.message == "model_route_ambiguous"


@pytest.mark.parametrize("kind", ["image", "tts", "stt", "realtime"])
async def test_media_selector_exact_row_keeps_legacy_decimal_and_checks_assertions(provider_db, kind):
    add_provider, add_model, _ = provider_db
    for provider_id in (1, 2):
        add_provider(provider_id=provider_id, provider_type="openai", api_provider=f"endpoint-{provider_id}")
        add_model("duplicate-model", provider_id=provider_id, model_id=provider_id + 10, model_kind=kind)
    add_model("wrong-kind", model_id=13)
    with pytest.raises(routing.AmbiguousModelRouteError):
        await routing.resolve_media_model("duplicate-model", model_kind=kind)
    for legacy in (None, "duplicate-model", "12", "lumen/2/12"):
        selected = await routing.resolve_media_model(
            legacy, model_row_id=12, provider_id="endpoint-2", model_kind=kind,
        )
        assert (selected["model_id"], selected["provider_id"]) == (12, 2)
    for legacy, provider in (("wrong", 2), ("11", 2), ("lumen/1/11", 2), (None, 1), (None, "endpoint-1")):
        with pytest.raises(ProviderValidationError, match="model_selection_mismatch"):
            await routing.resolve_media_model(legacy, model_row_id=12, provider_id=provider, model_kind=kind)
    for legacy, provider in (("12", None), ("duplicate-model", 2)):
        selected = await routing.resolve_media_model(legacy, provider_id=provider, model_kind=kind)
        assert (selected["model_id"], selected["provider_id"]) == (12, 2)
    assert await routing.resolve_media_model(None, model_row_id=13, model_kind=kind) is None


@pytest.mark.parametrize("provider_type,stored_name,selector", [
    ("openai", "shared-model", "perplexity/shared-model"),
    ("perplexity", "perplexity/perplexity/search", "search"),
    ("gemini", "gemini/shared-model", "shared-model"),
])
async def test_legacy_selector_and_exact_row_accept_same_alias(provider_db, provider_type, stored_name, selector):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type=provider_type)
    add_model(stored_name, model_id=12)
    route = await routing.resolve_api_model(selector)
    assert route["model_id"] == 12
    assert routing.matches_api_model_selector(route, selector)


async def test_root_agent_model_requires_exact_or_unambiguous_selection(provider_db):
    from fastapi import HTTPException

    from lumen.services.chat_admission import _resolve_run_model

    add_provider, add_model, _ = provider_db
    for provider_id in (1, 2):
        add_provider(provider_id=provider_id, provider_type="openai")
        add_model("duplicate-model", provider_id=provider_id, model_id=provider_id + 10)
    add_model("unique-model", model_id=13)
    pinned = {"model_name": "duplicate-model", "model_row_id": 12}
    for name, row_id in ((None, None), ("duplicate-model", None), (None, 12)):
        route = await _resolve_run_model(name, row_id, pinned)
        assert (route["model_id"], route["provider_id"]) == (12, 2)
    for name, row_id in (("unique-model", None), (None, 11)):
        with pytest.raises(HTTPException) as conflict:
            await _resolve_run_model(name, row_id, pinned)
        assert conflict.value.status_code == 422
    with pytest.raises(HTTPException) as ambiguous:
        await _resolve_run_model(None, None, {"model_name": "duplicate-model"})
    assert (ambiguous.value.status_code, ambiguous.value.detail) == (409, "model_route_ambiguous")
    assert (await _resolve_run_model(None, None, {"model_name": "unique-model"}))["model_id"] == 13
    for legacy_default in ("duplicate-model", "unavailable"):
        agent = {"model_name": legacy_default}
        assert (await _resolve_run_model("unique-model", None, agent))["model_id"] == 13
        assert (await _resolve_run_model(None, 12, agent))["provider_id"] == 2


@pytest.mark.parametrize("kind,provider_type,name", [
    ("text", "openai", "gpt-6-luna"), ("decision", "gemini", "gemini/gemini-decision-1"),
])
async def test_decisions_select_exact_catalog_model_kind_and_keep_name_routing(provider_db, kind, provider_type, name):
    from lumen.services import decisions

    add_provider, add_model, _ = provider_db
    for provider_id in (1, 2):
        add_provider(provider_id=provider_id, provider_type=provider_type)
        add_model(name, provider_id=provider_id, model_id=provider_id + 10, model_kind=kind)
    add_model("wrong-kind", model_id=13, model_kind="image")
    with pytest.raises(decisions.DecisionError) as ambiguous:
        await decisions.resolve(name)
    assert ambiguous.value.status_code == 409
    selected = await decisions.resolve(name, model_row_id=12, provider_type=provider_type)
    assert (selected["model_id"], selected["provider_id"]) == (12, 2)
    with pytest.raises(decisions.DecisionError) as mismatch:
        await decisions.resolve("wrong", model_row_id=12)
    assert mismatch.value.status_code == 422
    with pytest.raises(decisions.DecisionError) as wrong_kind:
        await decisions.resolve(None, model_row_id=13)
    assert wrong_kind.value.status_code == 404


async def test_renamed_api_selector_is_independent_of_existing_gemini_model_prefix(provider_db):
    from lumen.services import completion_api

    add_provider, add_model, _ = provider_db
    add_provider(provider_type="gemini", api_provider="google")
    add_model("gemini/opaque-id")
    selected = completion_api.select_api_provider(None, "google")
    route = await completion_api.resolve_api("gemini/opaque-id", provider=selected)
    assert route["model_id"] == 10 and route["provider_id"] == 1
    assert route["provider_type"] == "gemini" and route["api_provider"] == "google"
    assert route["api_model_name"] == "opaque-id"
    assert await routing.resolve_api_model("google/opaque-id", provider="google") is None
    with pytest.raises(completion_api.CompletionError) as conflict:
        completion_api.select_api_provider("gemini", "google")
    assert conflict.value.status_code == 400
    assert conflict.value.message == "provider_header_conflict"


async def _persisted_provider_catalog():
    async with repository._require_db()() as session:
        providers = (await session.execute(select(LlmProvider.__table__).order_by(LlmProvider.id))).mappings().all()
        models = (await session.execute(select(LlmModel.__table__).order_by(LlmModel.id))).mappings().all()
        return [dict(row) for row in providers], [dict(row) for row in models]


@pytest.mark.parametrize("kind", ["text", "image"])
async def test_admin_reorder_canonicalizes_duplicate_ranks_and_preserves_frozen_config(
    provider_db, admin_client, monkeypatch, kind,
):
    add_provider, add_model, _ = provider_db
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    # Exercise the actual legacy updated_at-based manual/media price version, not the fixture's fixed version.
    monkeypatch.setattr(routing, "_resolved_base_prices", pricing._resolved_base_prices)
    add_provider(provider_id=1, provider_type="openai", api_provider="nim", sort_order=8)
    add_provider(provider_id=2, provider_type="openai", sort_order=2)
    add_model("rank-first", model_id=11, sort_order=0)
    add_model("rank-second", model_id=12, sort_order=0)
    add_model("rank-inactive", model_id=13, sort_order=9, is_active=False)
    add_model("other-provider", model_id=21, provider_id=2, sort_order=17)
    clock = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)
    media = {
        "billing_basis": "tokens", "reservation_usd": "1",
        "token_rates": {"image": {"input_per_million": "8", "output_per_million": "30"}},
    }
    async with repository._require_db()() as session, session.begin():
        provider = await session.get(LlmProvider, 1)
        provider.api_base = "https://example.invalid/v1"
        provider.accounts[0].credentials[0].encrypted_api_key = "synthetic-encrypted-key"
        provider.encrypted_billing_admin_key = "synthetic-encrypted-billing-key"
        provider.margin_multiplier = Decimal("1.25")
        provider.models_dev_provider_id = "openai"
        provider.created_at = provider.updated_at = clock
        for model_id in (11, 12, 13):
            row = await session.get(LlmModel, model_id)
            row.display_name = f"Card {model_id}"
            row.input_price = Decimal("0.000005")
            row.output_price = Decimal("0.000010")
            row.cache_read_price = Decimal("0")
            row.cache_write_price = Decimal("0.000006")
            row.cache_write_1h_price = Decimal("0.000007")
            row.capabilities = {"vision": True}
            row.capability_source = "override"
            row.created_at = row.updated_at = clock
        first = await session.get(LlmModel, 11)
        first.is_title_model = True
        first.is_memory_model = True
        # Preserve legacy text-kind media JSON as well as a correctly typed media route.
        first.media_pricing = media
        second = await session.get(LlmModel, 12)
        second.model_kind = kind
        second.media_pricing = media if kind == "image" else None
        inactive = await session.get(LlmModel, 13)
        inactive.price_source = "models.dev"
        inactive.models_dev_model_id = "catalog-id"
        inactive.price_metadata = {"fetched_at": "2020-01-02", "source_url": "https://example.invalid/prices"}

    before_providers, before_models = await _persisted_provider_catalog()
    frozen = [await routing.resolve_model_by_id(11), await routing.resolve_model_by_id(12, model_kind=kind)]
    assert all(route is not None and bool(route["price_version"]) for route in frozen)
    initial = await admin_client.get("/v1/admin/models")
    assert initial.status_code == 200, initial.text
    assert [row["id"] for row in initial.json() if row["provider_id"] == 1] == [11, 12, 13]

    response = await admin_client.post("/v1/admin/models/reorder", json={
        "provider_id": 1, "expected_model_ids": [11, 12, 13], "model_ids": [12, 11, 13],
    })
    assert response.status_code == 204, response.text
    assert response.content == b""
    assert response.headers["cache-control"] == "no-store"
    after_providers, after_models = await _persisted_provider_catalog()
    assert after_providers == before_providers
    ranks = {11: 1, 12: 0, 13: 2, 21: 17}
    assert after_models == [{**row, "sort_order": ranks[row["id"]]} for row in before_models]
    saved = await admin_client.get("/v1/admin/models")
    assert saved.status_code == 200, saved.text
    assert [row["id"] for row in saved.json()] == [21, 12, 11, 13]
    assert [row["sort_order"] for row in saved.json()] == [17, 0, 1, 2]
    public = await admin_client.get(f"/v1/chat/models?model_kind={kind}")
    assert public.status_code == 200, public.text
    assert [row["id"] for row in public.json()] == ([21, 12, 11] if kind == "text" else [12])
    for route in frozen:
        restored = await routing.resolve_model_snapshot({
            "provider_id": route["provider_id"], "model_id": route["model_id"],
            "config_version_hash": route["config_version_hash"],
            "model_kind": route["model_kind"],
            "provider_auth": route["provider_auth"],
        })
        assert restored is not None
        assert restored["config_version_hash"] == route["config_version_hash"]
        assert restored["price_version"] == route["price_version"]

    # A second administrator cannot overwrite the saved permutation using the old expected order.
    stale = await admin_client.post("/v1/admin/models/reorder", json={
        "provider_id": 1, "expected_model_ids": [11, 12, 13], "model_ids": [13, 12, 11],
    })
    assert stale.status_code == 409, stale.text
    assert await _persisted_provider_catalog() == (after_providers, after_models)
    unchanged = await admin_client.post("/v1/admin/models/reorder", json={
        "provider_id": 1, "expected_model_ids": [12, 11, 13], "model_ids": [12, 11, 13],
    })
    assert unchanged.status_code == 204, unchanged.text
    assert await _persisted_provider_catalog() == (after_providers, after_models)


@pytest.mark.parametrize("expected,desired", [
    ([12, 11, 13], [13, 12, 11]),  # Stale order with correct membership.
    ([11, 12], [12, 11]),  # Omitted provider member in both lists.
    ([11, 12, 13], [12, 11]),  # Omitted destination member.
    ([11, 12, 13], [12, 11, 999]),  # Missing model.
    ([11, 12, 999], [12, 11, 999]),  # Missing expected member.
    ([11, 12, 13], [12, 11, 21]),  # Model belonging to another provider.
    ([11, 12, 21], [12, 11, 21]),  # Cross-provider expected membership.
    ([11, 12, 13], [12, 11, 13, 21]),  # Extra member.
])
async def test_admin_reorder_conflicts_preserve_every_persisted_rank(
    provider_db, admin_client, expected, desired,
):
    add_provider, add_model, _ = provider_db
    add_provider(provider_id=1, provider_type="openai")
    add_provider(provider_id=2, provider_type="openai")
    for model_id, provider_id, rank in ((11, 1, 7), (12, 1, 7), (13, 1, 99), (21, 2, 3)):
        add_model(f"card-{model_id}", model_id=model_id, provider_id=provider_id, sort_order=rank)
    before = await _persisted_provider_catalog()
    response = await admin_client.post("/v1/admin/models/reorder", json={
        "provider_id": 1, "expected_model_ids": expected, "model_ids": desired,
    })
    assert response.status_code == 409, response.text
    assert "모델 순서 또는 목록" in response.json()["detail"]
    assert response.headers["cache-control"] == "no-store"
    assert await _persisted_provider_catalog() == before


@pytest.mark.parametrize("field", ["provider_id", "expected_model_ids", "model_ids"])
@pytest.mark.parametrize("value", [True, "11", 11.0, 11.5, 0, -1, None, 9223372036854775808])
async def test_admin_reorder_rejects_non_strict_positive_ids(provider_db, admin_client, field, value):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai")
    add_model("card", model_id=11, sort_order=9)
    before = await _persisted_provider_catalog()
    payload = {"provider_id": 1, "expected_model_ids": [11], "model_ids": [11]}
    payload[field] = value if field == "provider_id" else [value]
    response = await admin_client.post("/v1/admin/models/reorder", json=payload)
    assert response.status_code == 422, response.text
    assert await _persisted_provider_catalog() == before


@pytest.mark.parametrize("field", ["expected_model_ids", "model_ids"])
@pytest.mark.parametrize("value", [[11, 11], [], list(range(1, 502)), None, "11"])
async def test_admin_reorder_requires_unique_bounded_lists(provider_db, admin_client, field, value):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai")
    add_model("card", model_id=11, sort_order=9)
    before = await _persisted_provider_catalog()
    payload = {"provider_id": 1, "expected_model_ids": [11], "model_ids": [11], field: value}
    response = await admin_client.post("/v1/admin/models/reorder", json=payload)
    assert response.status_code == 422, response.text
    assert await _persisted_provider_catalog() == before


@pytest.mark.parametrize("missing", ["provider_id", "expected_model_ids", "model_ids"])
async def test_admin_reorder_requires_complete_request(provider_db, admin_client, missing):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai")
    add_model("card", model_id=11, sort_order=9)
    before = await _persisted_provider_catalog()
    payload = {"provider_id": 1, "expected_model_ids": [11], "model_ids": [11]}
    del payload[missing]
    response = await admin_client.post("/v1/admin/models/reorder", json=payload)
    assert response.status_code == 422, response.text
    assert await _persisted_provider_catalog() == before


async def test_admin_reorder_missing_provider_is_404_without_mutation(provider_db, admin_client):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai")
    add_model("card", model_id=11, sort_order=9)
    before = await _persisted_provider_catalog()
    response = await admin_client.post("/v1/admin/models/reorder", json={
        "provider_id": 999, "expected_model_ids": [11], "model_ids": [11],
    })
    assert response.status_code == 404, response.text
    assert response.headers["cache-control"] == "no-store"
    assert await _persisted_provider_catalog() == before


@pytest.mark.parametrize("run_model_id", [11, None])
async def test_admin_reorder_succeeds_while_provider_run_is_active(provider_db, admin_client, run_model_id):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai")
    add_model("first", model_id=11, sort_order=7)
    add_model("second", model_id=12, sort_order=7)
    add_model("inactive", model_id=13, sort_order=99, is_active=False)
    async with repository._require_db()() as session, session.begin():
        await session.execute(text("INSERT INTO chat_runs VALUES ('active-reorder', 'queued')"))
        session.sync.execute(
            text("INSERT INTO chat_run_providers VALUES ('active-reorder', 1, :model_id)"),
            {"model_id": run_model_id},
        )
    response = await admin_client.post("/v1/admin/models/reorder", json={
        "provider_id": 1, "expected_model_ids": [11, 12, 13], "model_ids": [12, 13, 11],
    })
    assert response.status_code == 204, response.text
    assert response.headers["cache-control"] == "no-store"
    _providers, models = await _persisted_provider_catalog()
    assert {row["id"]: row["sort_order"] for row in models} == {12: 0, 13: 1, 11: 2}


@pytest.mark.parametrize("kind", ["image", "tts", "stt", "realtime"])
async def test_kind_correction_preserves_identity_and_moves_only_to_target_catalog(
    provider_db, admin_client, monkeypatch, kind
):
    add_provider, _add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    token_rates = {"token_rates": {"image": {"input_per_million": "8", "output_per_million": "30"}}}
    created = await admin_client.post("/v1/admin/models", json={
        "provider_id": 1, "model_name": "misclassified-opaque-model", "model_kind": "text",
        "input_price_per_million": "5", "output_price_per_million": "30",
        "cache_write_price_per_million": "6", "cache_write_1h_price_per_million": "8",
        "media_pricing": token_rates,
    })
    assert created.status_code == 201, created.text
    model_id = created.json()["id"]
    corrected = await admin_client.patch(f"/v1/admin/models/{model_id}", json={
        "model_kind": kind, "is_active": False, "media_pricing": token_rates,
        "cache_write_price_per_million": None, "cache_write_1h_price_per_million": None,
    })
    assert corrected.status_code == 200, corrected.text
    saved = corrected.json()
    assert (saved["id"], saved["model_kind"], saved["is_active"]) == (model_id, kind, False)
    assert Decimal(saved["input_price_per_million"]) == Decimal("5")
    assert Decimal(saved["output_price_per_million"]) == Decimal("30")
    assert saved["media_pricing"] == token_rates
    assert saved["cache_write_price_per_million"] is None
    assert saved["cache_write_1h_price_per_million"] is None
    assert await routing.list_api_models(model_kind="text") == []
    assert await routing.list_api_models(model_kind=kind) == []
    activated = await admin_client.patch(f"/v1/admin/models/{model_id}", json={"is_active": True})
    if kind == "image":
        # An unsupported image model has no executable choice, so activation is refused.
        assert activated.status_code == 409, activated.text
        assert activated.json()["detail"]["reason"] == "route_unavailable"
        return
    assert activated.status_code == 200, activated.text
    assert await routing.list_api_models(model_kind="text") == []
    assert [row["api_model_name"] for row in await routing.list_api_models(model_kind=kind)] == [saved["api_model_name"]]
    reloaded = await admin_client.get("/v1/admin/models")
    assert [(row["id"], row["model_kind"]) for row in reloaded.json()] == [(model_id, kind)]


@pytest.mark.parametrize("designation", ["is_title_model", "is_memory_model"])
async def test_kind_correction_cannot_move_designated_text_model_to_media(
    provider_db, admin_client, monkeypatch, designation
):
    add_provider, add_model, _model_name = provider_db
    add_provider(provider_type="openai")
    add_model("designated-model", model_id=11)
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    async with repository._require_db()() as session, session.begin():
        row = await session.get(LlmModel, 11)
        setattr(row, designation, True)
    response = await admin_client.patch("/v1/admin/models/11", json={"model_kind": "image", "is_active": False})
    assert response.status_code == 400, response.text
    reloaded = await admin_client.get("/v1/admin/models")
    assert [(row["id"], row["model_kind"], row[designation], row["is_active"]) for row in reloaded.json()] == [(11, "text", True, True)]


@pytest.mark.parametrize("provider_type", sorted(search_transport._ENDPOINTS))
async def test_managed_search_provider_create_update_and_admission(
    provider_db, admin_client, monkeypatch, provider_type,
):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type="openai")
    add_model("search-executor")
    monkeypatch.setenv("MANAGED_SEARCH_TEST_KEY", "fixture-search-key")
    api_base = "https://search.invalid" if provider_type == "searxng" else None
    created = await admin_client.post("/v1/admin/providers", json={
        "name": "managed-search",
        "provider_type": provider_type,
        "api_base": api_base,
        "api_key_env": "MANAGED_SEARCH_TEST_KEY",
    })
    assert created.status_code == 201, created.text
    provider_id = created.json()["id"]
    updated = await admin_client.patch(f"/v1/admin/providers/{provider_id}", json={
        "name": "renamed-search",
        "provider_type": provider_type,
        "api_base": api_base,
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["provider_type"] == provider_type

    route = await routing.get_active_provider_route(provider_id)
    assert route["provider_type"] == provider_type
    assert route["provider_backend"] == "lumen-search-http"
    assert route["provider_auth"]["required_capabilities"] == ["search"]
    assert route["api_key"] is None
    executor = await routing.resolve_model("search-executor")
    async with repository._require_db()() as session:
        await routing.lock_provider_config(session, route)
        await routing.lock_execution_routes(session, executor=executor, search=route)
        if provider_type != "perplexity":
            provider = await session.get(LlmProvider, provider_id)
            model = LlmModel(id=999, provider_id=provider_id, model_name="not-an-inference-model")
            with pytest.raises(ProviderValidationError, match="unsupported_provider_type"):
                routing._resolved_model(model, provider)


@pytest.mark.parametrize("provider_type", [
    "groq", "deepseek", "mistral", "together_ai", "openrouter", "xai", "ollama",
    "azure", "bedrock", "vertex", "cohere", "gemini", "perplexity",
])
async def test_leftover_provider_allows_maintenance_but_not_inference_or_reactivation(
    provider_db, admin_client, provider_type,
):
    add_provider, add_model, _ = provider_db
    add_provider(provider_type=provider_type)
    add_model("leftover-model")
    async with repository._require_db()() as session, session.begin():
        provider = await session.get(LlmProvider, 1)
        if provider_type in {"gemini", "perplexity"}:
            provider.api_base = "https://retired-proxy.invalid"
        model = await session.get(LlmModel, 10)
        model.input_price = model.output_price = None
        with pytest.raises(ProviderValidationError, match="unsupported_provider_type"):
            routing._resolved_model(model, provider)
        if provider_type != "perplexity":
            with pytest.raises(ProviderValidationError, match="unsupported_provider_type"):
                routing._resolved_provider(provider, required_capabilities=("search",))

    for patch in (
        {"name": "retired-provider"},
        {"api_key_env": "RETIRED_PROVIDER_TEST_KEY"},
        {"is_active": False},
    ):
        response = await admin_client.patch("/v1/admin/providers/1", json=patch)
        assert response.status_code == 200, response.text
    assert response.json()["is_active"] is False
    assert await routing.get_active_provider_route(1) is None

    with pytest.raises(ProviderValidationError, match="unsupported_provider_(type|api_base)"):
        await repository.update_provider(1, {"is_active": True})
    async with repository._require_db()() as session:
        assert (await session.get(LlmProvider, 1)).is_active is False


@pytest.mark.parametrize("provider_type", ["gemini", "perplexity"])
async def test_leftover_non_protocol_base_can_be_repaired_then_activated(provider_db, provider_type):
    add_provider, _, _ = provider_db
    add_provider(provider_type=provider_type, is_active=False)
    async with repository._require_db()() as session, session.begin():
        (await session.get(LlmProvider, 1)).api_base = "https://retired-proxy.invalid"

    repaired = await repository.update_provider(1, {"api_base": None})
    assert repaired["is_active"] is False
    assert repaired["api_base"] is None
    activated = await repository.update_provider(1, {"is_active": True})
    assert activated["is_active"] is True


async def test_automatic_catalog_order_is_the_first_reorder_baseline(provider_db, admin_client, monkeypatch):
    add_provider, add_model, _ = provider_db
    monkeypatch.setattr(repository, "_model_public", pricing._model_public)
    add_provider(provider_type="gemini")
    add_model("gemini-3.1-flash-lite-image", model_id=11, model_kind="image")
    add_model("gemini-3-pro-image", model_id=12, model_kind="image")
    response = await admin_client.get("/v1/chat/models?model_kind=image")
    assert response.status_code == 200, response.text
    assert [(row["id"], row["sort_order"], row["display_order"]) for row in response.json()] == [(12, 0, 1), (11, 0, 2)]
    assert [(row["model_id"], row["display_order"]) for row in await routing.list_api_models(model_kind="image")] == [(12, 1), (11, 2)]
    response = await admin_client.post("/v1/admin/models/reorder", json={
        "provider_id": 1, "expected_model_ids": [12, 11], "model_ids": [11, 12],
    })
    assert response.status_code == 204, response.text
    response = await admin_client.get("/v1/admin/models")
    assert [(row["id"], row["sort_order"], row["display_order"]) for row in response.json()] == [(11, 0, 1), (12, 1, 2)]
    assert [row["model_id"] for row in await routing.list_api_models(model_kind="image")] == [11, 12]
