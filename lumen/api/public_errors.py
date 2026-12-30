"""Public details for native ``{"detail": "..."}`` error responses.

Our stores raise ``ChatStorageUnavailable`` with a fixed message, and routes used to return
``str(exc)`` as the 503 detail. That is only safe while every raise site keeps a fixed message:
driver errors carry hosts, DSNs and SQL. Routes therefore return a message only when it is one
of the fixed ones below, and the generic detail otherwise. The log line records the exception
class and code location, never the message.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel

from lumen.services.safe_trace import safe_exception_trace

logger = logging.getLogger(__name__)

STORAGE_UNAVAILABLE_DETAIL = "chat DB 를 사용할 수 없습니다"

# Fixed messages raised by our own storage code. They are already part of the public contract.
_PUBLIC_STORAGE_DETAILS = frozenset(
    {
        STORAGE_UNAVAILABLE_DETAIL,
        "chat DB 가 구성되지 않았습니다",
        "chat DB 오류",
        "chat storage is unavailable",
        "구독 credential을 암호화할 수 없습니다",
        "구독 credential을 복호화할 수 없습니다",
        "구독 credential 형식이 올바르지 않습니다",
    }
)


class ErrorDetailResponse(BaseModel):
    """Native error body whose ``detail`` is a message string. Used for OpenAPI documentation."""

    detail: str


def storage_unavailable_detail(exc: BaseException, *, surface: str) -> str:
    """Return the public 503 detail for a storage failure without echoing arbitrary exception text."""
    message = str(exc)
    known = message in _PUBLIC_STORAGE_DETAILS
    logger.warning(
        "storage unavailable surface=%s public_detail=%s trace=%s",
        surface,
        "fixed" if known else "generic",
        safe_exception_trace(exc),
    )
    return message if known else STORAGE_UNAVAILABLE_DETAIL
