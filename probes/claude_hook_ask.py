#!/usr/bin/env python3
"""Phase 0 probe: does a PreToolUse hook answering "ask" override a matching allow rule?

Free and offline, using the same fake model server as claude_confinement.py. With
`--permission-prompts none` nobody can answer, so an enforced "ask" shows up as a refusal.
The only command the fake model requests is a `touch` inside a temporary directory.
Bypass mode is deliberately not exercised.
"""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

from claude_confinement import Fake


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    answer = json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "ask",
                "permissionDecisionReason": "probe",
            }
        }
    )
    print(subprocess.check_output(["claude", "--version"], text=True).strip())
    failed = 0
    for mode in ("manual", "acceptEdits", "dontAsk", "auto"):
        for with_hook in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                work = base / "work"
                (base / "cfg").mkdir()
                work.mkdir()
                (base / "answer.json").write_text(answer)
                marker = work / "ran"
                settings: dict = {}
                if with_hook:
                    hook = {"type": "command", "command": f"cat {base}/answer.json"}
                    settings["hooks"] = {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}]}
                Fake.attempts = [("touch", "Bash", {"command": f"touch {marker}"})]
                env = {
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(base),
                    "CLAUDE_CONFIG_DIR": str(base / "cfg"),
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                    "ANTHROPIC_API_KEY": "dummy-not-a-key",
                    "HTTP_PROXY": "http://127.0.0.1:9",
                    "HTTPS_PROXY": "http://127.0.0.1:9",
                    "NO_PROXY": "127.0.0.1,localhost",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    "DISABLE_AUTOUPDATER": "1",
                }
                run = subprocess.run(
                    [
                        shutil.which("claude") or "claude",
                        "-p",
                        "--permission-mode",
                        mode,
                        "--permission-prompts",
                        "none",
                        "--setting-sources",
                        "",
                        "--settings",
                        json.dumps(settings),
                        "--allowedTools",
                        "Bash(touch *)",
                        "--strict-mcp-config",
                        "--no-session-persistence",
                        "--output-format",
                        "stream-json",
                        "--verbose",
                    ],
                    cwd=work,
                    env=env,
                    input="go",
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                # Without the hook the allow rule must let it run, or the refusal proves nothing.
                ok = run.returncode == 0 and marker.exists() is (not with_hook)
                failed += not ok
                print(
                    f"{'PASS' if ok else 'FAIL'}  "
                    f"mode={mode:12} hook={'ask ' if with_hook else 'none'} "
                    f"command_ran={marker.exists()} exit={run.returncode}"
                    + (f" stderr={run.stderr.strip()[:200]}" if run.returncode else "")
                )
    server.shutdown()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
