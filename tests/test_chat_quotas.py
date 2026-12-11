from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from lumen.models.chat_db import ChatUsageLog, UserWallet
from lumen.services import credit


async def test_admin_quota_routes_require_admin(non_admin_client):
    response = await non_admin_client.get("/v1/admin/quotas")
    assert response.status_code == 403
    assert response.json()["detail"] == "관리자 권한이 필요합니다"

    response = await non_admin_client.put(
        "/v1/admin/quotas/u1",
        json={"monthly_credit_limit": "5000", "weekly_credit_limit": None},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "관리자 권한이 필요합니다"

    response = await non_admin_client.put(
        "/v1/admin/quotas/defaults",
        json={"monthly_credit_limit": "10000"},
    )
    assert response.status_code == 403

    response = await non_admin_client.delete("/v1/admin/quotas/u1")
    assert response.status_code == 403


async def test_admin_can_set_nullable_weekly_quota(admin_client, monkeypatch):
    captured = {}

    async def fake_set_user_quota(
        user_id,
        *,
        monthly_credit_limit,
        weekly_credit_limit,
    ):
        captured.update(
            user_id=user_id,
            monthly_credit_limit=monthly_credit_limit,
            weekly_credit_limit=weekly_credit_limit,
        )
        return {
            "user_id": user_id,
            "project_id": None,
            "monthly_credit_limit": "5000",
            "weekly_credit_limit": None,
            "month_credited_cost": "0",
            "week_credited_cost": "0",
            "is_active": True,
            "updated_at": None,
        }

    monkeypatch.setattr(credit, "set_user_quota", fake_set_user_quota)
    response = await admin_client.put(
        "/v1/admin/quotas/u1",
        json={"monthly_credit_limit": "5000", "weekly_credit_limit": None},
    )

    assert response.status_code == 200
    assert captured == {
        "user_id": "u1",
        "monthly_credit_limit": Decimal("5000"),
        "weekly_credit_limit": None,
    }


async def test_admin_can_update_default_and_reset_user(admin_client, monkeypatch):
    captured = {}

    async def fake_default(monthly_credit_limit):
        captured["default"] = monthly_credit_limit
        return {"default_monthly_credit_limit": "7500"}

    async def fake_reset(user_id):
        captured["reset"] = user_id
        return {
            "user_id": user_id,
            "project_id": None,
            "monthly_credit_limit": "7500",
            "weekly_credit_limit": "7500",
            "configured_monthly_credit_limit": None,
            "configured_weekly_credit_limit": None,
            "monthly_limit_source": "default",
            "weekly_limit_source": "default",
            "weekly_bound_by_monthly": True,
            "month_credited_cost": "0",
            "week_credited_cost": "0",
            "is_active": True,
            "updated_at": None,
        }

    monkeypatch.setattr(credit, "set_default_monthly_quota", fake_default)
    monkeypatch.setattr(credit, "reset_user_quota", fake_reset)

    response = await admin_client.put(
        "/v1/admin/quotas/defaults",
        json={"monthly_credit_limit": "7500"},
    )
    assert response.status_code == 200
    assert captured["default"] == Decimal("7500")

    response = await admin_client.delete("/v1/admin/quotas/u1")
    assert response.status_code == 200
    assert captured["reset"] == "u1"
    assert response.json()["monthly_limit_source"] == "default"


async def test_admin_rejects_weekly_limit_above_monthly(admin_client, monkeypatch):
    async def fake_set(*_args, **_kwargs):
        raise credit.QuotaLimitConflict("주간 한도는 월 한도를 초과할 수 없습니다")

    monkeypatch.setattr(credit, "set_user_quota", fake_set)
    response = await admin_client.put(
        "/v1/admin/quotas/u1",
        json={"monthly_credit_limit": "100", "weekly_credit_limit": "101"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "주간 한도는 월 한도를 초과할 수 없습니다"


async def test_admin_quota_rejects_zero_limit(admin_client):
    response = await admin_client.put(
        "/v1/admin/quotas/u1",
        json={"monthly_credit_limit": "0", "weekly_credit_limit": None},
    )
    assert response.status_code == 422


async def test_set_user_quota_creates_wallet_and_represents_unlimited_weekly(monkeypatch):
    class ScalarResult:
        def __init__(self, value=Decimal("0")):
            self.value = value

        def scalar_one(self):
            return self.value

        def all(self):
            return []

    class FakeSession:
        def __init__(self):
            self.policy = None
            self.wallet = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return False

        def begin(self):
            return self

        async def get(self, model, user_id):
            if model == credit.ChatQuotaPolicy:
                return self.policy
            return self.wallet

        def add(self, wallet):
            self.wallet = wallet

        async def flush(self):
            return None

        async def execute(self, stmt):
            if getattr(stmt, "is_insert", False):
                # The no-op upsert that creates the missing wallet row (user_id is the primary key).
                params = stmt.compile().params
                self.wallet = self.wallet or credit.UserWallet(
                    user_id=params["user_id"], project_id=params["project_id"], max_quota_monthly=None,
                    max_quota_weekly=None, used_quota_this_month=Decimal("0"), reserved_credits=Decimal("0"),
                    is_active=True)
                return ScalarResult()
            if str(stmt).startswith("SELECT user_wallets"):
                return ScalarResult(self.wallet)  # the locking re-read of the created row
            return ScalarResult()

    session = FakeSession()
    monkeypatch.setattr(credit, "is_db_available", lambda: True)
    monkeypatch.setattr(credit, "get_session_factory", lambda: lambda: session)
    monkeypatch.setattr(
        "lumen.services.quota_policy.get_settings",
        lambda: type(
            "Settings",
            (),
            {"chat_default_monthly_quota": 100000},
        )(),
    )

    result = await credit.set_user_quota(
        "u1",
        monthly_credit_limit=Decimal("5000"),
        weekly_credit_limit=None,
    )

    assert session.wallet is not None
    assert session.wallet.max_quota_monthly == Decimal("5000")
    assert session.wallet.max_quota_weekly == Decimal("0")
    assert result["weekly_credit_limit"] is None
    assert result["configured_weekly_credit_limit"] is None
    assert result["weekly_limit_source"] == "user"
    assert result["weekly_bound_by_monthly"] is True


class _SyncBackedSession:
    """Run the real quota SQL against SQLite; only ``execute`` is awaited by the code under test."""

    def __init__(self, sync):
        self.sync = sync

    async def execute(self, statement):
        return self.sync.execute(statement)


async def test_quota_usage_is_split_by_payer_and_excludes_system_and_old_rows():
    engine = create_engine("sqlite:///:memory:")
    ChatUsageLog.__table__.create(engine)
    now = datetime.now(UTC).replace(tzinfo=None)
    since = now - timedelta(days=1)

    def row(event_id, user_id, cost, *, payer_domain_id=None, source="web", created_at=now):
        return ChatUsageLog(
            id=len(event_id), event_id=event_id, user_id=user_id, model_name="m", source=source,
            credited_cost=Decimal(cost), payer_domain_id=payer_domain_id, created_at=created_at,
        )

    with sessionmaker(engine)() as sync:
        sync.add_all([
            row("a", "u1", "10"),
            row("bb", "u1", "30", payer_domain_id="d1"),
            row("ccc", "u1", "2.5", payer_domain_id="d1", source="api"),
            row("dddd", "u1", "99", source="system"),
            row("eeeee", "u1", "77", created_at=since - timedelta(days=1)),
            row("ffffff", "u2", "4", payer_domain_id="d1"),
        ])
        sync.commit()
        split = await credit._credited_split_since_batch(_SyncBackedSession(sync), {"u1", "u2", "u3"}, since=since)

    assert split == {
        "u1": credit.UsageSplit(wallet=Decimal("10"), domain=Decimal("32.5")),
        "u2": credit.UsageSplit(wallet=Decimal("0"), domain=Decimal("4")),
    }
    assert split["u1"].total == Decimal("42.5")

    public = credit._quota_public(
        UserWallet(user_id="u1", project_id=None, max_quota_monthly=None, max_quota_weekly=None, is_active=True),
        default_monthly=Decimal("100"),
        month_used=split["u1"],
        week_used=credit.UsageSplit(),
    )
    month = tuple(Decimal(public[key]) for key in (
        "month_credited_cost", "month_wallet_credited_cost", "month_domain_credited_cost"))
    week = tuple(Decimal(public[key]) for key in (
        "week_credited_cost", "week_wallet_credited_cost", "week_domain_credited_cost"))
    assert month == (Decimal("42.5"), Decimal("10"), Decimal("32.5"))
    assert week == (Decimal("0"), Decimal("0"), Decimal("0"))
