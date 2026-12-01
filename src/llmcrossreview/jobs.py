"""Detached review jobs: one attempt, one worker process, one status file.

The worker runs in its own session, so it outlives the shell that started it. It holds two
``flock`` locks that its parent took and handed down: the item's lock and the attempt's own
``worker.lock``. A status that says the job is still running while that lock is free means the
worker died: the job is ``lost``, which is never a pass. A review counts only once it is in the
ledger.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from .errors import LLMCrossreviewError
from .gitx import Git
from .records import (
    FileLock,
    ItemRecords,
    dump_json,
    is_locked,
    items_with_records,
    load_json,
    now,
    write_new,
    write_replace,
)

STARTING, RUNNING, LOST = "starting", "running", "lost"
ACTIVE = (STARTING, RUNNING)
STATUS_FILE = "status.json"
LOCK_FILE = "worker.lock"
JOB_FILE = "job.json"
WORKER_LOG = "worker.log"
POLL_S = 0.2


@dataclass(frozen=True)
class JobStatus:
    item: str
    attempt: str
    state: str  # starting, running, lost, or one of accept.OUTCOMES
    directory: Path
    verdict: str | None = None
    reasons: tuple[str, ...] = ()
    returncode: int | None = None
    response: str | None = None  # the worktree copy of an accepted reply
    updated_at: str | None = None

    @property
    def finished(self) -> bool:
        return self.state not in ACTIVE


def write_status(directory: Path, state: str, **values: Any) -> None:
    write_replace(
        directory / STATUS_FILE, dump_json({"state": state, "updated_at": now(), **values})
    )


def read_status(item: str, directory: Path) -> JobStatus:
    path = directory / STATUS_FILE
    data = load_json(path) if path.exists() else {"state": STARTING}
    state = data.get("state", LOST)
    if state in ACTIVE and not is_locked(directory / LOCK_FILE):
        # Read again: the worker may have finished between the two looks.
        data = load_json(path) if path.exists() else data
        state = data.get("state", LOST)
        if state in ACTIVE:
            state = LOST
    return JobStatus(
        item=item,
        attempt=directory.name,
        state=state,
        directory=directory,
        verdict=data.get("verdict"),
        reasons=tuple(data.get("reasons") or ()),
        returncode=data.get("returncode"),
        response=data.get("response"),
        updated_at=data.get("updated_at"),
    )


def list_jobs(git: Git, item: str | None = None) -> list[JobStatus]:
    names = [item] if item else items_with_records(git)
    return [
        read_status(name, directory)
        for name in names
        for directory in ItemRecords(git, name).attempts()
    ]


def find(git: Git, attempt: str) -> JobStatus:
    for status in list_jobs(git):
        if status.attempt == attempt:
            return status
    raise LLMCrossreviewError(f"there is no job {attempt!r}.")


def wait(git: Git, attempt: str, *, timeout_s: float | None = None) -> JobStatus:
    status = find(git, attempt)
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    while not status.finished:
        if deadline is not None and time.monotonic() >= deadline:
            break
        time.sleep(POLL_S)
        status = read_status(status.item, status.directory)
    return status


def spawn(directory: Path, job: Mapping[str, Any], item_lock: FileLock) -> subprocess.Popen[bytes]:
    """Start the detached worker for a prepared attempt, handing it both locks."""
    lock = FileLock.try_acquire(directory / LOCK_FILE)
    if lock is None:
        raise LLMCrossreviewError(f"job {directory.name} is already running.")
    with lock:
        write_new(directory / JOB_FILE, dump_json(dict(job)))
        write_status(directory, STARTING)
        with (directory / WORKER_LOG).open("xb") as log:
            # -P keeps the working directory off sys.path, so nothing in a repository can be
            # imported into the worker; the working directory is the attempt's own anyway.
            return subprocess.Popen(
                [sys.executable, "-P", "-m", "llmcrossreview.worker", str(directory),
                 str(lock.fd), str(item_lock.fd)],
                cwd=directory,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                pass_fds=(lock.fd, item_lock.fd),
                start_new_session=True,
            )  # fmt: skip
