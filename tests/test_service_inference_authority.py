"""Synthetic HTTP and pre-I/O fences; no Keystone, provider, DB, or worker credentials."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from lumen import auth
from lumen.api import audio, images
from lumen.api.compat import anthropic, openai, responses
from lumen.auth import ensure_scopes, get_principal
from lumen.models.chat_contracts import ChatFeatureOptions, ChatRunDescriptor, ToolPolicy
from lumen.models.chat_db import ChatApiKey
from lumen.models.chat_runs import ChatRunSegment
from lumen.services import api_key_store, chat_admission, completion_api, inference_authority
from lumen.services.durable_runs import execution
from lumen.services.durable_runs.errors import DurableRunInputError


def principal(role="member", *, key=False, scopes=("compat:completions:write", "native:runs:write")):
    return {"user_id": "owner", "project_id": "project", "roles": [role],
            "auth_type": "api_key" if key else "keystone", "api_key_id": 7 if key else None,
            "source": "api" if key else "web", "is_system_admin": False, "scopes": scopes}


def active_key(*scopes, **fields):
    # A personal Claude Gateway key keeps the owner/project identity and live owner
    # roles. Like every key, its stored scopes only ever count inside the model allowlist.
    return SimpleNamespace(**{"id": 7, "key_kind": "personal", "credential_kind": "claude_gateway",
                              "owner_user_id": "owner", "owner_project_id": "project", "owner_domain_id": None,
                              "created_by_user_id": "owner",
                              "is_active": True, "revoked_at": None, "expires_at": None,
                              "scopes": list(scopes), **fields})


@pytest.mark.parametrize(("path", "body"), [
    ("/chat/images/generations", {"model_id": "image", "prompt": "dot"}),
    ("/chat/audio/speech", {"model_id": "voice", "input": "hi", "voice": "alloy"}),
])
def test_reader_denied_direct_native_media(monkeypatch, path, body):
    app = FastAPI()
    app.include_router(images.router)
    app.include_router(audio.router)
    app.dependency_overrides[get_principal] = lambda: principal("reader")
    image_admit = AsyncMock(side_effect=AssertionError("denied request reached media admission"))
    audio_admit = AsyncMock(side_effect=AssertionError("denied request reached media admission"))
    monkeypatch.setattr(images, "admit", image_admit)
    monkeypatch.setattr(audio, "admit", audio_admit)
    with TestClient(app) as client:
        response = client.post(path, json=body, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 403
    image_admit.assert_not_awaited()
    audio_admit.assert_not_awaited()


def test_member_admits_native_images_without_service_role(monkeypatch):
    app = FastAPI()
    app.include_router(images.router)
    app.dependency_overrides[get_principal] = principal
    admitted = AsyncMock(return_value=ChatRunDescriptor(
        run_id=str(uuid4()), status="queued", events_url="/runs/image/events", cancel_url="/runs/image/cancel"))
    monkeypatch.setattr(images, "admit", admitted)
    with TestClient(app) as client:
        response = client.post("/chat/images/generations", json={"model_id": "image", "prompt": "dot"},
                               headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 202
    admitted.assert_awaited_once()


@pytest.mark.parametrize(("router", "path", "body"), [
    (openai.router, "/chat/completions", {"model": "model", "messages": [{"role": "user", "content": "hi"}],
        "web_search_options": {}}),
    (responses.router, "/responses", {"model": "model", "input": "hi", "tools": [{"type": "web_search"}]}),
    (anthropic.router, "/messages", {"model": "model", "max_tokens": 20,
        "messages": [{"role": "user", "content": "hi"}], "tools": [{"type": "web_search_20250305", "name": "web_search"}]}),
])
def test_completion_key_denies_hosted_tools_before_resolution(monkeypatch, router, path, body):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_principal] = lambda: principal(key=True)
    resolve = AsyncMock(side_effect=AssertionError("tool-denied request resolved provider"))
    monkeypatch.setattr(completion_api, "resolve_api", resolve)
    with TestClient(app) as client:
        response = client.post(path, json=body)
    assert response.status_code == 403
    assert "server_tool_not_allowed_for_key" in response.text
    resolve.assert_not_awaited()


@pytest.mark.parametrize("selection", ["provider_search", "builtin", "stored_tool", "stored_mcp", "plugin", "skill", "agent"])
def test_all_native_selected_tools_require_independent_key_scope(selection):
    features = ChatFeatureOptions(memory=False, tool_policy=ToolPolicy(mode="none"))
    extensions = {"tools": [], "mcp": []}
    kwargs = dict(parts=[], execution_mode="chat", skill_ids=[], plugin_tool_snapshots=[],
                  plugin_skill_snapshots=[], agent=None, extension_selection=extensions)
    if selection == "provider_search":
        features.web_search.enabled = True
    elif selection == "builtin":
        features.tool_policy.mode = "agent_default"
    elif selection == "stored_tool":
        extensions["tools"] = [{"id": 1}]
    elif selection == "stored_mcp":
        extensions["mcp"] = [{"id": 1}]
    elif selection == "plugin":
        kwargs["plugin_tool_snapshots"] = [{"id": "bound"}]
    elif selection == "skill":
        kwargs["skill_ids"] = [1]
    else:
        kwargs["agent"] = {"id": 1}
    with pytest.raises(HTTPException) as error:
        chat_admission._require_native_admission_scopes(principal(key=True), features, **kwargs)
    assert error.value.status_code == 403
    assert "native:tools:execute" in error.value.detail


def test_intrinsic_provider_search_requires_tools_without_explicit_options():
    resolved = {"capabilities": {"web_search_required": True}}
    scopes = inference_authority.completion_scopes({}, resolved=resolved)
    assert scopes == ("compat:completions:write", "native:tools:execute")
    features = ChatFeatureOptions(memory=False, tool_policy=ToolPolicy(mode="none"))
    kwargs = dict(parts=[], execution_mode="chat", skill_ids=[], plugin_tool_snapshots=[],
                  plugin_skill_snapshots=[], agent=None, extension_selection={"tools": [], "mcp": []}, resolved=resolved)
    with pytest.raises(HTTPException) as error:
        chat_admission._require_native_admission_scopes(principal(key=True), features, **kwargs)
    assert error.value.status_code == 403
    chat_admission._require_native_admission_scopes(
        principal(key=True, scopes=("native:runs:write", "native:tools:execute")), features, **kwargs)
    assert inference_authority.completion_scopes({}, resolved={"capabilities": {"web_search": True}}) == ("compat:completions:write",)


async def test_direct_intrinsic_search_fence_passes_independent_tools_scope(monkeypatch):
    authorize = AsyncMock()
    monkeypatch.setattr(completion_api, "authorize_new_io", authorize)
    await completion_api._authorize_completion("owner", "project", 7, {}, {"capabilities": {"web_search_required": True}})
    assert "native:tools:execute" in authorize.await_args.kwargs["required_scopes"]


def test_member_plain_text_and_automatic_memory_need_no_service_roles():
    features = ChatFeatureOptions(memory=True, tool_policy=ToolPolicy(mode="none"))
    chat_admission._require_native_admission_scopes(principal(), features, parts=[], execution_mode="chat",
        skill_ids=[], plugin_tool_snapshots=[], plugin_skill_snapshots=[], agent=None,
        extension_selection={"tools": [], "mcp": []})
    scopes = inference_authority.native_run_scopes({"features": features.model_dump()})
    assert "native:memory:write" not in scopes
    assert "native:tools:execute" not in scopes


@pytest.mark.parametrize(("modalities", "scope"), [(["image"], "compat:images:write"), (["audio"], "compat:audio:write")])
def test_compat_generated_modalities_are_independent(modalities, scope):
    scopes = inference_authority.completion_scopes({"modalities": modalities})
    assert scope in scopes
    with pytest.raises(HTTPException):
        ensure_scopes(principal(key=True), *scopes)


def dispatch_run(**fields):
    return SimpleNamespace(**{"agent_id": None, "payer_domain_id": None, "request_fingerprint": "fingerprint",
                              "cancel_requested_at": None, **fields})


class Session:
    def __init__(self, value, *, key=None, run=None, segment=None):
        self.value = value
        self.key = key
        self.run = run
        self.segment = segment
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        return False
    def begin(self):
        return self
    async def get(self, model, key):
        if model is ChatRunSegment:
            return self.segment
        return self.run if self.run is not None else self.value
    async def execute(self, statement, *args, **kwargs):
        value = self.key if self.key is not None and any(
            item.get("entity") is ChatApiKey for item in getattr(statement, "column_descriptions", ())
        ) else self.value
        # one_or_none is only the run-payer lookup; these fences test authority, not billing locks.
        return SimpleNamespace(scalar_one=lambda: value, scalar_one_or_none=lambda: value, one_or_none=lambda: None)


@pytest.mark.parametrize("api_key_id", [None, 7])
@pytest.mark.parametrize("roles", [["reader"], []])
async def test_downgraded_owner_denied_before_new_io(monkeypatch, api_key_id, roles):
    authority = AsyncMock(return_value={"roles": roles, "is_system_admin": False})
    monkeypatch.setattr(auth, "resolve_project_authority", authority)
    with pytest.raises(api_key_store.ApiKeyForbidden):
        await api_key_store.authorize_api_key_in_transaction(Session(None), user_id="owner", project_id="project",
            api_key_id=api_key_id, required_scopes=("native:tools:execute",))


async def test_revoked_key_denied_before_new_io(monkeypatch):
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": ["member"], "is_system_admin": False}))
    key = SimpleNamespace(owner_user_id="owner", owner_project_id="project", is_active=False,
                          revoked_at=None, expires_at=None)
    with pytest.raises(api_key_store.ApiKeyForbidden):
        await api_key_store.authorize_api_key_in_transaction(Session(key), user_id="owner", project_id="project",
            api_key_id=7, required_scopes=("native:tools:execute",))


@pytest.mark.parametrize("state", ["prepared", "completed", "provider_started"])
async def test_durable_authority_only_checked_for_new_io(monkeypatch, state):
    metadata = reduced_authority()
    run = dispatch_run(id="run", user_id="owner", project_id="project", api_key_id=None, run_scope="temp",
                       capability_snapshot={"credential_authority": metadata})
    segment = SimpleNamespace(status=state, result_payload="{}", usage_payload="{}")
    monkeypatch.setattr(execution, "_factory", lambda: lambda: Session(run, segment=segment))
    monkeypatch.setattr(execution, "_require_owned_running_lease", lambda *args: None)
    monkeypatch.setattr(execution, "prepare_segment", AsyncMock(return_value=segment))
    monkeypatch.setattr(execution, "_payload", lambda _: {"features": {"tool_policy": {"mode": "none"}}})
    monkeypatch.setattr(execution, "load_segment_payload", lambda _: {})
    monkeypatch.setattr(execution, "fail_unresolved_segment", lambda *args, **kwargs: None)
    authorization = AsyncMock(side_effect=api_key_store.ApiKeyForbidden("downgraded"))
    monkeypatch.setattr(inference_authority, "authorize_api_key_in_transaction", authorization)
    hooks = execution._DurableExecutionHooks(run_id="run", owner="worker-authority")
    if state == "prepared":
        with pytest.raises(DurableRunInputError, match="inference_authority_revoked"):
            await hooks._start(segment_id="tool:1", ordinal=1, endpoint="tool", turn_ordinal=1, call_id="call")
        authorization.assert_awaited_once()
        assert "native:tools:execute" in authorization.await_args.kwargs["required_scopes"]
        assert authorization.await_args.kwargs["credential_authority"] == metadata
    else:
        await hooks._start(segment_id="tool:1", ordinal=1, endpoint="tool", turn_ordinal=1, call_id="call")
        authorization.assert_not_awaited()


async def test_stateless_provider_denied_before_new_call(monkeypatch):
    monkeypatch.setattr(completion_api, "billing_route", lambda route, *args, **kwargs: route)
    monkeypatch.setattr(inference_authority, "get_session_factory", lambda: lambda: Session(None))
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": ["reader"], "is_system_admin": False}))
    provider = AsyncMock(side_effect=AssertionError("provider invoked after downgrade"))
    monkeypatch.setattr(completion_api, "invoke_chat_once", provider)
    with pytest.raises(completion_api.CompletionError) as error:
        await completion_api.complete_once(resolved={}, messages=[], user_id="owner", project_id="project",
            api_key_id=None, max_tokens=10, temperature=None, tools=[{"type": "function"}])
    assert error.value.status_code == 403
    provider.assert_not_awaited()


def test_member_admits_native_audio_without_service_role(monkeypatch):
    from fastapi.responses import Response
    app = FastAPI()
    app.include_router(audio.router)
    app.dependency_overrides[get_principal] = principal
    admitted = AsyncMock(return_value="run")
    monkeypatch.setattr(audio, "admit", admitted)
    monkeypatch.setattr(audio, "completed_audio", AsyncMock(return_value={"kind": "tts"}))
    monkeypatch.setattr(audio, "speech_stream", AsyncMock(return_value=Response(content=b"synthetic", media_type="audio/mpeg")))
    with TestClient(app) as client:
        response = client.post("/chat/audio/speech", json={"model_id": "voice", "input": "hi", "voice": "alloy"},
                               headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 200
    admitted.assert_awaited_once()


async def test_non_durable_tool_dispatch_revalidates_current_project_membership(monkeypatch):
    from lumen.services.tool_runtime import dispatch
    from lumen.services.tools import ToolContext
    monkeypatch.setattr(inference_authority, "get_session_factory", lambda: lambda: Session(None))
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": ["reader"], "is_system_admin": False}))
    provider = AsyncMock(side_effect=AssertionError("MCP I/O started after downgrade"))
    monkeypatch.setattr(dispatch.mcp_client, "call_tool", provider)
    with pytest.raises(api_key_store.ApiKeyForbidden):
        await dispatch.context_execute_result("mcp__1__search", {}, ToolContext(user_id="owner", project_id="project"))
    provider.assert_not_awaited()


async def test_authority_outage_is_explicit_and_pre_io(monkeypatch):
    monkeypatch.setattr(inference_authority, "get_session_factory", lambda: lambda: Session(None))
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(side_effect=
        HTTPException(status_code=503, detail="directory unavailable")))
    with pytest.raises(completion_api.CompletionError) as error:
        await completion_api._authorize_completion("owner", "project", None, {}, {})
    assert error.value.status_code == 503


def test_batch_and_legacy_virtual_run_freeze_actual_tools_and_media_only():
    from lumen.services import batches
    scopes = batches._scopes("responses", "native", {"tools": [{"type": "web_search"}]})
    assert "native:tools:execute" in scopes
    assert "native:images:write" not in scopes and "native:audio:write" not in scopes
    virtual = inference_authority.native_run_scopes({"required_scopes": ["compat:completions:write"],
        "features": {"tool_policy": {"mode": "none"}, "memory": False}})
    assert virtual == ("compat:completions:write",)


@pytest.mark.parametrize(("family", "path", "body"), [
    ("images", "/images/generations", {"model": "image", "prompt": "dot"}),
    ("audio", "/audio/speech", {"model": "voice", "input": "hi", "voice": "alloy"}),
])
def test_reader_denies_compat_media_even_with_explicit_key_scope(family, path, body):
    from lumen.api.compat import audio as compat_audio
    from lumen.api.compat import images as compat_images
    app = FastAPI()
    app.include_router(compat_images.router if family == "images" else compat_audio.router)
    app.dependency_overrides[get_principal] = lambda: principal(
        "reader", key=True, scopes=(f"compat:{family}:write",))
    with TestClient(app) as client:
        response = client.post(path, json=body)
    assert response.status_code == 403


async def test_compat_realtime_checks_current_project_writer_not_only_key_scope(monkeypatch):
    from lumen.api.compat import realtime
    monkeypatch.setattr(realtime, "get_settings", lambda: SimpleNamespace(chat_api_hosts=""))
    monkeypatch.setattr(realtime, "origin_allowed", lambda _: True)
    monkeypatch.setattr(realtime.api_key_store, "verify_key", AsyncMock(return_value={
        **principal("reader", key=True), "credential_class": "claude_gateway", "scopes": ["compat:realtime:write"]}))
    websocket = SimpleNamespace(scope={}, headers={"authorization": "Bearer sk-afgl-synthetic"})
    assert await realtime._principal(websocket) is None


def test_history_continuation_requires_key_read_scope_but_fresh_chat_does_not():
    request = {"features": {"memory": False, "tool_policy": {"mode": "none"}}}
    ensure_scopes(principal(key=True), *inference_authority.native_run_scopes(request))
    request["context_source"] = {"messages": [{"role": "user", "content": "stored private history"}]}
    with pytest.raises(HTTPException):
        ensure_scopes(principal(key=True), *inference_authority.native_run_scopes(request))


@pytest.mark.parametrize("cause", ["downgraded", "revoked"])
async def test_automatic_title_fence_checks_root_owner_and_key_before_new_io(monkeypatch, cause):
    from lumen.models.chat_jobs import ChatJob
    from lumen.services import title_jobs
    job = SimpleNamespace(status="running", lease_owner="worker", run_id="run", conversation_id="conv", progress={})
    run = SimpleNamespace(user_id="owner", project_id="project", api_key_id=7 if cause == "revoked" else None,
                          source="web", run_scope="persistent", conversation_id="conv", capability_snapshot={})
    class JobSession(Session):
        async def get(self, model, key, **kwargs):
            return job if model is ChatJob else run
    session = JobSession(SimpleNamespace(owner_user_id="owner", owner_project_id="project", is_active=False,
                                        revoked_at=None, expires_at=None))
    monkeypatch.setattr("lumen.db.get_session_factory", lambda: lambda: session)
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": ["reader"] if cause == "downgraded" else ["member"],
        "is_system_admin": False}))
    with pytest.raises(api_key_store.ApiKeyForbidden):
        await title_jobs._mark_provider_started.__wrapped__("job", owner="worker", expected_revision=1)
    assert job.progress == {}


async def test_title_completed_result_replay_does_not_reauthorize_or_invoke(monkeypatch):
    from lumen.services import title_jobs
    apply = AsyncMock(return_value=True)
    started = AsyncMock(side_effect=AssertionError("committed result reauthorized"))
    provider = AsyncMock(side_effect=AssertionError("committed result regenerated"))
    monkeypatch.setattr(title_jobs, "_apply_result", apply)
    monkeypatch.setattr(title_jobs, "_mark_provider_started", started)
    monkeypatch.setattr(title_jobs.title_summary, "generate_title", provider)
    assert await title_jobs._process_claimed({"job_id": "job", "payload": {}, "replay": True}, owner="worker")
    apply.assert_awaited_once()
    started.assert_not_awaited()
    provider.assert_not_awaited()


@pytest.mark.parametrize("cause", ["downgraded", "revoked"])
async def test_automatic_memory_generation_denies_current_downgraded_owner(monkeypatch, cause):
    from lumen.services import memory_extract
    run = SimpleNamespace(user_id="owner", project_id="project", api_key_id=7 if cause == "revoked" else None,
                          source="web", run_scope="persistent", capability_snapshot={})
    class RunSession(Session):
        async def get(self, *args, **kwargs):
            return run
    key = SimpleNamespace(owner_user_id="owner", owner_project_id="project", is_active=False,
                          revoked_at=None, expires_at=None)
    monkeypatch.setattr(inference_authority, "get_session_factory", lambda: lambda: RunSession(key))
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": ["reader"] if cause == "downgraded" else ["member"],
        "is_system_admin": False}))
    monkeypatch.setattr(memory_extract.ps, "resolve_memory_model", AsyncMock(return_value={"model_name": "small"}))
    monkeypatch.setattr(memory_extract.ms, "list_memories", AsyncMock(return_value=[]))
    monkeypatch.setattr(memory_extract.cs, "list_messages_for_run", AsyncMock(return_value=[{"role": "user", "content": "remember"}]))
    provider = AsyncMock(side_effect=AssertionError("memory provider started after downgrade"))
    monkeypatch.setattr(memory_extract.provider_client, "acompletion", provider)
    assert await memory_extract.generate_memory_if_applicable(
        conversation_id="conv", project_id="project", run_id="run", user_id="owner", domain_id="domain",
    ) is None
    provider.assert_not_awaited()


async def test_auxiliary_generation_does_not_require_old_selected_tools(monkeypatch):
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": ["member"], "is_system_admin": False}))
    run = SimpleNamespace(user_id="owner", project_id="project", api_key_id=None, source="web",
        run_scope="persistent", conversation_id="conv",
        capability_snapshot={"required_scopes": ["native:tools:execute"]})
    await inference_authority.authorize_run_generation(Session(None), run)


@pytest.mark.parametrize("required", [False, True])
async def test_key_backed_runs_never_authorize_auxiliary_generation(monkeypatch, required):
    # Model keys never hold native generation, history or tool scopes, even as legacy stored scopes.
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={"roles": ["member"], "is_system_admin": False}))
    run = SimpleNamespace(user_id="owner", project_id="project", api_key_id=7, source="api",
                          run_scope="persistent", conversation_id="conv", capability_snapshot={})
    session = Session(active_key("compat:completions:write", "native:runs:write", "native:conversations:read",
                                 "native:tools:execute"))
    with pytest.raises(api_key_store.ApiKeyForbidden):
        await inference_authority.authorize_run_generation(
            session, run, resolved={"capabilities": {"web_search_required": required}})


async def test_auxiliary_intrinsic_search_preserves_key_scope_attenuation(monkeypatch):
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": ["member"], "is_system_admin": False}))
    key = active_key("native:runs:write", "native:conversations:read")
    run = SimpleNamespace(user_id="owner", project_id="project", api_key_id=7, source="api",
                          run_scope="persistent", conversation_id="conv", capability_snapshot={})
    with pytest.raises(api_key_store.ApiKeyForbidden):
        await inference_authority.authorize_run_generation(Session(key), run,
            resolved={"capabilities": {"web_search_required": True}})


async def test_denied_intrinsic_title_terminalizes_only_title_not_completed_chat(monkeypatch):
    from lumen.models.chat_db import ChatConversation
    from lumen.models.chat_jobs import ChatJob
    from lumen.services import title_jobs

    payload = {"user_id": "owner", "project_id": "project", "expected_title_revision": 1,
               "summary_route": {"model_name": "administrator-selected-model", "capabilities": {"web_search_required": True}},
               "exchange": [{"role": "assistant", "content": "already delivered answer"}]}
    job = SimpleNamespace(status="running", lease_owner="worker", run_id="run", conversation_id="conv",
                          progress={}, payload="synthetic encrypted payload")
    conversation = SimpleNamespace(title_revision=1, title_status="pending", title=None)
    run = SimpleNamespace(user_id="owner", project_id="project", api_key_id=7, source="api",
                          run_scope="persistent", conversation_id="conv", status="completed", capability_snapshot={})
    class JobSession(Session):
        async def get(self, model, key, **kwargs):
            return job if model is ChatJob else conversation if model is ChatConversation else run
    monkeypatch.setattr("lumen.db.get_session_factory", lambda: lambda: JobSession(
        active_key("native:runs:write", "native:conversations:read")))
    monkeypatch.setattr(title_jobs, "_json_load", lambda _: payload)
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": ["member"], "is_system_admin": False}))
    monkeypatch.setattr(title_jobs.credit, "precheck", AsyncMock())
    provider = AsyncMock(side_effect=AssertionError("intrinsic title provider started without tools authority"))
    monkeypatch.setattr(title_jobs.title_summary, "generate_title", provider)
    assert await title_jobs._process_claimed({"job_id": "job", "payload": payload, "replay": False}, owner="worker")
    assert job.status == "failed" and job.error_code == "inference_authority_revoked"
    assert conversation.title_status == "failed" and conversation.title is None
    assert run.status == "completed" and payload["exchange"][0]["content"] == "already delivered answer"
    auth.resolve_project_authority.assert_awaited_once_with("owner", "project")
    provider.assert_not_awaited()


async def test_denied_intrinsic_memory_completes_optional_job_without_mutating_chat(monkeypatch):
    from lumen.models.chat_jobs import ChatJob
    from lumen.services import memory_extract, memory_jobs

    run = SimpleNamespace(user_id="owner", project_id="project", api_key_id=7, source="api",
                          run_scope="persistent", conversation_id="conv", status="completed", capability_snapshot={})
    job = SimpleNamespace(status="running", lease_owner="worker")
    class MemorySession(Session):
        async def get(self, model, key, **kwargs):
            return job if model is ChatJob else run
    def factory():
        return MemorySession(active_key("native:runs:write", "native:conversations:read"))
    monkeypatch.setattr(inference_authority, "get_session_factory", lambda: factory)
    monkeypatch.setattr("lumen.db.get_session_factory", lambda: factory)
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": ["member"], "is_system_admin": False}))
    monkeypatch.setattr(memory_extract.ps, "resolve_memory_model", AsyncMock(return_value={
        "model_name": "administrator-selected-model", "capabilities": {"web_search_required": True}}))
    monkeypatch.setattr(memory_extract.ms, "list_memories", AsyncMock(return_value=[]))
    messages = [{"role": "user", "content": "remember"}, {"role": "assistant", "content": "already delivered answer"}]
    monkeypatch.setattr(memory_extract.cs, "list_messages_for_run", AsyncMock(return_value=messages))
    provider = AsyncMock(side_effect=AssertionError("intrinsic memory provider started without tools authority"))
    apply = AsyncMock(side_effect=AssertionError("denied extraction mutated stored memory"))
    retry = AsyncMock()
    monkeypatch.setattr(memory_extract.provider_client, "acompletion", provider)
    monkeypatch.setattr(memory_jobs.ms, "apply_automatic_ops_in_transaction", apply)
    monkeypatch.setattr(memory_jobs, "_retry", retry)
    monkeypatch.setattr(memory_jobs, "revalidate", AsyncMock())
    assert await memory_jobs._process_claimed(("job", "run", "conv", "project", "owner", "domain"), owner="worker")
    assert job.status == "completed" and job.progress == {"applied": {"add": 0, "update": 0, "delete": 0}}
    assert run.status == "completed" and messages[-1]["content"] == "already delivered answer"
    auth.resolve_project_authority.assert_awaited_once_with("owner", "project")
    provider.assert_not_awaited()
    apply.assert_not_awaited()
    retry.assert_not_awaited()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("segment_state", ["prepared", "completed", "provider_started"])
async def test_intrinsic_compaction_fences_only_new_intent_including_old_snapshots(monkeypatch, legacy, segment_state):
    summary = {"model_name": "administrator-selected-model", "provider_id": 1, "model_id": 2}
    if not legacy:
        summary["capabilities"] = {"web_search_required": True}
    run = dispatch_run(id="run", user_id="owner", project_id="project", api_key_id=7,
                          source="api", run_scope="persistent", conversation_id="conv", capability_snapshot={"summary_route": summary})
    segment = SimpleNamespace(status=segment_state, result_payload="{}", usage_payload="{}")
    monkeypatch.setattr(execution, "_factory", lambda: lambda: Session(
        run, key=active_key("native:runs:write", "native:conversations:read"), segment=segment))
    monkeypatch.setattr(execution, "_require_owned_running_lease", lambda *_args: None)
    monkeypatch.setattr(execution, "prepare_segment", AsyncMock(return_value=segment))
    monkeypatch.setattr(execution, "_payload", lambda _: {"features": {"tool_policy": {"mode": "none"}}})
    monkeypatch.setattr(execution, "load_segment_payload", lambda _: {})
    monkeypatch.setattr(execution, "fail_unresolved_segment", lambda *args, **kwargs: None)
    authority = AsyncMock(return_value={"roles": ["member"], "is_system_admin": False})
    resolver = AsyncMock(return_value={"capabilities": {"web_search_required": True}})
    monkeypatch.setattr(auth, "resolve_project_authority", authority)
    monkeypatch.setattr(execution.ps, "resolve_model_snapshot", resolver)
    hooks = execution._DurableExecutionHooks(run_id="run", owner="worker")
    if segment_state == "prepared":
        with pytest.raises(DurableRunInputError, match="inference_authority_revoked"):
            await hooks._start(segment_id="context:1", ordinal=100, endpoint="context_compaction", turn_ordinal=0)
        assert segment.status == "prepared"
        assert authority.await_count == 1 and resolver.await_count == int(legacy)
    else:
        await hooks._start(segment_id="context:1", ordinal=100, endpoint="context_compaction", turn_ordinal=0)
        authority.assert_not_awaited()
        resolver.assert_not_awaited()


async def test_denied_automatic_intrinsic_compaction_preserves_safe_plain_chat_input(monkeypatch):
    summary = {"model_name": "administrator-selected-model", "context_limit": 4000,
               "capabilities": {"web_search_required": True}}
    run = dispatch_run(id="run", status="running", user_id="owner", project_id="project", api_key_id=7,
        source="api", run_scope="persistent", conversation_id="conv", temp_thread_id=None,
        model_name="ordinary-chat", capability_snapshot={"capabilities": {"context_limit": 1000}, "summary_route": summary},
        pricing_snapshot={"summary_route": {"token_rates": {}}})
    segment = SimpleNamespace(status="prepared")
    state = SimpleNamespace(measurement="exact", input_budget=100, input_tokens=80, recommendation="required",
        model_copy=lambda **kwargs: state, model_dump=lambda **kwargs: {"input_budget": 100, "input_tokens": 80})
    events = []
    async def append(_run_id, event_type, payload, **kwargs):
        events.append((event_type, payload))
    async def prepare(*args, compactor, **kwargs):
        return await compactor(["stored older history"], {"round": 0})
    monkeypatch.setattr(execution, "_factory", lambda: lambda: Session(
        run, key=active_key("native:runs:write", "native:conversations:read")))
    monkeypatch.setattr(execution, "_payload", lambda _: {"max_tokens": 10, "features": {"memory": False, "tool_policy": {"mode": "none"}}})
    monkeypatch.setattr(execution, "_append", append)
    monkeypatch.setattr(execution, "_require_owned_running_lease", lambda *_args: None)
    monkeypatch.setattr(execution, "prepare_segment", AsyncMock(return_value=segment))
    monkeypatch.setattr(execution, "_cancel_requested", AsyncMock(return_value=False))
    monkeypatch.setattr(execution.context_manager, "context_state", lambda *args, **kwargs: state)
    monkeypatch.setattr(execution.context_manager, "prepare_model_messages", prepare)
    monkeypatch.setattr(execution.credit, "precheck", AsyncMock())
    authority = AsyncMock(return_value={"roles": ["member"], "is_system_admin": False})
    monkeypatch.setattr(auth, "resolve_project_authority", authority)
    provider = AsyncMock(side_effect=AssertionError("intrinsic summary provider started without tools authority"))
    monkeypatch.setattr(execution.provider_client, "acompletion", provider)
    messages = [{"role": "user", "content": "accepted plain chat"}]
    result = await execution._DurableExecutionHooks(run_id="run", owner="worker").prepare_context(
        messages=messages, tool_schemas=[], round_index=0)
    assert result is messages and run.status == "running" and segment.status == "prepared"
    assert events[-1][1]["phase"] == "failed" and events[-1][1]["after_tokens"] == 80
    ensure_scopes(principal(key=True), *inference_authority.native_run_scopes({"features": {"memory": False, "tool_policy": {"mode": "none"}}}))
    provider.assert_not_awaited()
    authority.assert_awaited_once_with("owner", "project")



async def test_queued_key_expiration_rejects_new_tool_intent_before_provider_start(monkeypatch):
    roles = ["member"]
    monkeypatch.setattr(auth, "resolve_project_authority", AsyncMock(return_value={
        "roles": roles, "is_system_admin": False}))
    key = active_key("compat:completions:write", "native:runs:write", "native:tools:execute",
                     expires_at=datetime.now(UTC) + timedelta(days=1))
    # Key is valid when work is admitted, but expires while waiting for a worker.
    await api_key_store.authorize_api_key_in_transaction(
        Session(key), user_id="owner", project_id="project", api_key_id=7,
        required_scopes=("compat:completions:write",))
    key.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    run = dispatch_run(id="run", user_id="owner", project_id="project", api_key_id=7, run_scope="temp",
                       capability_snapshot={})
    segment = SimpleNamespace(status="prepared")

    class QueuedSession(Session):
        async def execute(self, statement):
            return SimpleNamespace(scalar_one=lambda: run, scalar_one_or_none=lambda: key)

    monkeypatch.setattr(execution, "_factory", lambda: lambda: QueuedSession(run))
    monkeypatch.setattr(execution, "_require_owned_running_lease", lambda *args: None)
    monkeypatch.setattr(execution, "prepare_segment", AsyncMock(return_value=segment))
    monkeypatch.setattr(execution, "_payload", lambda _: {"features": {"tool_policy": {"mode": "none"}}})
    started = []
    monkeypatch.setattr(execution, "begin_segment_io", lambda value: started.append(value))
    hooks = execution._DurableExecutionHooks(run_id="run", owner="worker-authority")
    with pytest.raises(DurableRunInputError, match="inference_authority_revoked"):
        await hooks._start(segment_id="tool:1", ordinal=1, endpoint="tool", turn_ordinal=1, call_id="call")
    assert segment.status == "prepared" and started == []


def reduced_authority():
    return {"credential_restricted": True, "user_id": "owner", "source_project_id": "project",
            "source_system_scope": "", "issued_role_ids": ["member-id"]}


def retained_admin_with_reduced_membership(monkeypatch, metadata):
    """Missing metadata deliberately gives the still-current owner's full admin authority."""
    state = SimpleNamespace(revoked=False)

    async def current(user_id, project_id, *, credential_authority=None):
        assert (user_id, project_id) == ("owner", "project")
        if credential_authority is None:
            return {"roles": [], "is_system_admin": True}
        assert credential_authority == metadata
        return {"roles": [] if state.revoked else ["member"], "is_system_admin": False}

    lookup = AsyncMock(side_effect=current)
    monkeypatch.setattr(auth, "resolve_project_authority", lookup)
    return state, lookup


@pytest.mark.parametrize("by_id", [False, True])
async def test_auxiliary_generation_retains_original_ceiling_at_shared_fresh_gate(monkeypatch, by_id):
    metadata = reduced_authority()
    state, lookup = retained_admin_with_reduced_membership(monkeypatch, metadata)
    run = SimpleNamespace(id="run", user_id="owner", project_id="project", api_key_id=None,
        source="web", run_scope="persistent", conversation_id="conv",
        capability_snapshot={"credential_authority": metadata})
    session = Session(None)
    session.get = AsyncMock(return_value=run)
    session.execute = AsyncMock(side_effect=AssertionError("web gate performed key SQL"))
    monkeypatch.setattr(inference_authority, "get_session_factory", lambda: lambda: session)
    provider = AsyncMock()

    async def start():
        if by_id:
            await inference_authority.authorize_run_generation_by_id(run_id="run", user_id="owner", project_id="project")
        else:
            await inference_authority.authorize_run_generation(session, run)
        await provider()

    await start()
    provider.assert_awaited_once_with()
    provider.reset_mock()
    state.revoked = True
    with pytest.raises(api_key_store.ApiKeyForbidden):
        await start()
    lookup.assert_awaited_with("owner", "project", credential_authority=metadata)
    provider.assert_not_awaited()
    session.execute.assert_not_awaited()


async def test_non_durable_tool_dispatch_preserves_ceiling_before_provider(monkeypatch):
    from lumen.services.tool_runtime import dispatch
    from lumen.services.tools import ToolContext

    metadata = reduced_authority()
    state, lookup = retained_admin_with_reduced_membership(monkeypatch, metadata)
    run = SimpleNamespace(user_id="owner", project_id="project", api_key_id=None,
        capability_snapshot={"credential_authority": metadata})
    session = Session(None)
    session.get = AsyncMock(return_value=run)
    session.execute = AsyncMock(side_effect=AssertionError("web tool gate performed key SQL"))
    monkeypatch.setattr(inference_authority, "get_session_factory", lambda: lambda: session)
    ctx = ToolContext(user_id="owner", project_id="project", run_id="run")
    await inference_authority.authorize_tool_dispatch(ctx)
    state.revoked = True
    provider = AsyncMock(side_effect=AssertionError("MCP started after issued membership revocation"))
    monkeypatch.setattr(dispatch.mcp_client, "call_tool", provider)
    with pytest.raises(api_key_store.ApiKeyForbidden):
        await dispatch.context_execute_result("mcp__1__search", {}, ctx)
    lookup.assert_awaited_with("owner", "project", credential_authority=metadata)
    provider.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.parametrize(("kind", "scope"), [
    ("image", "native:images:write"), ("tts", "native:audio:write"), ("stt", "native:audio:write"),
])
async def test_finite_media_fresh_gate_keeps_original_ceiling_before_source_or_hold(monkeypatch, kind, scope):
    from lumen.services.durable_runs import media

    metadata = reduced_authority()
    state, lookup = retained_admin_with_reduced_membership(monkeypatch, metadata)
    run = dispatch_run(id="run", user_id="owner", project_id="project", api_key_id=None,
        run_kind=kind, model_name="synthetic", capability_snapshot={"credential_authority": metadata}, pricing_snapshot={})
    monkeypatch.setattr("lumen.services.durable_runs.admission._lock_run_configurations", AsyncMock())
    monkeypatch.setattr(media, "_payload", lambda _: {"required_scopes": [scope],
        "source_asset_id": "source" if kind == "image" else None,
        "input_asset_id": "source" if kind != "image" else None})
    source = AsyncMock()
    monkeypatch.setattr(media, "lock_media_source_in_transaction", source)
    session = Session(None)
    session.execute = AsyncMock(side_effect=AssertionError("denied media gate reached SQL"))
    approval = await inference_authority.preflight_dispatch(session, run, (scope,))
    assert await media.validate_batch_media_io_in_transaction(session, run, approval) is approval
    source.assert_awaited_once()
    source.reset_mock()
    state.revoked = True
    with pytest.raises(api_key_store.ApiKeyForbidden):
        await inference_authority.preflight_dispatch(session, run, (scope,))
    for stale in (None, replace(approval, expires_at=0)):
        with pytest.raises(media.MediaAuthorizationRevoked):
            await media.validate_batch_media_io_in_transaction(session, run, stale)
    lookup.assert_awaited_with("owner", "project", credential_authority=metadata)
    source.assert_not_awaited()
    session.execute.assert_not_awaited()


async def test_realtime_fresh_gate_retains_original_ceiling_before_hold_and_provider_start(monkeypatch):
    from lumen.services.durable_runs import realtime

    metadata = reduced_authority()
    state, lookup = retained_admin_with_reduced_membership(monkeypatch, metadata)
    run = dispatch_run(id="run", user_id="owner", project_id="project", api_key_id=None, source="web",
        lease_owner="worker", last_seq=0, capability_snapshot={"credential_authority": metadata},
        pricing_snapshot={"bound_credits": "1"}, provider_started_at=None)
    segment = SimpleNamespace(status="prepared")
    session = Session(None, run=run, segment=segment)
    session.flush = AsyncMock()
    reservations = []
    session.add = reservations.append
    monkeypatch.setattr(realtime, "_factory", lambda: lambda: session)
    monkeypatch.setattr(realtime, "claim_realtime_run", AsyncMock(return_value=run))
    monkeypatch.setattr(realtime, "prepare_segment", AsyncMock(return_value=segment))
    monkeypatch.setattr(realtime, "_payload", lambda _: {"required_scopes": ["native:realtime:write"]})
    hold = AsyncMock()
    monkeypatch.setattr(realtime.credit, "reserve_call_credit_in_transaction", hold)
    monkeypatch.setattr(realtime, "append_event", AsyncMock())
    starts = []
    monkeypatch.setattr(realtime, "begin_segment_io", lambda value: starts.append(value))
    await realtime._start("run", owner="worker", user_id="owner", project_id="project")
    hold.assert_awaited_once()
    assert starts == [segment] and run.provider_started_at is not None
    assert len(reservations) == 1
    hold.reset_mock()
    starts.clear()
    reservations.clear()
    run.provider_started_at = None
    state.revoked = True
    with pytest.raises(DurableRunInputError, match="inference_authority_revoked"):
        await realtime._start("run", owner="worker", user_id="owner", project_id="project")
    lookup.assert_awaited_with("owner", "project", credential_authority=metadata)
    hold.assert_not_awaited()
    assert starts == [] and run.provider_started_at is None and segment.status == "prepared"
    assert reservations == []


@pytest.mark.parametrize("kind", ["image", "tts", "stt"])
@pytest.mark.parametrize("segment_state", ["prepared", "completed", "provider_started"])
async def test_finite_media_ceiling_fences_hold_but_not_committed_checkpoint(monkeypatch, kind, segment_state):
    from lumen.services.durable_runs import audio as durable_audio
    from lumen.services.durable_runs import images as durable_images
    from lumen.services.durable_runs import media

    module = durable_images if kind == "image" else durable_audio
    metadata = reduced_authority()
    state, lookup = retained_admin_with_reduced_membership(monkeypatch, metadata)
    scope = "native:images:write" if kind == "image" else "native:audio:write"
    run = dispatch_run(id="run", user_id="owner", project_id="project", api_key_id=None, source="web",
        run_kind=kind, model_name="synthetic", last_seq=0,
        capability_snapshot={"credential_authority": metadata}, pricing_snapshot={"bound_credits": "1"},
        provider_started_at=None)
    segment = SimpleNamespace(status=segment_state)
    session = Session(None, run=run, segment=segment)
    session.flush = AsyncMock()
    reservations = []
    session.add = reservations.append
    monkeypatch.setattr(module, "_factory", lambda: lambda: session)
    monkeypatch.setattr(media, "_require_owned_running_lease", lambda *_args: None)
    monkeypatch.setattr(module, "lock_media_run_for_io", AsyncMock(return_value=(run, None)))
    monkeypatch.setattr(module, "prepare_segment", AsyncMock(return_value=segment))
    monkeypatch.setattr("lumen.services.durable_runs.admission._lock_run_configurations", AsyncMock())
    monkeypatch.setattr(media, "_payload", lambda _: {"required_scopes": [scope]})
    monkeypatch.setattr(module, "append_event", AsyncMock())
    hold = AsyncMock()
    monkeypatch.setattr(module.credit, "reserve_call_credit_in_transaction", hold)
    starts = []
    monkeypatch.setattr(module, "begin_segment_io", lambda value: starts.append(value))

    async def start():
        if kind == "image":
            return await module._image_segment_start("run", owner="worker", bound=Decimal("1"))
        return await module._start("run", owner="worker", bound=Decimal("1"), kind=kind)

    if segment_state == "prepared":
        assert await start() == "started"
        hold.assert_awaited_once()
        assert starts == [segment] and len(reservations) == 1
        hold.reset_mock()
        starts.clear()
        reservations.clear()
        run.provider_started_at = None
        state.revoked = True
        with pytest.raises(media.MediaAuthorizationRevoked):
            await start()
        lookup.assert_awaited_with("owner", "project", credential_authority=metadata)
    else:
        state.revoked = True
        assert await start() == ("completed" if segment_state == "completed" else "unknown")
        lookup.assert_not_awaited()
    hold.assert_not_awaited()
    assert starts == [] and reservations == [] and run.provider_started_at is None
    assert segment.status == segment_state


@pytest.mark.parametrize("segment_state", ["prepared", "completed", "provider_started"])
async def test_api_generation_segment_keeps_ceiling_before_hold_without_reauthorizing_replay(monkeypatch, segment_state):
    from lumen.services.durable_runs import api_completion

    metadata = reduced_authority()
    state, lookup = retained_admin_with_reduced_membership(monkeypatch, metadata)
    run = dispatch_run(id="run", user_id="owner", project_id="project", api_key_id=None, batch_id="batch",
        model_name="synthetic", last_seq=0, provider_started_at=None,
        capability_snapshot={"credential_authority": metadata})
    segment = SimpleNamespace(status=segment_state)
    session = Session(run, segment=segment)
    session.scalar = AsyncMock(return_value="batch")
    session.flush = AsyncMock()
    reservations = []
    session.add = reservations.append
    monkeypatch.setattr(api_completion, "_factory", lambda: lambda: session)
    monkeypatch.setattr(api_completion, "_require_owned_running_lease", lambda *_args: None)
    monkeypatch.setattr(api_completion.worker_routing, "lock_open_batch", AsyncMock(return_value=True))
    monkeypatch.setattr(api_completion, "prepare_segment", AsyncMock(return_value=segment))
    monkeypatch.setattr("lumen.services.durable_runs.admission._lock_run_configurations", AsyncMock())
    monkeypatch.setattr(api_completion, "append_event", AsyncMock())
    hold = AsyncMock()
    monkeypatch.setattr(api_completion.credit, "reserve_call_credit_in_transaction", hold)
    starts = []
    monkeypatch.setattr(api_completion, "begin_segment_io", lambda value: starts.append(value))

    async def start():
        return await api_completion._segment_start("run", owner="worker", operation="chat.completions",
            required_scopes=("compat:completions:write",), bound=Decimal("1"))

    if segment_state == "prepared":
        assert await start() == "started"
        hold.assert_awaited_once()
        assert starts == [segment] and len(reservations) == 1
        hold.reset_mock()
        starts.clear()
        reservations.clear()
        run.provider_started_at = None
        state.revoked = True
        with pytest.raises(api_key_store.ApiKeyForbidden):
            await start()
        lookup.assert_awaited_with("owner", "project", credential_authority=metadata)
    else:
        state.revoked = True
        assert await start() == ("completed" if segment_state == "completed" else "unknown")
        lookup.assert_not_awaited()
    hold.assert_not_awaited()
    assert starts == [] and reservations == [] and run.provider_started_at is None
    assert segment.status == segment_state


@pytest.mark.parametrize("model_name", [
    "perplexity/perplexity/sonar", "perplexity/perplexity/sonar-pro",
    "perplexity/perplexity/sonar-reasoning", "perplexity/perplexity/sonar-reasoning-pro",
    "perplexity/perplexity/sonar-deep-research",
])
@pytest.mark.parametrize("search_override", [None, False, True])
def test_real_catalog_sonar_route_retains_intrinsic_search_scope(search_override, model_name):
    from lumen.models.chat_db import LlmModel
    from lumen.services.providers import routing

    credential = SimpleNamespace(
        id=93, account_id=92, name="fixture-key", auth_mode="api_key", generation=0,
        is_active=True, priority=0, weight=1, allowed_model_ids=None, allowed_capabilities=None,
        encrypted_api_key="fixture-ciphertext", api_key_env=None, subscription_status="configured",
    )
    account = SimpleNamespace(
        id=92, provider_id=91, name="fixture-account", credentials=[credential], is_active=True,
        priority=0, weight=1, allowed_model_ids=None, allowed_capabilities=None, quota_group=None,
    )
    provider = SimpleNamespace(
        id=91, name="catalog-sonar", provider_type="perplexity", api_provider="perplexity",
        api_base=None, auth_mode="api_key", is_active=True, margin_multiplier=Decimal(1),
        selection_policy="priority", selected_credential_id=None, accounts=[account],
    )
    model = LlmModel(
        id=94, provider_id=91, model_name=model_name, model_kind="text",
        input_price=Decimal("0.000001"), output_price=Decimal("0.000002"),
        is_active=True, capabilities=None if search_override is None else {"web_search": search_override},
        capability_source=None if search_override is None else "override",
    )
    resolved = routing._resolved_model(model, provider)
    assert resolved["price_source"] == "manual"
    assert resolved["capabilities"]["web_search_required"] is True
    assert resolved["capabilities"]["feature_gates"]["web_search"]["available"] is False
    assert inference_authority.model_required_scopes(resolved) == ("native:tools:execute",)
    assert inference_authority.completion_scopes({}, resolved=resolved) == (
        "compat:completions:write", "native:tools:execute",
    )
    features = ChatFeatureOptions(memory=False, tool_policy=ToolPolicy(mode="none"))
    admission = dict(parts=[], execution_mode="chat", skill_ids=[], plugin_tool_snapshots=[],
                     plugin_skill_snapshots=[], agent=None, extension_selection={"tools": [], "mcp": []},
                     resolved=resolved)
    with pytest.raises(HTTPException) as denied:
        chat_admission._require_native_admission_scopes(principal(key=True), features, **admission)
    assert denied.value.status_code == 403
    chat_admission._require_native_admission_scopes(
        principal(key=True, scopes=("native:runs:write", "native:tools:execute")), features, **admission,
    )


@pytest.mark.asyncio
async def test_expired_media_approval_rereads_authority_but_revocation_fails_at_once(monkeypatch):
    from lumen.services.durable_runs import media as media_runs

    approvals = []

    async def prepare(_factory, _run_id, *, owner, segment_id):
        approval = inference_authority.DispatchApproval(("run",), (), expires_at=0 if not approvals else 10**12)
        approvals.append(approval)
        return approval

    monkeypatch.setattr(media_runs, "prepare_media_dispatch", prepare)

    async def locked_start(approval):
        media_runs.require_media_dispatch_fresh(approval)  # the first approval aged out during lock waits
        return "started"

    assert await media_runs.with_fresh_media_dispatch(None, "run", owner="w", segment_id="image:1", operation=locked_start) == "started"
    assert len(approvals) == 2

    approvals.clear()
    monkeypatch.setattr(media_runs, "prepare_media_dispatch", AsyncMock(return_value=inference_authority.DispatchApproval(("run",), (), expires_at=0)))
    with pytest.raises(media_runs.MediaDispatchStale):
        await media_runs.with_fresh_media_dispatch(None, "run", owner="w", segment_id="image:1", operation=locked_start)
    assert media_runs.prepare_media_dispatch.await_count == media_runs._DISPATCH_ATTEMPTS

    revoked = AsyncMock(side_effect=media_runs.MediaAuthorizationRevoked("media credential is no longer authorized"))
    monkeypatch.setattr(media_runs, "prepare_media_dispatch", AsyncMock(return_value=None))
    with pytest.raises(media_runs.MediaAuthorizationRevoked) as raised:
        await media_runs.with_fresh_media_dispatch(None, "run", owner="w", segment_id="image:1", operation=revoked)
    assert not isinstance(raised.value, media_runs.MediaDispatchStale)
    revoked.assert_awaited_once()
