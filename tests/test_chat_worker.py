import asyncio
import logging
import uuid
from types import SimpleNamespace

import pytest

from lumen import worker as chat_worker
from lumen.services import auxiliary, checkpointer


class _FakeCheckpointer:
    def __init__(self) -> None:
        self.started_with: list[str] = []
        self.closed = False

    async def start(self, dsn: str) -> bool:
        self.started_with.append(dsn)
        return True

    async def close(self) -> None:
        self.closed = True


def _settings(**overrides):
    base = dict(
        database_url="mysql+aiomysql://test",
        database_pool_size=1,
        database_max_overflow=0,
        database_connect_timeout=10,
        database_pool_timeout=10,
        database_unhealthy_seconds=15,
        chat_checkpointer_postgres_url=None,
        chat_semantic_memory_enabled=False,
        worker_concurrency=4,
        worker_heartbeat_seconds=5,
        worker_drain_seconds=300,
        worker_workload_classes=["online_text", "online_media"],
        batch_enabled=False,
        runtime_config=SimpleNamespace(enabled=False, pools=[]),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _FakeRegistry:
    digest = "0" * 64
    ready = True

    def load(self) -> None:
        return None

    async def start(self, host) -> None:
        return None

    async def close(self) -> None:
        return None


def _patch_serve_dependencies(monkeypatch, fake_checkpointer, **settings_overrides):
    monkeypatch.setattr(chat_worker, "get_settings", lambda: _settings(**settings_overrides))
    monkeypatch.setattr(chat_worker, "init_db", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(chat_worker, "get_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(chat_worker, "build_host", lambda: None)
    monkeypatch.setattr(checkpointer, "chat_checkpointer", fake_checkpointer)

    async def start_bifrost_runtime() -> None:
        return None

    monkeypatch.setattr("lumen.services.bifrost_runtime.start_bifrost_runtime", start_bifrost_runtime)

    async def register(self) -> None:
        self.registration_id = "registration-1"

    async def heartbeat(self) -> None:
        return None

    monkeypatch.setattr(chat_worker.WorkerLoop, "register", register)
    monkeypatch.setattr(chat_worker.WorkerLoop, "heartbeat", heartbeat)

    async def no_recovery(*, owner, registration_id):
        return []

    monkeypatch.setattr(chat_worker, "recover_stale_runs", no_recovery)


async def test_worker_owns_checkpointer_lifecycle(monkeypatch):
    fake = _FakeCheckpointer()
    _patch_serve_dependencies(monkeypatch, fake, chat_checkpointer_postgres_url="postgresql://checkpoint")

    async def stop_worker(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(chat_worker, "_next_run_ids", stop_worker)
    monkeypatch.setattr("lumen.db.close_db", stop_worker)

    with pytest.raises(asyncio.CancelledError):
        await chat_worker.serve()

    assert fake.started_with == ["postgresql://checkpoint"]
    assert fake.closed is True


async def test_slow_maintenance_never_blocks_claims(monkeypatch, caplog):
    """A stuck maintenance iteration must not delay polling or dispatch of queued runs."""
    fake = _FakeCheckpointer()
    _patch_serve_dependencies(monkeypatch, fake)
    sweeps: list[int] = []
    claims: list[str] = []
    executed: list[str] = []

    async def expire_inputs() -> list[str]:
        sweeps.append(1)
        await asyncio.sleep(3600)  # never finishes during the test
        return []

    async def next_run_ids(limit: int, **_routing) -> list[str]:
        claims.append(f"claim-{len(claims)}")
        if len(claims) == 1:
            return ["run-1"]
        raise asyncio.CancelledError

    async def execute_run(run_id: str, *, owner: str, registration_id: str | None = None) -> bool:
        assert registration_id == "registration-1"
        executed.append(run_id)
        return True

    monkeypatch.setattr(chat_worker, "expire_pending_inputs", expire_inputs)
    monkeypatch.setattr(chat_worker, "_next_run_ids", next_run_ids)
    monkeypatch.setattr(chat_worker, "execute_queued_run", execute_run)

    async def close_db():
        return None

    monkeypatch.setattr("lumen.db.close_db", close_db)

    with caplog.at_level(logging.INFO, logger="lumen.worker"):
        with pytest.raises(asyncio.CancelledError):
            await chat_worker.serve()

    assert sweeps == [1]
    assert executed == ["run-1"]
    assert len(claims) == 2
    messages = [record.getMessage() for record in caplog.records]
    assert "worker ready capacity=4" in messages
    # Shutdown begins with the claimed run in flight and completes only after it returns.
    started = messages.index("worker shutdown started active=1 draining=False")
    returned = messages.index("worker run execution returned run_id=invalid claimed=True")
    assert started < returned < messages.index("worker shutdown complete")


async def test_worker_run_logs_dispatch_and_claim_without_claimed_success(monkeypatch, caplog):
    run_id = str(uuid.uuid4())

    async def rejected_claim(*_args, **_kwargs):
        return False

    monkeypatch.setattr(chat_worker, "execute_queued_run", rejected_claim)
    with caplog.at_level(logging.DEBUG, logger="lumen.worker"):
        loop = chat_worker.WorkerLoop(owner="host:1", capacity=1, heartbeat_seconds=5, drain_seconds=30,
                                      workload_classes=["online_text"])
        loop.launch(run_id)
        await asyncio.gather(loop.active[run_id])
        loop.start_drain()

    messages = [record.getMessage() for record in caplog.records]
    assert f"worker run dispatched run_id={run_id} active=1" in messages
    assert f"worker run execution returned run_id={run_id} claimed=False" in messages
    assert "worker drain started active=0" in messages
    assert not any("success" in message or "completed" in message for message in messages)
    assert not any("host:1" in message for message in messages)


async def test_worker_provider_error_does_not_log_secret_or_untrusted_run_id(monkeypatch, caplog):
    malicious_run_id = "secret-prompt\nAuthorization: Bearer secret-token"

    async def provider_failure(*_args, **_kwargs):
        raise RuntimeError("provider secret-token prompt and SQL parameters")

    monkeypatch.setattr(chat_worker, "execute_queued_run", provider_failure)
    with caplog.at_level(logging.DEBUG, logger="lumen.worker"):
        loop = chat_worker.WorkerLoop(owner="host:1", capacity=1, heartbeat_seconds=5, drain_seconds=30,
                                      workload_classes=["online_text"])
        loop.launch(malicious_run_id)
        await asyncio.gather(loop.active[malicious_run_id])

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "worker run dispatched run_id=invalid active=1" in messages
    assert "durable chat run execution failed run_id=invalid" in messages
    assert "secret" not in messages
    assert all(record.exc_info is None for record in caplog.records)


async def test_worker_title_and_maintenance_errors_do_not_log_provider_text(caplog):
    async def provider_failure(*_args, **_kwargs):
        raise RuntimeError("secret-provider-response")

    title_called = asyncio.Event()

    async def title_failure(*_args, **_kwargs):
        title_called.set()
        raise RuntimeError("secret-provider-response")

    with caplog.at_level(logging.DEBUG, logger="lumen.worker"):
        maintenance = chat_worker._Maintenance("heartbeat", provider_failure, interval=1)
        await maintenance._run()
        title_task = asyncio.create_task(
            chat_worker._title_processor_loop(title_failure, owner="worker", stop=asyncio.Event()),
        )
        await title_called.wait()
        title_task.cancel()
        await asyncio.gather(title_task, return_exceptions=True)

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "worker maintenance job failed name=heartbeat" in messages
    assert "durable title generation job failed" in messages
    assert "secret" not in messages
    assert all(record.exc_info is None for record in caplog.records)


async def test_worker_dispatches_independent_title_job_task(monkeypatch):
    fake = _FakeCheckpointer()
    _patch_serve_dependencies(monkeypatch, fake)
    called = []

    async def fake_title_processor(*, owner):
        called.append(owner)
        await asyncio.sleep(0)
        return False

    async def stop_worker(*_args, **_kwargs):
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    monkeypatch.setattr("lumen.services.title_jobs.process_one", fake_title_processor)
    monkeypatch.setattr(chat_worker, "_next_run_ids", stop_worker)
    monkeypatch.setattr("lumen.db.close_db", stop_worker)

    with pytest.raises(asyncio.CancelledError):
        await chat_worker.serve()

    assert called


async def test_title_processor_loop_keeps_draining_until_cancelled():
    calls: list[str] = []

    async def processor(*, owner: str) -> bool:
        calls.append(owner)
        if len(calls) >= 2:
            raise asyncio.CancelledError
        return True

    with pytest.raises(asyncio.CancelledError):
        await chat_worker._title_processor_loop(processor, owner="worker-1", stop=asyncio.Event())

    assert calls == ["worker-1", "worker-1"]


async def test_title_processor_loop_stopped_before_start_never_claims():
    stop = asyncio.Event()
    stop.set()

    async def processor(*, owner):
        pytest.fail("a stopped title scheduler must not claim work")

    await chat_worker._title_processor_loop(processor, owner="worker", stop=stop)


async def test_title_processor_loop_stop_interrupts_idle_sleep(monkeypatch):
    stop = asyncio.Event()
    sleeping = asyncio.Event()
    calls = []

    async def processor(*, owner):
        calls.append(owner)
        return False

    async def idle_sleep(delay):
        assert delay == 0.5
        sleeping.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(chat_worker.asyncio, "sleep", idle_sleep)
    task = asyncio.create_task(chat_worker._title_processor_loop(processor, owner="worker", stop=stop))
    try:
        await asyncio.wait_for(sleeping.wait(), timeout=1)
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert calls == ["worker"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("worked", [False, True])
async def test_title_processor_loop_consumed_cancel_cannot_resume_scheduling(monkeypatch, worked):
    stop = asyncio.Event()
    entered = asyncio.Event()
    calls = []
    sleeps = []

    async def processor(*, owner):
        calls.append(owner)
        if len(calls) > 1:
            await asyncio.Event().wait()
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return worked

    async def idle_sleep(delay):
        sleeps.append(delay)
        await asyncio.Event().wait()

    monkeypatch.setattr(chat_worker.asyncio, "sleep", idle_sleep)
    task = asyncio.create_task(chat_worker._title_processor_loop(processor, owner="worker", stop=stop))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        stop.set()
        task.cancel()
        _, pending = await asyncio.wait({task}, timeout=1)
        assert not pending, "a consumed cancellation must not keep the title scheduler alive"
        await task
        assert calls == ["worker"]
        assert sleeps == []
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_title_processor_loop_stop_preserves_admitted_step_and_lease(monkeypatch):
    stop = asyncio.Event()
    entered = asyncio.Event()
    release = asyncio.Event()
    steps = []
    calls = []
    cancelled = []

    async def begin(owner):
        steps.append(("begin", owner))
        return True

    async def end(owner):
        steps.append(("end", owner))

    @auxiliary.worker_step
    async def processor(*, owner):
        calls.append(owner)
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.append(owner)
            raise
        return True

    monkeypatch.setattr(auxiliary, "_begin_step", begin)
    monkeypatch.setattr(auxiliary, "_end_step", end)
    task = asyncio.create_task(chat_worker._title_processor_loop(processor, owner="worker", stop=stop))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        stop.set()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert steps == [("begin", "worker")]
        assert calls == ["worker"]
        assert cancelled == []
        release.set()
        _, pending = await asyncio.wait({task}, timeout=1)
        assert not pending
        assert task.cancelled()
        assert steps == [("begin", "worker"), ("end", "worker")]
        assert calls == ["worker"]
        assert cancelled == []
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("cleanup", ["drain", "error"])
async def test_worker_title_cleanup_stops_after_consumed_cancel(monkeypatch, cleanup):
    fake = _FakeCheckpointer()
    _patch_serve_dependencies(monkeypatch, fake)
    entered = asyncio.Event()
    loops = []
    calls = []
    title_tasks = []

    async def register(self):
        self.registration_id = "registration-1"
        loops.append(self)

    async def processor(*, owner):
        calls.append(owner)
        title_tasks.append(asyncio.current_task())
        entered.set()
        if len(calls) > 1:
            await asyncio.Event().wait()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return False

    async def next_run_ids(*_args, **_kwargs):
        await entered.wait()
        if cleanup == "error":
            raise RuntimeError("claim loop failed")
        loops[0].start_drain()
        return ["not-admitted-during-drain"]

    async def drain_transition(self):
        return True

    async def close_db():
        return None

    monkeypatch.setattr(chat_worker.WorkerLoop, "register", register)
    monkeypatch.setattr(chat_worker.WorkerLoop, "mark_draining", drain_transition)
    monkeypatch.setattr(chat_worker.WorkerLoop, "acknowledge_drain", drain_transition)
    monkeypatch.setattr(chat_worker._Maintenance, "tick", lambda self, now: None)
    monkeypatch.setattr(chat_worker, "_next_run_ids", next_run_ids)
    monkeypatch.setattr("lumen.services.title_jobs.process_one", processor)
    monkeypatch.setattr("lumen.db.close_db", close_db)
    task = asyncio.create_task(chat_worker._serve())
    try:
        _, pending = await asyncio.wait({task}, timeout=1)
        assert not pending, "worker cleanup must finish after title cancellation is consumed"
        if cleanup == "error":
            with pytest.raises(RuntimeError, match="claim loop failed"):
                await task
        else:
            await task
        assert loops[0].draining.is_set() is (cleanup == "drain")
        assert calls == ["registration-1"]
        assert title_tasks[0].done()
        assert not title_tasks[0].cancelled()
        assert fake.closed
    finally:
        for title_task in title_tasks:
            if not title_task.done():
                title_task.cancel()
        task.cancel()
        await asyncio.gather(task, *title_tasks, return_exceptions=True)


async def test_worker_title_stop_precedes_other_auxiliary_cleanup(monkeypatch):
    fake = _FakeCheckpointer()
    _patch_serve_dependencies(monkeypatch, fake)
    entered = asyncio.Event()
    release_processor = asyncio.Event()
    stopping = asyncio.Event()
    release_cleanup = asyncio.Event()
    calls = []
    title_tasks = []

    async def processor(*, owner):
        calls.append(owner)
        title_tasks.append(asyncio.current_task())
        entered.set()
        await release_processor.wait()
        return False

    async def next_run_ids(*_args, **_kwargs):
        await entered.wait()
        raise RuntimeError("claim loop failed")

    async def maintenance_stop(self):
        stopping.set()
        await release_cleanup.wait()

    async def close_db():
        return None

    monkeypatch.setattr(chat_worker._Maintenance, "tick", lambda self, now: None)
    monkeypatch.setattr(chat_worker._Maintenance, "stop", maintenance_stop)
    monkeypatch.setattr(chat_worker, "_next_run_ids", next_run_ids)
    monkeypatch.setattr("lumen.services.title_jobs.process_one", processor)
    monkeypatch.setattr("lumen.db.close_db", close_db)
    task = asyncio.create_task(chat_worker._serve())
    try:
        await asyncio.wait_for(stopping.wait(), timeout=1)
        release_processor.set()
        _, pending = await asyncio.wait({title_tasks[0]}, timeout=1)
        assert not pending, "title scheduling must stop before awaiting other maintenance"
        assert calls == ["registration-1"]
        assert not task.done()
        release_cleanup.set()
        with pytest.raises(RuntimeError, match="claim loop failed"):
            await asyncio.wait_for(asyncio.shield(task), timeout=1)
        assert fake.closed
    finally:
        release_processor.set()
        release_cleanup.set()
        for title_task in title_tasks:
            if not title_task.done():
                title_task.cancel()
        task.cancel()
        await asyncio.gather(task, *title_tasks, return_exceptions=True)


async def test_worker_loop_refills_freed_slot_and_drain_rejects_new_claims(monkeypatch):
    """Capacity bounds concurrent runs, a finished run frees its slot at once, drain stops claiming."""
    gates: dict[str, asyncio.Event] = {}

    async def execute_run(run_id: str, *, owner: str, registration_id: str | None = None) -> bool:
        assert registration_id is None
        gates[run_id] = asyncio.Event()
        await gates[run_id].wait()
        return True

    monkeypatch.setattr(chat_worker, "execute_queued_run", execute_run)
    loop = chat_worker.WorkerLoop(owner="w", capacity=2, heartbeat_seconds=5, drain_seconds=300,
                                  workload_classes=["online_text"])

    loop.launch("a")
    loop.launch("b")
    loop.launch("c")  # over capacity: ignored
    await asyncio.sleep(0)
    assert set(loop.active) == {"a", "b"} and loop.free_slots == 0

    gates["a"].set()
    await asyncio.gather(loop.active["a"])
    assert loop.free_slots == 1 and "a" not in loop.active

    loop.start_drain()
    loop.launch("d")
    assert "d" not in loop.active and loop.free_slots == 0
    # Work already in flight is preserved through the drain rather than killed.
    assert "b" in loop.active and not loop.active["b"].done()
    assert loop.drain_overdue() is False
    loop.drain_started_at -= 301
    assert loop.drain_overdue() is True

    gates["b"].set()
    await asyncio.gather(loop.active["b"])
    assert not loop.active


async def test_lost_registration_enters_drain(monkeypatch):
    loop = chat_worker.WorkerLoop(owner="w", capacity=1, heartbeat_seconds=5, drain_seconds=300,
                                  workload_classes=["online_text"])
    loop.registration_id = "registration-1"

    async def heartbeat_worker(registration_id, *, accepting):
        return None

    monkeypatch.setattr("lumen.services.infrastructure.store.heartbeat_worker", heartbeat_worker, raising=False)
    await loop.heartbeat()
    assert loop.draining.is_set()
    assert loop.free_slots == 0


async def test_controller_drain_stops_claims_without_cancelling_admitted_work(monkeypatch):
    loop = chat_worker.WorkerLoop(owner="w", capacity=2, heartbeat_seconds=5, drain_seconds=300,
                                  workload_classes=["online_text"])
    loop.registration_id = "registration-1"
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def execute(run_id, **kwargs):
        entered.set()
        await finish.wait()
        return True

    async def heartbeat(registration_id, *, accepting):
        assert registration_id == loop.registration_id
        calls.append(accepting)
        return "draining"

    monkeypatch.setattr(chat_worker, "execute_queued_run", execute)
    monkeypatch.setattr("lumen.services.infrastructure.store.heartbeat_worker", heartbeat)
    loop.launch("admitted")
    task = loop.active["admitted"]
    await entered.wait()
    try:
        await loop.heartbeat()
        assert loop.draining.is_set() and loop.free_slots == 0
        loop.launch("late")
        assert set(loop.active) == {"admitted"} and not task.done()
        await loop.heartbeat()
        assert calls == [True, False]
    finally:
        finish.set()
        await task
    assert not loop.active


_HINT_KEYS = ["afterglow:chat:runs:online_text:fixed", "afterglow:chat:runs:online_media:fixed"]


class _Discovery:
    """Stubbed queued-row poll and Redis hint list on one fake clock.

    An empty ``BRPOP`` advances the clock by its timeout; a queued row is visible to
    the poll from its commit time. ``events`` records every poll and every awaited wait.
    """

    def __init__(self, monkeypatch, *, rows=(), hints=(), redis_error: str | None = None) -> None:
        self.now = 0.0
        self.rows = list(rows)  # (commit time, run id), oldest first
        self.hints = list(hints)  # (arrival delay, value) delivered by the next BRPOP
        self.redis_error = redis_error
        self.events: list[tuple[str, float]] = []
        self.brpop_calls: list[tuple[list[str], float]] = []
        self.poll_limits: list[int] = []
        monkeypatch.setattr(chat_worker, "queued_run_ids", self.queued_run_ids)
        monkeypatch.setattr(chat_worker, "_get_redis", self.get_redis)

    @property
    def poll_times(self) -> list[float]:
        return [round(at, 3) for kind, at in self.events if kind == "poll"]

    async def queued_run_ids(self, *, registration_id: str, limit: int = 4) -> list[str]:
        assert registration_id == "registration-1"
        self.events.append(("poll", self.now))
        self.poll_limits.append(limit)
        return [run_id for committed_at, run_id in self.rows if committed_at <= self.now][:limit]

    async def get_redis(self):
        if self.redis_error == "connect":
            raise ConnectionError("redis unavailable")
        return self

    async def brpop(self, keys, timeout=0):
        self.brpop_calls.append((keys, timeout))
        if self.redis_error == "command":
            raise ConnectionError("redis unavailable")
        if self.hints:
            delay, value = self.hints.pop(0)
            assert delay <= timeout
            self.now += delay
            self.events.append(("hint", self.now))
            return keys[0].encode(), value
        self.now += timeout
        self.events.append(("wait", self.now))
        return None


async def _discover(limit: int = 4, *, offered=()) -> list[str]:
    return await chat_worker._next_run_ids(
        limit, registration_id="registration-1", hint_keys=_HINT_KEYS, offered=offered
    )


@pytest.mark.parametrize("redis_error", [None, "connect"])
async def test_queued_run_without_hint_is_found_before_any_redis_wait(monkeypatch, redis_error):
    """A row that is already queued must not wait for a Redis hint that was lost."""
    discovery = _Discovery(monkeypatch, rows=[(0.0, "run-1"), (0.0, "run-2")], redis_error=redis_error)

    assert await _discover(limit=2) == ["run-1", "run-2"]

    assert discovery.now == 0.0
    assert discovery.brpop_calls == []
    assert discovery.poll_times == [0.0] and discovery.poll_limits == [2]


@pytest.mark.parametrize("committed_at", [0.01, 0.2, 0.35, 0.99])
async def test_run_queued_during_idle_wait_with_lost_hint_is_found_within_one_short_wait(monkeypatch, committed_at):
    """An idle worker blocked on Redis re-polls SQL after each short wait, not after one second."""
    discovery = _Discovery(monkeypatch, rows=[(committed_at, "run-1")])

    assert await _discover() == ["run-1"]

    assert discovery.now - committed_at <= 0.2 + 1e-9
    assert all(timeout == 0.2 for _keys, timeout in discovery.brpop_calls)
    assert [keys for keys, _timeout in discovery.brpop_calls] == [_HINT_KEYS] * len(discovery.brpop_calls)


@pytest.mark.parametrize("hint", [b"run-2", "run-2"])
async def test_hint_still_leads_the_filtered_poll_and_is_deduplicated(monkeypatch, hint):
    """With a hint the pass is unchanged: one BRPOP, then the DB poll, hint first, no duplicates."""
    discovery = _Discovery(monkeypatch, rows=[(0.05, "run-1"), (0.05, "run-2")], hints=[(0.05, hint)])

    assert await _discover() == ["run-2", "run-1"]

    assert discovery.brpop_calls == [(_HINT_KEYS, 0.2)]
    assert [kind for kind, _at in discovery.events] == ["poll", "hint", "poll"]
    assert discovery.now == 0.05


async def test_hint_the_poll_does_not_return_is_still_handed_to_the_claim(monkeypatch):
    """Discovery never filters a hint itself; the claim transaction re-checks every gate."""
    discovery = _Discovery(monkeypatch, hints=[(0.0, b"run-elsewhere")])

    assert await _discover() == ["run-elsewhere"]
    assert len(discovery.brpop_calls) == 1


async def test_idle_discovery_waits_between_polls_and_stays_bounded(monkeypatch):
    """No work: every re-poll follows one awaited 200 ms Redis wait and the pass ends after a second."""
    discovery = _Discovery(monkeypatch)

    assert await _discover() == []

    assert [kind for kind, _at in discovery.events] == ["poll", *["wait", "poll"] * 5]
    assert discovery.poll_times == [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]
    assert discovery.brpop_calls == [(_HINT_KEYS, 0.2)] * 5


@pytest.mark.parametrize("redis_error", ["connect", "command"])
async def test_redis_failure_ends_the_pass_instead_of_spinning_on_the_database(monkeypatch, redis_error):
    """Without a real Redis wait the pass polls once and leaves pacing to the caller's idle sleep."""
    discovery = _Discovery(monkeypatch, redis_error=redis_error)

    assert await _discover() == []

    assert discovery.poll_times == [0.0]
    assert len(discovery.brpop_calls) == (1 if redis_error == "command" else 0)


async def test_undecodable_hint_is_dropped_without_failing_discovery(monkeypatch):
    discovery = _Discovery(monkeypatch, hints=[(0.0, b"\xff\xfe")])

    assert await _discover() == []
    assert discovery.poll_times == [0.0]


async def test_no_hint_keys_polls_once_without_redis(monkeypatch):
    discovery = _Discovery(monkeypatch, redis_error="connect")

    assert await chat_worker._next_run_ids(4, registration_id="registration-1", hint_keys=[]) == []
    assert discovery.poll_times == [0.0] and discovery.brpop_calls == []


async def test_full_slots_neither_poll_nor_wait_on_redis(monkeypatch):
    """No free slot: the unchanged 500 ms pause, no SQL scan and no Redis command."""
    discovery = _Discovery(monkeypatch, rows=[(0.0, "run-1")], hints=[(0.0, b"run-1")])
    slept: list[float] = []

    async def record_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr(chat_worker.asyncio, "sleep", record_sleep)

    assert await _discover(limit=0) == []
    assert slept == [0.5]
    assert discovery.events == [] and discovery.brpop_calls == []


async def test_worker_dispatches_queued_run_with_lost_hint_before_any_redis_wait(monkeypatch):
    """Claim loop: a queued row reaches ``execute_queued_run`` although no hint ever arrives."""
    _patch_serve_dependencies(monkeypatch, _FakeCheckpointer(), worker_workload_classes=["online_media"])
    discovery = _Discovery(monkeypatch, rows=[(0.0, "run-1")])
    executed: list[tuple[str, str | None]] = []
    polls = 0
    poll_rows = discovery.queued_run_ids

    async def poll_once_then_stop(*, registration_id: str, limit: int = 4) -> list[str]:
        nonlocal polls
        polls += 1
        if polls > 1:
            raise asyncio.CancelledError
        return await poll_rows(registration_id=registration_id, limit=limit)

    async def execute_run(run_id: str, *, owner: str, registration_id: str | None = None) -> bool:
        executed.append((run_id, registration_id))
        return True

    async def close_db():
        return None

    monkeypatch.setattr(chat_worker, "queued_run_ids", poll_once_then_stop)
    monkeypatch.setattr(chat_worker, "execute_queued_run", execute_run)
    monkeypatch.setattr("lumen.db.close_db", close_db)

    with pytest.raises(asyncio.CancelledError):
        await chat_worker.serve()

    assert executed == [("run-1", "registration-1")]
    assert discovery.brpop_calls == [] and discovery.now == 0.0
    assert discovery.poll_limits == [4]


async def test_idle_worker_loop_never_polls_twice_without_a_bounded_wait(monkeypatch):
    """Claim loop with no work: polls are at most 200 ms apart and never back to back."""
    _patch_serve_dependencies(monkeypatch, _FakeCheckpointer(), worker_workload_classes=["online_media"])
    discovery = _Discovery(monkeypatch)
    real_sleep = asyncio.sleep
    idle_sleeps = 0

    async def idle_sleep(delay):
        nonlocal idle_sleeps
        assert delay == 0.2
        idle_sleeps += 1
        if idle_sleeps > 2:
            raise asyncio.CancelledError
        discovery.now += delay
        discovery.events.append(("sleep", discovery.now))
        await real_sleep(0)

    async def close_db():
        return None

    monkeypatch.setattr(chat_worker.asyncio, "sleep", idle_sleep)
    monkeypatch.setattr("lumen.db.close_db", close_db)

    with pytest.raises(asyncio.CancelledError):
        await chat_worker.serve()

    kinds = [kind for kind, _at in discovery.events]
    one_pass = ["poll", *["wait", "poll"] * 5, "sleep"]
    assert kinds == one_pass * 2 + one_pass[:-1]
    assert all(kinds[index] != kinds[index + 1] for index in range(len(kinds) - 1))
    gaps = [later - earlier for earlier, later in zip(discovery.poll_times, discovery.poll_times[1:], strict=False)]
    assert gaps and max(gaps) <= 0.2 + 1e-9
    assert discovery.brpop_calls == [(["afterglow:chat:runs:online_media:fixed"], 0.2)] * 15


async def test_run_still_queued_after_it_was_offered_is_offered_again_only_when_the_pass_ends(monkeypatch):
    """A refused or in-flight claim leaves the row queued: wait out the pass, as the one-second BRPOP did."""
    discovery = _Discovery(monkeypatch, rows=[(0.0, "run-1")])

    assert await _discover(offered={"run-1"}) == ["run-1"]

    assert discovery.now == pytest.approx(1.0)
    assert [kind for kind, _at in discovery.events] == ["poll", *["wait", "poll"] * 5]
    assert discovery.brpop_calls == [(_HINT_KEYS, 0.2)] * 5


@pytest.mark.parametrize(("committed_at", "found_at"), [(0.0, 0.0), (0.3, 0.4)])
async def test_new_run_beside_an_already_offered_one_is_not_delayed(monkeypatch, committed_at, found_at):
    """Only a row the previous pass already handed out waits; a new one is returned with it at once."""
    discovery = _Discovery(monkeypatch, rows=[(0.0, "run-1"), (committed_at, "run-2")])

    assert await _discover(offered={"run-1"}) == ["run-1", "run-2"]

    assert discovery.now == pytest.approx(found_at)


async def test_hint_for_an_already_offered_run_still_returns_at_once(monkeypatch):
    """A hint is consumed and handed to the claim exactly as before, whatever was offered."""
    discovery = _Discovery(monkeypatch, rows=[(0.0, "run-1")], hints=[(0.05, b"run-1")])

    assert await _discover(offered={"run-1"}) == ["run-1"]

    assert discovery.now == 0.05
    assert discovery.brpop_calls == [(_HINT_KEYS, 0.2)]


@pytest.mark.parametrize("redis_error", ["connect", "command"])
async def test_already_offered_run_is_left_to_the_idle_sleep_when_redis_fails(monkeypatch, redis_error):
    """No Redis wait is possible, so the row is not handed out again before the caller has slept."""
    discovery = _Discovery(monkeypatch, rows=[(0.0, "run-1")], redis_error=redis_error)

    assert await _discover(offered={"run-1"}) == []

    assert discovery.poll_times == [0.0]


async def test_already_offered_run_without_hint_keys_is_left_to_the_idle_sleep(monkeypatch):
    discovery = _Discovery(monkeypatch, rows=[(0.0, "run-1")])

    offered = {"run-1"}
    assert await chat_worker._next_run_ids(4, registration_id="registration-1", hint_keys=[], offered=offered) == []
    assert discovery.poll_times == [0.0] and discovery.brpop_calls == []


@pytest.mark.parametrize("capacity", [1, 4])
async def test_worker_retries_a_refused_claim_once_per_pass_not_back_to_back(monkeypatch, capacity):
    """Claim loop: a row that stays queued because its claim is refused must not become a SQL spin."""
    _patch_serve_dependencies(
        monkeypatch, _FakeCheckpointer(), worker_workload_classes=["online_media"], worker_concurrency=capacity
    )
    discovery = _Discovery(monkeypatch, rows=[(0.0, "run-1")])
    poll_rows = discovery.queued_run_ids
    refused_at: list[float] = []

    async def poll(*, registration_id: str, limit: int = 4) -> list[str]:
        await asyncio.sleep(0)  # a real DB round trip lets the dispatched claim run
        if len(refused_at) == 3:
            raise asyncio.CancelledError
        return await poll_rows(registration_id=registration_id, limit=limit)

    async def refuse_claim(run_id: str, *, owner: str, registration_id: str | None = None) -> bool:
        refused_at.append(discovery.now)
        return False

    async def close_db():
        return None

    monkeypatch.setattr(chat_worker, "queued_run_ids", poll)
    monkeypatch.setattr(chat_worker, "execute_queued_run", refuse_claim)
    monkeypatch.setattr("lumen.db.close_db", close_db)

    with pytest.raises(asyncio.CancelledError):
        await chat_worker.serve()

    assert refused_at == pytest.approx([0.0, 1.0, 2.0])
    assert discovery.brpop_calls == [(["afterglow:chat:runs:online_media:fixed"], 0.2)] * 10
