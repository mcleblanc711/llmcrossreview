"""Process helpers shared by the gates and the review worker."""

from __future__ import annotations

import os
import signal
import subprocess

KILL_GRACE_S = 5


def kill_group(process: subprocess.Popen[bytes]) -> None:
    """Stop a process started with ``start_new_session=True``, and everything it started.

    SIGKILL follows SIGTERM even when the leader has already exited: a child that ignores
    SIGTERM would otherwise live on.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            pass
