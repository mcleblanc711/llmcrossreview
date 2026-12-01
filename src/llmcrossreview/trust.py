"""Trust for a repository's executable config.

Gates are arbitrary commands, so they run only after the operator has seen them and approved
them in their own terminal. Approval is stored per real git common directory, bound to
``policy.executable_digest``; any change to a gate's argv, env, cwd, condition or timeout, or
to ``project.base``, produces a different digest, which is not trusted.

**Limit:** trust covers the command strings, not what they execute. Approving
``["make", "test"]`` approves whatever the Makefile says when it runs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import tomllib

from .errors import LLMCrossreviewError
from .gitx import Git
from .policy import Policy, executable_digest

STORE_NAME = "trust.toml"


@dataclass(frozen=True)
class TrustEntry:
    common_dir: str
    digest: str
    approved_at: str


@dataclass(frozen=True)
class TrustState:
    common_dir: str
    digest: str
    trusted: bool
    entry: TrustEntry | None
    store: Path


def store_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "llmcrossreview" / STORE_NAME


def _load(path: Path) -> list[TrustEntry]:
    if not path.exists():
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise LLMCrossreviewError(f"trust store {path} is unreadable ({exc}).") from None
    entries = []
    for raw in data.get("repo", []):
        try:
            entries.append(TrustEntry(raw["common_dir"], raw["digest"], raw["approved_at"]))
        except (KeyError, TypeError):
            raise LLMCrossreviewError(f"trust store {path} has a malformed entry.") from None
    return entries


def _toml_string(value: str) -> str:
    # JSON string escapes are a subset of TOML basic-string escapes.
    return json.dumps(value, ensure_ascii=True)


def _save(path: Path, entries: list[TrustEntry]) -> None:
    lines = ["# llmcrossreview trust store. Written by `llmcrossreview trust approve`.", ""]
    for entry in sorted(entries, key=lambda e: e.common_dir):
        lines += [
            "[[repo]]",
            f"common_dir = {_toml_string(entry.common_dir)}",
            f"digest = {_toml_string(entry.digest)}",
            f"approved_at = {_toml_string(entry.approved_at)}",
            "",
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".trust-", suffix=".toml")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write("\n".join(lines))
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def state(git: Git, policy: Policy) -> TrustState:
    common = str(git.common_dir())
    digest = executable_digest(policy.config)
    path = store_path()
    entry = next((e for e in _load(path) if e.common_dir == common), None)
    trusted = entry is not None and entry.digest == digest
    return TrustState(common, digest, trusted, entry, path)


def require_trusted(git: Git, policy: Policy) -> None:
    current = state(git, policy)
    if not current.trusted:
        reason = (
            "has never been approved"
            if current.entry is None
            else "changed since it was approved, which revokes trust"
        )
        raise LLMCrossreviewError(
            f"The executable config (gates) for this repository {reason}. Review it with "
            "`llmcrossreview trust show`, then approve it in your own terminal with "
            "`llmcrossreview trust approve`."
        )


def describe(policy: Policy) -> str:
    """What the operator is approving, in full."""
    config = policy.config
    lines = [
        f"Policy: {policy.source} ({policy.ref_name}"
        + (f" @ {policy.ref_commit[:12]})" if policy.ref_commit else ")"),
        f"project.base: {config.base}",
    ]
    if policy.label:
        lines.append(policy.label)
    if config.gates_none:
        lines.append("Gates: none (gates_none = true)")
    for gate in config.gates:
        lines.append(f"Gate {gate.name}:")
        lines.append(f"  run:     {json.dumps(list(gate.run))}")
        lines.append(f"  cwd:     {gate.cwd or '.'}")
        lines.append(f"  env:     {json.dumps(dict(gate.env))}")
        lines.append(f"  timeout: {gate.timeout_s}s")
        if gate.when is not None:
            lines.append(f"  when:    path_exists {gate.when.path_exists}")
    lines.append(f"Digest: {executable_digest(config)}")
    lines.append(
        "Trust covers these command strings, not what they execute: a script or build file "
        "they call can change without changing this digest."
    )
    return "\n".join(lines)


def approve(git: Git, policy: Policy, confirm: Callable[[str], bool]) -> TrustState:
    current = state(git, policy)
    if not confirm(describe(policy)):
        raise LLMCrossreviewError("Not approved; nothing was changed.")
    entries = [e for e in _load(current.store) if e.common_dir != current.common_dir]
    now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries.append(TrustEntry(current.common_dir, current.digest, now))
    _save(current.store, entries)
    return state(git, policy)


def revoke(git: Git) -> bool:
    common = str(git.common_dir())
    path = store_path()
    entries = _load(path)
    kept = [e for e in entries if e.common_dir != common]
    if len(kept) == len(entries):
        return False
    _save(path, kept)
    return True


def tty_confirm(text: str) -> bool:
    """Show ``text`` on the controlling terminal and require the operator to type ``trust``.

    Reading ``/dev/tty`` rather than stdin keeps an agent's piped input from answering. This
    stops accidents by cooperating agents; a process that allocates its own terminal can still
    answer, so it is not a security boundary.
    """
    # A terminal is not seekable, so a buffered "r+" file object cannot be opened on it; use
    # the raw descriptor for both directions.
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        raise LLMCrossreviewError(
            "trust approve needs a controlling terminal. Run it yourself in a terminal."
        ) from None
    try:
        prompt = text + "\n\nType 'trust' to approve this config for this repository: "
        os.write(fd, prompt.encode("utf-8"))
        answer = b""
        while not answer.endswith(b"\n") and len(answer) < 256:
            chunk = os.read(fd, 1)
            if not chunk:
                break
            answer += chunk
    finally:
        os.close(fd)
    return answer.decode("utf-8", "replace").strip() == "trust"
