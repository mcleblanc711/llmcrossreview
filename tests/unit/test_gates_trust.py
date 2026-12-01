"""Gates, receipts and trust."""

from __future__ import annotations

import os
from pathlib import Path
import pty
import sys
import time

import pytest

from llmcrossreview import gates, trust
from llmcrossreview.config import parse_config
from llmcrossreview.errors import LLMCrossreviewError

from .conftest import Repo, config_text, section


def gate(name: str, run: str, **extra: str) -> str:
    lines = [f'[[gates]]\nname = "{name}"\nrun = {run}']
    lines += [f"{key} = {value}" for key, value in extra.items()]
    return "\n".join(lines) + "\n"


def run_gates(repo: Repo, *, stop_first: bool = True) -> gates.GateRun:
    return gates.run(repo.g, repo.policy(), head=repo.head(), stop_first=stop_first)


# -- running ------------------------------------------------------------------------------


def test_gates_run_stops_at_the_first_failure(repo: Repo) -> None:
    repo.set_base_config(
        config_text(
            gates=gate("one", '["true"]') + gate("two", '["sh", "-c", "exit 4"]')
            + gate("three", '["true"]')
        )
    )  # fmt: skip
    result = run_gates(repo, stop_first=True)
    assert [(r.name, r.status) for r in result.results] == [("one", "PASS"), ("two", "FAIL")]
    assert result.results[1].returncode == 4
    assert not result.complete and not result.passed
    run_dir = repo.root / ".llmcrossreview/gates" / result.run_id
    assert not list(run_dir.glob("*three*"))


def test_all_mode_runs_every_gate(repo: Repo) -> None:
    repo.set_base_config(config_text(gates=gate("fails", '["false"]') + gate("passes", '["true"]')))
    result = run_gates(repo, stop_first=False)
    assert [r.status for r in result.results] == ["FAIL", "PASS"]
    assert result.complete and not result.passed


def test_the_exit_code_comes_from_the_process_and_the_log_is_whole(repo: Repo) -> None:
    script = "i=0; while [ $i -lt 5000 ]; do echo line $i; i=$((i+1)); done; exit 7"
    repo.set_base_config(config_text(gates=gate("noisy", f'["sh", "-c", "{script}"]')))
    result = run_gates(repo)
    (only,) = result.results
    assert (only.status, only.returncode) == ("FAIL", 7)
    log = (repo.root / only.log).read_text()  # type: ignore[operator]
    assert log.startswith("line 0\n") and log.endswith("line 4999\n")


def test_a_missing_binary_is_a_clean_failure(repo: Repo) -> None:
    repo.set_base_config(config_text(gates=gate("ghost", '["no-such-binary-for-llmcrossreview"]')))
    (only,) = run_gates(repo).results
    assert only.status == "FAIL"
    assert only.reason == "command not found: no-such-binary-for-llmcrossreview"


def test_a_timeout_kills_the_whole_process_group(repo: Repo, tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    script = f"sleep 60 & echo $! > {pid_file}; wait"
    repo.set_base_config(
        config_text(gates=gate("slow", f'["sh", "-c", "{script}"]', timeout_s="1"))
    )
    started = time.monotonic()
    (only,) = run_gates(repo).results
    assert only.status == "TIMEOUT"
    assert time.monotonic() - started < 30
    child = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the gate's child process survived the timeout")


def test_gate_env_is_set_by_the_policy_and_the_rest_is_kept(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EXAMPLE_PROFILE", "fast")
    monkeypatch.setenv("EXAMPLE_KEPT", "kept")
    script = 'test "$EXAMPLE_PROFILE" = thorough && test "$EXAMPLE_KEPT" = kept'
    repo.set_base_config(
        config_text(
            gates=gate("env", f"['sh', '-c', '{script}']", env='{ EXAMPLE_PROFILE = "thorough" }')
        )
    )
    repo.trust()
    result = repo.prepare()
    assert result.gate_run is not None and result.gate_run.passed
    status = section(result.request_path.read_text(), "## Toolchain gate status")
    assert "`EXAMPLE_PROFILE=thorough` set by the policy, not the shell" in status


def test_a_skipped_gate_is_never_a_pass_and_base_skips_are_flagged(repo: Repo) -> None:
    gates_text = gate("frontend", '["true"]', when='{ path_exists = "frontend/package.json" }')
    repo.git("switch", "-q", "main")
    repo.write("frontend/package.json", "{}\n")
    repo.write(".llmcrossreview.toml", config_text(gates=gates_text))
    repo.commit("frontend")
    repo.git("switch", "-q", "feat/abc-101")
    repo.git("rebase", "-q", "main")
    repo.git("rm", "-q", "frontend/package.json")
    repo.commit("drop frontend")
    repo.trust()
    result = repo.prepare()
    (only,) = result.gate_run.results  # type: ignore[union-attr]
    assert only.status == "SKIPPED" and only.base_would_run is True
    status = section(result.request_path.read_text(), "## Toolchain gate status")
    assert "**SKIPPED** (condition false at HEAD: path_exists frontend/package.json)" in status
    assert "not a pass" in status
    assert "The policy ref would run this gate; HEAD skips it." in status
    assert "**pass**" not in status


def test_gate_cwd_is_used(repo: Repo) -> None:
    repo.set_base_config(config_text(gates=gate("sub", '["test", "-f", "app.txt"]', cwd='"src"')))
    (only,) = run_gates(repo).results
    assert only.status == "PASS"


def test_no_gates_must_be_declared(repo: Repo) -> None:
    with pytest.raises(LLMCrossreviewError, match="gates_none = true"):
        parse_config(config_text(gates=""))
    repo.set_base_config(config_text(gates="", extra_top="gates_none = true"))
    result = repo.prepare()
    assert result.manifest["verification"]["state"] == "gates-none"  # type: ignore[index]
    assert "**No gates are configured**" in result.request_path.read_text()


# -- receipts -----------------------------------------------------------------------------


def test_a_fresh_receipt_is_reused(repo: Repo) -> None:
    repo.trust()
    receipt = run_gates(repo)
    result = repo.prepare(gate_run=receipt.run_id)
    assert result.gate_run is not None and result.gate_run.run_id == receipt.run_id
    assert f"reused receipt `{receipt.run_id}`" in result.request_path.read_text()


def test_a_receipt_for_another_head_is_refused(repo: Repo) -> None:
    receipt = run_gates(repo)
    repo.write("src/more.txt", "x\n")
    repo.commit("more")
    with pytest.raises(LLMCrossreviewError, match="not HEAD"):
        repo.prepare(gate_run=receipt.run_id)


def test_a_receipt_from_a_dirty_tree_is_refused(repo: Repo) -> None:
    repo.write("stray.txt", "x\n")
    receipt = run_gates(repo)
    (repo.root / "stray.txt").unlink()
    with pytest.raises(LLMCrossreviewError, match="not clean before and after"):
        repo.prepare(gate_run=receipt.run_id)


def test_a_receipt_from_another_policy_is_refused(repo: Repo) -> None:
    receipt = run_gates(repo)
    repo.set_base_config(config_text(gates=gate("other", '["true"]')))
    receipt_dir = repo.root / ".llmcrossreview/gates" / receipt.run_id
    assert receipt_dir.is_dir()
    with pytest.raises(LLMCrossreviewError) as excinfo:
        repo.prepare(gate_run=receipt.run_id)
    # the rebase also moved HEAD; both are reasons, and the policy one must be among them
    assert "the policy changed since it ran" in str(excinfo.value)


def test_a_receipt_from_another_tool_version_is_refused(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = run_gates(repo)
    monkeypatch.setattr(gates, "__version__", "0.1.99")
    with pytest.raises(LLMCrossreviewError, match="made by llmcrossreview 0.1.0"):
        repo.prepare(gate_run=receipt.run_id)


def test_a_failed_receipt_is_refused(repo: Repo) -> None:
    repo.set_base_config(config_text(gates=gate("fails", '["false"]')))
    receipt = run_gates(repo)
    with pytest.raises(LLMCrossreviewError, match="not every gate passed"):
        repo.prepare(gate_run=receipt.run_id)


def test_a_receipt_id_cannot_name_a_path(repo: Repo) -> None:
    with pytest.raises(LLMCrossreviewError, match="not a gate run id"):
        repo.prepare(gate_run="../../etc")


def test_the_artifact_dir_must_be_ignored(repo: Repo) -> None:
    repo.write(".gitignore", "")
    repo.commit("unignore")
    with pytest.raises(LLMCrossreviewError, match="is not ignored by git"):
        run_gates(repo)


# -- trust --------------------------------------------------------------------------------


def test_untrusted_gates_do_not_run(repo: Repo) -> None:
    with pytest.raises(LLMCrossreviewError, match="never been approved"):
        trust.require_trusted(repo.g, repo.policy())
    result = repo.cli("gates", "run")
    assert result.returncode == 2 and "never been approved" in result.stderr


def test_any_change_to_a_gate_revokes_trust(repo: Repo) -> None:
    repo.trust()
    trust.require_trusted(repo.g, repo.policy())
    repo.set_base_config(config_text(gates=GATE_WITH_ENV))
    with pytest.raises(LLMCrossreviewError, match="changed since it was approved"):
        trust.require_trusted(repo.g, repo.policy())


GATE_WITH_ENV = (
    '[[gates]]\nname = "check"\nrun = ["sh", "-c", "test -f src/app.txt"]\nenv = { EXTRA = "1" }\n'
)


def test_trust_is_per_repository(repo: Repo, tmp_path: Path) -> None:
    from .conftest import make_repo

    repo.trust()
    other = make_repo(tmp_path / "other")
    with pytest.raises(LLMCrossreviewError, match="never been approved"):
        trust.require_trusted(other.g, other.policy())


def test_a_declined_confirmation_changes_nothing(repo: Repo) -> None:
    with pytest.raises(LLMCrossreviewError, match="Not approved"):
        trust.approve(repo.g, repo.policy(), lambda _text: False)
    assert not trust.state(repo.g, repo.policy()).trusted


def test_revoke(repo: Repo) -> None:
    repo.trust()
    assert trust.revoke(repo.g)
    assert not trust.state(repo.g, repo.policy()).trusted
    assert not trust.revoke(repo.g)


def test_describe_shows_everything_executable_and_the_limit(repo: Repo) -> None:
    repo.set_base_config(config_text(gates=GATE_WITH_ENV))
    text = trust.describe(repo.policy())
    assert '["sh", "-c", "test -f src/app.txt"]' in text
    assert '{"EXTRA": "1"}' in text
    assert "not what they execute" in text


def _approve_under_a_pty(repo: Repo, answer: bytes) -> tuple[int, str]:
    pid, fd = pty.fork()
    if pid == 0:  # child: the pty is its controlling terminal
        os.chdir(repo.root)
        os.execv(sys.executable, [sys.executable, "-m", "llmcrossreview.cli", "trust", "approve"])
    output, sent = b"", False
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
        if not sent and b"to approve this config" in output:
            os.write(fd, answer)
            sent = True
    _, status = os.waitpid(pid, 0)
    os.close(fd)
    return os.waitstatus_to_exitcode(status), output.decode(errors="replace")


def test_trust_approve_works_at_a_terminal(repo: Repo) -> None:
    """The control: with a controlling terminal, typing the word approves."""
    code, output = _approve_under_a_pty(repo, b"trust\n")
    assert code == 0, output
    assert trust.state(repo.g, repo.policy()).trusted


def test_trust_approve_at_a_terminal_needs_the_exact_word(repo: Repo) -> None:
    code, output = _approve_under_a_pty(repo, b"yes\n")
    assert code == 2, output
    assert not trust.state(repo.g, repo.policy()).trusted


def test_trust_approve_without_a_terminal_is_refused(repo: Repo) -> None:
    """stdin says "trust", but stdin is not the terminal, and there is no terminal."""
    stdin_file = repo.root.parent / "answer.txt"
    stdin_file.write_text("trust\n")
    with stdin_file.open() as handle:
        result = repo.cli("trust", "approve", stdin=handle.fileno())
    assert result.returncode == 2
    assert "needs a controlling terminal" in result.stderr
    assert not trust.state(repo.g, repo.policy()).trusted
