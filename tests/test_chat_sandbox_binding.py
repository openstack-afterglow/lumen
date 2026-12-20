"""Managed sandbox failures remain safe, typed tool outcomes."""

import json
from datetime import UTC, datetime, timedelta
from itertools import islice, repeat
from types import SimpleNamespace

import pytest

from lumen.services import sandbox_binding
from lumen.services.infrastructure.transport import InternalTransportError
from lumen.services.tools import ToolContext


@pytest.mark.asyncio
async def test_run_code_returns_safe_failure_when_worker_has_no_client_identity(monkeypatch):
    target = sandbox_binding.SandboxTarget(
        resource_id="resource", generation=1, address="10.0.0.12", port=8013,
        certificate_fingerprint="a" * 64, deadline_at=datetime.now(UTC) + timedelta(minutes=2),
    )

    async def assigned(_run_id):
        return target

    def unavailable(_config, *args, **kwargs):
        raise InternalTransportError("private certificate path must not reach the model")

    monkeypatch.setattr(sandbox_binding, "assigned_sandbox", assigned)
    monkeypatch.setattr(sandbox_binding, "get_settings", lambda: SimpleNamespace(runtime_config=object()))
    monkeypatch.setattr(sandbox_binding, "InternalTransport", unavailable)
    context = ToolContext(project_id="project", user_id="owner", run_id="run", tool_call_id="call")
    result = await sandbox_binding.run_code_binding(context, lease_owner="worker#1", fence=1).execute(
        {"language": "python", "source": "print(1)", "timeout_seconds": 1}, context,
    )
    assert result.status == "failed"
    assert result.error_code == "resource_unavailable"
    assert "private certificate path" not in result.model_content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "exit_code", "expected"),
    [("succeeded", 0, "completed"), ("cancelled", -9, "failed"), ("output_limit_exceeded", -9, "failed")],
)
async def test_sandbox_wire_terminal_state_completes_poll_and_tool_result(monkeypatch, state, exit_code, expected):
    target = sandbox_binding.SandboxTarget(
        resource_id="resource", generation=1, address="10.0.0.12", port=8013,
        certificate_fingerprint="a" * 64, deadline_at=datetime.now(UTC) + timedelta(minutes=2),
    )

    async def assigned(_run_id):
        return target

    async def sandbox_request(_transport, _target, **request):
        if request["path"] == "/v1/workspace":
            return b'{"workspace_revision":7}'
        if request["method"] == "POST":
            return b'{"id":"execution"}'
        return (
            f'{{"id":"execution","state":"{state}","exit_code":{exit_code},'
            '"stdout":"visible result","stderr":"","duration_seconds":0.2,"artifacts":[]}'
        ).encode()

    monkeypatch.setattr(sandbox_binding, "assigned_sandbox", assigned)
    monkeypatch.setattr(sandbox_binding, "_authorized_request", sandbox_request)
    monkeypatch.setattr(sandbox_binding, "InternalTransport", lambda _config, *args, **kwargs: object())
    monkeypatch.setattr(sandbox_binding, "get_settings", lambda: SimpleNamespace(runtime_config=object()))
    context = ToolContext(project_id="project", user_id="owner", run_id="run", tool_call_id="call")
    result = await sandbox_binding.run_code_binding(context, lease_owner="worker#1", fence=1).execute(
        {"language": "python", "source": "print(1)", "timeout_seconds": 1}, context,
    )
    assert result.status == expected
    assert result.error_code is None if expected == "completed" else result.error_code == f"sandbox_{state}"
    assert "visible result" in result.model_content


@pytest.mark.asyncio
async def test_authorized_sandbox_request_uses_only_singleton_pin_set(monkeypatch):
    target = sandbox_binding.SandboxTarget(
        resource_id="resource", generation=1, address="10.0.0.12", port=8013,
        certificate_fingerprint="a" * 64, deadline_at=datetime.now(UTC) + timedelta(minutes=2),
    )
    grant = SimpleNamespace(address=target.address, port=target.port,
                            certificate_fingerprint="b" * 64, capability="signed-capability")
    async def capability(*args, **kwargs):
        return grant
    requests = []
    class Transport:
        async def request(self, **kwargs):
            requests.append(kwargs)
            return b"verified-result"
    monkeypatch.setattr(sandbox_binding.capability_client, "request_capability", capability)
    monkeypatch.setattr(sandbox_binding, "get_settings", lambda: SimpleNamespace(runtime_config=object()))
    result = await sandbox_binding._authorized_request(
        Transport(), target, run_id="run", lease_owner="worker#1", method="GET", path="/v1/executions/execution",
        deadline=datetime.now(UTC) + timedelta(seconds=10),
    )
    assert result == b"verified-result"
    assert requests[0]["certificate_fingerprints"] == frozenset({grant.certificate_fingerprint})
    assert "certificate_fingerprint" not in requests[0]


_MCP_TERMINAL_STATES = ["succeeded", "failed", "cancelled", "timeout", "oom", "indeterminate"]


def _stub_mcp_daemon(monkeypatch, poll_outcomes, *, submitted="reserved"):
    """Stub the sandbox daemon and the clock; return the authorized requests and the recorded sleeps."""
    requests, sleeps, outcomes = [], [], list(poll_outcomes)
    target = sandbox_binding.SandboxTarget(
        resource_id="resource",
        generation=1,
        address="10.0.0.12",
        port=8013,
        certificate_fingerprint="a" * 64,
        deadline_at=datetime.now(UTC) + timedelta(minutes=2),
        backend="kubernetes",
    )

    async def ensure(_run_id, **_kwargs):
        return target

    async def sandbox_request(_transport, _target, **request):
        requests.append(request)
        if request["path"] == "/v1/workspace":
            return b'{"workspace_revision":7}'
        if request["method"] == "POST":
            return json.dumps({"id": "execution", "state": submitted}).encode()
        assert outcomes, "polled again after a terminal state"
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return json.dumps({"id": "execution", "state": outcome}).encode()

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(sandbox_binding, "ensure_sandbox_for_run", ensure)
    monkeypatch.setattr(sandbox_binding, "_authorized_request", sandbox_request)
    monkeypatch.setattr(sandbox_binding, "InternalTransport", lambda _config, *args, **kwargs: object())
    monkeypatch.setattr(sandbox_binding, "get_settings", lambda: SimpleNamespace(runtime_config=object()))
    monkeypatch.setattr(sandbox_binding.asyncio, "sleep", sleep)
    return requests, sleeps


async def _execute_mcp():
    return await sandbox_binding.execute_mcp_in_sandbox(
        run_id="run",
        lease_owner="worker#1",
        call_id="call",
        fence=1,
        profile="local",
        tool="sandbox_echo",
        arguments={},
        timeout_seconds=5,
        pool_name="pool",
    )


def _seen_at(duration, delays):
    """Return (polls issued, elapsed) at the first poll at or after ``duration``, ignoring request latency."""
    elapsed = 0.0
    for polls, delay in enumerate(delays, start=1):
        elapsed += delay
        if elapsed >= duration:
            return polls, elapsed
    raise AssertionError("delays ended before the execution did")


def test_status_poll_delays_check_quickly_then_settle_at_the_steady_interval():
    interval = sandbox_binding._POLL_INTERVAL_SECONDS
    delays = list(islice(sandbox_binding._status_poll_delays(), 12))
    assert interval == 0.5
    assert 0 < delays[0] <= 0.05
    assert delays == sorted(delays)
    assert max(delays) == interval
    assert delays[:3] == pytest.approx([0.05, 0.15, 0.3])
    assert sum(delays[:3]) == pytest.approx(interval)
    assert delays[3:] == [interval] * 9


def test_status_poll_ramp_never_sees_an_execution_later_and_costs_at_most_two_extra_polls():
    interval = sandbox_binding._POLL_INTERVAL_SECONDS
    extra = set()
    for step in range(0, 6001):  # 0 s .. 300 s, the longest tool timeout
        duration = step * 0.05
        fixed_polls, fixed_seen = _seen_at(duration, repeat(interval))
        ramped_polls, ramped_seen = _seen_at(duration, sandbox_binding._status_poll_delays())
        assert ramped_seen <= fixed_seen + 1e-9
        extra.add(ramped_polls - fixed_polls)
    assert extra == {0, 1, 2}
    assert _seen_at(0.0, sandbox_binding._status_poll_delays()) == (1, pytest.approx(0.05))


@pytest.mark.asyncio
async def test_mcp_execution_checks_a_reserved_submit_without_waiting_a_full_interval(monkeypatch):
    requests, sleeps = _stub_mcp_daemon(monkeypatch, ["succeeded"])
    status = await _execute_mcp()
    assert status["state"] == "succeeded"
    assert sleeps == [sandbox_binding._POLL_RAMP_SECONDS[0]]
    assert sleeps[0] <= 0.05 < sandbox_binding._POLL_INTERVAL_SECONDS
    assert [(request["method"], request["path"]) for request in requests] == [
        ("GET", "/v1/workspace"),
        ("POST", "/v1/mcp/executions"),
        ("GET", "/v1/executions/execution"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", _MCP_TERMINAL_STATES)
async def test_mcp_execution_backs_off_and_stops_polling_at_a_terminal_state(monkeypatch, terminal):
    requests, sleeps = _stub_mcp_daemon(monkeypatch, ["reserved", "running", "running", "running", "running", terminal])
    status = await _execute_mcp()
    assert status["state"] == terminal
    assert sleeps == pytest.approx([0.05, 0.15, 0.3, 0.5, 0.5, 0.5])
    assert sleeps == sorted(sleeps)
    assert max(sleeps) == sandbox_binding._POLL_INTERVAL_SECONDS
    assert len([request for request in requests if request["method"] == "POST"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", _MCP_TERMINAL_STATES)
async def test_mcp_execution_does_not_poll_or_sleep_when_the_submit_is_already_terminal(monkeypatch, terminal):
    requests, sleeps = _stub_mcp_daemon(monkeypatch, [], submitted=terminal)
    status = await _execute_mcp()
    assert status["state"] == terminal
    assert sleeps == []
    assert [request["method"] for request in requests] == ["GET", "POST"]


@pytest.mark.asyncio
async def test_mcp_status_polls_are_each_authorized_with_the_unchanged_deadline(monkeypatch):
    requests, _sleeps = _stub_mcp_daemon(monkeypatch, ["running", "running", "succeeded"])
    before = datetime.now(UTC)
    await _execute_mcp()
    submit = next(request for request in requests if request["method"] == "POST")
    polls = [request for request in requests if request["path"] == "/v1/executions/execution"]
    assert len(polls) == 3
    assert before + timedelta(seconds=35) <= submit["deadline"] <= datetime.now(UTC) + timedelta(seconds=35)
    for poll in polls:
        assert poll["method"] == "GET"
        assert (poll["run_id"], poll["lease_owner"]) == ("run", "worker#1")
        assert poll["deadline"] == submit["deadline"] + timedelta(seconds=10)
        assert "body" not in poll and "call_id" not in poll and "workspace_revision" not in poll


@pytest.mark.asyncio
async def test_mcp_poll_transport_failure_ends_the_execution_without_further_polls(monkeypatch):
    requests, sleeps = _stub_mcp_daemon(monkeypatch, ["running", InternalTransportError("deadline exceeded")])
    with pytest.raises(sandbox_binding.SandboxDispatchError) as raised:
        await _execute_mcp()
    assert raised.value.code == "resource_unavailable"
    assert len(sleeps) == 2
    assert len([request for request in requests if request["method"] == "POST"]) == 1
