"""The detached worker for one paid review: run the reviewer, judge the reply, record it.

Started only by ``jobs.spawn``, after approval. It never retries. Everything the reviewer
produced stays in the attempt directory whatever happens; an accepted review is additionally
appended to the item's ledger, which is the single point at which it counts.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import traceback
from typing import Any

from . import __version__, accept, jobs
from .errors import LLMCrossreviewError
from .gitx import Git
from .procs import kill_group
from .records import ItemRecords, dump_json, load_json, now, write_new
from .reviewers import claude, codex

REVIEWS_DIR = "reviews"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stale_reasons(git: Git, job: dict[str, Any]) -> tuple[str, ...]:
    """What was reviewed must be what is there now: HEAD, the tree, the request, the pins."""
    reasons = []
    try:
        if git.resolve_commit("HEAD", label="HEAD") != job["head"]:
            reasons.append("HEAD changed during the review")
        if git.dirty_paths():
            reasons.append("the working tree changed during the review")
    except LLMCrossreviewError as exc:
        reasons.append(f"the repository could not be checked after the review ({exc})")
    for key, label in (("request", "request"), ("manifest", "manifest")):
        try:
            current = _sha256(Path(job[f"{key}_path"]).read_bytes())
        except OSError:
            current = None
        if current != job[f"{key}_sha256"]:
            reasons.append(f"the {label} file changed during the review")
    return tuple(reasons)


def _publish_copy(git: Git, job: dict[str, Any], attempt: str, reply: bytes) -> str | None:
    """A copy in the worktree for the builder to read. Never overwrites anything."""
    directory = git.root / job["artifacts_dir"] / REVIEWS_DIR
    for name in (f"{job['stem']}.response.md", f"{job['stem']}.{attempt}.response.md"):
        try:
            write_new(directory / name, reply)
        except FileExistsError:
            continue
        except OSError:
            return None  # the records keep the reply; the copy is a convenience
        return str((directory / name).relative_to(git.root))
    return None


def run(directory: Path) -> str:
    job = load_json(directory / jobs.JOB_FILE)
    git = Git(Path(job["root"]))
    attempt = directory.name
    jobs.write_status(directory, jobs.RUNNING)

    request = (directory / "request.md").read_bytes()
    candidate = directory / "candidate.md"
    delivered: str | None = None
    timed_out = False
    returncode: int | None = None
    process: subprocess.Popen[bytes] | None = None

    def terminated(signum: int, _frame: object) -> None:
        if process is not None:
            kill_group(process)
        jobs.write_status(directory, accept.FAILED, reasons=[f"the worker got signal {signum}"])
        raise SystemExit(1)

    signal.signal(signal.SIGTERM, terminated)
    signal.signal(signal.SIGINT, terminated)

    if _sha256(request) != job["request_sha256"]:
        raise LLMCrossreviewError("the attempt's copy of the request does not match its pin.")
    reviewer = job.get("reviewer", codex.NAME)
    snapshot: claude.Snapshot | None = None
    if reviewer == claude.NAME:
        # The reviewed commit itself, from the object store: not the working tree.
        snapshot = claude.new_snapshot(
            git, job["head"], job["artifacts_dir"], "llmcrossreview-snapshot-"
        )
        write_new(
            directory / "snapshot.json",
            dump_json(
                {"commit": job["head"], "files": snapshot.files, "skipped": list(snapshot.skipped)}
            ),  # fmt: skip
        )
    try:
        with (
            (directory / "events.jsonl").open("xb") as events,
            (directory / "stderr.log").open("xb") as errors,
        ):
            process = subprocess.Popen(
                job["argv"],
                cwd=snapshot.root if snapshot else git.root,
                env=claude.reviewer_env(os.environ) if snapshot else None,
                stdin=subprocess.PIPE,
                stdout=events,
                stderr=errors,
                start_new_session=True,
            )
            try:
                # The exit status comes from the process itself, never through a pipe.
                process.communicate(input=request, timeout=job["timeout_s"])
                delivered = _sha256(request)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_group(process)
            returncode = process.wait()
    finally:
        if snapshot is not None:
            shutil.rmtree(snapshot.root, ignore_errors=True)

    stderr = (directory / "stderr.log").read_bytes().decode("utf-8", "replace")
    event_bytes = (directory / "events.jsonl").read_bytes()
    if snapshot is not None:
        transcript = claude.parse_events(
            event_bytes, stderr, snapshot=str(snapshot.root), model=job["model"]
        )
        inspection = claude.inspection_problem(transcript)
        # The CLI reports its reply in the events; keep it where Codex writes its own.
        write_new(candidate, (transcript.final_reply or "").encode("utf-8"))
    else:
        transcript = codex.parse_events(event_bytes, stderr)
        inspection = codex.inspection_problem(transcript, head=job["head"])
    try:
        reply_bytes = candidate.read_bytes()
    except FileNotFoundError:
        reply_bytes = b""
    reply = reply_bytes.decode("utf-8", "replace")
    result = accept.evaluate(
        transcript,
        reply=reply,
        returncode=returncode,
        timed_out=timed_out,
        stale=stale_reasons(git, job),
        head=job["head"],
        nonce=job["nonce"],
        request_bytes=len(request),
        request_sha256=job["request_sha256"],
        delivered_sha256=delivered,
        inspection=inspection,
        reviewer=reviewer,
    )
    receipt = {
        **job["receipt"],
        "attempt": attempt,
        "outcome": result.outcome,
        "verdict": result.verdict,
        "reasons": list(result.reasons),
        "returncode": returncode,
        "timed_out": timed_out,
        "delivered_sha256": delivered,
        "reply_sha256": _sha256(reply_bytes),
        "input_tokens": transcript.input_tokens,
        "commands_run": len(transcript.commands),
        "finished_at": now(),
        "meaning": "Acceptance shows that a review ran, not that it was good.",
    }
    write_new(directory / "receipt.json", dump_json(receipt))

    response = None
    if result.outcome == accept.ACCEPTED:
        assert result.verdict is not None
        write_new(directory / "response.md", reply_bytes)
        ItemRecords(git, job["item"]).append_accepted(
            **job["ledger"],
            verdict=result.verdict,
            attempt=attempt,
            response_sha256=_sha256(reply_bytes),
            tool_version=__version__,
            accepted_at=now(),
        )
        response = _publish_copy(git, job, attempt, reply_bytes)
    jobs.write_status(
        directory,
        result.outcome,
        verdict=result.verdict,
        reasons=list(result.reasons),
        returncode=returncode,
        response=response,
    )
    return result.outcome


def main(argv: list[str]) -> int:
    directory = Path(argv[0])
    # The inherited lock descriptors stay open, and so held, until this process exits. They
    # must not pass to the reviewer: a reviewer that outlived us would keep them held.
    for descriptor in argv[1:]:
        os.set_inheritable(int(descriptor), False)
    try:
        run(directory)
    except Exception as exc:  # the status must say something; "lost" is for a dead worker
        traceback.print_exc()
        jobs.write_status(directory, accept.FAILED, reasons=[f"the worker failed: {exc}"])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
