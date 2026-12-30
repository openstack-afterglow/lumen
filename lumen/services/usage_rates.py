"""Request and token rates of every inference call, including the ones Lumen or a provider refused.

Recording is a dictionary update in this process. A background task writes the sums about once a second as one
additive upsert, so a call never waits for its own metering and a metering failure never reaches a caller. A sum
that could not be written is dropped with a warning: retrying an uncertain write could count a call twice.

A settled call is recorded after the transaction that owns its unique ledger event or journal segment has
committed, and nowhere else. A call without one is recorded once, where its failure becomes final.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any, NamedTuple

from sqlalchemy import case, event, func, select, text
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.orm import Session

from lumen.db import get_session_factory, is_db_available
from lumen.models.billing import Payer
from lumen.models.usage_rates import ChatUsageRate
from lumen.services import limits

logger = logging.getLogger(__name__)

SUCCESS, LUMEN_LIMITED, PROVIDER_LIMITED, ERROR = "success", "lumen_limited", "provider_limited", "error"
OUTCOMES = (SUCCESS, LUMEN_LIMITED, PROVIDER_LIMITED, ERROR)
MINUTE_RETENTION = timedelta(hours=48)
HOUR_RETENTION = timedelta(days=90)

_FLUSH_SECONDS = 1.0
_FLUSH_TIMEOUT_SECONDS = 10.0
_MAX_PENDING = 10_000
_UPSERT_ROWS = 500
_PURGE_ROWS = 5_000
_DIMENSIONS = ("bucket_start", "user_id", "payer_domain_id", "project_id", "api_key_id", "model_name", "source",
               "outcome")
_COUNTERS = ("requests", "input_tokens", "cached_input_tokens", "output_tokens")

_pending: dict[tuple, list[int]] = {}
_flusher: asyncio.Task[None] | None = None


class Window(NamedTuple):
    bucket: str
    size: timedelta
    count: int
    grain: str


WINDOWS = {
    "hour": Window("minute", timedelta(minutes=1), 60, "minute"),
    "day": Window("hour", timedelta(hours=1), 24, "hour"),
    "month": Window("day", timedelta(days=1), 30, "hour"),
}


def _now() -> datetime:
    return datetime.now(UTC)


def _minute(at: datetime) -> datetime:
    return datetime(at.year, at.month, at.day, at.hour, at.minute)


# ── Recording ────────────────────────────────────────────────────────────────
def record(
    outcome: str, *, user_id: str | None, project_id: str | None, api_key_id: int | None, payer: Payer | None,
    model: str | None, source: str, input_tokens: int = 0, cached_input_tokens: int = 0, output_tokens: int = 0,
) -> None:
    """Count one call. Never raises and never waits."""
    global _flusher
    try:
        if source == "system" or not is_db_available():
            return
        loop = asyncio.get_running_loop()
        # A key without a human owner is stored by its key and paying domain, like the usage ledger.
        storage_actor = f"lumen:key:{api_key_id}" if api_key_id is not None else None
        key = (
            _minute(_now()), "" if user_id in (None, storage_actor) else user_id,
            (payer.domain_id if payer is not None else None) or "",
            "" if project_id in (None, storage_actor) else project_id,
            api_key_id or 0, (model or "")[:190], source, outcome,
        )
        sums = _pending.get(key)
        if sums is None:
            if len(_pending) >= _MAX_PENDING:
                logger.warning("usage rate buffer is full; call not counted")
                return
            sums = _pending[key] = [0] * len(_COUNTERS)
        for index, value in enumerate((1, input_tokens, cached_input_tokens, output_tokens)):
            sums[index] += max(0, int(value))
        if _flusher is None or _flusher.done() or _flusher.get_loop() is not loop:
            _flusher = loop.create_task(_flush_soon(), name="usage-rate-flush")
    except Exception:
        logger.warning("usage rate not recorded", exc_info=True)


def record_run(
    session: Any, run: Any, outcome: str, *, model: str | None = None, source: str | None = None,
    input_tokens: int = 0, cached_input_tokens: int = 0, output_tokens: int = 0,
) -> None:
    """Count one provider call or refusal of a durable run when the caller's transaction commits."""
    from lumen.services.credit import run_payer

    try:
        call = {
            "user_id": run.user_id, "project_id": run.project_id, "api_key_id": run.api_key_id,
            "payer": run_payer(run), "model": model or run.model_name, "source": source or run.source,
            "input_tokens": input_tokens, "cached_input_tokens": cached_input_tokens, "output_tokens": output_tokens,
        }
    except Exception:
        logger.warning("usage rate not recorded", exc_info=True)
        return
    after_commit(session, lambda: record(outcome, **call))


def outcome_of(code: str | None) -> str:
    if code == "quota_exceeded":
        return LUMEN_LIMITED
    return {"lumen": LUMEN_LIMITED, "provider": PROVIDER_LIMITED}.get(limits.limit_source(code) or "", ERROR)


def metered(function):
    """Count a keyword-only ``route=...`` service call that ends without a settled ledger row."""
    @wraps(function)
    async def call(**arguments):
        try:
            return await function(**arguments)
        except Exception as exc:
            code = getattr(exc, "code", None)
            record(outcome_of(code), user_id=arguments["user_id"],
                   project_id=arguments["project_id"], api_key_id=arguments.get("api_key_id"),
                   payer=arguments.get("payer"), model=arguments["route"].get("model_name"),
                   source=arguments.get("source", "api"))
            raise

    return call


def after_commit(session: Any, action: Callable[[], None]) -> None:
    """Run ``action`` once if the session's transaction commits; a rolled-back attempt records nothing."""
    target = getattr(session, "sync_session", None)
    if not isinstance(target, Session):
        return
    done = False

    def committed(owner) -> None:
        nonlocal done
        # A savepoint's commit is not the transaction's outcome.
        if not done and not owner.in_nested_transaction():
            done = True
            action()

    def rolled_back(_owner) -> None:
        nonlocal done
        done = True

    try:
        event.listen(target, "after_commit", committed)
        event.listen(target, "after_rollback", rolled_back)
    except Exception:
        logger.warning("usage rate not recorded", exc_info=True)


async def _flush_soon() -> None:
    while _pending:
        await asyncio.sleep(_FLUSH_SECONDS)
        await flush()


async def flush() -> None:
    """Write everything recorded so far; called by the background task and once at shutdown."""
    global _pending
    batch, _pending = _pending, {}
    if not batch:
        return
    try:
        async with asyncio.timeout(_FLUSH_TIMEOUT_SECONDS):
            await _write(_rows(batch))
    except Exception:
        logger.warning("usage rates dropped count=%d", len(batch), exc_info=True)


def _rows(batch: dict[tuple, list[int]]) -> list[dict]:
    sums: dict[tuple, list[int]] = {}
    for (start, *rest), values in batch.items():
        for grain, bucket in (("minute", start), ("hour", _bucket(start, "hour"))):
            target = sums.setdefault((grain, bucket, *rest), [0] * len(_COUNTERS))
            for index, value in enumerate(values):
                target[index] += value
    # One lock order for every process, so concurrent flushes queue instead of deadlocking.
    names = ("grain", *_DIMENSIONS, *_COUNTERS)
    return [dict(zip(names, (*key, *values), strict=True)) for key, values in sorted(sums.items())]


async def _write(rows: list[dict]) -> None:
    from lumen.services.durable_runs.budgets import retry_deadlocks

    async def transaction() -> None:
        factory = get_session_factory()
        if factory is None:
            raise RuntimeError("chat database is unavailable")
        async with factory() as session, session.begin():
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            for start in range(0, len(rows), _UPSERT_ROWS):
                statement = insert(ChatUsageRate).values(rows[start:start + _UPSERT_ROWS])
                await session.execute(statement.on_duplicate_key_update({
                    name: getattr(ChatUsageRate, name) + statement.inserted[name] for name in _COUNTERS
                }))

    # Only a lock conflict is retried: the database rolled that transaction back.
    await retry_deadlocks(transaction)


async def purge_expired() -> int:
    """Delete rows past retention in bounded steps; run by the worker's maintenance loop."""
    factory = get_session_factory()
    if factory is None or not is_db_available():
        return 0
    now, removed = _minute(_now()), 0
    for grain, retention in (("minute", MINUTE_RETENTION), ("hour", HOUR_RETENTION)):
        deleted = _PURGE_ROWS
        while deleted == _PURGE_ROWS:
            async with factory() as session, session.begin():
                deleted = (await session.execute(
                    text("DELETE FROM chat_usage_rates WHERE grain = :grain AND bucket_start < :cutoff LIMIT :rows"),
                    {"grain": grain, "cutoff": now - retention, "rows": _PURGE_ROWS},
                )).rowcount
            removed += deleted
    return removed


# ── Reading ──────────────────────────────────────────────────────────────────
def _sum(column):
    return func.coalesce(func.sum(column), 0)


def _requests(*outcomes: str):
    if not outcomes:
        return _sum(ChatUsageRate.requests)
    return _sum(case((ChatUsageRate.outcome.in_(outcomes), ChatUsageRate.requests), else_=0))


_TOKENS = (_sum(ChatUsageRate.input_tokens), _sum(ChatUsageRate.cached_input_tokens), _sum(ChatUsageRate.output_tokens))
_TOTALS = (_requests(), _requests(LUMEN_LIMITED, PROVIDER_LIMITED), _requests(ERROR), *_TOKENS)
_TOTAL_NAMES = ("requests", "limited", "errors", "input_tokens", "cached_input_tokens", "output_tokens")
_SERIES_NAMES = ("requests", "success", "lumen_limited", "provider_limited", "errors",
                 "input_tokens", "cached_input_tokens", "output_tokens")


def scope_filter(*, user_id: str | None = None, domain_id: str | None = None, api_key_id: int | None = None,
                 model: str | None = None) -> list:
    """The caller's rows only: a paying domain (its manager), one user's own calls, or one key's calls."""
    where = []
    if domain_id is not None:
        where.append(ChatUsageRate.payer_domain_id == domain_id)
    elif user_id is not None:
        where.append(ChatUsageRate.user_id == user_id)
    elif api_key_id is None:
        raise ValueError("usage rates need an owner")
    if api_key_id is not None:
        where.append(ChatUsageRate.api_key_id == api_key_id)
    if model:
        where.append(ChatUsageRate.model_name == model)
    return where


def _totals(values) -> dict:
    return {name: int(value) for name, value in zip(_TOTAL_NAMES, values, strict=True)}


async def current(session, where: list, *, now: datetime | None = None) -> dict:
    """The last full minute, and the last 60 minutes and 24 hours including the minute in progress."""
    minute = _minute(now or _now())
    table = ChatUsageRate
    result = {}
    for name, start, end in (
        ("minute", minute - timedelta(minutes=1), minute - timedelta(minutes=1)),
        ("hour", minute - timedelta(minutes=59), minute),
        ("day", minute - timedelta(minutes=24 * 60 - 1), minute),
    ):
        row = (await session.execute(select(*_TOTALS).where(
            table.grain == "minute", table.bucket_start >= start, table.bucket_start <= end, *where))).one()
        result[name] = _totals(row)
    return result


def _bucket(at: datetime, bucket: str) -> datetime:
    if bucket == "minute":
        return at
    return datetime(at.year, at.month, at.day, at.hour if bucket == "hour" else 0)


async def report(session, where: list, window: str, *, now: datetime | None = None) -> dict:
    """Series, peak and per-model totals of one window. Every bucket is present, empty ones as zeros."""
    spec = WINDOWS[window]
    minute = _minute(now or _now())
    first = _bucket(minute, spec.bucket) - spec.size * (spec.count - 1)
    table = ChatUsageRate
    inside = (table.grain == spec.grain, table.bucket_start >= first, table.bucket_start <= minute, *where)
    series = {first + spec.size * index: [0] * len(_SERIES_NAMES) for index in range(spec.count)}
    for start, *values in (await session.execute(
        select(table.bucket_start, _requests(), *(_requests(outcome) for outcome in OUTCOMES), *_TOKENS)
        .where(*inside).group_by(table.bucket_start)
    )).all():
        target = series[_bucket(start, spec.bucket)]
        for index, value in enumerate(values):
            target[index] += int(value)
    models = (await session.execute(
        select(table.model_name, *_TOTALS).where(*inside).group_by(table.model_name)
        .order_by(_requests().desc(), table.model_name)
    )).all()
    # Peaks need minute rows, which exist for 48 hours; a month therefore reports the peak of that period.
    per_minute = [(int(rpm), int(tpm), start) for start, rpm, tpm in (await session.execute(
        select(table.bucket_start, _requests(), _TOKENS[0] + _TOKENS[2])
        .where(table.grain == "minute", table.bucket_start >= max(first, minute - MINUTE_RETENTION),
               table.bucket_start <= minute, *where)
        .group_by(table.bucket_start)
    )).all()]
    rpm, _tpm, at = max(per_minute, default=(0, 0, None))
    oldest = await session.scalar(select(func.min(table.bucket_start)).where(table.grain == "hour", *where))
    return {
        "peak": {"rpm": rpm, "tpm": max((row[1] for row in per_minute), default=0), "at": limits.iso(at)},
        "series": [{"start": limits.iso(start), **dict(zip(_SERIES_NAMES, values, strict=True))}
                   for start, values in series.items()],
        "models": [{"model": name or "unknown", **{key: value for key, value in _totals(values).items()
                                                 if key != "cached_input_tokens"}} for name, *values in models],
        "history_starts_at": limits.iso(oldest),
    }
