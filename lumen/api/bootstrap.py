"""The dashboard chat page's first-paint reads in one authenticated request.

Every Lumen request validates its Keystone token and resolves project authority, and the
dashboard BFF does the same in front of it. Opening chat issued six such reads at once, and
that burst made each one several times slower. This route authenticates once and returns each
section exactly as its own route would, or that route's status when it refuses, so the browser
can fall back to the individual route for any section that did not succeed.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter

from lumen.api import agents, completions, conversations, usage, workspaces
from lumen.auth import Principal, ensure_scopes, get_principal
from lumen.services.usage import UsageView

router = APIRouter()
_logger = logging.getLogger(__name__)

_MODELS = TypeAdapter(list[conversations.AvailableModel])
_CONVERSATIONS = TypeAdapter(list[conversations.ConversationResponse])


async def _models(principal: Principal) -> Any:
    ensure_scopes(principal, "models:read")
    rows = await conversations.list_available_models(model_kind="text", token_info=principal)
    # Same projection as the route's response_model (unset fields omitted).
    return _MODELS.dump_python(_MODELS.validate_python(rows), mode="json", exclude_unset=True)


async def _conversations(principal: Principal) -> Any:
    ensure_scopes(principal, "native:conversations:read")
    rows = await conversations.list_conversations(limit=50, offset=0, token_info=principal)
    return _CONVERSATIONS.dump_python(_CONVERSATIONS.validate_python(rows), mode="json")


async def _active_runs(principal: Principal) -> Any:
    ensure_scopes(principal, "native:runs:read")
    return await completions.list_active_runs(active=True, token_info=principal)


async def _usage(principal: Principal) -> Any:
    ensure_scopes(principal, "usage:read")
    # The usage route's own dashboard guard: Keystone sessions only, own view.
    dashboard = await usage._dashboard(principal)
    return await usage.get_chat_usage(view=UsageView(dashboard["user_id"]), principal=dashboard)


async def _agents(principal: Principal) -> Any:
    ensure_scopes(principal, "native:agents:read")
    return await agents.list_agents(include_private=False, token_info=principal)


async def _workspaces(principal: Principal) -> Any:
    ensure_scopes(principal, "native:conversations:read")
    return await workspaces.list_workspaces(token_info=principal)


# Keys match the browser paths they stand in for (GET /v1/chat/models, /v1/conversations,
# /v1/runs?active=true, /v1/usage, /v1/agents, /v1/workspaces).
_SECTIONS: dict[str, Callable[[Principal], Awaitable[Any]]] = {
    "models": _models,
    "conversations": _conversations,
    "active_runs": _active_runs,
    "usage": _usage,
    "agents": _agents,
    "workspaces": _workspaces,
}


async def _section(name: str, read: Callable[[Principal], Awaitable[Any]], principal: Principal) -> dict:
    try:
        return {"status": 200, "body": jsonable_encoder(await read(principal))}
    except HTTPException as exc:
        # Only the status: the browser re-reads the individual route for the real error body.
        return {"status": exc.status_code}
    except Exception:
        _logger.warning("chat bootstrap section %s failed", name, exc_info=True)
        return {"status": 503}


@router.get("/bootstrap")
async def chat_bootstrap(principal: Principal = Depends(get_principal)) -> dict:
    """Each first-paint section as ``{"status": 200, "body": ...}`` or ``{"status": <route status>}``."""
    results = await asyncio.gather(*(_section(name, read, principal) for name, read in _SECTIONS.items()))
    return dict(zip(_SECTIONS, results, strict=True))
