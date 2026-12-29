"""Organization image projections over the existing run, asset and usage journals."""

from __future__ import annotations

import base64
import binascii
import json
from collections import defaultdict
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, StrictBool
from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from lumen.auth import Principal
from lumen.crypto import decrypt_chat_content
from lumen.models.chat_assets import ChatAsset, ChatRunAsset
from lumen.models.chat_db import ChatUsageLog
from lumen.models.chat_runs import ChatRun
from lumen.services.domain_scope import history_domain_id
from lumen.services.durable_runs.common import _factory
from lumen.services.durable_runs.errors import DurableRunInputError, DurableRunNotFound


class ShareImage(BaseModel):
    shared: StrictBool


class GalleryModel(BaseModel):
    id: int
    name: str
    display_name: str


class GalleryOptions(BaseModel):
    size: str
    quality: str
    n: int
    background: str | None = None
    output_format: str | None = None
    complexity: str | None = None
    moderation: str | None = None
    style: str | None = None


class GalleryUsage(BaseModel):
    input_tokens: int
    output_tokens: int
    total_tokens: int
    credits: str
    cost_usd: str | None


class GalleryImage(BaseModel):
    asset_id: UUID
    mime_type: str
    width: int | None = None
    height: int | None = None
    size_bytes: int
    url: str
    thumbnail_url: str
    preview_url: str


class GalleryItem(BaseModel):
    run_id: UUID
    created_at: datetime
    is_mine: bool
    shared: bool
    owner_name: str | None
    prompt: str
    model: GalleryModel
    options: GalleryOptions
    usage: GalleryUsage
    images: list[GalleryImage]


class GalleryPage(BaseModel):
    items: list[GalleryItem]
    next: str | None


GalleryView = Literal["shared", "mine"]
_COMPLETE = (ChatRun.run_kind == "image", ChatRun.status == "completed")


def share_domain(principal: Principal) -> str | None:
    verified = history_domain_id(principal)
    return verified if verified == principal.get("gallery_domain_id") else None


def _owned(principal: Principal):
    return and_(ChatRun.user_id == principal["user_id"], ChatRun.project_id == principal["project_id"])


def _shared(principal: Principal):
    domain = share_domain(principal)
    return ChatRun.image_share_domain_id == domain if domain else false()


def _output_query():
    return (
        select(ChatRunAsset.run_id, ChatAsset)
        .join(ChatRun, ChatRun.id == ChatRunAsset.run_id)
        .join(ChatAsset, ChatAsset.id == ChatRunAsset.asset_id)
        .where(
            ChatRunAsset.purpose == "output", ChatAsset.status == "clean", ChatAsset.mime_type.like("image/%"),
            ChatAsset.user_id == ChatRun.user_id, ChatAsset.project_id == ChatRun.project_id,
        )
    )


def _cursor(run: ChatRun) -> str:
    data = f"{run.created_at.replace(tzinfo=UTC).isoformat()}|{run.id}".encode()
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _decode_cursor(value: str) -> tuple[datetime, str]:
    try:
        data = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        timestamp, run_id = data.decode("ascii").split("|")
        dt = datetime.fromisoformat(timestamp)
        if dt.utcoffset() != UTC.utcoffset(dt):
            raise ValueError("cursor timestamp is not UTC")
        return dt.replace(tzinfo=None), str(UUID(run_id))
    except (ValueError, binascii.Error) as exc:
        raise DurableRunInputError("invalid image gallery cursor") from exc


async def _items(session: AsyncSession, runs: list[ChatRun], principal: Principal) -> list[GalleryItem]:
    if not runs:
        return []
    ids = [run.id for run in runs]
    usage = {row.run_id: row for row in await session.scalars(select(ChatUsageLog).where(
        ChatUsageLog.run_id.in_(ids), ChatUsageLog.event_id.in_(f"run:{run_id}" for run_id in ids),
    ))}
    images = defaultdict(list)
    rows = await session.execute(_output_query().where(ChatRun.id.in_(ids)).order_by(ChatAsset.original_name, ChatAsset.id))
    for run_id, asset in rows:
        metadata = asset.media_metadata or {}
        url = f"/v1/chat/images/gallery/{run_id}/assets/{asset.id}"
        images[run_id].append(GalleryImage(
            asset_id=asset.id, mime_type=asset.mime_type,
            width=metadata.get("width"), height=metadata.get("height"), size_bytes=asset.size_bytes,
            url=url, thumbnail_url=f"{url}?variant=thumb", preview_url=f"{url}?variant=preview",
        ))
    result = []
    for run in runs:
        payload = json.loads(decrypt_chat_content(run.request_payload)) if run.request_payload else {}
        route, pricing = run.capability_snapshot, run.pricing_snapshot
        ledger = usage.get(run.id)
        is_mine = run.user_id == principal["user_id"] and run.project_id == principal["project_id"]
        options = {key: payload[key] for key in ("background", "output_format", "complexity", "moderation", "style")
                   if payload.get(key) is not None}
        result.append(GalleryItem(
            run_id=run.id, created_at=run.created_at.replace(tzinfo=UTC), is_mine=is_mine,
            shared=run.image_share_domain_id is not None,
            owner_name=run.image_owner_name or (principal.get("keystone_user_name") if is_mine else None),
            prompt=payload.get("prompt", ""),
            model=GalleryModel(id=route["model_id"], name=run.model_name,
                               display_name=route.get("image_model_display_name") or run.model_name),
            options=GalleryOptions(size=pricing["size"], quality=pricing["quality"], n=pricing["count"], **options),
            usage=GalleryUsage(
                input_tokens=ledger.prompt_tokens if ledger else 0,
                output_tokens=ledger.completion_tokens if ledger else 0,
                total_tokens=ledger.prompt_tokens + ledger.completion_tokens if ledger else 0,
                credits=format(ledger.credited_cost, "f") if ledger else "0",
                cost_usd=format(ledger.raw_cost, "f") if ledger and ledger.pricing_status == "priced" else None,
            ),
            images=images.get(run.id, []),
        ))
    return result


async def list_items(principal: Principal, *, view: GalleryView, limit: int, before: str | None) -> GalleryPage:
    visibility = _owned(principal) if view == "mine" else _shared(principal)
    query = select(ChatRun).where(*_COMPLETE, visibility)
    if before is not None:
        created, run_id = _decode_cursor(before)
        query = query.where(or_(ChatRun.created_at < created, and_(ChatRun.created_at == created, ChatRun.id < run_id)))
    async with _factory()() as session:
        runs = list(await session.scalars(query.order_by(ChatRun.created_at.desc(), ChatRun.id.desc()).limit(limit + 1)))
        page = runs[:limit]
        return GalleryPage(items=await _items(session, page, principal),
                           next=_cursor(page[-1]) if len(runs) > limit else None)


async def set_shared(principal: Principal, *, run_id: str, shared: bool) -> GalleryItem:
    async with _factory()() as session, session.begin():
        run = await session.scalar(select(ChatRun).where(*_COMPLETE, _owned(principal), ChatRun.id == run_id).with_for_update())
        if run is None:
            raise DurableRunNotFound("image run not found")
        domain = share_domain(principal)
        if shared and not domain:
            raise DurableRunInputError("image sharing requires an organization project")
        run.image_share_domain_id = domain if shared else None
        if principal.get("keystone_user_name"):
            run.image_owner_name = principal["keystone_user_name"]
        return (await _items(session, [run], principal))[0]


async def find_asset(principal: Principal, *, run_id: str, asset_id: str) -> ChatAsset:
    """One generated output the caller may see now; no object storage I/O."""
    async with _factory()() as session:
        row = (await session.execute(_output_query().where(
            *_COMPLETE, or_(_owned(principal), _shared(principal)), ChatRun.id == run_id, ChatAsset.id == asset_id,
        ))).one_or_none()
        if row is None:
            raise DurableRunNotFound("image asset not found")
        return row[1]
