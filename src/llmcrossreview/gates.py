"""Gates: run the project's declared commands, record what happened, keep the logs.

Each gate runs from an argument array (never a shell string), with its output written straight
to a log file and its exit status taken from the process itself, never through a pipe. A
skipped gate is reported as SKIPPED with its condition, never as a pass, and a gate the policy
ref would run but HEAD skips is flagged.

``run`` stops at the first failure (inner loop); ``prepare`` runs them all and refuses to write
a request if any fails. Every run writes a receipt that ``prepare --gate-run`` can reuse when it
still describes the same HEAD, policy, tool version and a tree that was clean throughout.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import datetime as dt
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import time

from . import __version__
from .config import Config, Gate
from .errors import LLMCrossreviewError
from .gitx import Git
from .policy import Policy, executable_digest

PASS, FAIL, SKIPPED, TIMEOUT = "PASS", "FAIL", "SKIPPED", "TIMEOUT"
RUN_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{8}")
KILL_GRACE_S = 5


@dataclass(frozen=True)
class GatePlan:
    gate: Gate
    runs_at_head: bool
    runs_at_base: bool | None  # None: no policy ref to compare against
    condition: str | None

    @property
    def skipped_but_base_runs(self) -> bool:
        return not self.runs_at_head and bool(self.runs_at_base)


@dataclass(frozen=True)
class GateResult:
    name: str
    argv: tuple[str, ...]
    status: str
    returncode: int | None
    duration_s: float
    log: str | None
    reason: str
    base_would_run: bool | None

    @property
    def ok(self) -> bool:
        return self.status in (PASS, SKIPPED)


@dataclass(frozen=True)
class GateRun:
    run_id: str
    mode: str
    tool_version: str
    head: str
    head_after: str
    policy_source: str
    policy_digest: str
    exec_digest: str
    clean_before: bool
    clean_after: bool
    complete: bool
    started_at: str
    finished_at: str
    results: tuple[GateResult, ...]

    @property
    def passed(self) -> bool:
        return self.complete and all(result.ok for result in self.results)

    @property
    def failures(self) -> tuple[GateResult, ...]:
        return tuple(result for result in self.results if not result.ok)


# -- artifacts directory ------------------------------------------------------------------


def artifacts_root(git: Git, config: Config) -> Path:
    """The artifact directory, which must be git-ignored so writing into it keeps the tree clean."""
    probe = f"{config.artifacts_dir}/.probe"
    if not git.is_ignored(probe):
        raise LLMCrossreviewError(
            f"{config.artifacts_dir}/ is not ignored by git. Add `{config.artifacts_dir}/` to "
            ".gitignore and commit it: artifacts written there must not dirty the tree."
        )
    root = git.root / config.artifacts_dir
    root.mkdir(parents=True, exist_ok=True)
    return root


# -- planning -----------------------------------------------------------------------------


def plan(git: Git, policy: Policy) -> list[GatePlan]:
    plans = []
    for gate in policy.config.gates:
        if gate.when is None:
            plans.append(GatePlan(gate, True, True if policy.ref_commit else None, None))
            continue
        path = gate.when.path_exists
        at_head = (git.root / path).exists()
        at_base = git.exists_at(policy.ref_commit, path) if policy.ref_commit else None
        plans.append(GatePlan(gate, at_head, at_base, f"path_exists {path}"))
    return plans


# -- running ------------------------------------------------------------------------------


def _now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_run_id() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)


def _run_one(git: Git, gate: Gate, log_path: Path, base_would_run: bool | None) -> GateResult:
    cwd = git.root / gate.cwd if gate.cwd else git.root
    relative_log = str(log_path.relative_to(git.root))
    argv = tuple(gate.run)
    if not cwd.is_dir():
        return GateResult(
            gate.name, argv, FAIL, None, 0.0, None, f"cwd {gate.cwd} does not exist", base_would_run
        )
    env = {**os.environ, **dict(gate.env)}
    started = time.monotonic()
    with log_path.open("xb") as log:
        try:
            process = subprocess.Popen(
                list(argv),
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except FileNotFoundError:
            return GateResult(
                gate.name, argv, FAIL, None, 0.0, relative_log,
                f"command not found: {argv[0]}", base_would_run,
            )  # fmt: skip
        except PermissionError:
            return GateResult(
                gate.name, argv, FAIL, None, 0.0, relative_log,
                f"command not executable: {argv[0]}", base_would_run,
            )  # fmt: skip
        try:
            returncode = process.wait(timeout=gate.timeout_s)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            return GateResult(
                gate.name, argv, TIMEOUT, None, time.monotonic() - started, relative_log,
                f"timed out after {gate.timeout_s}s", base_would_run,
            )  # fmt: skip
    duration = time.monotonic() - started
    status = PASS if returncode == 0 else FAIL
    reason = "" if returncode == 0 else f"exit {returncode}"
    return GateResult(
        gate.name, argv, status, returncode, duration, relative_log, reason, base_would_run
    )


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=KILL_GRACE_S)
            return
        except subprocess.TimeoutExpired:
            continue


def run(git: Git, policy: Policy, *, head: str, stop_first: bool) -> GateRun:
    """Run the policy's gates against the working tree and write a receipt.

    The caller checks trust first. Cleanliness before and after is recorded, not enforced here:
    ``gates run`` on a dirty tree is allowed, but its receipt cannot be reused by ``prepare``.
    """
    root = artifacts_root(git, policy.config)
    run_id = _new_run_id()
    run_dir = root / "gates" / run_id
    run_dir.mkdir(parents=True)
    clean_before = not git.dirty_paths()
    started_at = _now()
    results: list[GateResult] = []
    complete = True
    for index, item in enumerate(plan(git, policy), start=1):
        if not item.runs_at_head:
            results.append(
                GateResult(
                    item.gate.name,
                    tuple(item.gate.run),
                    SKIPPED,
                    None,
                    0.0,
                    None,
                    f"condition false at HEAD: {item.condition}",
                    item.runs_at_base,
                )  # fmt: skip
            )
            continue
        log_path = run_dir / f"{index:02d}-{item.gate.name}.log"
        result = _run_one(git, item.gate, log_path, item.runs_at_base)
        results.append(result)
        if stop_first and not result.ok:
            complete = len(results) == len(policy.config.gates)
            break
    head_after = git.resolve_commit("HEAD", label="HEAD")
    clean_after = not git.dirty_paths()
    gate_run = GateRun(
        run_id=run_id,
        mode="stop-first" if stop_first else "all",
        tool_version=__version__,
        head=head,
        head_after=head_after,
        policy_source=policy.source,
        policy_digest=policy.digest,
        exec_digest=executable_digest(policy.config),
        clean_before=clean_before,
        clean_after=clean_after,
        complete=complete,
        started_at=started_at,
        finished_at=_now(),
        results=tuple(results),
    )
    with (run_dir / "receipt.json").open("x", encoding="utf-8") as out:
        json.dump(asdict(gate_run), out, indent=2, sort_keys=True)
        out.write("\n")
    return gate_run


# -- receipts -----------------------------------------------------------------------------


def load_receipt(git: Git, config: Config, run_id: str) -> GateRun:
    if not RUN_ID.fullmatch(run_id):
        raise LLMCrossreviewError(f"{run_id!r} is not a gate run id.")
    path = git.root / config.artifacts_dir / "gates" / run_id / "receipt.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        results = tuple(
            GateResult(**{**result, "argv": tuple(result["argv"])}) for result in data["results"]
        )
        return GateRun(**{**data, "results": results})
    except FileNotFoundError:
        raise LLMCrossreviewError(f"gate run {run_id} has no receipt.") from None
    except (json.JSONDecodeError, TypeError, KeyError):
        raise LLMCrossreviewError(f"gate run {run_id} has a malformed receipt.") from None


def validate_receipt(git: Git, policy: Policy, run_id: str, *, head: str) -> GateRun:
    """Accept a receipt only if it still describes exactly what the request will claim."""
    receipt = load_receipt(git, policy.config, run_id)
    problems = []
    if receipt.tool_version != __version__:
        problems.append(f"it was made by llmcrossreview {receipt.tool_version}, not {__version__}")
    if receipt.head != head or receipt.head_after != head:
        problems.append(f"it ran on {receipt.head[:12]}, not HEAD {head[:12]}")
    if receipt.policy_digest != policy.digest or receipt.exec_digest != executable_digest(
        policy.config
    ):
        problems.append("the policy changed since it ran")
    if not (receipt.clean_before and receipt.clean_after):
        problems.append("the working tree was not clean before and after it")
    if not receipt.passed:
        problems.append("not every gate passed")
    for result in receipt.results:
        if result.log is not None and not (git.root / result.log).is_file():
            problems.append(f"the log for {result.name} is missing")
    if problems:
        raise LLMCrossreviewError(
            f"gate run {run_id} cannot be reused: " + "; ".join(problems) + "."
        )
    return receipt
