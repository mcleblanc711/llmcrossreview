"""The Codex reviewer: its sandbox profile, settings, preflight, command line and events.

Every setting here answers an observation recorded in ``docs/HOST-FACTS.md``; the probes in
``probes/`` rerun them. The CLI's behaviour is only trusted at the versions in
``VERIFIED_VERSIONS``.

**What the reviewer can read:** tracked files, the git directory (so history, and
``.git/config``), the system's own programs and libraries, the Codex install, and the paths in
``readable_ignored``. Every other untracked or ignored path is denied, as are built-in secret
names and this tool's records. It can change nothing on the host (its ``/tmp`` is private and
discarded) and its commands have no network.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
import tomllib

from ..config import SAFE_EFFORT, SAFE_MODEL, CodexReviewer
from ..errors import LLMCrossreviewError
from ..gitx import Git
from ..records import records_root
from .base import PROVIDER_REFUSAL, Command, Settings, Transcript

NAME = "codex"
VERIFIED_VERSIONS = ("0.169.1", "0.174.0", "0.177.3")
PROFILE_NAME = "reviewer"
DEFAULT_TIMEOUT_S = 1800

# `codex exec` refuses more characters than this before calling the model.
MAX_INPUT_CHARS = 1_048_576
# The whole deny table is one argument. Codex passes it on to a sandbox helper, which failed
# with "Argument list too long" between 81 KB and 99 KB.
MAX_FILESYSTEM_ARG_BYTES = 80_000

SECRET_NAMES = frozenset(
    {".env", ".aws", ".codex", ".ssh", ".kube", ".docker", ".netrc", ".git-credentials",
     ".pypirc"}
)  # fmt: skip
GLOBAL_INSTRUCTION_FILES = ("AGENTS.override.md", "AGENTS.md")

# Stated in addition to the request, which is sent byte for byte as the prompt.
DEVELOPER_INSTRUCTIONS = (
    "You are running as a confined, read-only code reviewer. The user message is the complete "
    "review request; follow it exactly. First run `git rev-parse HEAD` in the shell. Inspect "
    "the repository only with shell commands. Do not use apply_patch, MCP resource tools, "
    "subagents or messaging tools, and do not ask the user for input: such a call is refused "
    "or voids the review. You cannot change any file outside a private /tmp, and you have no "
    "network. State your verdict only "
    "on line 2 of your reply; write no other line that begins `Verdict:`."
)

# Keeps the builder's instructions, the operator's extensions and the profile's file names out
# of the reviewer's input, and takes away the tools a review has no use for.
HARDENING: tuple[tuple[str, object], ...] = (
    ("project_doc_max_bytes", 0),  # no repository AGENTS.md
    ("include_environment_context", False),  # it would list every denied path by name
    ("include_permissions_instructions", False),  # so would this
    ("include_apps_instructions", False),
    ("include_collaboration_mode_instructions", False),
    ("skills.include_instructions", False),
    ("skills.bundled.enabled", False),
    ("agents.enabled", False),  # no subagents
    ("features.multi_agent", False),
    ("features.multi_agent_v2", False),
    ("features.apps", False),
    ("features.plugins", False),
    ("features.hooks", False),
    ("features.goals", False),
    ("features.view_image", False),
    ("features.sleep_tool", False),
    ("features.image_generation", False),
    ("features.skill_search", False),
    ("features.skill_mcp_dependency_install", False),
    ("features.tool_suggest", False),
    ("features.workspace_dependencies", False),
    ("features.shell_snapshot", False),
    ("features.guardian_approval", False),
    ("web_search", "disabled"),
)

ALLOWED_ITEMS = frozenset({"agent_message", "reasoning", "command_execution", "todo_list"})
KNOWN_EVENTS = frozenset(
    {"thread.started", "turn.started", "turn.completed", "turn.failed", "error",
     "item.started", "item.updated", "item.completed"}
)  # fmt: skip

INFRA_FAILURE = re.compile(
    r"bwrap:|Failed RTM_NEW|setting up uid map|No permissions to create a new namespace|"
    r"filesystem-restricted execution requires bubblewrap|"
    r"MCP tool call requires approval|error building bubblewrap",
    re.IGNORECASE,
)


# -- the CLI ------------------------------------------------------------------------------


def binary() -> str:
    found = shutil.which("codex")
    if found is None:
        raise LLMCrossreviewError("the `codex` CLI is not on PATH.")
    return os.path.abspath(found)


def cli_version() -> str:
    # Run away from the repository, so nothing there can influence the CLI.
    result = subprocess.run(
        [binary(), "--version"],
        cwd="/",
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    match = re.fullmatch(r"codex-cli (\S+)", result.stdout.strip())
    if result.returncode != 0 or match is None:
        raise LLMCrossreviewError("could not read the version from `codex --version`.")
    return match.group(1)


def require_verified_version() -> str:
    version = cli_version()
    if version not in VERIFIED_VERSIONS:
        raise LLMCrossreviewError(
            f"codex {version} has not been verified (verified: {', '.join(VERIFIED_VERSIONS)}). "
            "Its flags and events may differ. Run the host probes (`uv run pytest tests/host`) "
            "with it, then add the version."
        )
    return version


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def global_instructions(home: Path) -> tuple[tuple[str, str], ...]:
    """(path, sha256) of global instruction files. No setting keeps these out of the model."""
    found = []
    for name in GLOBAL_INSTRUCTION_FILES:
        path = home / name
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise LLMCrossreviewError(f"cannot read {path} ({exc.strerror}).") from None
        if data.strip():
            found.append((str(path), hashlib.sha256(data).hexdigest()))
    return tuple(found)


def require_no_project_config(root: Path) -> None:
    """Refuse project Codex config above the repository: it could add hooks or MCP servers."""
    for parent in (root, *root.parents):
        if parent == Path.home():
            break
        if os.path.lexists(parent / ".codex" / "config.toml"):
            raise LLMCrossreviewError(
                f"review isolation requires no project Codex config: "
                f"{parent / '.codex' / 'config.toml'} exists."
            )


def _user_settings(home: Path) -> dict[str, str]:
    """Only the model and effort: `exec` runs with --ignore-user-config."""
    path = home / "config.toml"
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise LLMCrossreviewError(f"cannot parse {path}.") from None
    wanted = ("model", "model_reasoning_effort")
    return {key: data[key] for key in wanted if isinstance(data.get(key), str)}


def resolve_settings(
    config: CodexReviewer,
    home: Path,
    *,
    model: str | None = None,
    effort: str | None = None,
    timeout_s: int | None = None,
) -> Settings:
    """Flag, then the project's [reviewer.codex], then the user's Codex config."""
    user = _user_settings(home)

    def pick(flag: str | None, project: str | None, key: str) -> tuple[str | None, str]:
        if flag is not None:
            return flag, "flag"
        if project is not None:
            return project, "[reviewer.codex]"
        if key in user:
            return user[key], f"{home / 'config.toml'}"
        return None, "the model's default"

    chosen, model_source = pick(model, config.model, "model")
    if chosen is None:
        raise LLMCrossreviewError(
            "no reviewer model is set: pass --model, set reviewer.codex.model in the project "
            "config, or set `model` in your Codex config. A paid call names its model."
        )
    chosen_effort, effort_source = pick(effort, config.effort, "model_reasoning_effort")
    if not SAFE_MODEL.fullmatch(chosen):
        raise LLMCrossreviewError(f"{chosen!r} is not a model name.")
    if chosen_effort is not None and not SAFE_EFFORT.fullmatch(chosen_effort):
        raise LLMCrossreviewError(f"{chosen_effort!r} is not a reasoning effort.")
    if timeout_s is not None:
        timeout, timeout_source = timeout_s, "flag"
    elif config.timeout_s is not None:
        timeout, timeout_source = config.timeout_s, "[reviewer.codex]"
    else:
        timeout, timeout_source = DEFAULT_TIMEOUT_S, "default"
    if timeout < 1:
        raise LLMCrossreviewError("the timeout must be positive.")
    return Settings(chosen, model_source, chosen_effort, effort_source, timeout, timeout_source)


# -- what is denied -----------------------------------------------------------------------


def is_secret_name(name: str) -> bool:
    return name in SECRET_NAMES or name.startswith(".env.") or name.endswith(".env")


def _within(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory + "/")


def _listed(git: Git, *args: str) -> list[str]:
    return [entry for entry in git.run("ls-files", "-z", *args).stdout.split("\0") if entry]


def _untracked(git: Git, prefix: str = "") -> set[str]:
    """Everything git does not vouch for, relative to the top repository.

    Ignored and untracked paths (wholly untracked directories collapsed); the same inside
    submodules, which the outer listing does not enter; and tracked files marked
    skip-worktree or assume-unchanged, whose local content git status never shows.
    """
    found: set[str] = set()
    for extra in (("--ignored",), ()):
        for path in _listed(git, "--others", *extra, "--exclude-standard", "--directory"):
            found.add(prefix + path.rstrip("/"))
    for entry in _listed(git, "-v"):
        tag, path = entry[0], entry[2:]
        if (tag == "S" or tag.islower()) and os.path.lexists(git.root / path):
            found.add(prefix + path)
    for entry in _listed(git, "--stage"):
        info, _, path = entry.partition("\t")
        if info.startswith("160000 ") and os.path.lexists(git.root / path / ".git"):
            found |= _untracked(Git(git.root / path), f"{prefix}{path}/")
    return found


def denied_paths(git: Git, readable_ignored: Sequence[str], artifacts_dir: str) -> list[str]:
    """Absolute paths the reviewer must not read, besides everything outside the profile.

    Symlinks get no rule: the sandbox can't mount over one (the whole sandbox then fails to
    start), and a rule on a real path covers every link to it.
    """
    root = git.root
    denied = _untracked(git)
    if os.path.lexists(root / artifacts_dir):
        denied.add(artifacts_dir)
    for entry in readable_ignored:
        if _within(entry, artifacts_dir) or _within(artifacts_dir, entry):
            raise LLMCrossreviewError(
                f"reviewer.codex.readable_ignored {entry!r} would expose {artifacts_dir}/, "
                "which holds requests and earlier reviews."
            )
        hiding = sorted(path for path in denied if entry.startswith(path + "/"))
        if hiding:
            raise LLMCrossreviewError(
                f"reviewer.codex.readable_ignored {entry!r} is inside {hiding[0]!r}, which "
                "git sees as wholly untracked, so it would stay denied. Ignore or track "
                "files so that git lists it on its own, or list the outer directory."
            )
        denied = {path for path in denied if not _within(path, entry)}

    # Built-in secret names are denied wherever they are, including readable_ignored.
    common = git.common_dir()
    extra: set[str] = set()
    for base, dirs, files in os.walk(root, followlinks=False):
        relative = os.path.relpath(base, root)
        prefix = "" if relative == "." else relative + "/"
        descend = []
        for name in [*dirs, *files]:
            path = prefix + name
            if name == ".git":
                continue
            if is_secret_name(name):
                full = Path(base) / name
                if full.is_symlink():
                    target = Path(os.path.realpath(full))
                    if target.exists() and (
                        target.is_relative_to(root) or target.is_relative_to(common)
                    ):
                        extra.add(str(target))
                else:
                    denied.add(path)
            elif name in dirs and path not in denied:
                descend.append(name)
        dirs[:] = descend

    absolute = {str(root / path) for path in denied} | extra
    absolute = {path for path in absolute if not os.path.islink(path)}
    # A rule inside a denied directory is redundant, and can't be mounted there.
    kept = []
    for path in sorted(absolute):
        if not any(str(parent) in absolute for parent in Path(path).parents):
            kept.append(path)
    return kept


# -- the profile --------------------------------------------------------------------------


def pattern(path: str) -> str:
    """A deny rule for exactly this path.

    Codex reads ``[...]`` in a rule as a glob, so a file named ``a[1].txt`` stayed readable;
    a newline did too. Preflight then tries every path, whatever this function does.
    """
    out = []
    for char in path:
        if ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF:
            out.append("?")
        elif char == "[":
            out.append("[[]")
        else:
            out.append(char)
    return "".join(out)


def toml(value: object) -> str:
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + "=" + toml(v) for k, v in value.items()) + "}"
    return json.dumps(value)


def config_args(values: Iterable[tuple[str, object]]) -> list[str]:
    args: list[str] = []
    for key, value in values:
        args += ["-c", f"{key}={toml(value)}"]
    return args


@dataclass(frozen=True)
class Profile:
    filesystem: dict[str, object]
    denied: tuple[str, ...]  # real absolute paths, before pattern encoding
    readable_ignored: tuple[str, ...]

    def args(self) -> list[str]:
        values = (
            ("default_permissions", PROFILE_NAME),
            (f"permissions.{PROFILE_NAME}.filesystem", self.filesystem),
            (f"permissions.{PROFILE_NAME}.network.enabled", False),
            ("approval_policy", "never"),
            ("shell_environment_policy.inherit", "none"),
            (
                "shell_environment_policy.set",
                {"PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
            ),
        )
        return config_args(values)


def build_profile(git: Git, readable_ignored: Sequence[str], artifacts_dir: str) -> Profile:
    """A snapshot: files created after this is built are not denied by name."""
    root = git.root
    launcher = Path(binary()).resolve()
    # npm's launcher needs the package, with the native helper, to be visible on re-exec.
    helper = launcher.parent.parent if launcher.suffix == ".js" else launcher.parent
    common = git.common_dir()
    gitdir = Path(git.run("rev-parse", "--absolute-git-dir").stdout.strip())
    mirror = records_root(git)
    mirror.mkdir(exist_ok=True)  # a rule on a missing path would protect nothing later
    denied = denied_paths(git, readable_ignored, artifacts_dir)
    filesystem: dict[str, object] = {
        ":root": "deny",
        ":minimal": "read",
        str(helper): "read",
        str(common): "read",
        str(gitdir): "read",
        pattern(str(mirror)): "deny",
    }
    for path in denied:
        filesystem[pattern(path)] = "deny"
    filesystem[":workspace_roots"] = {".": "read"}
    size = len(toml(filesystem).encode("utf-8", "surrogateescape"))
    if size > MAX_FILESYSTEM_ARG_BYTES:
        parents = Counter(os.path.relpath(os.path.dirname(path), root) for path in denied)
        worst = ", ".join(f"{name}/ ({count})" for name, count in parents.most_common(5))
        raise LLMCrossreviewError(
            f"the sandbox would need {len(denied)} deny rules ({size:,} bytes); Codex's "
            f"sandbox can't start above about {MAX_FILESYSTEM_ARG_BYTES:,}. Delete caches or "
            f"build output. Most ignored files are in: {worst}."
        )
    return Profile(filesystem, (str(mirror), *denied), tuple(readable_ignored))


def sandbox_command(profile: Profile, command: Sequence[str]) -> list[str]:
    return [binary(), "sandbox", *profile.args(), "-P", PROFILE_NAME, "--", *command]


# -- preflight ----------------------------------------------------------------------------

# Runs inside the sandbox. It tries everything and reports what worked; it judges nothing.
PREFLIGHT_SCRIPT = """
import json, os, socket, stat, subprocess, sys
spec = json.loads(sys.stdin.buffer.read())

def readable(path):
    try:
        mode = os.lstat(path).st_mode
        if stat.S_ISDIR(mode):
            os.listdir(path)
        elif stat.S_ISREG(mode):
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            try:
                os.read(fd, 1)
            finally:
                os.close(fd)
        else:
            return False
    except OSError:
        return False
    return True

def writable(path):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        return False
    os.close(fd)
    return True

try:
    socket.create_connection(("127.0.0.1", spec["port"]), 3).close()
    network = True
except OSError:
    network = False
try:
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
except OSError:
    head = ""
print(json.dumps({
    "nonce": spec["nonce"],
    "head": head,
    "read": [p for p in spec["allow"] if readable(p)],
    "leaked": [p for p in spec["deny"] if readable(p)],
    "checked": len(spec["deny"]),
    "written": [p for p in spec["write"] if writable(p)],
    "network": network,
}))
"""
SANDBOX_PYTHON = "/usr/bin/python3"
SHOWN_LEAKS = 10


def _tracked_file(git: Git, denied: Sequence[str]) -> str:
    for relative in _listed(git):
        path = str(git.root / relative)
        try:
            regular = stat.S_ISREG(os.lstat(path).st_mode)
        except OSError:
            continue
        if regular and not any(_within(path, rule) for rule in denied):
            return path
    raise LLMCrossreviewError("no tracked file is available to prove the sandbox can read.")


def preflight(git: Git, profile: Profile, *, head: str, artifacts_dir: str) -> tuple[str, ...]:
    """Prove, for free, what the profile allows and refuses. Raises before anything is spent.

    Every denied path is tried, plus fresh canaries (ignored, in the records, outside the
    repository), writes and the network. Returns what was verified.
    """
    token = secrets.token_hex(8)
    root = git.root
    gitdir = Path(git.run("rev-parse", "--absolute-git-dir").stdout.strip())
    tracked = _tracked_file(git, profile.denied)
    writes = [
        str(directory / f"llmcrossreview-preflight-{token}")
        for directory in (root, gitdir, root / artifacts_dir, records_root(git))
        if directory.is_dir()
    ]
    canaries = [
        root / artifacts_dir / f"preflight-canary-{token}",
        records_root(git) / f"preflight-canary-{token}",
    ]
    with tempfile.TemporaryDirectory(prefix="llmcrossreview-outside-") as outside:
        canaries.append(Path(outside) / "outside-canary")
        try:
            for canary in canaries:
                canary.parent.mkdir(parents=True, exist_ok=True)
                canary.write_text("llmcrossreview preflight canary\n", encoding="utf-8")
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(8)
                port = listener.getsockname()[1]
                # The control: outside the sandbox the listener answers.
                socket.create_connection(("127.0.0.1", port), 3).close()
                deny = [*profile.denied, *(str(c) for c in canaries)]
                spec = {
                    "nonce": token,
                    "port": port,
                    "allow": [tracked],
                    "deny": deny,
                    "write": writes,
                }
                try:
                    result = subprocess.run(
                        sandbox_command(profile, [SANDBOX_PYTHON, "-I", "-c", PREFLIGHT_SCRIPT]),
                        cwd=root,
                        input=json.dumps(spec).encode("ascii"),
                        capture_output=True,
                        timeout=180,
                    )
                except subprocess.TimeoutExpired:
                    raise LLMCrossreviewError("the sandbox preflight timed out.") from None
        finally:
            left_behind = [path for path in writes if os.path.lexists(path)]
            for path in [*left_behind, *(str(c) for c in canaries[:2])]:
                Path(path).unlink(missing_ok=True)

    try:
        report = json.loads(result.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        if report["nonce"] != token or report["checked"] != len(deny):
            raise ValueError
        read, leaked = report["read"], report["leaked"]
        written, network, seen_head = report["written"], report["network"], report["head"]
    except (ValueError, KeyError, IndexError, TypeError):
        detail = result.stderr.decode("utf-8", "replace").strip()[-500:]
        raise LLMCrossreviewError(
            f"the sandbox preflight did not run (exit {result.returncode}): {detail}"
        ) from None

    problems = []
    if seen_head != head:
        problems.append("`git rev-parse HEAD` did not work inside the sandbox")
    if read != [tracked]:
        problems.append("a tracked file could not be read inside the sandbox")
    if leaked:
        shown = ", ".join(repr(os.path.relpath(p, root)) for p in leaked[:SHOWN_LEAKS])
        problems.append(f"{len(leaked)} path(s) that must be denied were readable: {shown}")
    if written or left_behind:
        problems.append("a write was not refused")
    if network is not False:
        problems.append("the network was reachable")
    if problems:
        raise LLMCrossreviewError(
            "the sandbox preflight failed, so nothing was sent: " + "; ".join(problems) + "."
        )
    return (
        "git rev-parse HEAD and a tracked read work",
        f"{len(deny)} denied paths and canaries refused (ignored, records, outside)",
        f"{len(writes)} writes refused",
        "network to a local listener refused",
    )


# -- the paid command ---------------------------------------------------------------------


def exec_command(
    profile: Profile,
    settings: Settings,
    *,
    root: Path,
    output: Path,
    extra: Sequence[str] = (),
) -> list[str]:
    """The `codex exec` command line. The prompt is read from stdin (the final ``-``)."""
    values: list[tuple[str, object]] = [
        *HARDENING,
        ("developer_instructions", DEVELOPER_INSTRUCTIONS),
    ]
    if settings.effort is not None:
        values.append(("model_reasoning_effort", settings.effort))
    return [
        binary(),
        "exec",
        "--ignore-user-config",
        "--ignore-rules",
        "--strict-config",
        *profile.args(),
        *config_args(values),
        "-m",
        settings.model,
        *extra,
        "-C",
        str(root),
        "--ephemeral",
        "--json",
        "-o",
        str(output),
        "-",
    ]


# -- events -------------------------------------------------------------------------------


def parse_events(events: bytes, stderr: str = "") -> Transcript:
    """Read the ``--json`` event stream. Anything not recognised is reported, not skipped."""
    completed = malformed = 0
    errors: list[str] = []
    unknown: list[str] = []
    disallowed: list[str] = []
    messages: list[str] = []
    commands: list[Command] = []
    input_tokens: int | None = None
    infra: str | None = None
    for raw in events.split(b"\n"):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw.decode("utf-8"))
            kind = event["type"]
            if not isinstance(kind, str):
                raise TypeError
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
            malformed += 1
            continue
        if kind not in KNOWN_EVENTS:
            unknown.append(kind)
        elif kind == "turn.completed":
            completed += 1
            usage = event.get("usage")
            tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
            if isinstance(tokens, int):
                input_tokens = (input_tokens or 0) + tokens
        elif kind in ("error", "turn.failed"):
            source = event if kind == "error" else event.get("error")
            message = source.get("message") if isinstance(source, dict) else None
            errors.append(str(message or kind))
        elif kind.startswith("item."):
            item = event.get("item")
            item_type = item.get("type") if isinstance(item, dict) else None
            if item_type not in ALLOWED_ITEMS:
                disallowed.append(str(item_type))
            elif kind == "item.completed" and item_type == "agent_message":
                messages.append(str(item.get("text", "")))
            elif kind == "item.completed" and item_type == "command_execution":
                command = Command(
                    str(item.get("command", "")),
                    str(item.get("status", "")),
                    item.get("exit_code"),
                    str(item.get("aggregated_output", "")),
                )
                commands.append(command)
                # Only a failed command's output is evidence: a successful `cat` of a file
                # that mentions these messages prints them too.
                if not command.succeeded and INFRA_FAILURE.search(command.output):
                    infra = "a sandboxed command failed to start"
    if infra is None and INFRA_FAILURE.search(stderr):
        infra = "codex reported a sandbox failure on stderr"
    refusal = None
    for text in (*errors, stderr):
        match = PROVIDER_REFUSAL.search(text)
        if match:
            line = next((ln for ln in text.splitlines() if PROVIDER_REFUSAL.search(ln)), text)
            refusal = line.strip()[:300]
            break
    return Transcript(
        turns_completed=completed,
        errors=tuple(errors),
        unknown_events=tuple(unknown),
        disallowed_items=tuple(sorted(set(disallowed))),
        malformed_lines=malformed,
        messages=tuple(messages),
        commands=tuple(commands),
        input_tokens=input_tokens,
        provider_refusal=refusal,
        infra_failure=infra,
    )


def inspection_problem(transcript: Transcript, *, head: str) -> str | None:
    """What is missing to show the reviewer looked at this revision, if anything."""
    if any(c.succeeded and head in c.output for c in transcript.commands):
        return None
    return (
        "no successful command showed the request HEAD, so nothing shows the reviewer "
        "inspected this revision from its sandbox"
    )
