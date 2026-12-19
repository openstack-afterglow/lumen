"""빌트인 AI 채팅 관리자 통계 라우터 테스트.

DB 없이 stats 서비스를 monkeypatch 하여 라우터 계약만 검증:
- require_admin 게이트(비관리자 403)
- range 정규화(미지원 값 → all), project_id 전달
- 응답 묶음(overview/by_model/monthly/by_user/projects) 구조
- 사용자 페이지네이션 엔드포인트
"""

from types import SimpleNamespace

import pytest

from lumen import auth
from lumen.services import admin_usage, credit
from lumen.services import stats as stats_service

_URL = "/api/v1/chat/admin/stats"


class TestAdminGate:
    async def test_stats_forbidden_for_non_admin(self, non_admin_client):
        resp = await non_admin_client.get(_URL)
        assert resp.status_code == 403

    async def test_stats_users_forbidden_for_non_admin(self, non_admin_client):
        resp = await non_admin_client.get(f"{_URL}/users")
        assert resp.status_code == 403


class TestStatsBundle:
    async def test_bundle_shape_and_range_normalization(self, admin_client, monkeypatch):
        captured = {}

        async def fake_overview(rng, pid):
            captured["overview"] = (rng, pid)
            return {"total_tokens": 42, "active_users": 3}

        async def fake_by_model(rng, pid):
            return [{"model_name": "gpt-4o", "total_tokens": 42}]

        async def fake_monthly(rng, pid):
            return [{"month": "2026-07", "ts": 1, "total_tokens": 42}]

        async def fake_by_user(rng, pid, limit=20, offset=0):
            captured["by_user_limit"] = limit
            return [{"user_id": "u1", "total_tokens": 42}]

        async def fake_projects(rng):
            return ["p1", "p2"]

        monkeypatch.setattr(stats_service, "overview", fake_overview)
        monkeypatch.setattr(stats_service, "by_model", fake_by_model)
        monkeypatch.setattr(stats_service, "monthly", fake_monthly)
        monkeypatch.setattr(stats_service, "by_user", fake_by_user)
        monkeypatch.setattr(stats_service, "projects_with_usage", fake_projects)

        # 미지원 range 는 'all' 로 정규화되어야 함
        resp = await admin_client.get(f"{_URL}?range=bogus&project_id=p1&user_limit=5")
        assert resp.status_code == 200
        body = resp.json()
        assert body["range"] == "all"
        assert body["project_id"] == "p1"
        assert captured["overview"] == ("all", "p1")
        assert captured["by_user_limit"] == 5
        assert body["overview"]["total_tokens"] == 42
        assert body["by_model"][0]["model_name"] == "gpt-4o"
        assert body["monthly"][0]["month"] == "2026-07"
        assert body["by_user"][0]["user_id"] == "u1"
        assert body["projects"] == [{"id": "p1", "name": None}, {"id": "p2", "name": None}]

    async def test_valid_range_preserved(self, admin_client, monkeypatch):
        captured = {}

        async def fake_overview(rng, pid):
            captured["rng"] = rng
            return {}

        async def _empty(*_args, **_kwargs):
            return []

        monkeypatch.setattr(stats_service, "overview", fake_overview)
        monkeypatch.setattr(stats_service, "by_model", _empty)
        monkeypatch.setattr(stats_service, "monthly", _empty)
        monkeypatch.setattr(stats_service, "by_user", _empty)
        monkeypatch.setattr(stats_service, "projects_with_usage", _empty)

        resp = await admin_client.get(f"{_URL}?range=30d")
        assert resp.status_code == 200
        assert captured["rng"] == "30d"

    async def test_bundle_names_users_and_projects_with_the_service_identity(self, admin_client, monkeypatch):
        async def _empty(*_args, **_kwargs):
            return []

        async def users(*_args, **_kwargs):
            return [{"user_id": "u1", "total_tokens": 42}]

        async def projects(*_args, **_kwargs):
            return ["p1", "p2"]

        for name in ("overview", "by_model", "monthly", "timeseries", "by_api_key"):
            monkeypatch.setattr(stats_service, name, _empty)
        monkeypatch.setattr(stats_service, "by_user", users)
        monkeypatch.setattr(stats_service, "projects_with_usage", projects)

        def get_project(project_id):
            if project_id == "p2":
                raise RuntimeError("keystone timeout")
            return SimpleNamespace(id=project_id, name="개발 프로젝트")

        ks = SimpleNamespace(
            users=SimpleNamespace(get=lambda user_id: SimpleNamespace(id=user_id, name="홍길동", email=None, domain_id=None)),
            domains=SimpleNamespace(get=lambda domain_id: SimpleNamespace(id=domain_id, name="d")),
            projects=SimpleNamespace(get=get_project),
        )
        monkeypatch.setattr(auth, "_get_admin_ks_client", lambda: ks)

        response = await admin_client.get(_URL)

        # The caller's token is not allowed to list users or projects, so names come one by one.
        assert response.status_code == 200
        assert response.json()["by_user"][0]["user_name"] == "홍길동"
        assert response.json()["projects"] == [{"id": "p1", "name": "개발 프로젝트"}, {"id": "p2", "name": None}]

    async def test_user_limit_zero_skips_the_per_user_aggregate(self, admin_client, monkeypatch):
        calls = []

        async def _empty(*_args, **_kwargs):
            return []

        async def users(*_args, **_kwargs):
            calls.append("by_user")
            return []

        for name in ("overview", "by_model", "monthly", "timeseries", "by_api_key", "projects_with_usage"):
            monkeypatch.setattr(stats_service, name, _empty)
        monkeypatch.setattr(stats_service, "by_user", users)

        response = await admin_client.get(f"{_URL}?user_limit=0")

        assert response.status_code == 200 and response.json()["by_user"] == [] and calls == []


class TestStatsUsers:
    async def test_users_pagination(self, admin_client, monkeypatch):
        captured = {}

        async def fake_by_user(rng, pid, limit=20, offset=0):
            captured.update({"rng": rng, "pid": pid, "limit": limit, "offset": offset})
            return [{"user_id": "u1"}]

        monkeypatch.setattr(stats_service, "by_user", fake_by_user)
        resp = await admin_client.get(f"{_URL}/users?range=90d&project_id=p9&limit=50&offset=100")
        assert resp.status_code == 200
        assert resp.json()["users"][0]["user_id"] == "u1"
        assert captured == {"rng": "90d", "pid": "p9", "limit": 50, "offset": 100}

    async def test_user_detail_forwards_period_source_and_cursor(
        self,
        admin_client,
        monkeypatch,
    ):
        captured = {}

        async def fake_detail(user_id, *, range_key, source, before_id, limit):
            captured.update(
                user_id=user_id,
                range_key=range_key,
                source=source,
                before_id=before_id,
                limit=limit,
            )
            return {
                "user_id": user_id,
                "range": range_key,
                "period_start": None,
                "period_end": "2026-09-11T00:00:00+00:00",
                "overview": {"total_tokens": 3},
                "by_model": [{"model_name": "gpt-5", "total_tokens": 3}],
                "by_source": [{"source": source, "total_tokens": 3}],
                "records": [
                    {
                        "id": 9,
                        "created_at": "2026-09-11T00:00:00+00:00",
                        "model_name": "gpt-5",
                        "provider": "openai",
                        "prompt_tokens": 2,
                        "completion_tokens": 1,
                        "total_tokens": 3,
                        "credited_cost": "1.5",
                        "raw_cost": "0.0015",
                        "source": source,
                        "api_key_id": None,
                        "conversation_id": None,
                        "run_id": None,
                        "pricing_status": "priced",
                    }
                ],
                "next_before_id": 8,
            }

        monkeypatch.setattr(stats_service, "user_detail", fake_detail)
        response = await admin_client.get(f"{_URL}/users/u1?range=7d&source=api&before_id=10&limit=25")

        assert response.status_code == 200
        assert response.json()["records"][0]["raw_cost"] == "0.0015"
        assert captured == {
            "user_id": "u1",
            "range_key": "7d",
            "source": "api",
            "before_id": 10,
            "limit": 25,
        }

    async def test_user_detail_forbidden_for_non_admin(self, non_admin_client):
        response = await non_admin_client.get(f"{_URL}/users/u1")
        assert response.status_code == 403


class TestAccessPathStats:
    async def test_bundle_includes_timeseries_and_by_api_key(self, admin_client, monkeypatch):
        captured = {}

        async def _empty(*a, **k):
            return []

        async def fake_ts(bucket, rng, pid, *, model_name=None):
            captured["bucket"] = bucket
            return [{"bucket": "2026-07-21 10:00:00", "source": "api", "total_tokens": 5}]

        async def fake_keys(rng, pid):
            return [{"api_key_id": 1, "name": "k", "total_tokens": 5}]

        for name in ("overview", "by_model", "monthly", "by_user", "projects_with_usage"):
            monkeypatch.setattr(stats_service, name, _empty)
        monkeypatch.setattr(stats_service, "timeseries", fake_ts)
        monkeypatch.setattr(stats_service, "by_api_key", fake_keys)

        resp = await admin_client.get(f"{_URL}?bucket=hour")
        assert resp.status_code == 200
        body = resp.json()
        assert body["bucket"] == "hour" and captured["bucket"] == "hour"
        assert body["timeseries"][0]["source"] == "api"
        assert body["by_api_key"][0]["api_key_id"] == 1

    async def test_timeseries_endpoint(self, admin_client, monkeypatch):
        async def fake_ts(bucket, rng, pid, *, model_name=None):
            return [{"bucket": "2026-07-21", "source": "web", "total_tokens": 9}]

        monkeypatch.setattr(stats_service, "timeseries", fake_ts)
        resp = await admin_client.get(f"{_URL}/timeseries?bucket=day&range=30d")
        assert resp.status_code == 200 and resp.json()["series"][0]["source"] == "web"

    async def test_timeseries_model_filter(self, admin_client, monkeypatch):
        captured = {}

        async def fake_ts(bucket, rng, pid, *, model_name=None):
            captured.update({"bucket": bucket, "model_name": model_name})
            return []

        monkeypatch.setattr(stats_service, "timeseries", fake_ts)
        resp = await admin_client.get(f"{_URL}/timeseries?bucket=hour&model_name=gpt-5.4")
        assert resp.status_code == 200
        assert captured == {"bucket": "hour", "model_name": "gpt-5.4"}

    @pytest.mark.parametrize("bucket", ["5m", "15m"])
    async def test_timeseries_fine_bucket(self, admin_client, monkeypatch, bucket):
        captured = {}

        async def fake_ts(actual_bucket, rng, pid, *, model_name=None):
            captured["bucket"] = actual_bucket
            return []

        monkeypatch.setattr(stats_service, "timeseries", fake_ts)
        resp = await admin_client.get(f"{_URL}/timeseries?bucket={bucket}")
        assert resp.status_code == 200
        assert captured["bucket"] == bucket

    async def test_timeseries_forbidden_for_non_admin(self, non_admin_client):
        assert (await non_admin_client.get(f"{_URL}/timeseries")).status_code == 403


class TestAdminUsageViews:
    async def test_usage_views_forbidden_for_non_admin(self, non_admin_client):
        assert (await non_admin_client.get(f"{_URL}/user-usage")).status_code == 403
        assert (await non_admin_client.get(f"{_URL}/domain-usage")).status_code == 403

    async def test_user_usage_needs_no_filter_and_identifies_people_and_service_keys(self, admin_client, monkeypatch):
        from keystoneauth1.exceptions import http as ks_http

        captured = {}

        async def fake_user_usage(**kwargs):
            captured.update(kwargs)
            return {
                "items": [
                    {"user_id": "u1", "kind": "user", "service_key": None},
                    {"user_id": "gone", "kind": "user", "service_key": None},
                    {"user_id": "flaky", "kind": "user", "service_key": None},
                    {"user_id": "lumen:key:7", "kind": "service_key",
                     "service_key": {"api_key_id": 7, "name": "nightly batch"}},
                    {"user_id": "lumen:key:8", "kind": "service_key", "service_key": {"api_key_id": 8, "name": None}},
                ],
            }

        def get_user(user_id):
            if user_id == "u1":
                return SimpleNamespace(id="u1", name="홍길동", email="hong@example.test", domain_id="d1", enabled=True)
            if user_id == "gone":
                raise ks_http.NotFound()
            raise RuntimeError("keystone timeout")

        ks = SimpleNamespace(
            users=SimpleNamespace(get=get_user),
            domains=SimpleNamespace(get=lambda domain_id: SimpleNamespace(id=domain_id, name="Research lab")),
        )
        monkeypatch.setattr(admin_usage, "user_usage", fake_user_usage)
        monkeypatch.setattr(auth, "_get_admin_ks_client", lambda: ks)

        response = await admin_client.get(f"{_URL}/user-usage")

        assert response.status_code == 200
        assert captured == {"period": "month", "domain_id": None, "sort": "cost", "limit": 25, "offset": 0}
        items = {item["user_id"]: item for item in response.json()["items"]}
        assert {key: items["u1"][key] for key in (
            "identity_status", "user_name", "user_email", "user_domain_id", "user_domain_name", "user_enabled"
        )} == {
            "identity_status": "resolved", "user_name": "홍길동", "user_email": "hong@example.test",
            "user_domain_id": "d1", "user_domain_name": "Research lab", "user_enabled": True,
        }
        # A Keystone 404 is a deleted user; any other failure must not be reported as deleted.
        assert items["gone"]["identity_status"] == "not_found" and items["gone"]["user_name"] is None
        assert items["flaky"]["identity_status"] == "unavailable" and items["flaky"]["user_email"] is None
        assert items["lumen:key:7"]["user_name"] == "nightly batch"
        assert items["lumen:key:8"]["user_name"] is None

    async def test_identity_client_failure_leaves_rows_unresolved_not_failed(self, admin_client, monkeypatch):
        async def fake_user_usage(**_kwargs):
            return {"items": [{"user_id": "u1", "kind": "user", "service_key": None}]}

        def broken():
            raise RuntimeError("keystone down")

        monkeypatch.setattr(admin_usage, "user_usage", fake_user_usage)
        monkeypatch.setattr(auth, "_get_admin_ks_client", broken)

        response = await admin_client.get(f"{_URL}/user-usage")

        assert response.status_code == 200
        assert response.json()["items"][0]["identity_status"] == "unavailable"

    async def test_user_usage_forwards_filters_and_rejects_unknown_choices(self, admin_client, monkeypatch):
        captured = {}

        async def fake_user_usage(**kwargs):
            captured.update(kwargs)
            return {"items": []}

        monkeypatch.setattr(admin_usage, "user_usage", fake_user_usage)

        ok = await admin_client.get(f"{_URL}/user-usage?period=30d&domain_id=d1&sort=tokens&limit=100&offset=50")
        assert ok.status_code == 200
        assert captured == {"period": "30d", "domain_id": "d1", "sort": "tokens", "limit": 100, "offset": 50}
        for query in ("period=all", "sort=name", "limit=101", "limit=0", "offset=-1", "domain_id="):
            assert (await admin_client.get(f"{_URL}/user-usage?{query}")).status_code == 422

    async def test_storage_failure_is_503_not_an_empty_list(self, admin_client, monkeypatch):
        async def down(**_kwargs):
            raise credit.ChatStorageUnavailable("down")

        monkeypatch.setattr(admin_usage, "user_usage", down)
        monkeypatch.setattr(admin_usage, "domain_usage", down)

        assert (await admin_client.get(f"{_URL}/user-usage")).status_code == 503
        assert (await admin_client.get(f"{_URL}/domain-usage")).status_code == 503

    async def test_domain_usage_forwards_period(self, admin_client, monkeypatch):
        captured = {}

        async def fake_domain_usage(**kwargs):
            captured.update(kwargs)
            return {"period": "7d", "items": []}

        monkeypatch.setattr(admin_usage, "domain_usage", fake_domain_usage)

        assert (await admin_client.get(f"{_URL}/domain-usage?period=7d")).json() == {"period": "7d", "items": []}
        assert captured == {"period": "7d"}
        assert (await admin_client.get(f"{_URL}/domain-usage?period=1y")).status_code == 422
