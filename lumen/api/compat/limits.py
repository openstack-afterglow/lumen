"""GET /v1/limits: the calling API key's own limits and current rates.

The route records nothing and checks no quota, so a key that is already over its limit can still read why.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from lumen.api.compat.openai import openai_error_dict
from lumen.auth import Principal, ensure_any_inference_scope, get_principal
from lumen.services import limits_view
from lumen.services.credit import ChatStorageUnavailable

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store"}


async def _calling_key(principal: Principal = Depends(get_principal)) -> Principal:
    return ensure_any_inference_scope(principal)


@router.get("/limits", openapi_extra={"security": [{"APIKeyBearer": []}, {"XApiKey": []}]})
async def get_key_limits(principal: Principal = Depends(_calling_key)):
    """The calling key's credit limits, current rates and the provider's last reported limits; costs nothing."""
    try:
        return JSONResponse(await limits_view.key_limits_view(principal), headers=_NO_STORE)
    except ChatStorageUnavailable:
        return JSONResponse(openai_error_dict("usage limits unavailable", type_="api_error"), status_code=503,
                            headers=_NO_STORE)
