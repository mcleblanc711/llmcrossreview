"""Detached jobs (a dead worker is lost, never passed) and approval at a real terminal."""

from __future__ import annotations

import json
import os
from pathlib import Path
import pty
import signal
import sys
import time

import pytest

from llmcrossreview import accept, approval, jobs, mergecheck, records, run
from llmcrossreview.errors import LLMCrossreviewError

from .conftest import FakeCodex, Repo


def start(repo: Repo, request: Path) -> run.Sent:
    return run.send(repo.g, run.RunOptions(request=request), confirm=lambda _t, _w: True)


def wait_for(condition, timeout: float = 30) -> None:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting"
        time.sleep(0.05)


def running(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state != "Z"


def reviewer_pid(fake: FakeCodex) -> int:
    wait_for(lambda: fake.calls("exec"))
    return int(fake.calls("exec")[0]["pid"])  # type: ignore[arg-type]


# -- jobs ---------------------------------------------------------------------------------


def test_a_running_job_holds_the_item_lock(repo: Repo, fake_codex: FakeCodex) -> None:
    request = repo.prepared().request_path
    fake_codex.set(sleep=3)
    sent = start(repo, request)
    assert jobs.find(repo.g, sent.attempt).state in jobs.ACTIVE
    with pytest.raises(LLMCrossreviewError, match="another review of ABC-101"):
        start(repo, request)
    done = jobs.wait(repo.g, sent.attempt, timeout_s=30)
    sent.worker.wait(timeout=30)
    assert done.state == accept.ACCEPTED, done.reasons
    assert len(fake_codex.calls("exec")) == 1
    repo.records().lock().close()  # free again


def test_the_worker_runs_in_its_own_session(repo: Repo, fake_codex: FakeCodex) -> None:
    fake_codex.set(sleep=2)
    sent = start(repo, repo.prepared().request_path)
    assert os.getsid(sent.worker.pid) == sent.worker.pid != os.getsid(0)
    sent.worker.wait(timeout=30)


def test_a_killed_worker_is_lost_never_passed(repo: Repo, fake_codex: FakeCodex) -> None:
    fake_codex.set(sleep=60)
    sent = start(repo, repo.prepared().request_path)
    reviewer = reviewer_pid(fake_codex)
    try:
        os.kill(sent.worker.pid, signal.SIGKILL)
        sent.worker.wait(timeout=30)
        status = jobs.find(repo.g, sent.attempt)
        assert status.state == jobs.LOST
        assert json.loads((status.directory / "status.json").read_text())["state"] == "running"
        assert repo.records().ledger() == []
        assert not mergecheck.check(repo.g, "ABC-101").passed
        assert repo.cli("jobs", "wait", sent.attempt).returncode == 1
        repo.records().lock().close()  # a dead worker holds nothing, nor does its child
    finally:
        if running(reviewer):
            os.killpg(reviewer, signal.SIGKILL)


def test_a_terminated_worker_stops_the_reviewer(repo: Repo, fake_codex: FakeCodex) -> None:
    fake_codex.set(sleep=60)
    sent = start(repo, repo.prepared().request_path)
    reviewer = reviewer_pid(fake_codex)
    os.kill(sent.worker.pid, signal.SIGTERM)
    sent.worker.wait(timeout=30)
    status = jobs.find(repo.g, sent.attempt)
    assert status.state == accept.FAILED and "signal" in status.reasons[0]
    wait_for(lambda: not running(reviewer))
    assert repo.records().ledger() == []


def test_a_worker_that_crashes_reports_failure(repo: Repo, fake_codex: FakeCodex) -> None:
    fake_codex.set(sleep=2)
    sent = start(repo, repo.prepared().request_path)
    wait_for(lambda: fake_codex.calls("exec"))
    (sent.directory / "receipt.json").write_text("already here\n")  # exclusive create fails
    sent.worker.wait(timeout=30)
    status = jobs.find(repo.g, sent.attempt)
    assert status.state == accept.FAILED and "the worker failed" in status.reasons[0]
    assert repo.records().ledger() == []


def test_the_worker_never_imports_from_the_reviewed_repository(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    """Repository content is untrusted: a planted module must not run outside the sandbox."""
    marker = repo.root.parent / "planted-module-ran"
    planted = f"open({str(marker)!r}, 'w').write('x')\n"
    for name in ("json.py", "hashlib.py", "llmcrossreview/__init__.py"):
        repo.write(name, planted)
    repo.commit("planted modules")
    assert repo.send(repo.prepared().request_path).state == accept.ACCEPTED
    assert not marker.exists()


def test_detach_returns_and_jobs_wait_reports(repo: Repo, fake_codex: FakeCodex) -> None:
    request = repo.prepared().request_path
    fake_codex.set(sleep=2, verdict="CHANGES REQUESTED")
    with pytest.raises(LLMCrossreviewError) as excinfo:
        run.send(repo.g, run.RunOptions(request=request), confirm=no_terminal)
    action = str(excinfo.value).split("llmcrossreview approve ")[1].split()[0]
    approval.approve(action, lambda _t, _w: True)

    sent = repo.cli("review", "run", str(request), "--detach")
    assert sent.returncode == 0, sent.stderr
    job = sent.stdout.split("sent as job ")[1].split()[0]
    waited = repo.cli("jobs", "wait", job)
    assert waited.returncode == 0, waited.stdout + waited.stderr
    assert "accepted — CHANGES REQUESTED" in waited.stdout
    listed = repo.cli("jobs", "list")
    assert job in listed.stdout
    status = repo.cli("review", "status", "ABC-101")
    assert "next is cycle 1 round 2" in status.stdout


def no_terminal(_text: str, _word: str) -> bool:
    raise approval.NoTerminal("no terminal")


# -- approval -----------------------------------------------------------------------------


def under_a_pty(repo: Repo, args: list[str], answer: bytes) -> tuple[int, str]:
    """Run the CLI with a new pseudo-terminal as its controlling terminal, and type."""
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(repo.root)
        os.execv(sys.executable, [sys.executable, "-m", "llmcrossreview.cli", *args])
    output, sent = b"", False
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
        if not sent and b"to approve:" in output:
            os.write(fd, answer)
            sent = True
    _, status = os.waitpid(pid, 0)
    os.close(fd)
    return os.waitstatus_to_exitcode(status), output.decode(errors="replace")


def test_review_run_at_a_terminal_sends_after_the_exact_word(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    """The control for every refusal: at a terminal, typing the word does send."""
    request = str(repo.prepared().request_path)
    code, output = under_a_pty(repo, ["review", "run", request], b"yes\n")
    assert code == 2 and "Not approved" in output, output
    assert fake_codex.calls("exec") == []
    code, output = under_a_pty(repo, ["review", "run", request], b"send\n")
    assert code == 0, output
    assert "Send one PAID review" in output and "accepted — APPROVE" in output
    assert len(fake_codex.calls("exec")) == 1


def test_piped_stdin_cannot_approve_a_paid_run(repo: Repo, fake_codex: FakeCodex) -> None:
    request = str(repo.prepared().request_path)
    answer = repo.root.parent / "answer.txt"
    answer.write_text("send\n")
    with answer.open() as handle:
        result = repo.cli("review", "run", request, stdin=handle.fileno())
    assert result.returncode == 2
    assert "no controlling terminal" in result.stderr
    assert "llmcrossreview approve " in result.stderr
    assert fake_codex.calls("exec") == []


def test_approve_at_a_terminal_grants_one_pending_action(repo: Repo, fake_codex: FakeCodex) -> None:
    request = str(repo.prepared().request_path)
    refused = repo.cli("review", "run", request)
    action = refused.stderr.split("llmcrossreview approve ")[1].split()[0]

    piped = repo.cli("approve", action)
    assert piped.returncode == 2 and "controlling terminal" in piped.stderr
    code, output = under_a_pty(repo, ["approve", action], b"no\n")
    assert code == 2, output
    assert repo.cli("review", "run", request).returncode == 2

    code, output = under_a_pty(repo, ["approve", action], b"send\n")
    assert code == 0, output
    assert repo.head() in output  # what is approved is shown
    sent = repo.cli("review", "run", request)
    assert sent.returncode == 0, sent.stdout + sent.stderr
    assert "approved (llmcrossreview approve)" in sent.stdout
    assert len(fake_codex.calls("exec")) == 1


@pytest.mark.parametrize("variable", approval.AGENT_SESSION_VARIABLES)
def test_inside_an_agent_session_a_terminal_is_never_asked(
    repo: Repo, fake_codex: FakeCodex, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    """Codex gives a command a terminal on request, and its model can type into it."""
    request = str(repo.prepared().request_path)
    refused = repo.cli("review", "run", request)
    action = refused.stderr.split("llmcrossreview approve ")[1].split()[0]
    monkeypatch.setenv(variable, "1")
    for args in (
        ["review", "run", request],
        ["approve", action],
        ["grant", "create", "--any-item", "--hours", "1", "--sends", "1"],
        ["trust", "approve"],
    ):
        code, output = under_a_pty(repo, args, b"send\n")
        assert code == 2, (args, output)
        assert f"agent session ({variable} is set)" in output, (args, output)
        assert "to approve:" not in output, (args, output)
    assert "llmcrossreview approve " in under_a_pty(repo, ["review", "run", request], b"")[1]
    assert fake_codex.calls("exec") == []
    monkeypatch.delenv(variable)
    sent = under_a_pty(repo, ["review", "run", request], b"send\n")
    assert sent[0] == 0 and len(fake_codex.calls("exec")) == 1, sent[1]


ACTION = approval.Action("review-run", {"head": "a" * 40, "model": "m"})


def test_a_grant_is_consumed_once() -> None:
    approval.record_pending(ACTION)
    assert not approval.consume(ACTION)
    approval.approve(ACTION.id, lambda _t, _w: True)
    approval.approve(ACTION.id, lambda _t, _w: True)  # granting twice is still one use
    assert approval.consume(ACTION)
    assert not approval.consume(ACTION)


def test_the_id_binds_every_input() -> None:
    other = approval.Action("review-run", {**ACTION.inputs, "model": "n"})
    kind = approval.Action("review-reassign", dict(ACTION.inputs))
    assert len({ACTION.id, other.id, kind.id}) == 3
    approval.record_pending(ACTION)
    approval.approve(ACTION.id, lambda _t, _w: True)
    assert not approval.consume(other)


def test_a_pending_record_that_was_edited_is_refused() -> None:
    approval.record_pending(ACTION)
    path = approval.state_dir() / "pending" / f"{ACTION.id}.json"
    path.write_text(path.read_text().replace('"m"', '"an expensive model"'))
    with pytest.raises(LLMCrossreviewError, match="does not match its own contents"):
        approval.approve(ACTION.id, lambda _t, _w: True)


@pytest.mark.parametrize("action_id", ["../x", "0" * 19, "g" * 20])
def test_an_action_id_cannot_be_a_path(action_id: str) -> None:
    with pytest.raises(LLMCrossreviewError, match="not an action id"):
        approval.approve(action_id, lambda _t, _w: True)


def test_a_value_cannot_forge_a_line_of_the_approval_text() -> None:
    action = approval.Action("review-run", {"item": "x\n  model  cheap-model", "model": "dear"})
    lines = action.describe().splitlines()
    assert sum(line.strip().startswith("model") for line in lines) == 1


def test_a_lock_is_read_without_write_access(tmp_path: Path) -> None:
    """A Codex builder waits on a job from inside a sandbox that can't write the records."""
    path = tmp_path / "worker.lock"
    assert not records.is_locked(path)
    held = records.FileLock.try_acquire(path)
    assert held is not None
    path.chmod(0o400)
    tmp_path.chmod(0o500)
    try:
        assert records.is_locked(path)
        held.close()
        assert not records.is_locked(path)
    finally:
        tmp_path.chmod(0o700)
