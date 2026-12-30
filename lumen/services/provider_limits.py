"""The latest rate-limit headers each upstream account reported for a model.

These are the organization's limits at the provider, shared by every Lumen user. The Bifrost runtime has already
reduced the headers to bounded numbers and UTC times. One Redis hash keeps the last value per account and model;
nothing here can fail or delay a request, and account identifiers never leave this module.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from lumen.cache import _get_redis
from lumen.services.limits import iso

logger = logging.getLogger(__name__)

HEADER = "X-Lumen-Upstream-Rate-Limit"
WINDOWS = ("requests", "input_tokens", "output_tokens", "tokens")
TTL = timedelta(hours=24)

_KEY = "lumen:provider-rate-limits:v1"
_MAX_HEADER = 4_096
_WRITE_INTERVAL_SECONDS = 5.0
_written: dict[str, float] = {}
_tasks: set[asyncio.Task[None]] = set()


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _time(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return iso(datetime.fromisoformat(value))
    except (ValueError, OverflowError):
        return None


def _window(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    limit, remaining = _count(value.get("limit")), _count(value.get("remaining"))
    if limit is None and remaining is None:
        return None
    return {"limit": limit, "remaining": remaining, "resets_at": _time(value.get("resets_at"))}


def observe(headers: Mapping[str, str], *, provider: str, model: str, account: Mapping | None,
            limited: bool = False) -> None:
    """Remember this answer's limits in the background. Never raises and never waits."""
    try:
        raw = headers.get(HEADER)
        if not raw or len(raw) > _MAX_HEADER:
            return
        parsed = json.loads(raw)
        windows = {name: _window(parsed.get(name)) for name in WINDOWS}
        if not any(windows.values()):
            return
        account = account or {}
        field = f"{account.get('account_id') or 0}:{provider}:{model}"
        now = time.monotonic()
        if not limited and now - _written.get(field, float("-inf")) < _WRITE_INTERVAL_SECONDS:
            return
        if len(_written) > 1_000:
            _written.clear()
        _written[field] = now
        value = json.dumps({"provider_type": provider, "model": model, "provider_id": account.get("provider_id"),
                            "observed_at": iso(datetime.now(UTC)), **windows})
        task = asyncio.get_running_loop().create_task(_store(field, value))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except Exception:
        logger.warning("provider rate limits not recorded")


async def _store(field: str, value: str) -> None:
    try:
        client = await _get_redis()
        await client.hset(_KEY, field, value)
        await client.expire(_KEY, int(TTL.total_seconds()))
    except Exception as exc:
        logger.warning("provider rate limits not stored error_type=%s", type(exc).__name__)


async def visible(models: list[dict], *, now: datetime | None = None) -> list[dict]:
    """The newest snapshot of each model in ``models``, which is the caller's own catalog."""
    from lumen.services.provider_client import _model as wire_model

    try:
        client = await _get_redis()
        stored = [json.loads(value) for value in (await client.hgetall(_KEY)).values()]
    except Exception as exc:
        logger.warning("provider rate limits not readable error_type=%s", type(exc).__name__)
        return []
    oldest = iso((now or datetime.now(UTC)) - TTL)
    result = []
    for model in models:
        name = wire_model(model["model_name"], model["provider_type"])
        found = [row for row in stored if row["model"] == name and row["provider_type"] == model["provider_type"]
                 and row["provider_id"] in (None, model["provider_id"]) and row["observed_at"] >= oldest]
        if found:
            newest = max(found, key=lambda row: row["observed_at"])
            result.append({"provider": model["api_provider"], "model": model["model_name"],
                           "observed_at": newest["observed_at"], **{key: newest[key] for key in WINDOWS}})
    return result
