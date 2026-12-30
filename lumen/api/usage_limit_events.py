"""Afterglow collects usage limit notices here and confirms the ones it has stored.

Only a request signed with the shared Afterglow secret is accepted; no session or API key opens these routes.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from lumen.services import afterglow_ingress, usage_limit_events
from lumen.services.credit import ChatStorageUnavailable


async def _afterglow(request: Request) -> None:
    if not afterglow_ingress.verify_service(request, await request.body()):
        raise HTTPException(403, "afterglow_service_required")


router = APIRouter(dependencies=[Depends(_afterglow)])


class Acknowledgement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: Annotated[list[Annotated[int, Field(gt=0)]], Field(min_length=1, max_length=usage_limit_events.MAX_PAGE)]


@router.get("/internal/usage-limit-events")
async def list_usage_limit_events(
    limit: Annotated[int, Query(ge=1, le=usage_limit_events.MAX_PAGE)] = usage_limit_events.MAX_PAGE,
):
    try:
        return {"events": await usage_limit_events.pending(limit)}
    except ChatStorageUnavailable as exc:
        raise HTTPException(503, "usage_limit_events_unavailable") from exc


@router.post("/internal/usage-limit-events/ack", status_code=204)
async def acknowledge_usage_limit_events(body: Acknowledgement) -> None:
    try:
        await usage_limit_events.acknowledge(body.ids)
    except ChatStorageUnavailable as exc:
        raise HTTPException(503, "usage_limit_events_unavailable") from exc
