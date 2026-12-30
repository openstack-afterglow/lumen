"""Opt-in keyset (cursor) paging for the conversation list; the offset contract is unchanged.

The store is replaced by an in-memory stand-in that honours its contract (owner filter,
``(updated_at, id)`` descending, ``offset`` or exclusive ``after``). The real SQL runs in
``tests/integration/test_conversation_list_keyset.py``.
"""

import base64
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.dialects import mysql

from lumen.api import conversations as api
from lumen.services import conversation_store as cs

_URL = "/api/v1/chat/conversations"
_HEADER = "X-Next-Cursor"
_OWNER = {"user_id": "test-user-123", "project_id": "test-project-123", "domain_id": "test-domain-123"}
_BASE = datetime(2026, 1, 1, tzinfo=UTC)


def _row(index: int, *, user_id: str = _OWNER["user_id"], tie: int = 7) -> dict:
    # ``tie`` rows share one second, so page boundaries at 50 and 100 fall inside a tie group.
    stamp = (_BASE + timedelta(seconds=index // tie)).isoformat().replace("+00:00", "Z")
    return {
        "id": f"{(index * 7919) % 1000:04d}-{user_id[-3:]}-{index:04d}",
        "project_id": _OWNER["project_id"],
        "user_id": user_id,
        "title": f"대화 {index}",
        "title_source": "auto",
        "title_status": "idle",
        "title_revision": 0,
        "model_name": None,
        "created_at": stamp,
        "updated_at": stamp,
    }


def _install_store(monkeypatch, rows: list[dict]) -> list[dict]:
    calls: list[dict] = []

    async def fake_list(*, user_id, project_id, domain_id=None, limit=50, offset=0, after=None):
        calls.append(
            {
                "user_id": user_id,
                "project_id": project_id,
                "domain_id": domain_id,
                "limit": limit,
                "offset": offset,
                "after": after,
            }
        )

        def key(row):
            return datetime.fromisoformat(row["updated_at"]), row["id"]

        visible = sorted((row for row in rows if row["user_id"] == user_id), key=key, reverse=True)
        if after is not None:
            return [row for row in visible if key(row) < after][: min(limit, 200)]
        return visible[max(offset, 0) : max(offset, 0) + min(limit, 200)]

    monkeypatch.setattr(cs, "list_conversations", fake_list)
    return calls


async def _keyset_ids(client, *, limit: int) -> tuple[list[str], int]:
    ids: list[str] = []
    requests = 0
    params: dict = {"limit": limit}
    while True:
        response = await client.get(_URL, params=params)
        requests += 1
        assert response.status_code == 200
        assert isinstance(response.json(), list)
        ids.extend(item["id"] for item in response.json())
        cursor = response.headers.get(_HEADER)
        if cursor is None:
            return ids, requests
        assert requests < 20
        params = {"limit": limit, "cursor": cursor}


async def _offset_ids(client, *, limit: int) -> list[str]:
    ids: list[str] = []
    offset = 0
    while True:
        response = await client.get(_URL, params={"limit": limit, "offset": offset})
        assert response.status_code == 200
        page = [item["id"] for item in response.json()]
        ids.extend(page)
        if len(page) < limit:
            return ids
        offset += limit


async def test_cursor_pages_match_offset_pages_without_gaps_or_duplicates(client, monkeypatch):
    own = [_row(index) for index in range(120)]
    foreign = [_row(index, user_id="other-user-999") for index in range(120)]
    _install_store(monkeypatch, own + foreign)

    offset_ids = await _offset_ids(client, limit=50)
    keyset_ids, requests = await _keyset_ids(client, limit=50)

    assert len(offset_ids) == 120
    assert keyset_ids == offset_ids
    assert len(set(keyset_ids)) == 120
    assert set(keyset_ids) == {row["id"] for row in own}
    assert requests == 3  # 50 + 50 + 20; the short page carries no cursor


async def test_cursor_keeps_every_row_when_all_timestamps_are_equal(client, monkeypatch):
    rows = [_row(index, tie=10_000) for index in range(23)]
    assert len({row["updated_at"] for row in rows}) == 1
    _install_store(monkeypatch, rows)

    keyset_ids, _ = await _keyset_ids(client, limit=5)

    assert keyset_ids == sorted((row["id"] for row in rows), reverse=True)


async def test_omitted_cursor_keeps_the_offset_call_and_array_body(client, monkeypatch):
    rows = [_row(index) for index in range(3)]
    calls = _install_store(monkeypatch, rows)

    default = await client.get(_URL)
    paged = await client.get(_URL, params={"limit": 2, "offset": 1})

    expected = sorted(rows, key=lambda row: (row["updated_at"], row["id"]), reverse=True)
    public = api.ConversationResponse.model_validate
    assert default.status_code == 200
    assert default.json() == [public(row).model_dump(mode="json") for row in expected]
    assert _HEADER not in default.headers  # short page: nothing follows
    assert paged.json() == [public(row).model_dump(mode="json") for row in expected[1:3]]
    # The store sees exactly the pre-cursor keyword set: no ``after`` unless a cursor was sent.
    assert calls == [
        {**_OWNER, "limit": 50, "offset": 0, "after": None},
        {**_OWNER, "limit": 2, "offset": 1, "after": None},
    ]


async def test_omitted_cursor_does_not_pass_after_to_the_store(client, monkeypatch):
    captured: list[dict] = []

    async def legacy_signature(*, user_id, project_id, limit=50, offset=0, domain_id=None):
        captured.append(
            {"user_id": user_id, "project_id": project_id, "domain_id": domain_id, "limit": limit, "offset": offset}
        )
        return []

    monkeypatch.setattr(cs, "list_conversations", legacy_signature)

    response = await client.get(_URL, params={"limit": 200, "offset": 4000})

    assert response.status_code == 200
    assert response.json() == []
    assert captured == [{**_OWNER, "limit": 200, "offset": 4000}]


async def test_cursor_request_reapplies_the_callers_scope(client, monkeypatch):
    calls = _install_store(monkeypatch, [_row(index) for index in range(4)])
    first = await client.get(_URL, params={"limit": 2})
    cursor = first.headers[_HEADER]

    second = await client.get(
        _URL,
        params={"limit": 2, "cursor": cursor, "user_id": "other-user-999", "domain_id": "caller-domain"},
        headers={"X-Domain-Id": "caller-domain"},
    )

    assert second.status_code == 200
    last = first.json()[-1]
    # Caller-supplied identity is ignored: the verified principal's scope reaches the store again.
    assert calls[-1] == {
        **_OWNER,
        "limit": 2,
        "offset": 0,
        "after": (datetime.fromisoformat(last["updated_at"]), last["id"]),
    }
    assert {item["id"] for item in first.json()}.isdisjoint(item["id"] for item in second.json())


@pytest.mark.parametrize(
    "foreign",
    [
        {**_OWNER, "user_id": "other-user-999"},
        {**_OWNER, "project_id": "other-project-999"},
        {**_OWNER, "domain_id": "other-domain-999"},
        {**_OWNER, "domain_id": None},
    ],
    ids=["user", "project", "domain", "legacy-scope"],
)
async def test_cursor_from_another_scope_is_rejected_before_the_store(client, monkeypatch, foreign):
    calls = _install_store(monkeypatch, [_row(index, user_id="other-user-999") for index in range(5)])
    cursor = api._encode_conversation_list_cursor(
        updated_at="2026-01-01T00:00:00Z", conversation_id="0001-999-0001", **foreign
    )

    response = await client.get(_URL, params={"cursor": cursor})

    assert response.status_code == 422
    assert response.json()["detail"] == "invalid_conversation_list_cursor"
    assert calls == []


def _valid_cursor() -> str:
    return api._encode_conversation_list_cursor(updated_at="2026-01-01T00:00:00Z", conversation_id="conv-1", **_OWNER)


def _history_cursor() -> str:
    return api._encode_history_cursor(conversation_id="conv-1", revision=1, direction="before", position=3)


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "malformed",
        "bad.cursor",
        "!!!.###",
        "한글.커서",
        lambda: _valid_cursor()[:-2] + "AA",
        lambda: "e30" + _valid_cursor()[3:],
        lambda: _valid_cursor().split(".")[0],
        lambda: _valid_cursor().split(".")[0] + ".",
        _history_cursor,
    ],
    ids=[
        "empty",
        "no-signature",
        "junk",
        "not-base64",
        "non-ascii",
        "tampered-signature",
        "tampered-payload",
        "payload-only",
        "empty-signature",
        "history-cursor",
    ],
)
async def test_malformed_or_tampered_cursor_is_422(client, monkeypatch, cursor):
    calls = _install_store(monkeypatch, [_row(0)])

    response = await client.get(_URL, params={"cursor": cursor() if callable(cursor) else cursor})

    assert response.status_code == 422
    assert response.json()["detail"] == "invalid_conversation_list_cursor"
    assert calls == []


async def test_oversized_cursor_and_cursor_with_offset_are_422(client, monkeypatch):
    calls = _install_store(monkeypatch, [_row(0)])

    oversized = await client.get(_URL, params={"cursor": "a" * 513})
    mixed = await client.get(_URL, params={"cursor": _valid_cursor(), "offset": 50})

    assert oversized.status_code == 422
    assert mixed.status_code == 422
    assert mixed.json()["detail"] == "cursor_and_offset_are_mutually_exclusive"
    assert calls == []


@pytest.mark.parametrize(
    "payload",
    [
        b"[]",
        b'{"v":2,"updated_at":"2026-01-01T00:00:00Z","id":"c"}',
        b'{"v":1,"updated_at":"2026-01-01T00:00:00","id":"c"}',
        b'{"v":1,"updated_at":"yesterday","id":"c"}',
        b'{"v":1,"updated_at":1,"id":"c"}',
        b'{"v":1,"updated_at":"2026-01-01T00:00:00Z","id":""}',
        b'{"v":1,"updated_at":"2026-01-01T00:00:00Z","id":7}',
        b'{"v":1,"updated_at":"2026-01-01T00:00:00Z","id":"c","user_id":"other"}',
        b"\xff\xfe",
    ],
)
def test_correctly_signed_but_invalid_payload_is_rejected(payload):
    signature = api._conversation_list_cursor_signature(payload, **_OWNER)
    cursor = ".".join(base64.urlsafe_b64encode(part).rstrip(b"=").decode() for part in (payload, signature))

    with pytest.raises(ValueError, match="invalid cursor"):
        api._decode_conversation_list_cursor(cursor, **_OWNER)


def test_cursor_round_trips_only_inside_its_scope():
    cursor = api._encode_conversation_list_cursor(updated_at="2026-03-04T05:06:07Z", conversation_id="conv-9", **_OWNER)

    assert api._decode_conversation_list_cursor(cursor, **_OWNER) == (
        datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC),
        "conv-9",
    )
    assert len(cursor) <= 512
    assert set(cursor) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.")


def _sql(**overrides) -> str:
    arguments = {
        "user_id": "owner",
        "project_id": "project",
        "domain_id": "domain",
        "limit": 50,
        "offset": 0,
        "after": None,
        **overrides,
    }
    statement = cs._conversation_list_stmt(**arguments)
    compiled = statement.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True})
    return " ".join(str(compiled).split())


def test_keyset_statement_keeps_owner_and_scope_filters():
    after = (datetime(2026, 1, 1, 9, 0, 0, tzinfo=UTC), "conv-9")
    owner = "chat_conversations.user_id = 'owner'"
    scope = (
        "(chat_conversations.domain_id = 'domain' OR chat_conversations.domain_id IS NULL "
        "AND chat_conversations.project_id = 'project')"
    )
    order = "ORDER BY chat_conversations.updated_at DESC, chat_conversations.id DESC"

    offset_sql = _sql(offset=100)
    keyset_sql = _sql(after=after, offset=100)
    legacy_sql = _sql(after=after, domain_id=None)

    assert f"WHERE {owner} AND {scope} {order} LIMIT 100, 50" in offset_sql
    assert (
        f"WHERE {owner} AND {scope} AND chat_conversations.updated_at <= '2026-01-01 09:00:00' "
        "AND (chat_conversations.updated_at < '2026-01-01 09:00:00' OR chat_conversations.id < 'conv-9') "
        f"{order} LIMIT 50"
    ) in keyset_sql
    assert "LIMIT 100" not in keyset_sql
    assert (
        f"WHERE {owner} AND chat_conversations.domain_id IS NULL "
        "AND chat_conversations.project_id = 'project' AND chat_conversations.updated_at <="
    ) in legacy_sql
    assert "LIMIT 200" in _sql(after=after, limit=5000)


def test_keyset_boundary_is_bound_as_naive_utc():
    plus_nine = datetime.fromisoformat("2026-01-01T18:00:00+09:00")

    assert "updated_at <= '2026-01-01 09:00:00'" in _sql(after=(plus_nine, "c"))
    assert "updated_at <= '2026-01-01 09:00:00'" in _sql(after=(datetime(2026, 1, 1, 9), "c"))


async def test_openapi_documents_the_cursor_parameter_and_header():
    from lumen.main import app

    operation = app.openapi()["paths"]["/v1/conversations"]["get"]

    parameters = {item["name"]: item for item in operation["parameters"]}
    assert set(parameters) == {"limit", "offset", "cursor"}
    assert parameters["cursor"]["required"] is False
    assert _HEADER in operation["responses"]["200"]["headers"]
    assert "422" in operation["responses"]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema["type"] == "array"
