#!/usr/bin/env python3
"""Phase 0 probe: what can the tool do when it runs inside a Codex *builder* sandbox?

Free: `codex sandbox` with the built-in :workspace profile makes no model call. The repo
under test and the stand-in for a home-directory state store are both created under
`~/.cache`, wherever this file lives: :workspace can write the system temp directory, so a
location inside it would show nothing.

Every command is first run *outside* the sandbox under the same conditions. If that control
fails, the check is reported as INCONCLUSIVE and fails: a command that cannot work anyway
shows nothing about the sandbox. Both runs get a fresh controlling terminal, because the
shell launching this probe may have none.
"""

from __future__ import annotations

import os
from pathlib import Path
import pty
import socket
import subprocess
import sys
import tempfile


def exit_code_on_a_terminal(command: list[str], cwd: Path) -> int:
    """Run `command` with a new pseudo-terminal as its controlling terminal."""
    pid, master = pty.fork()
    if pid == 0:
        try:
            os.chdir(cwd)
            os.execvp(command[0], command)
        finally:
            os._exit(127)
    try:
        while os.read(master, 4096):
            pass
    except OSError:
        pass  # Linux reports EIO once the child side closes
    finally:
        os.close(master)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


def main() -> int:
    cache = (Path.home() / ".cache").resolve()
    temp_roots = [Path(p).resolve() for p in ("/tmp", "/var/tmp", tempfile.gettempdir())]
    if any(cache.is_relative_to(root) for root in temp_roots):
        print(f"FAIL  INCONCLUSIVE: {cache} is inside a temporary directory")
        return 1
    cache.mkdir(exist_ok=True)
    with (
        tempfile.TemporaryDirectory(dir=cache, prefix="llmcrossreview-probe-") as home_like,
        tempfile.TemporaryDirectory(dir=cache, prefix="llmcrossreview-probe-") as repo_dir,
        socket.socket() as listener,
    ):
        repo = Path(repo_dir)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        port = listener.getsockname()[1]
        python = "/usr/bin/python3 -I -c"
        checks = [  # (label, shell script, expected inside the sandbox)
            (
                "write in worktree",
                "mkdir -p .llmcrossreview && echo x > .llmcrossreview/job",
                "allowed",
            ),
            ("write in .git", "echo x > .git/llmcrossreview_probe", "refused"),
            ("write outside worktree", f"echo x > {home_like}/state", "refused"),
            (
                "write in system temp",
                'f=$(mktemp /tmp/llmcrossreview.XXXXXX) && rm "$f"',
                "allowed",
            ),
            ("open /dev/tty", ": </dev/tty", "refused"),
            ("allocate own pty", f"{python} 'import os; os.openpty()'", "allowed"),
            (
                "network to local listener",
                f"{python} \"import socket; socket.create_connection(('127.0.0.1', {port}), 3)\"",
                "refused",
            ),
        ]
        print(subprocess.check_output(["codex", "--version"], text=True).strip(), "| -P :workspace")
        failed = 0
        for label, script, expected in checks:
            shell = ["/bin/sh", "-c", script]
            if exit_code_on_a_terminal(shell, repo) != 0:
                print(f"FAIL  {label}: INCONCLUSIVE, the control outside the sandbox failed")
                failed += 1
                continue
            code = exit_code_on_a_terminal(
                ["codex", "sandbox", "-P", ":workspace", "--", *shell], repo
            )
            observed = "allowed" if code == 0 else "refused"
            ok = observed == expected
            failed += not ok
            print(f"{'PASS' if ok else 'FAIL'}  {label}: {observed}, expected {expected}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
