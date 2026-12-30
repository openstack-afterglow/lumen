"""Conversation list keyset paging on MariaDB: timestamp ties, mixed scopes, no foreign rows."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response

from lumen.api import conversations as history_api
from lumen.db import close_db, get_session_factory, init_db
from lumen.models.chat_db import ChatConversation, ChatMessageGraph
from lumen.services import conversation_store as history

pytestmark = pytest.mark.integration

_BASE = datetime(2026, 6, 1, 0, 0, 0)
_VISIBLE = 120


def _principal(scope: dict) -> dict:
    return {**scope, "auth_type": "keystone"}


def _conversation(index: int, *, user_id: str, project_id: str, domain_id: str | None) -> list:
    graph_id, conversation_id = str(uuid4()), str(uuid4())
    # Seven rows share each second: with limit 50 both page boundaries fall inside a tie group.
    stamp = _BASE + timedelta(seconds=index // 7)
    return [
        ChatMessageGraph(id=graph_id, user_id=user_id, project_id=project_id, domain_id=domain_id),
        ChatConversation(
            id=conversation_id,
            graph_id=graph_id,
            user_id=user_id,
            project_id=project_id,
            domain_id=domain_id,
            title=None,
            title_source="auto",
            title_status="idle",
            title_revision=0,
            history_revision=0,
            history_index_ready=True,
            created_at=stamp,
            updated_at=stamp,
        ),
    ]


@pytest.fixture
async def seeded():
    nonce = uuid4().hex
    origin = {"user_id": f"user-{nonce}", "project_id": f"origin-{nonce}", "domain_id": f"domain-{nonce}"}
    current = {**origin, "project_id": f"current-{nonce}"}
    other_user = {**current, "user_id": f"other-{nonce}"}
    init_db(os.environ["DATABASE_URL"], pool_size=2, max_overflow=0)
    rows: dict[str, list[ChatConversation]] = {"visible": [], "hidden": [], "other_user": []}
    pending: list[list] = []
    for index in range(_VISIBLE):
        # Visible from ``current``: the user's domain rows from either project and legacy rows of this project.
        owner = {**current, "domain_id": None} if index % 3 == 0 else origin if index % 3 == 1 else current
        pending.append(_conversation(index, **owner))
        rows["visible"].append(pending[-1][1])
    for index in range(0, _VISIBLE, 3):
        # Same timestamps as the visible rows, so a missing filter would interleave them.
        for bucket, owner in (
            ("other_user", other_user),
            ("hidden", {**current, "domain_id": f"foreign-{nonce}"}),
            ("hidden", {**origin, "domain_id": None}),
        ):
            pending.append(_conversation(index, **owner))
            rows[bucket].append(pending[-1][1])
    try:
        async with get_session_factory()() as session, session.begin():
            session.add_all([pair[0] for pair in pending])
            await session.flush()
            session.add_all([pair[1] for pair in pending])
        yield {"current": current, "origin": origin, "other_user": other_user, "rows": rows}
    finally:
        await close_db()


def _expected(rows: list[ChatConversation]) -> list[str]:
    return [row.id for row in sorted(rows, key=lambda row: (row.updated_at, row.id), reverse=True)]


async def _page(scope: dict, **params) -> tuple[list[dict], str | None]:
    response = Response()
    page = await history_api.list_conversations(response=response, token_info=_principal(scope), **params)
    return page, response.headers.get("X-Next-Cursor")


async def _keyset_ids(scope: dict, *, limit: int) -> list[str]:
    ids: list[str] = []
    page, cursor = await _page(scope, limit=limit)
    ids.extend(item["id"] for item in page)
    while cursor is not None:
        assert len(ids) <= 2 * _VISIBLE
        page, cursor = await _page(scope, limit=limit, cursor=cursor)
        ids.extend(item["id"] for item in page)
    return ids


async def _offset_ids(scope: dict, *, limit: int) -> list[str]:
    ids: list[str] = []
    while True:
        page, _ = await _page(scope, limit=limit, offset=len(ids))
        ids.extend(item["id"] for item in page)
        if len(page) < limit:
            return ids


async def test_keyset_pages_equal_offset_pages_across_ties_and_scopes(seeded):
    current, rows = seeded["current"], seeded["rows"]
    expected = _expected(rows["visible"])

    offset_ids = await _offset_ids(current, limit=50)
    keyset_ids = await _keyset_ids(current, limit=50)

    assert len(expected) == _VISIBLE
    assert offset_ids == expected
    assert keyset_ids == expected
    assert len(set(keyset_ids)) == _VISIBLE
    # Every boundary inside a seven-row tie group, and a page size that divides the list exactly.
    assert await _keyset_ids(current, limit=3) == expected
    assert await _keyset_ids(current, limit=40) == expected
    # In-process callers without a cursor keep the pre-keyset call and result.
    direct = await history.list_conversations(limit=20, **current)
    assert [item["id"] for item in direct] == expected[:20]
    unpaged = await history_api.list_conversations(token_info=_principal(current))
    assert [item["id"] for item in unpaged] == expected[:50]


async def test_foreign_cursor_is_rejected_and_foreign_position_shows_nothing_new(seeded):
    current, origin, other_user, rows = (seeded[name] for name in ("current", "origin", "other_user", "rows"))
    visible = _expected(rows["visible"])
    own_page, own_cursor = await _page(current, limit=10)
    other_page, other_cursor = await _page(other_user, limit=10)
    legacy_page, legacy_cursor = await _page({**origin, "domain_id": None}, limit=10)

    assert [item["id"] for item in own_page] == visible[:10]
    assert [item["id"] for item in other_page] == _expected(rows["other_user"])[:10]
    assert len(legacy_page) == 10
    assert own_cursor and other_cursor and legacy_cursor
    # Another user's cursor, the same user's other-project cursor and altered cursors are refused.
    for cursor in (other_cursor, legacy_cursor, own_cursor[:-3] + "AAA", "bad.cursor"):
        with pytest.raises(HTTPException) as refused:
            await _page(current, limit=10, cursor=cursor)
        assert refused.value.status_code == 422
        assert refused.value.detail == "invalid_conversation_list_cursor"
    with pytest.raises(HTTPException) as mixed:
        await _page(current, limit=10, offset=10, cursor=own_cursor)
    assert mixed.value.detail == "cursor_and_offset_are_mutually_exclusive"

    # Even a position taken from a row the caller cannot see only narrows the caller's own list.
    foreign_row = sorted(rows["other_user"], key=lambda row: (row.updated_at, row.id))[len(rows["other_user"]) // 2]
    after_foreign = await history.list_conversations(
        limit=200, after=(foreign_row.updated_at, foreign_row.id), **current
    )
    own_rows = {row.id: row for row in rows["visible"]}
    assert [item["id"] for item in after_foreign] == [
        conversation_id
        for conversation_id in visible
        if (own_rows[conversation_id].updated_at, conversation_id) < (foreign_row.updated_at, foreign_row.id)
    ]
    assert after_foreign
    assert {item["user_id"] for item in after_foreign} == {current["user_id"]}
    hidden = {row.id for row in rows["hidden"]} | {row.id for row in rows["other_user"]}
    assert hidden.isdisjoint(await _keyset_ids(current, limit=50))
