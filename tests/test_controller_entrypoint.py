"""The container runs ``python -m lumen.controller``; the module must actually start the controller."""

import os
import subprocess
import sys


def test_module_entrypoint_runs_the_controller_and_refuses_a_disabled_runtime():
    env = {key: value for key, value in os.environ.items() if not key.startswith(("RUNTIME_CONFIG", "LUMEN_"))}
    env["RUNTIME_CONFIG"] = '{"enabled": false}'
    result = subprocess.run(
        [sys.executable, "-m", "lumen.controller"], env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    # Before the fix the module imported cleanly and exited 0 without doing anything, so a container
    # started from the controller image idled in a restart loop with no output.
    assert result.returncode != 0
    assert "runtime controller is disabled" in result.stderr + result.stdout
