"""Native durable image admission. Image bytes always enter through canonical assets."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from lumen.api.image_delivery import image_response
from lumen.api.refusals import count_refusal, credit_refused
from lumen.auth import Principal, credential_authority_snapshot, ensure_scopes, require_scopes
from lumen.models.api_requests import ImageEditRequest, ImageGenerationRequest
from lumen.models.chat_contracts import ChatRunDescriptor
from lumen.services import assets, credit, image_gallery
from lumen.services.conversation_store import ChatStorageUnavailable
from lumen.services.durable_runs import errors as durable_errors
from lumen.services.durable_runs.images import admit_image_run, svg_author_scope
from lumen.services.image_previews import Variant
from lumen.services.providers.errors import ProviderValidationError

router = APIRouter()


def image_error(exc: Exception) -> HTTPException:
    if isinstance(exc, durable_errors.DurableRunConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, durable_errors.DurableRunInputError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, durable_errors.DurableRunNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ProviderValidationError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, credit.QuotaExceeded):
        return credit_refused(exc)
    if isinstance(exc, assets.AssetUnavailable):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, assets.AssetError):
        code = 403 if str(exc) == "asset forbidden" else 404 if str(exc) == "asset not found" else 422
        return HTTPException(status_code=code, detail=str(exc))
    if isinstance(exc, (durable_errors.DurableRunError, ChatStorageUnavailable)):
        return HTTPException(status_code=503, detail=str(exc))
    return HTTPException(status_code=503, detail="image service unavailable")


async def admit(
    payload: ImageGenerationRequest,
    *,
    principal: Principal,
    idempotency_key: UUID,
    input_asset_id: UUID | None = None,
    api_provider: str | None = None,
    required_scopes: tuple[str, ...] | None = None,
    compat: bool = False,
) -> ChatRunDescriptor:
    if payload.svg_model is not None:
        ensure_scopes(principal, svg_author_scope(required_scopes))
    domain = image_gallery.share_domain(principal)
    if payload.share and not domain:
        raise HTTPException(status_code=422, detail="image sharing requires an organization project")
    request = payload.model_dump(mode="json", exclude={"model_row_id"} if payload.model_row_id is None else None)
    if api_provider is not None:
        request["provider_id"] = api_provider
    if input_asset_id is not None:
        request.pop("input_asset_id", None)
        request["source_asset_id"] = str(input_asset_id)
    try:
        return await admit_image_run(
            request,
            project_id=principal["project_id"],
            user_id=principal["user_id"],
            client_request_id=str(idempotency_key),
            source=principal.get("source", "web"),
            api_key_id=principal.get("api_key_id"),
            payer=principal.get("payer"),
            required_scopes=required_scopes,
            credential_authority=credential_authority_snapshot(principal),
            image_share_domain_id=domain if payload.share else None,
            image_owner_name=principal.get("keystone_user_name"),
        )
    except (
        durable_errors.DurableRunError,
        assets.AssetError,
        assets.AssetUnavailable,
        ChatStorageUnavailable,
        credit.QuotaExceeded,
        ProviderValidationError,
    ) as exc:
        if isinstance(exc, credit.QuotaExceeded):
            count_refusal(principal, payload.model_id)
        if compat and isinstance(exc, durable_errors.MediaModelAmbiguous):
            raise HTTPException(status_code=409, detail="model_route_ambiguous") from exc
        raise image_error(exc) from exc


@router.post("/chat/images/generations", response_model=ChatRunDescriptor, status_code=status.HTTP_202_ACCEPTED)
async def generate_image(
    payload: ImageGenerationRequest,
    idempotency_key: UUID = Header(alias="Idempotency-Key"),
    principal: Principal = Depends(require_scopes("native:images:write")),
):
    return await admit(payload, principal=principal, idempotency_key=idempotency_key)


@router.post("/chat/images/edits", response_model=ChatRunDescriptor, status_code=status.HTTP_202_ACCEPTED)
async def edit_image(
    payload: ImageEditRequest,
    idempotency_key: UUID = Header(alias="Idempotency-Key"),
    principal: Principal = Depends(require_scopes("native:images:write", "native:assets:read")),
):
    return await admit(payload, principal=principal, idempotency_key=idempotency_key, input_asset_id=payload.input_asset_id)


@router.get("/chat/images/gallery", response_model=image_gallery.GalleryPage, response_model_exclude_unset=True)
async def list_image_gallery(
    response: Response,
    view: image_gallery.GalleryView = "shared",
    limit: int = Query(default=24, ge=1, le=50),
    before: str | None = Query(default=None, min_length=1, max_length=128),
    principal: Principal = Depends(require_scopes("native:runs:read")),
):
    """List completed organization shares or the caller's own project images."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await image_gallery.list_items(principal, view=view, limit=limit, before=before)
    except (durable_errors.DurableRunError, SQLAlchemyError) as exc:
        raise image_error(exc) from exc


@router.put("/chat/images/runs/{run_id}/share", response_model=image_gallery.GalleryItem,
            response_model_exclude_unset=True)
async def share_image_run(
    run_id: UUID,
    body: image_gallery.ShareImage,
    response: Response,
    principal: Principal = Depends(require_scopes("native:images:write")),
):
    """Publish or unpublish a completed image run owned by the caller's project."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await image_gallery.set_shared(principal, run_id=str(run_id), shared=body.shared)
    except (durable_errors.DurableRunError, SQLAlchemyError) as exc:
        raise image_error(exc) from exc


@router.get("/chat/images/gallery/{run_id}/assets/{asset_id}", response_class=StreamingResponse,
            responses={304: {"description": "The cached representation is current"}})
async def download_gallery_image(
    run_id: UUID,
    asset_id: UUID,
    variant: Variant | None = Query(default=None, description="WebP thumb (512 px) or preview (1600 px)"),
    if_none_match: str | None = Header(default=None),
    principal: Principal = Depends(require_scopes("native:runs:read")),
):
    """Stream one authorized generated output, never an input or unrelated asset."""
    try:
        asset = await image_gallery.find_asset(principal, run_id=str(run_id), asset_id=str(asset_id))
        return await image_response(asset, variant=variant, if_none_match=if_none_match,
                                    headers={"Content-Security-Policy": "default-src 'none'; sandbox"})
    except (durable_errors.DurableRunError, assets.AssetError, ChatStorageUnavailable, SQLAlchemyError) as exc:
        raise image_error(exc) from exc
