"""GET /v1/bootstrap returns each chat first-paint section exactly as its own route does."""

from unittest.mock import AsyncMock

import pytest

import lumen.api.usage as usage_mod
from lumen.services import agent_store, conversation_store, workspace_store
from lumen.services.durable_runs import queries
from lumen.services.providers import repository

_MODEL = {
    "id": 7,
    "model_name": "gpt-x",
    "api_model_name": "gpt-x",
    "model_kind": "text",
    "api_provider": "openai",
    "provider_id": 3,
    "provider_type": "openai",
    "display_name": "GPT X",
    "effective_capabilities": {"context_limit": 128000},
}
_PROVIDER = {"id": 3, "name": "OpenAI", "provider_type": "openai", "has_api_key": True}
_CONVERSATION = {
    "id": "c-1",
    "project_id": "test-project-123",
    "user_id": "test-user-123",
    "title": "Hello",
    "title_source": "auto",
    "title_status": "ready",
    "title_revision": 1,
    "model_name": "gpt-x",
    "created_at": "2026-12-15T00:00:00Z",
    "updated_at": "2026-12-15T00:00:00Z",
    "storage_only": "dropped by the response model",
}
_RUN = {"run_id": "r-1", "conversation_id": "c-1", "status": "running", "run_kind": "chat"}
_USAGE = {"found": True, "total_credited_cost": 1.5, "prompt_tokens": 3, "completion_tokens": 4, "request_count": 1}
_AGENT = {"id": 11, "name": "Helper"}
_WORKSPACE = {"id": 5, "name": "Notes"}

# Section name -> the individual browser route it stands in for.
_ROUTES = {
    "models": "/api/v1/chat/models",
    "conversations": "/api/v1/chat/conversations",
    "active_runs": "/api/v1/chat/runs?active=true",
    "usage": "/api/v1/chat/usage",
    "agents": "/api/v1/chat/agents",
    "workspaces": "/api/v1/chat/workspaces",
}


@pytest.fixture
def chat_storage(monkeypatch):
    monkeypatch.setattr(repository, "list_models", AsyncMock(return_value=[_MODEL]))
    monkeypatch.setattr(repository, "list_providers", AsyncMock(return_value=[_PROVIDER]))
    monkeypatch.setattr(conversation_store, "list_conversations", AsyncMock(return_value=[_CONVERSATION]))
    monkeypatch.setattr(queries, "active_run_descriptors_for_owner", AsyncMock(return_value=[_RUN]))
    monkeypatch.setattr(usage_mod, "user_usage_summary", AsyncMock(return_value=_USAGE))
    monkeypatch.setattr(agent_store, "list_agents", AsyncMock(return_value=[_AGENT]))
    monkeypatch.setattr(workspace_store, "list_workspaces", AsyncMock(return_value=[_WORKSPACE]))


@pytest.mark.asyncio
async def test_bootstrap_sections_match_their_individual_routes(client, chat_storage):
    resp = await client.get("/api/v1/chat/bootstrap")
    assert resp.status_code == 200
    bundle = resp.json()
    assert set(bundle) == set(_ROUTES)
    for name, path in _ROUTES.items():
        single = await client.get(path)
        assert single.status_code == 200, name
        assert bundle[name] == {"status": 200, "body": single.json()}, name
    # The model projection drops storage-only fields exactly like the route's response model.
    assert "effective_capabilities" not in bundle["models"]["body"][0]


@pytest.mark.asyncio
async def test_bootstrap_reports_a_refused_section_with_its_route_status(client, chat_storage, monkeypatch):
    monkeypatch.setattr(
        conversation_store,
        "list_conversations",
        AsyncMock(side_effect=conversation_store.ChatStorageUnavailable("down")),
    )
    single = await client.get("/api/v1/chat/conversations")
    resp = await client.get("/api/v1/chat/bootstrap")
    assert resp.status_code == 200
    bundle = resp.json()
    # Only the status: the browser re-reads the route itself for the error body.
    assert bundle["conversations"] == {"status": single.status_code}
    assert single.status_code >= 500
    assert bundle["models"]["status"] == 200
    assert bundle["usage"]["status"] == 200


@pytest.mark.asyncio
async def test_bootstrap_requires_authentication():
    from httpx import ASGITransport, AsyncClient

    from lumen.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get("/v1/bootstrap")
    assert resp.status_code == 401
