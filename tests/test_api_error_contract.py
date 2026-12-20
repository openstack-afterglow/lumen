"""Native API error contract.

- Storage 503 bodies and logs never echo arbitrary exception text; fixed messages are kept.
- OpenAPI documents the error statuses the two routes really return.
"""

import logging

import pytest
from fastapi import HTTPException

from lumen.api import agent_runtime, memory, public_errors
from lumen.api import models as admin_models
from lumen.main import app
from lumen.services import memory_store as ms
from lumen.services.providers import errors
from lumen.services.providers import repository as ps

_PROVIDERS_URL = "/api/v1/chat/admin/providers"
_MEMORIES_URL = "/api/v1/chat/memories"
_DSN = "mysql://lumen:s3cr3t-pw@db.internal:3306/lumen"
_LEAKY = f"(pymysql.err.OperationalError) (2003, connection refused) [engine: {_DSN}]"
_FRAGMENTS = (_DSN, "s3cr3t-pw", "db.internal", "pymysql", "OperationalError")
_ERROR_REF = {"$ref": "#/components/schemas/ErrorDetailResponse"}


def _assert_no_leak(text: str) -> None:
    for fragment in _FRAGMENTS:
        assert fragment not in text


class TestStorageDetail:
    @pytest.mark.parametrize("message", sorted(public_errors._PUBLIC_STORAGE_DETAILS))
    def test_fixed_messages_are_kept(self, message):
        assert public_errors.storage_unavailable_detail(RuntimeError(message), surface="test") == message

    @pytest.mark.parametrize("message", [_LEAKY, "", "chat DB 오류: " + _DSN, "DB down"])
    def test_other_text_becomes_generic_detail(self, message, caplog):
        with caplog.at_level(logging.WARNING, logger=public_errors.__name__):
            detail = public_errors.storage_unavailable_detail(RuntimeError(message), surface="test")

        assert detail == public_errors.STORAGE_UNAVAILABLE_DETAIL
        _assert_no_leak(caplog.text)

    def test_log_names_class_and_location_without_message(self, caplog):
        try:
            try:
                raise ConnectionError(_LEAKY)
            except ConnectionError as cause:
                raise errors.ChatStorageUnavailable(_LEAKY) from cause
        except errors.ChatStorageUnavailable as exc:
            with caplog.at_level(logging.WARNING, logger=public_errors.__name__):
                public_errors.storage_unavailable_detail(exc, surface="admin_models")

        assert "surface=admin_models public_detail=generic" in caplog.text
        assert "ChatStorageUnavailable@test_api_error_contract.py:" in caplog.text
        assert "ConnectionError@test_api_error_contract.py:" in caplog.text
        assert _DSN not in caplog.text
        assert "s3cr3t-pw" not in caplog.text

    def test_mappers_keep_status_and_hide_text(self):
        for mapped in (
            admin_models._map_storage(errors.ChatStorageUnavailable(_LEAKY)),
            memory._map_error(ms.ChatStorageUnavailable(_LEAKY)),
        ):
            assert isinstance(mapped, HTTPException)
            assert mapped.status_code == 503
            assert mapped.detail == public_errors.STORAGE_UNAVAILABLE_DETAIL

    def test_memory_mapper_keeps_other_statuses(self):
        assert memory._map_error(ms.MemoryNotFound("memory_not_found")).status_code == 404
        assert memory._map_error(ms.MemoryForbidden("vault_domain_unavailable")).status_code == 403
        assert memory._map_error(ms.MemoryValidationError("secret_detected")).status_code == 422
        assert memory._map_error(ms.MemoryValidationError("bad scope")).status_code == 400


class TestProviderRoutes:
    async def test_list_storage_503_hides_exception_text(self, admin_client, monkeypatch, caplog):
        async def fake_list():
            raise errors.ChatStorageUnavailable(_LEAKY)

        monkeypatch.setattr(ps, "list_providers", fake_list)
        with caplog.at_level(logging.WARNING, logger=public_errors.__name__):
            resp = await admin_client.get(_PROVIDERS_URL)

        assert resp.status_code == 503
        assert resp.json() == {"detail": public_errors.STORAGE_UNAVAILABLE_DETAIL}
        _assert_no_leak(resp.text)
        _assert_no_leak(caplog.text)

    async def test_create_storage_503_hides_exception_text(self, admin_client, monkeypatch):
        async def fake_create(**_kwargs):
            raise errors.ChatStorageUnavailable(_LEAKY)

        monkeypatch.setattr(ps, "create_provider", fake_create)
        resp = await admin_client.post(_PROVIDERS_URL, json={"name": "openai"})

        assert resp.status_code == 503
        assert resp.json() == {"detail": public_errors.STORAGE_UNAVAILABLE_DETAIL}
        _assert_no_leak(resp.text)

    async def test_create_storage_503_keeps_fixed_message(self, admin_client, monkeypatch):
        async def fake_create(**_kwargs):
            raise errors.ChatStorageUnavailable("chat DB 오류")

        monkeypatch.setattr(ps, "create_provider", fake_create)
        resp = await admin_client.post(_PROVIDERS_URL, json={"name": "openai"})

        assert resp.status_code == 503
        assert resp.json() == {"detail": "chat DB 오류"}

    async def test_create_validation_error_stays_400(self, admin_client, monkeypatch):
        async def fake_create(**_kwargs):
            raise errors.ProviderValidationError("중복")

        monkeypatch.setattr(ps, "create_provider", fake_create)
        resp = await admin_client.post(_PROVIDERS_URL, json={"name": "dup"})

        assert resp.status_code == 400
        assert resp.json() == {"detail": "중복"}


class TestMemoryRoutes:
    async def test_create_storage_503_hides_exception_text(self, client, monkeypatch, caplog):
        async def fake_create(**_kwargs):
            raise ms.ChatStorageUnavailable(_LEAKY)

        monkeypatch.setattr(ms, "create_memory", fake_create)
        with caplog.at_level(logging.WARNING, logger=public_errors.__name__):
            resp = await client.post(_MEMORIES_URL, json={"content": "다크모드 선호"})

        assert resp.status_code == 503
        assert resp.json() == {"detail": public_errors.STORAGE_UNAVAILABLE_DETAIL}
        _assert_no_leak(resp.text)
        _assert_no_leak(caplog.text)

    async def test_create_storage_503_keeps_fixed_message(self, client, monkeypatch):
        async def fake_create(**_kwargs):
            raise ms.ChatStorageUnavailable("chat DB 가 구성되지 않았습니다")

        monkeypatch.setattr(ms, "create_memory", fake_create)
        resp = await client.post(_MEMORIES_URL, json={"content": "다크모드 선호"})

        assert resp.status_code == 503
        assert resp.json() == {"detail": "chat DB 가 구성되지 않았습니다"}


class _NoRun:
    def scalar_one_or_none(self):
        return None


class _EmptySession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, _statement):
        return _NoRun()


class TestRunChildrenRoute:
    async def test_unknown_or_foreign_run_is_404(self, client, monkeypatch):
        monkeypatch.setattr(agent_runtime, "get_session_factory", lambda: _EmptySession)
        monkeypatch.setattr(agent_runtime, "is_db_available", lambda: True)

        resp = await client.get("/api/v1/chat/runs/run-missing/children")

        assert resp.status_code == 404
        assert resp.json() == {"detail": "chat run was not found"}

    async def test_storage_unavailable_is_503(self, client, monkeypatch):
        monkeypatch.setattr(agent_runtime, "get_session_factory", lambda: None)

        resp = await client.get("/api/v1/chat/runs/run-missing/children")

        assert resp.status_code == 503
        assert resp.json() == {"detail": "chat storage is unavailable"}


class TestOpenAPIErrorStatuses:
    def test_create_provider_documents_400_and_503(self):
        schema = app.openapi()
        responses = schema["paths"]["/v1/admin/providers"]["post"]["responses"]

        assert set(responses) == {"201", "400", "422", "503"}
        for status in ("400", "503"):
            assert responses[status]["content"]["application/json"]["schema"] == _ERROR_REF
        assert responses["201"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ProviderResponse"
        }

    def test_run_children_documents_404_and_503(self):
        schema = app.openapi()
        responses = schema["paths"]["/v1/runs/{run_id}/children"]["get"]["responses"]

        assert set(responses) == {"200", "404", "422", "503"}
        for status in ("404", "503"):
            assert responses[status]["content"]["application/json"]["schema"] == _ERROR_REF

    def test_error_body_schema_is_detail_string(self):
        body = app.openapi()["components"]["schemas"]["ErrorDetailResponse"]

        assert body["required"] == ["detail"]
        assert body["properties"]["detail"]["type"] == "string"
