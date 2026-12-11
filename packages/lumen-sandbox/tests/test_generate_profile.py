"""Profile generation uses the sandbox's real stdio handshake without network calls."""

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest


@pytest.fixture
def generator():
    path = Path(__file__).resolve().parents[1] / "tools/generate_profile.py"
    spec = importlib.util.spec_from_file_location("generate_sandbox_profile", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.generate_profile


@pytest.fixture
def server(tmp_path):
    script = tmp_path / "server.py"
    script.write_text('''
import json
import os
import sys

for index, line in enumerate(sys.stdin):
    request = json.loads(line)
    if index == 0:
        assert request["method"] == "initialize"
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}
    elif index == 1:
        assert request["method"] == "notifications/initialized" and "id" not in request
        continue
    elif index == 2:
        assert request["method"] == "tools/list"
        schema = {"type": "object", "properties": {"x": {"type": ["string", "null"]}}, "required": ["x"]}
        tools = [
            {"name": "unknown", "inputSchema": schema, "annotations": {"readOnlyHint": True}},
            {"name": "reviewed", "description": os.environ["REVIEWED_ENV"], "inputSchema": schema},
        ]
        result = {"tools": tools}
        if sys.argv[1] == "page":
            result["nextCursor"] = "page2"
        if sys.argv[1] == "duplicate":
            tools.append(tools[0])
        print(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}), flush=True)
    else:
        raise AssertionError("generator must not call tools")
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
''', encoding="utf-8")
    return sys.executable, str(script)


def test_schema_retained_and_effects_never_taken_from_server_hints(generator, server, tmp_path):
    asyncio.run(_schema_retained_and_effects_never_taken_from_server_hints(generator, server, tmp_path))


async def _schema_retained_and_effects_never_taken_from_server_hints(generator, server, tmp_path):
    command = (*server, "normal")
    env = {"REVIEWED_ENV": "reviewed launch environment"}
    profile = await generator("fixture", command, env, {"reviewed": "read"}, tmp_path)
    schema = {"type": "object", "properties": {"x": {"type": ["string", "null"]}}, "required": ["x"]}
    assert profile["tools"] == [
        {"name": "reviewed", "description": "reviewed launch environment", "input_schema": schema, "effect": "read"},
        {"name": "unknown", "description": "", "input_schema": schema, "effect": "external_mutation"},
    ]
    subset = await generator("fixture", command, env, {}, tmp_path, include=frozenset({"unknown"}))
    assert subset["tools"] == profile["tools"][1:]


@pytest.mark.parametrize(("mode", "effects", "include", "error"), [
    ("normal", {"stale_name": "read"}, frozenset(), "override names a tool not selected"),
    ("normal", {}, frozenset({"stale_name"}), "selection names an unadvertised tool"),
    ("page", {}, frozenset(), "paginated tools/list"),
    ("duplicate", {}, frozenset(), "duplicate tool descriptor"),
])
def test_generator_fails_closed_on_ambiguous_capture(generator, server, tmp_path, mode, effects, include, error):
    with pytest.raises(ValueError, match=error):
        asyncio.run(generator("fixture", (*server, mode), {"REVIEWED_ENV": "value"}, effects, tmp_path, include=include))
