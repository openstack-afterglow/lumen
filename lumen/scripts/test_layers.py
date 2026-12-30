"""Layered test environment CLI (contract, integration, system)."""

from __future__ import annotations

import argparse
import os
import secrets
import shlex
import socket
import subprocess
import sys

# Only this disposable, uniquely named test stack uses a forced teardown after
# collecting logs. Production workers and Nova guests must drain without a
# forced timeout; this command is not an operational shutdown recipe.
_TEARDOWN = ["down", "-v", "--remove-orphans", "--timeout", "1"]
# Data-free DDL plus real ledger receipts observed on the production MariaDB 10.11 server.
_PRODUCTION_SCHEMA = "tests/fixtures/production-0.6.20-schema.sql"
_PRODUCTION_DATABASE = "ALTER DATABASE lumen CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci;\nUSE lumen;\n"
_ROOT_PASSWORD = "local-root-only"  # Disposable stack only; see docker-compose.system.yml.
_EXTERNAL_INTEGRATION_TARGETS = ("LUMEN_TEST_COMPOSE_PROJECT", "LUMEN_TEST_DATABASE_URL", "LUMEN_TEST_REDIS_URL")


def _run_cmd(cmd: list[str], env: dict[str, str] | None = None) -> int:
    """Run subprocess command and return exit code."""
    res = subprocess.run(cmd, env=env)
    return res.returncode


def _free_loopback_port() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return str(listener.getsockname()[1])


def _compose_env(layer: str) -> dict[str, str]:
    env = os.environ.copy()
    # The manual agent-runtime profile is exercised with direct Compose commands,
    # never inherited from an operator shell by the no-cloud test-layer runner.
    env["COMPOSE_PROFILES"] = ""
    env["RUNTIME_CONFIG"] = '{"enabled":false}'
    env["COMPOSE_PROJECT_NAME"] = (
        os.environ.get("LUMEN_TEST_COMPOSE_PROJECT") or f"lumen-{layer}-{os.getpid()}-{secrets.token_hex(4)}"
    )
    env["MARIADB_PORT"] = os.environ.get("MARIADB_PORT") or _free_loopback_port()
    env["REDIS_PORT"] = os.environ.get("REDIS_PORT") or _free_loopback_port()
    return env


def run_contract(extra_args: list[str] | None = None) -> int:
    """Run contract layer: root service tests (not integration and not system), root ruff, SDK pytest, SDK ruff."""
    extra = extra_args or []

    # 1. Root non-integration/non-system pytest
    pytest_cmd = ["pytest", "-m", "not integration and not system", "tests"] + extra
    code = _run_cmd(pytest_cmd)
    if code != 0:
        return code

    # 2. Root ruff check
    code = _run_cmd(["ruff", "check", "lumen", "tests"])
    if code != 0:
        return code

    # 3. SDK pytest
    code = _run_cmd(["pytest", "sdk/tests"])
    if code != 0:
        return code

    # 4. SDK ruff check
    code = _run_cmd(["ruff", "check", "sdk"])
    return code


def _load_production_schema(compose_file: str, env: dict[str, str]) -> int:
    """Replace the fresh database with the production-shaped schema and receipts before migrating."""
    with open(_PRODUCTION_SCHEMA, encoding="utf-8") as fixture:
        sql = _PRODUCTION_DATABASE + fixture.read()
    command = ["docker", "compose", "-f", compose_file, "exec", "-T", "mariadb",
               "mariadb", "-uroot", f"-p{_ROOT_PASSWORD}"]
    return subprocess.run(command, input=sql, text=True, env=env).returncode


def run_integration(extra_args: list[str] | None = None, *, production_schema: bool = False) -> int:
    """Run integration layer: start MariaDB+Redis from docker-compose.system.yml, run migrations, run pytest -m integration, tear down.

    ``production_schema`` starts from the production 0.6.20 DDL (utf8mb3 database default, heterogeneous
    collations) on MariaDB 10.11 unless ``LUMEN_TEST_MARIADB_IMAGE`` selects another image.
    """
    extra = extra_args or []
    compose_file = "docker-compose.system.yml"

    if production_schema and any(os.environ.get(name) for name in _EXTERNAL_INTEGRATION_TARGETS):
        print("--production-schema requires an owned, disposable Compose stack; unset "
              + ", ".join(_EXTERNAL_INTEGRATION_TARGETS), file=sys.stderr)
        return 2

    env = _compose_env("integration")
    if production_schema:
        env.setdefault("LUMEN_TEST_MARIADB_IMAGE", "mariadb:10.11")
    mariadb_port = env["MARIADB_PORT"]
    redis_port = env["REDIS_PORT"]

    env["DATABASE_URL"] = (
        os.environ.get("LUMEN_TEST_DATABASE_URL") or f"mysql+aiomysql://lumen:lumen@127.0.0.1:{mariadb_port}/lumen"
    )
    if not os.environ.get("LUMEN_TEST_DATABASE_URL"):
        # Tests that rotate or rebuild a whole database create their own beside the shared one.
        env.setdefault(
            "LUMEN_TEST_ADMIN_DATABASE_URL", f"mysql+aiomysql://root:{_ROOT_PASSWORD}@127.0.0.1:{mariadb_port}/lumen"
        )
    env["REDIS_URL"] = os.environ.get("LUMEN_TEST_REDIS_URL") or f"redis://127.0.0.1:{redis_port}/0"
    env["LUMEN_ENCRYPTION_KEY"] = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

    try:
        # Start DB + Redis
        up_code = _run_cmd(
            [
                "docker",
                "compose",
                "-f",
                compose_file,
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                "120",
                "mariadb",
                "redis",
            ],
            env=env,
        )
        if up_code != 0:
            return up_code
        if production_schema:
            load_code = _load_production_schema(compose_file, env)
            if load_code != 0:
                return load_code

        # Ledger migrations only: the bootstrap schema repair would hide a migration that forgot an ORM index.
        mig_code = _run_cmd(["lumen-migrate", "--apply", "--no-schema-repair"], env=env)
        if mig_code != 0:
            return mig_code

        # Run integration tests
        pytest_cmd = ["pytest", "-m", "integration", "tests", *extra]
        return _run_cmd(pytest_cmd, env=env)
    finally:
        _run_cmd(["docker", "compose", "-f", compose_file, *_TEARDOWN], env=env)


def run_system(extra_args: list[str] | None = None) -> int:
    """Run the process stack, then execute its external-HTTP system tests."""
    compose = ["docker", "compose", "-f", "docker-compose.system.yml"]
    env = _compose_env("system")
    if extra_args:
        env["SYSTEM_PYTEST_ADDOPTS"] = shlex.join(extra_args)

    exit_code = 1
    try:
        # One build over every service lets bake build the lumen-test and
        # lumen-runtime chains in parallel after the shared lumen-builder, so
        # `up` needs no second --build pass.
        exit_code = _run_cmd([*compose, "build"], env=env)
        if exit_code != 0:
            return exit_code

        exit_code = _run_cmd(
            [
                *compose,
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                "600",
                "lumen-api",
                "lumen-worker",
                "lumen-batch-worker",
            ],
            env=env,
        )
        if exit_code != 0:
            return exit_code

        exit_code = _run_cmd([*compose, "run", "--rm", "--no-deps", "system-tests"], env=env)
        return exit_code
    finally:
        if exit_code != 0:
            _run_cmd([*compose, "logs"], env=env)
        _run_cmd([*compose, *_TEARDOWN], env=env)


def main() -> None:
    parser = argparse.ArgumentParser(description="Lumen layered test environment runner.")
    parser.add_argument(
        "--production-schema", action="store_true",
        help="integration only: migrate from the production-shaped 0.6.20 schema fixture (MariaDB 10.11)",
    )
    parser.add_argument("layer", choices=["contract", "integration", "system"], help="Test layer to execute")
    parser.add_argument("extra", nargs=argparse.REMAINDER, help="Additional arguments forwarded to pytest")

    args = parser.parse_args()
    if args.production_schema and args.layer != "integration":
        parser.error("--production-schema is only supported for the integration layer")

    try:
        if args.layer == "contract":
            code = run_contract(args.extra)
        elif args.layer == "integration":
            code = run_integration(args.extra, production_schema=args.production_schema)
        elif args.layer == "system":
            code = run_system(args.extra)
        else:
            code = 1
    except KeyboardInterrupt:
        sys.exit(130)

    sys.exit(code)


if __name__ == "__main__":
    main()
