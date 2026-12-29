"""Authenticated routes for the scanned chat asset pipeline."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from lumen.api.image_delivery import image_response
from lumen.auth import Principal, require_scopes
from lumen.services import assets
from lumen.services.conversation_store import ChatStorageUnavailable
from lumen.services.image_previews import Variant

router = APIRouter()
_MAX_UPLOAD_BYTES = 100 * 1024 * 1024


class AssetResponse(BaseModel):
    id: str
    name: str
    mime_type: str
    size_bytes: int
    sha256: str
    status: str
    media_metadata: dict = Field(default_factory=dict)
    created_at: str | None = None


def _map_error(exc: Exception) -> HTTPException:
    if isinstance(exc, assets.AssetUnavailable):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, ChatStorageUnavailable):
        return HTTPException(status_code=503, detail="chat asset storage is unavailable")
    if isinstance(exc, assets.AssetError):
        status = 403 if str(exc) == "asset forbidden" else 404 if str(exc) == "asset not found" else 422
        return HTTPException(status_code=status, detail=str(exc))
    return HTTPException(status_code=502, detail="chat asset pipeline failed")


async def _spool_upload(upload: UploadFile, *, max_bytes: int = _MAX_UPLOAD_BYTES) -> Path:
    fd, name = tempfile.mkstemp(prefix="afterglow-chat-asset-", suffix=".upload")
    total = 0
    try:
        with os.fdopen(fd, "wb") as target:
            while chunk := await upload.read(64 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(status_code=413, detail="파일 크기가 제한을 초과했습니다")
                target.write(chunk)
        return Path(name)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


@router.post("/assets", response_model=AssetResponse, status_code=201)
async def upload_asset(file: UploadFile = File(...), token_info: Principal = Depends(require_scopes("native:assets:write"))):
    path = await _spool_upload(file)
    try:
        result = await assets.create_uploaded_asset(
            path=path,
            original_name=file.filename or "asset",
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
        )
        return result
    except Exception as exc:
        raise _map_error(exc) from None
    finally:
        path.unlink(missing_ok=True)
        await file.close()


@router.get("/assets/{asset_id}/download", responses={304: {"description": "The cached image is current"}})
async def download_asset(
    asset_id: UUID,
    variant: Variant | None = Query(default=None, description="Images only: WebP thumb (512 px) or preview (1600 px)"),
    if_none_match: str | None = Header(default=None),
    token_info: Principal = Depends(require_scopes("native:assets:read")),
):
    try:
        asset = await assets.find_download_asset(
            asset_id=str(asset_id),
            user_id=token_info["user_id"],
            project_id=token_info["project_id"],
        )
        if asset.mime_type.startswith("image/"):
            return await image_response(asset, variant=variant, if_none_match=if_none_match, headers={},
                                        disposition="attachment; filename=\"download\"; filename*=UTF-8''{name}")
        download = await assets.open_object(asset)
        encoded_name = quote(download.name, safe="")
        return StreamingResponse(
            download.chunks(),
            media_type=download.mime_type,
            headers={
                "Content-Disposition": f"attachment; filename=\"download\"; filename*=UTF-8''{encoded_name}",
                "Content-Length": str(download.size_bytes),
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    except Exception as exc:
        raise _map_error(exc) from None


@router.get("/assets/{asset_id}", response_model=AssetResponse)
async def get_asset(asset_id: UUID, token_info: Principal = Depends(require_scopes("native:assets:read"))):
    try:
        return await assets.get_asset(
            asset_id=str(asset_id), user_id=token_info["user_id"], project_id=token_info["project_id"]
        )
    except Exception as exc:
        raise _map_error(exc) from None


@router.delete("/assets/{asset_id}", status_code=202)
async def delete_asset(asset_id: UUID, token_info: Principal = Depends(require_scopes("native:assets:delete"))):
    try:
        return await assets.delete_asset(
            asset_id=str(asset_id), user_id=token_info["user_id"], project_id=token_info["project_id"]
        )
    except Exception as exc:
        raise _map_error(exc) from None
