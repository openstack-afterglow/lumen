"""Finite media source pins and pre-I/O authority fences.

Read Keystone before acquiring payer, batch, provider configuration or run locks.
Recheck short-lived authority, key state and source pins before dispatch.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from time import monotonic

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from lumen.models.chat_assets import ChatAsset, ChatRunAsset
from lumen.models.chat_batches import ChatBatch, ChatBatchItem
from lumen.models.chat_runs import ChatRun
from lumen.services.api_key_store import ApiKeyAuthorityUnavailable, ApiKeyForbidden, authorize_api_key_in_transaction
from lumen.services.inference_authority import (
    DispatchApproval,
    StaleDispatchApproval,
    check_dispatch,
    preflight_dispatch,
    read_dispatch_candidate,
)
from lumen.services.providers import audio_transport, image_transport
from lumen.services.worker_routing import lock_open_batch

from . import budgets
from .common import _factory, _payload
from .errors import DurableRunInputError
from .lifecycle import _require_owned_running_lease

_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})
# Terminal item states no longer protect a source asset from deletion.
_ACTIVE_ITEM_STATES = ("pending", "queued", "running")
# Why no new provider I/O may begin; recorded as the canceled run's error_code.
IO_BLOCKED = frozenset({"canceled", "batch_expired", "batch_inactive"})
# A locked start that outlives its 5 s approval re-reads authority instead of failing as revoked.
_DISPATCH_ATTEMPTS = 3
logger = logging.getLogger(__name__)


class MediaAuthorizationRevoked(DurableRunInputError):
    """The accepted credential no longer authorizes this Batch run; raised before any I/O."""


class MediaDispatchStale(MediaAuthorizationRevoked):
    """Every attempt's approval expired before dispatch; authority was never denied. Raised before any I/O."""


def _revoked(exc: ApiKeyForbidden) -> MediaAuthorizationRevoked:
    if isinstance(exc, StaleDispatchApproval):
        return MediaDispatchStale("media authorization check expired before dispatch")
    return MediaAuthorizationRevoked("media credential is no longer authorized")


async def authorize_media_in_transaction(
    session: AsyncSession, *, user_id: str, project_id: str,
    api_key_id: int | None, required_scopes: tuple[str, ...],
    allowed_scopes: frozenset[str] | None = None,
    credential_authority: dict | None = None,
) -> None:
    """Map the shared credential fence into finite media's safe input error contract.

    ``allowed_scopes`` is authority the caller resolved before taking row locks, so a
    locked transaction does not wait on the identity directory.
    """
    if allowed_scopes is not None:
        if not allowed_scopes.issuperset(required_scopes):
            raise MediaAuthorizationRevoked("media credential is no longer authorized")
        return
    try:
        await authorize_api_key_in_transaction(session, user_id=user_id, project_id=project_id,
            api_key_id=api_key_id, required_scopes=required_scopes, credential_authority=credential_authority)
    except ApiKeyForbidden as exc:
        raise MediaAuthorizationRevoked("media credential is no longer authorized") from exc
    except ApiKeyAuthorityUnavailable as exc:
        raise DurableRunInputError("inference_authority_unavailable") from exc


def _source_matches(asset: ChatAsset, *, run_kind: str, pricing: dict) -> bool:
    if run_kind == "image":
        return asset.mime_type in _IMAGE_MIMES and 0 < asset.size_bytes <= image_transport._MAX_SOURCE_BYTES
    from .audio import _duration

    try:
        duration = _duration({"mime_type": asset.mime_type, "size_bytes": asset.size_bytes,
                              "media_metadata": asset.media_metadata})
    except DurableRunInputError:
        return False
    return (asset.mime_type in audio_transport._INPUT_FORMATS
            and asset.size_bytes <= pricing.get("max_source_bytes", audio_transport._MAX_INPUT_BYTES)
            and duration == pricing["max_duration_ms"])


async def lock_media_source_in_transaction(
    session: AsyncSession, *, asset_id: str, user_id: str, project_id: str, run_kind: str,
    pricing: dict, batch_id: str | None = None, run_id: str | None = None,
) -> ChatAsset:
    """Lock an owned source; a deleting asset is usable only with an accepted pin.

    New reuse requires ``clean``. An active Batch item that already pinned this
    asset (materialization) or the run's own input binding (execution) keeps a
    later-deleted source usable; nothing here clears the deletion intent.
    """
    asset = (await session.execute(select(ChatAsset).where(ChatAsset.id == asset_id,
        ChatAsset.user_id == user_id, ChatAsset.project_id == project_id)
        .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if asset is None or asset.status not in {"clean", "deleting"}:
        raise DurableRunInputError("source media is unavailable")
    if asset.status == "deleting":
        pinned = None
        if run_id is not None:
            pinned = await session.scalar(select(ChatRunAsset.asset_id).where(ChatRunAsset.run_id == run_id,
                ChatRunAsset.asset_id == asset_id, ChatRunAsset.purpose == "input"))
        elif batch_id is not None:
            pinned = await session.scalar(select(ChatBatchItem.input_asset_id).where(
                ChatBatchItem.batch_id == batch_id, ChatBatchItem.input_asset_id == asset_id,
                ChatBatchItem.state.in_(_ACTIVE_ITEM_STATES)).limit(1))
        if pinned is None:
            raise DurableRunInputError("source media is unavailable")
    if not _source_matches(asset, run_kind=run_kind, pricing=pricing):
        raise DurableRunInputError("source media changed")
    return asset


def image_input_ids(payload: dict) -> tuple[str, ...]:
    """Ordered source IDs followed by the optional overlay ID."""
    return tuple(asset_id for asset_id in (
        payload.get("source_asset_id"), *(payload.get("additional_source_asset_ids") or ()),
        payload.get("mask_asset_id"), payload.get("markup_asset_id"),
    ) if asset_id is not None)


def _blocked_reason(run: ChatRun, batch: ChatBatch | None, *, batch_open: bool) -> str | None:
    if run.cancel_requested_at is not None:
        return "canceled"
    if run.batch_id is None or batch_open:
        return None
    if batch is not None and batch.status in {"cancelling", "cancelled"}:
        return "canceled"
    expires_at = batch.expires_at if batch is not None else None
    if batch is not None and (batch.status == "expired" or (expires_at is not None and (
            expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=UTC)) <= datetime.now(UTC))):
        return "batch_expired"
    return "batch_inactive"


async def lock_media_run_for_io(session: AsyncSession, run_id: str, *, owner: str) -> tuple[ChatRun, str | None]:
    """Lock batch (if any) before run; a non-None reason means no new provider I/O may begin."""
    batch_id = await session.scalar(select(ChatRun.batch_id).where(ChatRun.id == run_id))
    batch_open = await lock_open_batch(session, batch_id) if batch_id is not None else True
    # lock_open_batch loaded the row with populate_existing; this is an identity-map read.
    batch = await session.get(ChatBatch, batch_id) if batch_id is not None else None
    run = (await session.execute(select(ChatRun).where(ChatRun.id == run_id)
        .with_for_update().execution_options(populate_existing=True))).scalar_one()
    _require_owned_running_lease(run, owner)
    if run.batch_id != batch_id:
        raise DurableRunInputError("media batch identity changed")
    return run, _blocked_reason(run, batch, batch_open=batch_open)


def _media_scopes(run: ChatRun) -> tuple[str, ...]:
    scopes = _payload(run).get("required_scopes")
    if not isinstance(scopes, list) or not scopes:
        raise DurableRunInputError("batch media scopes are unavailable")
    return tuple(scopes)


async def prepare_media_dispatch(factory, run_id: str, *, owner: str,
                                 segment_id: str | None = None) -> DispatchApproval | None:
    async with factory() as session:
        run = (await read_dispatch_candidate(session, run_id, segment_id) if segment_id is not None
               else await session.get(ChatRun, run_id))
        if run is None or run.cancel_requested_at is not None:
            return None
        _require_owned_running_lease(run, owner)
        try:
            return await preflight_dispatch(session, run, _media_scopes(run))
        except ApiKeyForbidden as exc:
            raise MediaAuthorizationRevoked("media credential is no longer authorized") from exc
        except ApiKeyAuthorityUnavailable as exc:
            raise DurableRunInputError("inference_authority_unavailable") from exc


async def validate_batch_media_io_in_transaction(session: AsyncSession, run: ChatRun,
                                                 approval: DispatchApproval | None) -> DispatchApproval:
    """Perform only DB checks while holding the dispatch locks."""
    from .admission import _lock_run_configurations

    try:
        verified = await check_dispatch(session, run, approval)
    except ApiKeyForbidden as exc:
        raise _revoked(exc) from exc
    await _lock_run_configurations(session, run.capability_snapshot, model_name=run.model_name)
    payload = _payload(run)
    source_ids = (image_input_ids(payload) if run.run_kind == "image" else
                  (payload["input_asset_id"],) if payload.get("input_asset_id") is not None else ())
    for source_id in sorted(set(source_ids)):
        await lock_media_source_in_transaction(session, asset_id=source_id, user_id=run.user_id,
            project_id=run.project_id, run_kind=run.run_kind, pricing=run.pricing_snapshot, run_id=run.id)
    return verified


def require_media_dispatch_fresh(approval: DispatchApproval) -> None:
    try:
        approval.require_fresh()
    except ApiKeyForbidden as exc:
        raise _revoked(exc) from exc


async def with_fresh_media_dispatch[T](
    factory, run_id: str, *, owner: str, segment_id: str | None,
    operation: Callable[[DispatchApproval | None], Awaitable[T]],
) -> T:
    """Run a locked pre-I/O transaction under a new approval per attempt.

    The approval window covers the authority read and the lock waits. Concurrent runs of one
    payer serialize on its pool row, so a wait can outlive the window without any revocation.
    Only an expired approval is retried: a denied or changed authority still fails at once,
    and the transaction rolls back before any provider I/O or reservation commits.
    """
    for attempt in range(1, _DISPATCH_ATTEMPTS + 1):
        began = monotonic()
        approval = await prepare_media_dispatch(factory, run_id, owner=owner, segment_id=segment_id)
        authorized = monotonic()
        try:
            return await budgets.retry_deadlocks(lambda approval=approval: operation(approval))
        except MediaDispatchStale:
            logger.warning("media dispatch approval expired run_id=%s attempt=%d authority_seconds=%.2f locked_seconds=%.2f",
                           run_id, attempt, authorized - began, monotonic() - authorized)
            if attempt == _DISPATCH_ATTEMPTS:
                raise
    raise AssertionError("unreachable")


async def media_io_allowed(run_id: str, *, owner: str) -> tuple[str | None, bool]:
    """Fence before source object reads; returns ``(blocked_reason, is_batch)``.

    The provider-start transaction repeats the fence; only Batch runs may read a
    source deleted after its accepted pin.
    """
    async def transaction(approval: DispatchApproval | None):
        async with _factory()() as session, session.begin():
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            run, blocked = await lock_media_run_for_io(session, run_id, owner=owner)
            if blocked is None:
                verified = await validate_batch_media_io_in_transaction(session, run, approval)
                require_media_dispatch_fresh(verified)
            return blocked, run.batch_id is not None
    return await with_fresh_media_dispatch(_factory(), run_id, owner=owner, segment_id=None, operation=transaction)


def confirmed_media_rejection(exc: BaseException) -> int | None:
    """Upstream HTTP status of a media refusal proven to precede inference, else None (unknown)."""
    from .api_completion import _REJECTION_STATUSES

    status = getattr(exc, "status_code", None)
    if (isinstance(exc, (image_transport.ImageTransportError, audio_transport.AudioTransportError))
            and type(status) is int and status in _REJECTION_STATUSES):
        return status
    return None


_REJECTION_SUFFIX = re.compile(r"\(HTTP (\d{3})\)$")


def rejection_message(status: int) -> str:
    """Terminal safe message of a confirmed refusal; carries only the numeric upstream status."""
    return f"upstream provider rejected the request (HTTP {status})"


def rejection_http_response(safe_message: str | None) -> tuple[int, str, str]:
    """``(status, error type, message)`` a caller receives for a ``provider_rejected`` media run.

    Refusals of the caller's request (400/413/415/422) are 400; an upstream rate limit stays 429; credential
    or model-configuration refusals (401/403/404) are the operator's problem and surface as 502.
    """
    match = _REJECTION_SUFFIX.search(safe_message or "")
    upstream = int(match.group(1)) if match else None
    message = safe_message or "upstream provider rejected the request"
    if upstream in {400, 413, 415, 422}:
        return 400, "invalid_request_error", message
    if upstream == 429:
        return 429, "rate_limit_error", message
    return 502, "api_error", message
