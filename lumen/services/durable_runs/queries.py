"""Owner-scoped durable run and event readers."""

import json
from typing import Any

from sqlalchemy import select

from lumen.crypto import decrypt_chat_content
from lumen.models.chat_assets import ChatAsset, ChatRunAsset
from lumen.models.chat_contracts import ChatRunDescriptor, ChatRunEvent, ChatRunResponse
from lumen.models.chat_runs import ChatRun, ChatTempThread
from lumen.services.conversation_store import project_public_execution
from lumen.services.run_store import (
    NONTERMINAL,
    RunStoreError,
    load_owned_run,
    read_public_activity_events,
    replay_events,
)

from .common import _factory, _now, descriptor
from .errors import DurableRunCursorExpired, DurableRunError, DurableRunNotFound


async def owned_run_history_domain(*, run_id: str, project_id: str, user_id: str) -> str | None:
    """Read admission's verified history domain without widening run ownership."""
    async with _factory()() as session:
        snapshot = await session.scalar(
            select(ChatRun.capability_snapshot).where(
                ChatRun.id == run_id, ChatRun.project_id == project_id, ChatRun.user_id == user_id,
            )
        )
        if snapshot is None:
            raise DurableRunNotFound("chat run was not found")
        domain_id = snapshot.get("history_domain_id")
        return domain_id if isinstance(domain_id, str) and domain_id else None


async def owned_run_cancel_scopes(*, run_id: str, project_id: str, user_id: str) -> tuple[str, ...]:
    from lumen.services.inference_authority import cancel_run_scopes

    async with _factory()() as session:
        try:
            run = await load_owned_run(session, run_id, user_id=user_id, project_id=project_id)
        except RunStoreError as exc:
            raise DurableRunNotFound(str(exc)) from exc
        payload = json.loads(decrypt_chat_content(run.request_payload)) if run.request_payload else {}
        return cancel_run_scopes(run, payload)


def _output_asset(asset: ChatAsset) -> dict:
    url = f"/v1/assets/{asset.id}/download"
    output = {"asset_id": asset.id, "mime_type": asset.mime_type, "size_bytes": asset.size_bytes, "download_url": url}
    if asset.mime_type.startswith("image/"):
        metadata = asset.media_metadata or {}
        output.update(width=metadata.get("width"), height=metadata.get("height"),
                      thumbnail_url=f"{url}?variant=thumb", preview_url=f"{url}?variant=preview")
    return output


async def owned_run_response(*, run_id: str, project_id: str, user_id: str) -> ChatRunResponse:
    factory = _factory()
    async with factory() as session:
        try:
            run = await load_owned_run(session, run_id, user_id=user_id, project_id=project_id)
        except RunStoreError as exc:
            raise DurableRunNotFound(str(exc)) from exc
        output_assets = []
        if run.run_kind in {"image", "tts"} and run.usage_reconciled_at is not None:
            rows = (await session.execute(
                select(ChatAsset)
                .join(ChatRunAsset, ChatRunAsset.asset_id == ChatAsset.id)
                .where(ChatRunAsset.run_id == run.id, ChatRunAsset.purpose == "output",
                       ChatAsset.user_id == user_id, ChatAsset.project_id == project_id,
                       ChatAsset.status == "clean")
                .order_by(ChatRunAsset.created_at, ChatAsset.id)
            )).scalars().all()
            output_assets = [_output_asset(asset) for asset in rows]
        return ChatRunResponse(
            run_id=run.id,
            model_name=run.model_name if run.run_kind == "image" else None,
            status=run.status,
            conversation_id=run.conversation_id,
            temp_thread_id=run.temp_thread_id,
            run_kind=getattr(run, "run_kind", None) or "completion",
            effective_features=(run.capability_snapshot or {}).get("effective_features", {}),
            output_assets=output_assets,
            last_seq=run.last_seq,
            terminal=run.status not in NONTERMINAL,
        )


async def active_run_descriptors(*, conversation_id: str, project_id: str, user_id: str) -> list[ChatRunDescriptor]:
    factory = _factory()
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    select(ChatRun)
                    .where(
                        ChatRun.conversation_id == conversation_id,
                        ChatRun.project_id == project_id,
                        ChatRun.user_id == user_id,
                        ChatRun.status.in_(NONTERMINAL),
                    )
                    .order_by(ChatRun.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        return [descriptor(row) for row in rows]


async def active_run_descriptors_for_owner(*, project_id: str, user_id: str) -> list[ChatRunDescriptor]:
    """Return the owner's server-authoritative nonterminal run snapshot."""

    factory = _factory()
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    select(ChatRun)
                    .where(
                        ChatRun.project_id == project_id,
                        ChatRun.user_id == user_id,
                        ChatRun.status.in_(NONTERMINAL),
                    )
                    .order_by(ChatRun.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        return [descriptor(row) for row in rows]


async def owned_temp_thread(*, thread_id: str, project_id: str, user_id: str) -> dict[str, Any]:
    factory = _factory()
    async with factory() as session:
        row = (
            await session.execute(
                select(ChatTempThread).where(
                    ChatTempThread.id == thread_id,
                    ChatTempThread.project_id == project_id,
                    ChatTempThread.user_id == user_id,
                    ChatTempThread.expires_at > _now(),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise DurableRunNotFound("temporary chat thread was not found")
        try:
            history = json.loads(decrypt_chat_content(row.history))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise DurableRunError("temporary chat history is invalid") from exc
        if not isinstance(history, list):
            raise DurableRunError("temporary chat history is invalid")
        latest = (
            await session.execute(
                select(ChatRun)
                .where(ChatRun.temp_thread_id == row.id, ChatRun.project_id == project_id, ChatRun.user_id == user_id)
                .order_by(ChatRun.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        latest_execution = None
        if latest is not None:
            public_activity = await read_public_activity_events(session, [latest.id])
            latest_execution = {
                "run_id": latest.id, "run_kind": latest.run_kind or "completion",
                "status": latest.status, "model_name": latest.model_name,
                **project_public_execution(public_activity[latest.id], durations_ms={}, last_seq=latest.last_seq),
            }
        return {
            "temp_thread_id": row.id,
            "public_history": history,
            "active_run": descriptor(latest).model_dump(mode="json")
            if latest and latest.status in NONTERMINAL
            else None,
            "latest_run": descriptor(latest).model_dump(mode="json") if latest else None,
            "latest_run_execution": latest_execution,
        }


async def owned_events(
    *, run_id: str, project_id: str, user_id: str, after_seq: int
) -> tuple[list[ChatRunEvent], bool]:
    factory = _factory()
    async with factory() as session:
        try:
            run = await load_owned_run(session, run_id, user_id=user_id, project_id=project_id)
            if run.run_scope == "temp" and run.temp_thread_id is None:
                raise DurableRunCursorExpired("temporary chat event journal has expired")
            events = await replay_events(session, run, after_seq=after_seq)
        except RunStoreError as exc:
            if "cursor" in str(exc):
                raise DurableRunCursorExpired(str(exc)) from exc
            raise DurableRunNotFound(str(exc)) from exc
        return events, run.status not in NONTERMINAL
