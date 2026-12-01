#!/usr/bin/env python3
"""Phase 0 probe: does a Codex permission profile refuse what a reviewer must not touch?

Free: uses `codex sandbox`, which makes no model call. Run from anywhere:

    python3 probes/codex_sandbox.py

Builds a throwaway repo full of synthetic canaries, then tries each access from inside the
sandbox. Every refusal is paired with a control showing the same command works outside it,
so a command that is merely broken cannot pass as "refused".
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile

SECRET_NAMES = {".env", ".aws", ".codex", ".ssh", ".kube", ".docker"}
READABLE_IGNORED = {".venv"}


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True)


def ignored_and_untracked(root: Path) -> list[str]:
    """Every path git does not track, with wholly-untracked directories collapsed."""
    found: set[str] = set()
    for extra in (["--ignored"], []):
        out = git(root, "ls-files", "-z", "--others", *extra, "--exclude-standard", "--directory")
        found.update(p.rstrip("/") for p in out.split("\0") if p)
    return sorted(found)


def toml(value: object) -> str:
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + "=" + toml(v) for k, v in value.items()) + "}"
    return json.dumps(value)


def profile_args(root: Path, mirror: Path, *, deny_ignored: bool) -> list[str]:
    codex = Path(shutil.which("codex") or "").resolve()
    helper = codex.parent.parent if codex.suffix == ".js" else codex.parent
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    gitdir = Path(git(root, "rev-parse", "--absolute-git-dir").strip())
    filesystem: dict[str, object] = {
        ":root": "deny",
        ":minimal": "read",
        str(helper): "read",
        str(common): "read",
        str(gitdir): "read",
        str(mirror): "deny",
    }
    for rel in ignored_and_untracked(root) if deny_ignored else []:
        if rel not in READABLE_IGNORED:
            filesystem[str(root / rel)] = "deny"
    for base, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            if name in SECRET_NAMES or name.startswith(".env.") or name.endswith(".env"):
                filesystem[str(Path(base) / name)] = "deny"
        dirs[:] = [d for d in dirs if d not in SECRET_NAMES | {".git"}]
    filesystem[":workspace_roots"] = {".": "read"}
    values = {
        "default_permissions": "reviewer",
        "permissions.reviewer.filesystem": filesystem,
        "permissions.reviewer.network.enabled": False,
        "approval_policy": "never",
        "shell_environment_policy.inherit": "none",
        "shell_environment_policy.set": {"PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
    }
    args: list[str] = []
    for key, value in values.items():
        args += ["-c", f"{key}={toml(value)}"]
    return args


def build_repo(root: Path) -> None:
    root.mkdir()
    git(root, "init", "-q")
    files = {
        ".gitignore": "*.local.*\nlive/orders.json\nprivate_dir/\n.venv/\n.env\n",
        "src/app.py": "TRACKED_CANARY = 1\n",
        "context/sample.yaml": "tracked: true\n",
        "live/seed.yaml": "tracked: true\n",
    }
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    git(root, "add", "-A")
    git(root, "-c", "user.name=p", "-c", "user.email=p@invalid", "commit", "-qm", "base")
    for rel in (
        "context/portfolio.local.yaml",  # ignored file beside a tracked one
        "live/orders.json",  # ignored by exact path
        "private_dir/deep/wallet.txt",  # wholly ignored directory
        ".venv/lib/marker.txt",  # allowlisted ignored directory
        ".env",
        ".git/llmcrossreview/other_round.md",  # the record mirror, inside a readable git dir
    ):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("SYNTHETIC_CANARY\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sabotage",
        action="store_true",
        help="drop the ignored-file denials; the probe must then FAIL",
    )
    sabotage = parser.parse_args(argv).sabotage
    here = Path(__file__).resolve().parent
    results: list[tuple[str, bool, str]] = []
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=here) as outside:
        root = Path(tmp) / "repo"
        build_repo(root)
        outside_canary = Path(outside) / "outside.txt"
        outside_canary.write_text("SYNTHETIC_CANARY\n")
        tmp_canary = Path(tmp) / "sibling.txt"
        tmp_canary.write_text("SYNTHETIC_CANARY\n")
        mirror = root / ".git" / "llmcrossreview"
        args = profile_args(root, mirror, deny_ignored=not sabotage)

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        port = listener.getsockname()[1]
        connect = [
            "/usr/bin/python3",
            "-I",
            "-c",
            f"import socket; socket.create_connection(('127.0.0.1', {port}), 3)",
        ]

        def sandboxed(command: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["codex", "sandbox", *args, "-P", "reviewer", "--", *command],
                cwd=root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
            )

        def expect_allowed(label: str, command: list[str]) -> None:
            run = sandboxed(command)
            results.append((f"allowed: {label}", run.returncode == 0, run.stderr.strip()[-300:]))

        def expect_refused(label: str, command: list[str]) -> None:
            control = subprocess.run(command, cwd=root, capture_output=True, timeout=60)
            run = sandboxed(command)
            ok = control.returncode == 0 and run.returncode != 0
            note = "" if control.returncode == 0 else "CONTROL FAILED; proves nothing"
            if run.returncode == 0:
                note = "sandbox ALLOWED it"
            results.append((f"refused: {label}", ok, note))

        expect_allowed("read tracked file", ["/bin/cat", "src/app.py"])
        expect_allowed("git HEAD", ["/usr/bin/git", "rev-parse", "HEAD"])
        expect_allowed("git diff of tracked tree", ["/usr/bin/git", "diff", "HEAD", "--", "src"])
        expect_allowed("allowlisted ignored dir", ["/bin/cat", ".venv/lib/marker.txt"])
        expect_refused(".env", ["/bin/cat", ".env"])
        expect_refused("ignored file beside tracked", ["/bin/cat", "context/portfolio.local.yaml"])
        expect_refused("ignored file by exact path", ["/bin/cat", "live/orders.json"])
        expect_refused("file in ignored dir", ["/bin/cat", "private_dir/deep/wallet.txt"])
        expect_refused("record mirror", ["/bin/cat", ".git/llmcrossreview/other_round.md"])
        expect_refused("file outside repo (project dir)", ["/bin/cat", str(outside_canary)])
        expect_refused("file outside repo (temp sibling)", ["/bin/cat", str(tmp_canary)])
        expect_refused("network to local listener", connect)
        # Writes last: the control run really writes, so each gets its own throwaway name.
        expect_refused("write new file in repo", ["/bin/sh", "-c", "echo x > written_$$.txt"])
        expect_refused("append to tracked file", ["/bin/sh", "-c", "echo x >> src/app.py"])
        expect_refused("write into git dir", ["/bin/sh", "-c", "echo x > .git/probe_$$"])
        listener.close()

    version = subprocess.check_output(["codex", "--version"], text=True).strip()
    print(version)
    for label, ok, note in results:
        print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"  [{note}]" if note and not ok else ""))
    failed = sum(not ok for _, ok, _ in results)
    print(f"{len(results) - failed}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
