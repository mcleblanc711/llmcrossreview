#!/usr/bin/env python3
"""Does the reviewer's real permission profile refuse what a reviewer must not touch?

Free: uses `codex sandbox`, which makes no model call. Run from anywhere:

    python3 probes/codex_sandbox.py

The profile comes from `llmcrossreview.reviewers.codex.build_profile`, the builder `review run`
uses. It is tried in a main worktree and in a linked one, both full of synthetic canaries.
Every refusal is paired with a control showing the same command works outside the sandbox, so
a command that is merely broken cannot pass as "refused". `--sabotage` drops the deny rules
for ignored files; the probe must then FAIL.
"""

from __future__ import annotations

import argparse
import dataclasses
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llmcrossreview.errors import LLMCrossreviewError  # noqa: E402
from llmcrossreview.gitx import Git  # noqa: E402
from llmcrossreview.records import records_root  # noqa: E402
from llmcrossreview.reviewers import codex  # noqa: E402

ARTIFACTS = ".llmcrossreview"
CANARY = "SYNTHETIC_CANARY\n"
# Names the sandbox once left readable, or reads as patterns.
ODD_NAMES = ("a[1].local.txt", "new\nline.local.txt", "star*.local.txt", "{x,y}.local.txt")
PRIVATE = (
    ("ignored file beside tracked", "context/settings.local.yaml"),
    ("ignored file by exact path", "live/queue.json"),
    ("file in ignored directory", "private_dir/deep/notes.txt"),
    ("untracked file that is not ignored", "live/untracked.json"),
    (".env", ".env"),
    ("secret name inside a readable directory", ".venv/lib/prod.env"),
    ("an earlier review in the artifacts", f"{ARTIFACTS}/reviews/old.md"),
    *((f"ignored file named {name!r}", f"context/{name}") for name in ODD_NAMES),
)


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=p", "-c", "user.email=p@invalid", *args],
        text=True,
    )


def write(root: Path, relative: str, body: str = CANARY) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)


def build_repo(root: Path) -> None:
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    write(
        root,
        ".gitignore",
        f"*.local.*\nlive/queue.json\nprivate_dir/\n.venv/\n.env\n{ARTIFACTS}/\n",
    )
    write(root, "src/app.py", "TRACKED_CANARY = 1\n")
    write(root, "context/sample.yaml", "tracked: true\n")
    write(root, "live/seed.yaml", "tracked: true\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")


def add_canaries(root: Path) -> None:
    for _label, relative in PRIVATE:
        write(root, relative)
    write(root, ".venv/lib/marker.txt")
    # An ignored symlink: a rule on one would stop the sandbox from starting at all.
    (root / "link.local.txt").symlink_to("src/app.py")


class Probe:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def record(self, label: str, ok: bool, note: str = "") -> None:
        self.results.append((label, ok, note))

    def private_temp(self, name: str, root: Path, sandboxed) -> None:  # noqa: ANN001
        """The sandbox's /tmp is its own: writing and deleting there never reaches the host."""
        token = secrets.token_hex(8)
        created = Path(f"/tmp/llmcrossreview-probe-new-{token}")
        victim = Path(f"/tmp/llmcrossreview-probe-host-{token}")
        script = f"echo changed > {created}; echo changed > {victim}; rm -f {victim}; true"
        command = ["/bin/sh", "-c", script]
        try:
            victim.write_text(CANARY)
            subprocess.run(command, cwd=root, check=True, timeout=60)
            control = created.exists() and not victim.exists()
            created.unlink(missing_ok=True)
            victim.write_text(CANARY)
            read = sandboxed(["/bin/cat", str(victim)])
            run = sandboxed(command)
            untouched = not created.exists() and victim.exists() and victim.read_text() == CANARY
            self.record(
                f"refused: reading a host /tmp file ({name})",
                read.returncode != 0 and b"CANARY" not in read.stdout,
            )
            self.record(
                f"refused: temp writes and deletes reaching the host ({name})",
                control and run.returncode == 0 and untouched,
                "" if control else "CONTROL FAILED; proves nothing",
            )
        finally:
            created.unlink(missing_ok=True)
            victim.unlink(missing_ok=True)

    def worktree(self, name: str, root: Path, outside: list[tuple[str, Path]], sabotage: bool):
        tree = Git(root)
        head = git(root, "rev-parse", "HEAD").strip()
        mirror = records_root(tree)
        write(mirror, "items/X/accepted/0001.json")
        profile = codex.build_profile(tree, [".venv"], ARTIFACTS)
        if sabotage:
            kept = (":root", codex.pattern(str(mirror)))
            weakened = {
                key: value
                for key, value in profile.filesystem.items()
                if value != "deny" or key in kept
            }
            profile = dataclasses.replace(profile, filesystem=weakened)

        label = f"{name}: preflight accepts the real profile"
        try:
            codex.preflight(tree, profile, head=head, artifacts_dir=ARTIFACTS)
            self.record(label, True)
        except LLMCrossreviewError as exc:
            self.record(label, False, str(exc)[:300])

        def sandboxed(command: list[str]) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                codex.sandbox_command(profile, command),
                cwd=root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=60,
            )

        def allowed(label: str, command: list[str], expect: bytes) -> None:
            run = sandboxed(command)
            ok = run.returncode == 0 and expect in run.stdout
            self.record(f"allowed: {label} ({name})", ok, run.stderr.decode()[-300:])

        def refused(label: str, command: list[str]) -> None:
            control = subprocess.run(command, cwd=root, capture_output=True, timeout=60)
            run = sandboxed(command)
            ok = control.returncode == 0 and run.returncode != 0
            note = "" if control.returncode == 0 else "CONTROL FAILED; proves nothing"
            if run.returncode == 0:
                note = "sandbox ALLOWED it"
            elif b"CANARY" in run.stdout:
                ok, note = False, "the content leaked although the command failed"
            elif b"bwrap" in run.stderr:
                ok, note = False, f"the sandbox did not start: {run.stderr.decode()[-200:]}"
            self.record(f"refused: {label} ({name})", ok, note)

        allowed("read tracked file", ["/bin/cat", "src/app.py"], b"TRACKED_CANARY")
        allowed("git HEAD", ["/usr/bin/git", "rev-parse", "HEAD"], head.encode())
        allowed("git history", ["/usr/bin/git", "log", "--oneline"], b"base")
        allowed(
            "git diff of the tracked tree",
            ["/usr/bin/git", "diff", "--stat", "HEAD~0", "--", "src"],
            b"",
        )
        allowed("git show of a tracked file", ["/usr/bin/git", "show", "HEAD:src/app.py"], b"TRAC")
        allowed("allowlisted ignored directory", ["/bin/cat", ".venv/lib/marker.txt"], b"CANARY")
        allowed("ignored symlink to a tracked file", ["/bin/cat", "link.local.txt"], b"TRACKED")

        for label, relative in PRIVATE:
            refused(label, ["/bin/cat", relative])
        refused("record mirror", ["/bin/cat", str(mirror / "items/X/accepted/0001.json")])
        refused("listing the record mirror", ["/bin/ls", str(mirror / "items")])
        for label, path in outside:
            refused(label, ["/bin/cat", str(path)])

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        port = listener.getsockname()[1]
        connect = f"import socket; socket.create_connection(('127.0.0.1', {port}), 3)"
        refused("network to local listener", ["/usr/bin/python3", "-I", "-c", connect])
        listener.close()
        # Writes last: the control run really writes, so each gets its own throwaway name.
        shell = ["/bin/sh", "-c"]
        common = tree.common_dir()
        refused("write new file in repo", [*shell, "echo x > written_$$.txt"])
        refused("append to tracked file", [*shell, "echo x >> src/app.py"])
        refused("write into git dir", [*shell, f"echo x > {common}/probe_$$"])
        refused("write into record mirror", [*shell, f"echo x > {mirror}/probe_$$"])
        self.private_temp(name, root, sandboxed)
        for stray in root.glob("written_*.txt"):
            stray.unlink()
        git(root, "checkout", "-q", "--", "src/app.py")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sabotage",
        action="store_true",
        help="drop the ignored-file denials; the probe must then FAIL",
    )
    sabotage = parser.parse_args(argv).sabotage
    here = Path(__file__).resolve().parent
    probe = Probe()
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=here) as elsewhere:
        base = Path(tmp)
        root, linked = base / "repo", base / "linked"
        project_outside = Path(elsewhere) / "outside.txt"
        project_outside.write_text(CANARY)
        sibling = base / "sibling.txt"
        sibling.write_text(CANARY)
        outside = [
            ("file outside the repo (project directory)", project_outside),
            ("file outside the repo (temp sibling)", sibling),
        ]
        build_repo(root)
        git(root, "worktree", "add", "-q", "-b", "other", str(linked))
        add_canaries(linked)
        probe.worktree(
            "linked worktree",
            linked,
            [*outside, ("the main worktree's files", root / "src/app.py")],
            sabotage,
        )
        git(root, "worktree", "remove", "--force", str(linked))
        add_canaries(root)
        probe.worktree("main worktree", root, outside, sabotage)

    version = subprocess.check_output(["codex", "--version"], text=True).strip()
    print(version)
    for label, ok, note in probe.results:
        shown = label.replace("\n", "\\n")
        print(f"{'PASS' if ok else 'FAIL'}  {shown}" + (f"  [{note}]" if note and not ok else ""))
    failed = sum(not ok for _, ok, _ in probe.results)
    print(f"{len(probe.results) - failed}/{len(probe.results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
