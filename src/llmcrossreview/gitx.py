"""Git access with pinned output settings.

Every command that produces text a reviewer reads (diffs, diffstats, status) runs with the
settings below fixed on the command line, so a user's ``diff.external``, ``diff.noprefix``,
``diff.algorithm`` or textconv filter cannot change what the request embeds. The pinned values
are git's own defaults, so on a machine with no diff configuration the output is identical to a
plain ``git diff``.

Output is decoded with ``surrogateescape`` so a non-UTF-8 diff round-trips byte for byte when
the request is written back out with the same error handler.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess

from .errors import LLMCrossreviewError

ENCODING = "utf-8"
ERRORS = "surrogateescape"

# Git's defaults, stated so that local configuration cannot override them.
PINNED_CONFIG: tuple[tuple[str, str], ...] = (
    ("core.quotePath", "true"),
    ("core.abbrev", "auto"),
    ("core.pager", "cat"),
    ("color.ui", "never"),
    ("diff.renames", "true"),
    ("diff.renameLimit", "1000"),
    ("diff.algorithm", "myers"),
    ("diff.indentHeuristic", "true"),
    ("diff.noprefix", "false"),
    ("diff.mnemonicPrefix", "false"),
    ("diff.relative", "false"),
    ("diff.context", "3"),
    ("diff.interHunkContext", "0"),
    ("diff.suppressBlankEmpty", "false"),
    ("diff.ignoreSubmodules", "none"),
)

# Applied to every diff-producing command, in addition to PINNED_CONFIG.
DIFF_FLAGS: tuple[str, ...] = (
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--submodule=short",
    "-O/dev/null",
)

STAT_WIDTH = 80

# Environment variables that change diff output or inject configuration behind the pins.
_DROPPED_ENV = (
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_PAGER",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "COLUMNS",
)

FULL_HASH_LENGTHS = (40, 64)


def _env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _DROPPED_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str


class Git:
    """Git commands run in one worktree."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @classmethod
    def discover(cls, start: Path | None = None) -> Git:
        here = (start or Path.cwd()).resolve()
        result = _raw(here, "rev-parse", "--show-toplevel")
        if result.returncode != 0:
            raise LLMCrossreviewError(f"{here} is not inside a git worktree.")
        return cls(Path(result.stdout.strip()))

    def run(self, *args: str, check: bool = True) -> GitResult:
        result = _raw(self.root, *args)
        if check and result.returncode != 0:
            detail = result.stderr.strip().splitlines()
            message = detail[-1] if detail else f"exit {result.returncode}"
            raise LLMCrossreviewError(f"git {args[0]} failed: {message}")
        return result

    def run_bytes(self, *args: str) -> bytes | None:
        """Run and return raw stdout, or None on a non-zero exit."""
        command = ["git", *_config_args(), *args]
        result = subprocess.run(
            command, cwd=self.root, env=_env(), capture_output=True, stdin=subprocess.DEVNULL
        )
        return result.stdout if result.returncode == 0 else None

    # -- revisions --------------------------------------------------------------------

    def resolve_commit(self, revision: str, *, label: str) -> str:
        """Resolve to the full commit hash; never an abbreviation or a symbolic name."""
        if revision.startswith("-"):
            raise LLMCrossreviewError(f"{label} {revision!r} is not a revision.")
        result = self.run("rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}", check=False)
        value = result.stdout.strip()
        if result.returncode != 0 or len(value) not in FULL_HASH_LENGTHS:
            raise LLMCrossreviewError(f"{label} {revision!r} does not resolve to a commit.")
        return value

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        result = self.run("merge-base", "--is-ancestor", ancestor, descendant, check=False)
        if result.returncode not in (0, 1):
            raise LLMCrossreviewError("git merge-base --is-ancestor failed.")
        return result.returncode == 0

    def branch_name(self) -> str:
        result = self.run("rev-parse", "--abbrev-ref", "HEAD", check=False)
        return result.stdout.strip() if result.returncode == 0 else "(unknown)"

    def common_dir(self) -> Path:
        value = self.run("rev-parse", "--path-format=absolute", "--git-common-dir").stdout
        return Path(value.strip()).resolve()

    # -- working tree -----------------------------------------------------------------

    def dirty_paths(self) -> list[str]:
        """Uncommitted or untracked paths. Paths only, never contents.

        ``--untracked-files=all`` is explicit because ``status.showUntrackedFiles=no`` would
        otherwise hide an untracked file that a gate (a test runner, say) still picks up.
        """
        out = self.run(
            "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"
        ).stdout
        return [line for line in out.splitlines() if line.strip()]

    def is_ignored(self, path: str) -> bool:
        result = self.run("check-ignore", "-q", "--", path, check=False)
        if result.returncode not in (0, 1):
            raise LLMCrossreviewError(f"git check-ignore failed for {path!r}.")
        return result.returncode == 0

    # -- content at a revision --------------------------------------------------------

    def read_at(self, commit: str, path: str) -> bytes | None:
        """The blob at ``commit:path``, or None if it does not exist there."""
        kind = self.run("cat-file", "-t", f"{commit}:{path}", check=False)
        if kind.returncode != 0 or kind.stdout.strip() != "blob":
            return None
        return self.run_bytes("cat-file", "blob", f"{commit}:{path}")

    def exists_at(self, commit: str, path: str) -> bool:
        return self.run("cat-file", "-e", f"{commit}:{path}", check=False).returncode == 0

    # -- diffs ------------------------------------------------------------------------

    def diff(self, range_: str, *paths: str) -> str:
        return self.run("diff", *DIFF_FLAGS, range_, "--", *paths).stdout

    def diffstat(self, range_: str) -> str:
        return self.run("diff", *DIFF_FLAGS, f"--stat={STAT_WIDTH}", range_, "--").stdout

    def changed_names(self, range_: str, *paths: str) -> list[str]:
        out = self.run("diff", *DIFF_FLAGS, "--name-only", range_, "--", *paths).stdout
        return [line for line in out.splitlines() if line]


def _config_args() -> list[str]:
    args: list[str] = []
    for key, value in PINNED_CONFIG:
        args += ["-c", f"{key}={value}"]
    return args


def _raw(cwd: Path, *args: str) -> GitResult:
    command = ["git", *_config_args(), *args]
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=_env(),
            capture_output=True,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise LLMCrossreviewError("git is not installed or not on PATH.") from None
    return GitResult(
        result.returncode,
        result.stdout.decode(ENCODING, ERRORS),
        result.stderr.decode(ENCODING, "replace"),
    )
