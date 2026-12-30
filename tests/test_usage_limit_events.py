"""Usage limit notices: thresholds, the refusing limit, and the Afterglow-only routes."""
from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from lumen.main import app
from lumen.services import afterglow_ingress, usage_limit_events
from lumen.services.limits import LimitStatus
from lumen.services.usage_limit_events import Limit

_TIME = 1_800_000_000
_KEY = "tarsus-fixture-" * 4
_PATH = "/v1/internal/usage-limit-events"


def _status(used, limit, *, reserved=0, kind="user_monthly", resets_at=None, active=True) -> LimitStatus:
    return LimitStatus(kind, Decimal(used), Decimal(reserved), None if limit is None else Decimal(limit), resets_at,
                       active=active)


@pytest.mark.parametrize("used,limit,refused,expected", [
    ("79.99", 100, False, None), (80, 100, False, 80), ("99.99", 100, False, 80), (100, 100, False, 100),
    (130, 100, False, 100), (92, 100, True, 100), (40, 100, True, None), (0, 0, False, 100), (500, None, True, None),
])
def test_threshold(used, limit, refused, expected):
    assert usage_limit_events.threshold(_status(used, limit), refused=refused) == expected


def test_holds_are_not_use_and_an_inactive_owner_has_no_notice():
    assert usage_limit_events.threshold(_status(10, 100, reserved=90), refused=False) is None
    assert usage_limit_events.threshold(_status(100, 100, active=False), refused=True) is None


def test_the_limit_with_the_least_room_refused():
    limits = [Limit("me", _status(85, 100)), Limit("7", _status(9, 10, kind="api_key_monthly")),
              Limit("me", _status(99, None, kind="user_weekly"))]
    assert usage_limit_events.refusing(limits) == ("api_key_monthly", "7")
    assert usage_limit_events.refusing([limits[0], Limit("d", _status(50, 100, reserved=45, kind="domain_monthly"))]
                                       ) == ("domain_monthly", "d")
    assert usage_limit_events.refusing(limits[2:]) is None


def test_period_comes_from_the_reset_time():
    month = _status(1, 1, resets_at=datetime(2027, 1, 1, tzinfo=UTC))
    week = _status(1, 1, kind="api_key_weekly", resets_at=datetime(2027, 1, 4, tzinfo=UTC))
    assert usage_limit_events.period_start(month) == date(2026, 12, 1)
    assert usage_limit_events.period_start(week) == date(2026, 12, 28)


def _signed(method, path, *, query="", body=b"", at=_TIME, prefix="service-v1", key=_KEY):
    message = f"{prefix}\n{at}\n{method}\n{path}\n{query}\n{hashlib.sha256(body).hexdigest()}"
    return {"X-Lumen-Service": f"v1:{at}:{hmac.digest(key.encode(), message.encode(), 'sha256').hex()}"}


@pytest.fixture
async def http(monkeypatch):
    monkeypatch.setenv("LUMEN_AFTERGLOW_INGRESS_SECRET", _KEY)
    monkeypatch.setattr(afterglow_ingress, "time", lambda: _TIME)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_afterglow_collects_and_confirms(http, monkeypatch):
    listed, confirmed = AsyncMock(return_value=[{"id": 3}]), AsyncMock()
    monkeypatch.setattr(usage_limit_events, "pending", listed)
    monkeypatch.setattr(usage_limit_events, "acknowledge", confirmed)
    response = await http.get(f"{_PATH}?limit=5", headers=_signed("GET", _PATH, query="limit=5"))
    assert (response.status_code, response.json()) == (200, {"events": [{"id": 3}]})
    listed.assert_awaited_once_with(5)
    body = b'{"ids":[3]}'
    headers = {**_signed("POST", f"{_PATH}/ack", body=body), "Content-Type": "application/json"}
    assert (await http.post(f"{_PATH}/ack", content=body, headers=headers)).status_code == 204
    confirmed.assert_awaited_once_with([3])


@pytest.mark.parametrize("headers", [
    {}, {"X-Auth-Token": "session"}, {"Authorization": "Bearer key"},
    _signed("GET", _PATH, at=_TIME - 121), _signed("GET", _PATH, at=_TIME + 121), _signed("POST", _PATH),
    _signed("GET", f"{_PATH}/ack"), _signed("GET", _PATH, query="limit=5"), _signed("GET", _PATH, body=b"x"),
    _signed("GET", _PATH, prefix="v1"), _signed("GET", _PATH, key="another-fixture-" * 4),
])
async def test_nobody_else_reads_the_events(http, monkeypatch, headers):
    listed = AsyncMock()
    monkeypatch.setattr(usage_limit_events, "pending", listed)
    assert (await http.get(_PATH, headers=headers)).status_code == 403
    listed.assert_not_awaited()


async def test_a_missing_or_short_secret_closes_the_routes(http, monkeypatch):
    for value in ("", "short"):
        monkeypatch.setenv("LUMEN_AFTERGLOW_INGRESS_SECRET", value)
        assert (await http.get(_PATH, headers=_signed("GET", _PATH, key=value or "x"))).status_code == 403


def test_the_routes_are_not_in_the_public_contract():
    assert not [path for path in app.openapi()["paths"] if "usage-limit-events" in path]
