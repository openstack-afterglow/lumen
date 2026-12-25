"""Limit refusals on native ``{"detail": "..."}`` routes.

``detail`` stays the string clients already show. ``code``, ``message``, ``limit`` and ``resets_at`` are added beside it, and the
``X-Lumen-Limit-Source`` header names the side that refused.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from lumen.services import credit, limits, usage_rates


class LimitRefused(HTTPException):
    def __init__(self, status_code: int, detail: str, *, code: str | None, message: str | None = None,
                 limit: limits.LimitStatus | None = None, retry_after: int | None = None):
        super().__init__(status_code, detail, headers=limits.refusal_headers(code, retry_after))
        self.code = code
        self.message = message or detail
        self.limit = limit
        self.retry_after = retry_after


async def limit_refused_handler(_request: Request, exc: LimitRefused) -> JSONResponse:
    extra = {} if exc.code is None else {
        "code": exc.code, "message": exc.message, "limit": exc.limit.public() if exc.limit is not None else None,
        "resets_at": limits.iso(exc.limit.resets_at) if exc.limit is not None else None,
    }
    return JSONResponse({"detail": exc.detail, **extra}, status_code=exc.status_code, headers=exc.headers)


def credit_refused(exc: credit.QuotaExceeded) -> LimitRefused:
    """402 as before; the numbers are the caller's own limit, and a domain pool refusal has none."""
    return LimitRefused(402, str(exc), code=getattr(exc, "code", None), message=exc.public_message, limit=exc.status)


def count_refusal(principal: Any, model: str | None) -> None:
    """Count a call refused before a run exists; a refusal inside a run is counted when the run ends."""
    usage_rates.record(
        usage_rates.LUMEN_LIMITED, user_id=principal["user_id"], project_id=principal["project_id"],
        api_key_id=principal.get("api_key_id"), payer=principal.get("payer"), model=model,
        source=principal.get("source") or "web",
    )


async def native_model_name(model_id: str | None, model_row_id: int | None) -> str | None:
    """The catalog's name of a requested chat model, so refused calls cannot invent model names."""
    from lumen.services.providers import routing

    try:
        for row in await routing.list_api_models():
            if row["model_id"] == model_row_id or (model_row_id is None and row["model_name"] == model_id):
                return row["model_name"]
    except Exception:
        return None
    return None
