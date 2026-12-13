"""Review records, kept under the git common directory.

Everything a review run produces lives in ``<git-common-dir>/llmcrossreview/items/<item>/``:

- ``lock``, held while a review of the item is being sent or is running;
- ``attempts/<id>/``, one per paid call, kept whatever its outcome;
- ``accepted/NNNN.json``, the ledger of accepted reviews. Appending an entry is the single
  point at which a review counts;
- ``cycle/NNNN.json``, the history of role and contract locks.

Records survive removing a worktree and are local to the clone. A reviewer's sandbox denies
this directory, and a Codex *builder* sandbox can't write ``.git``, so only ``run``, started
from the operator's terminal, can add to it. Files are created exclusively; none is ever
rewritten, except a job's ``status.json``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import secrets
import tempfile
from typing import Any

from .config import SAFE_ITEM_ID
from .errors import LLMCrossreviewError
from .gitx import Git

RECORDS_DIR = "llmcrossreview"
APPROVE = "APPROVE"
CHANGES_REQUESTED = "CHANGES REQUESTED"
INSUFFICIENT = "INSUFFICIENT EVIDENCE"
VERDICTS = (APPROVE, CHANGES_REQUESTED, INSUFFICIENT)


def now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def records_root(git: Git) -> Path:
    return git.common_dir() / RECORDS_DIR


# -- files --------------------------------------------------------------------------------


def dump_json(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        raise LLMCrossreviewError(f"{path} does not exist.") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LLMCrossreviewError(f"{path} is unreadable ({exc}).") from None
    if not isinstance(data, dict):
        raise LLMCrossreviewError(f"{path} is not a JSON object.")
    return data


def _write_temp(directory: Path, data: bytes) -> str:
    handle, temp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    with os.fdopen(handle, "wb") as out:
        out.write(data)
    return temp


def write_new(path: Path, data: bytes) -> None:
    """Create ``path`` with all of ``data``, or not at all. Raises FileExistsError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = _write_temp(path.parent, data)
    try:
        os.link(temp, path)  # fails if the name exists; never leaves a partial file
    finally:
        os.unlink(temp)


def write_replace(path: Path, data: bytes) -> None:
    """Atomically replace ``path``. Only for job status files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = _write_temp(path.parent, data)
    try:
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


# -- locks --------------------------------------------------------------------------------


class FileLock:
    """An exclusive ``flock``. It belongs to the open file description, so a child that
    inherits the descriptor keeps it held after the parent closes its own copy."""

    def __init__(self, fd: int) -> None:
        self.fd = fd

    @classmethod
    def try_acquire(cls, path: Path) -> FileLock | None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        return cls(fd)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> FileLock:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def is_locked(path: Path) -> bool:
    """Whether a lock is held, looking only: a Codex builder's sandbox can read the records but
    not write them, and a shared ``flock`` on a read-only descriptor needs no write access."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


# -- the ledger ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Accepted:
    """One accepted review. ``seq`` orders the ledger."""

    seq: int
    item: str
    cycle: int
    round: int
    verdict: str
    head: str
    diff_base: str
    previous_reviewed: str | None
    builder: str
    reviewer: str
    same_model: bool
    contract_id: str
    contract_digest: str
    verification_state: str
    draft: bool
    labels: tuple[str, ...]
    attempt: str
    request_sha256: str
    manifest_sha256: str
    response_sha256: str
    tool_version: str
    accepted_at: str


def _accepted_from(data: Mapping[str, Any], path: Path) -> Accepted:
    names = {f.name for f in fields(Accepted)}
    if set(data) != names or data.get("verdict") not in VERDICTS:
        raise LLMCrossreviewError(f"ledger entry {path} is malformed.")
    values = dict(data)
    values["labels"] = tuple(values["labels"])
    return Accepted(**values)


def _numbered(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    found = sorted(p for p in directory.iterdir() if p.suffix == ".json" and p.stem.isdigit())
    if [int(p.stem) for p in found] != list(range(1, len(found) + 1)):
        raise LLMCrossreviewError(f"{directory} has a gap or a stray entry; refusing to guess.")
    return found


class ItemRecords:
    def __init__(self, git: Git, item: str) -> None:
        # The item id becomes a directory name, and may come from a manifest.
        if not SAFE_ITEM_ID.fullmatch(item):
            raise LLMCrossreviewError(f"{item!r} is not an item id.")
        self.item = item
        self.root = records_root(git)
        self.dir = self.root / "items" / item

    @property
    def lock_path(self) -> Path:
        return self.dir / "lock"

    def lock(self) -> FileLock:
        lock = FileLock.try_acquire(self.lock_path)
        if lock is None:
            raise LLMCrossreviewError(
                f"another review of {self.item} is being sent or is running (see "
                "`llmcrossreview jobs list`)."
            )
        return lock

    def ledger(self) -> list[Accepted]:
        entries = []
        for path in _numbered(self.dir / "accepted"):
            entry = _accepted_from(load_json(path), path)
            if entry.seq != int(path.stem) or entry.item != self.item:
                raise LLMCrossreviewError(f"ledger entry {path} does not match its name.")
            entries.append(entry)
        return entries

    def append_accepted(self, **values: Any) -> Accepted:
        """Add to the ledger. The caller holds the item lock."""
        seq = len(self.ledger()) + 1
        entry = Accepted(seq=seq, item=self.item, **values)
        write_new(self.dir / "accepted" / f"{seq:04d}.json", dump_json(asdict(entry)))
        return entry

    def cycle_events(self) -> list[dict[str, Any]]:
        return [load_json(path) for path in _numbered(self.dir / "cycle")]

    def append_cycle_event(self, event: Mapping[str, Any]) -> None:
        number = len(self.cycle_events()) + 1
        write_new(self.dir / "cycle" / f"{number:04d}.json", dump_json(dict(event)))

    # -- attempts ---------------------------------------------------------------------

    def new_attempt(self) -> Path:
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
        path = self.dir / "attempts" / f"{stamp}-{secrets.token_hex(4)}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.mkdir()  # exclusive
        return path

    def attempt_dir(self, attempt: str) -> Path:
        return self.dir / "attempts" / attempt

    def attempts(self) -> list[Path]:
        directory = self.dir / "attempts"
        return sorted(p for p in directory.iterdir() if p.is_dir()) if directory.is_dir() else []


def items_with_records(git: Git) -> list[str]:
    directory = records_root(git) / "items"
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.iterdir() if SAFE_ITEM_ID.fullmatch(p.name))
