"""Data for master-key rotation tests: one row per key-bound location, written by the service's own functions."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import sqlalchemy as sa
from langgraph.checkpoint.serde.encrypted import EncryptedSerializer
from sqlalchemy.orm import Session

from lumen import crypto
from lumen.models.chat_db import LlmModel, LlmProvider
from lumen.models.chat_runs import ChatRun, ChatToolApproval
from lumen.services import checkpointer, memory_store, vault_store
from lumen.services.durable_runs import interactions
from lumen.services.providers import routing

# Synthetic keys, random in shape so that the strength check accepts them.
OLD = hashlib.sha256(b"rotation test: old").digest()
NEW = hashlib.sha256(b"rotation test: new").digest()
OTHER = hashlib.sha256(b"rotation test: unrelated").digest()

SNAPSHOT = Path(crypto.__file__).parent / "data" / "schema_snapshot.sql"
STAMP = datetime(2026, 1, 2, 3, 4, 5, 678901)
RUN, CALL, THREAD = "run-1", "call-1", "thread-1"
NOTE = 1_099_511_627_776
BODY, OLD_BODY = "Prefers tabs over spaces", "Prefers spaces over tabs"
ARGUMENTS = {"path": "/tmp/report", "mode": "delete"}

CHAT = (crypto.encrypt_chat_content, crypto.decrypt_chat_content)
PROVIDER = (crypto.encrypt_llm_provider_key, crypto.decrypt_llm_provider_key)
BILLING = (crypto.encrypt_llm_provider_billing_admin_key, crypto.decrypt_llm_provider_billing_admin_key)
ARCHIVE = (crypto.encrypt_extension_archive, crypto.decrypt_extension_archive)

# Written from the service code, independently of the tool's own inventory.
SEALED = {
    ("llm_providers", "encrypted_api_key"): PROVIDER,
    ("llm_providers", "encrypted_subscription_tokens"): PROVIDER,
    ("llm_providers", "encrypted_billing_admin_key"): BILLING,
    ("llm_provider_credentials", "encrypted_api_key"): PROVIDER,
    ("llm_provider_credentials", "encrypted_subscription_tokens"): PROVIDER,
    ("llm_provider_auth_attempts", "encrypted_payload"): PROVIDER,
    ("chat_mcp_servers", "encrypted_headers"): PROVIDER,
    ("chat_mcp_servers", "encrypted_oauth_client_secret"): PROVIDER,
    ("chat_mcp_credentials", "encrypted_values"): PROVIDER,
    ("chat_mcp_oauth_connections", "encrypted_tokens"): PROVIDER,
    ("chat_mcp_oauth_requests", "encrypted_payload"): PROVIDER,
    ("chat_extension_archives", "encrypted_snapshot"): ARCHIVE,
    ("chat_plugin_bindings", "encrypted_config"): CHAT,
    ("chat_git_credentials", "token_ciphertext"): CHAT,
    ("chat_agents", "instructions"): CHAT,
    ("chat_skills", "instructions"): CHAT,
    ("chat_workspaces", "instructions"): CHAT,
    ("chat_commands", "prompt_template_ciphertext"): CHAT,
    ("chat_extension_packages", "manifest_ciphertext"): CHAT,
    ("chat_conversations", "title"): CHAT,
    ("chat_messages", "content"): CHAT,
    ("chat_messages", "tool_calls"): CHAT,
    ("chat_messages", "citations"): CHAT,
    ("chat_messages", "reasoning"): CHAT,
    ("chat_messages", "attachments"): CHAT,
    ("chat_messages", "parts"): CHAT,
    ("chat_temp_threads", "history"): CHAT,
    ("chat_context_checkpoints", "summary_ciphertext"): CHAT,
    ("chat_input_derivations", "content"): CHAT,
    ("chat_runs", "request_payload"): CHAT,
    ("chat_run_events", "payload"): CHAT,
    ("chat_run_segments", "result_payload"): CHAT,
    ("chat_run_segments", "usage_payload"): CHAT,
    ("chat_run_interactions", "request_ciphertext"): CHAT,
    ("chat_run_interactions", "response_ciphertext"): CHAT,
    ("chat_tool_approvals", "arguments_ciphertext"): CHAT,
    ("chat_delegation_calls", "result_payload"): CHAT,
    ("chat_jobs", "payload"): CHAT,
    ("chat_batch_items", "request_ciphertext"): CHAT,
    ("chat_batch_items", "result_ciphertext"): CHAT,
    ("chat_memories", "content"): CHAT,
    ("memory_vault_notes", "body_ciphertext"): CHAT,
    ("memory_vault_revisions", "body_ciphertext"): CHAT,
}


@contextmanager
def service_key(key: bytes):
    """Point the unmodified service functions at one key."""
    previous = crypto._get_key
    crypto._get_key = lambda: key
    try:
        yield
    finally:
        crypto._get_key = previous


def seal(table: str, column: str, plaintext: str, key: bytes = OLD) -> str:
    with service_key(key):
        return SEALED[table, column][0](plaintext)


def unseal(table: str, column: str, value: str, key: bytes) -> str:
    with service_key(key):
        return SEALED[table, column][1](value)


# ── schema ──────────────────────────────────────────────────────────────────


def snapshot_columns() -> dict[str, dict[str, str]]:
    """{table: {column: definition}} of the ledger-shaped production schema."""
    tables = {}
    for name, body in re.findall(r"CREATE TABLE `(\w+)` \((.*?)\n\)", SNAPSHOT.read_text(encoding="utf-8"), re.S):
        tables[name] = dict(re.findall(r"^  `(\w+)` (.*?),?$", body, re.M))
    return tables


def create_sqlite_schema(engine: sa.Engine) -> None:
    """The same tables, columns and primary keys on SQLite, for tests that need no datastore."""
    kinds = (("bigint", "INTEGER"), ("tinyint", "INTEGER"), ("int", "INTEGER"), ("decimal", "NUMERIC"),
             ("datetime", "DATETIME"))
    text = SNAPSHOT.read_text(encoding="utf-8")
    with engine.begin() as conn:
        for name, columns in snapshot_columns().items():
            body = re.search(rf"CREATE TABLE `{name}` \((.*?)\n\)", text, re.S)[1]
            keys = re.search(r"PRIMARY KEY \(([^)]*)\)", body)[1].replace("`", "")
            parts = []
            for column, definition in columns.items():
                kind = next((target for prefix, target in kinds if definition.startswith(prefix)), "TEXT")
                required = "NOT NULL" in definition and " DEFAULT " not in definition
                required = required and "AUTO_INCREMENT" not in definition
                parts.append(f'"{column}" {kind}{" NOT NULL" if required else ""}')
            conn.exec_driver_sql(f'CREATE TABLE "{name}" ({", ".join(parts)}, PRIMARY KEY ({keys}))')


def create_sqlite_checkpoints(engine: sa.Engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE checkpoint_blobs (thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, "
            "channel TEXT NOT NULL, version TEXT NOT NULL, type TEXT NOT NULL, blob BLOB, "
            "PRIMARY KEY (thread_id, checkpoint_ns, channel, version))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE checkpoint_writes (thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, "
            "checkpoint_id TEXT NOT NULL, task_id TEXT NOT NULL, idx INTEGER NOT NULL, channel TEXT NOT NULL, "
            "type TEXT, blob BLOB NOT NULL, PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx))"
        )


def create_sqlite_memory_index(engine: sa.Engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE chat_memory_vectors (generation INTEGER NOT NULL, memory_id BIGINT NOT NULL, "
            "content_hash CHAR(64) NOT NULL, PRIMARY KEY (generation, memory_id))"
        )


_REFLECTED: dict[tuple[str, str], sa.Table] = {}


def reflect(conn: sa.Connection, name: str) -> sa.Table:
    """Every database of one dialect has the same schema here, so one reflection serves them all."""
    key = (conn.dialect.name, name)
    if key not in _REFLECTED:
        _REFLECTED[key] = sa.Table(name, sa.MetaData(), autoload_with=conn, resolve_fks=False)
    return _REFLECTED[key]


def insert(conn: sa.Connection, table_name: str, /, **values) -> None:
    """Insert one row; columns the test does not care about get a type-correct filler."""
    table = reflect(conn, table_name)
    assert set(values) <= set(table.c.keys()), set(values) - set(table.c.keys())
    for column in table.c:
        if column.name in values or column.nullable or column.server_default is not None or column.autoincrement is True:
            continue
        if isinstance(column.type, sa.DateTime):
            values[column.name] = STAMP
        elif isinstance(column.type, sa.Numeric | sa.Integer):
            values[column.name] = 1
        else:
            length = getattr(column.type, "length", None)
            values[column.name] = "[]" if length is None or length >= 4_000 else "x"
    conn.execute(table.insert().values(**values))


def dump(engine: sa.Engine, name: str) -> list[dict]:
    with engine.connect() as conn:
        table = reflect(conn, name)
        return [dict(row) for row in conn.execute(sa.select(table).order_by(*table.primary_key.columns)).mappings()]


# ── rows ────────────────────────────────────────────────────────────────────


def live_routes(conn: sa.Connection) -> dict[str, dict]:
    """The executor and search routes exactly as the service resolves them with the current process key."""
    with Session(bind=conn) as session:
        provider, model = session.get(LlmProvider, 1), session.get(LlmModel, 1)
        for item in provider.accounts[0].credentials:
            session.expunge(item)
            item.cooldown_until, item.subscription_status = None, "configured"
        routes = {"executor": routing._resolved_model(model, provider), "search": routing._resolved_provider(provider)}
        session.expunge_all()
    keep = ("provider_id", "model_id", "provider_auth", "config_version_hash")
    return {name: {key: route[key] for key in keep if key in route} for name, route in routes.items()}


def _seed_route(conn: sa.Connection) -> dict[str, dict]:
    def secrets(name: str) -> dict[str, str]:
        return {column: seal(name, column, f"{name} {column}") for table, column in SEALED if table == name}

    insert(conn, "llm_providers", id=1, name="rotation-provider", provider_type="openai", api_provider="openai",
           api_base="https://provider.example/v1", margin_multiplier=1, auth_mode="api_key", is_active=1,
           selection_policy="priority", sort_order=0, **secrets("llm_providers"))
    insert(conn, "llm_provider_accounts", id=1, provider_id=1, name="default", is_active=1, priority=0, weight=1)
    # Unusable right now, which must not stop its frozen routes from being re-keyed.
    insert(conn, "llm_provider_credentials", id=1, account_id=1, name="default", auth_mode="api_key", generation=3,
           cooldown_until=datetime(2999, 1, 1), subscription_status="reauth_required", is_active=1, priority=0, weight=1,
           **secrets("llm_provider_credentials"))
    insert(conn, "llm_models", id=1, provider_id=1, model_name="rotation-model", model_kind="text", is_active=1,
           input_price="0.000001", output_price="0.000002", price_source="manual",
           capabilities=json.dumps({"tool_call": True, "context_limit": 100_000}))
    with service_key(OLD):
        return live_routes(conn)


def seed_mariadb(engine: sa.Engine) -> SimpleNamespace:
    """Fill every key-bound location under the old key; return what the service must still be able to read."""
    expected: dict[tuple[str, str], str] = {}

    def sealed(table: str, /, **plaintexts: str) -> dict[str, str]:
        expected.update({(table, column): value for column, value in plaintexts.items()})
        return {column: seal(table, column, value) for column, value in plaintexts.items()}

    with engine.begin() as conn:
        if conn.dialect.name == "mysql":
            conn.exec_driver_sql("SET SESSION FOREIGN_KEY_CHECKS=0")  # Rows stand alone here.
        routes = _seed_route(conn)
        executor, search = routes["executor"], routes["search"]
        for table, column in SEALED:
            if table in {"llm_providers", "llm_provider_credentials"}:
                expected[table, column] = f"{table} {column}"

        insert(conn, "llm_provider_auth_attempts", credential_id=1, id="attempt-1",
               **sealed("llm_provider_auth_attempts", encrypted_payload='{"device_code":"d"}'))
        insert(conn, "chat_mcp_servers", id=1, name="mcp",
               **sealed("chat_mcp_servers", encrypted_headers='{"X-Header":"h"}', encrypted_oauth_client_secret="client value"))
        insert(conn, "chat_mcp_credentials", id=1, mcp_server_id=1,
               **sealed("chat_mcp_credentials", encrypted_values='{"VALUE":"v"}'))
        insert(conn, "chat_mcp_oauth_connections", id=1, mcp_server_id=1,
               **sealed("chat_mcp_oauth_connections", encrypted_tokens='{"access":"a"}'))
        insert(conn, "chat_mcp_oauth_requests", id="oauth-1", state_hash="s" * 64, status="pending",
               **sealed("chat_mcp_oauth_requests", encrypted_payload='{"verifier":"v"}'))
        archive = {
            "extension": {
                "id": 9, "name": "old", "encrypted_oauth_client_secret": None,
                "encrypted_headers": seal("chat_mcp_servers", "encrypted_headers", "nested headers"),
            },
            "oauth_connections": [
                {"id": 5, "encrypted_tokens": seal("chat_mcp_oauth_connections", "encrypted_tokens", "nested tokens")},
            ],
            "legacy_credentials": [
                {"encrypted_values": seal("chat_mcp_credentials", "encrypted_values", "nested values")},
            ],
        }
        insert(conn, "chat_extension_archives", id=1, kind="mcp", name="old",
               encrypted_snapshot=seal("chat_extension_archives", "encrypted_snapshot", json.dumps(archive)))
        insert(conn, "chat_plugin_bindings", id="1", kind="tool", scope="global",
               **sealed("chat_plugin_bindings", encrypted_config='{"k":"v"}'))
        insert(conn, "chat_git_credentials", id="1", **sealed("chat_git_credentials", token_ciphertext="git"))

        insert(conn, "chat_agents", id=1, name="agent", **sealed("chat_agents", instructions="be brief"))
        insert(conn, "chat_skills", id=1, name="skill", **sealed("chat_skills", instructions="skill text"))
        insert(conn, "chat_workspaces", id=1, name="workspace", **sealed("chat_workspaces", instructions="workspace text"))
        insert(conn, "chat_commands", id="1", **sealed("chat_commands", prompt_template_ciphertext="template text"))
        insert(conn, "chat_extension_packages", id="1",
               **sealed("chat_extension_packages", manifest_ciphertext='{"m":1}'))

        insert(conn, "chat_conversations", id="conversation-1", updated_at=STAMP,
               **sealed("chat_conversations", title="비밀 제목"))
        insert(conn, "chat_messages", id=1, role="user", **sealed(
            "chat_messages", content="안녕하세요 " * 200, tool_calls="[1]", citations="[2]", reasoning="because",
            attachments="[3]", parts="[4]"))
        insert(conn, "chat_messages", id=2, role="user", content="written before encryption", reasoning="")
        insert(conn, "chat_messages", id=3, role="assistant", content=seal("chat_messages", "content", ""))
        insert(conn, "chat_temp_threads", id="temp-1", **sealed("chat_temp_threads", history='[{"role":"user"}]'))
        insert(conn, "chat_context_checkpoints", id="context-1", run_id=RUN,
               **sealed("chat_context_checkpoints", summary_ciphertext="summary text"))
        insert(conn, "chat_input_derivations", id="derivation-1", **sealed("chat_input_derivations", content="ocr"))

        capability = {**executor, "model_name": "모델", "feature_routes": {"search": search}}
        insert(conn, "chat_runs", id=RUN, project_id="project-1", user_id="user-1", status="awaiting_input",
               capability_snapshot=json.dumps(capability, ensure_ascii=False),
               **sealed("chat_runs", request_payload='{"message":"hi"}'))
        for purpose, route in routes.items():
            insert(conn, "chat_run_providers", run_id=RUN, purpose=purpose, provider_id=1,
                   config_version_hash=route["config_version_hash"])
        for sequence in range(1, 8):
            insert(conn, "chat_run_events", run_id=RUN, seq=sequence, event_type="part.completed",
                   payload=seal("chat_run_events", "payload", f'{{"seq":{sequence}}}'))
        fallback = json.dumps({"replacement": {"route": executor}})
        insert(conn, "chat_run_segments", run_id=RUN, segment_id="segment-1", ordinal=1,
               result_payload=seal("chat_run_segments", "result_payload", fallback),
               **sealed("chat_run_segments", usage_payload='{"tokens":3}'))
        insert(conn, "chat_run_interactions", id="interaction-1", run_id=RUN,
               **sealed("chat_run_interactions", request_ciphertext='{"q":1}', response_ciphertext='{"a":1}'))
        _seed_approval(conn, sealed("chat_tool_approvals", arguments_ciphertext=json.dumps(ARGUMENTS)))
        insert(conn, "chat_tool_approvals", run_id=RUN, call_id="call-v1", tool_name="legacy", arguments="{}",
               status="pending", requested_at=STAMP, expires_at=STAMP)
        insert(conn, "chat_delegation_calls", id="delegation-1",
               **sealed("chat_delegation_calls", result_payload='{"r":1}'))
        insert(conn, "chat_jobs", id="job-1", kind="title_generate", idempotency_key="job-1",
               payload=seal("chat_jobs", "payload", json.dumps({"summary_route": executor})))
        insert(conn, "chat_batch_items", batch_id="batch-1", ordinal=1, operation="responses", state="completed",
               capability_snapshot=json.dumps(capability),
               **sealed("chat_batch_items", request_ciphertext='{"in":1}', result_ciphertext='{"out":1}'))

        insert(conn, "chat_memories", id=7, scope="account", **sealed("chat_memories", content="pre-vault memory"))
        _seed_note(conn)
        expected["memory_vault_notes", "body_ciphertext"] = BODY
        with service_key(OLD):
            digests = [memory_store.memory_content_fingerprint(text) for text in (OLD_BODY, BODY, "pre-vault memory")]
        owners = ((NOTE, None), (NOTE, None), (None, 7))
        for sequence, ((note, memory), digest) in enumerate(zip(owners, digests, strict=True), start=1):
            insert(conn, "chat_memory_outbox", change_seq=sequence, vault_note_id=note, memory_id=memory,
                   mutation="upsert", status="completed", content_hash=digest,
                   event_key=f"memory:{note or memory}:upsert:{digest}:{sequence}")
    return SimpleNamespace(plaintexts=expected, digest=digests[1])


def _seed_approval(conn: sa.Connection, arguments: dict[str, str]) -> None:
    owner = {"owner_user_id": "user-1", "project_id": "project-1", "call_id": CALL}
    identity = {
        "source": "mcp", "effect": "external_mutation", "tool_definition_hash": "d" * 64, "config_fingerprint": "c" * 64,
        "destination_origin": "https://tool.example", "preview_fingerprint": "f" * 64,
        "expires_at": STAMP + timedelta(minutes=15),
    }
    with service_key(OLD):
        dispatch = interactions._approval_dispatch_hmac(
            run_id=RUN, **owner, name="delete_file", arguments=ARGUMENTS, **identity,
        )
        decision = interactions._approval_decision_hmac(
            dispatch_hmac=dispatch, **owner, decision="approve", decided_by_user_id="user-1", decided_at=STAMP,
        )
    insert(conn, "chat_tool_approvals", run_id=RUN, call_id=CALL, tool_name="delete_file", arguments="{}",
           status="approved", dispatch_hmac=dispatch, decision_hmac=decision, decided_at=STAMP,
           decided_by_user_id="user-1", requested_at=STAMP, **identity, **arguments)


def _seed_note(conn: sa.Connection) -> None:
    scope = vault_store.scope_key("user-1", None, None, "user_note", None, "chat-1")
    for revision, body in enumerate((OLD_BODY, BODY), start=1):
        with service_key(OLD):
            digest = vault_store.note_body_hash(scope, revision, body)
        insert(conn, "memory_vault_revisions", note_id=NOTE, revision=revision, body_hash=digest, title="v3: plan",
               body_ciphertext=seal("memory_vault_revisions", "body_ciphertext", body))
    insert(conn, "memory_vault_notes", id=NOTE, scope_key=scope, revision=2, body_hash=digest, title="v3: plan",
           kind="user_note", body_ciphertext=seal("memory_vault_notes", "body_ciphertext", BODY))


CHANNEL = {"messages": [{"role": "user", "content": "checkpointed"}]}


def serializer(key: bytes) -> EncryptedSerializer:
    with service_key(key):
        cipher = checkpointer.ChatCheckpointCipher(crypto.derive_encryption_subkey(checkpointer._DOMAIN))
    return EncryptedSerializer(cipher)


def seed_sqlite_checkpoints(engine: sa.Engine) -> None:
    kind, blob = serializer(OLD).dumps_typed(CHANNEL)
    row = {"thread_id": THREAD, "checkpoint_ns": "", "channel": "messages"}
    with engine.begin() as conn:
        insert(conn, "checkpoint_blobs", **row, version="1", type=kind, blob=blob)
        insert(conn, "checkpoint_blobs", **row, version="2", type="empty", blob=None)
        insert(conn, "checkpoint_blobs", **row, version="3", type="msgpack", blob=b"\x01")
        for index in range(3):
            insert(conn, "checkpoint_writes", **row, checkpoint_id="1", task_id="task", idx=index, type=kind, blob=blob)


def seed_sqlite_memory_index(engine: sa.Engine, digest: str) -> None:
    with engine.begin() as conn:
        insert(conn, "chat_memory_vectors", generation=1, memory_id=NOTE, content_hash=digest)


# ── acceptance: the service itself, under one key ───────────────────────────


def assert_service_reads(engine: sa.Engine, seeded: SimpleNamespace, key: bytes) -> None:
    """Every seeded location is readable, and every stored digest is accepted, by service code using ``key``."""
    for (table, column), plaintext in seeded.plaintexts.items():
        assert unseal(table, column, dump(engine, table)[0][column], key) == plaintext, (table, column)

    def load(table: str, column: str) -> dict:
        return json.loads(unseal(table, column, dump(engine, table)[0][column], key))

    archive = load("chat_extension_archives", "encrypted_snapshot")
    with service_key(key):
        assert crypto.decrypt_llm_provider_key(archive["extension"]["encrypted_headers"]) == "nested headers"
        assert crypto.decrypt_llm_provider_key(archive["oauth_connections"][0]["encrypted_tokens"]) == "nested tokens"
        assert crypto.decrypt_llm_provider_key(archive["legacy_credentials"][0]["encrypted_values"]) == "nested values"
    assert archive["extension"]["encrypted_oauth_client_secret"] is None
    payloads = [unseal("chat_run_events", "payload", row["payload"], key) for row in dump(engine, "chat_run_events")]
    assert [json.loads(payload)["seq"] for payload in payloads] == list(range(1, 8))

    with service_key(key), engine.connect() as conn:
        routes = live_routes(conn)
        with Session(bind=conn) as session:
            run, approval = session.get(ChatRun, RUN), session.get(ChatToolApproval, (RUN, CALL))
            dispatch = interactions._validated_approval_dispatch_hmac(run=run, approval=approval)
            interactions._validated_approval_decision_hmac(
                run=run, approval=approval, decision="approve", dispatch_hmac=dispatch,
            )
    executor, search = (routes[name]["config_version_hash"] for name in ("executor", "search"))
    for table in ("chat_runs", "chat_batch_items"):
        snapshot = json.loads(dump(engine, table)[0]["capability_snapshot"])
        assert snapshot["config_version_hash"] == executor
        assert snapshot["feature_routes"]["search"]["config_version_hash"] == search
        assert snapshot["model_name"] == "모델"
    assert {row["purpose"]: row["config_version_hash"] for row in dump(engine, "chat_run_providers")} == {
        "executor": executor, "search": search,
    }
    segment = load("chat_run_segments", "result_payload")
    assert segment["replacement"]["route"]["config_version_hash"] == executor
    assert load("chat_jobs", "payload")["summary_route"]["config_version_hash"] == executor

    with service_key(key):
        [note], revisions = dump(engine, "memory_vault_notes"), dump(engine, "memory_vault_revisions")
        for row in revisions:
            body = crypto.decrypt_chat_content(row["body_ciphertext"])
            assert row["body_hash"] == vault_store.note_body_hash(note["scope_key"], row["revision"], body)
        assert note["body_hash"] == revisions[-1]["body_hash"]
        for row, body in zip(dump(engine, "chat_memory_outbox"), (OLD_BODY, BODY, "pre-vault memory"), strict=True):
            assert row["content_hash"] == memory_store.memory_content_fingerprint(body)
            assert f":{row['content_hash']}:" in row["event_key"]

    # A row that never was ciphertext stays exactly as it is.
    assert [dump(engine, "chat_messages")[1][name] for name in ("content", "reasoning")] == ["written before encryption", ""]


def assert_checkpoints_read(engine: sa.Engine, key: bytes) -> None:
    for table in ("checkpoint_blobs", "checkpoint_writes"):
        rows = [row for row in dump(engine, table) if "+" in row["type"]]
        assert rows
        for row in rows:
            assert serializer(key).loads_typed((row["type"], row["blob"])) == CHANNEL


def naive_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)
