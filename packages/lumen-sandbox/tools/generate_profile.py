"""Collect a candidate profile from a reviewed, image-installed stdio MCP command."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import signal
from contextlib import suppress
from pathlib import Path

from lumen_sandbox.kubernetes_server import McpProcess, ProfileDefinition

EFFECTS = {"read", "workspace_write", "process", "external_mutation"}


async def generate_profile(
    profile_id: str,
    command: tuple[str, ...],
    environment: dict[str, str],
    effects: dict[str, str],
    workspace: Path,
    include: frozenset[str] = frozenset(),
) -> dict:
    """Reuse the production handshake without making tool calls or granting tools."""
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", profile_id):
        raise ValueError("invalid profile ID")
    if not command or not Path(command[0]).is_absolute():
        raise ValueError("use an absolute image executable path")
    if any(not isinstance(effect, str) or effect not in EFFECTS for effect in effects.values()):
        raise ValueError("invalid reviewed effect")

    process = McpProcess(ProfileDefinition(id=profile_id, command=command, tools=(), environment=environment), workspace)
    try:
        listing = await process.start()
    finally:
        if process.proc is not None:
            with suppress(ProcessLookupError):
                os.killpg(process.proc.pid, signal.SIGKILL)
            await asyncio.wait_for(process.proc.wait(), timeout=2)

    if listing.get("nextCursor") is not None:
        raise ValueError("paginated tools/list is not supported by the sandbox runtime")
    tools = {}
    for entry in listing["tools"]:
        if not isinstance(entry, dict):
            raise ValueError("invalid tool descriptor")
        name = entry.get("name")
        description = entry.get("description", "")
        schema = entry.get("inputSchema")
        if (not isinstance(name, str) or not 0 < len(name) <= 128 or name in tools
                or not isinstance(description, str) or not isinstance(schema, dict)):
            raise ValueError("invalid or duplicate tool descriptor")
        tools[name] = {
            "name": name,
            "description": description,
            "input_schema": schema,
            "effect": effects.get(name, "external_mutation"),
        }
    if not tools:
        raise ValueError("server did not advertise any tools")
    selected = include or tools.keys()
    if selected - tools.keys():
        raise ValueError("tool selection names an unadvertised tool")
    if effects.keys() - selected:
        raise ValueError("effect override names a tool not selected")

    return {
        "id": profile_id,
        "command": list(command),
        "environment": environment,
        "tools": [tools[name] for name in sorted(selected)],
    }


def _read_object(path: Path | None) -> dict:
    if path is None:
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise ValueError("expected a JSON object of strings")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--id", required=True, help="manifest profile ID")
    parser.add_argument("--environment", type=Path, help="image-local JSON object of nonsecret environment values")
    parser.add_argument("--effects", type=Path, help="image-local JSON object of reviewed per-tool effect overrides")
    parser.add_argument("--include", action="append", default=[], help="limit the candidate to this tool; repeatable")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- followed by the installed command and arguments")
    args = parser.parse_args()
    command = args.command[1:] if args.command and args.command[0] == "--" else args.command
    profile = asyncio.run(generate_profile(
        args.id, tuple(command), _read_object(args.environment), _read_object(args.effects), Path("/work"),
        include=frozenset(args.include),
    ))
    print(json.dumps(profile, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
