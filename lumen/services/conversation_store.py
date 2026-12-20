"""빌트인 AI 채팅 대화/메시지 저장소 (MySQL chat_conversations / chat_messages).

⚠️ IDOR 방어: 모든 조회/수정 경로에서 대화의 user_id 가 호출자 token_info 의 user_id 와
일치하는지 검증한다(프로젝트 무관 — 한 사용자의 대화는 프로젝트가 달라도 본인 것).
타 사용자 대화 접근은 ConversationForbidden(403), 미존재는 ConversationNotFound(404).
project_id 는 생성 시점 활성 프로젝트를 메타로 보존할 뿐 소유권 판정에는 쓰지 않는다.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import aliased

from lumen.crypto import decrypt_chat_content, encrypt_chat_content
from lumen.db import get_session_factory, is_db_available, mark_db_unhealthy
from lumen.models.chat_db import (
    ChatConversation,
    ChatConversationActivePath,
    ChatConversationMessage,
    ChatMessage,
    ChatMessageGraph,
    ChatWorkspace,
)
from lumen.models.chat_runs import ChatRun, ChatRunSegment, ChatRunTurn
from lumen.services.domain_scope import scope_clause, scope_matches
from lumen.services.message_graph import (
    MessageGraphError,
    ancestor_message_ids,
    append_active_message,
    graph_matches_conversation,
    reachable_message_clause,
    register_message,
    replace_active_path,
)
from lumen.services.message_parts import deserialize_parts, serialize_parts
from lumen.services.message_timestamps import message_timestamps
from lumen.services.run_store import NONTERMINAL, PublicActivityRead, read_public_activity_events
from lumen.services.workspace_store import WorkspaceForbidden

logger = logging.getLogger(__name__)


def _enc(value: str | None) -> str | None:
    """평문 → chat_content 암호문. None/빈 문자열은 그대로."""
    return encrypt_chat_content(value) if value else value


def _dec(value: str | None) -> str | None:
    """암호문 → 평문(prefix 없으면 평문 passthrough). None 안전."""
    return decrypt_chat_content(value) if value else value


def _enc_json(value: list | dict | None) -> str | None:
    """tool_calls(JSON 직렬화) → 암호문. None 은 그대로."""
    if value is None:
        return None
    return encrypt_chat_content(json.dumps(value, ensure_ascii=False))


def _dec_json(value: str | None) -> list | dict | None:
    """암호문 → JSON 파싱. None/파싱 실패는 None."""
    if not value:
        return None
    try:
        return json.loads(decrypt_chat_content(value))
    except (json.JSONDecodeError, ValueError, TypeError):
        logger.warning("tool_calls 복호화/파싱 실패")
        return None


class ChatStorageUnavailable(RuntimeError):
    """chat DB 미구성/장애 — fail-closed(503)."""


class ConversationNotFound(LookupError):
    """대화 미존재 — 404."""


class ConversationForbidden(PermissionError):
    """대화 소유자 불일치(타 프로젝트/타 사용자) — 403."""


class WorkspaceNotFound(LookupError):
    """대상 프로젝트 미존재 — 404."""


class ConversationRunActive(RuntimeError):
    """A nonterminal durable run owns the conversation's active branch."""

    code = "conversation_run_active"


class HistoryIndexUnavailable(RuntimeError):
    """The active-path backfill has not completed for this conversation."""

    code = "history_index_unavailable"


class HistoryRevisionChanged(RuntimeError):
    """A cursor was minted for an obsolete selected-path revision."""

    code = "history_revision_changed"


def _require_db():
    if not is_db_available():
        raise ChatStorageUnavailable("chat DB 를 사용할 수 없습니다")
    factory = get_session_factory()
    if factory is None:
        raise ChatStorageUnavailable("chat DB 가 구성되지 않았습니다")
    return factory


def _iso(dt) -> str | None:
    if dt is None:
        return None
    utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc.isoformat().replace("+00:00", "Z")


def _local_iso(dt) -> str | None:
    return dt.isoformat() if dt is not None else None


def _conv_public(row: ChatConversation) -> dict:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "user_id": row.user_id,
        "title": _dec(row.title),
        "title_source": row.title_source,
        "title_status": row.title_status,
        "title_revision": row.title_revision,
        "model_name": row.model_name,
        "workspace_id": row.workspace_id,
        "active_leaf_id": row.active_leaf_id,
        "history_revision": int(row.history_revision or 0),
        "parent_conversation_id": row.parent_conversation_id,
        "forked_from_message_id": row.forked_from_message_id,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _msg_public(row: ChatMessage, *, execution: dict | None = None, conversation_id: str | None = None) -> dict:
    parts = (
        [part.model_dump(by_alias=True, exclude_none=True) for part in deserialize_parts(row.parts)]
        if row.parts is not None
        else None
    )
    citations = [part for part in parts or [] if part["type"] == "citation"] or _dec_json(row.citations)
    return {
        "id": row.id,
        "conversation_id": conversation_id if conversation_id is not None else row.conversation_id,
        "role": row.role,
        "parent_id": row.parent_id,
        "content": _dec(row.content),
        "tool_calls": _dec_json(row.tool_calls),
        "citations": citations,
        "reasoning": _dec(row.reasoning),
        "attachments": _dec_json(row.attachments),
        "parts": parts,
        "status": row.status,
        "token_prompt": row.token_prompt,
        "token_completion": row.token_completion,
        "execution": execution,
        "model_name": row.model_name,
        "created_at": _iso(row.created_at),
        "created_at_local": _local_iso(row.created_at_local),
        "created_timezone": row.created_timezone,
    }


async def _load_owned(
    session, conv_id: str, user_id: str, project_id: str, *,
    domain_id: str | None = None, for_update: bool = False,
) -> ChatConversation:
    """Load a conversation owned by the caller in their history scope."""
    row = await session.get(ChatConversation, conv_id, with_for_update=for_update, populate_existing=for_update)
    if row is None:
        raise ConversationNotFound(f"대화 {conv_id} 를 찾을 수 없습니다")
    if row.user_id != user_id or not scope_matches(
        row.domain_id, row.project_id, domain_id=domain_id, project_id=project_id,
    ):
        raise ConversationForbidden("대화에 접근할 권한이 없습니다")
    return row


async def _load_owned_workspace(session, workspace_id: int, user_id: str) -> ChatWorkspace:
    """Validate the selected workspace in the caller's transaction."""
    row = await session.get(ChatWorkspace, workspace_id)
    if row is None:
        raise WorkspaceNotFound(f"프로젝트 {workspace_id} 를 찾을 수 없습니다")
    if row.owner_user_id != user_id:
        raise WorkspaceForbidden("프로젝트에 접근할 권한이 없습니다")
    return row


async def create_conversation(
    *, project_id: str, user_id: str, title: str | None, model_name: str | None,
    workspace_id: int | None = None, domain_id: str | None = None,
) -> dict:
    factory = _require_db()
    title_value = title if title is not None else None
    row = ChatConversation(
        graph_id=str(uuid.uuid4()),
        id=str(uuid.uuid4()),
        project_id=project_id,
        domain_id=domain_id,
        user_id=user_id,
        title=_enc(title_value),
        title_source="explicit" if title is not None else "auto",
        title_status="ready" if title is not None else "idle",
        title_revision=0,
        model_name=(model_name or None),
        workspace_id=workspace_id,
        history_revision=0,
        history_index_ready=True,
    )
    try:
        async with factory() as session, session.begin():
            if workspace_id is not None:
                await _load_owned_workspace(session, workspace_id, user_id)
            session.add(ChatMessageGraph(id=row.graph_id, user_id=user_id, project_id=project_id, domain_id=domain_id))
            await session.flush()
            session.add(row)
            await session.flush()
            return _conv_public(row)
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


def _conversation_list_stmt(
    *, user_id: str, project_id: str, domain_id: str | None, limit: int, offset: int,
    after: tuple[datetime, str] | None,
):
    """Owner and scope filters always apply; ``after`` only narrows the page start."""
    stmt = select(ChatConversation).where(
        ChatConversation.user_id == user_id,
        scope_clause(ChatConversation.domain_id, ChatConversation.project_id,
                     domain_id=domain_id, project_id=project_id),
    )
    if after is not None:
        updated_at, conversation_id = after
        # DATETIME is stored as naive UTC; the driver ignores tzinfo when binding.
        boundary = updated_at.astimezone(UTC).replace(tzinfo=None) if updated_at.tzinfo else updated_at
        # ``<=`` keeps one index range on updated_at; the id comparison splits equal timestamps.
        stmt = stmt.where(
            ChatConversation.updated_at <= boundary,
            or_(ChatConversation.updated_at < boundary, ChatConversation.id < conversation_id),
        )
    # id breaks updated_at ties (DATETIME has second precision), so offset and keyset pages agree.
    stmt = stmt.order_by(ChatConversation.updated_at.desc(), ChatConversation.id.desc()).limit(min(limit, 200))
    return stmt if after is not None else stmt.offset(max(offset, 0))


async def list_conversations(
    *, user_id: str, project_id: str, limit: int = 50, offset: int = 0, domain_id: str | None = None,
    after: tuple[datetime, str] | None = None,
) -> list[dict]:
    """List the user's conversations in the verified domain and legacy origin.

    ``after`` is the exclusive ``(updated_at, id)`` position of the previous page's last row.
    It replaces ``offset`` and never widens access: the same owner and scope filters run in SQL.
    """
    factory = _require_db()
    try:
        async with factory() as session:
            stmt = _conversation_list_stmt(
                user_id=user_id, project_id=project_id, domain_id=domain_id,
                limit=limit, offset=offset, after=after,
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [_conv_public(r) for r in rows]
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def search_conversations(
    *, user_id: str, project_id: str, query: str, limit: int = 20, domain_id: str | None = None,
) -> list[dict]:
    """Search decrypted titles only after authorization in the database."""
    normalized_query = query.strip().casefold()
    factory = _require_db()
    try:
        async with factory() as session:
            rows = (
                await session.execute(
                    select(ChatConversation)
                    .where(
                        ChatConversation.user_id == user_id,
                        scope_clause(ChatConversation.domain_id, ChatConversation.project_id,
                                     domain_id=domain_id, project_id=project_id),
                    )
                    .order_by(ChatConversation.updated_at.desc())
                )
            ).scalars()
            results: list[dict] = []
            for row in rows:
                public = _conv_public(row)
                title = (public.get("title") or "새 대화").casefold()
                if normalized_query and normalized_query not in title:
                    continue
                results.append(public)
                if len(results) >= min(max(limit, 1), 50):
                    break
            return results
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def get_conversation(conv_id: str, *, user_id: str, project_id: str, domain_id: str | None = None) -> dict:
    factory = _require_db()
    try:
        async with factory() as session:
            row = await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id)
            return _conv_public(row)
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def delete_conversation(conv_id: str, *, user_id: str, project_id: str, domain_id: str | None = None) -> None:
    factory = _require_db()
    try:
        async with factory() as session, session.begin():
            # A fresh statement snapshot after the graph lock is essential: two
            # deletes of different mappings must not both see the other's old row.
            await session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            row = await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id, for_update=True)
            # Admission requires this conversation lock. A committed active run
            # is enough to reject deletion; do not wait on a worker's run lock
            # while it may be inserting a message with a conversation FK.
            active = await session.scalar(
                select(ChatRun.id).where(
                    ChatRun.conversation_id == conv_id, ChatRun.status.in_(NONTERMINAL)
                )
            )
            if active is not None:
                raise ConversationRunActive("conversation has an active run")
            graph = await session.get(ChatMessageGraph, row.graph_id, with_for_update=True)
            if graph is None or not graph_matches_conversation(graph, row):
                raise ConversationForbidden("conversation graph owner does not match")
            await session.delete(row)
            await session.flush()
            remaining = await session.scalar(
                select(ChatConversation.id).where(ChatConversation.graph_id == graph.id).limit(1)
            )
            if remaining is None:
                # Graph deletion cascades immutable messages and their asset links
                # only after the final conversation mapping has gone away.
                await session.delete(graph)
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def update_title(
    conv_id: str, *, user_id: str, project_id: str, title: str | None, domain_id: str | None = None,
) -> dict:
    """Persist a user-authored title and fence every pending automatic result."""
    factory = _require_db()
    try:
        async with factory() as session, session.begin():
            row = await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id, for_update=True)
            row.title = _enc(title or None)
            row.title_source = "explicit"
            row.title_status = "ready"
            row.title_revision = int(row.title_revision or 0) + 1
            await session.flush()
            return _conv_public(row)
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def set_workspace(
    conv_id: str, *, user_id: str, project_id: str, workspace_id: int | None, domain_id: str | None = None,
) -> dict:
    """Assign or unassign a conversation after validating workspace ownership."""
    factory = _require_db()
    try:
        async with factory() as session, session.begin():
            row = await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id)
            if workspace_id is not None:
                await _load_owned_workspace(session, workspace_id, user_id)
            row.workspace_id = workspace_id
            await session.flush()
            return _conv_public(row)
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


def _activity_category(source: object) -> str:
    return {
        "builtin": "기본 도구",
        "managed": "관리형 도구",
        "custom_http": "커스텀 도구",
        "mcp": "MCP",
        "catalog": "도구 준비",
        "workspace": "워크스페이스",
        "agent": "에이전트",
    }.get(source if isinstance(source, str) else "", "도구")


def _project_run_activity(events: list, *, durations_ms: dict[str, int]) -> list[dict]:
    """Project durable, display-safe reasoning and tool events in journal order."""
    activity: list[dict] = []
    by_id: dict[str, dict] = {}
    tool_started_at = {}
    for event in events:
        payload = event.payload.model_dump(mode="json")
        base = {"seq": event.seq, "createdAt": _iso(event.created_at)}
        if event.type == "run.stage.changed":
            activity.append({
                **base, "id": f"stage:{event.seq}", "kind": "stage",
                "stage": payload["stage"], "toolName": payload.get("tool_name"),
            })
        elif event.type == "model_fallback":
            activity.append({**base, "id": f"model_fallback:{event.seq}", **payload})
        elif event.type == "context.updated" and payload["phase"] in {"compacting", "compacted"}:
            activity.append({
                **base, "id": f"context:{event.seq}", "kind": "context",
                "phase": payload["phase"], "cause": payload.get("cause"),
                "beforeTokens": payload.get("before_tokens"), "afterTokens": payload.get("after_tokens"),
            })
        elif event.type == "tool.approval_required":
            item = {
                **base, "id": f"approval:{payload['call_id']}", "kind": "approval",
                "callId": payload["call_id"], "name": payload["name"],
                "arguments": payload["redacted_arguments"], "preview": payload["preview"],
                "effect": payload["effect"], "destination": payload.get("destination"),
                "expiresAt": payload["expires_at"], "decision": None, "decidedAt": None,
            }
            by_id[item["id"]] = item
            activity.append(item)
        elif event.type == "tool.approval_resolved":
            item = by_id.get(f"approval:{payload['call_id']}")
            if item is not None:
                item["decision"] = payload["decision"]
                item["decidedAt"] = payload["decided_at"]
        elif event.type == "child.created":
            item = {
                **base, "id": f"child:{payload['child_run_id']}", "kind": "child",
                "childRunId": payload["child_run_id"], "callId": payload["call_id"],
                "waitGroupId": payload["wait_group_id"], "agentId": payload["agent_id"],
                "access": payload["access"], "ordinal": payload["ordinal"],
                "initialStatus": payload["status"], "status": "requested",
                "errorCode": None, "summary": "", "artifacts": [],
            }
            by_id[item["id"]] = item
            activity.append(item)
        elif event.type == "child.completed":
            key = f"child:{payload['child_run_id']}"
            item = by_id.get(key)
            if item is None:
                item = {
                    **base, "id": key, "kind": "child", "childRunId": payload["child_run_id"],
                    "callId": payload["call_id"], "waitGroupId": payload["wait_group_id"],
                    "agentId": None, "access": None, "ordinal": None, "initialStatus": None,
                }
                by_id[key] = item
                activity.append(item)
            item.update(
                status=payload["status"], errorCode=payload.get("error_code"),
                summary=payload.get("summary", ""), artifacts=payload.get("artifacts", []),
            )
        elif event.type in {"run.completed", "run.failed", "run.canceled"}:
            activity.append({
                **base, "id": f"terminal:{event.seq}", "kind": "terminal",
                "status": payload["status"], "errorCode": payload.get("error_code"),
                "message": payload.get("safe_message"),
            })
        if event.type == "part.delta" and payload.get("part_type") == "reasoning":
            key = f"reasoning:{payload['message_id']}:{payload['part_index']}"
            item = by_id.get(key)
            if item is None:
                item = {
                    "id": key,
                    "kind": "reasoning",
                    "seq": event.seq,
                    "createdAt": _iso(event.created_at),
                    "text": "",
                    "active": False,
                }
                by_id[key] = item
                activity.append(item)
            item["text"] += payload["delta"]
        elif event.type == "part.completed":
            part = payload.get("part")
            if not isinstance(part, dict) or part.get("type") != "reasoning" or part.get("visibility") != "user":
                continue
            key = f"reasoning:{payload['message_id']}:{payload['part_index']}"
            item = by_id.get(key)
            if item is None:
                item = {
                    "id": key,
                    "kind": "reasoning",
                    "seq": event.seq,
                    "createdAt": _iso(event.created_at),
                    "text": part.get("text", ""),
                    "active": False,
                }
                by_id[key] = item
                activity.append(item)
            else:
                item["text"] = part.get("text", item["text"])
        elif event.type == "tool.call.started":
            tool_started_at[payload["call_id"]] = event.created_at
            source = payload.get("source")
            item = {
                "id": f"tool:{payload['call_id']}",
                "kind": "tool",
                "seq": event.seq,
                "createdAt": _iso(event.created_at),
                "callId": payload["call_id"],
                "name": payload["name"],
                "source": source if isinstance(source, str) else "builtin",
                "category": payload["category"]
                if isinstance(payload.get("category"), str)
                else _activity_category(source),
                "arguments": payload["arguments"],
                "status": "running",
                "content": [],
                "errorCode": None,
                "durationMs": None,
            }
            by_id[item["id"]] = item
            activity.append(item)
        elif event.type == "tool.call.progress":
            item = by_id.get(f"tool:{payload['call_id']}")
            if item is None or item["name"] != payload["name"] or item["status"] != "running":
                raise ValueError("tool progress has no active matching call")
            progress = item.setdefault("progress", [])
            if not progress or progress[-1] != payload["text"]:
                progress.append(payload["text"])
                del progress[:-32]
        elif event.type == "tool.call.completed":
            item = by_id.get(f"tool:{payload['call_id']}")
            if item is None:
                source = payload.get("source")
                item = {
                    "id": f"tool:{payload['call_id']}",
                    "kind": "tool",
                    "seq": event.seq,
                    "createdAt": _iso(event.created_at),
                    "callId": payload["call_id"],
                    "name": payload["name"],
                    "source": source if isinstance(source, str) else "builtin",
                    "category": payload["category"]
                    if isinstance(payload.get("category"), str)
                    else _activity_category(source),
                    "arguments": {},
                    "status": "running",
                    "content": [],
                    "errorCode": None,
                    "durationMs": None,
                }
                by_id[item["id"]] = item
                activity.append(item)
            item["status"] = payload["status"]
            item["content"] = payload["content"]
            item["errorCode"] = payload.get("error_code")
            duration = durations_ms.get(payload["call_id"])
            started = tool_started_at.get(payload["call_id"])
            item["durationMs"] = duration if duration is not None else (
                max(0, int((event.created_at - started).total_seconds() * 1000)) if started else None
            )
    return sorted(activity, key=lambda item: int(item["seq"]))


def project_public_execution(activity: PublicActivityRead, *, durations_ms: dict[str, int], last_seq: int) -> dict:
    """One public execution shape shared by indexed, legacy and temporary readers."""
    return {
        "last_seq": max(last_seq, max((event.seq for event in activity.events), default=0)),
        "started_at": next(
            (_iso(event.created_at) for event in activity.events if event.type == "run.started"), None,
        ),
        "activity_status": "unavailable" if activity.unavailable_code else "available",
        "activity_error_code": activity.unavailable_code,
        "activity": None if activity.unavailable_code else _project_run_activity(activity.events, durations_ms=durations_ms),
    }


def _public_run_model(run: ChatRun) -> dict[str, int]:
    model_row_id = (run.capability_snapshot or {}).get("model_id")
    return {"model_row_id": model_row_id} if model_row_id is not None else {}


async def list_messages(
    conv_id: str, *, user_id: str, project_id: str, limit: int = 200, offset: int = 0, domain_id: str | None = None,
) -> list[dict]:
    factory = _require_db()
    try:
        async with factory() as session:
            conversation = await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id)
            if not conversation.history_index_ready:
                raise HistoryIndexUnavailable("conversation history index is unavailable")
            stmt = (
                select(ChatMessage)
                .join(ChatConversationActivePath, ChatConversationActivePath.message_id == ChatMessage.id)
                .where(ChatConversationActivePath.conversation_id == conv_id, reachable_message_clause(conv_id))
                .order_by(ChatConversationActivePath.position.asc())
                .limit(min(limit, 500))
                .offset(max(offset, 0))
            )
            rows = (await session.execute(stmt)).scalars().all()
            message_ids = [row.id for row in rows]
            execution_by_message: dict[int, dict] = {}
            if message_ids:
                turn_rows = (
                    await session.execute(
                        select(ChatRunTurn, ChatRun)
                        .join(ChatRun, ChatRun.id == ChatRunTurn.run_id)
                        .where(
                            ChatRunTurn.assistant_message_id.in_(message_ids),
                            ChatRun.user_id == user_id,
                            ChatRun.project_id == project_id,
                        )
                    )
                ).all()
                runs_by_id: dict[str, ChatRun] = {}
                turns_by_run: dict[str, list[ChatRunTurn]] = {}
                for turn, run in turn_rows:
                    if turn.assistant_message_id is None:
                        continue
                    runs_by_id[run.id] = run
                    turns_by_run.setdefault(run.id, []).append(turn)
                final_message_by_run: dict[str, int] = {}
                for run_id, turns in turns_by_run.items():
                    final_turn = max(turns, key=lambda turn: turn.ordinal)
                    final_message_id = int(final_turn.assistant_message_id)
                    final_message_by_run[run_id] = final_message_id
                    run = runs_by_id[run_id]
                    try:
                        request = json.loads(_dec(run.request_payload) or "{}")
                        skill_ids = request.get("skill_ids", [])
                        skill_snapshot = request.get("skill_snapshot", [])
                    except (TypeError, ValueError):
                        skill_ids = []
                        skill_snapshot = []
                    skills = [
                        {"id": item["id"], "name": item["name"]}
                        for item in skill_snapshot
                        if isinstance(item, dict)
                        and isinstance(item.get("id"), int)
                        and isinstance(item.get("name"), str)
                    ]
                    execution_by_message[final_message_id] = {
                        "run_id": run.id,
                        "status": run.status,
                        "agent_id": run.agent_id,
                        **_public_run_model(run),
                        "skill_ids": skill_ids if isinstance(skill_ids, list) else [],
                        "skills": skills,
                    }
                if final_message_by_run:
                    segments = (
                        await session.execute(
                            select(ChatRunSegment).where(
                                ChatRunSegment.run_id.in_(set(final_message_by_run)),
                                ChatRunSegment.endpoint == "tool",
                                ChatRunSegment.call_id.is_not(None),
                            )
                        )
                    ).scalars()
                    durations_by_run: dict[str, dict[str, int]] = {}
                    for segment in segments:
                        if segment.call_id is None or segment.completed_at is None or segment.created_at is None:
                            continue
                        durations_by_run.setdefault(segment.run_id, {})[segment.call_id] = int(
                            max(0, (segment.completed_at - segment.created_at).total_seconds() * 1_000)
                        )
                    activity_by_run = await read_public_activity_events(session, list(final_message_by_run))
                    for run_id, final_message_id in final_message_by_run.items():
                        execution = execution_by_message[final_message_id]
                        durations = durations_by_run.get(run_id, {})
                        if durations:
                            execution["tool_durations_ms"] = durations
                        execution.update(project_public_execution(
                            activity_by_run[run_id], durations_ms=durations, last_seq=runs_by_id[run_id].last_seq,
                        ))
            return [_msg_public(row, execution=execution_by_message.get(row.id), conversation_id=conv_id) for row in rows]
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def list_messages_for_run(
    run_id: str,
    *,
    user_id: str,
    project_id: str,
) -> list[dict]:
    """Load the exact persisted user/assistant messages for one owned run."""
    factory = _require_db()
    try:
        async with factory() as session:
            run = (
                await session.execute(
                    select(ChatRun).where(
                        ChatRun.id == run_id,
                        ChatRun.user_id == user_id,
                        ChatRun.project_id == project_id,
                        ChatRun.conversation_id.is_not(None),
                    )
                )
            ).scalar_one_or_none()
            if run is None or run.user_message_id is None:
                return []
            turn_message_ids = list(
                (
                    await session.execute(
                        select(ChatRunTurn.assistant_message_id)
                        .where(ChatRunTurn.run_id == run.id, ChatRunTurn.assistant_message_id.is_not(None))
                        .order_by(ChatRunTurn.ordinal)
                    )
                ).scalars()
            )
            message_ids = [run.user_message_id, *turn_message_ids]
            rows = (
                await session.execute(
                    select(ChatMessage).where(
                        ChatMessage.id.in_(message_ids),
                        reachable_message_clause(run.conversation_id),
                    )
                )
            ).scalars()
            by_id = {row.id: row for row in rows}
            return [
                _msg_public(by_id[message_id], conversation_id=run.conversation_id)
                for message_id in message_ids if message_id in by_id
            ]
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def add_message(
    conv_id: str,
    *,
    role: str,
    content: str | None,
    tool_calls: list | None = None,
    citations: list | None = None,
    reasoning: str | None = None,
    attachments: list | None = None,
    parts: list[dict] | None = None,
    status: str = "complete",
    token_prompt: int = 0,
    token_completion: int = 0,
    parent_id: int | None = None,
    model_name: str | None = None,
    client_timezone: str | None = None,
    set_leaf: bool = False,
) -> dict:
    """Add a message and atomically append it to the selected path when requested."""
    factory = _require_db()
    created_at, created_at_local, created_timezone = message_timestamps(client_timezone)
    row = ChatMessage(
        conversation_id=conv_id,
        role=role,
        parent_id=parent_id,
        content=_enc(content),
        tool_calls=_enc_json(tool_calls),
        citations=_enc_json(citations),
        reasoning=_enc(reasoning),
        attachments=_enc_json(attachments),
        parts=serialize_parts(parts) if parts is not None else None,
        parts_version=1 if parts is not None else None,
        status=status,
        token_prompt=int(token_prompt),
        token_completion=int(token_completion),
        model_name=model_name,
        created_at=created_at,
        created_at_local=created_at_local,
        created_timezone=created_timezone,
    )
    try:
        async with factory() as session, session.begin():
            conv = (
                await session.execute(
                    select(ChatConversation).where(ChatConversation.id == conv_id).with_for_update()
                )
            ).scalar_one_or_none()
            if conv is None:
                raise ConversationNotFound(f"대화 {conv_id} 를 찾을 수 없습니다")
            if not conv.history_index_ready:
                raise HistoryIndexUnavailable("conversation history index is unavailable")
            if set_leaf and conv.active_leaf_id != parent_id:
                raise MessageGraphError("message parent is not the active leaf")
            row.graph_id = conv.graph_id
            session.add(row)
            await session.flush()
            await register_message(session, conversation_id=conv_id, message_id=row.id)
            if set_leaf:
                await append_active_message(
                    session,
                    conversation_id=conv_id,
                    parent_id=parent_id,
                    message_id=row.id,
                )
                conv.active_leaf_id = row.id
            return _msg_public(row)
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def complete_message_in_transaction(
    session,
    conv_id: str,
    *,
    message_id: int,
    content: str,
    reasoning: str | None,
    model_name: str,
    canonical_parts: list[dict] | None = None,
    status: str = "complete",
    token_prompt: int = 0,
    token_completion: int = 0,
) -> None:
    """Finalize a placeholder and project it only after its canonical body is durable."""
    from lumen.services.message_parts import serialize_parts

    if status not in {"complete", "failed", "canceled"}:
        raise ValueError("assistant message status is invalid")
    parts = canonical_parts
    if parts is None:
        parts = []
        if content:
            parts.append({"type": "text", "text": content})
        if reasoning:
            parts.append({"type": "reasoning", "text": reasoning, "visibility": "user"})
    conv = (
        await session.execute(select(ChatConversation).where(ChatConversation.id == conv_id).with_for_update())
    ).scalar_one_or_none()
    message = await session.get(ChatMessage, message_id)
    if message is None or message.conversation_id != conv_id or conv is None:
        raise ConversationNotFound(f"메시지 {message_id} 를 대화에서 찾을 수 없습니다")
    if not conv.history_index_ready:
        raise HistoryIndexUnavailable("conversation history index is unavailable")
    if conv.active_leaf_id != message.parent_id:
        raise MessageGraphError("assistant parent is not the active leaf")
    shared = await session.scalar(
        select(ChatConversationMessage.message_id).where(
            ChatConversationMessage.message_id == message_id,
            ChatConversationMessage.conversation_id != conv_id,
        ).limit(1)
    )
    if shared is not None:
        raise MessageGraphError("shared ancestor messages are immutable")
    message.content = _enc(content)
    message.reasoning = _enc(reasoning)
    message.parts = serialize_parts(parts) if parts else None
    message.parts_version = 1 if parts else None
    message.status = status
    message.model_name = model_name
    message.token_prompt = token_prompt
    message.token_completion = token_completion
    await append_active_message(
        session,
        conversation_id=conv_id,
        parent_id=message.parent_id,
        message_id=message.id,
    )
    conv.active_leaf_id = message.id


async def complete_message(
    conv_id: str,
    *,
    message_id: int,
    content: str,
    reasoning: str | None,
    model_name: str,
) -> None:
    """Finalize the worker-created assistant placeholder with canonical dual-write data."""
    factory = _require_db()
    try:
        async with factory() as session, session.begin():
            await complete_message_in_transaction(
                session,
                conv_id,
                message_id=message_id,
                content=content,
                reasoning=reasoning,
                model_name=model_name,
            )
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def get_active_path(conv_id: str, *, user_id: str, project_id: str, domain_id: str | None = None) -> dict:
    """Load the selected root-to-leaf path from its indexed projection."""
    factory = _require_db()
    try:
        async with factory() as session:
            conv = await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id)
            if not conv.history_index_ready:
                raise HistoryIndexUnavailable("conversation history index is unavailable")
            rows = (
                await session.execute(
                    select(ChatMessage)
                    .join(ChatConversationActivePath, ChatConversationActivePath.message_id == ChatMessage.id)
                    .where(ChatConversationActivePath.conversation_id == conv_id, reachable_message_clause(conv_id))
                    .order_by(ChatConversationActivePath.position.asc())
                )
            ).scalars()
            return {"messages": [_msg_public(row, conversation_id=conv_id) for row in rows], "active_leaf_id": conv.active_leaf_id}
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def path_ending_at(
    conv_id: str, *, user_id: str, project_id: str, message_id: int, domain_id: str | None = None,
) -> list[dict]:
    """Load only the ancestor chain for an arbitrary owned branch anchor."""
    factory = _require_db()
    try:
        async with factory() as session:
            await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id)
            try:
                message_ids = await ancestor_message_ids(
                    session,
                    conversation_id=conv_id,
                    leaf_id=message_id,
                )
            except MessageGraphError as exc:
                raise ConversationNotFound(f"메시지 {message_id} 를 대화에서 찾을 수 없습니다") from exc
            rows = (
                await session.execute(
                    select(ChatMessage).where(
                        ChatMessage.id.in_(message_ids), reachable_message_clause(conv_id),
                    )
                )
            ).scalars()
            by_id = {row.id: row for row in rows}
            if len(by_id) != len(message_ids):
                raise ConversationNotFound(f"메시지 {message_id} 를 대화에서 찾을 수 없습니다")
            return [_msg_public(by_id[item], conversation_id=conv_id) for item in message_ids]
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def list_message_page(
    conv_id: str,
    *,
    user_id: str,
    project_id: str,
    domain_id: str | None = None,
    anchor: str = "latest",
    cursor_direction: str | None = None,
    cursor_position: int | None = None,
    expected_revision: int | None = None,
    limit: int = 40,
) -> dict:
    """Return one bounded page from the indexed active path in display order."""
    factory = _require_db()
    page_size = max(1, min(limit, 100))
    try:
        async with factory() as session:
            conv = await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id)
            if not conv.history_index_ready:
                raise HistoryIndexUnavailable("conversation history index is unavailable")
            revision = int(conv.history_revision or 0)
            if expected_revision is not None and expected_revision != revision:
                raise HistoryRevisionChanged("conversation history revision changed")

            previous = aliased(ChatMessage)
            following = aliased(ChatMessage)
            same_previous_parent = or_(
                previous.parent_id == ChatMessage.parent_id,
                and_(previous.parent_id.is_(None), ChatMessage.parent_id.is_(None)),
            )
            same_following_parent = or_(
                following.parent_id == ChatMessage.parent_id,
                and_(following.parent_id.is_(None), ChatMessage.parent_id.is_(None)),
            )
            previous_id = (
                select(previous.id)
                .where(
                    reachable_message_clause(conv_id, previous),
                    previous.graph_id == conv.graph_id,
                    previous.role == ChatMessage.role,
                    same_previous_parent,
                    or_(
                        previous.created_at < ChatMessage.created_at,
                        and_(previous.created_at == ChatMessage.created_at, previous.id < ChatMessage.id),
                    ),
                )
                .order_by(previous.created_at.desc(), previous.id.desc())
                .limit(1)
                .correlate(ChatMessage)
                .scalar_subquery()
            )
            next_id = (
                select(following.id)
                .where(
                    reachable_message_clause(conv_id, following),
                    following.graph_id == conv.graph_id,
                    following.role == ChatMessage.role,
                    same_following_parent,
                    or_(
                        following.created_at > ChatMessage.created_at,
                        and_(following.created_at == ChatMessage.created_at, following.id > ChatMessage.id),
                    ),
                )
                .order_by(following.created_at.asc(), following.id.asc())
                .limit(1)
                .correlate(ChatMessage)
                .scalar_subquery()
            )
            query = (
                select(
                    ChatMessage,
                    ChatConversationActivePath.position,
                    previous_id.label("previous_id"),
                    next_id.label("next_id"),
                )
                .join(ChatConversationActivePath, ChatConversationActivePath.message_id == ChatMessage.id)
                .where(ChatConversationActivePath.conversation_id == conv_id, reachable_message_clause(conv_id))
            )
            descending = False
            if cursor_direction == "before":
                if cursor_position is None:
                    raise ValueError("before cursor position is required")
                query = query.where(ChatConversationActivePath.position < cursor_position)
                descending = True
            elif cursor_direction == "after":
                if cursor_position is None:
                    raise ValueError("after cursor position is required")
                query = query.where(ChatConversationActivePath.position > cursor_position)
            elif anchor == "latest":
                descending = True
            elif anchor != "first":
                raise ValueError("history anchor is invalid")
            order = (
                ChatConversationActivePath.position.desc() if descending else ChatConversationActivePath.position.asc()
            )
            rows = (await session.execute(query.order_by(order).limit(page_size + 1))).all()
            page = rows[:page_size]
            if descending:
                page.reverse()

            user_message_ids = [row.ChatMessage.id for row in page if row.ChatMessage.role == "user"]
            execution_by_message: dict[int, dict] = {}
            if user_message_ids:
                run_rows = (
                    await session.execute(
                        select(ChatRun)
                        .where(
                            ChatRun.user_message_id.in_(user_message_ids),
                            ChatRun.conversation_id == conv_id,
                            ChatRun.user_id == user_id,
                            ChatRun.project_id == project_id,
                        )
                        .order_by(ChatRun.updated_at.desc(), ChatRun.id.desc())
                    )
                ).scalars()
                for run in run_rows:
                    if run.user_message_id is None or run.user_message_id in execution_by_message:
                        continue
                    execution_by_message[run.user_message_id] = {
                        "run_id": run.id,
                        "status": run.status,
                        "retryable": run.status in {"failed", "canceled"},
                        **_public_run_model(run),
                    }

            # The indexed history endpoint must retain the same journal as live SSE.
            # Resolve only final assistant IDs in this bounded page, including owned forks.
            assistant_ids = [row.ChatMessage.id for row in page if row.ChatMessage.role == "assistant"]
            if assistant_ids:
                runs = (await session.execute(select(ChatRun).where(
                    ChatRun.assistant_message_id.in_(assistant_ids),
                    ChatRun.user_id == user_id,
                    ChatRun.project_id == project_id,
                ))).scalars().all()
                activity_by_run = await read_public_activity_events(session, [run.id for run in runs])
                for run in runs:
                    execution_by_message[run.assistant_message_id] = {
                        "run_id": run.id,
                        "status": run.status,
                        **_public_run_model(run),
                        **project_public_execution(activity_by_run[run.id], durations_ms={}, last_seq=run.last_seq),
                    }

            messages: list[dict] = []
            for row in page:
                message = row.ChatMessage
                public = _msg_public(message, execution=execution_by_message.get(message.id), conversation_id=conv_id)
                public["position"] = int(row.position)
                public["branch"] = {
                    "previous_id": row.previous_id,
                    "next_id": row.next_id,
                }
                messages.append(public)
            first_position = int(page[0].position) if page else None
            last_position = int(page[-1].position) if page else None
            terminal_position = (
                await session.execute(
                    select(ChatConversationActivePath.position)
                    .where(ChatConversationActivePath.conversation_id == conv_id)
                    .order_by(ChatConversationActivePath.position.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            has_before = first_position is not None and first_position > 0
            has_after = (
                last_position is not None and terminal_position is not None and last_position < int(terminal_position)
            )
            return {
                "messages": messages,
                "active_leaf_id": conv.active_leaf_id,
                "history_revision": revision,
                "has_before": has_before,
                "has_after": has_after,
                "before_position": first_position if has_before else None,
                "after_position": last_position if has_after else None,
            }
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def set_active_leaf(
    conv_id: str,
    *,
    user_id: str,
    project_id: str,
    message_id: int,
    domain_id: str | None = None,
    descend: bool = False,
) -> dict:
    """Move the selected branch under the conversation-then-run lock order."""
    factory = _require_db()
    try:
        async with factory() as session, session.begin():
            conv = await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id, for_update=True)
            if not conv.history_index_ready:
                raise HistoryIndexUnavailable("conversation history index is unavailable")
            active = (
                await session.execute(
                    select(ChatRun.id)
                    .where(ChatRun.conversation_id == conv_id, ChatRun.status.in_(NONTERMINAL))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if active is not None:
                raise ConversationRunActive("conversation has an active run")
            msg = await session.scalar(
                select(ChatMessage).where(ChatMessage.id == message_id, reachable_message_clause(conv_id))
            )
            if msg is None:
                raise ConversationNotFound(f"메시지 {message_id} 를 대화에서 찾을 수 없습니다")
            selected_id = message_id
            if descend:
                seen = {selected_id}
                while True:
                    child_id = (
                        await session.execute(
                            select(ChatMessage.id)
                            .where(
                                reachable_message_clause(conv_id),
                                ChatMessage.graph_id == conv.graph_id,
                                ChatMessage.parent_id == selected_id,
                            )
                            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if child_id is None:
                        break
                    if int(child_id) in seen:
                        raise MessageGraphError("message ancestry contains a cycle")
                    selected_id = int(child_id)
                    seen.add(selected_id)
            if conv.active_leaf_id != selected_id:
                await replace_active_path(
                    session,
                    conversation_id=conv_id,
                    leaf_id=selected_id,
                )
                conv.active_leaf_id = selected_id
                conv.history_revision = int(conv.history_revision or 0) + 1
            return _conv_public(conv)
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def get_message_owned(
    conv_id: str, *, user_id: str, project_id: str, message_id: int, domain_id: str | None = None,
) -> ChatMessage:
    """소유권 검증 후 대화 소속 메시지 raw row 반환(재생성 parent 탐색용, 내부 전용)."""
    factory = _require_db()
    try:
        async with factory() as session:
            await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id)
            msg = await session.scalar(
                select(ChatMessage).where(ChatMessage.id == message_id, reachable_message_clause(conv_id))
            )
            if msg is None:
                raise ConversationNotFound(f"메시지 {message_id} 를 대화에서 찾을 수 없습니다")
            return msg
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def find_turn_start_user(
    conv_id: str, *, user_id: str, project_id: str, message_id: int, domain_id: str | None = None,
) -> dict | None:
    """Find the nearest user ancestor without loading sibling branches."""
    factory = _require_db()
    try:
        async with factory() as session:
            await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id)
            try:
                message_ids = await ancestor_message_ids(
                    session,
                    conversation_id=conv_id,
                    leaf_id=message_id,
                )
            except MessageGraphError:
                return None
            row = (
                (
                    await session.execute(
                        select(ChatMessage).where(
                            ChatMessage.id.in_(message_ids),
                            ChatMessage.role == "user",
                            reachable_message_clause(conv_id),
                        )
                    )
                )
                .scalars()
                .all()
            )
            by_id = {message.id: message for message in row}
            for ancestor_id in reversed(message_ids):
                if ancestor_id in by_id:
                    return _msg_public(by_id[ancestor_id], conversation_id=conv_id)
            return None
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc


async def fork_conversation(
    conv_id: str, *, user_id: str, project_id: str, message_id: int, domain_id: str | None = None,
) -> dict:
    """Grant an immutable ancestor path to a new conversation without copying messages."""
    factory = _require_db()
    try:
        async with factory() as session, session.begin():
            conv = await _load_owned(session, conv_id, user_id, project_id, domain_id=domain_id, for_update=True)
            graph = await session.get(ChatMessageGraph, conv.graph_id, with_for_update=True)
            if graph is None or not graph_matches_conversation(graph, conv):
                raise ConversationForbidden("conversation graph owner does not match")
            if not conv.history_index_ready:
                raise HistoryIndexUnavailable("conversation history index is unavailable")
            try:
                message_ids = await ancestor_message_ids(
                    session,
                    conversation_id=conv_id,
                    leaf_id=message_id,
                )
            except MessageGraphError as exc:
                raise ConversationNotFound(f"메시지 {message_id} 를 대화에서 찾을 수 없습니다") from exc
            unfinished = await session.scalar(
                select(ChatMessage.id).where(
                    ChatMessage.id.in_(message_ids),
                    ChatMessage.status.not_in(("complete", "completed", "failed", "canceled")),
                ).limit(1)
            )
            if unfinished is not None:
                raise ConversationRunActive("cannot fork an unfinished message")

            fork_title = conv.title
            fork_title_source = conv.title_source
            fork_title_status = conv.title_status
            fork_title_revision = int(conv.title_revision or 0)
            if fork_title_source == "auto":
                if fork_title:
                    fork_title_status = "ready"
                else:
                    fork_title = None
                    fork_title_status = "idle"
                    fork_title_revision = 0
            elif fork_title_source == "explicit":
                fork_title_status = "ready"
                fork_title_revision = 0
            else:
                fork_title_status = "ready" if fork_title else "idle"
                fork_title_revision = 0
            new_conv = ChatConversation(
                id=str(uuid.uuid4()),
                graph_id=conv.graph_id,
                project_id=project_id,
                domain_id=conv.domain_id,
                user_id=user_id,
                title=fork_title,
                title_source=fork_title_source,
                title_status=fork_title_status,
                title_revision=fork_title_revision,
                model_name=conv.model_name,
                parent_conversation_id=conv_id,
                forked_from_message_id=message_id,
                history_revision=0,
                history_index_ready=True,
            )
            session.add(new_conv)
            await session.flush()

            for position, ancestor_id in enumerate(message_ids):
                session.add(ChatConversationMessage(conversation_id=new_conv.id, message_id=ancestor_id))
                session.add(
                    ChatConversationActivePath(
                        conversation_id=new_conv.id,
                        position=position,
                        message_id=ancestor_id,
                    )
                )
            new_conv.active_leaf_id = message_id
            return _conv_public(new_conv)
    except OperationalError as exc:
        mark_db_unhealthy()
        raise ChatStorageUnavailable("chat DB 오류") from exc
