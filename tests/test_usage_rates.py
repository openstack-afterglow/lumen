"""Usage-rate recording without a database: what counts, when it counts, and that it can never hurt a call."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from lumen.models.billing import Payer
from lumen.models.usage_rates import ChatUsageRate
from lumen.services import usage_rates
from lumen.services.durable_runs import execution
from lumen.services.durable_runs.media import rejection_message
from lumen.services.provider_errors import APIConnectionError, InternalServerError, RateLimitError, Timeout
from lumen.services.providers.errors import ProviderSubscriptionError

_CALL = {"user_id": "u1", "project_id": "p1", "api_key_id": None, "payer": None, "model": "m", "source": "web"}


@pytest.fixture
def buffer(monkeypatch):
    """Recording enabled, with writing replaced by the batches that would be written."""
    written: list[list[dict]] = []

    async def write(rows):
        written.append(rows)

    pending: dict = {}
    monkeypatch.setattr(usage_rates, "is_db_available", lambda: True)
    monkeypatch.setattr(usage_rates, "_pending", pending)
    monkeypatch.setattr(usage_rates, "_flusher", None)
    monkeypatch.setattr(usage_rates, "_write", write)
    monkeypatch.setattr(usage_rates, "_FLUSH_SECONDS", 0)
    return SimpleNamespace(written=written, pending=pending)


async def test_calls_are_summed_per_owner_model_source_and_outcome(buffer):
    for tokens in (3, 4):
        usage_rates.record("success", **_CALL, input_tokens=tokens, cached_input_tokens=1, output_tokens=2)
    usage_rates.record("error", **{**_CALL, "model": None})
    assert buffer.written == []
    await usage_rates._flusher
    [rows] = buffer.written
    assert [(row["grain"], row["model_name"], row["outcome"], row["requests"], row["input_tokens"],
             row["cached_input_tokens"], row["output_tokens"]) for row in rows] == [
        ("hour", "", "error", 1, 0, 0, 0), ("hour", "m", "success", 2, 7, 2, 4),
        ("minute", "", "error", 1, 0, 0, 0), ("minute", "m", "success", 2, 7, 2, 4)]
    # Every process writes in key order, so concurrent flushes queue instead of deadlocking.
    keys = [tuple(row[name] for name in ("grain", *usage_rates._DIMENSIONS)) for row in rows]
    assert keys == sorted(keys)


async def test_a_service_key_is_stored_by_key_and_domain_only(buffer):
    storage = "lumen:key:7"
    usage_rates.record("success", user_id=storage, project_id=storage, api_key_id=7, model="m", source="api",
                       payer=Payer("domain", None, "d1"))
    [key] = usage_rates._pending
    assert key[1:] == ("", "d1", "", 7, "m", "api", "success")


async def test_lumens_own_work_is_not_counted(buffer):
    usage_rates.record("success", **{**_CALL, "source": "system"})
    assert usage_rates._pending == {}


async def test_the_buffer_is_bounded(buffer, monkeypatch, caplog):
    monkeypatch.setattr(usage_rates, "_MAX_PENDING", 2)
    for name in ("a", "b", "c", "a"):
        usage_rates.record("success", **{**_CALL, "model": name})
    assert {key[5]: sums[0] for key, sums in usage_rates._pending.items()} == {"a": 2, "b": 1}
    assert "buffer is full" in caplog.text


def test_recording_never_raises(buffer, monkeypatch):
    usage_rates.record("success", **_CALL)  # No running event loop.
    usage_rates.record("success", **{**_CALL, "payer": object()})
    usage_rates.record_run(object(), object(), "success")
    monkeypatch.setattr(usage_rates, "is_db_available", lambda: False)
    usage_rates.record("success", **_CALL)
    assert usage_rates._pending == {}


async def test_a_failed_or_stuck_write_is_dropped_once(buffer, monkeypatch, caplog):
    attempts = []

    async def stuck(rows):
        attempts.append(rows)
        await asyncio.sleep(60)

    monkeypatch.setattr(usage_rates, "_write", stuck)
    monkeypatch.setattr(usage_rates, "_FLUSH_TIMEOUT_SECONDS", 0.01)
    usage_rates.record("success", **_CALL)
    await usage_rates._flusher
    assert len(attempts) == 1 and usage_rates._pending == {} and "usage rates dropped" in caplog.text


def test_only_the_outer_commit_counts():
    engine, counted = create_engine("sqlite://"), []

    def session_with(action):
        with Session(engine) as session:
            # Lumen passes its async sessions, whose events live on the wrapped one.
            usage_rates.after_commit(SimpleNamespace(sync_session=session), lambda: counted.append(action.__name__))
            action(session)

    def committed(session):
        with session.begin_nested():
            session.connection()
        assert counted == []  # A savepoint is not the outcome.
        session.commit()
        session.connection()
        session.commit()  # A later transaction of the same session is another matter.

    def rolled_back(session):
        session.connection()
        session.rollback()
        session.connection()
        session.commit()

    session_with(committed)
    session_with(rolled_back)
    assert counted == ["committed"]


@pytest.mark.parametrize("code,outcome", [
    ("user_weekly_limit", "lumen_limited"), ("domain_credit_insufficient", "lumen_limited"),
    ("quota_exceeded", "lumen_limited"), ("provider_rate_limited", "provider_limited"),
    ("provider_result_unknown", "error"), (None, "error"),
])
def test_outcome_follows_the_refusal_code(code, outcome):
    assert usage_rates.outcome_of(code) == outcome


@pytest.mark.parametrize("error,outcome", [
    (RateLimitError(), "provider_limited"), (ProviderSubscriptionError("subscription_rate_limited", 429), "provider_limited"),
    (Timeout(), "error"), (APIConnectionError(), "error"), (InternalServerError(status_code=503), "error"),
    (asyncio.CancelledError(), "error"), (None, "error"),
])
def test_a_failed_durable_call_names_who_limited_it(error, outcome):
    assert execution._failure_outcome(error) == outcome


@pytest.mark.parametrize("run,end,outcome", [
    ({}, {"error_code": "provider_rejected", "safe_message": rejection_message(429)}, "provider_limited"),
    ({}, {"error_code": "provider_rejected", "safe_message": rejection_message(400)}, "error"),
    ({}, {"error_code": "api_key_weekly_limit"}, "lumen_limited"),
    ({}, {"error_code": "provider_result_unknown"}, "error"),
    # A batch rejection is settled at zero before the run ends; a billed call was counted by its settlement.
    ({"usage_reconciled_at": 1}, {"error_code": "provider_rejected", "safe_message": rejection_message(429)}, "provider_limited"),
    ({"usage_reconciled_at": 1}, {"error_code": "asset_failed"}, None),
    ({}, {"status": "canceled", "reserved": False}, None),
    ({}, {"status": "canceled", "reserved": True}, "error"),
])
def test_an_unbilled_media_or_batch_run_counts_once(monkeypatch, run, end, outcome):
    counted = []
    monkeypatch.setattr(usage_rates, "record_run", lambda _session, _run, outcome: counted.append(outcome))
    execution._count_single_call(
        None, SimpleNamespace(**{"usage_reconciled_at": None, **run}),
        **{"status": "failed", "error_code": None, "safe_message": None, "reserved": True, **end})
    assert counted == ([] if outcome is None else [outcome])


def test_an_unowned_read_is_refused():
    with pytest.raises(ValueError, match="owner"):
        usage_rates.scope_filter(model="m")
    own_key = usage_rates.scope_filter(user_id="u1", api_key_id=7)
    assert [clause.left.name for clause in own_key] == [ChatUsageRate.user_id.name, ChatUsageRate.api_key_id.name]
