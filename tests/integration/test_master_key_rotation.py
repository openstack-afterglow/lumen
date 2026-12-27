"""Master-key rotation on real servers: locks, ON UPDATE columns, killed connections and the real PostgreSQL writers.

Each test owns throw-away databases, because a rotation covers a whole database and refuses rows it cannot read.
``LUMEN_TEST_ADMIN_DATABASE_URL`` (MariaDB account that may create databases) is set by ``lumen-test integration``
and CI. The PostgreSQL cases also need ``LUMEN_TEST_POSTGRES_URL`` (a superuser on a disposable pgvector server) and
are skipped without it:

    docker run -d --rm -e POSTGRES_PASSWORD=dev -p 127.0.0.1:55432:5432 pgvector/pgvector:0.8.6-pg16
    LUMEN_TEST_POSTGRES_URL=postgresql://postgres:dev@127.0.0.1:55432/postgres \
        uv run lumen-test integration -k master_key_rotation
"""

from __future__ import annotations

import json
import os
import re
from uuid import uuid4

import pytest
import rotation_fixtures as fx
import sqlalchemy as sa
from langgraph.checkpoint.base import empty_checkpoint
from lumen_memory_default.index import PgVectorMemoryIndex
from lumen_plugin_api.memory import MemoryVector
from sqlalchemy.pool import NullPool

from lumen.config import get_settings
from lumen.scripts import rotate_master_key as tool
from lumen.services.checkpointer import ChatCheckpointer

pytestmark = pytest.mark.integration


@pytest.fixture
def mariadb():
    """A database with the ledger schema and every key-bound location filled under the old key."""
    admin_url = os.environ.get("LUMEN_TEST_ADMIN_DATABASE_URL", "").strip()
    if not admin_url:
        pytest.skip("LUMEN_TEST_ADMIN_DATABASE_URL is not set")
    url = sa.make_url(admin_url).set(drivername="mysql+pymysql")
    name = f"lumen_rotation_{uuid4().hex[:12]}"
    admin = sa.create_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {name} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    engine = sa.create_engine(url.set(database=name), poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("SET SESSION FOREIGN_KEY_CHECKS=0")
            for statement in re.findall(r"^CREATE TABLE .*?;$", fx.SNAPSHOT.read_text(encoding="utf-8"), re.S | re.M):
                conn.exec_driver_sql(statement.replace("%", "%%"))
        engine.seeded = fx.seed_mariadb(engine)
        engine.admin = admin
        yield engine
    finally:
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE {name}")


@pytest.fixture
def postgres():
    admin_dsn = os.environ.get("LUMEN_TEST_POSTGRES_URL", "").strip()
    if not admin_dsn:
        pytest.skip("LUMEN_TEST_POSTGRES_URL is not set")
    name = f"lumen_rotation_{uuid4().hex[:12]}"
    admin = sa.create_engine(
        sa.make_url(admin_dsn).set(drivername="postgresql+psycopg"), poolclass=NullPool, isolation_level="AUTOCOMMIT",
    )
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {name}")
    url = sa.make_url(admin_dsn).set(database=name)
    engine = sa.create_engine(url.set(drivername="postgresql+psycopg"), poolclass=NullPool)
    engine.admin, engine.dsn = admin, url.render_as_string(hide_password=False)
    try:
        yield engine
    finally:
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
def rotate(monkeypatch, capsys):
    """Run the command in this process against explicit databases, as the runbook does with files."""

    def run(*argv, mariadb, postgres=None, old=fx.OLD, new=fx.NEW):
        monkeypatch.setenv("ROTATION_OLD_KEY", old.hex())
        monkeypatch.setenv("ROTATION_NEW_KEY", new.hex())
        monkeypatch.setattr(get_settings(), "lumen_encryption_key", old.hex())
        async_url = mariadb.url.set(drivername="mysql+aiomysql").render_as_string(hide_password=False)
        monkeypatch.setenv("ROTATION_DATABASE_URL", async_url)
        argv = [*argv, *(["--writers-stopped"] if "--apply" in argv else [])]
        if postgres is None:
            argv += ["--no-checkpoints", "--no-memory-index"]
        else:
            monkeypatch.setenv("ROTATION_CHECKPOINT_URL", postgres.dsn)
            monkeypatch.setenv("ROTATION_MEMORY_INDEX_URL", postgres.dsn)
        code = tool.main(argv)
        report = json.loads(capsys.readouterr().out)
        assert (code == 0) == report["ok"], report
        return report

    return run


def _untouched(engine) -> dict:
    """Everything the rotation has no business changing, including ON UPDATE timestamps."""
    covered = {store.table: {*store.columns, *store.macs} for store in tool.MARIADB}
    return {
        table: [{name: value for name, value in row.items() if name not in covered.get(table, ())}
                for row in fx.dump(engine, table)]
        for table in fx.snapshot_columns()
    }


def test_mariadb_round_trip(mariadb, rotate):
    before = _untouched(mariadb)
    checked = rotate("--check", mariadb=mariadb)
    assert checked["totals"]["old_key"] and not checked["unverified"] and not checked["uncovered"]
    assert not rotate("--verify", mariadb=mariadb)["ok"]
    fx.assert_service_reads(mariadb, mariadb.seeded, fx.OLD)

    assert rotate("--apply", mariadb=mariadb)["ok"]
    fx.assert_service_reads(mariadb, mariadb.seeded, fx.NEW)
    assert _untouched(mariadb) == before
    assert rotate("--verify", mariadb=mariadb)["totals"]["old_key"] == 0
    assert rotate("--apply", "--resume", mariadb=mariadb)["databases"]["mariadb"]["rows_to_rewrite"] == 0

    assert rotate("--apply", "--commit-per-batch", "--batch-rows", "2", mariadb=mariadb, old=fx.NEW, new=fx.OLD)["ok"]
    fx.assert_service_reads(mariadb, mariadb.seeded, fx.OLD)


def _kill_after(monkeypatch, database, calls, kill):
    """Have the server drop the rotation's own connection after the n-th batch it wrote to one database."""
    real, seen = tool.Rotation._store, []

    def store(self, conn, *args):
        real(self, conn, *args)
        if self._database == database:
            seen.append(None)
            if len(seen) == calls:
                kill(conn)

    monkeypatch.setattr(tool.Rotation, "_store", store)


def _kill_mariadb(engine):
    def kill(conn):
        session = conn.execute(sa.select(sa.func.connection_id())).scalar()
        with engine.admin.connect() as admin:
            admin.exec_driver_sql(f"KILL {session}")

    return kill


@pytest.mark.parametrize("per_batch", [False, True])
def test_a_killed_mariadb_connection_rolls_back_and_a_rerun_converges(mariadb, rotate, monkeypatch, per_batch):
    options = ["--commit-per-batch"] if per_batch else []
    with monkeypatch.context() as patch:
        _kill_after(patch, "mariadb", 12, _kill_mariadb(mariadb))
        stopped = rotate("--apply", *options, mariadb=mariadb)
    assert stopped["reason"].startswith("rotation stopped") and stopped["error_type"] == "OperationalError"
    state = rotate("--check", mariadb=mariadb)
    assert state["ok"] and not state["unverified"]
    assert bool(state["totals"]["new_key"]) is per_batch
    if not per_batch:
        fx.assert_service_reads(mariadb, mariadb.seeded, fx.OLD)
    assert rotate("--apply", *options, mariadb=mariadb)["ok"]
    fx.assert_service_reads(mariadb, mariadb.seeded, fx.NEW)


def test_apply_refuses_other_sessions_and_a_second_rotation(mariadb, rotate):
    with mariadb.connect() as conn:
        conn.execute(sa.select(1))
        refused = rotate("--apply", mariadb=mariadb)
        assert refused["reason"].startswith("other database sessions are open")
        assert refused["other_writers"] == ["mariadb: 1 other database sessions"]
        conn.execute(sa.select(sa.func.get_lock(tool._LOCK_NAME, 0)))
        refused = rotate("--apply", "--allow-other-sessions", mariadb=mariadb)
        assert refused["reason"] == "another rotation is running against this database"
        conn.execute(sa.select(sa.func.release_lock(tool._LOCK_NAME)))
        fx.assert_service_reads(mariadb, mariadb.seeded, fx.OLD)
        assert rotate("--apply", "--allow-other-sessions", mariadb=mariadb)["ok"]
    fx.assert_service_reads(mariadb, mariadb.seeded, fx.NEW)


# ── both databases ──────────────────────────────────────────────────────────

_CONFIG = {"configurable": {"thread_id": fx.THREAD, "checkpoint_ns": ""}}
_STATE = {"messages": [{"role": "user", "content": "체크포인트 " * 500}], "loop_count": 3}
_INTERRUPT = {"kind": "tool_approval", "calls": [{"call_id": fx.CALL}]}


async def _seed_postgres(engine, digest: str) -> None:
    """Write with the service's checkpointer and the default memory plugin, not with test SQL."""
    with fx.service_key(fx.OLD):
        checkpointer = ChatCheckpointer()
        assert await checkpointer.start(engine.dsn)
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = _STATE
    checkpoint["channel_versions"] = {"messages": "1", "loop_count": "1"}
    config = await checkpointer.saver.aput(_CONFIG, checkpoint, {}, checkpoint["channel_versions"])
    for index in range(5):
        await checkpointer.saver.aput_writes(config, [("messages", index), ("__interrupt__", _INTERRUPT)], f"task-{index}")
    await checkpointer.close()

    index = PgVectorMemoryIndex(engine.dsn, dimensions=3)
    await index.setup()
    for generation in (1, 2):
        await index.upsert(MemoryVector(
            memory_id=fx.NOTE, generation=generation, user_id="user-1", project_id=None, workspace_id=None,
            embedding=[1.0, 0.0, 0.0], embedding_model="test", content_hash=digest,
        ))


async def _assert_postgres_reads(engine, mariadb, key: bytes) -> None:
    with fx.service_key(key):
        checkpointer = ChatCheckpointer()
        assert await checkpointer.start(engine.dsn)
    try:
        stored = await checkpointer.saver.aget_tuple(_CONFIG)
        assert stored.checkpoint["channel_values"] == _STATE
        assert sorted(value for _task, channel, value in stored.pending_writes if channel == "messages") == list(range(5))
        assert [value for _task, channel, value in stored.pending_writes if channel == "__interrupt__"] == [_INTERRUPT] * 5
    finally:
        await checkpointer.close()
    current = fx.dump(mariadb, "chat_memory_outbox")[1]["content_hash"]
    with engine.connect() as conn:
        rows = conn.execute(sa.text("SELECT content_hash, embedding::text FROM chat_memory_vectors")).all()
    assert [tuple(row) for row in rows] == [(current, "[1,0,0]")] * 2


async def test_both_databases_round_trip(mariadb, postgres, rotate):
    await _seed_postgres(postgres, mariadb.seeded.digest)
    checked = rotate("--check", mariadb=mariadb, postgres=postgres)
    stores = checked["databases"]["checkpoints"]["stores"]
    assert stores["checkpoint_blobs.blob"]["old_key"] == 1 and stores["checkpoint_writes.blob"]["old_key"] == 10
    assert checked["databases"]["memory_index"]["stores"] == {"chat_memory_vectors.content_hash": {"old_key": 2}}

    assert rotate("--apply", "--batch-rows", "3", mariadb=mariadb, postgres=postgres)["ok"]
    assert rotate("--verify", mariadb=mariadb, postgres=postgres)["ok"]
    fx.assert_service_reads(mariadb, mariadb.seeded, fx.NEW)
    await _assert_postgres_reads(postgres, mariadb, fx.NEW)


async def test_an_interruption_between_mariadb_and_postgresql_converges(mariadb, postgres, rotate, monkeypatch):
    await _seed_postgres(postgres, mariadb.seeded.digest)

    def terminate(conn):
        session = conn.execute(sa.text("SELECT pg_backend_pid()")).scalar()
        with postgres.admin.connect() as admin:
            admin.execute(sa.text("SELECT pg_terminate_backend(:pid)"), {"pid": session})

    with monkeypatch.context() as patch:
        _kill_after(patch, "checkpoints", 2, terminate)
        stopped = rotate("--apply", "--batch-rows", "3", mariadb=mariadb, postgres=postgres)
    assert "committed so far: mariadb" in stopped["reason"]
    # MariaDB is on the new key and PostgreSQL on the old one: no single key starts the service completely.
    fx.assert_service_reads(mariadb, mariadb.seeded, fx.NEW)
    assert not rotate("--verify", mariadb=mariadb, postgres=postgres)["ok"]
    state = rotate("--check", mariadb=mariadb, postgres=postgres)
    assert state["databases"]["checkpoints"]["stores"]["checkpoint_writes.blob"] == {"old_key": 10}

    assert rotate("--apply", mariadb=mariadb, postgres=postgres)["ok"]
    assert rotate("--verify", mariadb=mariadb, postgres=postgres)["ok"]
    await _assert_postgres_reads(postgres, mariadb, fx.NEW)


async def test_apply_refuses_an_open_postgresql_session(mariadb, postgres, rotate):
    await _seed_postgres(postgres, mariadb.seeded.digest)
    with postgres.connect() as conn:
        conn.execute(sa.select(1))
        refused = rotate("--apply", mariadb=mariadb, postgres=postgres)
    # Both logical databases live in this one PostgreSQL database.
    assert refused["other_writers"] == [f"{name}: 1 other database sessions" for name in ("checkpoints", "memory_index")]
    fx.assert_service_reads(mariadb, mariadb.seeded, fx.OLD)
    await _assert_postgres_reads(postgres, mariadb, fx.OLD)
