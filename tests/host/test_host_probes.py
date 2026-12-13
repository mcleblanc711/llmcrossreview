"""Run every host probe as a test, and prove the confinement probes are able to fail.

These need the real `claude` and `codex` CLIs and, for Codex, a working sandbox. They call
no real model. A **skip is not a pass**: before a release they must all run and pass on a
machine that has both CLIs.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys

import pytest

PROBES = Path(__file__).resolve().parents[2] / "probes"


def run_probe(name: str, *args: str) -> subprocess.CompletedProcess[str]:
    cli = name.split("_", 1)[0]
    if shutil.which(cli) is None:
        pytest.skip(f"{cli} is not installed; this host fact is unverified")
    return subprocess.run(
        [sys.executable, "-B", str(PROBES / f"{name}.py"), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=600,
    )


@pytest.mark.parametrize(
    "name",
    [
        "codex_sandbox",  # the real profile builder and preflight, in a real sandbox
        "codex_exec",  # the real `review run` command line, against a fake model
        "codex_instructions",
        "codex_builder_limits",
        "codex_builder_loop",  # a Codex builder drives the loop: sandbox, allow rule, guard
        "claude_confinement",
        "claude_exec",  # the Claude reviewer's own preflight and command line
        "claude_hook_ask",
    ],
)
def test_host_fact_still_holds(name: str) -> None:
    result = run_probe(name)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS" in result.stdout


@pytest.mark.parametrize(
    ("name", "expected_failure"),
    [
        ("codex_sandbox", "FAIL  refused: ignored file beside tracked (main worktree)"),
        ("codex_exec", "FAIL  subagents are unavailable"),
        ("claude_confinement", "FAIL  outside read, absolute: attempted and refused"),
        ("claude_exec", "FAIL  the adapter's preflight passes"),
        ("codex_builder_loop", "FAIL  there, a paid `review run` with no grant refuses instead"),
    ],
)
def test_probe_detects_a_weakened_reviewer(name: str, expected_failure: str) -> None:
    result = run_probe(name, "--sabotage")
    assert result.returncode == 1, result.stdout + result.stderr
    assert expected_failure in result.stdout
